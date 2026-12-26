import asyncio
import json
import threading
import time
from contextlib import ExitStack, asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientPayloadError
from bidict import bidict
from sqlalchemy import event, text, update
from sqlalchemy.exc import TimeoutError as PoolTimeout

from hummingbot.client.config.client_config_map import MarketDataCollectionConfigMap
from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative
from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.core import order_submission_guard
from hummingbot.core.bot_ownership import (
    ACCOUNT_PATHS,
    ORDER_PATH,
    OWNER_SESSION_REFRESH_SECONDS,
    SHUTDOWN_ORDER_PROOF_CONCURRENCY,
    BotOwnership,
    OwnershipLost,
)
from hummingbot.core.control_errors import ControlConflict
from hummingbot.core.data_type.cancellation_result import CancellationResult
from hummingbot.core.data_type.common import OrderType, PositionAction, PositionMode, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
from hummingbot.core.event.events import MarketEvent, OrderCancelledEvent
from hummingbot.core.order_submission_guard import SubmissionBlocked, install_guard, session_order_scope
from hummingbot.core.startup_order_reconciliation import UntrackedOpenOrders
from hummingbot.core.web_assistant.connections.data_types import RESTMethod
from hummingbot.core.web_assistant.rest_assistant import RESTAssistant
from hummingbot.model.bot_state_store import BotStateStore
from hummingbot.model.db_migration.postgres.connection import without_pool_wait
from hummingbot.model.db_migration.postgres.io_deadline import RUNTIME_IO_SECONDS, bootstrap_io_budget
from hummingbot.model.db_migration.postgres.locks import OWNER_KEY, OWNER_NAMESPACE
from hummingbot.model.db_migration.postgres.runner import bootstrap_postgres
from hummingbot.model.market_state import MarketState
from hummingbot.model.order import Order
from hummingbot.model.position import Position
from hummingbot.model.sql_connection_manager import SQLConnectionManager, SQLConnectionType
from hummingbot.model.trade_fill import TradeFill


def _cancel_owner_tasks(loop, timeout=10):
    pending = asyncio.all_tasks(loop)
    if not pending:
        return
    for task in pending:
        task.cancel()
    # wait_for(gather(...)) can itself wait forever for cancellation.
    done, stuck = loop.run_until_complete(asyncio.wait(pending, timeout=timeout))
    for task in done:
        if not task.cancelled():
            task.exception()
    if stuck:
        for task in stuck:
            task.print_stack()
        names = sorted(task.get_coro().__qualname__ for task in stuck)
        pytest.fail(f'Owner teardown exceeded {timeout}s waiting for {names}')


def test_owner_teardown_reports_a_task_that_ignores_cancellation():
    release = asyncio.Event()

    async def blocked_writer():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await release.wait()

    loop = asyncio.new_event_loop()
    task = loop.create_task(blocked_writer())
    try:
        loop.run_until_complete(asyncio.sleep(0))
        with pytest.raises(pytest.fail.Exception, match='blocked_writer'):
            _cancel_owner_tasks(loop, timeout=0)
        assert task.cancelling() and not task.done()
    finally:
        release.set()
        if not task.cancelling():
            task.cancel()
        loop.run_until_complete(asyncio.wait({task}, timeout=1))
        loop.close()


def _release_test_owner(owner):
    try:
        owner.release()
    finally:
        # If release refuses an incomplete shutdown, discard this test session.
        # Returning it to the pool would keep the session-level advisory lock.
        connection = owner.connection
        if connection is not None and not connection.closed:
            try:
                connection.invalidate()
            finally:
                connection.close()


@pytest.fixture
def owned(pg_engine, monkeypatch):
    bootstrap_postgres(pg_engine, auto_migrate=True)
    store = BotStateStore(pg_engine, "hummingbot")
    with ExitStack() as cleanup:
        # Fixture writes share one setup deadline, including their COMMIT replies.
        # Restore the retained owner socket and pooled readers before the test.
        with ExitStack() as setup:
            deadline = time.monotonic() + 10

            def budget(connection):
                setup.enter_context(bootstrap_io_budget(connection, deadline))

            event.listen(pg_engine, 'engine_connect', budget)
            setup.callback(event.remove, pg_engine, 'engine_connect', budget)
            store.ensure()
            store.control(expected_version=0, desired_state="running", config_file_path="test.yml", config_type="v1-strategy")
            owner = BotOwnership(pg_engine, "hummingbot")
            assert owner.try_acquire()
            cleanup.callback(_release_test_owner, owner)
            asyncio.run(owner.prepare(1, "test.yml"))
        owner.allow_new_orders = True
        owner.reconciling = False
        monkeypatch.setenv("DATABASE_URL", "postgresql://test-unused/db")
        monkeypatch.setenv("K_SERVICE", "offline-test")
        with patch.object(SQLConnectionManager, "_postgres_engine", pg_engine):
            manager = SQLConnectionManager(None, SQLConnectionType.TRADE_FILLS)
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        cleanup.callback(asyncio.set_event_loop, None)
        cleanup.callback(loop.close)
        cleanup.callback(setattr, MarketsRecorder, "_shared_instance", MarketsRecorder._shared_instance)
        cleanup.callback(install_guard, order_submission_guard._guard)
        market = MagicMock()
        market.name = market.display_name = "okx"
        market.in_flight_orders = {}
        market.tracking_states = {}
        recorder = MarketsRecorder(manager, [market], "test.yml", "pure_market_making",
                                   MarketDataCollectionConfigMap(market_data_collection_enabled=False))
        owner.connectors = {"okx": market}
        install_guard(owner)
        cleanup.callback(_cancel_owner_tasks, loop)
        yield SimpleNamespace(owner=owner, store=store, engine=pg_engine, market=market,
                              manager=manager, recorder=recorder, loop=loop)


def defer_owner_close(owned, monkeypatch):
    """Keep the old backend alive for one loop turn after client invalidation."""
    physical = owned.owner.connection.connection.dbapi_connection
    close = physical.close
    monkeypatch.setattr(physical, 'close', lambda: owned.loop.call_soon(close))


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


def test_slow_fixture_acquisition_commit_restores_runtime_deadline(pg_engine, monkeypatch):
    acquire = BotOwnership.try_acquire

    def delayed_acquire(owner):
        # Delay only the COMMIT that publishes the initial owner generation.
        with pg_engine.begin() as db:
            db.execute(text("""
                CREATE FUNCTION delay_owner_commit() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN PERFORM pg_sleep(3.2); RETURN NEW; END $$
            """))
            db.execute(text("""
                CREATE CONSTRAINT TRIGGER delay_owner_commit
                AFTER UPDATE ON bot_state DEFERRABLE INITIALLY DEFERRED
                FOR EACH ROW WHEN (NEW.owner_generation = 1 AND OLD.owner_generation = 0)
                EXECUTE FUNCTION delay_owner_commit()
            """))
        # Let the injected delay exercise the client I/O deadline, not the 2s SQL limit.
        event.listen(pg_engine, 'begin', lambda db: db.exec_driver_sql("SET LOCAL statement_timeout = '8s'"), once=True)
        return acquire(owner)

    monkeypatch.setattr(BotOwnership, 'try_acquire', delayed_acquire)
    fixture = owned.__wrapped__(pg_engine, monkeypatch)
    try:
        context = next(fixture)
        assert context.owner.check_owner()['owner_generation'] == 1
        with pg_engine.connect() as reader:
            for connection in (context.owner.connection, reader):
                raw = connection.connection.driver_connection
                assert raw.io_timeout == RUNTIME_IO_SECONDS
                assert raw.io_deadline is None
                assert connection.scalar(text('SHOW statement_timeout')) == '2s'
                connection.rollback()
    finally:
        fixture.close()


def test_failed_release_still_cleans_up_owner_fixture(pg_engine, monkeypatch):
    previous_guard = order_submission_guard._guard
    previous = MarketsRecorder._shared_instance
    fixture = owned.__wrapped__(pg_engine, monkeypatch)
    context = next(fixture)
    context.owner.account_token = object()
    with pytest.raises(SubmissionBlocked, match="Stop all order-producing"):
        fixture.close()
    assert context.loop.is_closed()
    assert MarketsRecorder._shared_instance is previous
    assert order_submission_guard._guard is previous_guard
    assert context.owner.connection.closed
    with pg_engine.begin() as db:
        db.execute(text("SET LOCAL lock_timeout = '2s'"))
        db.execute(text("SELECT pg_advisory_xact_lock(:namespace, :key)"),
                   {"namespace": OWNER_NAMESPACE, "key": OWNER_KEY})


def intent(context, order_id="order-1", *, side=TradeType.BUY, order_type=OrderType.LIMIT):
    order = InFlightOrder(client_order_id=order_id, trading_pair="BTC-USDT", order_type=order_type,
                          trade_type=side, amount=Decimal("0.1"), price=Decimal("100"),
                          creation_timestamp=1700000000)
    context.market.in_flight_orders[order_id] = order
    context.market.tracking_states[order_id] = order.to_json()
    context.owner.before_order(context.market, order)
    return order


def seed_sent_attempt(context, identity):
    from hummingbot.model.runtime_journal import SubmissionAttempt, digest

    with context.engine.begin() as db:
        written = db.execute(update(SubmissionAttempt).where(
            SubmissionAttempt.order_id == identity, SubmissionAttempt.state == 'prepared',
        ).values(state='possibly_sent', payload_hash=digest({'clOrdId': identity}), deadline_ms=123456))
        assert written.rowcount == 1
    context.owner.sent_intents.add(identity)


def test_prepare_uses_fenced_write_and_rejects_a_superseded_start(owned):
    owner = owned.owner
    with patch.object(owner, 'check_owner', wraps=owner.check_owner) as check:
        owned.loop.run_until_complete(owner.prepare(1, 'test.yml'))
        check.assert_not_called()
    assert owner.reconciling and not owner.allow_new_orders

    owner.reconciling = False
    owned.store.control(expected_version=1, desired_state='stopped')
    with pytest.raises(ControlConflict):
        owned.loop.run_until_complete(owner.prepare(1, 'test.yml'))
    assert not owner.reconciling and not owner.allow_new_orders


def test_prepare_waits_for_postgres_fence_off_the_event_loop(owned):
    owner = owned.owner
    attempted, loop_thread = asyncio.Event(), threading.get_ident()

    def observe(connection, cursor, statement, parameters, context, many):
        if context.execution_options.get('ownership_row_writer') == 'owner_recovery':
            assert threading.get_ident() != loop_thread
            owned.loop.call_soon_threadsafe(attempted.set)

    async def exercise():
        with owned.engine.begin() as blocker:
            blocker.execute(text("SELECT bot_id FROM bot_state WHERE bot_id = 'hummingbot' FOR UPDATE"))
            starting = asyncio.create_task(owner.prepare(1, 'test.yml'))
            await asyncio.wait_for(attempted.wait(), 2)
            assert not starting.done() and not owner.allow_new_orders and not owner.reconciling
        await asyncio.wait_for(starting, 2)
        assert owner.reconciling and owned.store.read()['recovery_state']['runtime_active']

    event.listen(owned.engine, 'before_cursor_execute', observe)
    try:
        owned.loop.run_until_complete(exercise())
    finally:
        event.remove(owned.engine, 'before_cursor_execute', observe)


def test_halt_keeps_ownership_under_row_contention_and_commits_after_unlock(owned):
    owner = owned.owner

    async def exercise():
        with owned.engine.begin() as blocker:
            blocker.execute(text('SELECT bot_id FROM bot_state FOR UPDATE'))
            halting = asyncio.create_task(owner._require_recovery_async('volatility_checkpoint_invalid'))
            # The ordinary blocking write would have hit PostgreSQL's 1 s lock timeout.
            await asyncio.sleep(1.2)
            assert not halting.done() and not owner.lost and not owner.allow_new_orders
        await asyncio.wait_for(halting, 2)

    owned.loop.run_until_complete(exercise())
    saved = owned.store.read()['recovery_state']
    assert saved['halt'] and saved['reason'] == 'volatility_checkpoint_invalid'
    assert not owner.lost


def test_managed_fill_callback_queues_halt_without_waiting_for_postgres(owned):
    owner = owned.owner
    notified = asyncio.Event()
    owner._on_halt_pending = notified.set

    async def exercise():
        with owned.engine.begin() as blocker:
            blocker.execute(text('SELECT bot_id FROM bot_state FOR UPDATE'))
            owner.fill_committed({'late_held_fill': True})
            assert notified.is_set() and owner.has_pending_halt
            assert not owner.lost and not owner.allow_new_orders
            await owner.flush_pending_halt()
            assert owner.has_pending_halt
            with pytest.raises(SubmissionBlocked, match='Persist pending HALT'):
                owner.release()
            assert owner.connection is not None and not owner.lost
        await owner.flush_pending_halt()

    owned.loop.run_until_complete(exercise())
    recovery = owned.store.read()['recovery_state']
    assert recovery['halt'] and recovery['halt_diagnostic']['reason_code'] == 'late_fill_reconciliation'
    assert not owner.has_pending_halt and not owner.lost


def test_queued_risk_halt_survives_technical_failures_on_both_sides(owned):
    from hummingbot.core.halt_diagnostics import RUNTIME_REASON, halt_cause
    from hummingbot.core.recovery import recovery_blockers

    owner = owned.owner
    owner._on_halt_pending = asyncio.Event().set

    async def exercise():
        with owned.engine.begin() as blocker:
            blocker.execute(text('SELECT bot_id FROM bot_state FOR UPDATE'))
            owner.require_recovery(RUNTIME_REASON)
            await owner._require_recovery_async('volatility_binding_mismatch', retry=False)
            owner.require_recovery('Trading/recorder health requires reconciliation.')
            assert owner.has_pending_halt and not owner.allow_new_orders
        await owner.flush_pending_halt()

    owned.loop.run_until_complete(exercise())
    row = owned.store.read()
    cause = halt_cause(row['recovery_state'])
    assert cause['reason_code'] == 'runtime_task_failed'
    assert cause['current_reason_code'] == 'volatility_binding_mismatch'
    assert 'recovery_risk_stop' in recovery_blockers(row)


@pytest.mark.parametrize('contention', ['row', 'pool'])
def test_pending_halt_blocks_prepare_and_cannot_be_cleared_by_clean_shutdown(owned, contention):
    owner = owned.owner
    core = reconciliation_core(owned)

    async def shutdown(**kwargs):
        recovery = owned.store.read()['recovery_state']
        assert recovery['halt_kind'] == 'manual'
        assert recovery['reason'] == 'volatility_checkpoint_invalid'
        await core.after_order_cancellation()
        return True

    core.shutdown = AsyncMock(side_effect=shutdown)

    async def exercise():
        with ExitStack() as blockers:
            if contention == 'row':
                blocker = blockers.enter_context(owned.engine.begin())
                blocker.execute(text('SELECT bot_id FROM bot_state FOR UPDATE'))
            else:
                pool = owned.engine.pool
                for _ in range(pool.size() - pool.checkedout()):
                    blockers.enter_context(owned.engine.connect())
            await owner._require_recovery_async('volatility_checkpoint_invalid', retry=False)
            assert owner.has_pending_halt and not owner.lost
            with pytest.raises(ControlConflict, match='HALT checkpoint'):
                await owner.prepare(1, 'test.yml')
            assert owner.has_pending_halt and not owner.allow_new_orders
        assert await owner.shutdown_core(core)
        assert not owner.has_pending_halt

    owned.loop.run_until_complete(exercise())
    recovery = owned.store.read()['recovery_state']
    assert recovery['halt'] and recovery['reason'] == 'volatility_checkpoint_invalid'
    assert not recovery.get('shutdown_incomplete')


@pytest.mark.parametrize('stage', ['initial', 'final'])
@pytest.mark.parametrize('arrival', ['row_contention', 'write_in_flight', 'commit_in_flight'])
@pytest.mark.usefixtures('single_sql_worker')
def test_shutdown_checkpoint_includes_halt_queued_during_write(owned, monkeypatch, stage, arrival, run_test_worker):
    owner = owned.owner
    core = reconciliation_core(owned)
    with owned.engine.begin() as connection:
        connection.execute(text("UPDATE bot_state SET config_type='mm-session'"))
    assert owned.recorder.ensure_runtime_checkpoint()
    owner._on_halt_pending = asyncio.Event().set
    entered_shutdown = asyncio.Event()
    finish_shutdown = asyncio.Event()
    blocked_attempt = asyncio.Event()
    update_ready, allow_update = threading.Event(), threading.Event()
    checkpoint_connection = None
    rolled_back = threading.Event()
    original_write = owner._drain_recovery_write

    async def write(change, **kwargs):
        result = await original_write(change, **kwargs)
        if result == (None, None):
            blocked_attempt.set()
        return result

    def block_checkpoint():
        update_ready.set()
        assert allow_update.wait(5)

    def hold_update(connection, cursor, statement, *args):
        nonlocal checkpoint_connection
        if ((stage == 'initial' or entered_shutdown.is_set()) and checkpoint_connection is None
                and statement.startswith('UPDATE bot_state SET recovery_state=')):
            checkpoint_connection = connection
            if arrival == 'write_in_flight':
                block_checkpoint()

    def hold_commit(connection):
        if connection is checkpoint_connection:
            block_checkpoint()

    def observe_rollback(connection):
        if connection is checkpoint_connection:
            rolled_back.set()

    async def shutdown(**kwargs):
        entered_shutdown.set()
        if stage == 'initial':
            return False  # Emulate an interruption before the final checkpoint.
        await finish_shutdown.wait()
        await core.after_order_cancellation()
        return True

    core.shutdown = AsyncMock(side_effect=shutdown)

    def queue_halt():
        owner.require_recovery('volatility_binding_mismatch')
        assert owner.has_pending_halt and not owner.allow_new_orders

    async def exercise():
        stopping = asyncio.create_task(owner.shutdown_core(core))
        try:
            if stage == 'final':
                await asyncio.wait_for(entered_shutdown.wait(), 3)
            if arrival == 'row_contention':
                with owned.engine.begin() as blocker:
                    blocker.execute(text('SELECT bot_id FROM bot_state FOR UPDATE'))
                    finish_shutdown.set()
                    await asyncio.wait_for(blocked_attempt.wait(), 3)
                    queue_halt()
            else:
                finish_shutdown.set()
                assert await run_test_worker(update_ready.wait, 3)
                queue_halt()
                allow_update.set()
            assert await asyncio.wait_for(stopping, 3) is (stage == 'final')
        finally:
            allow_update.set()
            finish_shutdown.set()
            if not stopping.done():
                stopping.cancel()
            await asyncio.gather(stopping, return_exceptions=True)

    transaction_event, callback = ('commit', hold_commit) if arrival == 'commit_in_flight' else ('rollback', observe_rollback)
    if arrival == 'row_contention':
        monkeypatch.setattr(owner, '_drain_recovery_write', write)
    else:
        event.listen(owned.engine, 'before_cursor_execute', hold_update)
        event.listen(owned.engine, transaction_event, callback)
    try:
        owned.loop.run_until_complete(exercise())
    finally:
        if arrival != 'row_contention':
            event.remove(owned.engine, 'before_cursor_execute', hold_update)
            event.remove(owned.engine, transaction_event, callback)

    assert rolled_back.is_set() is (arrival == 'write_in_flight')
    assert not owner.has_pending_halt
    recovery = owned.store.read()['recovery_state']
    assert recovery['halt'] and recovery['halt_kind'] == 'manual'
    assert recovery['reason'] == 'volatility_binding_mismatch'
    assert bool(recovery.get('shutdown_incomplete')) is (stage == 'initial')
    owner.release()
    successor = BotOwnership(owned.engine, owned.store.bot_id)
    try:
        assert successor.try_acquire()
        assert owned.store.read()['recovery_state']['halt_kind'] == 'manual'
        assert not successor.allow_new_orders
    finally:
        successor.release()


@pytest.mark.parametrize('stage', ['initial', 'final'])
def test_shutdown_deadline_bounds_wait_for_halt_writer(owned, monkeypatch, caplog, stage):
    owner = owned.owner
    core = reconciliation_core(owned)
    entered_core = asyncio.Event()
    finish_core = asyncio.Event()
    entered_checkpoint = asyncio.Event()
    writer_contended = asyncio.Event()
    original_write = owner._drain_recovery_write
    original_checkpoint = owner._write_shutdown_recovery
    clock = owned.loop.time
    advance = deadline = 0.0
    monkeypatch.setattr(owned.loop, 'time', lambda: clock() + advance)

    async def write(change, **kwargs):
        result = await original_write(change, **kwargs)
        if result == (None, None):
            writer_contended.set()
        return result

    async def checkpoint(change, stop_deadline, *, stage):
        nonlocal deadline
        if stage == target_stage:
            deadline = stop_deadline
            entered_checkpoint.set()
        return await original_checkpoint(change, stop_deadline, stage=stage)

    async def shutdown(**kwargs):
        entered_core.set()
        await finish_core.wait()
        await core.after_order_cancellation()
        return True

    target_stage = stage
    monkeypatch.setattr(owner, '_drain_recovery_write', write)
    monkeypatch.setattr(owner, '_write_shutdown_recovery', checkpoint)
    core.shutdown = AsyncMock(side_effect=shutdown)

    async def exercise():
        nonlocal advance
        stop = writer = None
        try:
            if stage == 'final':
                stop = asyncio.create_task(owner.shutdown_core(core))
                await asyncio.wait_for(entered_core.wait(), 3)
                advance = 6.0  # The core has spent most of its eight-second budget.
            with owned.engine.begin() as blocker:
                blocker.execute(text('SELECT bot_id FROM bot_state FOR UPDATE'))
                writer = asyncio.create_task(owner._require_recovery_async('volatility_binding_mismatch'))
                await asyncio.wait_for(writer_contended.wait(), 3)
                if stage == 'initial':
                    stop = asyncio.create_task(owner.shutdown_core(core, timeout=2.0))
                finish_core.set()
                await asyncio.wait_for(entered_checkpoint.wait(), 3)
                assert owner._halt_write_lock.locked() and not writer.done()
                advance += max(0, deadline - owned.loop.time()) + 0.1
                done, _ = await asyncio.wait({stop}, timeout=1)
                assert stop in done and stop.result() is False
                assert owner._halt_write_lock.locked() and not writer.done()
                assert owner.has_pending_halt and not owner.allow_new_orders
            await asyncio.wait_for(writer, 3)
        finally:
            finish_core.set()
            active = [task for task in (stop, writer) if task is not None]
            for task in active:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*active, return_exceptions=True)

    owned.loop.run_until_complete(exercise())
    assert not owner.has_pending_halt and not owner._halt_write_lock.locked()
    assert core.shutdown.await_count == int(stage == 'final')
    recovery = owned.store.read()['recovery_state']
    assert recovery['halt_kind'] == 'manual' and recovery['reason'] == 'volatility_binding_mismatch'
    assert recovery['runtime_active'] and bool(recovery.get('shutdown_incomplete')) is (stage == 'final')
    assert not BotOwnership(owned.engine, owned.store.bot_id).try_acquire()
    assert any(getattr(row, 'event', None) == 'runtime_shutdown_checkpoint_timeout'
               and row.checkpoint_stage == stage for row in caplog.records)


def test_risk_stop_shares_one_deadline_across_postgres_checkpoints(owned, monkeypatch):
    from hummingbot.cli.service import ServiceHost
    from hummingbot.client.config.runtime_config import RuntimeSettings

    owner = owned.owner
    core = reconciliation_core(owned)
    host = ServiceHost(RuntimeSettings.from_environment({'DATABASE_URL': 'postgresql://unused/test'}),
                       asyncio.Event(), MagicMock())
    host.owner, host.hb = owner, SimpleNamespace(trading_core=core)
    owner._on_halt_pending = host._observer_wakeup.set
    contended = asyncio.Event()
    core_entered, finish_core = asyncio.Event(), asyncio.Event()
    original_write = owner._drain_recovery_write
    clock = owned.loop.time
    advance = 0.0
    monkeypatch.setattr(owned.loop, 'time', lambda: clock() + advance)

    async def write(change, **kwargs):
        result = await original_write(change, **kwargs)
        if result == (None, None):
            contended.set()
        return result

    async def shutdown(**kwargs):
        await core.after_order_cancellation()
        core_entered.set()
        await finish_core.wait()
        return True

    monkeypatch.setattr(owner, '_drain_recovery_write', write)
    core.shutdown = AsyncMock(side_effect=shutdown)

    async def exercise():
        nonlocal advance
        stop = None
        try:
            with owned.engine.begin() as blocker:
                blocker.execute(text('SELECT bot_id FROM bot_state FOR UPDATE'))
                host.strategy_stop(mm_drawdown_reason='drawdown_global_limit')
                stop = asyncio.create_task(host.stop_core())
                await asyncio.wait_for(contended.wait(), 3)
                advance = 4.1
                assert not owner.allow_new_orders and not core_entered.is_set()
            await asyncio.wait_for(core_entered.wait(), 3)
            contended.clear()
            with owned.engine.begin() as blocker:
                blocker.execute(text('SELECT bot_id FROM bot_state FOR UPDATE'))
                finish_core.set()
                await asyncio.wait_for(contended.wait(), 3)
                advance = 8.2
                done, _ = await asyncio.wait({stop}, timeout=1)
                assert stop in done and stop.result() is False
        finally:
            finish_core.set()
            if stop is not None:
                if not stop.done():
                    stop.cancel()
                await asyncio.gather(stop, return_exceptions=True)

    owned.loop.run_until_complete(exercise())
    recovery = owned.store.read()['recovery_state']
    assert recovery['halt_kind'] == 'manual' and recovery['reason'] == 'drawdown_global_limit'
    assert recovery['runtime_active'] and recovery['shutdown_incomplete']
    assert not owner.has_pending_halt and not owner.allow_new_orders
    assert not BotOwnership(owned.engine, owned.store.bot_id).try_acquire()


@pytest.mark.parametrize('risk_stop', [False, True], ids=['api', 'drawdown'])
@pytest.mark.parametrize('retiring', [False, True], ids=['preparing', 'retiring'])
def test_stop_checkpoints_before_waiting_for_profile_reference_cleanup(owned, monkeypatch, risk_stop, retiring):
    from hummingbot.cli.profile_switch import ProfileSwitchPreparation
    from hummingbot.cli.service import ServiceHost
    from hummingbot.client.config.runtime_config import RuntimeSettings
    from hummingbot.data_feed.market_data_provider import MarketDataProvider

    owner = owned.owner
    core = reconciliation_core(owned)
    host = ServiceHost(RuntimeSettings.from_environment({'DATABASE_URL': 'postgresql://unused/test'}),
                       asyncio.Event(), MagicMock())
    host.owner, host.hb, host.applied_version = owner, SimpleNamespace(trading_core=core), 1
    host.running = True
    owner._on_halt_pending = host._observer_wakeup.set
    owned.market.trading_pairs = []
    provider = MarketDataProvider({'okx': owned.market})
    book_started, release_book, release_started, core_stopped, waiting_cleanup = (asyncio.Event() for _ in range(5))
    original_release = provider.release_order_books
    original_wait = host._wait_profile_cleanup
    clock = owned.loop.time
    advance = 0.0
    monkeypatch.setattr(owned.loop, 'time', lambda: clock() + advance)

    async def initialize(*args):
        book_started.set()
        await release_book.wait()
        return True

    async def release(*args):
        release_started.set()
        return await original_release(*args)

    async def wait_cleanup(deadline=None, *, include_history=True):
        if deadline is not None:
            waiting_cleanup.set()
        return await original_wait(deadline, include_history=include_history)

    async def shutdown(**kwargs):
        recovery = owned.store.read()['recovery_state']
        assert recovery['shutdown_incomplete']
        if risk_stop:
            assert recovery['halt_kind'] == 'manual' and recovery['reason'] == 'drawdown_global_limit'
        await core.after_order_cancellation()
        core_stopped.set()
        return True

    provider.initialize_order_book = initialize
    provider.release_order_books = release
    monkeypatch.setattr(host, '_wait_profile_cleanup', wait_cleanup)
    core.shutdown = AsyncMock(side_effect=shutdown)

    async def exercise():
        nonlocal advance
        preparation = ProfileSwitchPreparation(SimpleNamespace(id='pending', generation=1), provider, [])
        await preparation.task
        preparation.references['okx'] = {'BTC-USDT'}
        host.profile_switch = preparation
        acquire = asyncio.create_task(provider.acquire_order_books('okx', ['BTC-USDT'], object()))
        stop = None
        try:
            await asyncio.wait_for(book_started.wait(), 3)
            if retiring:
                host._retire_profile_switch()
                await asyncio.wait_for(release_started.wait(), 3)
                host.prepare_profile_switch(preparation.session)
                assert host.profile_switch is None
            if risk_stop:
                host.strategy_stop(mm_drawdown_reason='drawdown_global_limit')
                stop = asyncio.create_task(host.stop_core())
            else:
                owned.store.control(expected_version=1, desired_state='stopped')
                stop = asyncio.create_task(host.observe_once())
            await asyncio.wait_for(core_stopped.wait(), 3)
            await asyncio.wait_for(release_started.wait(), 3)
            await asyncio.wait_for(waiting_cleanup.wait(), 3)
            assert not acquire.done() and not owner.allow_new_orders
            assert not owned.store.read()['recovery_state']['runtime_active']
            advance = 8.25
            done, _ = await asyncio.wait({stop}, timeout=1)
            assert stop in done and not acquire.done()
            if risk_stop:
                assert stop.result() is False
                assert owned.store.read()['recovery_state']['halt_kind'] == 'manual'
            else:
                with pytest.raises(RuntimeError, match='Service cleanup did not complete'):
                    stop.result()
                assert owned.store.read()['acknowledged_version'] != 2
            release_book.set()
            assert await host._wait_profile_cleanup()
        finally:
            if stop is not None and not stop.done():
                stop.cancel()
            release_book.set()
            await asyncio.gather(acquire, *([stop] if stop is not None else []), return_exceptions=True)

    owned.loop.run_until_complete(exercise())
    assert not BotOwnership(owned.engine, owned.store.bot_id).try_acquire()


class Throttler:
    def __init__(self, enter=None, release=None):
        self.enter = enter
        self.release = release

    @asynccontextmanager
    async def execute_task(self, limit_id):
        if self.enter:
            self.enter.set()
        if self.release:
            await self.release.wait()
        yield


def assistant(throttler=None):
    response = MagicMock(status=200, headers={})
    response.json = AsyncMock(return_value={"code": "0", "data": [{"clOrdId": "order-1", "ordId": "exchange-1", "sCode": "0"}]})
    connection = MagicMock()
    connection.call = AsyncMock(return_value=response)
    return RESTAssistant(connection, throttler or Throttler()), connection


async def accept_native_order(request):
    client_id = json.loads(request.data)["clOrdId"]
    response = MagicMock(status=200)
    response.json = AsyncMock(return_value={"code": "0", "data": [
        {"clOrdId": client_id, "ordId": "venue-" + client_id, "sCode": "0"}]})
    return response


async def send(rest, path=ORDER_PATH):
    return await rest.execute_request(url="https://offline.invalid" + path, method=RESTMethod.POST,
                                      throttler_limit_id="order", is_auth_required=True,
                                      data={"clOrdId": "order-1", "instId": "BTC-USDT", "side": "buy", "sz": "0.1"})


@pytest.mark.parametrize('path', ['/api/v5/trade/cancel-order', '/api/v5/trade/cancel-batch-orders'])
def test_cancel_reads_only_physical_ownership_even_when_halted(owned, path):
    owned.store.control(expected_version=1, desired_state='stopped')
    owned.owner.require_recovery('test halted owner')
    rest, transport = assistant()
    proofs = []

    def capture(connection, cursor, statement, *args):
        if 'pg_locks' in statement:
            proofs.append((connection is owned.owner.connection, tuple(column.name for column in cursor.description)))

    event.listen(owned.engine, 'after_cursor_execute', capture)
    try:
        owned.loop.run_until_complete(send(rest, path=path))
    finally:
        event.remove(owned.engine, 'after_cursor_execute', capture)
    assert proofs == [(False, ('owner_present',))]
    transport.call.assert_awaited_once()

    with owned.engine.begin() as connection:
        connection.execute(text('SELECT pg_terminate_backend(:pid)'), {'pid': owned.owner.backend_pid})
    with pytest.raises(OwnershipLost):
        owned.loop.run_until_complete(send(rest, path=path))
    transport.call.assert_awaited_once()


def test_mm_final_gate_rejects_expired_or_superseded_step_while_cancel_remains_allowed(owned):
    snapshot = {"id": "session-1", "generation": 0, "status": "running", "started_at": time.time() - 1,
                "expires_at": time.time() + 60, "step_expires_at": time.time() + 60}
    with owned.engine.begin() as connection:
        connection.execute(text("UPDATE bot_state SET config_type='mm-session', mm_session=CAST(:state AS jsonb)"),
                           {"state": json.dumps(snapshot)})
    owned.owner.mm_ready_check = lambda: True
    with session_order_scope("session-1", 0):
        intent(owned)
    # A new draw in the same control version must revoke a queued REST attempt.
    with owned.engine.begin() as connection:
        connection.execute(text("UPDATE bot_state SET mm_session=jsonb_set(mm_session, '{generation}', '1')"))
    rest, transport = assistant()
    with session_order_scope("session-1", 0):
        with pytest.raises(SubmissionBlocked):
            owned.loop.run_until_complete(send(rest))
    transport.call.assert_not_awaited()
    owned.loop.run_until_complete(send(rest, path="/api/v5/trade/cancel-order"))
    assert transport.call.await_count == 1


def test_strict_quote_guard_is_rechecked_after_throttle_and_does_not_block_cancel(owned):
    from test.hummingbot.strategy_v2.controllers.test_quote_guard import observation, ready_guard
    guard = ready_guard()
    current = [observation(timestamp=1002, now=1002)]
    snapshot = {"id": "session-guard", "generation": 0, "status": "running", "started_at": time.time() - 1,
                "expires_at": time.time() + 60, "step_expires_at": time.time() + 60}
    with owned.engine.begin() as connection:
        connection.execute(text("UPDATE bot_state SET config_type='mm-session', mm_session=CAST(:state AS jsonb)"),
                           {"state": json.dumps(snapshot)})
    owned.owner.mm_ready_check = lambda: guard.evaluate(current[0], Decimal("100"), time.monotonic())["ready"]
    with session_order_scope("session-guard", 0):
        tracked = intent(owned)

    class ChangedBookThrottle:
        @asynccontextmanager
        async def execute_task(self, limit_id):
            current[0] = observation(bids=[(109, 20)], asks=[(111, 20)], timestamp=1003, now=1003)
            yield

    rest, transport = assistant(ChangedBookThrottle())
    with pytest.raises(SubmissionBlocked):
        owned.loop.run_until_complete(send(rest))
    transport.call.assert_not_awaited()
    owned.owner.order_failed(owned.market, tracked)
    owned.loop.run_until_complete(send(rest, path="/api/v5/trade/cancel-order"))
    assert transport.call.await_count == 1
    assert not owned.store.read()["recovery_state"].get("halt")


def test_expiry_during_quote_guard_recovery_still_revokes_send(owned):
    from test.hummingbot.strategy_v2.controllers.test_quote_guard import observation, ready_guard
    guard = ready_guard()
    snapshot = {"id": "session-guard", "generation": 0, "status": "running", "started_at": time.time() - 1,
                "expires_at": time.time() + 60, "step_expires_at": time.time() + 60}
    with owned.engine.begin() as connection:
        connection.execute(text("UPDATE bot_state SET config_type='mm-session', mm_session=CAST(:state AS jsonb)"),
                           {"state": json.dumps(snapshot)})
    owned.owner.mm_ready_check = lambda: guard.evaluate(observation(), Decimal("100"), 100)["ready"]
    with session_order_scope("session-guard", 0):
        tracked = intent(owned)
    guard.evaluate(observation(), Decimal("120"), 3)
    with owned.engine.begin() as connection:
        connection.execute(text("UPDATE bot_state SET mm_session=jsonb_set(mm_session, '{expires_at}', to_jsonb(0))"))
    # Even a recovered market cannot renew the persisted session deadline.
    guard.evaluate(observation(timestamp=1004, now=1004), Decimal("100"), 4, sample=True)
    guard.evaluate(observation(timestamp=1006, now=1006), Decimal("100"), 6, sample=True)
    rest, transport = assistant()
    with pytest.raises(SubmissionBlocked):
        owned.loop.run_until_complete(send(rest))
    transport.call.assert_not_awaited()
    owned.owner.order_failed(owned.market, tracked)


def test_mm_intent_requires_scope_and_deadline(owned):
    snapshot = {"id": "session-1", "generation": 0, "status": "running", "started_at": time.time() - 120,
                "expires_at": time.time() - 1, "step_expires_at": time.time() - 1}
    with owned.engine.begin() as connection:
        connection.execute(text("UPDATE bot_state SET config_type='mm-session', mm_session=CAST(:state AS jsonb)"),
                           {"state": json.dumps(snapshot)})
    owned.owner.mm_ready_check = lambda: True
    with session_order_scope("session-1", 0):
        with pytest.raises(SubmissionBlocked):
            intent(owned)
    with pytest.raises(SubmissionBlocked):
        intent(owned)


def test_two_process_sessions_have_single_owner_and_increment_generation(owned):
    successor = BotOwnership(owned.engine, "hummingbot")
    assert successor.try_acquire() is False
    first_generation = owned.owner.generation
    owned.owner.release()
    assert successor.try_acquire()
    try:
        assert successor.generation == first_generation + 1
        assert owned.owner.store.read()["owner_uuid"] == successor.owner_uuid
    finally:
        successor.release()


def test_intent_precedes_wire_and_duplicate_physical_send_is_blocked(owned):
    intent(owned)
    with owned.manager.get_new_session() as session:
        assert session.get(Order, "order-1").creation_pending
        assert "order-1" in session.query(MarketState).one().saved_state
    rest, transport = assistant()
    owned.loop.run_until_complete(send(rest))
    assert transport.call.await_count == 1
    assert int(transport.call.call_args.args[0].headers["expTime"]) > 0
    with pytest.raises(SubmissionBlocked, match="already sent"):
        owned.loop.run_until_complete(send(rest))
    assert transport.call.await_count == 1


def test_lock_loss_during_throttle_wait_never_reaches_transport(owned):
    async def scenario():
        intent(owned)
        entered, release = asyncio.Event(), asyncio.Event()
        rest, transport = assistant(Throttler(entered, release))
        task = asyncio.create_task(send(rest))
        await asyncio.wait_for(entered.wait(), 1)
        with owned.engine.begin() as connection:
            connection.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": owned.owner.backend_pid})
        successor = BotOwnership(owned.engine, "hummingbot")
        assert successor.try_acquire()
        try:
            release.set()
            with pytest.raises(OwnershipLost):
                await task
            transport.call.assert_not_awaited()
            assert successor.store.read()["recovery_state"]["halt"]
        finally:
            successor.release()
    owned.loop.run_until_complete(scenario())


def test_inflight_uncertainty_survives_handover_and_further_restart(owned):
    async def scenario():
        intent(owned)
        accepted, finish = asyncio.Event(), asyncio.Event()
        rest, transport = assistant()
        response = transport.call.return_value

        async def delayed(request):
            accepted.set()
            await finish.wait()
            return response

        transport.call.side_effect = delayed
        task = asyncio.create_task(send(rest))
        await asyncio.wait_for(accepted.wait(), 1)
        with owned.engine.begin() as connection:
            connection.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": owned.owner.backend_pid})
        successor = BotOwnership(owned.engine, "hummingbot")
        assert successor.try_acquire()
        try:
            await successor.prepare(1, "test.yml")
            successor.allow_new_orders = True
            with pytest.raises(SubmissionBlocked):
                successor.check_owner(new_risk=True)
            # Even if readonly exchange reconciliation later resolves the order,
            # automatic restart must not erase the durable unresolved-effect gate.
            with owned.engine.begin() as connection:
                connection.execute(text("UPDATE public.orders SET creation_pending=false"))
            finish.set()
            # The new durable receipt writer also fences a late HTTP reply;
            # it may not write through the previous physical owner session.
            with pytest.raises(OwnershipLost):
                await task
        finally:
            successor.release()
        third = BotOwnership(owned.engine, "hummingbot")
        assert third.try_acquire()
        try:
            assert third.store.read()["recovery_state"]["halt"]
        finally:
            third.release()
    owned.loop.run_until_complete(scenario())


def test_stale_process_cannot_write_tracking_state(owned):
    intent(owned)
    with owned.engine.begin() as connection:
        connection.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": owned.owner.backend_pid})
    successor = BotOwnership(owned.engine, "hummingbot")
    assert successor.try_acquire()
    try:
        with pytest.raises(OwnershipLost):
            with owned.manager.get_new_session() as session, session.begin():
                session.query(MarketState).one().saved_state = {"stale": "must not overwrite"}
        with owned.engine.connect() as connection:
            state = connection.execute(text("SELECT saved_state FROM public.market_states")).scalar()
        assert "order-1" in state and "stale" not in state
    finally:
        successor.release()


@pytest.mark.parametrize('conflict', ['observed', 'checkpoint', 'send_marker'])
def test_synchronous_failure_never_discards_contradictory_submission_evidence(owned, conflict):
    from hummingbot.core.okx_fill_proof import order_evidence
    from hummingbot.model.runtime_journal import SubmissionAttempt

    order = intent(owned)
    identity = order.client_order_id
    if conflict == 'send_marker':
        seed_sent_attempt(owned, identity)
        owned.owner.sent_intents.discard(identity)  # Simulate losing the local marker.
    elif conflict == 'observed':
        order_evidence(order).observe(dict(ordId='venue', uTime='1700000001000'), OrderState.OPEN, Decimal(0))
    else:
        with owned.manager.get_new_session() as db, db.begin():
            saved = db.query(MarketState).one()
            saved.saved_state = {identity: dict(order.to_json(), last_venue_update_ms=1700000001000)}
    assert owned.owner.order_failed(owned.market, order)
    assert identity in owned.owner.active_intents and identity not in owned.owner.unsent_rejections
    assert owned.store.read()['recovery_state']['halt']
    with owned.manager.get_new_session() as db:
        assert db.get(Order, identity).creation_pending
        assert db.get(SubmissionAttempt, identity).state == ('possibly_sent' if conflict == 'send_marker' else 'prepared')
        assert identity in db.query(MarketState).one().saved_state


def test_control_change_after_intent_blocks_wire_and_unsent_identity_can_be_rejected(owned):
    order = intent(owned)
    owned.store.control(expected_version=1, desired_state="stopped")
    rest, transport = assistant()
    with pytest.raises(SubmissionBlocked):
        owned.loop.run_until_complete(send(rest))
    transport.call.assert_not_awaited()
    owned.owner.order_failed(owned.market, order)
    with owned.manager.get_new_session() as session:
        assert not session.get(Order, "order-1").creation_pending
        assert "order-1" not in session.query(MarketState).one().saved_state


def test_tracking_snapshot_excludes_queued_creates_without_durable_intent(owned):
    queued = InFlightOrder(client_order_id="queued-without-intent", trading_pair="BTC-USDT", order_type=OrderType.LIMIT,
                           trade_type=TradeType.BUY, amount=Decimal("0.1"), price=Decimal("100"), creation_timestamp=1700000000)
    owned.market.tracking_states[queued.client_order_id] = queued.to_json()
    intent(owned)
    with owned.manager.get_new_session() as session:
        assert session.get(Order, queued.client_order_id) is None
        assert set(session.query(MarketState).one().saved_state) == {"order-1"}
    # A superseding switch rejects both tasks. Only the persisted intent needs
    # durable rejection; a queued sibling must never be restored as a remote order.
    owned.owner.order_failed(owned.market, queued)
    owned.owner.order_failed(owned.market, owned.market.in_flight_orders["order-1"])
    with owned.manager.get_new_session() as session:
        assert session.query(MarketState).one().saved_state == {}


def test_account_mutation_pending_before_wire_and_cleared_only_after_positive_ack(owned):
    rest, transport = assistant()
    response = transport.call.return_value

    async def verify(request):
        assert owned.store.read()["recovery_state"]["pending_mutations"]
        return response

    transport.call.side_effect = verify
    loop_thread = threading.get_ident()
    recovery_writers = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        assert connection is not owned.owner.connection
        if (context.execution_options.get("ownership_row_writer") == "owner_recovery"
                or statement.startswith("UPDATE bot_state SET recovery_state=")):
            recovery_writers.append(threading.get_ident())

    event.listen(owned.engine, "before_cursor_execute", capture)
    try:
        owned.loop.run_until_complete(send(rest, sorted(ACCOUNT_PATHS)[0]))
    finally:
        event.remove(owned.engine, "before_cursor_execute", capture)
    assert not owned.store.read()["recovery_state"].get("pending_mutations")
    assert not owned.owner.account_lock.locked()
    assert len(recovery_writers) == 4 and loop_thread not in recovery_writers


@pytest.mark.parametrize("path", sorted(ACCOUNT_PATHS))
def test_stop_winning_before_account_mutation_row_lock_prevents_transport(owned, path):
    rest, transport = assistant()
    superseded = False

    def stop_before_write(connection, cursor, statement, parameters, context, executemany):
        nonlocal superseded
        if context.execution_options.get("ownership_row_writer") == "owner_recovery" and not superseded:
            superseded = True
            assert owned.store.control(expected_version=1, desired_state="stopped") == 2

    event.listen(owned.engine, "before_cursor_execute", stop_before_write)
    try:
        with pytest.raises(SubmissionBlocked):
            owned.loop.run_until_complete(send(rest, path))
    finally:
        event.remove(owned.engine, "before_cursor_execute", stop_before_write)

    row = owned.store.read()
    assert superseded and row["desired_state"] == "stopped"
    assert not row["recovery_state"].get("pending_mutations")
    assert owned.owner.account_token is None and not owned.owner.account_lock.locked()
    transport.call.assert_not_awaited()


def test_account_mutation_transport_failure_is_durable_and_closes_gate(owned):
    rest, transport = assistant()
    transport.call.side_effect = asyncio.TimeoutError
    with pytest.raises(asyncio.TimeoutError):
        owned.loop.run_until_complete(send(rest, sorted(ACCOUNT_PATHS)[0]))
    row = owned.store.read()
    assert row["recovery_state"]["halt"] and row["recovery_state"]["pending_mutations"]
    assert not owned.owner.allow_new_orders and not owned.owner.account_lock.locked()


@pytest.mark.parametrize("interrupt", ["shutdown", "cancel"])
def test_account_worker_drains_and_removes_only_its_unsent_marker(owned, interrupt):
    entered, release = asyncio.Event(), threading.Event()
    rest, transport = assistant()
    writers = []

    def hold_marker(connection, cursor, statement, parameters, context, executemany):
        if context.execution_options.get("ownership_row_writer") == "owner_recovery":
            writers.append(connection)
            if len(writers) == 1:
                owned.loop.call_soon_threadsafe(entered.set)
                assert release.wait(4)

    async def exercise():
        request = asyncio.create_task(send(rest, sorted(ACCOUNT_PATHS)[0]))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            if interrupt == "cancel":
                request.cancel()
            else:
                owned.owner.begin_shutdown()
            await asyncio.sleep(0)
            assert not request.done() and request in owned.owner.submission_tasks
            transport.call.assert_not_awaited()
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError if interrupt == "cancel" else SubmissionBlocked):
                await request

    event.listen(owned.engine, "before_cursor_execute", hold_marker)
    try:
        owned.loop.run_until_complete(exercise())
    finally:
        event.remove(owned.engine, "before_cursor_execute", hold_marker)
    state = owned.store.read()["recovery_state"]
    assert not state.get("pending_mutations") and not state.get("halt")
    assert len(writers) == 2 and not owned.owner.submission_tasks and not owned.owner.account_lock.locked()
    transport.call.assert_not_awaited()


def test_cancelled_account_ack_drains_its_commit_without_recording_a_halt(owned):
    entered, release = asyncio.Event(), threading.Event()
    rest, transport = assistant()
    writers = []

    def hold_ack(connection, cursor, statement, parameters, context, executemany):
        if context.execution_options.get("ownership_row_writer") == "owner_recovery":
            writers.append(connection)
            if len(writers) == 2:
                owned.loop.call_soon_threadsafe(entered.set)
                assert release.wait(4)

    async def exercise():
        request = asyncio.create_task(send(rest, sorted(ACCOUNT_PATHS)[0]))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            request.cancel()
            await asyncio.sleep(0)
            assert not request.done() and request in owned.owner.transport_tasks
            assert owned.store.read()["recovery_state"]["pending_mutations"]
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await request

    event.listen(owned.engine, "before_cursor_execute", hold_ack)
    try:
        owned.loop.run_until_complete(exercise())
    finally:
        event.remove(owned.engine, "before_cursor_execute", hold_ack)
    state = owned.store.read()["recovery_state"]
    assert len(writers) == 2 and not state.get("pending_mutations") and not state.get("halt")
    assert not owned.owner.transport_tasks and not owned.owner.account_lock.locked()
    transport.call.assert_awaited_once()


def test_postgres_mutations_without_service_owner_are_rejected(owned):
    install_guard(None)
    rest, transport = assistant()
    with pytest.raises(SubmissionBlocked, match="service ownership"):
        owned.loop.run_until_complete(send(rest))
    transport.call.assert_not_awaited()


def reconciliation_core(owned):
    owned.market.ready = True
    del owned.market._update_positions
    return SimpleNamespace(connector_manager=SimpleNamespace(connectors={"okx": owned.market}),
                           strategy=SimpleNamespace(_is_stop_triggered=False, max_global_pnl=Decimal("0"),
                                                    max_pnl_by_controller={}, drawdown_exited_controllers=[]),
                           trade_fill_db=owned.manager, markets_recorder=owned.recorder, KILL_TIMEOUT=20)


def test_mm_start_waits_for_recorder_capacity_without_marking_persistence_unhealthy(owned, monkeypatch):
    owner = owned.owner
    core = reconciliation_core(owned)
    with owned.engine.begin() as db:
        db.execute(text("UPDATE bot_state SET config_type = 'mm-session'"))
    monkeypatch.setattr(owner, '_open_orders', AsyncMock(return_value=[]))
    proved = asyncio.Event()
    check_intents = owner._check_intents

    def check(*args, **kwargs):
        check_intents(*args, **kwargs)
        proved.set()

    monkeypatch.setattr(owner, '_check_intents', check)

    async def exercise():
        with ExitStack() as stack:
            pool = owned.engine.pool
            for _ in range(pool.size() - pool.checkedout()):
                stack.enter_context(owned.engine.connect())
            with without_pool_wait(owned.engine):
                starting = asyncio.create_task(owner.reconcile(core))
                try:
                    await asyncio.wait_for(proved.wait(), 2)
                    assert not starting.done() and not owner.allow_new_orders
                    assert owned.manager.persistence_healthy
                finally:
                    stack.close()
                    await asyncio.wait_for(starting, 3)
        assert owner.allow_new_orders and not owner.lost and owned.manager.persistence_healthy

    owned.loop.run_until_complete(exercise())
    assert owned.store.read()['recovery_state']['automatic_recovery']['cold_recovery_supported']
    with owned.engine.connect() as db:
        assert db.scalar(text("SELECT payload->>'baseline' FROM runtime_checkpoints WHERE config_file_path = 'test.yml'")) == 'empty_ledger'


def test_mm_start_does_not_publish_a_checkpoint_after_stop_while_waiting_for_the_row(owned, monkeypatch):
    owner = owned.owner
    core = reconciliation_core(owned)
    with owned.engine.begin() as db:
        db.execute(text("UPDATE bot_state SET config_type = 'mm-session'"))
    monkeypatch.setattr(owner, '_open_orders', AsyncMock(return_value=[]))
    attempted, loop_thread = asyncio.Event(), threading.get_ident()

    def observe(connection, cursor, statement, parameters, context, many):
        if context.execution_options.get('ownership_row_writer') == 'owner_recovery':
            assert threading.get_ident() != loop_thread
            owned.loop.call_soon_threadsafe(attempted.set)

    async def exercise():
        with owned.engine.begin() as blocker:
            blocker.execute(text('SELECT bot_id FROM bot_state FOR UPDATE'))
            starting = asyncio.create_task(owner.reconcile(core))
            await asyncio.wait_for(attempted.wait(), 2)
            assert not starting.done() and not owner.allow_new_orders
            blocker.execute(text("UPDATE bot_state SET desired_state = 'stopped', control_version = 2"))
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(starting, 2)

    event.listen(owned.engine, 'before_cursor_execute', observe)
    try:
        owned.loop.run_until_complete(exercise())
    finally:
        event.remove(owned.engine, 'before_cursor_execute', observe)
    assert not owner.allow_new_orders and owned.manager.persistence_healthy
    assert 'automatic_recovery' not in owned.store.read()['recovery_state']
    with owned.engine.connect() as db:
        assert not db.scalar(text('SELECT count(*) FROM runtime_checkpoints'))


def test_reconciliation_blocks_unknown_exchange_orders_before_strategy_can_run(owned):
    core = reconciliation_core(owned)
    owned.owner._open_orders = AsyncMock(return_value=[{"clOrdId": "other-writer"}])
    with pytest.raises(SubmissionBlocked, match="untracked"):
        owned.loop.run_until_complete(owned.owner.reconcile(core))
    assert not owned.owner.allow_new_orders
    assert owned.store.read()["recovery_state"]["halt"]


@pytest.mark.parametrize('contention', ['row', 'pool'])
def test_startup_contention_preserves_untracked_order_evidence_and_original_error(owned, contention):
    from hummingbot.core.halt_diagnostics import halt_cause

    core = reconciliation_core(owned)
    owner = owned.owner
    owner._open_orders = AsyncMock(return_value=[{'clOrdId': 'untracked-order'}])

    async def shutdown(**kwargs):
        await core.after_order_cancellation()
        return True

    core.shutdown = AsyncMock(side_effect=shutdown)

    async def exercise():
        with ExitStack() as blockers:
            if contention == 'row':
                blocker = blockers.enter_context(owned.engine.begin())
                blocker.execute(text('SELECT bot_id FROM bot_state FOR UPDATE'))
            else:
                pool = owned.engine.pool
                for _ in range(pool.size() - pool.checkedout()):
                    blockers.enter_context(owned.engine.connect())
            with pytest.raises(UntrackedOpenOrders, match='untracked'):
                await owner.reconcile(core)
            assert owner.has_pending_halt and not owner.lost and not owner.allow_new_orders
            # A later generic startup failure must retain the earlier evidence.
            await owner._require_recovery_async('Strategy initialization/reconciliation failed; inspect sanitized logs.', retry=False)
        if contention == 'pool':
            assert await owner.shutdown_core(core)
        else:
            await owner.flush_pending_halt()

    owned.loop.run_until_complete(exercise())
    recovery = owned.store.read()['recovery_state']
    assert recovery['halt'] and recovery['startup_untracked_orders']['orders'][0]['client_order_id'] == 'untracked-order'
    assert halt_cause(recovery)['runtime_reason_code'] == 'startup_open_orders_failed'
    assert not owner.has_pending_halt and not owner.lost
    assert owned.manager.persistence_healthy


def test_untracked_order_disappearing_does_not_automatically_clear_startup_halt(owned):
    core = reconciliation_core(owned)
    owned.owner._open_orders = AsyncMock(return_value=[{'clOrdId': 'not-restored'}])
    owned.owner._refresh_orders = AsyncMock()
    owned.market.cancel_all = AsyncMock()
    with pytest.raises(SubmissionBlocked, match='untracked'):
        owned.loop.run_until_complete(owned.owner.reconcile(core))
    owned.market.cancel_all.assert_not_awaited()
    owned.owner._refresh_orders.assert_not_awaited()
    # A later revision can see no pending orders. That read alone cannot erase
    # unresolved history or reconstruct the authority of the failed startup.
    owned.owner._open_orders.return_value = []
    with pytest.raises(SubmissionBlocked, match='prior unresolved'):
        owned.loop.run_until_complete(owned.owner.reconcile(core))
    assert owned.store.read()['recovery_state']['halt']
    assert not owned.owner.allow_new_orders


def test_terminal_local_order_does_not_authorize_ignoring_an_untracked_venue_order(owned):
    core = reconciliation_core(owned)
    order = intent(owned)
    with owned.manager.get_new_session() as session, session.begin():
        row = session.get(Order, order.client_order_id)
        row.creation_pending, row.last_status = False, 'OrderCancelled'
    owned.market.in_flight_orders.clear()
    owned.owner._open_orders = AsyncMock(return_value=[dict(clOrdId=order.client_order_id, ordId='123', instId='BTC-USDT', side='buy')])
    owned.market.cancel_all = AsyncMock()
    with pytest.raises(SubmissionBlocked, match='untracked'):
        owned.loop.run_until_complete(owned.owner.reconcile(core))
    owned.market.cancel_all.assert_not_awaited()
    assert owned.store.read()['recovery_state']['halt']
    assert not owned.owner.allow_new_orders


def test_reconciliation_reads_back_cancellation_before_enabling_strategy(owned):
    core = reconciliation_core(owned)
    order = intent(owned)
    order.current_state = OrderState.OPEN
    with owned.manager.get_new_session() as session, session.begin():
        session.get(Order, order.client_order_id).creation_pending = False
    owned.owner._open_orders = AsyncMock(return_value=[dict(clOrdId=order.client_order_id, ordId='123', instId='BTC-USDT', side='buy')])
    observed = []

    async def refresh(connector, orders, **kwargs):
        observed.append(owned.owner.allow_new_orders)
        if connector.cancel_all.await_count:
            order.current_state = OrderState.CANCELED

    owned.market.cancel_all = AsyncMock()
    owned.owner._refresh_orders = AsyncMock(side_effect=refresh)
    owned.loop.run_until_complete(owned.owner.reconcile(core))
    assert owned.market.cancel_all.await_count == 1
    assert len(observed) == 2 and not any(observed)
    assert owned.owner.allow_new_orders


@pytest.mark.parametrize('native_state, amount, recorded_status', [
    ('filled', '0.1', 'BuyOrderCompleted'), ('canceled', '0.04', 'OrderCancelled'),
])
def test_startup_retries_legacy_terminal_order_until_fills_commit(owned, native_state, amount, recorded_status):
    class ReadyOKX(OkxExchange):
        @property
        def ready(self):
            return True

    owner, core = owned.owner, reconciliation_core(owned)
    order = intent(owned)
    order.creation_timestamp = time.time()
    order.update_exchange_order_id('123')
    order.current_state = OrderState.OPEN
    with owned.manager.get_new_session() as db, db.begin():
        row = db.get(Order, order.client_order_id)
        row.creation_pending, row.exchange_order_id, row.last_status = False, '123', 'BuyOrderCreated'
    connector = ReadyOKX(okx_api_key='offline', okx_secret_key='offline', okx_passphrase='offline', trading_pairs=['BTC-USDT'])
    connector.exchange_symbol_associated_to_pair = AsyncMock(return_value='BTC-USDT')
    connector._order_tracker.start_tracking_order(order)
    connector._order_tracker.TRADE_FILLS_WAIT_TIMEOUT = .01
    connector.cancel_all = AsyncMock()
    core.connector_manager.connectors = {connector.name: connector}
    owned.recorder._markets = [connector]
    status_reads = 0

    async def get(*, path_url, **kwargs):
        nonlocal status_reads
        assert kwargs['is_auth_required'] and not owner.allow_new_orders
        if path_url.endswith('/order'):
            status_reads += 1
            with owned.manager.get_new_session() as db:
                assert db.get(Order, order.client_order_id).last_status == 'BuyOrderCreated'
                assert db.query(TradeFill).filter_by(order_id=order.client_order_id).count() == 0
            return dict(code='0', data=[dict(instId='BTC-USDT', side='buy', ordId='123', clOrdId=order.client_order_id,
                                             state=native_state, sz='0.1', accFillSz=amount, uTime='1700000001000')])
        if path_url.endswith('/fills') and status_reads > 1:
            return dict(code='0', data=[dict(instId='BTC-USDT', side='buy', ordId='123', clOrdId=order.client_order_id,
                                             fillSz=amount, fillPx='100', fee='-.001', feeCcy='USDT',
                                             tradeId='10', ts='1700000001000')])
        assert path_url.endswith(('/orders-pending', '/fills', '/positions'))
        return dict(code='0', data=[])

    connector._api_get = AsyncMock(side_effect=get)
    owned.loop.run_until_complete(asyncio.wait_for(owner.reconcile(core), 5))
    with owned.manager.get_new_session() as db:
        assert db.get(Order, order.client_order_id).last_status == recorded_status
        assert db.query(TradeFill).filter_by(order_id=order.client_order_id).one().amount == Decimal(amount)
    connector.cancel_all.assert_not_awaited()
    assert status_reads == 2 and owner.allow_new_orders and order.is_done


@pytest.mark.parametrize('field, value', [('instId', 'ETH-USDT'), ('side', 'sell')])
def test_okx_spot_status_rejects_mismatched_market_or_side(owned, field, value):
    connector = OkxExchange(okx_api_key='offline', okx_secret_key='offline', okx_passphrase='offline', trading_pairs=['BTC-USDT'])
    order = intent(owned)
    order.update_exchange_order_id('123')
    order.current_state = OrderState.OPEN
    connector.exchange_symbol_associated_to_pair = AsyncMock(return_value='BTC-USDT')
    row = dict(clOrdId=order.client_order_id, ordId='123', instId='BTC-USDT', side='buy', state='canceled', uTime='1700000001000')
    row[field] = value
    connector._api_get = AsyncMock(return_value=dict(code='0', data=[row]))
    with pytest.raises(OSError, match='did not match'):
        owned.loop.run_until_complete(connector._request_order_status(order))
    assert order.current_state == OrderState.OPEN


@pytest.mark.parametrize('automatic', [False, True])
@pytest.mark.parametrize('fault', ['gateway', 'truncated_body'])
def test_startup_recovers_a_transient_open_orders_read(owned, monkeypatch, automatic, fault):
    owner = owned.owner
    core = reconciliation_core(owned)
    if automatic:
        owner.automatic_recovery.status['phase'] = 'bootstrapping_recovery'
        monkeypatch.setattr(owner.automatic_recovery, 'restore', AsyncMock())
        monkeypatch.setattr(owner.automatic_recovery, 'project', AsyncMock())
    error = OSError('GET returned HTTP status is 503.') if fault == 'gateway' else ClientPayloadError('truncated response')
    owner._open_orders = AsyncMock(side_effect=[error, []])
    owned.market.cancel_all = AsyncMock()

    owned.loop.run_until_complete(asyncio.wait_for(owner.reconcile(core), 4))

    assert owner._open_orders.await_count == 2 and owner.allow_new_orders
    owned.market.cancel_all.assert_not_awaited()
    assert not owned.store.read()['recovery_state'].get('halt')


@pytest.mark.parametrize('mode_available', [True, False])
def test_okx_perpetual_start_cannot_use_unverified_default_mode(owned, mode_available):
    class ReadyOKX(OkxPerpetualDerivative):
        @property
        def ready(self):
            return True

    owner, core = owned.owner, reconciliation_core(owned)
    connector = ReadyOKX(trading_pairs=['BTC-USDT'])
    connector.exchange_symbol_associated_to_pair = AsyncMock(return_value='BTC-USDT-SWAP')
    connector._contract_sizes['BTC-USDT'] = Decimal('.1')
    core.connector_manager.connectors = {connector.name: connector}
    mode_reads = 0

    async def get(*, path_url, **kwargs):
        nonlocal mode_reads
        if path_url.endswith('/config'):
            mode_reads += 1
            if mode_reads == 1:
                raise OSError('GET returned HTTP status is 503.')
            return dict(code='0', data=[dict(posMode='long_short_mode')] if mode_available else [])
        assert path_url.endswith(('/orders-pending', '/positions')) and not owner.allow_new_orders
        return dict(code='0', data=[])

    connector._api_get = AsyncMock(side_effect=get)
    connector._api_post = AsyncMock(return_value=dict(code='0', data=[dict(ordId='123', clOrdId='probe', sCode='0')]))

    async def run():
        await connector._initialize_position_mode()
        assert connector.position_mode == PositionMode.ONEWAY
        await owner.reconcile(core)
        assert owner.allow_new_orders and connector.position_mode == PositionMode.HEDGE
        await connector._place_order('probe', 'BTC-USDT', Decimal('.1'), TradeType.BUY, OrderType.LIMIT_MAKER,
                                     Decimal('100'), position_action=PositionAction.OPEN)

    if mode_available:
        owned.loop.run_until_complete(asyncio.wait_for(run(), 5))
        assert connector._api_post.await_args.kwargs['data']['posSide'] == 'long'
    else:
        with pytest.raises(SubmissionBlocked, match='position mode'):
            owned.loop.run_until_complete(asyncio.wait_for(run(), 5))
        assert not owner.allow_new_orders and owned.store.read()['recovery_state']['halt']
        connector._api_post.assert_not_awaited()
    assert mode_reads == 2


@pytest.mark.parametrize('fault', ['temporary', 'rejected', 'incomplete', 'stream_race', 'outside_scope', 'outside_flat',
                                   'outside_malformed', 'outside_net_flat'])
def test_okx_perpetual_startup_requires_a_new_complete_position_snapshot(owned, fault):
    class ReadyOKX(OkxPerpetualDerivative):
        @property
        def ready(self):
            return True

    owner = owned.owner
    core = reconciliation_core(owned)
    connector = ReadyOKX(trading_pairs=['BTC-USDT'])
    core.connector_manager.connectors = {connector.name: connector}
    owner._open_orders = AsyncMock(return_value=[])
    if fault.startswith('outside_'):
        connector._perpetual_trading.set_position_mode(PositionMode.HEDGE)
    connector._confirmed_position_mode = connector.position_mode  # Native network startup already verified the mode.
    connector.exchange_symbol_associated_to_pair = AsyncMock(return_value='BTC-USDT-SWAP')
    connector.position_snapshot_times['BTC-USDT'] = time.time()  # A cached proof from an earlier read.
    reads = 0
    requests = []

    async def read_positions(**request):
        nonlocal reads
        reads += 1
        assert request['path_url'] == '/api/v5/account/positions'
        assert request['is_auth_required'] and not owner.allow_new_orders
        requests.append(request['params'])
        if fault.startswith('outside_'):
            outside_position = {'outside_scope': '2', 'outside_flat': '0', 'outside_malformed': 'NaN', 'outside_net_flat': '0'}[fault]
            outside = dict(instId='ETH-USDT-SWAP', pos=outside_position, mgnMode='cross',
                           posSide='net' if fault == 'outside_net_flat' else 'long')
            rows = [outside] if 'instId' not in request['params'] else []
            return {'code': '0', 'data': rows}
        if reads == 1:
            if fault == 'temporary':
                raise OSError('GET returned HTTP status is 503.')
            if fault == 'rejected':
                raise OSError('GET returned HTTP status is 401.')
            if fault == 'incomplete':
                return {'code': '0', 'data': None}
            connector._position_event_versions['BTC-USDT'] = 1
        return {'code': '0', 'data': []}

    connector._api_get = AsyncMock(side_effect=read_positions)
    if fault in ('rejected', 'incomplete', 'outside_scope', 'outside_malformed', 'outside_net_flat'):
        with pytest.raises((OSError, ValueError, SubmissionBlocked)):
            owned.loop.run_until_complete(asyncio.wait_for(owner.reconcile(core), 5))
        assert reads == 1 and not owner.allow_new_orders
        assert owned.store.read()['recovery_state']['halt']
    else:
        owned.loop.run_until_complete(asyncio.wait_for(owner.reconcile(core), 5))
        assert reads == (1 if fault == 'outside_flat' else 2) and owner.allow_new_orders
        assert not owned.store.read()['recovery_state'].get('halt')
    assert requests == [{'instType': 'SWAP'}] * reads


@pytest.mark.parametrize('exposure', ['flat', 'open', 'malformed', 'rate_limited', 'retained', 'retained_changed',
                                      'retained_missing'])
def test_okx_spot_only_start_proves_account_swap_exposure(owned, exposure):
    class ReadyOKX(OkxExchange):
        @property
        def ready(self):
            return True

    owner = owned.owner
    core = reconciliation_core(owned)
    connector = ReadyOKX(okx_api_key='offline', okx_secret_key='offline', okx_passphrase='offline', trading_pairs=['BTC-USDT'])
    core.connector_manager.connectors = {connector.name: connector}
    amount = {'flat': '0', 'open': '2', 'malformed': 'NaN', 'rate_limited': '0', 'retained': '2',
              'retained_changed': '3', 'retained_missing': '0'}[exposure]
    responses = [dict(code='0', data=[dict(instId='ETH-USDT-SWAP', pos=amount, posSide='long', mgnMode='cross')])]
    if exposure == 'rate_limited':
        responses.insert(0, dict(code='50011', data=[]))
    if exposure.startswith('retained'):
        with owned.manager.get_new_session() as db, db.begin():
            db.add(Position(id='hold', controller_id='disabled-perp', connector_name='okx_perpetual',
                            trading_pair='ETH-USDT', side='BUY', amount=Decimal('.2'), timestamp=1,
                            volume_traded_quote=Decimal('20'), breakeven_price=Decimal('100'),
                            unrealized_pnl_quote=Decimal(0), realized_pnl_quote=Decimal(0), cum_fees_quote=Decimal(0)))

    async def read(*, path_url, params, is_auth_required=False, **kwargs):
        assert not owner.allow_new_orders
        if path_url == '/api/v5/public/instruments':
            assert not is_auth_required and params == {'instType': 'SWAP'} and exposure.startswith('retained')
            return dict(code='0', data=[dict(instId='ETH-USDT-SWAP', ctVal='0.1', ctValCcy='ETH', settleCcy='USDT')])
        assert is_auth_required
        if path_url == '/api/v5/trade/orders-pending':
            return dict(code='0', data=[])
        assert path_url == '/api/v5/account/positions' and params == {'instType': 'SWAP'}
        assert kwargs['limit_id'] == '/api/v5/account/config'
        return responses.pop(0)

    connector._api_get = AsyncMock(side_effect=read)
    if exposure in ('open', 'malformed', 'retained_changed', 'retained_missing'):
        with pytest.raises((SubmissionBlocked, ValueError)):
            owned.loop.run_until_complete(asyncio.wait_for(owner.reconcile(core), 5))
        assert not owner.allow_new_orders and owned.store.read()['recovery_state']['halt']
    else:
        owned.loop.run_until_complete(asyncio.wait_for(owner.reconcile(core), 5))
        assert owner.allow_new_orders and not owned.store.read()['recovery_state'].get('halt')
    assert not responses


@pytest.mark.parametrize('arrival', ['reference_books', 'checkpoint', 'contract_metadata', 'shutdown'])
def test_spot_checks_swap_positions_after_preparing_order_admission(owned, monkeypatch, arrival):
    class ReadyOKX(OkxExchange):
        @property
        def ready(self):
            return True

    owner, core = owned.owner, reconciliation_core(owned)
    connector = ReadyOKX(okx_api_key='offline', okx_secret_key='offline', okx_passphrase='offline', trading_pairs=['BTC-USDT'])
    core.connector_manager.connectors = {connector.name: connector}
    positions, reads = [], []
    if arrival == 'contract_metadata':
        with owned.manager.get_new_session() as db, db.begin():
            db.add(Position(id='hold', controller_id='disabled-perp', connector_name='okx_perpetual',
                            trading_pair='ETH-USDT', side='BUY', amount=Decimal('.2'), timestamp=1,
                            volume_traded_quote=Decimal('20'), breakeven_price=Decimal('100'),
                            unrealized_pnl_quote=Decimal(0), realized_pnl_quote=Decimal(0), cum_fees_quote=Decimal(0)))
        positions.append(dict(instId='ETH-USDT-SWAP', pos='2', posSide='long', mgnMode='cross'))

    async def late_position():
        assert not owner.allow_new_orders
        positions.append(dict(instId='BTC-USDT-SWAP', pos='1', posSide='long', mgnMode='cross'))

    async def read(*, path_url, **kwargs):
        assert not owner.allow_new_orders
        reads.append(path_url)
        if path_url.endswith('/orders-pending'):
            return dict(code='0', data=[])
        if path_url.endswith('/instruments'):
            await late_position()
            return dict(code='0', data=[dict(instId='ETH-USDT-SWAP', ctVal='0.1', ctValCcy='ETH', settleCcy='USDT')])
        assert path_url.endswith('/positions') and kwargs['is_auth_required']
        if arrival == 'shutdown':
            owner.begin_shutdown()
        return dict(code='0', data=list(positions))

    if arrival == 'checkpoint':
        with owned.engine.begin() as db:
            db.execute(text("UPDATE bot_state SET config_type = 'mm-session'"))
        original_publish = owner._publish_startup_checkpoint

        async def publish(*args):
            result = await original_publish(*args)
            await late_position()
            return result

        monkeypatch.setattr(owner, '_publish_startup_checkpoint', publish)

    connector._api_get = AsyncMock(side_effect=read)
    startup = owner.reconcile(core, before_admission=late_position if arrival == 'reference_books' else None)
    expected = asyncio.CancelledError if arrival == 'shutdown' else SubmissionBlocked
    with pytest.raises(expected):
        owned.loop.run_until_complete(asyncio.wait_for(startup, 5))
    assert not owner.allow_new_orders
    assert bool(owned.store.read()['recovery_state'].get('halt')) is (arrival != 'shutdown')
    assert reads.count('/api/v5/account/positions') == 1 and reads[-1] == '/api/v5/account/positions'


@pytest.mark.parametrize('update,venue', [
    (update, venue) for update in ('unknown_size', 'invalid_margin', 'open', 'cached')
    for venue in ('open', 'closed', 'absent')
] + [('invalid_margin', 'stale_zero'), ('racing_close', 'closed'), ('racing_close', 'open'), ('replay', 'closed')])
def test_account_position_scope_at_order_admission(owned, update, venue):
    class ReadyOKX(OkxPerpetualDerivative):
        @property
        def ready(self):
            return True

    owner, core = owned.owner, reconciliation_core(owned)
    connector = ReadyOKX(trading_pairs=['BTC-USDT'])
    core.connector_manager.connectors = {connector.name: connector}
    connector._perpetual_trading.set_position_mode(PositionMode.HEDGE)
    connector._confirmed_position_mode = PositionMode.HEDGE
    connector._contract_sizes['BTC-USDT'] = Decimal('.1')
    if update != 'unknown_size':
        connector._contract_sizes['ETH-USDT'] = Decimal('.01')
    connector._set_trading_pair_symbol_map(bidict({pair + '-SWAP': pair for pair in connector._contract_sizes}))
    owner._open_orders = AsyncMock(return_value=[])
    row = dict(instId='ETH-USDT-SWAP', pos='3', posSide='long', mgnMode='cross', uTime='1200',
               avgPx='100', lever='1', upl='0')
    closed = dict(row, pos='0', uTime='1300')
    reads = []

    async def read(*, path_url, params, is_auth_required):
        assert is_auth_required and not owner.allow_new_orders
        assert path_url == '/api/v5/account/positions' and params == {'instType': 'SWAP'}
        reads.append(params)
        if update == 'racing_close' and len(reads) == 1:
            await connector._user_stream_event_listener()
            rows = [row]
        elif update not in ('cached', 'replay') and len(reads) == 1:
            rows = []
        elif venue == 'stale_zero':
            rows = [dict(closed, uTime='1100')] if len(reads) == 2 else [row]
        else:
            opened = dict(row, uTime='1400') if update == 'racing_close' else row
            rows = {'open': [opened], 'closed': [closed], 'absent': []}[venue]
        return dict(code='0', data=rows)

    async def messages():
        event = closed if update == 'racing_close' else row.copy()
        if update == 'invalid_margin':
            del event['mgnMode']
        yield dict(arg=dict(channel='positions', instType='SWAP'), data=[event])

    connector._api_get = read
    connector._iter_user_event_queue = messages

    async def start():
        if update == 'racing_close':
            await owner.reconcile(core)
        elif update == 'replay':
            await owner.reconcile(core)
            await connector._user_stream_event_listener()
            assert connector.position_evidence_is_current('BTC-USDT')
        elif update == 'cached':
            await connector._user_stream_event_listener()
            await owner.reconcile(core)
        else:
            await owner.reconcile(core, before_admission=connector._user_stream_event_listener)

    if venue in ('open', 'stale_zero'):
        with pytest.raises(SubmissionBlocked, match='outside the configured instruments'):
            owned.loop.run_until_complete(asyncio.wait_for(start(), 5))
        assert not owner.allow_new_orders and owned.store.read()['recovery_state']['halt']
    else:
        owned.loop.run_until_complete(asyncio.wait_for(start(), 5))
        assert owner.allow_new_orders and not owned.store.read()['recovery_state'].get('halt')
        assert not connector.account_positions
    assert len(reads) == (1 if update in ('cached', 'replay') else 3 if venue == 'stale_zero' else 2)


@pytest.mark.parametrize('signed_mode', ['net_mode', 'long_short_mode'])
@pytest.mark.parametrize('poll_first', [False, True])
@pytest.mark.parametrize('pair', ['BTC-USDT', 'ETH-USDT'])
def test_perpetual_revalidates_mode_conflict_before_order_admission(owned, signed_mode, poll_first, pair):
    class ReadyOKX(OkxPerpetualDerivative):
        @property
        def ready(self):
            return True

    owner, core = owned.owner, reconciliation_core(owned)
    connector = ReadyOKX(trading_pairs=['BTC-USDT'])
    core.connector_manager.connectors = {connector.name: connector}
    connector._perpetual_trading.set_position_mode(PositionMode.HEDGE)
    connector._confirmed_position_mode = PositionMode.HEDGE
    connector.exchange_symbol_associated_to_pair = AsyncMock(return_value='BTC-USDT-SWAP')
    connector.trading_pair_associated_to_exchange_symbol = AsyncMock(return_value=pair)
    reads = []

    async def read(*, path_url, **kwargs):
        assert kwargs['is_auth_required'] and not owner.allow_new_orders
        reads.append(path_url)
        return dict(code='0', data=[dict(posMode=signed_mode)] if path_url.endswith('/config') else [])

    async def finish_references():
        assert 'BTC-USDT' in connector.position_snapshot_times
        await connector._process_account_position_event(dict(instId=f'{pair}-SWAP', pos='0', posSide='net', uTime='2000'))
        assert connector._position_mode_versions[pair].awaiting_snapshot
        if poll_first:
            await connector._update_positions()
            assert 'BTC-USDT' in connector.position_snapshot_times

    connector._api_get = AsyncMock(side_effect=read)
    startup = owner.reconcile(core, before_admission=finish_references)
    if signed_mode == 'net_mode':
        with pytest.raises(SubmissionBlocked, match='position mode'):
            owned.loop.run_until_complete(asyncio.wait_for(startup, 5))
        assert not owner.allow_new_orders and owned.store.read()['recovery_state']['halt']
    else:
        owned.loop.run_until_complete(asyncio.wait_for(startup, 5))
        assert owner.allow_new_orders and not owned.store.read()['recovery_state'].get('halt')
    last_read = ['/api/v5/account/config']
    if signed_mode == 'long_short_mode':
        last_read.append('/api/v5/account/positions')
    assert reads[-len(last_read):] == last_read
    assert reads.count('/api/v5/account/config') == 1


@pytest.mark.parametrize('side', ['long', 'short'])
@pytest.mark.parametrize('isolated', [True, False])
def test_admission_rechecks_margin_even_when_total_position_is_unchanged(owned, side, isolated):
    class ReadyOKX(OkxPerpetualDerivative):
        @property
        def ready(self):
            return True

    owner, core = owned.owner, reconciliation_core(owned)
    connector = ReadyOKX(trading_pairs=['BTC-USDT'])
    core.connector_manager.connectors = {connector.name: connector}
    connector._perpetual_trading.set_position_mode(PositionMode.HEDGE)
    connector._confirmed_position_mode = PositionMode.HEDGE
    connector.exchange_symbol_associated_to_pair = AsyncMock(return_value='BTC-USDT-SWAP')
    connector.trading_pair_associated_to_exchange_symbol = AsyncMock(return_value='BTC-USDT')
    connector._contract_sizes['BTC-USDT'] = Decimal('.1')
    owner._open_orders = AsyncMock(return_value=[])
    hold = SimpleNamespace(connector_name=connector.name, trading_pair='BTC-USDT',
                           net_amount_base=Decimal('.2' if side == 'long' else '-.2'))
    core.strategy.executor_orchestrator = SimpleNamespace(positions_held={'maker': [hold]})
    cross = dict(instId='BTC-USDT-SWAP', pos='2', posSide=side, mgnMode='cross',
                 avgPx='100', lever='1', upl='0', uTime='1000')
    connector._api_get = AsyncMock(return_value=dict(code='0', data=[cross]))

    async def refresh():
        assert not owner.allow_new_orders and 'BTC-USDT' in connector.position_snapshot_times
        rows = [dict(cross, pos='0' if isolated else '2', uTime='2000'),
                dict(cross, pos='2' if isolated else '0', uTime='2000', mgnMode='isolated', posId='101')]
        connector._api_get.return_value = dict(code='0', data=rows)
        await connector._update_positions()

    startup = owner.reconcile(core, before_admission=refresh)
    if isolated:
        with pytest.raises(SubmissionBlocked, match='cross margin'):
            owned.loop.run_until_complete(asyncio.wait_for(startup, 5))
        assert not owner.allow_new_orders and owned.store.read()['recovery_state']['halt']
    else:
        owned.loop.run_until_complete(asyncio.wait_for(startup, 5))
        assert owner.allow_new_orders and not owned.store.read()['recovery_state'].get('halt')


@pytest.mark.parametrize('arrival', ['owner_read', 'reference_books', 'publish_checkpoint'])
@pytest.mark.parametrize('amount', ['0', '2', 'NaN'])
def test_okx_perpetual_position_change_is_checked_at_order_admission(owned, monkeypatch, arrival, amount):
    class ReadyOKX(OkxPerpetualDerivative):
        @property
        def ready(self):
            return True

    owner = owned.owner
    core = reconciliation_core(owned)
    connector = ReadyOKX(trading_pairs=['BTC-USDT'])
    core.connector_manager.connectors = {connector.name: connector}
    connector._confirmed_position_mode = connector.position_mode
    connector.exchange_symbol_associated_to_pair = AsyncMock(return_value='BTC-USDT-SWAP')
    connector.trading_pair_associated_to_exchange_symbol = AsyncMock(return_value='BTC-USDT')
    connector._contract_sizes['BTC-USDT'] = Decimal('.1')
    connector._api_get = AsyncMock(return_value=dict(code='0', data=[]))
    original_read = owner._read_owner_async
    original_publish = owner._publish_startup_checkpoint
    late = dict(instId='BTC-USDT-SWAP', pos=amount, posSide='long', mgnMode='cross',
                avgPx='100', lever='1', upl='0', uTime='1700000000000', tradeId='1')
    injected = False

    async def push():
        nonlocal injected
        assert not injected and not owner.allow_new_orders and 'BTC-USDT' in connector.position_snapshot_times
        injected = True
        if amount == 'NaN':
            # The listener catches the parse failure. A fresh signed read must
            # discover the unrecorded position before the owner opens admission.
            with pytest.raises(ValueError):
                await connector._process_account_position_event(late)
            connector._api_get.return_value = dict(code='0', data=[dict(late, pos='2')])
        else:
            await connector._process_account_position_event(late)

    async def owner_read(**kwargs):
        if kwargs.get('include_pending'):
            await push()
        return await original_read(**kwargs)

    async def publish(*args):
        result = await original_publish(*args)
        await push()
        return result

    if arrival == 'owner_read':
        monkeypatch.setattr(owner, '_read_owner_async', owner_read)
    elif arrival == 'publish_checkpoint':
        with owned.engine.begin() as db:
            db.execute(text("UPDATE bot_state SET config_type = 'mm-session'"))
        monkeypatch.setattr(owner, '_publish_startup_checkpoint', publish)

    startup = owner.reconcile(core, before_admission=push if arrival == 'reference_books' else None)
    if amount in ('2', 'NaN'):
        with pytest.raises(SubmissionBlocked, match='positions do not match'):
            owned.loop.run_until_complete(asyncio.wait_for(startup, 5))
        assert not owner.allow_new_orders and owned.store.read()['recovery_state']['halt']
    else:
        owned.loop.run_until_complete(asyncio.wait_for(startup, 5))
        assert owner.allow_new_orders and not owned.store.read()['recovery_state'].get('halt')
    assert injected
    assert connector._api_get.await_count == (3 if amount == 'NaN' else 2)


@pytest.mark.parametrize('mixed_failures', [False, True])
def test_automatic_startup_fails_closed_on_rejected_exchange_credentials(owned, monkeypatch, mixed_failures, caplog):
    owner = owned.owner
    core = reconciliation_core(owned)
    owner.automatic_recovery.status['phase'] = 'bootstrapping_recovery'
    monkeypatch.setattr(owner.automatic_recovery, 'restore', AsyncMock())
    monkeypatch.setattr(owner.automatic_recovery, 'project', AsyncMock())
    rejected = OSError('GET returned HTTP status is 401. private-credential-canary')
    if mixed_failures:
        core.connector_manager.connectors['okx_perpetual'] = SimpleNamespace(ready=True, in_flight_orders={})
        owner._open_orders = AsyncMock(side_effect=[OSError('GET returned HTTP status is 503.'), rejected])
    else:
        owner._open_orders = AsyncMock(side_effect=rejected)
    owned.market.cancel_all = AsyncMock()

    with pytest.raises(OSError) as caught:
        owned.loop.run_until_complete(asyncio.wait_for(owner.reconcile(core), 3))

    assert caught.value is rejected
    assert owner._open_orders.await_count == 1 + int(mixed_failures)
    owned.market.cancel_all.assert_not_awaited()
    assert not owner.allow_new_orders and owned.store.read()['recovery_state']['halt']
    diagnostic, = (record for record in caplog.records if getattr(record, 'event', None) == 'startup_reconciliation_failed')
    assert diagnostic.reason_code == 'startup_open_orders_failed' and diagnostic.error_type == 'OSError'
    assert 'private-credential-canary' not in caplog.text


@pytest.mark.parametrize('automatic', [False, True])
def test_startup_readback_retry_keeps_the_original_cancel_ack(owned, monkeypatch, automatic):
    owner = owned.owner
    core = reconciliation_core(owned)
    order = intent(owned)
    order.current_state = OrderState.OPEN
    with owned.manager.get_new_session() as session, session.begin():
        session.get(Order, order.client_order_id).creation_pending = False
    if automatic:
        owner.automatic_recovery.status['phase'] = 'bootstrapping_recovery'
        monkeypatch.setattr(owner.automatic_recovery, 'restore', AsyncMock())
        monkeypatch.setattr(owner.automatic_recovery, 'project', AsyncMock())
    owner._open_orders = AsyncMock(return_value=[dict(clOrdId=order.client_order_id, ordId='123', instId='BTC-USDT', side='buy')])
    owned.market.cancel_all = AsyncMock(return_value=[CancellationResult(order.client_order_id, True)])
    reads = 0

    async def refresh(connector, orders):
        nonlocal reads
        reads += 1
        assert not owner.allow_new_orders
        if reads == 2:
            raise OSError('GET returned HTTP status is 503.')
        if reads == 3:
            assert connector.cancel_all.await_count == 1
            order.current_state = OrderState.CANCELED

    owner._refresh_orders = AsyncMock(side_effect=refresh)
    sleep = asyncio.sleep
    settled_waits = []

    async def observe_wait(delay, *args, **kwargs):
        if order.is_done and delay == .1:
            settled_waits.append(delay)
        return await sleep(delay, *args, **kwargs)

    monkeypatch.setattr(asyncio, 'sleep', observe_wait)
    owned.loop.run_until_complete(asyncio.wait_for(owner.reconcile(core), 4))

    assert reads == 3 and order.is_done and owner.allow_new_orders
    assert not settled_waits
    owned.market.cancel_all.assert_awaited_once()
    owner._open_orders.assert_awaited_once()
    assert not owned.store.read()['recovery_state'].get('halt')


def test_cold_reconciliation_waits_for_owner_read_while_cancellations_settle(owned, monkeypatch):
    owner = owned.owner
    core = reconciliation_core(owned)
    order = intent(owned)
    order.current_state = OrderState.OPEN
    with owned.manager.get_new_session() as session, session.begin():
        session.get(Order, order.client_order_id).creation_pending = False
    owner.automatic_recovery.status['phase'] = 'bootstrapping_recovery'
    monkeypatch.setattr(owner.automatic_recovery, 'restore', AsyncMock())
    monkeypatch.setattr(owner.automatic_recovery, 'project', AsyncMock())
    monkeypatch.setattr(owner, '_open_orders', AsyncMock(return_value=[dict(clOrdId=order.client_order_id, ordId='123', instId='BTC-USDT', side='buy')]))
    entered, release = asyncio.Event(), threading.Event()
    execute_read = owner._execute_owner_read

    def hold_read(*args):
        owned.loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return execute_read(*args)

    async def refresh(connector, orders, **kwargs):
        assert not owner.allow_new_orders
        if connector.cancel_all.await_count:
            assert release.is_set()
            order.current_state = OrderState.CANCELED

    monkeypatch.setattr(owner, '_refresh_orders', AsyncMock(side_effect=refresh))

    async def exercise():
        owner_read = None
        with ExitStack() as checkouts:
            def unblock():
                checkouts.close()
                release.set()

            async def cancel_all(timeout):
                nonlocal owner_read
                pool = owned.engine.pool
                for _ in range(pool.size() - pool.checkedout()):
                    checkouts.enter_context(owned.engine.connect())
                monkeypatch.setattr(owner, '_execute_owner_read', hold_read)
                owner_read = asyncio.create_task(owner._read_owner_async(identity_only=True))
                await asyncio.wait_for(entered.wait(), 2)
                # Keep the pool exhausted until reconciliation yields to join
                # the in-flight read after the cancel acknowledgement.
                owned.loop.call_soon(unblock)

            monkeypatch.setattr(owned.market, 'cancel_all', AsyncMock(side_effect=cancel_all))
            try:
                await asyncio.wait_for(owner.reconcile(core), 8)
            finally:
                unblock()
                if owner_read is not None:
                    await asyncio.gather(owner_read, return_exceptions=True)

    owned.loop.run_until_complete(exercise())
    assert order.is_done and owner.allow_new_orders and not owner.lost
    state = owned.store.read()['recovery_state']
    assert not state.get('halt') and state['automatic_recovery']['phase'] == 'idle'


def test_reconciliation_verifies_pending_intents_without_recorder_checkout(owned, monkeypatch):
    owner = owned.owner
    core = reconciliation_core(owned)
    owner.automatic_recovery.status['phase'] = 'bootstrapping_recovery'
    monkeypatch.setattr(owner.automatic_recovery, 'restore', AsyncMock())
    monkeypatch.setattr(owner.automatic_recovery, 'project', AsyncMock())
    monkeypatch.setattr(owner, '_open_orders', AsyncMock(return_value=[]))
    checkout = MagicMock(side_effect=PoolTimeout('Temporary recorder pool exhaustion'))
    monkeypatch.setattr(owned.manager, 'get_new_session', checkout)

    owned.loop.run_until_complete(asyncio.wait_for(owner.reconcile(core), 5))

    checkout.assert_not_called()
    assert owned.manager.persistence_healthy and owner.allow_new_orders
    state = owned.store.read()['recovery_state']
    assert not state.get('halt') and state['automatic_recovery']['phase'] == 'idle'


def test_checkpoint_restore_preserves_loss_limits_and_halt(owned):
    core = reconciliation_core(owned)
    owned.owner._mutate_recovery(lambda state: state.update(halt=True, strategy_checkpoints={"test.yml": {
        "_is_stop_triggered": True, "max_global_pnl": "12.345678", "max_pnl_by_controller": {"stable-id": "5.2"},
        "drawdown_exited_controllers": ["stable-id"]}}))
    owned.owner._open_orders = AsyncMock(return_value=[])
    with pytest.raises(SubmissionBlocked, match="prior unresolved"):
        owned.loop.run_until_complete(owned.owner.reconcile(core))
    assert core.strategy._is_stop_triggered
    assert core.strategy.max_global_pnl == Decimal("12.345678")
    assert core.strategy.max_pnl_by_controller == {"stable-id": Decimal("5.2")}
    assert core.strategy.drawdown_exited_controllers == ["stable-id"]
    assert not owned.owner.allow_new_orders


def test_position_mismatch_blocks_reconciliation(owned):
    core = reconciliation_core(owned)
    connector = SimpleNamespace(name="okx_perpetual", account_positions={"BTC": SimpleNamespace(
        amount=Decimal("0.1"), trading_pair="BTC-USDT", position_side=SimpleNamespace(name="LONG"))})
    with pytest.raises(SubmissionBlocked, match="positions"):
        BotOwnership._verify_positions(core, connector)


def test_clean_shutdown_checkpoints_before_cleanup_and_closes_runtime_marker(owned):
    core = reconciliation_core(owned)
    core.strategy.max_global_pnl = Decimal("42.5")

    async def shutdown(**kwargs):
        assert not owned.owner.allow_new_orders
        assert owned.store.read()["recovery_state"]["shutdown_incomplete"]
        core.strategy._is_stop_triggered = True
        await core.after_order_cancellation()
        return True

    core.shutdown = AsyncMock(side_effect=shutdown)
    assert owned.loop.run_until_complete(owned.owner.shutdown_core(core, timeout=1))
    recovery = owned.store.read()["recovery_state"]
    assert not recovery.get("halt") and not recovery["runtime_active"]
    assert not recovery.get("shutdown_incomplete")
    checkpoint = recovery["strategy_checkpoints"]["test.yml"]
    assert not checkpoint["_is_stop_triggered"] and checkpoint["max_global_pnl"] == "42.5"


def test_clean_shutdown_clears_settled_scoped_recovery_metadata(owned):
    core = reconciliation_core(owned)
    recovery = owned.owner.automatic_recovery
    orders = [intent(owned, f'resolved-{index}') for index in range(5)]
    for index, order in enumerate(orders):
        venue_id = str(100 + index)
        order.update_exchange_order_id(venue_id)
        order.current_state = OrderState.CANCELED
        owned.market.tracking_states[order.client_order_id] = order.to_json()
        owned.recorder._did_cancel_order(MarketEvent.OrderCancelled.value, owned.market,
                                         OrderCancelledEvent(1700000001, order.client_order_id, venue_id))
    owned.market.in_flight_orders.clear()
    recovery.status.update(phase='reconciling', isolated=True, quarantined_orders=5, admission_mode='funded_spot_sell',
                           reserved_base={'BTC': '0.1'}, reserved_quote_worst_case='49.58',
                           order_id=orders[0].client_order_id, started_at=1.0, next_retry_at=2.0, last_progress_at=1.5,
                           cold_recovery_supported=True, reason_code='order_outcome_unknown')
    recovery.quarantined = {order.client_order_id: {} for order in orders}
    recovery.attempt_retry = {orders[0].client_order_id: (3, 1)}
    recovery.resume_scope = ('old-session', 1)
    recovery.next_poll, recovery.failures = 3, 1
    owned.owner._mutate_recovery(lambda state: state.update(automatic_recovery=dict(recovery.status)))

    async def shutdown(**kwargs):
        await core.after_order_cancellation()
        return True

    core.shutdown = shutdown
    assert owned.loop.run_until_complete(owned.owner.shutdown_core(core))
    state = owned.store.read()['recovery_state']
    assert not state.get('halt') and not state['runtime_active']
    persisted = state['automatic_recovery']
    assert persisted == recovery.status
    assert persisted['phase'] == 'idle' and persisted['cold_recovery_supported'] is True
    assert not persisted.get('isolated') and not persisted.get('quarantined_orders')
    assert persisted.get('reserved_base', {}) == {} and Decimal(persisted.get('reserved_quote_worst_case', '0')) == 0
    assert all(persisted.get(key) is None for key in ('order_id', 'started_at', 'next_retry_at', 'last_progress_at', 'reason_code'))
    assert not recovery.quarantined and not recovery.attempt_retry and recovery.resume_scope is None
    assert recovery.next_poll == recovery.failures == 0


@pytest.mark.parametrize('late', [False, True])
def test_observer_dispatches_shutdown_for_pending_halt_during_automatic_recovery(owned, late):
    from hummingbot.cli.service import ServiceHost
    from hummingbot.client.config.runtime_config import RuntimeSettings

    core = reconciliation_core(owned)
    core._strategy_running = core._is_running = True
    owner = owned.owner
    owner.automatic_recovery.status['phase'] = 'reconciling'
    owner.automatic_recovery.poll = MagicMock()
    host = ServiceHost(RuntimeSettings.from_environment({'DATABASE_URL': 'postgresql://unused/test'}),
                       asyncio.Event(), MagicMock())
    host.owner, host.hb, host.applied_version = owner, SimpleNamespace(trading_core=core), 1
    host.running, host.phase = True, 'running'
    host.stop_core = AsyncMock(return_value=True)
    host.capture_liquidity_observation = AsyncMock()
    host.capture_overview_observation = MagicMock()
    host.publish_status = host.poll_reconciliation = AsyncMock()
    host.poll_funding = host.poll_outflow = MagicMock()
    owner._on_halt_pending = host._observer_wakeup.set

    def halt():
        owner.fill_committed({'late_held_fill': True})

    if late:
        host.confirmed_runtime_problem = AsyncMock(side_effect=halt)

    async def exercise():
        with owned.engine.begin() as blocker:
            blocker.execute(text('SELECT bot_id FROM bot_state FOR UPDATE'))
            if not late:
                halt()
            await host.observe_once()
            assert owner.has_pending_halt and not host.runtime_healthy()
            host.stop_core.assert_awaited_once()
            owner.automatic_recovery.poll.assert_not_called()
            assert not host.running and host.phase == 'halted'
        await owner.flush_pending_halt()

    owned.loop.run_until_complete(exercise())
    assert owned.store.read()['recovery_state']['halt']


@pytest.mark.parametrize('late', [False, True])
@pytest.mark.parametrize('cleanup_succeeds', [False, True])
@pytest.mark.usefixtures('single_sql_worker')
def test_observer_durable_halt_drains_orders_and_preserves_recovery(owned, monkeypatch, late, cleanup_succeeds, run_test_worker):
    from hummingbot.cli.service import ServiceHost
    from hummingbot.client.config.runtime_config import RuntimeSettings

    core = reconciliation_core(owned)
    core._strategy_running = core._is_running = True
    order = intent(owned)
    order.current_state = OrderState.OPEN
    with owned.manager.get_new_session() as session, session.begin():
        session.get(Order, order.client_order_id).creation_pending = False

    def persist_halt():
        with owned.engine.begin() as connection:
            connection.execute(text("UPDATE bot_state SET recovery_state = recovery_state || CAST(:halt AS jsonb)"),
                               {'halt': json.dumps({'halt': True, 'reason': 'external-halt'})})

    entered, release = threading.Event(), threading.Event()
    late_halt_written = False
    read_threads, progressed = [], []

    async def runtime_problem():
        nonlocal late_halt_written
        if late:
            persist_halt()
            late_halt_written = True

    def delay_late_read(connection, cursor, statement, *args):
        if late_halt_written and not read_threads and 'recovery_state' in statement and 'pg_locks' in statement:
            read_threads.append(threading.get_ident())
            entered.set()
            progressed.append(release.wait(5))

    if not late:
        persist_halt()
    monkeypatch.setattr('hummingbot.core.mm_liquidity.capture_liquidity', lambda host: None)
    owned.owner._refresh_orders = AsyncMock()

    async def cancel_all(timeout):
        order.current_state = OrderState.CANCELED
        return []

    owned.market.cancel_all = AsyncMock(side_effect=cancel_all)

    async def shutdown(**kwargs):
        assert not owned.owner.allow_new_orders
        assert owned.store.read()['recovery_state']['shutdown_incomplete']
        if not cleanup_succeeds:
            return False
        await owned.market.cancel_all(5)
        await core.after_order_cancellation()
        core._strategy_running = core._is_running = False
        core.strategy = None
        core.connector_manager.connectors = {}
        return True

    core.shutdown = AsyncMock(side_effect=shutdown)
    host = ServiceHost(RuntimeSettings.from_environment({'DATABASE_URL': 'postgresql://unused/test'}),
                       asyncio.Event(), MagicMock())
    host.owner = owned.owner
    host.hb = SimpleNamespace(trading_core=core)
    host.running, host.phase, host.applied_version = True, 'running', 1
    host.confirmed_runtime_problem = runtime_problem
    host.poll_reconciliation = AsyncMock()
    host.poll_funding = host.poll_outflow = MagicMock()
    host.snapshot = lambda: dict(running=host.running, engine=dict(
        strategy_running=core._strategy_running, clock_running=core._is_running), reporting={'accounts': []})

    async def observe():
        task = asyncio.create_task(host.observe_once())
        try:
            if late:
                assert await run_test_worker(entered.wait, 5)
                release.set()
            await task
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

    event.listen(owned.engine, 'before_cursor_execute', delay_late_read)
    try:
        if cleanup_succeeds:
            owned.loop.run_until_complete(observe())
        else:
            with pytest.raises(RuntimeError, match='cleanup'):
                owned.loop.run_until_complete(observe())
    finally:
        event.remove(owned.engine, 'before_cursor_execute', delay_late_read)
    if late:
        assert len(read_threads) == 1 and read_threads[0] != threading.get_ident()
        assert progressed == [True], 'Engine could not make progress during the late HALT read'
    if cleanup_succeeds:
        assert order.current_state == OrderState.CANCELED
        owned.market.cancel_all.assert_awaited_once()
        owned.owner._refresh_orders.assert_awaited_once()
        assert owned.store.read()['status']['running'] is False
        assert owned.store.read()['status']['engine']['strategy_running'] is False
    else:
        assert order.current_state == OrderState.OPEN
        assert owned.store.read()['status'] is None
    recovery = owned.store.read()['recovery_state']
    assert recovery['halt'] and recovery['reason'] == 'external-halt'
    assert bool(recovery.get('shutdown_incomplete')) is not cleanup_succeeds
    assert not owned.owner.allow_new_orders
    successor = BotOwnership(owned.engine, 'hummingbot')
    assert not successor.try_acquire()


@pytest.mark.parametrize('read', ['observe_state', 'observe_halt'])
def test_observer_rejects_a_lost_advisory_lock(owned, read):
    with owned.owner.connection.begin():
        unlocked = owned.owner.connection.scalar(text('SELECT pg_advisory_unlock(:namespace, :key)'),
                                                 {'namespace': OWNER_NAMESPACE, 'key': OWNER_KEY})
        assert unlocked
    with pytest.raises(OwnershipLost) as error:
        owned.loop.run_until_complete(getattr(owned.owner, read)())
    assert error.value.reason_code == 'ownership_identity_mismatch'
    assert owned.owner.lost and not owned.owner.allow_new_orders


def test_observer_halt_probe_uses_dedicated_owner_check_when_pool_unavailable(owned):
    owned.owner.require_recovery('test halted owner')
    with patch.object(owned.engine, 'connect', side_effect=PoolTimeout):
        assert owned.loop.run_until_complete(owned.owner.observe_halt())
        row = owned.loop.run_until_complete(owned.owner.observe_state())
        assert row['control_version'] == 1 and row['recovery_state']['halt']
    assert not owned.owner.lost


def test_owner_keepalive_drains_off_loop_and_leaves_physical_connection_exclusive(owned):
    owner = owned.owner
    owner._owner_last_read_at = time.monotonic() - OWNER_SESSION_REFRESH_SECONDS
    entered, release = asyncio.Event(), threading.Event()
    dedicated_reads = []
    loop_thread = threading.get_ident()

    def hold_keepalive(connection, cursor, statement, parameters, context, executemany):
        if connection is owner.connection and 'AS backend_pid' in statement:
            dedicated_reads.append(threading.get_ident())
            assert threading.get_ident() != loop_thread
            owned.loop.call_soon_threadsafe(entered.set)
            assert release.wait(4)

    async def exercise():
        observing = asyncio.create_task(owner.observe_state())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert owner.check_owner()['backend_pid'] == owner.backend_pid
            assert owner._mutate_recovery(lambda state: state.update(test_keepalive=True))
            observing.cancel()
            await asyncio.sleep(0)
            assert not observing.done()
            with pytest.raises(SubmissionBlocked, match='ownership.*read'):
                owner.release()
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await observing

    event.listen(owned.engine, 'before_cursor_execute', hold_keepalive)
    try:
        owned.loop.run_until_complete(exercise())
    finally:
        event.remove(owned.engine, 'before_cursor_execute', hold_keepalive)
    assert len(dedicated_reads) == 1 and not owner.lost
    assert owned.store.read()['recovery_state']['test_keepalive']


def test_owner_read_overlap_does_not_wait_for_an_exhausted_pool(owned):
    owner = owned.owner
    entered, release = asyncio.Event(), threading.Event()
    execute_read = owner._execute_owner_read

    def hold_read(*args):
        owned.loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return execute_read(*args)

    async def exercise():
        pending = asyncio.create_task(owner._read_owner_async(identity_only=True))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            with ExitStack() as stack:
                pool = owned.engine.pool
                for _ in range(pool.size() - pool.checkedout()):
                    stack.enter_context(owned.engine.connect())
                started = time.monotonic()
                with pytest.raises(SubmissionBlocked, match='physical owner read is in progress'):
                    owner.check_owner()
                assert time.monotonic() - started < .5
                assert owner.allow_new_orders and not owner.lost
        finally:
            release.set()
            await pending
        assert owner.check_owner()['backend_pid'] == owner.backend_pid

    with patch.object(owner, '_execute_owner_read', hold_read):
        owned.loop.run_until_complete(exercise())


def test_reconciliation_joins_physical_read_when_the_pool_is_exhausted(owned, monkeypatch):
    owner = owned.owner
    core = reconciliation_core(owned)
    entered, release = asyncio.Event(), threading.Event()
    execute_read = owner._execute_owner_read
    venue = AsyncMock(return_value=[])
    monkeypatch.setattr(owner, '_open_orders', venue)

    def hold_read(*args):
        owned.loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return execute_read(*args)

    async def exercise():
        with patch.object(owner, '_execute_owner_read', hold_read):
            pending = asyncio.create_task(owner._read_owner_async(identity_only=True))
            startup = None
            try:
                await asyncio.wait_for(entered.wait(), 3)
                with ExitStack() as stack:
                    pool = owned.engine.pool
                    for _ in range(pool.size() - pool.checkedout()):
                        stack.enter_context(owned.engine.connect())
                    startup = asyncio.create_task(owner.reconcile(core))
                    await asyncio.sleep(0)
                    if startup.done():
                        await startup  # Surface a failed ownership check from startup.
                    assert not owner.allow_new_orders
                    venue.assert_not_awaited()
            finally:
                release.set()
                await pending
                if startup is not None:
                    await asyncio.gather(startup, return_exceptions=True)
        startup.result()

    owned.loop.run_until_complete(asyncio.wait_for(exercise(), 8))
    assert owner.allow_new_orders and not owner.lost
    assert not owned.store.read()['recovery_state'].get('halt')


def test_observer_prior_halt_finishes_restored_order_reconciliation(owned, monkeypatch):
    from hummingbot.cli.service import ServiceHost
    from hummingbot.client.config.runtime_config import RuntimeSettings

    core = reconciliation_core(owned)
    core._strategy_running, core._is_running = False, True
    order = intent(owned)
    order.current_state = OrderState.OPEN
    with owned.manager.get_new_session() as session, session.begin():
        session.get(Order, order.client_order_id).creation_pending = False
    owned.owner.require_recovery('prior-halt')
    owned.owner.reconciling = True
    release = asyncio.Event()

    async def open_orders(connector):
        await release.wait()
        return [dict(clOrdId=order.client_order_id, ordId='123', instId='BTC-USDT', side='buy')]

    async def cancel_all(timeout):
        order.current_state = OrderState.CANCELED
        return []

    owned.owner._open_orders = AsyncMock(side_effect=open_orders)
    owned.owner._refresh_orders = AsyncMock()
    owned.market.cancel_all = AsyncMock(side_effect=cancel_all)

    async def startup():
        with pytest.raises(SubmissionBlocked, match='prior unresolved'):
            await owned.owner.reconcile(core)
        return False

    async def shutdown(**kwargs):
        await core.after_order_cancellation()
        core.strategy = None
        core.connector_manager.connectors = {}
        core._is_running = False
        return True

    core.shutdown = AsyncMock(side_effect=shutdown)
    host = ServiceHost(RuntimeSettings.from_environment({'DATABASE_URL': 'postgresql://unused/test'}),
                       asyncio.Event(), MagicMock())
    host.owner, host.hb, host.applied_version = owned.owner, SimpleNamespace(trading_core=core), 1
    host.poll_reconciliation = AsyncMock()
    host.poll_funding = host.poll_outflow = MagicMock()
    host.snapshot = lambda: dict(phase=host.phase, running=host.running, engine=dict(
        strategy_running=core._strategy_running, clock_running=core._is_running), reporting={'accounts': []})
    monkeypatch.setattr('hummingbot.core.mm_liquidity.capture_liquidity', lambda value: None)

    async def exercise():
        task = asyncio.create_task(startup())
        host.start_task = task
        try:
            await asyncio.sleep(0)
            await host.observe_once()
            assert not task.done() and host.phase == 'starting'
            assert owned.store.read()['status']['phase'] == 'starting'
            assert order.current_state == OrderState.OPEN and not owned.owner.allow_new_orders
            release.set()
            assert await task is False
            await host.observe_once()
            assert order.current_state == OrderState.CANCELED and not task.cancelled()
            owned.market.cancel_all.assert_awaited_once()
            core.shutdown.assert_awaited_once()
            assert owned.store.read()['status']['phase'] == 'halted'
            assert owned.store.read()['recovery_state']['halt']
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    owned.loop.run_until_complete(exercise())


def test_terminal_checkpoint_drains_many_maker_attempts_with_bounded_parallel_reads(owned):
    core = reconciliation_core(owned)
    core.strategy.executor_orchestrator = object()
    orders = [intent(owned, f"maker-attempt-{i}") for i in range(12)]
    with owned.manager.get_new_session() as session, session.begin():
        for order in orders:
            session.get(Order, order.client_order_id).creation_pending = False
    barrier = asyncio.Event()
    active = peak = 0

    async def status(order):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if active == SHUTDOWN_ORDER_PROOF_CONCURRENCY:
            barrier.set()
        try:
            await barrier.wait()
            return SimpleNamespace(exchange_order_id=order.client_order_id, order=order)
        finally:
            active -= 1

    async def apply(row):
        row.order.current_state = OrderState.CANCELED

    owned.market._request_order_status = AsyncMock(side_effect=status)
    owned.market._all_trade_updates_for_order = AsyncMock(return_value=[])
    owned.market._order_tracker.process_order_update = AsyncMock(side_effect=apply)
    core.cancel_outstanding_orders = AsyncMock(return_value=True)

    async def shutdown(**kwargs):
        proof = await core.before_position_checkpoint({order.client_order_id: ("okx", order) for order in orders})
        assert len(proof) == len(orders)
        await core.after_order_cancellation()
        return True

    core.shutdown = AsyncMock(side_effect=shutdown)
    assert owned.loop.run_until_complete(owned.owner.shutdown_core(core, timeout=1))
    assert peak == SHUTDOWN_ORDER_PROOF_CONCURRENCY and active == 0
    # Both fresh proof stages read every order; never cache terminal evidence.
    assert owned.market._request_order_status.await_count == 24
    assert owned.market._all_trade_updates_for_order.await_count == 24
    state = owned.store.read()["recovery_state"]
    assert not state.get("halt") and not state["runtime_active"]
    assert not state.get("shutdown_incomplete")


def test_terminal_checkpoint_reads_closed_orders_while_cancelling_live_orders(owned):
    core = reconciliation_core(owned)
    core.strategy.executor_orchestrator = object()
    live = intent(owned, 'live-at-shutdown')
    closed = intent(owned, 'closed-at-shutdown')
    closed.update_exchange_order_id('venue-closed')
    closed.current_state = OrderState.CANCELED
    with owned.manager.get_new_session() as session, session.begin():
        for order in (live, closed):
            session.get(Order, order.client_order_id).creation_pending = False
    can_cancel = asyncio.Event()
    reads = []

    async def cancel_orders():
        await can_cancel.wait()
        live.current_state = OrderState.CANCELED

    async def status(order):
        if order is live:
            assert can_cancel.is_set()
        reads.append(order.client_order_id)
        return SimpleNamespace(exchange_order_id=order.client_order_id)

    async def fills(order):
        if order is closed:
            can_cancel.set()
        return []

    owned.market._request_order_status = AsyncMock(side_effect=status)
    owned.market._all_trade_updates_for_order = AsyncMock(side_effect=fills)
    owned.market._order_tracker.process_order_update = AsyncMock()
    core.cancel_outstanding_orders = AsyncMock(side_effect=cancel_orders)

    async def shutdown(**kwargs):
        proof = await core.before_position_checkpoint({order.client_order_id: ('okx', order) for order in (live, closed)})
        assert len(proof) == 2
        assert reads == [closed.client_order_id, live.client_order_id]
        await core.after_order_cancellation()
        assert reads.count(closed.client_order_id) == reads.count(live.client_order_id) == 2
        return True

    core.shutdown = AsyncMock(side_effect=shutdown)
    assert owned.loop.run_until_complete(owned.owner.shutdown_core(core, timeout=1))
    assert not owned.store.read()['recovery_state'].get('halt')


@pytest.mark.parametrize('remote_failure', [False, True])
def test_shutdown_proof_drains_both_connectors_without_head_of_line_wait(owned, remote_failure):
    core = reconciliation_core(owned)
    core.strategy.executor_orchestrator = object()
    orders = [intent(owned, f'mixed-proof-{i}') for i in range(8)]
    perpetual = MagicMock()
    perpetual.in_flight_orders = {order.client_order_id: order for order in orders[4:]}
    for order in orders[4:]:
        owned.market.in_flight_orders.pop(order.client_order_id)
    owned.owner.connectors['okx_perpetual'] = perpetual
    with owned.manager.get_new_session() as session, session.begin():
        for order in orders:
            session.get(Order, order.client_order_id).creation_pending = False
    perpetual_seen = asyncio.Event()
    active = peak = cancelled = 0

    async def status(order, *, market):
        nonlocal active, peak, cancelled
        active += 1
        peak = max(peak, active)
        try:
            if market == 'perpetual':
                perpetual_seen.set()
                if remote_failure:
                    await asyncio.Event().wait()
            if order is orders[0]:
                await perpetual_seen.wait()
                if remote_failure:
                    raise OSError('readback unavailable')
            await asyncio.sleep(0)
            return SimpleNamespace(exchange_order_id=order.client_order_id, order=order)
        except asyncio.CancelledError:
            cancelled += 1
            raise
        finally:
            active -= 1

    async def apply(update):
        update.order.current_state = OrderState.CANCELED

    for connector, name in [(owned.market, 'spot'), (perpetual, 'perpetual')]:
        async def read(order, market=name):
            return await status(order, market=market)
        connector._request_order_status = AsyncMock(side_effect=read)
        connector._all_trade_updates_for_order = AsyncMock(return_value=[])
        connector._order_tracker.process_order_update = AsyncMock(side_effect=apply)
    core.cancel_outstanding_orders = AsyncMock(return_value=True)

    async def shutdown(**kwargs):
        try:
            await core.before_position_checkpoint({order.client_order_id: (
                'okx' if i < 4 else 'okx_perpetual', order) for i, order in enumerate(orders)})
            await core.after_order_cancellation()
            return True
        except OSError:
            return False

    core.shutdown = AsyncMock(side_effect=shutdown)
    result = owned.loop.run_until_complete(owned.owner.shutdown_core(core, timeout=1))
    assert result is (not remote_failure)
    assert perpetual_seen.is_set() and peak <= SHUTDOWN_ORDER_PROOF_CONCURRENCY and active == 0
    if remote_failure:
        assert cancelled and owned.store.read()['recovery_state']['halt']
    else:
        assert not owned.store.read()['recovery_state'].get('halt')
        # Before and after checkpoint both obtain a fresh status/fill proof for
        # every order, including already terminal orders; no proof is cached.
        for connector in [owned.market, perpetual]:
            assert connector._request_order_status.await_count == 8
            assert connector._all_trade_updates_for_order.await_count == 8


def test_incomplete_shutdown_preserves_owner_and_durable_halt(owned, caplog, monkeypatch):
    core = reconciliation_core(owned)
    budget = 8.0
    clock = owned.loop.time
    queued_time = 0.0
    monkeypatch.setattr(owned.loop, 'time', lambda: clock() + queued_time)

    async def stuck_shutdown(**kwargs):
        nonlocal queued_time
        # Advance the deadline after PostgreSQL has committed the shutdown fence.
        queued_time += budget
        await asyncio.Event().wait()

    core.shutdown = AsyncMock(side_effect=stuck_shutdown)
    assert not owned.loop.run_until_complete(owned.owner.shutdown_core(core, timeout=budget))
    core.shutdown.assert_awaited_once()
    recovery = owned.store.read()["recovery_state"]
    assert recovery["halt"] and recovery["shutdown_incomplete"] and recovery["runtime_active"]
    successor = BotOwnership(owned.engine, "hummingbot")
    assert not successor.try_acquire()

    assert any(getattr(record, 'event', None) == 'runtime_shutdown_timeout'
               and record.tracked_order_count == 0 and record.timeout_seconds == budget
               for record in caplog.records)
    from hummingbot.logger.service_logging import ServiceFormatter
    record = next(record for record in caplog.records if getattr(record, 'event', None) == 'runtime_shutdown_timeout')
    payload = json.loads(ServiceFormatter('json', {}).format(record))
    assert payload['severity'] == 'ERROR' and payload['reason_code'] == 'runtime_shutdown_timeout'
    assert f'timeout_s={budget:.3f} tracked_orders=0' in payload['message']


@pytest.mark.parametrize('waiting_stage,timeout', [
    ('cancel', .1), ('proof_before', .1), ('proof_after', .1), ('proof_before', 8.0),
])
def test_shutdown_deadline_identifies_waiting_stage_and_preserves_fence(owned, caplog, waiting_stage, timeout):
    from hummingbot.core.engine_diagnostics import EngineDiagnostics, trace_runtime

    core = reconciliation_core(owned)
    core.strategy.executor_orchestrator = object()
    orders = [intent(owned, f'shutdown-proof-{i}') for i in range(8)]
    with owned.manager.get_new_session() as session, session.begin():
        for order in orders:
            session.get(Order, order.client_order_id).creation_pending = False
    calls = 0

    async def refresh(connector, tracked, **kwargs):
        nonlocal calls
        calls += 1
        if waiting_stage == ('proof_before' if calls == 1 else 'proof_after'):
            await asyncio.Event().wait()
        for order in tracked:
            order.current_state = OrderState.CANCELED

    @trace_runtime('shutdown.cancel')
    async def cancel():
        if waiting_stage == 'cancel':
            await asyncio.Event().wait()
        return True

    async def shutdown(**kwargs):
        await core.before_position_checkpoint({order.client_order_id: ('okx', order) for order in orders})
        await core.after_order_cancellation()
        return True

    owned.owner._refresh_orders = AsyncMock(side_effect=refresh)
    core.cancel_outstanding_orders = cancel
    core.shutdown = AsyncMock(side_effect=shutdown)
    tracer = EngineDiagnostics(emit=lambda _: None)
    owned.loop.run_until_complete(tracer.start())
    try:
        assert not owned.loop.run_until_complete(owned.owner.shutdown_core(core, timeout=timeout))
        record = next(row for row in caplog.records if getattr(row, 'event', None) == 'runtime_shutdown_timeout')
        assert {'shutdown.total', 'shutdown.' + waiting_stage} <= {row['operation'] for row in record.shutdown_stages}
        assert all(row['elapsed_ms'] >= 0 for row in record.shutdown_stages)
        assert record.timeout_seconds == timeout and record.tracked_order_count == 8
        recovery = owned.store.read()['recovery_state']
        assert recovery['halt'] and recovery['shutdown_incomplete'] and recovery['runtime_active']
        assert not owned.owner.allow_new_orders
        assert not BotOwnership(owned.engine, 'hummingbot').try_acquire()
    finally:
        owned.loop.run_until_complete(tracer.close())


@pytest.mark.parametrize("transport_attempted", [False, True])
@pytest.mark.parametrize("terminal_state", [OrderState.FAILED, OrderState.CANCELED])
@pytest.mark.parametrize("replace_order", [False, True])
def test_shutdown_skips_only_proven_unsent_failed_creates(owned, transport_attempted, terminal_state, replace_order):
    core = reconciliation_core(owned)
    order = intent(owned)
    order.current_state = OrderState.FAILED
    if transport_attempted:
        owned.owner.sent_intents.add(order.client_order_id)
        # Model a failed response with uncertain exchange execution. A final
        # read remains mandatory even if the connector marks the order failed.
        owned.owner.order_failed(owned.market, order)
    else:
        owned.owner.order_failed(owned.market, order)
    # A cancel-not-found acknowledgement can follow the send-gate rejection.
    if replace_order:
        # A resident executor may still retain the original rejected object.
        core.retained_executor_orders = [order]
        # Same client ID is not proof that this different object was rejected
        # before transport by this process's create coroutine.
        order = InFlightOrder.from_json(order.to_json())
        owned.market.in_flight_orders[order.client_order_id] = order
    order.current_state = terminal_state
    owned.owner._refresh_orders = AsyncMock()

    async def shutdown(**kwargs):
        # Shutdown captured the objects before the tracker releases them.
        owned.market.in_flight_orders.clear()
        await core.after_order_cancellation()
        return True
    core.shutdown = AsyncMock(side_effect=shutdown)
    owned.loop.run_until_complete(owned.owner.shutdown_core(core, timeout=1))
    assert owned.owner._refresh_orders.await_count == int(transport_attempted or replace_order)


@pytest.mark.parametrize("proof", ["unsent", "sent", "exchange_id", "different_object", "not_terminal", "no_proof", "read_failure"])
def test_shutdown_rechecks_local_rejection_after_terminal_request_has_started(owned, proof, monkeypatch):
    from hummingbot.connector.okx_order_status import OKXOrderNotFoundError

    core = reconciliation_core(owned)
    order = intent(owned)
    retained = []
    tracker = SimpleNamespace(process_trade_update=MagicMock(), process_order_update=AsyncMock())
    owned.market._order_tracker = tracker
    owned.market._all_trade_updates_for_order = AsyncMock(return_value=[])
    clock = owned.loop.time
    read_delay = 0.0
    monkeypatch.setattr(owned.loop, 'time', lambda: clock() + read_delay)

    async def status(requested):
        nonlocal read_delay
        if proof == 'read_failure':
            # Deliver the read error after one second, inside the runtime's shutdown budget.
            read_delay = 1.25
        # The reader selected a pending create, then yielded to its create
        # coroutine. The final send gate rejected it while the GET was in flight.
        await asyncio.sleep(0)
        if proof == "sent":
            owned.owner.sent_intents.add(order.client_order_id)
        if proof == "exchange_id":
            order.update_exchange_order_id("remote-1")
        owned.owner.order_failed(owned.market, order)
        order.current_state = OrderState.FAILED
        if proof == "different_object":
            retained.append(InFlightOrder.from_json(order.to_json()))
            owned.owner.unsent_rejections[order.client_order_id] = retained[-1]
        if proof == "not_terminal":
            order.current_state = OrderState.PENDING_CREATE
        if proof == "no_proof":
            owned.owner.unsent_rejections.pop(order.client_order_id)
        if proof == "read_failure":
            raise OSError("status read failed")
        raise OKXOrderNotFoundError("OKX order does not exist (51603).")

    owned.market._request_order_status = AsyncMock(side_effect=status)

    async def shutdown(**kwargs):
        await core.after_order_cancellation()
        return True

    core.shutdown = AsyncMock(side_effect=shutdown)
    if proof == "unsent":
        assert owned.loop.run_until_complete(owned.owner.shutdown_core(core))
        recovery = owned.store.read()["recovery_state"]
        assert not recovery.get("halt") and not recovery["runtime_active"]
    else:
        expected = OSError if proof == "read_failure" else OKXOrderNotFoundError
        message = "status read failed" if proof == "read_failure" else "51603"
        with pytest.raises(expected, match=message):
            owned.loop.run_until_complete(owned.owner.shutdown_core(core))
        recovery = owned.store.read()["recovery_state"]
        assert recovery["halt"] and recovery["shutdown_incomplete"] and recovery["runtime_active"]
        assert not owned.owner.allow_new_orders
    owned.market._request_order_status.assert_awaited_once_with(order)
    owned.market._all_trade_updates_for_order.assert_not_awaited()
    tracker.process_order_update.assert_not_awaited()


def test_shutdown_keeps_unsent_terminal_proof_when_a_local_cancel_ack_is_queued(owned):
    from hummingbot.connector.client_order_tracker import ClientOrderTracker
    from hummingbot.connector.okx_order_status import OKXOrderNotFoundError
    from hummingbot.core.data_type.in_flight_order import OrderUpdate

    core = reconciliation_core(owned)
    order = intent(owned)
    tracker = ClientOrderTracker(owned.market)
    tracker.start_tracking_order(order)
    owned.market._order_tracker = tracker
    owned.owner.order_failed(owned.market, order)
    owned.loop.run_until_complete(asyncio.gather(
        tracker.process_order_update(OrderUpdate(trading_pair=order.trading_pair, update_timestamp=1700000001,
                                                 new_state=OrderState.FAILED, client_order_id=order.client_order_id)),
        tracker.process_order_update(OrderUpdate(trading_pair=order.trading_pair, update_timestamp=1700000002,
                                                 new_state=OrderState.PENDING_CANCEL, client_order_id=order.client_order_id))))
    owned.market._request_order_status = AsyncMock(side_effect=OKXOrderNotFoundError('51603'))

    async def shutdown(**kwargs):
        await core.after_order_cancellation()
        return True

    core.shutdown = AsyncMock(side_effect=shutdown)
    assert owned.loop.run_until_complete(owned.owner.shutdown_core(core, timeout=1))
    assert order.current_state == OrderState.FAILED
    owned.market._request_order_status.assert_not_awaited()
    recovery = owned.store.read()['recovery_state']
    assert not recovery.get('halt') and not recovery['runtime_active']


@pytest.mark.parametrize('proof', ['unsent', 'sent', 'different_object', 'deadline'])
def test_shutdown_51603_can_wait_for_exact_local_create_to_finish(owned, proof):
    from hummingbot.connector.okx_order_status import OKXOrderNotFoundError
    from hummingbot.core.order_submission_guard import resolve_order_failure

    core = reconciliation_core(owned)
    order = InFlightOrder('queued-create', 'BTC-USDT', OrderType.LIMIT, TradeType.BUY,
                          Decimal('.1'), 1700000000, Decimal('100'))
    owned.market.in_flight_orders[order.client_order_id] = order
    read_returned, finish_create = owned.loop.create_future(), asyncio.Event()
    tracked_order = InFlightOrder.from_json(order.to_json()) if proof == 'different_object' else order
    owned.market._all_trade_updates_for_order = AsyncMock(return_value=[])

    async def create():
        with pytest.raises(SubmissionBlocked):
            await owned.owner.admit_order(owned.market, order)
        await finish_create.wait()
        assert not await resolve_order_failure(owned.market, order)
        order.current_state = OrderState.FAILED

    async def request_status(requested):
        assert requested is tracked_order and not order.is_done
        read_returned.set_result(None)
        if proof == 'sent':
            owned.owner.sent_intents.add(order.client_order_id)
        raise OKXOrderNotFoundError('51603')

    owned.market._request_order_status = AsyncMock(side_effect=request_status)

    async def shutdown(**kwargs):
        await core.after_order_cancellation()
        return True

    core.shutdown = AsyncMock(side_effect=shutdown)

    async def exercise():
        # The exact native create enters admission but its final local rejection
        # is delayed until after the venue's first not-found has returned.
        async with owned.owner.submission_admission:
            creating = asyncio.create_task(create())
            await asyncio.sleep(0)
            owned.market.in_flight_orders[order.client_order_id] = tracked_order
            # Use shutdown's own bounded deadline. A separate one-second
            # timer includes the initial PostgreSQL checkpoint and can hide
            # both a slow checkpoint and an early shutdown failure.
            stopping = asyncio.create_task(owned.owner.shutdown_core(core))
            try:
                if proof == 'unsent':
                    await asyncio.wait({read_returned, stopping}, return_when=asyncio.FIRST_COMPLETED)
                    assert not stopping.done()
                    finish_create.set()
                elif proof == 'deadline':
                    assert not await stopping
                else:
                    with pytest.raises(OKXOrderNotFoundError):
                        await stopping
                assert read_returned.done()
                assert not creating.done()
            finally:
                if not stopping.done() and proof != 'unsent':
                    stopping.cancel()
                if proof != 'unsent':
                    creating.cancel()
                    await asyncio.gather(creating, return_exceptions=True)
        if proof == 'unsent':
            assert await stopping
            await creating

    owned.loop.run_until_complete(exercise())
    recovery = owned.store.read()['recovery_state']
    assert bool(recovery.get('shutdown_incomplete')) is (proof != 'unsent')
    assert bool(recovery.get('halt')) is (proof != 'unsent')
    owned.market._request_order_status.assert_awaited_once_with(tracked_order)
    owned.market._all_trade_updates_for_order.assert_not_awaited()


def test_fill_during_v2_shutdown_requires_position_reconciliation(owned):
    core = reconciliation_core(owned)
    core.strategy.executor_orchestrator = object()
    order = intent(owned)
    order.current_state = OrderState.OPEN

    async def refresh(connector, orders, **kwargs):
        order.executed_amount_base = Decimal("0.1")
        order.current_state = OrderState.FILLED

    owned.owner._refresh_orders = AsyncMock(side_effect=refresh)

    async def shutdown(**kwargs):
        try:
            await core.after_order_cancellation()
        except SubmissionBlocked:
            return False
        return True

    core.shutdown = AsyncMock(side_effect=shutdown)
    assert not owned.loop.run_until_complete(owned.owner.shutdown_core(core, timeout=1))
    recovery = owned.store.read()["recovery_state"]
    assert recovery["halt"] and recovery["runtime_active"] and recovery["shutdown_incomplete"]
    assert "fill arrived" in recovery["reason"]
    successor = BotOwnership(owned.engine, "hummingbot")
    assert not successor.try_acquire()


def test_fill_during_shutdown_leaves_retryable_halt_under_row_contention(owned):
    core = reconciliation_core(owned)
    core.strategy.executor_orchestrator = object()
    owner = owned.owner
    order = intent(owned)
    order.current_state = OrderState.OPEN

    async def refresh(connector, orders, **kwargs):
        order.executed_amount_base = Decimal('.1')
        order.current_state = OrderState.FILLED

    async def shutdown(**kwargs):
        with owned.engine.begin() as blocker:
            blocker.execute(text('SELECT bot_id FROM bot_state FOR UPDATE'))
            with pytest.raises(SubmissionBlocked, match='Position checkpoint changed'):
                await core.after_order_cancellation()
            assert owner.has_pending_halt and not owner.lost and not owner.allow_new_orders
        await owner.flush_pending_halt()
        return False

    core.shutdown = AsyncMock(side_effect=shutdown)
    owner._refresh_orders = AsyncMock(side_effect=refresh)
    assert not owned.loop.run_until_complete(owner.shutdown_core(core))
    recovery = owned.store.read()['recovery_state']
    assert recovery['halt'] and recovery['shutdown_incomplete'] and 'fill arrived' in recovery['reason']
    assert not owner.has_pending_halt and not owner.lost


@pytest.mark.parametrize("race", ["covered", "uncovered", "after_checkpoint"])
def test_terminal_checkpoint_only_accepts_fills_covered_by_the_new_snapshot(owned, race):
    core = reconciliation_core(owned)
    core.strategy.executor_orchestrator = object()
    order = intent(owned)
    order.current_state = OrderState.OPEN
    with owned.manager.get_new_session() as session, session.begin():
        session.get(Order, order.client_order_id).creation_pending = False
    core.cancel_outstanding_orders = AsyncMock(return_value=True)

    async def refresh(connector, orders, **kwargs):
        order.executed_amount_base = Decimal("0.1")
        order.current_state = OrderState.CANCELED
        if race == "after_checkpoint" and owned.owner._refresh_orders.await_count > 1:
            order.executed_amount_base += Decimal("0.001")

    owned.owner._refresh_orders = AsyncMock(side_effect=refresh)

    async def shutdown(**kwargs):
        try:
            proof = await core.before_position_checkpoint(
                {order.client_order_id: ("okx", order)} if race != "uncovered" else {})
            assert proof[order.client_order_id]["executed_amount_base"] == "0.1"
            await core.after_order_cancellation()
        except SubmissionBlocked:
            return False
        return True

    core.shutdown = AsyncMock(side_effect=shutdown)
    assert owned.loop.run_until_complete(owned.owner.shutdown_core(core, timeout=1)) is (race == "covered")
    recovery = owned.store.read()["recovery_state"]
    assert bool(recovery.get("halt")) is (race != "covered")
    assert bool(recovery.get("shutdown_incomplete")) is (race != "covered")
    assert not owned.owner.allow_new_orders


@pytest.mark.parametrize("pruned", [False, True, "expired"], ids=["active", "pruned", "expired"])
@pytest.mark.parametrize("initial", ["0", "0.011"])
def test_late_cancel_fill_round_trips_through_real_position_checkpoint(owned, monkeypatch, initial, pruned):
    from hummingbot.connector.client_order_tracker import ClientOrderTracker
    from hummingbot.core.data_type.in_flight_order import OrderUpdate, TradeUpdate
    from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount
    from hummingbot.core.rate_oracle.rate_oracle import RateOracle
    from hummingbot.model.trade_fill import TradeFill
    from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator
    from hummingbot.strategy_v2.executors.position_executor.data_types import (
        PositionExecutorConfig,
        TripleBarrierConfig,
    )
    from hummingbot.strategy_v2.executors.position_executor.position_executor import PositionExecutor
    from hummingbot.strategy_v2.models.base import RunnableStatus
    from hummingbot.strategy_v2.models.executors import TrackedOrder

    monkeypatch.setattr(RateOracle, "get_instance", lambda: SimpleNamespace(
        get_pair_rate=lambda pair: Decimal("0.01") if pair == "USDT-BTC" else Decimal("100")))
    core = reconciliation_core(owned)
    order = intent(owned)
    order.current_state = OrderState.OPEN
    with owned.manager.get_new_session() as session, session.begin():
        session.get(Order, order.client_order_id).creation_pending = False
    owned.market.quantize_order_amount.side_effect = lambda trading_pair, amount, **kwargs: amount
    owned.market.quantize_order_price.side_effect = lambda trading_pair, price, **kwargs: price
    strategy = MagicMock()
    strategy.connectors = {"okx": owned.market}
    strategy.controllers = {"maker": MagicMock()}
    strategy.markets = {"okx": {"BTC-USDT"}}
    strategy.config = SimpleNamespace(mm_drawdown_scope=None)
    strategy.current_timestamp = 1700000000
    strategy.market_data_provider.get_price_by_type.return_value = Decimal("100")
    strategy.get_price.return_value = Decimal("100")
    config = PositionExecutorConfig(timestamp=1, controller_id="maker", connector_name="okx",
                                    trading_pair="BTC-USDT", side=TradeType.BUY, entry_price=Decimal("100"),
                                    amount=Decimal("0.1"), use_configured_entry_price=True,
                                    triple_barrier_config=TripleBarrierConfig(open_order_type=OrderType.LIMIT_MAKER))
    executor = PositionExecutor(strategy, config)
    executor._open_order = TrackedOrder(order_id=order.client_order_id)
    executor._open_order.order = order
    executor._status = RunnableStatus.RUNNING
    orchestrator = ExecutorOrchestrator(strategy)
    orchestrator.active_executors = {"maker": [executor]}
    orchestrator.positions_held = {"maker": []}
    core.strategy.executor_orchestrator = orchestrator

    def trade(identity, amount):
        return TradeUpdate(
            trade_id=identity, client_order_id=order.client_order_id, exchange_order_id="1",
            trading_pair="BTC-USDT", fill_timestamp=1700000001, fill_price=Decimal("100"),
            fill_base_amount=Decimal(amount), fill_quote_amount=Decimal(amount) * 100,
            fee=AddedToCostTradeFee(flat_fees=[TokenAmount("USDT", Decimal("0.000001"))]))

    if Decimal(initial):
        order.update_with_trade_update(trade("first", initial))
    if pruned:
        # The executor still owns the reference when the connector has already
        # retired it from active orders during controller cleanup.
        owned.market.in_flight_orders.pop(order.client_order_id)

    async def refresh(connector, orders, **kwargs):
        assert executor.terminated.is_set()
        order.update_with_trade_update(trade("late", "0.001"))
        order.current_state = OrderState.CANCELED

    core.cancel_outstanding_orders = AsyncMock(return_value=True)
    if pruned == "expired":
        # No connector reference survives; only the executor carries the object.
        owned.market._order_tracker = ClientOrderTracker(owned.market)
        order.update_exchange_order_id("1")
        order.current_state = OrderState.CANCELED
        owned.market._request_order_status = AsyncMock(return_value=OrderUpdate(
            "BTC-USDT", 1700000001, OrderState.CANCELED, client_order_id=order.client_order_id,
            exchange_order_id="1"))
        owned.market._all_trade_updates_for_order = AsyncMock(return_value=[trade("late", "0.001")])
    else:
        owned.owner._refresh_orders = AsyncMock(side_effect=refresh)

    async def shutdown(**kwargs):
        await orchestrator.stop(keep_position=True, before_position_checkpoint=core.before_position_checkpoint)
        await core.after_order_cancellation()
        return True

    core.shutdown = AsyncMock(side_effect=shutdown)
    # Exercise both terminal reads and the real checkpoint under the runtime
    # budget. The shutdown deadline tests separately cover a stalled proof.
    assert owned.loop.run_until_complete(owned.owner.shutdown_core(core))
    saved = owned.recorder.get_positions_by_controller("maker")
    assert len(saved) == 1
    assert saved[0].amount == Decimal(initial) + Decimal("0.001")
    assert saved[0].cum_fees_quote == Decimal("0.000001") * (2 if Decimal(initial) else 1)
    if pruned == "expired":
        # Both reads return the same late trade. Only one receipt may survive.
        assert owned.market._all_trade_updates_for_order.await_count == 2
        with owned.manager.get_new_session() as session:
            assert session.query(TradeFill).count() == 1
    restored = ExecutorOrchestrator(strategy)
    assert restored.positions_held["maker"][0].net_amount_base == saved[0].amount
    assert restored.positions_held["maker"][0].cum_fees_quote == saved[0].cum_fees_quote
    recovery = owned.store.read()["recovery_state"]
    assert not recovery.get("halt") and not recovery.get("shutdown_incomplete")


def test_release_refuses_live_transport_task(owned):
    async def scenario():
        task = asyncio.create_task(asyncio.Event().wait())
        owned.owner.transport_tasks[task] = 1
        try:
            with pytest.raises(SubmissionBlocked, match="tasks"):
                owned.owner.release()
            assert owned.owner.connection is not None
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            owned.owner.transport_tasks.pop(task)
    owned.loop.run_until_complete(scenario())


def test_account_setup_can_run_before_strategy_gate_opens(owned):
    owned.owner.allow_new_orders = False
    owned.owner.reconciling = True
    rest, transport = assistant()
    owned.loop.run_until_complete(send(rest, sorted(ACCOUNT_PATHS)[0]))
    assert transport.call.await_count == 1
    assert not owned.owner.allow_new_orders


def test_shutdown_does_not_clear_runtime_marker_on_cancel_ack_without_terminal_status(owned):
    core = reconciliation_core(owned)
    order = intent(owned)
    order.current_state = OrderState.OPEN
    with owned.manager.get_new_session() as session, session.begin():
        session.get(Order, order.client_order_id).creation_pending = False
    owned.owner._refresh_orders = AsyncMock()

    async def shutdown(**kwargs):
        await core.after_order_cancellation()
        return True

    core.shutdown = AsyncMock(side_effect=shutdown)
    # Leave time for PostgreSQL to persist the initial fence before testing the terminal proof deadline.
    assert not owned.loop.run_until_complete(owned.owner.shutdown_core(core, timeout=1))
    owned.owner._refresh_orders.assert_awaited()
    recovery = owned.store.read()["recovery_state"]
    assert recovery["runtime_active"] and recovery["halt"]


def expired_order_assistant():
    rest, transport = assistant()
    transport.call.return_value.json.return_value = {'code': '1', 'data': [dict(clOrdId='order-1', ordId='', sCode='50036')]}
    return rest


@pytest.mark.parametrize('expiry_proved', [False, True])
def test_correlated_expired_submission_requires_a_matching_durable_receipt(owned, expiry_proved):
    from hummingbot.connector.okx_order_status import OKXExpiredOrderRejection

    order = intent(owned)
    rest = expired_order_assistant() if expiry_proved else assistant()[0]
    owned.loop.run_until_complete(send(rest))
    owned.owner.order_failed(owned.market, order, OKXExpiredOrderRejection('order-1'))
    with owned.manager.get_new_session() as session:
        assert session.get(Order, 'order-1').creation_pending is not expiry_proved
        assert ('order-1' in session.query(MarketState).one().saved_state) is not expiry_proved
    assert bool(owned.owner.store.read()['recovery_state'].get('halt')) is not expiry_proved
    if expiry_proved:
        owned.owner._check_intents(owned.recorder, pending=owned.owner.check_owner(include_pending=True)['pending_intents'])


def test_exchange_rejection_cannot_release_an_order_with_local_quote_execution(owned):
    from hummingbot.connector.okx_order_status import OKXExpiredOrderRejection

    order = intent(owned)
    owned.loop.run_until_complete(send(expired_order_assistant()))
    order.executed_amount_quote = Decimal('1')
    unresolved = owned.loop.run_until_complete(owned.owner.resolve_order_failure(
        owned.market, order, OKXExpiredOrderRejection(order.client_order_id)))
    assert unresolved
    assert order.client_order_id not in owned.owner.exchange_rejections
    with owned.manager.get_new_session() as db:
        assert db.get(Order, order.client_order_id).creation_pending


def test_mismatched_expired_response_remains_unresolved_and_halted(owned):
    from hummingbot.connector.okx_order_status import OKXExpiredOrderRejection

    order = intent(owned)
    rest, _ = assistant()
    owned.loop.run_until_complete(send(rest))
    owned.owner.order_failed(owned.market, order, OKXExpiredOrderRejection('other'))
    with owned.manager.get_new_session() as session:
        assert session.get(Order, 'order-1').creation_pending
    assert owned.owner.store.read()['recovery_state']['halt']


@pytest.mark.parametrize('replace_order', [False, True])
def test_shutdown_skips_only_exact_object_with_durable_exchange_expiry_proof(owned, replace_order):
    from hummingbot.connector.okx_order_status import OKXExpiredOrderRejection

    core = reconciliation_core(owned)
    order = intent(owned)
    rest = expired_order_assistant()
    owned.loop.run_until_complete(send(rest))
    owned.owner.order_failed(owned.market, order, OKXExpiredOrderRejection('order-1'))
    order.current_state = OrderState.FAILED
    if replace_order:
        core.retained_executor_orders = [order]
        order = InFlightOrder.from_json(order.to_json())
        owned.market.in_flight_orders[order.client_order_id] = order
    owned.owner._refresh_orders = AsyncMock()

    async def shutdown(**kwargs):
        owned.market.in_flight_orders.clear()
        await core.after_order_cancellation()
        return True

    core.shutdown = AsyncMock(side_effect=shutdown)
    assert owned.loop.run_until_complete(owned.owner.shutdown_core(core))
    if replace_order:
        owned.owner._refresh_orders.assert_awaited_once()
        connector, orders = owned.owner._refresh_orders.await_args.args
        assert connector is owned.market and len(orders) == 1 and orders[0] is order
    else:
        owned.owner._refresh_orders.assert_not_awaited()


def test_expired_rejection_with_failed_durable_write_stays_unresolved(owned):
    from hummingbot.connector.okx_order_status import OKXExpiredOrderRejection
    from hummingbot.core.order_submission_guard import resolve_order_failure

    order = intent(owned)
    rest = expired_order_assistant()
    owned.loop.run_until_complete(send(rest))
    with patch.object(owned.recorder, 'reject_exchange_order', AsyncMock(side_effect=RuntimeError('db unavailable'))):
        assert owned.loop.run_until_complete(resolve_order_failure(owned.market, order, OKXExpiredOrderRejection('order-1')))
    with owned.manager.get_new_session() as session:
        assert session.get(Order, 'order-1').creation_pending
    assert 'order-1' in owned.owner.sent_intents
    assert owned.owner.store.read()['recovery_state']['halt']


@pytest.mark.parametrize('risk_stop_before_cleanup', [False, True])
def test_retried_shutdown_preserves_stop_latch_from_before_cleanup(owned, risk_stop_before_cleanup):
    core = reconciliation_core(owned)
    core.strategy._is_stop_triggered = risk_stop_before_cleanup

    async def incomplete(**kwargs):
        if not hasattr(core.strategy, '_stop_triggered_before_cleanup'):
            core.strategy._stop_triggered_before_cleanup = core.strategy._is_stop_triggered
        core.strategy._is_stop_triggered = True
        return False

    core.shutdown = AsyncMock(side_effect=incomplete)
    assert not owned.loop.run_until_complete(owned.owner.shutdown_core(core, timeout=1))
    assert not owned.loop.run_until_complete(owned.owner.shutdown_core(core, timeout=1))
    state = owned.store.read()['recovery_state']
    assert state['halt'] and state['shutdown_incomplete']
    assert state['strategy_checkpoints']['test.yml']['_is_stop_triggered'] is risk_stop_before_cleanup
