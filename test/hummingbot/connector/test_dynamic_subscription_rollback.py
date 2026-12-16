import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hummingbot.connector.derivative.backpack_perpetual.backpack_perpetual_api_order_book_data_source import (
    BackpackPerpetualAPIOrderBookDataSource,
)
from hummingbot.connector.exchange.backpack.backpack_api_order_book_data_source import BackpackAPIOrderBookDataSource
from hummingbot.core.data_type.order_book_tracker import OrderBookTracker


@pytest.mark.asyncio
@pytest.mark.parametrize('source', [BackpackAPIOrderBookDataSource, BackpackPerpetualAPIOrderBookDataSource])
@pytest.mark.parametrize('failure', ['cancel', 'error', 'reconnect', 'rollback_error'])
async def test_failed_pair_addition_unwinds_only_original_socket(source, failure):
    pairs = ['BTC-USDT']
    data = source(pairs, SimpleNamespace(), None)
    tracker = OrderBookTracker(data, pairs)
    tracker._order_books_initialized.set()
    replacement = AsyncMock()
    second = asyncio.Event()
    active = set()

    async def send(request):
        payload = request.payload
        if payload['method'] == 'UNSUBSCRIBE':
            if failure == 'rollback_error':
                raise IOError('failed rollback')
            active.difference_update(payload['params'])
            return
        active.update(payload['params'])
        if len(active) == 2:
            second.set()
            if failure == 'cancel':
                await asyncio.Event().wait()
            if failure == 'reconnect':
                data._ws_assistant = replacement
                return
            raise IOError('second write failed after reaching the wire')

    original = data._ws_assistant = SimpleNamespace(send=send, disconnect=AsyncMock(side_effect=active.clear))
    if failure == 'cancel':
        task = asyncio.create_task(tracker.add_trading_pair('ETH-USDT'))
        try:
            await asyncio.wait_for(second.wait(), timeout=2)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    else:
        assert not await tracker.add_trading_pair('ETH-USDT')
    assert second.is_set()
    assert not active
    assert pairs == ['BTC-USDT']
    assert not tracker._unfinished_subscriptions
    replacement.send.assert_not_awaited()
    replacement.disconnect.assert_not_awaited()
    if failure == 'rollback_error':
        original.disconnect.assert_awaited_once()
    elif failure != 'reconnect':
        original.disconnect.assert_not_awaited()


@pytest.mark.asyncio
async def test_split_subscription_unwinds_both_original_sockets_on_last_write():
    from hummingbot.connector.derivative.binance_perpetual.binance_perpetual_api_order_book_data_source import (
        BinancePerpetualAPIOrderBookDataSource,
    )

    connector = SimpleNamespace(exchange_symbol_associated_to_pair=AsyncMock(return_value='ETHUSDT'))
    data = BinancePerpetualAPIOrderBookDataSource([], connector, None)
    replacement = AsyncMock()
    active = {'depth': set(), 'market': set()}

    def socket(name):
        async def send(request):
            payload = request.payload
            if payload['method'] == 'UNSUBSCRIBE':
                active[name].difference_update(payload['params'])
            else:
                active[name].update(payload['params'])
                if len(active['market']) == 2:
                    data._market_ws_assistant = replacement
        return SimpleNamespace(send=send)

    data._ws_assistant = socket('depth')
    data._market_ws_assistant = socket('market')
    assert not await data.subscribe_to_trading_pair('ETH-USDT')
    assert data._market_ws_assistant is replacement
    assert not active['depth'] and not active['market']
    replacement.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancellation_during_rollback_closes_the_original_socket():
    data = BackpackAPIOrderBookDataSource([], SimpleNamespace(), None)
    undo = asyncio.Event()

    async def send(request):
        if request.payload['method'] == 'UNSUBSCRIBE':
            undo.set()
            await asyncio.Event().wait()
        raise IOError('request may have been received')

    original = data._ws_assistant = SimpleNamespace(send=send, disconnect=AsyncMock())
    task = asyncio.create_task(data.subscribe_to_trading_pair('ETH-USDT'))
    try:
        await asyncio.wait_for(undo.wait(), timeout=2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    original.disconnect.assert_awaited_once()
