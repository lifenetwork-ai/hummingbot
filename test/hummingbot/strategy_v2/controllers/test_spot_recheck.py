"""Replay the gaps between public depth, the order tracker and a signed Spot read."""
import asyncio
from decimal import Decimal
from test.hummingbot.cli.test_mm_service import setup_host
from test.hummingbot.connector.test_okx_account_observations import read_wallet
from test.hummingbot.strategy_v2.controllers.test_quote_guard import book, ready_guard
from test.hummingbot.strategy_v2.controllers.test_spot_wallet_evidence import acknowledged_book, timed_wallet
from test.hummingbot.strategy_v2.controllers.test_spot_wallet_retention import pending_wallet_order, use_wallet_clock
from types import SimpleNamespace

import pytest

from hummingbot.connector.exchange.okx.okx_api_order_book_data_source import OkxSpotOrderBook
from hummingbot.core.data_type.order_book_message import OrderBookMessage, OrderBookMessageType
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee
from hummingbot.strategy_v2.models.executor_actions import StopExecutorAction
from hummingbot.strategy_v2.utils.mm_spread import SpreadPolicy, SpreadPolicyConfig


@pytest.mark.asyncio
@pytest.mark.parametrize('blocker', ['fill', 'dispute'])
async def test_prefetch_rearms_after_urgent_read_without_renewing_the_snapshot(monkeypatch, blocker):
    state, clock, _ = await timed_wallet(monkeypatch, [100] * 5)
    wallet = state.wallet
    poll = wallet._poll_notifier
    start = wallet.balance_snapshot.read_started_ns
    clock[0] = start + 579_000_000
    if blocker == 'fill':
        wallet._fill_confirmation_pending = True
    else:
        wallet.balance_faults['USDT'] = object()
    assert wallet.prefetch_quote_wallet('BTC-USDT') == pytest.approx(.05)
    assert not poll.is_set() and not poll.refresh.is_set()
    # The urgent path can complete without replacing the signed snapshot.
    clock[0] += 50_000_000
    wallet._fill_confirmation_pending = False
    wallet.balance_faults.clear()
    wallet.prefetch_quote_wallet('BTC-USDT')
    assert poll.is_set() and poll.wallet_refresh and not poll.full_poll
    assert wallet.balance_snapshot.read_started_ns == start
    clock[0] = start + 1_000_000_000
    wallet._fill_confirmation_pending = True
    assert wallet.prefetch_quote_wallet('BTC-USDT') is None


def bind_active_entries(state, index):
    c = state.controller
    level = state.levels[index]
    owner = level.orchestrator
    owner.active_executors[c.config.id] = [x.executor for x in state.levels]
    c.bind_spot_entries(lambda ids: owner.spot_entries(c.config.id, ids),
                        lambda entries: owner.spot_retention_entries(c.config.id, entries))
    return c, level, owner


@pytest.mark.asyncio
@pytest.mark.parametrize('index', [0, -1])
@pytest.mark.parametrize('case', ['ack', 'wrong_scope', 'archived', 'lost_ack', 'duplicate_level'])
async def test_retention_reconciles_new_ack_before_executor_report(monkeypatch, index, case):
    state, _ = await acknowledged_book(monkeypatch, full_ladder=True)
    c, level, owner = bind_active_entries(state, index)
    await state.dispute(frame_offset=200)
    c.update_reference()
    assert c.spot_quote_retention().keep == {x.executor.config.id for x in state.levels}
    c.executors_info = [x.executor.executor_info for x in state.levels if x is not level]
    if case == 'wrong_scope':
        level.order._local_quote_scope = (('session', 2), c.config.id, level.executor.config.id, level.executor.config.level_id)
    elif case == 'archived':
        owner.active_executors[c.config.id].remove(level.executor)
    elif case == 'lost_ack':
        del level.order._spot_wallet_ack
    elif case == 'duplicate_level':
        level.executor.config.level_id = state.levels[1 if index == 0 else -2].executor.config.level_id
        level.order._local_quote_scope = (('session', 3), c.config.id, level.executor.config.id, level.executor.config.level_id)
    plan = c.spot_quote_retention()
    if case == 'ack':
        assert plan is not None, c.processed_data
        assert plan.keep == {x.executor.config.id for x in state.levels}
        assert len(c.executors_info) == 19
        assert c.create_actions_proposal() == []
    else:
        assert plan is None
    assert not c.processed_data['ready']


@pytest.mark.asyncio
@pytest.mark.parametrize('index', [0, -1], ids=['buy', 'sell'])
@pytest.mark.parametrize('case', ['before_send', 'awaiting_ack', 'missing_task', 'retry', 'wrong_scope', 'filled', 'stale_ack'])
async def test_unpublished_first_attempt_requires_exact_task_to_preserve_funded_peers(monkeypatch, index, case):
    state, guard = await acknowledged_book(monkeypatch, full_ladder=True)
    controller, level, _ = bind_active_entries(state, index)
    order = pending_wallet_order(state, guard, index, local=case != 'awaiting_ack')
    if case != 'stale_ack':
        del order._spot_wallet_ack
    if case == 'missing_task':
        guard.owner._submission_order_tasks.clear()
    elif case == 'retry':
        level.executor._failed_orders.append(level.executor._open_order)
    elif case == 'wrong_scope':
        guard.owner.intent_scopes[order.client_order_id] = ('session', 2)
    elif case == 'filled':
        order.executed_amount_base = Decimal('.01')
    await state.dispute(frame_offset=200)
    controller.update_reference()
    published = [x.executor.executor_info for x in state.levels if x is not level]
    controller.executors_info = published
    before = guard.projection.status()
    plan = controller.spot_quote_retention()
    if case in ('before_send', 'awaiting_ack'):
        assert plan and {x.id for x in published} <= plan.keep, controller.processed_data
        # Exactly the same checks as after first publication. Never
        # turn a transport into a resting ACK or authorize a new send.
        controller.executors_info = [*published, level.executor.executor_info]
        assert controller.spot_quote_retention().keep == plan.keep
        controller.executors_info = published
        assert plan.stages[level.executor.config.id] == case
    else:
        assert not plan or not plan.keep
    assert guard.projection.status() == before
    assert not controller.create_actions_proposal()
    assert controller.executors_info is published


async def depth_ladder(monkeypatch):
    state, guard = await acknowledged_book(monkeypatch, full_ladder=True)
    c, wallet = state.controller, state.wallet
    c._quote_guard = ready_guard()
    c.config.quote_guards = c._quote_guard.config
    clock = [wallet.balance_snapshot.read_started_ns + 1_000_000]
    use_wallet_clock(monkeypatch, lambda: clock[0])
    for level in state.levels:
        level.order.last_update_timestamp = 999
    with monkeypatch.context() as patch:
        patch.setattr(guard.owner, 'connectors', {'okx': wallet})
        await read_wallet(wallet, state.stamp + 110, *state.rows)
    state.sync()
    assert wallet.balance_snapshot.spot_book
    state.guard = guard
    clock[0] += 100_000_000
    c.market_data_provider.get_order_book.side_effect = None
    c.market_data_provider.get_order_book.return_value = book(bids=((99.95, 20),), asks=((100.05, 20),))
    assert not await state.run()
    assert c.processed_data['ready']
    return state, clock


def market_at(stamp, bid, ask):
    market = OkxSpotOrderBook()
    levels = dict(trading_pair='BTC-USDT', update_id=int(stamp), bids=[(bid, 20)], asks=[(ask, 20)])
    market.restore_from_snapshot_and_diffs(OrderBookMessage(OrderBookMessageType.SNAPSHOT, levels, stamp), [])
    return market


@pytest.mark.asyncio
@pytest.mark.parametrize('missing', ['bid', 'ask', 'deficit'])
async def test_one_depth_mismatch_blocks_sends_until_two_new_books_without_cancel_churn(monkeypatch, caplog, missing):
    state, clock = await depth_ladder(monkeypatch)
    caplog.set_level('INFO')
    c = state.controller
    bids = [(99.85 if missing == 'bid' else 99.95, 20)]
    asks = [(100.05 if missing == 'bid' else 100.15, 20)]
    if missing == 'deficit':
        asks.insert(0, (100.1, .09))
    c.market_data_provider.get_order_book.return_value = book(bids=bids, asks=asks)
    assert await state.run() == []
    assert c.processed_data['quote_guard']['detail'] == 'inconsistent_own_depth'
    assert not c.processed_data['ready'] and not c.create_actions_proposal()
    assert c.prepare_entry_order(state.levels[0].executor.config) is None
    for n in (1, 1, 2):
        clock[0] += 50_000_000
        stamp = 1000 + n / 20
        c.market_data_provider.time.return_value = stamp
        c.market_data_provider.get_order_book.return_value = market_at(stamp, 99.95, 100.05)
        assert not await state.run()
        assert c.processed_data['ready'] is (n == 2)
    logged, = [r for r in caplog.records if getattr(r, 'event', None) == 'mm_spot_resting_depth']
    assert logged.wallet_retained_buy_peers == logged.wallet_retained_sell_peers == 10


@pytest.mark.asyncio
async def test_depth_wait_rechecks_maker_fees_and_never_extends_book_freshness(monkeypatch):
    state, clock = await depth_ladder(monkeypatch)
    c = state.controller
    c.config.spread_policy = SpreadPolicyConfig(fee_floor=True)
    c._spread_policy = SpreadPolicy(c.config.spread_policy)
    state.connector.get_fee.return_value = AddedToCostTradeFee(percent=Decimal('.0001'))
    c.market_data_provider.time.return_value = 1000.177
    c.market_data_provider.get_order_book.return_value = market_at(1000, 99.95, 100.15)
    assert not await state.run()
    assert c._quote_retention_deadline_ns - clock[0] == pytest.approx(73_000_000, abs=1)
    state.connector.get_fee.return_value = AddedToCostTradeFee(percent=Decimal('.02'))
    assert len(await state.run()) == 20


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'deadline', 'lost_ack', 'cap', 'stop', 'stale', 'multi', 'crossed', 'wrong_market',
    'dispute', 'no_reservation', 'no_fee', 'pending_fill', 'other_owner', 'old_book', 'different_tick',
    'outside_band', 'replaced_book', 'expired_cash',
])
async def test_depth_recheck_fails_closed(monkeypatch, case):
    state, clock = await depth_ladder(monkeypatch)
    c = state.controller
    c.market_data_provider.get_order_book.return_value = book(bids=[(99.95, 20)], asks=[(100.15, 20)])
    assert not await state.run()
    clock[0] += 90_000_000
    assert not await state.run()
    if case == 'deadline':
        clock[0] += 160_000_000
    elif case == 'lost_ack':
        del state.levels[1].order._spot_wallet_ack
    elif case == 'cap':
        c.config.max_base_inventory = Decimal('1000')
    elif case == 'stop':
        c.revoke_session()
    elif case == 'stale':
        c.market_data_provider.get_order_book.return_value = book(timestamp=970)
    elif case == 'multi':
        c.market_data_provider.get_order_book.return_value = book(bids=[(99.85, 20)], asks=[(100.15, 20)])
    elif case == 'crossed':
        c.market_data_provider.get_order_book.return_value = book(bids=[(100.12, 20)], asks=[(100.15, 20)])
    elif case == 'wrong_market':
        c.market_data_provider.connectors['okx_perpetual'] = object()
    elif case == 'dispute':
        await state.dispute(frame_offset=200)
    elif case == 'no_reservation':
        state.guard.projection.reservations.pop(state.levels[0].order.client_order_id)
    elif case == 'no_fee':
        del state.levels[-1].order._cash_sell_reserved_base
    elif case == 'pending_fill':
        state.connector._fill_confirmation_pending = True
    elif case == 'other_owner':
        state.guard.owner.generation += 1
    elif case == 'old_book':
        c.market_data_provider.time.return_value = 1000.8
    elif case == 'different_tick':
        c.market_data_provider.get_order_book.return_value = book(bids=[(99.85, 20)], asks=[(100.05, 20)])
    elif case == 'outside_band':
        c._life_anchor = Decimal('110')
    elif case == 'replaced_book':
        state.wallet._order_tracker.stop_tracking_order(state.levels[0].order.client_order_id)
    elif case == 'expired_cash':
        state.connector._last_confirmation_requested_ns = clock[0]
    actions = await state.run()
    assert len(actions) == 20 and all(isinstance(a, StopExecutorAction) for a in actions)
    assert not c.processed_data['ready']


@pytest.mark.asyncio
async def test_depth_hold_never_sleeps_past_the_original_signed_read(monkeypatch):
    state, clock = await depth_ladder(monkeypatch)
    c = state.controller
    clock[0] = state.wallet.balance_snapshot.read_started_ns + 970_000_000
    c.market_data_provider.get_order_book.return_value = market_at(1000, 99.95, 100.15)
    assert not await state.run()
    waits = []

    async def capture(coro, timeout):
        coro.close()
        waits.append(timeout)

    monkeypatch.setattr(asyncio, 'wait_for', capture)
    await c._wait_for_control_tick()
    assert waits == [pytest.approx(.03)]
    clock[0] += 30_000_000
    assert len(await state.run()) == 20


@pytest.mark.asyncio
async def test_service_cannot_admit_or_extend_a_depth_recheck(monkeypatch):
    host, _, _ = await setup_host()
    state, clock = await depth_ladder(monkeypatch)
    c = state.controller
    host.mm_session = SimpleNamespace(id='session', generation=3, status='running',
                                      request=SimpleNamespace(market_mode='spot'),
                                      catalogue=SimpleNamespace(drawdown_policy=lambda: None))
    c.market_data_provider.get_order_book.return_value = book(bids=[(99.95, 20)], asks=[(100.15, 20)])
    assert not host.mm_runtime_ready(controllers=[c])
    await host._withdraw_unverified_quotes([c], halted=False)
    assert c.session_admitted and c.actions_queue.empty()
    assert not host.mm_runtime_ready(controllers=[c], opening=True)
    clock[0] += 250_000_000
    await host._withdraw_unverified_quotes([c], halted=False)
    assert not c.session_admitted
    assert len(c.actions_queue.get_nowait()) == 20


@pytest.mark.asyncio
@pytest.mark.parametrize('index', [0, -1])
@pytest.mark.parametrize('case', ['deadline', 'lost_ack', 'foreign_scope', 'lookup_error'])
async def test_depth_withdrawal_covers_first_attempts_ahead_of_the_report(monkeypatch, index, case):
    state, clock = await depth_ladder(monkeypatch)
    c, level, owner = bind_active_entries(state, index)
    c.executors_info = [x.executor.executor_info for x in state.levels if x is not level]
    c.market_data_provider.get_order_book.return_value = market_at(1000, 99.95, 100.15)
    await c.control_task()
    assert c.actions_queue.empty()
    expected = {x.executor.config.id for x in state.levels}
    if case == 'lookup_error':
        def unavailable(*args):
            raise RuntimeError('report unavailable')

        monkeypatch.setattr(owner, 'spot_entries', unavailable)
        expected.remove(level.executor.config.id)
    elif case == 'deadline':
        clock[0] += 250_000_000
    elif case == 'lost_ack':
        del level.order._spot_wallet_ack
    else:
        level.order._local_quote_scope = (('session', 2), c.config.id, level.executor.config.id, level.executor.config.level_id)
        expected.remove(level.executor.config.id)
    await c.control_task()
    actions = c.actions_queue.get_nowait()
    assert {a.executor_id for a in actions if isinstance(a, StopExecutorAction)} == expected
    assert len(c.executors_info) == 19
    await c.control_task()
    assert c.actions_queue.empty()
