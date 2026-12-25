"""Disposable PostgreSQL range proofs for stopped recovery workers.

Never infer completeness from the cache. Enumerate the physical relation in
the reader's snapshot and require a valid proof for every range, including
holes. A missing proof makes the ordinary ledger reader authoritative.
"""
import hashlib
import logging
import time
from functools import lru_cache

from sqlalchemy import text

from hummingbot.model.db_migration.postgres.io_deadline import bootstrap_io_budget
from hummingbot.model.db_migration.postgres.runner import RANGE_SCRIPT, RANGE_TABLES, SCRIPTS

PAGES = 1024  # Also encoded in the invalidation trigger in migration 032.
GROUP_SIZE = 4
LOGGER = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _trigger_body():
    return (SCRIPTS / RANGE_SCRIPT).read_text(encoding='utf-8').split('$ranges$')[1]


def _manifest(db, minimum, tables):
    # Bind each proof to physical storage, column definitions and uninterrupted
    # invalidation. Re-enabling a disabled trigger changes its catalog xmin.
    rows = db.execute(text("""
        SELECT c.relname, pg_relation_size(c.oid) / current_setting('block_size')::bigint,
               c.oid, c.relfilenode, t.oid, t.xmin::text, f.xmin::text,
               pg_snapshot_xmax(pg_current_snapshot())::text::bigint >> 32,
               ARRAY(SELECT a.xmin::text FROM pg_attribute a
                     WHERE a.attrelid=c.oid AND a.attnum>0 ORDER BY a.attnum)
        FROM pg_class c JOIN pg_trigger t ON t.tgrelid=c.oid JOIN pg_proc f ON f.oid=t.tgfoid
        WHERE c.relnamespace='public'::regnamespace AND c.relname=ANY(:tables)
          AND c.oid=to_regclass(c.relname) AND c.relkind='r' AND NOT c.relhassubclass AND NOT c.relrowsecurity
          AND t.tgname='invalidate_recovery_range' AND t.tgtype=29 AND t.tgenabled='A'
          AND t.tgqual IS NULL AND t.tgnargs=0 AND t.tgattr=''::int2vector
          AND f.oid=to_regprocedure('public.invalidate_recovery_range()')
          AND f.provolatile='v' AND f.prosrc=:body
          AND EXISTS (SELECT 1 FROM pg_class r WHERE r.oid=to_regclass('public.recovery_ledger_ranges')
                      AND r.relkind='r' AND NOT r.relrowsecurity AND NOT r.relhassubclass)
    """), {'tables': list(tables), 'body': _trigger_body()})
    return {name: (max(1, (pages + PAGES - 1) // PAGES), repr((name, PAGES, stamp)).encode())
            for name, pages, *stamp in rows if pages >= minimum}


def _seal(stamp, number, count, digest, xid):
    # Restoring a previously valid cache row after an edit creates a new
    # tuple. Bind its checksum to the original publishing transaction too.
    return hashlib.sha256(stamp + number.to_bytes(8, 'big') + count.to_bytes(8, 'big')
                          + digest + xid.to_bytes(4, 'big')).digest()


def _read(db, manifest):
    proofs = {name: {} for name in manifest}
    if not manifest:
        return proofs
    rows = db.execute(text("""
        SELECT ledger, range_no, row_count, digest, seal, xmin::text::bigint FROM public.recovery_ledger_ranges
        WHERE ledger=ANY(:names) AND row_count>=0 AND octet_length(digest)=32
    """), {'names': list(manifest)})
    for name, number, count, digest, seal, xid in rows:
        size, stamp = manifest[name]
        if 0 <= number < size and seal is not None and _seal(stamp, number, count, bytes(digest), xid) == bytes(seal):
            proofs[name][number] = (count, bytes(digest))
    return proofs


def complete(db, minimum):
    manifest = _manifest(db, minimum, RANGE_TABLES)
    return {name: tuple(proofs[i] for i in range(len(proofs)))
            for name, proofs in _read(db, manifest).items() if len(proofs) == manifest[name][0]}


def _publish(db, table, stamp, numbers):
    # Materialize the TID slice before sorting by the original primary key.
    # Otherwise ORDER BY + LIMIT can walk the entire primary index per slice.
    # Aggregate fixed-size row hashes on the server in the same ledger-v1 order.
    name = table.name
    keys = ', '.join(db.dialect.identifier_preparer.quote(c.name) for c in table.primary_key)
    statement = text(f"""
        WITH part AS MATERIALIZED (
            SELECT {keys}, sha256(record_send(src)) AS row_hash FROM public.{name} src
            WHERE ctid >= CAST(:lo AS tid) AND ctid < CAST(:hi AS tid)
        )
        SELECT count(*), sha256(coalesce(string_agg(row_hash, ''::bytea ORDER BY {keys}), ''::bytea)),
               pg_current_xact_id()::xid::text::bigint
        FROM part
    """)
    values = []
    for number in numbers:
        count, digest, xid = db.execute(statement, {'lo': f'({number * PAGES},0)', 'hi': f'({(number + 1) * PAGES},0)'}).one()
        digest = bytes(digest)
        values.append(dict(name=name, number=number, count=count, digest=digest, seal=_seal(stamp, number, count, digest, xid)))
    db.execute(text("""
        INSERT INTO public.recovery_ledger_ranges (ledger, range_no, row_count, digest, seal)
        VALUES (:name, :number, :count, :digest, :seal)
        ON CONFLICT (ledger, range_no) DO UPDATE
        SET row_count=excluded.row_count, digest=excluded.digest, seal=excluded.seal
    """), values)


def prepare(engine, models, minimum, *, seconds=30) -> bool | None:
    """Return True when complete, None after durable progress, False on a stale manifest."""
    deadline = time.monotonic() + seconds
    progressed = False
    with engine.connect() as db:
        manifest = _manifest(db, minimum, RANGE_TABLES)
        saved = _read(db, manifest)
    for model in models:
        name = model.__tablename__
        if name not in manifest:
            continue
        size, stamp = manifest[name]
        missing = [i for i in range(size) if i not in saved[name]]
        started = time.monotonic()
        for offset in range(0, len(missing), GROUP_SIZE):
            if progressed and time.monotonic() >= deadline:
                return None
            group = missing[offset:offset + GROUP_SIZE]
            # Lock BEFORE taking the read snapshot. A concurrent editor either
            # commits first, prevents publication, or invalidates it on write.
            try:
                with engine.begin() as db, bootstrap_io_budget(db, time.monotonic() + 12):
                    db.exec_driver_sql(f'LOCK TABLE public.{name} IN SHARE MODE NOWAIT')
                    if _manifest(db, minimum, [name]).get(name) != (size, stamp):
                        return False
                    db.exec_driver_sql("SET LOCAL statement_timeout = '10s'")
                    _publish(db, model.__table__, stamp, group)
                progressed = True
            except Exception:
                LOGGER.warning("Recovery proof group interrupted for %s at ranges %s", name, group,
                               extra={'event': 'recovery_range_group_interrupted', 'ledger_table': name,
                                      'ledger_range': group[0], 'elapsed_ms': round(1000 * (time.monotonic() - started))})
                raise
        if missing:
            LOGGER.info("Recovery proved %d of %d ranges for %s", len(missing), size, name,
                        extra={'event': 'recovery_ranges_prepared', 'ledger_table': name,
                               'elapsed_ms': round(1000 * (time.monotonic() - started))})
    return True
