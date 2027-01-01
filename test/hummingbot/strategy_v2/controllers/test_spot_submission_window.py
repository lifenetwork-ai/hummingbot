"""Exercise the managed Spot ladder through real controller proposals and executor reports."""
from test.hummingbot.connector.test_okx_account_observations import read_wallet
from test.hummingbot.strategy_v2.controllers.test_spot_wallet_retention import acknowledge, ladder, pending
from types import MethodType, SimpleNamespace
from unittest.mock import Mock

import pytest

from hummingbot.connector import okx_account_poll
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.submission_admission import MAX_READY_SENDS
from hummingbot.strategy.strategy_v2_base import StrategyV2Base
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executor_actions import CreateExecutorAction, StopExecutorAction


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
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
async def test_one_side_reopens_against_ten_working_peers_without_flooding_the_writer(monkeypatch, side):
    state = await cold_ladder(monkeypatch, recent=False)
    controller = state.controller
    original = controller._admit_candidate
    # The opposite side opens first, e.g. while the BUY outflow limit is binding.

    def admit(connector, budget, config, **kwargs):
        if config.side != side:
            return original(connector, budget, config, **kwargs)

    monkeypatch.setattr(controller, '_admit_candidate', admit)
    for direction in (TradeType.SELL if side == TradeType.BUY else TradeType.BUY, side):
        seen = []
        for size in (4, 4, 2):
            wave = await state.run()
            assert len(wave) == size
            assert all(a.executor_config.side == direction for a in wave)
            seen.extend(a.executor_config.level_id for a in wave)
            entries = [pending(monkeypatch, state, a) for a in wave]
            assert not await state.run()
            for entry in entries:
                acknowledge(entry)
        assert seen == [f'{direction.name.lower()}_{i}' for i in range(10)]
        monkeypatch.setattr(controller, '_admit_candidate', original)
    assert not controller.spot_depth_waiting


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
        acknowledge(entry)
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
    for size in (MAX_READY_SENDS, MAX_READY_SENDS, 1):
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
async def test_one_ack_only_opens_one_slot_even_for_a_short_tail(monkeypatch, confirmed):
    state = await expired_ladder(monkeypatch, buys=1, expired=slice(1, 9))
    first = await state.run()
    entries = [pending(monkeypatch, state, action) for action in first]
    if confirmed:
        entries[0].order.current_state = OrderState.OPEN
        entries[0].order.exchange_order_id = 'venue-confirmed'
    tail = await state.run()
    assert len(tail) == int(confirmed)


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
async def test_fill_priority_survives_checkpoint_and_yields_to_new_risk_checks(monkeypatch, side):
    from test.hummingbot.strategy_v2.controllers.test_inventory_cap_lifecycle import fill

    state = await ladder(monkeypatch, buys=10 if side == TradeType.BUY else 0)
    controller = state.controller
    completed = state.levels[-1]
    order = completed.order
    assert fill(order, '821', order.amount)
    order.current_state = OrderState.FILLED
    controller.executors_info = [entry.executor.executor_info for entry in state.levels]
    monkeypatch.setattr(controller, '_entry_account_covers_fill', lambda *args: True)
    actions = controller._completed_entry_actions()
    assert [a.executor_id for a in actions] == [completed.executor.config.id]
    # Publish retirement only after checkpoint. Other missing levels are closer to mid.
    state.levels.clear()
    state.connector.in_flight_orders.clear()
    wave = await state.run()
    assert len(wave) == MAX_READY_SENDS
    effective = [a for a in wave if a.executor_config.side == side]
    assert effective[0].executor_config.level_id == completed.executor.config.level_id
    for action in wave:
        pending(monkeypatch, state, action)
    assert not await state.run()


@pytest.mark.asyncio
@pytest.mark.parametrize('reset', ['expiry', 'revocation'])
async def test_fill_priority_does_not_survive_expiry_or_session_revocation(monkeypatch, reset):
    import time

    from hummingbot.strategy_v2.utils.mm_admission import SpotRequotePacing

    state = await ladder(monkeypatch, buys=10)
    controller = state.controller
    controller._remember_spot_fill(state.levels[-1].executor.config)
    assert controller._spot_fill_priority
    state.levels.clear()
    state.connector.in_flight_orders.clear()
    if reset == 'revocation':
        controller.revoke_session()
        controller.admit_session(controller.config.mm_session_id, controller.config.mm_generation)
    else:
        now = time.monotonic_ns() + SpotRequotePacing.REPEAT_WINDOW_NS
        monkeypatch.setattr(time, 'monotonic_ns', lambda: now)
    first = await state.run()
    assert first[0].executor_config.level_id == 'buy_0'
    assert not controller._spot_fill_priority


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('case', ['covered', 'disputed_again', 'peer_unproved', 'already_retiring',
                                  'peer_cancelling', 'different_wave', 'outside_turn'])
async def test_checkpoint_during_peer_rebuild(monkeypatch, side, case):
    """The first BUY and SELL are still awaiting ACK when the fill checkpoint retires."""
    from test.hummingbot.strategy_v2.controllers.test_inventory_cap_lifecycle import fill
    from test.hummingbot.strategy_v2.controllers.test_spot_wallet_retention import use_wallet_clock

    from hummingbot.strategy_v2.utils.mm_admission import SpotRequotePacing

    state = await ladder(monkeypatch, buys=3, depth=3, full_ladder=True)
    c = state.controller
    now = state.wallet.balance_snapshot.read_started_ns + 10_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    state.connector.recent_wallet_recheck = state.wallet.recent_wallet_recheck
    completed, peer, _ = [x for x in state.levels if x.order.trade_type == side]
    order = completed.order
    assert fill(order, '821', order.amount)
    order.current_state = OrderState.FILLED
    del state.connector.in_flight_orders[order.client_order_id]
    if case == 'peer_unproved':
        peer.order.current_state = OrderState.PENDING_CANCEL
    await state.dispute(frame_offset=200)
    if case == 'already_retiring':
        completed.executor._status = RunnableStatus.SHUTTING_DOWN
    c.executors_info = [level.executor.executor_info for level in state.levels]
    stops = c.stop_quote_actions(reason='account_balance_unavailable')
    assert len(stops) == (5 if case == 'already_retiring' else 6)
    assert not c.create_actions_proposal()
    # The wallet recovers before the filled executor's checkpoint is published.
    state.connector.in_flight_orders.clear()
    state.levels[:] = [completed]
    completed.executor._status = RunnableStatus.SHUTTING_DOWN
    now += 60_000_000
    await read_wallet(state.wallet, state.stamp + 300, *state.rows)
    state.sync()
    wave = await state.run()
    assert {a.executor_config.side for a in wave} == {TradeType.BUY, TradeType.SELL}
    assert len(wave) == 2
    assert completed.executor.config.level_id not in {a.executor_config.level_id for a in wave}
    if case == 'different_wave':
        wave[0].executor_config.id = 'unrelated-entry'
    entries = [pending(monkeypatch, state, action) for action in wave]
    assert not await state.run()
    state.levels.remove(completed)
    now += SpotRequotePacing.INTERVAL_NS if case == 'outside_turn' else 95_000_000
    if case == 'disputed_again':
        await state.dispute(frame_offset=400)
    elif case == 'peer_cancelling':
        entries[0].order.current_state = OrderState.PENDING_CANCEL
    replacements = [a for a in await state.run() if isinstance(a, CreateExecutorAction)]
    if case not in ('covered', 'already_retiring'):
        assert not replacements
        return
    assert [a.executor_config.level_id for a in replacements] == [completed.executor.config.level_id], c.quote_diagnostics
    pending(monkeypatch, state, replacements[0])
    now += SpotRequotePacing.INTERVAL_NS
    assert not await state.run()


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
async def test_rebuild_gives_the_next_paced_slot_to_a_filled_level_without_bypassing_waits(monkeypatch, side):
    from hummingbot.strategy_v2.utils.mm_admission import SpotRequotePacing

    state = await ladder(monkeypatch, buys=10 if side == TradeType.BUY else 0)
    c = state.controller
    filled = state.levels[-1].executor.config
    c._remember_spot_fill(filled)
    c._requote = SpotRequotePacing()
    c._requote.withdrawn(state.levels[0].executor.config, 1)
    state.levels.clear()
    state.connector.in_flight_orders.clear()
    wave = await state.run()
    assert [a.executor_config.level_id for a in wave if a.executor_config.side == side] == [filled.level_id]
    assert not c._spot_fill_priority
    assert not await state.run()  # A priority slot still consumes the normal pacing interval.


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('when', ['before_wait', 'during_wait', 'while_queued', 'current', 'live'])
async def test_replacement_rechecks_stops_before_joining_writer(monkeypatch, side, when):
    import asyncio
    from unittest.mock import AsyncMock

    from hummingbot.cli.service import ServiceHost
    from hummingbot.core import order_submission_guard as gates
    from hummingbot.core.bot_ownership import BotOwnership

    state = await cold_ladder(monkeypatch, recent=True)
    controller = state.controller
    action = next(a for a in await state.run() if a.executor_config.side == side)
    entry = pending(monkeypatch, state, action)
    cfg = entry.executor.config
    scope = dict(id=cfg.id, controller_id=cfg.controller_id, mm_session_id=cfg.mm_session_id,
                 mm_generation=cfg.mm_generation, level_id=cfg.level_id)
    state.connector.trading_environment = 'live' if when == 'live' else 'demo'
    owner = BotOwnership(None, 'test')
    strategy = SimpleNamespace(controllers={cfg.controller_id: controller})
    host = SimpleNamespace(hb=SimpleNamespace(trading_core=SimpleNamespace(strategy=strategy)))
    owner.mm_spot_entry_denial = lambda info: ServiceHost.mm_spot_entry_denial(host, info)
    owner._track_submission_task = lambda order: None
    waiting, confirmed = asyncio.Event(), asyncio.Event()

    def rechecks(*args):
        waiting.set()
        return () if confirmed.is_set() else (confirmed,)

    async def writer(*args):
        if when == 'while_queued':
            controller._stops_requested.add(cfg.id)
            assert controller.native_entry_denial(state.connector, entry.order, cfg.level_id, scope) == 'executor_stopping'
            raise gates.MarketDataOrderWait('executor_stopping')
        return True

    owner._quote_wallet_rechecks = rechecks
    owner._admit_intent_turn = AsyncMock(side_effect=writer)
    if when == 'before_wait':
        controller._stops_requested.add(cfg.id)
    with gates.session_order_scope(cfg.mm_session_id, cfg.mm_generation, level_id=cfg.level_id, executor=scope):
        task = asyncio.create_task(owner.admit_order(state.connector, entry.order))
        try:
            if when != 'before_wait':
                await asyncio.wait_for(waiting.wait(), 1)
            if when in ('during_wait', 'live'):
                controller._stops_requested.add(cfg.id)
            confirmed.set()
            if when in ('current', 'live'):
                await task
            else:
                with pytest.raises(gates.MarketDataOrderWait, match='executor_stopping'):
                    await task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert waiting.is_set() == (when != 'before_wait')
    assert owner._admit_intent_turn.await_count == int(when in ('current', 'live', 'while_queued'))
    assert not owner.active_intents


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('filled', [False, True])
async def test_retired_fill_does_not_consume_a_writer_slot_while_awaiting_handoff(monkeypatch, side, filled):
    from test.hummingbot.strategy_v2.controllers.test_inventory_cap_lifecycle import fill

    state = await ladder(monkeypatch, buys=10 if side == TradeType.BUY else 0)
    controller = state.controller
    actions = [CreateExecutorAction(controller_id=controller.config.id, executor_config=level.executor.config)
               for level in state.levels[:2]]
    last = state.levels[-1]
    if filled:
        assert fill(last.order, '821', last.order.amount)
        last.order.current_state = OrderState.FILLED
    state.levels[:] = [last]
    state.connector.in_flight_orders.clear()
    controller.executors_info = [last.executor.executor_info]
    assert controller.executors_info[0].is_active
    controller._spot_depth_limit = 2
    # The executor still owns its level. Only an explicit fill report can
    # release pacing capacity for other levels after the tracker retires.
    ready = controller._stage_spot_depth(state.connector, actions)
    assert len(ready) == (2 if filled else 1)
