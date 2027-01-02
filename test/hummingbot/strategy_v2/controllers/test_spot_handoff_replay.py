"""Deterministic Spot event interleavings. Counts are per replay, not live latency."""
from copy import copy
from decimal import Decimal
from test.hummingbot.strategy_v2.controllers.test_inventory_cap_lifecycle import seed_lifecycle
from test.hummingbot.strategy_v2.controllers.test_maker_ladder_retries import ladder as maker_ladder, prepare
from test.hummingbot.strategy_v2.controllers.test_spot_wallet_retention import (
    acknowledge_ladder,
    committed_buy_guard,
    ladder,
    use_wallet_clock,
    wallet_mark_with_fills,
)
from types import SimpleNamespace

import pytest

from hummingbot.connector import okx_account_poll, okx_order_status
from hummingbot.connector.exchange.okx.okx_api_order_book_data_source import OkxSpotOrderBook
from hummingbot.core.data_type.common import PriceType, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.okx_fill_proof import order_evidence
from hummingbot.core.order_submission_guard import acknowledged_spot_peer, spot_wallet_ack_key

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize('index', [0, 10])
@pytest.mark.parametrize('case', ['archive', 'retry', 'late_fill', 'missing', 'changed_venue', 'changed_scope', 'copy', 'expired', 'resident_veto'])
async def test_pre_cancel_report_overtaken_by_archive(monkeypatch, index, case):
    state = await ladder(monkeypatch, buys=10, full_ladder=True, skew=True)
    c, connector = state.controller, state.connector
    level = state.levels[index]
    actor, order, owner = level.executor, level.order, level.orchestrator
    entry = actor.config
    owner.active_executors[c.config.id] = [x.executor for x in state.levels]
    c.bind_spot_entries(lambda ids: owner.spot_entries(c.config.id, ids),
                        lambda entries: owner.spot_retention_entries(c.config.id, entries))
    order._local_quote_scope = (('session', 3), c.config.id, entry.id, entry.level_id)
    c.executors_info = [x.executor.executor_info for x in state.levels]
    assert c.executors_info[index].custom_info['order_ids'] == [order.client_order_id]
    actor.early_stop(keep_position=True)
    del connector.in_flight_orders[order.client_order_id]
    order.current_state = OrderState.CANCELED
    order._managed_terminal_proved = True
    evidence = order_evidence(order)
    evidence.observe(dict(ordId=order.exchange_order_id, uTime=str(state.stamp + 150)), OrderState.CANCELED, Decimal(0))
    connector._order_tracker.fetch_cached_order.side_effect = lambda key: (
        order if key == order.client_order_id and case != 'missing' else None)
    connector._settled_cache_entry.side_effect = lambda item: okx_account_poll.OKXAccountPolling._settled_cache_entry(
        connector, item)
    actor.process_order_canceled_event(0, connector, SimpleNamespace(order_id=order.client_order_id))
    await actor.control_task()
    assert actor.is_closed
    if case == 'retry':
        actor._current_retries = 1
    if case == 'expired':
        use_wallet_clock(monkeypatch, lambda: state.wallet.balance_snapshot.read_started_ns - 200_000_000)
    owner._retire_archived_executors(c.config.id, (actor,))
    if case == 'copy':
        order = copy(order)
    elif case == 'resident_veto':
        actor._current_retries = 1
        owner.active_executors[c.config.id].append(actor)
    if case == 'late_fill':
        evidence.minimum = Decimal('.01')
    elif case == 'changed_venue':
        order.exchange_order_id = 'other'
    elif case == 'changed_scope':
        order._local_quote_scope = (('session', 4), c.config.id, entry.id, entry.level_id)
    now = state.wallet.balance_snapshot.read_started_ns + 100_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    await state.dispute(frame_offset=200, availBal='998', availEq='998', frozenBal='2')
    plan = c.spot_quote_retention()
    keep = plan.keep if plan else set()
    expected = {x.executor.config.id for x in state.levels if x is not level} if case == 'archive' else set()
    assert keep == expected, (len(keep), c.processed_data.get('retention_detail'))
    assert not c.create_actions_proposal()


@pytest.mark.parametrize('case', ['unsent', 'missing_ack', 'unknown_sent_fee', 'unmatched', 'expired', 'stale_only', 'bad_fee'])
async def test_sell_fill_during_new_sell_preparation(monkeypatch, case):
    state, guard, _, now, _, _ = await wallet_mark_with_fills(
        monkeypatch, TradeType.SELL, 'mixed', buys=10, full_ladder=True)
    c = state.controller
    acknowledge_ladder(state, guard)
    level = state.levels[-1]
    level.executor._open_order = None
    if case != 'unmatched':
        del state.connector.in_flight_orders[level.order.client_order_id]
    if case == 'stale_only':
        c._spot_entries = None
    elif case == 'bad_fee':
        state.connector.get_fee.side_effect = ValueError('no fee evidence')
    if case == 'unknown_sent_fee':
        del state.levels[-2].order._cash_sell_reserved_base
    if case == 'missing_ack':
        del state.levels[0].order._spot_wallet_ack
    if case == 'expired':
        use_wallet_clock(monkeypatch, lambda: now + 1_000_000_000)
    c.executors_info = [x.executor.executor_info for x in state.levels]
    assert c.executors_info[-1].custom_info['entry_not_submitted']
    before = guard.projection.status()
    plan = c.spot_quote_retention()
    keep = plan.keep if plan else set()
    expected = set()
    if case in ('unsent', 'missing_ack'):
        expected = {x.executor.config.id for x in state.levels[:-1] if not x.order.order_fills and getattr(x.order, '_spot_wallet_ack', None)}
    assert keep == expected, (len(keep), c.processed_data.get('retention_detail'))
    assert guard.projection.status() == before
    assert not c.create_actions_proposal()


@pytest.mark.parametrize('side,kind', [(TradeType.BUY, PriceType.BestBid), (TradeType.SELL, PriceType.BestAsk)])
@pytest.mark.parametrize('case', ['spare', 'tight', 'cancel', 'wrong_ack', 'queued', 'rejected', 'stop', 'quarantine', 'recheck'])
async def test_rolling_collision_replay(monkeypatch, side, kind, case):
    tick = Decimal('.0001' if case == 'tight' else '.00001')
    state, books = await maker_ladder(monkeypatch, side, tick=str(tick))
    c, connector = state.controller, state.connector
    inner, outer = [prepare(c, side, i) for i in (0, 1)]
    peer = seed_lifecycle(monkeypatch, c, outer)
    connector.name = 'okx'
    connector.in_flight_orders = {peer.order.client_order_id: peer.order}
    c.executors_info = [peer.executor.executor_info]
    state.levels = [peer]
    owner = committed_buy_guard(state, monkeypatch).owner
    scope = ('session', 1)
    owner.owner_uuid, owner.generation, owner.mm_wallet_scope = 'owner', 7, scope
    owner.automatic_recovery.quarantined = set()
    order = peer.order
    owner.intent_scopes[order.client_order_id] = scope
    order._managed_recovery_order = True
    order._local_quote_scope = (scope, c.config.id, outer.id, outer.level_id)
    order._spot_wallet_ack = spot_wallet_ack_key(owner, order)
    assert acknowledged_spot_peer(connector, order, outer, scope)
    books[kind] = outer.entry_price
    spare = outer.entry_price + (tick if side == TradeType.SELL else -tick)
    if case == 'rejected':
        okx_order_status.remember_rejected_price(connector, order.trading_pair, side, spare)
    elif case == 'stop':
        c._stops_requested.add(outer.id)
    elif case == 'quarantine':
        owner.automatic_recovery.quarantined.add(order.client_order_id)
    elif case == 'wrong_ack':
        order._spot_wallet_ack = None
    elif case == 'cancel':
        order.current_state = OrderState.PENDING_CANCEL
    elif case == 'queued':
        c._reduction_queued['queued'] = outer.model_copy(update={'entry_price': spare})
    proposal = c.get_executor_config(inner.level_id, *c.get_price_and_amount(inner.level_id))
    if case == 'recheck':
        assert proposal and proposal.entry_price == spare
        order.current_state = OrderState.PENDING_CANCEL
        assert c.prepare_entry_order(proposal) is None
        return
    fresh = c.prepare_entry_order(inner)
    if case == 'spare':
        assert fresh and proposal and fresh.entry_price == proposal.entry_price == spare
        assert fresh.amount <= inner.amount and fresh.amount * spare <= inner.amount * inner.entry_price
        levels = {action.executor_config.level_id: action.executor_config.entry_price for action in c.create_actions_proposal()}
        assert levels.get(inner.level_id) == spare, c.quote_diagnostics
        assert len({price for level, price in levels.items() if level.startswith(side.name.lower())}) == sum(
            level.startswith(side.name.lower()) for level in levels)
        assert order.price == outer.entry_price
        assert c.entry_tick_occupied(connector, inner.level_id, side, order.price)
        assert not c.entry_tick_occupied(connector, inner.level_id, side, spare)
        c._reduction_queued['queued'] = outer.model_copy(update={'entry_price': spare})
        assert c.entry_tick_occupied(connector, inner.level_id, side, spare)
    else:
        assert proposal is None and fresh is None


@pytest.mark.parametrize('arrival', ['before', 'during', 'burst'])
async def test_depth_wake_for_occupied_tick(monkeypatch, arrival):
    state, books = await maker_ladder(monkeypatch, TradeType.BUY)
    c = state.controller
    inner, outer = [prepare(c, TradeType.BUY, i) for i in (0, 1)]
    peer = seed_lifecycle(monkeypatch, c, outer)
    state.connector.in_flight_orders = {peer.order.client_order_id: peer.order}
    c.executors_info = [peer.executor.executor_info]
    books[PriceType.BestBid] = outer.entry_price
    book = OkxSpotOrderBook()
    book._publish_timestamp(1000.)
    c.market_data_provider.get_order_book.return_value = book
    c.market_data_provider.get_order_book.side_effect = None
    c._executor_progress.clear()
    assert c.get_executor_config(inner.level_id, *c.get_price_and_amount(inner.level_id)) is None
    books[PriceType.BestBid] = inner.entry_price
    clock = 1000.
    if arrival == 'before':
        book._publish_timestamp(1000.01)

    async def observe(delay):
        if arrival != 'before':
            book._publish_timestamp(1000.)
            assert not c._executor_progress.is_set()
            book._publish_timestamp(1000.01)
        # Virtual clock: the book moves 10 ms into the idle interval.
        elapsed = min(delay, .01) if c._executor_progress.is_set() else delay
        assert elapsed == .01

    monkeypatch.setattr(c, '_wait_for_quote_progress', observe)
    with monkeypatch.context() as patch:
        patch.setattr('controllers.market_making.life_mm.time', SimpleNamespace(monotonic=lambda: clock))
        await c._wait_for_control_tick()
    assert not book._depth_waiters
    fresh = c.get_executor_config(inner.level_id, *c.get_price_and_amount(inner.level_id))
    assert fresh.entry_price == inner.entry_price
    c._executor_progress.clear()
    book._publish_timestamp(1000.02)
    assert not c._executor_progress.is_set()

    if arrival == 'burst':
        # Another occupied price during the coalescing interval should
        # neither hot-loop nor lose an entire periodic turn.
        books[PriceType.BestBid] = outer.entry_price
        assert c.get_executor_config(inner.level_id, *c.get_price_and_amount(inner.level_id)) is None
        clock += .02

        async def bounded(delay):
            book._publish_timestamp(1000.03)
            assert not c._executor_progress.is_set()
            assert delay == pytest.approx(c.OWN_DEPTH_RECHECK_INTERVAL - .02)

        monkeypatch.setattr(c, '_wait_for_quote_progress', bounded)
        monkeypatch.setattr('controllers.market_making.life_mm.time', SimpleNamespace(monotonic=lambda: clock))
        await c._wait_for_control_tick()
