"""Keep short submission phases observable without treating them as transport latency."""
import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hummingbot.connector.client_order_tracker import ClientOrderTracker
from hummingbot.connector.exchange_py_base import ExchangePyBase
from hummingbot.connector.okx_account_observations import WALLET_RECHECK_WAIT_SECONDS
from hummingbot.core import engine_diagnostics as diagnostic, order_submission_guard as gates
from hummingbot.core.bot_ownership import BotOwnership, _WalletWait
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.engine_diagnostics import EngineDiagnostics
from hummingbot.core.web_assistant.connections.data_types import RESTMethod


@pytest.mark.asyncio
async def test_admission_timing_accumulates_waits_without_charging_the_held_lock(monkeypatch):
    now = [1_000_000_000]
    tracer = EngineDiagnostics(clock=lambda: now[0])
    monkeypatch.setattr(diagnostic, '_ACTIVE', tracer)
    lock = asyncio.Lock()

    async def acquire():
        async with diagnostic.timed_submission_lock(lock, 'admission_slot_wait_ms'):
            now[0] += 100_000_000

    with tracer.span('order.admission', order='fixture'):
        await lock.acquire()
        waiter = asyncio.create_task(acquire())
        await asyncio.sleep(0)
        now[0] += 12_000_000
        lock.release()
        await waiter
        for _ in range(2):
            with diagnostic.submission_timing('ownership_backoff_ms'):
                now[0] += 500_000_000

    phase, = tracer.snapshot()['submission_recent']
    assert phase['admission_slot_wait_ms'] == 12
    assert phase['ownership_backoff_ms'] == 1000
    assert phase['duration_ms'] == 1112


@pytest.mark.asyncio
@pytest.mark.parametrize('operation,field', [
    ('order.admission', 'admission_wallet_wait_ms'), ('order.place', 'final_wallet_wait_ms'),
])
async def test_wallet_wait_is_measured_separately_and_cancellation_propagates(monkeypatch, operation, field):
    now = [1_000_000_000]
    tracer = EngineDiagnostics(clock=lambda: now[0])
    monkeypatch.setattr(diagnostic, '_ACTIVE', tracer)
    with tracer.span(operation, order='fixture'):
        waiter = asyncio.create_task(_WalletWait(field, lambda: ()).wait((asyncio.Event(),)))
        await asyncio.sleep(0)
        now[0] += 75_000_000
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
    phase, = tracer.snapshot()['submission_recent']
    assert phase[field] == 75


@pytest.mark.asyncio
@pytest.mark.parametrize('operation,stage', [('order.admission', 'admission'), ('order.place', 'final')])
async def test_terminal_wait_shares_wallet_deadline_and_records_separate_timing(monkeypatch, operation, stage):
    now = [1_000_000_000]
    tracer = EngineDiagnostics(clock=lambda: now[0])
    monkeypatch.setattr(diagnostic, '_ACTIVE', tracer)
    wait = _WalletWait(f'{stage}_wallet_wait_ms', lambda: ())
    error = gates.SpotOutflowPending('spot_outflow_reconciling')
    error.terminal_recheck = asyncio.Event()
    wallet = asyncio.Event()
    wallet.set()
    with tracer.span(operation, order='fixture'):
        assert await wait.wait((wallet,))
        deadline = wait.deadline
        task = asyncio.create_task(wait.wait_after_block(error))
        await asyncio.sleep(0)
        assert not task.done()
        now[0] += 45_000_000
        error.terminal_recheck.set()
        assert await task
        assert wait.deadline == deadline
        wait.deadline = asyncio.get_running_loop().time() - 1
        assert not await wait.wait_after_block(error)
    phase, = tracer.snapshot()['submission_recent']
    assert phase[f'{stage}_outflow_wait_ms'] == 45
    assert phase[f'{stage}_wallet_wait_ms'] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('confirm_sibling', [True, False])
async def test_wallet_wait_follows_a_new_currency_dispute_until_confirmation_or_deadline(monkeypatch, confirm_sibling):
    first, sibling = asyncio.Event(), asyncio.Event()
    pending = (first,)
    wallet = _WalletWait('admission_wallet_wait_ms', lambda: pending)
    # Drive expiry explicitly so a scheduler pause cannot choose the outcome.
    timer = asyncio.Timeout(None)
    timeout_at = Mock(return_value=timer)
    monkeypatch.setattr(asyncio, 'timeout_at', timeout_at)
    task = asyncio.create_task(wallet.wait(pending))
    try:
        await asyncio.sleep(0)
        assert not task.done()
        first.set()
        pending = (sibling,)
        await asyncio.sleep(0)
        assert not task.done()
        if confirm_sibling:
            sibling.set()
        else:
            timer.reschedule(0)
        assert await asyncio.wait_for(task, 2) is confirm_sibling
        timeout_at.assert_called_once_with(wallet.deadline)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('wallet_first', [True, False])
async def test_pre_writer_wait_rechecks_both_proofs_without_extending_budget(monkeypatch, wallet_first):
    cash, terminal = asyncio.Event(), asyncio.Event()
    first, second = (cash, terminal) if wallet_first else (terminal, cash)
    active = {first}
    deadlines = []

    def capture(deadline):
        deadlines.append(deadline)
        return asyncio.Timeout(None)

    monkeypatch.setattr(asyncio, 'timeout_at', capture)
    wait = _WalletWait('admission_wallet_wait_ms', lambda: (cash,) if cash in active else (),
                       outflow=lambda: terminal if terminal in active else None)
    assert wait.should_yield_writer()
    task = asyncio.create_task(wait.wait_before_writer())
    try:
        await asyncio.sleep(0)
        assert not task.done()
        active = {second}
        first.set()
        await asyncio.sleep(0)
        assert not task.done() and wait.should_yield_writer()
        active.clear()
        second.set()
        assert await task
        assert not wait.should_yield_writer()
        assert deadlines == [wait.deadline, wait.deadline]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_wallet_disputes_share_one_wait_budget(monkeypatch):
    first, second = asyncio.Event(), asyncio.Event()
    first.set()
    timeout = asyncio.timeout_at
    deadlines = []

    def capture(deadline):
        deadlines.append(deadline)
        return timeout(deadline if len(deadlines) == 1 else 0)

    monkeypatch.setattr(asyncio, 'timeout_at', capture)
    wallet = _WalletWait('final_wallet_wait_ms', lambda: ())
    start = asyncio.get_running_loop().time()
    assert await wallet.wait((first,))
    assert not await wallet.wait((second,))
    assert deadlines[0] == deadlines[1]
    assert start <= deadlines[0] - WALLET_RECHECK_WAIT_SECONDS <= asyncio.get_running_loop().time()


def test_completed_submission_phases_survive_sql_churn_and_publish_on_watchdog():
    now, records = [10_000_000_000], []
    tracer = EngineDiagnostics(clock=lambda: now[0], emit=records.append, capacity=8)
    tracer._started, tracer.loop_thread_id = True, threading.get_ident()
    with tracer.span('order.submit', order='never-export-order'):
        with tracer.span('order.intent_batch'):
            now[0] += 10_000_000
    with tracer.span('order.created', order='never-export-order'):
        pass
    for _ in range(100):
        with tracer.span('db.sql'):
            pass
    assert not records  # No logging or sink callback on the trading path.
    tracer._beat_ns = now[0]
    tracer.watch_once()
    receipt, = records
    assert receipt['event'] == 'order_submission_stages'
    assert [s['operation'] for s in receipt['completed']] == ['order.submit', 'order.created']
    assert {operation: stats['completed'] for operation, stats in receipt['operations'].items()} == {
        'order.submit': 1, 'order.intent_batch': 1, 'order.created': 1,
    }
    assert receipt['dropped_since_previous'] == 0
    assert 'never-export' not in json.dumps(receipt)
    assert len(json.dumps(receipt).encode()) <= 24000
    tracer.watch_once()
    assert len([r for r in records if r['event'] == 'order_submission_stages']) == 1


def test_spot_sell_milestones_keep_scope_and_record_ws_evidence_before_http(monkeypatch):
    now, records = [10_000_000_000], []
    tracer = EngineDiagnostics(clock=lambda: now[0], emit=records.append)
    tracer._started, tracer.loop_thread_id = True, threading.get_ident()
    monkeypatch.setattr(diagnostic, '_ACTIVE', tracer)
    config = dict(type='position_executor', connector_name='okx', use_configured_entry_price=True,
                  mm_session_id='private-session', mm_generation=1, controller_id='private-controller',
                  trading_pair='BTC-USDT', level_id='sell_0')
    order = SimpleNamespace(client_order_id='private-replacement', exchange_order_id='private-native-id',
                            amount=1, executed_amount_base=0)
    request = SimpleNamespace(throttler_limit_id='/api/v5/trade/order', method=RESTMethod.POST, is_auth_required=True,
                              data=json.dumps(dict(clOrdId=order.client_order_id, side='sell', ordType='post_only')))
    executor = SimpleNamespace(config=config, _completed_entry_fill_timestamp=lambda: 1)

    diagnostic.observe_spot_quote_fill(executor, 'private-filled')
    diagnostic.observe_spot_quote_open(SimpleNamespace(name='okx'), order)  # Unobserved transport.
    diagnostic.observe_spot_quote_handoff(config, 'account_wait_at_ns', 'different-order')
    now[0] += 10_000_000
    diagnostic.observe_spot_quote_handoff(dict(config, mm_generation=2), 'first_proposal_at_ns')
    with gates.session_order_scope('private-session', 2, executor=dict(config, mm_generation=2)):
        unrelated = diagnostic.observe_spot_quote_dispatch(request)
    assert unrelated[1]['replaces'] is None
    diagnostic.observe_spot_quote_handoff(config, 'first_proposal_at_ns')
    order.client_order_id = 'private-same-level'
    request.data = json.dumps(dict(clOrdId=order.client_order_id, side='sell', ordType='post_only'))
    with gates.session_order_scope('private-session', 1, executor=config):
        dispatched = diagnostic.observe_spot_quote_dispatch(request)

    assert not records
    now[0] += 12_000_000
    diagnostic.observe_spot_quote_open(SimpleNamespace(name='okx_perpetual'), order)
    diagnostic.observe_spot_quote_open(SimpleNamespace(name='okx'), SimpleNamespace(**{**vars(order), 'executed_amount_base': 1}))
    diagnostic.observe_spot_quote_open(SimpleNamespace(name='okx'), order)
    diagnostic.observe_spot_quote_open(SimpleNamespace(name='okx'), order)
    now[0] += 15_000_000
    diagnostic.observe_spot_quote_response(dispatched)
    tracer._beat_ns = now[0]
    tracer.watch_once()

    batch, = records
    fill, other_send, send, opened, response = batch['completed']
    assert batch['dropped_since_previous'] == 0
    assert other_send['lane'] != fill['lane'] == send['lane'] == opened['lane'] == response['lane']
    assert send['replaces'] == opened['replaces'] == response['replaces'] == fill['order']
    assert send['order'] == opened['order'] == response['order']
    assert opened['at_ns'] - send['at_ns'] == 12_000_000
    assert response['at_ns'] > opened['at_ns']
    assert opened['fill_at_ns'] == fill['at_ns']
    assert opened['sent_at_ns'] == send['at_ns']
    assert opened['http_response_at_ns'] is None
    assert opened['first_proposal_at_ns'] == opened['sent_at_ns']
    assert 'account_wait_at_ns' not in opened
    assert response['fill_at_ns'] == fill['at_ns']
    assert response['sent_at_ns'] == send['at_ns']
    assert 'private-' not in json.dumps(batch)


@pytest.mark.parametrize('side', ['buy', 'sell'])
def test_stopped_profile_retires_its_wait_without_crediting_the_next_open(monkeypatch, side):
    now, records = [10_000_000_000], []
    tracer = EngineDiagnostics(clock=lambda: now[0], emit=records.append)
    monkeypatch.setattr(diagnostic, '_ACTIVE', tracer)
    config = SimpleNamespace(id='controller', connector_name='okx', runtime_config_managed=True,
                             mm_session_id='session', trading_pair='LIFE-USDT', mm_generation=1)
    scope = ('session', 'controller', 'LIFE-USDT', 1)
    following = (*scope[:3], 2)
    fill = f'quote.{side}_fill'
    tracer.record_quote_marker(fill, 'last-fill', lane='old', controller=scope)
    tracer.record_quote_marker(fill, 'other-fill', lane='new', controller=following)
    now[0] += 42_000_000
    diagnostic.observe_spot_quote_controller(config, 'stop')
    diagnostic.observe_spot_quote_controller(config, 'stop')
    # The recorder may surface a completion only after controller teardown.
    tracer.record_quote_marker(fill, 'late-fill', lane='other-old', controller=scope)
    tracer.record_quote_marker(f'quote.{side}_send', 'replacement', lane='new')
    now[0] += 100_000_000
    opened = tracer.record_quote_marker(f'quote.{side}_open', 'replacement')
    assert opened['replaces'] == 'other-fill'
    now[0] += 95_000_000_000
    tracer._publish_slow_quotes(now[0])
    assert not records
    counts = tracer.snapshot()['quote_replacement'][side]
    assert counts['completed'] == counts['retired'] == 1
    assert counts['expired'] == 0
    # A same-generation restart must observe new fills again.
    diagnostic.observe_spot_quote_controller(config, 'start')
    tracer.record_quote_marker(fill, 'restart-fill', lane='old', controller=scope)
    assert tracer._quote_fills['old'][0] == 'restart-fill'


def test_replacement_warning_percentiles_include_fast_opens_on_the_same_side():
    now, records = [100_000_000_000], []
    tracer = EngineDiagnostics(clock=lambda: now[0], emit=records.append)
    for i in range(20):
        tracer.record_quote_marker('quote.buy_fill', f'fill-{i}', lane='bid')
        tracer.record_quote_marker('quote.buy_send', f'order-{i}', lane='bid')
        now[0] += 100_000_000 if i < 19 else 6_000_000_000
        tracer.record_quote_marker('quote.buy_open', f'order-{i}')
    tracer._publish_slow_quotes(now[0])
    warning, = records
    assert len(warning['replacements']) == 1
    summary = warning['quote_replacement']
    assert summary['buy']['samples'] == 20 and summary['sell']['samples'] == 0
    assert summary['buy']['p95_ms'] == 100 and summary['buy']['p99_ms'] == 6000


def test_quote_milestones_bound_pending_state_and_do_not_link_stale_fills():
    now = [10_000_000_000]
    tracer = EngineDiagnostics(clock=lambda: now[0])
    tracer.record_quote_marker('quote.sell_fill', 'old-fill', lane='stale-lane')
    now[0] += 121_000_000_000
    assert tracer.record_quote_marker('quote.sell_send', 'new-order', lane='stale-lane')['replaces'] is None
    for index in range(80):
        lane = f'lane-{index}'
        tracer.record_quote_marker('quote.sell_fill', f'fill-{index}', lane=lane)
        tracer.record_quote_handoff(lane, 'first_proposal_at_ns', None, executor=f'executor-{index}')
        tracer.record_quote_marker('quote.sell_send', f'order-{index}', lane=lane)
    assert len(tracer._quote_fills) == len(tracer._quote_sends) == len(tracer.snapshot()['submission_recent']) == 64
    assert len(tracer._quote_attempts) == len(tracer._recent_quote_fills) == 64
    assert tracer.record_quote_marker('quote.sell_open', 'order-0') is None
    assert tracer.record_quote_marker('quote.sell_open', 'order-79')['replaces'] == 'fill-79'


def test_quote_trace_resumes_controller_observations_after_a_rejection():
    now, records = [10_000_000_000], []
    tracer = EngineDiagnostics(clock=lambda: now[0], emit=records.append)
    tracer._started = True
    tracer.record_quote_marker('quote.buy_fill', 'filled', lane='level', controller='controller')
    tracer.record_quote_handoff('level', 'release_report_at_ns', 'filled')
    tracer.record_quote_controller('controller', 'wait', lane='level', reason='session_not_admitted')
    now[0] += 1_000_000_000
    tracer.record_quote_handoff('level', 'first_proposal_at_ns', None, executor='first')
    first_proposal = now[0]
    tracer.record_quote_attempt('first', 'submitted', 'rejected')
    tracer.record_quote_controller('controller', 'wait', lane='level', reason='before_rejection')
    tracer.record_quote_attempt('first', 'rejected', 'rejected', reason='QuoteRefreshRequired')
    rejected_at = now[0]

    now[0] += 1_000_000_000
    tracer.record_quote_controller('controller', 'wait', lane='level', reason='executor_retiring')
    now[0] += 1_000_000_000
    tracer.record_quote_controller('controller', 'wait', lane='level', reason='allocation_budget_exhausted')
    now[0] += 3_000_000_000
    tracer.record_quote_controller('controller', 'cycle')
    tracer.record_quote_controller('controller', 'evaluate')
    tracer.record_quote_controller('controller', 'wait', lane='level', reason='allocation_budget_exhausted')
    tracer._beat_ns = now[0]
    tracer.watch_once()
    pending, = [row['pending'][0] for row in records if row['event'] == 'spot_buy_replacement_slow']
    assert pending['waiting_for'] == 'reproposal'
    assert pending['retry_pending_at_ns'] == rejected_at
    assert pending['retry_last_cycle_at_ns'] == pending['retry_last_evaluation_at_ns'] == now[0]
    assert [row['reason_code'] for row in pending['retry_waits']] == ['rejected', 'executor_retiring', 'allocation_budget_exhausted']
    assert pending['retry_waits'][-1]['last_observed_at_ns'] == now[0]

    now[0] += 1_000_000_000
    tracer.record_quote_handoff('level', 'first_proposal_at_ns', None, executor='second')
    tracer.record_quote_attempt('second', 'submitted', 'replacement')
    tracer.record_quote_controller('controller', 'wait', lane='level', reason='after_reproposal')
    tracer.record_quote_marker('quote.buy_send', 'replacement', lane='level', executor='second')
    now[0] += 100_000_000
    opened = tracer.record_quote_marker('quote.buy_open', 'replacement')
    assert opened['first_proposal_at_ns'] == first_proposal
    assert [row['reason_code'] for row in opened['proposal_waits']] == ['session_not_admitted', 'proposed']
    assert [row['reason_code'] for row in opened['retry_waits']] == [
        'rejected', 'executor_retiring', 'allocation_budget_exhausted', 'proposed',
    ]
    assert opened['retry_waits'][-1]['at_ns'] == opened['replacement_proposal_at_ns']
    assert 'retry_pending_at_ns' not in opened
    assert len(pending['retry_waits']) == 3


@pytest.mark.parametrize('side', ['buy', 'sell'])
def test_retry_records_rejected_attempt_and_cycle_gaps_without_reusing_submission(side):
    now = [10]
    tracer = EngineDiagnostics(clock=lambda: now[0])
    tracer.record_quote_marker(f'quote.{side}_fill', 'filled', lane='level', controller='controller')
    now[0] = 20
    tracer.record_quote_handoff('level', 'first_proposal_at_ns', None, executor='first')
    now[0] = 30
    tracer.record_quote_attempt('first', 'submitted', 'one')
    now[0] = 50
    tracer.record_quote_attempt('first', 'rejected', 'one')
    now[0] = 60
    tracer.record_quote_attempt('first', 'submitted', 'two')
    now[0] = 65
    tracer.record_quote_attempt('first', 'rejected', 'one')  # Late duplicate.
    now[0] = 70
    tracer.record_quote_attempt('first', 'rejected', 'two')
    for tick in (80, 110, 120):
        now[0] = tick
        tracer.record_quote_controller('controller', 'cycle')
        tracer.record_quote_controller('controller', 'wait', lane='level', reason='level_price_occupied')
    now[0] = 140
    tracer.record_quote_handoff('level', 'first_proposal_at_ns', None, executor='second')
    tracer.record_quote_attempt('second', 'submitted', 'three')
    tracer.record_quote_marker(f'quote.{side}_send', 'three', lane='level', executor='second')
    now[0] = 150
    opened = tracer.record_quote_marker(f'quote.{side}_open', 'three')
    first, second = [w for w in opened['retry_waits'] if w['reason_code'] == 'rejected']
    assert (first['proposal_at_ns'], first['submitted_at_ns'], first['at_ns']) == (20, 30, 50)
    assert 'proposal_at_ns' not in second
    assert (second['submitted_at_ns'], second['at_ns']) == (60, 70)
    assert opened['retry_first_cycle_at_ns'] == 80
    assert opened['retry_last_cycle_at_ns'] == 120
    assert opened['max_retry_cycle_gap_ms'] == 30 / 1e6


@pytest.mark.parametrize('next_attempt', ['reproposal', 'resubmission', 'overlapping_proposal'])
def test_quote_trace_reports_dispatch_for_the_new_attempt_after_a_prior_send(next_attempt):
    now, records = [10_000_000_000], []
    tracer = EngineDiagnostics(clock=lambda: now[0], emit=records.append)
    tracer._started = True
    tracer.record_quote_marker('quote.sell_fill', 'filled', lane='level', controller='controller')
    tracer.record_quote_handoff('level', 'first_proposal_at_ns', None, executor='first')
    tracer.record_quote_attempt('first', 'submitted', 'old-order')
    tracer.record_quote_marker('quote.sell_send', 'old-order', lane='level', executor='first')
    now[0] += 1_000_000_000
    if next_attempt == 'overlapping_proposal':
        tracer.record_quote_handoff('level', 'first_proposal_at_ns', None, executor='second')
    tracer.record_quote_attempt('first', 'rejected', 'old-order')
    now[0] += 1_000_000_000
    if next_attempt == 'reproposal':
        tracer.record_quote_handoff('level', 'first_proposal_at_ns', None, executor='second')
    elif next_attempt == 'resubmission':
        tracer.record_quote_attempt('first', 'submitted', 'new-order')
    tracer.record_quote_attempt('first', 'rejected', 'old-order')  # A duplicate for the old attempt.
    now[0] += 5_000_000_000
    tracer._beat_ns = now[0]
    tracer.watch_once()
    pending, = [row['pending'][0] for row in records if row['event'] == 'spot_sell_replacement_slow']
    assert pending['waiting_for'] == 'dispatch'
    assert 'retry_pending_at_ns' not in pending
    expected = {'reproposal': ['rejected', 'proposed'], 'resubmission': ['rejected', 'resubmitted'], 'overlapping_proposal': []}
    assert [row['reason_code'] for row in pending.get('retry_waits', ())] == expected[next_attempt]


@pytest.mark.parametrize('reprice', [False, True])
@pytest.mark.parametrize('slow', [False, True])
def test_spot_sell_warning_joins_executor_stages_and_keeps_only_slow_replacements(monkeypatch, reprice, slow):
    now, records = [10_000_000_000], []
    tracer = EngineDiagnostics(clock=lambda: now[0], emit=records.append)
    tracer._started, tracer.loop_thread_id = True, threading.get_ident()
    monkeypatch.setattr(diagnostic, '_ACTIVE', tracer)
    config = dict(id='private-first', type='position_executor', connector_name='okx', use_configured_entry_price=True,
                  mm_session_id='private-session', mm_generation=1, controller_id='private-controller',
                  trading_pair='BTC-USDT', level_id='sell_0')
    executor = SimpleNamespace(config=config, _completed_entry_fill_timestamp=lambda: 1)
    diagnostic.observe_spot_quote_fill(executor, 'private-original')
    diagnostic.observe_spot_quote_handoff(config, 'first_proposal_at_ns')
    first_proposal = now[0]
    if reprice:
        now[0] += 1_000_000
        diagnostic.observe_spot_quote_executor(config, 'created')
        with gates.session_order_scope('private-session', 1, executor=config):
            diagnostic.observe_spot_quote_submit('private-rejected-order')
        diagnostic.observe_spot_quote_executor(config, 'rejected', 'private-rejected-order', reason='QuoteRefreshRequired')
        now[0] += 1_400_000_000 if slow else 40_000_000
        config = dict(config, id='private-replacement')
        diagnostic.observe_spot_quote_handoff(config, 'first_proposal_at_ns')
    proposal = now[0]
    now[0] += 1_300_000_000 if slow and not reprice else 3_000_000
    diagnostic.observe_spot_quote_executor(config, 'created')
    order = SimpleNamespace(client_order_id='private-worked', exchange_order_id='private-native',
                            amount=1, executed_amount_base=0)
    request = SimpleNamespace(throttler_limit_id='/api/v5/trade/order', method=RESTMethod.POST, is_auth_required=True,
                              data=json.dumps(dict(clOrdId=order.client_order_id, side='sell', ordType='post_only')))
    with gates.session_order_scope('private-session', 1, executor=config):
        diagnostic.observe_spot_quote_submit(order.client_order_id)
        submitted = now[0]
        diagnostic.observe_spot_quote_dispatch(request)
    now[0] += 40_000_000
    diagnostic.observe_spot_quote_open(SimpleNamespace(name='okx'), order)
    for _ in range(65):
        with tracer.span('order.intent', order='private-other-order'):
            pass

    assert not records
    tracer._beat_ns = now[0]
    tracer.watch_once()
    tracer.watch_once()
    warnings = [row for row in records if row['event'] == 'spot_sell_replacement_slow']
    assert len(warnings) == int(slow)
    if slow:
        warning, = warnings
        case, = warning['replacements']
        assert case['first_proposal_at_ns'] == first_proposal
        assert case['replacement_proposal_at_ns'] == proposal
        assert case['replacement_created_at_ns'] == submitted
        assert case['replacement_submit_at_ns'] == submitted
        assert case['first_proposal_executor'] == diagnostic._identity('private-first')
        assert case['replacement_executor'] == diagnostic._identity(config['id'])
        assert case['proposal_count'] == case['submit_count'] == 1 + int(reprice)
        if reprice:
            assert case['last_rejection']['reason_code'] == 'quote_refresh_required'
            assert case['last_rejection']['executor'] == case['first_proposal_executor']
        else:
            assert 'last_rejection' not in case
        assert 'private-' not in json.dumps(warning)


@pytest.mark.parametrize('side', ['buy', 'sell'])
def test_slow_replacement_warnings_batch_and_bound_retention(side):
    now, records = [10_000_000_000], []
    tracer = EngineDiagnostics(clock=lambda: now[0], emit=records.append)
    tracer._started = True

    def replace(index):
        lane, executor, order = f'lane-{index}', f'candidate-{index}', f'quote-{index}'
        original = f'filled-{index}'
        tracer.record_quote_marker(f'quote.{side}_fill', original, lane=lane)
        if side == 'buy':
            for reason in ('spot_outflow_limit', None) * 3:
                tracer.record_spot_buy_outflow(lane, reason, used=60, cap=100, required=50)
        tracer.record_quote_handoff(lane, 'first_proposal_at_ns', None, executor=executor)
        now[0] += 1_000_000_000
        tracer.record_quote_attempt(executor, 'submitted', order)
        tracer.record_quote_marker(f'quote.{side}_send', order, lane=lane, executor=executor)
        tracer.record_quote_marker(f'quote.{side}_open', order)

    def warnings():
        tracer._beat_ns = now[0]
        tracer.watch_once()
        return [row for row in records if row['event'] == f'spot_{side}_replacement_slow']

    replace(0)
    first, = warnings()
    for index in range(1, 11):
        replace(index)
    assert warnings() == [first]
    now[0] = first['at_ns'] + 30_000_000_000
    _, next_batch = warnings()
    assert next_batch['dropped'] == 2
    assert [row['order'] for row in next_batch['replacements']] == [f'quote-{i}' for i in range(3, 11)]
    if side == 'buy':
        assert all(len(row['outflow_preview']) == 4 and row['outflow_preview_dropped'] == 2
                   for row in next_batch['replacements'])


def test_large_replacement_and_pending_traces_are_both_delivered_within_log_limit():
    records = []
    tracer = EngineDiagnostics(emit=records.append)
    waits = [dict(at_ns=10**15 + i, last_observed_at_ns=10**15 + i, reason_code='insufficient_base_balance')
             for i in range(4)]
    outflow = [dict(at_ns=10**15 + i, reason_code='spot_outflow_limit', remaining_quote='1.' + '0' * 45,
                    required_quote='100.' + '0' * 43) for i in range(4)]
    samples = [dict(order=f'order-{i}', fill_at_ns=10**15, release_report_at_ns=10**15 + 1,
                    first_controller_cycle_at_ns=10**15 + 2, last_controller_cycle_at_ns=10**15 + 3,
                    first_proposal_evaluation_at_ns=10**15 + 4, last_proposal_evaluation_at_ns=10**15 + 5,
                    max_controller_cycle_gap_ms=2000, proposal_waits=waits, outflow_preview=outflow,
                    last_proposal_at_ns=10**15 + 6, last_proposal_executor='a' * 16, last_submit_at_ns=10**15 + 7,
                    retry_last_cycle_at_ns=10**15 + 8, retry_last_evaluation_at_ns=10**15 + 9, retry_waits=waits)
               for i in range(8)]
    payload = dict(event='spot_buy_replacement_slow', replacements=samples, pending=samples, pending_count=24, dropped=3)
    assert len(json.dumps(payload).encode()) > 24000
    assert tracer._deliver(payload)
    completed, pending = records
    assert completed['replacements'] == pending['pending'] == samples
    assert not completed['pending'] and not pending['replacements']
    assert completed['dropped'] == 3 and pending['pending_count'] == 24
    assert max(len(json.dumps(record).encode()) for record in records) <= 24000


@pytest.mark.parametrize('side', ['buy', 'sell'])
@pytest.mark.parametrize('waiting_at', ['proposal', 'open'])
def test_spot_replacement_reports_an_unfinished_gap_and_then_end_to_end_time(monkeypatch, side, waiting_at):
    now, records = [10_000_000_000], []
    tracer = EngineDiagnostics(clock=lambda: now[0], emit=records.append)
    tracer._started = True
    monkeypatch.setattr(diagnostic, '_ACTIVE', tracer)
    config = dict(type='position_executor', connector_name='okx', use_configured_entry_price=True,
                  id='candidate', mm_session_id='session', mm_generation=1, controller_id='controller',
                  trading_pair='BTC-USDT', level_id=f'{side}_0')
    executor = SimpleNamespace(config=config, _completed_entry_fill_timestamp=lambda: 1)
    order = SimpleNamespace(client_order_id='replacement', exchange_order_id='native', current_state=OrderState.OPEN,
                            trade_type=TradeType[side.upper()], amount=1, executed_amount_base=0,
                            build_order_created_message=lambda: 'order created')
    request = SimpleNamespace(throttler_limit_id='/api/v5/trade/order', method=RESTMethod.POST, is_auth_required=True,
                              data=json.dumps(dict(clOrdId=order.client_order_id, side=side, ordType='post_only')))

    def dispatch():
        diagnostic.observe_spot_quote_handoff(config, 'first_proposal_at_ns')
        with gates.session_order_scope('session', 1, executor=config):
            assert diagnostic.observe_spot_quote_dispatch(request) is not None

    def publish():
        tracer._beat_ns = now[0]
        tracer.watch_once()
        return [r for r in records if r['event'] == f'spot_{side}_replacement_slow']

    diagnostic.observe_spot_quote_fill(executor, 'filled')
    if waiting_at == 'open':
        dispatch()
    now[0] += 6_000_000_000
    pending, = publish()
    item, = pending['pending']
    assert item['waiting_for'] == waiting_at and item['age_ms'] == 6000
    assert not pending['replacements']
    if waiting_at == 'proposal':
        dispatch()
    ClientOrderTracker(SimpleNamespace(name='okx'))._note_creation(order)
    now[0] += 30_000_000_000
    _, completed = publish()
    sample, = completed['replacements']
    assert completed['pending'] == []
    assert sample['fill_to_open_ms'] == 6000
    summary = tracer.snapshot()['quote_replacement'][side]
    assert summary['completed'] == summary['samples'] == 1 and summary['max_ms'] == 6000
    assert pending['quote_replacement'][side]['samples'] == 0
    assert completed['quote_replacement'] == tracer.snapshot()['quote_replacement']


@pytest.mark.parametrize('continued_evaluation,release_ms,policy_wait', [
    (False, 200, False), (True, 200, True), (True, 1500, False),
])
def test_outflow_limit_reports_policy_wait_only_with_prompt_and_recent_evaluation(continued_evaluation, release_ms, policy_wait):
    now, records = [10_000_000_000], []
    tracer = EngineDiagnostics(clock=lambda: now[0], emit=records.append)
    tracer._started = True
    tracer.record_quote_marker('quote.buy_fill', 'order', lane='level', controller='controller')
    now[0] += release_ms * 1_000_000
    tracer.record_quote_handoff('level', 'release_report_at_ns', 'order')
    tracer.record_spot_buy_outflow('level', 'spot_outflow_limit', used=492, cap=500, required=32)
    tracer.record_quote_controller('controller', 'wait', lane='level', reason='spot_outflow_limit')
    now[0] += 6_000_000_000
    if continued_evaluation:
        tracer.record_quote_controller('controller', 'wait', lane='level', reason='spot_outflow_limit')
    tracer._beat_ns = now[0]
    tracer.watch_once()
    warnings = [row for row in records if row['event'] == 'spot_buy_replacement_slow']
    blocked = [row for row in records if row['event'] == 'spot_buy_replacement_blocked']
    if policy_wait:
        assert not warnings
        event, = blocked
        sample, = event['pending']
        assert sample['outflow_preview'][-1]['reason_code'] == 'spot_outflow_limit'
        assert sample['waiting_for'] == 'proposal'
        now[0] += 6_000_000_000
        tracer._beat_ns = now[0]
        tracer.watch_once()
        assert len([row for row in records if row['event'] == 'spot_buy_replacement_slow']) == 1
    else:
        assert not blocked and len(warnings) == 1


def test_eight_order_burst_retains_all_five_phases_before_next_batch():
    now, records = [10_000_000_000], []
    tracer = EngineDiagnostics(clock=lambda: now[0], emit=records.append)
    tracer._started, tracer.loop_thread_id = True, threading.get_ident()
    for index in range(8):
        for operation in ('order.submit', 'order.admission', 'order.intent', 'order.place', 'order.created'):
            with tracer.span(operation, order='private-burst-' + str(index)):
                pass
    tracer._beat_ns = now[0]
    tracer.watch_once()
    batch = next(row for row in records if row['event'] == 'order_submission_stages')
    assert len(batch['completed']) == 40 and batch['dropped_since_previous'] == 0
    assert len(json.dumps(batch).encode()) <= 24000


def test_submission_batch_reports_bounded_loss_and_keeps_late_finishing_parent():
    now, records = [10_000_000_000], []
    tracer = EngineDiagnostics(clock=lambda: now[0], emit=records.append)
    tracer._started, tracer.loop_thread_id = True, threading.get_ident()
    parent = tracer.begin('order.submit', order='private-parent')
    for _ in range(270):
        with tracer.span('order.created', order='private-child'):
            pass
    tracer._beat_ns = now[0]
    tracer.watch_once()
    first = next(r for r in records if r['event'] == 'order_submission_stages')
    batches = [r for r in records if r['event'] == 'order_submission_stages']
    assert first['dropped_since_previous'] == 14
    assert sum(row['dropped_since_previous'] for row in batches) == 14
    assert [s['completion_sequence'] for row in batches for s in row['completed']] == list(range(15, 271))
    assert len(tracer.snapshot()['submission_recent']) == 64
    now[0] += 2_000_000_000
    tracer.finish(parent)
    tracer._beat_ns = now[0]
    tracer.watch_once()
    second = [r for r in records if r['event'] == 'order_submission_stages'][-1]
    assert [s['id'] for s in second['completed']] == [parent['id']]
    assert second['dropped_since_previous'] == 0
    assert 'private-' not in json.dumps(records)


@pytest.mark.asyncio
async def test_real_watchdog_delivers_submission_batch_off_loop_without_holding_lock():
    emitted = []

    def emit(payload):
        assert tracer.lock.acquire(blocking=False)
        tracer.lock.release()
        emitted.append((threading.get_ident(), payload))

    tracer = EngineDiagnostics(emit=emit)
    assert await tracer.start()
    try:
        with tracer.span('order.intent', order='private-native'):
            pass
        async with asyncio.timeout(3):
            while not any(row['event'] == 'order_submission_stages' for _, row in emitted):
                await asyncio.sleep(.01)
        assert all(identity != tracer.loop_thread_id for identity, _ in emitted)
        assert not tracer.sink_errors
    finally:
        await tracer.close()


@pytest.mark.asyncio
async def test_native_admission_and_place_are_separate_and_place_does_not_confirm_creation(monkeypatch):
    now = [10_000_000_000]
    tracer = EngineDiagnostics(clock=lambda: now[0], emit=lambda _: None)
    monkeypatch.setattr(diagnostic, '_ACTIVE', tracer)
    owner = BotOwnership(None, 'test')
    monkeypatch.setattr(gates, 'postgres_requested', lambda: True)
    monkeypatch.setattr(gates, '_guard', owner)
    owner.before_order = Mock()
    order = SimpleNamespace(client_order_id='private-native', trading_pair='BTC-USDT', amount=1,
                            trade_type=TradeType.BUY, order_type=OrderType.LIMIT_MAKER, price=100)
    await owner.submission_admission.acquire()
    task = asyncio.create_task(owner.admit_order(None, order))
    await asyncio.sleep(0)
    now[0] += 125_000_000
    owner.submission_admission.release()
    await task

    async def place(**kwargs):
        now[0] += 40_000_000
        return '123', 12

    actor = SimpleNamespace(_place_order=place, _order_tracker=Mock(), uses_exchange_ack_timestamp=False)
    assert await ExchangePyBase._place_order_and_process_update(actor, order) == '123'
    spans = tracer.snapshot()['submission_recent']
    assert [(r['operation'], r['duration_ms']) for r in spans] == [
        ('order.admission', 125), ('order.place', 40)]
    actor._order_tracker.process_order_update.assert_called_once()
    assert 'order.created' not in tracer.snapshot()['operations']
    assert not owner.submission_admission.locked()


@pytest.mark.asyncio
async def test_cancelled_native_admission_keeps_original_cancellation_and_never_calls_writer(monkeypatch):
    tracer = EngineDiagnostics(emit=lambda _: None)
    monkeypatch.setattr(diagnostic, '_ACTIVE', tracer)
    owner = BotOwnership(None, 'test')
    monkeypatch.setattr(gates, 'postgres_requested', lambda: True)
    monkeypatch.setattr(gates, '_guard', owner)
    owner.before_order = Mock()
    await owner.submission_admission.acquire()
    task = asyncio.create_task(owner.admit_order(None, SimpleNamespace(client_order_id='private-cancel')))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    owner.submission_admission.release()
    await asyncio.sleep(0)
    owner.before_order.assert_not_called()
    assert not owner.submission_tasks and not tracer.snapshot()['active']
    assert tracer.snapshot()['operations']['order.admission']['errors'] == 1


def test_suppressed_warning_keeps_an_info_stack_sample_after_five_seconds():
    now, records = [10_000_000_000], []
    tracer = EngineDiagnostics(clock=lambda: now[0], emit=records.append)
    tracer._started, tracer.loop_thread_id, tracer._beat_ns = True, threading.get_ident(), now[0] - 300_000_000
    tracer.watch_once()
    tracer._beat_ns = now[0]
    tracer.watch_once()
    now[0] += 6_000_000_000
    tracer._beat_ns = now[0] - 300_000_000
    tracer.watch_once()
    samples = [r for r in records if r['event'] == 'engine_loop_sample']
    assert len(samples) == 1 and samples[0]['stacks']
    tracer.watch_once()
    assert len([r for r in records if r['event'] == 'engine_loop_sample']) == 1
    tracer._beat_ns = now[0]
    tracer.watch_once()
    assert sum(r['event'] == 'engine_loop_stall' for r in records) == 1
    assert sum(r['event'] == 'engine_loop_sample_recovered' for r in records) == 1


def test_new_observations_are_info_and_sink_failure_does_not_lose_retryable_batch(caplog):
    import logging

    from hummingbot.logger.service_logging import ServiceFormatter

    with caplog.at_level(logging.INFO):
        for event in ('order_submission_stages', 'engine_loop_sample', 'engine_loop_sample_recovered'):
            EngineDiagnostics._log(dict(event=event))
    rows = [json.loads(ServiceFormatter('json', {}).format(r)) for r in caplog.records]
    assert rows and all(r['severity'] == 'INFO' for r in rows)
    emitted = []

    def fail(_):
        raise OSError('never-export-sink-error')

    now = [10_000_000_000]
    tracer = EngineDiagnostics(clock=lambda: now[0], emit=fail)
    tracer._started, tracer.loop_thread_id = True, threading.get_ident()
    with tracer.span('order.submit', order='private'):
        pass
    tracer._beat_ns = now[0]
    tracer.watch_once()
    tracer.emit = emitted.append
    now[0] += 2_000_000_000
    tracer._beat_ns = now[0]
    tracer.watch_once()
    assert any(r['event'] == 'order_submission_stages' and r['completed'] for r in emitted)
    assert tracer.sink_errors


def test_slow_submit_keeps_stage_times_even_when_each_child_is_fast(monkeypatch):
    now = [1_000_000_000]
    tracer = EngineDiagnostics(clock=lambda: now[0])
    monkeypatch.setattr(diagnostic, '_ACTIVE', tracer)
    with tracer.span('order.submit', order='fixture'):
        with tracer.span('order.admission', order='fixture'):
            with diagnostic.submission_timing('entry_pacing_ms'):
                now[0] += 100_000_000
            with diagnostic.submission_timing('admission_wallet_wait_ms'):
                now[0] += 200_000_000
        with tracer.span('order.place', order='fixture'):
            with diagnostic.submission_timing('final_slot_wait_ms'):
                now[0] += 450_000_000
            with diagnostic.submission_timing('transport_receipt_ms'):
                now[0] += 400_000_000
    slow, = [r for r in tracer.snapshot()['submission_recent'] if r['operation'] == 'order.submit']
    assert slow['operation'] == 'order.submit'
    assert slow['entry_pacing_ms'] == 100
    assert slow['admission_wallet_wait_ms'] == 200
    assert slow['placement_ms'] == 850
    assert slow['final_slot_wait_ms'] == 450
    assert slow['transport_receipt_ms'] == 400


@pytest.mark.asyncio
async def test_throttle_wait_is_separate_from_final_check_on_refusal(monkeypatch):
    from hummingbot.core.api_throttler.async_throttler import AsyncThrottler
    from hummingbot.core.api_throttler.data_types import RateLimit
    from hummingbot.core.web_assistant.rest_assistant import RESTAssistant

    now = [1_000_000_000]
    tracer = EngineDiagnostics(clock=lambda: now[0])
    monkeypatch.setattr(diagnostic, '_ACTIVE', tracer)
    path = '/api/v5/trade/order'
    throttle = AsyncThrottler([RateLimit(path, 1, 2)])
    rest = RESTAssistant(Mock(), throttle)

    async def deny(request):
        now[0] += 35_000_000
        raise gates.MarketDataOrderWait('executor_stopping')

    monkeypatch.setattr(gates, 'before_rest', deny)
    with tracer.span('order.place', order='fixture'):
        async with throttle._lock:
            pending = asyncio.create_task(rest.execute_request(
                'https://example.invalid' + path, path, method=RESTMethod.POST, data={}, is_auth_required=True))
            await asyncio.sleep(0)
            now[0] += 2_000_000_000
        with pytest.raises(gates.MarketDataOrderWait):
            await pending
    phase, = tracer.snapshot()['submission_recent']
    assert phase['throttle_wait_ms'] == 2000
    assert phase['final_authority_ms'] == 35
    assert 'wire_headers_ms' not in phase
    assert not throttle._task_logs


@pytest.mark.asyncio
async def test_managed_spot_trace_links_only_the_committed_fill_and_actual_request(monkeypatch):
    from hummingbot.core.web_assistant.connections.connections_factory import _order_trace

    now = [10_000_000_000]
    tracer = EngineDiagnostics(clock=lambda: now[0])
    monkeypatch.setattr(diagnostic, '_ACTIVE', tracer)
    config = dict(id='private-executor', type='position_executor', connector_name='okx',
                  use_configured_entry_price=True, mm_session_id='private-session', mm_generation=1,
                  controller_id='private-controller', trading_pair='BTC-USDT', level_id='buy_0')
    executor = SimpleNamespace(config=config, _completed_entry_fill_timestamp=lambda: 1)
    receipt = diagnostic.spot_observation_start()
    now[0] += 20
    diagnostic.observe_committed_spot_fill('private-filled', receipt)
    now[0] += 12
    diagnostic.observe_spot_quote_fill(executor, 'private-filled')
    diagnostic.observe_spot_quote_handoff(config, 'first_proposal_at_ns')
    order = SimpleNamespace(client_order_id='private-order', exchange_order_id='private-native',
                            amount=1, executed_amount_base=0)
    request = SimpleNamespace(throttler_limit_id='/api/v5/trade/order', method=RESTMethod.POST, is_auth_required=True,
                              data=json.dumps(dict(clOrdId=order.client_order_id, side='buy', ordType='post_only')))
    with gates.session_order_scope('private-session', 1, executor=config):
        diagnostic.observe_spot_quote_submit(order.client_order_id)
        now[0] += 10
        diagnostic.observe_spot_intent(order)
        now[0] += 10
        dispatch = diagnostic.observe_spot_quote_dispatch(request)
    trace = _order_trace()
    headers = trace.on_request_headers_sent[0]
    with diagnostic.spot_transport_scope(dispatch):
        now[0] += 15
        await asyncio.create_task(headers(None, SimpleNamespace(), None))
    now[0] += 12
    await headers(None, SimpleNamespace(), None)
    ack = diagnostic.spot_observation_start()
    now[0] += 8
    diagnostic.observe_spot_quote_open(SimpleNamespace(name='okx'), order, acknowledged=ack)
    opened = tracer.snapshot()['submission_recent'][-1]
    assert 'private-' not in json.dumps(opened)
    assert opened['fill_received_at_ns'] == 10_000_000_000
    assert opened['fill_committed_at_ns'] == 10_000_000_020
    assert opened['fill_at_ns'] == 10_000_000_032
    assert opened['intent_committed_at_ns'] == 10_000_000_042
    assert opened['sent_at_ns'] == 10_000_000_052
    assert opened['headers_sent_at_ns'] == 10_000_000_067
    assert opened['ack_observed_at_ns'] == 10_000_000_079
    assert opened['durable_open_at_ns'] == 10_000_000_087
    assert opened['fill_to_open_ms'] == 55 / 1e6  # Existing alert clock remains unchanged.
    assert not tracer._committed_fills


def test_fill_receipt_never_crosses_a_diagnostic_restart_or_retention_bound(monkeypatch):
    tracer = EngineDiagnostics(clock=lambda: 1)
    monkeypatch.setattr(diagnostic, '_ACTIVE', tracer)
    receipt = diagnostic.spot_observation_start()
    new = EngineDiagnostics(clock=lambda: 2)
    monkeypatch.setattr(diagnostic, '_ACTIVE', new)
    diagnostic.observe_committed_spot_fill('private-order', receipt)
    assert not new._committed_fills
    for i in range(100):
        diagnostic.observe_committed_spot_fill(str(i), diagnostic.spot_observation_start())
    assert len(new._committed_fills) == diagnostic._QUOTE_LIMIT
    assert diagnostic._identity('0') not in new._committed_fills


def test_initial_ladder_measures_the_exact_attempt_without_inventing_a_replacement():
    now = [100]
    tracer = EngineDiagnostics(clock=lambda: now[0])
    tracer.record_quote_handoff('lane', 'first_proposal_at_ns', None, executor='executor', burst=(90, 2))
    tracer.record_quote_attempt('executor', 'submitted', 'first')
    tracer.record_quote_attempt('executor', 'committed', 'first')
    now[0] += 5
    tracer.record_quote_attempt('executor', 'submitted', 'second')
    tracer.record_quote_attempt('executor', 'committed', 'first')
    tracer.record_quote_marker('quote.buy_send', 'second', lane='lane', executor='executor')
    opened = tracer.record_quote_marker('quote.buy_open', 'second', acknowledged=105)
    assert opened['burst_at_ns'] == 90 and opened['burst_size'] == 2
    assert opened['proposal_at_ns'] == 100 and opened['durable_open_at_ns'] == 105
    assert 'intent_committed_at_ns' not in opened
    assert opened['replaces'] is None
    tracer.record_quote_marker('quote.buy_send', 'unrelated', lane='lane', executor='executor')
    unrelated = tracer.record_quote_marker('quote.buy_open', 'unrelated')
    assert 'burst_at_ns' not in unrelated
    assert 'durable_open_at_ns' not in unrelated


def test_a_later_fill_cannot_claim_an_existing_attempt_on_the_same_lane():
    tracer = EngineDiagnostics(clock=lambda: 100)
    tracer.record_quote_handoff('lane', 'first_proposal_at_ns', None, executor='executor', burst=(90, 1))
    tracer.record_quote_attempt('executor', 'submitted', 'second')
    tracer.record_quote_marker('quote.buy_fill', 'first', lane='lane')
    tracer.record_quote_marker('quote.buy_send', 'second', lane='lane', executor='executor')
    opened = tracer.record_quote_marker('quote.buy_open', 'second', acknowledged=100)
    assert opened['replaces'] is None and 'fill_to_open_ms' not in opened


def test_durable_terminal_recovers_missing_executor_notification_once(monkeypatch):
    now = [100]
    tracer = EngineDiagnostics(clock=lambda: now[0])
    monkeypatch.setattr(diagnostic, '_ACTIVE', tracer)
    order = SimpleNamespace(client_order_id='source', trading_pair='BTC-USDT', exchange_order_id='venue',
                            executed_amount_base=1, amount=2, _local_quote_scope=(('session', 3), 'ctrl', 'ex', 'buy_0'))
    diagnostic.observe_committed_spot_fill('source', diagnostic.spot_observation_start())
    diagnostic.observe_spot_terminal_fill(order)
    assert not tracer._quote_fills
    now[0] += 25
    order.executed_amount_base = 2
    diagnostic.observe_spot_terminal_fill(order)
    diagnostic.observe_spot_terminal_fill(order)
    [row] = tracer.snapshot()['submission_recent']
    assert row['operation'] == 'quote.buy_fill' and row['fill_committed_at_ns'] == 100
    assert row['lane'] == diagnostic._quote_level_key(('session', 'ctrl', 'BTC-USDT', 3), 'buy_0')


@pytest.mark.asyncio
@pytest.mark.parametrize('operation,stage', [('order.admission', 'admission'), ('order.place', 'final')])
async def test_fill_recheck_shares_proof_deadline_and_has_its_own_timing(monkeypatch, operation, stage):
    now = [1_000_000_000]
    tracer = EngineDiagnostics(clock=lambda: now[0])
    monkeypatch.setattr(diagnostic, '_ACTIVE', tracer)
    wait = _WalletWait(f'{stage}_wallet_wait_ms', lambda: ())
    error = gates.MarketDataOrderWait('entry_fill_pending')
    error.fill_recheck = asyncio.Event()
    terminal = gates.SpotOutflowPending('spot_outflow_reconciling')
    terminal.terminal_recheck = asyncio.Event()
    terminal.terminal_recheck.set()
    with tracer.span(operation, order='fixture'):
        assert await wait.wait_after_block(terminal)
        deadline = wait.deadline
        task = asyncio.create_task(wait.wait_after_block(error))
        await asyncio.sleep(0)
        assert not task.done()
        now[0] += 35_000_000
        error.fill_recheck.set()
        assert await task and wait.deadline == deadline
        wait.deadline = asyncio.get_running_loop().time() - 1
        assert not await wait.wait_after_block(error)
    phase, = tracer.snapshot()['submission_recent']
    assert phase[f'{stage}_fill_wait_ms'] == 35
    assert phase[f'{stage}_outflow_wait_ms'] == 0


def test_two_ten_level_sides_retry_only_unpublished_chunks():
    batches = []
    failed = False

    def emit(row):
        nonlocal failed
        if len(batches) == 1 and not failed:
            failed = True
            raise IOError
        batches.append(row)

    tracer = EngineDiagnostics(emit=emit)
    for index in range(160):
        tracer._retain_submission(dict(operation='order.created', id=index, evidence='a' * 500))
    tracer._publish_submissions(10_000_000_000)
    assert failed and tracer.sink_errors == 1 and len(batches) == 1
    tracer._publish_submissions(12_000_000_000)
    assert [s['completion_sequence'] for row in batches for s in row['completed']] == list(range(1, 161))
    for row in batches:
        assert len(json.dumps(row).encode()) <= 24000
        assert row['dropped_since_previous'] == 0
        assert row['from_sequence'] == row['completed'][0]['completion_sequence']
        assert row['to_sequence'] == row['completed'][-1]['completion_sequence']


def test_oversize_submission_is_accounted_without_losing_neighbors():
    batches = []
    tracer = EngineDiagnostics(emit=batches.append)
    for size in (10, 25000, 10):
        tracer._retain_submission(dict(operation='order.created', evidence='x' * size))
    tracer._publish_submissions(10_000_000_000)
    assert [s['completion_sequence'] for row in batches for s in row['completed']] == [1, 3]
    assert sum(row['dropped_since_previous'] for row in batches) == 1
    assert all(len(json.dumps(row).encode()) <= 24000 for row in batches)


@pytest.mark.asyncio
async def test_close_flushes_unpublished_submission_off_loop():
    batches = []
    tracer = EngineDiagnostics(emit=lambda row: batches.append((threading.get_ident(), row)))
    assert await tracer.start()
    try:
        tracer._last_submission_emitted_ns = tracer.clock()
        with tracer.span('order.created', order='private-child'):
            pass
    finally:
        await tracer.close()
    assert [(identity != tracer.loop_thread_id, row['to_sequence']) for identity, row in batches
            if row['event'] == 'order_submission_stages'] == [(True, 1)]


def test_default_capacity_traces_nested_work_for_twenty_concurrent_orders():
    records = []
    tracer = EngineDiagnostics(emit=records.append)
    active = [tracer.begin(op, order=str(order)) for order in range(20)
              for op in ('order.submit', 'order.place', 'order.created')]
    for token in reversed(active):
        tracer.finish(token)
    tracer._publish_submissions(10_000_000_000)
    assert tracer.dropped_spans == 0
    assert sum(len(row['completed']) for row in records) == 60


def test_long_requote_wait_history_survives_warning_chunking():
    records = []
    tracer = EngineDiagnostics(emit=records.append)
    timings = {}
    for field in ('proposal_waits', 'retry_waits'):
        for i in range(18):
            reason = 'account_balance_unavailable' if i % 2 else 'spot_outflow_reconciling'
            tracer._record_proposal_wait(timings, 10**15 + i * 100, reason, field=field)
            tracer._record_proposal_wait(timings, 10**15 + i * 100 + 10, reason, field=field)
        assert len(timings[field]) == 18
        assert timings[field][0]['last_observed_at_ns'] == 10**15 + 10
    rows = [dict(timings, order=str(i)) for i in range(8)]
    assert tracer._deliver(dict(event='spot_buy_replacement_slow', replacements=rows, pending=rows,
                                pending_count=10, dropped=3))
    for field in ('pending', 'replacements'):
        assert [row for record in records for row in record[field]] == rows
    assert sum(record['dropped'] for record in records) == 3
    assert sum(record['pending_count'] for record in records) == 10
    assert max(len(json.dumps(record).encode()) for record in records) <= 24000
    records.clear()
    assert tracer._deliver(dict(event='spot_buy_replacement_blocked', pending=rows, pending_count=10))
    assert [row for record in records for row in record['pending']] == rows
    assert sum(record['pending_count'] for record in records) == 10
    records.clear()
    assert tracer._deliver(dict(event='engine_loop_stall', heartbeat_ns=123, submission_recent=rows))
    assert records[0]['heartbeat_ns'] == 123 and records[0]['truncated']
    assert len(json.dumps(records[0]).encode()) <= 24000
    for i in range(80):
        tracer._record_proposal_wait(timings, 10**16 + i, f'wait_{i}')
    assert len(timings['proposal_waits']) + timings['proposal_waits_dropped'] == 98
    assert timings['proposal_waits'][0]['at_ns'] == 10**15
    assert timings['proposal_waits'][-1]['reason_code'] == 'wait_79'


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('batch', [False, True])
async def test_durable_fill_links_first_open_before_late_terminal_callback(monkeypatch, side, batch):
    from test.hummingbot.strategy_v2.controllers.test_inventory_cap_lifecycle import fill
    from test.hummingbot.strategy_v2.controllers.test_quote_guard import order
    from unittest.mock import AsyncMock

    now = [1_000_000_000]
    tracer = EngineDiagnostics(clock=lambda: now[0])
    monkeypatch.setattr(diagnostic, '_ACTIVE', tracer)
    connector = Mock(tracking_states={}, current_timestamp=1001.)
    connector.name = 'okx'
    tracker = ClientOrderTracker(connector)
    filled = order('filled', side)
    level = side.name.lower() + '_0'
    filled._local_quote_scope = (('session', 3), 'ctrl', 'executor', level)
    config = dict(type='position_executor', connector_name='okx', use_configured_entry_price=True,
                  mm_session_id='session', mm_generation=3, controller_id='ctrl', trading_pair='LIFE-USDT', level_id=level)
    executor = SimpleNamespace(config=config, _completed_entry_fill_timestamp=lambda: 1)
    staged = order('filled', side)
    for key in ('1', '2'):
        assert fill(staged, key, staged.amount / 2)
    recorder = Mock(persist_fill=AsyncMock(return_value=(object(), None)),
                    persist_fill_batch=AsyncMock(return_value=([object(), object()], None)))
    trades = tuple(staged.order_fills.values())
    if not batch:
        await tracker._persist_checked_trades(recorder, filled, filled, trades[:1], observed=diagnostic.spot_observation_start())
        assert not tracer._quote_fills
        trades = trades[1:]
    receipt = diagnostic.spot_observation_start()
    now[0] += 64_000_000
    await tracker._persist_checked_trades(recorder, filled, filled, trades, observed=receipt)
    lane, _ = diagnostic._spot_quote_lane(config)
    now[0] += 220_000_000
    tracer.record_quote_marker(f'quote.{side.name.lower()}_send', 'first', lane=lane)
    now[0] += 134_000_000
    opened = tracer.record_quote_marker('quote.open', 'first')
    assert opened['replaces'] == diagnostic._identity('filled')
    assert opened['fill_to_open_ms'] == 354
    assert opened['fill_received_at_ns'] == receipt[1]
    now[0] += 307_000_000
    diagnostic.observe_spot_terminal_fill(filled)
    diagnostic.observe_spot_quote_fill(executor, 'filled')
    assert not tracer._quote_fills
    now[0] += 29_000_000_000
    tracer.record_quote_marker(f'quote.{side.name.lower()}_send', 'later', lane=lane)
    assert tracer.record_quote_marker('quote.open', 'later')['replaces'] is None


def test_delayed_terminal_callback_preserves_newer_fill_on_same_level():
    tracer = EngineDiagnostics()
    tracer.record_quote_marker('quote.buy_fill', 'old', lane='level')
    tracer.record_quote_marker('quote.buy_fill', 'new', lane='level')
    assert tracer.record_quote_marker('quote.buy_fill', 'old', lane='level') is None
    assert tracer.record_quote_marker('quote.buy_send', 'replacement', lane='level')['replaces'] == 'new'


@pytest.mark.parametrize('gate,denial,expected', [
    ('intent', 'insufficient_quote_balance', 'insufficient_quote_balance'),
    ('final', 'session_stale_reference', 'session_stale_reference'),
    ('final', 'private-data', 'market_not_ready'),
    ('dispatch', None, 'spot_outflow_reconciling'),
])
def test_blocked_submission_records_only_known_reasons_and_preserves_dispatch_cause(monkeypatch, gate, denial, expected):
    tracer = EngineDiagnostics()
    monkeypatch.setattr(diagnostic, '_ACTIVE', tracer)
    error = gates.MarketDataOrderWait('private-message')
    if gate == 'dispatch':
        error = gates.SessionSubmissionBlocked('private-message')
        error.blocked_gate = 'dispatch'
        error.__cause__ = gates.SpotOutflowPending('spot_outflow_reconciling')
    error.blocked_reason = denial
    error.wallet_pending = 1234
    with tracer.span('order.submit', order='private-order'):
        if gate != 'intent':
            with tracer.span('order.place', order='private-order'):
                pass
        diagnostic.observe_submission_block(error)
        with diagnostic.submission_timing('blocked_resolution_ms'):
            pass
    row, = [item for item in tracer.snapshot()['submission_recent'] if item['operation'] == 'order.submit']
    assert (row['blocked_gate'], row['blocked_reason']) == (gate, expected)
    assert 'wallet_pending' not in row and 'private' not in json.dumps(row)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/v5/trade/cancel-order", "/api/v5/trade/cancel-batch-orders"])
async def test_cancel_timing_separates_authority_and_transport_without_sampling_placement(monkeypatch, path):
    from hummingbot.core.api_throttler.async_throttler import AsyncThrottler
    from hummingbot.core.api_throttler.data_types import RateLimit
    from hummingbot.core.web_assistant.rest_assistant import RESTAssistant

    now = [1_000_000_000]
    tracer = EngineDiagnostics(clock=lambda: now[0])
    monkeypatch.setattr(diagnostic, '_ACTIVE', tracer)
    throttle = AsyncThrottler([RateLimit(path, 1, 2)])

    async def authorize(request):
        now[0] += 350_000_000

    async def send(request):
        now[0] += 700_000_000
        return SimpleNamespace(status=200)

    monkeypatch.setattr(gates, 'before_rest', authorize)
    rest = RESTAssistant(SimpleNamespace(call=send), throttle)
    with tracer.span('order.cancel', order='fixture'):
        async with throttle._lock:
            pending = asyncio.create_task(rest.execute_request_and_get_response(
                'https://example.invalid' + path, path, method=RESTMethod.POST, data={}, is_auth_required=True))
            await asyncio.sleep(0)
            now[0] += 50_000_000
        assert (await pending).status == 200
    slow, = tracer._slow
    assert slow['duration_ms'] == 1100
    assert slow['cancel_throttle_ms'] == 50
    assert slow['cancel_authority_ms'] == 350
    assert slow['cancel_headers_ms'] == 700
    assert not tracer._order_dispatch_samples
    assert not tracer.snapshot()['submission_recent']
    assert len(throttle._task_logs) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['shutdown.proof_before', 'shutdown.proof_after'])
async def test_checkpoint_separates_peak_read_wait_from_response_time(monkeypatch, phase):
    from hummingbot.connector.exchange.okx import okx_constants as okx
    from hummingbot.core.api_throttler.async_throttler import AsyncThrottler
    from hummingbot.core.web_assistant.rest_assistant import RESTAssistant

    now = [1_000_000_000]
    tracer = EngineDiagnostics(clock=lambda: now[0])
    monkeypatch.setattr(diagnostic, '_ACTIVE', tracer)
    throttle = AsyncThrottler(okx.RATE_LIMITS)

    async def send(request):
        now[0] += 125_000_000
        return SimpleNamespace(status=200)

    rest = RESTAssistant(SimpleNamespace(call=send), throttle)

    async def read(limit, wait_ms):
        async with throttle._lock:
            task = asyncio.create_task(rest.execute_request_and_get_response(
                'https://example.invalid/' + limit.split('/')[-1], limit, method=RESTMethod.GET, is_auth_required=True))
            await asyncio.sleep(0)
            now[0] += wait_ms * 1_000_000
        assert (await task).status == 200

    with tracer.span(phase):
        await read(okx.OKX_ORDER_DETAILS_LIMIT_ID, 1050)
        await read(okx.OKX_ORDER_DETAILS_LIMIT_ID, 12)
        await read(okx.OKX_TRADE_FILLS_PATH, 45)
        await read(okx.OKX_BALANCE_PATH, 30)
    row, = tracer.snapshot()['shutdown_recent']
    assert row['status_reads'] == 2 and row['fill_reads'] == 1
    assert row['status_throttle_max_ms'] == 1050 and row['fill_throttle_max_ms'] == 45
    assert row['status_response_max_ms'] == row['fill_response_max_ms'] == 125
    assert not tracer.snapshot()['submission_recent']
    assert 'example.invalid' not in json.dumps(row)
