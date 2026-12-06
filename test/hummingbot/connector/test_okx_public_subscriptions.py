import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_api_order_book_data_source import (
    OkxPerpetualAPIOrderBookDataSource,
)
from hummingbot.connector.exchange.okx.okx_api_order_book_data_source import OkxAPIOrderBookDataSource
from hummingbot.connector.exchange.okx.okx_constants import WS_SUBSCRIPTION_LIMIT_ID
from hummingbot.core.api_throttler.async_throttler import AsyncThrottler
from hummingbot.core.api_throttler.data_types import RateLimit


class PublicSocket:
    def __init__(self):
        self.requests = asyncio.Queue()
        self.messages = asyncio.Queue()
        self.closed = False

    async def send(self, request):
        self.requests.put_nowait(request.payload)

    async def disconnect(self):
        self.closed = True

    async def iter_messages(self):
        while True:
            yield SimpleNamespace(data=await self.messages.get())

    async def next_request(self):
        return await asyncio.wait_for(self.requests.get(), 2)

    def acknowledge(self, request):
        for arg in request["args"]:
            self.messages.put_nowait({"id": request["id"], "event": request["op"], "arg": arg})

    def reject(self, request):
        self.messages.put_nowait({"id": request["id"], "event": "error", "code": "60018"})


@asynccontextmanager
async def passthrough_limit(_limit_id=None, **_kwargs):
    yield


@pytest.fixture(params=["spot", "perpetual"])
def feed(request):
    perpetual = request.param == "perpetual"
    source_class = OkxPerpetualAPIOrderBookDataSource if perpetual else OkxAPIOrderBookDataSource
    connector = SimpleNamespace(exchange_symbol_associated_to_pair=AsyncMock(
        side_effect=lambda trading_pair: f"{trading_pair}-SWAP" if perpetual else trading_pair))
    factory = SimpleNamespace(throttler=SimpleNamespace(execute_task=passthrough_limit))
    return source_class(["BTC-USDT"], connector, factory), 5 if perpetual else 2


async def sent_requests(socket, count):
    return [await socket.next_request() for _ in range(count)]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["add", "remove"])
async def test_spot_rate_limit_before_send_preserves_healthy_subscription(operation, monkeypatch):
    connector = SimpleNamespace(exchange_symbol_associated_to_pair=AsyncMock(side_effect=lambda trading_pair: trading_pair))
    throttler = AsyncThrottler([RateLimit(WS_SUBSCRIPTION_LIMIT_ID, 2, 30)])
    source = OkxAPIOrderBookDataSource(["BTC-USDT"], connector, SimpleNamespace(throttler=throttler))
    socket = PublicSocket()
    connect = AsyncMock(return_value=socket)
    monkeypatch.setattr(source, "_connected_websocket_assistant", connect)
    listener = asyncio.create_task(source.listen_for_subscriptions())
    try:
        for request in await sent_requests(socket, 2):
            socket.acknowledge(request)
        await asyncio.wait_for(source.wait_for_subscriptions(), 2)
        monkeypatch.setattr(source, "_PUBLIC_SUBSCRIPTION_TIMEOUT", .05)

        change = (source.subscribe_to_trading_pair("ETH-USDT") if operation == "add"
                  else source.unsubscribe_from_trading_pair("BTC-USDT"))
        assert not await asyncio.wait_for(change, 2)
        assert source._subscriptions_ready.is_set()
        assert socket.requests.empty() and not socket.closed
        assert source._trading_pairs == ["BTC-USDT"]
        connect.assert_awaited_once()
    finally:
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)
        await source.wait_for_subscription_close()


@pytest.mark.asyncio
async def test_spot_last_quota_entry_adds_both_channels_without_reconnecting(monkeypatch):
    connector = SimpleNamespace(exchange_symbol_associated_to_pair=AsyncMock(side_effect=lambda trading_pair: trading_pair))
    throttler = AsyncThrottler([RateLimit(WS_SUBSCRIPTION_LIMIT_ID, 3, 30)])
    source = OkxAPIOrderBookDataSource(["BTC-USDT"], connector, SimpleNamespace(throttler=throttler))
    socket = PublicSocket()
    connect = AsyncMock(return_value=socket)
    monkeypatch.setattr(source, "_connected_websocket_assistant", connect)
    listener = asyncio.create_task(source.listen_for_subscriptions())
    addition = None
    try:
        for request in await sent_requests(socket, 2):
            socket.acknowledge(request)
        await asyncio.wait_for(source.wait_for_subscriptions(), 2)
        addition = asyncio.create_task(source.subscribe_to_trading_pair("ETH-USDT"))
        request = await socket.next_request()
        assert request["op"] == "subscribe"
        assert {arg["channel"] for arg in request["args"]} == {"books", "trades"}
        assert {arg["instId"] for arg in request["args"]} == {"ETH-USDT"}
        socket.acknowledge(request)
        assert await asyncio.wait_for(addition, 2)
        assert source._trading_pairs == ["BTC-USDT", "ETH-USDT"]
        assert source._subscriptions_ready.is_set() and not socket.closed
        connect.assert_awaited_once()
    finally:
        if addition is not None:
            addition.cancel()
        listener.cancel()
        await asyncio.gather(*(task for task in (addition, listener) if task is not None), return_exceptions=True)
        await source.wait_for_subscription_close()


@pytest.mark.asyncio
@pytest.mark.parametrize("initial", [False, True])
async def test_order_book_rejection_prevents_subscription_success(feed, monkeypatch, initial):
    source, count = feed
    old, new = PublicSocket(), PublicSocket()
    monkeypatch.setattr(source, "_connected_websocket_assistant", AsyncMock(side_effect=[old, new]))
    listener = asyncio.create_task(source.listen_for_subscriptions())
    addition = None
    try:
        if not initial:
            for request in await sent_requests(old, count):
                old.acknowledge(request)
            await asyncio.wait_for(source._subscriptions_ready.wait(), 2)
            addition = asyncio.create_task(source.subscribe_to_trading_pair("ETH-USDT"))

        batched_spot = not initial and isinstance(source, OkxAPIOrderBookDataSource)
        requests = await sent_requests(old, 1 if batched_spot else count)
        book = next(request for request in requests if any(arg["channel"] == "books" for arg in request["args"]))
        for request in requests:
            old.acknowledge({**request, "args": [arg for arg in request["args"] if arg["channel"] != "books"]})
        # The socket may deliver an out-of-order acknowledgement from another request.
        old.acknowledge({**book, "id": "99999"})
        await asyncio.sleep(0)
        if initial:
            assert not source._subscriptions_ready.is_set()
        else:
            assert not addition.done()
        old.reject(book)

        if initial:
            requests = await sent_requests(new, count)
            assert old.closed and not source._subscriptions_ready.is_set()
            for request in requests:
                new.acknowledge(request)
            await asyncio.wait_for(source._subscriptions_ready.wait(), 2)
        else:
            cleanup = await old.next_request()
            assert cleanup["op"] == "unsubscribe"
            old.acknowledge(cleanup)
            assert not await asyncio.wait_for(addition, 2)
            assert "ETH-USDT" not in source._trading_pairs
            assert source._subscriptions_ready.is_set() and not old.closed
    finally:
        if addition is not None:
            addition.cancel()
        listener.cancel()
        await asyncio.gather(*(task for task in (addition, listener) if task is not None), return_exceptions=True)
        await source.wait_for_subscription_close()


@pytest.mark.asyncio
async def test_cancelled_unsubscribe_reconnects_and_restores_channels_for_retained_pair(feed, monkeypatch):
    source, count = feed
    old, new = PublicSocket(), PublicSocket()
    monkeypatch.setattr(source, "_connected_websocket_assistant", AsyncMock(side_effect=[old, new]))
    listener = asyncio.create_task(source.listen_for_subscriptions())
    removal = None
    try:
        initial = await sent_requests(old, count)
        for request in initial:
            old.acknowledge(request)
        await asyncio.wait_for(source._subscriptions_ready.wait(), 2)
        removal = asyncio.create_task(source.unsubscribe_from_trading_pair("BTC-USDT"))
        request = await old.next_request()
        assert request["op"] == "unsubscribe"
        removal.cancel()  # The request reached the socket, with no confirmation yet.
        with pytest.raises(asyncio.CancelledError):
            await removal
        assert not source._subscriptions_ready.is_set()
        assert source._trading_pairs == ["BTC-USDT"]

        restored = await sent_requests(new, count)
        assert old.closed
        assert [request["args"] for request in restored] == [request["args"] for request in initial]
        for request in restored:
            new.acknowledge(request)
        await asyncio.wait_for(source._subscriptions_ready.wait(), 2)
    finally:
        if removal is not None:
            removal.cancel()
        listener.cancel()
        await asyncio.gather(*(task for task in (removal, listener) if task is not None), return_exceptions=True)
        await source.wait_for_subscription_close()
