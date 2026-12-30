"""Small replayable SQL runner. No ORM DDL, semicolon splitting or file DB migrator."""
import hashlib
import logging
import threading
import time
from pathlib import Path
from typing import Optional

from sqlalchemy import Float, Numeric, Sequence, inspect, text
from sqlalchemy.engine import Connection, Engine

from hummingbot.model import get_declarative_base
from hummingbot.model.db_migration.postgres.connection import IDLE_SESSION_TIMEOUT_SECONDS
from hummingbot.model.db_migration.postgres.io_deadline import bootstrap_io_budget
from hummingbot.model.db_migration.postgres.locks import OWNER_KEY, OWNER_NAMESPACE

LOGGER = logging.getLogger(__name__)
SCRIPTS = Path(__file__).resolve().parent / "scripts"
RANGE_TABLES = frozenset(('orders', 'order_statuses', 'trade_fills', 'runtime_journal', 'submission_attempts', 'market_states'))
RANGE_TRIGGER = 'invalidate_recovery_range'
RANGE_SCRIPT = '032_recovery_ledger_ranges.sql'
MIGRATION_LOCK = 0x48424F544D494752  # HBOTMIGR; locks are scoped to the connected database
HISTORY_TABLE = "hbot_schema_migrations"
EXECUTOR_HISTORY_COLUMNS = {
    'executor_history_checkpoints': {
        'controller_id': ('text', True, ''), 'payload': ('jsonb', True, ''),
    },
    'executor_history_changes': {
        'controller_id': ('text', True, ''), 'change_id': ('bigint', True, 'a'),
        'close_type': ('integer', False, ''), 'net_pnl_quote': ('double precision', False, ''),
        'filled_amount_quote': ('double precision', False, ''),
    },
}
EXECUTOR_HISTORY_TABLES = set(EXECUTOR_HISTORY_COLUMNS)
EXECUTOR_HISTORY_SCRIPT = "029_executor_history_checkpoints.sql"
BOOTSTRAP_TIMEOUT = 180
LIQUIDITY_CHECKPOINT_MIGRATION = "025_create_bot_liquidity_checkpoints.sql"
LIQUIDITY_CHECKPOINT_TABLE = "bot_liquidity_checkpoints"
SESSION_CASH_BASELINES_MIGRATION = (
    "024_create_session_cash_baselines.sql",
    # SHA-256 of the packaged SQL script.
    "00f91aa224d2a0ae0732a75c91e18feaaea40dfeb5904920d45d9147531eb2d0",  # noqa: documentation
)
LEGACY_TABLES = (
    "Order", "OrderStatus", "TradeFill", "MarketState", "Executors", "Controllers", "Position",
    "FundingPayment", "InventoryCost", "MarketData", "RangePositionUpdate", "RangePositionCollectedFees", "Metadata",
)


class PostgreSQLBootstrapError(RuntimeError):
    """Safe diagnostics: never include driver messages, SQL parameters or the URL."""

    def __init__(self, message, *, retryable=False):
        super().__init__(message)
        self.retryable = retryable


def reject_legacy_schema(connection: Connection) -> None:
    names = set(inspect(connection).get_table_names(schema="public"))
    legacy = sorted(names.intersection(LEGACY_TABLES))
    if legacy:
        raise PostgreSQLBootstrapError(
            "Legacy PostgreSQL tables detected: " + ", ".join(legacy)
            + ". Stop legacy writers and perform the explicit canonical-name cutover before startup."
        )


def _type_matches(actual, expected, dialect) -> bool:
    expected = expected.dialect_impl(dialect)
    if hasattr(expected, "impl"):
        expected = expected.impl
    if isinstance(expected, Float):
        return isinstance(actual, Float) and not isinstance(actual, Numeric)
    return str(actual.compile(dialect=dialect)) == str(expected.compile(dialect=dialect))


def _validate_reporting(connection, tables, errors, *, required):
    """Allow an unmigrated predecessor, never a partially installed projection."""
    shared = dict(bot_id='text', owner_uuid='text', owner_generation='bigint', control_version='bigint',
                  revision='text?')
    stamp = 'timestamp with time zone'
    expected = {
        'bot_owner_pulses': dict(shared, observed_at=stamp, details='jsonb'),
        'bot_display_snapshots': dict(shared, session_id='text?', session_generation='bigint?', sequence='bigint',
                                      captured_at=stamp, payload_version='integer', display='jsonb', checkpoint='jsonb?'),
        'reporting_outbox': dict(event_key='text', bot_id='text', source_at=stamp, payload='jsonb', attempts='integer',
                                 due_at=f'{stamp}?', error_code='text?', completed_at=f'{stamp}?'),
    }
    if not tables.intersection(expected):
        if required:
            errors.append('missing reporting tables, apply 033_split_reporting.sql')
        elif HISTORY_TABLE in tables and connection.scalar(text("""
                SELECT 1 FROM public.hbot_schema_migrations WHERE name='033_split_reporting.sql'""")):
            errors.append('missing reporting tables')
        return
    actual = {name: {} for name in expected}
    for table, column, kind, required, primary in connection.execute(text("""
        SELECT c.relname, a.attname, format_type(a.atttypid,a.atttypmod), a.attnotnull,
               a.attnum = ANY(i.indkey)
        FROM pg_class c JOIN pg_attribute a ON a.attrelid=c.oid
        JOIN pg_index i ON i.indrelid=c.oid AND i.indisprimary AND i.indnkeyatts=1
        WHERE c.relnamespace='public'::regnamespace AND c.relname=ANY(:names)
          AND c.relkind='r' AND NOT c.relrowsecurity AND a.attnum>0 AND NOT a.attisdropped
    """), {'names': list(expected)}):
        if primary and column != ('event_key' if table == 'reporting_outbox' else 'bot_id'):
            errors.append('incompatible reporting primary key')
        actual[table][column] = kind if required else kind + '?'
    if actual != expected:
        errors.append('incompatible reporting tables')


def validate_schema(connection: Connection, *, allow_missing_liquidity_checkpoint=False, require_reporting=False) -> bool:
    """Read-only catalog validation; safe with a DML-only runtime role."""
    reject_legacy_schema(connection)
    inspector = inspect(connection)
    tables = set(inspector.get_table_names(schema="public"))
    metadata = get_declarative_base().metadata
    errors = []
    _validate_reporting(connection, tables, errors, required=require_reporting)
    for table in metadata.sorted_tables:
        if table.name not in tables:
            if allow_missing_liquidity_checkpoint and table.name == LIQUIDITY_CHECKPOINT_TABLE:
                continue
            errors.append(f"missing table public.{table.name}")
            continue
        actual_columns = {column["name"]: column for column in inspector.get_columns(table.name, schema="public")}
        for column in table.columns:
            actual = actual_columns.get(column.name)
            if actual is None:
                errors.append(f"missing column {table.name}.{column.name}")
                continue
            if actual["nullable"] != column.nullable or not _type_matches(actual["type"], column.type, connection.dialect):
                errors.append(f"type/nullability mismatch {table.name}.{column.name}")
            if isinstance(column.default, Sequence):
                expected_default = f"nextval('{column.default.name}'::regclass)"
                actual_default = (actual.get("default") or "").replace('"public".', "").replace("public.", "")
                if actual_default != expected_default:
                    errors.append(f"sequence default mismatch {table.name}.{column.name}")
                owned = connection.execute(text("SELECT pg_get_serial_sequence(:table, :column)"), {
                    "table": f"public.{table.name}", "column": column.name,
                }).scalar()
                if owned != f"public.{column.default.name}":
                    errors.append(f"sequence ownership mismatch {table.name}.{column.name}")
            elif column.server_default is not None:
                expected = str(column.server_default.arg)
                actual_default = actual.get("default") or ""
                if actual_default.removesuffix("::text").removesuffix("::jsonb") != expected:
                    errors.append(f"default mismatch {table.name}.{column.name}")
            elif actual.get("default") is not None or actual.get("identity"):
                errors.append(f"unexpected default/identity {table.name}.{column.name}")
        # Extra nullable/additive columns are compatible; extra required columns without a
        # default break this revision's inserts and must fail before trading.
        for name, column in actual_columns.items():
            if name not in table.columns and not column["nullable"] and not column.get("default") and not column.get("identity"):
                errors.append(f"incompatible required column {table.name}.{name}")
        pk = inspector.get_pk_constraint(table.name, schema="public")
        if pk.get("name") != table.primary_key.name or pk.get("constrained_columns") != [c.name for c in table.primary_key]:
            errors.append(f"primary key mismatch {table.name}")
        actual_indexes = {index["name"]: index for index in inspector.get_indexes(table.name, schema="public")}
        for index in table.indexes:
            actual = actual_indexes.get(index.name)
            options = actual.get("dialect_options", {}) if actual else {}
            if (not actual or actual.get("column_names") != [c.name for c in index.columns]
                    or bool(actual.get("unique")) != bool(index.unique)
                    or actual.get("expressions") or actual.get("column_sorting")
                    or options.get("postgresql_where") or options.get("postgresql_include")
                    or options.get("postgresql_using", "btree") != "btree"):
                errors.append(f"index mismatch {index.name}")
        actual_uniques = {item["name"]: item["column_names"] for item in inspector.get_unique_constraints(table.name, schema="public")}
        for constraint in table.constraints:
            if constraint.__class__.__name__ == "UniqueConstraint":
                if actual_uniques.get(constraint.name) != [c.name for c in constraint.columns]:
                    errors.append(f"unique constraint mismatch {constraint.name}")
        actual_fks = {fk["name"]: fk for fk in inspector.get_foreign_keys(table.name, schema="public")}
        for constraint in table.foreign_key_constraints:
            actual = actual_fks.get(constraint.name)
            if (not actual or actual["constrained_columns"] != [c.name for c in constraint.columns]
                    or actual["referred_table"] != constraint.referred_table.name
                    or actual["referred_schema"] not in (None, "public")
                    or actual["referred_columns"] != [element.column.name for element in constraint.elements]
                    or actual.get("options")):
                errors.append(f"foreign key mismatch {constraint.name}")
    invalid = connection.execute(text("""
        SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND NOT i.indisvalid
    """)).scalars().all()
    if invalid:
        errors.append("invalid indexes: " + ", ".join(invalid))
    unvalidated = connection.execute(text("""
        SELECT conname FROM pg_constraint c JOIN pg_namespace n ON n.oid = c.connamespace
        WHERE n.nspname = 'public' AND NOT convalidated
    """)).scalars().all()
    if unvalidated:
        errors.append("unvalidated constraints: " + ", ".join(unvalidated))
    triggers = connection.execute(text("""
        SELECT t.tgname, c.relname, t.tgtype, t.tgenabled,
               t.tgqual IS NULL AND t.tgnargs = 0 AND t.tgattr = ''::int2vector,
               t.tgfoid = to_regprocedure('public.capture_executor_history()'), p.prosrc,
               t.tgfoid = to_regprocedure('public.invalidate_recovery_range()') AND p.provolatile='v'
        FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_proc p ON p.oid = t.tgfoid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND NOT t.tgisinternal
    """)).all()
    # Old schemas remain readable during a rolling migration. Never use a
    # checkpoint with absent, disabled, filtered or substituted change capture.
    expected = {'capture_executor_history': 29, 'clear_executor_history': 32}  # AFTER I/U/D ROW, AFTER TRUNCATE
    installed = bool(tables & EXECUTOR_HISTORY_TABLES)
    if installed:
        columns = {table: {} for table in EXECUTOR_HISTORY_TABLES}
        for table, name, kind, required, identity in connection.execute(text("""
            SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull, a.attidentity
            FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
            WHERE c.relnamespace = 'public'::regnamespace AND c.relname = ANY(:tables)
                AND a.attnum > 0 AND NOT a.attisdropped
        """), {'tables': list(EXECUTOR_HISTORY_TABLES)}):
            columns[table][name] = (kind, required, identity)
        script = EXECUTOR_HISTORY_SCRIPT
        expected_columns = EXECUTOR_HISTORY_COLUMNS
        if 'executor_id' in columns['executor_history_changes']:
            script = '030_executor_history_pending.sql'
            expected_columns = {**expected_columns, 'executor_history_changes': {
                **expected_columns['executor_history_changes'], 'executor_id': ('text', False, '')}}
        body = (SCRIPTS / script).read_text(encoding='utf-8').split('$history$')[1]
        if columns != expected_columns:
            errors.append("incompatible executor history columns")
    ranges = 'recovery_ledger_ranges' in tables
    missing = set(RANGE_TABLES) if ranges else set()
    if ranges:
        range_body = (SCRIPTS / RANGE_SCRIPT).read_text(encoding='utf-8').split('$ranges$')[1]
        columns = {col['name']: (str(col['type']), col['nullable'])
                   for col in inspector.get_columns('recovery_ledger_ranges', schema='public')}
        key = inspector.get_pk_constraint('recovery_ledger_ranges', schema='public')
        # Row policies could hide a proof from the editor invalidating it.
        ordinary = connection.scalar(text("""
            SELECT relkind='r' AND NOT relrowsecurity AND NOT relhassubclass
            FROM pg_class WHERE oid='public.recovery_ledger_ranges'::regclass
        """))
        if (not ordinary or key['constrained_columns'] != ['ledger', 'range_no'] or columns != {
                'ledger': ('TEXT', False), 'range_no': ('BIGINT', False), 'row_count': ('BIGINT', True),
                'digest': ('BYTEA', True), 'seal': ('BYTEA', True)}):
            errors.append('incompatible recovery range table')
    for name, table, kind, enabled, unconditional, correct_function, source, range_function in triggers:
        if table in missing and name == RANGE_TRIGGER:
            if kind == 29 and enabled == 'A' and unconditional and range_function and source == range_body:
                missing.remove(table)
        elif installed and table == 'executors' and name in expected:
            if (kind == expected[name] and enabled in ('O', 'A') and unconditional and correct_function
                    and source == body):
                del expected[name]
        elif table in metadata.tables or table in EXECUTOR_HISTORY_TABLES or table == 'recovery_ledger_ranges':
            errors.append(f"unexpected trigger {table}.{name}")
    if missing:
        errors.append("incomplete recovery range invalidation")
    if installed and (expected or not EXECUTOR_HISTORY_TABLES <= tables):
        errors.append("incomplete executor history change capture")
    if "bot_state" in tables:
        checks = {item["name"]: item["sqltext"] for item in inspector.get_check_constraints("bot_state", schema="public")}
        expected = "desired_state = ANY (ARRAY['stopped'::text, 'running'::text])"
        if checks.get("chk_bot_state_desired_state") != expected:
            errors.append("check constraint mismatch chk_bot_state_desired_state")
    if errors:
        raise PostgreSQLBootstrapError("Incompatible PostgreSQL schema: " + "; ".join(errors))
    return LIQUIDITY_CHECKPOINT_TABLE in tables


def _pending_scripts(connection, manifest):
    """Read only: never create a history table while an old owner may be active."""
    exists = connection.execute(text("SELECT to_regclass('public.hbot_schema_migrations')")).scalar()
    applied = dict(connection.execute(text("SELECT name, sha256 FROM public.hbot_schema_migrations")).all()) if exists else {}
    pending = []
    for name, content, checksum in manifest:
        if name in applied:
            if applied[name] != checksum:
                raise PostgreSQLBootstrapError(f"PostgreSQL migration checksum mismatch: {name}; use a forward script.")
        else:
            pending.append((name, content, checksum))
    return pending


def _adopt_existing_migration(connection, name, checksum):
    # Migration 024 contains only table and index DDL. A restored compatible
    # schema can already contain both objects even if its history is absent.
    if (name, checksum) != SESSION_CASH_BASELINES_MIGRATION:
        return False
    existing = connection.execute(text("""
        SELECT to_regclass('public.session_cash_baselines') IS NOT NULL
            OR to_regclass('public.idx_daily_balance_snapshots_scope_day') IS NOT NULL
    """)).scalar_one()
    if existing:
        validate_schema(connection, allow_missing_liquidity_checkpoint=True)
    return existing


def migration_owner_available(engine):
    """Scheduling hint only; bootstrap must acquire its own physical lock again."""
    with engine.begin() as connection:
        return bool(connection.execute(text("SELECT pg_try_advisory_xact_lock(:namespace, :key)"),
                                       {"namespace": OWNER_NAMESPACE, "key": OWNER_KEY}).scalar_one())


def _migration_standby(connection, allow_standby, pending):
    if allow_standby:
        # The predecessor's inline reporting still works while migration 025
        # waits for ownership. Other missing or incompatible tables fail startup.
        validate_schema(connection, allow_missing_liquidity_checkpoint=any(
            name == LIQUIDITY_CHECKPOINT_MIGRATION for name, _, _ in pending))
        return False
    raise PostgreSQLBootstrapError(
        "PostgreSQL migrations are pending while a trading owner or migration is active; stop writers or use runtime standby.",
        retryable=True,
    )


def bootstrap_postgres(
    engine: Engine, *, auto_migrate: bool, scripts: Optional[Path] = None,
    lock_wait: float = 60, statement_timeout: float = 30, total_timeout: float = BOOTSTRAP_TIMEOUT,
    legacy_cutover: bool = False, allow_standby: bool = False, allow_missing_liquidity_checkpoint: bool = False,
    require_reporting: bool = False,
) -> bool:
    """Run a batch under one physical session lock, then always validate its schema.

    True means validated/complete. False means the schema can serve standby
    reads while SQL is pending. A standby engine must retry before acquiring
    trading ownership.
    A deadline watchdog cancels a running command even when a multi-statement file
    contains several statements individually shorter than statement_timeout.
    """
    deadline = time.monotonic() + total_timeout
    current_script = None
    if legacy_cutover and not auto_migrate:
        raise PostgreSQLBootstrapError("Explicit legacy cutover must execute migrations.")
    try:
        with engine.connect() as connection, bootstrap_io_budget(connection, deadline):
            raw = connection.connection

            def set_statement_budget(*, catalog=False):
                # The pooled session has a short runtime timeout. SET LOCAL
                # expires on every commit/rollback, including between catalog
                # inspection, history creation, individual scripts and validation.
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise PostgreSQLBootstrapError("PostgreSQL bootstrap deadline exceeded.", retryable=True)
                budget_ms = max(1, int(min(statement_timeout, remaining) * 1000))
                with raw.cursor() as cursor:
                    if catalog:
                        # Reflection alternates SQL with Python work. Bound
                        # pauses between catalog reads without changing the
                        # idle guard for writers or the next pool checkout.
                        idle_ms = min(budget_ms, IDLE_SESSION_TIMEOUT_SECONDS * 1000)
                        cursor.execute("SELECT set_config('statement_timeout', %s, true), "
                                       "set_config('idle_in_transaction_session_timeout', %s, true)",
                                       (str(budget_ms), str(idle_ms)))
                    else:
                        cursor.execute("SELECT set_config('statement_timeout', %s, true)", (str(budget_ms),))

            def inspect_manifest(manifest):
                set_statement_budget(catalog=True)
                if not legacy_cutover:
                    reject_legacy_schema(connection)
                pending = _pending_scripts(connection, manifest)
                # End the inspector's read transaction before driver-owned transactions.
                connection.rollback() if hasattr(connection, "rollback") else raw.rollback()
                return pending

            timer = threading.Timer(max(0, deadline - time.monotonic()), raw.cancel)
            timer.daemon = True
            locked = owner_locked = False
            timer.start()
            try:
                if auto_migrate:
                    paths = sorted((scripts or SCRIPTS).glob("*.sql"))
                    if not paths:
                        raise PostgreSQLBootstrapError("No packaged PostgreSQL SQL scripts found.")
                    if legacy_cutover:
                        paths.insert(0, SCRIPTS.parent / "manual_scripts" / "001_normalize_legacy_names.sql")
                    manifest = []
                    for path in paths:
                        content = path.read_text(encoding="utf-8")
                        manifest.append((path.name, content, hashlib.sha256(content.encode()).hexdigest()))
                    pending = inspect_manifest(manifest)
                    # An applied manifest never enters the DDL path.
                    if not pending:
                        set_statement_budget(catalog=True)
                        validate_schema(connection, require_reporting=require_reporting)
                        if time.monotonic() >= deadline:
                            raise PostgreSQLBootstrapError("PostgreSQL bootstrap deadline exceeded.", retryable=True)
                        return True
                    lock_deadline = min(deadline, time.monotonic() + lock_wait)
                    with raw.cursor() as cursor:
                        while True:
                            cursor.execute("SELECT pg_try_advisory_lock(%s)", (MIGRATION_LOCK,))
                            locked = cursor.fetchone()[0]
                            raw.commit()
                            if locked:
                                break
                            if allow_standby:
                                set_statement_budget(catalog=True)
                                return _migration_standby(connection, allow_standby, pending)
                            if time.monotonic() >= lock_deadline:
                                raise PostgreSQLBootstrapError("PostgreSQL migration lock deadline exceeded.", retryable=True)
                            time.sleep(min(0.1, max(0, lock_deadline - time.monotonic())))
                    # Another process may have completed a cutover while this one waited.
                    pending = inspect_manifest(manifest)
                    if pending:
                        with raw.cursor() as cursor:
                            cursor.execute("SELECT pg_try_advisory_lock(%s, %s)", (OWNER_NAMESPACE, OWNER_KEY))
                            owner_locked = cursor.fetchone()[0]
                        raw.commit()
                        set_statement_budget(catalog=not owner_locked)
                        if not owner_locked:
                            return _migration_standby(connection, allow_standby, pending)
                        # Exclude existing/future trading owners before ANY DDL.
                        with raw.cursor() as cursor:
                            cursor.execute("""CREATE TABLE IF NOT EXISTS public.hbot_schema_migrations (
                                name TEXT PRIMARY KEY, sha256 TEXT NOT NULL,
                                applied_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp())""")
                    for name, content, checksum in pending:
                        current_script = name
                        set_statement_budget()
                        with raw.cursor() as cursor:
                            cursor.execute("SET LOCAL search_path = public")
                            cursor.execute("SET LOCAL lock_timeout = '5s'")
                            adopted = _adopt_existing_migration(connection, name, checksum)
                            if not adopted:
                                cursor.execute(content)
                            cursor.execute("INSERT INTO public.hbot_schema_migrations(name, sha256) VALUES (%s, %s)",
                                           (name, checksum))
                        if not legacy_cutover:
                            raw.commit()
                        action = "Validated existing schema for" if adopted else "Staged" if legacy_cutover else "Applied"
                        LOGGER.info("%s PostgreSQL script %s sha256=%s", action, name, checksum)
                current_script = "schema validation"
                set_statement_budget(catalog=not legacy_cutover)
                schema_complete = validate_schema(
                    connection, require_reporting=require_reporting,
                    allow_missing_liquidity_checkpoint=allow_missing_liquidity_checkpoint and not auto_migrate)
                if time.monotonic() >= deadline:
                    raise PostgreSQLBootstrapError("PostgreSQL bootstrap deadline exceeded.", retryable=True)
                if legacy_cutover:
                    raw.commit()
                return schema_complete
            finally:
                timer.cancel()
                timer.join()
                # Clear an aborted transaction before unlocking. A broken physical session
                # is invalidated, so it cannot return to the pool retaining the advisory lock.
                try:
                    raw.rollback()
                    if owner_locked or locked:
                        with raw.cursor() as cursor:
                            if owner_locked:
                                cursor.execute("SELECT pg_advisory_unlock(%s, %s)", (OWNER_NAMESPACE, OWNER_KEY))
                            if locked:
                                cursor.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK,))
                        raw.commit()
                except Exception:
                    connection.invalidate()
    except PostgreSQLBootstrapError:
        raise
    except Exception as error:
        from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeout
        code = getattr(error, "pgcode", None) or getattr(getattr(error, "orig", None), "pgcode", None)
        retryable = ((code is not None and (code.startswith(('08', '53')) or code in ('57014', '57P01', '57P02', '57P03', '55P03', '40001', '40P01')))
                     or (code is None and isinstance(error, (OSError, TimeoutError, OperationalError, PoolTimeout))))
        location = f" in {current_script}" if current_script else ""
        raise PostgreSQLBootstrapError(
            f"PostgreSQL bootstrap failed{location} (SQLSTATE {code or 'unavailable'}).", retryable=retryable
        ) from None
