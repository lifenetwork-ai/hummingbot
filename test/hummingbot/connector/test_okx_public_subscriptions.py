import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_api_order_book_data_source import (
    OkxPerpetualAPIOrderBookDataSource,
)
from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_user_stream_data_source import (
    OkxPerpetualUserStreamDataSource,
)
from hummingbot.connector.exchange.okx import okx_web_utils
from hummingbot.connector.exchange.okx.okx_api_order_book_data_source import OkxAPIOrderBookDataSource
from hummingbot.connector.exchange.okx.okx_api_user_stream_data_source import OkxAPIUserStreamDataSource
from hummingbot.connector.exchange.okx.okx_constants import (
    WS_CONNECTION_LIMIT_ID,
    WS_LOGIN_LIMIT_ID,
    WS_SUBSCRIPTION_LIMIT_ID,
)
from hummingbot.core.api_throttler.async_throttler import AsyncThrottler
from hummingbot.core.api_throttler.data_types import RateLimit
from hummingbot.core.web_assistant.connections.ws_connection import WSConnection
from hummingbot.core.web_assistant.ws_assistant import WSAssistant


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
            data = await self.messages.get()
            if isinstance(data, Exception):
                raise data
            yield SimpleNamespace(data=data)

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
    monkeypatch.setattr(okx_web_utils, "create_websocket_subscription_throttler", lambda: throttler)
    source = OkxAPIOrderBookDataSource(["BTC-USDT"], connector, MagicMock())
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
    monkeypatch.setattr(okx_web_utils, "create_websocket_subscription_throttler", lambda: throttler)
    source = OkxAPIOrderBookDataSource(["BTC-USDT"], connector, MagicMock())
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
async def test_spot_new_connection_restores_channels_after_old_quota_is_exhausted(monkeypatch):
    connector = SimpleNamespace(exchange_symbol_associated_to_pair=AsyncMock(side_effect=lambda trading_pair: trading_pair))
    monkeypatch.setattr(okx_web_utils, "create_websocket_subscription_throttler",
                        lambda: AsyncThrottler([RateLimit(WS_SUBSCRIPTION_LIMIT_ID, 2, 30)]))
    source = OkxAPIOrderBookDataSource(["BTC-USDT"], connector, MagicMock())
    old, new = PublicSocket(), PublicSocket()
    monkeypatch.setattr(source, "_connected_websocket_assistant", AsyncMock(side_effect=[old, new]))
    listener = asyncio.create_task(source.listen_for_subscriptions())
    try:
        initial = await sent_requests(old, 2)
        for request in initial:
            old.acknowledge(request)
        await asyncio.wait_for(source.wait_for_subscriptions(), 2)
        old.messages.put_nowait(ConnectionError("connection dropped"))

        subscribed = await sent_requests(new, 2)
        assert old.closed
        assert [request["args"] for request in initial] == [request["args"] for request in subscribed]
        for request in subscribed:
            new.acknowledge(request)
        await asyncio.wait_for(source.wait_for_subscriptions(), 2)
        assert source._ws_assistant is new
    finally:
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)
        await source.wait_for_subscription_close()


@pytest.mark.asyncio
async def test_spot_private_reconnect_refreshes_quota_when_reusing_ws_assistant(monkeypatch):
    def new_quota():
        return AsyncThrottler([RateLimit(WS_SUBSCRIPTION_LIMIT_ID, 3, 30)])

    monkeypatch.setattr(okx_web_utils, "create_websocket_subscription_throttler", new_quota)
    socket = SimpleNamespace(connect=AsyncMock(), send=AsyncMock(),
                             receive=AsyncMock(return_value=SimpleNamespace(data={"event": "login"})))
    throttle = AsyncThrottler([
        RateLimit(WS_CONNECTION_LIMIT_ID, 10, 1),
        RateLimit(WS_LOGIN_LIMIT_ID, 10, 1),
        RateLimit(WS_SUBSCRIPTION_LIMIT_ID, 3, 30),
    ])
    factory = SimpleNamespace(get_ws_assistant=AsyncMock(return_value=socket), throttler=throttle)
    source = OkxAPIUserStreamDataSource(MagicMock(), MagicMock(), factory)
    for _ in range(2):
        assert await asyncio.wait_for(source._connected_websocket_assistant(), 2) is socket
        await asyncio.wait_for(source._subscribe_channels(socket), 2)
    assert [call.args[0].payload["op"] for call in socket.send.await_args_list] == ["login", "subscribe", "subscribe"] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", ["spot-public", "perpetual-public", "spot-private", "perpetual-private"])
async def test_okx_plain_text_heartbeat_keeps_delivering_json_events(stream):
    event = {"arg": {"channel": "trades", "instId": "BTC-USDT"}, "data": [{"ts": "1"}]}
    socket = MagicMock(closed=False, close=AsyncMock(), send_str=AsyncMock(), send_json=AsyncMock())
    socket.receive = AsyncMock(side_effect=[
        asyncio.TimeoutError,
        aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, "pong", ""),
        aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, json.dumps(event), ""),
        asyncio.CancelledError,
    ])
    assistant = WSAssistant(WSConnection(SimpleNamespace(ws_connect=AsyncMock(return_value=socket))))
    await assistant.connect("wss://example.invalid")
    if stream == "spot-private":
        source = OkxAPIUserStreamDataSource(MagicMock(), MagicMock(), MagicMock())
    elif stream == "perpetual-private":
        source = OkxPerpetualUserStreamDataSource(MagicMock(), MagicMock())
    else:
        source_class = OkxAPIOrderBookDataSource if stream == "spot-public" else OkxPerpetualAPIOrderBookDataSource
        source = source_class(["BTC-USDT"], MagicMock(), MagicMock())
    try:
        with pytest.raises(asyncio.CancelledError):
            if stream == "perpetual-private":
                output = asyncio.Queue()
                await source._process_websocket_messages(assistant, output, MagicMock(), asyncio.get_running_loop().create_future(),
                                                         replacing=False)
            elif stream == "spot-private":
                output = asyncio.Queue()
                await source._process_websocket_messages(assistant, output)
            else:
                output = source._message_queue[source._trade_messages_queue_key]
                await source._process_websocket_messages(assistant)
        assert output.get_nowait() == event
        assert output.empty()
        socket.send_str.assert_awaited_once_with("ping")
        socket.send_json.assert_not_awaited()
    finally:
        await assistant.disconnect()


@pytest.mark.asyncio
async def test_okx_heartbeat_reconnects_after_one_unanswered_ping():
    socket = MagicMock(closed=False, close=AsyncMock(), send_str=AsyncMock())
    socket.receive = AsyncMock(side_effect=[asyncio.TimeoutError, asyncio.TimeoutError])
    assistant = WSAssistant(WSConnection(SimpleNamespace(ws_connect=AsyncMock(return_value=socket))))
    await assistant.connect("wss://example.invalid")
    try:
        with pytest.raises(ConnectionError, match="heartbeat timed out"):
            async for _ in okx_web_utils.iter_websocket_events(assistant):
                pytest.fail("A silent socket did not deliver an event")
        socket.send_str.assert_awaited_once_with("ping")
    finally:
        await assistant.disconnect()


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
