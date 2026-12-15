"""Stop and native fill processing while a recorder transaction holds ownership."""
import asyncio
import threading
from contextlib import ExitStack
from test.integration.postgres.test_order_recorder_liveness import tracked_fill as tracked_fill_fixture
from test.integration.postgres.test_ownership import assistant, owned as owned_fixture, reconciliation_core, send
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError

from hummingbot.cli.service import ServiceHost
from hummingbot.cli.service_processes import probe_health
from hummingbot.client.config.runtime_config import RuntimeSettings
from hummingbot.core.bot_ownership import BotOwnership
from hummingbot.core.order_submission_guard import SubmissionBlocked
from hummingbot.model.db_migration.postgres.locks import OWNER_KEY, OWNER_NAMESPACE
from hummingbot.model.trade_fill import TradeFill

owned = owned_fixture
tracked_fill = tracked_fill_fixture


def shutdown_host(owned, core):
    host = ServiceHost(RuntimeSettings.from_environment({'DATABASE_URL': 'postgresql://unused/test'}),
                       asyncio.Event(), MagicMock())
    host.owner, host.hb = owned.owner, SimpleNamespace(trading_core=core)
    host.owner._on_halt_pending = host._wake_for_halt
    return host


def test_stop_gives_an_in_flight_automatic_recovery_read_the_shared_deadline(owned, monkeypatch):
    core = reconciliation_core(owned)
    core.shutdown = AsyncMock(return_value=True)
    host = shutdown_host(owned, core)
    recovery = host.owner.automatic_recovery
    entered, release = asyncio.Event(), threading.Event()

    def read(connection, *_args, **_kwargs):
        assert connection.scalar(text('SELECT 1')) == 1
        owned.loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return True

    monkeypatch.setattr('hummingbot.core.automatic_recovery.durable_fills', read)

    async def exercise():
        recovery.task = reading = asyncio.create_task(
            recovery._read_durable_fills('order', [], market='okx', trade_type='BUY', missing_ok=True))
        stopping = None
        try:
            await asyncio.wait_for(entered.wait(), 2)
            stopping = asyncio.create_task(host.stop_core(deadline=owned.loop.time() + 8))
            done, _ = await asyncio.wait({stopping}, timeout=1.1)
            assert not done and not reading.done()
            core.shutdown.assert_not_awaited()
        finally:
            release.set()
            await asyncio.gather(reading, return_exceptions=True)
            if stopping is not None:
                outcome, = await asyncio.gather(stopping, return_exceptions=True)
        assert outcome is True
        assert recovery.task is None
        core.shutdown.assert_awaited_once()
        assert not host.owner.allow_new_orders

    owned.loop.run_until_complete(exercise())


async def disconnect_owner_session(owned):
    owner = owned.owner
    physical, owner.connection = owner.connection, None
    physical.invalidate()
    physical.close()

    # Discarding the client session does not acknowledge PostgreSQL's advisory unlock.
    still_holds_lock = text("""
        SELECT EXISTS (
            SELECT FROM pg_locks WHERE locktype = 'advisory' AND granted
            AND pid = :pid AND classid = :namespace AND objid = :key AND objsubid = 2
        )
    """)
    scope = {'pid': owner.backend_pid, 'namespace': OWNER_NAMESPACE, 'key': OWNER_KEY}
    with owned.engine.connect() as observer:
        async with asyncio.timeout(3):
            while observer.scalar(still_holds_lock, scope):
                await asyncio.sleep(.01)


@pytest.mark.parametrize('timing', ['before_stop', 'after_stop', 'running'])
def test_stop_persists_drawdown_before_blocked_observer_can_enter_close(owned, timing, monkeypatch):
    with owned.engine.begin() as db:
        db.execute(text("UPDATE bot_state SET config_type='mm-session'"))
    assert owned.recorder.ensure_runtime_checkpoint()
    host = shutdown_host(owned, reconciliation_core(owned))
    host.bootstrap = AsyncMock()
    entered = asyncio.Event()
    contended = asyncio.Event()
    write = owned.owner._drain_recovery_write

    async def observe_write(change, **kwargs):
        result = await write(change, **kwargs)
        if result == (None, None):
            contended.set()
        return result

    async def observe():
        entered.set()
        async with owned.owner.order_write_scope():
            pass

    host.observe_once = observe

    async def exercise():
        run = asyncio.create_task(host.run())
        try:
            async with owned.recorder.order_writes:
                await asyncio.wait_for(entered.wait(), 2)
                if timing == 'running':
                    monkeypatch.setattr(owned.owner, '_drain_recovery_write', observe_write)
                    with owned.engine.begin() as blocker:
                        blocker.execute(text('SELECT bot_id FROM bot_state FOR UPDATE'))
                        host.strategy_stop(mm_drawdown_reason='drawdown_global_limit')
                        await asyncio.wait_for(contended.wait(), 2)
                    assert not host.stop.is_set()
                else:
                    if timing == 'before_stop':
                        host.strategy_stop(mm_drawdown_reason='drawdown_global_limit')
                    host.stop.set()
                    await asyncio.sleep(0)
                    if timing == 'after_stop':
                        host.strategy_stop(mm_drawdown_reason='drawdown_global_limit')
                assert not owned.owner.allow_new_orders
                async with asyncio.timeout(2):
                    while not (owned.store.read()['recovery_state'] or {}).get('reason'):
                        await asyncio.sleep(.01)
                assert not run.done()
                # An interrupted process cannot execute close() or release its advisory lock.
                await disconnect_owner_session(owned)
                successor = BotOwnership(owned.engine, owned.store.bot_id)
                try:
                    assert successor.try_acquire()
                    state = owned.store.read()['recovery_state']
                    assert (state['halt_kind'], state['reason']) == ('manual', 'drawdown_global_limit')
                    assert (state.get('automatic_recovery') or {}).get('phase') != 'bootstrapping_recovery'
                finally:
                    successor.release()
        finally:
            host.stop.set()
            await asyncio.wait_for(run, 3)
            if owned.owner.connection is not None:
                await owned.owner.flush_pending_halt()

    owned.loop.run_until_complete(exercise())


@pytest.mark.parametrize('stage', ['core_shutdown', 'terminal_tasks', 'profile_cleanup', 'service_close'])
def test_successor_keeps_halt_raised_while_shutdown_is_waiting(owned, monkeypatch, stage):
    with owned.engine.begin() as db:
        db.execute(text("UPDATE bot_state SET config_type='mm-session'"))
    assert owned.recorder.ensure_runtime_checkpoint()
    core = reconciliation_core(owned)
    owner = owned.owner
    host = shutdown_host(owned, core)
    waiting, release = asyncio.Event(), asyncio.Event()
    clock = owned.loop.time
    advance = 0.0
    monkeypatch.setattr(owned.loop, 'time', lambda: clock() + advance)

    async def blocked(**kwargs):
        waiting.set()
        await release.wait()
        return True

    async def terminal_request():
        try:
            await release.wait()
        except asyncio.CancelledError:
            await blocked()
            raise

    async def wait_for_commit():
        while owner.has_pending_halt:
            await asyncio.sleep(.01)

    async def exercise():
        nonlocal advance
        terminal = None
        core.shutdown = blocked if stage == 'core_shutdown' else AsyncMock(return_value=True)
        if stage == 'terminal_tasks':
            terminal = asyncio.create_task(terminal_request())
            owner.terminal_tasks.add(terminal)
        elif stage == 'profile_cleanup':
            host.profile_switch = SimpleNamespace(cancel_preparation=MagicMock(), close=blocked)
        elif stage == 'service_close':
            host.funding.close = blocked
        stop = asyncio.create_task(host.close() if stage == 'service_close' else host.stop_core())
        try:
            await asyncio.wait_for(waiting.wait(), 3)
            initial = owned.store.read()['recovery_state']
            if stage in ('core_shutdown', 'terminal_tasks'):
                assert initial['halt_kind'] == 'shutdown_pending'
            elif stage == 'profile_cleanup':
                assert not initial.get('runtime_active') and not initial.get('shutdown_incomplete')
            host.strategy_stop(mm_drawdown_reason='drawdown_global_limit')
            assert owner.has_pending_halt and not owner.allow_new_orders
            await asyncio.wait_for(wait_for_commit(), 3)
            assert owned.store.read()['recovery_state']['reason'] == 'drawdown_global_limit'
            assert not stop.done() and not release.is_set()
            if stage != 'service_close':
                advance = 8.25
                assert await asyncio.wait_for(stop, 1) is False
            else:
                # The discarded client connection can precede backend lock release.
                physical = owner.connection.connection.dbapi_connection
                close = physical.close

                def defer_close():
                    owned.loop.call_soon(close)

                monkeypatch.setattr(physical, 'close', defer_close)
            # Lose the old session while cleanup is still incomplete, as on process exit.
            await disconnect_owner_session(owned)
            successor = BotOwnership(owned.engine, owned.store.bot_id)
            try:
                assert successor.try_acquire()
                saved = owned.store.read()['recovery_state']
                assert saved['halt_kind'] == 'manual' and saved['reason'] == 'drawdown_global_limit'
                assert (saved.get('automatic_recovery') or {}).get('phase') != 'bootstrapping_recovery'
                assert not successor.allow_new_orders
            finally:
                successor.release()
        finally:
            stop.cancel()
            release.set()
            await asyncio.gather(stop, *([terminal] if terminal is not None else []), return_exceptions=True)

    owned.loop.run_until_complete(exercise())


def test_service_close_drains_halt_raised_immediately_before_cleanup_fails(owned):
    host = shutdown_host(owned, reconciliation_core(owned))

    async def failed_cleanup():
        host.strategy_stop(mm_drawdown_reason='drawdown_global_limit')
        raise RuntimeError('cleanup interrupted')

    host.funding.close = failed_cleanup
    with pytest.raises(RuntimeError, match='cleanup interrupted'):
        owned.loop.run_until_complete(host.close())
    saved = owned.store.read()['recovery_state']
    assert saved.get('reason') == 'drawdown_global_limit'
    assert saved['halt_kind'] == 'manual' and not owned.owner.has_pending_halt


@pytest.mark.parametrize('outcome', ['drained', 'deadline', 'superseded'])
def test_stop_stays_responsive_while_recorder_holds_owner_row(owned, tracked_fill, outcome, run_test_worker):
    tracker, order, trade = tracked_fill
    core = reconciliation_core(owned)

    async def shutdown(**kwargs):
        assert not owned.owner.allow_new_orders
        assert owned.store.read()['recovery_state']['shutdown_incomplete']
        assert 'keep_market_data' not in kwargs
        return True

    core.shutdown = AsyncMock(side_effect=shutdown)

    async def exercise():
        loop = asyncio.get_running_loop()
        shutdown_blocked = asyncio.Event()
        fill_started, release_fill = threading.Event(), threading.Event()
        app = web.Application()
        host = SimpleNamespace(stop=asyncio.Event(), phase='running', observer_progress_at=None)

        async def live(request):
            return await ServiceHost.health(host, request)

        app.router.add_get('/live', live)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, '127.0.0.1', 0).start()
        port = runner.addresses[0][1]

        def observe_shutdown_lock(error):
            context = error.execution_context
            if (context is not None and context.execution_options.get('ownership_row_writer') == 'owner_recovery'
                    and getattr(error.original_exception, 'pgcode', None) == '55P03'):
                loop.call_soon_threadsafe(shutdown_blocked.set)

        def pause_fill(connection, cursor, statement, parameters, context, executemany):
            if context.isinsert and context.compiled.statement.table.name == TradeFill.__tablename__:
                fill_started.set()
                assert release_fill.wait(3), 'Probe did not finish while the fill write was paused.'

        def probe_during_fill():
            assert fill_started.wait(2), 'Native fill did not reach the recorder write.'
            return probe_health(port, '/live')

        tasks = []
        event.listen(owned.engine, 'handle_error', observe_shutdown_lock)
        event.listen(owned.engine, 'before_cursor_execute', pause_fill)
        try:
            with owned.engine.begin() as blocker:
                params = {'bot': owned.store.bot_id}
                blocker.execute(text('SELECT bot_id FROM bot_state WHERE bot_id = :bot FOR SHARE'), params)
                stop_task = asyncio.create_task(owned.owner.shutdown_core(
                    core, timeout=.6 if outcome == 'deadline' else 4, keep_market_data=outcome == 'superseded'))
                tasks.append(stop_task)
                await asyncio.wait_for(shutdown_blocked.wait(), 3)
                assert not owned.owner.allow_new_orders
                assert owned.owner.connection is not None
                rest, transport = assistant()
                with pytest.raises(SubmissionBlocked):
                    await send(rest)
                transport.call.assert_not_awaited()

                probe = run_test_worker(probe_during_fill)
                fill_task = asyncio.create_task(tracker.apply_trade_update(trade))
                tasks.extend((probe, fill_task))
                healthy, detail = await probe
                assert healthy, detail
                assert not fill_task.done()
                assert order.executed_amount_base == 0
                core.shutdown.assert_not_awaited()
                release_fill.set()
                await fill_task
                assert order.executed_amount_base == trade.fill_base_amount

                if outcome == 'deadline':
                    assert not await stop_task
                    assert owned.owner.connection is not None
                else:
                    assert not stop_task.done()
                    if outcome == 'superseded':
                        blocker.execute(text("UPDATE bot_state SET desired_state = 'stopped', "
                                             'control_version = control_version + 1 WHERE bot_id = :bot'), params)
            assert await stop_task is (outcome != 'deadline')
        finally:
            release_fill.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            event.remove(owned.engine, 'before_cursor_execute', pause_fill)
            event.remove(owned.engine, 'handle_error', observe_shutdown_lock)
            await runner.cleanup()

    owned.loop.run_until_complete(exercise())
    assert core.shutdown.await_count == int(outcome != 'deadline')
    row = owned.store.read()
    assert row['owner_uuid'] == owned.owner.owner_uuid and row['owner_generation'] == owned.owner.generation
    if outcome == 'superseded':
        assert row['desired_state'] == 'stopped' and row['control_version'] == 2
    recovery = row['recovery_state']
    assert not recovery.get('halt')
    assert not recovery.get('shutdown_incomplete')
    with owned.manager.get_new_session() as session:
        assert session.query(TradeFill).count() == 1


def test_initial_shutdown_checkpoint_does_not_block_engine_loop(owned):
    core = reconciliation_core(owned)
    core.shutdown = AsyncMock(return_value=True)
    engine_thread = threading.get_ident()
    entered, release = asyncio.Event(), threading.Event()
    checkpoint_threads = []

    def pause_initial_checkpoint(connection, cursor, statement, parameters, context, executemany):
        if checkpoint_threads or context.execution_options.get('ownership_row_writer') != 'owner_recovery':
            return
        checkpoint_threads.append(threading.get_ident())
        assert checkpoint_threads[0] != engine_thread
        owned.loop.call_soon_threadsafe(entered.set)
        assert release.wait(3)

    async def exercise():
        stopping = asyncio.create_task(owned.owner.shutdown_core(core))
        waiting = asyncio.create_task(entered.wait())
        try:
            done, _ = await asyncio.wait({stopping, waiting}, timeout=2, return_when=asyncio.FIRST_COMPLETED)
            if stopping in done:
                await stopping
            assert done == {waiting}
            assert not owned.owner.allow_new_orders
            core.shutdown.assert_not_awaited()
        finally:
            release.set()
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
        assert await stopping

    event.listen(owned.engine, 'before_cursor_execute', pause_initial_checkpoint)
    try:
        owned.loop.run_until_complete(exercise())
    finally:
        event.remove(owned.engine, 'before_cursor_execute', pause_initial_checkpoint)


@pytest.mark.parametrize('introduce_halt', [False, True])
def test_stop_during_final_profile_shutdown_checkpoint_keeps_current_owner(owned, introduce_halt):
    owner = owned.owner
    core = reconciliation_core(owned)
    core.shutdown = AsyncMock(return_value=True)
    stop_version = None

    def stop_before_final_lock(connection, cursor, statement, parameters, context, executemany):
        nonlocal stop_version
        if (context.execution_options.get('ownership_row_writer') == 'owner_recovery'
                and core.shutdown.await_count and stop_version is None):
            stop_version = owned.store.control(expected_version=1, desired_state='stopped')
            if introduce_halt:
                with owned.engine.begin() as db:
                    db.execute(text("UPDATE bot_state SET recovery_state=recovery_state || "
                                    "'{\"halt_kind\":\"manual\",\"reason\":\"operator review required\"}'::jsonb"))

    event.listen(owned.engine, 'before_cursor_execute', stop_before_final_lock)
    try:
        assert owned.loop.run_until_complete(owner.shutdown_core(core, keep_market_data=True))
    finally:
        event.remove(owned.engine, 'before_cursor_execute', stop_before_final_lock)
    core.shutdown.assert_awaited_once()
    row = owned.store.read()
    assert row['owner_uuid'] == owner.owner_uuid and row['owner_generation'] == owner.generation
    assert row['desired_state'] == 'stopped' and row['control_version'] == stop_version == 2
    recovery = row['recovery_state']
    assert not recovery['runtime_active'] and not recovery.get('shutdown_incomplete')
    assert bool(recovery.get('halt')) is introduce_halt
    assert recovery.get('reason') == ('operator review required' if introduce_halt else None)
    assert not owner.allow_new_orders


def test_final_shutdown_checkpoint_waits_for_pool_off_loop(owned):
    owner = owned.owner
    core = reconciliation_core(owned)

    async def exercise():
        pool_full = asyncio.Event()
        with ExitStack() as connections:
            async def shutdown(**kwargs):
                pool = owned.engine.pool
                for _ in range(pool.size() - pool.checkedout()):
                    connections.enter_context(owned.engine.connect())
                pool_full.set()
                return True

            core.shutdown = shutdown
            stopping = asyncio.create_task(owner.shutdown_core(core, timeout=4))
            try:
                await asyncio.wait_for(pool_full.wait(), 2)
                loop = asyncio.get_running_loop()
                started = loop.time()
                await asyncio.sleep(.05)
                assert loop.time() - started < 1
                assert not stopping.done() and not owner.allow_new_orders
            finally:
                connections.close()
                completed = await stopping
        assert completed

    owned.loop.run_until_complete(exercise())
    recovery = owned.store.read()['recovery_state']
    assert not recovery.get('halt') and not recovery['runtime_active']


def test_shutdown_does_not_retry_a_lock_error_reported_at_commit(owned):
    core = reconciliation_core(owned)
    core.shutdown = AsyncMock(return_value=True)
    with owned.engine.begin() as connection:
        connection.execute(text("""
            CREATE FUNCTION fail_shutdown_commit() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'deferred lock error' USING ERRCODE = '55P03';
            END
            $$
        """))
        connection.execute(text("""
            CREATE CONSTRAINT TRIGGER fail_shutdown_commit
            AFTER UPDATE ON bot_state DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW WHEN (NEW.recovery_state->>'shutdown_incomplete' = 'true')
            EXECUTE FUNCTION fail_shutdown_commit()
        """))

    with pytest.raises(OperationalError) as failure:
        owned.loop.run_until_complete(owned.owner.shutdown_core(core, timeout=1))

    assert failure.value.orig.pgcode == '55P03'
    assert not owned.owner.allow_new_orders
    core.shutdown.assert_not_awaited()
    assert not owned.store.read()['recovery_state'].get('shutdown_incomplete')
