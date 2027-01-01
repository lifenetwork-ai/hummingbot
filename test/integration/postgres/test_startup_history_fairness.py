"""Managed startup streams real PostgreSQL history on a worker-owned session."""
import asyncio
import os
import threading
import time
from contextlib import closing
from test.integration.postgres.test_admin_load_plans import nodes
from test.integration.postgres.test_ownership import owned as _owned
from test.integration.postgres.test_performance import report, seed_executors
from test.integration.postgres.test_recorder import recording as _recording
from types import SimpleNamespace

import pytest
from psycopg2.extensions import cursor
from sqlalchemy import event, text

from hummingbot.model.db_migration.postgres.io_deadline import bootstrap_io_budget
from hummingbot.model.executors import Executors
from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator
from scripts.v2_with_controllers import V2WithControllers

recording = _recording
owned = _owned


@pytest.mark.parametrize('cancel', [False, True])
@pytest.mark.parametrize('runtime', ['recording', 'owned'])
def test_history_worker_closes_stream_and_preserves_native_totals(request, pg_engine, cancel, runtime):
    context = request.getfixturevalue(runtime)
    recorder = context[0] if runtime == 'recording' else context.recorder
    checkedout = pg_engine.pool.checkedout()
    physical = None if runtime == 'recording' else context.owner.connection
    if physical is not None:
        context.owner.check_owner()
    seed_executors(pg_engine)
    with pg_engine.begin() as connection:
        connection.execute(text("UPDATE executors SET controller_id = 'selected-' || (timestamp::int % 2) WHERE timestamp <= 2000"))
    config = SimpleNamespace(mm_drawdown_scope={'selected-0': object(), 'selected-1': object()})
    reference = ExecutorOrchestrator(SimpleNamespace(config=config, controllers={}, markets={}))
    entered, release = threading.Event(), threading.Event()
    history_threads, completed_waits, constructed = [], [], []
    main = threading.get_ident()

    def fetching(connection, cursor, statement, *args):
        if 'FROM executors' in statement:
            assert 'executors.config' not in statement and 'executors.custom_info' not in statement
            history_threads.append(threading.get_ident())
            entered.set()
            completed_waits.append(release.wait(1))

    class Strategy:
        def __init__(self, connectors, config, *, startup_performance):
            constructed.append(threading.get_ident())
            self.config, self.controllers, self.markets = config, {}, {}
            self.executor_orchestrator = ExecutorOrchestrator(self, startup_performance=startup_performance)

    async def run():
        task = asyncio.create_task(V2WithControllers.create_with_async_history.__func__(Strategy, {}, config))
        try:
            async with asyncio.timeout(2):
                while not entered.is_set():
                    await asyncio.sleep(.001)
            if cancel:
                task.cancel()
                await asyncio.sleep(.01)
                task.cancel()
                await asyncio.sleep(.01)
                assert not task.done() and pg_engine.pool.checkedout() == checkedout + 1
            release.set()
            if cancel:
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                result = await task
                assert result.executor_orchestrator.cached_performance == reference.cached_performance
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

    event.listen(pg_engine, 'after_cursor_execute', fetching)
    try:
        asyncio.run(run())
    finally:
        event.remove(pg_engine, 'after_cursor_execute', fetching)
    assert completed_waits == [True]
    assert len(history_threads) == 1 and history_threads[0] != main
    assert constructed == ([] if cancel else [main])
    assert pg_engine.pool.checkedout() == checkedout
    assert recorder.sql_manager.persistence_healthy
    if physical is not None:
        assert context.owner.connection is physical
        context.owner.check_owner()


def test_managed_startup_counts_inactive_history_without_streaming_each_row(recording, pg_engine, monkeypatch):
    recorder = recording[0]
    benchmark = os.getenv('HBOT_PERFORMANCE_REPORT')
    row_count = 220000 if benchmark else 12000
    with pg_engine.begin() as connection, bootstrap_io_budget(connection, time.monotonic() + 30):
        connection.exec_driver_sql("SET LOCAL statement_timeout='30s'")
        connection.execute(text("""
            INSERT INTO executors (
                id, timestamp, type, close_type, status, config, net_pnl_pct, net_pnl_quote,
                cum_fees_quote, filled_amount_quote, is_active, is_trading, custom_info, controller_id
            )
            SELECT 'history-' || n, n, 'order_executor',
                   CASE n % 20 WHEN 1 THEN 3 WHEN 2 THEN 10 WHEN 3 THEN NULL ELSE 5 END,
                   3, '{}', 0, CASE n % 20
                       WHEN 1 THEN CASE (n / 60) % 4 WHEN 0 THEN 1e27 WHEN 1 THEN 0.0001
                           WHEN 2 THEN -1e27 ELSE -0.123 END
                       WHEN 2 THEN -0.3 ELSE 0 END,
                   0, CASE n % 20 WHEN 1 THEN 15.1 WHEN 2 THEN 9.4 ELSE 0 END,
                   false, false, '{}', 'life-' || (n % 3)
            FROM generate_series(1, :rows) AS n
        """), {'rows': row_count})
    controller_ids = ['life-0', 'life-2']
    config = SimpleNamespace(mm_drawdown_scope=dict.fromkeys(controller_ids))
    raw_reader = recorder.iter_executor_performance
    rows_seen = []

    def counted(*args, **kwargs):
        with closing(raw_reader(*args, **kwargs)) as rows:
            for row in rows:
                rows_seen.append(1)
                yield row

    monkeypatch.setattr(recorder, 'iter_executor_performance', counted)

    def build(connectors, config, *, startup_performance):
        return startup_performance

    statements = []

    def capture(connection, cursor, statement, parameters, *args):
        if 'FROM executors' in statement:
            statements.append((statement, parameters))

    measured, baseline = {}, None
    for label, read in [
        ('uncompressed', lambda: ExecutorOrchestrator.read_startup_performance(recorder, controller_ids)),
        ('compact', lambda: ExecutorOrchestrator.read_startup_performance(recorder, controller_ids, compact=True)),
        ('managed', lambda: asyncio.run(V2WithControllers.create_with_async_history.__func__(build, {}, config))),
    ]:
        elapsed = []
        for iteration in range(3 if benchmark else 1):
            rows_seen.clear()
            statements.clear()
            start = time.perf_counter()
            event.listen(pg_engine, 'after_cursor_execute', capture)
            try:
                result = read()
            finally:
                event.remove(pg_engine, 'after_cursor_execute', capture)
            elapsed.append((time.perf_counter() - start) * 1000)
            if label == 'managed' and iteration:
                assert not statements
                assert result == baseline
            else:
                assert len(statements) == 1
                if label == 'managed':
                    baseline = result
                    cold_statement, cold_parameters = statements[0]
                    cold_rows = len(rows_seen)
        measured[label] = dict(rows=cold_rows if label == 'managed' else len(rows_seen), elapsed_ms=elapsed)
        if label == 'managed' and benchmark:
            measured[label]['warm_rows'] = len(rows_seen)
        if label == 'uncompressed':
            reference = dict((key, (pnl, volume, dict(counts))) for key, pnl, volume, counts in result.totals)
        else:
            assert dict((key, (pnl, volume, dict(counts))) for key, pnl, volume, counts in result.totals) == reference
    report('managed_startup_history', measured)
    assert cold_rows == measured['compact']['rows'] < measured['uncompressed']['rows'] / 10
    assert pg_engine.pool.checkedout() == 0
    explain = 'EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) ' + cold_statement
    with pg_engine.connect() as connection:
        plan = connection.exec_driver_sql(explain, cold_parameters).scalar_one()[0]['Plan']
    numbered_rows = sum(node['Actual Rows'] * node['Actual Loops'] for node in nodes(plan) if node['Node Type'] == 'WindowAgg')
    assert numbered_rows <= cold_rows, 'Only individual contributions need a scan ordinal'
    assert sum(node.get('Relation Name') == 'executors' for node in nodes(plan)) == 1


def test_managed_history_uses_a_separate_bounded_budget_from_runtime_queries(recording, pg_engine):
    recorder = recording[0]
    seed_executors(pg_engine)

    def delayed_history(connection, cursor, statement, parameters, _context, _executemany):
        if 'WITH scoped AS MATERIALIZED' in statement:
            statement = 'SELECT history.* FROM (SELECT pg_sleep(2.1)) AS delay CROSS JOIN (' + statement + ') AS history'
        return statement, parameters

    event.listen(pg_engine, 'before_cursor_execute', delayed_history, retval=True)
    try:
        assert list(recorder.iter_executor_performance(['selected-0'], compact=True))
    finally:
        event.remove(pg_engine, 'before_cursor_execute', delayed_history)
    with pg_engine.connect() as connection:
        assert connection.exec_driver_sql('SHOW statement_timeout').scalar_one() == '2s'
    assert pg_engine.pool.checkedout() == 0


@pytest.mark.parametrize('prepared', [False, True])
def test_managed_startup_streams_scoped_history_after_compaction_timeout(recording, pg_engine, prepared):
    from hummingbot.core.startup_history import StartupHistoryRead

    recorder = recording[0]
    seed_executors(pg_engine)
    with pg_engine.begin() as connection:
        connection.execute(text("UPDATE executors SET controller_id = 'selected-' || (timestamp::int % 2) WHERE timestamp <= 2000"))
    identities = ('selected-0', 'selected-1')
    config = SimpleNamespace(mm_drawdown_scope=dict.fromkeys(identities))
    expected = ExecutorOrchestrator.read_startup_performance(recorder, identities)
    attempts, constructed = [], []

    def delay_compaction(connection, cursor, statement, parameters, _context, _executemany):
        if 'FROM executors' not in statement:
            return statement, parameters
        assert cursor.name  # Both reads must keep the results in a server-side cursor.
        compact = 'WITH scoped AS MATERIALIZED' in statement
        attempts.append(compact)
        if compact:
            with connection.connection.driver_connection.cursor() as settings:
                settings.execute("SET LOCAL statement_timeout = '60ms'")
            statement = ('WITH delay AS MATERIALIZED (SELECT pg_sleep(0.3)) '
                         'SELECT history.* FROM delay CROSS JOIN (' + statement + ') AS history')
        return statement, parameters

    def build(connectors, config, *, startup_performance):
        constructed.append(startup_performance)
        return startup_performance

    async def start():
        history = StartupHistoryRead(recorder, identities) if prepared else None
        return await V2WithControllers.create_with_async_history.__func__(build, {}, config, prepared_history=history)

    event.listen(pg_engine, 'before_cursor_execute', delay_compaction, retval=True)
    try:
        result = asyncio.run(start())
    finally:
        event.remove(pg_engine, 'before_cursor_execute', delay_compaction)
    assert attempts == [True, False]
    assert dict((key, (pnl, volume, dict(counts))) for key, pnl, volume, counts in result.totals) == dict(
        (key, (pnl, volume, dict(counts))) for key, pnl, volume, counts in expected.totals)
    assert constructed == [result]
    with pg_engine.connect() as connection:
        assert connection.exec_driver_sql('SHOW statement_timeout').scalar_one() == '2s'
    assert pg_engine.pool.checkedout() == 0


@pytest.mark.parametrize('size', [3, 4002])
def test_compact_history_stops_fetching_after_a_short_server_page(recording, pg_engine, size):
    with pg_engine.begin() as connection:
        connection.execute(text("""
            INSERT INTO executors (id, timestamp, type, close_type, status, config, net_pnl_pct,
                net_pnl_quote, cum_fees_quote, filled_amount_quote, is_active, is_trading, custom_info, controller_id)
            SELECT 'history-' || n, n, 'order_executor', 3, 3, '{}', 0, 1, 0, 15,
                   false, false, '{}', 'life'
            FROM generate_series(1, :size) AS n
        """), {'size': size})
    fetched = []

    class ObservedCursor(cursor):
        def fetchmany(self, size=None):
            rows = super().fetchmany(size)
            if self.name:
                fetched.append((size, len(rows)))
            return rows

    def observe(raw, *_):
        raw.cursor_factory = ObservedCursor

    event.listen(pg_engine, 'checkout', observe)
    try:
        result = ExecutorOrchestrator.read_startup_performance(recording[0], ['life'], compact=True)
    finally:
        event.remove(pg_engine, 'checkout', observe)
    _, pnl, volume, counts = result.totals[0]
    assert pnl == size and volume == size * 15 and sum(dict(counts).values()) == size
    assert len(fetched) == (2 if size < 4000 else 3)
    assert all(0 < returned <= requested <= 4000 for requested, returned in fetched)
    assert pg_engine.pool.checkedout() == 0


@pytest.mark.parametrize('invalid', [
    {'net_pnl_quote': float('nan'), 'close_type': 10},
    {'filled_amount_quote': float('inf'), 'close_type': 10},
    {'close_type': 999},
])
def test_managed_history_never_hides_invalid_rows(recording, pg_engine, invalid):
    values = dict(id='invalid', controller_id='life', timestamp=1, type='order_executor', close_type=5,
                  status=3, config={}, custom_info={}, net_pnl_quote=0, net_pnl_pct=0, cum_fees_quote=0,
                  filled_amount_quote=0, is_active=False, is_trading=False)
    with pg_engine.begin() as connection:
        connection.execute(Executors.__table__.insert().values({**values, **invalid}))

    def build(*args, **kwargs):
        pytest.fail('Invalid executor history reached strategy construction')

    with pytest.raises(ValueError):
        asyncio.run(V2WithControllers.create_with_async_history.__func__(
            build, {}, SimpleNamespace(mm_drawdown_scope={'life': None})))
    assert pg_engine.pool.checkedout() == 0


def test_profile_handoff_reads_the_final_archive_during_venue_proof(recording, pg_engine, run_test_worker):
    from unittest.mock import AsyncMock, MagicMock

    from hummingbot.cli.profile_switch import ProfileSwitchPreparation
    from hummingbot.core.trading_core import TradingCore
    from hummingbot.model.position import Position
    from hummingbot.strategy.strategy_v2_base import StrategyV2Base

    recorder = recording[0]
    scope = ('selected-0', 'selected-1')
    benchmark = bool(os.getenv('HBOT_PERFORMANCE_REPORT'))
    rows = 220000 if benchmark else 12000
    proof_seconds = .4 if benchmark else .1
    config = SimpleNamespace(mm_drawdown_scope={
        name: SimpleNamespace(connector_name='okx', trading_pair=pair)
        for name, pair in zip(scope, ('BTC-USDT', 'ETH-USDT'))})
    with pg_engine.begin() as db, bootstrap_io_budget(db, time.monotonic() + 30):
        db.exec_driver_sql("SET LOCAL statement_timeout = '30s'")
        db.execute(text("""
            INSERT INTO executors (id, timestamp, type, close_type, status, config, net_pnl_pct, net_pnl_quote,
                        cum_fees_quote, filled_amount_quote, is_active, is_trading, custom_info, controller_id)
            SELECT 'executor-' || n, n, 'position_executor', 3, 3, '{}', 0,
                   CASE WHEN n % 10 = 1 THEN -.3 ELSE 0 END, 0, CASE WHEN n % 10 = 1 THEN 10.1 ELSE 0 END,
                   false, false, '{}', 'selected-' || (n % 2) FROM generate_series(1, :rows) n
        """), {'rows': rows})
        db.execute(Position.__table__.insert().values(
            id='late-position', controller_id=scope[0], connector_name='okx', trading_pair='BTC-USDT',
            side='BUY', timestamp=1, amount=1, breakeven_price=1, volume_traded_quote=1,
            realized_pnl_quote=0, unrealized_pnl_quote=0, cum_fees_quote=0))
    reads = []
    entered = threading.Event()

    def fetching(connection, cursor, statement, *args):
        if 'FROM executors' in statement:
            reads.append(threading.get_ident())
            entered.set()

    async def run(prepared):
        provider = SimpleNamespace(connectors={})
        preparation = ProfileSwitchPreparation(SimpleNamespace(id='session', generation=2), provider, [],
                                               history_scope=scope)
        core = object.__new__(TradingCore)
        core.strategy = MagicMock(spec=StrategyV2Base)
        core.strategy.market_data_provider = provider
        core.markets_recorder = recorder
        core.before_position_checkpoint = None
        core._strategy_running = True

        async def final_archive(**_):
            assert not entered.is_set()
            with pg_engine.begin() as db:
                db.execute(text("UPDATE executors SET net_pnl_quote=13, filled_amount_quote=17, close_type=3 "
                                "WHERE id='executor-20'"))
                db.execute(Position.__table__.update().values(amount=7))

        async def stop():
            core.strategy = None
            return True

        async def venue_proof():
            if prepared:
                seen, _ = await asyncio.gather(run_test_worker(entered.wait, 5), asyncio.sleep(proof_seconds))
                assert seen, 'History did not overlap terminal proof'
            else:
                await asyncio.sleep(proof_seconds)

        core.strategy.on_stop = AsyncMock(side_effect=final_archive)
        core.stop_strategy = stop
        core.cancel_outstanding_orders = AsyncMock(return_value=True)
        core.after_order_cancellation = venue_proof

        class TargetStrategy(V2WithControllers):
            markets = {}

            def __init__(self, connectors, config, *, startup_performance, market_data_provider):
                assert market_data_provider is provider
                self.config, self.controllers = config, {}
                self.snapshot = startup_performance
                orchestrator = ExecutorOrchestrator(self, startup_performance=startup_performance)
                assert orchestrator.positions_held[scope[0]][0].net_amount_base == 7

        core.strategy_name = 'v2_with_controllers'
        core.connector_manager = SimpleNamespace(get_all_connectors=lambda: provider.connectors)
        core.load_v2_class = lambda _: (TargetStrategy, config)
        preparation.promoted = True
        options = {'after_executor_checkpoint': preparation.start_history} if prepared else {}
        started = time.perf_counter()
        try:
            assert await core.shutdown(keep_positions=True, keep_market_data=True, **options)
            assert core.retained_market_data_provider is provider
            history = preparation.claim_history(preparation.session, core.retained_market_data_provider)
            await core._initialize_v2_strategy(prepared_history=history)
            assert len(reads) == 1 and reads[0] != threading.get_ident()
            return core.strategy.snapshot, (time.perf_counter() - started) * 1000
        finally:
            await preparation.close()

    results, durations = {}, {False: [], True: []}
    event.listen(pg_engine, 'after_cursor_execute', fetching)
    try:
        for prepared in ((False, True, True, False) * 3 if benchmark else (False, True)):
            with pg_engine.begin() as db:
                db.execute(text("UPDATE executors SET net_pnl_quote=0, filled_amount_quote=0 WHERE id='executor-20'"))
                db.execute(Position.__table__.update().values(amount=1))
            reads.clear()
            entered.clear()
            results[prepared], elapsed = asyncio.run(run(prepared))
            durations[prepared].append(elapsed)
    finally:
        event.remove(pg_engine, 'after_cursor_execute', fetching)
    assert results[True] == results[False]
    assert dict((key, (pnl, volume)) for key, pnl, volume, _ in results[True].totals)['selected-0'] == (13, 17)
    assert pg_engine.pool.checkedout() == 0
    report('profile_history_handoff', {
        'rows': rows, 'venue_proof_ms': proof_seconds * 1000,
        'sequential_ms': durations[False], 'overlap_ms': durations[True],
    })


@pytest.mark.parametrize('failure', ['timeout', 'second_timeout', 'exhausted', 'invalid', 'cancel'])
def test_managed_position_read_is_off_loop_and_retries_only_transient_errors(recording, pg_engine, failure, run_test_worker):
    config = SimpleNamespace(mm_drawdown_scope={'a': object()})
    main = threading.get_ident()
    threads, built = [], []
    started, release = threading.Event(), threading.Event()
    baseline = pg_engine.pool.checkedout()

    def inject(conn, cursor, sql, params, *args):
        if 'FROM positions' in sql:
            threads.append(threading.get_ident())
            if failure == 'exhausted' or len(threads) == (2 if failure == 'second_timeout' else 1):
                started.set()
                if failure == 'invalid':
                    raise ValueError('invalid position')
                if failure == 'cancel':
                    release.wait(1)
                else:
                    with conn.connection.driver_connection.cursor() as settings:
                        settings.execute("SET LOCAL statement_timeout='60ms'")
                    sql = 'SELECT result.* FROM (SELECT pg_sleep(.2)) AS delay CROSS JOIN (' + sql + ') AS result'
        return sql, params

    class Strategy:
        def __init__(self, connectors, config, *, startup_performance):
            built.append(threading.get_ident())
            self.config, self.controllers, self.markets = config, {}, {}
            self.executor_orchestrator = ExecutorOrchestrator(self, startup_performance=startup_performance)

    async def run():
        task = asyncio.create_task(V2WithControllers.create_with_async_history.__func__(Strategy, {}, config))
        if failure in ('timeout', 'second_timeout'):
            await task
            assert built == [main] and len(threads) == (3 if failure == 'timeout' else 4)
            recording[0].sql_manager.assert_persistence_healthy()
        elif failure == 'exhausted':
            from sqlalchemy.exc import OperationalError
            with pytest.raises(OperationalError) as exc:
                await task
            assert exc.value.orig.pgcode == '57014'
            assert not built and len(threads) == 3
        elif failure == 'invalid':
            with pytest.raises(ValueError, match='invalid position'):
                await task
            assert not built and len(threads) == 1
        else:
            assert await run_test_worker(started.wait, 3)
            task.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not built
        assert main not in threads

    event.listen(pg_engine, 'before_cursor_execute', inject, retval=True)
    try:
        asyncio.run(run())
    finally:
        release.set()
        event.remove(pg_engine, 'before_cursor_execute', inject)
    assert pg_engine.pool.checkedout() == baseline


def test_perpetual_handoff_restores_basis_in_the_position_snapshot(owned, pg_engine):
    from test.integration.postgres.test_reduction_cost_checkpoint import KEY, seeded

    seeded(owned)
    expected = owned.recorder.get_reduction_bases()[KEY]
    config = SimpleNamespace(mm_drawdown_scope={'maker': SimpleNamespace(
        connector_name='okx_perpetual', trading_pair='BTC-USDT')})
    loop_thread = threading.get_ident()
    queries = []

    def capture(connection, cursor, statement, *args):
        if 'FROM positions' in statement or 'FROM runtime_checkpoints' in statement:
            queries.append((threading.get_ident(), connection.get_transaction()))

    def build(connectors, config, *, startup_performance):
        strategy = SimpleNamespace(config=config, controllers={}, markets={})
        return ExecutorOrchestrator(strategy, startup_performance=startup_performance)

    event.listen(pg_engine, 'before_cursor_execute', capture)
    try:
        result = asyncio.run(V2WithControllers.create_with_async_history.__func__(build, {}, config))
    finally:
        event.remove(pg_engine, 'before_cursor_execute', capture)
    assert result.positions_held['maker'][0].reduction_basis == expected
    assert len(queries) >= 3 and len(set(queries)) == 1
    assert queries[0][0] != loop_thread and queries[0][1] is not None


@pytest.mark.parametrize('stored', [None, 'zero', 'open'])
def test_managed_startup_without_drawdown_reads_history_and_seed_once_off_loop(owned, monkeypatch, stored):
    from test.hummingbot.strategy_v2.controllers.test_life_mm import configuration
    from test.integration.postgres.test_executor_history_checkpoint import insert
    from test.integration.postgres.test_reduction_cost_checkpoint import KEY, seeded

    from scripts.v2_with_controllers import V2WithControllersConfig

    if stored:
        seeded(owned)
    with owned.engine.begin() as db:
        if stored == 'zero':
            db.execute(text("UPDATE positions SET amount = 0 WHERE controller_id = 'maker'"))
        insert(db, 'closed', 'maker', pnl='2.5')
        insert(db, 'other', 'foreign', pnl='100')
    controller = configuration(
        id='maker', mm_session_id='s', mm_generation=1, runtime_config_managed=True,
        connector_name='okx_perpetual', trading_pair='BTC-USDT',
        initial_positions=[dict(connector_name='okx_perpetual', trading_pair='BTC-USDT', amount='1', side=1)])
    config = V2WithControllersConfig(controller_config_overrides=[controller.model_dump(mode='json')])
    monkeypatch.setattr(V2WithControllers, 'markets', {'okx_perpetual': {'BTC-USDT'}})
    queries = []

    def capture(connection, cursor, sql, *args):
        if any(table in sql for table in ('FROM positions', 'FROM executors', 'FROM runtime_checkpoints')):
            queries.append((sql, threading.get_ident(), connection.get_transaction()))

    event.listen(owned.engine, 'before_cursor_execute', capture)
    try:
        strategy = owned.loop.run_until_complete(V2WithControllers.create_with_async_history({}, config))
    finally:
        event.remove(owned.engine, 'before_cursor_execute', capture)
    runtime = strategy.executor_orchestrator
    assert runtime.cached_performance['maker'].realized_pnl_quote == 2.5
    assert ('maker' in runtime.initial_positions_by_controller) is (stored is None)
    holds = runtime.positions_held['maker']
    assert [hold.net_amount_base for hold in holds] == {None: [], 'zero': [0], 'open': [2]}[stored]
    if stored == 'open':
        assert holds[0].reduction_basis == owned.recorder.get_reduction_bases()[KEY]
    assert queries and all(thread != threading.get_ident() for _, thread, _ in queries)
    # The independent financial_hash check reads a bounded global projection for
    # perpetual cost evidence. Only one scoped read may restore the actual holds.
    positions = [sql for sql, _, _ in queries if 'FROM positions' in sql]
    assert sum('positions.controller_id IN' in sql for sql in positions) == 1
    assert len(positions) == 1 + int(stored is not None)
    assert len({tx for sql, _, tx in queries if 'FROM positions' in sql or 'FROM runtime_checkpoints' in sql}) == 1


def test_without_drawdown_reuses_history_but_requires_fresh_positions_before_start(owned, monkeypatch):
    from test.hummingbot.strategy_v2.controllers.test_life_mm import configuration

    from hummingbot.core.startup_history import StartupHistoryRead
    from scripts.v2_with_controllers import V2WithControllersConfig

    controller = configuration(id='maker', mm_session_id='s', mm_generation=1, runtime_config_managed=True)
    config = V2WithControllersConfig(controller_config_overrides=[controller.model_dump(mode='json')])

    def fail_read(*args, **kwargs):
        raise ValueError('invalid handoff positions')

    async def run():
        prepared = StartupHistoryRead(owned.recorder, ('maker',))
        await prepared.task
        monkeypatch.setattr(ExecutorOrchestrator, 'read_startup_performance',
                            lambda *a, **kw: pytest.fail('Read prepared history twice'))
        monkeypatch.setattr(owned.recorder, 'read_startup_positions', fail_read)
        with pytest.raises(ValueError, match='invalid handoff positions'):
            await V2WithControllers.create_with_async_history({}, config, prepared_history=prepared)

    owned.loop.run_until_complete(run())
    with owned.engine.connect() as db:
        assert db.scalar(text('SELECT count(*) FROM controllers')) == 0


@pytest.mark.parametrize('failure', [None, 'constructor', 'commit'])
def test_managed_controller_startup_is_fenced_off_loop_and_all_or_nothing(owned, monkeypatch, failure):
    from test.hummingbot.strategy_v2.controllers.test_life_mm import configuration

    from hummingbot.data_feed.market_data_provider import MarketDataProvider
    from scripts.v2_with_controllers import V2WithControllersConfig

    configs = [configuration(id=key, mm_session_id='s', mm_generation=1, runtime_config_managed=True)
               for key in ('first', 'second')]
    config = V2WithControllersConfig(
        mm_drawdown_scope={'first': dict(connector_name='okx', trading_pair='LIFE-USDT'),
                           'second': dict(connector_name='okx', trading_pair='BTC-USDT')},
        max_global_drawdown_quote='1000', controller_config_overrides=[c.model_dump(mode='json') for c in configs])
    main = threading.get_ident()
    threads, parsed = [], []
    load = type(config).load_controller_configs

    def counted(self):
        parsed.append(True)
        return load(self)

    def watch(connection, cursor, statement, *args):
        if 'INSERT INTO controllers' in statement:
            threads.append(threading.get_ident())
            if failure == 'commit':
                raise RuntimeError('injected config write failure')

    if failure == 'constructor':
        original = type(configs[0]).get_controller_class

        def resolve(self):
            if self.id == 'second':
                raise ValueError('injected controller constructor failure')
            return original(self)

        monkeypatch.setattr(type(configs[0]), 'get_controller_class', resolve)
    monkeypatch.setattr(type(config), 'load_controller_configs', counted)
    event.listen(owned.engine, 'before_cursor_execute', watch)

    async def run():
        before = asyncio.all_tasks()
        if failure:
            retained = MarketDataProvider({}) if failure == 'constructor' else None
            if retained is not None:
                monkeypatch.setattr(retained, 'stop', lambda: pytest.fail('Stopped the retained provider'))
            with pytest.raises((ValueError, RuntimeError), match='injected'):
                await V2WithControllers.create_with_async_history({}, config, market_data_provider=retained)
            if retained is not None:
                assert retained._staged_rate_sources is None and retained._rates_update_task is None
            assert not [task for task in asyncio.all_tasks() - before if not task.done()]
        else:
            store = owned.recorder.store_managed_controller_configs
            conflicts = []

            async def store_under_contention(batch):
                # History and position reads must finish before the test takes
                # the lock. Only the event loop can release it for the retry.
                with owned.engine.connect() as blocker:
                    blocker.execute(text('SELECT bot_id FROM bot_state FOR UPDATE')).all()

                    def release_after_conflict(context):
                        if ('FOR SHARE NOWAIT' in (context.statement or '')
                                and getattr(context.original_exception, 'pgcode', None) == '55P03'):
                            conflicts.append(threading.get_ident())
                            owned.loop.call_soon_threadsafe(blocker.rollback)

                    event.listen(owned.engine, 'handle_error', release_after_conflict)
                    try:
                        await store(batch)
                        assert not blocker.in_transaction()
                    finally:
                        event.remove(owned.engine, 'handle_error', release_after_conflict)

            monkeypatch.setattr(owned.recorder, 'store_managed_controller_configs', store_under_contention)
            strategy = await V2WithControllers.create_with_async_history({}, config)
            assert conflicts and main not in conflicts
            assert set(strategy.controllers) == {'first', 'second'}

    try:
        owned.loop.run_until_complete(run())
    finally:
        event.remove(owned.engine, 'before_cursor_execute', watch)
    with owned.engine.connect() as db:
        assert list(db.scalars(text('SELECT id FROM controllers ORDER BY id'))) == ([] if failure else ['first', 'second'])
    assert main not in threads and len(parsed) == 1
    assert bool(threads) is (failure != 'constructor')
