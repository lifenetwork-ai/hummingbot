"""A terminal executor and a committed hold do not date the account snapshot."""
from decimal import Decimal
from test.hummingbot.cli.test_mm_service import setup_host
from test.hummingbot.strategy_v2.controllers.test_filled_entry_handoff import account_observed
from test.hummingbot.strategy_v2.controllers.test_inventory_cap_lifecycle import fill, seed_lifecycle, setup_lifecycle

import pytest

from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.event.events import OrderCancelledEvent
from hummingbot.core.order_submission_guard import admission_snapshot, session_order_scope


@pytest.mark.asyncio
@pytest.mark.parametrize('name', ['okx', 'okx_perpetual'])
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('revoke', [True, False], ids=['readmit', 'other-level'])
async def test_committed_fill_precedes_reuse_even_by_queued_orders(monkeypatch, name, side, revoke):
    host, _, _ = await setup_host()
    session = host.mm_session
    mode = session.request.market_mode = 'spot' if name == 'okx' else 'perpetual'
    session.status = 'running'
    host.owner.volatility_checkpoints = None
    cid, = session.catalogue.controller_ids(session.profile_id, mode)
    initial = (1000, 0) if side == TradeType.BUY else (700, 0) if name == 'okx' else (0, 1000)
    state = await setup_lifecycle(monkeypatch, name, side, initial, id=cid, runtime_config_managed=True,
                                  mm_session_id=session.id, mm_generation=session.generation,
                                  max_base_inventory='1700', max_long_base='1700', max_short_base='1700',
                                  total_amount_quote='240', buy_spreads=[.01, .02], sell_spreads=[.01, .02])
    controller, connector, old = state.controller, state.connector, state.executor
    host.hb.trading_core.strategy.controllers = {cid: controller}
    controller.market_data_provider.time.return_value = 1002
    controller.market_data_provider.connectors = {name: connector}
    connector.name = name
    old.config.controller_id = cid
    account_observed(state, side, at=1000, initial=initial)
    assert fill(state.order, '20', '200')
    state.order.current_state = OrderState.CANCELED
    old.process_order_canceled_event(None, connector, OrderCancelledEvent(1002, state.order.client_order_id))
    controller.executors_info = [old.executor_info]
    if revoke:
        host.mm_readiness_reason = 'market_data_unavailable'
        await host._withdraw_unverified_quotes([controller], halted=False)
    await old.control_task()
    if revoke:
        assert old.is_closed
        state.orchestrator._update_positions_from_done_executors()
        controller.executors_info = []
        assert await host.admit_mm_session()
    else:
        controller.executors_info = [old.executor_info]

    config = old.config.model_copy(update={'id': 'new', 'level_id': side.name.lower() + '_1',
                                           'entry_price': Decimal('.098' if side == TradeType.BUY else '.102')})
    replacement = seed_lifecycle(monkeypatch, controller, config)
    order = replacement.order
    order.client_order_id = replacement.executor._open_order.order_id = 'replacement'
    order.current_state, order.exchange_order_id = OrderState.PENDING_CREATE, None
    connector.in_flight_orders = {'replacement': order}
    controller.executors_info = [*controller.executors_info, replacement.executor.executor_info]

    def allowed():
        with session_order_scope(session.id, session.generation, level_id=config.level_id,
                                 executor=config.model_dump(mode='json')), admission_snapshot(order, dispatch=True):
            return host.mm_runtime_order_ready(connector, order)

    assert not allowed()
    account_observed(state, side, initial=initial)
    if not revoke:
        await old.control_task()
        assert old.is_closed
        assert not connector._mm_entry_fills
        controller.executors_info = [replacement.executor.executor_info]
    assert not allowed()  # The fresh account cannot fund 600.
    config.amount = replacement.executor.config.amount = order.amount = Decimal('400')
    controller.executors_info = [replacement.executor.executor_info]
    assert allowed()


@pytest.mark.asyncio
async def test_partial_sell_blocks_other_levels_before_cancel_and_survives_switch(monkeypatch):
    from types import SimpleNamespace

    state = await setup_lifecycle(monkeypatch, 'okx', TradeType.SELL, runtime_config_managed=True,
                                  mm_session_id='first', mm_generation=1, sell_spreads=[.01, .02])
    controller, connector = state.controller, state.connector
    controller.market_data_provider.time.return_value = 1002
    account_observed(state, TradeType.SELL, at=1000)
    assert fill(state.order, '21', '200')
    state.order.current_state = OrderState.PARTIALLY_FILLED
    state.executor.get_in_flight_order = lambda *_: state.order
    event = SimpleNamespace(order_id=state.order.client_order_id, exchange_trade_id='21')
    for _ in range(2):
        state.executor.process_order_filled_event(None, connector, event)
    controller.executors_info = [state.executor.executor_info]
    assert {a.executor_config.side for a in controller.create_actions_proposal()} == {TradeType.BUY}
    assert 'entry_fill_pending' in controller.quote_diagnostics['reasons']['SELL']

    next_state = await setup_lifecycle(monkeypatch, 'okx', TradeType.SELL, runtime_config_managed=True,
                                       mm_session_id='next', mm_generation=2)
    new = next_state.controller
    next_state.executor.config.controller_id = new.config.id
    new.market_data_provider.time.return_value = 1002
    new.market_data_provider.get_connector_with_fallback.return_value = connector
    assert not new.prepare_entry_order(next_state.executor.config)
    account_observed(state, TradeType.SELL, at=1001)
    assert not new.prepare_entry_order(next_state.executor.config)
    account_observed(state, TradeType.SELL)
    assert new.prepare_entry_order(next_state.executor.config) is not None


@pytest.mark.asyncio
async def test_unscoped_native_gate_cannot_reuse_a_stale_sell_balance(monkeypatch):
    host, _, _ = await setup_host()
    session = host.mm_session
    session.request.market_mode = 'spot'
    cid, = session.catalogue.controller_ids(session.profile_id, 'spot')
    state = await setup_lifecycle(monkeypatch, 'okx', TradeType.SELL, id=cid, runtime_config_managed=True,
                                  mm_session_id=session.id, mm_generation=session.generation)
    host.hb.trading_core.strategy.controllers = {cid: state.controller}
    state.connector.name = 'okx'
    state.executor.config.controller_id = cid
    state.controller.market_data_provider.time.return_value = 1002
    account_observed(state, TradeType.SELL, at=1000)
    assert fill(state.order, '25', '200')
    state.order.current_state = OrderState.CANCELED
    state.executor.process_order_canceled_event(None, state.connector, OrderCancelledEvent(1002, 'entry'))
    state.controller.revoke_session()
    await state.executor.control_task()
    state.controller.admit_session(session.id, session.generation)
    queued = seed_lifecycle(monkeypatch, state.controller, state.executor.config.model_copy(update={'id': 'queued'}))
    queued.order.client_order_id = 'other'
    queued.order.current_state, queued.order.exchange_order_id = OrderState.PENDING_CREATE, None
    assert not host.mm_runtime_order_ready(state.connector, queued.order)
    assert host.owner.mm_entry_denial == 'entry_fill_pending'
    account_observed(state, TradeType.SELL)
    assert host.mm_runtime_order_ready(state.connector, queued.order)


@pytest.mark.asyncio
async def test_same_millisecond_fills_need_a_read_started_after_both_receipts(monkeypatch):
    from hummingbot.connector.okx_account_observations import BalanceSnapshot
    from hummingbot.core.entry_fill_guard import EntryFillEvidence, retain_entry_fill

    side = TradeType.SELL
    state = await setup_lifecycle(monkeypatch, 'okx', side, mm_session_id='first', mm_generation=1)
    controller, spot = state.controller, state.connector
    controller.market_data_provider.time.return_value = 1002
    account_observed(state, side, at=1001)
    for received, identity in [(20, 2), (10, 1), (20, 2)]:
        retain_entry_fill(spot, 'LIFE-USDT', side, EntryFillEvidence(1001, received, identity))
    confirmed = {'LIFE': 1001000, 'USDT': 1001000}
    for started in (15, 20, 21):
        spot.balance_snapshot = BalanceSnapshot(1001000, 1002, confirmed.keys(), started, confirmed)
        assert controller.entry_fill_pending(spot, side) is (started <= 20)
    assert not spot._mm_entry_fills


@pytest.mark.asyncio
async def test_newer_verified_sell_to_zero_supersedes_older_buy_after_restart(monkeypatch):
    from hummingbot.connector.okx_account_observations import BalanceSnapshot
    from hummingbot.core.entry_fill_guard import EntryFillEvidence, retain_entry_fill

    state = await setup_lifecycle(monkeypatch, 'okx', TradeType.BUY, mm_session_id='next', mm_generation=2)
    controller, spot = state.controller, state.connector
    controller.market_data_provider.time.return_value = 1003
    account_observed(state, TradeType.SELL, at=1002)
    del spot.account_balance_observations['LIFE']
    del spot.balance_observation_times['LIFE']
    retain_entry_fill(spot, 'LIFE-USDT', TradeType.BUY, EntryFillEvidence(1000, 20, None))
    spot.balance_snapshot = BalanceSnapshot(1002000, 1002, {'USDT'}, 21, {'USDT': 1002000})
    assert controller.entry_fill_pending(spot, TradeType.BUY)  # Omission alone cannot prove a BUY.
    retain_entry_fill(spot, 'LIFE-USDT', TradeType.SELL, EntryFillEvidence(1001, 20, None))
    assert not controller.entry_fill_pending(spot, TradeType.BUY)
    assert not controller.entry_fill_pending(spot, TradeType.SELL)


@pytest.mark.asyncio
@pytest.mark.parametrize('name', ['okx', 'okx_perpetual'])
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
async def test_waiter_follows_latest_evidence_without_reusing_a_previous_release(monkeypatch, name, side):
    from hummingbot.core.entry_fill_guard import EntryFillEvidence, entry_fill_recheck, retain_entry_fill

    state = await setup_lifecycle(monkeypatch, name, side, mm_session_id='first', mm_generation=1,
                                  runtime_config_managed=True)
    controller, connector = state.controller, state.connector
    controller.market_data_provider.time.return_value = 1004
    pair = controller.config.trading_pair
    opposite = TradeType.SELL if side == TradeType.BUY else TradeType.BUY
    retain_entry_fill(connector, pair, side, EntryFillEvidence(1001, 1, 11))
    waiter = entry_fill_recheck(connector, name, pair, side)
    assert waiter and not waiter.is_set()
    assert (entry_fill_recheck(connector, name, pair, opposite) is waiter) == (name == 'okx_perpetual')
    assert entry_fill_recheck(connector, name, 'OTHER-USDT', side) is None
    retain_entry_fill(connector, pair, side, EntryFillEvidence(1003, 2, 12))
    account_observed(state, side, at=1002, initial=(1000, 1000))
    controller.notify_entry_account_progress(connector)
    assert not waiter.is_set()
    account_observed(state, side, at=1004, initial=(1000, 1000))
    controller.notify_entry_account_progress(connector)
    assert waiter.is_set()
    assert entry_fill_recheck(connector, name, pair, side) is None
    retain_entry_fill(connector, pair, side, EntryFillEvidence(1005, 3, 13))
    assert not entry_fill_recheck(connector, name, pair, side).is_set()


@pytest.mark.asyncio
async def test_perpetual_partial_progress_rechecks_both_legs_before_waking_controller(monkeypatch):
    from hummingbot.core.entry_fill_guard import EntryFillEvidence, entry_fill_recheck, retain_entry_fill

    name = 'okx_perpetual'
    state = await setup_lifecycle(monkeypatch, name, TradeType.BUY, mm_session_id='first', mm_generation=1,
                                  runtime_config_managed=True)
    controller, connector = state.controller, state.connector
    controller.market_data_provider.time.return_value = 1004
    pair = controller.config.trading_pair
    retain_entry_fill(connector, pair, TradeType.BUY, EntryFillEvidence(1001, 1, 11))
    retain_entry_fill(connector, pair, TradeType.SELL, EntryFillEvidence(1003, 2, 12))
    first = entry_fill_recheck(connector, name, pair, TradeType.BUY)
    account_observed(state, TradeType.BUY, at=1002, initial=(1000, 1000))
    controller.notify_entry_account_progress(connector)
    assert first.is_set() and not controller._executor_progress.is_set()
    assert controller.entry_fill_pending(connector, TradeType.BUY)
    remaining = entry_fill_recheck(connector, name, pair, TradeType.BUY)
    assert remaining is not first and not remaining.is_set()
    account_observed(state, TradeType.SELL, at=1004, initial=(1000, 1000))
    controller.notify_entry_account_progress(connector)
    assert remaining.is_set() and controller._executor_progress.is_set()
    assert not controller.entry_fill_pending(connector, TradeType.BUY)


@pytest.mark.asyncio
@pytest.mark.parametrize('name', ['okx', 'okx_perpetual'])
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
async def test_passive_partial_fill_observation_only_polls_on_admission_demand(monkeypatch, name, side):
    from unittest.mock import Mock

    from hummingbot.core.entry_fill_guard import EntryFillEvidence, retain_entry_fill

    state = await setup_lifecycle(monkeypatch, name, side, mm_session_id='first', mm_generation=1,
                                  runtime_config_managed=True)
    controller, connector = state.controller, state.connector
    connector.request_fill_confirmation = Mock()
    controller.market_data_provider.time.return_value = 1004
    pair = controller.config.trading_pair
    account_observed(state, side, at=1000, initial=(1000, 1000))
    for number in (1, 2):
        retain_entry_fill(connector, pair, side, EntryFillEvidence(1000 + number, number, number))
        controller.notify_entry_account_progress(connector)
    connector.request_fill_confirmation.assert_not_called()
    assert not controller._executor_progress.is_set()

    # A queued entry must still wait for a signed read, including its retries.
    assert controller.entry_fill_pending(connector, side)
    assert connector.request_fill_confirmation.call_args.args == (2,)
    connector.request_fill_confirmation.reset_mock()
    controller.notify_entry_account_progress(connector)
    assert connector.request_fill_confirmation.call_args.args == (2,)
    account_observed(state, side, at=1003, initial=(1000, 1000))
    controller.notify_entry_account_progress(connector)
    assert controller._executor_progress.is_set()
    assert not controller.entry_fill_pending(connector, side)

    # A subsequent partial has no waiter. A newer WS observation alone
    # should retire its fence without inheriting the prior REST demand.
    connector.request_fill_confirmation.reset_mock()
    controller._executor_progress.clear()
    retain_entry_fill(connector, pair, side, EntryFillEvidence(1003, 3, 13))
    controller.notify_entry_account_progress(connector)
    assert not controller._executor_progress.is_set()
    account_observed(state, side, at=1004, initial=(1000, 1000))
    controller.notify_entry_account_progress(connector)
    assert controller._executor_progress.is_set()
    assert not connector._mm_entry_fills
    connector.request_fill_confirmation.assert_not_called()
