"""Optional observation failures must not stop a healthy trading owner."""
import asyncio
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import BasicAuth
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy.exc import OperationalError

from hummingbot.cli.service import ServiceHost, create_service_app
from hummingbot.client.config.admin_config import AdminSettings
from hummingbot.client.config.runtime_config import RuntimeSettings


def host():
    item = ServiceHost(RuntimeSettings.from_environment({"DATABASE_URL": "postgresql://unused/test"}),
                       asyncio.Event(), MagicMock())
    core = SimpleNamespace(connector_manager=SimpleNamespace(connectors={}), strategy=None,
                           get_status=lambda: {"strategy_running": False, "clock_running": False})
    item.hb = SimpleNamespace(trading_core=core)
    return item


def test_outflow_snapshot_uses_decimal_strings_and_utc_without_a_custom_encoder():
    from hummingbot.core.spot_outflow import SpotOutflowConfig, SpotOutflowProjection
    from hummingbot.core.spot_outflow_guard import SpotOutflowGuard
    item = host()
    owner = MagicMock()
    owner.spot_outflow = SpotOutflowGuard(owner, dict(window_seconds=10, max_net_outflow_quote="100",
                                                      fee_allowance_rate=".01", trading_pair="LIFE-USDT"))
    owner.spot_outflow.projection = SpotOutflowProjection(
        SpotOutflowConfig(window_seconds=10, max_net_outflow_quote="100", fee_allowance_rate=".01"),
        "LIFE-USDT", coverage_start_ms=0)
    owner.spot_outflow.projection.advance(20000)
    owner.spot_outflow.reason_code = None
    item.owner = owner
    result = item.snapshot()
    json.dumps(result, allow_nan=False)
    assert result["spot_outflow"]["remaining_quote"] == "100"
    assert result["spot_outflow"]["observed_at"] == "1970-01-01T00:00:20Z"


@pytest.mark.asyncio
async def test_final_shutdown_snapshot_persists_drawdown_as_json_without_a_custom_serializer():
    from test.hummingbot.strategy_v2.test_mm_drawdown import runner

    from hummingbot.core.mm_drawdown import checkpoint_drawdown_status
    item = host()
    item.observations.drawdown = checkpoint_drawdown_status(runner().mm_drawdown_checkpoint())
    item.owner = MagicMock(owner_uuid="owner", generation=1)
    item.owner.check_owner.return_value = {"control_version": 1}
    item.owner.store.publish.side_effect = lambda **fields: json.dumps(fields["status"], allow_nan=False)
    item.stop_core = AsyncMock(return_value=True)
    assert await item.close()
    status = item.owner.store.publish.call_args.kwargs["status"]["mm_drawdown"]
    assert status["global_peak_quote"] == "0" and status["global_pnl_quote"] is None
    item.owner.release.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', ['drawdown_global_limit', None])
async def test_risk_stop_queues_halt_before_its_shutdown_write(reason):
    item = host()
    entered, release = asyncio.Event(), asyncio.Event()

    async def write(deadline):
        entered.set()
        await release.wait()
        return True

    item.owner = MagicMock(allow_new_orders=True, flush_shutdown_risk=AsyncMock(side_effect=write))
    item.hb.trading_core._is_running = False
    item.strategy_stop(mm_drawdown_reason=reason)
    assert not item.owner.allow_new_orders and not item.running and item.halt_requested
    item.owner.require_recovery.assert_called_once_with(
        reason or 'The strategy requested a risk stop; operator review is required.')
    item.owner.flush_shutdown_risk.assert_not_awaited()
    stopped = asyncio.create_task(item.stop_core())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert not stopped.done()
    finally:
        release.set()
        assert await asyncio.wait_for(stopped, 2)
    item.owner.flush_shutdown_risk.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('stored', [False, True])
async def test_idle_runtime_cannot_finish_stop_before_pending_halt_is_stored(stored):
    item = host()
    item.hb.trading_core._is_running = False
    item.owner = MagicMock(has_pending_halt=True, flush_shutdown_risk=AsyncMock(return_value=stored))
    assert await item.stop_core() is stored
    assert not item.owner.allow_new_orders


@pytest.mark.asyncio
async def test_stop_has_bounded_liveness_budget_while_waiting_for_halt(monkeypatch):
    item = host()
    item.hb.trading_core._is_running = False
    item.owner = MagicMock(has_pending_halt=True)
    entered, release = asyncio.Event(), asyncio.Event()
    now = time.monotonic()
    monkeypatch.setattr('hummingbot.cli.service.time', SimpleNamespace(monotonic=lambda: now))
    item.observer_progress_at = now
    request = SimpleNamespace(path='/live')

    async def flush(deadline):
        entered.set()
        await release.wait()
        return True

    item.owner.flush_shutdown_risk = AsyncMock(side_effect=flush)
    stopping = asyncio.create_task(item.stop_core())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        now += 5.1
        assert (await item.health(request)).status == 200
        now = item.observer_wait_until + .1
        assert (await item.health(request)).status == 503
    finally:
        release.set()
        assert await asyncio.wait_for(stopping, 1)
    assert item.observer_wait_until is None
    assert (await item.health(request)).status == 200


def test_reporting_failure_preserves_control_snapshot_but_invalidates_old_observations(monkeypatch):
    item = host()
    item.observations.reporting = {"accounts": [{"account_id": "a", "environment": "demo", "balances": []}]}

    def broken(*args):
        raise ValueError("private-input-must-not-leak")

    monkeypatch.setattr("hummingbot.cli.admin_observations.capture_reporting", broken)
    value = item.snapshot()
    assert value["engine"]["strategy_running"] is False
    assert value["reporting_unavailable"] is True
    assert value["availability"]["incidents"][0]["reason_code"] == "reporting_unavailable"
    assert "private-input" not in json.dumps(value)
    monkeypatch.setattr("hummingbot.cli.admin_observations.capture_reporting", lambda *args: {})
    assert not item.snapshot()["reporting_unavailable"]
    assert item.snapshot()["availability"]["incidents"] == []


@pytest.mark.asyncio
async def test_failed_observational_claim_retries_without_stopping_owner_or_losing_reason(monkeypatch):
    item = host()
    item.store, item.owner = MagicMock(), MagicMock()
    item.owner._read_owner_async = AsyncMock()
    claim = MagicMock(side_effect=[ValueError("secret"), None])
    monkeypatch.setattr("hummingbot.model.admin_store.AdminStore.claim_check", claim)
    await item.poll_reconciliation()
    await item.reconciliation_task
    item.owner._read_owner_async.assert_awaited_once_with(identity_only=True)
    assert item.availability.snapshot()["incidents"][0]["reason_code"] == "reconciliation_unavailable"
    assert item.next_check_poll > time.monotonic()
    await item.poll_reconciliation()
    assert claim.call_count == 1
    item.next_check_poll = 0
    await item.poll_reconciliation()
    await item.reconciliation_task
    assert item.availability.snapshot()["incidents"] == []
    item.owner.require_recovery.assert_not_called()
    assert not item.stop.is_set()


@pytest.mark.asyncio
async def test_liveness_reports_stalled_observer_but_not_deliberate_wait():
    item = host()
    item.bootstrapped = True
    item.phase = "waiting_for_mm_readiness"
    item.observer_progress_at = time.monotonic()
    assert (await item.health(SimpleNamespace(path="/live"))).status == 200
    assert (await item.health(SimpleNamespace(path="/ready"))).status == 503
    item.observer_progress_at -= 10
    assert (await item.health(SimpleNamespace(path="/live"))).status == 503


@pytest.mark.asyncio
async def test_database_unavailable_status_keeps_local_diagnostics_without_inventing_control_state():
    item = host()
    item.store = MagicMock()
    item.store.read.side_effect = OperationalError("query", {}, RuntimeError("private-dsn"))
    settings = AdminSettings(True, "operator", "test-password", basic_auth_enabled=True)
    async with TestClient(TestServer(create_service_app(item, settings)), headers={
            "Authorization": BasicAuth("operator", "test-password").encode()}) as client:
        response = await client.get("/api/v1/admin/status")
        value = await response.json()
        assert response.status == 503
        assert value["service"]["state_source"] == "process"
        assert not value["service"]["persisted_state_available"]
        assert value["service"]["observed_at"].endswith("Z")
        assert "control_version" not in value and "private-dsn" not in json.dumps(value)
        assert (await client.get("/live")).status == 200


@pytest.mark.asyncio
async def test_failed_controller_task_halts_instead_of_waiting_forever(monkeypatch):
    from test.hummingbot.strategy_v2.controllers.test_life_mm import configuration, make_controller
    item = host()
    controller, _ = make_controller(configuration())
    controller.on_start = AsyncMock(side_effect=RuntimeError("private-error"))
    controller.start()
    await controller.wait_closed()
    core = item.hb.trading_core
    core.strategy = SimpleNamespace(controllers={controller.config.id: controller}, drawdown_exited_controllers=[])
    core.trade_fill_db = SimpleNamespace(persistence_healthy=True)
    core._strategy_running = True
    item.running, item.applied_version = True, 0
    row = dict(control_version=0, config_type="controller", config_file_path="test.yml", desired_state="running",
               recovery_state={}, mm_session=None)
    item.owner = MagicMock(_require_recovery_async=AsyncMock())
    item.owner.try_acquire.return_value = True
    item.owner.check_owner.return_value = row
    item.owner.observe_state = AsyncMock(side_effect=item.owner.check_owner)
    item.owner.observe_halt = AsyncMock(return_value=False)
    item.owner.allow_new_orders = True
    item.stop_core = AsyncMock(return_value=True)
    item.poll_reconciliation = AsyncMock()
    item.poll_funding = MagicMock()
    monkeypatch.setattr("hummingbot.core.order_submission_guard.install_guard", lambda owner: None)
    await item.observe_once()
    item.owner._require_recovery_async.assert_awaited_once()
    evidence = item.owner._require_recovery_async.call_args.kwargs
    assert evidence['runtime_reason'] == 'controller_task_stopped'
    assert evidence['component'] == 'controller' and evidence['task'] == '_control_loop_task'
    item.stop_core.assert_awaited_once()
    assert item.phase == "halted"
    assert item.availability.snapshot()["incidents"][0]["operator_action_required"]


@pytest.mark.asyncio
@pytest.mark.parametrize('gate_closed_by', ['cancel_timeout', 'shutdown', 'unexpected'])
@pytest.mark.parametrize('recorder_healthy,strategy_running', [(True, True), (False, True), (True, False)])
async def test_closed_order_gate_during_admission_preserves_the_actual_health_outcome(
        monkeypatch, gate_closed_by, recorder_healthy, strategy_running):
    from hummingbot.core.bot_ownership import BotOwnership
    from hummingbot.core.mm_session import MMSession

    item = host()
    core = item.hb.trading_core
    core.trade_fill_db = SimpleNamespace(persistence_healthy=recorder_healthy)
    core._strategy_running = strategy_running
    item.running, item.applied_version = True, 1
    item.applied_mm_identity = ('session', 0)
    session = SimpleNamespace(id='session', generation=0, expires_at=None, step_expires_at=None, status='running',
                              request=SimpleNamespace(market_mode='spot'), catalogue=SimpleNamespace(markets={}))
    monkeypatch.setattr(MMSession, 'model_validate', lambda _: session)
    item.prepare_next_random_profile = MagicMock()
    row = dict(control_version=1, config_type='mm-session', config_file_path='mm.yml', desired_state='running',
               recovery_state={}, mm_session={'id': 'session'})
    item.owner = BotOwnership(MagicMock(), 'hummingbot', stopping=item.stop.is_set)
    item.owner.connection = MagicMock()
    item.owner.allow_new_orders = True
    item.owner._require_recovery_async = AsyncMock()
    item.owner.automatic_recovery.poll = MagicMock()
    item.owner.observe_state = AsyncMock(return_value=row)
    item.owner.observe_halt = AsyncMock(return_value=False)
    item.confirmed_runtime_problem = AsyncMock(return_value=None)
    item.stop_core = AsyncMock(return_value=True)
    item.publish_status = AsyncMock()
    item.poll_reconciliation = AsyncMock()
    item.poll_funding = MagicMock()
    monkeypatch.setattr("hummingbot.core.order_submission_guard.install_guard", lambda owner: None)

    def close_gate():
        if gate_closed_by == 'shutdown':
            item.stop.set()
            item.owner.begin_shutdown()
        else:
            item.owner.allow_new_orders = False
            if gate_closed_by == 'cancel_timeout':
                item.owner.automatic_recovery.status.update(phase='reconciling', reason_code='cancel_outcome_unknown')
            else:
                # A signal arriving after an unexplained closure must not disguise it as a clean shutdown.
                item.stop.set()

    async def admit():
        asyncio.get_running_loop().call_soon(close_gate)
        await asyncio.sleep(0)
        return False

    item.admit_mm_session = admit
    await item.observe_once()
    assert not item.owner.allow_new_orders
    if not recorder_healthy or not strategy_running or gate_closed_by == 'unexpected':
        item.owner._require_recovery_async.assert_awaited_once_with(
            'Trading/recorder health requires reconciliation.', retry=False)
        item.stop_core.assert_awaited_once()
        assert item.phase == 'halted'
    else:
        item.owner._require_recovery_async.assert_not_awaited()
        item.stop_core.assert_not_awaited()
        if gate_closed_by == 'shutdown':
            assert item.phase == 'stopping'
            assert (await item.health(SimpleNamespace(path='/ready'))).status == 503
            item.publish_status.assert_not_awaited()
        else:
            assert item.running and item.phase == 'reconciling_orders'


def test_optional_engine_detail_failure_retains_only_known_control_flags(monkeypatch):
    item = host()
    core = item.hb.trading_core
    core.get_status = MagicMock(side_effect=ValueError("private-detail"))
    core._strategy_running = True
    value = item.snapshot()
    assert value["engine"] == {"strategy_running": True, "clock_running": None}
    assert "private-detail" not in json.dumps(value)


@pytest.mark.asyncio
async def test_queued_order_is_blocked_after_task_failure_but_cancellation_is_allowed(monkeypatch):
    from hummingbot.core import order_submission_guard as gates
    from hummingbot.core.bot_ownership import BotOwnership
    from hummingbot.core.order_submission_guard import SubmissionBlocked
    owner = BotOwnership(MagicMock(), "hummingbot")
    owner.connection = SimpleNamespace(closed=False, invalidated=False)
    monkeypatch.setattr(gates, 'active_guard', lambda: owner)
    owner.allow_new_orders = True
    owner.version, owner.config_file_path = 1, 'test.yml'
    row = dict(desired_state='running', control_version=owner.version, config_file_path=owner.config_file_path,
               recovery_state={})
    owner._read_owner = MagicMock(return_value=row)
    reader = owner.engine.connect.return_value
    reader.execute.return_value.mappings.return_value.first.return_value = row
    owner.observe_state = AsyncMock(return_value={'owner_present': 1})
    owner.runtime_ready_check = lambda: False
    order = SimpleNamespace(client_order_id='queued', is_pending_create=True)
    connector = SimpleNamespace(in_flight_orders={'queued': order})
    with pytest.raises(SubmissionBlocked, match='runtime task is not healthy'):
        owner.before_order(connector, order)
    with pytest.raises(SubmissionBlocked, match='runtime task is not healthy'):
        await owner.authorize_rest(SimpleNamespace(url="https://www.okx.com/api/v5/trade/order",
                                                   data=json.dumps({'clOrdId': order.client_order_id}), headers={}))
    reader.execute.assert_called_once()
    assert not owner.sent_intents
    owner.observe_state.assert_not_awaited()
    assert await owner.authorize_rest(SimpleNamespace(url="https://www.okx.com/api/v5/trade/cancel-order")) is None
    owner.observe_state.assert_awaited_once_with(identity_only=True)


def test_declared_initialization_wait_does_not_look_like_a_stalled_task():
    item = host()
    core = item.hb.trading_core
    controller = SimpleNamespace(config=SimpleNamespace(manual_kill_switch=False), _control_error=None,
                                 processed_data={}, _control_progress_at=time.monotonic() - 10,
                                 update_interval=1, _control_wait_until=time.monotonic() + 2)
    core.strategy = SimpleNamespace(controllers={"id": controller})
    assert item.runtime_problem() is None
    controller._control_wait_until = None
    assert item.runtime_problem() == "controller_task_stalled"


@pytest.mark.asyncio
async def test_reconciled_startup_does_not_wait_for_observer_running_ack():
    item = host()
    item.phase, item.running = "starting", False
    item.owner = SimpleNamespace(allow_new_orders=True)
    task = asyncio.create_task(asyncio.sleep(100))
    item.hb.trading_core._clock_task = task
    try:
        assert item.runtime_healthy()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_slow_optional_claim_is_single_flight_and_does_not_block_owner_poll(monkeypatch):
    item = host()
    item.store, item.owner = MagicMock(), MagicMock()
    release = threading.Event()

    def claim(*args):
        release.wait(2)
        return None

    monkeypatch.setattr("hummingbot.model.admin_store.AdminStore.claim_check", claim)
    try:
        await asyncio.wait_for(item.poll_reconciliation(), .1)
        task = item.reconciliation_task
        await item.poll_reconciliation()
        assert item.reconciliation_task is task
        assert (await item.health(SimpleNamespace(path="/live"))).status == 200
    finally:
        release.set()
        await item.reconciliation_task


@pytest.mark.asyncio
async def test_optional_claim_failure_cannot_hide_lost_ownership(monkeypatch):
    from hummingbot.core.bot_ownership import OwnershipLost
    item = host()
    item.store, item.owner = MagicMock(), MagicMock()
    item.owner._read_owner_async = AsyncMock(side_effect=OwnershipLost("owner lost"))
    monkeypatch.setattr("hummingbot.model.admin_store.AdminStore.claim_check", MagicMock(side_effect=OSError()))
    await item.poll_reconciliation()
    with pytest.raises(OwnershipLost):
        await item.reconciliation_task
    with pytest.raises(OwnershipLost):
        await item.poll_reconciliation()


@pytest.mark.asyncio
async def test_daily_persistence_is_cadenced_but_new_currencies_are_not_hidden():
    item = host()
    item.owner = MagicMock()
    item.owner.store.publish.return_value = True
    observation = dict(account_id="account", environment="demo", identity_verified=True, balances=[dict(
        currency="USDT", observed_at=time.time(), present_in_latest_snapshot=True)])
    status = dict(reporting={"accounts": [observation]}, reporting_timezone="UTC")
    item.snapshot = lambda: status
    await item.publish_status(1)
    await item.publish_status(1)
    observation["balances"].append(dict(currency="LIFE", observed_at=time.time(), present_in_latest_snapshot=True))
    await item.publish_status(1)
    await item.publish_status(1)
    assert [call.kwargs["save_balances"] for call in item.owner.store.publish.call_args_list] == [True, False, True, False]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,expected", [("ValueError", "ValueError"), ("TimeoutError", "TimeoutError"),
                                           ("capture_deferred", "capture_deferred"), ("private Sql data", "-")])
async def test_optional_snapshot_error_retains_reason_and_backs_off_instead_of_retrying_each_tick(caplog, kind, expected):
    item = host()
    item.owner = MagicMock()
    item.poll_reporting_outbox = MagicMock()
    item.snapshot = lambda: {}

    def publish(**kwargs):
        if kwargs["save_balances"]:
            kwargs["status"]["daily_snapshot_error"] = kind
        return True

    item.owner.store.publish.side_effect = publish
    await item.publish_status(1)
    await item.publish_status(1)
    assert [call.kwargs["save_balances"] for call in item.owner.store.publish.call_args_list] == [True, False]
    assert item.availability.snapshot()["incidents"][0]["reason_code"] == "daily_snapshot_unavailable"
    incident, = [r for r in caplog.records if getattr(r, "event", "") == "service_incident"]
    assert incident.error_type == expected
    assert "private Sql data" not in caplog.text


@pytest.mark.asyncio
async def test_checkpoint_day_rollover_and_fenced_rejection_do_not_hide_first_observation():
    item = host()
    item.owner = MagicMock()
    item.owner.store.publish.side_effect = [False, True, True, True]
    balance = dict(currency="USDT", observed_at=1793030399)
    item.snapshot = lambda: dict(reporting_timezone="UTC", reporting={"accounts": [dict(
        account_id="account", environment="demo", identity_verified=True, balances=[balance])]})
    await item.publish_status(1)
    await item.publish_status(1)
    await item.publish_status(1)
    balance["observed_at"] += 86400
    await item.publish_status(1)
    assert [call.kwargs["save_balances"] for call in item.owner.store.publish.call_args_list] == [True, True, False, True]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["legacy", "outbox"])
async def test_final_shutdown_with_live_decimal_liquidity_uses_normal_publication_format(mode):
    from decimal import Decimal
    item = host()
    item.reporting_mode = mode
    item.mm_liquidity_state = dict(session_id='session', observed_at=1000.5,
                                   markets={'spot': dict(bid_notional=Decimal('1.123456789012345678901234'),
                                                         best_bid=Decimal('.099'))})
    item.owner = MagicMock(owner_uuid='owner', generation=1)
    item.owner.check_owner.return_value = {'control_version': 1}
    item.owner.store.publish.side_effect = lambda **fields: json.dumps(fields['status'], allow_nan=False)
    item.stop_core = AsyncMock(return_value=True)
    assert await item.close()
    control = item.owner.store.publish.call_args.kwargs['status']
    if mode == 'legacy':
        value = control['mm_liquidity']
        assert value['markets']['spot']['bid_notional'] == '1.123456789012345678901234'
    else:
        assert 'mm_liquidity' not in control
        value = item.owner.store.publish_display.call_args.args[0]['display']['mm_liquidity']
        assert value['markets']['spot']['bid_notional'] == Decimal('1.123456789012345678901234')
    assert value['observed_at'] == 1000.5
    item.owner.release.assert_called_once()


@pytest.mark.asyncio
async def test_outflow_poll_does_not_duplicate_an_owner_rebuild():
    from hummingbot.core.spot_outflow_guard import SpotOutflowGuard
    item = host()
    guard = SpotOutflowGuard(MagicMock(), dict(window_seconds=86400, max_net_outflow_quote='100',
                                               fee_allowance_rate='.01', trading_pair='LIFE-USDT'))
    guard.initializing = True
    guard.initialize = AsyncMock()
    guard.reconcile_terminal = AsyncMock()
    item.owner = SimpleNamespace(spot_outflow=guard)
    item.poll_outflow()
    await asyncio.sleep(0)
    if item.outflow_task is not None:
        await item.outflow_task
    guard.initialize.assert_not_awaited()
    guard.reconcile_terminal.assert_not_awaited()
    assert item.outflow_task is None


@pytest.mark.asyncio
async def test_failed_outflow_rebuild_checks_ownership_asynchronously_and_retries():
    from sqlalchemy.exc import TimeoutError as PoolTimeout

    from hummingbot.core.spot_outflow_guard import SpotOutflowGuard

    item = host()
    item.owner = SimpleNamespace(_read_owner_async=AsyncMock())
    guard = SpotOutflowGuard(item.owner, dict(window_seconds=86400, max_net_outflow_quote='100',
                                              fee_allowance_rate='.01', trading_pair='LIFE-USDT'))
    item.owner.spot_outflow = guard
    item.hb.trading_core.trade_fill_db = SimpleNamespace(assert_persistence_healthy=MagicMock())
    guard.initialize = AsyncMock(side_effect=PoolTimeout('Pool in use'))
    item.poll_outflow()
    await item.outflow_task
    item.owner._read_owner_async.assert_awaited_once_with(identity_only=True)
    assert guard.reason_code == 'spot_outflow_observation_unavailable'
    assert item._outflow_retry_at > 0
    assert not item.stop.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('arrival_during_proof', [False, True])
async def test_unattempted_terminal_work_keeps_buy_blocked_without_failure_backoff(arrival_during_proof):
    from test.hummingbot.core.test_spot_outflow_fairness import guard_with_pending

    item = host()
    guard = guard_with_pending(1 if arrival_during_proof else 9)
    guard.projection = SimpleNamespace(reason=lambda: None)
    guard.reason_code = None
    guard._identity_matches = lambda: True
    guard._confirm_committed_fill = AsyncMock(return_value=False)
    attempts = []

    async def confirm(identity):
        attempts.append(identity)
        if arrival_during_proof and len(attempts) == 1:
            guard.orders['arriving'] = (None, SimpleNamespace(is_done=True))
            guard.mark_terminal_pending('arriving')
        return True

    guard._confirm = confirm
    item.owner = SimpleNamespace(spot_outflow=guard)
    # A prior failed proof has recovered. New, unattempted work must not inherit
    # its exponential backoff, nor be described as an unavailable observation.
    for _ in range(6):
        item.availability.fail('spot_outflow', 'spot_outflow_terminal_order_read', retry=True)
    before = time.monotonic()
    item.poll_outflow()
    await item.outflow_task
    assert len(attempts) == (1 if arrival_during_proof else 4)
    assert guard.terminal_pending and guard.orders  # No unproven reservation released.
    assert not guard.preview(None, 1, 1)  # BUY still waits for terminal proof.
    assert not item.availability.snapshot()['incidents']
    assert item.next_outflow_poll <= before + 1.1
    for _ in range(2):
        item.next_outflow_poll = 0
        item.poll_outflow()
        await item.outflow_task
    assert not guard.terminal_pending and not guard.orders


@pytest.mark.asyncio
async def test_actual_terminal_proof_failure_keeps_incident_and_retry_backoff():
    from test.hummingbot.core.test_spot_outflow_fairness import guard_with_pending

    item = host()
    guard = guard_with_pending(9)
    guard.projection = SimpleNamespace(reason=lambda: None)
    guard.reason_code = None
    guard._identity_matches = lambda: True
    guard._confirm_committed_fill = AsyncMock(return_value=False)

    async def confirm(identity):
        guard.terminal_stages[identity] = 'order_read'
        raise OSError('private remote payload')

    guard._confirm = confirm
    item.owner = SimpleNamespace(spot_outflow=guard)
    for _ in range(5):
        item.availability.fail('spot_outflow', 'spot_outflow_terminal_order_read', retry=True)
    before = time.monotonic()
    item.poll_outflow()
    await item.outflow_task
    incident, = item.availability.snapshot()['incidents']
    assert incident['reason_code'] == 'spot_outflow_terminal_order_read'
    assert item.next_outflow_poll > before + 20
    assert len(guard.terminal_pending) == 9 and len(guard.terminal_failures) == 4


@pytest.mark.asyncio
async def test_terminal_notification_keeps_one_worker_and_respects_failure_backoff():
    from hummingbot.core.spot_outflow_guard import SpotOutflowGuard

    item = host()
    guard = SpotOutflowGuard(
        None, dict(window_seconds=60, max_net_outflow_quote='100', fee_allowance_rate='.01', trading_pair='LIFE-USDT'),
        on_terminal_pending=item.poll_outflow,
    )
    item.owner = SimpleNamespace(spot_outflow=guard, allow_new_orders=True)
    item.running = True
    item.next_outflow_poll = time.monotonic() + 60
    guard.projection = SimpleNamespace()
    guard._confirm_committed_fill = AsyncMock(return_value=False)
    started, fail = asyncio.Event(), asyncio.Event()

    async def confirm(identity):
        started.set()
        await fail.wait()
        raise OSError('offline proof failure')

    guard._confirm = confirm
    connector = object()
    order = SimpleNamespace(client_order_id='one', is_done=True)
    guard.orders['one'] = (connector, order)
    guard.terminal_committed(connector, SimpleNamespace(client_order_id='one', is_done=True))
    assert item.outflow_task is None
    guard.terminal_committed(connector, order)
    task = item.outflow_task
    assert task is not None
    try:
        await asyncio.wait_for(started.wait(), 2)
        item.poll_outflow(terminal_guard=guard)
        assert item.outflow_task is task
        fail.set()
        await task
        assert item.next_outflow_poll > time.monotonic() and set(guard.terminal_pending) == {'one'}
        item.poll_outflow(terminal_guard=guard)
        assert item.outflow_task is task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['arriving', 'burst', 'backlog', 'continuous', 'saturated', 'stopping', 'replaced', 'denied', 'failure'])
async def test_live_outflow_drains_a_ladder_without_waiting_for_poll(case):
    from test.hummingbot.core.test_spot_outflow_fairness import guard_with_pending

    from hummingbot.client.config.mm_profiles import MAX_MM_QUOTE_LEVELS_PER_SIDE
    from hummingbot.core.spot_outflow_guard import TERMINAL_BATCH_SIZE

    item = host()
    initial = {'backlog': 10, 'saturated': TERMINAL_BATCH_SIZE}.get(case, 1)
    guard = guard_with_pending(initial)
    guard._on_terminal_pending = item.poll_outflow
    guard.projection = SimpleNamespace(reason=lambda: None)
    guard.reason_code = None
    guard._identity_matches = lambda: True
    guard._confirm_committed_fill = AsyncMock(return_value=False)
    attempts = []
    item.owner = SimpleNamespace(spot_outflow=guard, allow_new_orders=True)
    item.running = True
    controller = MagicMock()
    item._mm_controllers = lambda: [controller]

    async def confirm(identity):
        attempts.append(identity)
        if case != 'backlog' and (case in ('continuous', 'saturated') or len(attempts) == 1):
            for index in range(9 if case == 'burst' else 1):
                added = f'arriving-{len(attempts)}-{index}'
                guard.orders[added] = (None, SimpleNamespace(is_done=True))
                guard.mark_terminal_pending(added)
        if case == 'stopping':
            item.stop.set()
        elif case == 'replaced':
            item.owner.spot_outflow = None
        elif case == 'denied':
            item.owner.allow_new_orders = False
        elif case == 'failure':
            raise OSError('unverified proof')
        return True

    guard._confirm = confirm
    item.poll_outflow()
    await item.outflow_task
    # Bound sparse arrivals by turns and a saturated stream by identities.
    if case in ('continuous', 'saturated'):
        turns = (MAX_MM_QUOTE_LEVELS_PER_SIDE + TERMINAL_BATCH_SIZE - 1) // TERMINAL_BATCH_SIZE
        expected = initial + (turns if case == 'continuous' else MAX_MM_QUOTE_LEVELS_PER_SIDE)
        assert len(guard.terminal_pending) == initial
    else:
        expected = {'arriving': 2, 'burst': 10, 'backlog': 10}.get(case, 1)
    assert len(set(attempts)) == len(attempts) == expected
    if case in ('arriving', 'burst', 'backlog'):
        assert not guard.terminal_pending
        controller.notify_spot_outflow_ready.assert_called_once_with('LIFE-USDT')
    elif case == 'failure':
        assert item._outflow_retry_at > time.monotonic()
        assert len(guard.terminal_pending) == 2
        controller.notify_spot_outflow_ready.assert_not_called()
    else:
        assert guard.preview_with_reason(None, 1, 1) == (None, 'spot_outflow_reconciling')
        controller.notify_spot_outflow_ready.assert_not_called()


@pytest.mark.asyncio
async def test_live_outflow_new_cancel_uses_idle_worker_during_first_proof():
    from test.hummingbot.core.test_spot_outflow_fairness import guard_with_pending

    item = host()
    guard = guard_with_pending(1)
    guard._on_terminal_pending = item.poll_outflow
    guard.projection = SimpleNamespace(reason=lambda: None)
    guard.reason_code = None
    item.owner = SimpleNamespace(spot_outflow=guard, allow_new_orders=True)
    item.running = True
    controller = MagicMock()
    item._mm_controllers = lambda: [controller]
    first, peers, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    started = []

    async def confirm(identity):
        started.append(identity)
        first.set()
        if len(started) == 3:
            peers.set()
        await release.wait()
        return True

    guard._confirm = confirm
    item.poll_outflow()
    try:
        await asyncio.wait_for(first.wait(), 2)
        for key in ('second', 'third', 'fourth'):
            guard.orders[key] = guard.orders['order-0']
            guard.mark_terminal_pending(key)
            guard.mark_terminal_pending(key)
        await asyncio.wait_for(peers.wait(), 1)
        assert started == ['order-0', 'second', 'third']
        controller.notify_spot_outflow_ready.assert_not_called()
        assert len(guard.terminal_pending) == 4
    finally:
        release.set()
        await item.outflow_task
    assert started == ['order-0', 'second', 'third', 'fourth']
    assert not guard.terminal_pending
    controller.notify_spot_outflow_ready.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('sibling', ['commit', 'failed', 'unattempted'])
async def test_terminal_commit_during_local_retry_preserves_other_proofs(sibling):
    from test.hummingbot.core.test_spot_outflow_fairness import guard_with_pending

    from hummingbot.core.data_type.in_flight_order import OrderState

    item = host()
    guard = guard_with_pending(2)
    item.owner = SimpleNamespace(spot_outflow=guard, allow_new_orders=True)
    item.running = True
    controller = MagicMock()
    item._mm_controllers = lambda: [controller]
    guard._on_terminal_pending = item.poll_outflow
    guard.reason_code = None
    guard.projection = SimpleNamespace()
    guard._confirm = AsyncMock()
    first, other = guard.orders
    for key, (_, order) in guard.orders.items():
        order.client_order_id = key
        order.current_state = OrderState.FILLED
        if key == first or sibling == 'commit':
            guard.terminal_failures[key] = ('recording', 'not_terminal')
        elif sibling == 'failed':
            guard.terminal_failures[key] = ('order_read', 'OSError')
    until = item.next_outflow_poll = item._outflow_retry_at = time.monotonic() + 20

    async def confirm(key):
        if key == first and sibling == 'commit':
            guard.terminal_committed(*guard.orders[other])
            await asyncio.sleep(0)
        return True

    guard._confirm_committed_fill = AsyncMock(side_effect=confirm)
    guard.terminal_committed(*guard.orders[first])
    await item.outflow_task
    guard._confirm.assert_not_awaited()
    if sibling == 'commit':
        assert not guard.terminal_pending
        controller.notify_spot_outflow_ready.assert_called_once_with(guard.policy['trading_pair'])
    else:
        assert set(guard.terminal_pending) == {other}
        controller.notify_spot_outflow_ready.assert_not_called()
        if sibling == 'failed':
            assert item._outflow_retry_at == item.next_outflow_poll == until
        else:
            assert item._outflow_retry_at == 0
            assert item.next_outflow_poll < until


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['success', 'stopping', 'failure', 'replaced'])
@pytest.mark.parametrize('initial', [5, 10])
async def test_late_outflow_arrival_during_last_batch_resumes_without_periodic_poll(case, initial):
    from test.hummingbot.core.test_spot_outflow_fairness import guard_with_pending

    item = host()
    guard = guard_with_pending(initial)
    guard.projection = SimpleNamespace(reason=lambda: None)
    guard.reason_code = None
    guard._on_terminal_pending = item.poll_outflow
    guard._confirm_committed_fill = AsyncMock(return_value=False)
    item.owner = SimpleNamespace(spot_outflow=guard, allow_new_orders=True)
    item.running = True
    controller = MagicMock()
    item._mm_controllers = lambda: [controller]
    attempts = []

    async def confirm(identity):
        attempts.append(identity)
        if identity == 'order-4':
            guard.orders['late'] = guard.orders[identity]
            guard.mark_terminal_pending('late')
            if case == 'failure':
                raise OSError('order read failed')
            if case == 'stopping':
                item.stop.set()
            if case == 'replaced':
                item.owner.spot_outflow = None
        return True

    guard._confirm = confirm
    item.poll_outflow()
    await item.outflow_task
    if case == 'success':
        assert len(attempts) == initial + 1 and attempts[-1] == 'late'
        assert set(attempts[:-1]) == {f'order-{i}' for i in range(initial)}
        assert not guard.terminal_pending
        controller.notify_spot_outflow_ready.assert_called_once()
    else:
        assert 'late' in guard.terminal_pending and 'late' not in attempts
        assert attempts == [f'order-{i}' for i in range(5)]
        assert {f'order-{i}' for i in range(5, initial)} <= set(guard.terminal_pending)
        controller.notify_spot_outflow_ready.assert_not_called()
        if case == 'failure':
            assert item._outflow_retry_at > time.monotonic()


@pytest.mark.asyncio
@pytest.mark.parametrize('initial', [1, 4, 10])
async def test_live_outflow_reuses_free_slots_while_one_proof_is_slow(initial):
    from test.hummingbot.core.test_spot_outflow_fairness import guard_with_pending

    from hummingbot.core.automatic_recovery import MAX_RECOVERY_WORKERS

    item = host()
    guard = guard_with_pending(initial)
    guard._on_terminal_pending = item.poll_outflow
    guard.projection = SimpleNamespace(reason=lambda: None)
    guard.reason_code = None
    guard._identity_matches = lambda: True
    item.owner = SimpleNamespace(spot_outflow=guard, allow_new_orders=True)
    item.running = True
    controller = MagicMock()
    item._mm_controllers = lambda: [controller]
    started, peers_done, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    running, verified = set(), set()

    async def confirm(identity):
        assert identity not in running | verified
        running.add(identity)
        assert len(running) <= MAX_RECOVERY_WORKERS
        if identity == 'order-0':
            started.set()
            await release.wait()
        await asyncio.sleep(0)
        running.remove(identity)
        verified.add(identity)
        if len(verified) == 9:
            peers_done.set()
        return True

    guard._confirm = confirm
    item.poll_outflow()
    try:
        await asyncio.wait_for(started.wait(), 2)
        for i in range(initial, 10):
            key = f'order-{i}'
            guard.orders[key] = guard.orders['order-0']
            guard.mark_terminal_pending(key)
        await asyncio.wait_for(peers_done.wait(), 1)
        assert set(guard.terminal_pending) == {'order-0'}
        assert guard.preview_with_reason(None, 1, 1) == (None, 'spot_outflow_reconciling')
        controller.notify_spot_outflow_ready.assert_not_called()
    finally:
        release.set()
        await item.outflow_task
    assert not guard.terminal_pending and len(verified) == 10
    controller.notify_spot_outflow_ready.assert_called_once()
