"""PostgreSQL startup performance. Only the canonical executor rows can rebuild a baseline."""
import asyncio
import hashlib
import json
import logging
import time
from contextlib import closing
from decimal import Decimal

from sqlalchemy import text

from hummingbot.core.startup_history import HISTORY_PAGE_SIZE, set_history_timeout
from hummingbot.model.db_migration.postgres.io_deadline import bootstrap_io_budget
from hummingbot.strategy_v2.models.executors import CloseType

_LOG = logging.getLogger(__name__)


def _digest(controller, values):
    # v1 checkpoints rounded each addition. Rebuild them once from canonical rows.
    data = json.dumps([2, controller, values], sort_keys=True, allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def _encode(controller, totals):
    values = {}
    if totals is not None:
        pnl, volume, counts = totals
        values = dict(pnl=str(pnl), volume=str(volume), counts={str(key.value): n for key, n in counts.items()})
    return json.dumps(dict(values, digest=_digest(controller, values)))


def _decode(controller, payload):
    # Empty scope and a missing checkpoint have different meanings.
    values = dict(payload)
    if values.pop('digest') != _digest(controller, values):
        raise ValueError('Invalid executor history checkpoint')
    if values:
        pnl, volume = Decimal(values['pnl']), Decimal(values['volume'])
        counts = {CloseType(int(key)): n for key, n in values['counts'].items()}
        if not pnl.is_finite() or not volume.is_finite() or any(type(n) is not int or n <= 0 for n in counts.values()):
            raise ValueError('Invalid executor history totals')
        return [pnl, volume, counts]


def _read(db, recorder, identities, reduce_rows, cancelled, compact, deadline):
    # Prevent a concurrent TRUNCATE crossing the snapshot, without blocking normal writers.
    db.exec_driver_sql('LOCK TABLE public.executors IN ACCESS SHARE MODE')
    available = db.scalar(text("SELECT to_regclass('public.executor_history_checkpoints') IS NOT NULL"))
    totals, rebuild, incremental = {}, [], []
    if available:
        scopes = db.execute(text("""
            SELECT s.controller_id, c.payload,
                EXISTS (SELECT 1 FROM public.executor_history_changes d
                        WHERE d.controller_id=s.controller_id AND d.net_pnl_quote IS NULL) AS rebuild,
                EXISTS (SELECT 1 FROM public.executor_history_changes d
                        WHERE d.controller_id=s.controller_id) AS changed
            FROM unnest(CAST(:ids AS text[])) s(controller_id)
            LEFT JOIN public.executor_history_checkpoints c USING (controller_id)
        """), {'ids': identities})
        for key, payload, invalidated, changed in scopes:
            if payload is None or invalidated:
                rebuild.append(key)
                continue
            try:
                saved = _decode(key, payload)
            except (KeyError, TypeError, ValueError, ArithmeticError):
                rebuild.append(key)
                continue
            if saved is not None:
                totals[key] = saved
            if changed:
                incremental.append(key)
    else:
        # Previous, DML-only schemas have no change capture. Never trust a local cache.
        rebuild = identities

    if rebuild:
        with closing(recorder.iter_executor_performance(
                rebuild, compact=compact, deadline=deadline, connection=db)) as rows:
            reduce_rows(rows, totals)
    if incremental:
        with db.execute(text("""
            SELECT controller_id, close_type, net_pnl_quote, filled_amount_quote
            FROM public.executor_history_changes WHERE controller_id = ANY(:ids)
            ORDER BY controller_id, change_id
        """), {'ids': incremental}, execution_options={'yield_per': HISTORY_PAGE_SIZE}) as rows:
            reduce_rows(rows, totals)

    if cancelled.is_set():
        raise asyncio.CancelledError()
    changed = sorted(rebuild + incremental)
    if available and changed:
        # The checkpoint and consumption commit together. REPEATABLE READ leaves
        # changes committed after our snapshot visible to the next startup.
        db.execute(text("""
            INSERT INTO public.executor_history_checkpoints(controller_id, payload)
            VALUES (:id, CAST(:payload AS jsonb))
            ON CONFLICT (controller_id) DO UPDATE SET payload = excluded.payload
        """), [dict(id=key, payload=_encode(key, totals.get(key))) for key in changed])
        db.execute(text("DELETE FROM public.executor_history_changes WHERE controller_id = ANY(:ids)"), {'ids': changed})
    if cancelled.is_set():
        raise asyncio.CancelledError()
    if time.monotonic() >= deadline:
        raise TimeoutError('Executor history read budget expired.')
    return totals, len(rebuild), len(incremental)


def checkpointed_history(recorder, identities, reduce_rows, cancelled, compact, deadline):
    started = time.monotonic()
    engine = recorder.sql_manager.engine
    with engine.connect().execution_options(isolation_level='REPEATABLE READ') as db:
        with bootstrap_io_budget(db, deadline), db.begin():
            set_history_timeout(db, deadline)
            totals, rebuilt, advanced = _read(db, recorder, identities, reduce_rows, cancelled, compact, deadline)
    _LOG.info('Executor history ready: rebuilt=%d incremental=%d cached=%d', rebuilt, advanced,
              len(identities) - rebuilt - advanced, extra={
                  'event': 'startup_history_ready', 'scope': 'startup', 'elapsed_ms': round((time.monotonic() - started) * 1000)})
    # Preserve a stable snapshot when only some controllers needed rebuilding.
    return {key: totals[key] for key in identities if key in totals}
