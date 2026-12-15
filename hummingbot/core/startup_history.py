"""A scoped executor-history read that can overlap a managed strategy handoff."""
import asyncio
import logging
import time
from contextvars import copy_context
from threading import Event

STARTUP_HISTORY_READ_SECONDS = 20
STREAM_HISTORY_READ_SECONDS = 30
HISTORY_PAGE_SIZE = 4000


def set_history_timeout(connection, deadline):
    # Leave time for the server cancellation reply and cursor cleanup.
    statement_ms = min(12000, int((deadline - time.monotonic() - .25) * 1000))
    if statement_ms <= 0:
        raise TimeoutError('Executor history read budget expired.')
    connection.exec_driver_sql(f"SET LOCAL statement_timeout = '{statement_ms}ms'")


class StartupHistoryRead:
    def __init__(self, recorder, identities):
        self.recorder = recorder
        self.identities = tuple(identities)
        self.task = asyncio.create_task(self._read())

    async def _read(self):
        cancelled = Event()

        def read_history():
            # The cold executor import loads several native modules before any history I/O.
            from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeout

            from hummingbot.model.db_migration.postgres.errors import (
                retryable_postgres_error,
                retryable_statement_timeout,
            )
            from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator

            read = ExecutorOrchestrator.read_startup_performance
            if getattr(self.recorder, 'durable_position_checkpoints', False) is not True:
                return read(self.recorder, self.identities, cancelled=cancelled)
            # Every attempt starts from a fresh transaction and an empty accumulator.
            # A rollback or an ambiguous checkpoint commit is safe to re-read: the
            # pending changes and the derived totals always commit together.
            budgets = (STARTUP_HISTORY_READ_SECONDS, STREAM_HISTORY_READ_SECONDS, STREAM_HISTORY_READ_SECONDS)
            for attempt, seconds in enumerate(budgets):
                if cancelled.is_set():
                    raise asyncio.CancelledError()
                started = time.monotonic()
                try:
                    return read(self.recorder, self.identities, cancelled=cancelled, compact=attempt == 0,
                                deadline=started + seconds)
                except (DBAPIError, PoolTimeout, TimeoutError) as error:
                    if cancelled.is_set():
                        raise asyncio.CancelledError from None
                    if isinstance(error, DBAPIError) and not retryable_postgres_error(error):
                        raise
                    retry = attempt + 1 < len(budgets)
                    cause = getattr(error, 'orig', error)
                    reason = 'statement_timeout' if retryable_statement_timeout(error) else 'history_read_failed'
                    logging.getLogger(__name__).warning(
                        'Executor history read failed: attempt=%d mode=%s retry=%s', attempt + 1,
                        'compact' if attempt == 0 else 'stream', retry, extra={
                            'event': 'startup_history_stream_retry' if retry else 'startup_history_exhausted',
                            'scope': 'startup', 'reason_code': reason, 'error_type': type(cause).__name__,
                            'sqlstate': getattr(cause, 'pgcode', None),
                            'elapsed_ms': round((time.monotonic() - started) * 1000)})
                    if not retry:
                        raise
                    if cancelled.wait(.2 * (attempt + 1)):
                        raise asyncio.CancelledError from None

        job = asyncio.get_running_loop().run_in_executor(None, copy_context().run, read_history)
        try:
            return await asyncio.shield(job)
        except asyncio.CancelledError:
            # Drain the worker during Stop/SIGTERM, including any open history cursor.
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
