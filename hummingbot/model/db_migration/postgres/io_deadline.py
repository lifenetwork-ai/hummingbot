"""Bound libpq response waits without abandoning a worker or reusing its session.

Use Psycopg's documented wait callback, preserving synchronous DBAPI semantics.
On a callback exception Psycopg discards the physical session (green_panic);
closing it from the callback itself would re-enter the held connection lock.
"""
import logging
import math
import select
import time
from contextlib import contextmanager

from psycopg2 import OperationalError
from psycopg2.extensions import POLL_OK, POLL_READ, POLL_WRITE, connection, get_wait_callback, set_wait_callback
from psycopg2.extras import wait_select

from hummingbot.client.config.runtime_config import RuntimeConfigurationError
from hummingbot.core.engine_diagnostics import trace_runtime

RUNTIME_IO_SECONDS = 3.0
CONNECT_IO_SECONDS = 5.0


def _wait_for_socket(fd, state, timeout):
    # poll() accepts high-numbered descriptors and needs no extra kernel
    # descriptor for a single socket. Windows uses Winsock select().
    if hasattr(select, 'poll'):
        waiter = select.poll()
        waiter.register(fd, select.POLLIN if state == POLL_READ else select.POLLOUT)
        return bool(waiter.poll(math.ceil(timeout * 1000)))
    if state == POLL_READ:
        return bool(select.select([fd], [], [], timeout)[0])
    return bool(select.select([], [fd], [], timeout)[1])


def response_timeout(reason):
    message = 'PostgreSQL response deadline exceeded; session discarded.'
    logging.getLogger(__name__).warning('%s (%s)', message, reason,
                                        extra={'event': 'postgres_io_timeout', 'reason_code': reason})
    return DatabaseIOTimeout(message)


class DatabaseIOTimeout(OperationalError):
    """No SQL text, parameters, connection URL or credentials in the exception."""


class DeadlineConnection(connection):
    ownership_lock_observation = None

    def __init__(self, *args, **kwargs):
        self.io_timeout = CONNECT_IO_SECONDS
        self.io_deadline = None
        super().__init__(*args, **kwargs)
        self.io_timeout = RUNTIME_IO_SECONDS

    @trace_runtime('db.commit')
    def commit(self):
        # Cursor hooks exclude the COMMIT reply wait. Preserve its exact native
        # outcome (including ambiguous transport failure); observe no SQL/args.
        try:
            return super().commit()
        finally:
            self._finish_ownership_observation()

    def rollback(self):
        try:
            return super().rollback()
        finally:
            self._finish_ownership_observation()

    def close(self):
        try:
            return super().close()
        finally:
            self._finish_ownership_observation()

    def _finish_ownership_observation(self):
        observation = self.ownership_lock_observation
        if observation is not None:
            self.ownership_lock_observation = None
            observation.finished(self)


def bounded_wait(conn):
    if not isinstance(conn, DeadlineConnection):
        return wait_select(conn)
    deadline = time.monotonic() + conn.io_timeout
    if conn.io_deadline is not None:
        deadline = min(deadline, conn.io_deadline)
    while True:
        state = conn.poll()
        if state == POLL_OK:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            # The worker may have been descheduled since poll() requested a
            # read. Consume an already complete reply without another socket
            # wait. Partial replies and writes get no extra time.
            if state == POLL_READ and conn.poll() == POLL_OK:
                return
            raise response_timeout('poll_incomplete')
        try:
            if state not in (POLL_READ, POLL_WRITE):
                raise OperationalError('Unexpected PostgreSQL I/O polling state.')
            ready = _wait_for_socket(conn.fileno(), state, remaining)
        except InterruptedError:
            continue
        if not ready:
            raise response_timeout('socket_not_ready')


def install_io_deadline():
    previous = get_wait_callback()
    if previous not in (None, bounded_wait, wait_select):
        raise RuntimeConfigurationError('PostgreSQL wait callback is incompatible with bounded service I/O.')
    set_wait_callback(bounded_wait)


@contextmanager
def bootstrap_io_budget(connection, deadline):
    """Keep the existing total bootstrap budget instead of clipping DDL to 3s."""
    raw = connection.connection.driver_connection
    if not isinstance(raw, DeadlineConnection):
        yield
        return
    previous = raw.io_timeout, raw.io_deadline
    remaining = max(0, deadline - time.monotonic())
    raw.io_timeout = max(CONNECT_IO_SECONDS, remaining)
    # Finish before the runner's cancellation watchdog, including a lost reply
    # to COMMIT/ROLLBACK. The callback failure discards rather than reconnects.
    limit = deadline - min(.1, remaining * .05)
    raw.io_deadline = min(limit, previous[1]) if previous[1] is not None else limit
    try:
        yield
    finally:
        raw.io_timeout, raw.io_deadline = previous
