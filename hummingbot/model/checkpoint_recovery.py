"""Clean, reviewed financial baselines and streamed recovery fingerprints.

No repair is inferred from a matching quantity alone. Unsettled or unanchored
ledgers retain the existing complete-history recovery path.
"""
import hashlib
import logging
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass

from sqlalchemy import and_, exists, func, or_, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from hummingbot.model import recovery_ranges
from hummingbot.model.admin_access import AdminAuditEvent
from hummingbot.model.admin_command import AdminCommand
from hummingbot.model.db_migration.postgres.errors import lost_database_reply, retryable_statement_timeout
from hummingbot.model.db_migration.postgres.io_deadline import bootstrap_io_budget
from hummingbot.model.market_state import MarketState
from hummingbot.model.order import Order
from hummingbot.model.order_status import OrderStatus
from hummingbot.model.runtime_journal import (
    RuntimeCheckpoint,
    RuntimeJournal,
    SubmissionAttempt,
    binding_hash,
    environment_identity,
    financial_hash,
    unsettled_attempt_state,
)
from hummingbot.model.trade_fill import TradeFill

# Each cursor FETCH has its own statement timeout. Wide ledger rows can
# spend most of that time in PostgreSQL's JSON conversion and hashing.
BATCH_SIZE = 4096
REJECTION_PAGE_SIZE = 4096
MODE = 'verified_checkpoint'
LEDGER_MODELS = (Order, OrderStatus, TradeFill, RuntimeJournal, SubmissionAttempt, MarketState)
CHECKPOINT_READ_SECONDS = 75


def fill_identity():
    return and_(RuntimeJournal.kind == 'fill', RuntimeJournal.order_id == TradeFill.order_id,
                RuntimeJournal.payload['market'].as_string() == TradeFill.market,
                RuntimeJournal.payload['exchange_trade_id'].as_string() == TradeFill.exchange_trade_id)


@contextmanager
def _recovery_read_budget(connection):
    # Only the read-only checkpoint proof gets this budget. A failed SQL read rolls
    # back to the savepoint with the original setting and the caller's locks.
    with bootstrap_io_budget(connection, time.monotonic() + CHECKPOINT_READ_SECONDS), connection.begin_nested():
        timeout = connection.exec_driver_sql('SHOW statement_timeout').scalar_one()
        connection.exec_driver_sql("SET LOCAL statement_timeout = '10s'")
        yield
        connection.execute(select(func.set_config('statement_timeout', timeout, True)))


def ledger_hash(connection):
    with _recovery_read_budget(connection):
        return _stream_ledger_hash(connection)


@dataclass(frozen=True)
class _LedgerRead:
    """In-process evidence from a single REPEATABLE READ snapshot."""
    xmin: int
    relations: tuple
    counts: tuple
    digest: str
    durable: dict


def _ledger_snapshot(connection, *, locked=False):
    # Include the physical relations and catalog column versions. A rewrite,
    # TRUNCATE or metadata-only ALTER must invalidate the shortcut too.
    rows = connection.execute(text("""
        SELECT pg_snapshot_xmin(pg_current_snapshot())::text,
               pg_snapshot_xmax(pg_current_snapshot())::text,
               c.oid, c.relfilenode, c.relname,
               array_agg(a.xmin::text ORDER BY a.attnum)
        FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0
        WHERE c.oid = ANY(CAST(:tables AS regclass[])) AND c.relkind = 'r'
          AND NOT c.relhassubclass AND NOT c.relrowsecurity
          AND (NOT :locked OR EXISTS (
              SELECT 1 FROM pg_locks l WHERE l.pid = pg_backend_pid() AND l.granted
                AND l.locktype = 'relation' AND l.relation = c.oid AND l.mode = 'ShareLock'))
        GROUP BY c.oid ORDER BY c.oid
    """), {'tables': [model.__tablename__ for model in LEDGER_MODELS], 'locked': locked}).all()
    if len(rows) != len(LEDGER_MODELS):
        return None
    return int(rows[0][0]), int(rows[0][1]), tuple(row[2:] for row in rows)


def _unchanged_ledger(connection, checked):
    previous = checked.get('_ledger_read')
    if not isinstance(previous, _LedgerRead) or previous.digest != checked['ledger_hash']:
        return False
    try:
        with connection.begin_nested():
            return _check_versions(connection, previous)
    except DBAPIError as error:
        # A whole-table aggregate may hit its statement limit on large
        # histories. Roll back only this optimization and use paged hashing.
        if not retryable_statement_timeout(error):
            raise
        return False


def _check_versions(connection, previous):
    current = _ledger_snapshot(connection, locked=True)
    if current is None:
        return False
    xmin, xmax, relations = current
    # Every INSERT or UPDATE becoming visible since the original snapshot
    # has an inserting transaction at or above its oldest in-flight XID.
    # Compare tuple XIDs only within one 32-bit epoch. A long-lived writer
    # may force a full rehash even if it ultimately touched another table.
    if (relations != previous.relations or xmin < previous.xmin or xmax >> 32 != previous.xmin >> 32):
        return False
    floor = previous.xmin & 0xffffffff
    durable = recovery_ranges.complete(connection, MIN_CACHE_PAGES) if previous.durable else {}
    for model, count in zip(LEDGER_MODELS, previous.counts, strict=True):
        name = model.__tablename__
        if name in previous.durable:
            if durable.get(name) != previous.durable[name]:
                return False
            continue
        table = connection.dialect.identifier_preparer.format_table(model.__table__)
        size, recent = connection.execute(text(
            f'SELECT count(*), bool_or(xmin::text::bigint >= :floor) FROM {table}'), {'floor': floor}).one()
        # With no new visible versions, equal cardinality also rules out DELETE.
        if recent or size != count:
            return False
    return True


# Fixed heap ranges keep the cost of an old edit local. PostgreSQL 14 can
# read a TID range directly, including rows whose client IDs are not monotonic.
_RANGE_PAGES = recovery_ranges.PAGES
MIN_CACHE_PAGES = _RANGE_PAGES


@dataclass(frozen=True)
class _RangeProof:
    xmin: int
    count: int
    digest: bytes

    def unchanged(self, xmin, xmax, count, latest):
        # PostgreSQL tuple XIDs have 32 bits. Never compare across a wrap.
        return (self.xmin <= xmin and self.xmin >> 32 == xmax >> 32
                and self.count == count and latest < (self.xmin & 0xffffffff))


def _range_hash(connection, table, number, count):
    # record_send includes the type, length and binary value of every field,
    # including nulls. Avoid rebuilding wide submission contexts as JSON.
    name = connection.dialect.identifier_preparer.format_table(table)
    statement = select(func.sha256(func.record_send(table.table_valued()))).select_from(table).where(
        text(f"{name}.ctid >= CAST(:lo AS tid) AND {name}.ctid < CAST(:hi AS tid)")
    ).order_by(*table.primary_key.columns)
    # One bounded result avoids DECLARE/FETCH/CLOSE on every small heap range.
    # The extra hash detects a changed census even outside repeatable read.
    if count <= BATCH_SIZE:
        statement = statement.limit(count + 1)
    else:
        statement = statement.execution_options(yield_per=BATCH_SIZE)
    params = {'lo': f'({number * _RANGE_PAGES},0)', 'hi': f'({(number + 1) * _RANGE_PAGES},0)'}
    result = hashlib.sha256()
    rows_hashed = 0
    try:
        with connection.execute(statement, params) as rows:
            for batch in rows.scalars().partitions(BATCH_SIZE):
                result.update(b''.join(batch))
                rows_hashed += len(batch)
    except DBAPIError as error:
        statement_timeout = retryable_statement_timeout(error)
        if statement_timeout or lost_database_reply(error):
            logging.getLogger(__name__).warning(
                'Recovery ledger read interrupted table=%s range=%s rows_hashed=%s fetch_size=%s',
                table.name, number, rows_hashed, BATCH_SIZE,
                extra={'event': 'recovery_ledger_read_interrupted', 'ledger_table': table.name,
                       'ledger_range': number, 'rows_hashed': rows_hashed, 'fetch_size': BATCH_SIZE,
                       'reason_code': 'statement_timeout' if statement_timeout else 'database_reply_lost'})
        raise
    return rows_hashed, result.digest()


def _stream_ledger_hash(connection, *, counts=None, witness=None, cache=None, durable=None):
    """Hash all visible ranges, reusing only complete, proven unchanged reads."""
    started = time.monotonic()
    hashed = reused = 0
    result = hashlib.sha256(b'ledger-ranges-v1')
    reusable = cache is not None and witness is not None
    if reusable:
        xmin, xmax, relations = witness
        if cache.get('relations') != relations:
            cache.clear()
            cache['relations'] = relations
    for model in LEDGER_MODELS:
        table = model.__table__
        name = connection.dialect.identifier_preparer.format_table(table)
        result.update(table.name.encode() + b'\n')
        if durable and table.name in durable:
            size = 0
            for number, (count, digest) in enumerate(durable[table.name]):
                if count:
                    result.update(number.to_bytes(8, 'big') + digest)
                    size += count
            if not size:
                result.update(bytes(8) + hashlib.sha256().digest())
            reused += size
            counts.append(size)
            continue
        # Probe heap headers only. Any newly visible tuple has an XID at
        # least as new as the original snapshot's oldest open transaction.
        # With no such tuple, equal cardinality also excludes deletion.
        # A tid's first coordinate is the heap block number. Neither the
        # payload nor its TOAST data is needed for this per-range census.
        ranges = connection.execute(text(f"""
            SELECT (ctid::text::point)[0]::bigint / :pages, count(*), max(xmin::text::bigint)
            FROM {name} GROUP BY 1 ORDER BY 1
        """), {'pages': _RANGE_PAGES}).all()
        previous = cache.setdefault(table.name, {}) if reusable else {}
        current = {}
        size = 0
        for number, count, latest in ranges or [(0, 0, 0)]:
            saved = previous.get(number)
            if saved is not None and saved.unchanged(xmin, xmax, count, latest):
                digest = saved.digest
                reused += count
            else:
                actual, digest = _range_hash(connection, table, number, count)
                if actual != count:
                    from hummingbot.core.recovery import RecoveryBlocked
                    raise RecoveryBlocked('recovery_state_changed')
                hashed += actual
            if reusable:
                # A lost connection leaves only complete ranges for a retry.
                previous[number] = current[number] = _RangeProof(xmin, count, digest)
            result.update(number.to_bytes(8, 'big') + digest)
            size += count
        if reusable:
            # Prune vanished ranges only after the entire table was verified.
            cache[table.name] = current
        if counts is not None:
            counts.append(size)
    elapsed_ms = round(1000 * (time.monotonic() - started))
    logging.getLogger(__name__).info(
        'Recovery ledger fingerprint computed rows_hashed=%s rows_reused=%s elapsed_ms=%s', hashed, reused, elapsed_ms,
        extra={'event': 'recovery_ledger_read_completed', 'rows_hashed': hashed, 'rows_reused': reused,
               'elapsed_ms': elapsed_ms})
    return result.hexdigest()


def reviewed_anchor(connection, state, checkpoint):
    payload = checkpoint.payload or {}
    anchor = payload.get('recovery_anchor')
    if isinstance(anchor, dict):
        row = connection.execute(select(AdminCommand).where(AdminCommand.bot_id == state['bot_id'],
                                                            AdminCommand.id == anchor.get('operation_id'), AdminCommand.action == 'recovery_reset',
                                                            AdminCommand.status == 'succeeded')).mappings().first()
        if (row and (row['result'] or {}).get('stage') == 'recovered'
                and (row['result'].get('verification') or {}).get('verified') is True
                and (row['result'].get('verification') or {}).get('scope') in (MODE, 'bounded_complete_local_history_and_dedicated_account')
                and (row['result'].get('verification') or {}).get('recovery_anchor') == anchor
                and type(anchor.get('journal_watermark')) is int and 0 <= anchor['journal_watermark'] <= checkpoint.watermark
                and type(anchor.get('prefix_unjournaled_fills')) is int and anchor['prefix_unjournaled_fills'] >= 0
                and type(anchor.get('verified_at_ms')) is int):
            return dict(anchor)
        return None
    proof = payload.get('proof_sha256')
    if checkpoint.watermark < 0 or payload.get('baseline') != 'reviewed_legacy_maintenance' or not isinstance(proof, str) or not re.fullmatch('[a-f0-9]{64}', proof):
        return None
    row = connection.execute(select(AdminAuditEvent).where(AdminAuditEvent.bot_id == state['bot_id'],
                                                           AdminAuditEvent.event_key == 'legacy-baseline:' + proof, AdminAuditEvent.action == 'runtime_baseline_bound',
                                                           AdminAuditEvent.target_id == state['config_file_path'], AdminAuditEvent.outcome == 'succeeded')).mappings().first()
    details = row['details'] if row else {}
    if (not row or row['actor_role'] != 'admin' or row['actor_kind'] != 'maintenance'
            or details.get('proof_sha256') != proof or details.get('rehearsal') is not False
            or type(details.get('verified_fills')) is not int or details['verified_fills'] < 0):
        return None
    # This legacy cutover explicitly marked its journal-free prefix applied.
    # A different prefix size cannot be silently inferred from an audit count.
    return dict(audit_id=row['id'], verified_at_ms=int(row['created_at'].timestamp() * 1000),
                journal_watermark=0, prefix_unjournaled_fills=details['verified_fills'], venue_heads=None)


def _contradictory_rejection(connection):
    """A rejection must have a failed local order, no exchange ID and no fills.

    Page on the (state, order_id) index. Correlated scalar probes keep work
    bounded per page even when a venue has rejected a large part of history.
    """
    after = None
    while True:
        ids = select(SubmissionAttempt.order_id).where(SubmissionAttempt.state == 'rejected')
        if after is not None:
            ids = ids.where(SubmissionAttempt.order_id > after)
        page = ids.order_by(SubmissionAttempt.order_id).limit(REJECTION_PAGE_SIZE).cte('rejected_page')
        failed = select(Order.id).where(
            Order.id == page.c.order_id, Order.creation_pending.is_(False),
            Order.last_status == 'OrderFailure', Order.exchange_order_id.is_(None)).correlate(page).scalar_subquery()
        fill = select(TradeFill.order_id).where(
            TradeFill.order_id == page.c.order_id).limit(1).correlate(page).scalar_subquery()
        count, after, invalid = connection.execute(select(
            func.count(), func.max(page.c.order_id), func.bool_or(or_(failed.is_(None), fill.is_not(None)))
        ).select_from(page)).one()
        if invalid or count < REJECTION_PAGE_SIZE:
            return bool(invalid)


def snapshot(connection, state, positions, bindings, *, uncertain_ids=(), checked_snapshot=None):
    if state.get('config_type') != 'mm-session' or not state.get('config_file_path'):
        return None
    with _recovery_read_budget(connection):
        return _snapshot(connection, state, positions, bindings, uncertain_ids, checked_snapshot)


def _snapshot(connection, state, positions, bindings, uncertain_ids, checked_snapshot):
    with Session(bind=connection) as session:
        checkpoint = session.get(RuntimeCheckpoint, state['config_file_path'])
        if (checkpoint is None or checkpoint.financial_hash != financial_hash(session)
                or checkpoint.bindings_hash != binding_hash(session, state['bot_id'])
                or (checkpoint.payload or {}).get('environment') != environment_identity()):
            return None
        current = sorted((r['connector'], r['environment'], r['account_id']) for r in bindings if r['state'] == 'active')
        previous = sorted((r['connector'], r['environment'], r['account_id']) for r in checkpoint.payload.get('bindings', []))
        if current != previous or not current:
            return None
        anchor = reviewed_anchor(connection, state, checkpoint)
        if anchor is None:
            return None
        uncertain = []
        if uncertain_ids:
            from hummingbot.model.recovery_uncertain import candidates
            uncertain = candidates(connection, state, bindings, checkpoint.payload, anchor, uncertain_ids)
            terminal_orders, excluded = [], uncertain_ids
        else:
            from hummingbot.model.recovery_terminal import candidates
            terminal_orders = candidates(connection, state, bindings, checkpoint.payload)
            if terminal_orders is None:
                return None
            prepared_ids = [row['id'] for row in terminal_orders if row.get('attempt_state') == 'prepared']
            if connection.scalar(select(exists().where(Order.creation_pending.is_(True), Order.id.notin_(prepared_ids)))):
                return None
            excluded = [row['id'] for row in terminal_orders]
        if connection.scalar(select(exists().where(
                SubmissionAttempt.order_id.notin_(excluded), unsettled_attempt_state()))):
            return None
        from hummingbot.model.recovery_pending_fills import candidates as pending_candidates
        pending = pending_candidates(connection, state, positions, bindings, checkpoint, anchor, defer_application=bool(uncertain))
        if pending is None:
            return None
        # Each new snapshot checks all tuple versions, including Reset.
        # The final write still rechecks the ledger under SHARE locks.
        options = connection.get_execution_options()
        repeatable = options.get('isolation_level') == 'REPEATABLE READ'
        witness = _ledger_snapshot(connection) if repeatable else None
        counts = []
        digest = None
        durable = {}
        if checked_snapshot is not None and anchor == checked_snapshot['checkpoint']['anchor']:
            # The caller reads under REPEATABLE READ or keeps the ledger
            # tables locked until finalization. The same full digest and
            # anchor prove both fill coverage queries would give the same counts.
            if not repeatable and _unchanged_ledger(connection, checked_snapshot):
                digest = checked_snapshot['ledger_hash']
        else:
            checked_snapshot = None
        if digest is None:
            if witness and _RANGE_PAGES == recovery_ranges.PAGES:
                durable = recovery_ranges.complete(connection, MIN_CACHE_PAGES)
            digest = _stream_ledger_hash(connection, counts=counts, witness=witness,
                                         cache=options.get('recovery_ledger_cache'), durable=durable)
        if checked_snapshot is not None and digest == checked_snapshot['ledger_hash']:
            unjournaled = checked_snapshot['checkpoint']['prefix_unjournaled_fills']
            expected = checked_snapshot['checkpoint']['expected_fills']
        else:
            # Only an identical verified ledger also proves the rejection checks.
            if _contradictory_rejection(connection):
                return None
            # Count each native fill with no matching journal entry and each
            # unmatched journal entry using the complete trade identity.
            journaled = exists(select(1).select_from(RuntimeJournal).where(fill_identity()).correlate(TradeFill))
            unjournaled = connection.scalar(select(func.count()).select_from(TradeFill).where(~journaled))
            if unjournaled != anchor['prefix_unjournaled_fills']:
                return None
            work = and_(RuntimeJournal.kind == 'fill', RuntimeJournal.id > anchor['journal_watermark'])
            expected, covered = connection.execute(select(func.count(), func.count(TradeFill.order_id))
                                                   .select_from(RuntimeJournal).outerjoin(TradeFill, fill_identity())
                                                   .where(work)).one()
            if expected != covered:
                return None
        value = dict(financial_hash=checkpoint.financial_hash, bindings_hash=checkpoint.bindings_hash,
                     watermark=checkpoint.watermark, payload=checkpoint.payload, anchor=anchor,
                     expected_fills=expected, prefix_unjournaled_fills=unjournaled)
    result = dict(mode=MODE, state=state, positions=positions, bindings=bindings, orders=[], fills=[], truncated=False,
                  checkpoint=value, ledger_hash=digest, terminal_orders=terminal_orders)
    if witness:
        result['_ledger_read'] = _LedgerRead(witness[0], witness[2], tuple(counts), result['ledger_hash'], durable)
    if len(uncertain) == 1:
        result['uncertain_order'] = uncertain[0]  # Preserve existing single-order receipts and fingerprints.
    elif uncertain:
        result['uncertain_orders'] = uncertain
    if pending[0]:
        result['pending_fill_transfers'], result['pending_fill_plan'] = pending
    return result
