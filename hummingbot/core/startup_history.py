"""A scoped executor-history read that can overlap a managed strategy handoff."""
import asyncio
import logging
import time
from contextvars import copy_context
from decimal import Context
from threading import Event

STARTUP_HISTORY_READ_SECONDS = 20
STREAM_HISTORY_READ_SECONDS = 30
HISTORY_PAGE_SIZE = 4000


def startup_history_scope(drawdown_scope, overrides):
    """Drawdown covers retained markets too. Otherwise read just the promoted controllers."""
    if drawdown_scope:
        return tuple(drawdown_scope)
    identities = tuple(config.get('id') for config in overrides or ())
    if (not identities or any(not isinstance(key, str) or not key.strip() for key in identities)
            or len(set(identities)) != len(identities)):
        raise ValueError('Managed startup requires unique, nonempty controller IDs')
    return identities


def history_arithmetic():
    # A binary64 value has at most 309 integer and 1074 fractional decimal
    # places. Allow another 19 digits for a bigint count of contributions.
    return Context(prec=1408)


def set_history_timeout(connection, deadline):
    # Leave time for the server cancellation reply and cursor cleanup.
    statement_ms = min(12000, int((deadline - time.monotonic() - .25) * 1000))
    if statement_ms <= 0:
        raise TimeoutError('Executor history read budget expired.')
    connection.exec_driver_sql(f"SET LOCAL statement_timeout = '{statement_ms}ms'")


async def _run_worker(read):
    cancelled = Event()
    job = asyncio.get_running_loop().run_in_executor(None, copy_context().run, read, cancelled)
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        # Drain the worker during Stop/SIGTERM, including any open database cursor.
        cancelled.set()
        while not job.done():
            try:
                await asyncio.shield(job)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        if job.done() and not job.cancelled():
            job.exception()
        raise


def _retry_read(cancelled, stage, read):
    from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeout

    from hummingbot.model.db_migration.postgres.errors import retryable_postgres_error, retryable_statement_timeout

    for attempt in range(3):
        if cancelled.is_set():
            raise asyncio.CancelledError()
        started = time.monotonic()
        try:
            return read(attempt, started)
        except (DBAPIError, PoolTimeout, TimeoutError) as error:
            if cancelled.is_set():
                raise asyncio.CancelledError from None
            if isinstance(error, DBAPIError) and not retryable_postgres_error(error):
                raise
            retry = attempt < 2
            cause = getattr(error, 'orig', error)
            reason = 'statement_timeout' if retryable_statement_timeout(error) else f'{stage}_read_failed'
            event = 'startup_history_stream_retry' if stage == 'history' else 'startup_positions_retry'
            logging.getLogger(__name__).warning(
                'Startup %s read failed: attempt=%d retry=%s', stage, attempt + 1, retry, extra={
                    'event': event if retry else f'startup_{stage}_exhausted',
                    'scope': 'startup', 'reason_code': reason, 'error_type': type(cause).__name__,
                    'sqlstate': getattr(cause, 'pgcode', None),
                    'elapsed_ms': round((time.monotonic() - started) * 1000)})
            if not retry:
                raise
            if cancelled.wait(.2 * (attempt + 1)):
                raise asyncio.CancelledError from None


async def read_startup_positions(recorder, identities, *, check_coverage=True):
    # Always read after handoff. Each retry owns a new snapshot and retains
    # the ordinary short PostgreSQL statement and I/O limits.
    def worker(cancelled):
        return _retry_read(cancelled, 'positions', lambda *_: recorder.read_startup_positions(
            identities, cancelled, check_coverage=check_coverage))

    return await _run_worker(worker)


class StartupHistoryRead:
    def __init__(self, recorder, identities):
        self.recorder = recorder
        self.identities = tuple(identities)
        self.task = asyncio.create_task(_run_worker(self._read))

    def _read(self, cancelled):
        # The cold executor import loads several native modules before any history I/O.
        from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator

        read = ExecutorOrchestrator.read_startup_performance
        if getattr(self.recorder, 'durable_position_checkpoints', False) is not True:
            return read(self.recorder, self.identities, cancelled=cancelled)

        def attempt_read(attempt, started):
            # Pending changes and derived totals commit together, so an ambiguous
            # checkpoint commit is safe to re-read with a fresh accumulator.
            seconds = STREAM_HISTORY_READ_SECONDS if attempt else STARTUP_HISTORY_READ_SECONDS
            return read(self.recorder, self.identities, cancelled=cancelled, compact=attempt == 0,
                        deadline=started + seconds)

        return _retry_read(cancelled, 'history', attempt_read)
