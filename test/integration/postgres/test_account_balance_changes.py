import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace

import pytest
from aiohttp import BasicAuth, web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import event, text

from hummingbot.cli.admin_api import ADMIN_PREFIX, AdminAPI, admin_middleware
from hummingbot.cli.service import ServiceHost
from hummingbot.client.config.admin_config import AdminSettings
from hummingbot.client.config.runtime_config import RuntimeSettings
from hummingbot.model.account_balance_changes import MIGRATION
from hummingbot.model.admin_store import AdminStore
from hummingbot.model.bot_state_store import BotStateStore
from hummingbot.model.db_migration.postgres.runner import bootstrap_postgres


@pytest.fixture
def store(pg_engine):
    bootstrap_postgres(pg_engine, auto_migrate=True)
    state = BotStateStore(pg_engine, "balance-test")
    state.ensure()
    with pg_engine.begin() as connection:
        connection.execute(text("UPDATE bot_state SET owner_uuid='owner', owner_generation=1"))
    return AdminStore(state)


def publish(store, session, observed, balances, *, environment="demo", owner="owner", available=None):
    reporting = dict(active_connectors=["okx", "okx_perpetual"], active_account_bindings={
        name: dict(account_id="uid", environment=environment) for name in ("okx", "okx_perpetual")
    }, accounts=[dict(account_id="uid", environment=environment, identity_verified=True, balances=[
        dict(currency=currency, cash_balance=cash, equity=equity, available_cash=(available or {}).get(currency),
             available_equity=None, connector="okx",
             observed_at=observed.timestamp(), source="okx_account_balance")
        for currency, (cash, equity) in balances.items()
    ])])
    return store.store.publish(owner_uuid=owner, owner_generation=1, version=0,
                               status=dict(running=True, mm_session=session, reporting=reporting, reporting_timezone="UTC"))


def set_session(store, started, session_id="session"):
    session = dict(id=session_id, started_at=started.timestamp(), status="running")
    with store.engine.begin() as connection:
        connection.execute(text("UPDATE bot_state SET mm_session=CAST(:session AS jsonb)"),
                           dict(session=json.dumps(session)))
    return session


def test_rotation_excludes_retained_cash_from_daily_and_opening_snapshots(store):
    with store.engine.connect() as connection:
        observed = connection.scalar(text("SELECT clock_timestamp()"))
    session = set_session(store, observed)
    bindings = {'okx': dict(account_id='current', environment='demo')}
    accounts = [dict(account_id=uid, environment='demo', identity_verified=True, balances=[
        dict(currency=asset, connector=connector, cash_balance='100', observed_at=observed.timestamp(),
             source='okx_account_balance', present_in_latest_snapshot=True) for asset, connector in rows])
        for uid, rows in [('old', [('USDT', 'okx')]),
                          ('current', [('BTC', 'okx_perpetual'), ('USDT', 'okx')])]]
    reporting = dict(active_connectors=['okx'], active_account_bindings=bindings, accounts=accounts)
    assert store.store.publish(owner_uuid='owner', owner_generation=1, version=0,
                               status=dict(running=True, mm_session=session, reporting=reporting, reporting_timezone='UTC'))
    with store.engine.connect() as connection:
        assert connection.execute(text('SELECT account_id, currency FROM daily_balance_snapshots')).all() == [('current', 'USDT')]
        assert set(connection.scalar(text('SELECT balances FROM session_cash_baselines'))) == {'USDT'}


def test_session_baseline_is_immutable_and_preserves_cash_units(store):
    with store.engine.connect() as connection:
        started = connection.scalar(text("SELECT clock_timestamp()"))
    session = set_session(store, started)
    observed = datetime.now(timezone.utc)
    assert not publish(store, session, observed, {"BTC": ("9", "9")}, owner="fenced")
    assert publish(store, session, observed, {"BTC": ("0.1", "0.1"), "USDT": ("10000", "10000")})
    restarted = AdminStore(BotStateStore(store.engine, "balance-test"))
    assert publish(restarted, session, datetime.now(timezone.utc),
                   {"BTC": ("0.07999999", "0.07999999"), "USDT": ("11300", "11200"), "ETH": ("0", "0")})
    result = restarted.balance_changes(period="session", reporting_timezone="UTC", start_day=None, end_day=None)
    assert result["session_id"] == "session"
    rows = {item["currency"]: item for item in result["rows"]}
    assert rows["BTC"]["delta_cash"] == "-0.02000001"
    assert rows["USDT"]["delta_cash"] == "1300"
    assert rows["ETH"]["closing_cash"] == "0"
    assert rows["ETH"]["delta_cash"] is None
    assert rows["ETH"]["reason_code"] == "opening_missing"
    # Changing available cash or unrealized PnL must leave the cash-only comparison unchanged.
    assert publish(restarted, session, datetime.now(timezone.utc),
                   {"BTC": ("0.07999999", "0.07999999"), "USDT": ("11300", "11000")}, available={"USDT": "100"})
    assert restarted.balance_changes(period="session", reporting_timezone="UTC", start_day=None, end_day=None)["rows"][1]["delta_cash"] == "1300"
    assert publish(restarted, session, datetime.now(timezone.utc), {"BTC": ("9", "9")}, environment="live")
    live = restarted.balance_changes(period="session", reporting_timezone="UTC", start_day=None, end_day=None)
    assert live["environment"] == "live"
    assert live["rows"][0]["opening_cash"] == "9" and live["rows"][0]["delta_cash"] == "0"


def test_session_uses_fresh_cash_observed_just_before_start(store):
    started = datetime.now(timezone.utc)
    session = set_session(store, started)
    observed = started - timedelta(seconds=1)
    assert publish(store, session, observed, {"BTC": ("0.1", "0.1")})
    result = store.balance_changes(period="session", reporting_timezone="UTC", start_day=None, end_day=None)
    assert result["rows"][0]["opening_observed_at"] == observed
    assert result["rows"][0]["delta_cash"] == "0"


@pytest.mark.asyncio
@pytest.mark.parametrize("delayed", ["account_verification", "runtime_ready", "cash_observation", "stale_cash"])
async def test_first_eligible_session_cash_bypasses_daily_write_cadence(store, delayed):
    with store.engine.connect() as connection:
        observed = connection.scalar(text("SELECT clock_timestamp()"))
    session = set_session(store, observed)
    bindings = {name: dict(account_id="uid", environment="demo") for name in ("okx", "okx_perpetual")}
    balances = [dict(currency=asset, connector="okx", cash_balance=cash, observed_at=observed.timestamp(),
                     source="okx_account_balance") for asset, cash in (("LIFE", "9"), ("USDT", "100"))]
    status = dict(running=True, mm_session=session, reporting_timezone="UTC", reporting=dict(
        active_connectors=list(bindings), active_account_bindings=bindings,
        accounts=[dict(account_id="uid", environment="demo", identity_verified=True, balances=balances)]))
    if delayed == "account_verification":
        bindings["okx_perpetual"]["account_id"] = None
    elif delayed == "runtime_ready":
        status["running"] = False
    elif delayed == "stale_cash":
        for balance in balances:
            balance["observed_at"] -= 120
    else:
        for balance in balances:
            balance["cash_balance"] = None
    host = ServiceHost(RuntimeSettings.from_environment({"DATABASE_URL": "postgresql://unused/test"}), asyncio.Event(), None)
    host.owner = SimpleNamespace(owner_uuid="owner", generation=1, store=store.store)
    host.owner.store.reporting_mode = host.reporting_mode
    host.snapshot = lambda *, include_reporting=True: status if include_reporting else dict(status, reporting={})
    await host.publish_status(0)
    await host._display_publisher.drain()
    await host._outbox_task
    with store.engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM session_cash_baselines")) == 0
    assert host._daily_next_write_at > 0

    bindings["okx_perpetual"]["account_id"] = "uid"
    status["running"] = True
    for balance, cash in zip(balances, ("9", "100")):
        balance["cash_balance"] = cash
        balance["observed_at"] = observed.timestamp()
    await host.publish_status(0)
    with store.engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM session_cash_baselines")) == 1

    # Opening cash is synchronous even when the dashboard is still on the first sample.
    host._last_display = None
    await host.publish_status(0)
    await host._display_publisher.drain()
    result = store.balance_changes(period="session", reporting_timezone="UTC", start_day=None, end_day=None)
    assert result["reason_code"] is None
    assert {row["currency"]: row["delta_cash"] for row in result["rows"]} == {"LIFE": "0", "USDT": "0"}


def test_legacy_session_and_yesterdays_closing_observation_stay_unqualified(store):
    now = datetime.now(timezone.utc)
    session = set_session(store, now - timedelta(days=2))
    assert publish(store, session, now, {"BTC": ("0.08", "0.09")})
    result = store.balance_changes(period="session", reporting_timezone="UTC", start_day=None, end_day=None)
    assert result["reason_code"] == "opening_missing"
    assert result["rows"][0]["delta_cash"] is None
    yesterday = now - timedelta(days=1)
    assert publish(store, session, yesterday, {"BTC": ("0.1", "0.1")})
    result = store.balance_changes(period="days", reporting_timezone="UTC", start_day=None, end_day=None)
    assert result["start_day"] == now.date() and result["end_day"] == now.date() + timedelta(days=1)
    assert result["rows"][0]["closing_observed_at"] == yesterday
    assert result["rows"][0]["reason_code"] == "closing_stale"


def test_balance_migration_preserves_existing_daily_cash(store):
    assert publish(store, None, datetime.now(timezone.utc), {"BTC": ("0.1", "0.1")})
    with store.engine.begin() as connection:
        before = connection.execute(text("SELECT * FROM daily_balance_snapshots")).mappings().all()
        assert len(before) == 1
        connection.exec_driver_sql("DROP TABLE session_cash_baselines")
        connection.exec_driver_sql("DROP INDEX idx_daily_balance_snapshots_scope_day")
        connection.execute(text("DELETE FROM hbot_schema_migrations WHERE name = :name"), {"name": MIGRATION})
    bootstrap_postgres(store.engine, auto_migrate=True)
    with store.engine.connect() as connection:
        assert connection.execute(text("SELECT * FROM daily_balance_snapshots")).mappings().all() == before
        assert connection.scalar(text("SELECT count(*) FROM session_cash_baselines")) == 0
        assert connection.scalar(text("SELECT count(*) FROM hbot_schema_migrations WHERE name = :name"),
                                 {"name": MIGRATION}) == 1


def test_dates_use_exact_days_and_verified_environment(store):
    cutoff = datetime(2026, 1, 1, 17, tzinfo=timezone.utc)
    with store.engine.begin() as connection:
        for day, currency, cash, environment in [
            (0, "BTC", "0.1", "demo"), (1, "BTC", "0.08", "demo"),
            (0, "BTC", "9", "live"), (1, "USDT", "0", "demo"),
        ]:
            instant = cutoff + timedelta(days=day, seconds=-1)
            connection.execute(text("""INSERT INTO daily_balance_snapshots
                (account_id, environment, currency, reporting_timezone, day, observed_at, updated_at, connector, source, cash_balance)
                VALUES ('uid', :environment, :currency, 'Asia/Ho_Chi_Minh', :day, :instant, :instant, 'okx', 'okx_account_balance', :cash)"""),
                               dict(environment=environment, currency=currency, cash=cash, day=instant.date(), instant=instant))
    assert publish(store, None, datetime.now(timezone.utc), {"BTC": ("0.08", "0.08")})
    result = store.balance_changes(period="days", reporting_timezone="Asia/Ho_Chi_Minh",
                                   start_day="2026-01-02", end_day="2026-01-03")
    btc, usdt = result["rows"]
    assert btc["delta_cash"] == "-0.02"
    assert btc["opening_observed_at"] == cutoff - timedelta(seconds=1)
    assert usdt["opening_cash"] is None and usdt["closing_cash"] == "0"
    assert usdt["delta_cash"] is None
    with pytest.raises(ValueError, match="future"):
        store.balance_changes(period="days", reporting_timezone="UTC", start_day="9998-01-02", end_day="9998-01-03")


def test_cash_queries_remain_bounded_under_concurrent_history_reads(store):
    with store.engine.begin() as connection:
        connection.execute(text("""INSERT INTO daily_balance_snapshots
            (account_id, environment, currency, reporting_timezone, day, observed_at, updated_at, connector, source, cash_balance)
            SELECT 'uid', 'demo', 'BTC', 'UTC', day::date, day, day, 'okx', 'okx_account_balance', 0.1
            FROM generate_series('2000-01-01'::timestamptz, '2026-10-01'::timestamptz, INTERVAL '1 day') AS day"""))
    assert publish(store, None, datetime.now(timezone.utc), {"BTC": ("0.08", "0.08")})

    def read(_):
        return store.balance_changes(period="days", reporting_timezone="UTC", start_day="2026-09-01", end_day="2026-10-01")

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(read, range(8)))
    assert all(result["rows"][0]["delta_cash"] == "0" for result in results)


@pytest.mark.asyncio
async def test_held_http_comparison_leaves_order_owner_publication_and_live_balances_available(store, run_test_worker):
    now = datetime.now(timezone.utc)
    opening = {"BTC": ("0.1", "0.1"), "USDT": ("10000", "10000")}
    closing = {"BTC": ("0.08", "0.08"), "USDT": ("11300", "11300")}
    assert publish(store, None, now, opening)
    entered, release = Event(), Event()

    def hold(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("SELECT daily_balance_snapshots.day"):
            entered.set()
            assert release.wait(5)

    settings = AdminSettings(True, "operator", "offline-password", basic_auth_enabled=True)
    app = web.Application(middlewares=[admin_middleware(settings)])
    AdminAPI(None, settings, store=store).register(app)
    event.listen(store.engine, "before_cursor_execute", hold)
    try:
        async with TestClient(TestServer(app), headers={
            "Authorization": BasicAuth("operator", "offline-password").encode(),
        }) as client:
            comparison = asyncio.create_task(client.get(ADMIN_PREFIX + "/balances/changes"))
            try:
                assert await run_test_worker(entered.wait, 2)
                assert await asyncio.wait_for(run_test_worker(
                    publish, store, None, datetime.now(timezone.utc), closing), 2)
                response = await asyncio.wait_for(client.get(ADMIN_PREFIX + "/balances"), 2)
                assert response.status == 200
                body = await response.json()
                assert body["accounts"][0]["balances"][0]["cash_balance"] == "0.08"
            finally:
                release.set()
                response = await comparison
            assert response.status == 200
            body = await response.json()
            assert body["rows"][0]["closing_cash"] == "0.1"
            assert body["rows"][0]["delta_cash"] is None
    finally:
        event.remove(store.engine, "before_cursor_execute", hold)


@pytest.mark.parametrize('reverse', [True, False])
def test_conflicting_wallet_tie_defers_entire_opening_until_agreement(store, reverse):
    from hummingbot.cli.admin_observations import capture_reporting

    with store.engine.connect() as connection:
        observed = connection.scalar(text("SELECT clock_timestamp()"))
    session = set_session(store, observed)

    def wallet(amount):
        def balance(value):
            return dict(cash_balance=value, observed_at=observed.timestamp(), source='okx_account_balance',
                        equity=value, available_cash=value, available_equity=value)

        return SimpleNamespace(account_uid='A', trading_environment='demo',
                               account_balance_observations={'BTC': balance('2'), 'USDT': balance(amount)})

    def record(value):
        pairs = [('okx', wallet('1')), ('okx_perpetual', wallet(value))]
        connectors = dict(reversed(pairs) if reverse else pairs)
        core = SimpleNamespace(connector_manager=SimpleNamespace(connectors=connectors), strategy=None)
        reporting = capture_reporting(core, None)
        assert store.store.publish(owner_uuid='owner', owner_generation=1, version=0,
                                   status=dict(running=True, mm_session=session, reporting=reporting, reporting_timezone='UTC'))
        with store.engine.connect() as connection:
            return connection.scalar(text('SELECT balances FROM session_cash_baselines'))

    assert record('100') is None
    baseline = record('1')
    assert baseline['USDT']['cash_balance'] == '1'
    assert baseline['BTC']['cash_balance'] == '2'


@pytest.mark.parametrize('older_last', [True, False])
@pytest.mark.parametrize('tie', [True, False])
def test_session_opening_uses_venue_time_across_wallets(store, monkeypatch, older_last, tie):
    from test.hummingbot.connector.test_okx_account_observations import (
        OkxExchange,
        OkxPerpetualDerivative,
        cash,
        read_wallet,
    )

    from hummingbot.cli.admin_observations import capture_reporting
    from hummingbot.connector import okx_account_observations

    with store.engine.connect() as connection:
        observed = connection.scalar(text('SELECT clock_timestamp()'))
    session = set_session(store, observed)

    async def capture():
        spot = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
        swap = OkxPerpetualDerivative(trading_pairs=[], trading_required=False)
        now = observed.timestamp()
        stamp = int(now * 1000) - 2000
        rows = [(spot, 1, stamp), (swap, 100, stamp if tie else stamp - 500)]
        for i, (connector, amount, tick) in enumerate(rows if older_last else reversed(rows)):
            connector.account_uid = 'A'
            connector.trading_environment = 'demo'
            clock = SimpleNamespace(time=lambda at=now - 1 + i * .1: at)
            monkeypatch.setattr(okx_account_observations, 'time', clock)
            await read_wallet(connector, tick, cash('USDT', amount, tick))
        manager = SimpleNamespace(connectors={'okx': spot, 'okx_perpetual': swap})
        return capture_reporting(SimpleNamespace(connector_manager=manager, strategy=None), None)

    reporting = asyncio.run(capture())
    assert store.store.publish(owner_uuid='owner', owner_generation=1, version=0,
                               status=dict(running=True, mm_session=session, reporting=reporting, reporting_timezone='UTC'))
    with store.engine.connect() as connection:
        result = connection.scalar(text('SELECT balances FROM session_cash_baselines'))
    if tie:
        assert result is None
    else:
        assert result['USDT']['cash_balance'] == '1'


@pytest.mark.parametrize('spot_missing', [True, False])
@pytest.mark.parametrize('newer', [True, False])
def test_session_opening_honors_signed_wallet_omission(store, spot_missing, newer):
    from test.hummingbot.connector.test_okx_account_observations import (
        OkxExchange,
        OkxPerpetualDerivative,
        cash,
        read_wallet,
    )

    from hummingbot.cli.admin_observations import capture_reporting

    with store.engine.connect() as connection:
        observed = connection.scalar(text('SELECT clock_timestamp()'))
    session = set_session(store, observed)

    async def capture():
        spot = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
        swap = OkxPerpetualDerivative(trading_pairs=[], trading_required=False)
        for adapter in (spot, swap):
            adapter.account_uid = 'A'
            adapter.trading_environment = 'demo'
        missing, present = (spot, swap) if spot_missing else (swap, spot)
        stamp = int(observed.timestamp() * 1000) - 1000
        tick = stamp + (50 if newer else -50)
        await read_wallet(present, stamp, cash('LIFE', 500, stamp), cash('USDT', 50, stamp))
        await read_wallet(missing, tick, cash('USDT', 50, tick))
        manager = SimpleNamespace(connectors={'okx': spot, 'okx_perpetual': swap})
        return capture_reporting(SimpleNamespace(connector_manager=manager, strategy=None), None)

    reporting = asyncio.run(capture())
    assert store.store.publish(owner_uuid='owner', owner_generation=1, version=0,
                               status=dict(running=True, mm_session=session, reporting=reporting, reporting_timezone='UTC'))
    with store.engine.connect() as connection:
        result = connection.scalar(text('SELECT balances FROM session_cash_baselines'))
    assert result['USDT']['cash_balance'] == '50'
    assert result['LIFE']['cash_balance'] == ('0' if newer else '500')


@pytest.mark.asyncio
async def test_outbox_does_not_resample_a_covered_day_on_each_wallet_recheck(store, monkeypatch):
    from hummingbot.model import reporting_outbox

    with store.engine.connect() as db:
        observed = db.scalar(text("SELECT clock_timestamp()"))
    session = set_session(store, observed)
    account = dict(account_id="uid", environment="demo")
    balances = [dict(currency=asset, connector="okx", cash_balance="100", source="okx_account_balance",
                     observed_at=observed.timestamp()) for asset in ("LIFE", "USDT")]
    report = dict(active_connectors=["okx"], active_account_bindings={"okx": account},
                  accounts=[dict(account, identity_verified=True, balances=balances)])
    sample = dict(running=True, mm_session=session, reporting_timezone="UTC", reporting=report)
    host = ServiceHost(RuntimeSettings.from_environment({"DATABASE_URL": "postgresql://unused/test"}), asyncio.Event(), None)
    host.owner = SimpleNamespace(owner_uuid="owner", generation=1, store=store.store)
    host.reporting_mode = store.store.reporting_mode = "outbox"
    host.snapshot = lambda *, include_reporting=True: sample
    monkeypatch.setattr(host, "poll_reporting_outbox", lambda: None)

    async def publish_frame(conflict):
        report["balance_conflict"] = conflict
        balances[0]["present_in_latest_snapshot"] = not conflict
        host._last_display = None
        await host.publish_status(0)
        await host._display_publisher.drain()

    await publish_frame(False)
    deadline = host._daily_next_write_at
    for phase in (True, False, True, False):
        # Real balance changes within the same day must not create more outbox
        # deliveries merely because a peer's private allocation is disputed.
        balances[1]["cash_balance"] = str(int(balances[1]["cash_balance"]) - 1)
        await publish_frame(phase)
    with store.engine.connect() as db:
        assert db.scalar(text("SELECT count(*) FROM reporting_outbox")) == 1
        opening = db.scalar(text("SELECT balances FROM session_cash_baselines"))
        assert opening["USDT"]["cash_balance"] == "100"
    assert host._daily_next_write_at == deadline

    host._daily_next_write_at = 0
    await publish_frame(False)
    assert reporting_outbox.drain(store.store)["delivered"] == 2
