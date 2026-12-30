"""The reporting DB boundary must not transfer private checkpoint histories."""
import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
from decimal import Decimal
from test.integration.postgres.test_ownership import owned as _owned
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from hummingbot.model.bot_state import BotLiquidityCheckpoint, BotState
from hummingbot.model.bot_state_store import BotStateStore
from hummingbot.model.db_migration.postgres.runner import bootstrap_postgres
from hummingbot.model.mm_event import MMEvent

owned = _owned


def large_status():
    return dict(phase='running', mm_overview=dict(observed_at=123, markets=[]),
                mm_liquidity=dict(session_id='session', generation=7, markets={},
                                  _coverage_history={'spot': []},
                                  _coverage_buckets={market: {
                                      str(second): [second, second + 1, 1., 1., 1., 1., 0., 0., 0., 0., 0.]
                                      for second in range(1800)} for market in ('spot', 'perpetual')},
                                  _overview_recovery={'markets': {market: {'recovered': [
                                      dict(key=f'{market}-{index}-' + 'x' * 64, timestamp=index, seconds=1.)
                                      for index in range(2000)]} for market in ('spot', 'perpetual')}},
                                  extra={'retained': True}), reporting={'accounts': []})


def prepare(engine, status):
    bootstrap_postgres(engine, auto_migrate=True)
    store = BotStateStore(engine, 'hummingbot')
    store.ensure()
    with engine.begin() as connection:
        connection.execute(update(BotState).values(status=status))
    return store


def publication_host(mode='legacy'):
    """Inline status tests require the legacy writer. None exercises the managed default."""
    from unittest.mock import MagicMock

    from hummingbot.cli.service import ServiceHost
    from hummingbot.client.config.runtime_config import RuntimeSettings

    env = {'DATABASE_URL': 'postgresql://unused/test'}
    if mode is not None:
        env['MM_REPORTING_MODE'] = mode
    settings = RuntimeSettings.from_environment(env)
    return ServiceHost(settings, asyncio.Event(), MagicMock())


@pytest.mark.parametrize('mode', ['legacy', None], ids=['legacy', 'default'])
def test_service_publication_worker_retains_full_restart_checkpoint(owned, monkeypatch, run_test_worker, mode):
    from hummingbot.core.bot_ownership import BotOwnership

    status = large_status()
    status['mm_liquidity']['markets'] = {'spot': {'best_bid': Decimal('123.4500')}}
    status['mm_liquidity']['_overview_recovery']['sample'] = Decimal('7.500')
    expected = json.loads(json.dumps(status, default=str))
    host = publication_host(mode)
    host.owner = owned.owner
    host.owner.store.reporting_mode = host.reporting_mode
    host.snapshot = lambda: status
    # The detached worker must not encode, decode and encode the same
    # private histories again before submitting the compressed checkpoint.
    encodes = []
    dumps = json.dumps

    def count_checkpoint(value, *args, **kwargs):
        if isinstance(value, dict) and ('_coverage_buckets' in value or '_coverage_buckets' in value.get('mm_liquidity', {})):
            encodes.append(threading.get_ident())
        return dumps(value, *args, **kwargs)

    async def publish():
        await host.publish_status(1)
        if mode is None:
            assert host.reporting_mode == 'outbox'
            await host._display_publisher.drain()
            await host._outbox_task
            assert host._display_publisher.published == 1

    with monkeypatch.context() as spy:
        spy.setattr(json, 'dumps', count_checkpoint)
        owned.loop.run_until_complete(publish())
    assert len(encodes) == 1 and encodes[0] != threading.get_ident()
    stored = owned.store.read()
    assert stored['acknowledged_version'] == 1
    assert stored['status']['mm_liquidity'] == expected['mm_liquidity']
    assert stored['status']['mm_overview'] == expected['mm_overview']
    # Normalization/DB metadata cannot mutate the engine's resident snapshot.
    assert status['mm_liquidity']['markets']['spot']['best_bid'] == Decimal('123.4500')
    assert 'mm_guard_observation' not in status

    # Restore the previous owner's packed reporting frame on a worker. Hold
    # the actual checkpoint SELECT to prove the engine loop can still run.
    host.mm_session = SimpleNamespace(id='session')
    monkeypatch.setattr('hummingbot.core.mm_liquidity.capture_liquidity', lambda host: host.liquidity_observer.frame)
    entered, release = threading.Event(), threading.Event()
    reads = []

    def hold_checkpoint_select(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith('SELECT') and 'bot_liquidity_checkpoints' in statement:
            reads.append((threading.get_ident(), statement))
            entered.set()
            assert release.wait(3)

    async def exercise_restore():
        restore = asyncio.create_task(host.capture_liquidity_observation())
        try:
            assert await run_test_worker(entered.wait, 2)
            assert not restore.done()
            assert len(reads) == 1 and reads[0][0] != threading.get_ident()
            assert 'bot_state.*' not in reads[0][1] and 'bot_state.mm_session' not in reads[0][1]
        finally:
            release.set()
            await restore

    owned.owner.release()
    successor = BotOwnership(owned.engine, 'hummingbot')
    assert successor.try_acquire() and successor.generation == owned.owner.generation + 1
    host.owner = successor
    event.listen(owned.engine, 'before_cursor_execute', hold_checkpoint_select)
    try:
        owned.loop.run_until_complete(exercise_restore())
    finally:
        event.remove(owned.engine, 'before_cursor_execute', hold_checkpoint_select)
        successor.release()
    assert host.mm_liquidity_state == expected['mm_liquidity']


def test_publication_excludes_private_history_before_driver_json_decode(pg_engine):
    status = large_status()
    assert len(json.dumps(status)) > 500_000
    store = prepare(pg_engine, status)
    decoded_bytes, statements = [], []

    def decode(raw):
        decoded_bytes.append(len(raw.encode()))
        return json.loads(raw)

    # This observes the actual DBAPI JSON decoder, before Python projection or
    # HTTP filtering can hide the bytes transferred through the hot read lane.
    reader = create_engine(pg_engine.url, json_deserializer=decode)
    event.listen(reader, 'before_cursor_execute', lambda *args: statements.append(args[2]))
    try:
        row = BotStateStore(reader, 'hummingbot').read(publication=True)
    finally:
        reader.dispose()
    assert len(statements) == 1
    assert decoded_bytes and max(decoded_bytes) < 64_000
    expected = large_status()
    for key in ('_coverage_history', '_coverage_buckets', '_overview_recovery'):
        expected['mm_liquidity'].pop(key)
    assert row['status'] == expected
    # The financial/owner read still receives the exact full checkpoint, and a
    # publication read does not rewrite or truncate durable restart evidence.
    assert store.read()['status'] == status
    assert store.read_liquidity_checkpoint() == status['mm_liquidity']


def test_failed_checkpoint_restore_can_retry_after_normal_publication(pg_engine, monkeypatch):
    from hummingbot.core.bot_ownership import BotOwnership
    from hummingbot.core.mm_liquidity import liquidity_view

    status = large_status()
    frame = status['mm_liquidity']
    frame['observed_at'] = time.time()
    session = dict(id=frame['session_id'], generation=frame['generation'], status='stopped')
    store = prepare(pg_engine, {})
    with pg_engine.begin() as connection:
        connection.execute(update(BotState).values(mm_session=session))
    previous = BotOwnership(pg_engine, 'hummingbot')
    assert previous.try_acquire()
    try:
        assert store.publish(owner_uuid=previous.owner_uuid, owner_generation=previous.generation,
                             version=0, status=status, save_balances=False)
    finally:
        previous.release()

    def fail_checkpoint_read(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith('SELECT') and 'bot_liquidity_checkpoints' in statement:
            raise OperationalError(statement, None, OSError('transient test checkpoint read'))

    async def observe():
        host = publication_host()
        host.owner = BotOwnership(pg_engine, 'hummingbot')
        assert host.owner.try_acquire()
        host.phase, host.mm_session = 'stopped', SimpleNamespace(**session)
        host.snapshot = lambda: dict(phase=host.phase, mm_session=session, mm_liquidity=host.mm_liquidity_state)
        row = dict(control_version=0, acknowledged_version=0, mm_session=session)
        try:
            event.listen(pg_engine, 'before_cursor_execute', fail_checkpoint_read)
            try:
                await host.capture_liquidity_observation()
                assert 'liquidity' in host.availability.incidents
            finally:
                event.remove(pg_engine, 'before_cursor_execute', fail_checkpoint_read)
            await host._publish_observed_status(row)
            assert store.read_liquidity_checkpoint() == frame
            assert liquidity_view(store.read(publication=True))['state'] == 'unavailable'
            await host.capture_liquidity_observation()
            assert host.mm_liquidity_state == frame and 'liquidity' not in host.availability.incidents
            host.mm_liquidity_state = {**frame, 'observed_at': time.time()}
            await host._publish_observed_status(row)
            await host._drain_publication()
            assert liquidity_view(store.read(publication=True))['state'] == 'observed'
        finally:
            host.owner.release()

    monkeypatch.setattr('hummingbot.core.mm_liquidity.capture_liquidity', lambda host: host.liquidity_observer.frame)
    asyncio.run(observe())


@pytest.mark.parametrize('checkout_race', [False, True])
def test_optional_checkpoint_yields_last_connection_to_status_publication(owned, monkeypatch, checkout_race):
    from hummingbot.model.db_migration.postgres import connection as postgres_connection

    status = large_status()
    frame = status['mm_liquidity']
    session = dict(id=frame['session_id'], generation=frame['generation'], status='stopped')
    with owned.engine.begin() as connection:
        connection.execute(update(BotState).values(mm_session=session))
    args = dict(owner_uuid=owned.owner.owner_uuid, owner_generation=owned.owner.generation, version=1)
    assert owned.store.publish(**args, status=status)
    checkpoint_reads = []

    def measure(connection, cursor, statement, parameters, context, executemany):
        if 'LEFT OUTER JOIN bot_liquidity_checkpoints' in statement:
            checkpoint_reads.append(statement)

    async def observe():
        host = publication_host()
        host.owner, host.phase = owned.owner, 'stopped'
        host.mm_session = SimpleNamespace(**session)
        host.snapshot = lambda: dict(phase=host.phase, mm_session=session, mm_liquidity=host.mm_liquidity_state)
        pool = owned.engine.pool
        with ExitStack() as held:
            slots_to_leave = 2 if checkout_race else 1
            for _ in range(pool.size() - pool.checkedout() - slots_to_leave):
                held.enter_context(owned.engine.connect())
            with monkeypatch.context() as pressure:
                if checkout_race:
                    checkout = postgres_connection.checkout_for_observation

                    def checkout_after_another_worker(engine):
                        held.enter_context(engine.connect())
                        return checkout(engine)

                    pressure.setattr(postgres_connection, 'checkout_for_observation', checkout_after_another_worker)
                await host.capture_liquidity_observation(wait=False)
                await asyncio.wait_for(host._observer_wakeup.wait(), 2)
                await host.capture_liquidity_observation()
            assert not checkpoint_reads and host.liquidity_observer is None
            assert 'liquidity' in host.availability.incidents
            await asyncio.wait_for(host._publish_observed_status(dict(control_version=1, acknowledged_version=1)), 2)
            assert host._published_lifecycle == host._publication_lifecycle(1)
        await host.capture_liquidity_observation()
        assert host.mm_liquidity_state == frame and len(checkpoint_reads) == 1
        assert 'liquidity' not in host.availability.incidents

    monkeypatch.setattr('hummingbot.core.mm_liquidity.capture_liquidity', lambda host: host.liquidity_observer.frame)
    event.listen(owned.engine, 'before_cursor_execute', measure)
    try:
        owned.loop.run_until_complete(observe())
    finally:
        event.remove(owned.engine, 'before_cursor_execute', measure)


@pytest.mark.parametrize('previous', ['packed', 'inline', 'other_session', 'outbox'])
@pytest.mark.parametrize('shutdown', [False, True])
def test_cold_recovery_publication_retains_matching_checkpoint(pg_engine, previous, shutdown):
    from unittest.mock import AsyncMock

    from hummingbot.core.bot_ownership import BotOwnership

    status = large_status()
    frame = status['mm_liquidity']
    row = dict(control_version=0, acknowledged_version=0,
               mm_session=dict(id='different' if previous == 'other_session' else frame['session_id'],
                               generation=8, status='stopped'))
    store = prepare(pg_engine, status if previous == 'inline' else {})
    with pg_engine.begin() as connection:
        connection.execute(update(BotState).values(mm_session=row['mm_session']))
    owner = BotOwnership(pg_engine, 'hummingbot')
    assert owner.try_acquire()
    try:
        if previous == 'outbox':
            store.reporting_mode = 'outbox'
        if previous != 'inline':
            assert store.publish(owner_uuid=owner.owner_uuid, owner_generation=owner.generation,
                                 version=0, status=status, save_balances=False)
        if previous == 'outbox':
            assert store.publish_display(dict(owner_uuid=owner.owner_uuid, owner_generation=owner.generation,
                                              version=0, revision=None, session=row['mm_session'], sequence=1,
                                              captured_at=time.time(), display=status,
                                              lifecycle=dict(phase='running', running=None)))
        assert store.read_liquidity_checkpoint() == frame
    finally:
        owner.release()

    successor = BotOwnership(pg_engine, 'hummingbot')
    assert successor.try_acquire()

    async def publish():
        host = publication_host(store.reporting_mode)
        host.owner, host.phase = successor, 'recovery_checking'
        successor.store.reporting_mode = host.reporting_mode
        host.snapshot = lambda: dict(phase=host.phase, mm_liquidity=host.mm_liquidity_state)

        async def publish_sample():
            host._last_display = None
            await host._publish_observed_status(row, recovery=True)
            await host._drain_publication()
            if host._display_publisher is not None:
                await host._display_publisher.drain()
                await host._outbox_task
                assert not host._display_publisher.failed

        for _ in range(2):  # First lifecycle publication, then the background refresh.
            await publish_sample()
            assert store.read()['status']['phase'] == 'recovery_checking'
            expected = None if previous == 'other_session' else frame
            assert store.read_liquidity_checkpoint() == expected
            assert host.mm_session is None and host.liquidity_observer is None
        if shutdown:
            host.stop_core = AsyncMock(return_value=True)
            assert await host.close()
            assert store.read()['status']['phase'] == 'stopping'
            assert store.read_liquidity_checkpoint() == expected
            return
        fresh = dict(session_id=row['mm_session']['id'], generation=8, markets={}, _coverage_history={})
        host.mm_liquidity_state = fresh
        await publish_sample()
        assert store.read_liquidity_checkpoint() == fresh

    try:
        asyncio.run(publish())
    finally:
        if successor.connection is not None:
            successor.release()


@pytest.mark.parametrize('liquidity', [None, 'legacy', [], [1], {}, {'public': 3}])
def test_publication_preserves_missing_and_non_object_checkpoints(pg_engine, liquidity):
    status = dict(phase='stopped', mm_liquidity=liquidity, other={'_coverage_buckets': 'unrelated'})
    store = prepare(pg_engine, status)
    assert store.read(publication=True)['status'] == status
    assert store.read()['status'] == status
    assert store.read_liquidity_checkpoint() == liquidity


def test_publication_preserves_status_without_liquidity(pg_engine):
    status = dict(phase='idle', unrelated={'_overview_recovery': 'retain'})
    store = prepare(pg_engine, status)
    assert store.read(publication=True)['status'] == status
    assert store.read()['status'] == status
    assert store.read_liquidity_checkpoint() is None


def test_private_checkpoint_is_written_before_the_ownership_lock_and_restored_atomically(owned):
    status = large_status()
    public_frame = {key: value for key, value in status['mm_liquidity'].items()
                    if not key.startswith('_')}
    args = dict(owner_uuid=owned.owner.owner_uuid, owner_generation=owned.owner.generation,
                version=1, save_balances=False)
    statements = []

    def measure(connection, cursor, statement, parameters, context, executemany):
        if context.execution_options.get('ownership_row_writer') == 'publication':
            statements.append(len(cursor.mogrify(statement, parameters)))

    event.listen(owned.engine, 'before_cursor_execute', measure)
    try:
        assert owned.store.publish(**args, status=status)
        with owned.engine.connect() as connection:
            raw = connection.scalar(select(BotState.status))
        assert raw['mm_liquidity'] == public_frame
        assert statements[0] < 16_000
        assert owned.store.read()['status'] == status
        assert owned.store.read(publication=True)['status'] == {**status, 'mm_liquidity': public_frame}

        updated = deepcopy(status)
        updated['mm_liquidity']['_coverage_buckets']['spot'].pop('0')
        with Session(owned.engine) as financial, financial.begin(), ThreadPoolExecutor(max_workers=1) as work:
            owned.owner.fence_session(financial, nowait=True)
            assert work.submit(owned.store.publish, **args, status=updated).result(timeout=3) is False
        assert owned.store.read()['status'] == status
        assert owned.store.publish(**args, status=updated)
        assert owned.store.read()['status'] == updated
    finally:
        event.remove(owned.engine, 'before_cursor_execute', measure)


def test_publication_preserves_bucket_deletions_and_types_across_a_cold_writer(owned):
    status = large_status()
    status['mm_liquidity'].pop('_overview_recovery')
    args = dict(owner_uuid=owned.owner.owner_uuid, owner_generation=owned.owner.generation,
                version=1, save_balances=False)
    assert owned.store.publish(**args, status=status)
    expected = deepcopy(status)
    buckets = expected['mm_liquidity']['_coverage_buckets']
    buckets['spot'].pop('0')
    buckets['spot']['1'][2] = True  # This is a different JSON value from 1.0.
    buckets['spot']['1800'] = [1800, 1801, 1., 0., 1., 0., 0., 0., 0., 0., 0.]
    buckets.pop('perpetual')
    cold_writer = BotStateStore(owned.engine, owned.store.bot_id)
    assert cold_writer.read()['status'] == status
    assert cold_writer.publish(**args, status=expected)
    assert owned.store.read()['status'] == expected
    assert owned.store.read()['status']['mm_liquidity']['_coverage_buckets']['spot']['1'][2] is True


def test_publication_rechecks_bucket_basis_after_speculative_work(owned, monkeypatch):
    from hummingbot.model.admin_store import AdminStore

    status = large_status()
    args = dict(owner_uuid=owned.owner.owner_uuid, owner_generation=owned.owner.generation,
                version=1, save_balances=False)
    assert owned.store.publish(**args, status=status)
    concurrent = deepcopy(status)
    concurrent['mm_liquidity']['_coverage_buckets']['spot'].pop('0')
    updated = deepcopy(status)
    updated['phase'] = 'waiting_for_mm_readiness'

    def replace_basis(*_):
        with owned.engine.begin() as connection:
            connection.execute(update(BotState).values(status=concurrent))

    with monkeypatch.context() as fault:
        fault.setattr(AdminStore, 'record_observation', staticmethod(replace_basis))
        assert owned.store.publish(**args, status=updated) is False
    assert owned.store.read()['status'] == concurrent
    assert owned.store.publish(**args, status=updated)
    assert owned.store.read()['status'] == updated


def test_changed_steady_checkpoint_needs_only_probe_and_final_fence(owned):
    status = large_status()
    args = dict(owner_uuid=owned.owner.owner_uuid, owner_generation=owned.owner.generation,
                version=1, save_balances=False)
    assert owned.store.publish(**args, status=status)
    status['mm_liquidity']['_coverage_buckets']['spot'].pop('0')
    statements = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        if 'bot_state' in statement or 'bot_liquidity_checkpoints' in statement:
            statements.append(statement)

    event.listen(owned.engine, 'before_cursor_execute', capture)
    try:
        assert owned.store.publish(**args, status=status)
    finally:
        event.remove(owned.engine, 'before_cursor_execute', capture)
    assert len(statements) == 2
    assert 'UPDATE bot_liquidity_checkpoints' in statements[0] and 'UPDATE bot_state' not in statements[0]
    assert 'UPDATE bot_state' in statements[1] and 'SKIP LOCKED' in statements[1]
    assert BotStateStore(owned.engine, owned.store.bot_id).read()['status'] == status


@pytest.mark.parametrize('reject', ['halt', 'rollover', 'authority', 'late_stop'])
def test_steady_checkpoint_rolls_back_with_rejected_status(owned, monkeypatch, reject):
    from hummingbot.model.admin_store import AdminStore

    status = large_status()
    session = dict(id='session', generation=7, profile_id='follow_market', status='running')
    status.update(running=True, mm_session=session)
    with owned.engine.begin() as connection:
        connection.execute(update(BotState).values(mm_session=session))
    args = dict(owner_uuid=owned.owner.owner_uuid, owner_generation=owned.owner.generation,
                version=1, save_balances=False, require_snapshot_session=True)
    assert owned.store.publish(**args, status=status)
    before = owned.store.read()
    status['mm_liquidity']['_coverage_buckets']['spot'].pop('0')

    def stop(*_):
        with owned.engine.begin() as connection:
            connection.execute(update(BotState).values(control_version=2))

    if reject == 'late_stop':
        monkeypatch.setattr(AdminStore, 'record_observation', staticmethod(stop))
    else:
        change = {'halt': dict(recovery_state=dict(halt=True)),
                  'rollover': dict(mm_session={**session, 'generation': 8}),
                  'authority': dict(owner_generation=owned.owner.generation + 1)}[reject]
        with owned.engine.begin() as connection:
            connection.execute(update(BotState).values(**change))
    assert not owned.store.publish(**args, status=status)
    after = BotStateStore(owned.engine, owned.store.bot_id).read()
    assert after['heartbeat'] == before['heartbeat']
    assert after['status'] == before['status']


def test_changed_checkpoint_is_packed_without_rebuilding_buckets_in_postgres(owned):
    status = large_status()
    args = dict(owner_uuid=owned.owner.owner_uuid, owner_generation=owned.owner.generation,
                version=1, save_balances=False)
    assert owned.store.publish(**args, status=status)
    status['mm_liquidity']['_coverage_buckets']['spot']['1'][2] = True
    writes = []

    def measure(connection, cursor, statement, parameters, context, executemany):
        if 'INSERT INTO bot_liquidity_checkpoints' in statement or 'UPDATE bot_liquidity_checkpoints' in statement:
            writes.append((statement, len(cursor.mogrify(statement, parameters))))

    event.listen(owned.engine, 'before_cursor_execute', measure)
    try:
        assert owned.store.publish(**args, status=status)
    finally:
        event.remove(owned.engine, 'before_cursor_execute', measure)
    assert len(writes) == 1
    statement, size = writes[0]
    assert 'UPDATE bot_liquidity_checkpoints' in statement
    assert 'ON CONFLICT' not in statement
    # The authority probe projects guard metadata before the update. The
    # checkpoint itself must still be a single prepacked parameter.
    checkpoint_update = statement[statement.index('UPDATE bot_liquidity_checkpoints'):]
    assert 'jsonb_set' not in statement and 'jsonb_build_object' not in checkpoint_update
    assert size < 80_000
    with owned.engine.connect() as connection:
        assert set(connection.scalar(select(BotLiquidityCheckpoint.payload))) == {'history_zlib_v1'}
    assert BotStateStore(owned.engine, owned.store.bot_id).read()['status'] == status
    assert owned.store.read()['status']['mm_liquidity']['_coverage_buckets']['spot']['1'][2] is True


def test_changed_checkpoint_cannot_overwrite_a_replaced_reference(owned, monkeypatch):
    status = large_status()
    args = dict(owner_uuid=owned.owner.owner_uuid, owner_generation=owned.owner.generation,
                version=1, save_balances=False)
    assert owned.store.publish(**args, status=status)
    previous = owned.store.read()['heartbeat']
    status['mm_liquidity']['_coverage_buckets']['spot'].pop('0')
    write = owned.store._write_liquidity_checkpoint

    def replace(*args, **kwargs):
        with owned.engine.begin() as connection:
            connection.execute(update(BotLiquidityCheckpoint).values(token='replacement'))
        return write(*args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(owned.store, '_write_liquidity_checkpoint', replace)
        assert not owned.store.publish(**args, status=status)
    with owned.engine.connect() as connection:
        assert connection.scalar(select(BotLiquidityCheckpoint.token)) == 'replacement'
        assert connection.scalar(select(BotState.heartbeat)) == previous
    # A subsequent publication with a fresh basis repairs the missing reference.
    assert owned.store.publish(**args, status=status)
    assert owned.store.read()['status'] == status


def test_locked_private_checkpoint_does_not_stall_publication_or_advance_heartbeat(owned):
    status = large_status()
    args = dict(owner_uuid=owned.owner.owner_uuid, owner_generation=owned.owner.generation,
                version=1, save_balances=False)
    assert owned.store.publish(**args, status=status)
    previous = owned.store.read()
    changed = deepcopy(status)
    changed['mm_liquidity']['_coverage_buckets']['spot'].pop('0')

    def extend_lock_wait(connection, cursor, statement, parameters, context, executemany):
        if 'INSERT INTO bot_liquidity_checkpoints' in statement or 'UPDATE bot_liquidity_checkpoints' in statement:
            cursor.execute("SET LOCAL lock_timeout='8s'")
            cursor.execute("SET LOCAL statement_timeout='9s'")

    event.listen(owned.engine, 'before_cursor_execute', extend_lock_wait)
    try:
        with ThreadPoolExecutor(max_workers=1) as worker, owned.engine.begin() as blocker:
            blocker.execute(select(BotLiquidityCheckpoint.bot_id).with_for_update()).one()
            pending = worker.submit(owned.store.publish, **args, status=changed)
            assert pending.result(timeout=3) is False
            assert owned.store.read()['heartbeat'] == previous['heartbeat']
            assert owned.store.read()['status'] == previous['status']
    finally:
        event.remove(owned.engine, 'before_cursor_execute', extend_lock_wait)
    assert owned.store.publish(**args, status=changed)
    assert owned.store.read()['status'] == changed


def test_unchanged_private_checkpoint_is_reused_only_with_its_durable_reference(owned):
    status = large_status()
    args = dict(owner_uuid=owned.owner.owner_uuid, owner_generation=owned.owner.generation,
                version=1, save_balances=False)
    assert owned.store.publish(**args, status=status)
    writes = []

    def measure(connection, cursor, statement, parameters, context, executemany):
        if 'INSERT INTO bot_liquidity_checkpoints' in statement or 'UPDATE bot_liquidity_checkpoints' in statement:
            writes.append(statement)

    status['phase'] = 'waiting_for_mm_readiness'
    event.listen(owned.engine, 'before_cursor_execute', measure)
    try:
        assert owned.store.publish(**args, status=status)
        assert not writes
        assert owned.store.read()['status'] == status
        with owned.engine.begin() as connection:
            connection.execute(BotLiquidityCheckpoint.__table__.delete())
        assert owned.store.publish(**args, status=status)
    finally:
        event.remove(owned.engine, 'before_cursor_execute', measure)
    assert len(writes) == 1
    assert owned.store.read()['status'] == status


def test_publication_stages_checkpoint_before_locking_authority(owned):
    status = large_status()
    status['mm_session'] = dict(id='session', generation=7)
    args = dict(owner_uuid=owned.owner.owner_uuid, owner_generation=owned.owner.generation,
                version=1, save_balances=False)
    with owned.engine.begin() as connection:
        connection.execute(update(BotState).values(mm_session={**status['mm_session'], 'profile_id': 'follow_market'}))
    assert owned.store.publish(**args, status=status)
    status['phase'] = 'waiting_for_mm_readiness'
    status['mm_liquidity']['_coverage_buckets']['spot'].pop('0')
    with owned.engine.begin() as connection:
        connection.execute(text('''
            CREATE FUNCTION pause_checkpoint_write() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                PERFORM pg_advisory_xact_lock(76135);
                RETURN NEW;
            END;
            $$;
            CREATE TRIGGER pause_checkpoint_write BEFORE UPDATE ON bot_liquidity_checkpoints
            FOR EACH ROW EXECUTE FUNCTION pause_checkpoint_write()
        '''))

    with ThreadPoolExecutor(max_workers=1) as work:
        with owned.engine.begin() as blocker:
            blocker.execute(text('SELECT pg_advisory_xact_lock(76135)'))
            pending = work.submit(owned.store.publish, **args, status=status)
            deadline = time.monotonic() + 1
            while not blocker.scalar(text("SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype='advisory' "
                                          "AND classid=0 AND objid=76135 AND NOT granted)")):
                assert time.monotonic() < deadline and not pending.done(), 'The staged checkpoint did not block'
                time.sleep(.01)
            with Session(owned.engine) as session, session.begin():
                owned.owner.fence_session(session, nowait=True)
                session.execute(select(BotState.bot_id).with_for_update(nowait=True)).one()
        assert pending.result(timeout=3)


@pytest.mark.parametrize('writers', [1, 2])
def test_guard_writeback_does_not_decode_private_previous_checkpoint(owned, writers):
    session = dict(id='session', generation=7, profile_id='follow_market')
    public = dict(phase='running', mm_session=dict(id='session', generation=7),
                  mm_markets=[dict(market='spot', ready=True, reason=None)])
    args = dict(owner_uuid=owned.owner.owner_uuid, owner_generation=owned.owner.generation,
                version=1, save_balances=False)
    with owned.engine.begin() as connection:
        connection.execute(update(BotState).values(mm_session=session))
    assert owned.store.publish(**args, status=deepcopy(public))
    guard = owned.store.read()['status']['mm_guard_observation']
    old = large_status()
    old.update(public)
    old['mm_guard_observation'] = guard
    assert len(json.dumps(old)) > 500_000
    with owned.engine.begin() as connection:
        connection.execute(update(BotState).values(status=old))

    def events():
        with owned.engine.connect() as connection:
            return list(connection.execute(select(MMEvent.payload).where(
                MMEvent.event_type == 'guard_changed').order_by(MMEvent.id)).scalars())

    before = events()
    new = deepcopy(old)
    new['mm_markets'][0].update(ready=False, reason='inventory_limit')
    # The database observation must win over missing/stale incoming metadata.
    new.pop('mm_guard_observation')
    decoded_bytes = []

    def decode(raw):
        decoded_bytes.append(len(raw.encode()))
        return json.loads(raw)

    reader = create_engine(owned.engine.url, json_deserializer=decode)
    try:
        with ThreadPoolExecutor(max_workers=writers) as pool:
            futures = [pool.submit(BotStateStore(reader, 'hummingbot').publish,
                                   **args, status=deepcopy(new)) for _ in range(writers)]
            published = [future.result(timeout=10) for future in futures]
            assert any(published)
            # Concurrent optimistic publications may lose their final basis or
            # yield to a locked row. Retry the skipped observation after both
            # transactions finish; duplicate guard history must still be absent.
            for committed in published:
                if not committed:
                    assert BotStateStore(reader, 'hummingbot').publish(**args, status=deepcopy(new))
        after = events()
        assert len(after) == len(before) + 1
        assert after[-1]['market'] == 'spot'
        assert after[-1]['previous']['ready'] is True
        assert after[-1]['current']['ready'] is False
        assert after[-1]['current']['reason'] == 'inventory_limit'
        stored = owned.store.read()['status']
        assert stored['mm_guard_observation']['sequence'] == guard['sequence'] + 1
        assert stored['mm_liquidity'] == new['mm_liquidity']
        repeated = deepcopy(new)
        repeated['mm_guard_observation'] = {'sequence': 99999}
        assert BotStateStore(reader, 'hummingbot').publish(**args, status=repeated)
        assert len(events()) == len(after)
        assert repeated['mm_guard_observation'] == stored['mm_guard_observation']
        assert owned.store.read()['status']['mm_liquidity'] == old['mm_liquidity']
        assert decoded_bytes and max(decoded_bytes) < 64_000
    finally:
        reader.dispose()


@pytest.mark.parametrize('stale', ['owner', 'generation', 'version'])
def test_guard_writeback_projection_retains_authority_fences(owned, stale):
    with owned.engine.begin() as connection:
        connection.execute(update(BotState).values(status=large_status()))
    args = dict(owner_uuid=owned.owner.owner_uuid, owner_generation=owned.owner.generation,
                version=1, save_balances=False)
    if stale == 'owner':
        args['owner_uuid'] += '-stale'
    elif stale == 'generation':
        args['owner_generation'] += 1
    else:
        args['version'] += 1
    with owned.engine.connect() as connection:
        before = dict(connection.execute(select(BotState.__table__)).mappings().one())
    assert owned.store.publish(**args, status={'phase': 'running'}) is False
    with owned.engine.connect() as connection:
        after = dict(connection.execute(select(BotState.__table__)).mappings().one())
    assert after == before


@pytest.mark.parametrize('concurrent_action', ['financial_fence', 'stop'])
def test_large_publication_encoding_does_not_hold_trading_authority_lock(owned, concurrent_action):
    entered, release = threading.Event(), threading.Event()
    previous_status = owned.store.read()['status']
    status = large_status()
    status['encoding_witness'] = True

    def encode(value):
        if isinstance(value, dict) and value.get('encoding_witness'):
            entered.set()
            assert release.wait(5), 'Publication encoding was not released'
        return json.dumps(value)

    writer = create_engine(owned.engine.url, json_serializer=encode)
    args = dict(owner_uuid=owned.owner.owner_uuid, owner_generation=owned.owner.generation,
                version=1, status=status, save_balances=False)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(BotStateStore(writer, 'hummingbot').publish, **args)
            try:
                assert entered.wait(5)
                # This is the actual financial transaction's ownership fence,
                # not an unrelated-row write or a mock of lock acquisition.
                if concurrent_action == 'financial_fence':
                    with Session(owned.engine) as session, session.begin():
                        owned.owner.fence_session(session)
                else:
                    assert owned.store.control(expected_version=1, desired_state='stopped') == 2
            finally:
                release.set()
            assert future.result(timeout=10) is (concurrent_action == 'financial_fence')
        stored = owned.store.read()
        if concurrent_action == 'financial_fence':
            assert stored['status']['mm_liquidity'] == status['mm_liquidity']
            assert stored['acknowledged_version'] == 1
        else:
            assert stored['control_version'] == 2 and stored['acknowledged_version'] == 0
            assert stored['status'] == previous_status
    finally:
        writer.dispose()
