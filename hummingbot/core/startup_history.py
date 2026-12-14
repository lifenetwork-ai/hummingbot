"""A scoped executor-history read that can overlap a managed strategy handoff."""
import asyncio
import logging
import time
from contextvars import copy_context
from threading import Event

STARTUP_HISTORY_READ_SECONDS = 20


class StartupHistoryRead:
    def __init__(self, recorder, identities):
        self.recorder = recorder
        self.identities = tuple(identities)
        self.task = asyncio.create_task(self._read())

    async def _read(self):
        cancelled = Event()

        def read_history():
            # The cold executor import loads several native modules before any history I/O.
            from sqlalchemy.exc import DBAPIError

            from hummingbot.model.db_migration.postgres.errors import retryable_statement_timeout
            from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator

            read = ExecutorOrchestrator.read_startup_performance
            if getattr(self.recorder, 'durable_position_checkpoints', False) is not True:
                return read(self.recorder, self.identities, cancelled=cancelled)
            deadline = time.monotonic() + STARTUP_HISTORY_READ_SECONDS
            try:
                return read(self.recorder, self.identities, cancelled=cancelled, compact=True, deadline=deadline)
            except DBAPIError as error:
                if cancelled.is_set():
                    raise asyncio.CancelledError from None
                if not retryable_statement_timeout(error) or time.monotonic() >= deadline:
                    raise
            # The failed read returned its connection and discarded its totals.
            # Re-read the same scope without the blocking aggregate and sort.
            logging.getLogger(__name__).warning(
                'Executor history compaction timed out; retrying with a streaming read',
                extra={'event': 'startup_history_stream_retry', 'reason_code': 'statement_timeout', 'scope': 'startup'})
            return read(self.recorder, self.identities, cancelled=cancelled, deadline=deadline)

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
