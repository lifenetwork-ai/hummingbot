"""Resident, scoped reduction authority; no database/history/network reads here."""
import asyncio
import math
import time
from copy import deepcopy
from dataclasses import dataclass, replace
from decimal import ROUND_DOWN, Decimal, localcontext
from typing import Optional, Tuple

from hummingbot.connector.okx_reduction_fee import FEE_POLL_SECONDS, FeeObservation, read_reduction_fee
from hummingbot.core.data_type.common import OrderType, PositionAction, PositionMode, PositionSide, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder
from hummingbot.core.order_submission_guard import recovery_side_permitted
from hummingbot.strategy_v2.executors.data_types import ExecutorConfigBase
from hummingbot.strategy_v2.executors.order_executor.data_types import ExecutionStrategy, OrderExecutorConfig
from hummingbot.strategy_v2.executors.position_executor.data_types import PositionExecutorConfig
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executor_actions import CreateExecutorAction, StopExecutorAction
from hummingbot.strategy_v2.models.executors import CloseType
from hummingbot.strategy_v2.utils.mm_admission import QuoteBudget, available_quote, quote_collateral
from hummingbot.strategy_v2.utils.perpetual_reduction import CloseReservation, HedgeCostBasis, ReductionView

ZERO = Decimal(0)
MAX_LIVE_REDUCTION_EXECUTORS = 100
# StrategyV2 keeps its default 100 closed DTOs in addition to live executors.
MAX_REDUCTION_RESIDENT_ROWS = 200


def quote_effect(config):
    return getattr(config, 'position_action', PositionAction.OPEN)


def quote_price(config):
    return config.price if isinstance(config, OrderExecutorConfig) else config.entry_price


def reduction_collateral(configs, closing_fee, *, include_openings):
    """Charge each close its fee, and optionally include opening margin in the shared account check."""
    required = ZERO
    fee = None
    for config in configs:
        if quote_effect(config) == PositionAction.CLOSE:
            if fee is None:
                fee = closing_fee()
            required += quote_collateral(config.amount * quote_price(config), config.leverage, closing_fee=fee)
        elif include_openings:
            required += quote_collateral(config.amount * quote_price(config), config.leverage)
    return required


@dataclass(frozen=True)
class ExecutorQuoteState:
    config: ExecutorConfigBase
    status: RunnableStatus
    applied: bool
    order_ids: Tuple[str, ...] = ()
    orders: Tuple[InFlightOrder, ...] = ()


@dataclass(frozen=True)
class ReductionRuntime:
    long: Optional[HedgeCostBasis]
    short: Optional[HedgeCostBasis]
    executors: Tuple[ExecutorQuoteState, ...]
    durable: bool


class PerpetualReductionMixin:
    def initialize_reduction(self):
        self._reduction_runtime_source = None
        self._reduction_queued = {}
        self._reduction_fee_observation = None
        self._reduction_fee_task = None
        self._reduction_position_task = None
        self._reduction_clock = time.monotonic
        self._reduction_rejection = None
        self._reduction_status_cache = None

    @property
    def reduction_enabled(self):
        return self.config.inventory_reduction.mode == 'close_first'

    def bind_reduction_runtime(self, source):
        if not callable(source):
            raise ValueError('reduction_basis_unavailable')
        self._reduction_runtime_source = source

    @property
    def reduction_status(self):
        """Last evaluated capacity only; HTTP/status readers never fetch authority."""
        if not self.reduction_enabled:
            return None
        value = deepcopy(self._reduction_status_cache or dict(
            mode='close_first', price_mode='breakeven', observed_at=None, fee_ready=None, sides={}))
        stamp, now = value['observed_at'], self.market_data_provider.time()
        value['stale'] = stamp is None or not 0 <= now - stamp <= 5
        return value

    def _cache_reduction_status(self, view):
        try:
            self._closing_fee()
            fee_ready = True
        except ValueError:
            fee_ready = False
        sides = {}
        for side in (TradeType.BUY, TradeType.SELL):
            decision = view.decide(side)
            basis, venue = (view.long, view.venue_long) if decision.leg == TradeType.BUY else (view.short, view.venue_short)
            reserved = sum((row.amount for row in view.reservations if row.leg == decision.leg and not row.released), ZERO)
            sides[side.name] = dict(effect=decision.effect.value if decision.effect else None,
                                    target_leg='LONG' if decision.leg == TradeType.BUY else 'SHORT',
                                    owned_base=str(basis.amount) if basis is not None else None, venue_base=str(venue),
                                    reserved_base=str(reserved), available_base=str(decision.available), reason_code=decision.reason)
        self._reduction_status_cache = dict(mode='close_first', price_mode='breakeven',
                                            observed_at=self.market_data_provider.time(), fee_ready=fee_ready, sides=sides)

    async def poll_reduction_fees(self):
        connector = self.market_data_provider.get_connector_with_fallback(self.config.connector_name)
        while True:
            try:
                self._reduction_fee_observation = await asyncio.wait_for(
                    read_reduction_fee(connector, self.config.trading_pair), timeout=5)
            except asyncio.CancelledError:
                raise
            except Exception:
                self._reduction_fee_observation = None
            await asyncio.sleep(FEE_POLL_SECONDS)

    def request_reduction_position_refresh(self):
        """Wake the native serialized account reader; never perform REST at a gate.

        An absent hedge leg needs a recent full snapshot. A healthy private WS
        does not keep that snapshot fresh: native backup reads can be 120s apart.
        Reuse its coalescing event rather than start a second competing reader.
        """
        if not self.reduction_enabled:
            return False
        connector = self.market_data_provider.get_connector_with_fallback(self.config.connector_name)
        stamp = connector.position_snapshot_times.get(self.config.trading_pair)
        now = self.market_data_provider.time()
        if not isinstance(now, (int, float)) or isinstance(now, bool) or not math.isfinite(now):
            raise ValueError('reduction_position_unavailable')
        if (isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and math.isfinite(stamp)
                and 0 <= now - stamp <= float(self.config.max_data_age_seconds) / 2):
            try:
                self._reduction_venue()
            except (ValueError, ArithmeticError, AttributeError, TypeError):
                pass  # A newer WS event may have invalidated a leg's evidence.
            else:
                return False
        request = connector.request_position_refresh
        if not callable(request):
            raise ValueError('reduction_position_unavailable')
        return request()

    async def poll_reduction_positions(self):
        while True:
            try:
                self.request_reduction_position_refresh()
            except (ValueError, ArithmeticError, AttributeError, TypeError):
                pass  # Cached position freshness still independently fences sends.
            await asyncio.sleep(2)

    def _closing_fee(self):
        value = self._reduction_fee_observation
        if not isinstance(value, FeeObservation):
            raise ValueError('reduction_fee_unavailable')
        return value.current(self._reduction_clock())

    def _reduction_wait(self, reason, side=None):
        if self._quote_diagnostics is None:
            self._reset_quote_diagnostics()
        self._quote_reason(reason, side)

    def _reduction_runtime(self):
        if not callable(self._reduction_runtime_source):
            raise ValueError('reduction_basis_unavailable')
        state = self._reduction_runtime_source()
        if (not isinstance(state, ReductionRuntime) or state.durable is not True
                or not isinstance(state.executors, tuple) or len(state.executors) > MAX_REDUCTION_RESIDENT_ROWS):
            raise ValueError('reduction_basis_unavailable')
        seen = set()
        for row in state.executors:
            if (not isinstance(row, ExecutorQuoteState) or type(row.applied) is not bool
                    or not isinstance(row.status, RunnableStatus) or not isinstance(row.order_ids, tuple)
                    or not isinstance(row.orders, tuple) or len(row.order_ids) > 32
                    or len(set(row.order_ids)) != len(row.order_ids)
                    or any(not isinstance(identity, str) or not identity for identity in row.order_ids)
                    or any(not isinstance(order, InFlightOrder) or order.client_order_id not in row.order_ids for order in row.orders)
                    or len({order.client_order_id for order in row.orders}) != len(row.orders)):
                raise ValueError('reduction_runtime_conflict')
            config = row.config
            if (not isinstance(config, (PositionExecutorConfig, OrderExecutorConfig))
                    or not isinstance(config.id, str) or not config.id or config.id in seen or config.controller_id != self.config.id
                    or config.side not in (TradeType.BUY, TradeType.SELL) or type(config.mm_generation) is not int
                    or not isinstance(config.amount, Decimal) or not config.amount.is_finite() or config.amount <= 0
                    or not isinstance(quote_price(config), Decimal) or not quote_price(config).is_finite() or quote_price(config) <= 0
                    or config.level_id not in self.get_not_active_levels_ids([])
                    or (config.connector_name, config.trading_pair) != (self.config.connector_name, self.config.trading_pair)
                    or (config.mm_session_id, config.mm_generation) != (self.config.mm_session_id, self.config.mm_generation)
                    or config.type not in ('position_executor', 'order_executor')
                    or (config.type == 'order_executor' and (
                        quote_effect(config) != PositionAction.CLOSE or config.execution_strategy != ExecutionStrategy.LIMIT_MAKER))):
                raise ValueError('reduction_runtime_conflict')
            seen.add(config.id)
            queued = self._reduction_queued.get(config.id)
            if queued is not None:
                if (queued.type != config.type or quote_effect(queued) != quote_effect(config)
                        or queued.level_id != config.level_id or queued.side != config.side
                        or config.amount > queued.amount
                        or config.amount * quote_price(config) > queued.amount * quote_price(queued)):
                    raise ValueError('reduction_runtime_conflict')
                del self._reduction_queued[config.id]
        if sum(not row.applied for row in state.executors) + len(self._reduction_queued) > MAX_LIVE_REDUCTION_EXECUTORS:
            raise ValueError('reduction_reservation_limit')
        return state

    def _reduction_configs(self, state):
        return [row.config for row in state.executors if not row.applied] + list(self._reduction_queued.values())

    def _require_position_evidence(self, connector):
        # An isolated push awaiting metadata is not yet in account_positions.
        # Cross-only closes can still use independently verified cross legs.
        verify = getattr(connector, 'position_evidence_is_current', None)
        if verify is not None and not verify(self.config.trading_pair):
            raise ValueError('reduction_position_unavailable')

    def _reduction_venue(self, *, include_isolated=False):
        connector = self.market_data_provider.get_connector_with_fallback(self.config.connector_name)
        if include_isolated:
            self._require_position_evidence(connector)
        if connector.position_mode != PositionMode.HEDGE:
            raise ValueError('reduction_position_unavailable')
        now = self.market_data_provider.time()

        def fresh(stamp):
            return (isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and math.isfinite(stamp)
                    and 0 <= now - stamp <= self.config.max_data_age_seconds)

        amounts = []
        for leg in (PositionSide.LONG, PositionSide.SHORT):
            cross, isolated = None, ZERO
            for key, position in connector.account_positions.items():
                if position.trading_pair != self.config.trading_pair or position.position_side != leg:
                    continue
                observation = connector.position_observations.get(key)
                if not isinstance(observation, dict):
                    raise ValueError('reduction_position_unavailable')
                mode = observation.get('margin_mode')
                if mode == 'isolated' and not include_isolated:
                    continue  # A cross CLOSE can use only its own margin mode.
                if (mode not in ('cross', 'isolated') or not fresh(observation.get('observed_at'))
                        or not position.amount.is_finite() or (leg == PositionSide.LONG and position.amount < 0)
                        or (leg == PositionSide.SHORT and position.amount > 0)):
                    raise ValueError('reduction_position_unavailable')
                if mode == 'isolated':
                    isolated += abs(position.amount)
                elif cross is None:
                    cross = abs(position.amount)
                else:
                    raise ValueError('reduction_position_unavailable')
            if cross is None and not fresh(connector.position_absence_times.get((self.config.trading_pair, leg))):
                raise ValueError('reduction_position_unavailable')
            amounts.append((cross or ZERO) + isolated)
        return tuple(amounts)

    @staticmethod
    def _close_reservation(config):
        leg = TradeType.SELL if config.side == TradeType.BUY else TradeType.BUY
        return CloseReservation(config.id, leg, config.amount)

    def _reduction_view(self, state=None):
        state = self._reduction_runtime() if state is None else state
        long, short = self._reduction_venue()
        reservations = tuple(self._close_reservation(config) for config in self._reduction_configs(state)
                             if quote_effect(config) == PositionAction.CLOSE)
        return ReductionView(state.long, state.short, long, short, reservations)

    def _reduction_exposure(self, state=None):
        state = self._reduction_runtime() if state is None else state
        return self._reserved_exposure(self._reduction_configs(state))

    def _reserved_exposure(self, configs):
        long, short = self._reduction_venue(include_isolated=True)
        for config in configs:
            if quote_effect(config) == PositionAction.OPEN:
                if config.side == TradeType.BUY:
                    long += config.amount
                else:
                    short += config.amount
        return long, short

    def reduction_ready(self, state=None):
        if not self.reduction_enabled:
            return False
        try:
            self._closing_fee()
            view = self._reduction_view(state)
            # Reserved working quotes still make this a reduction-capable market.
            # This status projection grants no order authority; exact quantities
            # and other reservations are checked independently at each send gate.
            rule = self.market_data_provider.get_connector_with_fallback(self.config.connector_name).trading_rules[self.config.trading_pair]
            return any(basis is not None and min(basis.amount, venue) >= rule.min_order_size
                       and min(basis.amount, venue) > 0
                       for basis, venue in ((view.long, view.venue_long), (view.short, view.venue_short)))
        except (ValueError, ArithmeticError, AttributeError, TypeError):
            return False

    def _reduction_levels(self, state=None):
        configs = self._reduction_configs(self._reduction_runtime() if state is None else state)
        working = {config.level_id for config in configs}
        # Native scoped reservations are authoritative. An older report DTO may
        # still call a proved/released executor active; it cannot reclaim a level.
        # Preserve the existing explicit historical stop-loss cooldown only.
        for info in self.executors_info:
            if (info.close_type == CloseType.STOP_LOSS
                    and self.market_data_provider.time() - info.close_timestamp < self.config.cooldown_time):
                working.add(info.config.level_id)
        for config in configs:
            self._quote_reason('active_executor', config.side)
        return self.get_not_active_levels_ids(working)

    def _reduction_maker_price(self, connector, side, price):
        rounded = connector.quantize_order_price(self.config.trading_pair, price)
        if side == TradeType.SELL and rounded < price:
            tick = connector.get_order_price_quantum(self.config.trading_pair, price)
            rounded = connector.quantize_order_price(self.config.trading_pair, rounded + tick)
        return rounded

    def _reduction_close_book_ready(self, connector, side):
        pair = self.config.trading_pair
        rejected_at = connector.post_only_close_cancel_ms(pair, side)
        if rejected_at is None:
            return True
        # The private cancel can arrive before the public book movement.
        book = self.market_data_provider.get_order_book(self.config.connector_name, pair)
        return max(book.snapshot_uid, book.last_diff_uid) > rejected_at

    def perpetual_opening_caps(self):
        """Resolve caps from the pinned budget and the resident OKX mark."""
        hard = (self.config.max_long_base, self.config.max_short_base, self.config.max_gross_base)
        budget = self.config.perpetual_exposure_budget
        if budget is None:
            return hard
        connector = self.market_data_provider.connectors.get(self.config.connector_name)
        observation = connector.mark_price_observation(self.config.trading_pair) if connector is not None else None
        if observation is None:
            return None
        price, stamp_ms = observation
        age_ms = self.market_data_provider.time() * 1000 - stamp_ms
        if not price.is_finite() or price <= 0 or not 0 <= age_ms <= budget.max_mark_age_seconds * 1000:
            return None
        with localcontext() as context:
            context.rounding = ROUND_DOWN
            fractions = (budget.max_long_pct, budget.max_short_pct, budget.max_gross_pct)
            return tuple(
                min(limit if limit is not None else hard[2], budget.allocated_capital_quote * fraction / price)
                for limit, fraction in zip(hard, fractions)
            )

    def _opening_cap_blocker(self, state):
        limits = self.perpetual_opening_caps()
        if limits is None:
            return 'perpetual_mark_price_unavailable'
        exposure = self._reserved_exposure(self._reduction_configs(state))
        if not self._within_caps(*self._observe_exposure(*exposure), limits=limits):
            return 'inventory_limit'
        return None

    def _make_reduction_config(self, level_id, price, amount, *, original=None, opening_exposure=None, opening_caps=None, view=None):
        side = self.get_trade_type_from_level_id(level_id)
        try:
            view = self._reduction_view() if view is None else view
            decision = view.decide(side, reservation_id=original.id if original is not None else None)
            if decision.reason:
                self._reduction_wait(decision.reason, side)
                return None
            if original is not None and decision.effect != quote_effect(original):
                return None
            if decision.effect == PositionAction.OPEN:
                if opening_exposure is not None:
                    if opening_caps is None:
                        self._quote_reason('perpetual_mark_price_unavailable', side)
                        return None
                    long, short = opening_exposure
                    long_cap, short_cap, gross_cap = opening_caps
                    side_remaining = long_cap - long if side == TradeType.BUY else short_cap - short
                    amount = min(amount, side_remaining, gross_cap - (long + short))
                    if amount <= 0:
                        self._quote_reason('inventory_limit', side)
                        return None
                return self._maker_entry_config(level_id, price, amount, original=original)
            fee = self._closing_fee()
            basis = view.short if side == TradeType.BUY else view.long
            connector = self.market_data_provider.get_connector_with_fallback(self.config.connector_name)
            if not self._reduction_close_book_ready(connector, side):
                self._reduction_wait('reduction_waiting_for_public_book', side)
                return None
            budget = price * amount
            if original is not None:
                budget = min(budget, original.amount * quote_price(original))
                amount = min(amount, original.amount)
            rule = connector.trading_rules[self.config.trading_pair]
            quantity = connector.quantize_order_amount(self.config.trading_pair, min(amount, decision.available,
                                                                                     getattr(rule, 'max_order_size', amount)))
            if quantity <= 0:
                self._reduction_wait('reduction_dust', side)
                return None
            tick = connector.get_order_price_quantum(self.config.trading_pair, price)
            boundary = basis.closing_price(quantity, fee, tick)
            model_price = price
            price = self._passive_entry_price(side, model_price, level_id=level_id,
                                              verify_book=original is not None, breakeven=boundary)
            # Spend the level's original allocation at the actual maker tick.
            # Passing an unaligned small close to the OPEN builder would shrink
            # it against quantity * raw_price, inventing a smaller budget and
            # losing an amount lot even when the level can fund the whole close.
            price = self._reduction_maker_price(connector, side, price)
            with localcontext() as context:
                context.rounding = ROUND_DOWN
                quantity = connector.quantize_order_amount(self.config.trading_pair, min(quantity, budget / price))
            if quantity <= 0:
                self._reduction_wait('reduction_dust', side)
                return None
            final_boundary = basis.closing_price(quantity, fee, connector.get_order_price_quantum(self.config.trading_pair, price))
            if final_boundary != boundary:
                price = self._reduction_maker_price(connector, side, self._passive_entry_price(
                    side, model_price, level_id=level_id, verify_book=False, breakeven=final_boundary))
            if quantity * price > budget or not self.quote_price_valid(price):
                self._reduction_wait('reduction_price_not_profitable', side)
                return None
            baseline = self._get_open_executor_config(level_id, price, quantity)
            if baseline is None or not basis.covers(baseline.entry_price, baseline.amount, fee):
                self._reduction_wait('reduction_price_not_profitable', side)
                return None
            if self.entry_tick_occupied(connector, level_id, side, baseline.entry_price):
                self._quote_reason('level_price_occupied', side, level_id=level_id)
                return None
            if self._price_limit_wait(connector, level_id, side, baseline.entry_price):
                return None
            return OrderExecutorConfig(id=baseline.id, timestamp=baseline.timestamp, controller_id=self.config.id,
                                       connector_name=self.config.connector_name, trading_pair=self.config.trading_pair,
                                       side=side, amount=baseline.amount, price=baseline.entry_price, leverage=self.config.leverage,
                                       position_action=PositionAction.CLOSE, execution_strategy=ExecutionStrategy.LIMIT_MAKER,
                                       level_id=level_id, mm_session_id=self.config.mm_session_id, mm_generation=self.config.mm_generation)
        except (ValueError, ArithmeticError, AttributeError, TypeError) as error:
            reason = str(error)
            self._reduction_wait(reason if reason.startswith('reduction_') else 'reduction_basis_unavailable', side)
            return None

    def _reduction_budget(self, connector, state, *, exclude_id=None):
        peers = [c for c in self._reduction_configs(state) if c.id != exclude_id]
        allocation = self._quote_budget() - sum((c.amount * quote_price(c) for c in peers), ZERO)
        available = available_quote(connector, connectors=getattr(self.market_data_provider, 'connectors', None))
        # Existing closes still owe fees at every gate. The service checks
        # opening collateral across adapters, including frozen collateral.
        available -= reduction_collateral(peers, self._closing_fee, include_openings=False)
        exposure = self._reserved_exposure(peers)
        if exclude_id is None:
            self._observe_exposure(*exposure)
        return QuoteBudget(*exposure, available, ZERO, allocation)

    def _reserve_reduction(self, budget, config, caps, *, amount=None):
        closing = quote_effect(config) == PositionAction.CLOSE
        if not closing and caps is None:
            return 'perpetual_mark_price_unavailable'
        return budget.reserve(config.side, config.amount if amount is None else amount, quote_price(config),
                              spot=False, leverage=config.leverage, within_caps=self._within_caps, limits=caps,
                              closing_fee=self._closing_fee() if closing else None)

    def _create_reduction_actions(self, state=None, view=None):
        """Share resident observations for this synchronous proposal only. Recheck at dispatch."""
        self._reset_quote_diagnostics()
        if not recovery_side_permitted(self.config.connector_name, TradeType.SELL):
            self._quote_reason('uncertain_order_risk_paused')
            return []
        if self._control_error or not self._session_admitted or not self.processed_data.get('ready') or not self.market_data_provider.ready:
            self._quote_reason(self._quote_readiness_reason() or 'readiness_unavailable')
            return []
        created = []
        try:
            if state is None:
                state = self._reduction_runtime()
            if view is None:
                view = self._reduction_view(state)
            caps = self.perpetual_opening_caps()
            connector = self.market_data_provider.get_connector_with_fallback(self.config.connector_name)
            budget = self._reduction_budget(connector, state)
            actions = []
            live = sum(not row.applied for row in state.executors)
            for level in self._reduction_levels(state):
                if live + len(self._reduction_queued) >= MAX_LIVE_REDUCTION_EXECUTORS:
                    self._quote_reason('reduction_reservation_limit')
                    break
                config = self._make_reduction_config(level, *self.get_price_and_amount(level),
                                                     opening_exposure=(budget.long, budget.short), opening_caps=caps, view=view)
                if config is None:
                    continue
                if reason := self._reserve_reduction(budget, config, caps):
                    self._quote_reason(reason, config.side)
                    continue
                if quote_effect(config) == PositionAction.CLOSE:
                    view = replace(view, reservations=(*view.reservations, self._close_reservation(config)))
                actions.append(CreateExecutorAction(controller_id=self.config.id, executor_config=config))
                self._reduction_queued[config.id] = config
                created.append(config.id)
                self._quote_diagnostics['proposed'][config.side.name] += 1
            self._cache_reduction_status(view)
            return actions
        except (ValueError, ArithmeticError, AttributeError, TypeError) as error:
            for identity in created:
                self._reduction_queued.pop(identity, None)
            self._quote_diagnostics['proposed'] = {'BUY': 0, 'SELL': 0}
            reason = str(error)
            self._quote_reason(reason if reason.startswith('reduction_') else 'proposal_evaluation_unavailable')
            return []

    def reduction_order_valid(self, order, scope, *, state=None):
        """Validate exact effect/identity against live resident authority at send."""
        def reject(reason):
            self._reduction_rejection = reason
            self._reduction_wait(reason, order.trade_type)
            return False

        if not self.reduction_enabled or not isinstance(scope, dict):
            return reject('reduction_authority_unavailable')
        if not self._quote_executor_authorized(scope.get('id'), scope.get('controller_id'),
                                               scope.get('mm_session_id'), scope.get('mm_generation')):
            return reject('reduction_authority_unavailable')
        if not self.processed_data.get('ready') or not self.market_data_provider.ready:
            return reject('reduction_market_not_ready')
        try:
            state = self._reduction_runtime() if state is None else state
            row = next((row for row in state.executors if row.config.id == scope.get('id')), None)
            if (row is None or row.applied or order.client_order_id not in row.order_ids
                    or row.status not in (RunnableStatus.NOT_STARTED, RunnableStatus.RUNNING)
                    or not any(native is order for native in row.orders)):
                return reject('reduction_authority_unavailable')
            config = row.config
            if scope != config.model_dump(mode='json'):
                return reject('reduction_identity_mismatch')
            if (order.trading_pair != config.trading_pair or order.trade_type != config.side
                    or order.position != quote_effect(config) or order.order_type != OrderType.LIMIT_MAKER
                    or order.price != quote_price(config) or not order.amount.is_finite() or order.amount <= 0):
                return reject('reduction_identity_mismatch')
            prior = sum((native.executed_amount_base for native in row.orders
                         if native.client_order_id != order.client_order_id), ZERO)
            if order.amount > config.amount - prior:
                return reject('reduction_quantity_unavailable')
            view = self._reduction_view(state)
            decision = view.decide(config.side, reservation_id=config.id)
            if decision.effect != quote_effect(config) or decision.reason:
                return reject(decision.reason or 'reduction_effect_changed')
            if decision.effect == PositionAction.CLOSE:
                basis = view.short if config.side == TradeType.BUY else view.long
                fee = self._closing_fee()
                connector = self.market_data_provider.get_connector_with_fallback(self.config.connector_name)
                if not self._reduction_close_book_ready(connector, config.side):
                    return reject('reduction_waiting_for_public_book')
                if order.amount > decision.available:
                    return reject('reduction_quantity_unavailable')
                if not basis.covers(order.price, order.amount, fee):
                    return reject('reduction_price_not_profitable')
            connector = self.market_data_provider.get_connector_with_fallback(self.config.connector_name)
            budget = self._reduction_budget(connector, state, exclude_id=config.id)
            if reason := self._reserve_reduction(budget, config, self.perpetual_opening_caps(), amount=order.amount):
                if decision.effect == PositionAction.CLOSE and reason == 'insufficient_quote_balance':
                    reason = 'reduction_fee_balance_unavailable'
                return reject(reason)
            if not self.quote_price_valid(order.price) or not self.spread_quote_valid(
                    config.side, order.price, order.amount, level_id=config.level_id):
                return reject('reduction_price_rejected')
            self._reduction_rejection = None
            return True
        except (ValueError, ArithmeticError, AttributeError, TypeError) as error:
            return reject(str(error) if str(error).startswith('reduction_') else 'reduction_authority_unavailable')

    def prepare_reduction_quote(self, original):
        """Refresh before identity creation; neither effect nor budget can grow."""
        if not self._can_prepare_quote(original):
            return None
        try:
            self.update_reference()
            if not self.processed_data.get('ready') or not self.market_data_provider.ready:
                return None
            state = self._reduction_runtime()
            if quote_effect(original) == PositionAction.OPEN and (reason := self._opening_cap_blocker(state)):
                self._quote_reason(reason, original.side)
                return None
            price, amount = self.get_price_and_amount(original.level_id)
            budget = original.amount * quote_price(original)
            fresh = self._make_reduction_config(original.level_id, price, amount, original=original, view=self._reduction_view(state))
            if (fresh is None or fresh.type != original.type or quote_effect(fresh) != quote_effect(original)
                    or fresh.amount > original.amount or fresh.amount * quote_price(fresh) > budget):
                return None
            field = 'price' if original.type == 'order_executor' else 'entry_price'
            prepared = original.model_copy(update={field: quote_price(fresh), 'amount': fresh.amount})
            connector = self.market_data_provider.get_connector_with_fallback(self.config.connector_name)
            available = self._reduction_budget(connector, state, exclude_id=original.id)
            if reason := self._reserve_reduction(available, prepared, self.perpetual_opening_caps()):
                self._quote_reason(reason, original.side, level_id=original.level_id)
                return None
            return prepared
        except (ValueError, ArithmeticError, AttributeError, TypeError):
            return None

    def _reduction_refresh_actions(self, state=None, view=None):
        if state is None:
            state = self._reduction_runtime()
        if view is None:
            view = self._reduction_view(state)
        self._cache_reduction_status(view)
        opening_blocker = None
        if self.config.perpetual_exposure_budget is not None and any(
                quote_effect(config) == PositionAction.OPEN for config in self._reduction_configs(state)):
            opening_blocker = self._opening_cap_blocker(state)
        actions = []
        for row in state.executors:
            config = row.config
            if row.applied or row.status not in (RunnableStatus.NOT_STARTED, RunnableStatus.RUNNING) or config.id in self._stops_requested:
                continue
            decision = view.decide(config.side, reservation_id=config.id)
            invalid = decision.effect != quote_effect(config) or decision.reason is not None
            if quote_effect(config) == PositionAction.OPEN and opening_blocker:
                self._quote_reason(opening_blocker, config.side)
                invalid = True
            if not invalid and quote_effect(config) == PositionAction.CLOSE:
                native = next((order for order in row.orders if not order.is_done), None)
                amount = native.amount - native.executed_amount_base if native is not None else config.amount
                basis = view.short if config.side == TradeType.BUY else view.long
                try:
                    invalid = (amount > decision.available or not basis.covers(quote_price(config), amount, self._closing_fee())
                               or not self.quote_price_valid(quote_price(config))
                               or not self.spread_quote_valid(config.side, quote_price(config), amount, level_id=config.level_id))
                except (ValueError, ArithmeticError, TypeError):
                    invalid = True
            if invalid:
                self._stops_requested.add(config.id)
                actions.append(StopExecutorAction(controller_id=self.config.id, executor_id=config.id, keep_position=True))
        return actions
