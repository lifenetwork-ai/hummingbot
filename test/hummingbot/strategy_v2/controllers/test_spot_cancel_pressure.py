"""Replay a second withdrawal while the first still consumes OKX cancel capacity."""
import time
from decimal import Decimal
from test.hummingbot.strategy_v2.controllers.test_spot_submission_window import cold_ladder
from test.hummingbot.strategy_v2.controllers.test_spot_wallet_retention import (
    acknowledge,
    ladder,
    pending,
    use_wallet_clock,
)

import pytest

from hummingbot.connector.exchange.okx.okx_constants import (
    OKX_BALANCE_PATH,
    OKX_ORDER_CANCEL_PATH,
    OKX_PLACE_ORDER_PATH,
    RATE_LIMITS,
)
from hummingbot.core.api_throttler.async_throttler import AsyncThrottler
from hummingbot.core.data_type.common import TradeType
from hummingbot.strategy_v2.models.executor_actions import CreateExecutorAction


async def after_withdrawal(monkeypatch, count):
    state = await cold_ladder(monkeypatch, recent=False)
    start, wall = time.monotonic_ns(), time.time()
    clock = [start]
    use_wallet_clock(monkeypatch, lambda: clock[0])
    monkeypatch.setattr(time, 'time', lambda: wall + (clock[0] - start) / 1e9)
    state.connector.spot_cancel_slots = state.wallet.spot_cancel_slots
    for _ in range(count):
        async with state.wallet.throttler.execute_task(OKX_ORDER_CANCEL_PATH):
            pass
    return state, clock


@pytest.mark.asyncio
@pytest.mark.parametrize('used,expected', [(0, 20), (2, 20), (12, 8), (16, 4), (20, 2)])
async def test_repeat_withdrawal_keeps_first_pair_and_limits_cancel_demand(monkeypatch, used, expected):
    state, clock = await after_withdrawal(monkeypatch, used)
    for _ in range(6):
        wave = await state.run()
        if not state.levels:
            assert [a.executor_config.level_id for a in wave[:2]] == ['buy_0', 'sell_0']
        for action in wave:
            acknowledge(pending(monkeypatch, state, action))
        clock[0] += 100_000_000
    assert len(state.levels) == expected
    # The scheduling hint must neither charge capacity nor suppress a safety withdrawal.
    bucket = state.wallet.throttler.execute_task(OKX_ORDER_CANCEL_PATH)
    assert bucket.has_capacity_for(40 - used)
    assert not bucket.has_capacity_for(41 - used)
    stops = state.controller.stop_quote_actions(reason='inconsistent_own_depth')
    assert bucket.has_capacity_for(len(stops))
    assert {a.executor_id for a in stops} == {e.executor.config.id for e in state.levels}


@pytest.mark.asyncio
async def test_quiet_rebuild_rechecks_prices_without_waiting_a_full_cancel_window(monkeypatch):
    state, clock = await after_withdrawal(monkeypatch, 20)
    pair = [pending(monkeypatch, state, action) for action in await state.run()]
    assert len(pair) == 2
    assert not await state.run()
    for entry in pair:
        acknowledge(entry)
    clock[0] += 999_000_000
    assert not await state.run()
    assert state.controller.spot_depth_waiting
    for reasons in state.controller._quote_diagnostics['reasons'].values():
        assert 'cancel_capacity_wait' in reasons
    state.controller.config.buy_spreads[1:] = reversed(state.controller.config.buy_spreads[1:])
    clock[0] += 2_000_000
    wave = await state.run()
    assert [a.executor_config.level_id for a in wave] == ['buy_9', 'sell_1', 'buy_8', 'sell_2']


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
async def test_pressure_does_not_block_admitted_fill_replacement(monkeypatch, side):
    state, clock = await after_withdrawal(monkeypatch, 20)
    for action in await state.run():
        acknowledge(pending(monkeypatch, state, action))
    level = f'{side.name.lower()}_6'
    state.controller._spot_fill_priority[side, level] = clock[0] + 1_000_000_000
    assert [a.executor_config.level_id for a in await state.run()] == [level]


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
async def test_one_side_can_reopen_but_a_pending_executor_is_not_another_missing_side(monkeypatch, side):
    state, _ = await after_withdrawal(monkeypatch, 20)
    first = next(action for action in await state.run() if action.executor_config.side == side)
    entry = pending(monkeypatch, state, first)
    entry.executor._open_order = None
    del state.connector.in_flight_orders[entry.order.client_order_id]
    other, = await state.run()
    assert other.executor_config.side != side
    acknowledge(pending(monkeypatch, state, other))
    assert not await state.run()


@pytest.mark.asyncio
async def test_cancel_capacity_recovery_cannot_override_a_new_balance_dispute(monkeypatch):
    state, clock = await after_withdrawal(monkeypatch, 20)
    for action in await state.run():
        acknowledge(pending(monkeypatch, state, action))
    assert not await state.run()
    assert state.controller._cancel_capacity_wake_ns == clock[0] + 1_001_000_000
    clock[0] = state.controller._cancel_capacity_wake_ns
    await state.dispute(frame_offset=400)
    assert state.wallet.balance_faults
    assert not any(isinstance(action, CreateExecutorAction) for action in await state.run())
    assert state.controller._cancel_capacity_wake_ns is None


@pytest.mark.asyncio
@pytest.mark.parametrize('share', [100, 50])
async def test_cancel_headroom_scales_with_share_without_raising_place_or_wallet_limits(monkeypatch, share):
    state, _ = await after_withdrawal(monkeypatch, 0)
    throttle = AsyncThrottler(RATE_LIMITS, limits_share_percentage=Decimal(share))
    monkeypatch.setattr(state.wallet, '_throttler', throttle)
    for path, limit in [(OKX_BALANCE_PATH, 10), (OKX_PLACE_ORDER_PATH, 20), (OKX_ORDER_CANCEL_PATH, 40)]:
        assert throttle.execute_task(path).capacity_snapshot() == (limit * share // 100, limit * share // 100, None, None)
    ladder_size = 20 * share // 100
    for _ in range(ladder_size):
        async with throttle.execute_task(OKX_ORDER_CANCEL_PATH):
            pass
    # Leave a full second withdrawal available. Do not use it to refill depth.
    assert state.wallet.spot_cancel_slots()[0] == 0
    assert throttle.execute_task(OKX_ORDER_CANCEL_PATH).has_capacity_for(ladder_size)
    assert throttle.execute_task(OKX_PLACE_ORDER_PATH).has_capacity_for(ladder_size)


@pytest.mark.asyncio
async def test_cancel_burst_defers_only_optional_rolls_not_expiry(monkeypatch):
    state = await ladder(monkeypatch, buys=5, skew=True)
    c, wallet = state.controller, state.wallet
    state.connector.can_refresh_spot_quotes = wallet.can_refresh_spot_quotes
    c.config.quote_refresh_max_delay_seconds = 5
    for level in state.levels:
        level.executor.config.timestamp -= c.config.executor_refresh_time + 1
    c.executors_info = [level.executor.executor_info for level in state.levels]
    assert len(c.executors_to_refresh()) == 2
    for _ in range(12):
        async with wallet.throttler.execute_task(OKX_ORDER_CANCEL_PATH):
            pass
    assert not c.executors_to_refresh()
    assert wallet._wallet_read_metrics.refresh_deferrals == 0
    for level in state.levels:
        level.executor.config.timestamp -= 4
    c.executors_info = [level.executor.executor_info for level in state.levels]
    assert len(c.executors_to_refresh()) == len(state.levels)


@pytest.mark.asyncio
async def test_another_withdrawal_restarts_quiet_period_and_never_reuses_spent_capacity(monkeypatch):
    state, clock = await after_withdrawal(monkeypatch, 20)
    for action in await state.run():
        acknowledge(pending(monkeypatch, state, action))
    clock[0] += 800_000_000
    for _ in range(17):
        async with state.wallet.throttler.execute_task(OKX_ORDER_CANCEL_PATH):
            pass
    clock[0] += 900_000_000
    assert not await state.run()
    # A quiet second alone is insufficient. Only three real slots remain.
    clock[0] += 101_000_000
    action, = await state.run()
    acknowledge(pending(monkeypatch, state, action))
    assert not await state.run()
    assert not state.wallet.throttler.execute_task(OKX_ORDER_CANCEL_PATH).has_capacity_for(4)
    clock[0] += 300_000_000
    assert len(await state.run()) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize('used,opening,by_ms', [(0, 4, 500), (16, 4, 1400), (20, 2, 1500)])
async def test_first_two_sided_ack_and_full_depth_under_a_fixed_ack_clock(monkeypatch, used, opening, by_ms):
    state, clock = await after_withdrawal(monkeypatch, used)
    waiting = []
    for elapsed_ms in range(0, by_ms + 1, 100):
        for entry in waiting:
            acknowledge(entry)
        if elapsed_ms:
            assert {level.order.trade_type for level in state.levels} == {TradeType.BUY, TradeType.SELL}
        if elapsed_ms == by_ms:
            break
        wave = await state.run()
        waiting = [pending(monkeypatch, state, action) for action in wave]
        if not elapsed_ms:
            assert len(waiting) == opening
        clock[0] += 100_000_000
    assert len(state.levels) == 20
    assert len({level.executor.config.level_id for level in state.levels}) == 20
    assert not state.controller.spot_depth_waiting
    assert state.wallet._api_get.await_count == 1  # Initial signed snapshot only.


@pytest.mark.asyncio
async def test_ten_remaining_buys_allow_the_first_sell_and_can_all_withdraw_again(monkeypatch):
    state = await ladder(monkeypatch, buys=10)
    wall = time.time()
    monkeypatch.setattr(time, 'time', lambda: wall)
    state.connector.spot_cancel_slots = state.wallet.spot_cancel_slots
    for _ in range(10):
        async with state.wallet.throttler.execute_task(OKX_ORDER_CANCEL_PATH):
            pass
    sell, = await state.run()
    assert sell.executor_config.level_id == 'sell_0'
    acknowledge(pending(monkeypatch, state, sell))
    assert not await state.run()
    stops = state.controller.stop_quote_actions(reason='inconsistent_own_depth')
    assert len(stops) == 11
    assert state.wallet.throttler.execute_task(OKX_ORDER_CANCEL_PATH).has_capacity_for(len(stops))
