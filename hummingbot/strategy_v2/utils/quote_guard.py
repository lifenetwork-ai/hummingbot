"""Strict quote qualification over bounded existing book/order observations.

This filters known own orders; it cannot establish independent fair value or an
atomic snapshot across public/private streams. Readiness may revoke permission;
only distinct public observations sampled by the control loop can restore it.
"""
import math
from dataclasses import dataclass
from decimal import Decimal
from itertools import chain, islice
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from hummingbot.connector.client_order_tracker import ClientOrderTracker
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.okx_fill_proof import pending_spot_full_fill_ms
from hummingbot.core.order_submission_guard import current_dispatch_order

MARKET_OBSERVATION_FAILURES = frozenset({
    "stale_book", "own_order_limit", "invalid_own_order", "invalid_book", "inconsistent_own_depth",
    "empty_or_filtered_depth", "depth_limit", "crossed_book", "inconsistent_observation", "invalid_observation",
})


class SidewaysRange(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    lower_price: Decimal = Field(gt=0, allow_inf_nan=False)
    upper_price: Decimal = Field(gt=0, allow_inf_nan=False)
    resume_lower_price: Decimal = Field(gt=0, allow_inf_nan=False)
    resume_upper_price: Decimal = Field(gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def ordered(self):
        if not self.lower_price < self.resume_lower_price <= self.resume_upper_price < self.upper_price:
            raise ValueError("Resume range must be inside the strictly ordered sideways range")
        return self


class BootstrapConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    duration_seconds: int = Field(gt=0, le=86400, strict=True)
    max_anchor_move_bps: Decimal = Field(gt=0, lt=10000, allow_inf_nan=False)
    max_quote: Decimal = Field(gt=0, allow_inf_nan=False)
    min_external_depth_quote: Decimal = Field(gt=0, allow_inf_nan=False)
    max_market_spread_bps: Decimal = Field(gt=0, lt=10000, allow_inf_nan=False)
    qualification_seconds: Decimal = Field(gt=0, le=3600, allow_inf_nan=False)


class QuoteGuardConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    enabled: bool = False
    mode: Literal["strict", "bootstrap_then_market"] = "strict"
    bootstrap: Optional[BootstrapConfig] = None
    max_deviation_bps: Optional[Decimal] = Field(default=None, gt=0, lt=10000, allow_inf_nan=False)
    resume_deviation_bps: Optional[Decimal] = Field(default=None, ge=0, lt=10000, allow_inf_nan=False)
    recovery_delay_seconds: Decimal = Field(default=Decimal("5"), ge=0, le=3600, allow_inf_nan=False)
    max_book_levels: int = Field(default=50, ge=1, le=200, strict=True)
    max_own_orders: int = Field(default=200, ge=1, le=1000, strict=True)

    @model_validator(mode="after")
    def explicit_thresholds(self):
        if self.mode == "bootstrap_then_market" and (not self.enabled or self.bootstrap is None):
            raise ValueError("Bootstrap requires enabled guards and an explicit complete policy")
        if self.mode == "strict" and self.bootstrap is not None:
            raise ValueError("Bootstrap settings require bootstrap_then_market mode")
        if self.enabled and (self.max_deviation_bps is None or self.resume_deviation_bps is None
                             or self.resume_deviation_bps >= self.max_deviation_bps):
            raise ValueError("Enabled guards require explicit deviation and tighter resume thresholds")
        return self


@dataclass(frozen=True, slots=True)
class DepthRecheck:
    """Outside prices for checking existing reservations only. Never a tradable midpoint."""
    side: TradeType
    price: Decimal
    midpoint: Decimal


@dataclass(frozen=True)
class MarketObservation:
    market_mid: Optional[Decimal]
    book_at: Optional[float]
    observed_at: float
    token: tuple = ()
    detail: Optional[str] = None
    external_bid_quote: Decimal = Decimal("0")
    external_ask_quote: Decimal = Decimal("0")
    market_spread_bps: Optional[Decimal] = None
    bootstrap_eligible: bool = False
    external_levels: tuple = ((), ())
    depth_recheck: Optional[DepthRecheck] = None

    @property
    def quality(self):
        return "known_order_filtered" if self.market_mid is not None else "unavailable"


def _decimal(value):
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("Non-finite market observation")
    return result


def _orders(connector, pair, maximum):
    tracker = getattr(connector, "_order_tracker", None)
    sources = (connector.in_flight_orders, getattr(tracker, "cached_orders", {}), getattr(tracker, "lost_orders", {}))
    dispatching = current_dispatch_order()
    values, seen = [], set()
    scan_limit = maximum + ClientOrderTracker.MAX_CACHE_SIZE
    for scanned, order in enumerate(chain.from_iterable(source.values() for source in sources), 1):
        if scanned > scan_limit:
            raise ValueError("own_order_limit")
        identity = order.client_order_id
        if order.trading_pair != pair or identity in seen:
            continue
        # A process-local proof applies only to this object. A second tracker
        # entry for the same identity can still carry transport evidence.
        # The durable marker clears the persistent local flag before it yields.
        # During final validation the same pending object has yet to reach REST.
        local = (getattr(order, '_managed_before_transport', False) is True
                 or order is dispatching and order.current_state == OrderState.PENDING_CREATE)
        if (local
                and order.exchange_order_id is None and order.executed_amount_base == 0
                and order.current_state in (OrderState.PENDING_CREATE, OrderState.FAILED, OrderState.CANCELED)):
            continue
        if len(seen) >= maximum:
            raise ValueError("own_order_limit")
        seen.add(identity)
        values.append((identity, order.exchange_order_id, order.trade_type, order.current_state,
                       _decimal(order.price), _decimal(order.amount), _decimal(order.executed_amount_base),
                       float(_decimal(order.last_update_timestamp)),
                       pending_spot_full_fill_ms(order) if connector.name == "okx" and order.current_state == OrderState.OPEN else None))
    return tuple(values)


def _book_version(book):
    stamp = getattr(book, 'last_applied_timestamp', None)
    return book.snapshot_uid, book.last_diff_uid, stamp if type(stamp) in (float, int) else None


def observe_market(connector, book, pair, *, now, max_age_seconds, max_levels, max_orders, include_external_levels=False):
    # A moving snapshot is inconclusive. Re-read both sides and all own orders
    # once, without counting the discarded read as a guard recovery sample.
    for _ in range(2):
        result = _observe_market(connector, book, pair, now, max_age_seconds, max_levels, max_orders, include_external_levels)
        if result.detail != 'inconsistent_observation':
            break
    return result


def _observe_market(connector, book, pair, now, max_age_seconds, max_levels, max_orders, include_external_levels):
    """Read at most max_levels per side and max_orders potentially visible own orders.

    Stable acknowledged, unfilled orders contribute their remaining base quantity.
    Pending, partially filled and recently terminal orders contribute their full
    original amount as an upper bound, never their smaller private remainder.
    Quotes known to be local to this process contribute no public quantity.
    Insufficient ambiguous depth is masked, rather than treated as independent.
    The connector's existing 30s terminal cache supplies that bounded history.
    """
    book_at = None
    try:
        ids = _book_version(book)
        book_at = max(ids[:2]) / (1000 if connector.name == "okx_perpetual" else 1)
        if connector.name == 'okx' and ids[2] is not None:
            if int(ids[2]) != book_at:
                raise ValueError('inconsistent_observation')
            book_at = ids[2]
        if book_at <= 0 or not -1 <= now - book_at <= float(max_age_seconds):
            raise ValueError("stale_book")
        orders = _orders(connector, pair, max_orders)
        own, required = ({}, {}), ({}, {})
        ambiguous = pending_fill = False
        for _, exchange_id, side, state, price, amount, filled, updated, fill_ms in orders:
            if price <= 0 or amount <= 0 or updated <= 0 or side not in (TradeType.BUY, TradeType.SELL) or not 0 <= filled <= amount:
                raise ValueError("invalid_own_order")
            index = 0 if side == TradeType.BUY else 1
            # Books use doubles upstream. A non-representable own price is
            # ambiguous at that projected price, never independent liquidity.
            projected = _decimal(float(price))
            # A full execution can leave public depth before the private
            # ledger commits. Still subtract its entire size, and require
            # every stable peer at that tick to be visible independently.
            settling = fill_ms is not None and -1 <= now - fill_ms / 1000 <= float(max_age_seconds)
            pending_fill |= settling
            if state != OrderState.OPEN or not exchange_id or filled > 0 or updated >= book_at or projected != price or settling:
                ambiguous = True
            else:
                required[index][projected] = required[index].get(projected, Decimal("0")) + amount
            own[index][projected] = own[index].get(projected, Decimal("0")) + amount
        rows = []
        # Keep slippage on the qualified snapshot without making the hot
        # trading path allocate a second book or changing the public token.
        external = ([], []) if include_external_levels else None
        mismatches = []
        best, depths = [], []
        missing_detail = None
        rules = getattr(connector, "trading_rules", {})
        rule = rules.get(pair)
        minimum = max(_decimal(getattr(rule, "min_order_size", 0)),
                      _decimal(getattr(rule, "min_base_amount_increment", 0)))
        for index, entries in enumerate((book.bid_entries(), book.ask_entries())):
            levels = tuple((_decimal(row.price), _decimal(row.amount)) for row in islice(entries, max_levels))
            rows.append(levels)
            candidate, seen, depth = None, set(), Decimal("0")
            previous = None
            for price, quantity in levels:
                if price <= 0 or quantity <= 0 or (previous is not None and (price >= previous if index == 0 else price <= previous)):
                    raise ValueError("invalid_book")
                previous = price
                seen.add(price)
                remaining = quantity - own[index].get(price, Decimal("0"))
                # Native book doubles can round an own-only level either way.
                # Mask both signs of noise; neither is outside liquidity.
                noise = Decimal(str(math.ulp(float(quantity)))) * 2
                if remaining < -noise:
                    if quantity - required[index].get(price, Decimal("0")) < -noise:
                        mismatches.append((index, price))
                    continue
                # Discard residual that could be the upstream double's rounding
                # error, including very large quantities with tiny tick sizes.
                if remaining > noise and remaining >= minimum:
                    if external is not None:
                        external[index].append((price, remaining))
                    depth += remaining * price
                    if candidate is None:
                        candidate = price
            if candidate is None:
                missing_detail = "depth_limit" if len(levels) == max_levels else (missing_detail or "empty_or_filtered_depth")
            if candidate is not None:
                for price in required[index]:
                    if price not in seen and (price >= candidate if index == 0 else price <= candidate):
                        mismatches.append((index, price))
            best.append(candidate)
            depths.append(depth)
        if ((rows[0] and rows[1] and rows[0][0][0] >= rows[1][0][0])
                or (None not in best and best[0] >= best[1])):
            raise ValueError("crossed_book")
        if ids != _book_version(book) or orders != _orders(connector, pair, max_orders):
            raise ValueError("inconsistent_observation")
        # A fill or a new book during traversal invalidates the comparison
        # itself. Only a stable mismatch can start own-depth recovery.
        mid = (best[0] + best[1]) / 2 if None not in best else None
        if mismatches:
            # Subtract the entire local book even at the disputed tick. A
            # single deficit may be public/private skew. Crossing, missing
            # outside liquidity and multiple deficits get no grace period.
            recheck = None
            if (connector.name == 'okx' and len(mismatches) == 1 and mid is not None and not pending_fill
                    and all(p < rows[1][0][0] for p in required[0])
                    and all(p > rows[0][0][0] for p in required[1])):
                side, price = mismatches[0]
                recheck = DepthRecheck(TradeType.BUY if side == 0 else TradeType.SELL, price, mid)
            return MarketObservation(None, book_at, now, detail='inconsistent_own_depth', depth_recheck=recheck)
        spread = (best[1] - best[0]) / mid * 10000 if mid is not None else None
        return MarketObservation(mid, book_at, now, (ids, tuple(rows)),
                                 missing_detail if mid is None else ("conservative_own_quantity_bound" if ambiguous else None),
                                 depths[0], depths[1], spread, missing_detail != "depth_limit" and not pending_fill,
                                 (tuple(external[0]), tuple(external[1])) if external is not None else ((), ()))
    except (ValueError, ArithmeticError, TypeError, AttributeError, OverflowError) as error:
        detail = str(error) if str(error) in MARKET_OBSERVATION_FAILURES else "invalid_observation"
        return MarketObservation(None, book_at, now, detail=detail)


class QuoteGuard:
    def __init__(self, config, sideways_range=None, *, max_gap_seconds=10):
        self.max_gap_seconds = float(max_gap_seconds)
        self.config, self.sideways_range = config, sideways_range
        self.invalidate()

    def invalidate(self):
        self.blocked = True
        self.good_since = self.good_since_epoch = self.last_token = None
        self.valid_samples = 0
        self._book_after = None
        self._book_progress_at = None
        self._fast_depth = False

    @property
    def recovering_own_depth(self):
        return self._fast_depth

    @property
    def own_depth_recovery_after(self):
        return self._book_after if self._fast_depth else None

    def price_check(self, midpoint, reference):
        if midpoint is None:
            return "market_price_unavailable", None, True
        reference = _decimal(reference)
        if reference <= 0:
            raise ValueError("Invalid reference price")
        deviation = abs(reference / midpoint - 1) * 10000
        reason = "reference_deviation" if deviation > self.config.max_deviation_bps else None
        inner = deviation <= self.config.resume_deviation_bps
        limits = self.sideways_range
        if limits is not None:
            if not limits.lower_price <= midpoint <= limits.upper_price:
                reason = "sideways_breakout"
            inner = inner and limits.resume_lower_price <= midpoint <= limits.resume_upper_price
        return reason, deviation, inner

    def _sample(self, observation, now):
        # Tracker-only corrections cannot substitute for newer public books.
        if self._book_after is not None and (observation.book_at is None or observation.book_at < self._book_after):
            return
        newer = self._book_after is None or observation.book_at > self._book_after
        if newer and observation.token != self.last_token:
            if self.good_since is None or now < self.good_since:
                self.good_since, self.good_since_epoch = now, observation.observed_at
                self.valid_samples = 0
            self.last_token = observation.token
            self.valid_samples = min(2, self.valid_samples + 1)
            if self._book_after is not None:
                self._book_after = observation.book_at
                self._book_progress_at = now
        if self.valid_samples >= 2 and (self._fast_depth or now - self.good_since >= float(self.config.recovery_delay_seconds)):
            self.blocked = False
            self._fast_depth = False
            self._book_after = self._book_progress_at = None

    def evaluate(self, observation, reference, monotonic_now, *, sample=False):
        reason, deviation, inner = self.price_check(observation.market_mid, reference)
        # A brief loss of usable depth is not a price excursion. Only an
        # already admitted guard can retain the outer price band. A breach,
        # stale feed or explicit reset always restores strict hysteresis.
        if self._book_progress_at is not None and not 0 <= monotonic_now - self._book_progress_at <= self.max_gap_seconds:
            self.invalidate()
        if reason is not None:
            book_gap = (self.config.mode == "strict" and observation.market_mid is None
                        and observation.book_at is not None and (not self.blocked or self._book_after is not None)
                        and observation.detail in ("inconsistent_own_depth", "empty_or_filtered_depth",
                                                   "inconsistent_observation"))
            fast = (observation.detail == "inconsistent_own_depth" and (not self.blocked or self._fast_depth))
            after, progress = self._book_after, self._book_progress_at
            self.invalidate()
            if book_gap:
                self._book_after = observation.book_at if after is None else max(after, observation.book_at)
                self._book_progress_at = monotonic_now if progress is None else progress
                self._fast_depth = fast
        elif self.blocked and not inner and (self._book_after is None or self.sideways_range is not None):
            self.invalidate()
        elif self.blocked:
            # Outside the inner band never take the expedited own-depth path.
            if not inner:
                self._fast_depth = False
            if sample:
                self._sample(observation, monotonic_now)
        return dict(enabled=True, mode="strict", ready=not self.blocked,
                    reason_code=reason or ("guard_recovering" if self.blocked else None),
                    data_quality=observation.quality, detail=observation.detail,
                    market_mid=observation.market_mid, deviation_bps=deviation,
                    book_observed_at=observation.book_at, evaluated_at=observation.observed_at,
                    recovery_started_at=self.good_since_epoch if self.blocked else None,
                    recovery_valid_samples=self.valid_samples)
