"""Stopped recovery never owns a trading loop or an exchange write transport."""
import asyncio
import socket
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock

import pytest
from aiohttp import ClientPayloadError
from aioresponses import aioresponses
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeout

from hummingbot.cli import recovery_owner, recovery_runtime as module
from hummingbot.cli.admin_database import lost_database_reply, retryable_database_error
from hummingbot.cli.recovery_runtime import RecoveryCoordinator, RecoveryReader
from hummingbot.core import drawdown_rearm
from hummingbot.core.api_throttler.async_throttler import AsyncThrottler
from hummingbot.core.bot_ownership import BotOwnership, OwnershipLost
from hummingbot.core.recovery import RecoveryBlocked
from hummingbot.model.db_migration.postgres.io_deadline import DatabaseIOTimeout
from hummingbot.model.recovery_store import RecoveryStore


def coordinator(monkeypatch, *, action='recovery_check'):
    store = MagicMock()
    store.claim.return_value = {'id': 'op', 'action': action, 'payload': {}}
    store.snapshot.return_value = {'state': {'desired_state': 'stopped', 'control_version': 1, 'acknowledged_version': 1,
                                             'recovery_state': {'halt': True, 'reason': 'Strategy initialization/reconciliation failed; inspect sanitized logs.'}},
                                   'orders': [], 'fills': [], 'positions': [], 'bindings': []}
    store.operation_snapshot.side_effect = lambda _: store.snapshot()
    monkeypatch.setattr(module, 'RecoveryStore', lambda _: store)
    core = SimpleNamespace(strategy=None, _is_running=False, connector_manager=SimpleNamespace(connectors={}))
    host = SimpleNamespace(store=None, owner=MagicMock(submission_tasks=set(), transport_tasks=set(), terminal_tasks=set(),
                                                       _read_owner_async=AsyncMock(), _wait_owner_read=AsyncMock()),
                           hb=SimpleNamespace(trading_core=core), running=False, start_task=None, error='RecoveryRequired', halt_requested=True,
                           funding=SimpleNamespace(credentials_changed=AsyncMock()),
                           managed_credentials=SimpleNamespace(configs={}, reload=AsyncMock()), log=MagicMock())
    instance = RecoveryCoordinator(host)
    monkeypatch.setattr(module, 'verify_exchange', AsyncMock(return_value={'verified': True}))
    return instance, store


@pytest.mark.asyncio
@pytest.mark.parametrize('age', [60, 1801])
async def test_committed_range_progress_resumes_without_spending_failure_retries(monkeypatch, age):
    instance, store = coordinator(monkeypatch)
    now = datetime.now(timezone.utc)
    store.claim.return_value.update(created_at=now - timedelta(seconds=age), updated_at=now)
    store.prepare_ledger.return_value = None
    try:
        await instance.run('op')
        store.operation_snapshot.assert_not_called()
        module.verify_exchange.assert_not_awaited()
        store.defer_proof.assert_not_called()
        assert store.fail.called is (age > 1800)
        assert instance.host.owner.allow_new_orders is False
    finally:
        await instance.close()


@pytest.mark.asyncio
async def test_incomplete_ledger_preparation_defers_without_exchange_reads(monkeypatch):
    instance, store = coordinator(monkeypatch)
    store.prepare_ledger.return_value = False
    try:
        await instance.run('op')
        store.operation_snapshot.assert_not_called()
        module.verify_exchange.assert_not_awaited()
        store.defer_proof.assert_called_once_with(
            ANY, store.claim.return_value, 'recovery_check_unavailable', stage='waiting_for_storage')
        assert instance.host.owner.allow_new_orders is False
    finally:
        await instance.close()


@pytest.mark.asyncio
async def test_recovery_retries_unavailable_new_postgres_connection(monkeypatch):
    instance, store = coordinator(monkeypatch, action='recovery_reset')
    try:
        with socket.socket() as port:
            port.bind(('127.0.0.1', 0))  # Reserve the port without a listener.
            engine = create_engine(f'postgresql+psycopg2://postgres@127.0.0.1:{port.getsockname()[1]}/hbot_test_unavailable',
                                   connect_args={'connect_timeout': 1})
            try:
                with pytest.raises(OperationalError) as refused:
                    engine.connect()
            finally:
                engine.dispose()
        assert refused.value.statement is None and not refused.value.connection_invalidated
        assert not lost_database_reply(refused.value)
        store.operation_snapshot.side_effect = [refused.value, store.snapshot.return_value]

        await instance.run('op')

        assert store.operation_snapshot.call_count == 2
        store.fail.assert_not_called()
        store.finish_reset.assert_called_once()
        assert instance.host.log.warning.call_args.kwargs['extra']['reason_code'] == 'postgres_connect_unavailable'
        assert not instance.host.owner.allow_new_orders
    finally:
        await instance.close()


@pytest.mark.parametrize('statement, message, retry', [
    (None, 'connection to server failed: Connection refused', True),
    (None, 'connection to server failed: timeout expired', True),
    (None, 'connection to server failed: FATAL:  the database system is starting up', True),
    (None, 'connection to server failed: FATAL:  the database system is in recovery mode', True),
    (None, 'connection to server failed: FATAL: password authentication failed for user test', False),
    ('SELECT 1', 'connection to server failed: Connection refused', False),
])
def test_recovery_only_retries_transient_connect_failures(statement, message, retry):
    assert retryable_database_error(OperationalError(statement, {}, OSError(message))) is retry


@pytest.mark.asyncio
@pytest.mark.parametrize('pgcode', [None, '57P03'])
async def test_recovery_waits_for_new_postgres_sessions_during_startup(monkeypatch, pgcode):
    instance, store = coordinator(monkeypatch)
    error = RuntimeError('connection to server failed: FATAL:  the database system is starting up')
    error.pgcode = pgcode
    store.claim.side_effect = [OperationalError(None, None, error), store.claim.return_value]
    try:
        await instance.run('op')
        store.fail.assert_not_called()
        module.verify_exchange.assert_not_awaited()
        await instance.run('op')
        store.finish_check.assert_called_once()
        assert not instance.host.owner.allow_new_orders
    finally:
        await instance.close()


@pytest.mark.asyncio
async def test_owner_check_timeout_cancels_waiter_without_starting_another_read(monkeypatch):
    monkeypatch.setattr(recovery_owner, 'OWNER_CHECK_TIMEOUT_SECONDS', .25)
    entered, release, exited = asyncio.Event(), asyncio.Event(), asyncio.Event()
    prior_read = asyncio.create_task(release.wait())
    owner = SimpleNamespace(owner_uuid='owner', generation=1, _owner_read_task=prior_read, _read_owner_async=AsyncMock())

    async def wait_for_prior_read():
        entered.set()
        try:
            return await BotOwnership._wait_owner_read(owner)
        finally:
            exited.set()

    owner._wait_owner_read = wait_for_prior_read
    worker = recovery_owner.RecoveryOwner(owner)
    check = asyncio.create_task(asyncio.to_thread(worker.check_owner))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        with pytest.raises(TimeoutError):
            await check
        assert not prior_read.done()
        release.set()
        await asyncio.wait_for(exited.wait(), 1)
        assert await prior_read
        owner._read_owner_async.assert_not_awaited()
    finally:
        release.set()
        await asyncio.gather(check, prior_read, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['claim', 'record_failure'])
async def test_recovery_retries_storage_contention_without_replaying_a_reset(monkeypatch, stage):
    instance, store = coordinator(monkeypatch, action='recovery_reset')
    error = RuntimeError('temporary row lock')
    error.pgcode = '55P03'
    contention = OperationalError('', {}, error)
    if stage == 'claim':
        store.claim.side_effect = [contention, store.claim.return_value]
    else:
        store.finish_reset.side_effect = OSError('unknown commit outcome')
        store.fail.side_effect = [contention, None]
    try:
        await instance.run('op')
        if stage == 'claim':
            store.fail.assert_not_called()
            module.verify_exchange.assert_not_awaited()
        await instance.run('op')
        store.finish_reset.assert_called_once()
        module.verify_exchange.assert_awaited_once()
        assert store.claim.call_count == (2 if stage == 'claim' else 1)
        assert store.fail.call_count == (0 if stage == 'claim' else 2)
    finally:
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('cause', [DatabaseIOTimeout, OSError], ids=['io-timeout', 'connection-closed'])
async def test_observer_retries_failure_receipt_after_lost_reply_without_repeating_reset(monkeypatch, cause):
    from hummingbot.cli.service import ServiceHost

    instance, store = coordinator(monkeypatch, action='recovery_reset')
    host = instance.host
    host.recovery_task, host.recovery_coordinator = None, instance
    store.snapshot.return_value['mode'] = 'verified_checkpoint'
    monkeypatch.setattr(module, 'verify_segment', AsyncMock(return_value={'verified': True}))
    timeout = OperationalError('', {}, DatabaseIOTimeout(), connection_invalidated=True)
    store.finish_reset.side_effect = timeout
    store.fail.side_effect = [OperationalError('', {}, cause(), connection_invalidated=True), None]
    row = {'recovery_state': {'recovery_operation': {'id': 'op', 'action': 'recovery_reset'}}}
    try:
        await ServiceHost.observe_recovery_operation(host, row)
        await host.recovery_task
        assert instance.pending_failure == ('op', 'recovery_check_unavailable')
        await ServiceHost.observe_recovery_operation(host, row)
        await ServiceHost.observe_recovery_operation(host, row)
        await host.recovery_task
        await ServiceHost.observe_recovery_operation(host, row)
        assert instance.pending_failure is None and host.recovery_task is None
        store.finish_reset.assert_called_once()
        store.claim.assert_called_once()
        assert store.fail.call_count == 2
    finally:
        await instance.close()


@pytest.mark.asyncio
async def test_exchange_backoff_disconnect_does_not_drop_recovery_proof(monkeypatch):
    instance, store = coordinator(monkeypatch)
    store.snapshot.return_value['mode'] = 'verified_checkpoint'
    monkeypatch.setattr(module, 'verify_segment', AsyncMock(side_effect=RecoveryBlocked('recovery_exchange_unavailable')))
    store.defer_proof.side_effect = OperationalError(None, None, OSError(), connection_invalidated=True)
    try:
        await instance.run('op')
        store.fail.assert_not_called()
        store.defer_proof.assert_called_once()
        assert instance.checkpoint_resume == ('op', store.snapshot.return_value)
    finally:
        await instance.close()


@pytest.mark.asyncio
async def test_drawdown_rearm_keeps_proof_if_read_before_finalization_disconnects(monkeypatch):
    instance, store = coordinator(monkeypatch, action=drawdown_rearm.REARM)
    store.snapshot.return_value['mode'] = 'verified_checkpoint'
    monkeypatch.setattr(drawdown_rearm, 'blockers', lambda state: [])
    monkeypatch.setattr(module, 'verify_segment', AsyncMock(return_value={'verified': True, 'segmented': True}))
    store.get.side_effect = OperationalError(None, None, OSError(), connection_invalidated=True)
    try:
        await instance.run('op')
        store.fail.assert_not_called()
        store.defer_proof.assert_called_once()
        assert store.defer_proof.call_args.kwargs == {'stage': 'waiting_for_storage'}
        store.finish_drawdown.assert_not_called()
    finally:
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('action', drawdown_rearm.ACTIONS)
@pytest.mark.parametrize('code', ['timeout', 'recovery_exchange_unavailable', 'recovery_exchange_changed'])
async def test_drawdown_final_read_only_retries_transient_errors(monkeypatch, action, code):
    instance, store = coordinator(monkeypatch, action=action)
    snapshot = store.snapshot.return_value
    snapshot['mode'] = 'verified_checkpoint'
    progress = {'scan': 2}
    proof = {'verified': True, 'segmented': True}
    row = store.claim.return_value
    row.update(result={'_private': {'proof': progress}}, updated_at=datetime.now(timezone.utc))
    store.get.return_value = row
    monkeypatch.setattr(drawdown_rearm, 'blockers', lambda state: [])
    monkeypatch.setattr(module, 'verify_segment', AsyncMock(return_value=proof))
    mark = AsyncMock(side_effect=[TimeoutError() if code == 'timeout' else RecoveryBlocked(code), {}])
    monkeypatch.setattr(instance, '_drawdown_marks', mark)

    def finalize(owner, row, snapshot, verification, read_marks):
        read_marks()
        return True

    store.finish_drawdown.side_effect = finalize
    try:
        await instance.run('op')
        assert mark.await_count == 1 and instance.host.halt_requested
        assert not instance.host.owner.allow_new_orders
        if code == 'recovery_exchange_changed':
            store.defer_proof.assert_not_called()
            store.fail.assert_called_once_with(ANY, 'op', code)
        else:
            reason = 'recovery_timeout' if code == 'timeout' else code
            store.defer_proof.assert_called_once_with(ANY, row, reason, stage='waiting_for_exchange')
            store.fail.assert_not_called()
            await instance.run('op')
            assert mark.await_count == 2 and store.finish_drawdown.call_count == 2
            store.operation_snapshot.assert_called_once()
            assert not instance.host.owner.allow_new_orders
            assert instance.host.halt_requested is (action == drawdown_rearm.CHECK)
    finally:
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('status, retryable', [(504, True), (400, False)])
async def test_drawdown_book_preserves_http_status_for_retry(monkeypatch, status, retryable):
    from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    instance, _ = coordinator(monkeypatch, action=drawdown_rearm.CHECK)
    connector = OkxExchange(okx_api_key='offline', okx_secret_key='offline', okx_passphrase='offline', trading_required=False)
    connector._time_synchronizer.add_time_offset_ms_sample(0)
    reader = RecoveryReader(connector)
    instance.readers['okx'] = reader
    snapshot = {'positions': [dict(controller_id='spot', connector_name='okx', trading_pair='BTC-USDT', amount='1')]}
    url = await connector._api_request_url(path_url=drawdown_rearm.BOOK_PATH, is_auth_required=False)
    try:
        with aioresponses() as exchange:
            exchange.get(url + '?instId=BTC-USDT&sz=1', status=status, body='<html>Error</html>', content_type='text/html')
            with pytest.raises(OSError, match=f'HTTP status is {status}') as error:
                await instance._drawdown_marks(snapshot)
        assert module.transient_read(error.value) is retryable
    finally:
        await reader.close()
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('readback_fault', ['disconnect', 'owner_timeout'])
async def test_recovery_reset_reconciles_success_after_commit_and_receipt_read_failure(monkeypatch, readback_fault):
    from hummingbot.cli.service import ServiceHost

    instance, store = coordinator(monkeypatch, action='recovery_reset')
    host = instance.host
    host.recovery_task, host.recovery_coordinator, host.applied_version = None, instance, 1
    host.phase = 'recovering'
    old_recovery = host.owner.automatic_recovery
    lost_reply = OperationalError(None, None, OSError(), connection_invalidated=True)
    store.finish_reset.side_effect = lost_reply
    receipt = {'status': 'succeeded', 'action': 'recovery_reset', 'result': {'stage': 'recovered', 'verification': {}}}
    release = asyncio.Event()
    if readback_fault == 'owner_timeout':
        monkeypatch.setattr(recovery_owner, 'OWNER_CHECK_TIMEOUT_SECONDS', .25)
        host.owner._wait_owner_read.side_effect = release.wait

        def read_receipt(owner, *args):
            owner.check_owner()
            return receipt

        store.fail.side_effect = read_receipt
    else:
        store.fail.side_effect = [lost_reply, receipt]
    applying = {'recovery_state': {'recovery_operation': {'id': 'op', 'action': 'recovery_reset'}}}
    completed = {'recovery_state': {}, 'desired_state': 'stopped'}
    try:
        assert await ServiceHost.observe_recovery_operation(host, applying)
        await host.recovery_task
        assert instance.pending_failure is not None and host.halt_requested
        release.set()
        assert await ServiceHost.observe_recovery_operation(host, completed)
        assert await ServiceHost.observe_recovery_operation(host, completed)
        await host.recovery_task
        assert await ServiceHost.observe_recovery_operation(host, completed)
        assert not await ServiceHost.observe_recovery_operation(host, completed)
        assert host.owner.automatic_recovery is not old_recovery and not host.halt_requested
        assert host.phase == 'stopped' and host.error is None and host.applied_version is None
        assert not host.owner.allow_new_orders
        store.finish_reset.assert_called_once()
        assert store.fail.call_count == 2
    finally:
        release.set()
        await instance.close()


@pytest.mark.asyncio
async def test_claim_runs_off_the_event_loop_and_drains_when_cancelled(monkeypatch):
    instance, store = coordinator(monkeypatch)
    loop_thread = threading.get_ident()
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()

    def claim(owner):
        assert threading.get_ident() != loop_thread
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(2)
        owner.check_owner()

    store.claim.side_effect = claim
    task = asyncio.create_task(instance.run('op'))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        store.operation_snapshot.assert_not_called()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await instance.close()


@pytest.mark.asyncio
async def test_claim_cancelled_while_waiting_for_fresh_owner_proof_aborts_worker(monkeypatch):
    instance, store = coordinator(monkeypatch)
    entered, release = asyncio.Event(), asyncio.Event()
    cancelled = threading.Event()

    async def wait_for_owner_read():
        entered.set()
        await release.wait()

    def claim(owner):
        try:
            owner.check_owner()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    instance.host.owner._wait_owner_read.side_effect = wait_for_owner_read
    store.claim.side_effect = claim
    task = asyncio.create_task(instance.run('op'))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cancelled.is_set()
        instance.host.owner._read_owner_async.assert_not_awaited()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('beyond_page', [False, True])
async def test_pending_send_is_reported_before_position_replay_or_credential_loading(monkeypatch, beyond_page):
    instance, store = coordinator(monkeypatch)
    store.snapshot.return_value['orders'] = [] if beyond_page else [{'id': 'busy-order', 'creation_pending': True}]
    store.snapshot.return_value['pending_intents'] = beyond_page
    instance.host.managed_credentials = None
    replay = MagicMock(side_effect=AssertionError('Pending send cannot establish position proof'))
    monkeypatch.setattr(module, 'replay_positions', replay)
    try:
        await instance.run('op')
        assert store.fail.call_args.args[-1] == 'recovery_pending_intents'
        replay.assert_not_called()
        module.verify_exchange.assert_not_awaited()
        store.finish_reset.assert_not_called()
    finally:
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('complete', [False, True])
async def test_terminal_metadata_proof_waits_for_complete_checkpoint_scans(monkeypatch, complete):
    instance, store = coordinator(monkeypatch)
    snapshot = store.snapshot.return_value
    snapshot.update(mode='verified_checkpoint', terminal_orders=[dict(id='reviewed-order')])
    account_proof = dict(verified=True, segmented=True, scope='verified_checkpoint', pending_orders=0)
    passes = [account_proof, dict(account_proof)] if complete else [None]
    monkeypatch.setattr(module, 'verify_segment', AsyncMock(side_effect=passes))
    proof = AsyncMock(return_value=[dict(id='reviewed-order')])
    monkeypatch.setattr(module, 'verify_terminal_orders', proof)
    try:
        await instance.run('op')
        store.fail.assert_not_called()
        if complete:
            proof.assert_awaited_once_with(snapshot, {}, account_proof=account_proof)
            assert module.verify_segment.await_count == 2
            verification = store.finish_check.call_args.args[4]
            assert verification['terminal_order_changes'] == [dict(id='reviewed-order')]
            assert verification['orders_checked'] == 1
        else:
            assert module.verify_segment.await_count == 1
            proof.assert_not_awaited()
            store.finish_check.assert_not_called()
        store.finish_reset.assert_not_called()
        assert not instance.host.running and not instance.host.owner.allow_new_orders
    finally:
        await instance.close()


@pytest.mark.asyncio
async def test_account_change_during_terminal_reads_cannot_finalize_recovery(monkeypatch):
    instance, store = coordinator(monkeypatch)
    store.snapshot.return_value.update(mode='verified_checkpoint', terminal_orders=[dict(id='order')])
    monkeypatch.setattr(module, 'verify_segment', AsyncMock(side_effect=[
        dict(verified=True, scope='verified_checkpoint'), RecoveryBlocked('recovery_exchange_changed')]))
    monkeypatch.setattr(module, 'verify_terminal_orders', AsyncMock(return_value=[dict(id='order')]))
    try:
        await instance.run('op')
        assert store.fail.call_args.args[-1] == 'recovery_exchange_changed'
        store.finish_check.assert_not_called()
        store.finish_reset.assert_not_called()
        assert not instance.host.running and instance.host.halt_requested
    finally:
        await instance.close()


@pytest.mark.asyncio
async def test_segments_reuse_the_same_checkpoint_with_fresh_database_time(monkeypatch):
    instance, store = coordinator(monkeypatch)
    before = datetime.now(timezone.utc)
    after = before + timedelta(seconds=30)
    snapshot = store.snapshot.return_value
    snapshot.update(mode='verified_checkpoint')
    snapshot['state']['database_now'] = before
    row = store.claim.return_value
    monkeypatch.setattr(module, 'verify_segment', AsyncMock(side_effect=[None, dict(verified=True, scope='verified_checkpoint')]))
    try:
        await instance.run('op')
        store.claim.return_value = {**row, 'updated_at': after, 'result': {'_private': {'proof': {'pages': 100}}}}
        await instance.run('op')
        store.operation_snapshot.assert_called_once()
        resumed = module.verify_segment.await_args.args[0]
        assert resumed['state']['database_now'] == after and snapshot['state']['database_now'] == before
        store.finish_check.assert_called_once()
    finally:
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['recovery_check', 'recovery_reset'])
async def test_verified_completion_never_starts_trading(monkeypatch, action):
    instance, store = coordinator(monkeypatch, action=action)
    try:
        await instance.run('op')
        store.fail.assert_not_called()
        getattr(store, 'finish_check' if action == 'recovery_check' else 'finish_reset').assert_called_once()
        assert instance.host.running is False and instance.host.owner.allow_new_orders is False
        assert instance.host.hb.trading_core.strategy is None
        instance.host.funding.credentials_changed.assert_awaited_once()
        if action == 'recovery_reset':
            assert instance.host.error is None and instance.host.halt_requested is False
    finally:
        await instance.close()


@pytest.mark.asyncio
async def test_active_trading_core_blocks_without_contacting_exchange(monkeypatch):
    instance, store = coordinator(monkeypatch)
    instance.host.hb.trading_core.connector_manager.connectors['okx'] = object()
    try:
        await instance.run('op')
        assert store.fail.call_args.args[-1] == 'recovery_stop_incomplete'
        module.verify_exchange.assert_not_awaited()
        store.finish_check.assert_not_called()
    finally:
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['recovery_check', 'recovery_reset'])
@pytest.mark.parametrize('failure,reason', [(TimeoutError, 'recovery_timeout'),
                                            (ClientPayloadError, 'recovery_check_unavailable')])
async def test_complete_history_recovery_retries_a_transient_exchange_read(monkeypatch, action, failure, reason):
    instance, store = coordinator(monkeypatch, action=action)
    module.verify_exchange.side_effect = [failure(), {'verified': True}]
    finalizer = store.finish_check if action == 'recovery_check' else store.finish_reset
    try:
        await instance.run('op')
        store.defer_proof.assert_called_once_with(ANY, store.claim.return_value, reason,
                                                  stage='waiting_for_exchange')
        store.fail.assert_not_called()
        finalizer.assert_not_called()
        assert instance.host.halt_requested and not instance.host.owner.allow_new_orders

        await instance.run('op')
        assert module.verify_exchange.await_count == 2
        finalizer.assert_called_once()
        store.fail.assert_not_called()
        assert not instance.host.running and not instance.host.owner.allow_new_orders
    finally:
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('status', [503, 401])
async def test_perpetual_position_proof_retries_unavailable_exchange_only(monkeypatch, status):
    from hummingbot.core.recovery_exchange import verify_exchange

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    instance, store = coordinator(monkeypatch)
    snapshot = store.snapshot.return_value
    snapshot['state']['database_now'] = datetime.now(timezone.utc)
    snapshot['bindings'] = [dict(state='active', exchange='okx', connector='okx_perpetual', environment='demo', account_id='www:42')]
    instance.host.managed_credentials.configs = {'okx_perpetual': {}}
    positions_reads = 0

    async def get(*, path_url, **kwargs):
        nonlocal positions_reads
        if path_url == '/api/v5/account/positions':
            positions_reads += 1
            if positions_reads == 1:
                raise OSError(f'Error executing request GET. HTTP status is {status}.')
        account = dict(uid='42', acctLv='2', posMode='long_short_mode')
        return dict(code='0', data=[account] if path_url == '/api/v5/account/config' else [])

    connector = MagicMock(_api_get=AsyncMock(side_effect=get), trading_pair_symbol_map=AsyncMock(),
                          _web_assistants_factory=SimpleNamespace(close=AsyncMock()))
    connector.name = 'okx_perpetual'
    monkeypatch.setattr('hummingbot.connector.credential_adapters.read_only_connector', lambda *args: connector)
    monkeypatch.setattr(module, 'verify_exchange', verify_exchange)
    try:
        await instance.run('op')
        assert positions_reads == 1 and not instance.host.owner.allow_new_orders
        store.finish_check.assert_not_called()
        if status == 503:
            store.defer_proof.assert_called_once_with(ANY, store.claim.return_value, 'recovery_exchange_unavailable',
                                                      stage='waiting_for_exchange')
            await instance.run('op')
            assert positions_reads == 3
            store.finish_check.assert_called_once()
            store.fail.assert_not_called()
        else:
            store.defer_proof.assert_not_called()
            store.fail.assert_called_once()
    finally:
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('segmented', [False, True])
@pytest.mark.parametrize('status,venue_code,body_truncated', [
    (401, None, False), (403, None, False), (200, '50113', False),
    (429, None, False), (504, None, False), (401, None, True), (504, None, True), (200, None, True),
])
async def test_account_proof_retries_gateway_errors_but_reports_credential_rejections(
        monkeypatch, segmented, status, venue_code, body_truncated):
    from test.hummingbot.core.test_segmented_recovery import snapshot

    from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
    from hummingbot.core.recovery_exchange import verify_exchange
    from hummingbot.core.segmented_recovery import verify_segment
    from hummingbot.core.web_assistant.connections.data_types import RESTResponse

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    instance, store = coordinator(monkeypatch)
    if segmented:
        data = snapshot(0)
        data['state'].update(store.snapshot.return_value['state'])
        store.snapshot.return_value = data
    else:
        data = store.snapshot.return_value
        data['state']['database_now'] = datetime.now(timezone.utc)
        data['bindings'] = snapshot(0)['bindings']
    connector = OkxExchange(okx_api_key='offline', okx_secret_key='offline', okx_passphrase='offline', trading_required=False)
    connector._time_synchronizer.add_time_offset_ms_sample(0)
    instance.host.managed_credentials.configs = {'okx': {}}
    monkeypatch.setattr('hummingbot.connector.credential_adapters.read_only_connector', lambda *_: connector)
    monkeypatch.setattr(module, 'verify_segment', verify_segment)
    monkeypatch.setattr(module, 'verify_exchange', verify_exchange)
    url = await connector._api_request_url('/api/v5/account/config', is_auth_required=True)
    response = (dict(payload={'code': venue_code, 'msg': 'CANARY-credential-error'}) if venue_code
                else dict(body='<html>Error</html>', content_type='text/html'))
    if body_truncated:
        body_method = 'json' if status == 200 else 'text'
        monkeypatch.setattr(RESTResponse, body_method, AsyncMock(side_effect=ClientPayloadError('CANARY-incomplete-body')))
    if status == 429:
        response['headers'] = {'Retry-After': '45'}
    try:
        with aioresponses() as exchange:
            exchange.get(url, status=status, **response)
            await instance.run('op')
        if status in (429, 504) or status == 200 and body_truncated:
            delay = {'minimum_delay': 45} if status == 429 else {}
            store.defer_proof.assert_called_once_with(ANY, store.claim.return_value, 'recovery_exchange_unavailable',
                                                      stage='waiting_for_exchange', **delay)
            store.fail.assert_not_called()
        else:
            store.defer_proof.assert_not_called()
            store.fail.assert_called_once_with(ANY, 'op', 'recovery_credentials_unavailable')
        store.finish_check.assert_not_called()
        assert not instance.host.owner.allow_new_orders
        assert 'CANARY-credential-error' not in str(instance.host.log.mock_calls)
        assert 'CANARY-incomplete-body' not in str(instance.host.log.mock_calls)
    finally:
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('spot_status,perpetual_status', [(504, 401), (403, 504), (504, 503)])
async def test_parallel_account_proof_prefers_credential_failure_over_gateway_retry(monkeypatch, spot_status, perpetual_status):
    from test.hummingbot.core.test_segmented_recovery import snapshot

    from hummingbot.core.segmented_recovery import verify_segment

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    instance, store = coordinator(monkeypatch)
    data = snapshot(0)
    data['state'].update(store.snapshot.return_value['state'])
    data['bindings'].append({**data['bindings'][0], 'connector': 'okx_perpetual'})
    store.snapshot.return_value = data
    connectors = {}
    for name, status in [('okx', spot_status), ('okx_perpetual', perpetual_status)]:
        read = AsyncMock(side_effect=OSError(f'Error executing request GET. HTTP status is {status}.'))
        connectors[name] = SimpleNamespace(name=name, _api_get=read, throttler=MagicMock(),
                                           _web_assistants_factory=SimpleNamespace(close=AsyncMock()))
    instance.host.managed_credentials.configs = dict.fromkeys(connectors)
    monkeypatch.setattr('hummingbot.connector.credential_adapters.read_only_connector', lambda name, _: connectors[name])
    monkeypatch.setattr(module, 'verify_segment', verify_segment)
    try:
        await instance.run('op')
        for connector in connectors.values():
            connector._api_get.assert_awaited_once()
            connector._web_assistants_factory.close.assert_awaited_once()
        if spot_status >= 500 and perpetual_status >= 500:
            store.defer_proof.assert_called_once_with(ANY, store.claim.return_value, 'recovery_exchange_unavailable',
                                                      stage='waiting_for_exchange')
            store.fail.assert_not_called()
        else:
            store.fail.assert_called_once_with(ANY, 'op', 'recovery_credentials_unavailable')
            store.defer_proof.assert_not_called()
        store.finish_check.assert_not_called()
        assert not instance.host.owner.allow_new_orders
    finally:
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('scope,status', [('terminal', 504), ('pending_fill', 504), ('uncertain', 401), ('uncertain', 404), ('uncertain', 504)])
async def test_order_proof_preserves_http_failure_and_native_absence(monkeypatch, scope, status):
    from test.hummingbot.core.test_recovery_pending_fills import pending_orders
    from test.hummingbot.core.test_recovery_terminal import evidence

    from hummingbot.connector.credential_adapters import CredentialAdapterError
    from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
    from hummingbot.core.recovery_pending_fills import verify_pending_fills
    from hummingbot.core.recovery_terminal import verify_terminal_orders
    from hummingbot.core.recovery_uncertain import verify_uncertain_order
    from hummingbot.model.runtime_journal import credential_fingerprint

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    connector = OkxExchange(okx_api_key='offline', okx_secret_key='offline', okx_passphrase='offline', trading_required=False)
    connector._time_synchronizer.add_time_offset_ms_sample(0)
    reader = RecoveryReader(connector)
    if scope == 'pending_fill':
        _, data, _ = pending_orders(1)
        verifier, client_id, venue_id = verify_pending_fills, 'client-0', '1'
    elif scope == 'terminal':
        data, _, _, _, _ = evidence(monkeypatch)
        verifier, client_id, venue_id = verify_terminal_orders, 'order', 'venue-order'
    else:
        data = dict(id='order', pair='BTC-USDT', credential_fingerprint=credential_fingerprint(connector))
        verifier, client_id, venue_id = verify_uncertain_order, 'order', None
    url = await connector._api_request_url('/api/v5/trade/order', is_auth_required=True)
    params = f'?instId=BTC-USDT&clOrdId={client_id}' + (f'&ordId={venue_id}' if venue_id else '')
    response = (dict(payload={'code': '51603', 'data': []}) if scope == 'uncertain'
                else dict(body='<html>Gateway timeout</html>', content_type='text/html'))
    try:
        with aioresponses() as exchange:
            exchange.get(url + params, status=status, **response)
            if status == 404:
                assert await reader._api_get(path_url='/api/v5/trade/order', params={'instId': 'BTC-USDT', 'clOrdId': client_id},
                                             is_auth_required=True, return_err=True) == response['payload']
            else:
                code = 'exchange_credentials_rejected' if status == 401 else 'exchange_unavailable'
                with pytest.raises(CredentialAdapterError, match=code):
                    await verifier(data, {'okx': reader})
    finally:
        await reader.close()


@pytest.mark.asyncio
async def test_network_failure_sanitizes_error_and_preserves_halt(monkeypatch):
    instance, store = coordinator(monkeypatch)
    module.verify_exchange.side_effect = RuntimeError('CANARY-secret-transport-message')
    try:
        await instance.run('op')
        assert store.fail.call_args.args[-1] == 'recovery_check_unavailable'
        assert instance.host.halt_requested and instance.host.error == 'RecoveryRequired'
        assert 'CANARY' not in str(instance.host.log.mock_calls)
        details = instance.host.log.warning.call_args.kwargs['extra']
        assert details['recovery_stage'] == 'exchange_proof' and details['error_type'] == 'RuntimeError'
        store.finish_check.assert_not_called()
    finally:
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('error', [OwnershipLost('lost'), asyncio.CancelledError()])
async def test_cancellation_and_ownership_loss_cannot_clear_halt(monkeypatch, error):
    instance, store = coordinator(monkeypatch)
    module.verify_exchange.side_effect = error
    try:
        with pytest.raises(type(error)):
            await instance.run('op')
        store.finish_check.assert_not_called()
        store.finish_reset.assert_not_called()
        assert instance.host.halt_requested
    finally:
        await instance.close()


@pytest.mark.asyncio
async def test_reader_restricts_path_and_never_exposes_write_interface():
    connector = MagicMock(name='okx')
    connector._api_get = AsyncMock(return_value={'code': '0', 'data': []})
    reader = RecoveryReader(connector)
    assert not hasattr(reader, '_api_post')
    with pytest.raises(RecoveryBlocked, match='recovery_read_scope_invalid'):
        await reader._api_get(path_url='/api/v5/trade/order-algo')
    connector._api_get.assert_not_awaited()


@pytest.mark.asyncio
async def test_spot_account_position_read_uses_registered_conservative_bucket():
    connector = MagicMock()
    connector.name = 'okx'
    connector._api_get = AsyncMock(return_value={'code': '0', 'data': []})
    await RecoveryReader(connector)._api_get(path_url='/api/v5/account/positions')
    assert connector._api_get.call_args.kwargs['limit_id'] == '/api/v5/account/config'


@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['/api/v5/trade/fills', '/api/v5/trade/fills-history'])
async def test_both_recovery_readers_use_shared_fill_budget_instead_of_account_config(path):
    throttle = MagicMock()
    for name in ('okx', 'okx_perpetual'):
        connector = MagicMock()
        connector.name = name
        connector.throttler = AsyncThrottler([])

        async def request(*, limit_id, **kwargs):
            async with connector.throttler.execute_task(limit_id):
                return {'code': '0', 'data': []}

        connector._api_get = AsyncMock(side_effect=request)
        await RecoveryReader(connector, fill_throttle=throttle)._api_get(
            path_url=path, limit_id='/api/v5/account/config')
        assert connector._api_get.call_args.kwargs['limit_id'] == path
    assert [call.args for call in throttle.execute_task.call_args_list] == [(path,), (path,)]


@pytest.mark.asyncio
async def test_canceled_exchange_proof_closes_readers_without_db_repair(monkeypatch):
    instance, store = coordinator(monkeypatch)
    reader = SimpleNamespace(close=AsyncMock())

    async def cancel_proof(*args):
        instance.readers['okx'] = reader
        raise asyncio.CancelledError()

    module.verify_exchange.side_effect = cancel_proof
    try:
        with pytest.raises(asyncio.CancelledError):
            await instance.run('op')
        reader.close.assert_awaited_once()
        assert not instance.readers
        store.finish_reset.assert_not_called()
    finally:
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['recovery_check', 'recovery_reset'])
async def test_reviewed_reset_discards_old_automatic_scope_only_after_commit(monkeypatch, action):
    from hummingbot.core.automatic_recovery import AutomaticOrderRecovery
    instance, store = coordinator(monkeypatch, action=action)
    old = AutomaticOrderRecovery(instance.host.owner)
    old.status.update(phase='settled_stopped', reason_code='session_authority_changed')
    old.resume_scope = ('old-session', 1)
    old.bootstrap_orders = {'old-order': object()}
    instance.host.owner.automatic_recovery = old
    try:
        await instance.run('op')
        store.fail.assert_not_called()
        current = instance.host.owner.automatic_recovery
        if action == 'recovery_reset':
            assert current.status['phase'] == 'idle' and current.resume_scope is None
            assert not current.bootstrap_orders
        else:
            assert current is old and current.resume_scope == ('old-session', 1)
        assert not instance.host.owner.allow_new_orders and not instance.host.running
    finally:
        await instance.close()


@pytest.mark.asyncio
async def test_failed_reset_never_discards_automatic_scope_or_reopens_admission(monkeypatch):
    from hummingbot.core.automatic_recovery import AutomaticOrderRecovery
    instance, store = coordinator(monkeypatch, action='recovery_reset')
    old = AutomaticOrderRecovery(instance.host.owner)
    old.status.update(phase='settled_stopped')
    old.resume_scope = ('old-session', 1)
    instance.host.owner.automatic_recovery = old
    store.finish_reset.side_effect = IOError('uncertain commit')
    try:
        await instance.run('op')
        assert instance.host.owner.automatic_recovery is old
        assert old.resume_scope == ('old-session', 1) and instance.host.halt_requested
        assert not instance.host.owner.allow_new_orders
    finally:
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['automatic', 'terminal'])
async def test_review_requires_all_proof_workers_to_be_drained(monkeypatch, kind):
    from hummingbot.core.automatic_recovery import AutomaticOrderRecovery
    instance, store = coordinator(monkeypatch, action='recovery_reset')
    automatic = AutomaticOrderRecovery(instance.host.owner)
    instance.host.owner.automatic_recovery = automatic
    task = asyncio.create_task(asyncio.Event().wait())
    if kind == 'automatic':
        automatic.task = task
    else:
        instance.host.owner.terminal_tasks.add(task)
    try:
        await instance.run('op')
        assert store.fail.call_args.args[-1] == 'recovery_stop_incomplete'
        store.finish_reset.assert_not_called()
        module.verify_exchange.assert_not_awaited()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await instance.close()


@pytest.mark.asyncio
async def test_bulk_finalization_uses_async_physical_owner_check(monkeypatch):
    instance, store = coordinator(monkeypatch)
    loop_thread = threading.get_ident()
    entered, release = threading.Event(), threading.Event()
    checked = []

    async def physical_check(*, identity_only):
        assert identity_only
        checked.append(threading.get_ident())
        assert threading.get_ident() == loop_thread
        return {}

    def finish(owner, *args, **kwargs):
        assert threading.get_ident() != loop_thread
        entered.set()
        assert release.wait(2)
        owner.check_owner()

    instance.host.owner._read_owner_async.side_effect = physical_check
    store.finish_check.side_effect = finish
    task = asyncio.create_task(instance.run('op'))
    try:
        while not entered.is_set():
            await asyncio.sleep(.001)
        # The owner loop can process other work while the DB proof is blocked.
        await asyncio.sleep(.01)
        assert not task.done()
        release.set()
        await task
        assert checked and set(checked) == {loop_thread}
        instance.host.owner._wait_owner_read.assert_awaited_once()
        instance.host.owner.check_owner.assert_not_called()
        store.fail.assert_not_called()
    finally:
        release.set()
        await instance.close()


@pytest.mark.asyncio
async def test_cancelled_bulk_finalization_drains_without_clearing_halt(monkeypatch):
    import threading
    instance, store = coordinator(monkeypatch, action='recovery_reset')
    entered, release = threading.Event(), threading.Event()
    committed = []

    def finish(owner, *args):
        entered.set()
        assert release.wait(2)
        owner.check_owner()
        committed.append(True)

    store.finish_reset.side_effect = finish
    task = asyncio.create_task(instance.run('op'))
    try:
        while not entered.is_set():
            await asyncio.sleep(.001)
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not committed and instance.host.halt_requested
    finally:
        release.set()
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['recovery_check', 'recovery_reset'])
async def test_verified_checkpoint_has_time_to_finalize_after_a_long_scan(monkeypatch, action):
    instance, store = coordinator(monkeypatch, action=action)
    store.snapshot.return_value['mode'] = 'verified_checkpoint'
    monkeypatch.setattr(module, 'RECOVERY_TIMEOUT_SECONDS', .5)
    monkeypatch.setattr(module, 'verify_segment', AsyncMock(return_value={'verified': True, 'segmented': True}))
    final = getattr(store, 'finish_check' if action == 'recovery_check' else 'finish_reset')
    original_finish = instance.finish

    async def finish(function, *args, **kwargs):
        if function is final:
            await asyncio.sleep(.6)
        return await original_finish(function, *args, **kwargs)

    monkeypatch.setattr(instance, 'finish', finish)
    try:
        await instance.run('op')
        final.assert_called_once()
        store.fail.assert_not_called()
        store.defer_proof.assert_not_called()
        assert not instance.host.running and not instance.host.owner.allow_new_orders
    finally:
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['recovery_check', 'recovery_reset'])
@pytest.mark.parametrize('fault', ['one_timeout', 'repeated_timeout', 'one_io_timeout', 'repeated_io_timeout',
                                   'user_cancel', 'invalidated_statement', 'one_disconnect', 'repeated_disconnect', 'database_error'])
async def test_only_transient_snapshot_timeout_retries_before_proof(monkeypatch, action, fault):
    from hummingbot.model.db_migration.postgres.io_deadline import DatabaseIOTimeout

    instance, store = coordinator(monkeypatch, action=action)
    snapshot = store.snapshot.return_value
    original = RuntimeError('CANARY-private-snapshot-error')
    original.pgcode = 'XX000' if fault == 'database_error' else '57014'
    original.diag = SimpleNamespace(message_primary='canceling statement due to user request' if fault == 'user_cancel'
                                    else 'canceling statement due to statement timeout')
    if fault.endswith('io_timeout'):
        original = DatabaseIOTimeout('CANARY-private-response-timeout')
    if fault.endswith('disconnect'):
        original = OSError('CANARY-private-disconnect')
    invalidated = fault == 'invalidated_statement' or fault.endswith(('io_timeout', 'disconnect'))
    error = OperationalError('CANARY', {}, original, connection_invalidated=invalidated)
    succeeds = fault.startswith('one_')
    store.operation_snapshot.side_effect = [error, snapshot if succeeds else error]
    final = getattr(store, 'finish_check' if action == 'recovery_check' else 'finish_reset')
    try:
        await instance.run('op')
        assert store.operation_snapshot.call_count == (2 if fault.endswith(('timeout', 'disconnect')) else 1)
        assert not instance.host.running and not instance.host.owner.allow_new_orders
        assert 'CANARY' not in str(instance.host.log.mock_calls)
        if succeeds:
            module.verify_exchange.assert_awaited_once()
            final.assert_called_once()
            store.fail.assert_not_called()
            store.defer_proof.assert_not_called()
        else:
            module.verify_exchange.assert_not_awaited()
            final.assert_not_called()
            if fault in ('repeated_timeout', 'repeated_io_timeout', 'repeated_disconnect'):
                store.defer_proof.assert_called_once_with(ANY, store.claim.return_value, 'recovery_check_unavailable',
                                                          stage='waiting_for_storage')
                store.fail.assert_not_called()
            else:
                store.fail.assert_called_once()
                store.defer_proof.assert_not_called()
            assert instance.host.halt_requested
    finally:
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['one_timeout', 'persistent_timeout', 'changed_state'])
async def test_reset_confirmation_retries_only_transient_reads_before_exchange(monkeypatch, failure):
    from hummingbot.model.bot_state_store import ControlConflict

    instance, store = coordinator(monkeypatch, action='recovery_reset')
    timeout = OperationalError('', {}, DatabaseIOTimeout(), connection_invalidated=True)
    if failure == 'changed_state':
        store.validate_reset_snapshot.side_effect = ControlConflict('state changed', code='recovery_state_changed')
    else:
        store.validate_reset_snapshot.side_effect = [timeout, None if failure == 'one_timeout' else timeout]
    try:
        await instance.run('op')
        store.operation_snapshot.assert_called_once()
        assert store.validate_reset_snapshot.call_count == (1 if failure == 'changed_state' else 2)
        if failure == 'one_timeout':
            module.verify_exchange.assert_awaited_once()
            store.finish_reset.assert_called_once()
            store.fail.assert_not_called()
        else:
            instance.host.managed_credentials.reload.assert_not_awaited()
            store.finish_reset.assert_not_called()
            if failure == 'changed_state':
                assert store.fail.call_args.args[2:] == ('recovery_state_changed',)
                store.defer_proof.assert_not_called()
            else:
                store.defer_proof.assert_called_once_with(ANY, store.claim.return_value, 'recovery_check_unavailable',
                                                          stage='waiting_for_storage')
                store.fail.assert_not_called()
    finally:
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('read', ['operation_snapshot', 'validate_reset_snapshot'])
@pytest.mark.parametrize('persistent', [False, True])
async def test_reset_retries_pool_timeout_for_snapshot_and_confirmation(monkeypatch, read, persistent):
    instance, store = coordinator(monkeypatch, action='recovery_reset')
    timeout = PoolTimeout('temporary reader pool exhaustion')
    reader = getattr(store, read)
    second = store.snapshot.return_value if read == 'operation_snapshot' else None
    reader.side_effect = [timeout, timeout, second] if persistent else [timeout, second]
    try:
        await instance.run('op')
        assert reader.call_count == 2
        if persistent:
            module.verify_exchange.assert_not_awaited()
            store.finish_reset.assert_not_called()
            store.defer_proof.assert_called_once_with(ANY, store.claim.return_value, 'recovery_check_unavailable',
                                                      stage='waiting_for_storage')
            await instance.run('op')
            assert reader.call_count == 3
        module.verify_exchange.assert_awaited_once()
        store.finish_reset.assert_called_once()
        store.fail.assert_not_called()
        assert not instance.host.owner.allow_new_orders
    finally:
        await instance.close()


@pytest.mark.asyncio
async def test_snapshot_and_confirmation_each_get_an_independent_retry(monkeypatch):
    instance, store = coordinator(monkeypatch, action='recovery_reset')
    timeout = PoolTimeout('temporary reader pool exhaustion')
    snapshot = store.snapshot.return_value
    store.operation_snapshot.side_effect = [timeout, snapshot]
    store.validate_reset_snapshot.side_effect = [timeout, None]
    try:
        await instance.run('op')
        assert store.operation_snapshot.call_count == 2
        assert store.validate_reset_snapshot.call_count == 2
        assert instance.host.owner._read_owner_async.await_count == 3
        module.verify_exchange.assert_awaited_once()
        store.finish_reset.assert_called_once()
        store.fail.assert_not_called()
    finally:
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('durable_status', ['applying', 'succeeded', 'read_timeout'])
@pytest.mark.parametrize('cause', [DatabaseIOTimeout, OSError], ids=['io-timeout', 'connection-closed'])
async def test_checkpoint_check_resumes_after_a_lost_final_database_reply(monkeypatch, durable_status, cause):
    instance, store = coordinator(monkeypatch)
    store.snapshot.return_value['mode'] = 'verified_checkpoint'
    monkeypatch.setattr(module, 'verify_segment', AsyncMock(return_value={'verified': True, 'segmented': True}))
    lost_reply = OperationalError('', {}, cause(), connection_invalidated=True)
    store.finish_check.side_effect = lost_reply
    store.get.return_value = {'status': durable_status}
    if durable_status == 'read_timeout':
        store.get.side_effect = lost_reply
    try:
        await instance.run('op')
        store.finish_check.assert_called_once()
        store.fail.assert_not_called()
        assert store.defer_proof.call_count == (durable_status == 'applying')
        assert not instance.host.owner.allow_new_orders
    finally:
        await instance.close()


@pytest.mark.asyncio
async def test_checkpoint_check_resumes_after_receipt_transaction_rolls_back(monkeypatch):
    instance, store = coordinator(monkeypatch)
    store.snapshot.return_value['mode'] = 'verified_checkpoint'
    monkeypatch.setattr(module, 'verify_segment', AsyncMock(return_value={'verified': True, 'segmented': True}))
    cause = RuntimeError('serialization rollback')
    cause.pgcode = '40001'
    store.finish_check.side_effect = [OperationalError('', {}, cause), True]
    try:
        await instance.run('op')
        store.defer_proof.assert_called_once_with(ANY, store.claim.return_value, 'recovery_check_unavailable',
                                                  stage='waiting_for_storage')
        store.fail.assert_not_called()
        store.get.assert_not_called()  # The server reported rollback, so there is no lost receipt to read back.
        await instance.run('op')
        assert store.finish_check.call_count == 2
        assert instance.host.halt_requested and not instance.host.owner.allow_new_orders
    finally:
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['recovery_reset', drawdown_rearm.REARM])
async def test_recovery_retries_ownership_timeout_before_opening_final_transaction(monkeypatch, action):
    instance, store = coordinator(monkeypatch, action=action)
    instance.host.owner._wait_owner_read.side_effect = [recovery_owner.RecoveryOwnerTimeout(), None]
    finalizer, finish = store.finish_reset, RecoveryStore.finish_reset
    if action == drawdown_rearm.REARM:
        monkeypatch.setattr(drawdown_rearm, 'blockers', lambda state: [])
        monkeypatch.setattr(module, 'verify_segment', AsyncMock(return_value={'verified': True}))
        store.snapshot.return_value['mode'] = 'verified_checkpoint'
        store.get.return_value = {'result': {'_private': {'proof': {}}}}
        finalizer, finish = store.finish_drawdown, RecoveryStore.finish_drawdown
    finalizer.side_effect = lambda *args: finish(store, *args) if finalizer.call_count == 1 else True
    try:
        await instance.run('op')
        store.engine.begin.assert_not_called()
        store.fail.assert_not_called()
        store.defer_proof.assert_called_once_with(ANY, store.claim.return_value, 'recovery_timeout', stage='waiting_for_storage')
        assert instance.host.halt_requested and not instance.host.owner.allow_new_orders
        await instance.run('op')
        assert finalizer.call_count == 2 and not instance.host.halt_requested
    finally:
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['response-timeout', 'statement-timeout', 'user-cancel', 'control-lock-timeout',
                                   'pool-checkout', 'disconnect-during-read', 'check-ledger-lock'])
async def test_recovery_reuses_completed_proof_after_retryable_final_read_error(monkeypatch, fault):
    checking = fault == 'check-ledger-lock'
    instance, store = coordinator(monkeypatch, action='recovery_check' if checking else 'recovery_reset')
    snapshot = store.snapshot.return_value
    snapshot['mode'] = 'verified_checkpoint'
    progress = {'scan': 2}
    store.claim.return_value.update(result={'_private': {'proof': progress}}, updated_at=datetime.now(timezone.utc))
    verifier = AsyncMock(return_value={'verified': True, 'segmented': True})
    monkeypatch.setattr(module, 'verify_segment', verifier)
    lost_response = fault == 'response-timeout'
    cause = DatabaseIOTimeout('private detail') if lost_response else RuntimeError('private detail')
    if fault in ('control-lock-timeout', 'check-ledger-lock'):
        cause.pgcode = '55P03'
    elif fault in ('statement-timeout', 'user-cancel'):
        cause.pgcode = '57014'
        reason = 'user request' if fault == 'user-cancel' else 'statement timeout'
        cause.diag = SimpleNamespace(message_primary=f'canceling statement due to {reason}')
    error = OperationalError('private query', {}, cause, connection_invalidated=lost_response or fault == 'disconnect-during-read')

    def read(payload, connection=None, *, checked_snapshot=None):
        if connection is not None:
            assert checked_snapshot['mode'] == 'verified_checkpoint'
        if connection is not None and fault != 'control-lock-timeout':
            raise error
        return snapshot

    finalizer = store.finish_check if checking else store.finish_reset
    finalize = RecoveryStore.finish_check if checking else RecoveryStore.finish_reset

    def finish(*args, **kwargs):
        if finalizer.call_count == 1:
            return finalize(store, *args, **kwargs)
        return True

    store.operation_snapshot.side_effect = read
    store._read_for_finalization.side_effect = lambda *args: RecoveryStore._read_for_finalization(store, *args)
    finalizer.side_effect = finish
    if fault == 'control-lock-timeout':
        store._operation.side_effect = error
    if fault == 'pool-checkout':
        store.engine.begin.side_effect = PoolTimeout('checkout timed out')
    if checking:
        store._lock_checkpoint_proof.side_effect = error
    try:
        await instance.run('op')
        assert store._operation.call_count == (1 if fault == 'control-lock-timeout' else 0)
        assert not instance.host.owner.allow_new_orders
        if fault != 'user-cancel':
            store.defer_proof.assert_called_once()
            assert store.defer_proof.call_args.kwargs == {'stage': 'waiting_for_storage'}
            store.fail.assert_not_called()
            await instance.run('op')
            assert finalizer.call_count == 2
            assert store.operation_snapshot.call_count == (1 if checking or fault == 'pool-checkout' else 2)
            assert verifier.await_args_list[-1].args[3] == progress
            if not checking:
                assert instance.host.applied_version is None
        else:
            store.fail.assert_called_once()
            store.defer_proof.assert_not_called()
            finalizer.assert_called_once()
        assert 'private detail' not in str(instance.host.log.mock_calls)
    finally:
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['partial', 'timeout', 'network', 'commit_ack', 'invalid_evidence', 'final_commit', 'final_io_timeout'])
async def test_segmented_worker_retries_only_read_evidence_and_never_financial_finalization(monkeypatch, fault):
    from hummingbot.model.db_migration.postgres.io_deadline import DatabaseIOTimeout

    instance, store = coordinator(monkeypatch, action='recovery_reset')
    store.snapshot.return_value['mode'] = 'verified_checkpoint'
    cases = dict(timeout=TimeoutError(), network=OSError('CANARY-secret'),
                 commit_ack=OperationalError('CANARY', {}, OSError(), connection_invalidated=True),
                 invalid_evidence=RecoveryBlocked('recovery_fill_mismatch'))
    verifier = AsyncMock(return_value=None if fault == 'partial' else {'verified': True})
    if fault in cases:
        verifier.side_effect = cases[fault]
    if fault == 'final_commit':
        store.finish_reset.side_effect = OperationalError('CANARY', {}, Exception())
    if fault == 'final_io_timeout':
        store.finish_reset.side_effect = OperationalError('CANARY', {}, DatabaseIOTimeout(), connection_invalidated=True)
    monkeypatch.setattr(module, 'verify_segment', verifier)
    try:
        await instance.run('op')
        if fault in ('timeout', 'network', 'commit_ack'):
            store.defer_proof.assert_called_once()
            store.fail.assert_not_called()
        elif fault == 'partial':
            store.defer_proof.assert_not_called()
            store.fail.assert_not_called()
        else:
            store.defer_proof.assert_not_called()
            store.fail.assert_called_once()
        if fault in ('final_commit', 'final_io_timeout'):
            store.finish_reset.assert_called_once()
            assert store.operation_snapshot.call_count == 1
        else:
            store.finish_reset.assert_not_called()
        assert instance.host.halt_requested and not instance.host.running
        assert not instance.host.owner.allow_new_orders
        assert 'CANARY' not in str(instance.host.log.mock_calls)
    finally:
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['snapshot', 'exchange_proof'])
async def test_slow_snapshot_leaves_time_for_retry_and_checkpoint_exchange(monkeypatch, stage):
    instance, store = coordinator(monkeypatch)
    snapshot = store.snapshot.return_value
    snapshot['mode'] = 'verified_checkpoint'
    loop = asyncio.get_running_loop()
    deadline = MagicMock()
    deadline.when.return_value = loop.time() + 1
    deadline.reschedule.side_effect = lambda when: setattr(deadline.when, 'return_value', when)
    if stage == 'snapshot':
        cause = RuntimeError()
        cause.pgcode = '57014'
        cause.diag = SimpleNamespace(message_primary='canceling statement due to statement timeout')
        store.operation_snapshot.side_effect = [OperationalError('FETCH', {}, cause), snapshot]
    monkeypatch.setattr(module, 'verify_segment', AsyncMock(return_value=None))
    try:
        if stage == 'snapshot':
            await instance._read_snapshot_with_retry(store.claim.return_value, deadline)
            assert store.operation_snapshot.call_count == 2
        else:
            await instance._run('op', deadline)
            module.verify_segment.assert_awaited_once()
        assert deadline.when() - loop.time() >= module.RECOVERY_TIMEOUT_SECONDS - 2
    finally:
        await instance.close()
