"""Managed history must retain exact PnL without replaying unchanged archives."""
import asyncio
from decimal import Decimal
from test.integration.postgres.test_recorder import recording as _recording

import pytest
from sqlalchemy import event, text

from hummingbot.core.startup_history import StartupHistoryRead
from hummingbot.model.db_migration.postgres.runner import PostgreSQLBootstrapError, validate_schema
from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator

recording = _recording


def insert(db, identity, controller='a', pnl='.1', volume='1', close=3):
    db.execute(text("""
        INSERT INTO executors (id, timestamp, type, close_type, status, config, net_pnl_pct, net_pnl_quote,
                               cum_fees_quote, filled_amount_quote, is_active, is_trading, custom_info, controller_id)
        VALUES (:id, 1, 'order_executor', :close, 3, '{}', 0, :pnl, 0, :volume, false, false, '{}', :controller)
    """), dict(id=identity, controller=controller, pnl=pnl, volume=volume, close=close))


def startup(recorder, scope=('a',)):
    async def run():
        return await StartupHistoryRead(recorder, scope).task
    return asyncio.run(run())


def totals(result):
    return {key: (pnl, volume, dict(counts)) for key, pnl, volume, counts in result.totals}


def test_warm_history_applies_only_new_contributions_once(recording, pg_engine):
    recorder = recording[0]
    with pg_engine.begin() as db:
        insert(db, '1')
        insert(db, '2', 'b')
    cold = startup(recorder)
    with pg_engine.begin() as db:
        insert(db, 'late', pnl='-.2')
        insert(db, 'held', close=10, pnl='3.1')
        insert(db, 'zero', close=5, pnl='0', volume='0')
        insert(db, 'null', close=None, pnl='.3')
    queries = []

    def capture(conn, cursor, sql, *args):
        queries.append(sql)

    event.listen(pg_engine, 'before_cursor_execute', capture)
    try:
        warm = startup(recorder)
        assert warm != cold
        assert startup(recorder) == warm
    finally:
        event.remove(pg_engine, 'before_cursor_execute', capture)
    assert not any('FROM executors' in sql or 'FROM public.executors' in sql for sql in queries)
    assert totals(warm) == totals(ExecutorOrchestrator.read_startup_performance(recorder, ('a',)))
    assert totals(startup(recorder, ('b',)))['b'][0] == Decimal(.1) + Decimal(0)


@pytest.mark.parametrize('change', ['update', 'delete', 'move', 'truncate', 'corrupt'])
def test_historical_changes_invalidate_prior_totals(recording, pg_engine, change):
    recorder = recording[0]
    scope = ('a', 'b')
    with pg_engine.begin() as db:
        insert(db, '1')
        insert(db, '2', 'b')
    startup(recorder, scope)
    with pg_engine.begin() as db:
        db.execute(text({
            'update': "UPDATE executors SET net_pnl_quote=5, close_type=5 WHERE id='1'",
            'move': "UPDATE executors SET controller_id='b' WHERE id='1'",
            'delete': "DELETE FROM executors WHERE id='1'",
            'truncate': "TRUNCATE executors",
            'corrupt': """UPDATE executor_history_checkpoints SET payload=jsonb_set(payload, '{pnl}', '"999"')""",
        }[change]))
    expected = totals(ExecutorOrchestrator.read_startup_performance(recorder, scope))
    assert totals(startup(recorder, scope)) == expected
    assert totals(startup(recorder, scope)) == expected


def test_late_commit_is_not_lost_behind_newer_executor_or_rollback(recording, pg_engine):
    recorder = recording[0]
    startup(recorder)
    with pg_engine.begin() as earlier:
        insert(earlier, 'late', pnl='7')
        with pg_engine.begin() as later:
            insert(later, 'first', pnl='2')
        assert totals(startup(recorder))['a'][0] == 2
    with pg_engine.connect() as rollback:
        insert(rollback, 'rollback', pnl='11')
        rollback.rollback()
    assert totals(startup(recorder))['a'][0] == 9
    assert totals(startup(recorder))['a'][0] == 9


def test_invalid_delta_cannot_publish_prefix(recording, pg_engine):
    recorder = recording[0]
    with pg_engine.begin() as db:
        insert(db, '1', pnl='1')
    startup(recorder)
    with pg_engine.begin() as db:
        insert(db, '2', pnl='2')
        insert(db, 'bad', pnl='NaN')
    for _ in range(2):
        with pytest.raises(ValueError):
            startup(recorder)
    with pg_engine.begin() as db:
        db.execute(text("DELETE FROM executors WHERE id='bad'"))
    assert totals(startup(recorder))['a'][0] == 3


@pytest.mark.parametrize('ddl', [
    "ALTER TABLE executors DISABLE TRIGGER USER",
    """DROP TRIGGER capture_executor_history ON executors;
       CREATE TRIGGER capture_executor_history AFTER INSERT OR UPDATE OF status OR DELETE ON executors
       FOR EACH ROW EXECUTE FUNCTION public.capture_executor_history()""",
    "ALTER TABLE executor_history_changes ALTER COLUMN net_pnl_quote TYPE real",
])
def test_incomplete_change_capture_blocks_schema_validation(recording, pg_engine, ddl):
    with pg_engine.begin() as db:
        db.exec_driver_sql(ddl)
        with pytest.raises(PostgreSQLBootstrapError, match='executor history'):
            validate_schema(db)


def test_previous_schema_reduces_full_history_without_installing_tables(recording, pg_engine):
    recorder = recording[0]
    with pg_engine.begin() as db:
        db.exec_driver_sql("""
            DROP FUNCTION public.capture_executor_history() CASCADE;
            DROP TABLE executor_history_checkpoints, executor_history_changes;
        """)
        validate_schema(db)
        insert(db, 'base', pnl='1')
    assert totals(startup(recorder))['a'][0] == 1
    with pg_engine.begin() as db:
        insert(db, 'added', pnl='2')
    assert totals(startup(recorder))['a'][0] == 3
    with pg_engine.connect() as db:
        assert db.scalar(text("SELECT to_regclass('public.executor_history_checkpoints')")) is None


def test_dml_only_role_can_archive_and_advance_history(recording, pg_engine):
    with pg_engine.begin() as db:
        db.exec_driver_sql("""
            DO $$ BEGIN CREATE ROLE hbot_test_dml; EXCEPTION WHEN duplicate_object THEN NULL; END $$;
            GRANT USAGE ON SCHEMA public TO hbot_test_dml;
            GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO hbot_test_dml;
            GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO hbot_test_dml;
        """)

    def use_runtime_role(db):
        db.exec_driver_sql('SET LOCAL ROLE hbot_test_dml')

    event.listen(pg_engine, 'begin', use_runtime_role)
    try:
        assert totals(startup(recording[0])) == {}
        with pg_engine.begin() as db:
            insert(db, 'after-start', pnl='7')
        assert totals(startup(recording[0]))['a'][0] == 7
    finally:
        event.remove(pg_engine, 'begin', use_runtime_role)


def test_failed_checkpoint_consumption_retries_the_whole_snapshot_once(recording, pg_engine):
    from sqlalchemy.exc import OperationalError

    from hummingbot.model.db_migration.postgres.io_deadline import DatabaseIOTimeout

    recorder = recording[0]
    with pg_engine.begin() as db:
        insert(db, 'base', pnl='1')
    startup(recorder)
    with pg_engine.begin() as db:
        insert(db, 'next', pnl='4')
    attempts = []

    def interrupt(conn, cursor, statement, *args):
        if statement.startswith('DELETE FROM public.executor_history_changes'):
            attempts.append(1)
            if len(attempts) == 1:
                raise OperationalError(None, None, DatabaseIOTimeout('incomplete'))

    event.listen(pg_engine, 'before_cursor_execute', interrupt)
    try:
        assert totals(startup(recorder))['a'][0] == 5
        assert len(attempts) == 2
    finally:
        event.remove(pg_engine, 'before_cursor_execute', interrupt)
    assert totals(startup(recorder))['a'][0] == 5
    with pg_engine.connect() as db:
        assert db.scalar(text('SELECT count(*) FROM executor_history_changes')) == 0
        assert db.exec_driver_sql('SHOW statement_timeout').scalar_one() == '2s'


def test_opposite_floats_cancel_exactly_across_out_of_order_commits(recording, pg_engine):
    recorder = recording[0]
    startup(recorder)
    with pg_engine.begin() as earlier:
        insert(earlier, 'late', pnl='.1')
        with pg_engine.begin() as later:
            insert(later, 'first', pnl='-.1')
        assert totals(startup(recorder))['a'][0] < 0
    warm = totals(startup(recorder))
    with pg_engine.begin() as db:
        db.exec_driver_sql('DELETE FROM executor_history_checkpoints')
    assert warm == totals(startup(recorder))
    assert warm['a'][0] == 0


def test_correcting_unconsumed_executors_keeps_history_incremental(recording, pg_engine):
    recorder, scope = recording[0], ('a', 'b')
    with pg_engine.begin() as db:
        insert(db, 'history', pnl='8')
    startup(recorder, scope)
    with pg_engine.begin() as db:
        for identity in ('edited', 'moved', 'deleted'):
            insert(db, identity, pnl='1')
    with pg_engine.begin() as db:
        db.exec_driver_sql("UPDATE executors SET net_pnl_quote=2 WHERE id='edited'")
        db.exec_driver_sql("UPDATE executors SET controller_id='b' WHERE id='moved'")
        db.exec_driver_sql("DELETE FROM executors WHERE id='deleted'")
    expected = totals(ExecutorOrchestrator.read_startup_performance(recorder, scope))
    queries = []

    def capture(conn, cursor, sql, *args):
        queries.append(sql)

    event.listen(pg_engine, 'before_cursor_execute', capture)
    try:
        assert totals(startup(recorder, scope)) == expected
        assert totals(startup(recorder, scope)) == expected
    finally:
        event.remove(pg_engine, 'before_cursor_execute', capture)
    assert not any('FROM executors' in sql or 'FROM public.executors' in sql for sql in queries)


def test_pending_edit_racing_checkpoint_consumption_is_applied_once(recording, pg_engine):
    recorder = recording[0]
    startup(recorder)
    with pg_engine.begin() as db:
        insert(db, 'pending', pnl='3')
    attempts = []

    def correct_before_consumption(conn, cursor, statement, *args):
        if statement.startswith('DELETE FROM public.executor_history_changes'):
            attempts.append(1)
            if len(attempts) == 1:
                with pg_engine.begin() as writer:
                    writer.exec_driver_sql("UPDATE executors SET net_pnl_quote=7 WHERE id='pending'")

    event.listen(pg_engine, 'before_cursor_execute', correct_before_consumption)
    try:
        result = totals(startup(recorder))
    finally:
        event.remove(pg_engine, 'before_cursor_execute', correct_before_consumption)
    assert len(attempts) == 2 and result['a'][0] == 7
    assert result == totals(startup(recorder)) == totals(ExecutorOrchestrator.read_startup_performance(recorder, ('a',)))


def test_upgrade_preserves_unidentified_pending_rows_and_validates_capture_version(recording, pg_engine):
    from hummingbot.model.db_migration.postgres.runner import EXECUTOR_HISTORY_SCRIPT, SCRIPTS

    recorder = recording[0]
    with pg_engine.begin() as db:
        db.exec_driver_sql("ALTER TABLE executor_history_changes DROP COLUMN executor_id")
        db.exec_driver_sql((SCRIPTS / EXECUTOR_HISTORY_SCRIPT).read_text())
        validate_schema(db)
        insert(db, 'old', pnl='1')
    assert totals(startup(recorder))['a'][0] == 1
    with pg_engine.begin() as db:
        insert(db, 'pending', pnl='2')
        db.exec_driver_sql((SCRIPTS / '030_executor_history_pending.sql').read_text())
        validate_schema(db)
        db.exec_driver_sql("UPDATE executors SET net_pnl_quote=4 WHERE id='pending'")
    assert totals(startup(recorder))['a'][0] == 5
    with pg_engine.begin() as db:
        db.exec_driver_sql((SCRIPTS / EXECUTOR_HISTORY_SCRIPT).read_text())
        with pytest.raises(PostgreSQLBootstrapError, match='executor history'):
            validate_schema(db)


def test_rounded_v1_history_is_rebuilt_even_with_valid_legacy_digest(recording, pg_engine):
    import hashlib
    import json
    from decimal import getcontext

    context = getcontext()
    values = dict(pnl='-2.57827021181583404541015625E-29', volume='2', counts={'3': 2})
    old = json.dumps([1, 'a', context.prec, context.rounding, values], sort_keys=True)
    payload = json.dumps(dict(values, digest=hashlib.sha256(old.encode()).hexdigest()))
    with pg_engine.begin() as db:
        insert(db, 'pos', pnl='.1')
        insert(db, 'neg', pnl='-.1')
        db.exec_driver_sql('DELETE FROM executor_history_changes')
        db.execute(text("INSERT INTO executor_history_checkpoints VALUES ('a', CAST(:data AS jsonb))"), {'data': payload})
    assert totals(startup(recording[0]))['a'][0] == 0


@pytest.mark.parametrize('restart', [False, True])
@pytest.mark.parametrize('drawdown', [False, True])
def test_managed_live_totals_match_restart_after_offsetting_executors(recording, pg_engine, restart, drawdown):
    from types import SimpleNamespace

    from hummingbot.strategy_v2.models.executors import CloseType

    recorder = recording[0]
    scope = {'a': object()} if drawdown else None
    strategy = SimpleNamespace(config=SimpleNamespace(mm_drawdown_scope=scope), controllers={'a': object()}, markets={})
    runtime = ExecutorOrchestrator(strategy, startup_performance=None if drawdown else startup(recorder))
    for index, value in enumerate(['.1', '-.1']):
        if index and restart:
            runtime = ExecutorOrchestrator(strategy, startup_performance=startup(recorder))
        info = SimpleNamespace(is_done=True, close_type=CloseType.TAKE_PROFIT, net_pnl_quote=Decimal(value),
                               filled_amount_quote=Decimal('.1'))
        pending = runtime.generate_performance_report('a', executor_infos=[info])
        runtime._update_cached_performance('a', info)
        with pg_engine.begin() as db:
            insert(db, str(index), pnl=value, volume='.1', close=CloseType.TAKE_PROFIT.value)
        report = runtime.cached_performance['a']
        expected = totals(startup(recorder))['a']
        for snapshot in (pending, report):
            assert (snapshot.realized_pnl_quote, snapshot.volume_traded, snapshot.close_type_counts) == expected
