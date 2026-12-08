import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative
from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
from hummingbot.core.web_assistant.connections.data_types import WSResponse
from hummingbot.data_feed.market_data_provider import MarketDataProvider


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [OSError, asyncio.CancelledError])
async def test_reference_acquisition_drains_peer_when_one_pair_fails(failure):
    provider = MarketDataProvider({'okx': SimpleNamespace(trading_pairs=[])})
    entered, cleaning, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
    error = failure('reference request interrupted')
    peer = None

    async def initialize(_name, pair):
        nonlocal peer
        if pair == 'BTC-USDT':
            peer = asyncio.current_task()
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cleaning.set()
                await finish.wait()
        await entered.wait()
        raise error

    provider.initialize_order_book = initialize
    provider.remove_order_book = AsyncMock(return_value=True)
    pairs = ['BTC-USDT', 'ETH-USDT']
    consumer = object()
    batch = asyncio.create_task(provider.acquire_order_books('okx', pairs, consumer))
    try:
        await asyncio.wait_for(cleaning.wait(), 1)
        assert not batch.done()
        finish.set()
        with pytest.raises(failure) as result:
            await asyncio.wait_for(batch, 1)
        assert result.value is error
        await asyncio.wait_for(provider.release_order_books('okx', pairs, consumer), 1)
        assert not provider._reference_book_owned
    finally:
        finish.set()
        if peer is not None and not peer.done():
            peer.cancel()
            await asyncio.gather(peer, return_exceptions=True)
        await asyncio.gather(batch, return_exceptions=True)
        provider.stop()
        await provider.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize(("blocked_channel", "rollback"), [
    ("trades", "ack"), ("books", "ack"), ("books", "write-fails"), ("books", "ack-missing"),
], ids=["first-write-already-received", "between-channels", "rollback-write-fails", "rollback-ack-missing"])
async def test_cancelled_spot_reference_subscription_releases_channels_already_sent(monkeypatch, blocked_channel, rollback):
    pair = "BTC-USDT"
    connector = OkxExchange(okx_api_key="", okx_secret_key="", okx_passphrase="",
                            trading_pairs=["LIFE-USDT"], trading_required=False)
    connector.exchange_symbol_associated_to_pair = AsyncMock(return_value=pair)
    tracker = connector.order_book_tracker
    tracker._order_books_initialized.set()
    source = tracker.data_source
    channels = set()
    writing, closed = asyncio.Event(), asyncio.Event()
    replies = asyncio.Queue()

    async def send(request):
        payload = request.payload
        for arg in payload["args"]:
            assert arg["instId"] == pair
            channel = arg["channel"]
            if payload["op"] == "unsubscribe":
                if rollback == "write-fails":
                    raise ConnectionError("socket write failed")
                channels.discard(channel)
                if rollback == "ack-missing":
                    continue
            elif channel == blocked_channel:
                if blocked_channel == "trades":
                    channels.add("trades")
                writing.set()
                await asyncio.Future()
            else:
                channels.add(channel)
            replies.put_nowait(WSResponse(data={"id": payload["id"], "event": payload["op"], "arg": arg}))

    async def read():
        while True:
            yield await replies.get()

    def disconnect():
        channels.clear()
        closed.set()

    socket, replacement = AsyncMock(), AsyncMock()
    socket.iter_messages = replacement.iter_messages = MagicMock(side_effect=read)
    socket.send.side_effect = send
    socket.disconnect.side_effect = disconnect
    source._connected_websocket_assistant = AsyncMock(side_effect=[socket, replacement])
    source._subscribe_channels = AsyncMock()
    tracker._order_book_stream_listener_task = asyncio.create_task(source.listen_for_subscriptions())
    provider = MarketDataProvider({"okx": connector})
    owner = object()
    task = None
    try:
        await asyncio.wait_for(source.wait_for_subscriptions(), 3)
        task = asyncio.create_task(provider.acquire_order_books("okx", [pair], owner))
        await asyncio.wait_for(writing.wait(), 3)
        assert channels == {"trades"}
        if rollback == "ack-missing":
            monkeypatch.setattr(source, "_PUBLIC_SUBSCRIPTION_TIMEOUT", 0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await provider.release_order_books("okx", [pair], owner)
        if rollback != "ack":
            await asyncio.wait_for(closed.wait(), 3)
        assert not channels
        assert socket.disconnect.await_count == int(rollback != "ack")
        assert ("okx", pair) not in provider._reference_book_owned
        assert connector.trading_pairs == ["LIFE-USDT"]
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await connector.stop_network()
        provider.stop()
        await provider.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize("public_only", [False, True])
async def test_reference_basket_reuses_target_book_and_releases_only_its_own_subscription(public_only):
    target_book = object()
    books = {"BTC-USDT": target_book}

    async def subscribe(pair):
        # The upstream tracker rejects attempts to add an already tracked pair.
        if pair in books:
            return False
        books[pair] = object()
        return True

    async def unsubscribe(pair):
        books.pop(pair)
        return True

    connector = SimpleNamespace(
        trading_pairs=["BTC-USDT"],
        order_book_tracker=SimpleNamespace(order_books=books),
        add_trading_pair=AsyncMock(side_effect=subscribe),
        remove_trading_pair=AsyncMock(side_effect=unsubscribe),
    )
    provider = MarketDataProvider({} if public_only else {"okx": connector})
    if public_only:
        provider._non_trading_connectors["okx"] = connector
        provider._non_trading_connectors_started["okx"] = True
    first, second = object(), object()
    pairs = ["BTC-USDT", "ETH-USDT"]

    assert await provider.acquire_order_books("okx", pairs, first) == dict.fromkeys(pairs, True)
    assert await provider.acquire_order_books("okx", pairs, second) == dict.fromkeys(pairs, True)
    connector.add_trading_pair.assert_awaited_once_with("ETH-USDT")

    await provider.release_order_books("okx", pairs, first)
    connector.remove_trading_pair.assert_not_awaited()
    await provider.release_order_books("okx", pairs, second)
    connector.remove_trading_pair.assert_awaited_once_with("ETH-USDT")
    assert books == {"BTC-USDT": target_book}


@pytest.mark.asyncio
async def test_shared_reference_is_removed_only_after_its_last_consumer():
    connector = MagicMock(trading_pairs=["LIFE-USDT"])
    provider = MarketDataProvider({"okx": connector})
    provider.initialize_order_book = AsyncMock(return_value=True)
    provider.remove_order_book = AsyncMock(return_value=True)
    first, second = object(), object()
    await provider.acquire_order_books("okx", ["BTC-USDT"], first)
    await provider.acquire_order_books("okx", ["BTC-USDT"], second)
    assert provider.initialize_order_book.await_count == 1
    await provider.release_order_books("okx", ["BTC-USDT"], first)
    provider.remove_order_book.assert_not_awaited()
    await provider.release_order_books("okx", ["BTC-USDT"], second)
    provider.remove_order_book.assert_awaited_once_with("okx", "BTC-USDT", require_unsubscribe=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("reacquire", [False, True])
async def test_last_reference_release_retries_without_a_consumer_and_spares_new_users(reacquire):
    pair = "BTC-USDT"
    books = {pair: object()}
    removed = asyncio.Event()
    calls = []

    async def unsubscribe(trading_pair):
        calls.append(trading_pair)
        if len(calls) == 1:
            return False
        del books[trading_pair]
        removed.set()
        return True

    connector = SimpleNamespace(trading_pairs=["LIFE-USDT"], order_book_tracker=SimpleNamespace(order_books=books),
                                remove_trading_pair=unsubscribe)
    provider = MarketDataProvider({"okx": connector})
    old, new = object(), object()
    try:
        assert (await provider.acquire_order_books("okx", [pair], old))[pair]
        await provider.release_reference_books_for(old)
        if reacquire:
            retry = provider._reference_release_tasks["okx", pair]
            assert (await provider.acquire_order_books("okx", [pair], new))[pair]
            await provider.release_order_books("okx", [pair], old)
            await asyncio.wait_for(retry, 3)
            assert calls == [pair] and pair in books
            await provider.release_reference_books_for(new)
        await asyncio.wait_for(removed.wait(), 3)
        assert calls == [pair, pair]
        assert ("okx", pair) not in provider._reference_book_owned
    finally:
        provider.stop()
        await provider.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize("connector_type", [OkxExchange, OkxPerpetualDerivative])
async def test_okx_reference_cleanup_retries_failed_websocket_send(connector_type):
    pair = "BTC-USDT"
    credentials = dict(okx_api_key="", okx_secret_key="", okx_passphrase="") if connector_type is OkxExchange else {}
    connector = connector_type(trading_pairs=["LIFE-USDT"], trading_required=False, **credentials)
    name = connector.name
    provider = MarketDataProvider({name: connector})
    tracker = connector.order_book_tracker
    connector.trading_pairs.append(pair)
    tracker.order_books[pair] = object()
    unsubscribe = tracker.data_source.unsubscribe_from_trading_pair = AsyncMock(side_effect=[False, True])
    owner = object()
    try:
        assert (await provider.acquire_order_books(name, [pair], owner))[pair]
        await provider.release_reference_books_for(owner)
        assert pair in tracker.order_books
        await asyncio.wait_for(provider._reference_release_tasks[name, pair], 3)
        assert unsubscribe.await_count == 2
        assert pair not in tracker.order_books and pair not in connector.trading_pairs
    finally:
        provider.stop()
        await provider.wait_closed()


@pytest.mark.asyncio
async def test_provider_shutdown_drains_pending_reference_release():
    pair = "BTC-USDT"
    connector = SimpleNamespace(trading_pairs=["LIFE-USDT"], order_book_tracker=SimpleNamespace(order_books={pair: object()}),
                                remove_trading_pair=AsyncMock(return_value=False))
    provider = MarketDataProvider({"okx": connector})
    owner = object()
    assert (await provider.acquire_order_books("okx", [pair], owner))[pair]
    await provider.release_reference_books_for(owner)
    retry = provider._reference_release_tasks["okx", pair]
    provider.stop()
    await provider.wait_closed()
    assert retry.cancelled()
    assert not provider._reference_release_tasks


@pytest.mark.asyncio
async def test_failed_first_snapshot_releases_a_partially_subscribed_pair():
    pair = "BTC-USDT"
    connector = SimpleNamespace(trading_pairs=["LIFE-USDT"], order_book_tracker=SimpleNamespace(order_books={}))

    async def subscribe(_name, trading_pair):
        connector.trading_pairs.append(trading_pair)
        return False

    provider = MarketDataProvider({"okx": connector})
    provider.initialize_order_book = subscribe
    connector.remove_trading_pair = AsyncMock(return_value=True)
    try:
        assert not (await provider.acquire_order_books("okx", [pair], object()))[pair]
        await asyncio.wait_for(provider._reference_release_tasks["okx", pair], 3)
        connector.remove_trading_pair.assert_awaited_once_with(pair)
        assert ("okx", pair) not in provider._reference_book_owned
    finally:
        provider.stop()
        await provider.wait_closed()


@pytest.mark.asyncio
async def test_trading_target_and_preexisting_subscriptions_are_retained():
    connector = MagicMock(trading_pairs=["LIFE-USDT", "BTC-USDT"])
    provider = MarketDataProvider({"okx": connector})
    provider.initialize_order_book = AsyncMock(return_value=True)
    provider.remove_order_book = AsyncMock(return_value=True)
    consumer = object()
    await provider.acquire_order_books("okx", ["LIFE-USDT", "BTC-USDT"], consumer)
    await provider.release_order_books("okx", ["LIFE-USDT", "BTC-USDT"], consumer)
    provider.remove_order_book.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_subscription_is_retryable_and_repeated_release_is_idempotent():
    provider = MarketDataProvider({"okx": MagicMock(trading_pairs=["LIFE-USDT"])})
    provider.initialize_order_book = AsyncMock(side_effect=[False, True])
    provider.remove_order_book = AsyncMock(return_value=True)
    consumer = object()
    assert await provider.acquire_order_books("okx", ["BTC-USDT"], consumer) == {"BTC-USDT": False}
    assert await provider.acquire_order_books("okx", ["BTC-USDT"], consumer) == {"BTC-USDT": True}
    await provider.release_order_books("okx", ["BTC-USDT"], consumer)
    await provider.release_order_books("okx", ["BTC-USDT"], consumer)
    provider.remove_order_book.assert_awaited_once()


@pytest.mark.asyncio
async def test_non_trading_subscription_reports_initialization_timeout():
    provider = MarketDataProvider({})
    provider.get_connector_with_fallback = MagicMock(return_value=MagicMock(trading_pairs=["BTC-USDT"]))
    provider._ensure_non_trading_connector_started = AsyncMock(return_value=True)
    provider._wait_for_order_book_initialized = AsyncMock(return_value=False)
    assert await provider.initialize_order_book("okx", "BTC-USDT") is False


@pytest.mark.asyncio
async def test_retry_subscribes_after_a_cancelled_fallback_start_releases_its_initial_pair(monkeypatch):
    pair = 'BTC-USDT'
    provider = MarketDataProvider({})
    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    provider._non_trading_connectors['okx'] = connector
    tracker = connector.order_book_tracker
    starting, finish_start = asyncio.Event(), asyncio.Event()

    async def start_network():
        starting.set()
        await finish_start.wait()
        tracker.order_books[pair] = object()
        tracker._order_books_initialized.set()
        tracker.data_source._subscriptions_ready.set()

    monkeypatch.setattr(connector, 'start_network', AsyncMock(side_effect=start_network))
    monkeypatch.setattr(connector, 'stop_network', AsyncMock())
    monkeypatch.setattr(tracker.data_source, 'unsubscribe_from_trading_pair', AsyncMock(return_value=True))
    monkeypatch.setattr(connector, 'add_trading_pair', AsyncMock(return_value=True))
    wait_for_snapshot = AsyncMock(return_value=False)
    monkeypatch.setattr(provider, '_wait_for_order_book_initialized', wait_for_snapshot)
    consumer = object()
    cancelled = asyncio.create_task(provider.acquire_order_books('okx', [pair], consumer))
    try:
        await asyncio.wait_for(starting.wait(), 2)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        finish_start.set()
        startup = provider._non_trading_connector_starts['okx'][2]
        assert await asyncio.wait_for(startup, 2)
        await provider.release_order_books('okx', [pair], consumer)
        assert pair not in tracker.order_books and pair not in connector.trading_pairs

        assert await asyncio.wait_for(provider.acquire_order_books('okx', [pair], object()), 2) == {pair: True}
        connector.start_network.assert_awaited_once()
        connector.add_trading_pair.assert_awaited_once_with(pair)
        wait_for_snapshot.assert_not_awaited()
    finally:
        finish_start.set()
        if not cancelled.done():
            cancelled.cancel()
            await asyncio.gather(cancelled, return_exceptions=True)
        provider.stop()
        await provider.wait_closed()
