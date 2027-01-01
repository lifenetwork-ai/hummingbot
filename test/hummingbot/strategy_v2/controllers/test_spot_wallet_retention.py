"""A temporary wallet dispute must not churn independently funded, acknowledged Spot quotes."""
import asyncio
import json
import time
from copy import copy
from decimal import Decimal
from test.hummingbot.cli.test_mm_service import setup_host
from test.hummingbot.connector.test_okx_account_observations import cash, private_account_update, read_wallet
from test.hummingbot.strategy_v2.controllers.test_inventory_cap_lifecycle import seed_lifecycle, setup_lifecycle
from test.hummingbot.strategy_v2.controllers.test_quote_guard import book, ready_guard
from types import SimpleNamespace

import pytest

from hummingbot.connector import okx_account_observations, okx_account_poll
from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.core.data_type import in_flight_order
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee
from hummingbot.core.submission_admission import MAX_READY_SENDS
from hummingbot.logger.service_logging import ServiceFormatter
from hummingbot.strategy_v2.models.executor_actions import CreateExecutorAction, StopExecutorAction
from hummingbot.strategy_v2.models.executors import TrackedOrder
from hummingbot.strategy_v2.utils.mm_spread import SpreadPolicy, SpreadPolicyConfig


def use_wallet_clock(monkeypatch, clock, *, observation_clock=None):
    monkeypatch.setattr(time, 'monotonic_ns', clock)
    # Fill receipts and REST reads must share the same process-local clock.
    monkeypatch.setattr(in_flight_order, 'monotonic_ns', clock)
    monkeypatch.setattr(okx_account_poll, 'monotonic_ns', clock)
    monkeypatch.setattr(okx_account_observations, 'monotonic_ns', observation_clock or clock)


def pending(monkeypatch, state, action):
    action.executor_config.controller_id = action.controller_id
    entry = seed_lifecycle(monkeypatch, state.controller, action.executor_config)
    order = entry.order
    order.client_order_id = action.executor_config.id
    order.exchange_order_id = None
    order.current_state = OrderState.PENDING_CREATE
    entry.executor._open_order = TrackedOrder(order.client_order_id)
    entry.executor.get_in_flight_order = lambda *args: order
    state.connector.in_flight_orders[order.client_order_id] = order
    state.levels.append(entry)
    return entry


def acknowledge(entry):
    entry.order.exchange_order_id = 'venue-' + entry.order.client_order_id
    entry.order.current_state = OrderState.OPEN
    entry.executor._open_order.order = entry.order


async def ladder(monkeypatch, *, buys=0, skew=False, full_ladder=False, depth=10, pair='BTC-USDT'):
    if skew:
        monkeypatch.setattr(time, 'time', lambda: 1000.)  # Match the provider clock.
    state = await setup_lifecycle(
        monkeypatch, 'okx', TradeType.SELL, runtime_config_managed=True, mm_session_id='session',
        mm_generation=3, trading_pair=pair, max_price='200', initial_anchor='100',
        buy_spreads=[.001 * (i + 1) for i in range(buys)] if buys > 1 else [.01],
        sell_spreads=[.001 * (i + 1) for i in range(depth)])
    controller, connector = state.controller, state.connector
    if skew:
        controller.config.inventory_skew = type(controller.config.inventory_skew)(
            enabled=True, inventory_range_pct=Decimal('.02'), target_base_pct=Decimal('.5'))
    connector.name = 'okx'
    controller.market_data_provider.connectors = {'okx': connector}
    levels = []
    for i in range(2 * depth if full_ladder else depth):
        buy = i < buys
        index = i % depth
        price = Decimal(100) + Decimal(index + 1) / 10 * (-1 if buy else 1)
        config = controller.get_executor_config(f'buy_{i}' if buy else f'sell_{index}', price, Decimal('.1'))
        config.controller_id = controller.config.id
        level = seed_lifecycle(monkeypatch, controller, config)
        order = level.order
        order.client_order_id = f'{config.side.name.lower()}-{i}'
        order.exchange_order_id = f'venue-{i}'
        if not buy:
            order._cash_sell_reserved_base = order.amount  # Original debit with fees charged in quote.
        level.executor._open_order = TrackedOrder(order.client_order_id)
        level.executor._open_order.order = order
        connector.in_flight_orders[order.client_order_id] = order
        levels.append(level)

    wallet = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    stamp = int(time.time() * 1000) - 500
    rows = [cash(pair.split('-')[0], 1000, stamp), cash('USDT', 10000, stamp)]

    def sync():
        for key in ('balance_snapshot', 'balance_faults', 'balance_observation_times',
                    'account_balance_observations', 'frozen_quote_observation', '_last_confirmation_requested_ns'):
            setattr(connector, key, getattr(wallet, key))
        connector.get_balance.side_effect = wallet.get_balance
        connector.get_available_balance.side_effect = wallet.get_available_balance

    async def dispute(frame_offset=50, **change):
        row = dict(rows[0], availBal='950', availEq='950')
        row.update(change)
        await private_account_update(wallet, dict(uTime=str(stamp + frame_offset), details=[row]))
        sync()

    async def run(report=True):
        controller.executors_info = [level.executor.executor_info for level in levels]
        event = controller.executors_update_event
        if report:
            event.set()
        else:
            event.clear()
        await controller.control_task()
        actions = []
        while not controller.actions_queue.empty():
            actions.extend(controller.actions_queue.get_nowait())
        return actions

    # Order signed reads and private frames independently of runner pauses.
    # Tests exercising expiry explicitly advance the shared clock instead.
    now = time.monotonic_ns()

    def observe():
        nonlocal now
        now += 1_000_000
        return now

    use_wallet_clock(monkeypatch, lambda: now, observation_clock=observe)
    await read_wallet(wallet, stamp + 100, *rows)
    sync()
    assert not any(isinstance(a, StopExecutorAction) for a in await run())
    return SimpleNamespace(controller=controller, connector=connector, levels=levels, wallet=wallet,
                           stamp=stamp, rows=rows, dispute=dispute, sync=sync, run=run)


@pytest.mark.asyncio
@pytest.mark.parametrize('skew', [False, True])
@pytest.mark.parametrize('case', ['ready', 'pending_report', 'cap', 'quote_short', 'partial', 'unconfirmed', 'dual_fault'])
async def test_mixed_ladder_checks_all_buy_exposure_before_waiting_for_base_cash(monkeypatch, case, skew):
    state = await ladder(monkeypatch, buys=1, skew=skew)
    c = state.controller
    c.config.max_base_inventory = Decimal('1000.09' if case == 'cap' else '1000.1')
    buy = state.levels[0].order
    assert buy.trade_type == TradeType.BUY
    if case == 'quote_short':
        await read_wallet(state.wallet, state.stamp + 120, state.rows[0], cash('USDT', 9, state.stamp))
    elif case == 'unconfirmed':
        buy.exchange_order_id = None
    elif case == 'partial':
        buy.executed_amount_base = Decimal('.01')
    elif case == 'dual_fault':
        await private_account_update(state.wallet, dict(uTime=str(state.stamp + 140),
                                                        details=[dict(state.rows[1], availBal='9000')]))
    await state.dispute(frame_offset=150)
    actions = await state.run(report=case != 'pending_report')
    if case == 'dual_fault':
        # No committed BUY proof. Base cash independently covers all SELLs.
        assert [a.executor_id for a in actions] == [state.levels[0].executor.config.id]
        assert not c.create_actions_proposal()
    elif case in ('ready', 'pending_report'):
        assert actions == []
        assert not c.exposure_within_caps()
        assert not c.create_actions_proposal()
        assert not c._stops_requested
        await read_wallet(state.wallet, state.stamp + 200, *state.rows)
        state.sync()
        assert c.exposure_within_caps()
    else:
        assert len(actions) == 10 and all(isinstance(a, StopExecutorAction) for a in actions)


@pytest.mark.asyncio
@pytest.mark.parametrize('skew', [False, True])
@pytest.mark.parametrize('report', [True, False])
async def test_free_cash_dispute_keeps_ten_sells_but_cannot_admit_an_order(monkeypatch, report, skew):
    state = await ladder(monkeypatch, skew=skew)
    await state.dispute(frame_offset=200)
    c = state.controller
    assert not c.exposure_within_caps()
    assert await state.run(report) == []
    assert c.create_actions_proposal() == []
    assert c.prepare_entry_order(state.levels[0].executor.config) is None
    assert c.determine_executor_actions() == []
    assert not c._stops_requested
    assert 'account_balance_unavailable' in c.quote_diagnostics['reasons']['SELL']
    await read_wallet(state.wallet, state.stamp + 300, *state.rows)
    state.sync()
    assert c.exposure_within_caps()
    actions = await state.run()
    assert c.processed_data['ready']
    if not skew:  # Inventory skew may independently suppress BUY.
        assert actions and all(isinstance(a, CreateExecutorAction) and a.executor_config.side == TradeType.BUY for a in actions)


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['fee', 'all_below_fee', 'outside_depth', 'usdt', 'next_frame', 'next_frame_short'])
async def test_skew_wait_rechecks_live_price_fee_and_wallet_evidence(monkeypatch, change):
    state = await ladder(monkeypatch, skew=True)
    c = state.controller
    c._quote_guard = ready_guard()
    c.config.quote_guards = c._quote_guard.config
    c.config.spread_policy = SpreadPolicyConfig(fee_floor=True)
    c._spread_policy = SpreadPolicy(c.config.spread_policy)
    state.connector.get_fee.return_value = AddedToCostTradeFee(percent=Decimal('.0001'))
    market = book(bids=((99.95, 20),), asks=((100.05, 20),))
    c.market_data_provider.get_order_book.side_effect = lambda *args: market
    await state.run()
    assert c.processed_data['ready'] and c.processed_data['inventory_skew']['state'] == 'active'
    await state.dispute(frame_offset=200)
    assert await state.run() == []
    assert not c.processed_data['ready']
    assert not c.spread_quote_valid(TradeType.SELL, Decimal('100.1'), Decimal('.1'))
    if change in ('fee', 'all_below_fee'):
        fee = Decimal('.005' if change == 'fee' else '.01')
        state.connector.get_fee.return_value = AddedToCostTradeFee(percent=fee)
    elif change == 'outside_depth':
        market = book(bids=())
    elif change == 'usdt':
        state.wallet.account_balance_observations['USDT']['observed_at'] = 0
    else:
        free = '900' if change == 'next_frame' else '.99'
        await state.dispute(frame_offset=250, availBal=free, availEq=free)
    actions = await state.run()
    expected = [] if change == 'next_frame' else state.levels
    if change in ('fee', 'all_below_fee'):
        # A SELL must still cover its fee at the live reference.
        expected = [level for level in state.levels if level.order.price - 100 < fee * level.order.price]
        if change == 'fee':
            assert 0 < len(expected) < len(state.levels)
        else:
            assert expected == state.levels
            assert c.processed_data['retention_denial'] == 'quote_policy'
    assert {a.executor_id for a in actions} == {level.executor.config.id for level in expected}
    assert len(actions) == len(expected) and all(isinstance(a, StopExecutorAction) for a in actions)


@pytest.mark.asyncio
@pytest.mark.parametrize('skew', [False, True])
@pytest.mark.parametrize('condition', ['total', 'equity', 'expired', 'unacknowledged', 'partial', 'revoked', 'kill_switch',
                                       'cap', 'stale_book', 'malformed', 'prior_total', 'unknown_order', 'shared',
                                       'duplicate_ack', 'stale_generation', 'future_quote', 'invalid_time', 'all_expired',
                                       'unfunded', 'bad_available'])
async def test_retention_requires_unambiguous_cash_and_live_scope(monkeypatch, condition, skew):
    state = await ladder(monkeypatch, skew=skew)
    c = state.controller
    if condition == 'prior_total':
        await state.dispute(cashBal='990')
    if condition == 'unfunded':
        state.rows[0] = cash('BTC', '.99', state.stamp)
        await read_wallet(state.wallet, state.stamp + 120, *state.rows)
    changes = {'total': dict(cashBal='990'), 'equity': dict(eq='990'), 'malformed': dict(availBal='NaN'),
               'unfunded': dict(availBal='.5', availEq='.5'), 'bad_available': dict(availBal='1001')}
    await state.dispute(**changes.get(condition, {}))
    order = state.levels[0].order
    if condition == 'expired':
        use_wallet_clock(monkeypatch, lambda: state.wallet.balance_snapshot.read_started_ns + 1_000_000_000)
    elif condition == 'unacknowledged':
        order.exchange_order_id = None
    elif condition == 'partial':
        order.current_state = OrderState.PARTIALLY_FILLED
        order.executed_amount_base = Decimal('.01')
    elif condition == 'revoked':
        c.revoke_session()
    elif condition == 'kill_switch':
        c.config.manual_kill_switch = True
    elif condition == 'cap':
        c.config.max_base_inventory = Decimal('999')
    elif condition == 'stale_book':
        c.market_data_provider.ready = False
    elif condition == 'unknown_order':
        state.connector.in_flight_orders['other'] = order
    elif condition == 'shared':
        c.market_data_provider.connectors['okx_perpetual'] = SimpleNamespace()
    elif condition == 'duplicate_ack':
        order.exchange_order_id = state.levels[1].order.exchange_order_id
    elif condition == 'stale_generation':
        state.levels[0].executor.config.mm_generation += 1
    elif condition == 'future_quote':
        state.levels[0].executor.config.timestamp += 1
    elif condition == 'invalid_time':
        state.levels[0].executor.config.timestamp = float('-inf')
    elif condition == 'all_expired':
        for level in state.levels:
            level.executor.config.timestamp -= c.config.executor_refresh_time
    actions = await state.run()
    assert len(actions) == 10 and all(isinstance(a, StopExecutorAction) for a in actions)
    if condition == 'all_expired':
        assert c.processed_data['retention_denial'] == 'quote_refresh'


@pytest.mark.asyncio
@pytest.mark.parametrize('mixed', [False, True])
@pytest.mark.parametrize('skew', [False, True])
async def test_service_keeps_only_an_already_admitted_spot_session_during_recheck(monkeypatch, mixed, skew):
    host, _, _ = await setup_host()
    state = await ladder(monkeypatch, buys=int(mixed), skew=skew)
    c = state.controller
    host.mm_session = SimpleNamespace(id='session', generation=3, status='running',
                                      request=SimpleNamespace(market_mode='spot'),
                                      catalogue=SimpleNamespace(drawdown_policy=lambda: None))
    await state.dispute()
    assert not host.mm_runtime_ready(controllers=[c])
    assert host.mm_readiness_reason == 'account_balance_unavailable'
    assert host._retain_quotes_during_admission_wait([c])
    assert not host.mm_runtime_ready(controllers=[c], opening=True)
    assert not host.mm_runtime_ready(controllers=[c])
    state.levels[0].order.exchange_order_id = None
    assert not host._retain_quotes_during_admission_wait([c])


@pytest.mark.asyncio
@pytest.mark.parametrize('skew', [False, True])
@pytest.mark.parametrize('age_ms,wait_ms', [(50, 300), (450, 300), (900, 100)])
async def test_wallet_wait_from_first_dispute_is_bounded_by_signed_read_age(monkeypatch, skew, age_ms, wait_ms):
    state = await ladder(monkeypatch, skew=skew)
    c = state.controller
    start = state.wallet.balance_snapshot.read_started_ns
    now = start + age_ms * 1_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    await state.dispute(frame_offset=200)
    assert await state.run() == []
    now += (wait_ms - 50) * 1_000_000
    await state.dispute(frame_offset=200)
    assert await state.run() == []
    c.update_interval = 10
    waits = []
    original = asyncio.wait

    async def capture_timeout(tasks, *, timeout, return_when):
        waits.append(timeout)
        return await original(tasks, timeout=0, return_when=return_when)

    monkeypatch.setattr(asyncio, 'wait', capture_timeout)
    await c._wait_for_control_tick()
    assert waits == [pytest.approx(.05)]
    now += 50_000_000
    await state.dispute(frame_offset=200)
    assert len(await state.run()) == 10


@pytest.mark.asyncio
@pytest.mark.parametrize('delay_ms', [50, 250])
async def test_duplicate_dispute_resumes_buy_on_first_covering_read(monkeypatch, delay_ms):
    state = await ladder(monkeypatch)
    start = state.wallet.balance_snapshot.read_started_ns + 100_000_000
    now = start
    use_wallet_clock(monkeypatch, lambda: now)
    for _ in range(2):
        await state.dispute(frame_offset=200, availBal='999', availEq='999', frozenBal='1')
        assert not await state.run()
        assert state.controller._quote_retention_deadline_ns == start + 300_000_000
        now += 10_000_000
    confirmation, = okx_account_observations.pending_wallet_rechecks(state.connector, 'BTC-USDT')
    assert not confirmation.is_set()
    now = start + delay_ms * 1_000_000
    await read_wallet(state.wallet, state.stamp + 300, *state.rows)
    state.sync()
    assert state.wallet._api_get.await_count == 1
    assert confirmation.is_set()
    action, = await state.run()
    assert isinstance(action, CreateExecutorAction) and action.executor_config.side == TradeType.BUY


@pytest.mark.asyncio
@pytest.mark.parametrize('age_ms', [-1, 1000, 1500])
async def test_first_dispute_cannot_retain_quotes_from_future_or_expired_read(monkeypatch, age_ms):
    state = await ladder(monkeypatch, skew=True)
    now = state.wallet.balance_snapshot.read_started_ns + age_ms * 1_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    await state.dispute(frame_offset=200)
    actions = await state.run()
    assert len(actions) == 10 and all(isinstance(a, StopExecutorAction) for a in actions)


@pytest.mark.asyncio
@pytest.mark.parametrize('report', [True, False])
async def test_unproven_base_inventory_withdraws_and_wakes_on_signed_cash(monkeypatch, report):
    state = await ladder(monkeypatch)
    await state.dispute(cashBal='990')
    actions = await state.run(report)
    assert len(actions) == 10 and all(isinstance(a, StopExecutorAction) for a in actions)
    controller = state.controller
    assert controller.quote_diagnostics['reasons']['BUY'] == ['account_balance_unavailable']
    controller.update_interval = 60
    controller._executor_progress.clear()
    waiter = asyncio.create_task(controller._wait_for_control_tick())
    await asyncio.sleep(0)
    assert not waiter.done()
    await read_wallet(state.wallet, state.stamp + 200, *state.rows)
    state.sync()
    await asyncio.wait_for(waiter, 1)
    assert controller.exposure_within_caps()


@pytest.mark.asyncio
@pytest.mark.parametrize('skew', [True, False])
@pytest.mark.parametrize('case', ['quote', 'both', 'quote_equity', 'pending_buy', 'partial_sell', 'changed_total'])
async def test_wallet_recheck_separates_resident_sides_from_new_admission(monkeypatch, skew, case):
    host, _, _ = await setup_host()
    state = await ladder(monkeypatch, buys=1, skew=skew)
    c = state.controller
    host.mm_session = SimpleNamespace(id='session', generation=3, status='running',
                                      request=SimpleNamespace(market_mode='spot'),
                                      catalogue=SimpleNamespace(drawdown_policy=lambda: None))
    assert host.mm_runtime_ready(controllers=[c])
    buy = state.levels[0]
    if case == 'pending_buy':
        buy.order.current_state = OrderState.PENDING_CREATE
        buy.order.exchange_order_id = None
    if case == 'partial_sell':
        sell = state.levels[1].order
        sell.current_state = OrderState.PARTIALLY_FILLED
        sell.executed_amount_base = Decimal('.01')
    rows = []
    if case in ('both', 'partial_sell', 'pending_buy'):
        rows.append(dict(state.rows[0], availBal='950', availEq='950'))
    if case not in ('partial_sell', 'pending_buy'):
        rows.append(dict(state.rows[1], availBal='9900', availEq='9900', frozenBal='100',
                         cashBal='9999' if case == 'changed_total' else '10000',
                         eq='10001' if case == 'quote_equity' else '10000'))
    await private_account_update(state.wallet, dict(uTime=str(state.stamp + 200), details=rows))
    state.sync()
    c.executors_info = [level.executor.executor_info for level in state.levels]
    assert not host.mm_runtime_ready(controllers=[c], opening=True)
    assert not host.mm_runtime_ready(controllers=[c])
    assert host.mm_readiness_reason == 'account_balance_unavailable'
    assert host._retain_quotes_during_admission_wait([c]) is (case != 'changed_total')
    assert host.mm_readiness_reason == host.owner.mm_order_readiness_reason == 'account_balance_unavailable'
    actions = await state.run(report=False)
    expected = state.levels if case == 'changed_total' else state.levels[1:] if case == 'partial_sell' else [buy]
    assert {a.executor_id for a in actions if isinstance(a, StopExecutorAction)} == {x.executor.config.id for x in expected}
    assert len(actions) == len(expected)
    assert not c.create_actions_proposal()
    assert c.prepare_entry_order(buy.executor.config) is None
    assert not await state.run()  # Replaying the report cannot stop the funded side.
    assert not host.mm_runtime_ready(controllers=[c])
    await read_wallet(state.wallet, state.stamp + 300, *state.rows)
    state.sync()
    assert host.mm_runtime_ready(controllers=[c])


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'funded', 'ws_short', 'rest_short', 'principal', 'excess', 'missing', 'older_row',
    'tied_frame', 'older_frame', 'fill', 'later_fill', 'expired', 'next_frame', 'sibling', 'lagging_read',
])
async def test_private_first_usdt_dispute_retains_only_independently_funded_quotes(monkeypatch, caplog, case):
    state = await ladder(monkeypatch, buys=5, skew=True)
    committed_buy_guard(state, monkeypatch)
    wallet = state.wallet
    native, private, signed = private_first_rows(state)
    if case == 'ws_short':
        private['availEq'] = '20'
    elif case == 'rest_short':
        signed['availBal'] = '20'
    elif case == 'principal':
        signed['cashBal'] = '9999'
    elif case == 'excess':
        signed['frozenBal'] = '111'
    elif case == 'missing':
        private.pop('frozenBal')
    elif case == 'older_row':
        signed['uTime'] = str(native - 1)
    await private_account_update(wallet, dict(uTime=str(native + 50), details=[private]))
    offset = {'tied_frame': 50, 'older_frame': 40}.get(case, 100)

    async def request(**kwargs):
        if case == 'fill':
            wallet.request_fill_confirmation(1)
        return dict(code='0', data=[dict(uTime=str(native + offset), details=[state.rows[0], signed])])

    wallet._api_get = request
    await wallet._update_balances()
    assert not okx_account_observations.balance_trusted(wallet, 'USDT')
    assert 'USDT' not in wallet.balance_snapshot.confirmed_times
    record, = [r for r in caplog.records if getattr(r, 'reason_code', None) == 'wallet_signed_dispute']
    payload = json.loads(ServiceFormatter('json', {}).format(record))
    assert payload['wallet_overlap_retention'] is (case in {
        'funded', 'ws_short', 'rest_short', 'later_fill', 'expired', 'next_frame', 'sibling', 'lagging_read'})
    expected = {'principal': 'cash_changed', 'excess': 'cash_sum_mismatch', 'missing': 'frozen_unverified',
                'older_row': 'currency_time_changed', 'tied_frame': 'frame_not_newer',
                'older_frame': 'frame_not_newer', 'fill': 'fill_pending'}
    assert payload.get('wallet_fault_cause') == expected.get(case)
    assert payload['wallet_frame_ms'] == native + 50
    assert payload['wallet_row_ms'] == native
    if case == 'funded':
        assert payload['wallet_cash_change'] == 'residual_changed'
        assert payload['wallet_signed_cash_split'] == payload['wallet_cash_split'] == 'below_cash'
        assert payload['wallet_cash_gap_match'] is False
    assert '9890' not in record.getMessage()
    assert '9890' not in json.dumps({k: v for k, v in payload.items() if k.startswith('wallet_')})
    if case == 'expired':
        now = wallet.balance_faults['USDT'].received_ns + 300_000_000
        use_wallet_clock(monkeypatch, lambda: now)
    elif case == 'next_frame':
        await private_account_update(wallet, dict(uTime=str(native + 120), details=[dict(private, cashBal='1')]))
    elif case == 'sibling':
        await state.dispute(frame_offset=320, frozenBal='50')
    elif case == 'lagging_read':
        await read_wallet(wallet, native + 120, state.rows[0], dict(signed, uTime=str(native - 1)))
    elif case == 'later_fill':
        wallet.request_fill_confirmation(1)
    state.sync()
    state.connector._fill_confirmation_pending = wallet._fill_confirmation_pending
    stops = await state.run()
    assert not state.controller.create_actions_proposal()
    if case == 'funded':
        assert stops == []
        assert state.controller._quote_retention_deadline_ns is not None
        await read_wallet(wallet, native + 150, state.rows[0], signed)
        assert okx_account_observations.balance_trusted(wallet, 'USDT')
    elif case in ('ws_short', 'rest_short'):
        assert {stop.executor_id for stop in stops} == {level.executor.config.id for level in state.levels[:5]}
    else:
        assert len(stops) == 10


def private_first_rows(state, *, balanced=False):
    native = state.stamp + 200
    private = dict(state.rows[1], uTime=str(native), availBal='9900', availEq='9900', frozenBal='100' if balanced else '99')
    signed = dict(private, availBal='9890', availEq='9890', frozenBal='110' if balanced else '108', eq='9999')
    return native, private, signed


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['pending', 'settled', 'during_read', 'regressed', 'changed', 'new_frame', 'expired'])
async def test_private_first_wallet_replay_keeps_original_evidence_and_fences(monkeypatch, stage):
    state = await ladder(monkeypatch, buys=5, skew=True)
    committed_buy_guard(state, monkeypatch)
    wallet = state.wallet
    native, private, signed = private_first_rows(state)
    frame = dict(uTime=str(native + 50), details=[private])
    await private_account_update(wallet, frame)
    await read_wallet(wallet, native + 100, state.rows[0], signed)
    fault = wallet.balance_faults['USDT']
    assert fault.retention_deadline_ns and not fault.signed_confirmation.is_set()
    replay = dict(frame, details=[dict(private, availBal='9900.00', eqUsd='9988')])

    if stage == 'settled':
        await read_wallet(wallet, native + 150, state.rows[0], signed)
        assert fault.signed_confirmation.is_set()
    elif stage == 'regressed':
        for retries in (1, 2, 2):
            await read_wallet(wallet, native + 99, state.rows[0], signed)
            assert wallet.balance_faults['USDT'].lagging_retries == retries
            assert wallet.balance_faults['USDT'].retention_deadline_ns == fault.retention_deadline_ns
        fault = wallet.balance_faults['USDT']
    elif stage == 'changed':
        replay['details'][0]['frozenBal'] = '98'
    elif stage == 'new_frame':
        replay['uTime'] = str(native + 120)
    elif stage == 'expired':
        use_wallet_clock(monkeypatch, lambda: fault.retention_deadline_ns)

    if stage == 'during_read':
        async def request(**kwargs):
            await private_account_update(wallet, replay)
            return dict(code='0', data=[dict(uTime=str(native + 150), details=[state.rows[0], signed])])

        wallet._api_get = request
        await wallet._update_balances()
    else:
        before = wallet.account_balance_observations['USDT']
        await private_account_update(wallet, replay)
        assert wallet.account_balance_observations['USDT'] is before

    if stage in ('settled', 'during_read'):
        assert fault.signed_confirmation.is_set()
        assert okx_account_observations.balance_trusted(wallet, 'USDT')
        assert wallet.get_available_balance('USDT') == Decimal('9890')
        return

    state.sync()
    state.connector._fill_confirmation_pending = wallet._fill_confirmation_pending
    stops = await state.run()
    assert not okx_account_observations.balance_trusted(wallet, 'USDT')
    assert not state.controller.create_actions_proposal()
    assert not fault.signed_confirmation.is_set()
    if stage in ('changed', 'new_frame'):
        assert wallet.balance_faults['USDT'] is not fault
        assert len(stops) == 10
    else:
        assert wallet.balance_faults['USDT'] is fault
        assert len(stops) == (10 if stage == 'expired' else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize('event', ['cancel', 'late_fill', 'bad_ack', 'pending_fill'])
async def test_wallet_echo_does_not_override_order_progress(monkeypatch, event):
    state = await ladder(monkeypatch, buys=5, skew=True)
    committed_buy_guard(state, monkeypatch)
    native, private, signed = private_first_rows(state, balanced=True)
    frame = dict(uTime=str(native + 50), details=[private])
    await private_account_update(state.wallet, frame)
    await read_wallet(state.wallet, native + 100, state.rows[0], signed)
    order = state.levels[5].order
    if event == 'cancel':
        order.current_state = OrderState.PENDING_CANCEL
        expected = state.levels[5:6]
    elif event == 'late_fill':
        order.current_state = OrderState.PARTIALLY_FILLED
        order.executed_amount_base = Decimal('.01')
        expected = state.levels[5:]
    elif event == 'bad_ack':
        order.exchange_order_id = state.levels[6].order.exchange_order_id
        expected = state.levels
    else:
        state.wallet.request_fill_confirmation(1)
        expected = state.levels
    await private_account_update(state.wallet, frame)
    state.sync()
    state.connector._fill_confirmation_pending = state.wallet._fill_confirmation_pending
    stops = await state.run()
    assert {stop.executor_id for stop in stops} == {level.executor.config.id for level in expected}
    assert not state.controller.create_actions_proposal()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['same_clock', 'missing_clock', 'earlier_currency', 'changed', 'next_read'])
async def test_only_original_private_envelope_can_be_deduplicated_after_resolution(monkeypatch, case):
    state = await ladder(monkeypatch, buys=5, skew=True)
    wallet = state.wallet
    native, private, signed = private_first_rows(state, balanced=True)
    # The high-water mark can come from a different native update.
    if case == 'earlier_currency':
        await private_account_update(wallet, dict(uTime=str(native + 70), details=[
            dict(private, uTime=str(native - 10), availBal='9901', availEq='9901', frozenBal='99')]))
    frame = dict(details=[private])
    if case != 'missing_clock':
        frame['uTime'] = str(native if case == 'same_clock' else native + 50)
    await private_account_update(wallet, frame)
    for offset in (100, 150):
        await read_wallet(wallet, native + offset, state.rows[0], signed)
    assert okx_account_observations.balance_trusted(wallet, 'USDT')
    if case == 'next_read':
        await read_wallet(wallet, native + 200, state.rows[0], signed)
    elif case == 'changed':
        frame['details'] = [dict(private, availEq='9800')]
    elif case == 'missing_clock':
        frame['uTime'] = str(native)
    elif case == 'earlier_currency':
        frame['uTime'] = str(native + 70)
    await private_account_update(wallet, frame)
    assert okx_account_observations.balance_trusted(wallet, 'USDT') is (case == 'same_clock')


@pytest.mark.asyncio
async def test_quote_only_dispute_does_not_stop_a_funded_sell_ladder(monkeypatch):
    state = await ladder(monkeypatch, skew=True)
    await private_account_update(state.wallet, dict(uTime=str(state.stamp + 200), details=[
        dict(state.rows[1], availBal='9900', availEq='9900', frozenBal='100')]))
    state.sync()
    assert await state.run() == []
    assert state.controller._quote_retention_deadline_ns is not None
    assert not state.controller.create_actions_proposal()
    await read_wallet(state.wallet, state.stamp + 300, *state.rows)
    state.sync()
    await state.run()
    assert state.controller.processed_data['ready']
    assert state.controller._quote_retention_deadline_ns is None


@pytest.mark.asyncio
async def test_service_first_withdrawal_keeps_session_fenced_until_recheck_or_deadline(monkeypatch):
    host, _, _ = await setup_host()
    state = await ladder(monkeypatch, buys=1, skew=True)
    c = state.controller
    host.mm_session = SimpleNamespace(id='session', generation=3, status='running',
                                      request=SimpleNamespace(market_mode='spot'),
                                      catalogue=SimpleNamespace(drawdown_policy=lambda: None))
    now = state.wallet.balance_snapshot.read_started_ns + 10_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    await private_account_update(state.wallet, dict(uTime=str(state.stamp + 200), details=[
        dict(state.rows[1], availBal='9900', availEq='9900', frozenBal='100')]))
    state.sync()
    assert not host.mm_runtime_ready(controllers=[c])
    c._executor_progress.clear()
    await host._withdraw_unverified_quotes([c], halted=False)
    assert c.session_admitted and c._executor_progress.is_set()
    assert {a.executor_id for a in c.actions_queue.get_nowait()} == {state.levels[0].executor.config.id}
    state.levels[0].order.current_state = OrderState.PENDING_CANCEL
    assert await state.run() == []
    assert not host.mm_runtime_ready(controllers=[c])
    assert c._quote_retention_deadline_ns == now + 300_000_000
    now += 300_000_000
    await host._withdraw_unverified_quotes([c], halted=False)
    assert host.mm_readiness_reason == 'account_balance_unavailable'
    assert not c.session_admitted
    assert {a.executor_id for a in c.actions_queue.get_nowait()} == {x.executor.config.id for x in state.levels[1:]}
    assert not await state.run()


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', ['halt', 'stop', 'stale_session', 'wrong_market', 'changed_funds', 'bad_frozen'])
async def test_quote_dispute_cannot_override_independent_shutdown_or_invalid_evidence(monkeypatch, reason):
    host, _, _ = await setup_host()
    state = await ladder(monkeypatch, buys=1, skew=True)
    c = state.controller
    host.mm_session = SimpleNamespace(id='session', generation=3, status='running',
                                      request=SimpleNamespace(market_mode='spot'),
                                      catalogue=SimpleNamespace(drawdown_policy=lambda: None))
    row = dict(state.rows[1], availBal='9900', availEq='9900', frozenBal='NaN' if reason == 'bad_frozen' else '100')
    await private_account_update(state.wallet, dict(uTime=str(state.stamp + 200), details=[row]))
    state.sync()
    assert not host.mm_runtime_ready(controllers=[c])
    if reason == 'stop':
        host.hb.trading_core.strategy._is_stop_triggered = True
    elif reason == 'stale_session':
        host.mm_session.generation += 1
    elif reason == 'wrong_market':
        host.mm_session.request.market_mode = 'both'
    elif reason == 'changed_funds':
        await private_account_update(state.wallet, dict(uTime=str(state.stamp + 210), details=[dict(row, availBal='9950')]))
        state.sync()
    await host._withdraw_unverified_quotes([c], halted=reason == 'halt')
    assert not c.session_admitted
    assert len(c.actions_queue.get_nowait()) == 10


@pytest.mark.asyncio
@pytest.mark.parametrize('blocker', ['bootstrap', 'guard', 'over_frozen', 'negative_frozen', 'missing_frozen'])
async def test_wallet_wait_needs_qualified_market_and_valid_quote_freeze(monkeypatch, blocker):
    state = await ladder(monkeypatch, buys=1)
    c = state.controller
    frozen = {'over_frozen': '10001', 'negative_frozen': '-1', 'missing_frozen': ''}.get(blocker, '100')
    row = dict(state.rows[1], availBal='9900', availEq='9900', frozenBal=frozen)
    await private_account_update(state.wallet, dict(uTime=str(state.stamp + 200), details=[row]))
    state.sync()
    c.update_reference()
    if blocker == 'bootstrap':
        c._bootstrap = SimpleNamespace(market_qualified=False, lower_price=Decimal(90), upper_price=Decimal(110))
    elif blocker == 'guard':
        c.processed_data['quote_guard'] = {'ready': False, 'can_admit': False}
    assert c.spot_quote_retention() is None


@pytest.mark.asyncio
@pytest.mark.parametrize('sequence', ['btc', 'usdt', 'same', 'staggered', 'reverse', 'unlock'])
async def test_wallet_burst_keeps_original_deadline_and_never_funds_new_risk(monkeypatch, sequence, caplog):
    state = await ladder(monkeypatch, buys=1, skew=True)
    c = state.controller
    now = state.wallet.balance_snapshot.read_started_ns + 100_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    btc = dict(state.rows[0], availBal='999', availEq='999', frozenBal='1')
    usdt = dict(state.rows[1], availBal='9990', availEq='9990', frozenBal='10')
    first = usdt if sequence in ('reverse', 'usdt', 'unlock') else btc
    second = dict(btc, availBal='998', availEq='998', frozenBal='2') if sequence == 'btc' else first
    if sequence == 'staggered':
        second = usdt
    elif sequence == 'reverse':
        second = btc
    elif sequence == 'unlock':
        second = state.rows[1]
    elif sequence == 'usdt':
        second = dict(usdt, availBal='9980', availEq='9980', frozenBal='20')

    async def send(offset, row):
        await private_account_update(state.wallet, dict(uTime=str(state.stamp + offset), details=[row]))
        state.sync()
        return await state.run()

    deadline = now + 300_000_000
    actions = await send(200, first)
    if first is usdt:
        state.levels[0].order.current_state = OrderState.PENDING_CANCEL
    for offset in (250, 350, 450):
        now += (50 if offset == 250 else 100) * 1_000_000
        actions.extend(await send(offset, second))
        assert c._quote_retention_deadline_ns == deadline
        assert not c.create_actions_proposal()
        assert c.prepare_entry_order(state.levels[0].executor.config) is None
    assert [a.executor_id for a in actions] == ([] if sequence in ('btc', 'same') else [state.levels[0].executor.config.id])
    now = deadline
    actions.extend(await state.run())
    assert len(actions) == 10 and all(isinstance(a, StopExecutorAction) for a in actions)
    records = [r for r in caplog.records if getattr(r, 'event', None) == 'mm_spot_withdrawal']
    assert sum(r.order_count for r in records) == 10
    assert all(r.reason_code == 'account_balance_unavailable' for r in records)
    assert all('venue-' not in r.getMessage() for r in records)


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['older', 'tie', 'principal', 'invalid', 'prior_invalid', 'prior_total'])
async def test_wallet_burst_does_not_hide_conflicting_evidence(monkeypatch, case):
    state = await ladder(monkeypatch, buys=1)
    row = dict(state.rows[0], availBal='999', availEq='999', frozenBal='1')
    first = dict(row)
    second = dict(row, availBal='998', availEq='998', frozenBal='2')
    if case == 'prior_invalid':
        first['availEq'] = '1100'
    elif case == 'prior_total':
        first['cashBal'] = '1001'
    elif case == 'principal':
        second['cashBal'] = '1001'
    elif case == 'invalid':
        second['frozenBal'] = '-2'
    for offset, data in [(200, first), ({'older': 190, 'tie': 200}.get(case, 250), second)]:
        await private_account_update(state.wallet, dict(uTime=str(state.stamp + offset), details=[data]))
    state.sync()
    assert len(await state.run()) == 10


@pytest.mark.asyncio
async def test_spot_buy_freeze_cancel_and_release_requires_signed_read_before_requoting(monkeypatch):
    state = await ladder(monkeypatch, buys=1)
    c = state.controller
    buy = state.levels[0]
    locked = dict(state.rows[1], availBal='9990', availEq='9990', frozenBal='10')

    async def update(offset, row):
        await private_account_update(state.wallet, dict(uTime=str(state.stamp + offset), details=[row]))
        state.sync()
        return await state.run()

    actions = await update(200, locked)
    assert [action.executor_id for action in actions] == [buy.executor.config.id]
    buy.order.current_state = OrderState.PENDING_CANCEL
    assert not await update(230, locked)
    buy.order.current_state = OrderState.CANCELED
    del state.connector.in_flight_orders[buy.order.client_order_id]
    state.levels.remove(buy)
    assert not await update(260, state.rows[1])
    assert not c.create_actions_proposal()
    await read_wallet(state.wallet, state.stamp + 300, *state.rows)
    state.sync()
    replacements = await state.run()
    assert all(isinstance(action, CreateExecutorAction) for action in replacements)
    assert sum(action.executor_config.level_id == 'buy_0' for action in replacements) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('service_first', [False, True])
@pytest.mark.parametrize('asset', ['BTC', 'USDT'])
@pytest.mark.parametrize('pending', ['buy', 'sell', 'both', 'cancel', 'unsent', 'refresh'])
async def test_wallet_wait_only_stops_unproven_executors(monkeypatch, caplog, pending, asset, service_first):
    host, _, _ = await setup_host()
    state = await ladder(monkeypatch, buys=5, skew=True)
    c = state.controller
    host.mm_session = SimpleNamespace(id='session', generation=3, status='running',
                                      request=SimpleNamespace(market_mode='spot'),
                                      catalogue=SimpleNamespace(drawdown_policy=lambda: None))
    assert host.mm_runtime_ready(controllers=[c])
    indices = {'buy': [0], 'sell': [5], 'both': [0, 1, 5, 6], 'cancel': [5], 'unsent': [5], 'refresh': [0, 5]}[pending]
    for offset, i in enumerate(indices):
        level = state.levels[i]
        if pending == 'refresh':
            level.executor.config.timestamp -= c.config.executor_refresh_time + offset
        elif pending == 'unsent':
            level.executor._open_order = None
            del state.connector.in_flight_orders[level.order.client_order_id]
        elif pending == 'cancel':
            level.order.current_state = OrderState.PENDING_CANCEL
        else:
            level.order.current_state = OrderState.PENDING_CREATE
            level.order.exchange_order_id = None
    c.executors_info = [level.executor.executor_info for level in state.levels]
    row = (dict(state.rows[0], availBal='999', availEq='999', frozenBal='1') if asset == 'BTC'
           else dict(state.rows[1], availBal='9990', availEq='9990', frozenBal='10'))
    await private_account_update(state.wallet, dict(uTime=str(state.stamp + 200), details=[row]))
    state.sync()
    assert not host.mm_runtime_ready(controllers=[c])
    if service_first:
        await host._withdraw_unverified_quotes([c], halted=False)
    actions = await state.run(report=not service_first)
    expected = set(indices)
    if asset == 'USDT':
        expected.update(range(5))
    assert {a.executor_id for a in actions} == {state.levels[i].executor.config.id for i in expected}
    assert len(actions) == len(expected)
    assert all(isinstance(a, StopExecutorAction) and a.keep_position for a in actions)
    assert c.session_admitted and not c.create_actions_proposal()
    assert not host.mm_runtime_ready(controllers=[c], opening=True)
    assert not host.mm_runtime_ready(controllers=[c])
    await host._withdraw_unverified_quotes([c], halted=False)
    assert not await state.run()
    records = [r for r in caplog.records if getattr(r, 'event', None) == 'mm_spot_withdrawal']
    assert len(records) == 1 and records[0].scope == 'selected_executors'
    payload = json.loads(ServiceFormatter('json', {}).format(records[0]))
    reasons = payload['withdrawal_reasons'].split(',')
    assert len(reasons) == len(expected)
    cause = {'cancel': 'pending_cancel', 'unsent': 'entry_not_submitted', 'refresh': 'quote_refresh'}
    assert reasons.count(cause.get(pending, 'pending_create')) == len(indices)
    assert reasons.count('quote_balance_unverified') == len(expected) - len(indices)


@pytest.mark.asyncio
@pytest.mark.parametrize('index', [0, 5], ids=['buy', 'sell'])
@pytest.mark.parametrize('case', ['cancel', 'late_fill', 'shortfall', 'invalid_ack'])
async def test_wallet_refresh_keeps_expired_level_reserved_until_ack(monkeypatch, index, case):
    state = await ladder(monkeypatch, buys=5)
    c = state.controller
    level = state.levels[index]
    level.executor.config.timestamp -= c.config.executor_refresh_time + 1
    await state.dispute(frame_offset=200)
    assert [a.executor_id for a in await state.run()] == [level.executor.config.id]
    deadline = c._quote_retention_deadline_ns
    level.executor.early_stop(keep_position=True)
    level.order.current_state = OrderState.PENDING_CANCEL
    assert not await state.run()
    assert c._quote_retention_deadline_ns == deadline
    assert not c.create_actions_proposal()
    if case == 'cancel':
        level.order.current_state = OrderState.CANCELED
        del state.connector.in_flight_orders[level.order.client_order_id]
        state.levels.remove(level)
        assert not await state.run()
        assert not c.create_actions_proposal()
        await read_wallet(state.wallet, state.stamp + 300, *state.rows)
        state.sync()
        replacements = await state.run()
        assert all(isinstance(action, CreateExecutorAction) for action in replacements)
        proposed = [action.executor_config.level_id for action in replacements]
        reserved = {row.executor.config.level_id for row in state.levels}
        if c.spot_depth_waiting:
            for action in replacements:
                entry = pending(monkeypatch, state, action)
                acknowledge(entry)
            proposed.extend(a.executor_config.level_id for a in await state.run())
        assert proposed.count(level.executor.config.level_id) == 1
        assert not set(proposed).intersection(reserved)
        return
    if case == 'late_fill':
        level.order.current_state = OrderState.PARTIALLY_FILLED
        level.order.executed_amount_base = Decimal('.01')
    elif case == 'shortfall':
        if index == 0:
            c.config.max_base_inventory = Decimal('1000.49')
        else:
            level.order._cash_sell_reserved_base = Decimal('999.61')
    elif case == 'invalid_ack':
        level.order.exchange_order_id = state.levels[1].order.exchange_order_id
    actions = await state.run()
    peers = [row for row in state.levels if row is not level]
    if case == 'late_fill':
        peers = [row for row in peers if row.order.trade_type == level.order.trade_type]
    assert {a.executor_id for a in actions} == {row.executor.config.id for row in peers}
    if case == 'shortfall':
        assert c.processed_data['retention_detail'] == ('inventory_cap' if index == 0 else 'base_reservation')


@pytest.mark.asyncio
@pytest.mark.parametrize('detail', ['entry_not_tracked', 'entry_scope_mismatch', 'entry_state_unverified',
                                    'entry_price_mismatch', 'entry_size_unverified', 'entry_fully_executed'])
async def test_wallet_entry_mismatch_logs_first_failed_check_without_authorizing_peers(monkeypatch, caplog, detail):
    state = await ladder(monkeypatch, buys=5)
    level = state.levels[3]
    order = level.order
    if detail == 'entry_not_tracked':
        del state.connector.in_flight_orders[order.client_order_id]
    elif detail == 'entry_scope_mismatch':
        order.trading_pair = 'OTHER-USDT'
    elif detail == 'entry_state_unverified':
        order.exchange_order_id = None
    elif detail == 'entry_price_mismatch':
        order.price += 1
    elif detail == 'entry_size_unverified':
        order.amount += 1
    else:
        order.executed_amount_base = order.amount
    await state.dispute(frame_offset=200)
    assert len(await state.run()) == 10
    record = next(r for r in caplog.records if getattr(r, 'event', None) == 'mm_spot_withdrawal')
    payload = json.loads(ServiceFormatter('json', {}).format(record))
    assert payload['retention_denial'] == 'order_identity'
    assert payload['retention_detail'] == detail
    refs = json.loads(payload['message'].removeprefix('Spot withdrawal requested '))
    assert payload['retention_executor'] == refs[3][1]
    assert level.executor.config.id not in json.dumps(payload)
    state.controller.processed_data['quote_guard'] = {'ready': False}
    assert state.controller.spot_quote_retention() is None
    assert 'retention_executor' not in state.controller.processed_data


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['orphan', 'attempted', 'restored', 'cap', 'duplicate', 'late_fill'])
async def test_empty_id_needs_positive_unsent_evidence_and_complete_reservations(monkeypatch, caplog, case):
    state = await ladder(monkeypatch, buys=5, skew=True)
    c = state.controller
    level = state.levels[0]
    if case == 'attempted':
        level.executor._entry_quote_prepared = True
    elif case == 'restored':
        level.executor._restored_pending_entry = level.order
    elif case == 'cap':
        c.config.max_base_inventory = Decimal('1000.49')
    elif case == 'duplicate':
        level.executor.config.id = state.levels[1].executor.config.id
    elif case == 'late_fill':
        level.order.executed_amount_base = Decimal('.01')
        level.executor._failed_orders.append(level.executor._open_order)
    level.executor._open_order = None
    if case != 'orphan':
        del state.connector.in_flight_orders[level.order.client_order_id]
    await state.dispute(frame_offset=200)
    actions = await state.run()
    assert {a.executor_id for a in actions} == {x.executor.config.id for x in state.levels}
    record = next(r for r in caplog.records if getattr(r, 'event', None) == 'mm_spot_withdrawal')
    assert record.scope == 'controller'
    expected = {'orphan': 'unmatched_orders', 'cap': 'collateral_unverified', 'duplicate': 'duplicate_executor'}
    payload = json.loads(ServiceFormatter('json', {}).format(record))
    assert payload['retention_denial'] == expected.get(case, 'order_identity')
    if case in ('attempted', 'restored', 'late_fill'):
        assert payload['retention_detail'] == 'entry_ids_missing'
    assert payload['withdrawal_reasons'].split(',') == [payload['retention_denial']] * len(actions)
    refs = json.loads(payload['message'].removeprefix('Spot withdrawal requested '))
    assert len(refs) == len(actions)
    if case == 'duplicate':
        assert refs[0][2]  # The second report supplied the order reference.


@pytest.mark.asyncio
@pytest.mark.parametrize('index', [0, 5])
async def test_late_ack_does_not_undo_stop_or_extend_wallet_proof(monkeypatch, index):
    state = await ladder(monkeypatch, buys=5, skew=True)
    c = state.controller
    now = state.wallet.balance_snapshot.read_started_ns + 100_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    level = state.levels[index]
    order, config = level.order, level.executor.config
    order.current_state = OrderState.PENDING_CREATE
    order.exchange_order_id = None
    await state.dispute(frame_offset=200)
    actions = await state.run()
    assert [a.executor_id for a in actions] == [config.id]
    deadline = c._quote_retention_deadline_ns
    now += 50_000_000
    order.current_state = OrderState.OPEN
    order.exchange_order_id = 'late-ack'
    assert not await state.run()
    assert not c._can_prepare_quote(config)
    order.current_state = OrderState.PENDING_CANCEL
    assert not await state.run()
    assert c._quote_retention_deadline_ns == deadline
    assert not c.create_actions_proposal()
    now = deadline
    actions = await state.run()
    assert len(actions) == 9 and all(isinstance(a, StopExecutorAction) for a in actions)
    assert config.id not in {a.executor_id for a in actions}


@pytest.mark.asyncio
@pytest.mark.parametrize('bad', [0, 5], ids=['buy', 'sell'])
@pytest.mark.parametrize('asset', ['BTC', 'USDT'])
@pytest.mark.parametrize('age_ms', [999, 1000])
async def test_quote_policy_is_local_but_wallet_expiry_fences_every_level(monkeypatch, caplog, bad, asset, age_ms):
    state = await ladder(monkeypatch, buys=5, skew=True)
    c = state.controller
    c.config.spread_policy = SpreadPolicyConfig(fee_floor=True)
    c._spread_policy = SpreadPolicy(c.config.spread_policy)
    state.connector.get_fee.return_value = AddedToCostTradeFee(percent=Decimal('.0008'))
    now = state.wallet.balance_snapshot.read_started_ns + age_ms * 1_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    level = state.levels[bad]
    level.executor.config.entry_price = level.order.price = Decimal('99.95' if bad == 0 else '100.05')
    row = (dict(state.rows[0], availBal='999', availEq='999', frozenBal='1') if asset == 'BTC'
           else dict(state.rows[1], availBal='9990', availEq='9990', frozenBal='10'))
    await private_account_update(state.wallet, dict(uTime=str(state.stamp + 200), details=[row]))
    state.sync()
    actions = await state.run()
    expected = {bad}
    if asset == 'USDT':
        expected.update(range(5))
    if age_ms == 1000:
        expected = set(range(10))
    assert {a.executor_id for a in actions} == {state.levels[i].executor.config.id for i in expected}
    assert all(isinstance(a, StopExecutorAction) and a.keep_position for a in actions)
    assert not c.create_actions_proposal()
    record = next(r for r in caplog.records if getattr(r, 'event', None) == 'mm_spot_withdrawal')
    if age_ms == 1000:
        assert record.retention_denial == 'collateral_unverified'
        assert json.loads(ServiceFormatter('json', {}).format(record))['retention_detail'] == 'signed_read_expired'
    else:
        assert record.withdrawal_reasons.split(',').count('quote_policy') == 1
        assert not await state.run()
        now += 1_000_000
        assert len(await state.run()) == 10 - len(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['cap', 'partial', 'only_price'])
async def test_service_reserves_invalid_quote_until_cancel_ack(monkeypatch, case):
    host, _, _ = await setup_host()
    state = await ladder(monkeypatch, buys=5, skew=True)
    c = state.controller
    host.mm_session = SimpleNamespace(id='session', generation=3, status='running',
                                      request=SimpleNamespace(market_mode='spot'),
                                      catalogue=SimpleNamespace(drawdown_policy=lambda: None))
    c.config.max_base_inventory = Decimal('1000.49' if case == 'cap' else '1000.5')
    level = state.levels[0]
    level.executor.config.entry_price = level.order.price = Decimal('201')
    if case == 'partial':
        level.order.current_state = OrderState.PARTIALLY_FILLED
        level.order.executed_amount_base = Decimal('.01')
    await state.dispute(frame_offset=200)
    c.executors_info = [item.executor.executor_info for item in state.levels]
    assert not host.mm_runtime_ready(controllers=[c])
    await host._withdraw_unverified_quotes([c], halted=False)
    count = {'cap': 10, 'partial': 5, 'only_price': 1}[case]
    assert {a.executor_id for a in c.actions_queue.get_nowait()} == {x.executor.config.id for x in state.levels[:count]}
    assert c.session_admitted is (case != 'cap')
    if case == 'cap':
        assert c.processed_data['retention_detail'] == 'inventory_cap'
    assert not host.mm_runtime_ready(controllers=[c], opening=True)


@pytest.mark.asyncio
async def test_spot_wallet_prefetch_reuses_serial_reader_without_extending_old_proof(monkeypatch):
    state = await ladder(monkeypatch, buys=5, skew=True)
    c, wallet = state.controller, state.wallet
    c.market_data_provider.connectors = {'okx': wallet}
    wallet.in_flight_orders.update(state.connector.in_flight_orders)
    wallet._time_synchronizer.add_time_offset_ms_sample(100)
    start = wallet.balance_snapshot.read_started_ns
    now = start + 600_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    c.update_interval = 5
    waits = []
    original = asyncio.wait_for

    async def capture(coro, timeout):
        waits.append(timeout)
        return await original(coro, timeout)

    monkeypatch.setattr(asyncio, 'wait_for', capture)
    c._executor_progress.set()
    await c._wait_for_control_tick()
    assert waits == [pytest.approx(.1)]
    poll = wallet._poll_notifier
    assert not poll.is_set()
    now += 100_000_000
    await c._wait_for_control_tick()
    assert poll.is_set() and poll.wallet_refresh and not poll.full_poll
    assert wallet.balance_snapshot.read_started_ns == start
    poll.clear()
    poll.refresh.clear()
    poll.consume_wallet_refresh()
    # Failed or discarded read must not create a busy retry or renew the snapshot.
    await c._wait_for_control_tick()
    assert not poll.is_set()
    assert wallet.balance_snapshot.read_started_ns == start
    await read_wallet(wallet, state.stamp + 200, *state.rows)
    now += 700_000_000
    await c._wait_for_control_tick()
    assert poll.is_set() and not poll.full_poll
    wallet._api_get.reset_mock()
    await wallet._run_status_poll(poll)
    wallet._api_get.assert_awaited_once()
    assert wallet.balance_snapshot.read_started_ns == now
    assert not poll.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('blocker', ['full', 'fill', 'read', 'dispute', 'stopped', 'shared', 'empty', 'clock', 'throttled'])
async def test_spot_wallet_prefetch_respects_scope_and_urgent_reads(monkeypatch, blocker):
    state = await ladder(monkeypatch, buys=5)
    c, wallet = state.controller, state.wallet
    c.market_data_provider.connectors = {'okx': wallet}
    wallet.in_flight_orders.update(state.connector.in_flight_orders)
    now = wallet.balance_snapshot.read_started_ns + 750_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    poll = wallet._poll_notifier
    if blocker != 'clock':
        wallet._time_synchronizer.add_time_offset_ms_sample(100)
    if blocker == 'full':
        poll.set()
    elif blocker == 'fill':
        wallet.request_fill_confirmation(now)
    elif blocker == 'dispute':
        await state.dispute(frame_offset=200)
    elif blocker == 'read':
        await wallet._balance_read_lock.acquire()
    elif blocker == 'stopped':
        c.revoke_session()
    elif blocker == 'shared':
        c.market_data_provider.connectors['okx_perpetual'] = SimpleNamespace()
    elif blocker == 'empty':
        wallet.in_flight_orders.clear()
    elif blocker == 'throttled':
        monkeypatch.setattr(wallet.throttler, 'execute_task', lambda *args: SimpleNamespace(within_capacity=lambda: False))
    before = (poll.is_set(), poll.full_poll, poll.refresh.is_set(), poll.wallet_refresh)
    c._executor_progress.set()
    await c._wait_for_control_tick()
    assert before == (poll.is_set(), poll.full_poll, poll.refresh.is_set(), poll.wallet_refresh)


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['renewed', 'regressed', 'in_flight'])
async def test_only_completed_signed_prefetch_can_protect_live_peers_after_original_expiry(monkeypatch, outcome):
    state = await ladder(monkeypatch, buys=5, skew=True)
    wallet = state.wallet
    wallet.in_flight_orders.update(state.connector.in_flight_orders)
    wallet._time_synchronizer.add_time_offset_ms_sample(100)
    original = wallet.balance_snapshot
    now = original.read_started_ns + 700_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    wallet.prefetch_quote_wallet('BTC-USDT')
    poll = wallet._poll_notifier
    assert poll.is_set() and not poll.full_poll
    if outcome != 'in_flight':
        reply = state.stamp + (200 if outcome == 'renewed' else 50)
        wallet._api_get.return_value = dict(code='0', data=[dict(uTime=str(reply), details=state.rows)])
        wallet._api_get.reset_mock()
        await wallet._run_status_poll(poll)
        wallet._api_get.assert_awaited_once()
    now += 400_000_000
    await state.dispute(frame_offset=300, availBal='999', availEq='999', frozenBal='1')
    actions = await state.run()
    assert not state.controller.create_actions_proposal()
    if outcome == 'renewed':
        assert wallet.balance_snapshot.read_started_ns == original.read_started_ns + 700_000_000
        assert actions == []
        assert state.controller._quote_retention_deadline_ns == now + 300_000_000
    else:
        assert wallet.balance_snapshot is original
        assert len(actions) == 10
        assert state.controller.processed_data['retention_detail'] == 'signed_read_expired'


@pytest.mark.asyncio
@pytest.mark.parametrize('index', [0, 5], ids=['buy', 'sell'])
@pytest.mark.parametrize('case', ['open', 'pending', 'repriced', 'wrong_generation', 'foreign', 'retry', 'duplicate',
                                  'cap', 'amount_increase', 'cost_increase', 'partial', 'restored', 'extra_native'])
async def test_initial_entry_can_reach_tracker_before_next_native_report(monkeypatch, caplog, index, case):
    from hummingbot.strategy.strategy_v2_base import StrategyV2Base

    state = await ladder(monkeypatch, buys=5, skew=True)
    c = state.controller
    level = state.levels[index]
    executor, order = level.executor, level.order
    tracked, executor._open_order = executor._open_order, None
    published = [x.executor.executor_info for x in state.levels]
    assert published[index].custom_info['entry_not_submitted']
    executor._open_order = tracked
    executor._entry_quote_prepared = True
    active = [x.executor for x in state.levels]
    level.orchestrator.active_executors[c.config.id] = active
    if case == 'pending':
        order.exchange_order_id = None
        order.current_state = OrderState.PENDING_CREATE
    elif case == 'repriced':
        order.amount = Decimal('.09')
        order.price += Decimal('-.1' if index == 0 else '.1')
        executor.config = executor.config.model_copy(update=dict(entry_price=order.price, amount=order.amount))
    elif case == 'wrong_generation':
        executor.config = executor.config.model_copy(update=dict(mm_generation=2))
    elif case == 'foreign':
        active.remove(executor)
    elif case == 'retry':
        executor._failed_orders.append(TrackedOrder('previous'))
    elif case == 'duplicate':
        active.append(executor)
    elif case == 'cap':
        c.config.max_base_inventory = Decimal('1000.49')
    elif case == 'amount_increase':
        order.amount = Decimal('.11')
        executor.config = executor.config.model_copy(update=dict(amount=order.amount))
    elif case == 'cost_increase':
        order.price += Decimal('.01')
        executor.config = executor.config.model_copy(update=dict(entry_price=order.price))
    elif case == 'partial':
        order.current_state = OrderState.PARTIALLY_FILLED
        order.executed_amount_base = Decimal('.01')
    elif case == 'restored':
        executor._restored_pending_entry = order
    elif case == 'extra_native':
        state.connector.in_flight_orders['foreign'] = order
    c.executors_info = published
    level.strategy.executor_orchestrator = level.orchestrator
    StrategyV2Base.add_controller(level.strategy, SimpleNamespace(
        id=c.config.id, get_controller_class=lambda: lambda *args: c, runtime_config_managed=True))
    await state.dispute(frame_offset=200)
    await c.control_task()
    actions = [] if c.actions_queue.empty() else c.actions_queue.get_nowait()
    expected = state.levels
    if case in ('open', 'repriced'):
        expected = []
    elif case == 'pending':
        expected = [level]
        record, = [r for r in caplog.records if getattr(r, 'event', None) == 'mm_spot_withdrawal']
        assert json.loads(record.getMessage().removeprefix('Spot withdrawal requested '))[0][2]
    elif case == 'partial':
        expected = [x for x in state.levels if x.order.trade_type == order.trade_type]
    assert {a.executor_id for a in actions} == {x.executor.config.id for x in expected}
    assert all(isinstance(a, StopExecutorAction) and a.keep_position for a in actions)
    assert not c.create_actions_proposal()
    assert c.executors_info is published and published[index].custom_info['order_ids'] == []


def publish_completion(state, order, *, repeat=False, conflict=None):
    # Use the native event bus: every executor hears the same completion.
    state.connector.add_listener.side_effect = state.wallet.add_listener
    state.connector.remove_listener.side_effect = state.wallet.remove_listener
    state.connector._order_tracker.fetch_order.return_value = order
    for level in state.levels:
        level.executor.register_events()
    try:
        tag, event = state.wallet._order_tracker._completion_event(order)
        state.wallet.trigger_event(tag, event)
        if repeat or conflict:
            if conflict == 'quantity':
                event.base_asset_amount /= 2
            if conflict == 'venue':
                event.exchange_order_id = 'different'
            state.wallet.trigger_event(tag, event)
    finally:
        for level in state.levels:
            level.executor.unregister_events()


def publish_peer_completion(state):
    order = copy(state.levels[1].order)
    order.client_order_id = 'another-level'
    order.exchange_order_id = 'another-venue-id'
    order.executed_amount_base = order.amount
    order.executed_amount_quote = order.amount * order.price
    order.current_state = OrderState.FILLED
    publish_completion(state, order)
    state.connector._order_tracker.fetch_order.return_value = None


async def wallet_mark_with_fills(monkeypatch, side, case, *, buys=5, quote_free='9900', full_ladder=False,
                                 base_free=None, fill_clocks=None, delivery=None):
    from test.hummingbot.strategy_v2.controllers.test_inventory_cap_lifecycle import fill

    from hummingbot.core.data_type import in_flight_order
    from hummingbot.core.entry_fill_guard import EntryFillEvidence, retain_entry_fill
    from hummingbot.core.okx_fill_proof import order_evidence, record_spot_fill_receipt

    state = await ladder(monkeypatch, buys=buys, skew=True, full_ladder=full_ladder)
    guard = committed_buy_guard(state, monkeypatch)
    c, connector, wallet = state.controller, state.connector, state.wallet
    owner = state.levels[0].orchestrator
    owner.active_executors[c.config.id] = [x.executor for x in state.levels]
    c.bind_spot_entries(lambda ids: owner.spot_entries(c.config.id, ids),
                        lambda entries: owner.spot_retention_entries(c.config.id, entries))
    now = wallet.balance_snapshot.read_started_ns + 20_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    monkeypatch.setattr(in_flight_order, 'monotonic_ns', lambda: now)
    native = state.stamp + 200
    pair = c.config.trading_pair
    base = state.rows[0]
    if base_free is not None:
        base = dict(base, uTime=str(state.stamp + 100), availBal=base_free, availEq=base_free, frozenBal='0')
        if case == 'base_excess':
            set_base_lot(state)
            base['frozenBal'] = '2.000000001'
        await read_wallet(wallet, state.stamp + 110, base, state.rows[1])
        state.sync()
        now += 1_000_000
    if fill_clocks:
        # Move the signed response to the execution clock used by fill().
        base_ms, native = fill_clocks
        monkeypatch.setattr(time, 'time', lambda: (native + 150) / 1000)
        set_base_lot(state)
        base = dict(base, uTime=str(base_ms), frozenBal=str(Decimal(base['cashBal']) - Decimal(base['availBal']) + Decimal('1e-9')))
    # Both transports start with the same cash principal and available cash.
    free = quote_free
    if case == 'short_without_credit':
        if side == TradeType.SELL:
            free = '55'  # Covers the ladder only if the pending SELL is credited.
        else:
            base = dict(base, availBal='.55', availEq='.55', frozenBal='999.45')
    private = dict(state.rows[1], uTime=str(native), availBal=free, availEq=free, frozenBal='99')
    signed = dict(private, eq='9999', frozenBal='98')
    if case in ('rest_lower', 'rest_short', 'buy_ack', 'expiry') or (full_ladder and case in ('missing_ack', 'stop')):
        signed['availEq'] = '100' if case == 'rest_short' else '9899'
    elif case in ('ws_lower', 'ws_short'):
        private['availEq'] = '100' if case == 'ws_short' else '9899'
    elif case == 'changed_cash':
        signed['cashBal'] = '9999'
    elif case == 'changed_available':
        signed['availBal'] = '9899'
    frame = dict(details=[private])
    if case != 'missing_frame':
        frame['uTime'] = str(native + 50)
    levels = [x for x in state.levels if x.order.trade_type == side]
    peers = [x for x in state.levels if x.order.trade_type != side]
    filled = levels[:2] if case == 'two_fills' else levels[:1]
    if case == 'both_sides':
        filled.append(peers[0])
    if case == 'unproven_partial':
        levels[1].order.current_state = OrderState.PARTIALLY_FILLED
        levels[1].order.executed_amount_base = Decimal('.01')
    if case == 'pending_peer':
        peers[0].order.current_state = OrderState.PENDING_CREATE
        peers[0].order.exchange_order_id = None

    def record_fills():
        nonlocal now
        for i, level in enumerate(filled):
            now += 1_000_000
            order, entry = level.order, level.executor.config
            order._local_quote_scope = (('session', 3), c.config.id, entry.id, entry.level_id)
            assert fill(order, str(i + 1), order.amount)
            if case == 'wrong_credit':
                order.executed_amount_quote /= 2
            if case in ('settled', 'expired_settled'):
                order.current_state = OrderState.FILLED
                del connector.in_flight_orders[order.client_order_id]
                order._managed_terminal_proved = True
                connector._order_tracker.fetch_cached_order.return_value = order
                connector._settled_cache_entry.side_effect = lambda item: okx_account_poll.OKXAccountPolling._settled_cache_entry(
                    connector, item)
                order_evidence(order).observe(dict(ordId=order.exchange_order_id, uTime='1001000'), OrderState.FILLED, order.amount)
            elif case != 'unproved':
                record_spot_fill_receipt(order, order.order_fills[str(i + 1)])
            evidence = EntryFillEvidence.from_orders([order])
            retain_entry_fill(wallet, pair, order.trade_type, evidence)
            other = TradeType.SELL if side == TradeType.BUY else TradeType.BUY
            scope = ('ETH-USDT' if case == 'foreign' else pair,
                     other if case == 'wrong_side' else order.trade_type, evidence.timestamp)
            wallet.request_fill_confirmation(evidence.received_ns + int(case == 'different_receipt'),
                                             scope=None if case == 'unknown' else scope)
            if case == 'unrelated_fence':
                retain_entry_fill(wallet, pair, other, evidence)

    if case in ('before_read', 'private_mark'):
        record_fills()

    async def request(**kwargs):
        nonlocal now
        if case != 'before_read':
            record_fills()
        await private_account_update(wallet, frame)
        now += 5_000_000
        return dict(code='0', data=[dict(uTime=str(native + 100), details=[base, signed])])

    if delivery:
        # Demo 00647. WS envelopes dated 103 ms and 4 ms before the
        # signed response can be delivered on either side of that read.
        native = 1000999 if case == 'earlier_currency' else 1001000
        monkeypatch.setattr(time, 'time', lambda: (native + 200) / 1000)
        signed.update(uTime=str(native))
        base = dict(base, uTime=str(native))
        changes = {'debit': dict(cashBal='9999'), 'short': dict(availEq='20'),
                   'allocation': dict(availBal='9899'), 'excess': dict(frozenBal='101'),
                   'limit': dict(availEq='9899')}
        frames = {
            'a': dict(uTime=str(native + 75), details=[dict(signed, eq='10000', frozenBal='99')]),
            'b': dict(uTime=str(native + 174), details=[
                {**signed, 'eq': '9998', 'frozenBal': '97', **changes.get(case, {})}]),
        }
        first, last = delivery.split('r')

        async def deliver(sequence):
            nonlocal now
            for key in sequence:
                now += 2_000_000
                await private_account_update(wallet, frames[key])

        async def overlapping_read(**kwargs):
            record_fills()
            await deliver(first)
            return dict(code='0', data=[dict(uTime=str(native + 178), details=[base, signed])])

        wallet._api_get = overlapping_read
        await wallet._update_balances()
        await deliver(last)
    elif case in ('delayed_mark', 'predates_fill'):
        # Receive the execution after the signed snapshot, then a trailing
        # WS valuation for that same currency clock.
        native = 1000999 if case == 'predates_fill' else 1001000
        monkeypatch.setattr(time, 'time', lambda: (native + 200) / 1000)
        signed.update(uTime=str(native))
        base = dict(base, uTime=str(native))
        await read_wallet(wallet, native + 177, base, signed)
        record_fills()
        now += 5_000_000
        await private_account_update(wallet, dict(uTime=str(native + 92), details=[dict(signed, eq='10000', frozenBal='99')]))
    elif case == 'private_mark':
        mark = dict(state.rows[1], eq='10001')
        await private_account_update(wallet, dict(uTime=str(native + 50), details=[mark]))
    else:
        wallet._api_get = request
        await wallet._update_balances()
    if case == 'changed_fence':
        retain_entry_fill(wallet, pair, side, EntryFillEvidence(1002, now, 2))
    elif case == 'missing_reservation':
        if side == TradeType.SELL:
            guard.projection.reservations.pop(peers[0].order.client_order_id)
        else:
            del peers[0].order._cash_sell_reserved_base
    elif case == 'expired_settled':
        now += 296_000_000  # Fill deadline expires before the wallet deadline.
    elif case == 'later_fill':
        wallet.request_fill_confirmation(now, scope=(pair, side, 1002))
    elif case == 'lost_waiter':
        wallet._pending_fill_checks.clear()
        wallet._fill_confirmation_pending = False
    elif case == 'expired':
        now += 300_000_000
    elif case == 'echo':
        await private_account_update(wallet, frame)
    state.sync()
    connector._fill_confirmation_pending = wallet._fill_confirmation_pending
    connector._pending_fill_checks = wallet._pending_fill_checks
    connector._mm_entry_fills = wallet._mm_entry_fills
    return state, guard, peers, now, base, signed


def acknowledge_ladder(state, guard):
    from hummingbot.core.order_submission_guard import spot_wallet_ack_key

    owner = guard.owner
    owner.owner_uuid, owner.generation, owner.mm_wallet_scope = 'owner', 7, ('session', 3)
    owner.automatic_recovery.quarantined = set()
    for level in state.levels:
        order, cfg = level.order, level.executor.config
        order._managed_recovery_order = True
        order._local_quote_scope = (owner.mm_wallet_scope, state.controller.config.id, cfg.id, cfg.level_id)
        order._spot_wallet_ack = spot_wallet_ack_key(owner, order, settled_scope=owner.mm_wallet_scope)


def record_pending_buy_fill(state, guard):
    order = state.levels[0].order
    trade, = order.order_fills.values()
    guard.projection.add_fill(dict(market='okx', symbol=order.trading_pair, order_id=order.client_order_id,
                                   exchange_trade_id=trade.trade_id, timestamp=1001000, trade_type='BUY',
                                   amount=trade.fill_base_amount, price=trade.fill_price, trade_fee=trade.fee.to_json()))
    guard.mark_terminal_pending(order.client_order_id)
    guard.projection.advance(1001001)


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('case', ['rest_lower', 'no_ack', 'no_buy_ack', 'short', 'base_excess', 'changed_fence', 'expired'])
async def test_signed_base_residual_during_fill_requires_independent_peer_cover(monkeypatch, side, case):
    # A signed base balance can include cash outside the usable and frozen buckets.
    # Cover all SELLs from usable cash alone, excluding any unconfirmed BUY credit.
    short = '1.05' if side == TradeType.BUY else '.85'
    state, guard, _, now, _, _ = await wallet_mark_with_fills(
        monkeypatch, side, case, buys=10, full_ladder=True, base_free=short if case == 'short' else '998')
    acknowledge_ladder(state, guard)
    if side == TradeType.BUY:
        record_pending_buy_fill(state, guard)
    c = state.controller
    c.executors_info = [level.executor.executor_info for level in state.levels]
    expected = {x.executor.config.id for x in state.levels if not x.order.order_fills}
    if case in ('no_ack', 'no_buy_ack'):
        peer = state.levels[-1 if case == 'no_ack' else 1]
        del peer.order._spot_wallet_ack
        expected.remove(peer.executor.config.id)
    elif case in ('changed_fence', 'base_excess', 'expired'):
        expected.clear()
    elif case == 'short':
        expected -= {x.executor.config.id for x in state.levels[10:]}
    before = guard.projection.status(), set(guard.terminal_pending), set(state.wallet._pending_fill_checks)
    plan = c.spot_quote_retention()
    assert (plan.keep if plan else set()) == expected, c.processed_data
    assert not c.create_actions_proposal()
    assert not okx_account_observations.balance_trusted(state.wallet, 'USDT')
    assert before == (guard.projection.status(), set(guard.terminal_pending), set(state.wallet._pending_fill_checks))
    if expected:
        assert now < plan.deadline_ns <= state.wallet.balance_faults['USDT'].retention_deadline_ns
        use_wallet_clock(monkeypatch, lambda: plan.deadline_ns)
        assert not c.spot_quote_retention()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'equity', 'rest_lower', 'ws_lower', 'rest_short', 'ws_short', 'missing_ack', 'buy_ack', 'expiry', 'stop',
    'changed_cash', 'changed_available', 'foreign', 'different_receipt', 'unproved', 'lost_owner',
])
async def test_sell_fill_during_signed_usdt_read_checks_each_of_twenty_levels(monkeypatch, case):
    # Demo 00618. A signed read and a private update agree on available cash,
    # but the lower equity limit can differ. Neither view can fund a new order.
    state, guard, _, now, _, _ = await wallet_mark_with_fills(
        monkeypatch, TradeType.SELL, case, buys=10, full_ladder=True)
    acknowledge_ladder(state, guard)
    c = state.controller
    if case in ('missing_ack', 'buy_ack'):
        index = 0 if case == 'buy_ack' else -1
        del state.levels[index].order._spot_wallet_ack
    elif case == 'lost_owner':
        guard.owner.lost = True
    before = guard.projection.status(), set(state.wallet._pending_fill_checks)
    c.executors_info = [level.executor.executor_info for level in state.levels]
    plan = c.spot_quote_retention()
    live = {level.executor.config.id for level in state.levels if not level.order.order_fills}
    if case in ('changed_cash', 'changed_available', 'foreign', 'different_receipt', 'unproved', 'lost_owner'):
        live.clear()
    elif case in ('rest_short', 'ws_short'):
        live -= {level.executor.config.id for level in state.levels[:10]}
    elif case in ('missing_ack', 'buy_ack'):
        live.remove(state.levels[index].executor.config.id)
    assert (plan.keep if plan else set()) == live, c.processed_data
    if case in ('missing_ack', 'buy_ack'):
        assert plan.withdrawals[state.levels[index].executor.config.id] == 'ack_unverified'
    if case in ('different_receipt', 'foreign'):
        assert c.processed_data['wallet_fault_cause'] == 'fill_handoff_mismatch'
    if case == 'expiry':
        assert now < plan.deadline_ns <= now + 300_000_000
        use_wallet_clock(monkeypatch, lambda: plan.deadline_ns)
        assert not c.spot_quote_retention()
    elif case == 'stop':
        assert live <= {a.executor_id for a in c.stop_quote_actions(reason='session_not_admitted')}
    else:
        actions = await state.run()
        assert {a.executor_id for a in actions} == {x.executor.config.id for x in state.levels} - live
    assert before == (guard.projection.status(), set(state.wallet._pending_fill_checks))
    assert not okx_account_observations.balance_trusted(state.wallet, 'USDT')
    assert not c.create_actions_proposal()


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('case', ['resolved', 'no_ack', 'foreign', 'other_side', 'requeued', 'later', 'unresolved', 'missing_base',
                                  'post_read_retry', 'new_fill', 'read_cancelled', 'read_error', 'deadline'])
async def test_resolved_fill_in_running_read_cannot_withdraw_the_next_ladder(monkeypatch, caplog, side, case):
    from hummingbot.core.entry_fill_guard import EntryFillEvidence, retain_entry_fill

    state = await ladder(monkeypatch, buys=10, skew=True, full_ladder=True)
    guard = committed_buy_guard(state, monkeypatch)
    acknowledge_ladder(state, guard)
    wallet, c = state.wallet, state.controller
    if case == 'no_ack':
        del state.levels[-1].order._spot_wallet_ack
    pair = c.config.trading_pair
    other_side = TradeType.SELL if side == TradeType.BUY else TradeType.BUY
    native = state.stamp + 200
    base = dict(state.rows[0], uTime=str(native))
    private = dict(state.rows[1], uTime=str(native), availBal='9900', availEq='9900', frozenBal='99')
    signed = dict(private, eq='9999', frozenBal='98')
    evidence = EntryFillEvidence((native - 50) / 1000, time.monotonic_ns(), 1)
    retain_entry_fill(wallet, pair, side, evidence)
    received, scope = evidence.confirmation_key(pair, side)
    wallet.request_fill_confirmation(received, scope=scope)
    if case in ('foreign', 'other_side'):
        wallet.request_fill_confirmation(received, scope=(
            'ETH-USDT' if case == 'foreign' else pair, other_side if case == 'other_side' else side, evidence.timestamp))

    async def request(**kwargs):
        assert (received, scope) in wallet._reading_fill_checks
        await private_account_update(wallet, dict(uTime=str(native + 50), details=(
            [private] if case == 'missing_base' else [base, private])))
        if case != 'unresolved':
            # Both currencies must have advanced before the executor can retire.
            reason = evidence.wait(wallet, 'okx', pair, side, 1000., 5., {'okx': wallet})
            assert reason == ('base' if case == 'missing_base' else None)
            assert wallet.fill_confirmation_scheduled((received, scope))
            assert (received, scope) in okx_account_observations._spot_fill_checks(wallet)
            if case == 'read_cancelled':
                raise asyncio.CancelledError
            if case == 'read_error':
                raise IOError('balance read failed')
        if case in ('requeued', 'later'):
            wallet.request_fill_confirmation(received + int(case == 'later'), scope=scope)
        return dict(code='0', data=[dict(uTime=str(native + 100), details=[base, signed])])

    wallet._api_get = request
    if case in ('read_cancelled', 'read_error'):
        with pytest.raises(asyncio.CancelledError if case == 'read_cancelled' else IOError):
            await wallet._update_balances()
        assert not wallet._reading_fill_checks and not wallet._resolved_reading_fill_checks
        return
    await wallet._update_balances()
    assert not wallet._reading_fill_checks and not wallet._resolved_reading_fill_checks
    if case == 'post_read_retry':
        wallet.request_fill_confirmation(received, scope=scope)
    if case == 'new_fill':
        retain_entry_fill(wallet, pair, side, EntryFillEvidence(evidence.timestamp + .1, received + 1, 2))
    state.sync()
    state.connector._mm_entry_fills = wallet._mm_entry_fills
    state.connector._pending_fill_checks = wallet._pending_fill_checks
    state.connector._fill_confirmation_pending = wallet._fill_confirmation_pending
    before = guard.projection.status()
    actions = await state.run()
    assert len(actions) == {'resolved': 0, 'deadline': 0, 'no_ack': 1}.get(case, 20), c.processed_data
    if case == 'deadline':
        use_wallet_clock(monkeypatch, lambda: wallet.balance_faults['USDT'].retention_deadline_ns)
        assert not c.spot_quote_retention()
    if case == 'resolved':
        record, = [r for r in caplog.records if getattr(r, 'reason_code', None) == 'wallet_signed_dispute']
        payload = json.loads(ServiceFormatter('json', {}).format(record))
        assert payload['wallet_resolved_fill_checks'] == 1
        assert not payload.get('wallet_overlap_fill_checks')
    if case in ('post_read_retry', 'new_fill'):
        assert c.processed_data['wallet_fault_cause'] == 'fill_scope_changed'
    if case == 'no_ack':
        assert actions[0].executor_id == state.levels[-1].executor.config.id
        withdrawal, = [r for r in caplog.records if getattr(r, 'event', None) == 'mm_spot_withdrawal']
        assert withdrawal.withdrawal_decisions == 'ack_unverified'
    assert not okx_account_observations.balance_trusted(wallet, 'USDT')
    assert not c.create_actions_proposal()
    assert guard.projection.status() == before


UNVERIFIED_SELL_PEERS = ('missing_ack', 'quarantined', 'wrong_ack', 'another_level', 'foreign_scope', 'missing_proof',
                         '_terminal_proof_active', '_terminal_proof_pending', '_restored_fill_receipts_pending')


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'tracked', 'settled', 'two_fills', 'in_read', 'private_mark', 'mixed', 'short_fees', 'missing_hold',
    'wrong_generation', 'lost_owner', 'stopping', 'changed_fence', 'unproved', 'unproven_partial',
    'both_sides', 'wrong_side', 'later_fill', 'expired', 'expired_settled', 'changed_cash', 'stop', 'deadline',
    *UNVERIFIED_SELL_PEERS,
])
async def test_sell_fill_keeps_only_acknowledged_peers_with_independent_base_cover(monkeypatch, case, caplog):
    # One committed SELL and nine resting SELLs. A USDT mark is disputed
    # while the account still owes confirmation of the execution.
    state, guard, _, now, _, _ = await wallet_mark_with_fills(
        monkeypatch, TradeType.SELL, case, buys=5 if case in ('mixed', 'both_sides') else 0)
    c, owner, connector = state.controller, guard.owner, state.connector
    acknowledge_ladder(state, guard)
    peer = state.levels[-1].order
    if case == 'short_fees':
        peer._cash_sell_reserved_base = Decimal('999.11')
    elif case == 'missing_hold':
        del peer._cash_sell_reserved_base
    elif case == 'quarantined':
        owner.automatic_recovery.quarantined.add(peer.client_order_id)
    elif case == 'wrong_ack':
        peer._spot_wallet_ack = state.levels[-2].order._spot_wallet_ack
    elif case == 'another_level':
        peer._local_quote_scope = state.levels[-2].order._local_quote_scope
    elif case == 'foreign_scope':
        owner.intent_scopes[peer.client_order_id] = ('session', 4)
    elif case == 'missing_proof':
        peer._managed_recovery_order = False
    elif case.startswith('_'):
        setattr(peer, case, True)
    elif case == 'wrong_generation':
        owner.mm_wallet_scope = ('session', 4)
    elif case == 'missing_ack':
        peer._spot_wallet_ack = None
    elif case == 'lost_owner':
        owner.lost = True
    elif case == 'stopping':
        owner.allow_new_orders = False
    elif case == 'in_read':
        connector._reading_fill_checks = frozenset(connector._pending_fill_checks)
        connector._pending_fill_checks = set()
        connector._fill_confirmation_pending = False

    c.executors_info = [level.executor.executor_info for level in state.levels]
    before = (dict(connector.in_flight_orders), set(state.wallet._pending_fill_checks), guard.projection.status())
    plan = c.spot_quote_retention()
    keep = set()
    unverified_peer = case in UNVERIFIED_SELL_PEERS
    if unverified_peer or case in ('tracked', 'settled', 'two_fills', 'in_read', 'private_mark', 'mixed', 'stop', 'deadline'):
        keep = {level.executor.config.id for level in state.levels
                if not level.order.order_fills and not (unverified_peer and level.order is peer)}
    assert (plan.keep if plan else set()) == keep, c.processed_data
    if keep:
        assert now < plan.deadline_ns <= state.wallet.balance_faults['USDT'].retention_deadline_ns
        stops = await state.run()
        assert not keep.intersection(action.executor_id for action in stops)
        if case == 'tracked':
            record, = [r for r in caplog.records if getattr(r, 'event', None) == 'mm_spot_withdrawal']
            assert record.wallet_retained_sell_peers == 9
        assert not c.create_actions_proposal()
        assert not okx_account_observations.balance_trusted(state.wallet, 'USDT')
        if case == 'deadline':
            use_wallet_clock(monkeypatch, lambda: plan.deadline_ns)
            assert not c.spot_quote_retention()
        if case == 'stop':
            assert keep <= {a.executor_id for a in c.stop_quote_actions(reason='session_not_admitted')}
    assert before == (dict(connector.in_flight_orders), set(state.wallet._pending_fill_checks), guard.projection.status())


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'tracked', 'settled', 'released', 'two_fills', 'future', 'missing_receipt', 'wrong_fee', 'wrong_scope',
    'missing_ack', 'pending_peer', 'unrelated_terminal', 'lost_owner', 'short_fees', 'inventory', 'expired',
    'cap', 'changed_fence', 'restored', 'missing_hold', 'mixed', 'deadline', 'stop', 'same_cost', 'rest_lower', 'ws_lower',
])
async def test_signed_wallet_overlap_does_not_cascade_a_proved_fill_into_nine_buy_cancels(monkeypatch, case):
    # The ten BUYs cost 99.45 before fees and 100.4445 including the allowance.
    # A future receipt already charges its hold. Counting it twice would exceed 101.
    scenario = {'released': 'settled', 'pending_peer': 'tracked'}.get(case, case)
    free = {'short_fees': '99.5', 'same_cost': '101'}.get(case, '9900')
    state, guard, _, now, _, _ = await wallet_mark_with_fills(
        monkeypatch, TradeType.BUY, scenario, buys=5 if case == 'mixed' else 10, quote_free=free)
    c, projection = state.controller, guard.projection
    if case in ('rest_lower', 'ws_lower'):
        acknowledge_ladder(state, guard)
    filled = [level.order for level in state.levels if level.order.order_fills]
    for order in filled:
        trade, = order.order_fills.values()
        if case != 'missing_receipt':
            projection.add_fill(dict(market='okx', symbol=order.trading_pair, order_id=order.client_order_id,
                                     exchange_trade_id=trade.trade_id, timestamp=1001000, trade_type='BUY',
                                     amount=trade.fill_base_amount, price=trade.fill_price,
                                     trade_fee=(AddedToCostTradeFee() if case == 'wrong_fee' else trade.fee).to_json()))
        guard.mark_terminal_pending(order.client_order_id)
    if case not in ('future', 'same_cost'):
        projection.advance(1001001)
    if case == 'released':
        projection.confirm_terminal('buy-0', filled[0].amount)
        guard._forget_terminal_order('buy-0')
    elif case == 'wrong_scope':
        filled[0]._local_quote_scope = None
    elif case == 'missing_ack':
        guard._recorded_creations.pop('buy-9')
    elif case == 'pending_peer':
        state.levels[-1].order.current_state = OrderState.PENDING_CANCEL
    elif case == 'unrelated_terminal':
        guard.mark_terminal_pending('other')
    elif case == 'lost_owner':
        guard.owner.lost = True
    elif case == 'inventory':
        c.config.max_base_inventory = Decimal('1000.95')
    elif case == 'cap':
        projection.net = projection.config.max_net_outflow_quote
    elif case == 'restored':
        filled[0]._restored_fill_receipts_pending = True
    elif case == 'missing_hold':
        projection.reservations.pop('buy-9')

    before = projection.status(), set(guard.terminal_pending), set(state.wallet._pending_fill_checks)
    c.executors_info = [level.executor.executor_info for level in state.levels]
    plan = c.spot_quote_retention()
    supported = case in ('tracked', 'settled', 'released', 'two_fills', 'future', 'same_cost', 'mixed', 'deadline', 'stop',
                         'rest_lower', 'ws_lower')
    expected = {level.executor.config.id for level in state.levels if level.order not in filled} if supported else set()
    assert (plan.keep if plan else set()) == expected, c.processed_data
    if supported:
        assert now < plan.deadline_ns <= state.wallet.balance_faults['USDT'].retention_deadline_ns
        assert set(plan.withdrawals.values()) == {'fill_pending'}
        stops = await state.run()
        assert not expected.intersection(action.executor_id for action in stops)
        assert not c.create_actions_proposal()
        assert not okx_account_observations.balance_trusted(state.wallet, 'USDT')
        if case == 'deadline':
            use_wallet_clock(monkeypatch, lambda: plan.deadline_ns)
            assert not c.spot_quote_retention()
        elif case == 'stop':
            stops = c.stop_quote_actions(reason='session_not_admitted')
            assert expected <= {action.executor_id for action in stops}
    assert before == (projection.status(), set(guard.terminal_pending), set(state.wallet._pending_fill_checks))


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.SELL, TradeType.BUY])
@pytest.mark.parametrize('case', ['in_read', 'new_fill_in_read', 'read_failed', 'read_cancelled'])
async def test_wallet_mark_during_followup_read(monkeypatch, side, case):
    state, guard, peers, now, base, signed = await wallet_mark_with_fills(monkeypatch, side, case)
    c, wallet, connector = state.controller, state.wallet, state.connector
    pair = c.config.trading_pair
    native = int(signed['uTime'])
    use_wallet_clock(monkeypatch, lambda: now + 30_000_000)
    reserved = guard.projection.reserved()
    before = wallet._pending_fill_checks.copy()
    if case in ('read_failed', 'read_cancelled'):
        failure = IOError if case == 'read_failed' else asyncio.CancelledError

        async def interrupted_read(**kwargs):
            assert wallet._reading_fill_checks == before
            raise failure()

        wallet._api_get = interrupted_read
        with pytest.raises(failure):
            await wallet._update_balances()
        assert not wallet._reading_fill_checks
        connector._fill_confirmation_pending = wallet._fill_confirmation_pending
        connector._reading_fill_checks = wallet._reading_fill_checks
        assert len(await state.run()) == len(state.levels)
        assert not c.create_actions_proposal()
    else:
        async def next_read(**kwargs):
            if case == 'new_fill_in_read':
                wallet.request_fill_confirmation(now, scope=(pair, side, 1002))
            connector._fill_confirmation_pending = wallet._fill_confirmation_pending
            connector._reading_fill_checks = wallet._reading_fill_checks
            c.executors_info = [x.executor.executor_info for x in state.levels]
            plan = c.spot_quote_retention()
            if case == 'in_read':
                assert plan and plan.keep == {level.executor.config.id for level in peers}
            else:
                assert not plan or not plan.keep
            assert not c.create_actions_proposal()
            return dict(code='0', data=[dict(uTime=str(native + 150), details=[base, signed])])

        wallet._api_get = next_read
        await wallet._update_balances()
        assert not wallet.balance_faults
    assert guard.projection.reserved() == reserved


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.SELL, TradeType.BUY])
@pytest.mark.parametrize('case', [
    'tracked', 'settled', 'two_fills', 'echo', 'pending_peer', 'unknown', 'foreign', 'wrong_side',
    'different_receipt', 'later_fill', 'lost_waiter', 'unproved', 'short_without_credit', 'changed_cash',
    'changed_available', 'missing_frame', 'expired', 'both_sides', 'unrelated_fence',
    'service_first', 'missing_reservation', 'expired_settled',
    'before_read', 'changed_fence', 'wrong_credit', 'unproven_partial',
])
async def test_wallet_mark_during_fill_keeps_only_independently_funded_acknowledged_peers(monkeypatch, side, case, caplog):
    state, guard, peers, now, _, _ = await wallet_mark_with_fills(monkeypatch, side, case)
    c, wallet = state.controller, state.wallet
    reserved = guard.projection.reserved()
    before = wallet._pending_fill_checks.copy()
    if case == 'service_first':
        host, _, _ = await setup_host()
        host.mm_session = SimpleNamespace(id='session', generation=3, status='running',
                                          request=SimpleNamespace(market_mode='spot'),
                                          catalogue=SimpleNamespace(drawdown_policy=lambda: None))
        c.executors_info = [x.executor.executor_info for x in state.levels]
        assert not host.mm_runtime_ready(controllers=[c], opening=True)
        await host._withdraw_unverified_quotes([c], halted=False)
    stops = await state.run()
    keep = []
    if case in ('tracked', 'settled', 'two_fills', 'echo', 'service_first', 'before_read'):
        keep = peers
    elif case == 'pending_peer':
        keep = peers[1:]
    assert {stop.executor_id for stop in stops} == {
        level.executor.config.id for level in state.levels if level not in keep
    }, c.processed_data.get('wallet_fault_cause')
    assert guard.projection.reserved() == reserved
    assert wallet._pending_fill_checks == before
    assert not okx_account_observations.balance_trusted(wallet, 'USDT')
    assert not c.create_actions_proposal()
    if keep:
        assert now < c._quote_retention_deadline_ns <= wallet.balance_faults['USDT'].retention_deadline_ns
        record, = [r for r in caplog.records if getattr(r, 'reason_code', None) == 'wallet_signed_dispute']
        payload = json.loads(ServiceFormatter('json', {}).format(record))
        assert payload['wallet_overlap_fill_checks'] == (2 if case == 'two_fills' else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize('index', [0, 5], ids=['buy', 'sell'])
@pytest.mark.parametrize('case', ['open', 'partial', 'canceling', 'fresh_report', 'before_commit', 'wrong_scope',
                                  'foreign_fill', 'conflict', 'pending_proof', 'restored', 'unresolved', 'canceled',
                                  'wrong_tracker', 'retry', 'expired', 'short_cash'])
async def test_wallet_wait_during_committed_fill_before_terminal_status(monkeypatch, index, case):
    from test.hummingbot.strategy_v2.controllers.test_inventory_cap_lifecycle import fill
    from unittest.mock import AsyncMock, Mock

    from hummingbot.core.okx_fill_proof import order_evidence, settled_spot_fill

    state = await ladder(monkeypatch, buys=5)
    c, connector = state.controller, state.connector
    level = state.levels[index]
    actor, order = level.executor, level.order
    owner = level.orchestrator
    owner.active_executors[c.config.id] = [item.executor for item in state.levels]
    c.bind_spot_entries(lambda ids: owner.spot_entries(c.config.id, ids),
                        lambda entries: owner.spot_retention_entries(c.config.id, entries))
    order._local_quote_scope = (('session', 3), c.config.id, actor.config.id, actor.config.level_id)
    evidence = order_evidence(order)
    row = dict(ordId=order.exchange_order_id, uTime='1001000')
    evidence.observe(row, OrderState.OPEN, Decimal(0))
    staged = copy(order)
    staged.order_fills = {}
    staged.completely_filled_event = asyncio.Event()
    for trade_id in ('1', '2'):
        assert fill(staged, trade_id, order.amount / 2)
    if case == 'before_commit':
        for trade in staged.order_fills.values():
            order.update_with_trade_update(trade)
    else:
        recorder = Mock(persist_fill=AsyncMock(return_value=(object(), None)))
        for trade in staged.order_fills.values():
            await state.wallet._order_tracker._persist_checked_trades(recorder, order, order, (trade,))
            if case == 'partial' and trade.trade_id == '1':
                order.current_state = OrderState.PARTIALLY_FILLED
                evidence.observe(row, order.current_state, order.executed_amount_base)
    if case == 'canceling':
        order.current_state = OrderState.PENDING_CANCEL
    elif case == 'fresh_report':
        evidence.observe(row, OrderState.FILLED, order.amount)
        c.executors_info = [item.executor.executor_info for item in state.levels]
    elif case == 'wrong_scope':
        order._local_quote_scope = (('session', 2), c.config.id, actor.config.id, actor.config.level_id)
    elif case == 'foreign_fill':
        order.order_fills['1'] = order.order_fills['1']._replace(exchange_order_id='other')
    elif case == 'conflict':
        evidence.conflicts += 1
    elif case == 'pending_proof':
        order._terminal_proof_pending = True
    elif case == 'restored':
        order._restored_fill_receipts_pending = True
    elif case == 'unresolved':
        evidence.unresolved_ids.add('3')
    elif case == 'canceled':
        evidence.observe(row, OrderState.CANCELED, Decimal(0))
    elif case == 'wrong_tracker':
        connector.in_flight_orders[order.client_order_id] = copy(order)
    elif case == 'retry':
        actor._current_retries = 1
    elif case == 'short_cash':
        if index == 0:
            c.config.max_base_inventory = Decimal('1000.45')
        else:
            order._cash_sell_reserved_base = Decimal('1001')
    await state.dispute(frame_offset=200, availBal='998', availEq='998', frozenBal='1.9')
    if case == 'expired':
        now = state.wallet.balance_faults['BTC'].received_ns + 301_000_000
        use_wallet_clock(monkeypatch, lambda: now)
    assert not settled_spot_fill(connector, order)
    plan = c.spot_quote_retention()
    if case in ('open', 'partial', 'canceling', 'fresh_report'):
        assert plan is not None, c.processed_data.get('retention_detail')
        assert plan.keep == {item.executor.config.id for item in state.levels if item.order.trade_type != order.trade_type}
        assert plan.withdrawals[actor.config.id] == 'fill_pending'
        assert plan.deadline_ns <= order._spot_fill_deadline_ns
        await c.control_task()
        actions = c.actions_queue.get_nowait()
        assert all(isinstance(action, StopExecutorAction) and action.keep_position for action in actions)
        assert {action.executor_id for action in actions} == {
            item.executor.config.id for item in state.levels if item.order.trade_type == order.trade_type}
        assert not plan.keep.intersection(c._stops_requested)
        assert connector.in_flight_orders[order.client_order_id] is order
        assert not c.create_actions_proposal()
    else:
        assert not plan or not plan.keep


@pytest.mark.asyncio
@pytest.mark.parametrize('index', [0, 5], ids=['buy', 'sell'])
@pytest.mark.parametrize('case', ['unsent', 'exchange', 'terminated', 'scope', 'sent', 'unknown', 'fill', 'duplicate',
                                  'tracked', 'missing_peer', 'retry', 'cap'])
async def test_first_rejection_during_wallet_wait_does_not_cancel_proven_peers(monkeypatch, index, case):
    from hummingbot.core import order_submission_guard

    state = await ladder(monkeypatch, buys=5, skew=True)
    c = state.controller
    level = state.levels[index]
    actor, order = level.executor, level.order
    peer = state.levels[-1].executor
    tracked, other = actor._open_order, peer._open_order
    actor._open_order = peer._open_order = None
    published = c.executors_info = [x.executor.executor_info for x in state.levels]
    actor._open_order, peer._open_order = tracked, other
    actor._entry_quote_prepared = peer._entry_quote_prepared = True
    owner = level.orchestrator
    active = owner.active_executors[c.config.id] = [x.executor for x in state.levels]
    c.bind_spot_entries(lambda ids: owner.spot_entries(c.config.id, ids),
                        lambda entries: owner.spot_retention_entries(c.config.id, entries))
    key = order.client_order_id
    if case != 'tracked':
        del state.connector.in_flight_orders[key]
    order.current_state = OrderState.FAILED
    order.exchange_order_id = None
    order._local_quote_scope = (('session', 3), c.config.id, actor.config.id,
                                'other' if case == 'scope' else actor.config.level_id)
    if case == 'fill':
        order.executed_amount_base = Decimal('.01')
    elif case == 'duplicate':
        active.append(actor)
    elif case == 'missing_peer':
        active.remove(peer)
    elif case == 'cap':
        c.config.max_base_inventory = Decimal('1000.49')
    guard = SimpleNamespace(lost=False, active_intents=set(), sent_intents={key} if case == 'sent' else set(),
                            connectors={'okx': state.connector}, allow_new_orders=False,
                            unsent_rejections={} if case in ('exchange', 'unknown') else {key: order},
                            exchange_rejections={key: order} if case == 'exchange' else {})
    monkeypatch.setattr(order_submission_guard, '_guard', guard)
    monkeypatch.setattr(order_submission_guard, 'postgres_requested', lambda: True)
    actor.process_order_failed_event(0, state.connector, SimpleNamespace(
        order_id=key, error_type='MarketDataOrderWait', error_message='wallet'))
    if case == 'terminated':
        await actor.control_task()
        assert actor.is_closed
    elif case == 'retry':
        actor._failed_orders.append(TrackedOrder('prior'))
    await state.dispute(frame_offset=200, availBal='999', availEq='999', frozenBal='1')
    plan = c.spot_quote_retention()
    if case in ('unsent', 'exchange', 'terminated'):
        assert plan is not None, c.processed_data.get('retention_detail')
        assert plan.keep == {x.executor.config.id for x in state.levels if x is not level}
        await c.control_task()
        actions = c.actions_queue.get_nowait()
        assert [action.executor_id for action in actions] == [actor.config.id]
        assert isinstance(actions[0], StopExecutorAction) and actions[0].keep_position
        await c.control_task()
        assert c.actions_queue.empty()
        guard.lost = True
        assert c.spot_quote_retention() is None
    else:
        assert plan is None or not plan.keep
    assert c.executors_info is published
    assert not c.create_actions_proposal()


@pytest.mark.asyncio
@pytest.mark.parametrize('index', [0, 5], ids=['buy', 'sell'])
@pytest.mark.parametrize('case', ['stopping', 'stopped', 'prepared', 'partial', 'other_generation', 'orphan', 'retry', 'peer'])
async def test_withdrawal_rechecks_executor_retired_before_preparing_its_first_order(monkeypatch, case, index):
    state = await ladder(monkeypatch, buys=5, skew=True)
    set_base_lot(state)
    c = state.controller
    level = state.levels[index]
    actor = level.executor
    actor._open_order = None
    if case != 'orphan':
        del state.connector.in_flight_orders[level.order.client_order_id]
    published = [item.executor.executor_info for item in state.levels]
    c.executors_info = published
    level.orchestrator.active_executors[c.config.id] = [item.executor for item in state.levels]
    c.bind_spot_entries(lambda ids: level.orchestrator.spot_entries(c.config.id, ids))
    assert published[index].custom_info['entry_not_submitted']
    if case == 'peer':
        publish_peer_completion(state)
    actor.early_stop(keep_position=True)
    if case == 'stopped':
        await actor.control_task()
    elif case == 'prepared':
        actor._entry_quote_prepared = True
    elif case == 'partial':
        # The published report predates the entry. Even if the tracked order
        # disappears, a completion for our own ID rules out an unsent entry.
        actor._open_order = TrackedOrder(level.order.client_order_id)
        level.order.executed_amount_base = Decimal('.01')
        publish_completion(state, level.order)
        actor._open_order = None
    elif case == 'other_generation':
        actor.config = actor.config.model_copy(update=dict(mm_generation=2))
    elif case == 'retry':
        actor._failed_orders.append(TrackedOrder('previous'))
    await state.dispute(frame_offset=200, availBal='999.000000000001', availEq='999.000000000001', frozenBal='1')
    await c.control_task()
    actions = [] if c.actions_queue.empty() else c.actions_queue.get_nowait()
    if case in ('stopping', 'stopped', 'peer'):
        assert not actions
    else:
        assert len(actions) == 10
        if case in ('prepared', 'partial', 'retry'):
            assert c.processed_data['retention_detail'] == 'entry_lookup_unverified'
    assert c.executors_info is published
    assert not c.create_actions_proposal()


@pytest.mark.asyncio
@pytest.mark.parametrize('age_ms', [100, 850])
@pytest.mark.parametrize('snapshot_offset', [215, 270])
@pytest.mark.parametrize('timing', ['before', 'during', 'after'])
async def test_signed_refresh_does_not_shorten_or_renew_freeze_wait(monkeypatch, timing, snapshot_offset, age_ms):
    state = await ladder(monkeypatch, buys=5, skew=True)
    wallet = state.wallet
    start = wallet.balance_snapshot.read_started_ns
    now = start + age_ms * 1_000_000
    use_wallet_clock(monkeypatch, lambda: now)

    async def freeze():
        await state.dispute(frame_offset=230, availBal='999.8', availEq='999.8', frozenBal='.2')

    async def rest(**kwargs):
        nonlocal now
        now += 5_000_000
        if timing == 'during':
            await freeze()
        now += 20_000_000
        return dict(code='0', data=[dict(uTime=str(state.stamp + snapshot_offset), details=state.rows)])

    if timing == 'before':
        await freeze()
    now += 5_000_000
    wallet._api_get = wallet._api_request = rest
    await wallet._update_balances()
    if timing == 'after':
        await freeze()
    state.sync()
    if timing == 'before' and snapshot_offset == 270:
        assert not wallet.balance_faults  # A fresh signed recheck already settled it.
        return
    fault = wallet.balance_faults['BTC']
    assert not fault.signed_confirmation.is_set()
    assert await state.run() == []
    assert not state.controller.create_actions_proposal()
    origin = wallet.balance_snapshot.read_started_ns if timing == 'after' else start
    now = min(origin + 1_000_000_000, fault.received_ns + 300_000_000)
    assert len(await state.run()) == 10


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['repeat', 'principal', 'native_time', 'invalid_freeze', 'private_mismatch', 'settled'])
async def test_only_continuous_exact_cash_holds_survive_retries(monkeypatch, case):
    state = await ladder(monkeypatch, buys=5, skew=True)
    now = state.wallet.balance_snapshot.read_started_ns + 100_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    await state.dispute(frame_offset=300, availBal='999', availEq='999',
                        frozenBal='1.00000001' if case == 'private_mismatch' else '1')
    first = now
    row = dict(state.rows[0])
    if case == 'principal':
        row = cash('BTC', 999, state.stamp)
    elif case == 'native_time':
        row['uTime'] = str(state.stamp + 1)
    elif case == 'invalid_freeze':
        row['frozenBal'] = '0.00000001'
    now += 40_000_000
    await read_wallet(state.wallet, state.stamp + 150, row, state.rows[1])
    state.sync()
    if case == 'settled':
        confirmation = state.wallet.balance_faults['BTC'].signed_confirmation
        assert await state.run() == [] and not confirmation.is_set()
        now += 20_000_000
        await read_wallet(state.wallet, state.stamp + 400, *state.rows)
        state.sync()
        assert confirmation.is_set() and not state.wallet.balance_faults
        assert state.controller.exposure_within_caps()
        return
    if case != 'repeat':
        assert len(await state.run()) == 10
        expected = {'principal': 'cash_changed', 'native_time': 'currency_time_changed',
                    'invalid_freeze': 'cash_sum_mismatch', 'private_mismatch': 'cash_sum_mismatch'}
        assert state.controller.processed_data['wallet_fault_cause'] == expected[case]
        return
    assert await state.run() == []
    now += 40_000_000
    await state.dispute(frame_offset=350, availBal='998', availEq='998', frozenBal='2')
    now += 40_000_000
    await read_wallet(state.wallet, state.stamp + 200, *state.rows)
    state.sync()
    assert await state.run() == []
    assert not state.controller.create_actions_proposal()
    now = first + 300_000_000
    assert len(await state.run()) == 10


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['sent', 'wrong_session', 'pre_dispatch', 'cleanup', 'lost', 'recovery',
                                  'not_sent', 'restored', 'quote_fault', 'cap', 'fill', 'expired', 'fee',
                                  'unbalanced', 'residual', 'peer', 'ack', 'receipt_lost', 'retry'])
async def test_wallet_wait_requires_in_progress_local_transport_for_pending_ack(monkeypatch, case):
    from hummingbot.core import order_submission_guard

    state = await ladder(monkeypatch, buys=5, skew=True)
    now = state.wallet.balance_snapshot.read_started_ns + 100_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    task = asyncio.current_task()
    owner = SimpleNamespace(connectors={'okx': state.connector}, lost=case == 'lost', allow_new_orders=True,
                            automatic_recovery=SimpleNamespace(active=case == 'recovery'),
                            active_intents=set(), sent_intents=set(), cleanup_intents={}, intent_scopes={},
                            _submission_order_tasks={}, transport_tasks={} if case == 'pre_dispatch' else {task: 1})
    monkeypatch.setattr(order_submission_guard, '_guard', owner)
    monkeypatch.setattr(order_submission_guard, 'postgres_requested', lambda: True)
    for level in state.levels:
        order = level.order
        order.current_state = OrderState.PENDING_CREATE
        order.exchange_order_id = None
        order._local_submission_in_progress = case != 'restored'
        identity = order.client_order_id
        owner._submission_order_tasks[id(order)] = task
        owner.active_intents.add(identity)
        owner.intent_scopes[identity] = ('session', 2 if case == 'wrong_session' else 3)
        if case != 'not_sent':
            owner.sent_intents.add(identity)
        if case == 'cleanup':
            owner.cleanup_intents[identity] = True
    if case == 'cap':
        state.controller.config.max_base_inventory = Decimal('1000.49')
    if case == 'fill':
        state.levels[0].order.executed_amount_base = Decimal('.01')
    if case == 'fee':
        state.levels[5].order._cash_sell_reserved_base = Decimal('999.61')
    if case == 'peer':
        state.levels[0].order.current_state = OrderState.OPEN
        state.levels[0].order.exchange_order_id = 'existing-buy'
    if case == 'quote_fault':
        row = dict(state.rows[1], availBal='9990', availEq='9990', frozenBal='10')
        await private_account_update(state.wallet, dict(uTime=str(state.stamp + 200), details=[row]))
        state.sync()
    else:
        frozen = '1.00000001' if case in ('unbalanced', 'peer') else '.99' if case == 'residual' else '1'
        await state.dispute(frame_offset=200, availBal='999', availEq='999', frozenBal=frozen)
    if case == 'retry':
        now += 25_000_000
        await read_wallet(state.wallet, state.stamp + 150, *state.rows)
        state.sync()
    actions = await state.run()
    assert not state.controller.create_actions_proposal()
    expected = {'sent': 0, 'ack': 0, 'retry': 0, 'expired': 0, 'receipt_lost': 0,
                'quote_fault': 5, 'fill': 5, 'peer': 9}.get(case, 10)
    assert len(actions) == expected
    assert all(isinstance(a, StopExecutorAction) for a in actions)
    if expected == 5:
        assert {a.executor_id for a in actions} == {level.executor.config.id for level in state.levels[:5]}
    if case == 'peer':
        assert state.levels[0].executor.config.id not in {a.executor_id for a in actions}
    if case == 'expired':
        now += 300_000_000
        assert len(await state.run()) == 10
    if case in ('ack', 'receipt_lost'):
        owner.transport_tasks.clear()
        if case == 'ack':
            for level in state.levels:
                level.order.exchange_order_id = 'venue-' + level.order.client_order_id
                level.order.current_state = OrderState.OPEN
        assert len(await state.run()) == (0 if case == 'ack' else 10)


@pytest.mark.asyncio
@pytest.mark.parametrize('index', [0, 5], ids=['buy', 'sell'])
@pytest.mark.parametrize('repeat', ['retention', 'unavailable', 'refresh'])
async def test_repeated_withdrawal_cannot_restore_native_send_while_stopping(monkeypatch, index, repeat):
    state = await ladder(monkeypatch, buys=5, skew=True)
    c = state.controller
    for level in state.levels:
        level.executor.config.amount = level.order.amount = Decimal('.01')
    c.executors_info = [level.executor.executor_info for level in state.levels]
    level = state.levels[index]
    actor, order = level.executor, level.order
    config = actor.config
    scope = config.model_dump(mode='json')
    order.current_state = OrderState.PENDING_CREATE
    order.exchange_order_id = None
    actor._open_order.order = None

    def denial():
        return c.native_entry_denial(state.connector, order, config.level_id, scope)

    assert denial() is None
    if repeat == 'refresh':
        config.timestamp -= c.config.executor_refresh_time + 1
        c.executors_info = [item.executor.executor_info for item in state.levels]
        assert [action.executor_id for action in c.stop_actions_proposal()] == [config.id]
    else:
        await state.dispute(frame_offset=200, availBal='999', availEq='999', frozenBal='1')
        assert [action.executor_id for action in await state.run()] == [config.id]
    actor.early_stop(keep_position=True)
    assert denial() == 'executor_stopping'
    if repeat == 'retention':
        assert not await state.run()
    else:
        c.executors_info = [item.executor.executor_info for item in state.levels]
        assert config.id not in {a.executor_id for a in c.stop_quote_actions()}
    await read_wallet(state.wallet, state.stamp + 400, *state.rows)
    state.sync()
    await c.update_processed_data()
    assert c.session_admitted and denial() == 'executor_stopping'
    assert not c._can_prepare_quote(config)


@pytest.mark.asyncio
@pytest.mark.parametrize('index', [0, 5], ids=['buy', 'sell'])
@pytest.mark.parametrize('case', ['peer', 'late_completion', 'stale_peer'])
async def test_wallet_recheck_after_cancel_distinguishes_peer_from_late_completion(monkeypatch, index, case):
    state = await ladder(monkeypatch, buys=5)
    c = state.controller
    level = state.levels[index]
    order, owner = level.order, level.orchestrator
    owner.active_executors[c.config.id] = [x.executor for x in state.levels]
    c.bind_spot_entries(lambda ids: owner.spot_entries(c.config.id, ids),
                        lambda entries: owner.spot_retention_entries(c.config.id, entries))
    publish_peer_completion(state)
    order.current_state = OrderState.CANCELED
    del state.connector.in_flight_orders[order.client_order_id]
    state.connector._order_tracker.fetch_order.return_value = order
    level.executor.process_order_canceled_event(0, state.connector, SimpleNamespace(order_id=order.client_order_id))
    if case == 'late_completion':
        late = copy(order)
        late.current_state = OrderState.FILLED
        late.executed_amount_base = late.amount
        late.executed_amount_quote = late.amount * late.price
        publish_completion(state, late)
    if case != 'stale_peer':
        c.executors_info = [x.executor.executor_info for x in state.levels]
    await state.dispute(frame_offset=200, availBal='998', availEq='998', frozenBal='1.9')
    plan = c.spot_quote_retention()
    if case == 'late_completion':
        assert plan is None
    else:
        assert plan and plan.keep == {x.executor.config.id for x in state.levels if x is not level}
    assert not c.create_actions_proposal()


@pytest.mark.asyncio
@pytest.mark.parametrize('index', [0, 3], ids=['buy', 'sell'])
@pytest.mark.parametrize('case', ['settled', 'late_fill', 'conflict', 'unproved', 'expired', 'lost_cache',
                                  'wrong_scope', 'wrong_venue', 'pending', 'retry', 'resident_conflict',
                                  'resident_late', 'resident_retry', 'resident_scope', 'resident_proof'])
async def test_wallet_wait_across_cancel_archive_and_next_report(monkeypatch, index, case):
    from hummingbot.core.okx_fill_proof import order_evidence

    state = await ladder(monkeypatch, buys=3, depth=3, full_ladder=True, skew=True)
    c, connector = state.controller, state.connector
    level = state.levels[index]
    actor, order, owner = level.executor, level.order, level.orchestrator
    entry = actor.config
    owner.active_executors[c.config.id] = [x.executor for x in state.levels]
    c.bind_spot_entries(lambda ids: owner.spot_entries(c.config.id, ids),
                        lambda entries: owner.spot_retention_entries(c.config.id, entries))
    order._local_quote_scope = (('session', 3), c.config.id, entry.id, entry.level_id)
    actor.early_stop(keep_position=True)
    del connector.in_flight_orders[order.client_order_id]
    order.current_state = OrderState.CANCELED
    order._managed_terminal_proved = case != 'unproved'
    evidence = order_evidence(order)
    evidence.observe(dict(ordId=order.exchange_order_id, uTime=str(state.stamp + 150)), OrderState.CANCELED, Decimal(0))
    connector._order_tracker.fetch_cached_order.side_effect = lambda key: (
        order if key == order.client_order_id and case != 'lost_cache' else None)
    connector._settled_cache_entry.side_effect = lambda item: okx_account_poll.OKXAccountPolling._settled_cache_entry(
        connector, item)
    actor.process_order_canceled_event(0, connector, SimpleNamespace(order_id=order.client_order_id))
    if case == 'retry':
        actor._current_retries = 1
    # The controller is still using the empty SHUTTING_DOWN report while
    # archiving and the next private wallet frame overtake publication.
    c.executors_info = [x.executor.executor_info for x in state.levels]
    assert c.executors_info[index].custom_info['order_ids'] == []
    await actor.control_task()
    assert actor.is_closed
    if case == 'resident_late':
        evidence.minimum = Decimal('.01')
    elif case == 'resident_scope':
        order._local_quote_scope = (('session', 2), c.config.id, entry.id, entry.level_id)
    elif case == 'resident_proof':
        evidence.conflicts += 1
    elif case == 'resident_retry':
        actor._current_retries = 1
    elif case == 'resident_conflict':
        actor._failed_orders.append(TrackedOrder('other'))
    else:
        owner._retire_archived_executors(c.config.id, (actor,))
    now = state.wallet.balance_snapshot.read_started_ns + 100_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    await state.dispute(frame_offset=200, availBal='998', availEq='998', frozenBal='2')
    if case == 'late_fill':
        order.executed_amount_base = Decimal('.01')
    elif case == 'conflict':
        evidence.conflicts += 1
    elif case == 'expired':
        now += 301_000_000
    elif case == 'wrong_scope':
        order._local_quote_scope = (('session', 2), c.config.id, entry.id, entry.level_id)
    elif case == 'wrong_venue':
        order.exchange_order_id = 'changed'
    elif case == 'pending':
        order._terminal_proof_pending = True
    plan = c.spot_quote_retention()
    if case == 'settled':
        assert plan and plan.keep == {x.executor.config.id for x in state.levels if x is not level}
        assert {a.executor_id for a in c.apply_spot_retention(plan)} <= {entry.id}
    else:
        assert plan is None or not plan.keep
        if case in ('resident_proof', 'resident_late', 'resident_scope', 'resident_retry', 'resident_conflict'):
            assert c.processed_data['retention_detail'] == 'resident_cancel_unverified'
        elif case == 'lost_cache':
            assert c.processed_data['retention_detail'] == 'archived_cancel_unverified'
    assert not c.create_actions_proposal()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['callback', 'stale', 'partial', 'foreign', 'missing', 'duplicate', 'wrong_order',
                                  'wrong_scope', 'no_venue', 'lost', 'retry', 'unconfirmed', 'empty_identity',
                                  'sell', 'sell_over_budget', 'unsent', 'exchange_rejected', 'sent', 'no_proof',
                                  'rejected_fill', 'wrong_proof', 'owner_lost', 'stale_no_stop', 'stale_no_stop_fill'])
async def test_wallet_withdrawal_isolates_only_proven_zero_fill_terminal(monkeypatch, case):
    from hummingbot.strategy.strategy_v2_base import StrategyV2Base

    state = await ladder(monkeypatch, buys=5, skew=True)
    c = state.controller
    sell = case in ('sell', 'sell_over_budget', 'stale_no_stop', 'stale_no_stop_fill')
    level = state.levels[5 if sell else 0]
    actor, order = level.executor, level.order
    active = [item.executor for item in state.levels]
    level.orchestrator.active_executors[c.config.id] = active
    level.strategy.executor_orchestrator = level.orchestrator
    StrategyV2Base.add_controller(level.strategy, SimpleNamespace(
        id=c.config.id, get_controller_class=lambda: lambda *args: c, runtime_config_managed=True))

    async def hold(offset, frozen):
        row = dict(state.rows[1], availBal=str(10000 - frozen), availEq=str(10000 - frozen), frozenBal=str(frozen))
        await private_account_update(state.wallet, dict(uTime=str(state.stamp + offset), details=[row]))
        state.sync()

    if case.startswith('stale_no_stop'):
        # An executor can retire before the controller has issued any stop
        # or seen a shutting-down report. Absence alone must never suffice.
        assert actor.config.id not in c._stops_requested
        await state.dispute(frame_offset=200, availBal='999', availEq='999', frozenBal='1')
    elif sell:
        order.current_state = OrderState.PENDING_CREATE
        order.exchange_order_id = None
        await state.dispute(frame_offset=200, availBal='999', availEq='999', frozenBal='1')
        assert [a.executor_id for a in await state.run()] == [actor.config.id]
        order.exchange_order_id = 'venue-5'
        if case == 'sell_over_budget':
            order._cash_sell_reserved_base = Decimal('1001')
    else:
        await hold(200, 50)
        assert {a.executor_id for a in await state.run()} == {x.executor.config.id for x in state.levels[:5]}
    actor.early_stop(keep_position=True)
    del state.connector.in_flight_orders[order.client_order_id]
    order.current_state = OrderState.CANCELED
    if case in ('partial', 'stale_no_stop_fill'):
        order.executed_amount_base = Decimal('.01')
    elif case == 'foreign':
        order.trading_pair = 'OTHER-USDT'
    elif case == 'missing':
        active.remove(actor)
    elif case == 'duplicate':
        active.append(actor)
    elif case == 'wrong_scope':
        actor.config = actor.config.model_copy(update=dict(mm_generation=2))
    elif case == 'no_venue':
        order.exchange_order_id = None
    elif case == 'empty_identity':
        order.exchange_order_id = ' '
    elif case == 'lost':
        order.current_state = OrderState.FAILED
    elif case == 'retry':
        actor._failed_orders.append(TrackedOrder('other'))
    if case in ('unsent', 'exchange_rejected', 'sent', 'no_proof', 'rejected_fill', 'wrong_proof', 'owner_lost'):
        from hummingbot.core import order_submission_guard

        order.current_state = OrderState.FAILED
        order.exchange_order_id = None
        if case == 'rejected_fill':
            order.executed_amount_base = Decimal('.01')
        key = order.client_order_id
        proof = {key: object() if case == 'wrong_proof' else order}
        owner = SimpleNamespace(lost=case == 'owner_lost', active_intents=set(),
                                sent_intents={key} if case == 'sent' else set(),
                                connectors={'okx': state.connector}, allow_new_orders=False,
                                unsent_rejections={} if case in ('no_proof', 'exchange_rejected') else proof,
                                exchange_rejections=proof if case == 'exchange_rejected' else {})
        monkeypatch.setattr(order_submission_guard, '_guard', owner)
        monkeypatch.setattr(order_submission_guard, 'postgres_requested', lambda: True)
        actor.process_order_failed_event(0, state.connector, SimpleNamespace(
            order_id=key, error_type='MarketDataOrderWait', error_message='wallet'))
    elif case != 'unconfirmed':
        actor.process_order_canceled_event(0, state.connector, SimpleNamespace(order_id=order.client_order_id))
    if case == 'wrong_order':
        order.client_order_id = 'other'
    if case in ('stale', 'stale_no_stop'):
        await actor.control_task()
        assert actor.is_closed  # Controller still has the pre-cancel report.
    elif case not in ('wrong_scope', 'stale_no_stop_fill'):
        c.executors_info = [item.executor.executor_info for item in state.levels]
    if sell:
        await state.dispute(frame_offset=250, availBal='998', availEq='998', frozenBal='2')
    else:
        await hold(250, 40)
    await c.control_task()
    actions = [] if c.actions_queue.empty() else c.actions_queue.get_nowait()
    peers = {item.executor.config.id for item in (state.levels if sell else state.levels[5:]) if item is not level}
    if case.startswith('stale_no_stop'):
        expected = {actor.config.id} if case == 'stale_no_stop' else peers | {actor.config.id}
        assert {action.executor_id for action in actions} == expected
        assert not c.create_actions_proposal()
        return
    isolated = case in ('stale', 'callback', 'sell', 'unsent', 'exchange_rejected')
    assert {action.executor_id for action in actions} == (set() if isolated else peers)
    assert not c.create_actions_proposal()


@pytest.mark.asyncio
@pytest.mark.parametrize('case,cause', [('tie', 'frame_not_newer'), ('inexact', 'cash_sum_mismatch'),
                                        ('changed', 'cash_changed'), ('incomplete', 'amount_missing')])
async def test_wallet_retention_reports_sanitized_failure(monkeypatch, caplog, case, cause):
    state = await ladder(monkeypatch, buys=5, skew=True)
    await state.dispute(frame_offset=200, availBal='999', availEq='999', frozenBal='1')
    changes = dict(availBal='998', availEq='998', frozenBal='2')
    if case == 'inexact':
        changes['frozenBal'] = '2.00000001'
    elif case == 'changed':
        changes['cashBal'] = '1001'
    elif case == 'incomplete':
        changes['frozenBal'] = ''
    await state.dispute(frame_offset=200 if case == 'tie' else 250, **changes)
    assert len(await state.run()) == 10
    record, = [r for r in caplog.records if getattr(r, 'event', None) == 'mm_spot_withdrawal']
    payload = json.loads(ServiceFormatter('json', {}).format(record))
    assert payload['retention_detail'] == 'wallet_fault_unverified'
    assert payload['wallet_fault_cause'] == cause
    assert '2.00000001' not in record.getMessage()


def committed_buy_guard(state, monkeypatch, *, limit_enabled=True):
    from hummingbot.core import order_submission_guard
    from hummingbot.core.spot_outflow import SpotOutflowProjection
    from hummingbot.core.spot_outflow_guard import SpotOutflowGuard

    connector = state.connector
    connector.account_uid, connector.trading_environment = 'account', 'demo'
    connector.get_fee.return_value = AddedToCostTradeFee(percent=Decimal('.001'))
    owner = SimpleNamespace(connectors={'okx': connector}, lost=False, allow_new_orders=True,
                            automatic_recovery=SimpleNamespace(active=False), intent_scopes={},
                            active_intents=set(), sent_intents=set(), cleanup_intents={}, _submission_order_tasks={})
    pair = state.controller.config.trading_pair
    guard = owner.spot_outflow = SpotOutflowGuard(owner, dict(
        trading_pair=pair, buy_limit_enabled=limit_enabled, window_seconds=60, max_net_outflow_quote='500', fee_allowance_rate='.01'))
    guard.binding = guard.identity()
    guard.reason_code = None
    guard.projection = SpotOutflowProjection(guard.config, pair, coverage_start_ms=0)
    guard.projection.advance(1000000)
    for level in state.levels:
        order = level.order
        if order.trade_type != TradeType.BUY:
            continue
        identity = order.client_order_id
        owner.intent_scopes[identity] = ('session', 3)
        owner.active_intents.add(identity)
        owner.sent_intents.add(identity)
        guard.orders[identity] = (connector, order)
        assert guard.projection.reserve(order)
        guard.creation_committed(connector, SimpleNamespace(
            order_id=identity, exchange_order_id=order.exchange_order_id, type=order.order_type,
            trading_pair=order.trading_pair, amount=order.amount, price=order.price, creation_timestamp=order.creation_timestamp))
    monkeypatch.setattr(order_submission_guard, '_guard', owner)
    monkeypatch.setattr(order_submission_guard, 'postgres_requested', lambda: True)
    return guard


@pytest.mark.asyncio
@pytest.mark.parametrize('initial', [OrderState.OPEN, OrderState.PENDING_CANCEL])
@pytest.mark.parametrize('case', ['covered', 'lost_lock', 'changed', 'late_fill', 'different_order', 'missing_hold',
                                  'short_fees', 'inventory', 'wrong_scope', 'wrong_ack', 'unproved'])
async def test_prefetched_cancel_reserves_one_buy_once_while_recording(monkeypatch, initial, case):
    from hummingbot.core.okx_fill_proof import order_evidence

    state = await ladder(monkeypatch, buys=10, skew=True, full_ladder=True)
    c, connector = state.controller, state.connector
    guard = committed_buy_guard(state, monkeypatch)
    acknowledge_ladder(state, guard)
    guard.owner.shutdown_requested = False
    guard._on_terminal_pending = lambda **kwargs: None
    c.config.max_base_inventory = Decimal('1000.99' if case == 'inventory' else '1001')
    first = state.levels[0]
    order = first.order
    key = order.client_order_id
    lock = asyncio.Lock()
    connector._order_tracker.order_event_lock.return_value = lock
    order.current_state = initial
    order._managed_terminal_proved = True
    proof = order_evidence(order)
    proof.observe(dict(ordId=order.exchange_order_id, uTime=str(state.stamp + 150)), OrderState.CANCELED, Decimal(0))
    await lock.acquire()
    guard.prefetch_cancel(connector, order)
    assert key in guard.terminal_pending
    if case == 'lost_lock':
        lock.release()
    elif case == 'changed':
        proof.conflicts += 1
    elif case == 'late_fill':
        proof.minimum = Decimal('.01')
    elif case == 'different_order':
        guard.orders[key] = (connector, copy(order))
    elif case == 'missing_hold':
        del guard.projection.reservations[key]
    elif case == 'wrong_scope':
        guard._recorded_creations[key] = (order, guard._recorded_creations[key][1], ('other', 3))
    elif case == 'wrong_ack':
        order.exchange_order_id = 'other'
    elif case == 'unproved':
        order._managed_terminal_proved = False
    # Full reservation is 100.4445 with fees. Charging the first principal
    # twice would exceed 101, omitting its fees would incorrectly fit 100.4.
    free = Decimal('100.4' if case == 'short_fees' else '101')
    quote = dict(state.rows[1], availBal=str(free), availEq=str(free), frozenBal=str(10000 - free))
    await private_account_update(state.wallet, dict(uTime=str(state.stamp + 200), details=[quote]))
    state.sync()
    before = guard.projection.status()
    actions = await state.run()
    expected = state.levels[:{'covered': 1, 'inventory': 20}.get(case, 10)]
    assert {a.executor_id for a in actions} == {x.executor.config.id for x in expected}, c.processed_data
    assert key in guard.terminal_pending and guard.projection.status() == before
    assert guard.preview_with_reason(connector, Decimal(1), Decimal(10)) == (None, 'spot_outflow_reconciling')
    assert not c.create_actions_proposal()


@pytest.mark.asyncio
@pytest.mark.parametrize('delayed_mark', [False, True])
@pytest.mark.parametrize('case', ['covered', 'reported', 'inventory', 'cash', 'positive', 'conflict', 'missing', 'failed',
                                  'wrong_scope', 'wrong_order', 'unconfirmed', 'still_tracked', 'partial'])
async def test_signed_zero_fill_cancel_keeps_funded_peers_only_until_wallet_deadline(monkeypatch, case, delayed_mark):
    from hummingbot.core.okx_fill_proof import order_evidence

    state = await ladder(monkeypatch, buys=5, skew=True)
    guard = committed_buy_guard(state, monkeypatch)
    now = state.wallet.balance_snapshot.read_started_ns + 100_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    retired = state.levels[0]
    canceled = retired.order
    if case == 'reported':
        # The stale executor already charges this BUY against both limits.
        state.controller.config.max_base_inventory = Decimal('1000.5')
        state.controller._spot_retention_entries = lambda entries: {retired.executor.config.id: canceled}
    else:
        state.levels.pop(0)
    key = canceled.client_order_id
    canceled.current_state = OrderState.CANCELED
    if case != 'still_tracked':
        del state.connector.in_flight_orders[key]
    if case != 'unconfirmed':
        evidence = order_evidence(canceled)
        evidence.observe(dict(ordId=canceled.exchange_order_id, uTime=str(state.stamp + 150)),
                         OrderState.CANCELED, Decimal(0))
    guard.mark_terminal_pending(key)
    if case == 'inventory':
        state.controller.config.max_base_inventory = Decimal('1000.45')
    elif case == 'positive':
        evidence.minimum = Decimal('.01')
    elif case == 'conflict':
        evidence.conflicts += 1
    elif case == 'missing':
        del guard.projection.reservations[key]
    elif case == 'failed':
        guard._terminal_failure(key, 'ValueError')
    elif case == 'wrong_scope':
        guard._recorded_creations[key] = (canceled, guard._recorded_creations[key][1], ('other', 3))
    elif case == 'wrong_order':
        canceled.exchange_order_id = 'foreign'
    elif case == 'partial':
        canceled.executed_amount_base = Decimal('.01')
    free = {'cash': 45, 'reported': 51}.get(case, 9950)
    locked = dict(state.rows[1], availBal=str(free), availEq=str(free), frozenBal=str(10000 - free))
    if delayed_mark:
        signed = dict(locked, frozenBal=str(10000 - free - 1))
        await read_wallet(state.wallet, state.stamp + 206, state.rows[0], signed)
        now += 10_000_000
        locked.update(eq='10000.1', frozenBal=str(Decimal(10000 - free) - Decimal('.9')))
        state.connector._fill_confirmation_pending = False
    await private_account_update(state.wallet, dict(uTime=str(state.stamp + 200), details=[locked]))
    state.sync()
    actions = await state.run()
    assert key in guard.terminal_pending
    assert guard.preview_with_reason(state.connector, Decimal(1), Decimal(10)) == (None, 'spot_outflow_reconciling')
    if case in ('covered', 'reported'):
        assert [a.executor_id for a in actions] == ([retired.executor.config.id] if case == 'reported' else [])
        assert not state.controller.create_actions_proposal()
        assert guard.projection.reserved() > Decimal(50)
        now += 300_000_000
        assert len(await state.run()) == 9
    else:
        assert {level.executor.config.id for level in state.levels[:4]} <= {a.executor_id for a in actions}


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('fee_kind', ['percent', 'flat', 'rebate', 'returns', 'invalid'])
async def test_spot_cash_debit_agrees_at_proposal_dispatch_and_recovery(monkeypatch, side, fee_kind):
    from hummingbot.core.data_type.trade_fee import DeductedFromReturnsTradeFee, TokenAmount
    from hummingbot.core.order_submission_guard import MarketReadinessBlocked, admission_snapshot
    from hummingbot.core.uncertain_order_reservations import authorize_cash_sell, buy_fee_envelope

    state = await ladder(monkeypatch, buys=1, skew=True)
    controller, connector = state.controller, state.connector
    level = state.levels[0 if side == TradeType.BUY else 1]
    order, config = level.order, level.executor.config
    scope = config.model_dump(mode='json')
    controller.executors_info = []
    connector.in_flight_orders.clear()
    connector._order_tracker = None
    asset = 'USDT' if side == TradeType.BUY else 'BTC'
    principal = order.amount * order.price if side == TradeType.BUY else order.amount
    extra = principal * Decimal('.01')
    fee = {
        'percent': AddedToCostTradeFee(percent=Decimal('.01')),
        'flat': AddedToCostTradeFee(flat_fees=[TokenAmount(asset, extra)]),
        'rebate': AddedToCostTradeFee(percent=Decimal('-.01')),
        'returns': DeductedFromReturnsTradeFee(percent=Decimal('.01')),
        'invalid': AddedToCostTradeFee(percent=Decimal('NaN')),
    }[fee_kind]
    connector.get_fee.return_value = fee
    required = principal + extra if fee_kind in ('percent', 'flat') else principal
    for step, free in enumerate((required, required - Decimal('1e-10'))):
        tick = state.stamp + 200 + step
        rows = [dict(row, uTime=str(tick), availBal=str(free), availEq=str(free),
                     frozenBal=str(Decimal(row['cashBal']) - free)) if row['ccy'] == asset else row for row in state.rows]
        await read_wallet(state.wallet, tick, *rows)
        state.sync()
        allowed = step == 0 and fee_kind != 'invalid'
        with admission_snapshot():
            controller._update_inventory_skew(dict(ready=True, market_mid=Decimal(100)))
            assert controller._inventory_status['base_cash'] == 1000
            budget = controller._entry_budget(connector)
            before = budget.quote if side == TradeType.BUY else budget.base
            entry = controller._admit_candidate(connector, budget, config)
            assert (entry is not None and entry.amount == order.amount) is allowed
            if entry is None or entry.amount == order.amount:
                assert (budget.quote if side == TradeType.BUY else budget.base) == before - (required if allowed else 0)
            else:
                assert 0 < entry.amount < order.amount
                resized = entry.amount * order.price if side == TradeType.BUY else entry.amount
                charge = resized + {'percent': resized * Decimal('.01'), 'flat': extra}.get(fee_kind, 0)
                assert charge <= free
                assert (budget.quote if side == TradeType.BUY else budget.base) == before - charge
        connector.get_fee.reset_mock()
        with admission_snapshot(order, dispatch=True):
            denial = controller.native_entry_denial(connector, order, config.level_id, scope)
            assert (denial is None) is allowed
            if side == TradeType.SELL:
                if allowed:
                    authorize_cash_sell(connector, order, {}, now=time.time(), max_age=5)
                else:
                    with pytest.raises(MarketReadinessBlocked):
                        authorize_cash_sell(connector, order, {}, now=time.time(), max_age=5)
            else:
                envelope = buy_fee_envelope(connector, order)
                if fee_kind in ('invalid', 'flat'):
                    assert envelope is None
                else:
                    assert Decimal(envelope['quote_hold']) == required
        assert connector.get_fee.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('buys,gap,delayed', [(5, '0', False), (10, '1234.56789012345', False), (9, '100', True)])
async def test_service_keeps_funded_ladder_but_blocks_sends_until_signed_confirmation(monkeypatch, buys, gap, delayed):
    host, _, _ = await setup_host()
    state = await ladder(monkeypatch, buys=buys, skew=True)
    free = Decimal(10000) - Decimal(gap)
    signed = dict(state.rows[1], availBal=str(free), availEq=str(free))
    await read_wallet(state.wallet, state.stamp + 125, state.rows[0], signed)
    state.sync()
    c = state.controller
    host.mm_session = SimpleNamespace(id='session', generation=3, status='running',
                                      request=SimpleNamespace(market_mode='spot'),
                                      catalogue=SimpleNamespace(drawdown_policy=lambda: None))
    guard = committed_buy_guard(state, monkeypatch)
    assert host.mm_runtime_ready(controllers=[c])
    if delayed:
        locked = dict(signed, eq='10000.1', frozenBal='.2')
        state.connector._fill_confirmation_pending = False
    else:
        available = str(free - 10 * buys)
        locked = dict(state.rows[1], availBal=available, availEq=available, frozenBal=str(10 * buys))
    offset = 119 if delayed else 200
    await private_account_update(state.wallet, dict(uTime=str(state.stamp + offset), details=[locked]))
    state.sync()
    c.executors_info = [item.executor.executor_info for item in state.levels]
    assert not host.mm_runtime_ready(controllers=[c])
    await host._withdraw_unverified_quotes([c], halted=False)
    assert host.mm_readiness_reason == 'account_balance_unavailable'
    assert c.session_admitted and not await state.run()
    assert len(guard.projection.reservations) == buys
    assert not c.create_actions_proposal()
    assert c.prepare_entry_order(state.levels[0].executor.config) is None
    await read_wallet(state.wallet, state.stamp + 300, state.rows[0], locked)
    state.sync()
    assert host.mm_runtime_ready(controllers=[c])


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'confirmed', 'replay', 'tie', 'too_old', 'native_tie', 'cash', 'available', 'equity_limit', 'excess',
    'fee_short', 'missing_ack', 'pending_ack', 'fill', 'reading_fill', 'changed_frame', 'expired_read',
    'lagging_rest', 'base_dispute', 'same_frozen', 'late_fill', 'frozen_only', 'frozen_with_fill',
])
async def test_delayed_usdt_mark_can_only_keep_funded_resting_buys(monkeypatch, case):
    state = await ladder(monkeypatch, buys=5, skew=True)
    guard = committed_buy_guard(state, monkeypatch)
    reserved = guard.projection.reserved()
    if case == 'missing_ack':
        guard._recorded_creations.clear()
    elif case == 'pending_ack':
        scoped_transport(state, guard, 0)

    # Same currency clock, but the private envelope trails REST by 6 ms.
    # Both cash splits have different residuals. Neither residual is free.
    wallet = state.wallet
    notional = sum(level.order.amount * level.order.price for level in state.levels[:5])
    free = str(notional) if case == 'fee_short' else '9900'
    signed = dict(state.rows[1], availBal=free, availEq=free, frozenBal='98')
    await read_wallet(wallet, state.stamp + 168, state.rows[0], signed)
    now = wallet.balance_snapshot.read_started_ns + 40_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    private = dict(signed, eq='10000.1', frozenBal='98.2')
    if case in ('frozen_only', 'frozen_with_fill'):
        private['eq'] = signed['eq']
    if case == 'cash':
        private['cashBal'] = '10001'
    elif case == 'available':
        private['availBal'] = '9899'
    elif case == 'equity_limit':
        private['availEq'] = '9899'
    elif case == 'excess':
        private['frozenBal'] = '100.01'
    elif case == 'same_frozen':
        private['frozenBal'] = signed['frozenBal']
    elif case == 'too_old':
        # Keep the currency older than both envelopes.
        await read_wallet(wallet, state.stamp + 1200, state.rows[0], signed)
        now += 10_000_000
    offset = {'tie': 168, 'native_tie': 0}.get(case, 162)
    frame = dict(uTime=str(state.stamp + offset), details=[private])
    await private_account_update(wallet, frame)
    if case == 'base_dispute':
        await state.dispute(frame_offset=210)
    state.sync()
    state.connector._fill_confirmation_pending = case in ('fill', 'frozen_with_fill')
    state.connector._reading_fill_checks = frozenset({('other', None)}) if case == 'reading_fill' else frozenset()
    if case == 'expired_read':
        now += 990_000_000
    assert not okx_account_observations.balance_trusted(wallet, 'USDT')
    assert wallet.frozen_quote_observation is None
    actions = await state.run()
    assert not state.controller.create_actions_proposal()
    assert state.controller.prepare_entry_order(state.levels[0].executor.config) is None
    assert guard.projection.reserved() == reserved
    buys = {level.executor.config.id for level in state.levels[:5]}
    if case not in ('confirmed', 'replay', 'changed_frame', 'lagging_rest', 'late_fill', 'frozen_only'):
        assert buys <= {a.executor_id for a in actions}
        return
    assert actions == []
    fault = wallet.balance_faults['USDT']
    now += 100_000_000
    if case == 'confirmed':
        await read_wallet(wallet, state.stamp + 260, state.rows[0], signed)
        state.sync()
        assert fault.signed_confirmation.is_set()
        assert okx_account_observations.balance_trusted(wallet, 'USDT')
        assert not await state.run()
    elif case in ('replay', 'lagging_rest'):
        if case == 'replay':
            await private_account_update(wallet, frame)
        else:
            await read_wallet(wallet, state.stamp + 167, state.rows[0], signed)
        state.sync()
        assert not fault.signed_confirmation.is_set()
        assert not await state.run()
        now += 200_000_000
        assert buys <= {a.executor_id for a in await state.run()}
    else:
        if case == 'late_fill':
            state.connector._fill_confirmation_pending = True
        else:
            await private_account_update(wallet, dict(frame, details=[dict(private, availBal='10')]))
        state.sync()
        assert buys <= {a.executor_id for a in await state.run()}


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['freeze', 'mark', 'release', 'staggered', 'lagging_rest', 'short_cash', 'refresh',
                                  'fee', 'scope', 'owner', 'recovery', 'missing_ack', 'different_ack', 'reservation',
                                  'partial', 'unconfirmed', 'over_limit', 'changed_binding', 'terminal', 'contradiction',
                                  'replayed_ack', 'fill_seen', 'future_cost', 'unknown_fee', 'projection_pending'])
async def test_usdt_recheck_only_keeps_committed_and_independently_funded_buys(monkeypatch, case):
    state = await ladder(monkeypatch, buys=5, skew=True)
    c = state.controller
    guard = committed_buy_guard(state, monkeypatch)
    now = state.wallet.balance_snapshot.read_started_ns + 100_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    first = state.levels[0].order
    key = first.client_order_id
    if case in ('scope', 'replayed_ack'):
        if case == 'scope':
            guard.owner.intent_scopes[key] = ('previous', 3)
        else:
            del guard.owner.intent_scopes[key]
        guard.creation_committed(state.connector, SimpleNamespace(
            order_id=key, exchange_order_id=first.exchange_order_id, type=first.order_type,
            trading_pair=first.trading_pair, amount=first.amount, price=first.price, creation_timestamp=first.creation_timestamp))
    elif case == 'fill_seen':
        guard.projection.reservations[key].seen.add(('okx', key, 'partial'))
    elif case == 'future_cost':
        guard.projection.future_costs[key] = Decimal('.1')
    elif case == 'unknown_fee':
        state.connector.get_fee.return_value = None
    elif case == 'projection_pending':
        guard.pending.append({})
    elif case == 'owner':
        guard.owner.lost = True
    elif case == 'recovery':
        guard.owner.automatic_recovery.active = True
    elif case == 'missing_ack':
        guard._recorded_creations.pop(key)
    elif case == 'different_ack':
        first.exchange_order_id = 'another-order'
    elif case == 'reservation':
        guard.projection.reservations.pop(key)
    elif case == 'partial':
        first.executed_amount_base = Decimal('.01')
        first.current_state = OrderState.PARTIALLY_FILLED
    elif case == 'unconfirmed':
        first.current_state = OrderState.PENDING_CREATE
        first.exchange_order_id = None
    elif case == 'over_limit':
        guard.projection.net = Decimal('490')
    elif case == 'changed_binding':
        state.connector.account_uid = 'other-account'
    elif case == 'terminal':
        guard.mark_terminal_pending(key)
    elif case == 'refresh':
        state.levels[0].executor.config.timestamp -= c.config.executor_refresh_time
    elif case == 'staggered':
        await state.dispute(frame_offset=180, availBal='999', availEq='999', frozenBal='1')

    async def frame(offset, free):
        row = dict(state.rows[1], availBal=str(free), availEq=str(free), frozenBal=str(10000 - free))
        if case == 'mark':
            row.update(eq='10001', availEq='10001')
        elif case == 'contradiction':
            row['frozenBal'] = '50.00000001'
        await private_account_update(state.wallet, dict(uTime=str(state.stamp + offset), details=[row]))
        state.sync()

    await frame(200, {'mark': 10000, 'short_cash': 10, 'fee': 50}.get(case, 9950))
    actions = await state.run()
    assert not c.create_actions_proposal()
    assert c.prepare_entry_order(state.levels[0].executor.config) is None
    if case in ('unconfirmed', 'refresh'):
        assert [a.executor_id for a in actions] == [state.levels[0].executor.config.id]
        if case == 'refresh':
            assert guard.projection.reserved() > Decimal('50')
            first.current_state = OrderState.PENDING_CANCEL
            assert not await state.run()
            now += 300_000_000
            assert len(await state.run()) == 9
        return
    if case not in ('freeze', 'release', 'staggered', 'lagging_rest', 'mark', 'replayed_ack'):
        assert {a.executor_id for a in actions} == {level.executor.config.id for level in state.levels[:5]}
        return
    assert actions == []
    assert guard.projection.reserved() > Decimal('50')
    now += 80_000_000
    if case == 'lagging_rest':
        await read_wallet(state.wallet, state.stamp + 150, *state.rows)
        state.sync()
    else:
        await frame(250, 10000 if case == 'release' else 9900)
    assert not await state.run()
    assert not c.create_actions_proposal()
    now += 220_000_000
    assert len(await state.run()) == 10


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['balanced', 'tiny', 'stable', 'lagging_rest', 'equity_mark', 'changed',
                                  'overstated', 'missing', 'short', 'cash_changed', 'changed_rest', 'no_ack',
                                  'gap_cleared', 'signed_stale'])
async def test_signed_usdt_residual_never_funds_a_new_buy_or_extends_the_wait(monkeypatch, case):
    state = await ladder(monkeypatch, buys=5, skew=True)
    guard = committed_buy_guard(state, monkeypatch)
    gap = Decimal({'balanced': '0', 'tiny': '0.00000001', 'short': '9900'}.get(case, '2345.67890123456'))

    def wallet(held, residual=gap):
        free = str(Decimal(10000) - residual - held)
        return dict(state.rows[1], availBal=free, availEq=free, frozenBal=str(held))

    signed = wallet(0)
    if case == 'missing':
        signed.pop('frozenBal')
    await read_wallet(state.wallet, state.stamp + 125, state.rows[0], signed)
    state.sync()
    now = state.wallet.balance_snapshot.read_started_ns + 10_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    if case == 'no_ack':
        guard._recorded_creations.clear()

    async def update(offset, row):
        await private_account_update(state.wallet, dict(uTime=str(state.stamp + offset), details=[row]))
        state.sync()
        actions = await state.run()
        assert not state.controller.create_actions_proposal()
        assert state.controller.prepare_entry_order(state.levels[0].executor.config) is None
        return {a.executor_id for a in actions}

    if case == 'signed_stale':
        now += 1_000_000_000
    first = wallet(50)
    if case == 'equity_mark':
        first['eq'] = '8200'
    if case == 'overstated':
        first['frozenBal'] = '6000'
    actions = await update(200, first)
    if case == 'signed_stale':
        assert len(actions) == 10
        return
    if case in ('missing', 'short', 'overstated', 'no_ack'):
        assert actions == {level.executor.config.id for level in state.levels[:5]}
        return
    assert not actions
    now += 80_000_000
    if case in ('lagging_rest', 'changed_rest'):
        row = wallet(20, gap + 1 if case == 'changed_rest' else gap)
        await read_wallet(state.wallet, state.stamp + 150, state.rows[0], row)
        state.sync()
        actions = await state.run()
    else:
        new_gap = gap + (Decimal('.00000001') if case == 'changed' else 0)
        row = wallet(60, 0 if case == 'gap_cleared' else new_gap)
        if case == 'cash_changed':
            row.update(cashBal='10001', frozenBal='61')
        actions = await update(245, row)
    if case == 'cash_changed':
        assert len(actions) == 10
        return
    assert not actions
    now += 220_000_000
    assert len(await state.run()) == 10


@pytest.mark.asyncio
@pytest.mark.parametrize('sequence', ['usdt', 'equity_frozen', 'btc_first', 'btc_last', 'joint', 'lagging_rest'])
@pytest.mark.parametrize('evidence', ['funded', 'no_ack', 'short_cash', 'short_equity'])
async def test_spot_rechecks_preserve_only_independently_funded_sides(monkeypatch, sequence, evidence):
    state = await ladder(monkeypatch, buys=4, skew=True)
    guard = committed_buy_guard(state, monkeypatch)
    if evidence == 'no_ack':
        guard._recorded_creations.clear()
    controller = state.controller
    reserved = guard.projection.reserved()
    buys = {level.executor.config.id for level in state.levels[:4]}
    btc = dict(state.rows[0], availBal='999', availEq='999', frozenBal='1')

    def quote(held, adjustment, mark):
        free = str(Decimal(8000) - held)
        return dict(state.rows[1], availBal=free, availEq=free, eq=mark, frozenBal=str(held + Decimal(adjustment)))

    await read_wallet(state.wallet, state.stamp + 125, state.rows[0], quote(0, '0', '9500'))
    now = state.wallet.balance_snapshot.read_started_ns + 40_000_000
    use_wallet_clock(monkeypatch, lambda: now)

    async def frame(offset, *rows):
        await private_account_update(state.wallet, dict(uTime=str(state.stamp + offset), details=list(rows)))

    first = quote(0 if sequence == 'equity_frozen' else 30, '.01', '9500.05')
    if evidence == 'short_cash':
        first['availBal'] = '10'
    if evidence == 'short_equity':
        first['availEq'] = '10'
    if sequence == 'btc_first':
        await frame(180, btc)
    await frame(200, first, *([btc] if sequence == 'joint' else []))
    state.sync()
    expected = set() if evidence == 'funded' else buys
    assert {a.executor_id for a in await state.run()} == expected
    assert not controller.create_actions_proposal()
    now += 85_000_000
    second = quote(0 if sequence == 'equity_frozen' else 40, '.02', '9500.10')
    if sequence == 'lagging_rest':
        await read_wallet(state.wallet, state.stamp + 175, state.rows[0], second)
    elif sequence == 'btc_last':
        await frame(289, btc)
    else:
        await frame(289, second)
    state.sync()
    assert not await state.run()
    assert not controller.create_actions_proposal()
    assert controller.prepare_entry_order(state.levels[0].executor.config) is None
    assert guard.projection.reserved() == reserved
    assert okx_account_observations.pending_wallet_rechecks(state.connector, 'BTC-USDT')
    now += 215_000_000
    assert {a.executor_id for a in await state.run()} == {a.executor.config.id for a in state.levels} - expected


@pytest.mark.asyncio
@pytest.mark.parametrize('low', ['first_ws', 'first_rest', 'intermediate_rest', 'intermediate_ws'])
async def test_quote_recheck_cannot_hide_a_shortfall_between_controller_ticks(monkeypatch, low):
    state = await ladder(monkeypatch, buys=4, skew=True)
    committed_buy_guard(state, monkeypatch)

    def quote(stage, held):
        free = '10' if stage == low else str(8000 - held)
        return dict(state.rows[1], availBal=free, availEq=free, frozenBal=str(held))

    await read_wallet(state.wallet, state.stamp + 125, state.rows[0], quote('first_rest', 0))
    await private_account_update(state.wallet, dict(uTime=str(state.stamp + 200), details=[quote('first_ws', 30)]))
    await read_wallet(state.wallet, state.stamp + 150, state.rows[0], quote('intermediate_rest', 20))
    await private_account_update(state.wallet, dict(uTime=str(state.stamp + 240), details=[quote('intermediate_ws', 40)]))
    await read_wallet(state.wallet, state.stamp + 180, state.rows[0], quote('latest_rest', 25))
    await private_account_update(state.wallet, dict(uTime=str(state.stamp + 275), details=[quote('latest_ws', 50)]))
    state.sync()
    assert {a.executor_id for a in await state.run()} == {a.executor.config.id for a in state.levels[:4]}
    assert not state.controller.create_actions_proposal()


@pytest.mark.asyncio
@pytest.mark.parametrize('side,asset,stage,outcome', [
    (side, asset, stage, outcome)
    for side in (TradeType.BUY, TradeType.SELL)
    for asset in ('BTC', 'USDT', 'BTC_gap')
    for stage in ('intent', 'final')
    for outcome in ('confirmed', 'timeout', 'stop', 'wrong_scope', 'send_started', 'missing_task')
] + [(TradeType.SELL, 'BTC_gap', 'intent', 'missing_fee'), (TradeType.SELL, 'BTC_gap', 'intent', 'fee_shortfall'),
     (TradeType.SELL, 'BTC_gap', 'final', 'missing_receipt')])
async def test_local_quote_survives_only_a_bounded_wallet_wait(monkeypatch, side, asset, stage, outcome):
    from hummingbot.core import order_submission_guard
    from hummingbot.core.bot_ownership import BotOwnership

    state = await ladder(monkeypatch, buys=5, skew=True)
    controller = state.controller
    for row in state.levels:
        row.executor.config.amount = row.order.amount = Decimal('.01')
    level = state.levels[0 if side == TradeType.BUY else 5]
    order, config = level.order, level.executor.config
    order.current_state = OrderState.PENDING_CREATE
    order.exchange_order_id = None
    order._local_submission_in_progress = order._managed_before_transport = True
    level.executor._open_order.order = None
    controller.executors_info = [row.executor.executor_info for row in state.levels]
    scope = config.model_dump(mode='json')
    owner = SimpleNamespace(connectors={'okx': state.connector}, lost=False, allow_new_orders=True,
                            automatic_recovery=SimpleNamespace(active=False), active_intents=set(), sent_intents=set(),
                            cleanup_intents={}, intent_scopes={}, submission_tasks=set(), transport_tasks={},
                            _submission_order_tasks={}, spot_outflow=None)
    monkeypatch.setattr(order_submission_guard, '_guard', owner)
    monkeypatch.setattr(order_submission_guard, 'postgres_requested', lambda: True)
    if stage == 'final':
        owner.active_intents.add(order.client_order_id)
        owner.intent_scopes[order.client_order_id] = ('session', 3)

    def denial():
        return controller.native_entry_denial(state.connector, order, config.level_id, scope)

    assert denial() is None
    submitted = dict(scope, id='wrong') if outcome == 'wrong_scope' else scope
    if stage == 'final':
        host, _, _ = await setup_host()
        host.mm_session = SimpleNamespace(id='session', generation=3, status='running',
                                          request=SimpleNamespace(market_mode='spot'),
                                          catalogue=SimpleNamespace(drawdown_policy=lambda: None))
        assert host.mm_runtime_ready(controllers=[controller])
    with order_submission_guard.session_order_scope('session', 3, level_id=config.level_id, executor=submitted):
        BotOwnership._track_submission_task(owner, order)
        if outcome == 'missing_task':
            owner._submission_order_tasks.clear()
        if outcome == 'send_started':
            order._managed_before_transport = False
        if side == TradeType.SELL and (stage == 'intent' or outcome == 'missing_receipt'):
            # No original fee receipt exists until intent persistence.
            del order._cash_sell_reserved_base
            state.connector.get_fee.return_value = (None if outcome == 'missing_fee' else
                                                    AddedToCostTradeFee(percent=Decimal('.001')))
        now = state.wallet.balance_snapshot.read_started_ns + 50_000_000
        use_wallet_clock(monkeypatch, lambda: now)
        if outcome == 'fee_shortfall':
            # Four committed .1 BTC debits and the local .01 fit only before fees.
            await state.dispute(frame_offset=200, availBal='.41', availEq='.41', frozenBal='1')
        elif asset in ('BTC', 'BTC_gap'):
            await state.dispute(frame_offset=200, availBal='999', availEq='999', frozenBal='1' if asset == 'BTC' else '.99')
        else:
            row = dict(state.rows[1], availBal='9990', availEq='9990', frozenBal='9.9')
            await private_account_update(state.wallet, dict(uTime=str(state.stamp + 200), details=[row]))
            state.sync()
        pending, = BotOwnership._quote_wallet_rechecks(owner, state.connector, order)
        if stage == 'final':
            assert not host.mm_runtime_ready(controllers=[controller])
            await host._withdraw_unverified_quotes([controller], halted=False)
        actions = await state.run(report=stage != 'final')
        assert not controller.create_actions_proposal()
        assert denial() is not None
        if outcome in ('wrong_scope', 'missing_task', 'send_started', 'missing_fee', 'fee_shortfall', 'missing_receipt'):
            assert config.id in {a.executor_id for a in actions}
            return
        assert config.id not in {a.executor_id for a in actions}
        assert not pending.is_set()
        if outcome == 'timeout':
            now += 300_000_000
            assert config.id in {a.executor_id for a in await state.run()}
        if outcome == 'stop':
            controller.stop_quote_actions(reason='session_not_admitted')
        now += 20_000_000
        await read_wallet(state.wallet, state.stamp + 400, *state.rows)
        state.sync()
        assert pending.is_set()
        await controller.update_processed_data()
        assert denial() == (None if outcome == 'confirmed' else 'executor_stopping')


@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['ws_gap', 'ws_balanced', 'rest_lag', 'rest_gap', 'rest_then_ws', 'ws_then_rest'])
@pytest.mark.parametrize('age_ms', [90, 850])
async def test_base_gap_keeps_only_funded_quotes_until_original_deadline(monkeypatch, path, age_ms):
    state = await ladder(monkeypatch, buys=5, skew=True)
    committed_buy_guard(state, monkeypatch)
    c = state.controller
    start = state.wallet.balance_snapshot.read_started_ns
    now = start + age_ms * 1_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    deadline = min(now + 300_000_000, start + 1_000_000_000)
    await state.dispute(frame_offset=200, availBal='998.99999999', availEq='998.99999999', frozenBal='1')
    assert not await state.run()

    async def lagging():
        row = state.rows[0]
        if path == 'rest_gap':
            row = dict(row, availBal='997', availEq='997', frozenBal='2')
        await read_wallet(state.wallet, state.stamp + 150, row, state.rows[1])
        state.sync()

    now += 40_000_000
    if path.startswith('rest'):
        await lagging()
    if 'ws' in path:
        free = '997.99999999' if path == 'ws_gap' else '998'
        await state.dispute(frame_offset=250, availBal=free, availEq=free, frozenBal='2')
    if path == 'ws_then_rest':
        await lagging()
    assert not await state.run()
    assert c._quote_retention_deadline_ns == deadline
    assert not c.exposure_within_caps() and not c.create_actions_proposal()
    assert c.prepare_entry_order(state.levels[5].executor.config) is None
    now = deadline
    assert len(await state.run()) == 10


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['private', 'lagging', 'fee', 'equity'])
async def test_base_gap_never_uses_unexplained_cash_or_forgets_a_shortfall(monkeypatch, source):
    state = await ladder(monkeypatch, buys=5, skew=True)
    committed_buy_guard(state, monkeypatch)
    if source == 'fee':
        state.levels[5].order._cash_sell_reserved_base = Decimal('.11')
    short = dict(availBal='.5' if source == 'fee' else '.49', availEq='.49', frozenBal='1')
    if source == 'equity':
        short['availBal'] = '998'
    if source == 'fee':
        short['availEq'] = '.5'
    if source == 'lagging':
        await state.dispute(frame_offset=200, availBal='999', availEq='999', frozenBal='1')
        await read_wallet(state.wallet, state.stamp + 150, dict(state.rows[0], **short), state.rows[1])
    else:
        await state.dispute(frame_offset=200, **short)
    await state.dispute(frame_offset=250, availBal='998', availEq='998', frozenBal='2')
    actions = await state.run()
    assert {a.executor_id for a in actions} == {level.executor.config.id for level in state.levels[5:]}
    assert not state.controller.create_actions_proposal()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['unknown_fee', 'signed_gap', 'rest_short', 'stale_ack'])
async def test_incomplete_base_evidence_cannot_fund_a_sell_on_retry(monkeypatch, case):
    state = await ladder(monkeypatch, buys=5, skew=True)
    if case == 'unknown_fee':
        state.levels[5].order._cash_sell_reserved_base = None
    if case == 'signed_gap':
        row = dict(state.rows[0], availBal='.49', availEq='.49', frozenBal='1')
        await read_wallet(state.wallet, state.stamp + 120, row, state.rows[1])
    if case == 'stale_ack':
        state.levels[5].order.exchange_order_id = None
    await state.dispute(frame_offset=200, availBal='998.99', availEq='998.99', frozenBal='1')
    if case == 'rest_short':
        row = dict(state.rows[0], availBal='.49', availEq='.49', frozenBal='999.51')
        await read_wallet(state.wallet, state.stamp + 150, row, state.rows[1])
    await state.dispute(frame_offset=250, availBal='998', availEq='998', frozenBal='2')
    actions = await state.run()
    stopped = state.levels if case == 'stale_ack' else state.levels[5:]
    assert {a.executor_id for a in actions} == {level.executor.config.id for level in stopped}


def set_base_lot(state, lot='1e-8'):
    pair = state.controller.config.trading_pair
    rule = TradingRule(pair, min_base_amount_increment=Decimal(lot))
    for connector in (state.wallet, state.connector):
        connector.trading_rules[pair] = rule


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['private', 'signed', 'lagging'])
async def test_sub_lot_excess_keeps_only_independently_funded_sells(monkeypatch, caplog, source):
    state = await ladder(monkeypatch, skew=True)
    set_base_lot(state)
    start = state.wallet.balance_snapshot.read_started_ns
    now = start + 100_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    excess = dict(state.rows[0], availBal='998.000000000001', availEq='998.000000000001', frozenBal='2')
    if source == 'signed':
        await read_wallet(state.wallet, state.stamp + 120, excess, state.rows[1])
    if source == 'private':
        await state.dispute(frame_offset=200, **excess)
    else:
        await state.dispute(frame_offset=200, availBal='999', availEq='999', frozenBal='1')
    if source == 'lagging':
        await read_wallet(state.wallet, state.stamp + 150, excess, state.rows[1])
        state.sync()
    assert not await state.run()
    c = state.controller
    assert not c.create_actions_proposal() and c.prepare_entry_order(state.levels[0].executor.config) is None
    assert not state.wallet.balance_faults['BTC'].cash_hold.exact
    if source != 'lagging':
        record, = [r for r in caplog.records if getattr(r, 'event', None) == 'okx_wallet_recheck']
        line = ServiceFormatter('json', {}).format(record)
        key = 'wallet_signed_cash_split' if source == 'signed' else 'wallet_cash_split'
        assert json.loads(line)[key] == 'above_cash_sub_lot'
        assert '998.000000000001' not in line
    now += 100_000_000
    await state.dispute(frame_offset=300, availBal='997', availEq='997', frozenBal='3')
    assert not await state.run()
    assert not state.wallet.balance_faults['BTC'].cash_hold.exact
    now = start + 400_000_000
    assert len(await state.run()) == 10


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['discount', 'signed_discount', 'lagging_discount', 'fee', 'missing_debit',
                                  'whole_lot', 'no_rule', 'smaller_lot', 'partial', 'pending', 'local'])
async def test_sub_lot_excess_cannot_fund_a_shortfall_or_pending_sell(monkeypatch, case):
    state = await ladder(monkeypatch, buys=5, skew=True)
    if case != 'no_rule':
        set_base_lot(state)
    guard = committed_buy_guard(state, monkeypatch)
    sell = state.levels[5].order
    if case in ('pending', 'local'):
        pending_wallet_order(state, guard, 5, local=case == 'local')
    if case in ('fee', 'local'):
        sell._cash_sell_reserved_base = Decimal('.1001')
    if case == 'missing_debit':
        del sell._cash_sell_reserved_base
    if case == 'partial':
        sell.current_state = OrderState.PARTIALLY_FILLED
        sell.executed_amount_base = Decimal('.01')
    free = '.5' if 'discount' in case else '.50001'
    frozen = Decimal(1000) - Decimal(free) + Decimal('1e-8' if case == 'whole_lot' else '1e-12')
    row = dict(state.rows[0], availBal=free, availEq=free, frozenBal=str(frozen))
    if case == 'signed_discount':
        await read_wallet(state.wallet, state.stamp + 125, row, state.rows[1])
    if case in ('signed_discount', 'lagging_discount'):
        await state.dispute(frame_offset=200, availBal='999', availEq='999', frozenBal='1')
    else:
        await state.dispute(frame_offset=200, **row)
    if case == 'lagging_discount':
        await read_wallet(state.wallet, state.stamp + 150, row, state.rows[1])
        state.sync()
    if case == 'smaller_lot':
        set_base_lot(state, '1e-12')
    if 'discount' in case:
        await state.dispute(frame_offset=300, availBal='997', availEq='997', frozenBal='3')
    expected = state.levels[5:6] if case == 'pending' else state.levels[5:]
    assert {a.executor_id for a in await state.run()} == {level.executor.config.id for level in expected}
    assert not state.controller.create_actions_proposal()


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['signed', 'private'])
async def test_overstated_base_cannot_back_sell_at_first_dispute(monkeypatch, source):
    state = await ladder(monkeypatch, buys=5, skew=True)
    if source == 'signed':
        row = dict(state.rows[0], frozenBal='.01')
        await read_wallet(state.wallet, state.stamp + 120, row, state.rows[1])
    await state.dispute(frame_offset=200, availBal='999', availEq='999',
                        frozenBal='1.01' if source == 'private' else '1')
    actions = await state.run()
    assert {a.executor_id for a in actions} == {level.executor.config.id for level in state.levels[5:]}


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['covered', 'fee_short', 'changed_terms', 'wrong_session', 'lost_ack', 'late_fill', 'over_cap'])
async def test_inflight_buy_hold_is_counted_once_without_retaining_the_pending_order(monkeypatch, case):
    state = await ladder(monkeypatch, buys=5, skew=True)
    guard = committed_buy_guard(state, monkeypatch)
    owner = guard.owner
    order = pending_wallet_order(state, guard, 0)
    key = order.client_order_id
    reserved = guard.projection.reserved()
    guard.projection.net = Decimal(500) - reserved
    if case == 'fee_short':
        free = reserved - Decimal('.01')
    else:
        free = reserved
    if case == 'wrong_session':
        owner.intent_scopes[key] = ('old', 3)
    elif case == 'changed_terms':
        guard.projection.reservations[key].price -= Decimal('.01')
    elif case == 'lost_ack':
        owner.transport_tasks.clear()
    elif case == 'late_fill':
        guard.projection.reservations[key].seen.add(('okx', key, 'late'))
    elif case == 'over_cap':
        guard.projection.net += Decimal('.01')
    before = guard.projection.reserved()
    row = dict(state.rows[1], availBal=str(free), availEq=str(free), frozenBal=str(10000 - free))
    await private_account_update(state.wallet, dict(uTime=str(state.stamp + 200), details=[row]))
    state.sync()
    actions = await state.run()
    expected = state.levels[:1 if case == 'covered' else 5]
    assert {a.executor_id for a in actions} == {level.executor.config.id for level in expected}
    assert guard.projection.reserved() == before
    assert not state.controller.create_actions_proposal()


def pending_wallet_order(state, guard, index, *, local=False):
    level = state.levels[index]
    order, config = level.order, level.executor.config
    owner, task = guard.owner, asyncio.current_task()
    key = order.client_order_id
    guard._recorded_creations.pop(key, None)
    order.current_state = OrderState.PENDING_CREATE
    order.exchange_order_id = None
    order._local_submission_in_progress = True
    owner._submission_order_tasks[id(order)] = task
    owner.submission_tasks = {task}
    owner.transport_tasks = {} if local else {task: 1}
    owner.active_intents.add(key)
    owner.intent_scopes[key] = ('session', 3)
    if local:
        order._managed_before_transport = True
        order._local_quote_scope = (('session', 3), config.controller_id, config.id, config.level_id)
        owner.sent_intents.discard(key)
    else:
        owner.sent_intents.add(key)
    return order


@pytest.mark.asyncio
@pytest.mark.parametrize('index', [0, 5], ids=['buy', 'sell'])
@pytest.mark.parametrize('source', ['private', 'signed', 'lagging', 'both'])
async def test_sub_lot_keeps_fully_reserved_local_waiter_until_signed_proof(monkeypatch, index, source):
    state = await ladder(monkeypatch, buys=5, skew=True)
    set_base_lot(state)
    for level in state.levels:
        level.executor.config.amount = level.order.amount = Decimal('.01')
        if level.order.trade_type == TradeType.SELL:
            level.order._cash_sell_reserved_base = level.order.amount
    guard = committed_buy_guard(state, monkeypatch)
    order = pending_wallet_order(state, guard, index, local=True)
    before = guard.projection.reserved()
    config = state.levels[index].executor.config
    excess = dict(state.rows[0], availBal='998.000000000001', availEq='998.000000000001', frozenBal='2')
    if source == 'signed':
        await read_wallet(state.wallet, state.stamp + 120, excess, state.rows[1])
    if source in ('private', 'both'):
        await state.dispute(frame_offset=200, **excess)
    else:
        await state.dispute(frame_offset=200, availBal='999', availEq='999', frozenBal='1')
    if source == 'lagging':
        await read_wallet(state.wallet, state.stamp + 150, excess, state.rows[1])
    if source == 'both':
        quote = dict(state.rows[1], availBal='9990', availEq='9990', frozenBal='9.9')
        await private_account_update(state.wallet, dict(uTime=str(state.stamp + 210), details=[quote]))
    state.sync()
    assert not await state.run()
    assert not state.controller.create_actions_proposal()
    assert not state.controller.exposure_within_caps()
    assert guard.projection.reserved() == before
    assert order.client_order_id not in guard.owner.sent_intents
    await read_wallet(state.wallet, state.stamp + 400, *state.rows)
    state.sync()
    await state.controller.update_processed_data()
    assert state.controller.native_entry_denial(
        state.connector, order, config.level_id, config.model_dump(mode='json')) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('index', [0, 5], ids=['buy', 'sell'])
@pytest.mark.parametrize('case', ['covered', 'stale_task', 'wrong_scope', 'wrong_session', 'lost_intent', 'timeout',
                                  'marker_excess', 'transport_excess'])
async def test_wallet_during_marker_requires_current_task_and_strict_pending_proof(monkeypatch, caplog, index, case):
    state = await ladder(monkeypatch, buys=5, skew=True)
    guard = committed_buy_guard(state, monkeypatch)
    order = pending_wallet_order(state, guard, index, local=True)
    key = order.client_order_id
    order._managed_before_transport = False
    guard.owner.sent_intents.add(key)
    order._send_marker_task = asyncio.current_task() if case != 'stale_task' else object()
    if case == 'transport_excess':
        del order._send_marker_task
        guard.owner.transport_tasks[asyncio.current_task()] = 1
    if case == 'wrong_scope':
        order._local_quote_scope = None
    if case == 'wrong_session':
        guard.owner.intent_scopes[key] = ('session', 2)
    if case == 'lost_intent':
        guard.owner.active_intents.remove(key)
    before = guard.projection.reserved()
    now = state.wallet.balance_snapshot.read_started_ns + 50_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    set_base_lot(state)
    free = '999.000000000001' if case.endswith('_excess') else '999'
    await state.dispute(frame_offset=200, availBal=free, availEq=free, frozenBal='1')
    stops = [a.executor_id for a in await state.run()]
    if case in ('covered', 'timeout', 'transport_excess'):
        assert not stops
        if case in ('timeout', 'transport_excess'):
            # A scoped transport has already crossed the marker. Independent
            # free cash can preserve it only until the original deadline.
            now += 300_000_000
            assert len(await state.run()) == 10
    else:
        assert stops == [state.levels[index].executor.config.id]
        record = next(r for r in caplog.records if getattr(r, 'event', None) == 'mm_spot_withdrawal')
        stage = 'recording_send' if case == 'marker_excess' else 'unverified'
        assert json.loads(ServiceFormatter('json', {}).format(record))['withdrawal_stages'] == stage
    assert not state.controller.create_actions_proposal()
    assert guard.projection.reserved() == before
    assert key in guard.owner.sent_intents


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['exact', 'short', 'pair', 'side', 'type'])
async def test_uncommitted_buy_charges_its_flat_fee_only_for_matching_spot_terms(monkeypatch, change):
    from hummingbot.core.data_type.common import OrderType
    from hummingbot.core.data_type.trade_fee import TokenAmount

    state = await ladder(monkeypatch, buys=2, skew=True)
    guard = committed_buy_guard(state, monkeypatch)
    order = pending_wallet_order(state, guard, 0, local=True)
    other = state.levels[1].order
    key = order.client_order_id
    guard.owner.active_intents.remove(key)
    guard.orders.pop(key)
    projection = guard.projection
    projection.reservations.pop(key)
    saved = projection.reserved()
    flat = Decimal('.05')

    def fee(base, quote, order_type, side, amount, price, **kwargs):
        return AddedToCostTradeFee(flat_fees=[TokenAmount(quote, flat)] if price == order.price else [])

    state.connector.get_fee.side_effect = fee
    principal = order.amount * order.price
    required = saved + principal * (1 + guard.config.fee_allowance_rate) + flat
    projection.net = guard.config.max_net_outflow_quote - required
    if change == 'short':
        projection.net += Decimal('1e-10')
    elif change == 'pair':
        order.trading_pair = 'ETH-USDT'
    elif change == 'side':
        order.trade_type = TradeType.SELL
    elif change == 'type':
        order.order_type = OrderType.LIMIT
    cost = guard.retained_buy_cost(state.connector, [other, order], ('session', 3),
                                   principal + other.amount * other.price,
                                   local_entries={key: state.levels[0].executor.config})
    assert cost == (required if change == 'exact' else None)
    assert projection.reserved() == saved


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['covered', 'over_cap', 'terms', 'before_intent', 'before_intent_funded',
                                  'before_intent_principal_only', 'before_intent_fee_short',
                                  'wrong_session', 'lost_task', 'fill', 'lost_hold', 'fee_short'])
async def test_local_buy_only_offsets_its_own_verified_hold(monkeypatch, case):
    state = await ladder(monkeypatch, buys=5, skew=True)
    guard = committed_buy_guard(state, monkeypatch)
    order = pending_wallet_order(state, guard, 0, local=True)
    key = order.client_order_id
    projection = guard.projection
    projection.net = Decimal(500) - projection.reserved()
    if case == 'over_cap':
        projection.net += Decimal('.01')
    elif case == 'terms':
        projection.reservations[key].price -= Decimal('.01')
    elif case.startswith('before_intent'):
        guard.owner.active_intents.remove(key)
        guard.orders.pop(key)
        projection.reservations.pop(key)
        projection.net = Decimal(500) - projection.reserved()
        principal = order.amount * order.price
        if case == 'before_intent_principal_only':
            projection.net -= principal
        elif case in ('before_intent_funded', 'before_intent_fee_short'):
            projection.net -= principal * (1 + guard.config.fee_allowance_rate)
            if case == 'before_intent_fee_short':
                projection.net += Decimal('1e-10')
    elif case == 'lost_hold':
        projection.reservations.pop(key)
    elif case == 'wrong_session':
        guard.owner.intent_scopes[key] = ('other', 3)
    elif case == 'lost_task':
        guard.owner._submission_order_tasks.clear()
    elif case == 'fill':
        projection.reservations[key].seen.add(('okx', key, 'late'))
    reserved = projection.reserved()
    row = dict(state.rows[1], availBal='9990', availEq='9990', frozenBal='9')
    if case == 'fee_short':
        row.update(availBal=str(reserved - Decimal('.01')), availEq=str(reserved - Decimal('.01')))
    await private_account_update(state.wallet, dict(uTime=str(state.stamp + 200), details=[row]))
    state.sync()
    stops = {action.executor_id for action in await state.run()}
    peers = {level.executor.config.id for level in state.levels[1:5]}
    if case in ('covered', 'before_intent_funded'):
        assert not stops
    else:
        assert peers <= stops
    assert projection.reserved() == reserved
    assert not state.controller.create_actions_proposal()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['gap', 'equity_only', 'fee_missing', 'short', 'changed_cash', 'late_fill',
                                  'lost_ack', 'expired', 'base_gap', 'base_unverified', 'peer_fee_missing'])
async def test_sell_awaiting_ack_during_usdt_gap_needs_independent_base_proof(monkeypatch, case):
    state = await ladder(monkeypatch, buys=5, skew=True)
    guard = committed_buy_guard(state, monkeypatch)
    order = pending_wallet_order(state, guard, 5)
    if case == 'fee_missing':
        del order._cash_sell_reserved_base
    elif case == 'peer_fee_missing':
        del state.levels[6].order._cash_sell_reserved_base
    elif case == 'base_gap':
        state.rows[0] = dict(state.rows[0], availBal='999', availEq='999', frozenBal='.9')
    elif case == 'short':
        order._cash_sell_reserved_base = Decimal('.1001')
        state.rows[0] = dict(state.rows[0], availBal='.5', availEq='.5', frozenBal='999.5')
    signed = dict(state.rows[1], availBal='9999', availEq='9999')
    await read_wallet(state.wallet, state.stamp + 125, state.rows[0], signed)
    row = dict(signed, availBal='9990', availEq='9990', frozenBal='9.5')
    if case == 'equity_only':
        row = dict(signed, eq='10000.1', frozenBal='.1')
    elif case == 'changed_cash':
        row['cashBal'] = '9999.8'
    await private_account_update(state.wallet, dict(uTime=str(state.stamp + 200), details=[row]))
    state.sync()
    if case in ('late_fill', 'expired', 'lost_ack', 'base_unverified'):
        start = state.wallet.balance_faults['USDT'].received_ns
        now = start + 299_000_000
        use_wallet_clock(monkeypatch, lambda: now)
        assert not await state.run()
        assert not state.controller.create_actions_proposal()
        if case == 'late_fill':
            order.executed_amount_base = Decimal('.01')
        elif case == 'lost_ack':
            guard.owner.transport_tasks.clear()
        elif case == 'base_unverified':
            await state.dispute(frame_offset=250, availBal='999', availEq='999', frozenBal='.9')
        else:
            now = start + 300_000_000
    stops = {a.executor_id for a in await state.run()}
    if case in ('gap', 'equity_only'):
        assert not stops
    else:
        assert state.levels[5].executor.config.id in stops
    assert not state.controller.create_actions_proposal()


@pytest.mark.asyncio
@pytest.mark.parametrize('service_first', [False, True])
async def test_full_wallet_withdrawal_preserves_level_reasons(monkeypatch, caplog, service_first):
    state = await ladder(monkeypatch, buys=10, skew=True)
    c = state.controller
    state.levels[0].executor.config.timestamp -= c.config.executor_refresh_time + 1
    row = dict(state.rows[1], availBal='9990', availEq='9990', frozenBal='9')
    await private_account_update(state.wallet, dict(uTime=str(state.stamp + 200), details=[row]))
    state.sync()
    if service_first:
        host, _, _ = await setup_host()
        host.mm_session = SimpleNamespace(id='session', generation=3, status='running',
                                          request=SimpleNamespace(market_mode='spot'),
                                          catalogue=SimpleNamespace(drawdown_policy=lambda: None))
        c.executors_info = [level.executor.executor_info for level in state.levels]
        assert not host.mm_runtime_ready(controllers=[c])
        await host._withdraw_unverified_quotes([c], halted=False)
        assert not c.session_admitted
    assert len(await state.run()) == 10
    record, = [r for r in caplog.records if getattr(r, 'event', None) == 'mm_spot_withdrawal']
    payload = json.loads(ServiceFormatter('json', {}).format(record))
    assert payload['scope'] == 'controller'
    assert payload['retention_denial'] == 'no_verified_quotes'
    assert payload['withdrawal_reasons'].split(',') == ['quote_refresh'] + ['quote_balance_unverified'] * 9
    assert not c.create_actions_proposal()


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('report', ['published', 'lagging', 'account_wait', 'paced', 'partial', 'wrong_generation',
                                    'wrong_order', 'missing', 'lookup_error'])
async def test_wallet_rebuild_bypasses_only_proven_filled_levels(monkeypatch, caplog, side, report):
    from test.hummingbot.strategy_v2.controllers.test_inventory_cap_lifecycle import fill

    state = await ladder(monkeypatch, buys=5, skew=True)
    c = state.controller
    now = state.wallet.balance_snapshot.read_started_ns + 10_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    c.executors_info = [item.executor.executor_info for item in state.levels]
    orchestrator = state.levels[0].orchestrator
    active = [item.executor for item in state.levels]
    orchestrator.active_executors[c.config.id] = active
    c.bind_spot_entries(lambda ids: orchestrator.spot_entries(c.config.id, ids))
    filled = [item for item in state.levels if item.order.trade_type == side]
    for i, item in enumerate(filled):
        order = item.order
        partial = report == 'partial' and i == 0
        assert fill(order, str(i + 1), order.amount / 2 if partial else order.amount)
        order.current_state = OrderState.PARTIALLY_FILLED if partial else OrderState.FILLED
        if not partial:
            del state.connector.in_flight_orders[order.client_order_id]
    if report == 'paced':
        from hummingbot.strategy_v2.utils.mm_admission import SpotRequotePacing

        # A peer was just queued before the next fill and wallet dispute.
        c._requote = SpotRequotePacing()
        c._requote.queued(side, now)
    if report in ('published', 'account_wait', 'paced'):
        c.executors_info = [item.executor.executor_info for item in state.levels]
    elif report == 'wrong_generation':
        actor = filled[0].executor
        actor.config = actor.config.model_copy(update={'mm_generation': 2})
    elif report == 'missing':
        active.remove(filled[0].executor)
    elif report == 'wrong_order':
        filled[0].executor._open_order.order_id = 'other-order'
    elif report == 'lookup_error':
        def unavailable(ids):
            raise RuntimeError('executor report unavailable')

        c.bind_spot_entries(unavailable)

    okx_account_observations.request_wallet_recheck(state.wallet, 'USDT', state.stamp + 200, local_dispute=True)
    state.sync()
    if report == 'account_wait':
        stops = c.stop_quote_actions(wait_for_account=True, reason='account_balance_unavailable')
        assert not {item.executor.config.id for item in filled}.intersection(a.executor_id for a in stops)
    else:
        await c.control_task()
        stops = c.actions_queue.get_nowait()
    if report in ('published', 'lagging'):
        record, = [r for r in caplog.records if getattr(r, 'event', None) == 'mm_spot_withdrawal']
        assert record.withdrawal_stages.split(',').count('fill_handoff') == len(filled)
    assert all(isinstance(a, StopExecutorAction) and a.keep_position for a in stops)
    assert {item.executor.config.id for item in state.levels if item.order.trade_type != side} <= {
        a.executor_id for a in stops}
    assert not c.create_actions_proposal()

    # Simulate publication after the handoff, cancellation and signed read.
    state.connector.in_flight_orders.clear()
    state.levels.clear()
    now += 100_000_000
    await read_wallet(state.wallet, state.stamp + 300, *state.rows)
    state.sync()
    actions = await state.run()
    assert sum(a.executor_config.side != side for a in actions) == 1
    proposed = [a.executor_config.level_id for a in actions if a.executor_config.side == side]
    if report in ('published', 'lagging', 'account_wait', 'paced'):
        levels = {item.executor.config.level_id for item in filled}

        assert len(actions) == MAX_READY_SENDS
        assert {item.executor.config.level_id for item in filled
                if c._requote.is_handoff(item.executor.config)} == levels - set(proposed)
        entries = [pending(monkeypatch, state, a) for a in actions]
        assert not await state.run()
        for entry in entries:
            acknowledge(entry)
        proposed.extend(a.executor_config.level_id for a in await state.run())
        assert levels <= set(proposed)
        assert set(proposed[1:]) <= levels
        assert len(proposed) == len(set(proposed))
        assert not any(c._requote.is_handoff(item.executor.config) for item in filled)
        assert not await state.run()
    else:
        assert len(proposed) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('peer', ['open', 'interval', 'missing', 'partial', 'wrong_price', 'pending_cancel', 'lookup_error'])
async def test_mixed_wallet_withdrawal_replaces_two_fills_on_first_verified_turn(monkeypatch, caplog, side, peer):
    """00592 withdrew two filled levels, one working peer and the opposite ladder together."""
    from test.hummingbot.strategy_v2.controllers.test_inventory_cap_lifecycle import fill

    from hummingbot.strategy_v2.utils.mm_admission import SpotRequotePacing

    state = await ladder(monkeypatch, buys=3, skew=True)
    c = state.controller
    now = state.wallet.balance_snapshot.read_started_ns + 10_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    for item in state.levels[6:]:
        del state.connector.in_flight_orders[item.order.client_order_id]
    del state.levels[6:]
    sibling, *filled = [item for item in state.levels if item.order.trade_type == side]
    for i, item in enumerate(filled):
        assert fill(item.order, str(i + 1), item.order.amount)
        item.order.current_state = OrderState.FILLED
        del state.connector.in_flight_orders[item.order.client_order_id]
    if peer == 'interval':
        c._requote = SpotRequotePacing()
        c._requote.queued(side, now)
    elif peer == 'missing':
        del state.connector.in_flight_orders[sibling.order.client_order_id]
    elif peer == 'partial':
        assert fill(sibling.order, '3', sibling.order.amount / 2)
        sibling.order.current_state = OrderState.PARTIALLY_FILLED
    elif peer == 'wrong_price':
        sibling.order.price += Decimal('1')
    elif peer == 'pending_cancel':
        sibling.order.current_state = OrderState.PENDING_CANCEL

    okx_account_observations.request_wallet_recheck(state.wallet, 'USDT', state.stamp + 200, local_dispute=True)
    state.sync()
    if peer == 'lookup_error':
        c.executors_info = [item.executor.executor_info for item in state.levels]
        with monkeypatch.context() as patch:
            def unavailable(*args):
                raise RuntimeError('order lookup unavailable')

            patch.setattr(c.market_data_provider, 'get_connector_with_fallback', unavailable)
            stops = c.stop_quote_actions(reason='account_balance_unavailable')
    else:
        stops = await state.run()
    assert len(stops) == 6 and all(isinstance(a, StopExecutorAction) for a in stops)
    record, = [r for r in caplog.records if getattr(r, 'event', None) == 'mm_spot_withdrawal']
    logged = json.loads(ServiceFormatter('json', {}).format(record))
    assert logged['wallet_handoff_levels'] == (2 if peer in ('open', 'interval') else 0)
    assert not c.create_actions_proposal()
    # A wallet read alone cannot release occupied levels.
    now += 60_000_000
    await read_wallet(state.wallet, state.stamp + 300, *state.rows)
    state.sync()
    levels = {item.executor.config.level_id for item in filled}
    assert not levels.intersection(a.executor_config.level_id for a in c.create_actions_proposal())
    state.connector.in_flight_orders.clear()
    state.levels.clear()
    now += 40_000_000
    actions = await state.run()
    proposed = [a.executor_config.level_id for a in actions if a.executor_config.side == side]
    if peer in ('open', 'interval'):
        assert set(proposed) == levels and len(proposed) == 2
    else:
        assert len(proposed) == 1
    assert sum(a.executor_config.side != side for a in actions) == 1
    assert not await state.run()
    assert c._requote.wake_ns == now + SpotRequotePacing.INTERVAL_NS
    if peer in ('open', 'interval'):
        # The pacing exception grants no right to send after a new dispute.
        config = next(a.executor_config for a in actions if a.executor_config.side == side)
        config.controller_id = c.config.id
        scope = config.model_dump(mode='json')
        order = SimpleNamespace(trading_pair=config.trading_pair, trade_type=side,
                                price=config.entry_price, amount=config.amount)
        assert c.native_entry_denial(state.connector, order, config.level_id, scope) is None
        await state.dispute(frame_offset=400, frozenBal='50')
        assert c.native_entry_denial(state.connector, order, config.level_id, scope) == 'account_balance_unavailable'


@pytest.mark.asyncio
@pytest.mark.parametrize('old', [True, False])
async def test_first_spot_ladder_prefetches_aging_wallet_before_first_ack(monkeypatch, old):
    state = await ladder(monkeypatch, buys=5)
    c, wallet = state.controller, state.wallet
    state.connector.in_flight_orders.clear()
    state.levels.clear()
    c.executors_info = []
    c.market_data_provider.connectors = {'okx': wallet}
    wallet._time_synchronizer.add_time_offset_ms_sample(100)
    original = wallet.balance_snapshot
    now = original.read_started_ns + (4_800_000_000 if old else 100_000_000)
    use_wallet_clock(monkeypatch, lambda: now)
    assert not wallet.in_flight_orders
    actions = await state.run()
    assert any(isinstance(a, CreateExecutorAction) for a in actions)
    assert wallet._poll_notifier.wallet_refresh is old
    assert not wallet._poll_notifier.full_poll
    assert wallet.balance_snapshot is original


@pytest.mark.asyncio
@pytest.mark.parametrize('read_delay_ns', [10_000_000, 3_000_000_000])
async def test_wallet_rebuild_stages_depth_across_publications_and_resumes_after_quiet_period(monkeypatch, read_delay_ns):
    state = await ladder(monkeypatch, buys=5)
    now = time.monotonic_ns()
    use_wallet_clock(monkeypatch, lambda: now)
    await private_account_update(state.wallet, dict(uTime=str(state.stamp + 190),
                                                    details=[dict(state.rows[1], availBal='9900', availEq='9900')]))
    await state.dispute(frame_offset=200, availBal='999', availEq='999', frozenBal='2')
    assert len(await state.run()) == 10
    state.connector.in_flight_orders.clear()
    state.levels.clear()
    assert not await state.run()
    now += read_delay_ns
    await read_wallet(state.wallet, state.stamp + 300, *state.rows)
    state.sync()
    actions = await state.run()
    assert sorted(a.executor_config.side.name for a in actions) == ['BUY', 'SELL']
    assert state.controller._requote.wake_ns == now + 200_000_000
    assert not await state.run()
    now += 200_000_000
    assert len(await state.run()) == 2
    now += 2_000_000_000
    await read_wallet(state.wallet, state.stamp + 400, *state.rows)
    state.sync()
    assert len(await state.run()) > 2


@pytest.mark.asyncio
async def test_repeated_wallet_withdrawal_delays_identical_buy_but_still_checks_fresh_funds(monkeypatch):
    state = await ladder(monkeypatch, buys=1)
    c = state.controller
    first = state.levels[0]
    first.order.price = first.executor.config.entry_price = c.get_price_and_amount('buy_0')[0]
    now = time.monotonic_ns()
    use_wallet_clock(monkeypatch, lambda: now)
    locked = dict(state.rows[1], availBal='9990', availEq='9990', frozenBal='10')
    for attempt in range(2):
        level = state.levels[0]
        offset = 200 + 200 * attempt
        await private_account_update(state.wallet, dict(uTime=str(state.stamp + offset), details=[locked]))
        state.sync()
        assert [a.executor_id for a in await state.run()] == [level.executor.config.id]
        level.order.current_state = OrderState.CANCELED
        del state.connector.in_flight_orders[level.order.client_order_id]
        state.levels.pop(0)
        now += 10_000_000
        await read_wallet(state.wallet, state.stamp + offset + 50, *state.rows)
        state.sync()
        buys = [a.executor_config for a in await state.run() if a.executor_config.side == TradeType.BUY]
        if not attempt:
            config, = buys
            assert config.entry_price == first.order.price
            config.controller_id = c.config.id
            replacement = seed_lifecycle(monkeypatch, c, config)
            state.connector.in_flight_orders[replacement.order.client_order_id] = replacement.order
            state.levels.insert(0, replacement)
            now += 250_000_000
    assert not buys
    assert 'wallet_requote_wait' in c.quote_diagnostics['reasons']['BUY']
    now += 600_000_000
    await read_wallet(state.wallet, state.stamp + 500, state.rows[0], cash('USDT', 0, state.stamp + 500))
    state.sync()
    assert not any(isinstance(a, CreateExecutorAction) and a.executor_config.side == TradeType.BUY for a in await state.run())
    await read_wallet(state.wallet, state.stamp + 600, state.rows[0], cash('USDT', 10000, state.stamp + 600))
    state.sync()
    assert any(a.executor_config.side == TradeType.BUY for a in await state.run())


@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
def test_fill_handoff_skips_only_the_peer_interval_and_expires_after_queueing(side):
    from hummingbot.strategy_v2.utils.mm_admission import SpotRequotePacing

    pacing = SpotRequotePacing()
    filled, peer, repeated = [SimpleNamespace(side=side, level_id=f'{side.name.lower()}_{i}', entry_price=Decimal('101'))
                              for i in range(3)]
    pacing.withdrawn(repeated, 0)
    pacing.withdrawn(repeated, 1)
    pacing.queued(side, 2)
    pacing.filled_levels([(side, filled.level_id), (side, repeated.level_id)])
    assert not pacing.waiting(filled, 3)
    assert pacing.waiting(peer, 3)
    assert pacing.waiting(repeated, 3)
    pacing.queued(side, 4, level_id=filled.level_id)
    assert pacing.waiting(filled, 5)
    assert pacing.is_handoff(repeated)


@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
def test_repeated_wallet_withdrawal_backoff_is_bounded_and_specific_to_the_same_tick(side):
    from hummingbot.strategy_v2.utils.mm_admission import SpotRequotePacing

    pacing = SpotRequotePacing()
    config = SimpleNamespace(side=side, level_id=f'{side.name.lower()}_0', entry_price=Decimal('101'))
    now = 0
    for delay_ms in (0, 500, 1000, 2000, 2000):
        pacing.withdrawn(config, now)
        deadline = now + delay_ms * 1_000_000
        if delay_ms:
            assert pacing.waiting(config, deadline - 1)
            changed = SimpleNamespace(**{**vars(config), 'entry_price': Decimal('102')})
            assert not pacing.waiting(changed, now)
        assert not pacing.waiting(config, deadline)
        now = deadline + 1
    now += 5_000_000_000
    pacing.withdrawn(config, now)
    assert not pacing.waiting(config, now)


@pytest.mark.asyncio
async def test_wallet_withdrawal_still_stops_an_executor_without_level_metadata(monkeypatch):
    state = await ladder(monkeypatch)
    c = state.controller
    row = c.executors_info[0].model_copy(update={'config': SimpleNamespace(side=TradeType.SELL)})
    c.executors_info = [row]
    actions = c.stop_quote_actions(reason='account_balance_unavailable')
    assert [a.executor_id for a in actions] == [row.id]


@pytest.mark.asyncio
async def test_wallet_rebuild_restores_all_twenty_levels_without_duplicates(monkeypatch):
    state = await ladder(monkeypatch, buys=10)
    now = time.monotonic_ns()
    started_ns = now
    wall = time.time()
    monkeypatch.setattr(time, 'time', lambda: wall + (now - started_ns) / 1e9)
    use_wallet_clock(monkeypatch, lambda: now)
    row = dict(state.rows[1], availBal='9990', availEq='9990', frozenBal='10')
    await private_account_update(state.wallet, dict(uTime=str(state.stamp + 200), details=[row]))
    state.sync()
    assert len(await state.run()) == 10
    state.connector.in_flight_orders.clear()
    state.levels.clear()
    placed = set()
    for tick in range(10):
        now += 200_000_000
        await read_wallet(state.wallet, state.stamp + 300 + tick * 200, *state.rows)
        state.sync()
        actions = await state.run()
        assert len(actions) == 2
        assert {a.executor_config.side for a in actions} == {TradeType.BUY, TradeType.SELL}
        for action in actions:
            config = action.executor_config
            assert config.level_id not in placed
            placed.add(config.level_id)
            config.controller_id = state.controller.config.id
            level = seed_lifecycle(monkeypatch, state.controller, config)
            order = level.order
            order.client_order_id = config.level_id
            order.exchange_order_id = 'venue-' + config.level_id
            level.executor._open_order = TrackedOrder(order.client_order_id)
            level.executor._open_order.order = order
            state.connector.in_flight_orders[order.client_order_id] = order
            state.levels.append(level)
        # An immediate executor publication must not start the next batch.
        assert not await state.run()
    assert len(placed) == 20


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['mark', 'short', 'unknown_fee', 'mixed', 'cash_change', 'availability', 'old', 'pending'])
async def test_only_settled_sells_with_independent_btc_can_bridge_usdt_mark_dispute(monkeypatch, case):
    state = await ladder(monkeypatch, buys=int(case == 'mixed'), skew=True)
    base = state.rows[0]
    if case == 'short':
        base = dict(base, availBal='.99', availEq='.99', frozenBal='999.01')
    if case == 'unknown_fee':
        del state.levels[0].order._cash_sell_reserved_base
    if case == 'pending':
        state.levels[0].order.current_state = OrderState.PENDING_CREATE
    signed = dict(state.rows[1], availBal='9999', availEq='9999')
    await read_wallet(state.wallet, state.stamp + 125, base, signed)
    now = state.wallet.balance_snapshot.read_started_ns + (1_300_000_000 if case == 'old' else 1_050_000_000)
    use_wallet_clock(monkeypatch, lambda: now)
    row = dict(signed, eq='10000.1', frozenBal='.1')
    if case == 'cash_change':
        row['cashBal'] = '9999.9'
    if case == 'availability':
        row['availBal'] = '9998'
    await private_account_update(state.wallet, dict(uTime=str(state.stamp + 200), details=[row]))
    state.sync()
    actions = await state.run()
    assert not state.controller.create_actions_proposal()
    if case == 'mixed':
        assert [a.executor_id for a in actions] == [state.levels[0].executor.config.id]
        assert state.levels[0].order.client_order_id in state.connector.in_flight_orders
        now += 250_000_000
        assert len(await state.run()) == 9
        return
    if case != 'mark':
        assert len(actions) == 10
        return
    assert actions == []
    now += 249_000_000
    assert await state.run() == []
    now += 1_000_000
    assert len(await state.run()) == 10


@pytest.mark.asyncio
async def test_resting_order_fee_uses_actual_size_not_new_allocation(monkeypatch):
    from hummingbot.core.data_type.trade_fee import TokenAmount

    state = await ladder(monkeypatch, skew=True)
    c = state.controller
    c.config.total_amount_quote = Decimal('11')
    c.config.spread_policy = SpreadPolicyConfig(fee_floor=True)
    c._spread_policy = SpreadPolicy(c.config.spread_policy)
    state.connector.get_fee.return_value = AddedToCostTradeFee(flat_fees=[TokenAmount('USDT', Decimal('.009'))])
    await state.dispute(frame_offset=200)
    actions = await state.run()
    assert c._effective_spreads[1][0] > Decimal('.001')
    assert not c.spread_quote_valid(TradeType.SELL, Decimal('100.1'), Decimal('.1'))
    assert actions == []
    # A new fee above the actual edge must still revoke the first SELL.
    state.connector.get_fee.return_value = AddedToCostTradeFee(flat_fees=[TokenAmount('USDT', Decimal('.011'))])
    assert [a.executor_id for a in await state.run()] == [state.levels[0].executor.config.id]


@pytest.mark.asyncio
async def test_wallet_quote_policy_reports_price_spread_and_fee_per_withdrawal(monkeypatch, caplog):
    state = await ladder(monkeypatch, skew=True)
    controller = state.controller
    controller.config.spread_policy = SpreadPolicyConfig(fee_floor=True)
    controller._spread_policy = SpreadPolicy(controller.config.spread_policy)
    state.connector.get_fee.return_value = AddedToCostTradeFee(percent=Decimal('.0015'))
    for index, price in ((1, '100.05'), (2, '201')):
        level = state.levels[index]
        level.executor.config.entry_price = level.order.price = Decimal(price)
    await state.dispute(frame_offset=200)
    assert len(await state.run()) == 3
    record = next(row for row in caplog.records if getattr(row, 'event', None) == 'mm_spot_withdrawal')
    payload = json.loads(ServiceFormatter('json', {}).format(record))
    assert payload['withdrawal_reasons'] == 'quote_policy,quote_policy,quote_policy'
    assert payload['withdrawal_policy'] == 'fee_floor,spread_floor,price_bounds'


@pytest.mark.asyncio
async def test_independent_sells_keep_valid_peers_without_renewing_first_deadline(monkeypatch):
    state = await ladder(monkeypatch, skew=True)
    signed = dict(state.rows[1], availBal='9999', availEq='9999')
    await read_wallet(state.wallet, state.stamp + 125, state.rows[0], signed)
    now = state.wallet.balance_snapshot.read_started_ns + 950_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    level = state.levels[-1]
    level.executor.config.entry_price = level.order.price = Decimal('201')

    async def update(offset):
        row = dict(signed, eq='10000.1', frozenBal='.1')
        await private_account_update(state.wallet, dict(uTime=str(state.stamp + offset), details=[row]))
        state.sync()
        return await state.run()

    assert [a.executor_id for a in await update(200)] == [level.executor.config.id]
    now += 200_000_000
    assert not await update(250)
    now += 100_000_000
    assert len(await state.run()) == 9


def scoped_transport(state, guard, index):
    order = pending_wallet_order(state, guard, index)
    config = state.levels[index].executor.config
    order._local_quote_scope = (('session', 3), config.controller_id, config.id, config.level_id)
    return order


@pytest.mark.asyncio
@pytest.mark.parametrize('index', [0, 5], ids=['buy', 'sell'])
@pytest.mark.parametrize('case', ['gap', 'dust', 'base_only', 'signed_dust', 'discount', 'missing_fee', 'fee_short',
                                  'unscoped', 'fill', 'lost_task', 'short_quote', 'changed_cash', 'expired'])
async def test_scoped_ack_with_residual_cash_needs_independent_cover(monkeypatch, index, case):
    state = await ladder(monkeypatch, buys=5, skew=True)
    set_base_lot(state)
    guard = committed_buy_guard(state, monkeypatch)
    order = scoped_transport(state, guard, index)
    config = state.levels[index].executor.config
    reserved = guard.projection.reserved()
    now = state.wallet.balance_snapshot.read_started_ns + 20_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    base, quote = state.rows
    if case == 'signed_dust':
        base = dict(base, availBal='999', availEq='999', frozenBal='1.000000000001')
    if case == 'fee_short':
        quote = dict(quote, availBal='49.85', availEq='49.85', frozenBal='9950.15')
    await read_wallet(state.wallet, state.stamp + 110, base, quote)
    now += 20_000_000
    # Unchanged currency clocks. BTC available changes while the signed
    # USDT row and private frame also disagree on the residual.
    free = '.5' if case == 'discount' else '998'
    frozen = {'discount': '999.500000000001', 'gap': '1.9', 'signed_dust': '2'}.get(case, '2.000000000001')
    base = dict(base, availBal=free, availEq=free, frozenBal=frozen)
    quote = dict(quote, availBal='9990', availEq='9990', frozenBal='9.5')
    if case == 'short_quote':
        quote.update(availBal='49', availEq='49', frozenBal='9950')
    elif case == 'changed_cash':
        base['cashBal'] = '1001'
    elif case == 'missing_fee':
        del state.levels[6].order._cash_sell_reserved_base
    elif case == 'lost_task':
        guard.owner.transport_tasks.clear()
    elif case == 'unscoped':
        del order._local_quote_scope
    elif case == 'fill':
        order.executed_amount_base = Decimal('.01')
    details = [base] if case in ('base_only', 'fee_short') else [base, quote]
    await private_account_update(state.wallet, dict(uTime=str(state.stamp + 200), details=details))
    state.sync()
    now += 300_000_000 if case == 'expired' else 299_000_000
    actions = await state.run()
    assert guard.projection.reserved() == reserved
    assert not state.controller.create_actions_proposal()
    assert state.controller.prepare_entry_order(config) is None
    if case in ('gap', 'dust', 'base_only', 'signed_dust'):
        assert not actions
        now += 1_000_000
        assert config.id in {a.executor_id for a in await state.run()}
    elif case in ('short_quote', 'fee_short') and index:
        assert config.id not in {a.executor_id for a in actions}
        if case == 'short_quote':
            assert {a.executor_id for a in actions} == {level.executor.config.id for level in state.levels[:5]}
    else:
        assert config.id in {a.executor_id for a in actions}


@pytest.mark.asyncio
@pytest.mark.parametrize('index', [None, 0, 5], ids=['open', 'buy_ack', 'sell_ack'])
@pytest.mark.parametrize('joint', [False, True])
@pytest.mark.parametrize('read', ['no_overlap', 'residual_overlap', 'exact_overlap'])
@pytest.mark.parametrize('follow_up', [False, True])
async def test_wallet_recheck_ladder_with_overlapping_signed_read(monkeypatch, index, joint, read, follow_up):
    state = await ladder(monkeypatch, buys=5, skew=True)
    guard = committed_buy_guard(state, monkeypatch)
    if index is not None:
        scoped_transport(state, guard, index)
    reserved = guard.projection.reserved()
    now = state.wallet.balance_snapshot.read_started_ns + 10_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    base, quote = state.rows
    if read != 'exact_overlap':
        quote = dict(quote, availBal='9999', availEq='9999')
    await read_wallet(state.wallet, state.stamp + 120, base, quote)
    if joint:
        base = dict(base, availBal='999', availEq='999', frozenBal='1')
    quote = dict(quote, availBal='9990', availEq='9990', frozenBal='10' if read == 'exact_overlap' else '9.5')

    async def change():
        nonlocal now
        now += 90_000_000
        await private_account_update(state.wallet, dict(uTime=str(state.stamp + 200),
                                                        details=[base, quote] if joint else [quote]))

    async def response():
        nonlocal now
        await change()
        now += 60_000_000
        return dict(code='0', data=[dict(uTime=str(state.stamp + 250), details=[base, quote])])

    deadline = now + 390_000_000
    if read == 'no_overlap':
        await change()
    else:
        await okx_account_observations.refresh_account_balances(state.wallet, response())
    state.sync()
    assert bool(state.wallet.balance_faults) == (read != 'exact_overlap')
    assert not any(isinstance(a, StopExecutorAction) for a in await state.run())
    if follow_up:
        now = deadline - 100_000_000
        await read_wallet(state.wallet, state.stamp + 360, base, quote)
        state.sync()
        assert not state.wallet.balance_faults
    now = deadline
    stops = [a for a in await state.run() if isinstance(a, StopExecutorAction)]
    assert len(stops) == (10 if not follow_up and read != 'exact_overlap' else 0)
    assert guard.projection.reserved() == reserved


@pytest.mark.asyncio
@pytest.mark.parametrize('index', [0, 5], ids=['buy', 'sell'])
@pytest.mark.parametrize('case', ['funded', 'only_buy', 'timeout', 'wrong_level', 'lost_task', 'late_fill',
                                  'short', 'stop', 'confirmed', 'new_low', 'owner_lost', 'private_fill'])
async def test_scoped_transport_survives_joint_wallet_recheck_only_while_funded(monkeypatch, index, case, caplog):
    state = await ladder(monkeypatch, buys=1 if case == 'only_buy' else 5, skew=True)
    guard = committed_buy_guard(state, monkeypatch)
    order = scoped_transport(state, guard, index)
    config = state.levels[index].executor.config
    reserved = guard.projection.reserved()
    now = state.wallet.balance_snapshot.read_started_ns + 50_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    signed = dict(state.rows[1], availBal='9999', availEq='9999')
    await read_wallet(state.wallet, state.stamp + 120, state.rows[0], signed)
    now += 50_000_000
    base = dict(state.rows[0], availBal='999', availEq='999', frozenBal='1')
    quote = dict(signed, availBal='9990', availEq='9990', frozenBal='9.5')
    low = dict(base, availBal='.49', availEq='.49', frozenBal='999.51') if index else dict(
        quote, availBal='50', availEq='50', frozenBal='9949.5')

    async def update(tick, short=False):
        rows = [low if short and index else base, low if short and not index else quote]
        await private_account_update(state.wallet, dict(uTime=str(state.stamp + tick), details=rows))
        state.sync()

    await update(200, case == 'short')
    if case == 'wrong_level':
        order._local_quote_scope = (('session', 3), config.controller_id, config.id, 'other')
    elif case == 'lost_task':
        guard.owner.transport_tasks.clear()
    elif case == 'late_fill':
        order.executed_amount_base = Decimal('.01')
    elif case == 'owner_lost':
        guard.owner.lost = True
    elif case == 'private_fill':
        order._okx_poll_after_submission = True
    elif case == 'new_low':
        await update(210, True)
        await update(220)
    actions = await state.run()
    assert guard.projection.reserved() == reserved
    assert not state.controller.create_actions_proposal()
    assert state.controller.prepare_entry_order(config) is None
    if case not in ('funded', 'only_buy', 'timeout', 'stop', 'confirmed'):
        assert config.id in {a.executor_id for a in actions}
        return
    assert not actions
    assert state.controller._quote_retention_deadline_ns == now + 300_000_000
    if case == 'timeout':
        state.connector.wallet_evidence = state.wallet.wallet_evidence
        now += 300_000_000
        assert len(await state.run()) == 10
        record, = [r for r in caplog.records if getattr(r, 'event', None) == 'mm_spot_withdrawal']
        fields = json.loads(ServiceFormatter('json', {}).format(record))
        assert fields['retention_detail'] == 'dispute_timeout'
        assert fields['wallet_wait_ms'] == 300
        assert fields['wallet_last_frame_age_ms'] == 300
        assert fields['wallet_reader_wait_ms'] == fields['wallet_episode_ms'] == 300
        assert fields['wallet_episode_reads'] == fields['wallet_rest_ms'] == fields['wallet_followup_wait_ms'] == 0
    elif case == 'stop':
        assert len(state.controller.stop_quote_actions(reason='session_not_admitted')) == 10
    elif case == 'confirmed':
        now += 100_000_000
        await read_wallet(state.wallet, state.stamp + 350, base, quote)
        state.sync()
        assert not state.wallet.balance_faults
        assert not state.controller._stops_requested
    assert guard.projection.reserved() == reserved


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('case', ['published', 'stale', 'missing_cache', 'wrong_scope', 'wrong_fill', 'no_proof',
                                  'pending', 'partial', 'short_cash', 'expired', 'duplicate', 'conflict', 'uncommitted',
                                  'retry', 'wrong_report', 'pending_peer', 'duplicate_event', 'quantity', 'venue', 'no_event'])
async def test_wallet_wait_isolates_proved_full_fill_without_releasing_exposure(monkeypatch, side, case):
    from test.hummingbot.strategy_v2.controllers.test_inventory_cap_lifecycle import fill

    from hummingbot.core.okx_fill_proof import order_evidence

    state = await ladder(monkeypatch, buys=5)
    c = state.controller
    level = state.levels[0 if side == TradeType.BUY else 5]
    order, entry = level.order, level.executor.config
    owner = level.orchestrator
    owner.active_executors[c.config.id] = [x.executor for x in state.levels]
    c.bind_spot_entries(lambda ids: owner.spot_entries(c.config.id, ids),
                        lambda entries: owner.spot_retention_entries(c.config.id, entries))
    order._local_quote_scope = (('session', 3), c.config.id, entry.id, entry.level_id)
    assert fill(order, '1', order.amount / 2 if case == 'partial' else order.amount)
    order.current_state = OrderState.FILLED
    if case != 'no_event':
        publish_completion(state, order, repeat=case == 'duplicate_event', conflict=case if case in ('quantity', 'venue') else None)
    del state.connector.in_flight_orders[order.client_order_id]
    order._managed_terminal_proved = case != 'uncommitted'
    state.connector._order_tracker.fetch_cached_order.return_value = None if case == 'missing_cache' else order
    state.connector._settled_cache_entry.side_effect = lambda item: okx_account_poll.OKXAccountPolling._settled_cache_entry(
        state.connector, item)
    if case == 'wrong_scope':
        order._local_quote_scope = (('session', 2), c.config.id, entry.id, entry.level_id)
    elif case == 'wrong_fill':
        order.order_fills['1'] = order.order_fills['1']._replace(exchange_order_id='other')
    elif case == 'pending':
        order._terminal_proof_pending = True
    elif case == 'duplicate':
        state.levels[-1].order.exchange_order_id = order.exchange_order_id
    elif case == 'retry':
        level.executor._current_retries = 1
    elif case == 'pending_peer':
        peer = next(x for x in state.levels if x.order.trade_type != side)
        peer.order.current_state = OrderState.PENDING_CREATE
        peer.order.exchange_order_id = None
    if case != 'no_proof':
        evidence = order_evidence(order)
        evidence.observe(dict(ordId=order.exchange_order_id, uTime='1001000'), OrderState.FILLED, order.amount)
        if case == 'conflict':
            evidence.unresolved_ids.add('2')
    if case != 'stale':
        c.executors_info = [x.executor.executor_info for x in state.levels]
    if case == 'wrong_report':
        next(x for x in c.executors_info if x.id == entry.id).custom_info['order_ids'] = ['wrong']
    if case == 'short_cash':
        if side == TradeType.BUY:
            c.config.max_base_inventory = Decimal('1000.45')
        else:
            order._cash_sell_reserved_base = Decimal('1001')
    await state.dispute(frame_offset=200, availBal='998', availEq='998', frozenBal='1.9')
    if case == 'expired':
        now = state.wallet.balance_faults['BTC'].received_ns + 301_000_000
        use_wallet_clock(monkeypatch, lambda: now)
    plan = c.spot_quote_retention()
    if case in ('published', 'stale', 'pending_peer', 'duplicate_event', 'no_event'):
        assert plan is not None, c.processed_data.get('retention_denial')
        assert plan.keep == {x.executor.config.id for x in state.levels
                             if x.order.trade_type != side and x.order.current_state == OrderState.OPEN}
        assert plan.withdrawals[entry.id] == 'fill_pending'
        await c.control_task()
        actions = c.actions_queue.get_nowait()
        assert all(isinstance(action, StopExecutorAction) and action.keep_position for action in actions)
        assert not plan.keep.intersection(action.executor_id for action in actions)
        assert not c._stops_requested.intersection(plan.keep)
        assert not c.create_actions_proposal()
        assert order.client_order_id not in state.connector.in_flight_orders
    else:
        assert not plan or not plan.keep


@pytest.mark.asyncio
@pytest.mark.parametrize('index', [0, 5], ids=['buy', 'sell'])
@pytest.mark.parametrize('case', ['funded', 'low', 'wrong_scope', 'completion', 'sent_lost', 'stop', 'timeout', 'error', 'cancelled'])
async def test_wallet_recheck_during_okx_create_ack_commit(monkeypatch, index, case):
    from unittest.mock import AsyncMock

    from hummingbot.connector.exchange_py_base import ExchangePyBase
    from hummingbot.core.order_submission_guard import spot_create_stage

    state = await ladder(monkeypatch, buys=5, skew=True)
    c, connector = state.controller, state.connector
    guard = committed_buy_guard(state, monkeypatch)
    order = scoped_transport(state, guard, index)
    entry = state.levels[index].executor.config
    reserved = guard.projection.reserved()
    now = state.wallet.balance_snapshot.read_started_ns + 50_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    monkeypatch.setattr('hummingbot.connector.exchange_py_base.service_recorder_for', lambda _: object())
    connector._quote_refresh_warnings = None
    connector._place_order = AsyncMock(return_value=('12345', 1001.))
    guard.owner.transport_tasks.clear()

    def stage():
        return spot_create_stage(connector, order, 'session', 3, entry=entry)

    async def persist(update):
        nonlocal now
        assert update.exchange_order_id == '12345'
        assert not order.exchange_order_id and order.is_pending_create
        if case == 'completion':
            order._okx_poll_after_submission = True
        elif case == 'sent_lost':
            guard.owner.sent_intents.discard(order.client_order_id)
        elif case == 'wrong_scope':
            order._local_quote_scope = (('session', 2), entry.controller_id, entry.id, entry.level_id)
        base = dict(state.rows[0], availBal='999', availEq='999', frozenBal='.95')
        quote = dict(state.rows[1], availBal='9990', availEq='9990', frozenBal='9.5')
        if case == 'low':
            if index:
                base.update(availBal='.4', availEq='.4', frozenBal='999.6')
            else:
                quote.update(availBal='40', availEq='40', frozenBal='9960')
        await private_account_update(state.wallet, dict(uTime=str(state.stamp + 200), details=[base, quote]))
        state.sync()
        actions = await state.run()
        if case in ('completion', 'sent_lost', 'wrong_scope', 'low'):
            assert entry.id in {action.executor_id for action in actions}
            return
        assert not actions
        assert not c.create_actions_proposal()
        assert not order.exchange_order_id and order.is_pending_create
        if case == 'timeout':
            now += 300_000_000
            assert len(await state.run()) == 10
        if case == 'stop':
            assert len(c.stop_quote_actions(reason='session_not_admitted')) == 10
        if case == 'cancelled':
            raise asyncio.CancelledError
        if case == 'error':
            raise IOError('ACK not durable')

    connector._order_tracker._process_order_update = persist
    assert stage() is None
    if case == 'cancelled':
        with pytest.raises(asyncio.CancelledError):
            await ExchangePyBase._place_order_and_process_update(connector, order)
    elif case == 'error':
        with pytest.raises(IOError, match='ACK not durable'):
            await ExchangePyBase._place_order_and_process_update(connector, order)
    else:
        await ExchangePyBase._place_order_and_process_update(connector, order)
    assert stage() is None
    assert guard.projection.reserved() == reserved
    connector._place_order.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['mark', 'fee_unknown', 'short', 'fill', 'available_changed', 'reverted', 'pending_sell'])
async def test_mixed_ladder_expiry_requires_independent_settled_sells(monkeypatch, case):
    state = await ladder(monkeypatch, buys=3, skew=True)
    base, quote = state.rows
    if case == 'short':
        base = dict(base, availBal='.69', availEq='.69', frozenBal='999.31')
    if case == 'fee_unknown':
        del state.levels[3].order._cash_sell_reserved_base
    if case == 'fill':
        state.levels[0].order.executed_amount_base = Decimal('.01')
        state.levels[0].order.current_state = OrderState.PARTIALLY_FILLED
    if case == 'pending_sell':
        state.levels[3].order.current_state = OrderState.PENDING_CREATE
    signed = dict(quote, availBal='9999', availEq='9999')
    await read_wallet(state.wallet, state.stamp + 125, base, signed)
    start = state.wallet.balance_snapshot.read_started_ns
    now = start + 980_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    row = dict(signed, eq='10000.1', frozenBal='.2')
    if case == 'available_changed':
        row['availBal'] = '9998'
    if case == 'reverted':
        # A transient release may leave the minimum available amount unchanged.
        release = dict(row, availBal='9999.2', availEq='9999.2')
        await private_account_update(state.wallet, dict(uTime=str(state.stamp + 160), details=[release]))
        now += 1_000_000
    await private_account_update(state.wallet, dict(uTime=str(state.stamp + 200), details=[row]))
    state.sync()
    guard = committed_buy_guard(state, monkeypatch)
    if case == 'mark':
        assert not await state.run()
        assert state.controller._quote_retention_deadline_ns == start + 1_000_000_000
    now = start + 1_000_000_000
    actions = await state.run()
    assert not state.controller.create_actions_proposal()
    expected = state.levels[:3] if case == 'mark' else state.levels
    assert {a.executor_id for a in actions} == {level.executor.config.id for level in expected}
    if case == 'mark':
        # Pending BUY cancellations never release exposure or extend the original wait.
        for level in state.levels[:3]:
            level.order.current_state = OrderState.PENDING_CANCEL
        now += 279_000_000
        assert not await state.run()
        now += 1_000_000
        assert len(await state.run()) == 7
    assert set(guard.projection.reservations) == {level.order.client_order_id for level in state.levels[:3]}


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['throttled', 'in_flight', 'poll_queued'])
async def test_aging_wallet_prefetch_rearms_after_temporary_blocker(monkeypatch, case, caplog):
    state = await ladder(monkeypatch, buys=3)
    wallet = state.wallet
    wallet.in_flight_orders.update(state.connector.in_flight_orders)
    wallet._time_synchronizer.add_time_offset_ms_sample(100)
    now = wallet.balance_snapshot.read_started_ns + 710_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    poll = wallet._poll_notifier
    if case == 'throttled':
        capacity = False
        monkeypatch.setattr(wallet.throttler, 'execute_task', lambda *args: SimpleNamespace(within_capacity=lambda: capacity))
    elif case == 'in_flight':
        await wallet._balance_read_lock.acquire()
    else:
        poll.set()
    delay = wallet.prefetch_quote_wallet('BTC-USDT')
    assert delay is not None and 0 < delay <= .1
    assert not poll.wallet_refresh
    assert wallet.prefetch_quote_wallet('BTC-USDT') == delay
    record, = [r for r in caplog.records if getattr(r, 'event', None) == 'okx_wallet_prefetch_deferred']
    payload = json.loads(ServiceFormatter('json', {}).format(record))
    assert payload['reason_code'] == case and payload['wallet_read_age_ms'] == 710
    capacity = True
    if case == 'in_flight':
        wallet._balance_read_lock.release()
    poll.clear()
    now += int(delay * 1e9)
    wallet.prefetch_quote_wallet('BTC-USDT')
    assert poll.wallet_refresh and not poll.full_poll


@pytest.mark.asyncio
@pytest.mark.parametrize('buys', [0, 5])
@pytest.mark.parametrize('case', ['freeze', 'policy', 'expired', 'deadline', 'timeout', 'partial', 'disabled'])
async def test_rolling_wallet_wait_does_not_refresh_a_whole_ladder(monkeypatch, buys, case):
    state = await ladder(monkeypatch, buys=buys, skew=True)
    c = state.controller
    c.config.quote_refresh_max_delay_seconds = 0 if case == 'disabled' else 5
    now = state.wallet.balance_snapshot.read_started_ns + 100_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    for level in state.levels:
        level.executor.config.timestamp -= c.config.executor_refresh_time + 1
    last = state.levels[-1]
    if case == 'policy':
        last.executor.config.entry_price = last.order.price = Decimal('201')
    elif case == 'expired':
        last.executor.config.timestamp -= 4
    elif case == 'deadline':
        last.executor.config.timestamp -= 3.875
    elif case == 'partial':
        last.order.current_state = OrderState.PARTIALLY_FILLED
        last.order.executed_amount_base = Decimal('.01')
    await state.dispute(frame_offset=200, availBal='998', availEq='998', frozenBal='1')
    if case == 'timeout':
        now += 300_000_000
    actions = await state.run()
    assert not c.create_actions_proposal()
    selected = {action.executor_id for action in actions}
    if case in ('timeout', 'disabled'):
        assert len(selected) == 10
    elif case == 'partial':
        assert selected == {level.executor.config.id for level in state.levels[buys:]}
    elif case in ('expired', 'policy'):
        assert selected == {last.executor.config.id}
    else:
        assert not selected
        if case == 'deadline':
            assert c._quote_retention_deadline_ns == now + 125_000_000
        else:
            assert c._quote_retention_deadline_ns == now + 300_000_000
            await read_wallet(state.wallet, state.stamp + 300, *state.rows)
            state.sync()
            assert len(c.executors_to_refresh()) == 1 + bool(buys)


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['tight', 'full', 'recovered', 'deadline', 'invalid_price', 'disabled'])
async def test_ordinary_spot_refresh_leaves_wallet_capacity_for_release_and_replacement(monkeypatch, case):
    from hummingbot.connector.exchange.okx.okx_constants import OKX_BALANCE_PATH

    state = await ladder(monkeypatch, buys=5, skew=True)
    c, wallet = state.controller, state.wallet
    state.connector.can_refresh_spot_quotes = lambda: wallet.can_refresh_spot_quotes()
    c.config.quote_refresh_max_delay_seconds = 0 if case == 'disabled' else 5
    for level in state.levels:
        level.executor.config.timestamp -= c.config.executor_refresh_time + (5 if case == 'deadline' else 1)
    if case == 'invalid_price':
        state.levels[0].executor.config.entry_price = state.levels[0].order.price = Decimal('201')
    c.executors_info = [x.executor.executor_info for x in state.levels]
    limit, _ = wallet.throttler.get_related_limits(OKX_BALANCE_PATH)
    for _ in range(int(limit.limit) - (0 if case == 'full' else 1)):
        async with wallet.throttler.execute_task(OKX_BALANCE_PATH):
            pass
    if case == 'recovered':
        monkeypatch.setattr(time, 'time', lambda: 1000. + limit.time_interval + 1)
    selected = {a.executor_id for a in c.executors_to_refresh()}
    if case in ('deadline', 'disabled'):
        assert len(selected) == 10
    elif case == 'invalid_price':
        assert selected == {state.levels[0].executor.config.id}
    elif case == 'recovered':
        assert len(selected) == 2
    else:
        assert not selected
    assert wallet.throttler.execute_task(OKX_BALANCE_PATH).within_capacity() is (case != 'full')
    assert wallet._wallet_read_metrics.fields(0)['wallet_refresh_deferrals_total'] == int(
        case in ('tight', 'full', 'invalid_price'))


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['proposed', 'pending', 'ack', 'deadline', 'invalid_price'])
async def test_rolling_wallet_refresh_waits_for_same_side_replacement_only(monkeypatch, case):
    state = await ladder(monkeypatch, buys=5, skew=True)
    c = state.controller
    c.config.quote_refresh_max_delay_seconds = 5
    for level in state.levels[:-1]:
        level.executor.config.timestamp -= c.config.executor_refresh_time + (5 if case == 'deadline' else 1)
    if case == 'invalid_price':
        state.levels[5].executor.config.entry_price = state.levels[5].order.price = Decimal('201')
    last = state.levels[-1]
    creates = []
    if case == 'proposed':
        state.levels.pop()
        del state.connector.in_flight_orders[last.order.client_order_id]
        creates.append(CreateExecutorAction(controller_id=c.config.id, executor_config=last.executor.config))
    elif case != 'ack':
        last.order.current_state = OrderState.PENDING_CREATE
        last.order.exchange_order_id = None
    c.executors_info = [x.executor.executor_info for x in state.levels]
    monkeypatch.setattr(c, '_create_actions_proposal', lambda exposure: creates)
    actions = c.determine_executor_actions()
    assert actions[:len(creates)] == creates
    selected = {a.executor_id for a in actions if isinstance(a, StopExecutorAction)}
    assert len(selected & {x.executor.config.id for x in state.levels[:5]}) == (5 if case == 'deadline' else 1)
    assert len(selected & {x.executor.config.id for x in state.levels[5:]}) == {
        'proposed': 0, 'pending': 0, 'ack': 1, 'deadline': 4, 'invalid_price': 1
    }[case]


@pytest.mark.asyncio
@pytest.mark.parametrize('skew', [False, True])
async def test_wallet_depth_reports_base_and_quote_independently_without_sending(monkeypatch, skew):
    state = await ladder(monkeypatch, skew=skew)
    await state.dispute(frame_offset=200)
    c = state.controller
    assert not await state.run()
    c._reset_quote_diagnostics()
    assert c._entry_budget(state.connector, exposure=(Decimal(0), Decimal(0))) is None
    assert c.quote_diagnostics['wallet_missing'] == {'BUY': ['base'], 'SELL': ['base']}
    assert c.prepare_entry_order(state.levels[0].executor.config) is None
    assert not c._stops_requested


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'paired', 'reverse', 'sell_fill', 'base_only', 'ws_echo', 'two_echoes', 'new_fill', 'expiry', 'missing_ack',
    'base_short', 'quote_short', 'base_principal', 'quote_principal', 'no_frozen', 'changed_witness', 'wrong_clock',
    'later_debit', 'missing_peer', 'different_pair', 'inflight_echo', 'separate_frames', 'stale_owner',
    'repeat_echo', 'late_conflict', 'stale_quote',
])
async def test_spot_pair_overlap_preserves_only_funded_acknowledged_orders(monkeypatch, case):
    """A fill settled while REST ran. One or both private allocations disagreed with the signed response."""
    from hummingbot.core.entry_fill_guard import EntryFillEvidence, retain_entry_fill

    state = await ladder(monkeypatch, buys=10, skew=True, full_ladder=True)
    guard = committed_buy_guard(state, monkeypatch)
    acknowledge_ladder(state, guard)
    wallet, c = state.wallet, state.controller
    pair = c.config.trading_pair
    side = TradeType.SELL if case == 'sell_fill' else TradeType.BUY
    native, quote, signed_quote = private_first_rows(state)
    if case != 'two_echoes':
        signed_quote = dict(quote, eq='9999', frozenBal='98')
    if case in ('base_only', 'stale_quote'):
        signed_quote = quote
    base = dict(state.rows[0], uTime=str(native), availBal='990', availEq='990', frozenBal='10')
    signed_base = dict(base, availBal='989', availEq='989', frozenBal='11')
    if case == 'base_short':
        signed_base.update(availBal='.5', availEq='.5', frozenBal='999.5')
    if case == 'quote_short':
        quote.update(availBal='99', availEq='99', frozenBal='9900')
        signed_quote.update(availBal='99', availEq='99', frozenBal='9900')
    if case == 'base_principal':
        signed_base.update(cashBal='1001')
    if case == 'quote_principal':
        signed_quote.update(cashBal='10001')
    if case == 'no_frozen':
        del base['frozenBal']
    if case == 'wrong_clock':
        signed_base['uTime'] = str(native - 1)
    evidence = EntryFillEvidence((native - 50) / 1000, time.monotonic_ns(), 1)
    retain_entry_fill(wallet, pair, side, evidence)
    received, scope = evidence.confirmation_key(pair, side)
    wallet.request_fill_confirmation(received, scope=scope)

    async def request(**kwargs):
        if case == 'separate_frames':
            await private_account_update(wallet, dict(uTime=str(native + 64), details=[base]))
        rows = [quote] if case == 'separate_frames' else [base, quote]
        await private_account_update(wallet, dict(uTime=str(native + 65), details=rows))
        assert evidence.wait(wallet, 'okx', pair, side, 1000., 5., {'okx': wallet}) is None
        details = [signed_base, signed_quote]
        return dict(code='0', data=[dict(uTime=str(native + 150), details=details[::-1] if case == 'reverse' else details)])

    wallet._api_get = request
    await wallet._update_balances()
    fault = wallet.balance_faults['BTC']
    if case in ('ws_echo', 'two_echoes', 'later_debit', 'expiry', 'inflight_echo', 'repeat_echo', 'late_conflict'):
        rows = [signed_base, signed_quote] if case == 'two_echoes' else [signed_base]
        if case == 'later_debit':
            rows = [dict(signed_base, availBal='1', frozenBal='999')]
        echo = dict(uTime=str(native + 159), details=rows)
        if case == 'inflight_echo':
            async def concurrent(**kwargs):
                await private_account_update(wallet, echo)
                return dict(code='0', data=[dict(uTime=str(native + 155), details=[signed_base, signed_quote])])

            wallet._api_get = concurrent
            await wallet._update_balances()
        else:
            await private_account_update(wallet, echo)
        if case == 'repeat_echo':
            updated = wallet.balance_faults['BTC']
            await private_account_update(wallet, echo)
            assert updated is wallet.balance_faults['BTC']
        if case == 'late_conflict':
            await private_account_update(wallet, dict(uTime=str(native + 161), details=[dict(signed_base, availBal='97')]))
        if case == 'expiry':
            use_wallet_clock(monkeypatch, lambda: fault.received_ns + 300_000_000)
    if case == 'new_fill':
        retain_entry_fill(wallet, pair, side, EntryFillEvidence(evidence.timestamp + .1, received + 1, 2))
    if case == 'stale_quote':
        later = dict(signed_quote, uTime=str(native + 180))
        await private_account_update(wallet, dict(uTime=str(native + 181), details=[later]))
    if case == 'stale_owner':
        guard.owner.generation += 1
    if case == 'missing_ack':
        del state.levels[-1].order._spot_wallet_ack
    if case == 'changed_witness':
        wallet.balance_faults['BTC'] = fault._replace(retention_read_ns=None)
    if case == 'missing_peer':
        del wallet.balance_faults['USDT']
    if case == 'different_pair':
        wallet.request_fill_confirmation(received, scope=('ETH-USDT', side, evidence.timestamp))
    state.sync()
    state.connector._mm_entry_fills = wallet._mm_entry_fills
    state.connector._pending_fill_checks = wallet._pending_fill_checks
    state.connector._fill_confirmation_pending = wallet._fill_confirmation_pending
    before = guard.projection.status()
    stops = await state.run()
    assert all(isinstance(action, StopExecutorAction) for action in stops)
    assert not c.create_actions_proposal()
    assert not fault.signed_confirmation.is_set()
    assert not okx_account_observations.balance_trusted(wallet, 'BTC')
    assert guard.projection.status() == before
    if case in ('paired', 'reverse', 'sell_fill', 'base_only', 'ws_echo', 'two_echoes', 'repeat_echo'):
        assert not stops, c.processed_data
        assert wallet.balance_faults['BTC'].retention_deadline_ns == fault.received_ns + 300_000_000
        await read_wallet(wallet, native + 220, signed_base, signed_quote)
        assert fault.signed_confirmation.is_set()
        assert not wallet.balance_faults
    elif case in ('base_short', 'quote_short', 'missing_ack'):
        expected = state.levels[10:] if case == 'base_short' else state.levels[:10] if case == 'quote_short' else state.levels[-1:]
        assert {a.executor_id for a in stops} == {level.executor.config.id for level in expected}
    else:
        assert len(stops) == 20


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'residual', 'sub_lot', 'short', 'quote_short', 'discount', 'fee', 'unknown_fee', 'missing_ack', 'missing_frozen',
    'excess', 'expiry', 'fill', 'stale_base',
])
async def test_delayed_usdt_valuation_checks_signed_base_cover_per_side(monkeypatch, caplog, case):
    state = await ladder(monkeypatch, buys=3, skew=True, full_ladder=True, depth=3)
    guard = committed_buy_guard(state, monkeypatch)
    acknowledge_ladder(state, guard)
    set_base_lot(state)
    wallet, c = state.wallet, state.controller
    base = dict(state.rows[0], availBal='998', availEq='998', frozenBal='1.99999999')
    if case == 'sub_lot':
        base.update(frozenBal='2.000000001')
    if case == 'short':
        base.update(availBal='.29', availEq='.29', frozenBal='999.7')
    if case == 'discount':
        base.update(availBal='.3', availEq='.3', frozenBal='999.700000001')
    if case == 'fee':
        base.update(availBal='.3', availEq='.3', frozenBal='999.69')
        state.levels[-1].order._cash_sell_reserved_base = Decimal('.101')
    if case == 'unknown_fee':
        del state.levels[-1].order._cash_sell_reserved_base
    if case == 'missing_frozen':
        del base['frozenBal']
    if case == 'excess':
        base.update(frozenBal='2.00000001')
    if case == 'missing_ack':
        del state.levels[0].order._spot_wallet_ack
    available = 25 if case == 'quote_short' else 9900
    frozen = 9990 - available
    prior = dict(state.rows[1], availBal=str(available), availEq=str(available - 1), eq='9989', frozenBal=str(frozen))
    await read_wallet(wallet, state.stamp + 110, base, prior)
    signed = dict(prior, eq='9989.5', frozenBal=f'{frozen}.5')

    async def request(**kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(guard.owner, 'connectors', {'okx': wallet})
            await private_account_update(wallet, dict(uTime=str(state.stamp + 304),
                                                      details=[dict(prior, eq='9990', frozenBal=str(frozen + 1))]))
        return dict(code='0', data=[dict(uTime=str(state.stamp + 298), details=[base, signed])])

    wallet._api_get = request
    await wallet._update_balances()
    fault = wallet.balance_faults['USDT']
    assert fault.signed_overlap.require_peer_ack and not fault.signed_overlap.fill_checks
    if case == 'expiry':
        use_wallet_clock(monkeypatch, lambda: fault.retention_deadline_ns)
    if case == 'fill':
        wallet.request_fill_confirmation(1)
    if case == 'stale_base':
        await private_account_update(wallet, dict(uTime=str(state.stamp + 312),
                                                  details=[dict(base, uTime=str(state.stamp + 310))]))
    state.sync()
    state.connector._fill_confirmation_pending = wallet._fill_confirmation_pending
    state.connector._pending_fill_checks = wallet._pending_fill_checks
    state.connector._mm_entry_fills = getattr(wallet, '_mm_entry_fills', None)
    before = guard.projection.status()
    stops = await state.run()
    expected = {
        'residual': [], 'sub_lot': [], 'short': state.levels[3:], 'discount': state.levels[3:],
        'fee': state.levels[3:], 'quote_short': state.levels[:3], 'missing_ack': state.levels[:1],
    }.get(case, state.levels)
    assert all(isinstance(a, StopExecutorAction) for a in stops)
    assert {a.executor_id for a in stops} == {level.executor.config.id for level in expected}, c.processed_data
    assert not c.create_actions_proposal()
    assert c.prepare_entry_order(state.levels[0].executor.config) is None
    assert c.prepare_entry_order(state.levels[-1].executor.config) is None
    assert not fault.signed_confirmation.is_set()
    assert guard.projection.status() == before
    detail = {'missing_frozen': 'base_cash_split_unverified', 'excess': 'base_cash_split_unverified',
              'unknown_fee': 'sell_cost_unverified', 'stale_base': 'base_not_signed'}.get(case)
    if detail:
        record = next(r for r in caplog.records if getattr(r, 'event', None) == 'mm_spot_withdrawal')
        assert record.retention_detail == detail
        assert record.withdrawal_decisions.split(',') == ['collateral_unverified'] * 6


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['valuation', 'verified_mark', 'equity_shortfall', 'cash_change', 'fill', 'no_ack', 'old_read', 'unproved_freeze'])
async def test_signed_mark_behind_unchanged_private_cash_echo_is_keep_only(monkeypatch, case):
    state = await ladder(monkeypatch, buys=10, skew=True, full_ladder=True)
    guard = committed_buy_guard(state, monkeypatch)
    acknowledge_ladder(state, guard)
    wallet, c = state.wallet, state.controller
    previous = wallet.balance_snapshot
    quote = state.rows[1]
    signed = dict(quote, eq='10001')
    if case == 'verified_mark':
        prior = dict(quote, availBal='9900', availEq='9899', eq='9989', frozenBal='90')
        await read_wallet(wallet, state.stamp + 110, state.rows[0], prior)
        previous = wallet.balance_snapshot
        signed = dict(prior, eq='9989.5', frozenBal='90.5')
        quote = dict(prior, eq='9990', frozenBal='91')
    if case == 'equity_shortfall':
        signed['eq'] = '9999'
    if case == 'cash_change':
        signed.update(availBal='9999', frozenBal='1')
    if case == 'no_ack':
        del state.levels[0].order._spot_wallet_ack
    if case == 'old_read':
        use_wallet_clock(monkeypatch, lambda: previous.read_started_ns + 1_000_000_000)
    if case == 'unproved_freeze':
        quote = dict(quote)
        del quote['frozenBal']
        await read_wallet(wallet, state.stamp + 110, state.rows[0], quote)

    async def request(**kwargs):
        if case == 'fill':
            wallet.request_fill_confirmation(1)
        with monkeypatch.context() as patch:
            patch.setattr(guard.owner, 'connectors', {'okx': wallet})
            await private_account_update(wallet, dict(uTime=str(state.stamp + 304), details=[quote]))
        if case == 'verified_mark':
            assert not wallet.balance_faults and wallet.frozen_quote_observation is None
        return dict(code='0', data=[dict(uTime=str(state.stamp + 298), details=[state.rows[0], signed])])

    wallet._api_get = request
    await wallet._update_balances()
    state.sync()
    state.connector._mm_entry_fills = getattr(wallet, '_mm_entry_fills', None)
    state.connector._fill_confirmation_pending = wallet._fill_confirmation_pending
    state.connector._pending_fill_checks = wallet._pending_fill_checks
    stops = await state.run()
    assert not c.create_actions_proposal()
    assert not okx_account_observations.balance_trusted(wallet, 'USDT')
    assert len(stops) == {'valuation': 0, 'verified_mark': 0, 'no_ack': 1}.get(case, 20), c.processed_data
    if case in ('valuation', 'verified_mark'):
        assert wallet.balance_faults['USDT'].retention_read_ns == previous.read_started_ns
        await read_wallet(wallet, state.stamp + 350, state.rows[0], signed)
        assert okx_account_observations.balance_trusted(wallet, 'USDT')


@pytest.mark.asyncio
@pytest.mark.parametrize('detail', ['inconsistent_own_depth', 'stale_book', 'not-a-public-detail'])
async def test_market_withdrawal_carries_only_recognized_book_evidence(monkeypatch, caplog, detail):
    state = await ladder(monkeypatch, buys=5)
    c = state.controller
    c.processed_data = dict(ready=False, reason='market_price_unavailable', quote_guard=dict(detail=detail))
    assert len(c.stop_quote_actions(reason='market_price_unavailable')) == 10
    record, = [r for r in caplog.records if getattr(r, 'event', None) == 'mm_spot_withdrawal']
    payload = json.loads(ServiceFormatter('json', {}).format(record))
    assert payload.get('market_detail') == (None if detail == 'not-a-public-detail' else detail)


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('case', [
    'availability', 'echo', 'funding', 'both', 'frozen', 'principal', 'equity', 'expired',
    'stale_read', 'fill', 'shared', 'scope', 'stop', 'risk', 'fees', 'short', 'earlier_freeze',
    'missing_task', 'undated', 'wrong_binding', 'recent_fill', 'late_echo', 'fill_handoff', 'residual_to_balanced',
])
async def test_native_maker_checks_spend_and_inventory_separately(monkeypatch, side, case):
    from hummingbot.core.bot_ownership import BotOwnership
    from hummingbot.core.order_submission_guard import admission_balance, admission_snapshot, session_order_scope

    buy = side is TradeType.BUY
    state = await ladder(monkeypatch, buys=int(buy), depth=1, skew=True)
    c, connector = state.controller, state.connector
    guard = committed_buy_guard(state, monkeypatch)
    owner = guard.owner
    owner.mm_wallet_scope = ('session', 3)
    order = pending_wallet_order(state, guard, 0, local=True)
    config = state.levels[0].executor.config
    state.levels[0].executor._open_order.order = None
    c.executors_info = [state.levels[0].executor.executor_info]
    host, _, _ = await setup_host()
    host.owner = owner
    host.mm_session = SimpleNamespace(id='session', generation=3, status='running',
                                      request=SimpleNamespace(market_mode='spot'),
                                      catalogue=SimpleNamespace(drawdown_policy=lambda: None))
    host._mm_controllers = lambda: [c]
    owner.mm_order_ready_check = host.mm_runtime_order_ready
    connector._last_confirmation_requested_ns = 0
    connector._fill_confirmation_pending = False
    connector._mm_entry_fills = {}
    now = state.wallet.balance_snapshot.read_started_ns + 50_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    receiving, spending = state.rows if buy else reversed(state.rows)
    asset = receiving['ccy']

    async def change(row, offset, **fields):
        amount = str(Decimal(row['cashBal']) - 1)
        changed = dict(row, availBal=amount, availEq=amount)
        changed.update(fields)
        await private_account_update(state.wallet, dict(uTime=str(state.stamp + offset), details=[changed]))
        state.sync()

    def check(dispatch=False):
        with admission_snapshot(order, dispatch=dispatch):
            return host.mm_runtime_order_ready(connector, order)

    with session_order_scope('session', 3, level_id=config.level_id, executor=config.model_dump(mode='json')):
        assert check()
        if case == 'residual_to_balanced':
            # Model two allocation frames 94 ms apart while the REST refresh is pending.
            free = str(Decimal(receiving['cashBal']) - 2)
            signed = dict(receiving, availBal=free, availEq=free)
            await read_wallet(state.wallet, state.stamp + 125, signed, spending)
            now = state.wallet.balance_snapshot.read_started_ns + 40_000_000
            state.sync()
        if case in ('both', 'funding'):
            await change(spending, 150)
        if case in ('earlier_freeze', 'echo'):
            await change(receiving, 160, frozenBal='1' if case == 'earlier_freeze' else '0')
        if case != 'funding':
            fields = {'frozen': dict(frozenBal='1'), 'principal': dict(cashBal='10001'), 'equity': dict(eq='10001')}
            await change(receiving, 200, **fields.get(case, {}))
        if case == 'residual_to_balanced':
            now += 94_000_000
            await change(receiving, 294, availBal=receiving['cashBal'], availEq=receiving['cashBal'])
        elif case == 'expired':
            now += 300_000_000
        elif case == 'stale_read':
            now += 1_000_000_000
        elif case == 'fill':
            connector._fill_confirmation_pending = True
        elif case == 'recent_fill':
            connector._last_confirmation_requested_ns = now
        elif case == 'fill_handoff':
            connector._mm_entry_fills[(order.trading_pair, side)] = object()
        elif case == 'missing_task':
            owner._submission_order_tasks.clear()
        elif case == 'wrong_binding':
            guard.policy['trading_pair'] = 'OTHER-USDT'
        elif case == 'undated':
            connector.balance_observation_times = {}
        elif case == 'late_echo':
            now += 290_000_000
            await change(receiving, 300)
            now += 11_000_000
        elif case == 'shared':
            owner.connectors['okx_perpetual'] = SimpleNamespace()
        elif case == 'scope':
            owner.mm_wallet_scope = ('session', 4)
        elif case == 'stop':
            owner.allow_new_orders = False
        elif case == 'risk':
            c.config.max_base_inventory = Decimal('999')
        elif case == 'fees':
            connector.get_fee.return_value = None
        elif case == 'short':
            connector.get_available_balance.side_effect = lambda _: Decimal(0)
        expected = case in ('availability', 'echo', 'residual_to_balanced')
        if expected:
            assert not BotOwnership._quote_wallet_rechecks(owner, connector, order)
        assert check() is expected, (owner.mm_order_readiness_reason, owner.mm_entry_denial)
        if not expected:
            return
        assert check(dispatch=True)
        # The native observation cannot authorize a new proposal, release a
        # reservation, change the global readiness or settle the dispute.
        assert not host.mm_runtime_ready(controllers=[c])
        assert not c.create_actions_proposal()
        with pytest.raises(ValueError, match='account_balance_unavailable'):
            admission_balance(connector, asset).spendable(spot=True)
        assert not connector.balance_faults[asset].signed_confirmation.is_set()
        await change(spending, 310)
        assert BotOwnership._quote_wallet_rechecks(owner, connector, order)
        assert not check(dispatch=True)


@pytest.mark.asyncio
async def test_sell_receipt_cannot_ignore_quote_collateral_for_a_partial_buy(monkeypatch):
    from hummingbot.core.bot_ownership import BotOwnership
    from hummingbot.core.order_submission_guard import session_order_scope

    state = await ladder(monkeypatch, buys=1, depth=2, skew=True)
    guard = committed_buy_guard(state, monkeypatch)
    guard.owner.mm_wallet_scope = ('session', 3)
    state.connector._last_confirmation_requested_ns = 0
    state.connector._fill_confirmation_pending = False
    state.connector._mm_entry_fills = {}
    state.levels[0].order.current_state = OrderState.PARTIALLY_FILLED
    state.levels[0].order.executed_amount_base = Decimal('.01')
    sell = pending_wallet_order(state, guard, 1, local=True)
    config = state.levels[1].executor.config
    row = dict(state.rows[1], availBal='9990', availEq='9990')
    await private_account_update(state.wallet, dict(uTime=str(state.stamp + 200), details=[row]))
    state.sync()
    with session_order_scope('session', 3, level_id=config.level_id, executor=config.model_dump(mode='json')):
        assert BotOwnership._quote_wallet_rechecks(guard.owner, state.connector, sell)
