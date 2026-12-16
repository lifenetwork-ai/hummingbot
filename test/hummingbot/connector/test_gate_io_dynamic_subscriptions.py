import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hummingbot.connector.derivative.gate_io_perpetual.gate_io_perpetual_api_order_book_data_source import (
    GateIoPerpetualAPIOrderBookDataSource,
)
from hummingbot.connector.exchange.gate_io.gate_io_api_order_book_data_source import GateIoAPIOrderBookDataSource
from hummingbot.core.data_type.order_book_tracker import OrderBookTracker


@pytest.mark.asyncio
@pytest.mark.parametrize('source', [GateIoAPIOrderBookDataSource, GateIoPerpetualAPIOrderBookDataSource])
@pytest.mark.parametrize('failure', ['cancel', 'error', 'reconnect', 'rollback_error'])
async def test_partial_gate_subscription_is_unwound_on_original_socket(source, failure):
    pairs = []
    connector = SimpleNamespace(exchange_symbol_associated_to_pair=AsyncMock(return_value='BTC_USDT'))
    data = source(pairs, connector, None)
    tracker = OrderBookTracker(data, pairs)
    tracker._order_books_initialized.set()
    active = set()
    replacement = AsyncMock()

    async def send(request):
        payload = request.payload
        if payload['event'] == 'unsubscribe':
            if failure == 'rollback_error':
                raise IOError('unconfirmed unsubscribe')
            active.discard(payload['channel'])
            return
        active.add(payload['channel'])
        if len(active) == 2:
            if failure == 'cancel':
                raise asyncio.CancelledError
            if failure == 'reconnect':
                data._ws_assistant = replacement
                return
            raise IOError('second write failed after transport accepted it')

    original = data._ws_assistant = SimpleNamespace(send=send, disconnect=AsyncMock(side_effect=active.clear))
    if failure == 'cancel':
        with pytest.raises(asyncio.CancelledError):
            await tracker.add_trading_pair('BTC-USDT')
    else:
        assert not await tracker.add_trading_pair('BTC-USDT')
    assert not active and not pairs
    replacement.send.assert_not_awaited()
    replacement.disconnect.assert_not_awaited()
    if failure == 'rollback_error':
        original.disconnect.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('source', [GateIoAPIOrderBookDataSource, GateIoPerpetualAPIOrderBookDataSource])
async def test_cancel_while_waiting_for_second_channel_leaves_no_subscription(source):
    connector = SimpleNamespace(exchange_symbol_associated_to_pair=AsyncMock(return_value='BTC_USDT'))
    data = source([], connector, None)
    tracker = OrderBookTracker(data, data._trading_pairs)
    tracker._order_books_initialized.set()
    second = asyncio.Event()
    active = set()

    async def send(request):
        payload = request.payload
        if payload['event'] == 'unsubscribe':
            active.discard(payload['channel'])
        elif active:
            second.set()
            await asyncio.Event().wait()
        else:
            active.add(payload['channel'])

    data._ws_assistant = SimpleNamespace(send=send)
    task = asyncio.create_task(tracker.add_trading_pair('BTC-USDT'))
    try:
        await asyncio.wait_for(second.wait(), timeout=2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not active and not data._trading_pairs
