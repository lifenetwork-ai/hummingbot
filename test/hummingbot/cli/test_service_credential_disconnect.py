import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from aiohttp import ClientConnectorCertificateError, ClientPayloadError

from hummingbot.cli.credential_cleanup_runtime import CleanupExchangeRuntime
from hummingbot.cli.credential_disconnect import DisconnectCoordinator
from hummingbot.cli.service import ServiceHost
from hummingbot.client.config.runtime_config import RuntimeSettings
from hummingbot.core.bot_ownership import BotOwnership


def host():
    instance = ServiceHost(RuntimeSettings.from_environment({"DATABASE_URL": "postgresql://unused/test"}), asyncio.Event(), Mock())
    instance.owner = SimpleNamespace(owner_uuid="owner", generation=1)
    instance.hb = SimpleNamespace(trading_core=SimpleNamespace())
    instance.store = SimpleNamespace(engine=None, bot_id="bot")
    instance.managed_credentials = Mock()
    instance.stop_core = AsyncMock(return_value=True)
    return instance


@pytest.mark.asyncio
async def test_disconnect_is_dispatched_without_ordinary_stop_or_strategy_start():
    service = host()
    waiting = asyncio.Event()
    row = dict(database_now=1000, mm_session=None, recovery_state={"credential_operation": {
        "id": "disconnect", "action": "credentials_disconnect"}})

    async def pending(identity):
        await waiting.wait()
    with patch("hummingbot.cli.credential_disconnect.DisconnectCoordinator") as coordinator:
        coordinator.return_value.run = AsyncMock(side_effect=pending)
        assert await service.observe_credential_operation(row)
        await asyncio.sleep(0)
        assert service.credential_cleanup_task is not None and not service.credential_cleanup_task.done()
        service.stop_core.assert_not_awaited()
        assert service.phase == "disconnecting"
        service.credential_cleanup_task.cancel()
        await asyncio.gather(service.credential_cleanup_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_blocked_cleanup_waits_for_retry_instead_of_spinning_or_losing_its_fence():
    service = host()
    row = dict(database_now=1000, mm_session=None, recovery_state={"credential_operation": {
        "id": "disconnect", "action": "credentials_disconnect", "stage": "action_required", "operator_action_required": True}})
    assert await service.observe_credential_operation(row)
    assert service.credential_cleanup_task is None
    assert service.phase == "credential_action_required"


@pytest.mark.asyncio
async def test_disconnect_retries_a_truncated_order_read_and_preserves_peer_proof():
    runtime = CleanupExchangeRuntime(host(), None)
    truncated = ClientPayloadError('incomplete response body')
    peer_entered, release_peer = asyncio.Event(), asyncio.Event()
    verified = []

    async def refresh(connector, order, deadline):
        if order == 'truncated':
            await peer_entered.wait()
            release_peer.set()
            raise truncated
        peer_entered.set()
        await release_peer.wait()
        await asyncio.sleep(0)
        verified.append(order)

    runtime._refresh_order = refresh
    runtime.prepare = AsyncMock()
    runtime.shutdown = AsyncMock()
    runtime.cancel_orders = lambda: runtime._refresh_order_batch(
        [('spot', 'truncated'), ('perpetual', 'healthy')], asyncio.get_running_loop().time() + 2)
    coordinator = DisconnectCoordinator(None, None, runtime)
    coordinator.snapshot = AsyncMock(return_value={'operation': {}, 'state': {'database_now': 100}})
    coordinator.progress = AsyncMock()
    assert not await asyncio.wait_for(coordinator.run('disconnect'), 2)
    assert verified == ['healthy']
    coordinator.progress.assert_awaited_with('disconnect', 'waiting_for_dependency', reason_code='exchange_unavailable',
                                             operator_action_required=False, next_retry_at=105)
    runtime.shutdown.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('retry_after,expected_delay', [('45', 45), ('1', 5), ('invalid', 5)])
@pytest.mark.parametrize('read_stage', ['open_orders', 'readback'])
async def test_disconnect_schedules_the_longest_venue_backoff(retry_after, expected_delay, read_stage):
    runtime = CleanupExchangeRuntime(host(), None)
    short = OSError('HTTP status is 429. rate limited')
    long = OSError('HTTP status is 503. maintenance')
    long.headers = {'Retry-After': retry_after}

    async def spot():
        raise short

    async def perpetual():
        raise long

    async def refresh(connector, order, deadline):
        await connector()

    runtime.prepare = AsyncMock()
    runtime.shutdown = AsyncMock()
    runtime._refresh_order = refresh
    if read_stage == 'open_orders':
        runtime.cancel_orders = lambda: runtime._read_open_orders_together([spot(), perpetual()])
    else:
        runtime.cancel_orders = lambda: runtime._refresh_order_batch([(spot, 'a'), (perpetual, 'b')], deadline=10)
    coordinator = DisconnectCoordinator(None, None, runtime)
    coordinator.snapshot = AsyncMock(return_value={'operation': {}, 'state': {'database_now': 100}})
    coordinator.progress = AsyncMock()
    assert not await coordinator.run('disconnect')
    coordinator.progress.assert_awaited_with('disconnect', 'waiting_for_dependency', reason_code='exchange_unavailable',
                                             operator_action_required=False, next_retry_at=100 + expected_delay)


@pytest.mark.asyncio
async def test_disconnect_reports_tls_verification_failure_without_automatic_retry():
    endpoint = SimpleNamespace(host='offline.invalid', port=443, is_ssl=True)
    error = ClientConnectorCertificateError(endpoint, ValueError('test certificate hostname mismatch'))
    runtime = SimpleNamespace(prepare=AsyncMock(), shutdown=AsyncMock(), cancel_orders=AsyncMock(side_effect=error))
    coordinator = DisconnectCoordinator(None, None, runtime)
    coordinator.snapshot = AsyncMock(return_value={'operation': {}, 'state': {'database_now': 100}})
    coordinator.progress = AsyncMock()
    assert not await coordinator.run('disconnect')
    coordinator.progress.assert_awaited_with('disconnect', 'action_required', reason_code='exchange_tls_verification_failed',
                                             operator_action_required=True, next_retry_at=None)
    runtime.shutdown.assert_awaited_once()


@pytest.mark.asyncio
async def test_wrong_source_keeps_admin_usable_and_blocks_application_of_an_existing_operation():
    service = host()
    service.managed_credentials = None
    row = dict(database_now=1000, mm_session=None, recovery_state={"credential_operation": {
        "id": "disconnect", "action": "credentials_disconnect"}})
    assert await service.observe_credential_operation(row)
    assert service.phase == "halted" and service.availability.snapshot()["incidents"]


@pytest.mark.asyncio
async def test_cleanup_branch_keeps_owner_publication_fresh_without_starting_idle_readers(monkeypatch):
    from hummingbot.core import order_submission_guard
    monkeypatch.setattr(order_submission_guard, "install_guard", lambda owner: None)
    service = host()
    service.owner.connection = Mock()
    service.owner.observe_state = AsyncMock(return_value=dict(control_version=2, recovery_state={}))
    service.observe_credential_operation = AsyncMock(return_value=True)
    service.publish_status = AsyncMock()
    service.poll_funding = Mock()
    await service.observe_once()
    service.publish_status.assert_awaited_once_with(2)
    service.poll_funding.assert_not_called()


@pytest.mark.asyncio
async def test_stop_core_called_by_cleanup_does_not_await_its_own_task():
    service = host()
    service.stop_core = ServiceHost.stop_core.__get__(service)
    service.owner = BotOwnership(Mock(), 'bot')
    service.hb.trading_core = SimpleNamespace(strategy=None, connector_manager=SimpleNamespace(connectors={}), _is_running=False)
    service.credential_cleanup_task = asyncio.current_task()
    assert await asyncio.wait_for(service.stop_core(), .1)


@pytest.mark.asyncio
@pytest.mark.parametrize('operation_present', [True, False], ids=['pending_cleanup', 'already_completed'])
async def test_cleanup_shutdown_task_failure_reaches_restart_fence_without_starting_another_task(operation_present):
    from hummingbot.connector.credential_adapters import CredentialAdapterError
    service = host()

    async def failed_stop():
        raise CredentialAdapterError('cleanup_runtime_stop_incomplete', status=409)

    failed = asyncio.create_task(failed_stop())
    await asyncio.gather(failed, return_exceptions=True)
    service.credential_cleanup_task = failed
    operation = dict(id='disconnect', action='credentials_disconnect') if operation_present else None
    row = dict(database_now=1000, mm_session=None, recovery_state={'credential_operation': operation})
    with patch('hummingbot.cli.credential_disconnect.DisconnectCoordinator') as coordinator:
        with pytest.raises(CredentialAdapterError, match='cleanup_runtime_stop_incomplete'):
            await service.observe_credential_operation(row)
        coordinator.assert_not_called()
    assert service.credential_cleanup_task is failed and failed.done()
    service.stop_core.assert_not_awaited()
