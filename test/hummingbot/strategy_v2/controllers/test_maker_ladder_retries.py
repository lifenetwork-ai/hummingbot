import asyncio
import logging
from decimal import ROUND_DOWN, Decimal
from test.hummingbot.connector.test_okx_account_observations import cash, read_wallet
from test.hummingbot.strategy_v2.controllers.test_inventory_cap_lifecycle import (
    controller_actions,
    fill,
    seed_lifecycle,
    setup_lifecycle,
)
from types import SimpleNamespace

import pytest

from hummingbot.connector import okx_order_status
from hummingbot.core.data_type.common import OrderType, PriceType, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState, OrderUpdate
from hummingbot.core.event.events import MarketEvent, MarketOrderFailureEvent, OrderCancelledEvent
from hummingbot.strategy_v2.models.base import RunnableStatus


async def ladder(monkeypatch, side, *, tick='0.0001', spread_policy=True):
    spreads = ['.001', '.002', '.004']
    state = await setup_lifecycle(
        monkeypatch, 'okx', side, runtime_config_managed=True, mm_session_id='session', mm_generation=1,
        scenario='follow_token', references=[dict(pair='BTC-USDT', weight='1')],
        buy_spreads=spreads, sell_spreads=spreads, buy_amounts_pct=[50, 30, 20], sell_amounts_pct=[50, 30, 20],
        spread_policy=dict(volatility=dict(enabled=spread_policy, on_unavailable='static',
                                           fallback_buy_spreads=spreads, fallback_sell_spreads=spreads)))
    step = Decimal(tick)
    state.connector.get_order_price_quantum.return_value = step
    state.connector.trading_rules['LIFE-USDT'].min_price_increment = step
    state.connector.quantize_order_price.side_effect = lambda pair, price: (price / step).to_integral_value(rounding=ROUND_DOWN) * step
    books = {PriceType.BestBid: Decimal('.0995'), PriceType.BestAsk: Decimal('.1005')}
    state.controller.market_data_provider.get_price_by_type.side_effect = lambda name, pair, kind: (
        books.get(kind, state.prices[pair]) if pair == 'LIFE-USDT' else state.prices[pair])
    return state, books


def prepare(controller, side, index):
    level = controller.get_level_id_from_side(side, index)
    price, amount = controller.get_price_and_amount(level)
    queued = controller.get_executor_config(level, price, amount)
    assert queued is not None and queued.use_configured_entry_price
    queued.controller_id = controller.config.id
    quote = controller.prepare_entry_order(queued)
    assert quote is not None and quote.amount <= queued.amount
    assert quote.entry_price * quote.amount <= queued.entry_price * queued.amount
    return quote


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('spread_policy', [False, True])
@pytest.mark.parametrize('tick', ['0.0001', '0.001'])
async def test_passive_ladder_preserves_spacing_and_at_least_one_venue_tick(monkeypatch, side, spread_policy, tick):
    state, _ = await ladder(monkeypatch, side, tick=tick, spread_policy=spread_policy)
    prices = [prepare(state.controller, side, n).entry_price for n in range(3)]
    direction = -1 if side == TradeType.BUY else 1
    expected_inner = ('.0995' if side == TradeType.BUY else '.1005') if tick == '0.0001' else (
        '.099' if side == TradeType.BUY else '.101')
    assert prices[0] == Decimal(expected_inner)
    assert [(prices[i + 1] - prices[i]) * direction for i in range(2)] == [
        max(Decimal(tick), Decimal('.0001')), max(Decimal(tick), Decimal('.0002'))]


@pytest.mark.asyncio
async def test_venue_rejected_tick_waits_at_proposal_and_at_preparation(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(okx_order_status, 'monotonic', lambda: clock[0])
    state, books = await ladder(monkeypatch, TradeType.BUY)
    controller, connector = state.controller, state.connector
    quote = prepare(controller, TradeType.BUY, 0)
    okx_order_status.remember_rejected_price(connector, 'LIFE-USDT', TradeType.BUY, quote.entry_price)

    def available():
        return {action.executor_config.level_id for action in controller.create_actions_proposal()}

    for _ in range(3):
        levels = available()
        assert 'buy_0' not in levels and {'buy_1', 'sell_0'} <= levels
        assert 'exchange_price_limit' in controller.quote_diagnostics['reasons']['BUY']
        assert controller.prepare_entry_order(quote) is None
    books[PriceType.BestBid] -= Decimal('.0001')
    assert 'buy_0' in available()
    assert controller.prepare_entry_order(quote).entry_price < quote.entry_price
    books[PriceType.BestBid] += Decimal('.0001')
    assert 'buy_0' not in available()
    books[PriceType.BestBid] += Decimal('.00001')  # Still the rejected venue tick.
    assert 'buy_0' not in available()
    clock[0] += okx_order_status.PRICE_LIMIT_RETRY_SECONDS
    assert 'buy_0' in available()
    assert controller.prepare_entry_order(quote).entry_price == quote.entry_price


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
async def test_only_out_of_range_levels_are_withheld_at_proposal_and_send(monkeypatch, side):
    state, _ = await ladder(monkeypatch, side)
    controller = state.controller
    outer = prepare(controller, side, 2)
    if side == TradeType.BUY:
        controller.config.min_price = Decimal('.09935')
    else:
        controller.config.max_price = Decimal('.10065')
    proposed = [a.executor_config for a in controller.create_actions_proposal()]
    assert {q.level_id for q in proposed if q.side == side} == {f'{side.name.lower()}_0', f'{side.name.lower()}_1'}
    assert controller.prepare_entry_order(outer) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('denial', [None, 'executor_stopping', 'session_not_admitted', 'account_balance_unavailable'])
@pytest.mark.parametrize('gate', ['intent', 'final'])
async def test_guard_wait_retires_unsent_maker_until_a_fresh_controller_proposal(monkeypatch, denial, gate, caplog):
    from test.hummingbot.core.test_submission_block_logging import owner_with_row

    from hummingbot.core.order_submission_guard import MarketDataOrderWait

    state, books = await ladder(monkeypatch, TradeType.BUY)
    owner = owner_with_row()
    monkeypatch.setattr('hummingbot.core.mm_session.session_permits', lambda *args, **kwargs: True)

    def blocked(connector, order):
        owner.mm_order_readiness_reason = 'entry_admission_changed' if denial else 'guard_recovering'
        owner.mm_entry_denial = denial
        return False

    def rechecks(connector, order, *, admission_denied):
        assert admission_denied
        return ('pending',)

    owner._quote_wallet_rechecks = rechecks
    owner.mm_order_ready_check = blocked
    owner.mm_ready_check = lambda: False
    state.order.exchange_order_id, state.order.current_state = None, OrderState.PENDING_CREATE
    with pytest.raises(MarketDataOrderWait) as blocked_order:
        owner._check_mm_authority({'config_type': 'mm-session', 'mm_session': {}, 'database_now': 1000},
                                  ('session', 1), connector=state.connector, order=state.order, gate=gate)
    if denial:
        assert f'entry_denial={denial}' in str(blocked_order.value)
    assert bool(blocked_order.value.wallet_rechecks) is (denial == 'account_balance_unavailable')
    event = MarketOrderFailureEvent(1000, state.order.client_order_id, OrderType.LIMIT_MAKER,
                                    str(blocked_order.value), type(blocked_order.value).__name__)
    state.order.current_state = OrderState.FAILED
    with caplog.at_level(logging.DEBUG):
        state.executor.process_order_failed_event(None, state.connector, event)
    # The connector already emitted the warning for this native order.
    record, = [r for r in caplog.records if getattr(r, 'event', None) == 'order_submission_blocked']
    assert record.levelno == logging.DEBUG
    assert state.executor.status in (RunnableStatus.SHUTTING_DOWN, RunnableStatus.TERMINATED)
    assert state.executor._current_retries == 0
    await state.executor.control_task()
    state.strategy.buy.assert_not_called()
    state.controller.revoke_session()
    assert not await controller_actions(state.controller, state.executor)
    books[PriceType.BestBid] = Decimal('.0987')
    state.controller.admit_session('session', 1)
    replacement, = [a.executor_config for a in await controller_actions(state.controller, state.executor)
                    if a.executor_config.level_id == 'buy_0']
    assert replacement.id != state.executor.config.id and replacement.entry_price == books[PriceType.BestBid]


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', ['exchange_price_limit', 'level_price_occupied', 'order_size_rejected'])
async def test_older_managed_maker_config_retires_on_explicit_quote_rejection(monkeypatch, reason):
    state, _ = await ladder(monkeypatch, TradeType.BUY)
    executor = state.executor
    executor.config = executor.config.model_copy(update={'use_configured_entry_price': False})
    state.order.exchange_order_id, state.order.current_state = None, OrderState.FAILED
    executor.process_order_failed_event(None, state.connector, MarketOrderFailureEvent(
        1000, state.order.client_order_id, OrderType.LIMIT_MAKER, reason, 'QuoteRefreshRequired'))
    await executor.control_task()
    assert executor.status == RunnableStatus.TERMINATED
    state.strategy.buy.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('connector_name', ['okx', 'okx_perpetual'])
@pytest.mark.parametrize('terminal,event', [(OrderState.CANCELED, MarketEvent.OrderCancelled),
                                            (OrderState.FAILED, MarketEvent.OrderFailure)])
async def test_partial_entry_keeps_fill_without_resubmitting_full_size(monkeypatch, side, connector_name, terminal, event):
    from test.hummingbot.strategy_v2.executors.test_terminal_position_checkpoint import publish_before_tracker_expiry

    state = await setup_lifecycle(monkeypatch, connector_name, side, runtime_config_managed=True, mm_session_id='session', mm_generation=1)
    executor, order = state.executor, state.order
    executor.config.controller_id = state.controller.config.id
    assert order.amount == 600 and fill(order, 'trade-one', '200')
    order.current_state = OrderState.PARTIALLY_FILLED
    update = OrderUpdate(order.trading_pair, 1002, terminal, order.client_order_id, order.exchange_order_id)
    callback = executor.process_order_canceled_event if terminal == OrderState.CANCELED else executor.process_order_failed_event
    publish_before_tracker_expiry(executor, order, update, event, callback)
    assert executor.status == RunnableStatus.SHUTTING_DOWN
    state.controller.market_data_provider.time.return_value = 1002
    if connector_name == 'okx':
        state.connector.account_balance_observations = {
            'LIFE': dict(observed_at=1000, cash_balance=Decimal(1000)),
            'USDT': dict(observed_at=1000, cash_balance=Decimal(1000))}
    else:
        state.connector.position_observations = {
            key: dict(observed_at=1000, margin_mode='cross') for key in state.connector.account_positions}
        state.connector.position_update_ms = {key: 1000000 for key in state.connector.account_positions}
    await executor.control_task()
    assert executor.status == RunnableStatus.SHUTTING_DOWN
    state.controller.executors_info = [executor.executor_info]
    assert executor.config.level_id not in {a.executor_config.level_id for a in state.controller.create_actions_proposal()}
    from test.hummingbot.strategy_v2.controllers.test_filled_entry_handoff import account_observed
    account_observed(state, side)
    await executor.control_task()
    assert executor.status == RunnableStatus.TERMINATED
    state.strategy.buy.assert_not_called()
    state.strategy.sell.assert_not_called()
    held, = executor.get_custom_info()['held_position_orders']
    assert held['client_order_id'] == order.client_order_id and Decimal(held['executed_amount_base']) == 200


@pytest.mark.asyncio
@pytest.mark.parametrize('original_ms', [1000000, 1001000], ids=['older', 'same-ms-before-fill'])
async def test_stale_cash_after_partial_buy_cannot_pass_native_send_gate(monkeypatch, original_ms):
    from test.hummingbot.cli.test_mm_service import setup_host

    from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
    from hummingbot.core.order_submission_guard import session_order_scope

    host, _, _ = await setup_host()
    host.mm_session.request.market_mode = 'spot'
    cid, = host.mm_session.catalogue.controller_ids(host.mm_session.profile_id, 'spot')
    state = await setup_lifecycle(monkeypatch, 'okx', TradeType.BUY, id=cid, runtime_config_managed=True,
                                  mm_session_id=host.mm_session.id, mm_generation=host.mm_session.generation,
                                  max_base_inventory='1700', total_amount_quote='120')
    controller, connector, executor = state.controller, state.connector, state.executor
    executor.config.controller_id = cid
    connector.name = 'okx'
    controller.market_data_provider.time.return_value = 1002
    venue = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    monkeypatch.setattr('hummingbot.connector.okx_account_observations.time.time', lambda: 1002)
    connector.account_balance_observations = venue.account_balance_observations
    connector.balance_observation_times = venue.balance_observation_times
    connector.get_balance.side_effect = venue.get_balance
    connector.get_available_balance.side_effect = venue.get_available_balance
    original = [cash('LIFE', 1000, original_ms), cash('USDT', 10000, original_ms)]
    for detail in original:
        venue._update_balance_from_details(detail)
    host.hb.trading_core.strategy.controllers = {cid: controller}
    assert fill(state.order, 'partial', '200')
    state.order.current_state = OrderState.CANCELED
    executor.process_order_canceled_event(None, connector, OrderCancelledEvent(1002, state.order.client_order_id))
    await executor.control_task()
    # Even a replacement already in the send queue would take actual inventory to 1,806.
    replacement = seed_lifecycle(monkeypatch, controller, executor.config.model_copy(update={'amount': Decimal(606)}))
    replacement.order.client_order_id = replacement.executor._open_order.order_id = 'replacement'
    replacement.order.current_state, replacement.order.exchange_order_id = OrderState.PENDING_CREATE, None
    connector.in_flight_orders = {'replacement': replacement.order}
    controller.executors_info = [executor.executor_info, replacement.executor.executor_info]
    with session_order_scope(host.mm_session.id, host.mm_session.generation, level_id='buy_0'):
        assert not host.mm_runtime_order_ready(connector, replacement.order)
        assert host.mm_readiness_reason == 'exposure_limit'
        # A later REST call can replay the old cash, even when another currency advanced the account clock.
        for account_ms in (1000000, 1002000):
            await read_wallet(venue, account_ms, cash('LIFE', 1000, 1000000), cash('USDT', 10000, 1000000))
            await executor.control_task()
            assert executor.status == RunnableStatus.SHUTTING_DOWN
            assert not host.mm_runtime_order_ready(connector, replacement.order)
        await read_wallet(venue, 1002000, cash('LIFE', 1200, 1002000), cash('USDT', 9980, 1002000))
        await executor.control_task()
        assert executor.status == RunnableStatus.TERMINATED
        controller.executors_info = [replacement.executor.executor_info]
        assert not host.mm_runtime_order_ready(connector, replacement.order)
        replacement.order.amount = replacement.executor.config.amount = Decimal(500)
        controller.executors_info = [replacement.executor.executor_info]
        assert host.mm_runtime_order_ready(connector, replacement.order)


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
async def test_perpetual_send_gate_reserves_partial_until_cross_position_catches_up(monkeypatch, side):
    from test.hummingbot.cli.test_mm_service import setup_host
    from test.hummingbot.strategy_v2.controllers.test_inventory_cap_lifecycle import observe_account

    from hummingbot.core.order_submission_guard import session_order_scope

    host, _, _ = await setup_host()
    host.mm_session.request.market_mode = 'perpetual'
    cid, = host.mm_session.catalogue.controller_ids(host.mm_session.profile_id, 'perpetual')
    initial = (1000, 0) if side == TradeType.BUY else (0, 1000)
    state = await setup_lifecycle(monkeypatch, 'okx_perpetual', side, initial, id=cid, runtime_config_managed=True,
                                  mm_session_id=host.mm_session.id, mm_generation=host.mm_session.generation,
                                  max_long_base='1700', max_short_base='1700', total_amount_quote='120')
    controller, connector, old = state.controller, state.connector, state.executor
    connector.name = 'okx_perpetual'
    old.config.controller_id = cid
    host.hb.trading_core.strategy.controllers = {cid: controller}
    controller.market_data_provider.time.return_value = 1002
    leg = 'long' if side == TradeType.BUY else 'short'
    connector.position_observations = {
        key: dict(observed_at=1002, margin_mode='cross') for key in connector.account_positions}
    connector.position_update_ms = {leg: 1000000}
    assert fill(state.order, '20', '200')
    state.order.current_state = OrderState.CANCELED
    old.process_order_canceled_event(None, connector, OrderCancelledEvent(1002, state.order.client_order_id))
    replacement = seed_lifecycle(monkeypatch, controller, old.config.model_copy(update={'amount': Decimal(606)}))
    replacement.order.client_order_id = replacement.executor._open_order.order_id = 'replacement'
    replacement.order.current_state, replacement.order.exchange_order_id = OrderState.PENDING_CREATE, None
    connector.in_flight_orders = {'replacement': replacement.order}
    with session_order_scope(host.mm_session.id, host.mm_session.generation, level_id=old.config.level_id):
        await old.control_task()
        controller.executors_info = [old.executor_info, replacement.executor.executor_info]
        assert not host.mm_runtime_order_ready(connector, replacement.order)
        assert host.mm_readiness_reason == 'exposure_limit'
        assert old.status == RunnableStatus.SHUTTING_DOWN
        observe_account(connector, connector.name, (1200, 0) if side == TradeType.BUY else (0, 1200), at=1002)
        connector.position_update_ms[leg] = 1002000
        await old.control_task()
        assert old.status == RunnableStatus.TERMINATED
        controller.executors_info = [replacement.executor.executor_info]
        assert not host.mm_runtime_order_ready(connector, replacement.order)
        replacement.order.amount = replacement.executor.config.amount = Decimal(500)
        controller.executors_info = [replacement.executor.executor_info]
        assert host.mm_runtime_order_ready(connector, replacement.order)


@pytest.mark.asyncio
async def test_spot_handoff_retries_stale_signed_wallet_on_healthy_stream(monkeypatch):
    from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange

    state = await setup_lifecycle(monkeypatch, 'okx', TradeType.BUY)
    controller, executor, order = state.controller, state.executor, state.order
    wallet = OkxExchange('', '', '', trading_pairs=['LIFE-USDT'], trading_required=False)
    controller.market_data_provider.get_connector_with_fallback.return_value = wallet
    now = 1001  # One second after a five-second poll boundary.
    controller.market_data_provider.time.side_effect = lambda: now
    monkeypatch.setattr('hummingbot.connector.okx_account_observations.time.time', lambda: now)
    wallet._user_stream_tracker = SimpleNamespace(last_recv_time=now)
    wallet.tick(now)
    wallet._poll_notifier.clear()
    assert fill(order, '21', str(order.amount))
    order.current_state = OrderState.FILLED
    controller.executors_info = [executor.executor_info]
    assert not controller._completed_entry_actions()
    assert wallet._poll_notifier.is_set()
    wallet._poll_notifier.clear()
    await read_wallet(wallet, 1000999, cash('LIFE', 1000, 1000999), cash('USDT', 10000, 1000999))
    for now in range(1002, 1006):
        assert not controller._completed_entry_actions()
        assert not wallet._poll_notifier.is_set()
        wallet.tick(now)
    assert wallet._poll_notifier.is_set()
    wallet._poll_notifier.clear()
    await read_wallet(wallet, 1001000, cash('LIFE', 1600, 1001000), cash('USDT', 9940, 1001000))
    assert [action.executor_id for action in controller._completed_entry_actions()] == [executor.config.id]
    assert wallet._get_poll_interval(now) == wallet.LONG_POLL_INTERVAL


@pytest.mark.asyncio
@pytest.mark.parametrize('partial', [True, False], ids=['partial-cancel', 'full'])
@pytest.mark.parametrize('delayed_conflict', [False, True])
async def test_same_ms_spot_fill_waits_for_a_read_started_after_the_fill(monkeypatch, partial, delayed_conflict):
    from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange

    state = await setup_lifecycle(monkeypatch, 'okx', TradeType.BUY, runtime_config_managed=True,
                                  mm_session_id='session', mm_generation=1)
    controller, executor, order = state.controller, state.executor, state.order
    executor.config.controller_id = controller.config.id
    wallet = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    controller.market_data_provider.get_connector_with_fallback.return_value = wallet
    controller.market_data_provider.time.return_value = 1002
    monkeypatch.setattr('hummingbot.connector.okx_account_observations.time.time', lambda: 1002)
    stamp = 1001000
    original = [cash('LIFE', 1000, stamp), cash('USDT', 10000, stamp)]
    await read_wallet(wallet, stamp, *original)
    started, release = asyncio.Event(), asyncio.Event()

    async def pending_read(**kwargs):
        started.set()
        await release.wait()
        return dict(code='0', data=[dict(uTime=str(stamp), details=original)])

    wallet._api_get = pending_read
    pending = asyncio.create_task(wallet._update_balances())

    async def ready():
        if partial:
            await executor.control_task()
            return executor.status == RunnableStatus.TERMINATED
        controller.executors_info = [executor.executor_info]
        return bool(controller._completed_entry_actions())

    try:
        await asyncio.wait_for(started.wait(), 1)
        amount = Decimal(200) if partial else order.amount
        assert fill(order, '21', str(amount))
        order.current_state = OrderState.CANCELED if partial else OrderState.FILLED
        if partial:
            executor.process_order_canceled_event(None, wallet, OrderCancelledEvent(1002, order.client_order_id))
        assert not await ready()
        assert wallet._poll_notifier.is_set()
        wallet._poll_notifier.clear()
        release.set()
        await asyncio.wait_for(pending, 1)
        assert not await ready()
        assert not wallet._poll_notifier.is_set()
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
    updated = [cash('LIFE', 1000 + amount, stamp), cash('USDT', 10000 - amount * order.price, stamp)]
    await read_wallet(wallet, stamp, *updated)
    if delayed_conflict:
        # The previous amounts cannot overwrite the signed read, but a tie
        # with conflicting amounts requires another read before replacement.
        for row in original:
            wallet._update_balance_from_details(row)
        assert wallet.get_balance('LIFE') == 1000 + amount
        assert wallet._poll_notifier.full_poll
        assert not await ready()
        await read_wallet(wallet, stamp, *updated)
    assert await ready()


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
async def test_full_fill_releases_level_when_complete_wallet_proves_spent_asset_zero(monkeypatch, side):
    from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange

    state = await setup_lifecycle(monkeypatch, 'okx', side, initial=(600, 0), runtime_config_managed=True,
                                  mm_session_id='session', mm_generation=1)
    controller, executor, order = state.controller, state.executor, state.order
    executor.config.controller_id = controller.config.id
    venue = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    controller.market_data_provider.get_connector_with_fallback.return_value = venue
    controller.market_data_provider.time.return_value = 1002
    monkeypatch.setattr('hummingbot.connector.okx_account_observations.time.time', lambda: 1002)
    spent, credited = ('USDT', 'LIFE') if side == TradeType.BUY else ('LIFE', 'USDT')
    assert fill(order, 'fully-filled', str(order.amount))
    order.current_state = OrderState.FILLED
    controller.executors_info = [executor.executor_info]
    # An incremental update, an undated full response and a pre-fill snapshot cannot prove zero.
    venue._update_balance_from_details(cash(credited, 600, 1002000))
    assert controller._completed_entry_actions() == []
    for stamp in ('', 1000000):
        await read_wallet(venue, stamp, cash(credited, 600, stamp or 1002000))
        assert controller._completed_entry_actions() == []
    await read_wallet(venue, 1002000, cash(credited, 600, 1002000))
    assert spent not in venue.account_balance_observations
    action, = controller._completed_entry_actions()
    state.orchestrator.execute_actions([action])
    await executor.control_task()
    assert executor.status == RunnableStatus.TERMINATED


@pytest.mark.asyncio
@pytest.mark.parametrize('side,kind', [(TradeType.BUY, PriceType.BestBid), (TradeType.SELL, PriceType.BestAsk)])
@pytest.mark.parametrize('source', ['live', 'pending_cancel', 'pending_create', 'queued', 'executor'])
async def test_rolling_inner_quote_waits_for_occupied_peer_tick(monkeypatch, side, kind, source):
    state, books = await ladder(monkeypatch, side)
    controller = state.controller
    inner, outer = [prepare(controller, side, index) for index in (0, 1)]
    resident = seed_lifecycle(monkeypatch, controller, outer)
    resident.connector.in_flight_orders = {resident.order.client_order_id: resident.order}
    controller.executors_info = [resident.executor.executor_info]
    if source in ('pending_cancel', 'pending_create'):
        resident.order.current_state = OrderState[source.upper()]
    if source in ('queued', 'executor'):
        resident.connector.in_flight_orders.clear()
        if source == 'queued':
            controller._reduction_queued[outer.id] = outer
        else:
            controller.executors_info[0].custom_info['order_ids'] = []
    traces = []
    monkeypatch.setattr('controllers.market_making.life_mm.observe_spot_quote_controller',
                        lambda *args, **kwargs: traces.append(kwargs))
    books[kind] = outer.entry_price
    assert inner.level_id not in {a.executor_config.level_id for a in controller.create_actions_proposal()}
    assert controller.prepare_entry_order(inner) is None
    assert 'level_price_occupied' in controller.quote_diagnostics['reasons'][side.name]
    assert dict(level_id=inner.level_id, reason=f'level_price_occupied_{source}') in traces
    books[kind] = inner.entry_price
    assert controller.prepare_entry_order(inner).entry_price == inner.entry_price


@pytest.mark.asyncio
async def test_submit_rechecks_peer_tick_until_native_cancel_confirmation(monkeypatch):
    from copy import copy
    from test.hummingbot.cli.test_mm_service import setup_host

    from hummingbot.core.order_submission_guard import QuoteRefreshRequired, session_order_scope

    state, _ = await ladder(monkeypatch, TradeType.BUY)
    inner = prepare(state.controller, TradeType.BUY, 0)
    resident = seed_lifecycle(monkeypatch, state.controller, inner)
    candidate = copy(resident.order)
    candidate.client_order_id = 'replacement'
    candidate.current_state = OrderState.PENDING_CREATE
    candidate.exchange_order_id = None
    resident.order.current_state = OrderState.PENDING_CANCEL
    resident.connector.name = 'okx'
    resident.connector.in_flight_orders = {o.client_order_id: o for o in (candidate, resident.order)}
    host, _, _ = await setup_host()
    monkeypatch.setattr(host, '_mm_controllers', lambda: [state.controller])
    monkeypatch.setattr(host, 'mm_runtime_ready', lambda **kwargs: True)
    with session_order_scope('session', 1, level_id=inner.level_id):
        with pytest.raises(QuoteRefreshRequired, match='level_price_occupied'):
            host.mm_runtime_order_ready(resident.connector, candidate)
        resident.order.current_state = OrderState.CANCELED
        assert host.mm_runtime_order_ready(resident.connector, candidate)
        resident.connector.trading_rules[candidate.trading_pair].max_order_size = candidate.amount / 2
        with pytest.raises(QuoteRefreshRequired, match='order_size_rejected'):
            host.mm_runtime_order_ready(resident.connector, candidate)


@pytest.mark.asyncio
async def test_entry_requantizes_using_the_latest_limit_size_before_send(monkeypatch):
    state, _ = await ladder(monkeypatch, TradeType.BUY)
    controller, rule = state.controller, state.connector.trading_rules['LIFE-USDT']
    quote = prepare(controller, TradeType.BUY, 0)
    assert quote.amount > 10
    rule.max_order_size = Decimal(10)
    assert controller.prepare_entry_order(quote).amount == 10
    assert prepare(controller, TradeType.BUY, 0).amount == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("side", [TradeType.BUY, TradeType.SELL])
async def test_spot_repeat_price_rejection_backs_off_only_the_same_tick(monkeypatch, side):
    clock = [1000.0]
    monkeypatch.setattr(okx_order_status, "monotonic", lambda: clock[0])
    state, _ = await ladder(monkeypatch, side)
    connector, controller = state.connector, state.controller
    connector.name = "okx"
    quote = prepare(controller, side, 0)
    key = connector, "LIFE-USDT", side, quote.entry_price
    other = TradeType.SELL if side == TradeType.BUY else TradeType.BUY
    for seconds in (5, 10, 20, 30, 30):
        when = clock[0]
        okx_order_status.remember_rejected_price(*key)
        clock[0] += 1
        okx_order_status.remember_rejected_price(*key)  # Racing siblings share the same deadline.
        clock[0] = when + seconds - .001
        assert okx_order_status.price_recently_rejected(*key)
        assert controller.prepare_entry_order(quote) is None
        assert not okx_order_status.price_recently_rejected(connector, 'LINK-USDT', side, quote.entry_price)
        assert not okx_order_status.price_recently_rejected(connector, 'LIFE-USDT', other, quote.entry_price)
        assert prepare(controller, side, 1).entry_price != quote.entry_price
        clock[0] = when + seconds
        assert not okx_order_status.price_recently_rejected(*key)
        assert controller.prepare_entry_order(quote).entry_price == quote.entry_price

    okx_order_status.forget_accepted_price(*key)
    okx_order_status.remember_rejected_price(*key)
    okx_order_status.forget_accepted_price(*key)  # Late ACK cannot cancel a newer rejection.
    assert okx_order_status.price_recently_rejected(*key)
    clock[0] += 5
    assert not okx_order_status.price_recently_rejected(*key)
    okx_order_status.remember_rejected_price(*key)
    clock[0] += 120
    okx_order_status.remember_rejected_price(*key)
    clock[0] += 5
    assert not okx_order_status.price_recently_rejected(*key)


@pytest.mark.parametrize("market,expected", [("okx", [0, 5, 15, 35, 65, 95]), ("okx_perpetual", list(range(0, 120, 5)))])
def test_two_minutes_of_unchanged_rejected_quotes(monkeypatch, market, expected):
    connector = SimpleNamespace(name=market)
    key = connector, "LINK-USDT", TradeType.BUY, Decimal("12.34")
    attempts = []
    monkeypatch.setattr(okx_order_status, "monotonic", lambda: second)
    for second in range(120):
        if not okx_order_status.price_recently_rejected(*key):
            attempts.append(second)
            okx_order_status.remember_rejected_price(*key)
    assert attempts == expected


def test_managed_tracker_ack_resets_rejection_history_only_after_commit(monkeypatch):
    from unittest.mock import Mock

    from hummingbot.connector.client_order_tracker import ClientOrderTracker

    connector = SimpleNamespace(name="okx")
    tracker = ClientOrderTracker(connector)
    monkeypatch.setattr(tracker, "_note_creation", Mock())
    order = SimpleNamespace(trading_pair="LIFE-USDT", trade_type=TradeType.BUY, order_type=OrderType.LIMIT_MAKER,
                            price=Decimal(".1"), exchange_order_id="123")
    key = connector, order.trading_pair, order.trade_type, order.price
    now = 10
    monkeypatch.setattr(okx_order_status, "monotonic", lambda: now)
    okx_order_status.remember_rejected_price(*key)
    now += 5
    recorder = Mock()
    recorder.finish_recorded_order_creation.side_effect = IOError("uncommitted")
    with pytest.raises(IOError):
        tracker._finish_tracker_creation(recorder, order, Mock())
    okx_order_status.remember_rejected_price(*key)
    now += 5
    assert okx_order_status.price_recently_rejected(*key)
    now += 5
    recorder.finish_recorded_order_creation.side_effect = None
    tracker._finish_tracker_creation(recorder, order, Mock())
    okx_order_status.remember_rejected_price(*key)
    now += 5
    assert not okx_order_status.price_recently_rejected(*key)
