"""Exercise the managed Spot ladder through real controller proposals and executor reports."""
from test.hummingbot.connector.test_okx_account_observations import read_wallet
from test.hummingbot.strategy_v2.controllers.test_inventory_cap_lifecycle import seed_lifecycle
from test.hummingbot.strategy_v2.controllers.test_spot_wallet_retention import ladder
from types import MethodType, SimpleNamespace
from unittest.mock import Mock

import pytest

from hummingbot.connector import okx_account_poll
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.submission_admission import MAX_READY_SENDS
from hummingbot.strategy.strategy_v2_base import StrategyV2Base
from hummingbot.strategy_v2.models.executor_actions import CreateExecutorAction, StopExecutorAction
from hummingbot.strategy_v2.models.executors import TrackedOrder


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


async def expired_ladder(monkeypatch, *, buys=10, expired=slice(None)):
    state = await ladder(monkeypatch, buys=buys)
    c = state.controller
    for level in state.levels[expired]:
        level.executor.config.timestamp -= c.config.executor_refresh_time + 1
    await state.dispute(frame_offset=200)
    stops = await state.run()
    assert {a.executor_id for a in stops} == {e.executor.config.id for e in state.levels[expired]}
    for level in state.levels[expired]:
        del state.connector.in_flight_orders[level.order.client_order_id]
    del state.levels[expired]
    await read_wallet(state.wallet, state.stamp + 300, *state.rows)
    state.sync()
    return state


@pytest.mark.asyncio
async def test_one_native_batch_is_not_split(monkeypatch):
    state = await ladder(monkeypatch, buys=10)
    assert len(await state.run()) == 10
    assert not state.controller.spot_depth_waiting


async def cold_ladder(monkeypatch, *, recent):
    state = await ladder(monkeypatch, buys=10)
    if recent:
        await state.dispute(frame_offset=200)
        await read_wallet(state.wallet, state.stamp + 300, *state.rows)
        state.sync()
    state.connector.recent_wallet_recheck = state.wallet.recent_wallet_recheck
    state.levels.clear()
    state.connector.in_flight_orders.clear()
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize('recent', [False, True])
async def test_cold_depth_stays_bounded_until_real_acknowledgements(monkeypatch, recent):
    state = await cold_ladder(monkeypatch, recent=recent)
    limit = 2 if recent else MAX_READY_SENDS
    wave = await state.run()
    assert [a.executor_config.side for a in wave] == [TradeType.BUY, TradeType.SELL] * (limit // 2)
    assert {a.executor_config.level_id for a in wave} == {
        f'{side}_{i}' for side in ('buy', 'sell') for i in range(limit // 2)}
    waiting, seen = [], set()
    while True:
        assert len(wave) + len(waiting) <= limit
        for action in wave:
            level = action.executor_config.level_id
            assert level not in seen
            seen.add(level)
            waiting.append(pending(monkeypatch, state, action))
        assert not await state.run()
        if len(seen) == 20:
            break
        assert state.controller.spot_depth_waiting
        entry = waiting.pop(0)
        entry.order.exchange_order_id = 'venue-' + entry.order.client_order_id
        entry.order.current_state = OrderState.OPEN
        entry.executor._open_order.order = entry.order
        wave = await state.run()
        assert len(wave) == 1
    assert not state.controller.spot_depth_waiting


@pytest.mark.asyncio
async def test_opening_prioritizes_closest_prices_even_with_reversed_spreads(monkeypatch):
    state = await cold_ladder(monkeypatch, recent=True)
    state.controller.config.buy_spreads.reverse()
    state.controller.config.sell_spreads.reverse()
    assert [a.executor_config.level_id for a in await state.run()] == ['buy_9', 'sell_9']


@pytest.mark.asyncio
async def test_first_ack_cannot_release_cold_depth_into_another_wallet_dispute(monkeypatch):
    state = await cold_ladder(monkeypatch, recent=True)
    entries = [pending(monkeypatch, state, action) for action in await state.run()]
    assert len(entries) == 2
    await state.dispute(frame_offset=400)
    assert state.wallet.balance_faults
    entry = entries[0]
    entry.order.exchange_order_id = 'confirmed'
    entry.order.current_state = OrderState.OPEN
    entry.executor._open_order.order = entry.order
    assert not any(isinstance(action, CreateExecutorAction) for action in await state.run())


@pytest.mark.asyncio
async def test_wallet_pacing_hint_is_pair_specific_and_expires(monkeypatch):
    state = await ladder(monkeypatch, buys=10)
    await state.dispute(frame_offset=200)
    wallet = state.wallet
    assert not wallet.recent_wallet_recheck('BTC-USDT')
    await read_wallet(wallet, state.stamp + 300, *state.rows)
    assert wallet.recent_wallet_recheck('BTC-USDT')
    assert not wallet.recent_wallet_recheck('ETH-USDT')
    now = okx_account_poll.monotonic_ns()
    monkeypatch.setattr(okx_account_poll, 'monotonic_ns', lambda: now + int(wallet.SHORT_POLL_INTERVAL * 1e9))
    assert not wallet.recent_wallet_recheck('BTC-USDT')


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.SELL, TradeType.BUY])
async def test_mixed_depth_refills_on_ack_from_either_side(monkeypatch, side):
    state = await expired_ladder(monkeypatch)
    first = await state.run()
    assert len(first) == MAX_READY_SENDS, [a.executor_config.level_id for a in first]
    assert any(a.executor_config.side != side for a in first)
    entries = [pending(monkeypatch, state, a) for a in first]
    assert await state.run() == []
    assert 'proposal_pending_confirmation' in state.controller.quote_diagnostics['reasons'][side.name]
    target = next(e for e in entries if e.executor.config.side == side)
    report = Mock()
    target.strategy.notify_executor_entry_created = MethodType(StrategyV2Base.notify_executor_entry_created, target.strategy)
    target.strategy._queue_managed_executor_report = report
    target.executor.process_order_created_event(None, state.connector, SimpleNamespace(order_id='foreign'))
    report.assert_not_called()
    target.order.exchange_order_id = 'confirmed'
    target.order.current_state = OrderState.OPEN
    target.executor.process_order_created_event(None, state.connector, SimpleNamespace(order_id=target.order.client_order_id))
    report.assert_called_once_with(target.executor)
    assert await state.run(report=False) == []
    next_wave = await state.run()
    assert len(next_wave) == 1
    assert next_wave[0].executor_config.level_id not in {a.executor_config.level_id for a in first}


@pytest.mark.asyncio
async def test_outstanding_sell_submissions_never_delay_stops(monkeypatch):
    state = await expired_ladder(monkeypatch, buys=0)
    wave = await state.run()
    assert len(wave) == MAX_READY_SENDS
    for action in wave:
        pending(monkeypatch, state, action)
    state.controller._session_admitted = False
    stops = await state.run()
    assert {a.executor_id for a in stops if isinstance(a, StopExecutorAction)} == {e.executor.config.id for e in state.levels}


@pytest.mark.asyncio
async def test_eight_expired_sells_and_one_missing_level_rebuild_once(monkeypatch):
    # One BUY and one SELL remain working. Eight SELLs expire together, with
    # one further unoccupied SELL level as in the Demo refresh burst.
    state = await expired_ladder(monkeypatch, buys=1, expired=slice(1, 9))
    c = state.controller
    seen = set()
    for size in (MAX_READY_SENDS, 9 - MAX_READY_SENDS):
        wave = await state.run()
        assert len(wave) == size
        assert c.quote_diagnostics['proposed'] == {'SELL': size, 'BUY': 0}
        entries = [pending(monkeypatch, state, action) for action in wave]
        assert not await state.run()
        for entry in entries:
            assert entry.executor.config.level_id not in seen
            seen.add(entry.executor.config.level_id)
            entry.order.exchange_order_id = 'ok-' + entry.order.client_order_id
            entry.order.current_state = OrderState.OPEN
            entry.executor._open_order.order = entry.order
    assert seen == {f'sell_{i}' for i in range(9)}
    assert not await state.run()
    assert not c.spot_depth_waiting


@pytest.mark.asyncio
@pytest.mark.parametrize('known_id', [False, True])
async def test_blocked_buy_burst_leaves_room_for_funded_sell(monkeypatch, known_id):
    state = await expired_ladder(monkeypatch)
    c = state.controller
    original = c._admit_candidate

    def deny(side):
        def filter_side(connector, budget, config, **kwargs):
            if config.side != side:
                return original(connector, budget, config, **kwargs)
        monkeypatch.setattr(c, '_admit_candidate', filter_side)

    deny(TradeType.SELL)
    wave = await state.run()
    assert len(wave) == MAX_READY_SENDS
    for action in wave:
        entry = pending(monkeypatch, state, action)
        # The initial report and allocation of a client ID may both precede native tracking.
        if not known_id:
            entry.executor._open_order = None
        del state.connector.in_flight_orders[entry.order.client_order_id]
    assert not await state.run()
    deny(TradeType.BUY)
    sell, = await state.run()
    assert sell.executor_config.side == TradeType.SELL
    pending(monkeypatch, state, sell)
    assert not await state.run()


@pytest.mark.asyncio
async def test_early_cancel_ack_cannot_end_rebuild_before_the_rest_retire(monkeypatch):
    state = await ladder(monkeypatch)
    c = state.controller
    for level in state.levels:
        level.executor.config.timestamp -= c.config.executor_refresh_time + 1
    await state.dispute(frame_offset=200)
    assert len(await state.run()) == 10
    for level in state.levels:
        level.executor.early_stop(keep_position=True)
        level.order.current_state = OrderState.PENDING_CANCEL
    del state.connector.in_flight_orders[state.levels.pop().order.client_order_id]
    await read_wallet(state.wallet, state.stamp + 300, *state.rows)
    state.sync()
    first = await state.run()
    assert len(first) == 2
    state.levels.clear()
    state.connector.in_flight_orders.clear()
    for a in first:
        pending(monkeypatch, state, a)
    assert len(await state.run()) == MAX_READY_SENDS - len(first)


@pytest.mark.asyncio
@pytest.mark.parametrize('confirmed', [False, True])
async def test_tail_requires_ack_of_current_batch_not_a_resting_peer(monkeypatch, confirmed):
    state = await expired_ladder(monkeypatch, buys=1, expired=slice(1, 9))
    first = await state.run()
    entries = [pending(monkeypatch, state, action) for action in first]
    if confirmed:
        entries[0].order.current_state = OrderState.OPEN
        entries[0].order.exchange_order_id = 'venue-confirmed'
    tail = await state.run()
    assert len(tail) == (9 - MAX_READY_SENDS if confirmed else 0)
