import asyncio
import threading
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import event, select, text

from hummingbot.cli.funding_observer import FundingObserver
from hummingbot.core.bot_ownership import BotOwnership
from hummingbot.core.funding_sync import (
    BILL_RECHECK_MS,
    DAY_MS,
    HISTORY_MS,
    OVERLAP_MS,
    RECENT_MS,
    FundingReader,
    FundingSync,
    commit_funding_checkpoint,
)
from hummingbot.model.bot_state_store import BotStateStore, ControlConflict
from hummingbot.model.db_migration.postgres.runner import bootstrap_postgres
from hummingbot.model.funding_bill import FundingBill, FundingBillStore


@pytest.fixture
def funding(pg_engine):
    bootstrap_postgres(pg_engine, auto_migrate=True)
    BotStateStore(pg_engine, "hummingbot").ensure()
    owner = BotOwnership(pg_engine, "hummingbot")
    assert owner.try_acquire()
    try:
        yield FundingBillStore(pg_engine, "hummingbot", owner_backend_pid=owner.backend_pid), owner, pg_engine
    finally:
        owner.release()


def bill(identity="1", **changes):
    row = dict(account_id="account", environment="demo", bill_id=identity, symbol="BTC-USDT",
               timestamp=1700000000000, currency="USDT", amount=Decimal("-0.0000001234567890123456789"), rate=None)
    return {**row, **changes}


def commit(store, owner, rows, **changes):
    checkpoint = dict(account_id="account", environment="demo", pairs=["BTC-USDT"],
                      covered_from_ms=1699999900000, covered_until_ms=1700000000001,
                      last_success_ms=1700000000001, pending=None)
    return store.commit(owner.owner_uuid, owner.generation, rows, {**checkpoint, **changes})


def test_exact_bills_replay_same_time_and_account_environment_isolation(funding):
    store, owner, engine = funding
    rows = [bill(), bill("2"), bill(environment="live"), bill(account_id="second")]
    commit(store, owner, rows)
    commit(store, owner, rows)
    with engine.connect() as c:
        actual = c.execute(select(FundingBill)).mappings().all()
        assert len(actual) == 4
        assert all(row["amount"] == Decimal("-0.0000001234567890123456789") for row in actual)
    assert store.load()["covered_until_ms"] == 1700000000001
    before = store.load()
    with pytest.raises(ValueError, match="conflict"):
        commit(store, owner, [bill(amount=Decimal("2"))], covered_until_ms=1700000000100)
    assert store.load() == before


def funding_reader(rows, *, archive_down=False, requests=None):
    async def get(path, params):
        if path.endswith("/config"):
            return {"code": "0", "data": [{"uid": "account"}]}
        if requests is not None:
            requests.append((path, params))
        if archive_down and path.endswith("/bills-archive"):
            raise TimeoutError("archive unavailable")
        after = params.get("after")
        data = [row for row in rows if params["begin"] <= int(row["ts"]) <= params["end"]
                and (after is None or int(row["billId"]) < int(after))]
        return {"code": "0", "data": data[:params["limit"]]}
    return get


def native_bill(stamp):
    return dict(billId="10", ts=str(stamp), instId="BTC-USDT-SWAP", type="8", subType="174", pnl="0.10", ccy="USDT")


def funding_observer(store, monkeypatch):
    with store.engine.connect() as db:
        stamp = int(db.scalar(text("SELECT EXTRACT(EPOCH FROM clock_timestamp()) * 1000"))) - 1000
    monkeypatch.setattr(store, "scope", lambda: ({"BTC-USDT"}, stamp - 1000))
    observer = FundingObserver(store.bot_id, Mock(), Mock())
    observer.store = store
    observer.template_pairs = set()
    core = SimpleNamespace(connector_manager=SimpleNamespace(connectors={}))
    return observer, core, stamp


def account_reader(account, stamp, *, fail_read=False):
    read_bills = funding_reader([native_bill(stamp)])

    async def get(*, path_url, params, **kwargs):
        if path_url.endswith("/config"):
            return {"code": "0", "data": [{"uid": account}]}
        if fail_read:
            raise TimeoutError("injected funding read failure")
        return await read_bills(path_url, params)
    return FundingReader(SimpleNamespace(trading_environment="demo", _api_get=get))


@pytest.mark.asyncio
async def test_funding_owner_query_runs_off_the_event_loop(funding, monkeypatch):
    store, owner, engine = funding
    observer, core, stamp = funding_observer(store, monkeypatch)
    monkeypatch.setattr(FundingReader, "from_current_source", lambda: account_reader("account", stamp))
    loop_thread = threading.get_ident()
    owner_query_threads = []

    def record_owner_read(conn, cursor, statement, params, context, executemany):
        if "pg_locks" in statement and "clock_timestamp()" in statement:
            owner_query_threads.append(threading.get_ident())

    event.listen(engine, "before_cursor_execute", record_owner_read)
    try:
        await observer.collect(engine, owner, core)
    finally:
        event.remove(engine, "before_cursor_execute", record_owner_read)
    assert observer.error is None
    assert owner_query_threads and loop_thread not in owner_query_threads


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_read", [False, True], ids=["page", "error-status"])
async def test_funding_credential_change_waits_for_inflight_checkpoint(funding, monkeypatch, fail_read, run_test_worker):
    store, owner, engine = funding
    observer, core, stamp = funding_observer(store, monkeypatch)
    commit(store, owner, [], account_id="old-account", covered_from_ms=stamp - 1000, covered_until_ms=stamp)
    readers = iter([account_reader("old-account", stamp, fail_read=fail_read), account_reader("new-account", stamp)])
    monkeypatch.setattr(FundingReader, "from_current_source", lambda: next(readers))
    reached, release, finished = (threading.Event() for _ in range(3))
    write_checkpoint = store.commit

    def commit_with_barrier(owner_uuid, generation, rows, checkpoint):
        if checkpoint["account_id"] == "old-account":
            reached.set()
            try:
                assert release.wait(5)
                return write_checkpoint(owner_uuid, generation, rows, checkpoint)
            finally:
                finished.set()
        return write_checkpoint(owner_uuid, generation, rows, checkpoint)

    monkeypatch.setattr(store, "commit", commit_with_barrier)
    old_batch = observer.task = asyncio.create_task(observer.collect(engine, owner, core))
    detach = None
    try:
        assert await run_test_worker(reached.wait, 3)
        detach = asyncio.create_task(observer.credentials_changed())
        done, _ = await asyncio.wait({detach}, timeout=0.05)
        assert not done, "Credentials detached while the old checkpoint writer was still active"
    finally:
        release.set()
        if reached.is_set():
            assert await run_test_worker(finished.wait, 3)
        if detach is not None:
            await detach
        await asyncio.gather(old_batch, return_exceptions=True)

    assert old_batch.cancelled()
    assert store.load().get("last_error") == ("TimeoutError" if fail_read else None)
    await observer.collect(engine, owner, core)
    assert store.load()["account_id"] == "new-account"
    with engine.connect() as db:
        assert set(db.scalars(select(FundingBill.account_id))) == ({"new-account"} if fail_read else {"old-account", "new-account"})


@pytest.mark.asyncio
@pytest.mark.parametrize("subtype", [None, "unknown"], ids=["missing", "unknown"])
async def test_funding_retries_malformed_in_scope_bill_before_acknowledging_page(funding, subtype):
    store, owner, engine = funding
    now = 1_800_000_000_000
    valid = native_bill(now - 1000)
    malformed = {**valid, "billId": "9"}
    if subtype is None:
        malformed.pop("subType")
    else:
        malformed["subType"] = subtype
    worker = FundingSync(store, funding_reader([valid, malformed]), environment="demo")
    args = dict(now_ms=now, pairs={"BTC-USDT"}, earliest_ms=now - 2000)
    with pytest.raises(ValueError, match="funding bill subtype"):
        await worker.sync(owner.owner_uuid, owner.generation, **args)
    assert store.load() == {}
    with engine.connect() as db:
        assert not db.scalars(select(FundingBill.bill_id)).all()

    unrelated = {**malformed, "billId": "8", "instId": "ETH-USDT-SWAP"}
    worker.getter = funding_reader([valid, {**malformed, "subType": "174"}, unrelated])
    await worker.sync(owner.owner_uuid, owner.generation, **args)
    assert store.load()["covered_until_ms"] == now
    with engine.connect() as db:
        assert set(db.scalars(select(FundingBill.bill_id))) == {"9", "10"}


@pytest.mark.asyncio
@pytest.mark.parametrize("archive_down", [False, True], ids=["archive", "recent-fallback"])
async def test_funding_resumes_durable_pages_when_the_retention_floor_moves(funding, archive_down):
    store, owner, engine = funding
    now = 1_800_000_000_000
    stamp = now - 60_000 if archive_down else now - HISTORY_MS + DAY_MS // 2
    rows = [{**native_bill(stamp), "billId": str(identity)} for identity in range(101, 0, -1)]
    requests = []
    reader = funding_reader(rows, archive_down=archive_down, requests=requests)
    for poll_time in (now, now + 120_000):
        worker = FundingSync(store, reader, environment="demo", max_pages=1)
        sync = worker.sync(owner.owner_uuid, owner.generation, now_ms=poll_time, pairs={"BTC-USDT"},
                           earliest_ms=now - HISTORY_MS - DAY_MS)
        if archive_down:
            with pytest.raises(TimeoutError, match="archive unavailable"):
                await sync
        else:
            await sync

    endpoint = "/bills" if archive_down else "/bills-archive"
    first, second = [params for path, params in requests if path.endswith(endpoint)]
    assert first.get("after") is None and second["after"] == "2"
    assert second["end"] == first["end"]
    assert second["begin"] == first["begin"] + (0 if archive_down else 120_000)
    with engine.connect() as db:
        assert set(db.scalars(select(FundingBill.bill_id))) == {row["billId"] for row in rows}


@pytest.mark.asyncio
@pytest.mark.parametrize("in_overlap", [False, True])
async def test_funding_recent_bills_commit_while_archive_is_unavailable(funding, in_overlap):
    store, owner, engine = funding
    now = 1_800_000_000_000
    earliest = now - 7 * DAY_MS
    covered = now - RECENT_MS + OVERLAP_MS // 2 if in_overlap else earliest
    if in_overlap:
        commit(store, owner, [], covered_from_ms=earliest, covered_until_ms=covered)
    recent = native_bill(now - 120_000)
    worker = FundingSync(store, funding_reader([recent], archive_down=True), environment="demo")
    with pytest.raises(TimeoutError, match="archive unavailable"):
        await worker.sync(owner.owner_uuid, owner.generation, now_ms=now, pairs={"BTC-USDT"}, earliest_ms=earliest)
    checkpoint = store.load()
    assert checkpoint["covered_until_ms"] == covered
    assert checkpoint["recent"]["covered_until_ms"] == now
    with engine.connect() as db:
        assert db.scalar(select(FundingBill.timestamp)) == int(recent["ts"])


@pytest.mark.asyncio
async def test_funding_rechecks_previously_covered_period_for_late_bill_after_restart(funding):
    store, owner, engine = funding
    now = 1_800_000_000_000
    earliest = now - 8 * 3_600_000
    worker = FundingSync(store, funding_reader([]), environment="demo")
    await worker.sync(owner.owner_uuid, owner.generation, now_ms=now, pairs={"BTC-USDT"}, earliest_ms=earliest)
    late = native_bill(now - 3 * 3_600_000)
    restarted = FundingSync(store, funding_reader([late]), environment="demo")
    await restarted.sync(owner.owner_uuid, owner.generation, now_ms=now + BILL_RECHECK_MS, pairs={"BTC-USDT"})
    assert store.load()["covered_until_ms"] == now + BILL_RECHECK_MS
    with engine.connect() as db:
        assert db.scalar(select(FundingBill.timestamp)) == int(late["ts"])


@pytest.mark.asyncio
async def test_funding_extends_coverage_for_earlier_orders_on_existing_pair(funding):
    store, owner, engine = funding
    now = 1_800_000_000_000
    worker = FundingSync(store, funding_reader([]), environment="demo")
    await worker.sync(owner.owner_uuid, owner.generation, now_ms=now, pairs={"BTC-USDT"}, earliest_ms=now - 3_600_000)
    earlier = native_bill(now - 3 * 3_600_000)
    worker.getter = funding_reader([earlier])
    await worker.sync(owner.owner_uuid, owner.generation, now_ms=now, pairs={"BTC-USDT"}, earliest_ms=now - DAY_MS)
    assert store.load()["covered_from_ms"] == now - DAY_MS
    with engine.connect() as db:
        assert db.scalar(select(FundingBill.timestamp)) == int(earlier["ts"])


def test_page_and_checkpoint_rollback_and_stale_owner(funding):
    store, owner, engine = funding

    def fail(connection):
        raise RuntimeError("injected commit failure")
    event.listen(engine, "commit", fail)
    try:
        with pytest.raises(RuntimeError, match="injected"):
            commit(store, owner, [bill()])
    finally:
        event.remove(engine, "commit", fail)
    assert store.load() == {}
    with engine.connect() as c:
        assert c.execute(select(FundingBill)).first() is None
    with pytest.raises(ControlConflict):
        store.commit("stale", owner.generation, [bill()], {"covered_until_ms": 1})
    assert store.load() == {}


def test_bill_migration_replay_keeps_exact_rows(funding):
    store, owner, engine = funding
    commit(store, owner, [bill()])
    for enabled in (True, True, False):
        bootstrap_postgres(engine, auto_migrate=enabled)
        with engine.connect() as c:
            assert c.execute(select(FundingBill.amount)).scalar_one() == bill()["amount"]


def test_daily_prefers_exact_identified_bills_without_legacy_double_counting(funding):
    from sqlalchemy.orm import Session

    from hummingbot.cli.admin_models import DailyResponse
    from hummingbot.model.admin_reporting import daily
    from hummingbot.model.funding_payment import FundingPayment
    store, owner, engine = funding
    with Session(engine) as s, s.begin():
        s.add(FundingPayment(timestamp=1700000000000, config_file_path='old.yml', market='okx_perpetual',
                             symbol='BTC-USDT', rate=.001, amount=-.3))
    commit(store, owner, [bill(), bill('2'), bill(account_id='other', amount=Decimal('-9'))])
    result = daily(engine, start_day='2023-11-14', end_day='2023-11-15', reporting_timezone='UTC')
    spot, perp = result['markets']
    assert spot['funding_status'] == 'not_applicable'
    assert perp['days'][0]['funding_paid'] == -bill()['amount'] * 2
    assert result['funding_sync']['legacy_history_unverified'] is True
    payload = DailyResponse.model_validate(result).model_dump(mode='json')
    assert payload['trade_storage_scale'] is None
    assert Decimal(payload['markets'][1]['days'][0]['funding_paid']) == -bill()['amount'] * 2


def test_killed_ownership_backend_cannot_commit_funding_page(funding):
    from sqlalchemy import text
    store, owner, engine = funding
    with engine.begin() as c:
        assert c.execute(text('SELECT pg_terminate_backend(:pid)'), {'pid': owner.backend_pid}).scalar()
    with pytest.raises(ControlConflict):
        commit(store, owner, [bill()])
    assert store.load() == {}


def test_page_does_not_overwrite_concurrent_halt_or_control_intent(funding):
    from sqlalchemy import text
    store, owner, engine = funding
    with engine.begin() as c:
        c.execute(text("UPDATE bot_state SET desired_state='stopped', recovery_state=CAST(:state AS jsonb)"),
                  {"state": '{"halt":true,"reason":"review"}'})
    commit(store, owner, [bill()])
    with engine.connect() as c:
        row = c.execute(text('SELECT desired_state,recovery_state FROM bot_state')).one()
    assert row[0] == 'stopped' and row[1]['halt'] is True and row[1]['reason'] == 'review'


def test_unobserved_funding_is_not_reported_as_free(funding):
    from test.integration.postgres.test_admin_daily import add_fill, millis

    from hummingbot.model.admin_reporting import daily
    _, _, engine = funding
    add_fill(engine, 'no-settlement', 'okx_perpetual', millis('2026-01-01T12:00:00+00:00'), '0', Decimal(0))
    result = daily(engine, start_day='2026-01-01', end_day='2026-01-02', reporting_timezone='UTC', market='perpetual')
    assert result['markets'][0]['days'][0]['funding_paid'] is None
    assert result['markets'][0]['days'][0]['funding_received'] is None
    assert result['funding_sync']['covered_until_ms'] is None


def test_funding_checkpoint_read_uses_single_query_and_requires_state(funding, monkeypatch):
    from sqlalchemy.exc import NoResultFound

    import hummingbot.core.engine_diagnostics as diagnostic

    store, owner, engine = funding
    engine.pool.dispose()
    with engine.connect():
        pass
    tracer = diagnostic.EngineDiagnostics(emit=lambda _: None)
    tracer.attach_engine(engine)
    monkeypatch.setattr(diagnostic, '_ACTIVE', tracer)
    try:
        assert store.load() == {}
        operations = tracer.snapshot()['operations']
        assert operations['db.sql']['completed'] == 1 and 'db.ping' not in operations
        with pytest.raises(NoResultFound):
            FundingBillStore(engine, 'missing', owner_backend_pid=owner.backend_pid).load()
    finally:
        tracer.detach_engine()


@pytest.mark.asyncio
@pytest.mark.parametrize('release', [True, False])
async def test_funding_retries_only_the_rolled_back_page_after_skip_locked(funding, monkeypatch, release):
    store, owner, engine = funding
    write = store.commit
    conflicts = []
    checkpoint = dict(covered_until_ms=1700000000001)

    def persist(*args):
        if release and conflicts:
            return write(*args)
        with engine.begin() as blocker:
            blocker.execute(text('SELECT bot_id FROM bot_state FOR UPDATE'))
            try:
                return write(*args)
            except ControlConflict as error:
                conflicts.append(error.code)
                assert not store.load()
                assert blocker.scalar(select(FundingBill.bill_id)) is None
                raise

    monkeypatch.setattr(store, 'commit', persist)
    job = commit_funding_checkpoint(store, owner.owner_uuid, owner.generation, [bill()], checkpoint)
    if release:
        await job
        assert conflicts == ['funding_checkpoint_deferred']
        assert store.load() == checkpoint
        with engine.connect() as reader:
            assert reader.execute(select(FundingBill.bill_id)).scalars().all() == ['1']
    else:
        with pytest.raises(ControlConflict):
            await job
        assert conflicts == ['funding_checkpoint_deferred'] * 2


@pytest.mark.asyncio
async def test_funding_owner_change_is_not_retried(funding, monkeypatch):
    store, owner, _ = funding
    write = Mock(wraps=store.commit)
    monkeypatch.setattr(store, 'commit', write)
    with pytest.raises(ControlConflict, match='owner changed'):
        await commit_funding_checkpoint(store, owner.owner_uuid, owner.generation + 1, [bill()], {})
    write.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('busy', [True, False], ids=['locked-row', 'owner-changed'])
async def test_funding_observer_does_not_write_an_error_checkpoint_after_authority_conflict(funding, monkeypatch, busy):
    from hummingbot.cli.service_availability import ServiceAvailability

    store, owner, engine = funding
    observer, core, stamp = funding_observer(store, monkeypatch)
    observer.availability = ServiceAvailability()
    observer.configured = True
    monkeypatch.setattr(FundingReader, "from_current_source", lambda: account_reader("account", stamp))
    commit = store.commit
    attempts = []

    def persist(identity, generation, bills, checkpoint):
        attempts.append(len(bills))
        if not busy:
            return commit(identity, generation + 1, bills, checkpoint)
        with engine.begin() as blocker:
            blocker.execute(text('SELECT bot_id FROM bot_state FOR UPDATE'))
            return commit(identity, generation, bills, checkpoint)

    monkeypatch.setattr(store, 'commit', persist)
    await observer.collect(engine, owner, core)
    assert attempts == ([1, 1] if busy else [1])
    assert not store.load()
    assert observer.status(now_ms=stamp)['state'] == 'unavailable'
    incident = observer.availability.incidents['funding']
    if busy:
        assert incident['reason_code'] == 'funding_checkpoint_deferred'
        assert incident['next_retry_at'] and observer.next_poll > 0
    else:
        assert not incident['next_retry_at']
    monkeypatch.setattr(store, 'commit', commit)
    await observer.collect(engine, owner, core)
    assert 'funding' not in observer.availability.incidents
    assert not observer.error
    with engine.connect() as db:
        assert db.execute(select(FundingBill.bill_id)).scalars().all() == ['10']
