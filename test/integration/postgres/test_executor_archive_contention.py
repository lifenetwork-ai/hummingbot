import asyncio
import threading
from test.integration.postgres.test_automatic_recovery import executor_info, orchestrator
from test.integration.postgres.test_ownership import owned as owned_fixture
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from aiohttp import web
from sqlalchemy import event, text

from hummingbot.cli.service import ServiceHost
from hummingbot.cli.service_processes import probe_health
from hummingbot.core.engine_diagnostics import EngineDiagnostics
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executor_actions import StoreExecutorAction
from hummingbot.strategy_v2.models.executors import CloseType

owned = owned_fixture


@pytest.mark.parametrize('stage', ['insert', 'commit'])
def test_slow_executor_archive_keeps_probe_live_and_publishes_only_after_commit(owned, stage, run_test_worker):
    runtime = orchestrator()
    infos = [executor_info(f'slow-archive-{number}') for number in range(2)]
    for info in infos:
        info.close_type = CloseType.EARLY_STOP
    executors = [SimpleNamespace(config=info.config, executor_info=info, is_active=False,
                                 is_closed=True, status=RunnableStatus.TERMINATED) for info in infos]
    runtime.active_executors['maker'] = list(executors)
    actions = [StoreExecutorAction(controller_id='maker', executor_id=info.id) for info in infos]
    delayed, release = threading.Event(), threading.Event()
    archive_reads, archive_writes = [], []

    def hold():
        delayed.set()
        # A timeout releases the driver even on the synchronous baseline.
        release.wait(.7)

    def on_query(connection, cursor, statement, parameters, context, executemany):
        if 'FROM executors' in statement and 'executors.id IN' in statement:
            archive_reads.append(statement)
        if statement.startswith('INSERT INTO executors'):
            archive_writes.append(statement)
            if stage == 'insert':
                hold()
        if stage == 'commit' and statement.startswith('INSERT INTO executors'):
            connection.info['test_slow_archive_commit'] = True

    def on_commit(connection):
        if connection.info.pop('test_slow_archive_commit', False):
            hold()

    async def exercise(update):
        host = SimpleNamespace(stop=asyncio.Event(), phase='running', observer_progress_at=None)

        async def live(request):
            return await ServiceHost.health(host, request)

        app = web.Application()
        app.router.add_get('/live', live)
        server = web.AppRunner(app)
        await server.setup()
        await web.TCPSite(server, '127.0.0.1', 0).start()
        port = server.addresses[0][1]

        def probe():
            assert delayed.wait(2)
            return probe_health(port, '/live')

        try:
            checking = run_test_worker(probe)
            runtime.execute_actions(actions)
            healthy, detail = await checking
            assert healthy and detail['elapsed_ms'] < 300, detail
            print(f'Executor archive probe during slow {stage}: {detail}')
            assert runtime.active_executors['maker'] == executors
            update.assert_not_called()
            runtime.execute_actions(actions)
            assert runtime._executor_archive_task in owned.owner.terminal_tasks
            stopping = asyncio.create_task(runtime.stop()) if stage == 'commit' else None
            if stopping is not None:
                await asyncio.sleep(0)
                assert not stopping.done()
            release.set()
            async with asyncio.timeout(2):
                if stopping is not None:
                    await stopping
                while runtime.active_executors.get('maker'):
                    await asyncio.sleep(.01)
            assert update.call_count == 2
            assert not owned.owner.terminal_tasks
        finally:
            release.set()
            await server.cleanup()

    event.listen(owned.engine, 'before_cursor_execute', on_query)
    event.listen(owned.engine, 'commit', on_commit)
    try:
        with patch.object(runtime, '_update_cached_performance', wraps=runtime._update_cached_performance) as update:
            owned.loop.run_until_complete(exercise(update))
    finally:
        event.remove(owned.engine, 'before_cursor_execute', on_query)
        event.remove(owned.engine, 'commit', on_commit)
    assert not archive_reads and len(archive_writes) == 1
    with owned.engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM executors")) == 2


@pytest.mark.parametrize('locked_seconds', [.45, 1.25])
def test_executor_archive_defers_contended_fence_without_publishing(owned, locked_seconds, run_test_worker):
    runtime = orchestrator()
    info = executor_info('probe-executor')
    info.close_type = CloseType.EARLY_STOP
    executor = SimpleNamespace(config=info.config, executor_info=info, is_active=False)
    runtime.active_executors['maker'] = [executor]
    action = StoreExecutorAction(controller_id='maker', executor_id=info.id)
    locked, fence = threading.Event(), threading.Event()
    traces, fences = [], []

    def lock_row():
        with owned.engine.begin() as connection:
            connection.execute(text('SELECT bot_id FROM bot_state FOR UPDATE')).all()
            locked.set()
            assert fence.wait(2)
            threading.Event().wait(locked_seconds)

    def detect_fence(connection, cursor, statement, parameters, context, executemany):
        if 'FROM bot_state' in statement and 'FOR SHARE' in statement:
            fences.append(statement)
            fence.set()

    async def exercise():
        host = SimpleNamespace(stop=asyncio.Event(), phase='running', observer_progress_at=None)

        async def live(request):
            return await ServiceHost.health(host, request)

        app = web.Application()
        app.router.add_get('/live', live)
        server = web.AppRunner(app)
        await server.setup()
        await web.TCPSite(server, '127.0.0.1', 0).start()
        port = server.addresses[0][1]
        diagnostics = EngineDiagnostics(emit=traces.append)
        await diagnostics.start()
        diagnostics.attach_engine(owned.engine)

        def probe():
            assert fence.wait(2)
            return probe_health(port, '/live')

        blocker = run_test_worker(lock_row)
        try:
            assert await run_test_worker(locked.wait, 2)
            checking = run_test_worker(probe)
            with diagnostics.span('strategy.tick'):
                runtime.execute_action(action)
            attempt = runtime._executor_archive_task
            first = await checking
            assert first[0], first[1]
            print(f"Archive probe under a {locked_seconds}s ownership lock: {first[1]}")
            await attempt
            assert runtime.active_executors['maker'] == [executor]
            assert owned.manager.persistence_healthy
            with owned.engine.connect() as connection:
                assert connection.scalar(text("SELECT count(*) FROM executors WHERE id='probe-executor'")) == 0
            await blocker
            # The production clock retries the retained action on the next tick.
            await asyncio.sleep(.15)
            with diagnostics.span('strategy.tick'):
                runtime.execute_action(action)
            await runtime._executor_archive_task
            assert (await run_test_worker(probe_health, port, '/live'))[0]
            assert diagnostics.snapshot()['operations']['executor.archive']['completed'] == 2
        finally:
            await blocker
            await diagnostics.close()
            await server.cleanup()

    event.listen(owned.engine, 'before_cursor_execute', detect_fence)
    try:
        with patch.object(runtime, '_update_cached_performance', wraps=runtime._update_cached_performance) as update:
            owned.loop.run_until_complete(exercise())
            update.assert_called_once_with('maker', info)
    finally:
        event.remove(owned.engine, 'before_cursor_execute', detect_fence)
    assert all('NOWAIT' in statement for statement in fences)
    assert not runtime.active_executors['maker']
    with owned.engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM executors WHERE id='probe-executor'")) == 1


def test_executor_archive_commit_failure_retains_executor_and_latches_persistence(owned):
    runtime = orchestrator()
    info = executor_info('rejected-archive')
    info.close_type = CloseType.EARLY_STOP
    executor = SimpleNamespace(config=info.config, executor_info=info, is_active=False)
    runtime.active_executors['maker'] = [executor]
    with owned.engine.begin() as connection:
        connection.execute(text("""
            CREATE FUNCTION reject_archive_commit() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'deferred lock failure' USING ERRCODE = '55P03';
            END $$;
            CREATE CONSTRAINT TRIGGER reject_archive_commit
                AFTER INSERT ON executors DEFERRABLE INITIALLY DEFERRED
                FOR EACH ROW EXECUTE FUNCTION reject_archive_commit();
        """))
    action = StoreExecutorAction(controller_id='maker', executor_id=info.id)

    async def exercise():
        runtime.execute_action(action)
        await runtime._executor_archive_task

    with patch.object(runtime, '_update_cached_performance') as update:
        owned.loop.run_until_complete(exercise())
        update.assert_not_called()
    assert runtime.active_executors['maker'] == [executor]
    assert not owned.manager.persistence_healthy
    with owned.engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM executors WHERE id='rejected-archive'")) == 0
