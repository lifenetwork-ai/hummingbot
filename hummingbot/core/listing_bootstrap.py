"""Owner checkpoint and final-send adapter for the existing MM listing guard."""
import math
from copy import deepcopy
from decimal import Decimal
from functools import partial
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from hummingbot.connector.okx_order_terms import OrderTerms, instrument_id
from hummingbot.core.order_submission_guard import SubmissionBlocked
from hummingbot.strategy_v2.utils.quote_guard import QuoteGuardConfig


class BootstrapMarketPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    connector_name: Literal["okx", "okx_perpetual"]
    trading_pair: str = Field(pattern=r"^[A-Z0-9][A-Z0-9._]*-USDT$")
    initial_anchor: Decimal = Field(gt=0, allow_inf_nan=False)
    min_price: Decimal = Field(gt=0, allow_inf_nan=False)
    max_price: Decimal = Field(gt=0, allow_inf_nan=False)
    max_data_age_seconds: Decimal = Field(gt=0, le=30, allow_inf_nan=False)
    quote_guards: QuoteGuardConfig

    @model_validator(mode="after")
    def explicit_bootstrap(self):
        if (self.quote_guards.mode != "bootstrap_then_market" or not self.quote_guards.enabled
                or not self.min_price <= self.initial_anchor <= self.max_price):
            raise ValueError("Bootstrap requires complete guarded market policy and bounded anchor")
        return self


class BootstrapEpisode(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    started_at: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    expires_at: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    market_qualified: bool = Field(default=False, strict=True)
    qualified_at: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def ordered(self):
        if ((self.started_at is None) != (self.expires_at is None)
                or (self.started_at is not None and self.expires_at <= self.started_at)
                or (self.market_qualified != (self.qualified_at is not None))):
            raise ValueError("Invalid bootstrap episode checkpoint")
        return self


def canonical_policy(value):
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    if isinstance(value, dict):
        return {key: canonical_policy(item) for key, item in value.items()}
    return value


class ListingBootstrapGuard:
    """Small owner adapter; the existing recovery row is the only checkpoint."""

    def __init__(self, owner, policies, controllers):
        self.owner = owner
        self.policies = {key: canonical_policy(BootstrapMarketPolicy.model_validate(value).model_dump())
                         for key, value in policies.items()}
        if not 1 <= len(self.policies) <= 2:
            raise ValueError("Bootstrap requires one or two stable market identities")
        self.controllers = controllers
        self.frame = None
        self.deadlines = {}

    def _validated(self, state):
        outflow = self.owner.spot_outflow
        return self._validate_frame(state, self.policies, outflow.identity if outflow is not None else None)

    @staticmethod
    def _validate_frame(state, policies, read_binding):
        frame = deepcopy(state.get("listing_bootstrap"))
        if (not isinstance(frame, dict) or frame.get("policies") != policies
                or not isinstance(frame.get('episodes'), dict) or set(frame['episodes']) != set(policies)
                or read_binding is None or frame.get("binding") != read_binding()):
            raise SubmissionBlocked("bootstrap_binding_mismatch")
        for key, value in frame["episodes"].items():
            episode = BootstrapEpisode.model_validate(value)
            duration = policies[key]["quote_guards"]["bootstrap"]["duration_seconds"]
            if episode.started_at is not None and episode.expires_at - episode.started_at > duration + .000001:
                raise SubmissionBlocked("bootstrap_checkpoint_invalid")
        return frame

    def attach(self):
        for key, controller in self.controllers.items():
            if key in self.policies:
                controller.restore_bootstrap_episode(self.frame["episodes"][key] if self.frame else None)

    async def _write_checkpoint(self, change):
        version = self.owner.version

        def fenced(connection, row, state):
            if row['control_version'] != version or row['desired_state'] != 'running' or state.get('halt'):
                return False, None
            return change(row, state)

        try:
            frame, cancelled = await self.owner._drain_recovery_write(fenced, nowait=True)
        except (ValueError, SubmissionBlocked):
            if self.owner.lost:
                raise  # OwnershipLost already closed the gate.
            await self.owner._require_recovery_async('bootstrap_binding_mismatch', retry=False)
            raise SubmissionBlocked('bootstrap_binding_mismatch') from None
        if cancelled is not None:
            raise cancelled
        if frame is None:
            return False
        self.frame = frame
        self.attach()
        return True

    async def bind_if_ready(self):
        if self.frame is not None:
            return True
        outflow = self.owner.spot_outflow
        if outflow is None or outflow.binding is None:
            return False

        try:
            binding = outflow.identity()
            if outflow.binding != binding:
                raise SubmissionBlocked("bootstrap_binding_mismatch")
        except (ValueError, SubmissionBlocked):
            await self.owner._require_recovery_async("bootstrap_binding_mismatch", retry=False)
            raise SubmissionBlocked("bootstrap_binding_mismatch") from None

        def bind(row, state):
            missing = state.get('listing_bootstrap') is None
            if missing:
                state['listing_bootstrap'] = dict(binding=binding, policies=self.policies, episodes={
                    key: BootstrapEpisode().model_dump(mode='json') for key in self.policies})
            frame = self._validate_frame(state, self.policies, lambda: binding)
            return missing, frame

        return await self._write_checkpoint(bind)

    async def sync_qualification(self):
        if not await self.bind_if_ready():
            return False
        pending = []
        for key, controller in self.controllers.items():
            if key in self.policies and not self.frame['episodes'][key]['market_qualified']:
                controller.update_reference()
                if controller.processed_data.get("quote_guard", {}).get("qualification_pending"):
                    pending.append(key)
        if pending:
            binding = self.owner.spot_outflow.identity()

            def qualify(row, state):
                frame = self._validate_frame(state, self.policies, lambda: binding)
                changed = False
                for key in pending:
                    if not frame["episodes"][key]["market_qualified"]:
                        frame["episodes"][key].update(market_qualified=True, qualified_at=float(row["database_now"]))
                        changed = True
                state["listing_bootstrap"] = frame
                return changed, frame

            return await self._write_checkpoint(qualify)
        return True

    def refresh(self, recovery):
        self.frame = self._validated(recovery)
        self.attach()

    def needs_start(self):
        return self.frame is not None and any(
            key in self.controllers and value["started_at"] is None and not value["market_qualified"]
            for key, value in self.frame["episodes"].items())

    def prepare_start_admission(self):
        outflow = self.owner.spot_outflow
        binding = outflow.identity() if outflow is not None else None
        ready = {key: bool(controller.processed_data.get("quote_guard", {}).get("can_admit"))
                 for key, controller in self.controllers.items() if key in self.policies}
        return partial(self._start_admission, policies=self.policies, read_binding=lambda: binding, ready=ready)

    @staticmethod
    def _start_admission(recovery, session, now, *, policies, read_binding, ready):
        frame = ListingBootstrapGuard._validate_frame(recovery, policies, read_binding)
        if recovery.get("halt") or session.status != "running":
            raise SubmissionBlocked("bootstrap session admission is not running")
        for key, can_admit in ready.items():
            episode = frame["episodes"][key]
            if episode["started_at"] is None and not episode["market_qualified"]:
                if not can_admit:
                    raise SubmissionBlocked("bootstrap market is not jointly ready")
                duration = policies[key]["quote_guards"]["bootstrap"]["duration_seconds"]
                expiry = min([now + duration] + [deadline for deadline in (session.expires_at, session.step_expires_at)
                                                 if deadline is not None])
                if not math.isfinite(expiry) or expiry <= now:
                    raise SubmissionBlocked("bootstrap admission already expired")
                episode.update(started_at=now, expires_at=expiry)
        recovery["listing_bootstrap"] = frame

    def _market(self, connector, pair, row, *, dispatch=False):
        frame = self._validated({'listing_bootstrap': self.frame} if dispatch else row["recovery_state"] or {})
        matches = [key for key, policy in self.policies.items()
                   if (policy["connector_name"], policy["trading_pair"]) == (connector.name, pair)]
        if not matches:
            raise SubmissionBlocked("bootstrap market identity mismatch")
        key = matches[0]
        controller = self.controllers.get(key)
        if controller is None:
            raise SubmissionBlocked("bootstrap controller unavailable")
        if not dispatch:
            controller.restore_bootstrap_episode(frame["episodes"][key])
            controller.update_reference()
        if not controller.processed_data.get("ready"):
            raise SubmissionBlocked(controller.processed_data.get("reason", "bootstrap market unavailable"))
        return key, frame["episodes"][key], controller

    def _check(self, connector, order, row, *, original=None, dispatch=False):
        from hummingbot.core.data_type.common import OrderType
        key, episode, controller = self._market(connector, order.trading_pair, row, dispatch=dispatch)
        # Other configured markets retain their normal path when only one leg bootstraps.
        if order.order_type != OrderType.LIMIT_MAKER:
            raise SubmissionBlocked("bootstrap requires post-only maker orders")
        boot = not episode["market_qualified"]
        deadline = episode["expires_at"] if boot else original
        if (boot and deadline is None) or (deadline is not None and float(row["database_now"]) >= deadline):
            raise SubmissionBlocked("bootstrap_expired")
        if not controller.quote_price_valid(order.price, bootstrap=boot or original is not None):
            raise SubmissionBlocked("bootstrap quote price outside bounds")
        if boot:
            orders = dict(connector.in_flight_orders)
            orders[order.client_order_id] = order
            if len(orders) > controller.config.quote_guards.max_own_orders:
                raise SubmissionBlocked("bootstrap tracked order limit")
            amount = Decimal("0")
            for item in orders.values():
                if item.trading_pair == order.trading_pair and not item.is_done:
                    price, size = Decimal(str(item.price)), Decimal(str(item.amount))
                    if not price.is_finite() or not size.is_finite() or price <= 0 or size <= 0:
                        raise SubmissionBlocked("bootstrap unknown pending allocation")
                    amount += price * size  # Original sizes retain partially filled allocations.
            if amount > controller.config.quote_guards.bootstrap.max_quote:
                raise SubmissionBlocked("bootstrap_quote_budget")
        try:
            controller.check_maker_crossing(order.price, order.trade_type)
        except ValueError as error:
            raise SubmissionBlocked(str(error)) from error
        return deadline

    def before_order(self, connector, order, row):
        if not any(policy["connector_name"] == connector.name for policy in self.policies.values()):
            return
        deadline = self._check(connector, order, row)
        self.deadlines[order.client_order_id] = (connector.name, deadline)

    def authorize(self, data, row, *, dispatch=False):
        identity = data.get("clOrdId")
        original = self.deadlines.get(identity)
        if original is None:
            # A configured bootstrap leg cannot bypass the pre-intent capture.
            instrument = data.get("instId", "")
            if any(instrument == instrument_id(policy["trading_pair"], policy["connector_name"] == "okx_perpetual")
                   for policy in self.policies.values()):
                raise SubmissionBlocked("bootstrap order identity unavailable")
            return None
        name, deadline = original
        connector = self.owner.connectors[name]
        order = connector.in_flight_orders.get(identity)
        if order is None:
            raise SubmissionBlocked("bootstrap tracked order unavailable")
        terms = OrderTerms.tracked(order, perpetual=name == "okx_perpetual")
        if terms.native_type != "post_only" or not terms.matches_request(connector, order.trading_pair, data):
            raise SubmissionBlocked("bootstrap order payload changed")
        return self._check(connector, order, row, original=deadline, dispatch=dispatch)
