"""A bad optional balance sample cannot roll back a healthy control receipt."""
import asyncio
from datetime import datetime, timezone
from test.hummingbot.client.config.test_mm_profiles import CATALOGUE

import pytest
from sqlalchemy.exc import DataError, OperationalError

from hummingbot.client.config.mm_profiles import MMProfilesConfig
from hummingbot.core.bot_ownership import BotOwnership
from hummingbot.core.mm_session import MMSessionRequest
from hummingbot.model.admin_store import AdminStore
from hummingbot.model.bot_state_store import BotStateStore
from hummingbot.model.db_migration.postgres.runner import bootstrap_postgres


@pytest.fixture
def publication_owner(pg_engine):
    bootstrap_postgres(pg_engine, auto_migrate=True)
    store = BotStateStore(pg_engine, "hummingbot")
    store.ensure()
    owner = BotOwnership(pg_engine, "hummingbot")
    assert owner.try_acquire()
    status = dict(running=False, engine=dict(strategy_running=False, clock_running=False), reporting={"accounts": []})
    try:
        yield store, owner, status
    finally:
        owner.release()


@pytest.fixture
def publication(publication_owner):
    store, owner, status = publication_owner
    store.control(expected_version=0, desired_state="stopped")
    return store, owner, status


@pytest.fixture
def stop_publication(publication_owner):
    store, owner, status = publication_owner
    catalogue = asyncio.run(MMProfilesConfig.load(CATALOGUE))
    request = MMSessionRequest(market_mode="spot", profile_id="sideways", duration_seconds=60)
    session = store.request_mm_session(action="start", expected_version=0, catalogue=catalogue, request=request)
    receipt = AdminStore(store).command("stop-key", dict(action="stop", expected_version=session["control_version"],
                                                         session_id=session["session_id"]), catalogue=None)
    stopped = store.update_mm_session(owner_uuid=owner.owner_uuid, owner_generation=owner.generation,
                                      version=receipt["effective_version"], session_id=session["session_id"], generation=1,
                                      change=lambda session, _: setattr(session, "status", "stopped"))
    status["mm_session"] = stopped.model_dump(mode="json", exclude={"catalogue"})
    return store, owner, status, receipt


def publish(store, owner, status, *, version=1):
    return store.publish(owner_uuid=owner.owner_uuid, owner_generation=owner.generation, version=version, status=status)


@pytest.mark.parametrize("error", [ValueError("bad snapshot"), DataError("sample", {}, ValueError("invalid numeric"))])
def test_optional_daily_snapshot_failure_commits_real_control_outcome(stop_publication, monkeypatch, error):
    store, owner, status, receipt = stop_publication
    version = receipt["effective_version"]

    def broken(*args):
        raise error

    monkeypatch.setattr("hummingbot.model.admin_reporting.save_daily_balances", broken)
    assert publish(store, owner, status, version=version)
    assert store.read()["acknowledged_version"] == version
    assert AdminStore(store).command_by_id(receipt["id"])["status"] == "succeeded"
    assert store.read()["status"]["daily_snapshot_error"] == type(error).__name__


def test_actual_bad_pg_value_is_rolled_back_to_savepoint_only(stop_publication):
    store, owner, status, receipt = stop_publication
    version = receipt["effective_version"]
    status["reporting"] = dict(accounts=[dict(account_id="account", environment="demo", identity_verified=True, balances=[dict(
        currency="USDT", connector="okx", source="okx_account_balance", observed_at=datetime.now(timezone.utc).timestamp(),
        cash_balance="not-a-number")])])
    assert publish(store, owner, status, version=version)
    assert store.read()["acknowledged_version"] == version
    assert store.read()["status"]["daily_snapshot_error"]
    assert AdminStore(store).command_by_id(receipt["id"])["status"] == "succeeded"


def test_skipping_optional_snapshot_avoids_savepoint_and_keeps_required_control_commit(stop_publication, monkeypatch):
    from sqlalchemy import event
    store, owner, status, receipt = stop_publication
    version = receipt["effective_version"]
    statements = []

    def statement(connection, cursor, sql, parameters, context, many):
        statements.append(sql.upper())

    def broken(*args):
        pytest.fail("Skipped optional snapshot must not execute")

    monkeypatch.setattr("hummingbot.model.admin_reporting.save_daily_balances", broken)
    event.listen(store.engine, "before_cursor_execute", statement)
    try:
        assert store.publish(owner_uuid=owner.owner_uuid, owner_generation=owner.generation, version=version,
                             status=status, save_balances=False)
    finally:
        event.remove(store.engine, "before_cursor_execute", statement)
    assert not any("SAVEPOINT" in sql for sql in statements)
    assert store.read()["acknowledged_version"] == version
    assert AdminStore(store).command_by_id(receipt["id"])["status"] == "succeeded"


@pytest.mark.parametrize("target", ["snapshot", "receipt"])
def test_critical_publication_failure_still_rolls_back_and_propagates(stop_publication, monkeypatch, target):
    store, owner, status, receipt = stop_publication

    def broken(*args):
        raise OperationalError("critical-query", {}, RuntimeError("connection lost"))

    monkeypatch.setattr("hummingbot.model.admin_reporting.save_daily_balances" if target == "snapshot" else
                        "hummingbot.model.admin_store.AdminStore.record_observation", broken)
    with pytest.raises(OperationalError):
        publish(store, owner, status, version=receipt["effective_version"])
    assert store.read()["acknowledged_version"] == 0
    assert AdminStore(store).command_by_id(receipt["id"])["status"] == "accepted"


def test_background_publication_cannot_acknowledge_superseding_stop(stop_publication, monkeypatch, run_test_worker):
    import threading
    from unittest.mock import MagicMock

    from hummingbot.cli.service import ServiceHost
    from hummingbot.client.config.runtime_config import RuntimeSettings

    store, owner, status, receipt = stop_publication
    version = receipt["effective_version"]
    entered, release = threading.Event(), threading.Event()
    original = owner.store.publish

    def delayed(**fields):
        entered.set()
        assert release.wait(3)
        return original(**fields)

    monkeypatch.setattr(owner.store, 'publish', delayed)

    async def exercise():
        host = ServiceHost(RuntimeSettings.from_environment({'DATABASE_URL': 'postgresql://unused/test'}),
                           asyncio.Event(), MagicMock())
        host.owner = owner
        host.snapshot = lambda: dict(status)
        await host.publish_status(version, wait=False)
        try:
            assert await run_test_worker(entered.wait, 2)
            newer = store.control(expected_version=version, desired_state='stopped')
            release.set()
            await host._drain_publication()
            row = store.read()
            assert row['control_version'] == newer and row['acknowledged_version'] == 0
            assert AdminStore(store).command_by_id(receipt['id'])['status'] == 'accepted'
            assert host._daily_next_write_at == 0
            await host.publish_status(newer)
            assert store.read()['acknowledged_version'] == newer
            assert AdminStore(store).command_by_id(receipt['id'])['status'] == 'succeeded'
        finally:
            release.set()
            await host._drain_publication()

    asyncio.run(exercise())


@pytest.mark.parametrize('advance', [dict(generation=2), dict(step_index=2)], ids=['new-generation', 'repeat-profile'])
def test_periodic_publication_rejects_snapshot_from_before_same_version_rollover(publication, monkeypatch, advance, run_test_worker):
    import asyncio
    import threading
    from unittest.mock import MagicMock

    from sqlalchemy import update

    from hummingbot.cli.service import ServiceHost
    from hummingbot.client.config.runtime_config import RuntimeSettings
    from hummingbot.model.bot_state import BotState

    store, owner, status = publication
    original = dict(id='session', generation=1, status='running', step_index=1)
    current = dict(original, **advance)
    entered, release = threading.Event(), threading.Event()
    write = owner.store.publish

    def set_session(session):
        with store.engine.begin() as connection:
            connection.execute(update(BotState).values(mm_session=dict(session, catalogue={})))

    def delayed(**fields):
        entered.set()
        assert release.wait(3)
        return write(**fields)

    async def exercise():
        host = ServiceHost(RuntimeSettings.from_environment({'DATABASE_URL': 'postgresql://unused/test'}),
                           asyncio.Event(), MagicMock())
        host.owner = owner
        host.snapshot = lambda: dict(status, mm_session=original, phase='outdated')
        await host.publish_status(1, wait=False)
        try:
            assert await run_test_worker(entered.wait, 2)
            await run_test_worker(set_session, current)
            release.set()
            await host._drain_publication()
            row = store.read()
            assert row['control_version'] == row['acknowledged_version'] == 1
            assert row['heartbeat'] == heartbeat
            assert row['status']['mm_session'] == original and row['status'].get('phase') != 'outdated'
            host.snapshot = lambda: dict(status, mm_session=current)
            await host.publish_status(1, wait=False)
            await host._drain_publication()
            assert store.read()['status']['mm_session'] == current
        finally:
            release.set()
            await host._drain_publication()

    set_session(original)
    assert publish(store, owner, dict(status, mm_session=original))
    heartbeat = store.read()['heartbeat']
    monkeypatch.setattr(owner.store, 'publish', delayed)
    asyncio.run(exercise())


def test_delayed_status_query_does_not_timeout_private_health(publication, run_test_worker):
    import asyncio
    import threading
    import time
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from urllib.request import urlopen

    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from sqlalchemy import event

    from hummingbot.cli.service import ServiceHost
    from hummingbot.client.config.runtime_config import RuntimeSettings

    store, owner, status = publication
    entered, probe_ready = threading.Event(), threading.Event()

    def delay_publication(connection, cursor, statement, params, context, many):
        if not entered.is_set() and 'bot_state' in statement and 'FOR UPDATE SKIP LOCKED' in statement:
            entered.set()
            connection.exec_driver_sql('SELECT pg_sleep(0.4)')

    event.listen(store.engine, 'before_cursor_execute', delay_publication)

    async def exercise():
        host = ServiceHost(RuntimeSettings.from_environment({'DATABASE_URL': 'postgresql://unused/test'}),
                           asyncio.Event(), MagicMock())
        host.owner = owner
        host.hb = SimpleNamespace(trading_core=SimpleNamespace(strategy=None, connector_manager=SimpleNamespace(connectors={})))
        host.snapshot = lambda: dict(status)
        host.applied_version = 1
        host.bootstrapped = True
        host.observer_progress_at = time.monotonic()
        host.poll_reconciliation = AsyncMock()
        host.poll_funding = host.poll_outflow = MagicMock()
        app = web.Application()
        app.router.add_get('/live', host.health)
        async with TestServer(app) as server:
            def probe():
                probe_ready.set()
                assert entered.wait(2)
                try:
                    with urlopen(str(server.make_url('/live')), timeout=.3) as response:
                        return response.status
                except OSError as error:
                    return type(error).__name__
            request = run_test_worker(probe)
            assert await run_test_worker(probe_ready.wait, 2)
            await host.observe_once()
            assert await request == 200
            assert entered.is_set()
            assert store.read()['acknowledged_version'] == 1

    try:
        asyncio.run(exercise())
    finally:
        event.remove(store.engine, 'before_cursor_execute', delay_publication)
        from hummingbot.core.order_submission_guard import install_guard
        install_guard(None)


def test_observer_reads_leave_the_physical_owner_and_event_loop_free(publication, monkeypatch, run_test_worker):
    import asyncio
    import threading
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from sqlalchemy import event

    from hummingbot.cli.service import ServiceHost
    from hummingbot.client.config.runtime_config import RuntimeSettings
    from hummingbot.core.order_submission_guard import SessionSubmissionBlocked, install_guard

    store, owner, status = publication
    loop_thread = threading.get_ident()
    entered, release = threading.Event(), threading.Event()
    queries = []

    def record(connection, cursor, statement, params, context, many):
        if statement.lstrip().startswith('SELECT') and 'pg_locks' in statement:
            queries.append((connection is owner.connection, params, threading.get_ident()))
            if len(queries) == 1:
                entered.set()
                release.wait(2)

    event.listen(store.engine, 'before_cursor_execute', record)
    monkeypatch.setattr('hummingbot.core.mm_liquidity.capture_liquidity', lambda host: None)

    async def exercise():
        host = ServiceHost(RuntimeSettings.from_environment({'DATABASE_URL': 'postgresql://unused/test'}),
                           asyncio.Event(), MagicMock())
        host.owner = owner
        host.hb = SimpleNamespace(trading_core=SimpleNamespace(strategy=None, connector_manager=SimpleNamespace(connectors={})))
        host.applied_version = 1
        host.poll_reconciliation = AsyncMock()
        host.poll_funding = host.poll_outflow = MagicMock()
        host.publish_status = AsyncMock()
        observation = asyncio.create_task(host.observe_once())
        try:
            assert await run_test_worker(entered.wait, 2)
            assert not release.is_set() and not observation.done()
            assert queries[0][2] != loop_thread
            assert (await host.health(SimpleNamespace(path='/live'))).status == 200
        finally:
            release.set()
            await observation
        assert [dedicated for dedicated, _, _ in queries] == [False, False]
        assert [params['pid'] for _, params, _ in queries] == [owner.backend_pid] * 2
        store.control(expected_version=1, desired_state='stopped')
        owner.version, owner.config_file_path = 1, None
        owner.allow_new_orders = True
        with pytest.raises(SessionSubmissionBlocked):
            owner.check_owner(new_risk=True)
        assert not owner.lost
        assert [dedicated for dedicated, _, _ in queries] == [False, False, True]

    try:
        asyncio.run(exercise())
    finally:
        event.remove(store.engine, 'before_cursor_execute', record)
        install_guard(None)


def test_observer_ownership_round_trips_fit_private_probe_deadline(publication, monkeypatch, run_test_worker):
    import asyncio
    import threading
    import time
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from urllib.request import urlopen

    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from sqlalchemy import event

    from hummingbot.cli.service import ServiceHost
    from hummingbot.client.config.runtime_config import RuntimeSettings
    from hummingbot.core.order_submission_guard import install_guard

    store, owner, status = publication
    entered, client_ready = threading.Event(), threading.Event()

    def delay_checks(connection, cursor, statement, params, context, many):
        if statement.strip().startswith('SELECT') and 'pg_locks' in statement:
            entered.set()
            connection.exec_driver_sql('SELECT pg_sleep(0.4)')

    event.listen(store.engine, 'before_cursor_execute', delay_checks)
    monkeypatch.setattr('hummingbot.core.mm_liquidity.capture_liquidity', lambda host: None)

    async def exercise():
        host = ServiceHost(RuntimeSettings.from_environment({'DATABASE_URL': 'postgresql://unused/test'}),
                           asyncio.Event(), MagicMock())
        host.owner = owner
        host.hb = SimpleNamespace(trading_core=SimpleNamespace(strategy=None, connector_manager=SimpleNamespace(connectors={})))
        host.applied_version = 1
        host.bootstrapped = True
        host.observer_progress_at = time.monotonic()
        host.poll_reconciliation = AsyncMock()
        host.poll_funding = host.poll_outflow = MagicMock()
        host.publish_status = AsyncMock()
        app = web.Application()
        app.router.add_get('/live', host.health)
        async with TestServer(app) as server:
            def probe():
                client_ready.set()
                assert entered.wait(2)
                try:
                    with urlopen(str(server.make_url('/live')), timeout=.3) as response:
                        return response.status
                except OSError as error:
                    return type(error).__name__
            request = run_test_worker(probe)
            assert await run_test_worker(client_ready.wait, 2)
            await host.observe_once()
            assert await request == 200

    try:
        asyncio.run(exercise())
    finally:
        event.remove(store.engine, 'before_cursor_execute', delay_checks)
        install_guard(None)
