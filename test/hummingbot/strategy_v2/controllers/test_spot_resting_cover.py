"""Replay disputed OKX allocations without allowing a new order or releasing a reservation."""
from decimal import Decimal
from test.hummingbot.cli.test_mm_service import setup_host
from test.hummingbot.connector.test_okx_account_observations import private_account_update, read_wallet
from test.hummingbot.strategy_v2.controllers.test_spot_wallet_evidence import acknowledged_book
from test.hummingbot.strategy_v2.controllers.test_spot_wallet_retention import (
    acknowledge_ladder,
    private_first_rows,
    record_pending_buy_fill,
    set_base_lot,
    use_wallet_clock,
    wallet_mark_with_fills,
)
from types import SimpleNamespace

import pytest

from hummingbot.connector.okx_account_observations import balance_trusted, pending_wallet_rechecks
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.strategy_v2.models.executor_actions import StopExecutorAction


@pytest.mark.asyncio
@pytest.mark.parametrize('frame', ['base_tie', 'quote_tie', 'joint_interval', 'reverse_interval'])
@pytest.mark.parametrize('case', [
    'funded', 'quote_short', 'base_short', 'lost_ack', 'no_reservation', 'unknown_fee', 'owner_changed',
    'changed_book', 'partial', 'new_fill', 'principal', 'no_split', 'expired', 'aged', 'no_book', 'stop',
    'account_changed', 'shared', 'missing_clock', 'fresh_read', 'inventory_limit', 'service', 'no_skew', 'engine_mismatch',
])
async def test_only_independently_covered_resting_orders_survive_allocation_dispute(monkeypatch, caplog, frame, case):
    # Demo 00630. The cash allocation moves within a signed interval, or
    # two private frames disagree at the same currency timestamp.
    state, guard = await acknowledged_book(monkeypatch, full_ladder=True)
    wallet, connector, controller = state.wallet, state.connector, state.controller
    start = wallet.balance_snapshot.read_started_ns + 1_000_000
    now = start
    use_wallet_clock(monkeypatch, lambda: now)
    base = dict(state.rows[0], availBal='998', availEq='998', frozenBal='2')
    quote = dict(state.rows[1], availBal='9800', availEq='9799', frozenBal='190')
    if case == 'quote_short':
        quote.update(availBal='99.5', availEq='99.5', frozenBal='9900')  # Insufficient with fees.
    if case == 'base_short':
        base.update(availBal='.99', availEq='.99', frozenBal='999.01')
    with monkeypatch.context() as patch:
        if case != 'no_book':
            patch.setattr(guard.owner, 'connectors', {'okx': wallet})
        await read_wallet(wallet, state.stamp + 110, base, quote)
    state.sync()
    assert bool(wallet.balance_snapshot.spot_book) == (case != 'no_book')
    now += 900_000_000 if case == 'aged' else 463_000_000
    tied = frame.endswith('_tie')
    native = state.stamp + (200 if tied else 60)
    left = dict(base, uTime=str(native), availBal='997', availEq='997', frozenBal='3')
    right = dict(quote, uTime=str(native), availBal='9700', availEq='9699', frozenBal='270')
    rows = {'base_tie': [left], 'quote_tie': [right], 'joint_interval': [left, right],
            'reverse_interval': [right, left]}[frame]
    if tied:
        prior = dict(rows[0], availBal='990', availEq='990', frozenBal='10')
        await private_account_update(wallet, dict(uTime=str(state.stamp + 251), details=[prior]))
        assert not wallet.balance_faults
    if case == 'principal':
        rows[0]['cashBal'] = '10001'
    if case == 'no_split':
        del rows[0]['frozenBal']
    if case == 'missing_clock':
        rows[0]['uTime'] = ''
    await private_account_update(wallet, dict(uTime=str(state.stamp + 411), details=rows))
    state.sync()
    assert set(wallet.balance_faults) == {r['ccy'] for r in rows}
    assert all(not balance_trusted(wallet, row['ccy']) for row in rows)
    if tied:
        assert not pending_wallet_rechecks(connector, 'BTC-USDT')
    deadline = min(now + 300_000_000, start + 1_000_000_000)
    now += 42_000_000
    buy, sell = state.levels[0], state.levels[-1]
    if case == 'lost_ack':
        del sell.order._spot_wallet_ack
    elif case == 'owner_changed':
        guard.owner.generation += 1
    elif case == 'account_changed':
        connector.account_uid = 'other'
    elif case == 'shared':
        controller.market_data_provider.connectors['okx_perpetual'] = object()
    elif case == 'inventory_limit':
        controller.config.max_base_inventory = Decimal('1000')
    elif case == 'engine_mismatch':
        connector.get_balance.side_effect = lambda asset: wallet.get_balance(asset) + int(asset == 'USDT')
    elif case == 'no_skew':
        controller.config.inventory_skew = controller.config.inventory_skew.model_copy(update={'enabled': False})
    elif case == 'changed_book':
        wallet._order_tracker.stop_tracking_order(sell.order.client_order_id)
    elif case == 'partial':
        sell.order.current_state = OrderState.PARTIALLY_FILLED
    elif case == 'new_fill':
        connector._last_confirmation_requested_ns = now
    elif case == 'no_reservation':
        guard.projection.reservations.pop(buy.order.client_order_id)
    elif case == 'unknown_fee':
        del sell.order._cash_sell_reserved_base
    elif case in ('expired', 'aged'):
        now = deadline - 1
        assert await state.run() == []
        now += 1
    before = guard.projection.status(), set(guard.terminal_pending)
    caplog.set_level('INFO')
    expected = {'funded': [], 'stop': [], 'fresh_read': [], 'service': [], 'no_skew': [],
                'quote_short': state.levels[:10], 'base_short': state.levels[10:],
                'lost_ack': [sell], 'no_reservation': state.levels[:10], 'unknown_fee': state.levels[10:]}.get(case, state.levels)
    actions = await state.run()
    assert all(isinstance(a, StopExecutorAction) for a in actions)
    assert {a.executor_id for a in actions} == {x.executor.config.id for x in expected}, controller.processed_data
    assert not controller.create_actions_proposal()
    for level in (buy, sell):
        assert controller.prepare_entry_order(level.executor.config) is None
    assert before == (guard.projection.status(), set(guard.terminal_pending))
    if case in ('funded', 'quote_short', 'base_short'):
        if case == 'funded':
            assert await state.run() == []
        record, = [r for r in caplog.records if getattr(r, 'event', None) == 'mm_spot_resting_allocation']
        assert record.wallet_retained_buy_peers == (0 if case == 'quote_short' else 10)
        assert record.wallet_retained_sell_peers == (0 if case == 'base_short' else 10)
    if tied and case == 'no_book':
        # No signed book means withdrawal, but the controller should still
        # wake on resolution instead of waiting a full controller interval.
        recheck, = [r for r in caplog.records if getattr(r, 'reason_code', None) == 'wallet_private_tie']
        assert recheck.wallet_fault_cause == 'resting_book_missing'
        event, = controller._wallet_confirmations
        assert not event.is_set()
        await read_wallet(wallet, state.stamp + 109, base, quote)
        assert not event.is_set() and wallet.balance_faults
        now += 10_000_000
        await read_wallet(wallet, state.stamp + 570, *(dict(row, uTime=str(state.stamp + 560)) for row in (base, quote)))
        state.sync()
        assert event.is_set() and not wallet.balance_faults
        assert not controller.spot_quote_retention()
    if not expected:
        assert controller._quote_retention_deadline_ns == deadline
        if case == 'stop':
            assert len(controller.stop_quote_actions(reason='session_not_admitted')) == 20
        elif case == 'fresh_read':
            events = pending_wallet_rechecks(connector, 'BTC-USDT', for_retention=True)
            assert len(events) == len(rows) and not any(event.is_set() for event in events)
            now += 20_000_000
            await read_wallet(wallet, state.stamp + 570, *(dict(row, uTime=str(state.stamp + 560)) for row in (base, quote)))
            state.sync()
            assert not wallet.balance_faults and all(event.is_set() for event in events)
            assert not controller.spot_quote_retention()
        elif case == 'service':
            host, _, _ = await setup_host()
            host.mm_session = SimpleNamespace(id='session', generation=3, status='running',
                                              request=SimpleNamespace(market_mode='spot'),
                                              catalogue=SimpleNamespace(drawdown_policy=lambda: None))
            assert not host.mm_runtime_ready(controllers=[controller])
            assert host._retain_quotes_during_admission_wait([controller])
            assert not host.mm_runtime_ready(controllers=[controller], opening=True)
            assert not host.mm_runtime_ready(controllers=[controller])
        else:
            now = deadline
            assert len(await state.run()) == 20


@pytest.mark.asyncio
@pytest.mark.parametrize('asset', ['BTC', 'USDT'])
@pytest.mark.parametrize('case', ['lower_floor', 'late_lower_floor', 'principal_changed', 'invalid',
                                  'echo', 'second_tie', 'second_episode'])
async def test_intermediate_private_rows_cannot_restore_cover_or_restart_the_deadline(monkeypatch, asset, case):
    state, guard = await acknowledged_book(monkeypatch, full_ladder=True)
    wallet = state.wallet
    now = wallet.balance_snapshot.read_started_ns + 1_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    with monkeypatch.context() as patch:
        patch.setattr(guard.owner, 'connectors', {'okx': wallet})
        await read_wallet(wallet, state.stamp + 110, *state.rows)
    row = state.rows[int(asset == 'USDT')]

    async def publish(stamp, frame, free, **change):
        detail = dict(row, uTime=str(state.stamp + stamp), availBal=free, availEq=free, frozenBal='1', **change)
        await private_account_update(wallet, dict(uTime=str(state.stamp + frame), details=[detail]))
        state.sync()

    now += 310_000_000
    await publish(200, 220, '900')
    if case == 'lower_floor':
        await publish(230, 240, '.9')
    elif case == 'principal_changed':
        await publish(230, 240, '899', cashBal='1001')
    elif case == 'invalid':
        await publish(230, 240, 'invalid')
    await publish(270, 280, '980')
    if case == 'late_lower_floor':
        await publish(230, 240, '.9')
        assert wallet.account_balance_observations[asset]['available_cash'] == Decimal('980')
    await publish(270, 310, '970')
    deadline = now + 300_000_000
    now += 25_000_000
    if case == 'echo':
        await publish(270, 310, '970')
    if case == 'second_tie':
        await publish(270, 330, '960')
    if case == 'second_episode':
        event, = pending_wallet_rechecks(state.connector, 'BTC-USDT', for_retention=True)
        await publish(350, 350, '960')
        assert event.is_set() and balance_trusted(wallet, asset)
        await publish(350, 370, '950')
    assert not balance_trusted(wallet, asset)
    withdrawals = await state.run()
    if case in ('invalid', 'principal_changed'):
        assert len(withdrawals) == 20
    else:
        side = TradeType.SELL if asset == 'BTC' else TradeType.BUY
        expected = {x.executor.config.id for x in state.levels if x.order.trade_type == side and case.endswith('lower_floor')}
        assert {x.executor_id for x in withdrawals} == expected
        assert state.controller._quote_retention_deadline_ns == deadline


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'mark', 'allocation', 'missing_ack', 'missing_receipt', 'short', 'short_then_echo', 'unknown_check',
    'newer_fill', 'no_waiter', 'inventory', 'expired', 'pending_cancel', 'other_asset', 'owner_lost',
])
async def test_private_usdt_during_buy_handoff_keeps_only_proven_peers(monkeypatch, case, caplog):
    # A full BUY followed by a disputed private allocation precedes the
    # signed poll. All original debits (including the fill) still count.
    state, guard, _, now, _, _ = await wallet_mark_with_fills(
        monkeypatch, TradeType.BUY, 'private_mark', buys=10, full_ladder=True)
    acknowledge_ladder(state, guard)
    if case != 'missing_receipt':
        record_pending_buy_fill(state, guard)
    c, connector = state.controller, state.connector
    if case == 'missing_ack':
        del state.levels[1].order._spot_wallet_ack
    elif case == 'pending_cancel':
        state.levels[1].order.current_state = OrderState.PENDING_CANCEL
    elif case == 'inventory':
        c.config.max_base_inventory = Decimal('1000.95')
    elif case == 'unknown_check':
        connector._pending_fill_checks.add((now, None))
    elif case == 'newer_fill':
        connector._pending_fill_checks.add((now + 1, ('BTC-USDT', TradeType.BUY, 1002)))
    elif case == 'no_waiter':
        connector._pending_fill_checks.clear()
        connector._fill_confirmation_pending = False
    elif case == 'owner_lost':
        guard.owner.lost = True
    elif case == 'expired':
        use_wallet_clock(monkeypatch, lambda: now + 300_000_000)
    elif case == 'other_asset':
        await state.dispute(frame_offset=270, frozenBal='50')
    elif case in ('allocation', 'short', 'short_then_echo'):
        # 99.5 covers principal but cannot pay all fees.
        free = '9850' if case == 'allocation' else '99.5'
        row = dict(state.rows[1], availBal=free, availEq=free, frozenBal='100')
        await private_account_update(state.wallet, dict(uTime=str(state.stamp + 270), details=[row]))
        if case == 'short_then_echo':
            echo = dict(state.rows[1], eq='10002')
            await private_account_update(state.wallet, dict(uTime=str(state.stamp + 280), details=[echo]))
        state.sync()

    before = guard.projection.status(), set(guard.terminal_pending), set(connector._pending_fill_checks)
    c.executors_info = [x.executor.executor_info for x in state.levels]
    plan = c.spot_quote_retention()
    kept = plan.keep if plan else set()
    buys = {x.executor.config.id for x in state.levels[:10]}
    if case in ('mark', 'allocation', 'missing_ack'):
        start = 2 if case == 'missing_ack' else 1
        assert kept == {x.executor.config.id for x in state.levels[start:]}, c.processed_data
        assert plan.resting_basis == 'fill'
        assert now < plan.deadline_ns <= now + 300_000_000
        connector.wallet_evidence = state.wallet.wallet_evidence
        caplog.set_level('INFO')
        actions = await state.run()
        assert all(isinstance(action, StopExecutorAction) for action in actions)
        assert {action.executor_id for action in actions} == {x.executor.config.id for x in state.levels[:start]}
        record, = [r for r in caplog.records if getattr(r, 'event', None) == 'mm_spot_resting_fill']
        assert (record.wallet_retained_buy_peers, record.wallet_retained_sell_peers) == (10 - start, 10)
        assert not balance_trusted(state.wallet, 'USDT')
        use_wallet_clock(monkeypatch, lambda: plan.deadline_ns)
        assert not c.spot_quote_retention()
    else:
        assert not kept & buys, case
    assert not c.create_actions_proposal()
    assert before == (guard.projection.status(), set(guard.terminal_pending), set(connector._pending_fill_checks))


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['funded', 'base_short', 'quote_short', 'missing_ack', 'expiry'])
async def test_private_mark_during_sell_handoff_charges_the_debit_and_excludes_proceeds(monkeypatch, case):
    state, guard, _, now, _, _ = await wallet_mark_with_fills(
        monkeypatch, TradeType.SELL, 'private_mark', buys=10, full_ladder=True,
        base_free='.95' if case == 'base_short' else '998')
    acknowledge_ladder(state, guard)
    if case == 'missing_ack':
        del state.levels[11].order._spot_wallet_ack
    if case == 'quote_short':
        state.connector.get_available_balance.side_effect = lambda asset: (
            Decimal('105') if asset == 'USDT' else state.wallet.get_available_balance(asset))
    controller = state.controller
    controller.executors_info = [x.executor.executor_info for x in state.levels]
    before = guard.projection.status(), set(state.wallet._pending_fill_checks)
    plan = controller.spot_quote_retention()
    expected = [x for x in state.levels if not x.order.order_fills]
    if case == 'missing_ack':
        expected.remove(state.levels[11])
    if case in ('base_short', 'quote_short'):
        expected = [x for x in expected if x.order.trade_type == (TradeType.BUY if case == 'base_short' else TradeType.SELL)]
    assert plan and plan.keep == {x.executor.config.id for x in expected}, controller.processed_data
    assert not controller.create_actions_proposal()
    assert before == (guard.projection.status(), set(state.wallet._pending_fill_checks))
    if case == 'expiry':
        assert now < plan.deadline_ns <= now + 300_000_000
        use_wallet_clock(monkeypatch, lambda: plan.deadline_ns)
        assert not controller.spot_quote_retention()


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('case', ['funded', 'short', 'no_ack', 'wrong_lot', 'old', 'different_clocks', 'before_fill',
                                  'changed_fence', 'unproved', 'expired', 'inventory_limit'])
async def test_signed_fill_overlap_discounts_sub_lot_dust_only_at_the_execution_clock(monkeypatch, case, side):
    # Demo 00630. A SELL and a USDT mark overlap while the signed BTC split
    # exceeds cash by less than one trading increment.
    clocks = {'old': (1000999, 1001000), 'different_clocks': (1001000, 1001001),
              'before_fill': (1000999, 1000999)}.get(case, (1001000, 1001000))
    scenario = case if case in ('changed_fence', 'unproved', 'expired') else 'rest_lower'
    state, guard, _, now, _, _ = await wallet_mark_with_fills(
        monkeypatch, side, scenario, buys=10, full_ladder=True,
        base_free='1.0000000005' if case == 'short' else '998', fill_clocks=clocks)
    acknowledge_ladder(state, guard)
    if side == TradeType.BUY:
        record_pending_buy_fill(state, guard)
    if case == 'wrong_lot':
        set_base_lot(state, lot='1e-9')
    if case == 'no_ack':
        del state.levels[1].order._spot_wallet_ack
    c = state.controller
    if case == 'inventory_limit':
        c.config.max_base_inventory = Decimal('1001')
    c.executors_info = [x.executor.executor_info for x in state.levels]
    assert state.wallet.balance_snapshot.spot_cash_gaps['BTC'] == Decimal('-1e-9')
    before = guard.projection.status(), set(state.wallet._pending_fill_checks)
    plan = c.spot_quote_retention()
    expected = []
    if case in ('funded', 'short', 'no_ack'):
        expected = [x for x in state.levels if not x.order.order_fills]
        if case == 'short':
            expected = [x for x in expected if x.order.trade_type == TradeType.BUY]
        if case == 'no_ack':
            expected.remove(state.levels[1])
        assert plan and now < plan.deadline_ns <= now + 300_000_000, c.processed_data
    assert (plan.keep if plan else set()) == {x.executor.config.id for x in expected}
    assert not c.create_actions_proposal()
    assert before == (guard.projection.status(), set(state.wallet._pending_fill_checks))


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['signed', 'private', 'intermediate'])
@pytest.mark.parametrize('case', ['covered', 'sell_short', 'buy_cap', 'wrong_lot', 'full_lot', 'pending_fill', 'expired',
                                  'missing_lot', 'quote_excess', 'missing_buy_ack', 'missing_sell_ack'])
async def test_resting_allocation_deducts_base_dust_before_checking_both_sides(monkeypatch, caplog, source, case):
    state, guard = await acknowledged_book(monkeypatch, full_ladder=True)
    wallet, controller = state.wallet, state.controller
    now = wallet.balance_snapshot.read_started_ns + 1_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    base, quote = state.rows
    if case == 'quote_excess':
        quote = dict(quote, frozenBal='1e-9')
    excess = Decimal('1e-8') if case == 'full_lot' else Decimal('1e-9')
    free = Decimal('1.0000000005') if case == 'sell_short' else Decimal('998')
    dust = dict(base, availBal=str(free), availEq=str(free), frozenBal=str(1000 - free + excess))
    with monkeypatch.context() as patch:
        patch.setattr(guard.owner, 'connectors', {'okx': wallet})
        await read_wallet(wallet, state.stamp + 110, dust if source == 'signed' else base, quote)
    now += 250_000_000
    # The latest frame cannot raise an earlier floor. Even a USDT-only tie
    # must check the BTC discrepancy from the signed read.
    if source == 'signed':
        first, second = quote, dict(quote, availBal='9990', availEq='9990', frozenBal='10')
    else:
        first, second = (base, dust) if source == 'private' else (dust, base)
    for offset, row in ((210, first), (220, second)):
        await private_account_update(wallet, dict(uTime=str(state.stamp + offset),
                                                  details=[dict(row, uTime=str(state.stamp + 200))]))
    state.sync()
    assert not pending_wallet_rechecks(state.connector, 'BTC-USDT')
    if case == 'wrong_lot':
        set_base_lot(state, lot='1e-9')
    if case == 'missing_lot':
        state.connector.trading_rules.pop('BTC-USDT')
    if case == 'missing_buy_ack':
        # The unsettled BUY intent now requires a status poll. It invalidates the signed book.
        del state.levels[0].order._spot_wallet_ack
        assert state.connector.spot_wallet_book() is None
    if case == 'missing_sell_ack':
        del state.levels[-1].order._spot_wallet_ack
    if case == 'pending_fill':
        state.connector._fill_confirmation_pending = True
    if case == 'expired':
        now += 300_000_000
    if case == 'buy_cap':
        controller.config.max_base_inventory = Decimal('1001')
    before = guard.projection.status(), set(guard.terminal_pending)
    caplog.set_level('INFO')
    withdrawals = await state.run()
    kept = [r for r in caplog.records if getattr(r, 'event', None) == 'mm_spot_resting_allocation_dust']
    expected = {'covered': [], 'sell_short': state.levels[10:], 'missing_sell_ack': state.levels[-1:]}.get(case, state.levels)
    if len(expected) < len(state.levels):
        event, = kept
        assert event.wallet_retained_buy_peers == 10
        assert event.wallet_retained_sell_peers == 10 - len(expected)
    else:
        assert not kept
    if case == 'buy_cap':
        # Outstanding BUYs already consume the full cap. No room for the discrepancy.
        assert controller.processed_data.get('retention_detail') == 'inventory_cap'
    assert all(isinstance(action, StopExecutorAction) for action in withdrawals)
    assert {a.executor_id for a in withdrawals} == {x.executor.config.id for x in expected}, controller.processed_data
    assert not controller.create_actions_proposal()
    assert not controller.prepare_entry_order(state.levels[0].executor.config)
    assert before == (guard.projection.status(), set(guard.terminal_pending))


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'echo', 'duplicate', 'older', 'expired', 'lost_ack', 'short', 'fill', 'debit', 'changed_hold', 'changed_owner',
    'entry_pending', 'recent_fill',
])
async def test_signed_quote_echo_during_private_tie_keeps_only_acknowledged_debits(monkeypatch, case):
    state, guard = await acknowledged_book(monkeypatch, full_ladder=True)
    wallet = state.wallet
    native, private, signed = private_first_rows(state)
    if case == 'short':
        private.update(availBal='10', availEq='10')
    await private_account_update(wallet, dict(uTime=str(native + 50), details=[private]))
    await read_wallet(wallet, native + 100, state.rows[0], signed)
    fault = wallet.balance_faults['USDT']
    assert fault.signed_overlap and not fault.signed_overlap.require_peer_ack
    now = fault.received_ns + 10_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    row = dict(signed)
    if case == 'debit':
        row['cashBal'] = '9999'
    elif case == 'changed_hold':
        row['frozenBal'] = '107'
    echo = dict(uTime=str(native + (90 if case == 'older' else 120)), details=[row])
    await private_account_update(wallet, echo)
    if case == 'duplicate':
        await private_account_update(wallet, echo)
    if case == 'expired':
        now = fault.retention_deadline_ns
    if case == 'lost_ack':
        del state.levels[-1].order._spot_wallet_ack
    if case == 'changed_owner':
        guard.owner.generation += 1
    if case == 'fill':
        wallet.request_fill_confirmation(now)
    state.sync()
    state.connector._fill_confirmation_pending = wallet._fill_confirmation_pending
    if case == 'entry_pending':
        state.connector._mm_entry_fills = {('BTC-USDT', TradeType.BUY): object()}
    if case == 'recent_fill':
        state.connector._last_confirmation_requested_ns = now
    before = guard.projection.status()
    actions = await state.run()
    assert all(isinstance(action, StopExecutorAction) for action in actions)
    assert not state.controller.create_actions_proposal() and not balance_trusted(wallet, 'USDT')
    assert not fault.signed_confirmation.is_set() and guard.projection.status() == before
    expected = {'echo': [], 'duplicate': [], 'lost_ack': state.levels[-1:], 'short': state.levels[:10]}.get(case, state.levels)
    assert {a.executor_id for a in actions} == {x.executor.config.id for x in expected}, state.controller.processed_data
    if case in ('echo', 'duplicate'):
        assert state.controller._quote_retention_deadline_ns == fault.retention_deadline_ns
        now += 10_000_000
        await read_wallet(wallet, native + 150, state.rows[0], signed)
        assert fault.signed_confirmation.is_set() and balance_trusted(wallet, 'USDT')


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('case', [
    'echo', 'valuation', 'repeat', 'low_then_high', 'lost_ack', 'expired', 'late_fill', 'changed_fence',
    'cash', 'available', 'bad_split', 'older', 'future', 'unproved', 'owner', 'missing_frozen',
])
async def test_private_tie_during_signed_fill_overlap_only_constrains_resting_peers(monkeypatch, side, case):
    # Demo 00646. A private USDT row follows a disputed signed poll 17 ms
    # later, while the original execution still awaits confirmation.
    state, guard, _, now, _, signed = await wallet_mark_with_fills(
        monkeypatch, side, case, buys=10, full_ladder=True)
    wallet, controller = state.wallet, state.controller
    acknowledge_ladder(state, guard)
    if side == TradeType.BUY:
        record_pending_buy_fill(state, guard)
    original = wallet.balance_faults['USDT']
    assert original.signed_overlap.fill_checks
    before = guard.projection.status(), set(guard.terminal_pending), set(wallet._pending_fill_checks)
    now += 12_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    row = dict(signed)
    if case in ('valuation', 'repeat'):
        row.update(eq='9998', frozenBal='97')
    elif case == 'low_then_high':
        row.update(availEq='100')
    elif case == 'cash':
        row.update(cashBal='9999')
    elif case == 'available':
        row.update(availBal='9899')
    elif case == 'bad_split':
        row.update(frozenBal='101')
    elif case == 'missing_frozen':
        del row['frozenBal']
    elif case == 'lost_ack':
        del state.levels[1].order._spot_wallet_ack
    elif case == 'owner':
        guard.owner.generation += 1
    stamp = original.account_ms + {'older': -1, 'future': 60000}.get(case, 17)
    frame = dict(uTime=str(stamp), details=[row])
    await private_account_update(wallet, frame)
    if case == 'repeat':
        await private_account_update(wallet, frame)
    elif case == 'low_then_high':
        await private_account_update(wallet, dict(uTime=str(stamp + 1), details=[signed]))
    elif case == 'expired':
        now = original.retention_deadline_ns
    elif case == 'late_fill':
        wallet.request_fill_confirmation(now, scope=('BTC-USDT', side, 1002))
    state.sync()
    controller.executors_info = [x.executor.executor_info for x in state.levels]
    plan = controller.spot_quote_retention()
    expected = set()
    if case in ('echo', 'valuation', 'repeat', 'lost_ack', 'low_then_high'):
        expected = {x.executor.config.id for x in state.levels if not x.order.order_fills
                    and not (case == 'low_then_high' and x.order.trade_type == TradeType.BUY)}
        if case == 'lost_ack':
            expected.remove(state.levels[1].executor.config.id)
        assert plan and now < plan.deadline_ns <= original.retention_deadline_ns, controller.processed_data
        assert wallet.balance_faults['USDT'].account_ms >= stamp
    assert (plan.keep if plan else set()) == expected, controller.processed_data
    assert not balance_trusted(wallet, 'USDT') and not original.signed_confirmation.is_set()
    assert not controller.create_actions_proposal()
    assert before[:2] == (guard.projection.status(), set(guard.terminal_pending))
    assert before[2] <= wallet._pending_fill_checks


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['two_fills', 'stale_read', 'intervening_debit', 'fresh_read'])
async def test_sell_fill_tie_fences_inflight_read_and_never_renews_keep(monkeypatch, case, caplog):
    state, guard, _, now, base, signed = await wallet_mark_with_fills(
        monkeypatch, TradeType.SELL, 'two_fills', buys=10, full_ladder=True)
    acknowledge_ladder(state, guard)
    wallet, controller, connector = state.wallet, state.controller, state.connector
    connector.wallet_evidence = wallet.wallet_evidence
    caplog.set_level('INFO')
    first = wallet.balance_faults['USDT']
    assert len(first.signed_overlap.fill_checks) == 2
    initial = guard.projection.status()
    use_wallet_clock(monkeypatch, lambda: now)
    now += 5_000_000
    stamp = first.account_ms

    async def poll_in_progress(**kwargs):
        nonlocal now
        now += 7_000_000
        mark = dict(signed, eq='9998', frozenBal='97')
        if case == 'intervening_debit':
            await private_account_update(wallet, dict(uTime=str(stamp + 12), details=[dict(mark, cashBal='9999')]))
        await private_account_update(wallet, dict(uTime=str(stamp + 17), details=[mark]))
        state.sync()
        connector._fill_confirmation_pending = wallet._fill_confirmation_pending
        connector._reading_fill_checks = wallet._reading_fill_checks
        assert not pending_wallet_rechecks(wallet, 'BTC-USDT')
        assert pending_wallet_rechecks(wallet, 'BTC-USDT', for_retention=True) == (first.signed_confirmation,)
        stops = await state.run()
        expected = state.levels if case == 'intervening_debit' else [x for x in state.levels if x.order.order_fills]
        assert {a.executor_id for a in stops} == {x.executor.config.id for x in expected}, controller.processed_data
        assert not controller.create_actions_proposal()
        if case != 'intervening_debit':
            record, = [r for r in caplog.records if getattr(r, 'reason_code', None) == 'wallet_private_tie']
            assert record.wallet_overlap_retention and record.wallet_overlap_fill_checks == 2
            kept, = [r for r in caplog.records if getattr(r, 'event', None) == 'mm_spot_resting_fill']
            assert (kept.wallet_retained_buy_peers, kept.wallet_retained_sell_peers) == (10, 8)
            assert wallet.balance_faults['USDT'].retention_deadline_ns == first.retention_deadline_ns
        return dict(code='0', data=[dict(uTime=str(stamp + (10 if case == 'stale_read' else 30)), details=[base, signed])])

    wallet._api_get = poll_in_progress
    await wallet._update_balances()
    assert not balance_trusted(wallet, 'USDT') and not first.signed_confirmation.is_set()
    assert guard.projection.status() == initial
    if case == 'fresh_read':
        now += 20_000_000
        await read_wallet(wallet, stamp + 100, base, signed)
        assert balance_trusted(wallet, 'USDT') and first.signed_confirmation.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.SELL, TradeType.BUY])
@pytest.mark.parametrize('case', [
    'funded', 'short', 'lost_ack', 'extra_check', 'no_check', 'missing_receipt', 'expired', 'changed_cash', 'shared',
    'predates_fill',
])
async def test_delayed_usdt_valuation_during_proven_fill_never_spends_incoming_credit(monkeypatch, side, case):
    # Demo 00646. WS trails the REST envelope by 85 ms at the same currency clock.
    # 105 covers the BUYs only if we count the pending SELL proceeds.
    short = '105' if side == TradeType.SELL else '99.5'
    state, guard, _, now, _, signed = await wallet_mark_with_fills(
        monkeypatch, side, 'predates_fill' if case == 'predates_fill' else 'delayed_mark',
        buys=10, full_ladder=True, quote_free=short if case == 'short' else '9900')
    acknowledge_ladder(state, guard)
    wallet, connector, controller = state.wallet, state.connector, state.controller
    fault = wallet.balance_faults['USDT']
    assert fault.usdt_mark_only and fault.account_ms - fault.private_conflict.event_ms == 85
    if side == TradeType.BUY and case != 'missing_receipt':
        record_pending_buy_fill(state, guard)
    if case == 'lost_ack':
        del state.levels[1].order._spot_wallet_ack
    elif case == 'extra_check':
        connector._pending_fill_checks.add((now, None))
    elif case == 'no_check':
        connector._pending_fill_checks.clear()
        connector._fill_confirmation_pending = False
    elif case == 'missing_receipt' and side == TradeType.SELL:
        state.levels[10].order._restored_fill_receipts_pending = True
    elif case == 'expired':
        use_wallet_clock(monkeypatch, lambda: fault.retention_deadline_ns)
    elif case == 'changed_cash':
        await private_account_update(wallet, dict(uTime=str(fault.account_ms - 1), details=[dict(signed, cashBal='9999')]))
        state.sync()
    elif case == 'shared':
        guard.owner.connectors['okx_perpetual'] = object()
    before = guard.projection.status(), set(guard.terminal_pending), set(connector._pending_fill_checks)
    controller.executors_info = [x.executor.executor_info for x in state.levels]
    plan = controller.spot_quote_retention()
    kept = plan.keep if plan else set()
    buys = {x.executor.config.id for x in state.levels[:10]}
    if case in ('funded', 'lost_ack'):
        expected = {x.executor.config.id for x in state.levels if not x.order.order_fills}
        if case == 'lost_ack':
            expected.remove(state.levels[1].executor.config.id)
        assert kept == expected, controller.processed_data
        assert now < plan.deadline_ns <= fault.retention_deadline_ns
        assert plan.resting_basis == 'fill'
        assert controller.prepare_entry_order(state.levels[2].executor.config) is None
    else:
        assert not kept & buys
    assert not controller.create_actions_proposal() and not balance_trusted(wallet, 'USDT')
    assert before == (guard.projection.status(), set(guard.terminal_pending), set(connector._pending_fill_checks))


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('delivery', ['arb', 'bra', 'rab', 'rba', 'abr', 'bar'])
@pytest.mark.parametrize('case', [
    'funded', 'debit', 'short', 'allocation', 'excess', 'no_ack', 'new_fill', 'expired', 'earlier_currency', 'shared', 'limit',
])
async def test_fill_cash_cover_is_independent_of_rest_ws_delivery(monkeypatch, side, delivery, case):
    state, guard, _, now, base, signed = await wallet_mark_with_fills(
        monkeypatch, side, case, buys=10, full_ladder=True, delivery=delivery)
    acknowledge_ladder(state, guard)
    if side == TradeType.BUY:
        record_pending_buy_fill(state, guard)
    controller, wallet, connector = state.controller, state.wallet, state.connector
    connector.wallet_evidence = wallet.wallet_evidence
    fault = wallet.balance_faults['USDT']
    if case == 'no_ack':
        del state.levels[1].order._spot_wallet_ack
    if case == 'new_fill':
        connector._pending_fill_checks.add((now, ('BTC-USDT', side, 1002)))
    if case == 'shared':
        guard.owner.connectors['okx_perpetual'] = object()
    before = guard.projection.status(), set(guard.terminal_pending), set(connector._pending_fill_checks)
    controller.executors_info = [x.executor.executor_info for x in state.levels]
    plan = controller.spot_quote_retention()
    kept = plan.keep if plan else set()
    if case in ('funded', 'no_ack'):
        assert fault.retention_started_ns == wallet.wallet_evidence.metrics.started_ns
        expected = {x.executor.config.id for x in state.levels if not x.order.order_fills}
        if case == 'no_ack':
            expected.remove(state.levels[1].executor.config.id)
        assert kept == expected, controller.processed_data.get('wallet_fault_cause')
        assert plan.resting_basis == 'fill'
        assert now < plan.deadline_ns <= fault.retention_deadline_ns
        assert fault.account_ms >= wallet.balance_snapshot.venue_ms
        stops = await state.run()
        assert {s.executor_id for s in stops} == {x.executor.config.id for x in state.levels} - kept
        controller.apply_spot_retention(plan)
        counters = wallet.wallet_evidence.metrics.fields(now)
        buys = sum(x.executor.config.id in kept for x in state.levels[:10])
        assert counters['wallet_fill_keeps_total'] == 1
        assert counters['wallet_fill_buy_peers_total'] == buys
        assert counters['wallet_fill_sell_peers_total'] == len(kept) - buys
    else:
        assert not kept.intersection(x.executor.config.id for x in state.levels[:10])
    assert not balance_trusted(wallet, 'USDT') and not fault.signed_confirmation.is_set()
    assert not controller.create_actions_proposal()
    assert before == (guard.projection.status(), set(guard.terminal_pending), set(connector._pending_fill_checks))
    if case == 'funded':
        use_wallet_clock(monkeypatch, lambda: now)
        now += 10_000_000
        native = int(signed['uTime'])
        for offset, equity, frozen in ((75, '10000', '99'), (174, '9998', '97')):
            await private_account_update(wallet, dict(
                uTime=str(native + offset), details=[dict(signed, eq=equity, frozenBal=frozen)]))
        assert wallet.balance_faults['USDT'].retention_deadline_ns == fault.retention_deadline_ns
        assert not fault.signed_confirmation.is_set()
        now += 10_000_000
        await read_wallet(wallet, native + 200, base, signed)
        assert balance_trusted(wallet, 'USDT') and fault.signed_confirmation.is_set()
