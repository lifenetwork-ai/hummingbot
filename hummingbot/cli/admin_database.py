"""Bound Admin DB work and reserve one slot for operations, one for heavy reads.

Only one operations job and one heavy job are submitted to the existing
two-thread executor at a time. A client
cancellation never frees capacity while its physical DB call is still running.
"""
import asyncio
import heapq
import itertools
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy.exc import DBAPIError, OperationalError, TimeoutError as PoolTimeout

from hummingbot.model.db_migration.postgres.io_deadline import DatabaseIOTimeout


def retryable_statement_timeout(error):
    """Only an acknowledged server statement limit, never cancel/discard/DDL."""
    return (isinstance(error, DBAPIError) and not error.connection_invalidated
            and getattr(error.orig, 'pgcode', None) == '57014'
            and getattr(getattr(error.orig, 'diag', None), 'message_primary', None)
            == 'canceling statement due to statement timeout')


class DatabaseBusy(RuntimeError):
    """Safe backpressure: callers may retry with their existing request identity."""


def lost_database_reply(error):
    return isinstance(error, DBAPIError) and (error.connection_invalidated or isinstance(error.orig, DatabaseIOTimeout))


def transient_database_connect_error(error):
    # psycopg2 may expose only libpq's message for a failed startup handshake.
    if not isinstance(error, OperationalError) or error.statement is not None:
        return False
    sqlstate = getattr(error.orig, 'pgcode', None)
    if sqlstate is not None:
        return sqlstate == '57P03'
    detail = str(error.orig).partition('\n')[0]
    if isinstance(error.orig, (ConnectionRefusedError, TimeoutError)):
        return True
    if not detail.startswith(('connection to server ', 'could not connect to server:')):
        return False
    fatal = detail.partition('FATAL:')[2].strip()
    return (': Connection refused' in detail or detail.endswith(': timeout expired')
            or fatal in ('the database system is starting up', 'the database system is in recovery mode'))


def retryable_database_error(error):
    """Recognize transient failures for reads and writes with a safe retry contract."""
    if isinstance(error, (PoolTimeout, DatabaseBusy)):
        return True
    if not isinstance(error, DBAPIError):
        return False
    sqlstate = getattr(error.orig, 'pgcode', None)
    if sqlstate == '57014':
        return retryable_statement_timeout(error)
    return lost_database_reply(error) or transient_database_connect_error(error) or sqlstate in ('55P03', '40001', '40P01')


class DatabaseWorkTiming:
    """One request's primary read, without retaining the call or its arguments."""

    def __init__(self):
        self.lock = threading.Lock()
        self.queued_at = self.started_at = self.finished_at = None
        self.was_rejected = False

    def queued(self):
        with self.lock:
            self.queued_at = time.monotonic()

    def started(self):
        with self.lock:
            self.started_at = time.monotonic()

    def finished(self):
        with self.lock:
            self.finished_at = time.monotonic()

    def rejected(self):
        with self.lock:
            self.was_rejected = True

    def mark(self, stage):
        try:
            getattr(self, stage)()
        except Exception:
            pass  # Optional telemetry cannot suppress or change a DB call.

    def snapshot(self):
        with self.lock:
            queued, started, finished = self.queued_at, self.started_at, self.finished_at
            rejected = self.was_rejected
            now = time.monotonic()
        phase = 'finished' if finished is not None else 'running' if started is not None else 'queued'
        return dict(database_phase='rejected' if rejected else phase if queued is not None else 'not_submitted',
                    queue_ms=max(0, (started if started is not None else now) - queued) * 1000 if queued is not None else 0,
                    worker_ms=max(0, (finished if finished is not None else now) - started) * 1000 if started is not None else None)


class AdminDatabaseExecutor:
    # Primary readers, operations polling and the ten-retry control burst overlap.
    # Bound the queue independently of the unchanged physical worker/DB limits.
    MAX_PENDING = 64
    MAX_REPORTS = 32
    # Reserve non-control admission even when history/report queues are full.
    MAX_HEAVY = MAX_REPORTS - 2
    WORKERS = 2

    def __init__(self):
        self.executor = ThreadPoolExecutor(max_workers=self.WORKERS, thread_name_prefix='admin-db')
        self.queue = []
        self.sequence = itertools.count()
        self.active = self.pending = self.reports = 0
        self.active_heavy = 0
        self.heavy_pending = 0
        self.closed = False

    def submit(self, call, *, control=False, heavy=False):
        if self.closed:
            raise RuntimeError('Admin database executor is closed')
        if control and heavy:
            raise ValueError('Controls must use the operations lane')
        if (self.pending >= self.MAX_PENDING or (not control and self.reports >= self.MAX_REPORTS)
                or (heavy and self.heavy_pending >= self.MAX_HEAVY)):
            raise DatabaseBusy('Admin database capacity is busy')
        loop = asyncio.get_running_loop()
        result = loop.create_future()
        self.pending += 1
        self.reports += not control
        self.heavy_pending += heavy
        heapq.heappush(self.queue, (0 if control else 2 if heavy else 1,
                                    next(self.sequence), result, call, control, heavy))
        self.dispatch(loop)
        return result

    def release(self, control, heavy):
        self.pending -= 1
        self.reports -= not control
        self.heavy_pending -= heavy

    def dispatch(self, loop):
        while not self.closed and self.active < self.WORKERS and self.queue:
            # At most 32 pending entries. Skip a busy lane without blocking the
            # other lane; controls still overtake queued operational reads.
            # Heavy FIFO progress is independent of an operations/control burst.
            deferred = []
            selected = None
            while self.queue:
                entry = heapq.heappop(self.queue)
                _, _, result, call, control, heavy = entry
                if result.cancelled():
                    self.release(control, heavy)
                    continue
                busy = (self.active_heavy >= 1 if heavy else
                        self.active - self.active_heavy >= max(1, self.WORKERS - 1))
                if busy:
                    deferred.append(entry)
                    continue
                selected = entry
                break
            for entry in deferred:
                heapq.heappush(self.queue, entry)
            if selected is None:
                break
            _, _, result, call, control, heavy = selected
            try:
                job = self.executor.submit(call)
            except Exception as error:
                self.release(control, heavy)
                result.set_exception(error)
                continue
            self.active += 1
            self.active_heavy += heavy
            job.add_done_callback(lambda finished, result=result, control=control, heavy=heavy:
                                  loop.call_soon_threadsafe(self.complete, loop, result, control, heavy, finished))

    def complete(self, loop, result, control, heavy, job):
        self.active -= 1
        self.active_heavy -= heavy
        self.release(control, heavy)
        if not result.done():
            if job.cancelled():
                result.cancel()
            elif job.exception() is not None:
                result.set_exception(job.exception())
            else:
                result.set_result(job.result())
        self.dispatch(loop)

    async def close(self):
        self.closed = True
        while self.queue:
            _, _, result, _, control, heavy = heapq.heappop(self.queue)
            result.cancel()
            self.release(control, heavy)
        await asyncio.to_thread(self.executor.shutdown, wait=True, cancel_futures=True)
