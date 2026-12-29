"""Measure native admission, ACK and recovery with a fixed active set."""
import asyncio
import json
import threading
import time
from collections import defaultdict
from decimal import Decimal
from test.integration.postgres.test_ownership import owned as _owned
from test.integration.postgres.test_performance import report, seed_orders
from test.integration.postgres.test_spot_outflow import canceled_without_fills
from test.integration.postgres.test_submission_admission_fairness import _pause_intent_sql, native as _native
from test.integration.postgres.test_tracking_snapshot_work import plan_visits
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import event, text

from hummingbot.connector.okx_account_observations import apply_private_account_update
from hummingbot.core import bot_ownership, engine_diagnostics
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState, OrderUpdate, TradeUpdate
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee
from hummingbot.core.okx_fill_proof import order_evidence
from hummingbot.core.order_submission_guard import acknowledged_spot_peer, session_order_scope
from hummingbot.model.db_migration.postgres.io_deadline import bootstrap_io_budget
from hummingbot.model.order import Order
from hummingbot.model.runtime_journal import SubmissionAttempt
from hummingbot.model.trade_fill import TradeFill

owned = _owned
native = _native


def seed_closed(engine, count):
    if count:
        seed_orders(engine, count)
    with engine.begin() as db, bootstrap_io_budget(db, time.monotonic() + 30):
        db.execute(text("SET LOCAL statement_timeout = '30s'"))
        db.execute(text("UPDATE orders SET creation_pending=false WHERE creation_pending"))
        db.execute(text("INSERT INTO submission_attempts(order_id,state,context) SELECT id,'terminal','{}' FROM orders"))
        db.execute(text("ANALYZE orders"))
        db.execute(text("ANALYZE submission_attempts"))


@pytest.mark.parametrize('history', [0, 100000, 200000])
def test_closed_history_does_not_expand_native_order_work(native, monkeypatch, history):
    engine = native.engine
    seed_closed(engine, history)
    diagnostics = engine_diagnostics.EngineDiagnostics()
    monkeypatch.setattr(engine_diagnostics, '_ACTIVE', diagnostics)
    spans = defaultdict(list)
    reads = {}

    def timed(patches, target, method, name):
        real = getattr(target, method)

        def measure(*args, **kwargs):
            start = time.perf_counter()
            try:
                return real(*args, **kwargs)
            finally:
                spans[name].append((time.perf_counter() - start) * 1000)

        patches.setattr(target, method, measure)

    def start_sql(connection, cursor, statement, parameters, context, executemany):
        context.started = time.perf_counter()

    def end_sql(connection, cursor, statement, parameters, context, executemany):
        spans['execute'].append((time.perf_counter() - context.started) * 1000)
        if (statement.startswith('SELECT') and 'FOR UPDATE' not in statement and 'pg_advisory' not in statement
                and ('FROM orders' in statement or 'FROM submission_attempts' in statement)):
            reads[statement] = dict(parameters)

    async def submit(identity, side):
        with session_order_scope(native.session.id, native.session.generation, executor={'id': identity}):
            await native.market._create_order(side, identity, 'LIFE-USDT', Decimal('4'),
                                              OrderType.LIMIT_MAKER, Decimal('10'))

    async def exercise():
        await submit('original', TradeType.BUY)
        trade = TradeUpdate('partial', 'original', 'venue-original', 'LIFE-USDT', time.time(),
                            Decimal('10'), Decimal('1'), Decimal('10'), AddedToCostTradeFee())
        tracker = native.market._order_tracker
        await asyncio.gather(*(submit(f'burst-{i}', TradeType.BUY if i % 2 else TradeType.SELL) for i in range(4)),
                             tracker.apply_trade_update(trade), asyncio.to_thread(native.store.read))
        assert await tracker.apply_trade_update(trade)
        assert tracker.fetch_fillable_order('original').executed_amount_base == Decimal('1')
        assert not await asyncio.to_thread(native.owner.automatic_recovery._pending)

    event.listen(engine, 'before_cursor_execute', start_sql)
    event.listen(engine, 'after_cursor_execute', end_sql)
    try:
        with monkeypatch.context() as patches:
            timed(patches, engine.pool, 'connect', 'checkout')
            timed(patches, engine.dialect, 'do_commit', 'commit')
            native.loop.run_until_complete(exercise())
    finally:
        event.remove(engine, 'before_cursor_execute', start_sql)
        event.remove(engine, 'after_cursor_execute', end_sql)
    assert native.transport.call.await_count == 5
    with native.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == 1
        assert db.query(Order).filter(Order.creation_pending.is_(True)).count() == 0
    for table in ('orders', 'submission_attempts'):
        assert any(f'FROM {table}' in sql for sql in reads)
    plans = []
    with engine.connect() as db:
        for sql, params in reads.items():
            plan = db.exec_driver_sql('EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) ' + sql, params).scalar()[0]['Plan']
            plans.append(dict(plan=plan, visits=plan_visits(plan)))
    submits = [row for row in diagnostics.snapshot()['submission_recent'] if row['operation'] == 'order.submit']
    assert len(submits) == 5
    for key in ('admission_slot_wait_ms', 'recorder_lock_wait_ms', 'final_slot_wait_ms', 'tracker_recorder_wait_ms'):
        spans[key] = [row[key] for row in submits if key in row]
    metrics = {name: dict(count=len(values), total_ms=sum(values), max_ms=max(values, default=0))
               for name, values in spans.items()}
    report(f'native-history-{history}', dict(spans=metrics, plans=plans))
    assert plans and max(p['visits'] for p in plans) < 1000


@pytest.mark.parametrize('change', ['echo', 'new-freeze', 'usdt-mark', 'usdt-available',
                                    'usdt-preserved', 'usdt-fixed-hold', 'usdt-mismatch'])
def test_six_prepared_quotes_share_one_wallet_reader_before_final_send(native, monkeypatch, change):
    preserved = change in ('usdt-preserved', 'usdt-fixed-hold')
    market, owner = native.market, native.owner
    authorize, venue = owner.authorize_rest, native.transport.call.side_effect
    ready, release = asyncio.Event(), asyncio.Event()
    prepared, reads, dispatch_ms = [], [], []
    base = dict(ccy='LIFE', uTime='1000', cashBal='100', eq='100', availBal='99', availEq='99', frozenBal='0')
    quote = dict(ccy='USDT', uTime='1000', cashBal='1000', eq='1000', availBal='1000', availEq='1000', frozenBal='0')
    frozen = dict(base, availBal='90', availEq='90', frozenBal='9')
    latest = dict(frozen, availBal='89', availEq='89', frozenBal='10') if change == 'new-freeze' else frozen
    if change.startswith('usdt'):
        quote.update(availBal='900', availEq='900', frozenBal='50')
        latest_quote = dict(quote, eq='990', frozenBal='51')
        if change == 'usdt-available':
            latest_quote.update(availEq='899')
        elif change == 'usdt-fixed-hold':
            quote.update(eq='950.5')
            latest_quote.update(eq='951.5')
        elif change in ('usdt-preserved', 'usdt-mismatch'):
            quote.update(eq='950')
            latest_quote.update(eq='951' if change == 'usdt-preserved' else '951.01')
    else:
        latest_quote = quote
    started = None

    async def barrier(request):
        prepared.append(request)
        if len(prepared) == 6:
            ready.set()
        await release.wait()
        return await authorize(request)

    async def balance(**kwargs):
        if started is None:
            return dict(code='0', data=[dict(uTime='1100', details=[base, quote])])
        reads.append(time.perf_counter())
        assert len(reads) <= 2
        if change == 'usdt-mismatch':
            await asyncio.sleep(.075)
            return dict(code='0', data=[dict(uTime='1300', details=[base, latest_quote])])
        if len(reads) == 1:
            apply_private_account_update(market, dict(uTime='1250', details=[latest, latest_quote]))
        await asyncio.sleep(.075)  # Simulated signed REST latency, never a pass threshold.
        return dict(code='0', data=[dict(uTime='1300', details=[latest, latest_quote])])

    async def dispatch(request):
        dispatch_ms.append((time.perf_counter() - started) * 1000)
        assert not market.balance_faults
        return await venue(request)

    async def submit(index):
        side = TradeType.BUY if index % 2 == 0 else TradeType.SELL
        identity = f'wallet-burst-{index}'
        executor = dict(id=identity, connector_name='okx', trading_pair='LIFE-USDT', side=side.name, type='position_executor')
        with session_order_scope(native.session.id, native.session.generation, executor=executor):
            await market._create_order(side, identity, 'LIFE-USDT', Decimal('1'), OrderType.LIMIT_MAKER, Decimal('10'))

    async def exercise():
        nonlocal started
        mark_before_dispatch = preserved or change == 'usdt-mismatch'
        if not mark_before_dispatch:
            await market._update_balances()
        poll = market._poll_notifier
        tasks = [asyncio.create_task(submit(i)) for i in range(6)]
        try:
            await asyncio.wait_for(ready.wait(), 5)
            market._active_poll_notifier = poll
            if mark_before_dispatch:
                # Start from a fresh signed snapshot even on a busy CI worker.
                await market._update_balances()
                apply_private_account_update(market, dict(uTime='1200', details=[latest_quote]))
                assert bool(market.balance_faults) == (change == 'usdt-mismatch')
            else:
                apply_private_account_update(market, dict(uTime='1200', details=[frozen]))
            started = time.perf_counter()
            release.set()
            if preserved:
                assert not poll.refresh.is_set() and not poll.full_poll
            else:
                await asyncio.sleep(0)
                assert not native.recorder.order_writes.locked() and not owner.sent_intents
                await market._status_polling_loop_fetch_updates(confirmation_only=True)
            await asyncio.gather(*tasks)
        finally:
            market._active_poll_notifier = None
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    monkeypatch.setattr(owner, 'authorize_rest', barrier)
    monkeypatch.setattr(market, '_api_get', balance)
    native.transport.call.side_effect = dispatch
    native.loop.run_until_complete(exercise())
    report(f'wallet-burst-{change}', dict(reads=len(reads), dispatch_ms=dispatch_ms))
    expected_reads = {'new-freeze': 2, 'usdt-available': 2}
    assert len(reads) == (0 if preserved else expected_reads.get(change, 1))
    assert len(prepared) == len(dispatch_ms) == 6
    with native.manager.get_new_session() as db:
        assert db.query(SubmissionAttempt).filter_by(state='acknowledged').count() == 6
        assert db.query(Order).filter_by(creation_pending=True).count() == 0


@pytest.mark.parametrize('wallet,schedule,sql_ms', [
    ('stable', 'clear', 0), ('stable', 'queued', 0), ('changed', 'queued', 0),
    ('stable', 'clear', 8), ('changed', 'clear', 8), ('stable', 'queued', 8), ('echo', 'queued', 8),
    ('changed', 'queued', 8), ('changed', 'parallel', 8),
    ('changed', 'wake', 8),
])
def test_sell_dispatch_during_wallet_refresh_intent_and_cancel_ack(native, monkeypatch, wallet, schedule, sql_ms):
    """Replay a prepared SELL, a sibling intent and a confirmed zero-fill cancellation.

    Clear runs both other writes after dispatch. Queued aligns their remaining
    SQL with the target's writer request. Parallel lets it run during wallet I/O.
    Wake has a new intent waiting for wallet proof before the prepared SELL.
    """
    market, recorder = native.market, native.recorder
    writer = recorder.order_writes
    authorize, transport = native.owner.authorize_rest, native.transport.call.side_effect
    persist, acquire = recorder.persist_order_intent, writer.acquire
    prepared, release, in_intent, queued_ack, queued_send = (asyncio.Event() for _ in range(5))
    sibling_waiting, target_waiting = asyncio.Event(), asyncio.Event()
    wait_for_wallet = bot_ownership.wait_wallet_confirmations
    tracer = engine_diagnostics.EngineDiagnostics(emit=lambda _: None)
    base = dict(ccy='LIFE', uTime='1000', cashBal='100', eq='100', availBal='99', availEq='99', frozenBal='0')
    quote = dict(base, ccy='USDT', availBal='100', availEq='100')
    freeze = dict(base, availBal='90', availEq='90', frozenBal='9')
    latest = dict(freeze, availBal='89', availEq='89', frozenBal='10') if wallet == 'changed' else freeze
    reads, sent = [], []
    started = phase = target_task = None
    queries = defaultdict(int)
    loop_thread = threading.get_ident()

    def roundtrip(*args):
        # Delay each real worker statement, never the event loop or the lock itself.
        if phase and threading.get_ident() != loop_thread:
            queries[phase] += 1
            if sql_ms:
                time.sleep(sql_ms / 1000)

    async def observe_wallet(confirmations):
        # Establish waiter order explicitly before delivering the shared proof.
        waiting = target_waiting if asyncio.current_task() is target_task else sibling_waiting
        waiting.set()
        await wait_for_wallet(confirmations)

    async def balance(**kwargs):
        if started is None:
            return dict(code='0', data=[dict(uTime='1100', details=[base, quote])])
        reads.append(time.perf_counter())
        if len(reads) == 1:
            apply_private_account_update(market, dict(uTime='1250', details=[latest]))
        await asyncio.sleep(.050)
        return dict(code='0', data=[dict(uTime='1300', details=[latest, quote])])

    async def submit(identity):
        executor = dict(id=identity, connector_name='okx', trading_pair='LIFE-USDT', side='SELL', type='position_executor')
        with session_order_scope(native.session.id, native.session.generation, executor=executor):
            await market._create_order(TradeType.SELL, identity, 'LIFE-USDT', Decimal('1'), OrderType.LIMIT_MAKER, Decimal('10'))

    async def final(request):
        nonlocal target_task
        if json.loads(request.data)['clOrdId'] == 'target':
            target_task = asyncio.current_task()
            prepared.set()
            await release.wait()
        return await authorize(request)

    async def dispatch(request):
        nonlocal phase
        identity = json.loads(request.data)['clOrdId']
        assert not market.balance_faults
        if identity == 'target':
            phase = None
        sent.append((identity, time.perf_counter()))
        return await transport(request)

    async def intent(connector, order):
        if order.client_order_id == 'sibling':
            in_intent.set()
            if schedule == 'queued':
                await queued_send.wait()
            elif schedule == 'parallel':
                await release.wait()
        return await persist(connector, order)

    async def observe(**kwargs):
        nonlocal phase
        op = kwargs.get('operation')
        if op == 'cancel_ack':
            queued_ack.set()
        if op == 'final_authority' and asyncio.current_task() is target_task:
            assert not market.balance_faults
            queued_send.set()
        result = await acquire(**kwargs)
        if phase and result is True:
            phase = op
        return result

    async def cancel():
        stamp = int(time.time() * 1000)
        row = dict(instId='LIFE-USDT', ordId='venue-resting', clOrdId='resting', state='canceled',
                   side='sell', ordType='post_only', tdMode='cash', sz='1', px='10', accFillSz='0', uTime=str(stamp))
        await market._order_tracker._process_order_update(OrderUpdate(
            'LIFE-USDT', stamp / 1000, OrderState.CANCELED, 'resting', row['ordId'], {'venue_order': row}))

    async def exercise():
        nonlocal started, phase
        await market._update_balances()
        await submit('resting')
        poll = market._poll_notifier
        tasks = [asyncio.create_task(submit('target'))]
        try:
            async with asyncio.timeout(6):
                await prepared.wait()
                if schedule in ('queued', 'parallel'):
                    tasks.append(asyncio.create_task(submit('sibling')))
                    await in_intent.wait()
                    tasks.append(asyncio.create_task(cancel()))
                    await queued_ack.wait()
                    phase = 'intent'
                else:
                    phase = 'final_authority'
                market._active_poll_notifier = poll
                if wallet != 'stable':
                    apply_private_account_update(market, dict(uTime='1200', details=[freeze]))
                if schedule == 'wake':
                    tasks.append(asyncio.create_task(submit('sibling')))
                    await sibling_waiting.wait()
                    assert not in_intent.is_set()
                started = time.perf_counter()
                release.set()
                if wallet != 'stable':
                    await target_waiting.wait()
                    assert not queued_send.is_set()
                    await market._status_polling_loop_fetch_updates(confirmation_only=True)
                await asyncio.gather(*tasks)
                if schedule == 'clear':
                    await submit('sibling')
                if schedule in ('clear', 'wake'):
                    await cancel()
        finally:
            market._active_poll_notifier = None
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    monkeypatch.setattr(bot_ownership, 'wait_wallet_confirmations', observe_wallet)
    monkeypatch.setattr(market, '_api_get', balance)
    monkeypatch.setattr(native.owner, 'authorize_rest', final)
    monkeypatch.setattr(recorder, 'persist_order_intent', intent)
    monkeypatch.setattr(writer, 'acquire', observe)
    native.transport.call.side_effect = dispatch
    native.loop.run_until_complete(tracer.start())
    event.listen(native.engine, 'after_cursor_execute', roundtrip)
    try:
        native.loop.run_until_complete(exercise())
        span, = [r for r in tracer.snapshot()['submission_recent']
                 if r['operation'] == 'order.place' and r['order'] == engine_diagnostics._identity('target')]
    finally:
        event.remove(native.engine, 'after_cursor_execute', roundtrip)
        native.loop.run_until_complete(tracer.close())
    evidence = span.get('final_slot_wait_evidence', {}).get('writers', {})
    assert sorted(order for order, _ in sent) == ['resting', 'sibling', 'target']
    report(f'sell-dispatch-{wallet}-{schedule}-{sql_ms}', dict(
        queries=dict(queries),
        reads=len(reads), dispatch_ms=round((dict(sent)['target'] - started) * 1000, 2),
        wallet_ms=span.get('final_wallet_wait_ms', 0), slot_ms=span['final_slot_wait_ms'],
        writers={key: value['total_ms'] for key, value in evidence.items()}))
    assert len(reads) == {'stable': 0, 'echo': 1, 'changed': 2}[wallet]
    assert ('final_wallet_wait_ms' in span) == (wallet != 'stable')
    assert queued_send.is_set() and queued_ack.is_set()
    if schedule == 'wake':
        assert [order for order, _ in sent] == ['resting', 'target', 'sibling']
        assert 'intent' not in queries
    if schedule == 'queued' and sql_ms:
        assert {'intent', 'cancel_ack'} <= evidence.keys()
    if schedule == 'queued':
        assert 0 < queries['intent'] <= 6
        assert 0 < queries['cancel_ack'] <= 4
    assert not writer.locked() and not native.owner.submission_tasks
    with native.manager.get_new_session() as db:
        assert db.get(Order, 'resting').last_status == 'OrderCancelled'
        assert db.query(SubmissionAttempt).filter_by(state='acknowledged').count() == 2
        assert not db.query(Order).filter_by(creation_pending=True).count()


def test_wallet_burst_during_blocked_intent_preserves_heartbeat_and_stop(native):
    events = []
    diagnostics = engine_diagnostics.EngineDiagnostics(emit=events.append)

    async def exercise():
        assert await diagnostics.start()
        try:
            with _pause_intent_sql(native, lambda sql: 'AS pending_intents' in sql) as (wait, release):
                with session_order_scope(native.session.id, native.session.generation):
                    order = asyncio.create_task(native.market._create_order(
                        TradeType.BUY, 'held', 'LIFE-USDT', Decimal('5'), OrderType.LIMIT_MAKER, Decimal('10')))
                try:
                    await wait(order)
                    beat = diagnostics._beat_ns
                    started = time.perf_counter()
                    cpu = time.thread_time()
                    first = int(time.time() * 1000) - 99
                    for stamp in range(first, first + 100):
                        details = [dict(ccy=asset, uTime=str(stamp), eq='1000', availEq='1000', availBal='1000',
                                        cashBal='1000', frozenBal='0') for asset in ('LIFE', 'USDT')]
                        apply_private_account_update(native.market, dict(uTime=str(stamp), details=details))
                    assert native.market.get_available_balance('LIFE') == Decimal('1000')
                    native.owner._owner_last_read_at = 0
                    owner, admin = await asyncio.gather(native.owner.observe_state(), asyncio.to_thread(native.store.read))
                    assert owner['owner_generation'] == admin['owner_generation'] == native.owner.generation
                    assert native.owner._owner_last_read_at > 0
                    # Hold across multiple watchdog ticks, without a wall-clock pass threshold.
                    samples = [started]
                    for _ in range(30):
                        await asyncio.sleep(.01)
                        samples.append(time.perf_counter())
                    cpu_ms = (time.thread_time() - cpu) * 1000
                    assert diagnostics._beat_ns > beat and not order.done()
                    native.owner.begin_shutdown()
                finally:
                    release.set()
                    await order
        finally:
            await diagnostics.close()
        native.transport.call.assert_not_awaited()
        report('wallet-burst-blocked-intent', dict(
            elapsed_ms=(samples[-1] - started) * 1000, thread_cpu_ms=cpu_ms,
            max_gap_ms=max(b - a for a, b in zip(samples, samples[1:])) * 1000,
            stalls=sum(e['event'] == 'engine_loop_stall' for e in events)))

    native.loop.run_until_complete(exercise())


@pytest.mark.parametrize('change', ['valuation', 'freeze', 'cancelling', 'ack_missing', 'scope_changed', 'other_owner'])
def test_signed_spot_mark_checks_actual_acknowledged_ladder_without_mutating_reservations(native, monkeypatch, change):
    market, owner = native.market, native.owner
    quote = dict(ccy='USDT', uTime='1000', cashBal='1000', eq='940', availBal='800', availEq='850',
                 frozenBal='110', upl='-60', ordFrozen='100')
    base = dict(ccy='LIFE', uTime='1000', cashBal='100', eq='100', availBal='95', availEq='95', frozenBal='5')
    reads = []

    async def wallet(**kwargs):
        reads.append(True)
        return dict(code='0', data=[dict(uTime='1100', details=[base, quote])])

    async def exercise():
        for identity, side in [('first', TradeType.BUY), ('second', TradeType.BUY), ('sell', TradeType.SELL)]:
            executor = _spot_executor(native.session, identity, side)
            with session_order_scope(native.session.id, native.session.generation, level_id=identity, executor=executor):
                await market._create_order(side, identity, 'LIFE-USDT', Decimal(5), OrderType.LIMIT_MAKER, Decimal(10))
        # The intent cache is pruned at the next authority read, after the recorder commits.
        assert owner.sent_intents == {'sell'}
        sell = market.in_flight_orders['sell']
        assert market._order_needs_wallet_poll(sell)  # Keep the normal status poll.
        assert len(market.in_flight_orders) == 3
        assert all(order.current_state == OrderState.OPEN for order in market.in_flight_orders.values())
        assert owner.spot_outflow.projection.reserved() == Decimal(101)
        await market._update_balances()
        marked = dict(quote, eq='945', frozenBal='114', upl='-55')
        if change == 'freeze':
            marked['availBal'] = '798'
        elif change == 'cancelling':
            market.in_flight_orders['first'].current_state = OrderState.PENDING_CANCEL
        elif change == 'ack_missing':
            del sell._spot_wallet_ack
        elif change == 'scope_changed':
            monkeypatch.setitem(owner.intent_scopes, 'sell', (native.session.id, native.session.generation + 1))
        elif change == 'other_owner':
            monkeypatch.setattr(owner, 'generation', owner.generation + 1)
        apply_private_account_update(market, dict(uTime='1200', details=[marked]))
        assert bool(market.balance_faults) == (change != 'valuation')
        assert market._wallet_read_metrics.order_backed_marks == int(change == 'valuation')
        assert market.frozen_quote_observation is None
        assert owner.spot_outflow.projection.reserved() == Decimal(101)
        assert owner.sent_intents == {'sell'}
        assert len(reads) == 1 and native.transport.call.await_count == 3

    monkeypatch.setattr(market, '_api_get', wallet)
    native.loop.run_until_complete(exercise())
    with native.manager.get_new_session() as db:
        assert db.query(SubmissionAttempt).filter_by(state='acknowledged').count() == 3


def _spot_executor(session, identity, side):
    return dict(id=identity, controller_id='spot', level_id=identity, connector_name='okx',
                trading_pair='LIFE-USDT', side=side.name, type='position_executor',
                mm_session_id=session.id, mm_generation=session.generation)


@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
def test_spot_peer_uses_committed_ack_before_and_after_intent_pruning(native, side):
    market, owner = native.market, native.owner
    scope = owner.mm_wallet_scope = (native.session.id, native.session.generation)

    async def exercise():
        for identity in ('first', 'second'):
            executor = _spot_executor(native.session, identity, side)
            with session_order_scope(*scope, level_id=identity, executor=executor):
                await market._create_order(side, identity, 'LIFE-USDT', Decimal(5), OrderType.LIMIT_MAKER, Decimal(10))
            if identity == 'first':
                peer, entry = market.in_flight_orders[identity], SimpleNamespace(**{**executor, 'side': side})
            assert owner.sent_intents == {identity}
            assert ('first' in owner.intent_scopes) == (identity == 'first')
            assert acknowledged_spot_peer(market, peer, entry, scope)
        owner.mm_wallet_scope = (scope[0], scope[1] + 1)
        assert not acknowledged_spot_peer(market, peer, entry, scope)
        assert native.transport.call.await_count == 2

    native.loop.run_until_complete(exercise())


@pytest.mark.parametrize('race', ['normal', 'pending_cancel', 'late_evidence', 'rollback', 'stop', 'no_native_proof', 'cancel_worker',
                                  'open_peer', 'pending_cancel_peer'])
def test_buy_cancel_overlaps_reads_but_never_releases_before_durable_proof(native, race):
    market, guard = native.market, native.owner.spot_outflow
    tracker = market._order_tracker
    workers, reads = [], []

    async def exercise():
        scope = native.session.id, native.session.generation
        peer = None
        if race in ('open_peer', 'pending_cancel_peer'):
            with session_order_scope(*scope, level_id='peer', executor=_spot_executor(native.session, 'peer', TradeType.BUY)):
                await market._create_order(TradeType.BUY, 'peer', 'LIFE-USDT', Decimal(2), OrderType.LIMIT_MAKER, Decimal(9))
            peer = market.in_flight_orders['peer']
        peer_cost = guard.projection.reserved()
        executor = None if race == 'no_native_proof' else _spot_executor(native.session, 'buy', TradeType.BUY)
        with session_order_scope(native.session.id, native.session.generation, level_id='buy', executor=executor):
            await market._create_order(TradeType.BUY, 'buy', 'LIFE-USDT', Decimal(2), OrderType.LIMIT_MAKER, Decimal(10))
        order = market.in_flight_orders['buy']
        assert order.current_state == OrderState.OPEN
        assert order._managed_recovery_order is (executor is not None)
        detail = canceled_without_fills(order)
        before = guard.projection.reserved()
        assert before > peer_cost
        if race in ('pending_cancel', 'pending_cancel_peer'):
            order.current_state = OrderState.PENDING_CANCEL
        previous_state = order.current_state
        update = market._order_update_from_data(order, detail['data'][0])
        recorder = native.recorder
        persist = recorder.record_order_acknowledgement
        arrived = asyncio.Event()

        def notify(*, terminal_guard):
            assert terminal_guard is guard
            workers.append(asyncio.create_task(guard.reconcile_terminal(can_join=lambda: True)))

        def observed(action):
            reads.append((action, order.current_state))
            if len(reads) == 2:
                arrived.set()

        async def status(*args, **kwargs):
            observed('status')
            return detail

        async def history(*args, **kwargs):
            observed('fills')
            return {'code': '0', 'data': []}

        async def pause_write(*args, **kwargs):
            if race == 'no_native_proof':
                assert not workers
            else:
                assert workers, 'the outflow worker should already be running during the cancellation write'
                await asyncio.wait_for(arrived.wait(), 2)
                await asyncio.sleep(0)
                assert sorted(reads) == [('fills', previous_state), ('status', previous_state)]
                assert not workers[0].done() and guard.projection.reserved() == before
                assert guard.status()['reason_code'] == 'spot_outflow_reconciling'
                if peer is not None:
                    notional = order.amount * order.price + peer.amount * peer.price
                    assert guard.retained_buy_cost(market, [order, peer], scope, notional, inventory_headroom=Decimal(0)) == before
                    assert guard.projection.reserved() == before and 'buy' in guard.terminal_pending
                with native.manager.get_new_session() as db:
                    assert db.get(Order, order.client_order_id).last_status == 'BuyOrderCreated'
                if race == 'rollback':
                    raise RuntimeError('injected precommit failure')
                if race == 'cancel_worker':
                    workers[0].cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await workers[0]
                if race == 'stop':
                    native.owner.allow_new_orders = False
            result = await persist(*args, **kwargs)
            if race == 'late_evidence':
                order_evidence(order).unresolved_ids.add('unproved')
            return result

        guard._on_terminal_pending = notify
        market._request_order_update = status
        market._request_order_fills = history
        with patch.object(recorder, 'record_order_acknowledgement', side_effect=pause_write):
            if race == 'rollback':
                with pytest.raises(RuntimeError, match='injected precommit failure'):
                    await tracker._process_order_update(update)
            else:
                await tracker._process_order_update(update)
        assert len(workers) == 1
        if race == 'cancel_worker':
            assert workers[0].cancelled()
        else:
            assert await asyncio.wait_for(workers[0], 3) is (peer is not None or race in ('normal', 'pending_cancel', 'no_native_proof'))
        if peer is not None or race in ('normal', 'pending_cancel', 'no_native_proof'):
            assert sorted(name for name, _ in reads) == ['fills', 'status', 'status']
            assert reads[-1] == ('status', OrderState.CANCELED)
            assert not guard.terminal_pending and guard.projection.reserved() == peer_cost
            if peer is not None:
                assert guard.retained_buy_cost(market, [peer], scope, peer.amount * peer.price) == peer_cost > 0
        else:
            assert guard.projection.reserved() == before
            assert order.client_order_id in guard.terminal_pending
        if race == 'rollback':
            assert order.current_state == OrderState.OPEN and len(reads) == 2

    native.loop.run_until_complete(exercise())
