"""Durable, rate-limited daily observations. No trading or exchange effects."""
import hashlib
import json

from sqlalchemy import text
from sqlalchemy.exc import DataError, IntegrityError, OperationalError

from hummingbot.core.reporting import current_accounts
from hummingbot.model.admin_reporting import save_daily_balances
from hummingbot.model.db_migration.postgres.connection import connect_for_optional_observation

MAX_PENDING = 1440
MAX_ATTEMPTS = 6
BATCH_SIZE = 32
FIELDS = ('currency', 'observed_at', 'connector', 'source', 'cash_balance', 'available_cash', 'equity', 'available_equity')


def _begin(db):
    db.exec_driver_sql("SET LOCAL lock_timeout='50ms'; SET LOCAL statement_timeout='500ms'")


def _identity(bot, payload):
    value = json.dumps([bot, payload], sort_keys=True, separators=(',', ':'), allow_nan=False, default=str)
    return hashlib.sha256(value.encode()).hexdigest()


def enqueue(db, bot, status, accepted):
    """The row itself is the immutable sample and the pending delivery."""
    accounts = []
    for account in current_accounts(status.get('reporting') or {}):
        balances = [{key: balance.get(key) for key in FIELDS} for balance in account['balances']
                    if 0 <= accepted.timestamp() - float(balance['observed_at']) <= 60]
        if balances:
            accounts.append(dict(account_id=account['account_id'], environment=account['environment'],
                                 identity_verified=True, balances=balances))
    if not accounts:
        return True
    payload = dict(kind='balance_sample_due', version=1, accounts=accounts,
                   zone=status.get('reporting_timezone', 'Asia/Ho_Chi_Minh'))
    encoded = json.dumps(payload, default=str, allow_nan=False)
    if len(encoded.encode()) > 1024 * 1024:
        raise ValueError('Daily sample exceeds limit')
    key = _identity(bot, payload)
    # One producer per owner. Serialize admission across owner turnover too.
    if not db.scalar(text("SELECT pg_try_advisory_xact_lock(18320, 3301)")):
        return False
    return bool(db.scalar(text("""
        WITH accepted AS (
            INSERT INTO public.reporting_outbox (event_key,bot_id,source_at,payload)
            SELECT :key,:bot,:accepted,CAST(:payload AS jsonb)
            WHERE NOT EXISTS (SELECT 1 FROM public.reporting_outbox
                              WHERE bot_id=:bot AND completed_at IS NULL OFFSET :capacity)
            ON CONFLICT DO NOTHING RETURNING true)
        SELECT EXISTS (SELECT FROM accepted) OR
               EXISTS (SELECT FROM public.reporting_outbox WHERE bot_id=:bot AND event_key=:key)
    """), dict(key=key, bot=bot, accepted=accepted, payload=encoded, capacity=MAX_PENDING - 1)))


def accept(store, *, owner_uuid, owner_generation, version, status):
    """Accept only a current observation. A rejected final fence rolls it all back."""
    from hummingbot.model.bot_state_store import _publication_session_matches

    with connect_for_optional_observation(store.engine) as db, db.begin():
        _begin(db)
        accepted = db.scalar(text("SELECT clock_timestamp()"))
        if not enqueue(db, store.bot_id, status, accepted):
            db.rollback()
            return False
        row = db.execute(text("""
            SELECT CASE WHEN jsonb_typeof(mm_session)='object' THEN mm_session - 'catalogue' ELSE mm_session END AS session FROM public.bot_state
            WHERE bot_id=:bot AND owner_uuid=:owner AND owner_generation=:generation
              AND control_version=:version AND acknowledged_version=:version
            FOR SHARE SKIP LOCKED
        """), dict(bot=store.bot_id, owner=owner_uuid, generation=owner_generation, version=version)).first()
        if row is None or not _publication_session_matches(status.get('mm_session'), row.session):
            db.rollback()
            return False
        return True


def _validate(row):
    payload = row.payload
    if (not isinstance(payload, dict) or payload.get('version') != 1 or payload.get('kind') != 'balance_sample_due'
            or _identity(row.bot_id, payload) != row.event_key):
        raise ValueError('Invalid reporting event')
    return payload


def retry(store, key):
    """Requeue one repaired sample with its original identity and scope."""
    with connect_for_optional_observation(store.engine) as db, db.begin():
        _begin(db)
        row = db.execute(text("""
            SELECT event_key,bot_id,payload FROM public.reporting_outbox
            WHERE bot_id=:bot AND event_key=:key AND due_at IS NULL AND completed_at IS NULL
            FOR UPDATE SKIP LOCKED
        """), dict(bot=store.bot_id, key=key)).first()
        if row is None:
            return False
        try:
            _validate(row)
        except ValueError:
            return False
        db.execute(text("""UPDATE public.reporting_outbox SET attempts=0, due_at=clock_timestamp(), error_code=NULL
                           WHERE event_key=:key"""), dict(key=key))
        return True


def _deliver(db, row):
    payload = _validate(row)
    save_daily_balances(db, payload['accounts'], payload['zone'], accepted_at=row.source_at)
    db.execute(text("""UPDATE public.reporting_outbox SET completed_at=clock_timestamp(), error_code=NULL
                       WHERE event_key=:key"""), dict(key=row.event_key))


def drain(store):
    """Process at most one bounded batch per turn. Failed claims remain visible."""
    with connect_for_optional_observation(store.engine) as db, db.begin():
        _begin(db)
        rows = db.execute(text("""
            SELECT event_key,bot_id,source_at,payload,attempts FROM public.reporting_outbox
            WHERE bot_id=:bot AND completed_at IS NULL AND due_at <= clock_timestamp()
            ORDER BY due_at,event_key LIMIT :size FOR UPDATE SKIP LOCKED
        """), dict(bot=store.bot_id, size=BATCH_SIZE)).all()
        delivered = 0
        for row in rows:
            try:
                with db.begin_nested():
                    _deliver(db, row)
                delivered += 1
            except (ValueError, TypeError, KeyError, OverflowError, DataError, IntegrityError, OperationalError) as error:
                if isinstance(error, OperationalError) and (
                        error.connection_invalidated or getattr(error.orig, 'pgcode', None) not in ('55P03', '57014')):
                    raise
                invalid = not isinstance(error, OperationalError)
                retry = not invalid and row.attempts + 1 < MAX_ATTEMPTS
                db.execute(text("""
                    UPDATE public.reporting_outbox SET attempts=attempts+1, error_code=:code,
                        due_at=CASE WHEN :retry THEN clock_timestamp()+:delay*interval '1 second' END
                    WHERE event_key=:key
                """), dict(code='invalid_sample' if invalid else 'projection_busy', retry=retry,
                           delay=2 ** min(row.attempts, MAX_ATTEMPTS), key=row.event_key))
                if not invalid:
                    break  # Avoid multiplying a table lock wait by batch size.
        # Accepted samples expire for production after one minute. A week
        # retains deduplication through retries. The daily upsert is monotonic.
        db.execute(text("""
            DELETE FROM public.reporting_outbox WHERE event_key IN (
                SELECT event_key FROM public.reporting_outbox WHERE bot_id=:bot AND
                completed_at < clock_timestamp()-interval '7 days'
                ORDER BY completed_at LIMIT :size FOR UPDATE SKIP LOCKED)
        """), dict(bot=store.bot_id, size=BATCH_SIZE))
        stats = db.execute(text("""
            SELECT count(*) AS pending, count(*) FILTER (WHERE due_at IS NULL) AS failed,
                count(*) FILTER (WHERE attempts>0) AS retrying,
                coalesce(extract(epoch from clock_timestamp()-min(source_at)),0) AS oldest
            FROM public.reporting_outbox WHERE bot_id=:bot AND completed_at IS NULL
        """), dict(bot=store.bot_id)).mappings().one()
        return dict(stats, delivered=delivered)
