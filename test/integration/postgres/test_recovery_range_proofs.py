"""Only complete, transactionally invalidated heap ranges may survive a restart."""
import time
from test.integration.postgres.test_checkpoint_recovery import recovering as _recovering, seed_checkpoint

import pytest
from sqlalchemy import event, text

from hummingbot.model import checkpoint_recovery as checkpoint
from hummingbot.model.recovery_store import RecoveryStore

recovering = _recovering


@pytest.fixture
def ledger(recovering, monkeypatch):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, _ = recovering
    seed_checkpoint(store, orders=12, fills=3)
    monkeypatch.setattr(checkpoint, 'MIN_CACHE_PAGES', 0)
    return store


def cold(store):
    with store.engine.connect() as db:
        return checkpoint.ledger_hash(db)


def test_restart_and_final_lock_do_not_rescan_verified_history(ledger):
    before = cold(ledger)
    assert ledger.prepare_ledger()
    restarted = RecoveryStore(ledger.state)
    scans = []

    def capture(_db, _cursor, sql, *_):
        if any(part in sql for part in ('ctid::text', 'bool_or(xmin', 'record_send(')):
            scans.append(sql[:120])

    event.listen(ledger.engine, 'before_cursor_execute', capture)
    try:
        assert restarted.prepare_ledger()
        current = restarted.operation_snapshot({})
        with restarted.engine.begin() as db:
            restarted._lock_checkpoint_proof(db, current)
            final = restarted.operation_snapshot({}, db, checked_snapshot=current)
    finally:
        event.remove(ledger.engine, 'before_cursor_execute', capture)
    assert current['ledger_hash'] == final['ledger_hash'] == before
    assert not scans


@pytest.mark.parametrize('change', ['update', 'delete', 'insert', 'rollback', 'truncate', 'tamper', 'missing', 'disabled'])
def test_restart_never_accepts_stale_or_incomplete_proofs(ledger, change):
    before = cold(ledger)
    assert ledger.prepare_ledger()
    with ledger.engine.begin() as db:
        if change == 'truncate':
            db.execute(text('TRUNCATE order_statuses'))
            db.execute(text("INSERT INTO order_statuses (order_id, timestamp, status) VALUES ('o00000', 1, 'filled')"))
        elif change == 'delete':
            db.execute(text("DELETE FROM orders WHERE id='o00009'"))
        elif change == 'insert':
            db.execute(text("INSERT INTO order_statuses (order_id, timestamp, status) VALUES ('o00000', 1, 'filled')"))
        elif change == 'tamper':
            db.execute(text("UPDATE recovery_ledger_ranges SET row_count=row_count+1 WHERE ledger='orders'"))
        elif change == 'missing':
            db.execute(text("DELETE FROM recovery_ledger_ranges WHERE ledger='orders'"))
        else:
            if change == 'disabled':
                db.execute(text('ALTER TABLE orders DISABLE TRIGGER invalidate_recovery_range'))
            db.execute(text("UPDATE orders SET price=101 WHERE id='o00000'"))
            if change == 'rollback':
                db.rollback()
            if change == 'disabled':
                db.execute(text('ALTER TABLE orders ENABLE ALWAYS TRIGGER invalidate_recovery_range'))
    restarted = RecoveryStore(ledger.state)
    expected = cold(ledger)
    assert (expected == before) == (change in ('rollback', 'tamper', 'missing'))
    assert restarted.operation_snapshot({})['ledger_hash'] == expected
    assert restarted.prepare_ledger()
    assert restarted.operation_snapshot({})['ledger_hash'] == expected


def test_bounded_recovery_rebuilds_only_edited_ranges(ledger, monkeypatch):
    """Run with HBOT_RECOVERY_BENCH_ROWS=500000 or 1000000 for the long-history replay."""
    import os

    from hummingbot.model import recovery_ranges
    from hummingbot.model.db_migration.postgres.io_deadline import bootstrap_io_budget

    size = int(os.environ.get('HBOT_RECOVERY_BENCH_ROWS', 25000))
    monkeypatch.setattr(checkpoint, 'MIN_CACHE_PAGES', recovery_ranges.PAGES)
    started = time.monotonic()
    with ledger.engine.begin() as db, bootstrap_io_budget(db, time.monotonic() + 100):
        db.exec_driver_sql("SET LOCAL statement_timeout = '60s'")
        db.execute(text("""
            INSERT INTO orders (id, config_file_path, strategy, market, symbol, base_asset, quote_asset,
                                creation_timestamp, order_type, amount, price, last_status,
                                last_update_timestamp, leverage, creation_pending, position_applied)
            SELECT 'closed-' || n, 'life_mm_profiles.yaml', 'life_mm', 'okx', 'BTC-USDT', 'BTC', 'USDT',
                   1700000000000, 'LIMIT', 1, 100, 'OrderFailure', 1700000000100, 1, false, true
            FROM generate_series(1, :size) n
        """), {'size': size})
        db.execute(text("""
            INSERT INTO submission_attempts(order_id, state, context)
            SELECT 'closed-' || n, CASE WHEN n % 10 = 0 THEN 'rejected' ELSE 'terminal' END,
                   jsonb_build_object('executor', repeat(md5(n::text), 16)) FROM generate_series(1, :size) n
        """), {'size': size})
        db.exec_driver_sql('ANALYZE orders')
        db.exec_driver_sql('ANALYZE submission_attempts')

    print(f'\n{size} seed elapsed={time.monotonic() - started:.3f}s', flush=True)
    calls = []
    original = recovery_ranges._publish

    def publish(db, table, stamp, numbers):
        calls.extend((table.name, n) for n in numbers)
        original(db, table, stamp, numbers)

    monkeypatch.setattr(recovery_ranges, '_publish', publish)

    def replay(label):
        calls.clear()
        start = time.monotonic()
        store = RecoveryStore(ledger.state)
        for _ in range(10):
            if store.prepare_ledger():
                break
        else:
            pytest.fail('no durable progress')
        proof = store.operation_snapshot({})
        with store.engine.begin() as db:
            store._lock_checkpoint_proof(db, proof)
            final = store.operation_snapshot({}, db, checked_snapshot=proof)
        assert final['ledger_hash'] == proof['ledger_hash']
        print(f'\n{size} orders + attempts {label} rebuilt={len(calls)} elapsed={time.monotonic() - start:.3f}s', flush=True)
        return proof['ledger_hash']

    before = replay('initial')
    if size <= 25000:
        assert before == cold(ledger)
    assert len([n for name, n in calls if name == 'submission_attempts']) >= 2
    assert replay('restart') == before
    assert not calls
    with ledger.engine.begin() as db:
        db.execute(text("UPDATE submission_attempts SET context='{}' WHERE order_id='closed-1'"))
    after = replay('old edit')
    assert after != before
    if size <= 25000:
        assert after == cold(ledger)
    assert 1 <= len(calls) <= 2 and all(name == 'submission_attempts' for name, _ in calls)


def test_successful_short_slices_advance_one_table_at_a_time(ledger):
    from hummingbot.model import recovery_ranges

    for index in range(1, len(checkpoint.LEDGER_MODELS) + 1):
        result = recovery_ranges.prepare(ledger.engine, checkpoint.LEDGER_MODELS, 0, seconds=0)
        assert result is (True if index == len(checkpoint.LEDGER_MODELS) else None)
        with ledger.engine.connect() as db:
            assert len(recovery_ranges.complete(db, 0)) == index
    assert ledger.operation_snapshot({})['ledger_hash'] == cold(ledger)


def test_interrupted_publication_resumes_after_restart_and_rechecks_an_old_change(ledger, monkeypatch):
    from sqlalchemy.exc import OperationalError

    from hummingbot.model import recovery_ranges

    original = recovery_ranges._publish
    attempted = []

    def interrupt(db, table, stamp, numbers):
        attempted.append(table.name)
        original(db, table, stamp, numbers)
        if len(attempted) == 3:
            db.exec_driver_sql("SET LOCAL statement_timeout = '20ms'")
            db.exec_driver_sql("SELECT pg_sleep(1)")

    monkeypatch.setattr(recovery_ranges, '_publish', interrupt)
    with pytest.raises(OperationalError) as timeout:
        ledger.prepare_ledger()
    assert timeout.value.orig.pgcode == '57014'
    with ledger.engine.begin() as db:
        assert set(db.scalars(text('SELECT ledger FROM recovery_ledger_ranges'))) == set(attempted[:2])
        db.execute(text("UPDATE orders SET price=105 WHERE id='o00000'"))
    before = cold(ledger)
    restarted = RecoveryStore(ledger.state)
    assert restarted.prepare_ledger()
    assert attempted[0] in attempted[3:] and attempted[1] not in attempted[3:] and attempted[2] in attempted[3:]
    assert restarted.operation_snapshot({})['ledger_hash'] == before


@pytest.mark.parametrize('isolation', ['READ COMMITTED', 'REPEATABLE READ'])
def test_older_writer_cannot_leave_a_stale_proof_after_publication(ledger, isolation):
    from sqlalchemy.exc import OperationalError

    with ledger.engine.connect().execution_options(isolation_level=isolation) as writer:
        writer.execute(text('SELECT count(*) FROM orders'))
        assert ledger.prepare_ledger()
        try:
            writer.execute(text("UPDATE orders SET price=109 WHERE id='o00000'"))
            writer.commit()
        except OperationalError as error:
            assert isolation == 'REPEATABLE READ' and error.orig.pgcode == '40001'
            writer.rollback()
    assert RecoveryStore(ledger.state).operation_snapshot({})['ledger_hash'] == cold(ledger)


def test_committed_edit_between_proof_and_locked_validation_is_detected(ledger):
    assert ledger.prepare_ledger()
    snapshot = ledger.operation_snapshot({})
    with ledger.engine.begin() as db:
        db.execute(text("UPDATE orders SET price=103 WHERE id='o00000'"))
    with ledger.engine.begin() as db:
        ledger._lock_checkpoint_proof(db, snapshot)
        final = ledger.operation_snapshot({}, db, checked_snapshot=snapshot)
    assert final['ledger_hash'] != snapshot['ledger_hash']
    assert final['ledger_hash'] == cold(ledger)


def test_rejection_on_last_page_and_late_contradiction_block_verification(ledger, monkeypatch):
    monkeypatch.setattr(checkpoint, 'REJECTION_PAGE_SIZE', 2)
    with ledger.engine.begin() as db:
        db.execute(text("UPDATE orders SET exchange_order_id=NULL WHERE last_status='OrderFailure'"))
        db.execute(text("""INSERT INTO submission_attempts(order_id, state, context)
                        SELECT id, 'rejected', '{}' FROM orders WHERE last_status='OrderFailure'"""))
    assert ledger.prepare_ledger()
    pages = []

    def capture(_db, _cursor, sql, *_):
        if 'rejected_page' in sql:
            pages.append(sql)

    event.listen(ledger.engine, 'before_cursor_execute', capture)
    try:
        snapshot = ledger.operation_snapshot({})
        assert snapshot['mode'] == 'verified_checkpoint'
        assert len(pages) == 5
        with ledger.engine.begin() as db:
            ledger._lock_checkpoint_proof(db, snapshot)
            assert ledger.operation_snapshot({}, db, checked_snapshot=snapshot)['mode'] == 'verified_checkpoint'
        assert len(pages) == 5
        with ledger.engine.begin() as db:
            db.execute(text("UPDATE orders SET exchange_order_id='late' WHERE id='o00011'"))
        with ledger.engine.begin() as db:
            ledger._lock_checkpoint_proof(db, snapshot)
            assert ledger.operation_snapshot({}, db, checked_snapshot=snapshot).get('mode') != 'verified_checkpoint'
        assert len(pages) == 10
    finally:
        event.remove(ledger.engine, 'before_cursor_execute', capture)


def test_restoring_stale_cache_records_cannot_hide_an_edit(ledger):
    assert ledger.prepare_ledger()
    with ledger.engine.begin() as db:
        db.exec_driver_sql("CREATE TEMP TABLE old_cache ON COMMIT DROP AS SELECT * FROM recovery_ledger_ranges WHERE ledger='orders'")
        db.exec_driver_sql("UPDATE orders SET price=110 WHERE id='o00003'")
        db.exec_driver_sql("INSERT INTO recovery_ledger_ranges SELECT * FROM old_cache")
    assert RecoveryStore(ledger.state).operation_snapshot({})['ledger_hash'] == cold(ledger)


def test_bootstrap_rejects_broken_change_capture_but_supports_pre_migration_schema(ledger):
    from hummingbot.model.db_migration.postgres.runner import RANGE_TABLES, PostgreSQLBootstrapError, validate_schema

    with ledger.engine.begin() as db:
        db.exec_driver_sql('ALTER TABLE orders DISABLE TRIGGER invalidate_recovery_range')
        with pytest.raises(PostgreSQLBootstrapError, match='incomplete recovery range invalidation'):
            validate_schema(db)
        for name in RANGE_TABLES:
            db.exec_driver_sql(f'DROP TRIGGER invalidate_recovery_range ON {name}')
        db.exec_driver_sql('DROP TABLE recovery_ledger_ranges')
        db.exec_driver_sql('DROP FUNCTION invalidate_recovery_range()')
        validate_schema(db)
    assert ledger.prepare_ledger()
    assert ledger.operation_snapshot({})['ledger_hash'] == cold(ledger)


@pytest.mark.parametrize('change', ['DROP COLUMN seal', 'DROP CONSTRAINT recovery_ledger_ranges_pkey',
                                    'ENABLE ROW LEVEL SECURITY'])
def test_bootstrap_rejects_unusable_proof_table(ledger, change):
    from hummingbot.model.db_migration.postgres.runner import PostgreSQLBootstrapError, validate_schema

    with ledger.engine.begin() as db:
        db.exec_driver_sql(f'ALTER TABLE recovery_ledger_ranges {change}')
        with pytest.raises(PostgreSQLBootstrapError, match='incompatible recovery range'):
            validate_schema(db)


def test_dml_only_recovery_can_build_and_invalidate_proofs(ledger):
    with ledger.engine.begin() as db:
        db.exec_driver_sql("""
            DO $$ BEGIN CREATE ROLE hbot_test_dml; EXCEPTION WHEN duplicate_object THEN NULL; END $$;
            GRANT USAGE ON SCHEMA public TO hbot_test_dml;
            GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO hbot_test_dml;
        """)

    def runtime_role(db):
        db.exec_driver_sql('SET LOCAL ROLE hbot_test_dml')

    event.listen(ledger.engine, 'begin', runtime_role)
    try:
        assert ledger.prepare_ledger()
        with ledger.engine.begin() as db:
            assert db.scalar(text("SELECT count(*) FROM recovery_ledger_ranges WHERE ledger='orders'")) == 1
            db.exec_driver_sql("UPDATE orders SET price=111 WHERE id='o00003'")
            assert db.scalar(text("SELECT count(*) FROM recovery_ledger_ranges WHERE ledger='orders'")) == 0
        assert ledger.prepare_ledger()
        assert ledger.operation_snapshot({})['ledger_hash'] == cold(ledger)
    finally:
        event.remove(ledger.engine, 'begin', runtime_role)
