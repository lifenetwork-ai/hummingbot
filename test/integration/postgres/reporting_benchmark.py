"""Opt-in PostgreSQL trace. Run via scripts/test_postgres.py with HBOT_PERFORMANCE_REPORT."""
import asyncio
import json
import math
import time
from collections import defaultdict
from contextlib import ExitStack
from functools import wraps
from test.integration.postgres.test_ownership import owned as owned_fixture
from test.integration.postgres.test_performance import report
from test.integration.postgres.test_publication_payload import large_status
from test.integration.postgres.test_reporting_outbox import fields
from test.integration.postgres.test_service_availability import (
    publication_owner as publication_owner_fixture,
    stop_publication as stop_publication_fixture,
)
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import event, text

from hummingbot.cli.service import ServiceHost
from hummingbot.client.config.runtime_config import RuntimeSettings
from hummingbot.model import reporting_outbox

owned = owned_fixture
publication_owner = publication_owner_fixture
stop_publication = stop_publication_fixture
TURNS = 24


def stats(series):
    data = sorted(series)
    return dict(n=len(data), maximum=round(data[-1], 4), **{
        f'p{p}': round(data[math.ceil(len(data) * p / 100) - 1], 4) for p in (50, 95, 99)})


def test_worker_pause(owned):
    store = owned.store
    store.reporting_mode = 'outbox'
    baseline = time.monotonic()
    for i in range(2):
        assert store.publish(**fields(owned, time.time() - .1, str(10 + i)))
        if i == 0:
            # Suspend just the consumer for a full delivery interval.
            time.sleep(60)
    before = time.monotonic()
    result = reporting_outbox.drain(store)
    assert result['pending'] == 0 and result['delivered'] == 2
    with owned.engine.connect() as db:
        assert db.scalar(text('SELECT cash_balance FROM daily_balance_snapshots')) == 11
    report('pause', dict(seconds=before - baseline, delivered=result['delivered'], catch_up_ms=1000 * (time.monotonic() - before)))


@pytest.mark.parametrize('run', [1, 2, 3])
@pytest.mark.parametrize('profile', ['idle', 'normal', 'blocked', 'catch_up'])
def test_publication_trace(owned, profile, run):
    # Fixed half-second input spacing, delivered without waiting for the market.
    modes = ['legacy', 'split', 'outbox']
    for mode in modes[run - 1:] + modes[:run - 1]:
        trace(owned, mode, profile, run)


def trace(owned, mode, profile, run):
    host = ServiceHost(RuntimeSettings.from_environment({'DATABASE_URL': 'postgresql://unused/test'}),
                       asyncio.Event(), MagicMock())
    host.owner = owned.owner
    store = host.owner.store
    host.reporting_mode = store.reporting_mode = mode
    status = dict(running=True, phase='running', engine=dict(strategy_running=True, uptime=-1))
    if profile != 'idle':
        status.update(large_status())
        status.update(fields(owned, time.time() - .5)['status'])
    host.snapshot = lambda **kwargs: status
    host.running, host.phase = True, 'running'
    host.revision = 'probe'
    engine = owned.engine
    samples = defaultdict(list)
    begin = time.perf_counter
    writes = []
    started = {}

    def before(conn, *_):
        if conn is not observer:
            started[conn] = begin()

    def after(conn, cursor, statement, *_):
        if conn is observer:
            return
        samples['sql_ms'].append(1000 * (begin() - started.pop(conn)))
        if statement.startswith(('UPDATE', 'INSERT', 'WITH')):
            writes.append(max(cursor.rowcount, 0))

    def measure(label, fn, *args, **kwargs):
        t = begin()
        value = fn(*args, **kwargs)
        samples[label].append(1000 * (begin() - t))
        return value

    def state(db):
        return db.execute(text('SELECT xmin::text, pg_current_wal_insert_lsn()::text, pg_column_size(status) FROM bot_state')).one()

    # The normal observer creates a new, detached frame on every turn.
    original = status.get('mm_liquidity')

    def prepare():
        return host._prepare_status_publication(1)[0]

    async def turn(step):
        start = begin()
        wake = asyncio.get_running_loop().create_future()
        asyncio.get_running_loop().call_soon(wake.set_result, None)
        if original:
            original['_coverage_history']['spot'] = [step]
            host.mm_liquidity_state = status['mm_liquidity'] = mm_liquidity.copy_liquidity_checkpoint(original)
        result = measure('capture_ms', prepare)
        await wake
        samples['loop_delay_ms'].append(1000 * (begin() - start))
        return result

    def meter(label, fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            return measure(label, fn, *args, **kwargs)
        return wrapped

    from hummingbot.core import mm_liquidity
    from hummingbot.model import bot_state_store

    with engine.connect() as observer, ExitStack() as probes:
        # Warm up imports, the publication statement and pooled socket first.
        warm = prepare()
        warm['save_balances'] = False
        assert host._write_status_publication(warm)
        if warm.get('_display'):
            assert store.publish_display(warm['_display'])
            host._last_display = (warm['_display']['identity'], time.monotonic())
        store.read(publication=True)
        old, lsn, _ = state(observer)
        skipped = 0
        deferred = 0
        changed = 0
        for obj, attr, metric in ((engine, 'connect', 'checkout_ms'), (engine.dialect, 'do_commit', 'commit_ms'),
                                  (mm_liquidity, 'copy_liquidity_checkpoint', 'copy_ms'),
                                  (bot_state_store, '_serialize_checkpoint', 'encode_ms')):
            probes.enter_context(patch.object(obj, attr, meter(metric, getattr(obj, attr))))
        cpu = time.process_time()
        event.listen(engine, 'before_cursor_execute', before)
        event.listen(engine, 'after_cursor_execute', after)
        try:
            for step in range(TURNS):
                status['engine'] = dict(strategy_running=True, uptime=step)
                if host._last_display:
                    host._last_display = (host._last_display[0], time.monotonic() - (1. if step % 2 == 0 else .5))
                payload = owned.loop.run_until_complete(turn(step))
                payload['save_balances'] = step == 0 and profile != 'idle'
                assert measure('control_ms', host._write_status_publication, payload)
                frame = payload.get('_display')
                if frame:
                    host._last_display = (frame['identity'], time.monotonic())
                    if profile == 'catch_up' and step < TURNS // 2:
                        skipped += 1
                    else:
                        locked = profile == 'blocked' and step == 2
                        if locked:
                            observer.execute(text('LOCK bot_display_snapshots IN ACCESS EXCLUSIVE MODE'))
                        try:
                            ok = measure('lock_ms' if locked else 'display_ms', store.publish_display, frame)
                        finally:
                            if locked:
                                observer.rollback()
                        assert ok != locked
                        deferred += not ok
                if mode == 'outbox' and (step % 10 == 0 and profile != 'catch_up' or step == TURNS - 1):
                    measure('outbox_ms', reporting_outbox.drain, store)
                current = measure('read_ms', store.read, publication=True)
                samples['age_ms'].append(1000 * float(current['heartbeat_age_s']))
                xid, _, size = state(observer)
                changed += int(xid != old)
                old = xid
            elapsed = time.process_time() - cpu
        finally:
            event.remove(engine, 'before_cursor_execute', before)
            event.remove(engine, 'after_cursor_execute', after)
        wal = observer.scalar(text('SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(), CAST(:lsn AS pg_lsn))'), dict(lsn=lsn))
        if profile == 'blocked' and mode != 'legacy':
            assert deferred == 1
        assert mode == 'legacy' or changed == 0
        plan = observer.scalar(text("""EXPLAIN (FORMAT JSON)
            SELECT event_key FROM reporting_outbox WHERE bot_id='hummingbot'
                AND completed_at IS NULL AND due_at <= now() ORDER BY due_at,event_key LIMIT 32
        """))
        report(f'{profile}-{run}-{mode}', dict(plan=plan, authority_updates=changed, wal_bytes=int(wal), cpu_ms=round(1000 * elapsed, 2),
                                               row_bytes=size, dml_rowcount=sum(writes), queries=len(samples['sql_ms']), skipped=skipped,
                                               deferred=deferred, input_bytes=len(json.dumps(status)),
                                               **{k: stats(v) for k, v in samples.items()}))


@pytest.mark.parametrize('mode', ['legacy', 'split', 'outbox'])
def test_stop_receipt(stop_publication, mode):
    from hummingbot.model.admin_store import AdminStore

    store, owner, status, receipt = stop_publication
    store.reporting_mode = mode
    started = time.perf_counter()
    assert store.publish(owner_uuid=owner.owner_uuid, owner_generation=owner.generation,
                         status=status, version=receipt['effective_version'])
    assert AdminStore(store).command_by_id(receipt['id'])['status'] == 'succeeded'
    report(f'stop-{mode}', dict(receipt_readback_ms=1000 * (time.perf_counter() - started)))
