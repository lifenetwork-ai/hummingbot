"""Classify PostgreSQL failures for operations with a safe retry contract."""
from sqlalchemy.exc import DBAPIError, OperationalError

from hummingbot.model.db_migration.postgres.io_deadline import DatabaseIOTimeout


def retryable_statement_timeout(error):
    """Only an acknowledged server statement limit, never operator cancellation."""
    return (isinstance(error, DBAPIError) and not error.connection_invalidated
            and getattr(error.orig, 'pgcode', None) == '57014'
            and getattr(getattr(error.orig, 'diag', None), 'message_primary', None)
            == 'canceling statement due to statement timeout')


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


def retryable_postgres_error(error):
    if not isinstance(error, DBAPIError):
        return False
    sqlstate = getattr(error.orig, 'pgcode', None)
    if sqlstate == '57014':
        return retryable_statement_timeout(error)
    return lost_database_reply(error) or transient_database_connect_error(error) or sqlstate in ('55P03', '40001', '40P01')
