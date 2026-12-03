from decimal import ROUND_DOWN, Decimal
from test.hummingbot.strategy_v2.controllers.test_inventory_cap_lifecycle import controller_actions, setup_lifecycle

import pytest

from hummingbot.connector import okx_order_status
from hummingbot.core.data_type.common import OrderType, PriceType, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.event.events import MarketOrderFailureEvent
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
async def test_guard_wait_retires_unsent_maker_until_a_fresh_controller_proposal(monkeypatch):
    from test.hummingbot.core.test_submission_block_logging import owner_with_row

    from hummingbot.core.order_submission_guard import MarketDataOrderWait

    state, books = await ladder(monkeypatch, TradeType.BUY)
    owner = owner_with_row()
    monkeypatch.setattr('hummingbot.core.mm_session.session_permits', lambda *args, **kwargs: True)

    def blocked(connector, order):
        owner.mm_order_readiness_reason = 'guard_recovering'
        return False

    owner.mm_order_ready_check = blocked
    owner.mm_ready_check = lambda: False
    state.order.exchange_order_id, state.order.current_state = None, OrderState.PENDING_CREATE
    with pytest.raises(MarketDataOrderWait) as blocked_order:
        owner._check_mm_authority({'config_type': 'mm-session', 'mm_session': {}, 'database_now': 1000},
                                  ('session', 1), connector=state.connector, order=state.order)
    event = MarketOrderFailureEvent(1000, state.order.client_order_id, OrderType.LIMIT_MAKER,
                                    str(blocked_order.value), type(blocked_order.value).__name__)
    state.order.current_state = OrderState.FAILED
    state.executor.process_order_failed_event(None, state.connector, event)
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
async def test_older_managed_maker_config_retires_on_explicit_price_limit(monkeypatch):
    state, _ = await ladder(monkeypatch, TradeType.BUY)
    executor = state.executor
    executor.config = executor.config.model_copy(update={'use_configured_entry_price': False})
    state.order.exchange_order_id, state.order.current_state = None, OrderState.FAILED
    executor.process_order_failed_event(None, state.connector, MarketOrderFailureEvent(
        1000, state.order.client_order_id, OrderType.LIMIT_MAKER, 'exchange_price_limit', 'QuoteRefreshRequired'))
    await executor.control_task()
    assert executor.status == RunnableStatus.TERMINATED
    state.strategy.buy.assert_not_called()
