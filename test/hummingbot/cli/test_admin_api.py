from contextlib import asynccontextmanager
from datetime import datetime, timezone
from test.hummingbot.client.config.test_mm_profiles import CATALOGUE
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from aiohttp import BasicAuth, web
from aiohttp.test_utils import TestClient, TestServer

from hummingbot.cli.admin_api import ADMIN_PREFIX, AdminAPI, admin_middleware
from hummingbot.client.config.admin_config import AdminSettings
from hummingbot.client.config.mm_profiles import MMProfilesConfig

PAYLOAD = dict(action="start", expected_version=0, market_mode="spot", profile_id="sideways", duration_seconds=60)


@asynccontextmanager
async def client(*, state=None, **host_attributes):
    catalogue = await MMProfilesConfig.load(CATALOGUE)
    settings = AdminSettings(True, "operator", "test-password", basic_auth_enabled=True)
    storage = MagicMock()
    storage.command.return_value = dict(id="command-1", action="start", session_id="session-1", expected_version=0,
                                        effective_version=1, status="accepted", payload=PAYLOAD,
                                        created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc))
    storage.command_by_id.return_value = storage.command.return_value
    host = SimpleNamespace(settings=SimpleNamespace(bot_id="hummingbot"), phase="bootstrapping", store=MagicMock())
    vars(host).update(host_attributes)
    host.store.read.return_value = dict(bot_id="hummingbot", desired_state="running", control_version=1,
                                        acknowledged_version=0, heartbeat_age_s=None, owner_uuid=None, status=None, mm_session=None)
    if state is not None:
        host.store.read.return_value = state
    app = web.Application(middlewares=[admin_middleware(settings)])
    AdminAPI(host, settings, store=storage, catalogue=catalogue).register(app)
    async with TestClient(TestServer(app), headers={"Authorization": BasicAuth("operator", "test-password").encode()}) as http:
        yield http, storage


@pytest.mark.asyncio
@pytest.mark.parametrize(("environment", "session_id", "visible"), [
    ("demo", "stopped-session", True),
    ("live", "stopped-session", False),
    ("demo", "older-session", False),
])
async def test_status_scopes_supervisor_to_process_environment_and_session(monkeypatch, environment, session_id, visible):
    monkeypatch.setattr("hummingbot.cli.admin_api.process_identity",
                        lambda _: dict(trading_environment="demo", revision="revision"))
    scope = dict(order_id="order-1", session_id=session_id)
    state = dict(bot_id="hummingbot", desired_state="stopped", control_version=8, acknowledged_version=8,
                 heartbeat_age_s=None, owner_uuid=None,
                 status=None, mm_session=dict(id="stopped-session", status="stopped", generation=1, step_index=0,
                                              request=dict(market_mode="spot", profile_id="sideways", duration_seconds=60),
                                              config_hash="config", profile_id="sideways", anchors={},
                                              started_at=1000, expires_at=1060, step_expires_at=1060))
    async with client(state=state, active_order_recovery=(environment, scope)) as (http, _):
        response = await http.get(ADMIN_PREFIX + "/status")
        assert response.status == 200
        assert (await response.json())["order_recovery_supervisor"] == (scope if visible else None)


@pytest.mark.asyncio
async def test_http_command_is_accepted_and_exposes_pending_result():
    async with client() as (http, storage):
        response = await http.post(ADMIN_PREFIX + "/commands", headers={"Idempotency-Key": "key-1"}, json=PAYLOAD)
        assert response.status == 202
        data = await response.json()
        assert data["id"] == "command-1" and data["status"] == "accepted"
        assert storage.command.call_args.args == ("key-1", PAYLOAD)
        result = await http.get(ADMIN_PREFIX + "/commands/command-1")
        assert result.status == 200
        assert (await result.json())["status"] == "accepted"


@pytest.mark.asyncio
@pytest.mark.parametrize("updates", [{"market_mode": "margin"}, {"expected_version": True}, {"duration_seconds": -1},
                                     {"action": "pause"}, {"api_key": "not-an-accepted-field"}])
async def test_invalid_http_commands_do_not_reach_storage(updates):
    async with client() as (http, storage):
        response = await http.post(ADMIN_PREFIX + "/commands", headers={"Idempotency-Key": "key-1"}, json={**PAYLOAD, **updates})
        assert response.status == 422
        storage.command.assert_not_called()


@pytest.mark.asyncio
async def test_missing_key_bad_json_and_unknown_receipt():
    async with client() as (http, storage):
        assert (await http.post(ADMIN_PREFIX + "/commands", json=PAYLOAD)).status == 422
        assert (await http.post(ADMIN_PREFIX + "/commands", headers={"Idempotency-Key": "key-1", "Content-Type": "application/json"},
                                data="{broken")).status == 400
        storage.command_by_id.return_value = None
        assert (await http.get(ADMIN_PREFIX + "/commands/missing")).status == 404


@pytest.mark.asyncio
async def test_profiles_and_unknown_owner_status_are_structured():
    async with client() as (http, _):
        profiles = await (await http.get(ADMIN_PREFIX + "/profiles")).json()
        assert profiles["market_modes"] == ["spot", "perpetual", "both"]
        assert "follow_market" in profiles["catalogue"]["profiles"]
        status = await (await http.get(ADMIN_PREFIX + "/status")).json()
        assert not status["owner_available"] and not status["running"]
        assert status["control_version"] == 1


@pytest.mark.asyncio
async def test_balance_changes_http_preserves_cash_and_rejects_invalid_scope():
    from hummingbot.cli.admin_api import ADMIN_PERMISSIONS

    path = ADMIN_PREFIX + "/balances/changes"
    assert ADMIN_PERMISSIONS["GET", path] == "read"
    async with client() as (http, storage):
        now = datetime.now(timezone.utc)
        storage.balance_changes.return_value = dict(
            period="session", start_day=None, end_day=None, reporting_timezone="UTC",
            session_id="session-1", session_started_at=now, account_id="account", environment="demo",
            server_time=now, flow_history="unverified", reason_code=None,
            rows=[dict(currency="BTC", opening_cash="0.1", opening_observed_at=now, closing_cash="0.09999999",
                       closing_observed_at=now, delta_cash="-0.00000001", reason_code=None)],
        )
        assert (await http.get(path, params={"period": "session", "from": "2026-11-19"})).status == 422
        assert (await http.get(path, params={"account_id": "other"})).status == 422
        storage.balance_changes.assert_not_called()
        response = await http.get(path, params={"period": "session"})
        assert response.status == 200
        assert (await response.json())["rows"][0]["delta_cash"] == "-0.00000001"


@pytest.mark.asyncio
async def test_status_explains_legacy_halt_without_raw_errors_or_fabricated_event_time():
    state = dict(bot_id='hummingbot', desired_state='running', control_version=1,
                 acknowledged_version=1, heartbeat_age_s=0, owner_uuid='owner', database_now=1200,
                 status=dict(phase='halted', running=False, mm_session=None), mm_session=None,
                 recovery_summary=dict(halted=True, reason='A required runtime task failed; inspect service availability status.'))
    async with client(state=state) as (http, _):
        response = await http.get(ADMIN_PREFIX + '/status')
        assert response.status == 200
        body = await response.json()
        assert body['recovery']['cause']['reason_code'] == 'runtime_task_failed'
        assert body['recovery']['cause']['occurred_at'] is None
        assert body['operator']['label'] == 'Required trading task stopped'
        assert not body['actions']['start']['allowed']
        assert not body['recovery']['check_available']


@pytest.mark.asyncio
@pytest.mark.parametrize('durable_halt', [None, True], ids=['old-observation', 'durable-halt'])
async def test_status_offers_unscoped_check_only_for_durable_halt(monkeypatch, durable_halt):
    latest = MagicMock(return_value=None)
    monkeypatch.setattr(AdminAPI, 'recovery_store', lambda _: SimpleNamespace(latest=latest))
    state = dict(bot_id='hummingbot', desired_state='stopped', control_version=1, acknowledged_version=1,
                 heartbeat_age_s=0, owner_uuid='owner', database_now=1200,
                 status=dict(phase='halted', running=False, mm_session=None),
                 mm_session=dict(id='stopped-session', status='stopped', generation=1, step_index=0,
                                 request=dict(market_mode='spot', profile_id='sideways', duration_seconds=60),
                                 config_hash='config', profile_id='sideways', anchors={},
                                 started_at=1000, expires_at=1060, step_expires_at=1060),
                 recovery_summary=dict(halted=durable_halt, start_requires_order_review=True))
    async with client(state=state) as (http, _):
        result = await http.get(ADMIN_PREFIX + '/status')
        status = await result.json()
        assert result.status == 200, status
    assert status['actions']['start']['reason_code'] == 'recovery_required'
    assert status['operator']['next_action'] == ('check_recovery' if durable_halt else 'contact_support')
    assert status['recovery']['check_available'] is bool(durable_halt)
    assert latest.call_count == int(bool(durable_halt))


@pytest.mark.asyncio
@pytest.mark.parametrize("token,source", [(None, "admin_api"), ("forged", "admin_api"),
                                          ("process-token", "order_recovery_supervisor")])
async def test_command_source_requires_process_capability(token, source):
    async with client(order_recovery_command_token="process-token") as (http, storage):
        headers = {"Idempotency-Key": "key-1"}
        if token is not None:
            headers["X-Order-Recovery-Command"] = token
        response = await http.post(ADMIN_PREFIX + "/commands", headers=headers, json=PAYLOAD)
        assert response.status == 202
        assert storage.command.call_args.kwargs["source"] == source
        assert "process-token" not in await response.text()


@pytest.mark.asyncio
async def test_only_internal_stop_can_persist_a_private_supervisor_plan():
    payload = dict(action='stop', expected_version=7, session_id='old')
    plan = dict(session_id='old', version=8, attempt='only-internal', expected=[{'id': 'a'}, {'id': 'b'}])
    async with client(order_recovery_command_token='secret', order_recovery_plan=plan) as (http, storage):
        headers = {'Idempotency-Key': 'only-internal-stop'}
        path = ADMIN_PREFIX + '/commands'
        response = await http.post(path, headers=headers, json={**payload, '_supervisor': plan})
        assert response.status == 422
        storage.command.assert_not_called()
        headers['X-Order-Recovery-Command'] = 'secret'
        storage.command.return_value.update(action='stop', payload={**payload, '_supervisor': plan})
        response = await http.post(path, headers=headers, json=payload)
        assert response.status == 202
        assert storage.command.call_args.args[1]['_supervisor'] == plan
        assert (await response.json())['payload'] == payload


@pytest.mark.asyncio
@pytest.mark.parametrize('age', [1, 6])
async def test_status_only_reports_next_buy_estimate_for_current_owner(age):
    from hummingbot.core.spot_outflow_guard import checkpoint_outflow_status

    outflow = checkpoint_outflow_status(dict(
        binding=dict(account_id='account', environment='demo', trading_pair='LIFE-USDT'),
        policy=dict(window_seconds=3600, max_net_outflow_quote='500', fee_allowance_rate='.01', trading_pair='LIFE-USDT'),
        coverage_start_ms=0))
    outflow.update(ready=True, stale=False, observed_at=1000, reason_code=None, buy_allowed=True,
                   recorded_net_outflow_quote='499.90234', reserved_quote='0', remaining_quote='.09766',
                   last_buy_denial='spot_outflow_limit', next_buy_required_quote='63.66', next_buy_at_ms=1015000,
                   pacing_limit_quote='125', pacing_window_ms=900000)
    state = dict(bot_id='hummingbot', desired_state='running', control_version=1, acknowledged_version=1,
                 heartbeat_age_s=age, owner_uuid='owner', status=dict(spot_outflow=outflow), mm_session=None)
    async with client(state=state) as (http, _):
        response = await http.get(ADMIN_PREFIX + '/status')
        assert response.status == 200
        result = (await response.json())['spot_outflow']
        assert result['next_buy_required_quote'] == ('63.66' if age == 1 else None)
        assert result['next_buy_at_ms'] == (1015000 if age == 1 else None)
        assert result['pacing_limit_quote'] == '125'
        assert result['stale'] is (age > 5)


@pytest.mark.asyncio
async def test_spot_outflow_review_requires_explicit_confirmation_and_retry_identity():
    path = ADMIN_PREFIX + '/risk/spot-outflow'
    review = dict(expected_version=12, expected_catalogue_hash='a' * 64, review_id='b' * 64, environment='demo',
                  trading_pair='BTC-USDT', window_seconds=3600, previous_limit_quote='500', limit_quote='1000')
    async with client() as (http, storage):
        storage.review_outflow_limit.return_value = review
        response = await http.get(path)
        assert response.status == 200 and await response.json() == review
        headers = {'Idempotency-Key': 'retry-1'}
        payload = dict(review, confirm=True)
        assert (await http.post(path + '/confirm', json=payload)).status == 422
        for invalid in [review, dict(review, confirm=1), dict(review, confirm=False), dict(payload, account_id='untrusted'),
                        dict(payload, buy_limit=None), dict(payload, buy_limit=False), dict(payload, buy_limit='off')]:
            assert (await http.post(path + '/confirm', json=invalid, headers=headers)).status == 422
        storage.confirm_outflow_limit.assert_not_called()
        receipt = dict(review, effective_version=13, id='operation')
        storage.confirm_outflow_limit.return_value = receipt
        response = await http.post(path + '/confirm', json=payload, headers=headers)
        assert response.status == 200 and await response.json() == receipt
        assert storage.confirm_outflow_limit.call_args.args[:2] == ('retry-1', payload)
