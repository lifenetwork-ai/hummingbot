"""Missing terminal WS evidence must not leave an OKX cancel on a 120s poll."""
import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative
from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, OrderUpdate

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(params=[OkxExchange, OkxPerpetualDerivative])
async def connector(request):
    prefix = 'okx' if request.param is OkxExchange else 'okx_perpetual'
    keys = {prefix + '_' + field: 'offline' for field in ('api_key', 'secret_key', 'passphrase')}
    exchange = request.param(trading_pairs=['BTC-USDT'], trading_required=False, **keys)
    exchange._user_stream_tracker = SimpleNamespace(last_recv_time=125)
    exchange._set_current_timestamp(121)
    exchange.tick(121)
    exchange._poll_notifier.clear()  # A normal account poll just finished.
    yield exchange
    await exchange._web_assistants_factory.close()


def track(exchange, *, managed=True, state=OrderState.PENDING_CANCEL, proof_pending=False, exchange_id='venue-cancel'):
    order = InFlightOrder('cancel', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY,
                          Decimal('.1'), 120, price=Decimal('100'), exchange_order_id=exchange_id)
    order.current_state = state
    order._managed_recovery_order = managed
    order._terminal_proof_pending = proof_pending
    exchange._order_tracker.start_tracking_order(order)
    return order


def live_status(exchange, order):
    row = dict(state='live', ordId=order.exchange_order_id, instId=order.trading_pair,
               clOrdId=order.client_order_id, side=order.trade_type.name.lower(), uTime='125000')
    if exchange.name == 'okx_perpetual':
        row.update(instId=order.trading_pair + '-SWAP', posSide='net')
    return {'code': '0', 'data': [row]}


async def test_only_consecutive_explicit_absence_counts_towards_lost_order(connector):
    order = track(connector, managed=False, state=OrderState.OPEN)
    absent = {'code': '51603', 'data': []}
    connector._request_order_update = AsyncMock(side_effect=[absent, TimeoutError(), live_status(connector, order), absent])
    for expected_count in (1, 1, 0, 1):
        await connector._update_orders()
        await asyncio.sleep(0)
        assert connector._order_tracker._order_not_found_records.get(order.client_order_id, 0) == expected_count
    assert order.current_state == OrderState.OPEN
    connector._request_order_update.side_effect = None
    connector._request_order_update.return_value = absent
    for _ in range(connector._order_tracker.lost_order_count_limit):
        await connector._update_orders()
    assert order.client_order_id in connector._order_tracker.lost_orders


@pytest.mark.parametrize('managed,state,proof_pending', [
    (False, OrderState.PENDING_CANCEL, False),
    (True, OrderState.PENDING_CANCEL, False),
    (True, OrderState.OPEN, True),
])
async def test_live_stream_with_missing_terminal_evidence_polls_within_five_seconds(connector, managed, state, proof_pending):
    # An unrelated WS message is fresh; the particular order event never arrives.
    order = track(connector, managed=managed, state=state, proof_pending=proof_pending)
    assert connector._get_poll_interval(125) == 5
    for stamp in range(122, 126):
        connector.tick(stamp)
    assert connector._poll_notifier.is_set()
    assert not order.is_done and 'cancel' in connector.in_flight_orders


@pytest.mark.parametrize('managed,state', [(False, OrderState.OPEN), (True, OrderState.OPEN),
                                           (True, OrderState.CANCELED)])
async def test_ordinary_or_finished_orders_keep_the_native_healthy_stream_interval(connector, managed, state):
    track(connector, managed=managed, state=state)
    assert connector._get_poll_interval(125) == 120
    connector.tick(125)
    assert not connector._poll_notifier.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('managed', [False, True])
async def test_cancel_ack_keeps_native_order_pending_until_later_proof(connector, monkeypatch, managed):
    from hummingbot.core import order_submission_guard as guard
    order = track(connector, state=OrderState.OPEN, managed=managed)
    monkeypatch.setattr(guard, 'managed_terminal_order', lambda item: managed and item is order)
    connector._place_cancel = AsyncMock(return_value=True)
    assert await connector._execute_order_cancel_and_process_update(order)
    await asyncio.sleep(0)
    assert order.current_state == OrderState.PENDING_CANCEL and not order.is_done
    assert connector._get_poll_interval(125) == 5
    assert order.executed_amount_base == 0 and not order.order_fills
    for state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED):
        await connector._order_tracker.process_order_update(
            OrderUpdate(order.trading_pair, 125, state, order.client_order_id, order.exchange_order_id))
        assert order.current_state == OrderState.PENDING_CANCEL
        assert connector._get_poll_interval(125) == 5


async def test_unknown_status_of_an_acknowledged_managed_order_is_retried_until_positive(connector):
    order = track(connector, state=OrderState.OPEN)
    connector._request_order_update = AsyncMock(return_value={'code': '51603', 'data': []})
    for _ in range(connector._order_tracker.lost_order_count_limit + 2):
        await connector._update_orders()
    assert connector.in_flight_orders.get(order.client_order_id) is order
    assert connector._get_poll_interval(125) == 5
    connector._request_order_update.return_value = live_status(connector, order)
    await connector._update_orders()
    assert connector._get_poll_interval(125) == 120


@pytest.mark.parametrize('managed', [True, False])
async def test_first_exchange_id_still_arrives_when_cancel_precedes_open(connector, managed):
    order = track(connector, managed=managed, exchange_id=None)
    await connector._order_tracker.process_order_update(
        OrderUpdate(order.trading_pair, 125, OrderState.OPEN, order.client_order_id, 'venue-id'))
    assert await order.get_exchange_order_id() == 'venue-id'
    # The first ACK identifies the order but cannot resolve a pending OKX cancel.
    assert order.current_state is OrderState.PENDING_CANCEL
    assert order.working_since_ns is None
    assert connector._get_poll_interval(125) == 5


async def test_order_fill_poll_reads_older_bills_for_both_markets(connector):
    order = track(connector, state=OrderState.OPEN)
    fill_size = '.0001'
    symbol = order.trading_pair
    if isinstance(connector, OkxPerpetualDerivative):
        connector._contract_sizes[order.trading_pair] = Decimal(fill_size)
        fill_size = '1'
        symbol += '-SWAP'
    bills = [dict(tradeId=str(i), billId=str(20000 + i), ordId=order.exchange_order_id,
                  instId=symbol, side=order.trade_type.name.lower(), posSide='long',
                  fillSz=fill_size, fillPx='100', fee='-.00001', feeCcy='USDT', ts=str(125000 + i))
             for i in range(201, 0, -1)]
    cursors = []

    async def page(order, *, after=None, limit=100):
        cursors.append(after)
        return dict(code='0', data=[row for row in bills if not after or int(row['billId']) < int(after)][:int(limit)])

    connector._request_order_fills = page
    updates = await connector._all_trade_updates_for_order(order)
    assert sorted(int(update.trade_id) for update in updates) == list(range(1, 202))
    assert sum(update.fill_base_amount for update in updates) == Decimal('.0201')
    assert cursors == [None, '20102', '20002']

    async def broken_page(order, *, after=None, limit=100):
        if after is not None:
            raise IOError('second page unavailable')
        return await page(order, limit=limit)

    connector._request_order_fills = broken_page
    with pytest.raises(IOError, match='second page'):
        await connector._all_trade_updates_for_order(order)
    await connector._update_orders_fills([order])
    assert set(order.order_fills) == {str(i) for i in range(102, 202)}
    assert order.current_state is OrderState.OPEN

    connector._request_order_fills = AsyncMock(side_effect=IOError('OKX {"code":"50113"}'))
    with pytest.raises(IOError, match='50113'):
        await connector._all_trade_updates_for_order(order)


@pytest.mark.asyncio
async def test_poll_request_arriving_during_a_read_is_not_discarded(connector):
    entered, release, followed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await release.wait()
        else:
            followed.set()

    connector._update_time_synchronizer = AsyncMock()
    connector._status_polling_loop_fetch_updates = fetch
    connector._poll_notifier.set()
    task = asyncio.create_task(connector._status_polling_loop())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        # Several requests coalesce while the sole native reader is occupied.
        for _ in range(20):
            connector._poll_notifier.set()
        release.set()
        await asyncio.wait_for(followed.wait(), .1)
        await asyncio.sleep(0)
        assert calls == 2
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_failed_poll_keeps_the_native_retry_without_waiting_for_another_tick(connector):
    followed = asyncio.Event()
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError('transient account read')
        followed.set()

    connector._update_time_synchronizer = AsyncMock()
    connector._status_polling_loop_fetch_updates = fetch
    connector._sleep = AsyncMock()  # The existing backoff, not a wall-clock test delay.
    connector._poll_notifier.set()
    task = asyncio.create_task(connector._status_polling_loop())
    try:
        await asyncio.wait_for(followed.wait(), .1)
        await asyncio.sleep(0)
        assert calls == 2 and connector._sleep.await_count == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
