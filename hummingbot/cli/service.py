"""Foreground host for the existing engine; PostgreSQL is its control plane.

Imports that construct the application are deliberately deferred until signals
and the HTTP server are installed. No daemon, PID file or runtime snapshot exists.
"""
import asyncio
import hashlib
import json
import logging
import os
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack
from contextvars import Context
from copy import deepcopy
from decimal import Decimal
from functools import partial
from pathlib import Path

from aiohttp import web

from hummingbot.cli.funding_observer import FundingDrainTimeout, FundingObserver
from hummingbot.cli.service_availability import ENGINE_HEALTH_REASONS
from hummingbot.client.config.defaults import DEFAULT_ENV_CONFIG
from hummingbot.core.admission_snapshot import admission_observations, admission_snapshot
from hummingbot.core.engine_diagnostics import EngineDiagnostics, trace_runtime
from hummingbot.core.mm_readiness import MM_READINESS_REASONS
from hummingbot.core.reporting import DailyBalanceCoverage

# Leave time to drain already-dispatched I/O before declaring the observer stalled.
STOP_OBSERVER_WAIT_SECONDS = 20
OBSERVER_INTERVAL_SECONDS = 0.5


class ReconciliationDrainTimeout(RuntimeError):
    pass


async def _acquire_observer_write(stack, scope):
    """Yield the observation turn if queued. A granted fence lasts until the worker drains."""
    try:
        async with asyncio.timeout(OBSERVER_INTERVAL_SECONDS):
            await stack.enter_async_context(scope)
    except TimeoutError:
        return False
    return True


async def _drain_mm_session_write(write):
    """Return None on a rolled-back lock conflict, keeping cancellation tied to the actual DB worker."""
    from sqlalchemy.exc import OperationalError

    from hummingbot.connector.markets_recorder import MarketsRecorder

    def try_write():
        try:
            return write()
        except OperationalError as error:
            if error.connection_invalidated or getattr(error.orig, 'pgcode', None) != '55P03':
                raise
            return None

    return await MarketsRecorder._drain_order_write(try_write)


class ShutdownDeadline:
    """Independent process deadline, including synchronous DB/cleanup work."""

    def __init__(self, stop, seconds=9.0):
        self.stop = stop
        self.seconds = seconds
        self.timer = None
        self.previous = {}
        self.loop = None
        self.requested = False

    def request(self, signum=None, _frame=None):
        self.requested = True
        if self.timer is None:
            self.timer = threading.Timer(self.seconds, os._exit, args=(1,))
            self.timer.daemon = True
            self.timer.start()
        if self.loop is None:
            # SIGTERM can interrupt Event.wait() while its non-reentrant
            # condition is held. The supervisor observes requested at its
            # existing 50 ms poll; ordinary cleanup may safely notify waiters.
            if signum is None:
                self.stop.set()
        else:
            # A Python signal handler may run while the loop is inside select.
            # Event.set() alone queues callbacks without waking that selector.
            # Use the loop's self-pipe so an idle API stops without another HTTP
            # request/timer; the independent hard deadline still covers stalls.
            self.loop.call_soon_threadsafe(self.stop.set)

    def install(self):
        if isinstance(self.stop, asyncio.Event):
            self.loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            self.previous[sig] = signal.signal(sig, self.request)

    def close(self):
        if self.timer is not None:
            self.timer.cancel()
        for sig, previous in self.previous.items():
            signal.signal(sig, previous)


class ServiceHost:
    def __init__(self, settings, stop, deadline):
        from hummingbot.cli.service_availability import ServiceAvailability
        self.availability = ServiceAvailability()
        self.observer_progress_at = None
        self.observer_wait_until = None
        self.settings = settings
        self.stop = stop
        self.deadline = deadline
        self.bootstrapped = False
        self.migrations_pending = settings.enable_auto_migration
        self.phase = "bootstrapping"
        self.error = None
        self.engine = self.store = self.owner = self.hb = None
        self.managed_credentials = None
        self._credential_retry_at = None
        self.credential_cleanup_task = None
        self.recovery_task = self.recovery_coordinator = None
        self.applied_version = None
        self.start_task = None
        self.running = False
        self.halt_requested = False
        self.mm_session = None
        self._mm_session_snapshot = None
        self._observer_wakeup = asyncio.Event()
        self._admission_confirmations = ()
        self._halt_wakeup = asyncio.Event()
        self.mm_liquidity_state = None
        self.mm_overview_state = None
        self.overview_recovery_observer = None
        self.liquidity_observer = None
        self._liquidity_restore_task = None
        self.mm_readiness_reason = None
        self.outflow_task = None
        self.next_outflow_poll = 0
        self._outflow_retry_at = 0
        self.applied_mm_identity = None
        self.profile_switch = None
        self._profile_cleanup_task = None
        self._profile_history_tasks = set()
        self.random_repeat = None
        self.catalogue = {}
        self.config_hashes = {}
        self._daily_signature = None
        self._daily_next_write_at = 0
        self._daily_retry_at = 0
        self.reporting_mode = getattr(settings, 'reporting_mode', DEFAULT_ENV_CONFIG['MM_REPORTING_MODE'])
        self._publication_log_at = 0.
        self._outbox_task = None
        self._next_outbox = 0.
        self._outbox_idle_until = 0.
        self._display_publisher = None
        self._last_display = None
        self._last_display_funding = None
        self._last_report_unavailable = False
        self._publication_task = None
        self.runtime_diagnostics = None
        self._publication_context = None
        self._publication_lock = asyncio.Lock()
        self._publication_closing = False
        self._published_lifecycle = None
        self.reconciliation_task = None
        self.next_check_poll = 0
        from hummingbot.cli.service_observations import ServiceObservations
        self.log = logging.getLogger(__name__)
        self.observations = ServiceObservations()
        self.funding = FundingObserver(settings.bot_id, self.availability, self.log)
        self.revision = os.environ.get("K_REVISION") or os.environ.get("COMMIT_SHA") or "local"

    def _validated_mm_session(self, state):
        from hummingbot.core.mm_session import MMSession

        # Compare the persisted payload, including types and the full catalogue.
        # The configuration hash alone cannot prove that the row is unchanged.
        try:
            key = json.dumps(state, sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError):
            return MMSession.model_validate(state)
        cached = self._mm_session_snapshot
        if cached is None or key != cached[0]:
            cached = key, MMSession.model_validate(deepcopy(state))
            self._mm_session_snapshot = cached
        return deepcopy(cached[1])

    def mm_effective_config(self, session):
        from controllers.market_making.life_mm import LifeMMConfig
        configs = session.catalogue.controller_configs(session.profile_id, session.request.market_mode, None,
                                                       references=session.request.references)
        overrides = []
        for config in configs:
            anchors = session.anchors.get(config.id, {})
            effective = LifeMMConfig.model_validate({
                **config.model_dump(), "mm_session_id": session.id, "mm_generation": session.generation,
                "saved_life_anchor": anchors.get("life"), "saved_source_anchors": anchors.get("sources", {}),
            })
            overrides.append(effective.model_dump(mode="json"))
        result = {"script_file_name": "v2_with_controllers.py", "controller_config_overrides": overrides}
        if session.catalogue.outflow_policy() is not None:
            result["mm_spot_outflow_policy"] = session.catalogue.outflow_policy()
        if session.catalogue.bootstrap_policies() is not None:
            result["mm_bootstrap_policies"] = session.catalogue.bootstrap_policies()
        policy = session.catalogue.drawdown_policy()
        if policy is not None:
            result.update(max_global_drawdown_quote=policy["max_global_drawdown_quote"],
                          max_controller_drawdown_quote=policy["max_controller_drawdown_quote"],
                          mm_drawdown_scope=policy["scope"],
                          mm_drawdown_max_data_age_seconds=str(min(config.max_data_age_seconds for config in session.catalogue.markets.values())))
        return result

    def _mm_controllers(self):
        if self.mm_session is None or self.hb is None or self.hb.trading_core.strategy is None:
            return []
        session = self.mm_session
        if session.request.references is None:
            # Catalogue loading/admission validates every YAML profile/template
            # combination. Identity lookup does not need two new config models.
            identities = session.catalogue.controller_ids(session.profile_id, session.request.market_mode)
        else:
            # Saved legacy sessions can carry a custom basket. Preserve its full
            # validation; new admin requests cannot override YAML references.
            identities = tuple(config.id for config in session.catalogue.controller_configs(
                session.profile_id, session.request.market_mode, None, references=session.request.references))
        current = self.hb.trading_core.strategy.controllers
        if set(current) != set(identities):
            return []
        return [current[identity] for identity in identities]

    def mm_startup_pending(self):
        """Keep initialization or volatility recovery alive across step expiry.

        Expired step authority still blocks every new order at the send gates.
        Explicit stop/switch and overall timed expiry retain their normal cleanup.
        """
        if self.start_task is not None and not self.start_task.done():
            return True
        for controller in self._mm_controllers():
            if getattr(controller, '_startup_stage', None) not in (None, 'ready'):
                return True
            defense = getattr(getattr(controller, '_spread_policy', None), 'defense', None)
            if getattr(defense, 'state', None) == 'paused' or getattr(controller, '_volatility_saved_pause', None) is True:
                return True
        return False

    def _mm_available_quote(self, controllers):
        from hummingbot.strategy_v2.utils.mm_admission import available_quote
        available = [available_quote(controller.market_data_provider.get_connector_with_fallback(
            controller.config.connector_name), connectors=getattr(controller.market_data_provider, 'connectors', None))
            for controller in controllers]
        # Both adapters may expose the same collateral. Never add them together.
        return min(available)

    @staticmethod
    def _validate_reduction(controller, order, snapshot):
        from hummingbot.core.order_submission_guard import current_executor_scope
        try:
            state = snapshot.reduction_for(controller)
        except (ValueError, ArithmeticError, AttributeError, TypeError):
            controller._reduction_rejection = 'reduction_basis_unavailable'
            return False
        return controller.reduction_order_valid(order, current_executor_scope(), state=state)

    def mm_quote_valid(self, connector, order):
        from hummingbot.core.order_submission_guard import QuoteRefreshRequired, SubmissionBlocked
        snapshot = admission_observations(order)
        controller = snapshot.resolve(self._mm_controllers, connector, order.trading_pair)
        if controller is None:
            raise SubmissionBlocked("spread_policy_quote_rejected: controller unavailable")
        from hummingbot.core.data_type.common import PositionAction
        reduction = getattr(getattr(controller.config, 'inventory_reduction', None), 'mode', None) == 'close_first'
        if order.position == PositionAction.CLOSE and not reduction:
            raise SubmissionBlocked('reduction_disabled: managed closing quotes are not enabled')
        if reduction and not self._validate_reduction(controller, order, snapshot):
            raise QuoteRefreshRequired('reduction_quote_rejected: ' + (getattr(controller, '_reduction_rejection', None) or 'authority unavailable'))
        try:
            if controller.config.spread_policy.volatility.defense is not None:
                from hummingbot.core.order_submission_guard import current_quote_level
                valid = controller.spread_quote_valid(order.trade_type, order.price, order.amount, level_id=current_quote_level())
            else:
                valid = controller.spread_quote_valid(order.trade_type, order.price, order.amount)
        except ValueError:
            raise SubmissionBlocked("spread_policy_quote_rejected: policy data unavailable") from None
        if not valid:
            raise QuoteRefreshRequired(
                f"spread_policy_quote_rejected: side={order.trade_type.name} price={order.price} "
                f"amount={order.amount} reference_price={controller.processed_data.get('reference_price')} "
                f"ready={controller.processed_data.get('ready')} reason={controller.processed_data.get('reason')} "
                f"policy={controller.processed_data.get('spread_policy')}")

    def mm_spot_entry_denial(self, scope):
        """Fast negative check only. The writer still checks the authoritative session and current quote."""
        strategy = self.hb.trading_core.strategy if self.hb else None
        controllers = getattr(strategy, 'controllers', None)
        controller = controllers.get(scope.get('controller_id')) if isinstance(controllers, dict) else None
        if controller is not None and not controller.reduction_enabled:
            return controller.quote_executor_denial(scope)
        return None

    def mm_runtime_order_ready(self, connector, order):
        from hummingbot.core.data_type.common import OrderType, PositionAction
        from hummingbot.core.order_submission_guard import (
            QuoteRefreshRequired,
            current_executor_scope,
            current_quote_level,
            spot_maker_receipt,
        )
        self.owner.mm_order_readiness_reason = None
        self.owner.mm_entry_denial = None
        strategy = self.hb.trading_core.strategy
        if getattr(strategy, 'mm_drawdown_checkpoint_pending', False) is True:
            self.owner.mm_order_readiness_reason = 'drawdown_checkpoint_pending'
            return False
        snapshot = admission_observations(order)
        controller = snapshot.resolve(self._mm_controllers, connector, order.trading_pair)
        if controller is None:
            self.owner.mm_order_readiness_reason = 'controllers_unavailable'
            return False
        level_id = current_quote_level()
        if getattr(order, 'order_type', None) == OrderType.LIMIT_MAKER and level_id is not None:
            rule = connector.trading_rules.get(order.trading_pair)
            if rule is None or order.amount > rule.max_order_size:
                raise QuoteRefreshRequired('order_size_rejected')
            if controller.entry_tick_occupied(connector, level_id, order.trade_type, order.price,
                                              order_id=order.client_order_id):
                raise QuoteRefreshRequired('level_price_occupied')
            scope = current_executor_scope()
            if order.position != PositionAction.CLOSE and isinstance(scope, dict) and not controller.reduction_enabled:
                if (connector.name == 'okx' and len(snapshot.controllers) == 1
                        and getattr(getattr(self.mm_session, 'request', None), 'market_mode', None) == 'spot'
                        and controller.config.runtime_config_managed):
                    snapshot.spot_receipt = spot_maker_receipt(connector, order)
                denial = controller.native_entry_denial(connector, order, level_id, scope)
                if denial is not None:
                    self.owner.mm_order_readiness_reason = 'entry_admission_changed'
                    self.owner.mm_entry_denial = denial
                    return False
        if order.position == PositionAction.CLOSE:
            if (getattr(getattr(controller.config, 'inventory_reduction', None), 'mode', None) != 'close_first'
                    or not self._validate_reduction(controller, order, snapshot)):
                self.mm_readiness_reason = getattr(controller, '_reduction_rejection', None) or 'reduction_quote_rejected'
                self.owner.mm_order_readiness_reason = self.mm_readiness_reason
                return False
        opening = order.position != PositionAction.CLOSE
        if not self.mm_runtime_ready(opening=opening, controllers=snapshot.controllers, snapshot=snapshot):
            return False
        # An older queued intent can lack executor metadata. The account
        # boundary still applies to it, including at the post-commit gate.
        if opening and controller.entry_fill_pending(connector, getattr(order, 'trade_type', None)):
            self.owner.mm_order_readiness_reason = 'entry_admission_changed'
            self.owner.mm_entry_denial = 'entry_fill_pending'
            return False
        return True

    @admission_snapshot()
    def mm_runtime_ready(self, *, allow_bootstrap_start=False, opening=False, controllers=None, retaining_quotes=False,
                         snapshot=None, withdrawals=None):
        self.mm_readiness_reason = None

        def waiting(reason):
            self.mm_readiness_reason = reason
            if self.owner is not None:
                self.owner.mm_order_readiness_reason = reason
            return False

        try:
            strategy = self.hb.trading_core.strategy
            report_error = getattr(strategy, "controller_reports_error", None)
            checkpoint_waiting = report_error in ("position_checkpoint_pending", "position_checkpoint_waiting")
            if checkpoint_waiting:
                if not retaining_quotes:
                    return waiting(report_error)
                stamp = getattr(strategy, 'controller_reports_timestamp', None)
                if (type(stamp) not in (int, float) or not 0 <= strategy.market_data_provider.time() - stamp <= 3
                        or getattr(strategy, '_is_stop_triggered', False) is True):
                    return waiting(report_error)
            defense = getattr(self.owner, 'volatility_checkpoints', None)
            if defense is not None and not defense.ready():
                return waiting('volatility_checkpoint_pending')
            if self.mm_session.catalogue.drawdown_policy() is not None:
                if retaining_quotes and checkpoint_waiting:
                    # The checkpoint wait masks the previous report; it may
                    # only retain quotes from a fresh, previously admitted scope.
                    status = strategy.mm_drawdown_status()
                    if status.get('operator_action_required') or status.get('reason_code') != 'drawdown_report_unavailable':
                        return waiting(status.get('reason_code') or 'drawdown_checkpoint_unavailable')
                elif strategy is None or not strategy.mm_drawdown_ready():
                    status = strategy.mm_drawdown_status() if strategy is not None else {}
                    return waiting(status.get("reason_code") or "drawdown_report_unavailable")
            if snapshot is None:
                snapshot = admission_observations(None)
            if controllers is None:
                controllers = snapshot.controllers_for(self._mm_controllers)
            if not controllers:
                return waiting("controllers_unavailable")
            for controller in controllers:
                if ((controller.config.mm_session_id, controller.config.mm_generation)
                        != (self.mm_session.id, self.mm_session.generation)):
                    return waiting("session_identity_mismatch")
                controller.update_reference()
                retention_wait = retaining_quotes and (controller.processed_data.get("inventory_wait") is True
                                                       or controller.processed_data.get("depth_wait") is True)
                if not (retention_wait or controller.processed_data.get("ready") or (allow_bootstrap_start
                        and (controller.processed_data.get("quote_guard") or {}).get("can_admit"))):
                    reason = controller.processed_data.get("reason", "").split(":", 1)[0]
                    return waiting(reason if reason in MM_READINESS_REASONS else "market_data_unavailable")
                if not controller.market_data_provider.ready:
                    return waiting("market_data_unavailable")
                if getattr(getattr(controller.config, 'inventory_reduction', None), 'mode', None) == 'close_first':
                    state = snapshot.reduction_for(controller)
                    if not controller._within_caps(*controller._reduction_exposure(state)) and (
                            opening or not controller.reduction_ready(state)):
                        return waiting("exposure_limit")
                elif retention_wait:
                    reason = controller.processed_data.get("reason") or "account_balance_unavailable"
                    if (opening or report_error or len(controllers) != 1
                            or getattr(strategy, '_is_stop_triggered', False) is True
                            or self.mm_session.request.market_mode != 'spot'):
                        return waiting(reason)
                    # The withdrawal plan proves retained collateral itself. A disputed
                    # USDT balance must never be used to fund or admit a new order.
                    plan = controller.spot_quote_retention()
                    if plan is None:
                        return waiting(reason)
                    if withdrawals is not None:
                        withdrawals.append((controller, plan))
                    if not plan.keep:
                        return waiting(reason)
                    return True
                elif not controller.exposure_within_caps():
                    return waiting("exposure_limit")
            from hummingbot.strategy_v2.utils.mm_admission import quote_collateral
            pending_quote = Decimal("0")
            for controller in controllers:
                if controller.config.id in snapshot.reductions:
                    from hummingbot.strategy_v2.utils.perpetual_reduction_runtime import reduction_collateral
                    state = snapshot.reduction_for(controller)
                    pending_quote += reduction_collateral(controller._reduction_configs(state), controller._closing_fee,
                                                          include_openings=True)
                    continue
                for executor in controller.executors_info:
                    if executor.is_active and not executor.is_trading:
                        config = executor.config
                        if config.connector_name != "okx" or config.side.name == "BUY":
                            pending_quote += quote_collateral(config.amount * config.entry_price, config.leverage)
            if opening and snapshot.spot_receipt is not None and snapshot.spot_receipt.asset == 'USDT':
                # An independently funded SELL cannot vouch for any BUY collateral.
                return pending_quote == 0 or waiting('account_balance_unavailable')
            available = self._mm_available_quote(controllers)
            if pending_quote <= available:
                return True
            # The adapters observe the same USDT pool. Limit their combined
            # credit to the smallest observation contributing working orders.
            credits = [controller.frozen_opening_collateral(snapshot.reductions.get(controller.config.id))
                       for controller in controllers if controller.executors_info or controller.config.id in snapshot.reductions]
            ceilings = [frozen for credit, frozen in credits if credit > 0]
            if ceilings and pending_quote - min(sum(credit for credit, _ in credits), min(ceilings)) <= available:
                return True
            if not opening and any(controller.reduction_ready(snapshot.reduction_for(controller))
                                   for controller in controllers if controller.config.id in snapshot.reductions):
                return True
            return waiting("insufficient_collateral")
        except ValueError as error:
            reason = str(error)
            return waiting(reason if reason in {'account_balance_unavailable',
                                                'reduction_position_unavailable', 'reduction_basis_unavailable',
                                                'reduction_runtime_conflict', 'reduction_fee_unavailable',
                                                'reduction_reservation_limit'} else 'readiness_check_unavailable')
        except Exception:
            return waiting("readiness_check_unavailable")

    def _retain_quotes_during_admission_wait(self, controllers, withdrawals=None):
        reason = self.mm_readiness_reason
        if (reason not in ('position_checkpoint_pending', 'position_checkpoint_waiting', 'account_balance_unavailable',
                           'market_price_unavailable', 'guard_recovering')
                or self.mm_session.status != 'running'
                or not controllers or not all(controller.session_admitted for controller in controllers)):
            return False
        if reason in ('market_price_unavailable', 'guard_recovering') and (
                len(controllers) != 1 or controllers[0].processed_data.get('depth_wait') is not True):
            return False
        if not self.mm_runtime_ready(controllers=controllers, retaining_quotes=True, withdrawals=withdrawals):
            return False
        self.mm_readiness_reason = self.owner.mm_order_readiness_reason = reason
        return True

    async def _withdraw_unverified_quotes(self, controllers, *, halted):
        withdrawals = []
        if halted or not self._retain_quotes_during_admission_wait(controllers, withdrawals):
            for controller in controllers:
                controller.revoke_session(self.mm_readiness_reason)
                # A full withdrawal still revokes admission. Carry only a
                # complete stop plan so the log can explain each level.
                plan = next((p for c, p in withdrawals if c is controller and not p.keep), None)
                actions = controller.stop_quote_actions() if plan is None else controller.stop_quote_actions(retention=plan)
                await controller.send_actions(actions)
            return
        for controller, plan in withdrawals:
            actions = controller.apply_spot_retention(plan)
            if actions:
                await controller.send_actions(actions)

    def runtime_problem(self):
        """Cheap send-gate check; never fetch data, restart tasks or query history."""
        core = self.hb.trading_core
        task = getattr(core, "_clock_task", None)
        if isinstance(task, asyncio.Task) and task.done():
            return "clock_task_stopped"
        for connector in core.connector_manager.connectors.values():
            for name in ("_status_polling_task", "_user_stream_tracker_task", "_user_stream_event_listener_task",
                         "_trading_rules_polling_task"):
                task = getattr(connector, name, None)
                if isinstance(task, asyncio.Task) and task.done():
                    return "connector_task_stopped"
        strategy = core.strategy
        if strategy is None:
            return None
        task = getattr(strategy, "listen_to_executor_actions_task", None)
        if isinstance(task, asyncio.Task) and task.done():
            return "executor_action_listener_stopped"
        for identity, controller in getattr(strategy, "controllers", {}).items():
            if (controller.config.manual_kill_switch
                    or identity in getattr(strategy, "drawdown_exited_controllers", [])):
                continue
            task = getattr(controller, "_control_loop_task", None)
            if isinstance(task, asyncio.Task) and task.done():
                stage = getattr(controller, "_startup_stage", None)
                if stage in {"position_mode_lock", "position_mode_read", "position_mode_change", "position_mode_confirmation",
                             "leverage_change", "reference_metadata", "reference_books"}:
                    return f"controller_{stage}_failed"
                return "controller_task_stopped"
            if getattr(controller, "_control_error", None):
                return "controller_task_failed"
            if controller.processed_data.get("internal_error"):
                return "controller_data_failed"
            progress = getattr(controller, "_control_progress_at", None)
            if isinstance(progress, (float, int)):
                deadline = max(progress + max(5, 3 * controller.update_interval),
                               controller._control_wait_until or 0)
                if time.monotonic() > deadline:
                    return "controller_task_stalled"
        return None

    def runtime_healthy(self):
        # Ownership already checks reconciled permission/intent before calling
        # this gate. The observer's UI acknowledgement can lag a healthy first
        # clock tick, especially on standby handover; it is not send authority.
        return (not self.stop.is_set() and getattr(self.owner, "shutdown_requested", False) is not True
                and getattr(self.owner, 'has_pending_halt', False) is not True
                and self.runtime_problem() is None)

    def runtime_failure_context(self):
        """Fixed component/task identities only; never exception text or locals."""
        core = self.hb.trading_core
        candidates = [('clock', '_clock_task', getattr(core, '_clock_task', None))]
        for name, connector in core.connector_manager.connectors.items():
            if name in ('okx', 'okx_perpetual'):
                candidates.extend((name, key, getattr(connector, key, None)) for key in (
                    '_status_polling_task', '_user_stream_tracker_task', '_user_stream_event_listener_task',
                    '_trading_rules_polling_task'))
        strategy = core.strategy
        candidates.append(('strategy', 'listen_to_executor_actions_task', getattr(strategy, 'listen_to_executor_actions_task', None)))
        for identity, controller in getattr(strategy, 'controllers', {}).items():
            if not controller.config.manual_kill_switch and identity not in getattr(strategy, 'drawdown_exited_controllers', []):
                candidates.append(('controller', '_control_loop_task', getattr(controller, '_control_loop_task', None)))
        for component, key, task in candidates:
            if isinstance(task, asyncio.Task) and task.done():
                state = 'cancelled' if task.cancelled() else 'failed' if task.exception() is not None else 'completed'
                return dict(component=component, task=key, task_state=state)
        return {}

    async def confirmed_runtime_problem(self):
        problem = self.runtime_problem()
        if problem != "controller_task_stalled":
            return problem
        now = time.monotonic()
        for identity, controller in getattr(self.hb.trading_core.strategy, "controllers", {}).items():
            progress = getattr(controller, "_control_progress_at", None)
            if isinstance(progress, (float, int)) and now > max(
                    progress + max(5, 3 * controller.update_interval), controller._control_wait_until or 0):
                self.log.warning(
                    "Controller progress overdue id=%s stage=%s startup_stage=%s age_s=%.3f; confirming after ready callbacks",
                    identity, getattr(controller, "_control_stage", "unknown"),
                    getattr(controller, '_startup_stage', 'unknown'), now - progress,
                    extra={"event": "controller_stall_confirmation", "reason_code": problem, "scope": "runtime"})
        # After a delayed event loop the observer can run before an expired
        # timer wakes the controller. A timer checkpoint follows already-due
        # timers and their waiting tasks, unlike sleep(0)'s ready-queue shortcut.
        # Check again before persisting HALT. This adds no timed grace and never
        # resets a heartbeat: runtime_healthy still blocks sends until actual
        # controller progress. A stuck task or explicit failure still halts.
        loop = asyncio.get_running_loop()
        turn = loop.create_future()

        def resume():
            if not turn.done():
                turn.set_result(None)

        timer = loop.call_later(0, resume)
        try:
            await turn
        finally:
            timer.cancel()
        problem = self.runtime_problem()
        if problem is None:
            self.log.info("Controller progress recovered before stall confirmation",
                          extra={"event": "controller_stall_recovered", "scope": "runtime"})
        return problem

    def _prepare_session_anchors(self, controllers):
        supported = {}
        for controller in controllers:
            for name in (controller.config.connector_name, controller.config.reference_connector):
                connector = controller.market_data_provider.get_connector_with_fallback(name)
                supported[name] = set(connector.trading_rules)
        try:
            self.mm_session.catalogue.controller_configs(
                self.mm_session.profile_id, self.mm_session.request.market_mode, supported,
                references=self.mm_session.request.references, available_quote=self._mm_available_quote(controllers))
        except ValueError as error:
            self.mm_readiness_reason = "insufficient_collateral" if "collateral" in str(error) else "invalid_market_configuration"
            raise
        # All markets are ready: capture this step together, with one benchmark
        # basket, before committing its start/deadline and allowing any quote.
        sources = None
        for controller in controllers:
            sources = controller.prepare_session_anchors(sources)
            if sources is None:
                return None
        return {controller.config.id: controller.reference_state() for controller in controllers}

    def _watch_admission_progress(self, snapshot):
        if self.mm_readiness_reason in ('position_checkpoint_pending', 'position_checkpoint_waiting'):
            # The owner rotates this event after publishing the new report.
            # Capture it before the observer yields to publication or cleanup.
            ready = getattr(self.owner, 'position_checkpoint_ready', None)
            if isinstance(ready, asyncio.Event):
                self._admission_confirmations = (ready,)
            return
        # A base balance dispute can also fail the exposure check. Capture
        # the events before yielding, even if REST completes during publication.
        if self.mm_readiness_reason not in ('account_balance_unavailable', 'exposure_limit'):
            return
        from hummingbot.connector.okx_account_observations import pending_wallet_rechecks

        connectors = self.hb.trading_core.connector_manager.connectors
        self._admission_confirmations = tuple(
            event for controller in snapshot.controllers_for(self._mm_controllers)
            for event in pending_wallet_rechecks(connectors.get(controller.config.connector_name),
                                                 controller.config.trading_pair, for_retention=True))

    @trace_runtime('service.mm_admission')
    async def admit_mm_session(self):
        self.mm_readiness_reason = None
        if self.mm_session is None or self.mm_session.status not in ("preparing", "running"):
            return False
        from hummingbot.core.bot_ownership import OwnershipLost
        from hummingbot.core.order_submission_guard import SubmissionBlocked

        defense = getattr(self.owner, 'volatility_checkpoints', None)
        if defense is not None and not defense.ready():
            try:
                attached = await defense.attach()
            except OwnershipLost:
                raise
            except SubmissionBlocked:
                attached = False
            if not attached:
                self.mm_readiness_reason = 'volatility_checkpoint_pending'
                return False
        from hummingbot.core.spot_outflow_guard import SpotOutflowGuard
        outflow = getattr(self.owner, "spot_outflow", None)
        if isinstance(outflow, SpotOutflowGuard):
            blocker = outflow.binding_blocker(spot_order=self.mm_session.request.market_mode != "perpetual")
            if blocker:
                self.mm_readiness_reason = blocker
                return False
        bootstrap = getattr(self.owner, "listing_bootstrap", None)
        if bootstrap is not None:
            try:
                if not await bootstrap.sync_qualification():
                    return False
            except OwnershipLost:
                raise
            except SubmissionBlocked:
                return False
        prepared = anchors = None
        if self.mm_session.status == "preparing" or bootstrap is not None:
            with admission_snapshot() as snapshot:
                if not self.mm_runtime_ready(allow_bootstrap_start=True):
                    self._watch_admission_progress(snapshot)
                    return False
                prepared = snapshot.controllers_for(self._mm_controllers)
                if self.mm_session.status == "preparing":
                    anchors = self._prepare_session_anchors(prepared)
                    if anchors is None:
                        return False
        if anchors is not None or (bootstrap is not None and bootstrap.needs_start()):
            self.mm_session = await self._update_mm_session(
                owner_uuid=self.owner.owner_uuid, owner_generation=self.owner.generation, version=self.applied_version,
                session_id=self.mm_session.id, generation=self.mm_session.generation,
                change=lambda session, now: session.ready(now=now, anchors=anchors) if anchors is not None else None,
                bootstrap=bootstrap)
            if bootstrap is not None:
                bootstrap.refresh((await self.owner.observe_state())["recovery_state"] or {})
        # The commit may have yielded to a controller replacement, even with
        # the same IDs. Never admit instances from before that await.
        with admission_snapshot() as snapshot:
            if not self.mm_runtime_ready():
                self._watch_admission_progress(snapshot)
                return False
            controllers = snapshot.controllers_for(self._mm_controllers)
            if prepared is not None and (len(controllers) != len(prepared)
                                         or any(old is not new for old, new in zip(prepared, controllers))):
                self.mm_readiness_reason = "controllers_unavailable"
                return False
            for controller in controllers:
                controller.admit_session(self.mm_session.id, self.mm_session.generation)
            return True

    @trace_runtime('service.mm_session_write')
    async def _update_mm_session(self, *, bootstrap=None, **fields):
        from hummingbot.connector.markets_recorder import MarketsRecorder
        from hummingbot.core.control_errors import ControlConflict

        recorder = MarketsRecorder._shared_instance
        async with AsyncExitStack() as writes:
            if recorder is not None and recorder.sql_manager.engine is self.engine:
                scope = recorder.order_writes.write('session_update')
                if not await _acquire_observer_write(writes, scope):
                    raise ControlConflict('The recorder is busy. Retry the session update on the next observation.')
            self.owner.require_owner_connection()
            write = partial(self.store.update_mm_session, **fields, advisory_lock=self.owner._advisory_lock_exists(),
                            halt_pending=lambda: self.owner.has_pending_halt,
                            risk_change=bootstrap.prepare_start_admission() if bootstrap is not None else None)
            try:
                session, cancelled = await _drain_mm_session_write(write)
            except ControlConflict:
                await self.owner.observe_state(identity_only=True)
                raise
            if cancelled is not None:
                raise cancelled
            if session is None:
                raise ControlConflict('The session row is busy. Retry on the next observation.')
            return session

    def configure_logging(self):
        from hummingbot.logger.service_logging import configure_service_logging
        configure_service_logging(self)

    async def health(self, request):
        path = request.path
        body = {"state": self.phase}
        if self.stop.is_set():
            reason = 'engine_stopping'
        elif path == '/startup' and not self.bootstrapped:
            reason = 'engine_bootstrapping'
        elif (self.observer_progress_at is not None and time.monotonic() > max(
                self.observer_progress_at + 5, self.observer_wait_until or 0)):
            reason = 'observer_stalled'
        elif path == '/ready' and (not self.running or self.phase != 'running'):
            reason = 'trading_not_ready'
            if self.phase == 'waiting_for_mm_readiness' and self.mm_readiness_reason in ENGINE_HEALTH_REASONS:
                reason = self.mm_readiness_reason
        else:
            return web.json_response(body)
        return web.json_response({**body, 'engine_reason_code': reason}, status=503)

    def service_status(self, *, persisted=False):
        status = self.availability.snapshot()
        strategy = self.hb.trading_core.strategy if self.hb is not None else None
        for controller in getattr(strategy, "controllers", {}).values():
            retry = getattr(controller, "_startup_retry", None)
            if isinstance(retry, dict) and len(status["incidents"]) < 16:
                status["incidents"].append(dict(retry))
        reason = {"stopped": "operator_stopped", "standby": "migration_pending" if self.migrations_pending else "owner_standby",
                  "migrating": "migration_in_progress",
                  "waiting_for_mm_readiness": "market_data_unavailable", "halted": "recovery_required",
                  "starting": "strategy_initializing", "stopping": "strategy_stopping",
                  "recovery_checking": "recovery_checking", "recovering": "recovery_applying",
                  "credential_waiting": "configuration_unavailable" if self._credential_retry_at is not None else None,
                  "reconciling_orders": "order_outcome_unknown"}.get(self.phase)
        if self.phase == "waiting_for_mm_readiness":
            reason = self.mm_readiness_reason or reason
        if self.mm_session is not None and self.mm_session.status == "expired":
            reason = "session_expired"
        return {**status, "observed_at": time.time(), "reason_code": reason, "state_source": "postgres" if persisted else "process",
                "persisted_state_available": persisted, "phase": self.phase,
                "observer_age_seconds": (max(0, time.monotonic() - self.observer_progress_at)
                                         if self.observer_progress_at is not None else None)}

    async def bootstrap(self):
        from hummingbot.cli.admin_operations import process_identity
        from hummingbot.cli.strategy_configs import STRATEGY_TYPES, config_path, list_configs
        from hummingbot.client.config.config_helpers import load_client_config_map_from_file
        from hummingbot.client.runner import bootstrap_application
        from hummingbot.core.bot_ownership import BotOwnership
        from hummingbot.model.bot_state_store import BotStateStore
        from hummingbot.model.sql_connection_manager import SQLConnectionManager

        def prepare_database(settings):
            engine = SQLConnectionManager.initialize_postgres(settings, allow_migration_standby=True)
            try:
                store = BotStateStore(engine, settings.bot_id,
                                      checkpoint_schema_pending=SQLConnectionManager._postgres_migrations_pending)
                store.ensure()
                history = store.read_reporting_history(process_identity(self)['trading_environment'])
                return engine, store, SQLConnectionManager._postgres_migrations_pending, history
            except BaseException:
                engine.dispose()
                raise

        # Schema validation and migrations own a connection, but there is no
        # trading owner yet. Keep HTTP responsive and let shutdown dispose the
        # engine only after the database worker has released its connection.
        database = asyncio.get_running_loop().run_in_executor(None, prepare_database, self.settings)
        cancelled = None
        while not database.done():
            try:
                await asyncio.shield(database)
            except asyncio.CancelledError as error:
                cancelled = error
        self.engine, self.store, self.migrations_pending, history = database.result()
        if cancelled is not None:
            raise cancelled
        self.observations.reporting = history
        self.owner = BotOwnership(self.engine, self.settings.bot_id, stopping=self.stop.is_set,
                                  scoped_recovery=self.settings.scoped_recovery_enabled,
                                  spot_buy_pacing_slices=self.settings.spot_buy_pacing_slices,
                                  on_outflow_terminal_pending=self.poll_outflow,
                                  on_halt_pending=partial(asyncio.get_running_loop().call_soon_threadsafe, self._wake_for_halt))
        self.owner.store.reporting_mode = self.reporting_mode
        self.catalogue = {kind: list_configs(kind) for kind in STRATEGY_TYPES}
        self.config_hashes = {kind: {name: hashlib.sha256(config_path(kind, name).read_bytes()).hexdigest()
                                     for name in files} for kind, files in self.catalogue.items()}
        self.catalogue["mm-session"] = ["life_mm_profiles.yaml"]
        client = load_client_config_map_from_file(read_only=True)
        if client.mqtt_bridge.mqtt_autostart:
            raise ValueError("MQTT autostart is outside the reviewed service scope.")
        self.hb = await bootstrap_application(client, None, headless=True, environment_connectors=[],
                                              read_only_configuration=True)
        from hummingbot.client.config.credential_config import credential_source_mode
        if credential_source_mode() == "postgres_kms":
            from hummingbot.cli.credential_runtime import ManagedCredentialRuntime
            from hummingbot.client.config.security import Security
            Security.initialize_from_managed({})
            self.managed_credentials = ManagedCredentialRuntime(self.store)
        # API reporting/PnL uses PostgreSQL and V2 aggregates. Keep only recent
        # connector diagnostics; the connector refuses unsafe budget truncation.
        self.hb.trading_core.connector_event_log_fill_limit = 1000
        self.configure_logging()
        # A strategy-triggered risk stop uses this same bounded service lifecycle.
        # It must not start the interactive stop coroutine behind the host's back.
        self.hb.stop = self.strategy_stop
        if self.managed_credentials is None:
            await self.validate_selection(self.store.read())
        self.bootstrapped = True
        self.phase = "standby"
        self.log.info("Service bootstrap completed bot=%s revision=%s", self.settings.bot_id, self.revision)

    async def validate_selection(self, row):
        # A stopped/halted service must remain available for recovery even when
        # its previous revision's YAML or credentials were removed. A later
        # confirmed reset + Start revalidates before constructing a strategy.
        if row["desired_state"] == "stopped" or (row.get("recovery_state") or {}).get("halt"):
            return
        from hummingbot.cli.strategy_configs import config_path, read_yaml
        from hummingbot.client import settings
        from hummingbot.client.config.config_helpers import all_configs_complete, load_strategy_config_map_from_file
        from hummingbot.client.config.environment_credentials import load_connector_credentials
        from hummingbot.client.config.runtime_config import RuntimeConfigurationError
        from hummingbot.client.runner import controller_runner_config
        from hummingbot.core.order_submission_guard import SUPPORTED_CONNECTORS
        from hummingbot.core.trading_core import TradingCore
        name, kind = row["config_file_path"], row["config_type"]
        if (kind not in self.catalogue or name not in self.catalogue[kind] or Path(name).name != name):
            raise RuntimeConfigurationError("Selected YAML configuration is not in this revision's deployed config set.")
        settings.required_exchanges.clear()
        if kind == "v1-strategy":
            config = await load_strategy_config_map_from_file(config_path(kind, name), read_only=True)
            if not all_configs_complete(config, self.hb.client_config_map):
                raise RuntimeConfigurationError("Selected strategy configuration is incomplete.")
            connectors = set(settings.required_exchanges)
        else:
            if kind == "mm-session":
                data = self.mm_effective_config(self._validated_mm_session(row["mm_session"]))
            else:
                data = controller_runner_config(name) if kind == "controller" else read_yaml(config_path(kind, name))
            module = data.get("script_file_name", "").removesuffix(".py")
            if not module.isidentifier():
                raise RuntimeConfigurationError("Selected script module identity is invalid.")
            # Reuse configuration/model/market discovery without constructing a
            # strategy, recorder, clock or connector on a standby process.
            validator = TradingCore(self.hb.client_config_map, enable_gateway_monitor=False)
            validator._config_data = data
            strategy_class, _ = validator.load_v2_class(module)
            connectors = set(strategy_class.markets)
        if not connectors or connectors - set(SUPPORTED_CONNECTORS):
            raise RuntimeConfigurationError("The service requires reviewed OKX spot/perpetual connectors.")
        for connector in sorted(connectors):
            if self.managed_credentials is not None:
                from hummingbot.client.config.security import Security
                Security.api_keys(connector)
            else:
                load_connector_credentials(connector)

    def _wake_for_halt(self):
        self._halt_wakeup.set()
        self._observer_wakeup.set()

    async def _persist_runtime_halts(self):
        # The observer can be waiting for a recorder action which itself raised the HALT.
        while not self.stop.is_set():
            await self._halt_wakeup.wait()
            self._halt_wakeup.clear()
            owner = self.owner
            while owner.has_pending_halt and owner.connection is not None and not owner.lost and not self.stop.is_set():
                await owner.flush_pending_halt()
                if owner.has_pending_halt:
                    await asyncio.sleep(.05)

    def strategy_stop(self, *args, **kwargs):
        reason = kwargs.get("mm_drawdown_reason")
        if reason in {"drawdown_global_limit", "drawdown_controller_limit", "drawdown_checkpoint_unavailable"}:
            self.availability.fail("drawdown", reason, operator=True)
        if self.owner is not None:
            self.owner.allow_new_orders = False
            self.owner.require_recovery(reason or "The strategy requested a risk stop; operator review is required.")
        self.running = False
        self.halt_requested = True
        self._observer_wakeup.set()

    async def start_strategy(self, row):
        from hummingbot.client.runner import load_and_start_strategy
        options = {"v1-strategy": "config_file_name", "v2-script": "v2_conf", "controller": "controller_conf"}
        if row["config_type"] == "mm-session":
            self.hb.strategy_file_name = row["config_file_path"]
            self.hb.trading_core.strategy_name = "v2_with_controllers"
            session = self._validated_mm_session(row["mm_session"])
            preparation = self.profile_switch
            options = {}
            if preparation is not None:
                provider = self.hb.trading_core.retained_market_data_provider
                preparation.activate_candles(session, provider)
                options['prepared_history'] = preparation.claim_history(session, provider)
            success = await self.hb.trading_core.start_strategy(
                "v2_with_controllers", self.mm_effective_config(session), row["config_file_path"], **options)
        else:
            success = await load_and_start_strategy(
                self.hb, headless=True, read_only_configuration=True,
                **{options[row["config_type"]]: row["config_file_path"]})
        if not success:
            await self.owner._require_recovery_async("Strategy initialization/reconciliation failed; inspect sanitized logs.", retry=False)
        return success

    async def _reconcile_mm_startup(self, core):
        # The clock has started the connectors, and their native tracking
        # states are restored. Public books can load while the owner proves
        # venue and durable state. Controller startup still samples freshness.
        controllers = self._mm_controllers()
        tasks = [asyncio.create_task(controller.prefetch_reference_books()) for controller in controllers]

        async def finish_references():
            await asyncio.gather(*tasks)
            for controller in controllers:
                controller.quote_guard_recovered = self._observer_wakeup
            preparation = self.profile_switch
            if (preparation is not None and preparation.promoted and self.mm_session is not None
                    and preparation.identity == (self.mm_session.id, self.mm_session.generation)):
                preparation.apply_guards(controllers)

        try:
            await self.owner.reconcile(core, before_admission=finish_references)
        except BaseException:
            for task in tasks:
                task.cancel()
            results = await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.gather(*(controller.release_reference_books()
                                   for controller, acquired in zip(controllers, results) if acquired is True),
                                 return_exceptions=True)
            raise

    async def _stop_startup_for_order_review(self, row):
        from hummingbot.core.control_errors import ControlConflict
        from hummingbot.core.recovery import bootstrap_order_review

        session = self.mm_session
        if (row['desired_state'] != 'running' or session.status != 'preparing'
                or self.start_task is None or self.start_task.done()
                or (row['control_version'], (session.id, session.generation)) != (self.applied_version, self.applied_mm_identity)):
            return False
        order_id = bootstrap_order_review(row['recovery_state'] or {})
        if order_id is None:
            return False

        def stop(current, now):
            current.status = 'stopping'
            current.generation += 1

        try:
            self.mm_session = await self._update_mm_session(
                owner_uuid=self.owner.owner_uuid, owner_generation=self.owner.generation, version=row['control_version'],
                session_id=session.id, generation=session.generation, change=stop, review_order_id=order_id)
        except ControlConflict:
            return False
        self.log.warning('Startup stopped for review of an expired Spot order with no conclusive venue outcome.',
                         extra={'event': 'mm_startup_order_review_required', 'reason_code': 'order_not_found_inconclusive'})
        self._observer_wakeup.set()
        return True

    async def stop_core(self, *, keep_market_data=False, deadline=None):
        from hummingbot.core.bot_ownership import SHUTDOWN_TIMEOUT_SECONDS

        if deadline is None:
            deadline = asyncio.get_running_loop().time() + SHUTDOWN_TIMEOUT_SECONDS
        previous_wait = self.observer_wait_until
        stop_wait = max(previous_wait or 0, time.monotonic() + STOP_OBSERVER_WAIT_SECONDS)
        self.observer_wait_until = stop_wait
        try:
            async with self.owner.persist_shutdown_risk(deadline):
                try:
                    if not keep_market_data and self.profile_switch is not None:
                        self.profile_switch.cancel_preparation()
                    stopped = await self._stop_core(keep_market_data=keep_market_data, deadline=deadline)
                finally:
                    if not keep_market_data:
                        self._retire_profile_switch()
                if stopped and (self._profile_cleanup_task is not None or (not keep_market_data and self._profile_history_tasks)):
                    stopped = await self.owner.flush_shutdown_risk(deadline) and await self._wait_profile_cleanup(
                        deadline, include_history=not keep_market_data)
        finally:
            try:
                risk_stored = await self.owner.flush_shutdown_risk(deadline)
            finally:
                if self.observer_wait_until == stop_wait:
                    self.observer_wait_until = previous_wait
                self.observer_progress_at = time.monotonic()
        return stopped and risk_stored

    async def _stop_for_halt(self):
        self.owner.allow_new_orders = False
        self.running, self.phase, self.error = False, "halted", "RecoveryRequired"
        core = self.hb.trading_core
        if (self.start_task is not None or core.strategy is not None
                or core.connector_manager.connectors or getattr(core, "_is_running", False)
                or (self.outflow_task is not None and not self.outflow_task.done())):
            if not await self.stop_core():
                raise RuntimeError("HALT cleanup did not complete; process recovery is required.")
            self.halt_requested = False
        elif getattr(self.owner, 'has_pending_halt', False) is True:
            await self.owner.flush_pending_halt()

    async def _stop_core(self, *, keep_market_data, deadline):
        loop = asyncio.get_running_loop()
        self.random_repeat = None
        self.running = False
        self.owner.allow_new_orders = False
        outflow_task = self._cancel_outflow()
        if self.automatic_order_recovery is not None:
            await self.automatic_order_recovery.close(deadline=deadline)
        strategy = self.hb.trading_core.strategy
        if strategy is not None and isinstance(getattr(getattr(strategy, "config", None), "mm_drawdown_scope", None), dict):
            self.observations.capture_drawdown(strategy, self.availability)
        if self.start_task is not None and not self.start_task.done():
            self.start_task.cancel()
            done, _ = await asyncio.wait({self.start_task}, timeout=max(0, min(0.5, deadline - loop.time())))
            if not done:
                return False
        self.start_task = None
        if loop.time() >= deadline:
            return False
        core = self.hb.trading_core
        if core.strategy is None and not core.connector_manager.connectors and not core._is_running:
            return outflow_task is None or (await self.owner.flush_shutdown_risk(deadline)
                                            and await self._wait_outflow_stop(outflow_task, deadline))
        options = {}
        if outflow_task is not None:
            # Preserve the first recovery checkpoint before waiting for a fill
            # already issued by the recorder, then settle it before order proof.
            options['after_initial_checkpoint'] = partial(self._wait_outflow_stop, outflow_task)
        if keep_market_data:
            self.profile_switch.retain_valuation_books(strategy)
            options.update(keep_market_data=True, after_executor_checkpoint=self.profile_switch.start_history)
        return await self.owner.shutdown_core(core, deadline=deadline, **options)

    def _cancel_outflow(self):
        task = self.outflow_task
        if task is None or task.done():
            return None
        if not task.cancelling():
            task.cancel()
        return task

    async def _wait_outflow_stop(self, task, deadline):
        done, _ = await asyncio.wait({task}, timeout=max(0, deadline - asyncio.get_running_loop().time()))
        if not done:
            self.log.warning("Spot terminal reconciliation is still running at the shutdown deadline.",
                             extra={'event': 'spot_outflow_shutdown_timeout'})
            return False
        await asyncio.gather(task, return_exceptions=True)
        if self.outflow_task is task:
            self.outflow_task = None
        return True

    def _retire_profile_switch(self):
        preparation, self.profile_switch = self.profile_switch, None
        if preparation is not None:
            # Fully drain canceled history before shutdown, independently of market-data reuse.
            preparation.history_scope = ()
            history = getattr(preparation, 'history', None)
            if history is not None:
                preparation.history = None
                task = history.task
                self._profile_history_tasks.add(task)
                task.add_done_callback(self._finish_profile_history)
                if not task.done() and not task.cancelling():
                    task.cancel()
            self._profile_cleanup_task = asyncio.create_task(preparation.close(), context=Context())

    def _finish_profile_history(self, task):
        self._profile_history_tasks.discard(task)
        if not task.cancelled():
            task.exception()

    def _profile_cleanup_finished(self):
        cleanup = self._profile_cleanup_task
        if cleanup is None:
            return True
        if not cleanup.done():
            return False
        self._profile_cleanup_task = None
        try:
            cleanup.result()
        except (Exception, asyncio.CancelledError) as error:
            self.log.warning("Profile market-data cleanup failed (%s).", type(error).__name__,
                             extra={'event': 'mm_profile_cleanup_failed'})
        return True

    async def _wait_profile_cleanup(self, deadline=None, *, include_history=True):
        cleanup = self._profile_cleanup_task
        tasks = {task for task in self._profile_history_tasks if not task.done()} if include_history else set()
        if cleanup is not None and not cleanup.done():
            tasks.add(cleanup)
        if tasks:
            timeout = None if deadline is None else max(0, deadline - asyncio.get_running_loop().time())
            _, pending = await asyncio.wait(tasks, timeout=timeout)
            if pending:
                self.log.warning("Profile cleanup is still running at the shutdown deadline.",
                                 extra={'event': 'mm_profile_cleanup_timeout'})
                return False
        return self._profile_cleanup_finished()

    def prepare_profile_switch(self, target, *, automatic=False):
        from hummingbot.cli.profile_switch import ProfileSwitchPreparation
        from hummingbot.core.startup_history import startup_history_scope

        if not self._profile_cleanup_finished():
            return
        config = self.mm_effective_config(target)
        provider = self.hb.trading_core.strategy.market_data_provider
        self.profile_switch = ProfileSwitchPreparation(
            target, provider, config['controller_config_overrides'], automatic=automatic,
            history_scope=startup_history_scope(config.get('mm_drawdown_scope'), config['controller_config_overrides']),
            wake_observer=None if automatic else self._observer_wakeup.set)

    async def observe_profile_switch(self, row):
        from hummingbot.core.mm_session import PROFILE_SWITCH_PREPARE_SECONDS, MMSession

        recovery = row['recovery_state'] or {}
        pending = recovery.get('mm_profile_switch')
        current = row['mm_session'] or {}
        preparation = self.profile_switch
        if preparation is not None:
            current_identity = current.get('id'), current.get('generation')
            if pending:
                keep = preparation.identity == (pending['target']['id'], pending['target']['generation'])
            elif preparation.promoted:
                keep = current_identity == preparation.identity
            else:
                keep = preparation.automatic and current_identity == (preparation.session.id, preparation.session.generation - 1)
            if not keep or row['desired_state'] != 'running':
                self._retire_profile_switch()
                preparation = None
        if not pending:
            return row
        target_id = pending['target']['id']
        error = None
        wait_for_guards = False
        if self.stop.is_set():
            return row
        expiry = current.get('step_expires_at')
        now = float(row['database_now'])
        if (row['control_version'], current.get('id'), current.get('generation')) != (
                pending['version'], pending['session_id'], pending['generation']) or row['desired_state'] != 'running':
            error = 'session_changed'
        elif expiry is not None and now >= expiry:
            error = 'session_changed'
        elif recovery.get('halt') or recovery.get('pending_mutations'):
            error = 'recovery_required'
        elif now >= pending['queued_at'] + PROFILE_SWITCH_PREPARE_SECONDS:
            error = 'profile_preparation_unavailable'
        elif preparation is None:
            if (not self.running or self.applied_version != row['control_version']
                    or self.applied_mm_identity != (current['id'], current['generation'])):
                return row
            target = MMSession.model_validate({**pending['target'], 'catalogue': current['catalogue']})
            self.prepare_profile_switch(target)
            return row
        elif not preparation.task.done():
            return row
        elif not preparation.ready:
            error = 'profile_preparation_unavailable'
        elif not preparation.candles_ready():
            return row
        else:
            deadline = pending['queued_at'] + PROFILE_SWITCH_PREPARE_SECONDS
            if expiry is not None:
                deadline = min(deadline, expiry)
            # Leave one observer turn before the request or current step expires.
            wait_for_guards = now < deadline - 1
            if wait_for_guards and not preparation.guards_ready:
                return row
        async with AsyncExitStack() as writes:
            if not error and not await _acquire_observer_write(writes, self.owner.order_write_scope()):
                return row
            if not error and not preparation.candles_ready(refresh=False):
                return row
            if not error and wait_for_guards and not preparation.guards_ready:
                return row  # The sample may have expired while waiting for the writer.
            # Rejecting a receipt leaves the old session's send authority intact.
            if self.stop.is_set():
                return row
            self.owner.require_owner_connection()
            if not error and self.owner.has_pending_risk and not self.owner.has_pending_halt:
                # Keep the prepared target until the market pause is durable
                # and the switch transaction can compare its effective policy.
                return row
            observation, cancelled = await _drain_mm_session_write(partial(
                self.store.finish_profile_switch, owner_uuid=self.owner.owner_uuid, owner_generation=self.owner.generation,
                target_id=target_id, error=error, advisory_lock=self.owner._advisory_lock_exists(),
                halt_pending=lambda: self.owner.has_pending_risk,
                candle_deadline=None if error else preparation.candle_deadline,
                guards_ready=(lambda: preparation.guards_ready) if wait_for_guards else None,
                return_observation=True))
        if observation and preparation is not None:
            preparation.promoted = True
        if cancelled is not None:
            raise cancelled
        if observation is None:
            return row  # Promotion was deferred. Keep the receipt and its prepared market data.
        if observation:
            self.owner.require_owner_connection()
            return observation  # Cutover rechecks ownership and control again after stopping the old runtime.
        if preparation is not None:
            self._retire_profile_switch()
        return await self.owner.observe_state()

    def prepare_next_random_profile(self, row, session, rng):
        from math import inf, nextafter

        from hummingbot.core.mm_session import PROFILE_SWITCH_PREPARE_SECONDS

        step_end = session.step_expires_at
        recovery = row['recovery_state'] or {}
        step = (session.id, session.generation, session.step_index)
        if self.random_repeat != step:
            self.random_repeat = None
        if (self.profile_switch is not None or not self.running or session.status != 'running'
                or self.random_repeat == step
                or row['desired_state'] != 'running' or row['control_version'] != self.applied_version
                or (session.id, session.generation) != self.applied_mm_identity
                or any(recovery.get(key) for key in ('mm_profile_switch', 'halt', 'pending_mutations'))
                or session.request.selection != 'random' or step_end is None
                or session.expires_at is not None and step_end >= session.expires_at
                or not self._profile_cleanup_finished()):
            return
        lead = min(PROFILE_SWITCH_PREPARE_SECONDS, session.request.step_duration_seconds / 2)
        if 0 < step_end - float(row['database_now']) <= lead and not session.has_volatility_pause(recovery):
            target = session.model_copy(deep=True)
            if target.advance(now=nextafter(step_end, inf), rng=rng) and target.status == 'preparing':
                if (len(session.request.profile_ids) > 1 and target.profile_id == session.profile_id
                        and self.phase == 'running' and self.owner.allow_new_orders):
                    self.random_repeat = step
                else:
                    self.prepare_profile_switch(target, automatic=True)

    @staticmethod
    def advance_profile(session, now, rng, prepared, *, repeat=None):
        session.advance(now=now, rng=rng, repeat=repeat == (session.id, session.generation, session.step_index))
        if prepared is not None and (session.id, session.generation, session.step_index, session.status) == (
                *prepared[:3], 'preparing'):
            session.profile_id = prepared[3]

    def snapshot(self, *, include_reporting=True):
        from hummingbot.cli.admin_operations import process_identity
        observations = self.observations.capture(self.hb.trading_core, self.owner, self.availability,
                                                 include_reporting=include_reporting)
        return {"name": self.settings.bot_id, "running": self.running, "phase": self.phase,
                "identity": process_identity(self),
                "error": self.error, "available_configs": self.catalogue,
                "automatic_recovery": dict(self.automatic_order_recovery.status) if self.automatic_order_recovery else None,
                "configuration_sha256": self.config_hashes, "engine": observations["engine"],
                "balances": observations["balances"], "reporting_unavailable": observations["reporting_unavailable"],
                "availability": self.service_status(persisted=True),
                "mm_drawdown": observations["mm_drawdown"],
                "spot_outflow": observations["spot_outflow"],
                "mm_session": self.mm_session.model_dump(mode="json", exclude={"catalogue"}) if self.mm_session else None,
                "mm_liquidity": self.mm_liquidity_state,
                "mm_overview": getattr(self, "mm_overview_state", None),
                "mm_markets": [{"market": "spot" if controller.config.connector_name == "okx" else "perpetual",
                                "connector": controller.config.connector_name, "pair": controller.config.trading_pair,
                                "ready": bool(controller.processed_data.get("ready")), "admitted": controller.session_admitted,
                                "reference_price": str(controller.processed_data["reference_price"]) if "reference_price" in controller.processed_data else None,
                                "reason": controller.processed_data.get("reason"),
                                "quote_guard": controller.processed_data.get("quote_guard"),
                                "inventory_skew": controller.processed_data.get("inventory_skew"),
                                "inventory_reduction": getattr(controller, 'reduction_status', None),
                                "spread_policy": controller.processed_data.get("spread_policy")} for controller in self._mm_controllers()],
                "reporting": observations["reporting"],
                "funding_sync": self.funding.status(now_ms=int(time.time() * 1000)),
                "credential_versions": self.managed_credentials.versions.copy() if self.managed_credentials is not None else {},
                "credential_owner": ({"owner_uuid": self.owner.owner_uuid, "generation": self.owner.generation}
                                     if self.managed_credentials is not None else None),
                "reporting_timezone": self.admin_settings.reporting_timezone if hasattr(self, "admin_settings") else "Asia/Ho_Chi_Minh",
                "format_status": None}

    def _may_retry_credential_load(self, row):
        recovery = row['recovery_state'] or {}
        operation = recovery.get('credential_operation') or {}
        return (not self.stop.is_set() and not self.halt_requested
                and not any(recovery.get(key) for key in ('halt', 'pending_mutations'))
                and (not operation or (operation.get('action') == 'credentials_set' and row['desired_state'] == 'stopped')))

    async def _finish_credential_set(self, storage, operation, versions, *, error=None):
        from hummingbot.cli.credential_runtime import retryable_credential_load

        try:
            return await self.managed_credentials.call(storage.finish_set, operation['id'], self.owner.owner_uuid,
                                                       self.owner.generation, versions=versions, error=error)
        except Exception as storage_error:
            if not retryable_credential_load(storage_error):
                raise
            # On a lost COMMIT reply, the same receipt can already be complete.
            receipt = await self.managed_credentials.call(storage.operation, operation['id'])
            if receipt and receipt['result']['credential_version'] == operation['version']:
                if error is not None and receipt['status'] == 'failed' and receipt['error'] == error:
                    return True
                if error is None and receipt['status'] == 'succeeded' and versions.get(operation['connector']) == operation['version']:
                    return True
            raise

    async def _wait_for_credential_load(self, row, error):
        # Recheck the control version and operation before the next attempt.
        self.owner.allow_new_orders = False
        delay = self.availability.fail('configuration', 'configuration_unavailable', error, retry=True)
        self._credential_retry_at = time.monotonic() + delay
        operation = (row['recovery_state'] or {}).get('credential_operation')
        self.phase = 'credential_waiting' if operation or row['desired_state'] == 'running' else 'stopped'
        await self.publish_status(row['control_version'])

    @trace_runtime('service.observe')
    async def observe_once(self):
        from hummingbot.core.order_submission_guard import install_guard
        from hummingbot.model.bot_state_store import ControlConflict

        if self._publication_task is not None and self._publication_task.done() and not self._publication_lock.locked():
            await self._drain_publication()

        if self.migrations_pending:
            from hummingbot.model.db_migration.postgres.runner import (
                BOOTSTRAP_TIMEOUT,
                bootstrap_postgres,
                migration_owner_available,
            )
            if not await asyncio.to_thread(migration_owner_available, self.engine):
                self.phase = "standby"
                return

            # No trading owner is admitted here. Keep responsive health distinct
            # from loop stalls while the DB runner enforces its own deadline.
            self.phase = "migrating"
            self.observer_wait_until = time.monotonic() + BOOTSTRAP_TIMEOUT
            try:
                complete = await asyncio.to_thread(bootstrap_postgres, self.engine, auto_migrate=True,
                                                   allow_standby=True, total_timeout=BOOTSTRAP_TIMEOUT,
                                                   require_reporting=self.reporting_mode != 'legacy')
            finally:
                self.observer_wait_until = None
                self.observer_progress_at = time.monotonic()
            self.phase = "standby"
            if not complete:
                self.phase = "standby"
                return
            self.migrations_pending = False
            self.store.checkpoint_schema_pending = False

        # Only try the dedicated session acquisition when we do not have it.
        if self.owner.connection is None and not self.owner.try_acquire():
            self.phase = "standby"
            return
        install_guard(self.owner)
        self.owner.runtime_ready_check = self.runtime_healthy
        if getattr(self.owner, 'has_pending_halt', False) is True:
            # A contended write can leave the manual HALT pending. Give shutdown
            # priority over the automatic reconciliation and profile work below.
            await self._stop_for_halt()
            return
        row = await self.owner.observe_state()
        if row.get('desired_state') == 'running':
            self._profile_cleanup_finished()
            if self.profile_switch is not None or (row['recovery_state'] or {}).get('mm_profile_switch'):
                row = await self.observe_profile_switch(row)
        if await self.observe_recovery_operation(row):
            await self._publish_observed_status(row, recovery=True)
            return
        if await self.observe_credential_operation(row):
            self.mm_liquidity_state = self.liquidity_observer = None
            self.mm_overview_state = self.overview_recovery_observer = None
            await self.publish_status(row["control_version"])
            return
        if (row.get('desired_state') == 'stopped' and not self.running and row['control_version'] == self.applied_version
                and (row['recovery_state'] or {}).get('mm_profile_switch')):
            # Credential operations can leave a superseded request after stopping.
            row = await self.observe_profile_switch(row)
        guard = getattr(self.owner, "spot_outflow", None)
        invalid_checkpoint = None
        if guard is None:
            from hummingbot.core.spot_outflow_guard import checkpoint_outflow_status
            if not self.observations.capture_checkpoint(
                    "spot_outflow", lambda: checkpoint_outflow_status((row["recovery_state"] or {}).get("spot_outflow")),
                    self.availability):
                invalid_checkpoint = "spot_outflow_checkpoint_invalid"
        if hasattr(guard, "projection") and guard.projection is not None:
            from hummingbot.core.spot_outflow_guard import SpotOutflowGuard
            if isinstance(guard, SpotOutflowGuard):
                row = await guard.advance_observation(row)
        from hummingbot.core.mm_drawdown import checkpoint_drawdown_status
        if getattr(self.hb.trading_core, "strategy", None) is None:
            if not self.observations.capture_checkpoint(
                    "drawdown", lambda: checkpoint_drawdown_status(
                        (row["recovery_state"] or {}).get("strategy_checkpoints", {}).get("life_mm_profiles.yaml", {})),
                    self.availability):
                invalid_checkpoint = invalid_checkpoint or "drawdown_checkpoint_invalid"
        if invalid_checkpoint is not None and row["desired_state"] == "running":
            # Diagnostics cannot turn invalid durable risk data into permission
            # to start. Reuse HALT/reconciliation, preserving the raw checkpoint.
            self.owner.allow_new_orders = False
            if not (row["recovery_state"] or {}).get("halt"):
                await self.owner._require_recovery_async(invalid_checkpoint, retry=False)
            row = await self.owner.observe_state()
        if row["config_type"] == "mm-session" and row.get("mm_session"):
            from random import SystemRandom

            self.mm_session = self._validated_mm_session(row["mm_session"])
            if await self._stop_startup_for_order_review(row):
                return  # The next observation drains the revoked generation through normal Stop.
            rng = SystemRandom()
            self.prepare_next_random_profile(row, self.mm_session, rng)
            recovery = row['recovery_state'] or {}
            session_expired = (self.mm_session.expires_at is not None
                               and float(row['database_now']) >= self.mm_session.expires_at)
            if (row["desired_state"] == "running"
                    and self.mm_session.status in ("preparing", "running")
                    and self.mm_session.step_expires_at is not None
                    and float(row["database_now"]) >= self.mm_session.step_expires_at
                    and (not recovery.get('halt') or session_expired)
                    and (session_expired or not (recovery.get('pending_mutations')
                                                 or self.mm_session.has_volatility_pause(recovery)
                                                 or self.mm_startup_pending()))):
                can_prepare_handoff = (self.running and not self.stop.is_set()
                                       and row['control_version'] == self.applied_version
                                       and (self.mm_session.id, self.mm_session.generation) == self.applied_mm_identity
                                       and not any(recovery.get(key) for key in ('halt', 'pending_mutations', 'mm_profile_switch'))
                                       and (self.automatic_order_recovery is None or not self.automatic_order_recovery.active))
                preparation = self.profile_switch if can_prepare_handoff else None
                prepared = ((*preparation.identity, preparation.session.step_index, preparation.session.profile_id)
                            if preparation is not None and preparation.automatic else None)
                repeat = (self.random_repeat if can_prepare_handoff and self.phase == 'running'
                          and self.owner.allow_new_orders else None)
                advance = self.advance_profile
                try:
                    self.mm_session, row = await self._update_mm_session(
                        owner_uuid=self.owner.owner_uuid, owner_generation=self.owner.generation, version=row["control_version"],
                        session_id=self.mm_session.id, generation=self.mm_session.generation,
                        change=lambda session, now: advance(session, now, rng, prepared, repeat=repeat),
                        rollover_pending=lambda: self.owner.has_pending_risk or self.mm_startup_pending(),
                        return_observation=True)
                except ControlConflict:
                    return
                self.random_repeat = None
                if prepared == (self.mm_session.id, self.mm_session.generation, self.mm_session.step_index,
                                self.mm_session.profile_id) and self.mm_session.status == 'preparing':
                    preparation.promoted = True
                self.owner.require_owner_connection()
        else:
            self.mm_session = None
        mm_identity = (self.mm_session.id, self.mm_session.generation) if self.mm_session else None
        self.owner.mm_wallet_scope = mm_identity
        self.owner.mm_ready_check = self.mm_runtime_ready if self.mm_session else None
        self.owner.mm_order_ready_check = self.mm_runtime_order_ready if self.mm_session else None
        self.owner.mm_spot_entry_denial = (
            self.mm_spot_entry_denial if os.getenv('MM_SPOT_EARLY_STOP_CHECK', 'demo') == 'demo'
            and self.mm_session and self.mm_session.request.market_mode == 'spot' else None)
        self.owner.mm_quote_check = (self.mm_quote_valid if self.mm_session and any(
            config.spread_policy.enabled for config in self.mm_session.catalogue.markets.values()) else None)
        version = row["control_version"]
        same_intent = (version, mm_identity) == (self.applied_version, self.applied_mm_identity)
        retry_credentials = (same_intent and self._credential_retry_at is not None
                             and self._may_retry_credential_load(row))
        if retry_credentials and time.monotonic() < self._credential_retry_at:
            await self.publish_status(version, wait=False)
            return
        self._credential_retry_at = None
        if not same_intent or retry_credentials:
            self.phase = "stopping"
            automatic = self.automatic_order_recovery
            keep_market_data = (self.running and self.profile_switch is not None and self.profile_switch.promoted
                                and row['desired_state'] == 'running' and mm_identity == self.profile_switch.identity
                                and (not self.profile_switch.automatic or version == self.applied_version)
                                and (automatic is None or not automatic.active)
                                and not self.stop.is_set()
                                and not any((row['recovery_state'] or {}).get(key) for key in ('halt', 'pending_mutations')))
            if keep_market_data and self.profile_switch.automatic:
                preparation_ready = self.profile_switch.ready and self.profile_switch.candles_ready(refresh=False)
                self.log.log(logging.INFO if preparation_ready else logging.WARNING,
                             "Random MM profile cutover selected market data reuse",
                             extra={"event": "mm_random_profile_cutover", "step_index": self.mm_session.step_index,
                                    "preparation_ready": preparation_ready, "guards_ready": self.profile_switch.guards_ready})
            stopped = await self.stop_core(keep_market_data=True) if keep_market_data else await self.stop_core()
            if not stopped:
                raise RuntimeError("Service cleanup did not complete; process exit is required.")
            latest = await self.owner.observe_state()
            if latest["control_version"] != version or latest.get("mm_session") != row.get("mm_session"):
                return
            row = latest
            self.applied_version = version
            self.applied_mm_identity = mm_identity
            self.error = None
            self.halt_requested = False
            credential_io = False
            operation = (row["recovery_state"] or {}).get("credential_operation") or {}
            finishing_stop = (row['desired_state'] == 'stopped' and self.mm_session is not None
                              and self.mm_session.status == 'stopping' and not operation)
            try:
                if finishing_stop and self.managed_credentials is not None:
                    # Stop leaves the credential bundle installed. Let the read-only check drain independently.
                    await self.detach_credential_readers(keep_funding=True, wait_for_reconciliation=False)
                elif self.managed_credentials is not None:
                    previous_versions = self.managed_credentials.versions.copy() if keep_market_data else None
                    keep_funding = keep_market_data and not operation
                    # A cancelling read-only Check can drain during a same-bundle handoff.
                    await self.detach_credential_readers(keep_funding=keep_funding, wait_for_reconciliation=not keep_funding)
                    credential_io = True
                    storage = None
                    if operation.get("action") == "credentials_set":
                        from hummingbot.model.credential_store import CredentialStore
                        storage = CredentialStore(self.store)
                        if not await self.managed_credentials.call(storage.claim_set,
                                                                   operation["id"], self.owner.owner_uuid, self.owner.generation):
                            self.applied_version = None
                            return
                    # Explicit bounded dependency wait while stopped; health
                    # remains responsive and does not confuse this with loop stall.
                    self.observer_wait_until = time.monotonic() + 45
                    try:
                        options = {"before_replace": self.detach_credential_readers} if keep_funding else {}
                        versions = await self.managed_credentials.reload(**options)
                        credential_io = False
                        if previous_versions is not None and previous_versions != versions:
                            if not await self.stop_core():
                                raise RuntimeError('Prepared market cleanup did not complete.')
                        if storage is not None:
                            credential_io = True
                            completed = await self._finish_credential_set(storage, operation, versions)
                            credential_io = False
                            if not completed:
                                self.applied_version = None
                                return
                    finally:
                        self.observer_wait_until = None
                # Recovery must remain reachable even if the old trading
                # configuration/credentials cannot currently be loaded. Reset
                # increments control_version; a later Start validates normally.
                selection_validated = not (row["recovery_state"] or {}).get("halt")
                if selection_validated:
                    await self.validate_selection(row)
                self.availability.clear("configuration")
                # Cleanup and configuration loading can both yield to a newer
                # stop/switch. Never prepare an engine from the old intent.
                latest = await self.owner.observe_state()
                if latest["control_version"] != version or latest.get("mm_session") != row.get("mm_session"):
                    return
                if not selection_validated and not (latest["recovery_state"] or {}).get("halt"):
                    # A concurrent maintenance/reset cannot use the skipped
                    # validation as trading authority, even on the same version.
                    self.applied_version = None
                    return
                row = latest
                if row["desired_state"] == "running" and (row["recovery_state"] or {}).get("halt"):
                    # A replacement process cannot resolve an ambiguous send by
                    # repeatedly constructing a trading strategy. Keep its owner,
                    # observer and recovery API alive, without touching the prior
                    # runtime/intent fences. Already-started reconciliation still
                    # drains its restored orders in the path below.
                    self.owner.allow_new_orders = False
                    self.phase = "halted"
                    self.log.warning("Trading bootstrap withheld: durable HALT requires operator recovery.",
                                     extra={"event": "trading_bootstrap_blocked", "reason_code": "recovery_required"})
                elif row["desired_state"] == "running":
                    try:
                        await self.owner.prepare(version, row["config_file_path"])
                    except ControlConflict:
                        self.applied_version = None
                        return
                    self.hb.trading_core.before_strategy_start = (self._reconcile_mm_startup if mm_identity is not None
                                                                  else self.owner.reconcile)
                    self.phase = "starting"
                    self.start_task = asyncio.create_task(self.start_strategy(row))
                else:
                    self.phase = "stopped"
            except Exception as error:
                if keep_market_data and not await self.stop_core():
                    raise RuntimeError('Prepared market cleanup did not complete.') from error
                from hummingbot.cli.credential_runtime import retryable_credential_load
                reader_draining = isinstance(error, (FundingDrainTimeout, ReconciliationDrainTimeout))
                if (reader_draining or (credential_io and retryable_credential_load(error))) and self._may_retry_credential_load(row):
                    await self._wait_for_credential_load(row, error)
                    return
                if self.managed_credentials is not None and operation.get("action") == "credentials_set":
                    from hummingbot.model.credential_store import CredentialStore
                    code = getattr(error, "code", "credential_load_failed")
                    try:
                        finalized = await self._finish_credential_set(CredentialStore(self.store), operation, {}, error=code)
                    except Exception as storage_error:
                        if not retryable_credential_load(storage_error):
                            raise
                        if self._may_retry_credential_load(row):
                            await self._wait_for_credential_load(row, storage_error)
                            return
                    else:
                        if not finalized:
                            self.applied_version = None
                            return
                self.availability.fail("configuration", "configuration_unavailable", error, operator=True)
                self.phase, self.error = "halted", type(error).__name__
                self.log.error("Configuration bootstrap failed type=%s version=%s", self.error, version)
        if (row["desired_state"] == "stopped" and not self.running
                and (self.applied_version, self.applied_mm_identity) == (version, mm_identity)
                and self.mm_session is not None and self.mm_session.status == "stopping"):
            # The applied intent already drained the runtime. HALT can change
            # the service phase while the terminal session write is being retried.
            try:
                self.mm_session = await self._update_mm_session(
                    owner_uuid=self.owner.owner_uuid, owner_generation=self.owner.generation, version=version,
                    session_id=self.mm_session.id, generation=self.mm_session.generation,
                    change=lambda session, now: setattr(session, "status", "stopped"))
            except ControlConflict:
                return
            if self.managed_credentials is not None and not self.managed_credentials.loaded:
                # A cold owner can finish Stop before loading credentials for idle readers.
                self._credential_retry_at = time.monotonic()
        if self.start_task is not None and self.start_task.done():
            success = not self.start_task.cancelled() and self.start_task.exception() is None and self.start_task.result()
            self.start_task = None
            if success:
                self.running, self.phase = True, "running"
            else:
                self.running, self.phase, self.error = False, "halted", "StrategyStartFailed"
                if not await self.stop_core():
                    raise RuntimeError("Failed startup cleanup did not complete.")
        core = self.hb.trading_core
        if self.halt_requested:
            self.phase, self.error = "halted", "StrategyRiskStop"
            if not await self.stop_core():
                raise RuntimeError("Risk-stop cleanup did not complete.")
            self.halt_requested = False
        if self.running:
            problem = await self.confirmed_runtime_problem()
            if problem is not None:
                self.availability.fail("runtime", problem, operator=True)
                await self.owner._require_recovery_async("A required runtime task failed; inspect service availability status.",
                                                         runtime_reason=problem, retry=False, **self.runtime_failure_context())
                self.running, self.phase, self.error = False, "halted", problem
                if not await self.stop_core():
                    raise RuntimeError("Failed runtime-task cleanup did not complete.")
        if getattr(self.owner, 'has_pending_halt', False) is True:
            await self._stop_for_halt()
            return
        if self.running:
            automatic = self.automatic_order_recovery
            if automatic is not None:
                automatic.poll(core)
            if self.mm_session is not None and (automatic is None or not automatic.active or automatic.isolated):
                try:
                    admitted = not (row["recovery_state"] or {}).get("halt") and await self.admit_mm_session()
                except ControlConflict:
                    self.mm_readiness_reason = 'session_update_pending'
                    admitted = False
                except ValueError:
                    admitted = False
                self.phase = "running" if admitted else "waiting_for_mm_readiness"
                if not admitted:
                    controllers = self._mm_controllers()
                    await self._withdraw_unverified_quotes(controllers, halted=(row["recovery_state"] or {}).get("halt"))
                elif (self.profile_switch is not None and self.profile_switch.promoted
                      and all(controller._startup_stage == 'ready' for controller in self._mm_controllers())):
                    valuation_task = getattr(core.strategy, 'mm_valuation_task', None)
                    if valuation_task is None or valuation_task.done():
                        self._retire_profile_switch()
            # A native timeout can close the gate while session admission or
            # quote withdrawal is awaiting. Judge health from the current pause.
            automatic_active = automatic is not None and automatic.active
            if automatic_active:
                if not automatic.isolated:
                    for controller in self._mm_controllers():
                        controller.revoke_session()
                if not automatic.isolated or self.phase == 'running':
                    self.phase = 'reconciling_orders'
            recorder_healthy = core.trade_fill_db is not None and core.trade_fill_db.persistence_healthy
            trading_healthy = recorder_healthy and core._strategy_running
            if trading_healthy and getattr(self.owner, 'shutdown_requested', False) is True:
                # begin_shutdown() can close admission while this observation is awaiting.
                # close() owns the final checkpoint and status publication.
                self.phase = "stopping"
                return
            if not trading_healthy or (not self.owner.allow_new_orders and not automatic_active):
                self.log.warning("Trading health failed recorder_healthy=%s strategy_running=%s admission_open=%s reconciling=%s",
                                 recorder_healthy, core._strategy_running, self.owner.allow_new_orders, automatic_active,
                                 extra={"event": "trading_health_failed"})
                await self.owner._require_recovery_async("Trading/recorder health requires reconciliation.", retry=False)
                self.phase, self.error = "halted", "TradingHealthFailed"
                if not await self.stop_core():
                    raise RuntimeError("Degraded runtime cleanup did not complete.")
        durable_halt = await self.owner.observe_halt()
        if getattr(self.owner, 'has_pending_halt', False) is True:
            await self._stop_for_halt()
            return
        if durable_halt:
            recovering_prior_halt = (self.start_task is not None and not self.start_task.done()
                                     and self.owner.reconciling is True
                                     and bool((row["recovery_state"] or {}).get("halt")))
            if recovering_prior_halt:
                # Cold recovery must cancel restored exchange orders before its
                # prior-HALT rejection. It has no permission to add new risk.
                self.owner.allow_new_orders = False
                self.running, self.phase, self.error = False, "starting", "RecoveryRequired"
            else:
                await self._stop_for_halt()
        await self.capture_liquidity_observation(wait=False)
        if self.mm_session is None or self.liquidity_observer is not None:
            self.capture_overview_observation()
        await self._publish_observed_status(row)
        await self.poll_reconciliation()
        self.poll_funding()
        self.poll_outflow()

    def poll_outflow(self, *, terminal_guard=None):
        from hummingbot.client.config.mm_profiles import MAX_MM_QUOTE_LEVELS_PER_SIDE
        from hummingbot.core.spot_outflow_guard import SpotOutflowGuard
        owner = self.owner
        guard = getattr(owner, "spot_outflow", None)
        if (not isinstance(guard, SpotOutflowGuard) or guard.initializing or self.stop.is_set()
                or (self.outflow_task is not None and not self.outflow_task.done())):
            return
        if terminal_guard is not None and (guard is not terminal_guard or not self.running or not self.owner.allow_new_orders):
            return
        now = time.monotonic()
        local_only = now < (self._outflow_retry_at if terminal_guard is not None else self.next_outflow_poll)
        if local_only:
            if terminal_guard is None or not guard.has_local_retry():
                return
        else:
            self.next_outflow_poll = now + 1

        async def observe():
            try:
                if guard.projection is None:
                    await guard.initialize()

                def can_recheck():
                    return (not guard.reason_code and self.owner is owner
                            and owner.spot_outflow is guard and self.running and owner.allow_new_orders
                            and not self.stop.is_set())

                def can_join():
                    return not guard.terminal_reason_code() and can_recheck()

                drained = not local_only and await guard.reconcile_terminal(
                    can_join=can_join, followup_limit=MAX_MM_QUOTE_LEVELS_PER_SIDE)
                # A terminal commit can arrive while REST is running or after
                # its retry timer was armed. Both paths use the same worker.
                if guard.has_local_retry():
                    drained = await guard.reconcile_late_commits(can_recheck)
                if local_only:
                    if not can_join():
                        return  # Preserve the retry budget of any remaining failure.
                    if not drained:
                        self.next_outflow_poll = 0  # Unattempted arrivals can run on the next tick.
                if guard.reason_code == "spot_outflow_observation_unavailable":
                    guard.reason_code = None
                terminal_failure = guard.terminal_reason_code()
                if terminal_failure:
                    self.next_outflow_poll = self._outflow_retry_at = time.monotonic() + self.availability.fail(
                        "spot_outflow", terminal_failure, retry=True)
                else:
                    # The bounded batch can leave unattempted orders, including
                    # arrivals during an awaited proof. Keep their reservations
                    # and ordinary polling cadence; backlog is not a read failure.
                    self.availability.clear("spot_outflow")
                    self._outflow_retry_at = 0
                    if (drained and self.running and not self.stop.is_set() and self.owner is owner
                            and owner.allow_new_orders and owner.spot_outflow is guard and guard.reason_code is None):
                        for controller in self._mm_controllers():
                            controller.notify_spot_outflow_ready(guard.policy['trading_pair'])
            except Exception as error:
                await self.owner._read_owner_async(identity_only=True)
                self.hb.trading_core.trade_fill_db.assert_persistence_healthy()
                guard.reason_code = "spot_outflow_observation_unavailable"
                self.next_outflow_poll = self._outflow_retry_at = time.monotonic() + self.availability.fail(
                    "spot_outflow", "spot_outflow_observation_unavailable", error, retry=True)
            finally:
                # The recorder can hold bot_state past the Stop deadline.
                # Once it drains, allow the same owner to persist queued HALT.
                if (self.owner is owner and getattr(owner, 'has_pending_halt', False) is True
                        and owner.connection is not None and not owner.lost):
                    await owner.flush_pending_halt()
        self.outflow_task = asyncio.create_task(observe(), context=Context() if terminal_guard is not None else None)

    async def capture_liquidity_observation(self, *, wait=True):
        from hummingbot.core.mm_liquidity import LiquidityObserver, capture_liquidity

        try:
            if self.mm_session is not None and self.liquidity_observer is None:
                if self._liquidity_restore_task is None:
                    read_checkpoint = self.owner.store.read_liquidity_checkpoint
                    self._liquidity_restore_task = asyncio.create_task(
                        asyncio.to_thread(lambda: LiquidityObserver(read_checkpoint())))
                    self._liquidity_restore_task.add_done_callback(self._liquidity_restore_finished)
                if not wait and not self._liquidity_restore_task.done():
                    return  # Publication keeps the saved frame until this observer can sample.
                self.liquidity_observer = await asyncio.shield(self._liquidity_restore_task)
                self._liquidity_restore_task = None
            self.mm_liquidity_state = capture_liquidity(self)
            self.availability.clear("liquidity")
        except Exception as error:
            self._liquidity_restore_task = None
            self.mm_liquidity_state = self.liquidity_observer = None
            self.mm_overview_state = self.overview_recovery_observer = None
            self.availability.fail("liquidity", "liquidity_observation_unavailable", error)

    def _liquidity_restore_finished(self, task):
        if not task.cancelled():
            task.exception()  # The observer can consume a failed read on a later tick.
        self._observer_wakeup.set()

    def capture_overview_observation(self):
        # Optional reporting cannot change admission, order state or lifecycle.
        from hummingbot.cli.overview_capture import capture_overview
        try:
            self.mm_overview_state = capture_overview(self)
            self.availability.clear("overview")
        except Exception as error:
            self.mm_overview_state = None
            self.overview_recovery_observer = None
            self.availability.fail("overview", "overview_observation_unavailable", error)

    def _publication_lifecycle(self, version):
        return self.owner.owner_uuid, self.owner.generation, version, self.phase, self.running, self.error

    async def _publish_observed_status(self, row, *, recovery=False):
        version = row['control_version']
        options = {}
        if recovery:
            session = row.get('mm_session')
            if session is not None and not isinstance(session, dict):
                await self.publish_status(version)
                return
            options['recovery_row'] = row
        # A lifecycle change requires publication even if the version is already acknowledged.
        if row.get('acknowledged_version') == version and self._publication_lifecycle(version) == self._published_lifecycle:
            options['wait'] = False
        await self.publish_status(version, **options)

    def _prepare_status_publication(self, version, *, recovery_row=None):
        # Connector/strategy state is loop-owned. Only the detached snapshot
        # and immutable ownership identity may cross to the database worker.
        from hummingbot.core.mm_liquidity import copy_liquidity_checkpoint
        from hummingbot.model.observed_state import DISPLAY_KEYS

        started = time.monotonic()
        observed_at = time.time()
        sampled = self.reporting_mode in ('display', 'split', 'outbox')
        identity = (self._publication_lifecycle(version), getattr(self.mm_session, 'id', None),
                    getattr(self.mm_session, 'generation', None))
        display_due = (self.reporting_mode not in ('legacy', 'drain') and
                       (self._last_display is None or self._last_display[0] != identity
                        or started - self._last_display[1] >= 1))
        # Funding polls start after status capture. At a one-second interval
        # every display tick can otherwise see the previous, just-overdue
        # checkpoint. Shift the cadence once on recovery, before skipping data.
        if sampled and not display_due and self._last_display_funding in ('waiting', 'unavailable', 'backfilling'):
            display_due = self.funding.status(now_ms=int(observed_at * 1000))['state'] == 'observed'
        # Capture the opening sample until the verified account has cash data.
        # Risk, guard and control observations always run at the original cadence.
        skip_report = (sampled and not display_due and self._daily_signature is not None
                       and self._daily_signature.opening_account is not None and started < self._daily_next_write_at
                       and not self._last_report_unavailable and not recovery_row)
        snapshot = self.snapshot(include_reporting=False) if skip_report else self.snapshot()
        if not skip_report:
            self._last_report_unavailable = bool(snapshot.get('reporting_unavailable'))
        if recovery_row is not None:
            # Recovery can run before this process has loaded the stopped MM session.
            session = recovery_row.get('mm_session')
            observed = {key: value for key, value in session.items() if key != 'catalogue'} if session is not None else None
            snapshot = {**snapshot, 'mm_session': observed}
        # Keep only inputs used by record_guards and the cash baseline in
        # the control writer. Do not traverse the private history on skipped turns.
        status = deepcopy({key: value for key, value in snapshot.items() if key != 'mm_liquidity'
                           and (not sampled or key not in DISPLAY_KEYS or key in ('mm_markets', 'reporting'))})
        if not sampled and 'mm_liquidity' in snapshot:
            status['mm_liquidity'] = copy_liquidity_checkpoint(snapshot['mm_liquidity'])
        now = time.monotonic()
        signature = self._daily_signature
        due = False
        if not skip_report and not status.get("reporting_unavailable") and now >= self._daily_retry_at:
            try:
                signature = DailyBalanceCoverage.capture(status, now=time.time())
                due = now >= self._daily_next_write_at or signature.adds_to(self._daily_signature)
            except (ValueError, TypeError, KeyError, OverflowError, OSError):
                # Leave malformed samples to the isolated writer without bypassing the retry deadline.
                signature = None
                due = now >= self._daily_next_write_at or self._daily_signature is not None
        fields = dict(owner_uuid=self.owner.owner_uuid, owner_generation=self.owner.generation,
                      version=version, status=status, revision=self.revision, save_balances=due)
        if sampled:
            fields['observed_at'] = observed_at
        if display_due and not (self._liquidity_restore_task is not None and snapshot.get('mm_liquidity') is None):
            display = {key: status[key] if key in status else deepcopy(snapshot[key])
                       for key in DISPLAY_KEYS - {'mm_liquidity'} if key in snapshot}
            if 'mm_liquidity' in snapshot:
                source = snapshot['mm_liquidity']
                if not sampled:
                    display['mm_liquidity'] = status['mm_liquidity']
                elif source is self.mm_liquidity_state and isinstance(source, dict):
                    # LiquidityObserver.observe already detached every nested
                    # map. Overview only replaces a top-level checkpoint.
                    display['mm_liquidity'] = source.copy()
                else:
                    display['mm_liquidity'] = copy_liquidity_checkpoint(source)
            fields['_display'] = dict(owner_uuid=self.owner.owner_uuid, owner_generation=self.owner.generation,
                                      revision=self.revision, version=version, session=status.get('mm_session'),
                                      sequence=time.monotonic_ns(), captured_at=observed_at, display=display,
                                      lifecycle={k: status.get(k) for k in ('running', 'phase')}, identity=identity)
        if sampled and not due:
            status.pop('reporting', None)
        if status.get('mm_liquidity') is None:
            fields['preserve_liquidity'] = True
        if self.reporting_mode != 'legacy':
            fields['_capture_ms'] = 1000 * (time.monotonic() - started)
        return fields, now, signature, due

    def _write_status_publication(self, fields):
        # Normalize only the detached payload on the existing publication worker.
        # Keep the actual written dictionary in context: publish annotates it
        # with optional daily-snapshot errors used by the loop's retry cadence.
        from hummingbot.model.bot_state_store import normalize_publication_status

        fields['status'] = normalize_publication_status(fields['status'])
        return self.owner.store.publish(**{k: v for k, v in fields.items() if k not in ('_display', '_capture_ms')})

    def _offer_display(self, fields, now):
        frame = fields.get('_display')
        if frame is not None:
            from hummingbot.cli.display_publication import DisplayPublisher
            if self._display_publisher is None:
                self._display_publisher = DisplayPublisher(self.owner.store.publish_display)
            self._last_display = (frame['identity'], now)
            self._last_display_funding = (frame['display'].get('funding_sync') or {}).get('state')
            self._display_publisher.offer(frame)
            if now >= self._publication_log_at:
                self._publication_log_at = now + 60
                worker = self._display_publisher
                self.log.info("Reporting mode=%s capture_ms=%.2f published=%d skipped=%d deferred=%d",
                              self.reporting_mode, fields['_capture_ms'], worker.published, worker.replaced, worker.failed)

    def _complete_status_publication(self, published, context):
        fields, now, signature, due, lifecycle = context
        status = fields['status']
        if not published:
            return
        self._published_lifecycle = lifecycle
        if due:
            if status.get("daily_snapshot_error"):
                delay = self.availability.fail("daily_balances", "daily_snapshot_unavailable", retry=True,
                                               capture_error=status["daily_snapshot_error"])
                self._daily_retry_at = now + delay
            else:
                self.availability.clear("daily_balances")
                self._daily_signature = signature
                self._daily_next_write_at, self._daily_retry_at = now + 60, 0

    @staticmethod
    def _publication_finished(task):
        if not task.cancelled():
            task.exception()  # A disconnected/cancelled waiter must not lose an exception.

    async def _drain_publication(self):
        from hummingbot.cli.admin_database import retryable_database_error

        task, context = self._publication_task, self._publication_context
        if task is None:
            return
        try:
            published = await asyncio.shield(task)
        except asyncio.CancelledError:
            # A waiter may be cancelled in the same loop turn as completion.
            # Keep even a completed task so shutdown can observe its result or
            # failure before releasing ownership.
            raise
        except Exception as error:
            if task.done() and self._publication_task is task:
                self._publication_task = self._publication_context = None
            if retryable_database_error(error):
                # Retry using a fresh snapshot and fence on the next tick. A
                # failed status write alone cannot invalidate the physical owner.
                if self.owner.connection is not None:
                    await self.owner._read_owner_async(identity_only=True)
                self.availability.fail('status_publication', 'status_publication_unavailable', error)
                return
            raise
        if self._publication_task is task:
            self._publication_task = self._publication_context = None
            self._complete_status_publication(published, context)
            if published:
                self.availability.clear('status_publication')

    async def publish_status(self, version, *, wait=True, recovery_row=None):
        # Reuse the existing thread executor, with one physical publication at a
        # time. Cancellation does not release its slot or the process's owner.
        task = self._publication_task
        # A stopped observer without a loaded session has no MM guard changes
        # or opening cash to preserve. Recovery and health polls can continue.
        idle = not self.running and self.mm_session is None
        if not wait and (idle or self.reporting_mode in ('legacy', 'shadow', 'drain')) and (
                self._publication_lock.locked() or (task is not None and not task.done())):
            return  # The next observer tick can capture a fresher snapshot.
        async with self._publication_lock:
            if self._publication_closing:
                return
            await self._drain_publication()
            if self._publication_closing:
                return
            context = (*self._prepare_status_publication(version, recovery_row=recovery_row), self._publication_lifecycle(version))
            if not wait:
                context[0]['require_snapshot_session'] = True
            self._publication_context = context

            async def write():
                try:
                    published = await asyncio.to_thread(self._write_status_publication, context[0])
                finally:
                    # Also wake after a lost commit reply. The worker must
                    # check durable pending rows even if capture is uncertain.
                    if context[0]['save_balances']:
                        self._outbox_idle_until = 0.
                # Use the gap after releasing control's checkout. Waiting for
                # the next tick would race the next control read for capacity.
                if published:
                    self._offer_display(context[0], context[1])
                self.poll_reporting_outbox()
                return published

            self._publication_task = asyncio.create_task(write())
            self._publication_task.add_done_callback(self._publication_finished)
            if wait:
                await self._drain_publication()

    def poll_reporting_outbox(self):
        if self.reporting_mode not in ('outbox', 'drain') or self._publication_closing:
            return
        if self._outbox_task is not None and not self._outbox_task.done():
            return
        now = time.monotonic()
        if now < max(self._next_outbox, self._outbox_idle_until):
            return
        self._next_outbox = now + 5.
        # Arm before starting the read so a racing capture can clear the
        # deadline. An empty result must never overwrite a newer wakeup.
        if self.reporting_mode == 'outbox':
            self._outbox_idle_until = now + 30.

        async def work():
            from hummingbot.cli.display_publication import optional_write
            from hummingbot.model.reporting_outbox import drain
            try:
                stats = await optional_write(drain, self.owner.store)
                if stats['pending']:
                    self._outbox_idle_until = 0.
                if stats['failed'] or stats['oldest'] > 60:
                    self.availability.fail('daily_projection', 'daily_snapshot_unavailable',
                                           operator=bool(stats['failed']))
                else:
                    self.availability.clear('daily_projection')
                if stats['pending'] or stats['delivered']:
                    self.log.info('Daily projection delivered=%d pending=%d retrying=%d failed=%d oldest_s=%.3f',
                                  stats['delivered'], stats['pending'], stats['retrying'], stats['failed'], stats['oldest'])
            except Exception as error:
                self._outbox_idle_until = 0.
                self.availability.fail('daily_projection', 'daily_snapshot_unavailable', error)
        self._outbox_task = asyncio.create_task(work())

    def poll_funding(self):
        self.funding.poll(self.engine, self.owner, self.hb.trading_core)

    async def observe_recovery_operation(self, row):
        if self.recovery_task is not None:
            if not self.recovery_task.done():
                self.running = False
                return True
            self.recovery_task.result()
            self.recovery_task = None
            return True  # Read the possibly changed control version on the next tick.
        pending = getattr(self.recovery_coordinator, 'pending_failure', None)
        if pending is not None:
            # A committed reset can clear the operation before the receipt
            # readback succeeds. Settle it before applying any new Start.
            self.recovery_task = asyncio.create_task(self.recovery_coordinator.run(pending[0]))
            return True
        recovery = row['recovery_state'] or {}
        operation = recovery.get('recovery_operation')
        if not operation:
            if (self.phase in ('recovery_checking', 'recovering') and row['desired_state'] == 'stopped'
                    and not recovery.get('halt')):
                self.phase, self.error = 'stopped', None
            return False
        from hummingbot.cli.recovery_runtime import RecoveryCoordinator
        if self.recovery_coordinator is None:
            self.recovery_coordinator = RecoveryCoordinator(self)
        self.running = False
        from hummingbot.model.recovery_store import CHECK_ACTIONS
        self.phase = 'recovery_checking' if operation['action'] in CHECK_ACTIONS else 'recovering'
        self.recovery_task = asyncio.create_task(self.recovery_coordinator.run(operation['id']))
        return True

    async def observe_credential_operation(self, row):
        operation = (row["recovery_state"] or {}).get("credential_operation") or {}
        if not operation:
            if self.credential_cleanup_task is not None:
                if not self.credential_cleanup_task.done():
                    return True
                self.credential_cleanup_task.result()
                self.credential_cleanup_task = None
                self.applied_version = None
            return False
        if self.managed_credentials is None:
            self.running = False
            if not await self.stop_core():
                raise RuntimeError("Connection operation runtime did not stop")
            self.phase = "halted"
            self.availability.fail("credentials", "credential_source_conflict", operator=True)
            return True
        if operation.get("action") != "credentials_disconnect":
            return False
        if row.get("mm_session"):
            self.mm_session = self._validated_mm_session(row["mm_session"])
        self.running = False
        self.phase = "disconnecting"
        if self.credential_cleanup_task is not None:
            if not self.credential_cleanup_task.done():
                return True
            # A cleanup that cannot stop its own runtime follows the existing
            # engine restart fence, while the isolated administration API stays up.
            self.credential_cleanup_task.result()
            self.credential_cleanup_task = None
            row = self.owner.check_owner()
            operation = (row["recovery_state"] or {}).get("credential_operation") or {}
            if not operation:
                self.applied_version = None
                return True
        if operation.get("operator_action_required"):
            self.phase = "credential_action_required"
            return True
        retry_at = operation.get("next_retry_at")
        if retry_at is not None and float(row["database_now"]) < float(retry_at):
            self.phase = "credential_waiting"
            return True
        from hummingbot.cli.credential_cleanup_runtime import CleanupExchangeRuntime
        from hummingbot.cli.credential_disconnect import DisconnectCoordinator
        from hummingbot.model.credential_store import CredentialStore
        store = CredentialStore(self.store)
        coordinator = DisconnectCoordinator(store, self.owner, CleanupExchangeRuntime(self, store))
        self.credential_cleanup_task = asyncio.create_task(coordinator.run(operation["id"]))
        return True

    async def detach_credential_readers(self, *, keep_funding=False, wait_for_reconciliation=True):
        if not keep_funding:
            await self.funding.credentials_changed()
        task = self.reconciliation_task
        if task is not None and not task.done():
            if not task.cancelling():
                task.cancel()
            if wait_for_reconciliation:
                done, _ = await asyncio.wait({task}, timeout=1)
                if not done:
                    raise ReconciliationDrainTimeout("Credential consumers did not detach")
        if task is not None and task.done():
            self.reconciliation_task = None
        if self.hb is not None:
            self.hb.trading_core.before_position_checkpoint = None
            self.hb.trading_core.after_order_cancellation = None
        if self.owner is not None:
            self.owner.listing_bootstrap = self.owner.spot_outflow = None
            self.owner.volatility_checkpoints = self.owner.mm_quote_check = None

    async def collect_funding(self):
        await self.funding.collect(self.engine, self.owner, self.hb.trading_core)

    @property
    def automatic_order_recovery(self):
        from hummingbot.core.automatic_recovery import AutomaticOrderRecovery
        recovery = getattr(self.owner, 'automatic_recovery', None)
        return recovery if isinstance(recovery, AutomaticOrderRecovery) else None

    async def poll_reconciliation(self):
        if self.reconciliation_task is not None and not self.reconciliation_task.done():
            return
        if self.reconciliation_task is not None and not self.reconciliation_task.cancelled():
            error = self.reconciliation_task.exception()
            if error is not None:
                raise error  # Dedicated ownership failures must reach the host.
        if time.monotonic() < self.next_check_poll:
            return
        self.next_check_poll = time.monotonic() + 1
        self.reconciliation_task = asyncio.create_task(self.claim_reconciliation())

    async def claim_reconciliation(self):
        from hummingbot.model.admin_store import AdminStore
        storage = AdminStore(self.store)
        try:
            row = await asyncio.to_thread(storage.claim_check, self.owner.owner_uuid, self.owner.generation)
        except Exception as error:
            # A pool/read error must not hide loss of the dedicated owner lease.
            await self.owner._read_owner_async(identity_only=True)
            self.next_check_poll = time.monotonic() + self.availability.fail(
                "reconciliation", "reconciliation_unavailable", error, retry=True)
            return
        self.availability.clear("reconciliation")
        if row:
            await self.run_reconciliation(storage, row)

    async def run_reconciliation(self, storage, row):
        from hummingbot.core.admin_reconciliation import ReconciliationRequest, perform_check
        owner_uuid, generation = self.owner.owner_uuid, self.owner.generation
        try:
            report = await perform_check(storage, self.hb.trading_core, ReconciliationRequest.model_validate(row["payload"]))
            self.availability.clear("reconciliation_read")
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.availability.fail("reconciliation_read", "reconciliation_read_unavailable", error)
            report = dict(state="unavailable", markets=[], started_at=None, finished_at=None)
            self.log.warning("Observational check failed type=%s", type(error).__name__)
        try:
            await asyncio.to_thread(storage.finish_check, row["id"], owner_uuid, generation,
                                    json.loads(json.dumps(report, default=str)))
        except Exception as error:
            # The durable applying receipt is reclaimable; do not emit driver
            # details or lose the task exception to asyncio's default logger.
            self.log.warning("Observational report publication failed type=%s", type(error).__name__)

    async def run(self):
        await self.bootstrap()
        if getattr(self.settings, 'engine_diagnostics_enabled', False) is True:
            try:
                self.runtime_diagnostics = EngineDiagnostics()
                if getattr(self, 'submission_stream', None) is not None:
                    self.runtime_diagnostics.submission_observer = self.submission_stream.append
                if not await self.runtime_diagnostics.start():
                    raise RuntimeError('diagnostic_start_unavailable')
                self.runtime_diagnostics.attach_engine(self.engine)
            except Exception:
                diagnostic, self.runtime_diagnostics = self.runtime_diagnostics, None
                if diagnostic is not None:
                    try:
                        await diagnostic.close()
                    except Exception:
                        pass
                self.log.warning('Engine diagnostics could not start',
                                 extra={'event': 'engine_diagnostics_unavailable', 'scope': 'runtime'})
        shutdown = AsyncExitStack()

        async def wait_for_stop():
            await self.stop.wait()
            # SIGTERM starts the process deadline even if observe_once is still
            # waiting for the recorder. Arm persistence on this independent task.
            if self.owner is not None:
                from hummingbot.core.bot_ownership import SHUTDOWN_TIMEOUT_SECONDS

                self.owner.begin_shutdown()
                deadline = asyncio.get_running_loop().time() + SHUTDOWN_TIMEOUT_SECONDS
                await shutdown.enter_async_context(self.owner.persist_shutdown_risk(deadline))

        stopping = asyncio.create_task(wait_for_stop())
        halt_writer = asyncio.create_task(self._persist_runtime_halts())
        woken = asyncio.create_task(self._observer_wakeup.wait())
        noticed_startup = None
        try:
            while not self.stop.is_set():
                self.observer_progress_at = time.monotonic()
                self._admission_confirmations = ()
                await self.observe_once()
                self.observer_progress_at = time.monotonic()
                triggers = {stopping, woken}
                startup = self.start_task
                if startup is not None and startup is not noticed_startup:
                    triggers.add(startup)
                # Confirmation only wakes the observer. Admission always uses a fresh snapshot.
                confirmation = None
                if self._admission_confirmations:
                    from hummingbot.connector.okx_account_observations import wait_wallet_confirmations
                    confirmation = asyncio.create_task(wait_wallet_confirmations(self._admission_confirmations))
                    triggers.add(confirmation)
                try:
                    done, _ = await asyncio.wait(triggers, timeout=OBSERVER_INTERVAL_SECONDS, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    if confirmation is not None:
                        confirmation.cancel()
                        await asyncio.gather(confirmation, return_exceptions=True)
                if startup in done:
                    noticed_startup = startup  # A recovery branch may defer consuming it.
                if woken in done:
                    self._observer_wakeup.clear()
                    woken = asyncio.create_task(self._observer_wakeup.wait())
        finally:
            stopping.cancel()
            halt_writer.cancel()
            woken.cancel()
            await asyncio.gather(stopping, halt_writer, woken, return_exceptions=True)
            await shutdown.aclose()

    async def close(self):
        from hummingbot.core.bot_ownership import SHUTDOWN_TIMEOUT_SECONDS
        deadline = asyncio.get_running_loop().time() + SHUTDOWN_TIMEOUT_SECONDS
        self.running, self.phase = False, "stopping"
        self._publication_closing = True
        if self.owner is not None:
            self.owner.begin_shutdown()
            async with self.owner.persist_shutdown_risk(deadline):
                return await self._close(deadline)
        return await self._close(deadline)

    async def _close(self, deadline):
        from hummingbot.core.order_submission_guard import install_guard
        if self.automatic_order_recovery is not None:
            await self.automatic_order_recovery.close(deadline=deadline)
        if self.recovery_task is not None:
            self.recovery_task.cancel()
            await asyncio.gather(self.recovery_task, return_exceptions=True)
        if self.recovery_coordinator is not None:
            # Drain bulk reads/replay before disposing their DB engine. Final
            # owner-fenced commits run synchronously on the ownership thread.
            await self.recovery_coordinator.close()
        if self.credential_cleanup_task is not None and not self.credential_cleanup_task.done():
            self.credential_cleanup_task.cancel()
            done, _ = await asyncio.wait({self.credential_cleanup_task}, timeout=2)
            if not done:
                return False
        if self.credential_cleanup_task is not None:
            await asyncio.gather(self.credential_cleanup_task, return_exceptions=True)
        await self.funding.close()
        if self.reconciliation_task is not None and not self.reconciliation_task.done():
            self.reconciliation_task.cancel()
            await asyncio.gather(self.reconciliation_task, return_exceptions=True)
        if self._liquidity_restore_task is not None:
            # Cancelling observation does not cancel a checked-out PostgreSQL read.
            await asyncio.gather(asyncio.shield(self._liquidity_restore_task), return_exceptions=True)
            self._liquidity_restore_task = None
        try:
            # A periodic writer can outlive the observer that scheduled it,
            # including on ownership loss. Settle it before disposing the pool.
            await self._drain_publication()
        except Exception:
            self.log.error("Service cleanup incomplete while draining status publication.")
            return False
        if self.owner is not None and self.owner.connection is not None:
            # Any cleanup error keeps the lock until OS process teardown. The
            # deadline must remain armed when this returns False.
            try:
                if not await self.stop_core(deadline=deadline):
                    return False
                row = self.owner.check_owner()
                version = row["control_version"]
                if self.reporting_mode in ('legacy', 'drain'):
                    fields = dict(owner_uuid=self.owner.owner_uuid, owner_generation=self.owner.generation,
                                  version=version, status=self.snapshot(), revision=self.revision, preserve_liquidity=True)
                    await asyncio.to_thread(self._write_status_publication, fields)
                else:
                    # No new sends remain. Give the final detached sample a
                    # chance to commit while this process still owns its fence.
                    self._last_display = None
                    # Cold Recovery may never load the stopped session. Use the
                    # same owner-checked scope as its periodic observations.
                    session = row.get('mm_session')
                    recovery_row = (row if self.mm_session is None and not self.running and isinstance(session, dict)
                                    and session.get('status') in ('stopped', 'expired') else None)
                    context = (*self._prepare_status_publication(version, recovery_row=recovery_row),
                               self._publication_lifecycle(version))
                    context[0]['require_snapshot_session'] = True
                    published = await asyncio.to_thread(self._write_status_publication, context[0])
                    self._complete_status_publication(published, context)
                    if published:
                        self._offer_display(context[0], context[1])
                    if self._display_publisher is not None:
                        async with asyncio.timeout_at(deadline):
                            await self._display_publisher.drain()
                self.owner.release()
            except Exception:
                self.log.error("Service cleanup incomplete; ownership retained until process exit.")
                return False
        if self._outbox_task is not None:
            try:
                async with asyncio.timeout_at(deadline):
                    await asyncio.shield(self._outbox_task)
            except TimeoutError:
                return False
        if self._display_publisher is not None:
            try:
                async with asyncio.timeout_at(deadline):
                    await self._display_publisher.drain()
            except TimeoutError:
                self.log.error("Service cleanup incomplete while draining display publication.")
                return False
        # Ownership loss skips stop_core. Drain its remaining I/O before disposing the pool.
        outflow_task = self._cancel_outflow()
        if outflow_task is not None:
            if not await self._wait_outflow_stop(outflow_task, deadline):
                return False
        self._retire_profile_switch()
        if not await self._wait_profile_cleanup(deadline):
            return False
        install_guard(None)
        if self.managed_credentials is not None:
            await self.managed_credentials.close()
        if self.engine is not None:
            self.engine.dispose()
        from hummingbot.core.web_assistant.connections.connections_factory import ConnectionsFactory
        await ConnectionsFactory().close()
        return True


def create_service_app(host, admin_settings=None):
    from hummingbot.cli.admin_api import AdminAPI, admin_middleware
    from hummingbot.client.config.admin_config import AdminSettings
    admin_settings = admin_settings or AdminSettings.from_environment()
    host.admin_settings = admin_settings
    app = web.Application(middlewares=[admin_middleware(admin_settings)])
    for path in ("/startup", "/live", "/ready"):
        app.router.add_get(path, host.health)
    AdminAPI(host, admin_settings).register(app)
    return app


def _prepare_engine_workers():
    """Start the initial I/O workers while the engine HTTP listener comes up."""
    loop = asyncio.get_running_loop()
    pool = ThreadPoolExecutor(thread_name_prefix='asyncio')
    loop.set_default_executor(pool)

    def prepare():
        # Keep each starter busy until all workers are created. Launch them
        # from the first worker so Thread.start cannot block the engine loop.
        release = threading.Event()
        reservations = []
        try:
            for _ in range(3):
                reservations.append(pool.submit(release.wait))
        finally:
            release.set()
        for reservation in reservations:
            reservation.result()

    return loop.run_in_executor(pool, prepare)


async def run_service(*, settings=None, bind_host='0.0.0.0', admin_settings=None):
    from hummingbot.client.config.runtime_config import RuntimeConfigurationError, RuntimeSettings, postgres_requested
    stop = asyncio.Event()
    deadline = ShutdownDeadline(stop)
    deadline.install()
    runner = host = None
    clean = False
    started = time.monotonic()
    try:
        from hummingbot.logger.service_logging import configure_service_logging
        configure_service_logging()
        if not postgres_requested():
            raise RuntimeConfigurationError("The foreground service requires STORAGE_BACKEND=postgres; use hbot start for file mode.")
        settings = settings or RuntimeSettings.from_environment()
        host = ServiceHost(settings, stop, deadline)
        host.configure_logging()
        host.log.info("Service starting", extra={"event": "service_starting"})
        from hummingbot.cli.submission_stream import install_submission_stream
        app = create_service_app(host, admin_settings)
        install_submission_stream(app, host, bind_host)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=0.1)
        await runner.setup()
        workers_ready = _prepare_engine_workers()
        await web.TCPSite(runner, bind_host, settings.port).start()
        await workers_ready
        await host.run()
        code = 0
    except Exception as error:
        # Driver/Pydantic exceptions may include secret inputs; never log raw
        # exception text or traceback at this outer process boundary.
        from sqlalchemy.exc import SQLAlchemyError

        from hummingbot.cli.service_processes import failure_reason
        from hummingbot.core.bot_ownership import OwnershipLost
        reason = ("ownership_lost" if isinstance(error, OwnershipLost) else
                  "critical_persistence_failure" if isinstance(error, SQLAlchemyError) else failure_reason(error))
        logging.getLogger(__name__).error("Service stopped reason=%s type=%s", reason, type(error).__name__,
                                          extra={"event": "service_failed", "reason_code": reason,
                                                 "error_type": type(error).__name__,
                                                 **({'ownership_reason_code': error.reason_code,
                                                     **{key: value for key, value in error.diagnostic.items()
                                                        if key in ('sqlstate', 'connection_invalidated', 'ownership_backend_pid')}}
                                                    if isinstance(error, OwnershipLost) else {})})
        from hummingbot.cli.service_processes import failure_exit_code
        code = failure_exit_code(error)
    finally:
        deadline.request()
        try:
            if host is not None:
                clean = await host.close()
            else:
                clean = True
            if runner is not None:
                await runner.cleanup()
            logging.getLogger(__name__).info("Service exit clean=%s elapsed_s=%.3f", clean, time.monotonic() - started,
                                             extra={"event": "service_exit"})
            if clean:
                deadline.close()
        finally:
            diagnostic = getattr(host, 'runtime_diagnostics', None)
            if diagnostic is not None:
                try:
                    await diagnostic.close(detach=clean)
                except Exception:
                    logging.getLogger(__name__).warning('Engine diagnostic teardown unavailable',
                                                        extra={'event': 'engine_diagnostics_unavailable', 'scope': 'runtime'})
    if not clean:
        # asyncio.run would wait indefinitely for arbitrary cancellation-hostile
        # tasks. Preserve the advisory session until immediate OS teardown.
        os._exit(1)
    return code


def serve():
    """Run the foreground PostgreSQL service (the CLI already loaded dotenv)."""
    from hummingbot.logger.service_logging import configure_service_logging

    # Safe defaults also cover rejected configuration before host construction.
    configure_service_logging(environ={}, reset=True)
    from hummingbot.cli.service_processes import run_supervisor
    raise SystemExit(run_supervisor())


def serve_role(role):
    from dataclasses import replace

    from hummingbot.cli.admin_service import run_admin_service
    from hummingbot.cli.service_processes import ProcessLayout
    from hummingbot.client.config.admin_config import AdminSettings
    from hummingbot.client.config.runtime_config import RuntimeSettings
    from hummingbot.logger.service_logging import configure_service_logging
    configure_service_logging(environ={}, reset=True)
    layout = ProcessLayout(RuntimeSettings.from_environment())
    if role == 'engine':
        from hummingbot.cli.engine_gc import prepare_engine_gc

        # Give database workers returning from libpq a chance to resume during
        # Python-heavy quote cycles. Scope this to the dedicated engine process.
        if sys.getswitchinterval() > .001:
            sys.setswitchinterval(.001)
        prepare_engine_gc()
        code = asyncio.run(run_service(settings=layout.engine, bind_host='127.0.0.1',
                                       admin_settings=replace(AdminSettings.from_environment(), enabled=False)))
    else:
        code = asyncio.run(run_admin_service(layout.api, engine_port=layout.engine.port))
    raise SystemExit(code)


def main(argv=None):
    import argparse

    from hummingbot.client.config.runtime_config import load_environment
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--role', choices=('engine', 'api'), help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.role:
        serve_role(args.role)
    else:
        load_environment()
        serve()


if __name__ == "__main__":
    main()
