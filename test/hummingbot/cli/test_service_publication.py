"""Durable status publication must not occupy the engine event loop."""
import asyncio
import importlib
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.exc import OperationalError

from hummingbot.cli.service import ServiceHost
from hummingbot.client.config.runtime_config import RuntimeSettings
from hummingbot.core.bot_ownership import OwnershipLost


def host(monkeypatch, **env):
    # Production installs API models before observing. Do not spend the DB
    # worker handshake deadline importing their connector catalogue on a cold run.
    importlib.import_module('hummingbot.cli.admin_models')
    item = ServiceHost(RuntimeSettings.from_environment({'DATABASE_URL': 'postgresql://unused/test', **env}),
                       asyncio.Event(), MagicMock())
    item.hb = SimpleNamespace(trading_core=SimpleNamespace(strategy=None, connector_manager=SimpleNamespace(connectors={})))
    item.owner = MagicMock(owner_uuid='owner', generation=1, lost=False)
    item.owner.try_acquire.return_value = True
    item.owner.check_owner.return_value = dict(control_version=0, config_type='controller', config_file_path='test.yml',
                                               desired_state='stopped', recovery_state={}, mm_session=None)
    item.owner.observe_state = AsyncMock(side_effect=item.owner.check_owner)
    item.owner.prepare = AsyncMock()
    item.owner.observe_halt = AsyncMock(side_effect=lambda: bool(item.owner.check_owner.return_value['recovery_state'].get('halt')))
    item.applied_version = 0
    item.bootstrapped = True
    item.observer_progress_at = time.monotonic()
    item.snapshot = MagicMock(return_value={})
    item.poll_reconciliation = AsyncMock()
    item.poll_funding, item.poll_outflow = MagicMock(), MagicMock()
    item.stop_core = AsyncMock(return_value=True)
    monkeypatch.setattr('hummingbot.core.order_submission_guard.install_guard', lambda owner: None)
    return item


@pytest.mark.asyncio
@pytest.mark.parametrize('wait', [False, True])
async def test_status_publication_disconnect_retries_with_current_snapshot(monkeypatch, wait):
    item = host(monkeypatch)
    item.owner._read_owner_async = AsyncMock()
    item.owner.store.publish.side_effect = [OperationalError(None, None, OSError(), connection_invalidated=True), True]
    item.snapshot.return_value = {'phase': 'recovering'}
    await item.publish_status(0, wait=wait)
    await item._drain_publication()
    assert item._publication_task is None and item._published_lifecycle is None
    assert 'status_publication' in item.availability.incidents

    item.snapshot.return_value = {'phase': 'stopped'}
    await item.publish_status(1)
    assert 'status_publication' not in item.availability.incidents
    assert [call.kwargs['version'] for call in item.owner.store.publish.call_args_list] == [0, 1]
    assert [call.kwargs['status']['phase'] for call in item.owner.store.publish.call_args_list] == ['recovering', 'stopped']


@pytest.mark.asyncio
async def test_status_publication_disconnect_does_not_hide_ownership_loss(monkeypatch):
    item = host(monkeypatch)
    item.owner._read_owner_async = AsyncMock(side_effect=OwnershipLost('ownership lost'))
    item.owner.store.publish.side_effect = OperationalError(None, None, OSError(), connection_invalidated=True)
    with pytest.raises(OwnershipLost):
        await item.publish_status(0)
    assert item._publication_task is None and item._published_lifecycle is None


@pytest.mark.asyncio
async def test_slow_status_write_leaves_health_and_observation_polls_responsive(monkeypatch):
    item = host(monkeypatch)
    item.owner.check_owner.return_value['acknowledged_version'] = 0
    item.owner.store.publish.return_value = True
    await item.publish_status(0)
    item.snapshot.reset_mock()
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    threads = []
    loop_thread = threading.get_ident()

    def write(**fields):
        threads.append(threading.get_ident())
        entered.set()
        release.wait(3)
        finished.set()
        return True

    item.owner.store.publish.side_effect = write
    task = asyncio.create_task(item.observe_once())
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        assert not finished.is_set(), 'Publication occupied the event loop until the DB write completed'
        assert (await item.health(SimpleNamespace(path='/live'))).status == 200
        await asyncio.wait_for(asyncio.shield(task), .5)
        await asyncio.wait_for(item.observe_once(), .5)
        assert not finished.is_set()
        assert threads == [threads[0]] and threads[0] != loop_thread
        assert item.snapshot.call_count == 1
        assert item.poll_reconciliation.await_count == 2
        assert item.poll_funding.call_count == item.poll_outflow.call_count == 2
    finally:
        release.set()
        await task
        await item._drain_publication()


@pytest.mark.asyncio
@pytest.mark.parametrize('cold_session', [False, True])
async def test_slow_recovery_status_write_does_not_block_unchanged_observer_ticks(monkeypatch, cold_session):
    item = host(monkeypatch)
    row = item.owner.check_owner.return_value
    row['acknowledged_version'] = 0
    row['recovery_state'] = {'halt': True, 'recovery_operation': {'id': 'op', 'action': 'recovery_check'}}
    if cold_session:
        row['mm_session'] = {'id': 'stopped-session', 'status': 'stopped', 'catalogue': {'profiles': {}}}
    item.recovery_coordinator = SimpleNamespace(run=AsyncMock(), pending_failure=None)
    item.snapshot.side_effect = lambda: {'phase': item.phase}
    item.owner.store.publish.return_value = True
    await item.observe_once()
    assert item.phase == 'recovery_checking'
    assert item._published_lifecycle == item._publication_lifecycle(0)
    first = item.owner.store.publish.call_args.kwargs
    assert first['status']['phase'] == 'recovery_checking' and not first.get('require_snapshot_session')
    entered, release = threading.Event(), threading.Event()

    def write(**fields):
        entered.set()
        assert release.wait(3)
        return True

    item.owner.store.publish.side_effect = write
    task = asyncio.create_task(item.observe_once())
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        await asyncio.wait_for(asyncio.shield(task), .5)
        await asyncio.wait_for(item.observe_once(), .5)
        assert item.owner.store.publish.call_count == 2
        published = item.owner.store.publish.call_args.kwargs
        assert published['require_snapshot_session']
        if cold_session:
            assert published['status']['mm_session'] == {'id': 'stopped-session', 'status': 'stopped'}
            assert item.mm_session is None
        assert item._publication_task is not None and not item._publication_task.done()
    finally:
        release.set()
        await task
        await item._drain_publication()


@pytest.mark.asyncio
async def test_same_version_lifecycle_transition_retries_until_published(monkeypatch):
    item = host(monkeypatch)
    row = item.owner.check_owner.return_value
    row['acknowledged_version'] = 0
    item.phase = 'starting'
    item.snapshot.side_effect = lambda: {'phase': item.phase}
    item.owner.store.publish.side_effect = [True, False, True]
    await item.publish_status(0)

    row['recovery_state']['halt'] = True
    await item.observe_once()
    await item.observe_once()

    calls = item.owner.store.publish.call_args_list
    assert [call.kwargs['status']['phase'] for call in calls] == ['starting', 'halted', 'halted']
    assert all(not call.kwargs.get('require_snapshot_session') for call in calls)
    assert item._publication_task is None


@pytest.mark.asyncio
async def test_close_drains_periodic_publication_before_disposing_pool_after_owner_loss(monkeypatch):
    item = host(monkeypatch)
    item.engine = MagicMock()
    entered, release = threading.Event(), threading.Event()

    def write(**fields):
        entered.set()
        assert release.wait(3)
        return False

    item.owner.store.publish.side_effect = write
    await item.publish_status(0, wait=False)
    closing = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        item.owner.connection = None
        closing = asyncio.create_task(item.close())
        await asyncio.sleep(0)
        assert not closing.done()
        item.engine.dispose.assert_not_called()
        release.set()
        assert await closing
        item.engine.dispose.assert_called_once()
    finally:
        release.set()
        if closing is not None:
            await closing
        await item._drain_publication()


@pytest.mark.asyncio
async def test_slow_liquidity_restore_does_not_delay_normal_observer_ticks(monkeypatch):
    item = host(monkeypatch)
    session = SimpleNamespace(id='mm', generation=1, status='stopped', expires_at=None, step_expires_at=None,
                              step_index=0, request=SimpleNamespace(market_mode='spot'), catalogue=SimpleNamespace(markets={}))
    item.applied_mm_identity = (session.id, session.generation)
    item.owner.check_owner.return_value.update(config_type='mm-session', mm_session={'id': session.id},
                                               database_now=time.time(), acknowledged_version=0)
    item._validated_mm_session = lambda value: session
    item.capture_overview_observation = MagicMock()
    entered, release = threading.Event(), threading.Event()
    frame = {'session_id': session.id, '_overview_recovery': {'markets': {}}}

    def read():
        entered.set()
        assert release.wait(3)
        return frame

    item.owner.store.read_liquidity_checkpoint.side_effect = read
    monkeypatch.setattr('hummingbot.core.mm_liquidity.capture_liquidity', lambda item: item.liquidity_observer.frame)
    observation = asyncio.create_task(item.observe_once())
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        await asyncio.wait_for(asyncio.shield(observation), .5)
        await asyncio.wait_for(item.observe_once(), .5)
        item.owner.store.read_liquidity_checkpoint.assert_called_once()
        assert item.owner.store.publish.call_count >= 1
        assert item.poll_reconciliation.await_count == 2
        item.capture_overview_observation.assert_not_called()
        assert item.mm_liquidity_state is None

        release.set()
        await asyncio.wait_for(item._observer_wakeup.wait(), 1)
        await item.observe_once()
        assert item.mm_liquidity_state == frame
        item.capture_overview_observation.assert_called_once()
    finally:
        release.set()
        await asyncio.gather(observation, return_exceptions=True)
        if item._liquidity_restore_task is not None:
            await asyncio.gather(item._liquidity_restore_task, return_exceptions=True)
        await item._drain_publication()


@pytest.mark.asyncio
async def test_close_drains_checkpoint_restore_after_observer_cancellation(monkeypatch):
    item = host(monkeypatch)
    item.engine = MagicMock()
    item.mm_session = SimpleNamespace(id='session')
    item.owner.connection = None
    entered, release = threading.Event(), threading.Event()

    def read():
        entered.set()
        assert release.wait(3)
        return None

    item.owner.store.read_liquidity_checkpoint.side_effect = read
    observation = asyncio.create_task(item.capture_liquidity_observation())
    closing = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        observation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await observation
        closing = asyncio.create_task(item.close())
        await asyncio.sleep(0)
        assert not closing.done()
        item.engine.dispose.assert_not_called()
        release.set()
        assert await closing
        item.engine.dispose.assert_called_once()
        assert item._liquidity_restore_task is None
    finally:
        release.set()
        await asyncio.gather(observation, *([closing] if closing is not None else []), return_exceptions=True)


@pytest.mark.asyncio
async def test_cancelled_observer_cannot_release_owner_before_physical_publication_finishes(monkeypatch):
    item = host(monkeypatch)
    entered, release = threading.Event(), threading.Event()
    order = []

    def write(**fields):
        if not entered.is_set():
            entered.set()
            release.wait(1)
            order.append('first_committed')
        else:
            order.append('final_committed')
        return True

    item.owner.store.publish.side_effect = write
    item.owner.release.side_effect = lambda: order.append('owner_released')
    item.owner.check_owner.return_value = {'control_version': 0}
    observer = asyncio.create_task(item.publish_status(0))
    closing = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        observer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await observer
        closing = asyncio.create_task(item.close())
        await asyncio.sleep(.02)
        assert not closing.done()
        item.owner.release.assert_not_called()
        release.set()
        assert await closing
        assert order == ['first_committed', 'final_committed', 'owner_released']
    finally:
        release.set()
        await asyncio.gather(observer, *([closing] if closing else []), return_exceptions=True)


@pytest.mark.asyncio
async def test_status_snapshot_stays_on_loop_and_daily_cadence_is_applied_once(monkeypatch):
    item = host(monkeypatch)
    loop_thread = threading.get_ident()
    calls = []
    item.snapshot.side_effect = lambda: calls.append(threading.get_ident()) or {}
    item.owner.store.publish.side_effect = lambda **fields: True
    await item.publish_status(0)
    await item.publish_status(0)
    assert calls == [loop_thread, loop_thread]
    assert [c.kwargs['save_balances'] for c in item.owner.store.publish.call_args_list] == [True, False]


@pytest.mark.asyncio
async def test_overlapping_publications_never_overlap_physical_writes(monkeypatch):
    item = host(monkeypatch)
    state = dict(active=0, peak=0)
    lock = threading.Lock()

    def write(**fields):
        with lock:
            state['active'] += 1
            state['peak'] = max(state['peak'], state['active'])
        try:
            time.sleep(.03)
            return True
        finally:
            with lock:
                state['active'] -= 1

    item.owner.store.publish.side_effect = write
    await asyncio.gather(*(item.publish_status(version) for version in range(6)))
    assert state == {'active': 0, 'peak': 1}
    assert item.owner.store.publish.call_count == 6


@pytest.mark.asyncio
async def test_cancelled_waiter_still_propagates_physical_failure_to_shutdown(monkeypatch):
    item = host(monkeypatch)
    entered, release = threading.Event(), threading.Event()

    def write(**fields):
        entered.set()
        release.wait(2)
        raise OSError('injected commit failure')

    item.owner.store.publish.side_effect = write
    task = asyncio.create_task(item.publish_status(0))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        assert not await item.close()
        item.owner.release.assert_not_called()
        assert item.owner.store.publish.call_count == 1
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancellation_at_failed_write_completion_cannot_hide_failure_from_shutdown(monkeypatch):
    item = host(monkeypatch)
    writes = 0
    observer = None

    def write(**fields):
        nonlocal writes
        writes += 1
        if writes == 1:
            raise OSError('injected commit failure')
        return True

    def finished(physical_task):
        # Task callbacks run before the shield resumes its waiter. Reproduce
        # cancellation arriving in the same loop turn as the DB failure.
        physical_task.exception()
        observer.cancel()

    item.owner.store.publish.side_effect = write
    monkeypatch.setattr(item, '_publication_finished', finished)
    observer = asyncio.create_task(item.publish_status(0))
    with pytest.raises(asyncio.CancelledError):
        await observer
    assert not await item.close()
    item.owner.release.assert_not_called()
    assert writes == 1


@pytest.mark.asyncio
async def test_legacy_worker_receives_detached_snapshot_and_does_not_read_live_state(monkeypatch):
    item = host(monkeypatch, MM_REPORTING_MODE="legacy")
    entered, release = threading.Event(), threading.Event()
    live = {'balances': {'BTC': '1'}}
    received = []
    item.snapshot.side_effect = lambda: live

    def write(**fields):
        entered.set()
        release.wait(2)
        received.append(fields['status']['balances']['BTC'])
        return False  # A fenced rejection cannot advance the daily cadence.

    item.owner.store.publish.side_effect = write
    task = asyncio.create_task(item.publish_status(0))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        live['balances']['BTC'] = '2'
        release.set()
        await task
        assert received == ['1']
        assert item._daily_next_write_at == 0
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_legacy_json_normalization_leaves_loop_responsive_and_preserves_daily_failure(monkeypatch):
    from decimal import Decimal

    item = host(monkeypatch, MM_REPORTING_MODE="legacy")
    entered, release = threading.Event(), threading.Event()
    loop_thread = threading.get_ident()
    threads, received = [], []
    live = {'balances': {'BTC': Decimal('1.2500')}, 'rows': [{'count': 1}]}
    live['mm_liquidity'] = {'_coverage_buckets': {'spot': {'1000': [1000, 1001, 1., 1.]}}}
    item.snapshot.return_value = live
    from hummingbot.cli import service
    dumps = service.json.dumps

    def slow_json(*args, **kwargs):
        threads.append(threading.get_ident())
        entered.set()
        release.wait(2)
        return dumps(*args, **kwargs)

    def write(**fields):
        received.append(fields['status'].copy())
        fields['status']['daily_snapshot_error'] = 'OSError'
        return True

    monkeypatch.setattr(service.json, 'dumps', slow_json)
    item.owner.store.publish.side_effect = write
    task = asyncio.create_task(item.publish_status(0))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        assert threads == [threads[0]] and threads[0] != loop_thread
        assert not task.done()
        assert (await item.health(SimpleNamespace(path='/live'))).status == 200
        live['balances']['BTC'] = Decimal('9')
        live['rows'][0]['count'] = 9
        live['mm_liquidity']['_coverage_buckets']['spot']['1000'][2] = 0
        release.set()
        await task
        assert received == [{'balances': {'BTC': '1.2500'}, 'rows': [{'count': 1}],
                             'mm_liquidity': {'_coverage_buckets': {'spot': {'1000': [1000, 1001, 1., 1.]}}}}]
        assert item._daily_next_write_at == 0
        assert item._daily_retry_at > 0
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_shutdown_prevents_queued_publication_after_owner_release(monkeypatch):
    item = host(monkeypatch)
    entered, release = threading.Event(), threading.Event()
    writes = []

    def write(**fields):
        writes.append(fields['version'])
        entered.set()
        release.wait(2)
        return True

    item.owner.store.publish.side_effect = write
    item.owner.check_owner.return_value = {'control_version': 2}
    first = asyncio.create_task(item.publish_status(0))
    queued = closing = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        queued = asyncio.create_task(item.publish_status(1))
        await asyncio.sleep(0)
        closing = asyncio.create_task(item.close())
        await asyncio.sleep(.02)
        release.set()
        assert await closing
        await asyncio.gather(first, queued)
        assert writes == [0, 2]
        item.owner.release.assert_called_once()
        await item.publish_status(3)
        assert writes == [0, 2]
    finally:
        release.set()
        await asyncio.gather(first, *([queued] if queued else []), *([closing] if closing else []), return_exceptions=True)


@pytest.mark.asyncio
async def test_display_mailbox_coalesces_a_blocked_burst_and_does_not_block_stop(monkeypatch):
    from hummingbot.cli.display_publication import DisplayPublisher

    entered, release = threading.Event(), threading.Event()
    writes = []

    def blocked(frame):
        writes.append(frame['sequence'])
        entered.set()
        assert release.wait(4)
        return True

    publisher = DisplayPublisher(blocked)
    publisher.offer({'sequence': 1})
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        for sequence in range(2, 102):
            publisher.offer({'sequence': sequence})
        assert publisher.replaced == 99
        assert writes == [1]
    finally:
        release.set()
        await publisher.drain()
    assert writes == [1, 101]


@pytest.mark.asyncio
async def test_default_serializes_periodic_control_writes_during_active_session(monkeypatch):
    item = host(monkeypatch)
    item.running, item.phase = True, 'running'
    item.mm_session = SimpleNamespace(id='s', generation=1)
    entered, release = threading.Event(), threading.Event()

    def write(**fields):
        entered.set()
        assert release.wait(3)
        return True

    item.owner.store.publish.side_effect = write
    await item.publish_status(0, wait=False)
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        following = asyncio.create_task(item.publish_status(0, wait=False))
        await asyncio.sleep(0)
        assert not following.done()
    finally:
        release.set()
        await item._drain_publication()
    await following
    await item._drain_publication()
    await item._display_publisher.drain()
    assert item.owner.store.publish.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['display', 'split', 'outbox'])
@pytest.mark.parametrize('previous', ['unavailable', 'backfilling'])
async def test_funding_recovery_realigns_display_with_committed_reads(monkeypatch, mode, previous):
    # Funding starts just after the display tick. Every one-second frame
    # would see the previous read at age 1.02s and miss the fresh half-tick.
    clock = MagicMock(wraps=time)
    monkeypatch.setattr('hummingbot.cli.service.time', clock)
    item = host(monkeypatch, MM_REPORTING_MODE=mode)
    item.poll_reporting_outbox = MagicMock()
    item.owner.store.publish.return_value = True
    item.owner.store.publish_display.return_value = True
    item.funding.configured = True
    item.funding.state = dict(poll_interval_seconds=1, covered_until_ms=98980, last_success_ms=98980)
    item.funding.error = 'ValueError' if previous == 'unavailable' else None

    def snapshot(*, include_reporting=True):
        return dict(phase='stopped', running=False, funding_sync=item.funding.status(now_ms=int(clock.time() * 1000)),
                    balances={'BTC': '1'} if include_reporting else None)

    item.snapshot.side_effect = snapshot

    async def tick(now):
        clock.time.return_value = clock.monotonic.return_value = now
        await item.publish_status(0)
        await item._display_publisher.drain()
        assert 'funding_sync' not in item.owner.store.publish.call_args.kwargs['status']
        return [call.args[0]['display'] for call in item.owner.store.publish_display.call_args_list]

    first, = await tick(100)
    assert first['funding_sync']['state'] == previous
    item.funding.error = None
    item.funding.state.update(covered_until_ms=100000, last_success_ms=100000, pending={'after': '10'})
    assert await tick(100.25) == [first]  # A partial page is not recovery.
    item.funding.state['pending'] = None
    frames = await tick(100.51)
    assert [frame['funding_sync']['state'] for frame in frames] == [previous, 'observed']
    assert frames[-1]['funding_sync']['covered_until_ms'] == 100000
    assert frames[-1]['balances'] == {'BTC': '1'}
    assert await tick(101.02) == frames  # No extra write while the next poll starts.
    item.funding.state.update(covered_until_ms=101020, last_success_ms=101020)
    assert (await tick(101.53))[-1]['funding_sync']['covered_until_ms'] == 101020


@pytest.mark.asyncio
async def test_default_keeps_balances_off_control_and_schedules_daily_worker(monkeypatch):
    from hummingbot.model import reporting_outbox

    item = host(monkeypatch)
    assert item.reporting_mode == 'outbox'
    item.owner.store.publish.return_value = True
    item.owner.store.publish_display.return_value = True
    item.snapshot.return_value = dict(balances={'BTC': '1'}, running=True, phase='running')
    drain = MagicMock(return_value=dict(failed=0, oldest=0, pending=0, delivered=0))
    monkeypatch.setattr(reporting_outbox, 'drain', drain)
    await item.publish_status(0)
    await item._display_publisher.drain()
    await item._outbox_task
    assert 'balances' not in item.owner.store.publish.call_args.kwargs['status']
    assert item.owner.store.publish_display.call_args.args[0]['display']['balances'] == {'BTC': '1'}
    drain.assert_called_once_with(item.owner.store)


@pytest.mark.asyncio
async def test_split_control_does_not_wait_for_display_and_skips_private_copy(monkeypatch):
    item = host(monkeypatch)
    item.reporting_mode = 'split'
    item.running, item.phase = True, 'running'
    item.owner.store.publish.return_value = True
    entered, release = threading.Event(), threading.Event()
    frames = []

    def slow_display(frame):
        frames.append(frame)
        entered.set()
        assert release.wait(3)
        return True

    item.owner.store.publish_display.side_effect = slow_display
    frame = {'_coverage_history': {'spot': [1]}}
    item.snapshot.return_value = dict(running=True, phase='running', mm_liquidity=frame)
    try:
        await item.publish_status(0)
        assert await asyncio.to_thread(entered.wait, 1)
        frame['_coverage_history']['spot'].append(2)
        await asyncio.wait_for(item.publish_status(0), 1)
        item.running, item.phase = False, 'stopped'
        item.snapshot.return_value = dict(running=False, phase='stopped')
        await asyncio.wait_for(item.publish_status(1), 1)
        assert item.owner.store.publish.call_count == 3
        assert all('mm_liquidity' not in call.kwargs['status'] for call in item.owner.store.publish.call_args_list)
        assert frames[0]['display']['mm_liquidity']['_coverage_history']['spot'] == [1]
    finally:
        release.set()
        if getattr(item, '_display_publisher', None):
            await item._display_publisher.drain()
    assert [item['version'] for item in frames] == [0, 1]


@pytest.mark.asyncio
async def test_split_handoff_captures_final_display_before_releasing_owner(monkeypatch):
    item = host(monkeypatch)
    item.reporting_mode = 'split'
    item.owner.store.publish.return_value = True
    order = []

    def display(frame):
        order.append(('display', frame['display']['mm_overview']['sequence']))
        return True

    item.owner.store.publish_display.side_effect = display
    item.owner.release.side_effect = lambda: order.append(('release', None))
    item.snapshot.return_value = dict(mm_overview={'sequence': 1})
    await item.publish_status(0)
    await item._display_publisher.drain()
    item.snapshot.return_value = dict(mm_overview={'sequence': 2})
    assert await item.close()
    assert order == [('display', 1), ('display', 2), ('release', None)]


@pytest.mark.asyncio
async def test_split_publisher_detaches_observer_once_and_keeps_previous_frame(monkeypatch):
    from hummingbot.core import mm_liquidity

    item = host(monkeypatch)
    item.reporting_mode = 'split'
    item.liquidity_observer = mm_liquidity.LiquidityObserver()
    item.mm_session = SimpleNamespace(id='session', generation=1)
    observation = dict(session_id='session', status='running', started_at=1., generation=1, profile_id='fixed')
    frames = []

    def capture(host):
        return host.liquidity_observer.observe(observation, {}, now=len(frames) + 1., monotonic_now=len(frames) + 1.,
                                               owner_generation=1)

    copy = MagicMock(wraps=mm_liquidity.copy_liquidity_checkpoint)
    monkeypatch.setattr(mm_liquidity, 'copy_liquidity_checkpoint', copy)
    monkeypatch.setattr(mm_liquidity, 'capture_liquidity', capture)
    for _ in range(2):
        await item.capture_liquidity_observation()
        item.snapshot.return_value = dict(mm_liquidity=item.mm_liquidity_state)
        frames.append(item._prepare_status_publication(0)[0]['_display']['display']['mm_liquidity'])
    assert [frame['observed_at'] for frame in frames] == [1., 2.]
    assert copy.call_count == 2


@pytest.mark.asyncio
async def test_split_samples_opening_again_when_a_dispute_clears_between_frames(monkeypatch):
    item = host(monkeypatch)
    item.reporting_mode = 'split'
    item.running, item.phase = True, 'running'
    item.mm_session = SimpleNamespace(id='s', generation=1)
    item.owner.store.publish.return_value = True
    seen = []
    account = dict(account_id='wallet', environment='demo')
    balance = dict(currency='USDT', connector='okx', cash_balance='100', observed_at=time.time())

    def sample(*, include_reporting=True):
        seen.append(include_reporting)
        return dict(running=True, phase='running', mm_session=dict(id='s', status='running', started_at=1),
                    reporting=dict(active_connectors=['okx'], active_account_bindings={'okx': account},
                                   balance_conflict=len(seen) == 1,
                                   accounts=[dict(account, identity_verified=True, balances=[balance])]))

    item.snapshot.side_effect = sample
    await item.publish_status(0)
    await item.publish_status(0)
    await item.publish_status(0)
    await item._display_publisher.drain()
    assert seen == [True, True, False]
    assert [call.kwargs['save_balances'] for call in item.owner.store.publish.call_args_list] == [True, True, False]


@pytest.mark.asyncio
async def test_display_starts_between_observations_and_retries_a_busy_spare(monkeypatch):
    from sqlalchemy.exc import TimeoutError as PoolTimeout

    item = host(monkeypatch)
    item.reporting_mode = 'split'
    item.owner.store.publish.return_value = True
    delivered = threading.Event()
    attempts = []

    def write(frame):
        attempts.append(frame['sequence'])
        if len(attempts) == 1:
            raise PoolTimeout('spare checked out')
        delivered.set()
        return True

    item.owner.store.publish_display.side_effect = write
    await item.publish_status(0, wait=False)
    await item._publication_task
    try:
        # Simulate the gap before the next observer takes a DB connection.
        assert await asyncio.to_thread(delivered.wait, 1)
        assert len(attempts) == 2 and attempts[0] == attempts[1]
        assert item.owner.store.publish.call_count == 1
    finally:
        await item._drain_publication()
        await item._display_publisher.drain()
    assert item._display_publisher.published == 1
    assert item._display_publisher.failed == 0


@pytest.mark.asyncio
async def test_permanent_capacity_loss_drops_display_within_one_interval():
    from sqlalchemy.exc import TimeoutError as PoolTimeout

    from hummingbot.cli.display_publication import DisplayPublisher

    write = MagicMock(side_effect=PoolTimeout('full'))
    publisher = DisplayPublisher(write)
    publisher.offer({'sequence': 1})
    await asyncio.wait_for(publisher.drain(), 2)
    assert publisher.failed == 1
    assert 1 < write.call_count < 10


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['dispute', 'missing', 'cash_lost', 'new_currency', 'new_account', 'session',
                                    'new_day', 'timezone', 'cash_restored', 'fresh', 'interval', 'fenced', 'failed'])
async def test_daily_publication_reacts_to_new_evidence_not_temporary_gaps(monkeypatch, change):
    item = host(monkeypatch)
    item.reporting_mode = 'outbox'
    item.running, item.phase = True, 'running'
    item.mm_session = SimpleNamespace(id='s', generation=1)
    item.poll_reporting_outbox = MagicMock()
    identity = dict(account_id='wallet', environment='demo')
    rows = [dict(currency=asset, connector='okx', observed_at=time.time() - 1, cash_balance='100')
            for asset in ('LIFE', 'USDT')]
    account = dict(identity, identity_verified=True, balances=rows)
    report = dict(active_connectors=['okx'], active_account_bindings={'okx': identity}, accounts=[account])
    status = dict(running=True, phase='running', mm_session=dict(id='s', status='running', started_at=1),
                  reporting=report, reporting_timezone='UTC')
    item.snapshot.return_value = status
    if change == 'cash_restored':
        rows[0]['cash_balance'] = None
    if change == 'fresh':
        rows[0]['observed_at'] -= 120

    def publish(**fields):
        if item.owner.store.publish.call_count == 1:
            if change == 'failed':
                fields['status']['daily_snapshot_error'] = 'capture_deferred'
            return change != 'fenced'
        return True

    item.owner.store.publish.side_effect = publish

    async def frame():
        item._last_display = None
        await item.publish_status(0)
        if item._display_publisher is not None:
            await item._display_publisher.drain()
        return item.owner.store.publish.call_args.kwargs['save_balances']

    assert await frame()
    if change in ('dispute', 'missing', 'cash_lost'):
        report['balance_conflict'] = True
        rows[0]['present_in_latest_snapshot'] = change != 'missing'
        rows[0]['cash_balance'] = None if change == 'cash_lost' else '100'
        assert not await frame()
        report['balance_conflict'] = False
        rows[0].update(present_in_latest_snapshot=True, cash_balance='100')
        assert not await frame()
        assert item._display_publisher.published == 3
        return
    if change == 'new_currency':
        rows.append(dict(rows[1], currency='LINK'))
    elif change == 'new_account':
        account['account_id'] = identity['account_id'] = 'another'
    elif change == 'session':
        status['mm_session']['id'] = 'next'
    elif change == 'new_day':
        rows[0]['observed_at'] += 86400
    elif change == 'timezone':
        status['reporting_timezone'] = 'Asia/Ho_Chi_Minh'
    elif change == 'cash_restored':
        rows[0]['cash_balance'] = '10'
    elif change == 'fresh':
        rows[0]['observed_at'] = time.time() - 1
    elif change == 'interval':
        item._daily_next_write_at = 0
    elif change == 'failed':
        assert not await frame()
        item._daily_retry_at = 0
    assert await frame()
    assert not await frame()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["idle", "pending", "failure", "drain"])
async def test_outbox_idle_polls_back_off_only_after_a_successful_empty_read(monkeypatch, state):
    item = host(monkeypatch, MM_REPORTING_MODE='drain' if state == 'drain' else 'outbox')
    clock = MagicMock(wraps=time)
    monkeypatch.setattr('hummingbot.cli.service.time', clock)
    drain = MagicMock(return_value=dict(pending=int(state == 'pending'), failed=0, oldest=0, retrying=0, delivered=0))
    if state == 'failure':
        drain.side_effect = TimeoutError()
    monkeypatch.setattr('hummingbot.model.reporting_outbox.drain', drain)
    for tick in range(60):
        clock.monotonic.return_value = 1000 + tick
        item.poll_reporting_outbox()
        await item._outbox_task
    assert drain.call_count == (2 if state == 'idle' else 12)


@pytest.mark.asyncio
@pytest.mark.parametrize("during_read", [False, True])
@pytest.mark.parametrize("lost_reply", [False, True])
async def test_outbox_idle_deadline_cannot_hide_a_new_capture(monkeypatch, during_read, lost_reply):
    item = host(monkeypatch, MM_REPORTING_MODE='outbox')
    item.owner.store.publish.return_value = True
    if lost_reply:
        item.owner._read_owner_async = AsyncMock()
        item.owner.store.publish.side_effect = OperationalError(None, None, OSError(), connection_invalidated=True)
    item._offer_display = MagicMock()
    clock = MagicMock(wraps=time)
    monkeypatch.setattr('hummingbot.cli.service.time', clock)
    started, release = asyncio.Event(), asyncio.Event()

    async def read(*args):
        started.set()
        await release.wait()
        return dict(pending=0, failed=0, oldest=0, retrying=0, delivered=0)

    worker = AsyncMock(side_effect=read)
    monkeypatch.setattr('hummingbot.cli.display_publication.optional_write', worker)
    clock.monotonic.return_value = 1000
    item.poll_reporting_outbox()
    await asyncio.wait_for(started.wait(), 2)
    if not during_read:
        release.set()
        await item._outbox_task
    try:
        clock.monotonic.return_value = 1001
        await item.publish_status(0)
        assert item.owner.store.publish.call_args.kwargs['save_balances']
        assert ('status_publication' in item.availability.incidents) is lost_reply
    finally:
        release.set()
        await item._outbox_task
    assert worker.await_count == 1
    clock.monotonic.return_value = 1005
    item.poll_reporting_outbox()
    await item._outbox_task
    assert worker.await_count == 2
