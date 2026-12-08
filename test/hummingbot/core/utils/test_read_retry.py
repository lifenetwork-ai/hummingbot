"""Read retries are bounded and never classify a mutation for the caller."""
import asyncio
import ssl
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import ClientConnectorSSLError, ClientPayloadError, ServerDisconnectedError

from hummingbot.cli.service_availability import ServiceAvailability
from hummingbot.core.utils.read_retry import retry_delay, shutdown_order_read, transient_read


@pytest.mark.parametrize("status,expected", [(401, False), (403, False), (404, False), (408, True), (429, True), (503, True)])
def test_existing_rest_error_status_classification(status, expected):
    assert transient_read(OSError(f"HTTP status is {status}. private response")) is expected


def test_retry_delay_caps_jitter_and_respects_available_retry_after():
    assert .8 <= retry_delay(1) <= 1
    assert 24 <= retry_delay(60) <= 30
    assert retry_delay(1, SimpleNamespace(headers={"Retry-After": "45"})) == 45
    assert .8 <= retry_delay(1, SimpleNamespace(headers={"Retry-After": "NaN"})) <= 1
    assert not transient_read(ValueError("invalid configuration"))


def test_truncated_transport_is_transient_but_invalid_tls_fails_closed():
    endpoint = SimpleNamespace(host="offline.invalid", port=443, ssl=True)
    assert transient_read(ClientPayloadError("incomplete response"))
    assert not transient_read(ClientConnectorSSLError(endpoint, ssl.SSLError("invalid certificate")))


@pytest.mark.asyncio
@pytest.mark.parametrize('retry_after', [None, '10'])
async def test_shutdown_retry_preserves_the_error_when_no_retry_fits_in_the_deadline(retry_after):
    error = OSError("HTTP status is 503. unavailable" if retry_after is None else "HTTP status is 429. rate limited")
    if retry_after is not None:
        error.headers = {"Retry-After": retry_after}
    read = AsyncMock(side_effect=error)
    deadline = asyncio.get_running_loop().time() + (.05 if retry_after is None else 1)
    with pytest.raises(OSError) as caught:
        await shutdown_order_read(read, deadline=deadline)
    assert caught.value is error
    read.assert_awaited_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ConnectionResetError(), ServerDisconnectedError(), ClientPayloadError(),
                                   TimeoutError(), OSError("HTTP status is 408. request timeout")])
async def test_shutdown_read_retries_a_transient_disconnect(error):
    read = AsyncMock(side_effect=[error, "readback"])
    deadline = asyncio.get_running_loop().time() + 2
    assert await shutdown_order_read(read, deadline=deadline) == "readback"
    assert read.await_count == 2


@pytest.mark.asyncio
async def test_shutdown_read_does_not_retry_tls_failure():
    connection = SimpleNamespace(host="offline.invalid", port=443, ssl=True)
    error = ClientConnectorSSLError(connection, ssl.SSLError("invalid certificate"))
    read = AsyncMock(side_effect=error)
    with pytest.raises(ClientConnectorSSLError):
        await shutdown_order_read(read, deadline=asyncio.get_running_loop().time() + 2)
    read.assert_awaited_once()


@pytest.mark.asyncio
async def test_shutdown_read_does_not_dispatch_at_an_expired_deadline():
    read = AsyncMock(return_value="late result")
    with pytest.raises(TimeoutError):
        await shutdown_order_read(read, deadline=asyncio.get_running_loop().time() - 1)
    read.assert_not_awaited()


@pytest.mark.asyncio
async def test_shutdown_read_cancels_an_inflight_request_at_the_deadline():
    cancelled = False

    async def read():
        nonlocal cancelled
        try:
            await asyncio.sleep(.2)
            return "late result"
        except asyncio.CancelledError:
            cancelled = True
            raise

    with pytest.raises(TimeoutError):
        await shutdown_order_read(read, deadline=asyncio.get_running_loop().time() + .05)
    assert cancelled


@pytest.mark.asyncio
async def test_shutdown_read_rejects_a_result_delivered_past_deadline(monkeypatch):
    loop = asyncio.get_running_loop()
    now = loop.time()
    monkeypatch.setattr(loop, 'time', lambda: now)

    async def read():
        nonlocal now
        now += 2
        return "late result"

    with pytest.raises(TimeoutError):
        await shutdown_order_read(read, deadline=now + 1)


def test_incident_collections_are_bounded_and_recovery_clears_old_failures():
    state = ServiceAvailability()
    for index in range(100):
        state.fail(str(index), "optional_failure", ValueError("private"))
    assert len(state.snapshot()["incidents"]) <= 16
    for key in list(state.incidents):
        state.clear(key)
    assert state.snapshot()["incidents"] == []
    assert not state.logged and len(state.healthy) <= 16
