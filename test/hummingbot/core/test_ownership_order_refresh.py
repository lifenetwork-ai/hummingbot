"""Terminal readback stays bounded, complete and cancellation-safe per order."""
import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.okx_order_status import OKXOrderNotFoundError
from hummingbot.core.bot_ownership import PROFILE_HANDOFF_ORDER_PROOF_CONCURRENCY, BotOwnership
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, OrderUpdate


def fixture_orders(count):
    orders = [SimpleNamespace(client_order_id=str(i), update_exchange_order_id=Mock()) for i in range(count)]
    tracker = SimpleNamespace(process_trade_update=Mock(), process_order_update=AsyncMock())
    return orders, SimpleNamespace(_order_tracker=tracker)


@pytest.mark.asyncio
async def test_rate_limited_connector_leaves_read_slots_free_for_its_peer():
    count = PROFILE_HANDOFF_ORDER_PROOF_CONCURRENCY
    orders, spot = fixture_orders(count)
    other_orders, perpetual = fixture_orders(1)
    limiter = asyncio.Semaphore(count)
    rate_limited, retries_started = asyncio.Event(), asyncio.Event()
    attempts = set()

    async def spot_status(order):
        if order.client_order_id not in attempts:
            attempts.add(order.client_order_id)
            if len(attempts) == count:
                rate_limited.set()
            error = OSError('HTTP status is 429. rate limited')
            error.headers = {'Retry-After': '1'}
            raise error
        retries_started.set()
        return SimpleNamespace(exchange_order_id='spot')

    spot._request_order_status = AsyncMock(side_effect=spot_status)
    spot._all_trade_updates_for_order = AsyncMock(return_value=[])
    perpetual._request_order_status = AsyncMock(return_value=SimpleNamespace(exchange_order_id='perpetual'))
    perpetual._all_trade_updates_for_order = AsyncMock(return_value=[])
    deadline = asyncio.get_running_loop().time() + 5
    first = asyncio.create_task(BotOwnership._refresh_orders(
        spot, orders, limiter=limiter, worker_limit=count, retry_deadline=deadline))
    try:
        await asyncio.wait_for(rate_limited.wait(), 2)
        await asyncio.wait_for(BotOwnership._refresh_orders(
            perpetual, other_orders, limiter=limiter, retry_deadline=deadline), .7)
        assert not retries_started.is_set()
        perpetual._order_tracker.process_order_update.assert_awaited_once()
        await asyncio.wait_for(first, 3)
    finally:
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)


@pytest.mark.asyncio
async def test_retry_after_must_fit_the_individual_read_timeout():
    orders, connector = fixture_orders(1)
    error = OSError('HTTP status is 429. rate limited')
    error.headers = {'Retry-After': '6'}
    connector._request_order_status = AsyncMock(side_effect=error)
    connector._all_trade_updates_for_order = AsyncMock(return_value=[])
    deadline = asyncio.get_running_loop().time() + 8
    with pytest.raises(OSError) as caught:
        await asyncio.wait_for(BotOwnership._refresh_orders(connector, orders, retry_deadline=deadline), 1)
    assert caught.value is error
    connector._request_order_status.assert_awaited_once()
    connector._all_trade_updates_for_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_slow_terminal_reads_make_progress_without_exceeding_three_requests():
    orders, connector = fixture_orders(15)
    release, three_entered = asyncio.Event(), asyncio.Event()
    active = peak = 0

    async def status(order):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if active == 3:
            three_entered.set()
        try:
            await release.wait()
            return SimpleNamespace(exchange_order_id='venue-' + order.client_order_id)
        finally:
            active -= 1

    connector._request_order_status = AsyncMock(side_effect=status)
    connector._all_trade_updates_for_order = AsyncMock(return_value=[])
    task = asyncio.create_task(BotOwnership._refresh_orders(connector, orders))
    try:
        await asyncio.wait_for(three_entered.wait(), 0.5)
        release.set()
        await task
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert peak == 3
    assert connector._request_order_status.await_count == 15
    assert connector._all_trade_updates_for_order.await_count == 15
    assert connector._order_tracker.process_order_update.await_count == 15
    for order in orders:
        order.update_exchange_order_id.assert_called_once_with('venue-' + order.client_order_id)


@pytest.mark.asyncio
async def test_failed_read_cancels_and_drains_siblings_before_raising():
    orders, connector = fixture_orders(3)
    entered, release = asyncio.Event(), asyncio.Event()
    active = 0

    async def status(order):
        nonlocal active
        active += 1
        if active == 3:
            entered.set()
        try:
            await entered.wait()
            if order.client_order_id == '0':
                raise OSError('terminal read unavailable')
            await release.wait()
        finally:
            active -= 1

    connector._request_order_status = AsyncMock(side_effect=status)
    connector._all_trade_updates_for_order = AsyncMock(return_value=[])
    with pytest.raises(OSError, match='terminal read unavailable'):
        await asyncio.wait_for(BotOwnership._refresh_orders(connector, orders), 1)
    assert active == 0
    connector._order_tracker.process_order_update.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancelled_read_drains_requests_before_returning_control():
    orders, connector = fixture_orders(3)
    entered = asyncio.Event()
    active = 0

    async def status(order):
        nonlocal active
        active += 1
        if active == 3:
            entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            active -= 1

    connector._request_order_status = AsyncMock(side_effect=status)
    connector._all_trade_updates_for_order = AsyncMock(return_value=[])
    task = asyncio.create_task(BotOwnership._refresh_orders(connector, orders))
    try:
        await asyncio.wait_for(entered.wait(), 0.5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert active == 0
    connector._order_tracker.process_order_update.assert_not_awaited()


@pytest.mark.asyncio
async def test_each_fill_is_applied_before_its_terminal_order_update():
    orders, connector = fixture_orders(3)
    trace = []

    async def status(order):
        trace.append(('status', order.client_order_id))
        return SimpleNamespace(exchange_order_id='venue-' + order.client_order_id)

    async def fills(order):
        trace.append(('fills', order.client_order_id))
        return [order.client_order_id]

    async def terminal(row):
        trace.append(('terminal', row.exchange_order_id.removeprefix('venue-')))

    connector._request_order_status = AsyncMock(side_effect=status)
    connector._all_trade_updates_for_order = AsyncMock(side_effect=fills)
    connector._order_tracker.process_trade_update.side_effect = lambda trade: trace.append(('trade', trade))
    connector._order_tracker.process_order_update.side_effect = terminal
    await BotOwnership._refresh_orders(connector, orders)
    for order in orders:
        assert [stage for stage, identity in trace if identity == order.client_order_id] == ['status', 'fills', 'trade', 'terminal']


@pytest.mark.asyncio
async def test_empty_readback_has_no_requests():
    _, connector = fixture_orders(0)
    connector._request_order_status = AsyncMock()
    connector._all_trade_updates_for_order = AsyncMock()
    await BotOwnership._refresh_orders(connector, [])
    connector._request_order_status.assert_not_awaited()


@pytest.mark.asyncio
async def test_shutdown_local_rejection_is_rechecked_after_waiting_for_a_read_slot():
    orders, connector = fixture_orders(1)
    proven = set()
    limiter = asyncio.Semaphore(0)
    connector._request_order_status = AsyncMock()
    connector._all_trade_updates_for_order = AsyncMock()
    task = asyncio.create_task(BotOwnership._refresh_orders(
        connector, orders, limiter=limiter, local_rejection=lambda order: order.client_order_id in proven))
    await asyncio.sleep(0)
    proven.add(orders[0].client_order_id)
    limiter.release()
    await asyncio.wait_for(task, 1)
    connector._request_order_status.assert_not_awaited()
    connector._all_trade_updates_for_order.assert_not_awaited()
    connector._order_tracker.process_order_update.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('confirmed_unsent', [True, False])
async def test_waiting_for_local_rejections_leaves_rest_slots_free(confirmed_unsent):
    count = PROFILE_HANDOFF_ORDER_PROOF_CONCURRENCY
    orders, connector = fixture_orders(count)
    other_orders, other_connector = fixture_orders(1)
    limiter = asyncio.Semaphore(count)
    waiting, release = asyncio.Event(), asyncio.Event()
    waiters = set()
    connector._request_order_status = AsyncMock(side_effect=OKXOrderNotFoundError('order not found'))
    connector._all_trade_updates_for_order = AsyncMock(return_value=[])
    other_connector._request_order_status = AsyncMock(return_value=SimpleNamespace(exchange_order_id='venue-order'))
    other_connector._all_trade_updates_for_order = AsyncMock(return_value=[])

    async def wait_for_rejection(order):
        waiters.add(order.client_order_id)
        if len(waiters) == count:
            waiting.set()
        await release.wait()
        return confirmed_unsent

    first = asyncio.create_task(BotOwnership._refresh_orders(
        connector, orders, limiter=limiter, worker_limit=count, wait_for_local_rejection=wait_for_rejection))
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        await asyncio.wait_for(BotOwnership._refresh_orders(other_connector, other_orders, limiter=limiter), 2)
        assert not first.done()
    finally:
        release.set()
        outcome, = await asyncio.gather(first, return_exceptions=True)
    if confirmed_unsent:
        assert outcome is None
    else:
        assert isinstance(outcome, OKXOrderNotFoundError)
    connector._all_trade_updates_for_order.assert_not_awaited()
    other_connector._order_tracker.process_order_update.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('paused_write', ['fill', 'terminal', 'cleanup_fill'])
async def test_recorder_wait_leaves_rest_slot_free(monkeypatch, paused_write):
    orders, connector = fixture_orders(1)
    other_orders, other_connector = fixture_orders(1)
    order = InFlightOrder(client_order_id='order', trading_pair='BTC-USDT', order_type=OrderType.LIMIT,
                          trade_type=TradeType.BUY, amount=Decimal('1'), creation_timestamp=1700000000,
                          price=Decimal('100'), initial_state=OrderState.OPEN)
    orders[0] = order
    limiter = asyncio.Semaphore(1)
    entered, release = asyncio.Event(), asyncio.Event()
    state = OrderState.OPEN if paused_write == 'fill' else OrderState.CANCELED
    status = OrderUpdate('BTC-USDT', 1700000001, state, order.client_order_id, 'venue-order')
    other_status = OrderUpdate('BTC-USDT', 1700000001, OrderState.OPEN, other_orders[0].client_order_id, 'other-venue-order')
    fill = SimpleNamespace(trade_id='fill')
    cleanup = paused_write == 'cleanup_fill'
    recorder = SimpleNamespace(cleanup_operation_id='cleanup' if cleanup else None)
    monkeypatch.setattr(MarketsRecorder, 'service_recorder_for', lambda market: recorder if market is connector else None)
    connector._request_order_status = AsyncMock(return_value=status)
    connector._all_trade_updates_for_order = AsyncMock(return_value=[fill])
    connector._order_tracker.apply_trade_updates = AsyncMock(return_value=True)
    other_connector._request_order_status = AsyncMock(return_value=other_status)
    other_connector._all_trade_updates_for_order = AsyncMock(return_value=[])

    async def pages(order, *, strict):
        assert strict and order is orders[0]
        yield [fill]
        assert connector._order_tracker.apply_trade_updates.await_count == 1

    async def blocked(*args, **kwargs):
        entered.set()
        await release.wait()
        return True

    async def apply_status(update, **kwargs):
        if paused_write == 'terminal':
            await blocked()
        order.update_with_order_update(update)

    connector._trade_update_pages = pages
    connector._order_tracker.process_order_update.side_effect = apply_status
    if paused_write != 'terminal':
        connector._order_tracker.apply_trade_updates.side_effect = blocked
    first = asyncio.create_task(BotOwnership._refresh_orders(connector, orders, limiter=limiter))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.wait_for(BotOwnership._refresh_orders(other_connector, other_orders, limiter=limiter), 2)
        assert not first.done()
        assert order.is_open
    finally:
        release.set()
        await first
    assert order.current_state is state
    other_connector._order_tracker.process_order_update.assert_awaited_once_with(other_status)
    if cleanup:
        connector._all_trade_updates_for_order.assert_not_awaited()
        connector._order_tracker.process_order_update.assert_awaited_once_with(status, cleanup_history_checked=True)
    else:
        connector._order_tracker.apply_trade_updates.assert_awaited_once_with(order, [fill])
        connector._order_tracker.process_order_update.assert_awaited_once_with(status)


@pytest.mark.asyncio
async def test_readback_rejects_replacement_while_fill_read_is_pending():
    from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange

    exchange = OkxExchange('', '', '', trading_pairs=[])
    old = InFlightOrder('same', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal('1'), 100, Decimal('100'),
                        exchange_order_id='111', initial_state=OrderState.OPEN)
    new = InFlightOrder('same', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal('1'), 120, Decimal('100'))
    tracker = exchange._order_tracker
    tracker.start_tracking_order(old)
    exchange._request_order_status = AsyncMock(return_value=OrderUpdate('BTC-USDT', 110, OrderState.OPEN, 'same', '111'))

    async def fills(order, *, reconcile):
        assert order is old and reconcile
        tracker.start_tracking_order(new)
        return []

    exchange._all_trade_updates_for_order = fills
    with pytest.raises(IOError, match='replaced'):
        await BotOwnership._refresh_orders(exchange, [old])
    assert new.current_state is OrderState.PENDING_CREATE and new.exchange_order_id is None


def checkpoint_cancel(exchange, side, key='maker', venue='111'):
    from hummingbot.core.okx_fill_proof import order_evidence

    order = InFlightOrder(key, 'LIFE-USDT', OrderType.LIMIT_MAKER, side, Decimal('1'), 100, Decimal('100'),
                          exchange_order_id=venue, initial_state=OrderState.CANCELED)
    order._managed_recovery_order = order._managed_terminal_proved = True
    exchange._order_tracker.restore_terminal_checkpoint_order(order)
    row = dict(clOrdId=key, ordId=venue, instId=order.trading_pair, state='canceled', side=side.name.lower(),
               ordType='post_only', tdMode='cash', accFillSz='0', sz='1', px='100', uTime='101000')
    order_evidence(order).observe(row, OrderState.CANCELED, Decimal(0))
    return order, row


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('case', [
    'parallel', 'late_fill', 'missing_terms', 'not_proved', 'changed_book', 'restored', 'cancelled', 'status_error',
    'history_error', 'one_slot', 'normal_stop', 'newer_status', 'lost_fill', 'early_fill',
])
async def test_handoff_rechecks_settled_cancels_with_two_fresh_reads(monkeypatch, side, case):
    from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
    from hummingbot.core.okx_fill_proof import order_evidence

    exchange = OkxExchange('', '', '', trading_pairs=[])
    tracker = exchange._order_tracker
    order, row = checkpoint_cancel(exchange, side)
    order._managed_terminal_proved = case != 'not_proved'
    order._restored_fill_receipts_pending = case == 'restored'
    if case == 'missing_terms':
        del row['px']
    if case in ('late_fill', 'lost_fill', 'early_fill'):
        row.update(accFillSz='.5', uTime='102000')
    if case == 'newer_status':
        row.update(uTime='102000')
    status = exchange._order_update_from_data(order, row)
    raw_fill = dict(clOrdId='maker', ordId='111', instId=order.trading_pair, side=side.name.lower(),
                    tradeId='15', billId='99', ts='101500', fee='-.01', feeCcy='USDT', fillSz='.5', fillPx='100')
    fill = exchange._trade_update_from_fill(order, raw_fill)
    recorder = SimpleNamespace(cleanup_operation_id=None)
    monkeypatch.setattr(MarketsRecorder, 'service_recorder_for', lambda _: recorder)
    tracker.process_order_update = AsyncMock()
    tracker.apply_trade_updates = AsyncMock(return_value=True)
    started, release, drained = asyncio.Event(), asyncio.Event(), asyncio.Event()
    serial = case in ('not_proved', 'restored', 'one_slot', 'normal_stop')
    timeline = []

    async def read_status(tracked):
        timeline.append('status')
        if not serial:
            await asyncio.wait_for(started.wait(), 1)
        if case == 'status_error':
            raise ValueError('status failed')
        if case == 'cancelled':
            await release.wait()
        timeline.append('observed')
        return status

    async def read_fills(tracked, *, reconcile):
        assert reconcile and tracked is order
        timeline.append('fills')
        started.set()
        try:
            if case == 'changed_book':
                tracker.start_tracking_order(InFlightOrder('maker', 'LIFE-USDT', OrderType.LIMIT_MAKER, side,
                                                           Decimal('1'), 100, Decimal('100')))
            if case == 'history_error':
                raise ValueError('history failed')
            if case in ('cancelled', 'status_error'):
                await release.wait()
            if 'observed' not in timeline:
                return [raw_fill] if case in ('early_fill', 'lost_fill') else []
            return [fill] if case in ('late_fill', 'early_fill') else []
        finally:
            drained.set()

    async def fill_page(**kwargs):
        assert kwargs['order'] is order
        return {'code': '0', 'data': await read_fills(order, reconcile=True)}

    exchange._request_order_status = read_status
    exchange._request_order_fills = fill_page
    exchange._all_trade_updates_for_order = read_fills
    slots = 1 if case == 'one_slot' else 2
    limiter = asyncio.Semaphore(slots)
    task = asyncio.create_task(BotOwnership._refresh_orders(
        exchange, [order], limiter=limiter, retry_deadline=asyncio.get_running_loop().time() + 3,
        post_checkpoint=case != 'normal_stop'))
    if case in ('changed_book', 'history_error', 'status_error', 'cancelled', 'lost_fill'):
        if case == 'cancelled':
            await asyncio.wait_for(started.wait(), 1)
            task.cancel()
        with pytest.raises({'changed_book': IOError, 'lost_fill': IOError, 'cancelled': asyncio.CancelledError}.get(case, ValueError)):
            await task
        tracker.process_order_update.assert_not_awaited()
        tracker.apply_trade_updates.assert_not_awaited()
        assert drained.is_set()
        if case == 'lost_fill':
            assert order_evidence(order).minimum == Decimal('.5')
    else:
        await task
        assert timeline == (['status', 'observed', 'fills'] if serial else ['status', 'fills', 'observed']
                            + (['fills'] if case in ('early_fill', 'late_fill', 'missing_terms', 'newer_status') else []))
        tracker.process_order_update.assert_awaited_once_with(status)
        if case in ('early_fill', 'late_fill'):
            tracker.apply_trade_updates.assert_awaited_once_with(order, [fill])
        else:
            tracker.apply_trade_updates.assert_not_awaited()
    assert limiter._value == slots


@pytest.mark.asyncio
@pytest.mark.parametrize('checkpoint', ['before', 'after'])
@pytest.mark.parametrize('case', ['empty', 'cancel', 'failed', 'stale', 'prior_poll', 'elapsed'])
async def test_only_the_routine_poll_can_join_a_fresh_checkpoint_read(monkeypatch, case, checkpoint):
    from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange

    exchange = OkxExchange('', '', '', trading_pairs=[])
    order, row = checkpoint_cancel(exchange, TradeType.SELL)
    monkeypatch.setattr(MarketsRecorder, 'service_recorder_for', lambda _: SimpleNamespace(cleanup_operation_id=None))
    now = 1000.
    monkeypatch.setattr('hummingbot.connector.okx_account_poll.monotonic', lambda: now)
    started, release = asyncio.Event(), asyncio.Event()
    reads = []

    async def history(**kwargs):
        reads.append(kwargs.get('archive', False))
        if len(reads) == 1:
            started.set()
            await release.wait()
            if case == 'failed':
                raise ValueError('invalid page')
        return dict(code='0', data=[])

    exchange._request_order_fills = history
    exchange._request_order_update = AsyncMock(return_value=dict(code='0', data=[row]))
    exchange._order_tracker.process_order_update = AsyncMock()
    if case == 'stale':
        row['uTime'] = '102000'

    async def proof():
        if checkpoint == 'before':
            barrier = asyncio.get_running_loop().create_future()
            barrier.set_result(True)
            await BotOwnership._refresh_orders(exchange, [order], cancellation=barrier)
        else:
            await BotOwnership._refresh_orders(exchange, [order], post_checkpoint=True)

    poll = exchange._update_order_status
    prior = case == 'prior_poll'
    first = asyncio.create_task(poll() if prior else proof())
    pending = [first]
    try:
        await asyncio.wait_for(started.wait(), 1)
        if prior:
            # A normal read already in progress cannot satisfy either mandatory proof.
            await asyncio.wait_for(proof(), 1)
            assert reads == [False, True]
            return
        joined = asyncio.create_task(poll())
        pending.append(joined)
        await asyncio.sleep(0)
        if case == 'cancel':
            first.cancel()
        if case == 'elapsed':
            now += exchange.SHORT_POLL_INTERVAL
        release.set()
        if case in ('cancel', 'failed'):
            with pytest.raises(asyncio.CancelledError if case == 'cancel' else ValueError):
                await first
        else:
            await first
        await asyncio.wait_for(joined, 1)
        assert not exchange._fill_reads
        if case in ('cancel', 'failed', 'stale'):
            assert reads.count(False) == 1
            return
        assert reads == [True]
        # A worker may have selected this order before the proof and only
        # reached it after draining earlier orders in the same sweep.
        await exchange._poll_order_fills(order)
        await poll()
        assert reads == ([True, False] if case == 'elapsed' else [True])
        await proof()
        assert reads.count(True) == 2
        now += exchange.SHORT_POLL_INTERVAL
        await poll()
        assert reads[-1] is False
    finally:
        release.set()
        await asyncio.gather(*pending, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('checkpoint', ['before', 'after'])
async def test_full_ladder_poll_queued_behind_one_slow_checkpoint_read_does_not_repeat_the_other_nineteen(
        monkeypatch, checkpoint):
    from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange

    exchange = OkxExchange('', '', '', trading_pairs=[])
    exchange._order_fill_workers = 1
    monkeypatch.setattr(MarketsRecorder, 'service_recorder_for', lambda _: SimpleNamespace(cleanup_operation_id=None))
    monkeypatch.setattr('hummingbot.connector.okx_account_poll.monotonic', lambda: 1000.)
    orders, rows = zip(*(checkpoint_cancel(exchange, TradeType.BUY if i < 10 else TradeType.SELL, f'm{i}', str(i + 1))
                         for i in range(20)))
    statuses = {row['clOrdId']: row for row in rows}
    fills, applied = [], []
    started, release, others_done = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def history(order, **kwargs):
        fills.append(order.client_order_id)
        if order is orders[0]:
            started.set()
            await release.wait()
        return dict(code='0', data=[])

    async def status(order):
        return dict(code='0', data=[statuses[order.client_order_id]])

    async def process(update):
        applied.append(update.client_order_id)
        if len(applied) == len(orders) - 1:
            others_done.set()

    exchange._order_tracker.process_order_update = process
    exchange._request_order_fills = history
    exchange._request_order_update = status
    barrier = None
    if checkpoint == 'before':
        barrier = asyncio.get_running_loop().create_future()
        barrier.set_result(True)
    proof = asyncio.create_task(BotOwnership._refresh_orders(
        exchange, orders, post_checkpoint=checkpoint == 'after', cancellation=barrier,
        worker_limit=PROFILE_HANDOFF_ORDER_PROOF_CONCURRENCY))
    tasks = [proof]
    try:
        await asyncio.wait_for(started.wait(), 2)
        tasks.append(asyncio.create_task(exchange._update_order_status()))
        await asyncio.wait_for(others_done.wait(), 2)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 2)
    assert sorted(applied) == sorted(fills) == sorted(statuses)
    assert not exchange._fill_reads
    if checkpoint == 'before':
        # Even immediately after a joined poll the second proof is mandatory.
        await BotOwnership._refresh_orders(exchange, orders, post_checkpoint=True)
        assert sorted(applied) == sorted(fills) == sorted(list(statuses) * 2)
