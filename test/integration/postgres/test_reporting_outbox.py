"""The sampling clock, not a delayed reporting worker, defines a daily observation."""
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from test.integration.postgres.test_ownership import owned as owned_fixture

import pytest
from sqlalchemy import event, text

from hummingbot.model import reporting_outbox as outbox

owned = owned_fixture


@pytest.fixture(autouse=True)
def acknowledge(owned):
    assert owned.store.publish(owner_uuid=owned.owner.owner_uuid, owner_generation=owned.owner.generation,
                               version=1, status=dict(running=True), save_balances=False)


def fields(ctx, observed, cash='17', zone='UTC'):
    return dict(owner_uuid=ctx.owner.owner_uuid, owner_generation=ctx.owner.generation, version=1,
                status=dict(reporting_timezone=zone, reporting=dict(active_connectors=['okx'],
                            active_account_bindings={'okx': dict(account_id='uid', environment='demo')},
                            accounts=[dict(identity_verified=True, account_id='uid', environment='demo',
                                           excluded='private', balances=[dict(currency='USDT', observed_at=observed,
                                                                              connector='okx', source='account', cash_balance=cash)])])))


def counts(ctx):
    with ctx.engine.connect() as db:
        return tuple(db.execute(text("""SELECT
            (SELECT COUNT(*) FROM reporting_outbox WHERE completed_at IS NULL),
            (SELECT COUNT(*) FROM reporting_outbox WHERE completed_at IS NOT NULL),
            (SELECT MAX(cash_balance) FROM daily_balance_snapshots)""")).one())


def test_atomic_outbox_replay_and_two_consumers(owned):
    data = fields(owned, time.time() - 2)
    assert outbox.accept(owned.store, **data)
    assert outbox.accept(owned.store, **data)
    assert counts(owned) == (1, 0, None)
    with owned.engine.connect() as db:
        assert 'private' not in str(db.scalar(text('SELECT payload FROM reporting_outbox')))

    def crash(db, cursor, statement, *_):
        if 'UPDATE public.reporting_outbox SET completed_at' in statement:
            raise RuntimeError('worker lost after projection')

    event.listen(owned.engine, 'before_cursor_execute', crash)
    try:
        with pytest.raises(RuntimeError, match='worker lost'):
            outbox.drain(owned.store)
    finally:
        event.remove(owned.engine, 'before_cursor_execute', crash)
    assert counts(owned) == (1, 0, None)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(outbox.drain, (owned.store, owned.store)))
    assert sum(result['delivered'] for result in results) == 1
    assert counts(owned) == (0, 1, 17)


def test_old_sample_and_wrong_owner_cannot_advance_projection(owned):
    bad = dict(fields(owned, time.time() - 1), owner_generation=999)
    assert not outbox.accept(owned.store, **bad)
    assert counts(owned) == (0, 0, None)
    now = time.time()
    for seconds, amount in ((1, '22'), (20, '17')):
        assert outbox.accept(owned.store, **fields(owned, now - seconds, amount))
    assert outbox.drain(owned.store)['delivered'] == 2
    assert counts(owned) == (0, 2, 22)


def test_late_delivery_preserves_day_and_accepted_time(owned):
    observed = datetime(2026, 1, 1, 16, 59, 55, tzinfo=timezone.utc)
    data = fields(owned, observed.timestamp(), zone='Asia/Ho_Chi_Minh')
    with owned.engine.begin() as db:
        outbox.enqueue(db, owned.store.bot_id, data['status'], observed)
    assert outbox.drain(owned.store)['delivered'] == 1
    with owned.engine.connect() as db:
        assert str(db.scalar(text('SELECT day FROM daily_balance_snapshots'))) == '2026-01-01'


def test_invalid_batch_is_isolated_and_capacity_bounded(owned, monkeypatch):
    assert outbox.accept(owned.store, **fields(owned, time.time() - 1))
    with owned.engine.begin() as db:
        db.execute(text("UPDATE reporting_outbox SET payload='{}'"))
    monkeypatch.setattr(outbox, 'MAX_PENDING', 1)
    # Both samples must be fresh at the DB clock, including with Docker clock skew.
    assert not outbox.accept(owned.store, **fields(owned, time.time() - 2, '18'))
    result = outbox.drain(owned.store)
    assert result['failed'] == result['pending'] == 1
    assert counts(owned) == (1, 0, None)
    monkeypatch.setattr(outbox, 'MAX_PENDING', 2)
    assert outbox.accept(owned.store, **fields(owned, time.time() - 1))
    assert outbox.drain(owned.store)['delivered'] == 1
    assert counts(owned) == (1, 1, 17)


def test_rejected_producer_and_ambiguous_commit_can_be_retried(owned, monkeypatch):
    data = fields(owned, time.time() - 1)
    original = outbox.enqueue

    def crash(*args, **kwargs):
        assert original(*args, **kwargs)
        raise RuntimeError('lost before commit')

    with monkeypatch.context() as scope:
        scope.setattr(outbox, 'enqueue', crash)
        with pytest.raises(RuntimeError):
            outbox.accept(owned.store, **data)
    assert counts(owned) == (0, 0, None)
    dialect = owned.engine.dialect
    commit = dialect.do_commit

    def lost(connection):
        commit(connection)
        raise RuntimeError('reply lost')

    with monkeypatch.context() as scope:
        scope.setattr(dialect, 'do_commit', lost)
        with pytest.raises(RuntimeError, match='reply lost'):
            outbox.accept(owned.store, **data)
    assert counts(owned) == (1, 0, None)
    assert outbox.accept(owned.store, **data)
    with monkeypatch.context() as scope:
        scope.setattr(dialect, 'do_commit', lost)
        with pytest.raises(RuntimeError, match='reply lost'):
            outbox.drain(owned.store)
    assert not outbox.drain(owned.store)['delivered']
    assert counts(owned) == (0, 1, 17)


def test_quarantine_only_replays_verified_payload_and_prunes_completed(owned):
    assert outbox.accept(owned.store, **fields(owned, time.time() - 1))
    with owned.engine.begin() as db:
        key, payload = db.execute(text('SELECT event_key,payload::text FROM reporting_outbox')).one()
        db.execute(text("UPDATE reporting_outbox SET payload='{}'"))
    assert outbox.drain(owned.store)['failed'] == 1
    assert not outbox.retry(owned.store, key)
    with owned.engine.begin() as db:
        db.execute(text('UPDATE reporting_outbox SET payload=CAST(:payload AS jsonb)'), dict(payload=payload))
    assert outbox.retry(owned.store, key)
    assert outbox.drain(owned.store)['delivered'] == 1
    assert not outbox.retry(owned.store, key)
    with owned.engine.begin() as db:
        db.execute(text("UPDATE reporting_outbox SET completed_at=now()-interval '8 days'"))
    assert outbox.accept(owned.store, **fields(owned, time.time() - 1, '30'))
    with owned.engine.begin() as db:
        db.execute(text('UPDATE reporting_outbox SET due_at=NULL WHERE completed_at IS NULL'))
    assert outbox.drain(owned.store)['failed'] == 1
    assert counts(owned) == (1, 0, 17)


def test_table_lock_defers_one_sample_without_blocking_the_rest(owned):
    for i in range(2):
        assert outbox.accept(owned.store, **fields(owned, time.time() - 2, str(15 + i)))
    with owned.engine.begin() as db:
        db.execute(text('LOCK daily_balance_snapshots IN ACCESS EXCLUSIVE MODE'))
        result = outbox.drain(owned.store)
        assert result['pending'] == 2 and result['retrying'] == 1 and not result['failed']
        assert db.scalar(text('SELECT count(*) FROM reporting_outbox WHERE due_at > clock_timestamp()')) == 1
        db.execute(text("UPDATE reporting_outbox SET due_at=now(), attempts=:previous WHERE attempts=1"),
                   dict(previous=outbox.MAX_ATTEMPTS - 1))
        db.execute(text("UPDATE reporting_outbox SET due_at=now()+interval '30 seconds' WHERE attempts=0"))
    with owned.engine.begin() as db:
        db.execute(text('LOCK daily_balance_snapshots IN ACCESS EXCLUSIVE MODE'))
        assert outbox.drain(owned.store)['failed'] == 1
        key = db.scalar(text('SELECT event_key FROM reporting_outbox WHERE due_at IS NULL'))
    assert outbox.retry(owned.store, key)
    assert outbox.drain(owned.store)['delivered'] == 1
