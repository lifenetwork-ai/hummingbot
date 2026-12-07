"""A failed reconnect must not retire the socket from an earlier iteration."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_user_stream_data_source import (
    OkxPerpetualUserStreamDataSource,
)


def subscription_ack(channel, inst_type=None):
    arg = {"channel": channel}
    if inst_type is not None:
        arg["instType"] = inst_type
    return SimpleNamespace(data={"event": "subscribe", "arg": arg})


@pytest.mark.asyncio
@pytest.mark.parametrize("snapshot_channel", ["positions", "account"])
async def test_okx_service_upgrade_keeps_old_socket_until_replacement_acknowledges_all_channels(snapshot_channel):
    retired = asyncio.Event()
    replacement_pending = asyncio.Event()
    received_during_upgrade = asyncio.Event()
    allow_final_ack = asyncio.Event()
    replacement_ready = asyncio.Event()
    previous_order = {"arg": {"channel": "orders"}, "data": [{"ordId": "during-upgrade"}]}
    early_fill = {"arg": {"channel": "orders"}, "data": [{"ordId": "candidate-fill", "tradeId": "42", "state": "filled"}]}
    account = {"arg": {"channel": "account"}, "data": [{"details": [{"ccy": "USDT", "availBal": "5"}]}]}
    positions = {"arg": {"channel": "positions", "instType": "SWAP"}, "data": [{"instId": "BTC-USDT-SWAP", "pos": "2"}]}
    snapshot = positions if snapshot_channel == "positions" else account
    final_ack = subscription_ack("account") if snapshot_channel == "positions" else subscription_ack("positions", "SWAP")
    order = {"arg": {"channel": "orders"}, "data": [{"ordId": "after-upgrade"}]}

    async def old_messages():
        yield subscription_ack("positions", "SWAP")
        yield subscription_ack("orders", "SWAP")
        yield subscription_ack("account")
        yield SimpleNamespace(data={"event": "notice", "code": "64008"})
        await replacement_pending.wait()
        yield SimpleNamespace(data=previous_order)
        received_during_upgrade.set()
        await asyncio.Event().wait()

    async def new_messages():
        yield subscription_ack(snapshot_channel, "SWAP" if snapshot_channel == "positions" else None)
        yield SimpleNamespace(data=snapshot)
        yield subscription_ack("orders", "SWAP")
        yield SimpleNamespace(data=early_fill)
        replacement_pending.set()
        await allow_final_ack.wait()
        yield final_ack
        yield SimpleNamespace(data=order)
        replacement_ready.set()
        await asyncio.Event().wait()

    first = SimpleNamespace(last_recv_time=1, send=AsyncMock(), iter_messages=old_messages, disconnect=AsyncMock(side_effect=retired.set))
    second = SimpleNamespace(last_recv_time=2, send=AsyncMock(), iter_messages=new_messages, disconnect=AsyncMock())
    source = OkxPerpetualUserStreamDataSource(MagicMock(), MagicMock())
    source._get_connected_websocket_assistant = AsyncMock(side_effect=[first, second])
    source._sleep = AsyncMock()
    output = asyncio.Queue()
    listener = asyncio.create_task(source.listen_for_user_stream(output))
    try:
        await asyncio.wait_for(received_during_upgrade.wait(), 2)
        assert source.last_recv_time == 1
        assert not retired.is_set()
        assert [output.get_nowait() for _ in range(output.qsize())][-2:] == [early_fill, previous_order]
        allow_final_ack.set()
        await asyncio.wait_for(replacement_ready.wait(), 2)
        await asyncio.wait_for(retired.wait(), 2)
        assert source.last_recv_time == 2
        assert [event for event in (output.get_nowait() for _ in range(output.qsize())) if event.get("data")] == [snapshot, order]
        source._sleep.assert_not_awaited()
    finally:
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)
    first.disconnect.assert_awaited_once()
    second.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_rejected_login_does_not_wait_for_socket_close_before_next_handshake():
    closing = asyncio.Event()
    release_close = asyncio.Event()
    next_handshake = asyncio.Event()

    async def slow_close():
        closing.set()
        await release_close.wait()

    async def next_connect(**_):
        next_handshake.set()
        await asyncio.Event().wait()

    first = SimpleNamespace(connect=AsyncMock(), send=AsyncMock(), disconnect=AsyncMock(side_effect=slow_close),
                            receive=AsyncMock(return_value=SimpleNamespace(data={"event": "error", "code": "60009"})))
    second = SimpleNamespace(connect=next_connect, disconnect=AsyncMock())
    factory = SimpleNamespace(get_ws_assistant=AsyncMock(side_effect=[first, second]))
    source = OkxPerpetualUserStreamDataSource(MagicMock(), factory)
    source._sleep = AsyncMock()
    listener = asyncio.create_task(source.listen_for_user_stream(asyncio.Queue()))
    try:
        await asyncio.wait_for(closing.wait(), 2)
        await asyncio.wait_for(next_handshake.wait(), 2)
        assert not release_close.is_set()
        assert source.last_recv_time == 0
    finally:
        release_close.set()
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)
    first.disconnect.assert_awaited_once()
    second.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_slow_retired_socket_close_does_not_block_reconnect_after_active_socket_fails():
    retired_closing = asyncio.Event()
    release_retired = asyncio.Event()
    reconnected = asyncio.Event()

    async def old_messages():
        yield subscription_ack("orders", "SWAP")
        yield subscription_ack("positions", "SWAP")
        yield subscription_ack("account")
        yield SimpleNamespace(data={"event": "notice", "code": "64008"})
        await asyncio.Event().wait()

    async def close_old():
        retired_closing.set()
        await release_retired.wait()

    async def replacement_messages():
        yield subscription_ack("orders", "SWAP")
        yield subscription_ack("positions", "SWAP")
        yield subscription_ack("account")
        await retired_closing.wait()
        raise ConnectionError("replacement disconnected")

    async def recovered_messages():
        yield subscription_ack("orders", "SWAP")
        yield subscription_ack("positions", "SWAP")
        yield subscription_ack("account")
        reconnected.set()
        await asyncio.Event().wait()

    first = SimpleNamespace(last_recv_time=1, send=AsyncMock(), iter_messages=old_messages, disconnect=AsyncMock(side_effect=close_old))
    second = SimpleNamespace(last_recv_time=2, send=AsyncMock(), iter_messages=replacement_messages, disconnect=AsyncMock())
    third = SimpleNamespace(last_recv_time=3, send=AsyncMock(), iter_messages=recovered_messages, disconnect=AsyncMock())
    source = OkxPerpetualUserStreamDataSource(MagicMock(), MagicMock())
    source._get_connected_websocket_assistant = AsyncMock(side_effect=[first, second, third])
    source._sleep = AsyncMock()
    listener = asyncio.create_task(source.listen_for_user_stream(asyncio.Queue()))
    try:
        await asyncio.wait_for(reconnected.wait(), 2)
        assert not release_retired.is_set()
        assert source.last_recv_time == 3
    finally:
        release_retired.set()
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)
    for socket in (first, second, third):
        socket.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_upgrade_replacement_keeps_delivering_orders_on_current_socket():
    candidate_closed = asyncio.Event()
    order = {"arg": {"channel": "orders"}, "data": [{"ordId": "on-current-socket"}]}

    async def current_messages():
        yield subscription_ack("orders", "SWAP")
        yield subscription_ack("positions", "SWAP")
        yield subscription_ack("account")
        yield SimpleNamespace(data={"event": "notice", "code": "64008"})
        await candidate_closed.wait()
        yield SimpleNamespace(data=order)
        await asyncio.Event().wait()

    async def rejected_messages():
        yield SimpleNamespace(data={"event": "channel-conn-count-error", "channel": "orders"})

    current = SimpleNamespace(
        last_recv_time=1, send=AsyncMock(), iter_messages=current_messages, disconnect=AsyncMock(),
    )
    candidate = SimpleNamespace(
        last_recv_time=2, send=AsyncMock(), iter_messages=rejected_messages,
        disconnect=AsyncMock(side_effect=candidate_closed.set),
    )
    source = OkxPerpetualUserStreamDataSource(MagicMock(), MagicMock())
    source._get_connected_websocket_assistant = AsyncMock(side_effect=[current, candidate])
    output = asyncio.Queue()
    listener = asyncio.create_task(source.listen_for_user_stream(output))
    try:
        for _ in range(3):
            assert (await asyncio.wait_for(output.get(), 2))["event"] == "subscribe"
        assert await asyncio.wait_for(output.get(), 2) == order
        assert source.last_recv_time == 1
        current.disconnect.assert_not_awaited()
        candidate.disconnect.assert_awaited_once()
    finally:
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)
    current.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_private_stream_waits_for_all_required_subscription_acks():
    partial = asyncio.Event()
    finish = asyncio.Event()
    confirmed = asyncio.Event()
    update = {"arg": {"channel": "positions", "instType": "SWAP"}, "data": [{"pos": "1"}]}

    async def frames():
        yield subscription_ack("positions", "SWAP")
        yield subscription_ack("account")
        yield subscription_ack("orders", "SPOT")
        yield SimpleNamespace(data=update)
        partial.set()
        await finish.wait()
        yield subscription_ack("orders", "SWAP")
        confirmed.set()
        await asyncio.Event().wait()

    socket = SimpleNamespace(
        last_recv_time=1, connect=AsyncMock(), send=AsyncMock(), ping=AsyncMock(),
        receive=AsyncMock(return_value=SimpleNamespace(data={"event": "login", "code": "0"})),
        iter_messages=frames, disconnect=AsyncMock(),
    )
    source = OkxPerpetualUserStreamDataSource(MagicMock(), SimpleNamespace(get_ws_assistant=AsyncMock(return_value=socket)))
    output = asyncio.Queue()
    task = asyncio.create_task(source.listen_for_user_stream(output))
    try:
        await asyncio.wait_for(partial.wait(), 2)
        assert [output.get_nowait() for _ in range(output.qsize())][-1] == update
        assert source.last_recv_time == 0
        finish.set()
        await asyncio.wait_for(confirmed.wait(), 2)
        assert source.last_recv_time == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert source.last_recv_time == 0
    socket.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_private_subscription_ack_closes_socket_before_reconnect():
    disconnected = asyncio.Event()

    async def frames():
        yield subscription_ack("positions", "SWAP")
        await asyncio.Event().wait()

    async def disconnect():
        disconnected.set()

    socket = SimpleNamespace(
        last_recv_time=1, send=AsyncMock(), ping=AsyncMock(), iter_messages=frames, disconnect=disconnect,
    )
    source = OkxPerpetualUserStreamDataSource(MagicMock(), MagicMock())
    source._get_connected_websocket_assistant = AsyncMock(return_value=socket)
    with patch.object(source, "_PRIVATE_SUBSCRIPTION_TIMEOUT", 0):
        task = asyncio.create_task(source.listen_for_user_stream(asyncio.Queue()))
        try:
            await asyncio.wait_for(disconnected.wait(), 1)
            assert source.last_recv_time == 0
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_login", [False, True])
async def test_private_socket_is_closed_when_login_cannot_finish(cancel_login):
    waiting = asyncio.Event()

    async def receive():
        waiting.set()
        if cancel_login:
            await asyncio.Event().wait()
        return SimpleNamespace(data={"event": "error", "code": "60009"})

    socket = SimpleNamespace(connect=AsyncMock(), send=AsyncMock(), receive=receive, disconnect=AsyncMock())
    source = OkxPerpetualUserStreamDataSource(MagicMock(), SimpleNamespace(get_ws_assistant=AsyncMock(return_value=socket)))
    connecting = asyncio.create_task(source._get_connected_websocket_assistant("wss://example.invalid"))
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        if cancel_login:
            connecting.cancel()
        error = asyncio.CancelledError if cancel_login else IOError
        with pytest.raises(error):
            await asyncio.wait_for(connecting, 2)
        socket.disconnect.assert_awaited_once()
        assert not source._ws_assistants
    finally:
        connecting.cancel()
        await asyncio.gather(connecting, return_exceptions=True)


@pytest.mark.asyncio
async def test_stream_survives_close_then_repeated_handshake_failures_and_delivers_again():
    source = OkxPerpetualUserStreamDataSource(MagicMock(), MagicMock())
    first, second = MagicMock(), MagicMock()
    source._get_connected_websocket_assistant = AsyncMock(side_effect=[
        first, OSError('handshake 502'), OSError('handshake 502'), second])
    source._subscribe_to_channels = AsyncMock()
    source._sleep = AsyncMock()
    source._on_user_stream_interruption = AsyncMock()
    delivered = asyncio.Event()
    output = asyncio.Queue()

    async def closed_messages():
        yield subscription_ack("orders", "SWAP")
        yield subscription_ack("positions", "SWAP")
        yield subscription_ack("account")
        raise ConnectionError('close 1006')

    async def resumed_messages():
        yield subscription_ack("orders", "SWAP")
        yield subscription_ack("positions", "SWAP")
        yield subscription_ack("account")
        yield SimpleNamespace(data={'order': 'after-reconnect'})
        delivered.set()
        await asyncio.Event().wait()

    first.iter_messages, second.iter_messages = closed_messages, resumed_messages
    task = asyncio.create_task(source._listen_for_user_stream_on_url('offline', output))
    waiter = asyncio.create_task(delivered.wait())
    try:
        done, _ = await asyncio.wait([task, waiter], timeout=1,
                                     return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            task.result()  # Surface the exact failure instead of a timeout.
        assert delivered.is_set()
        assert [output.get_nowait() for _ in range(output.qsize())][-1] == {'order': 'after-reconnect'}
        assert source._ws_assistants == [second]
        assert [call.args for call in source._sleep.await_args_list] == [(5.0,)] * 3
    finally:
        task.cancel()
        waiter.cancel()
        await asyncio.gather(task, waiter, return_exceptions=True)
        assert source._ws_assistants == []
    calls = [call.args[0] for call in source._on_user_stream_interruption.await_args_list]
    assert calls == [first, second]


@pytest.mark.asyncio
@pytest.mark.parametrize("rejection", [
    {"event": "error", "code": "60017"},
    {"event": "channel-conn-count-error", "channel": "orders", "connCount": "30"},
])
async def test_private_subscription_rejection_retires_socket_before_retry(rejection):
    async def first_messages():
        yield SimpleNamespace(data={"event": "subscribe", "arg": {"channel": "orders"}})
        yield SimpleNamespace(data=rejection)
        await asyncio.Event().wait()

    order = {"arg": {"channel": "orders"}, "data": [{"ordId": "after-reconnect"}]}

    async def second_messages():
        yield subscription_ack("orders", "SWAP")
        yield subscription_ack("positions", "SWAP")
        yield subscription_ack("account")
        yield SimpleNamespace(data=order)
        await asyncio.Event().wait()

    first = SimpleNamespace(last_recv_time=1, ping=AsyncMock(), iter_messages=first_messages, disconnect=AsyncMock())
    second = SimpleNamespace(last_recv_time=2, ping=AsyncMock(), iter_messages=second_messages, disconnect=AsyncMock())
    source = OkxPerpetualUserStreamDataSource(MagicMock(), MagicMock())
    source._get_connected_websocket_assistant = AsyncMock(side_effect=[first, second])
    source._subscribe_to_channels = AsyncMock()

    async def retry(_delay):
        first.disconnect.assert_awaited_once()
        assert source.last_recv_time == 0

    source._sleep = retry
    output = asyncio.Queue()
    task = asyncio.create_task(source._listen_for_user_stream_on_url("offline", output))
    try:
        assert (await asyncio.wait_for(output.get(), 2))["event"] == "subscribe"
        for channel in ("orders", "positions", "account"):
            assert (await asyncio.wait_for(output.get(), 2))["arg"]["channel"] == channel
        assert await asyncio.wait_for(output.get(), 2) == order
        assert source.last_recv_time == 2
        source._subscribe_to_channels.assert_awaited_with(second, "offline")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
