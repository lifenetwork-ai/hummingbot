"""LIFE reference configuration on the existing simple V2 market maker."""
import asyncio
import math
import time
from copy import copy, deepcopy
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal, getcontext, localcontext
from typing import Dict, List, Literal, Optional

from async_timeout import timeout
from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from controllers.market_making import pmm_simple
from hummingbot.connector import okx_account_observations
from hummingbot.connector.okx_order_status import price_recently_rejected
from hummingbot.connector.okx_position_evidence import PositionEvidenceUnavailable
from hummingbot.core.admission_snapshot import receiving_asset
from hummingbot.core.balance_verifier import SpotRetentionDenied, inventory_cash
from hummingbot.core.data_type.common import OrderType, PositionAction, PositionMode, PriceType, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.engine_diagnostics import (
    diagnostic_executor_id,
    observe_spot_quote_controller,
    observe_spot_quote_entry_stage,
    observe_spot_quote_proposals,
    observe_spot_withdrawals,
    trace_runtime,
)
from hummingbot.core.entry_fill_guard import EntryFillEvidence, entry_fill_wait, refresh_entry_fills, spot_fill_handoff
from hummingbot.core.mm_readiness import MM_READINESS_REASONS
from hummingbot.core.okx_fill_proof import (
    archived_spot_cancel,
    matches_spot_entry,
    settled_spot_cancel,
    settled_spot_fill,
    spot_fill_handoff_deadline,
)
from hummingbot.core.order_submission_guard import (
    SPOT_ACK_STAGES,
    MarketReadinessBlocked,
    acknowledged_spot_peer,
    admission_balance,
    admission_observations,
    admission_snapshot,
    matches_quote_scope,
    proved_zero_fill_rejection,
    retained_spot_buy_cost,
    spot_create_stage,
)
from hummingbot.core.position_scope import validate_initial_positions
from hummingbot.core.submission_admission import MAX_READY_SENDS
from hummingbot.core.uncertain_order_reservations import retained_sell_debit, spot_cash_debit
from hummingbot.core.utils.read_retry import retry_delay, transient_read
from hummingbot.data_feed.candles_feed.data_types import CandlesConfig
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executor_actions import CreateExecutorAction, StopExecutorAction
from hummingbot.strategy_v2.models.executors import CloseType
from hummingbot.strategy_v2.models.executors_info import ExecutorInfo
from hummingbot.strategy_v2.utils.inventory_skew import InventorySkewConfig, inventory_skew_ratios
from hummingbot.strategy_v2.utils.listing_bootstrap import ListingBootstrap
from hummingbot.strategy_v2.utils.mm_admission import QuoteBudget, SpotRequotePacing, WalletUnavailable, entry_funds
from hummingbot.strategy_v2.utils.mm_spread import SpreadPolicy, SpreadPolicyConfig, prepare_natr
from hummingbot.strategy_v2.utils.perpetual_reduction import InventoryReductionConfig, PerpetualExposureBudget
from hummingbot.strategy_v2.utils.perpetual_reduction_runtime import PerpetualReductionMixin, quote_effect, quote_price
from hummingbot.strategy_v2.utils.quote_guard import (
    MARKET_OBSERVATION_FAILURES,
    MarketObservation,
    QuoteGuard,
    QuoteGuardConfig,
    SidewaysRange,
    observe_market,
)


@dataclass(frozen=True, slots=True)
class _InventoryFloor:
    side: TradeType
    level_id: str
    price: Decimal
    quantity: Decimal
    buy_scale: Decimal = Decimal(1)
    buy_budget: Optional[Decimal] = None


@dataclass(frozen=True, slots=True)
class _DepthHold:
    side: TradeType
    price: Decimal
    deadline_ns: int


@dataclass(frozen=True, slots=True)
class _SpotRetention:
    deadline_ns: int
    keep: frozenset[str]
    withdrawals: dict[str, str]
    executors: tuple[ExecutorInfo, ...]
    stages: dict[str, str]
    policy_reasons: dict[str, str]
    retained_sell_peers: int = 0
    resting_basis: str | None = None


class _ExecutorUpdateEvent(asyncio.Event):
    """Keep report readiness distinct from a coalesced request to run sooner."""

    def __init__(self, progress):
        super().__init__()
        self.progress = progress
        self.revision = 0

    def set(self):
        super().set()
        self.revision += 1
        self.progress.set()


@dataclass(frozen=True)
class ProfileGuardSample:
    sampled_at: float
    connector: object
    book: object
    ready: bool

    def is_fresh(self, max_data_age_seconds: float) -> bool:
        return 0 <= time.monotonic() - self.sampled_at <= min(1, max_data_age_seconds)


class ReferencePair(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    pair: str
    weight: Decimal = Field(gt=0, le=1, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_pair(self):
        tokens = self.pair.split("-")
        if len(tokens) != 2 or not tokens[0] or tokens[1] != "USDT" or self.pair != self.pair.upper():
            raise ValueError("References require a BASE-USDT pair")
        return self


class LifeMMConfig(pmm_simple.PMMSimpleConfig):
    model_config = ConfigDict(validate_default=True)
    controller_name: str = "life_mm"
    connector_name: Literal["okx", "okx_perpetual"] = "okx"
    trading_pair: str = "LIFE-USDT"
    reference_connector: Literal["okx"] = "okx"
    scenario: Literal["follow_market", "sideways", "follow_token"] = "sideways"
    references: List[ReferencePair] = Field(default_factory=list)
    max_reference_pairs: int = Field(default=8, ge=1, le=32)
    max_data_age_seconds: Decimal = Field(default=Decimal("10"), gt=0, allow_inf_nan=False)
    initial_anchor: Optional[Decimal] = Field(default=None, gt=0, allow_inf_nan=False)
    min_price: Decimal = Field(gt=0, allow_inf_nan=False)
    max_price: Decimal = Field(gt=0, allow_inf_nan=False)
    leverage: int = Field(default=1, ge=1, le=10)
    position_mode: PositionMode = PositionMode.HEDGE
    margin_mode: Literal["CROSS"] = "CROSS"
    max_base_inventory: Optional[Decimal] = Field(default=None, gt=0, allow_inf_nan=False)
    max_long_base: Optional[Decimal] = Field(default=None, gt=0, allow_inf_nan=False)
    max_short_base: Optional[Decimal] = Field(default=None, gt=0, allow_inf_nan=False)
    max_gross_base: Optional[Decimal] = Field(default=None, gt=0, allow_inf_nan=False)
    perpetual_exposure_budget: Optional[PerpetualExposureBudget] = Field(default_factory=lambda: None)
    skip_rebalance: bool = True
    stop_loss: Optional[Decimal] = None
    take_profit: Optional[Decimal] = None
    time_limit: Optional[int] = None
    runtime_config_managed: bool = False
    mm_session_id: Optional[str] = None
    mm_generation: Optional[int] = Field(default=None, ge=0, strict=True)
    saved_life_anchor: Optional[Decimal] = Field(default=None, gt=0, allow_inf_nan=False)
    saved_source_anchors: Dict[str, Decimal] = Field(default_factory=dict)
    quote_guards: QuoteGuardConfig = Field(default_factory=QuoteGuardConfig)
    sideways_range: Optional[SidewaysRange] = None
    inventory_skew: InventorySkewConfig = Field(default_factory=InventorySkewConfig)
    spread_policy: SpreadPolicyConfig = Field(default_factory=SpreadPolicyConfig)
    inventory_reduction: InventoryReductionConfig = Field(default_factory=InventoryReductionConfig)
    quote_refresh_max_delay_seconds: int = Field(
        default=0, ge=0, le=10, strict=True,
        description="Optional bounded delay for rolling ordinary refresh; zero preserves batch refresh. Safety withdrawals are immediate.")

    @model_serializer(mode='wrap')
    def serialize_refresh_policy(self, handler):
        values = handler(self)
        # Keep the default catalogue/session snapshot compatible with readers
        # that predate this opt-in ordinary-refresh policy.
        if not self.quote_refresh_max_delay_seconds:
            values.pop('quote_refresh_max_delay_seconds', None)
        if self.inventory_reduction.mode == 'disabled':
            values.pop('inventory_reduction', None)
        if self.perpetual_exposure_budget is None:
            values.pop('perpetual_exposure_budget', None)
        return values

    @model_validator(mode="after")
    def validate_mm_policy(self):
        validate_initial_positions(self, self.initial_positions or ())
        if self.perpetual_exposure_budget is not None and self.inventory_reduction.mode != 'close_first':
            raise ValueError('Perpetual exposure budget requires close-first reduction')
        if self.inventory_reduction.mode == 'close_first' and (
                self.connector_name != 'okx_perpetual' or not self.quote_guards.enabled
                or not self.spread_policy.enabled or self.initial_positions):
            raise ValueError('Close-first requires guarded perpetual quotes and native recorded positions')
        if self.quote_refresh_max_delay_seconds > self.executor_refresh_time:
            raise ValueError('Refresh delay cannot exceed the ordinary refresh interval')
        vol = self.spread_policy.volatility
        if vol.defense is not None:
            if not self.quote_guards.enabled:
                raise ValueError('Volatility defense requires enabled quote guards')
            if vol.on_unavailable == 'static' and any(
                    fallback < Decimal(str(base)) for bases, fallbacks in
                    ((self.buy_spreads, vol.fallback_buy_spreads), (self.sell_spreads, vol.fallback_sell_spreads))
                    for base, fallback in zip(bases, fallbacks)):
                raise ValueError('Volatility defense fallback cannot narrow base spreads')
        if self.spread_policy.enabled:
            for spreads in (self.buy_spreads, self.sell_spreads):
                if spreads != sorted(spreads):
                    raise ValueError("Spread policy requires ordered base levels")
        if vol.enabled:
            if (vol.on_unavailable == "static" and
                    (len(vol.fallback_buy_spreads) != len(self.buy_spreads)
                     or len(vol.fallback_sell_spreads) != len(self.sell_spreads))):
                raise ValueError("Fallback must cover every configured quote level")
            if any(Decimal(str(x)) * vol.max_multiplier >= 1 for x in self.buy_spreads + self.sell_spreads):
                raise ValueError("Maximum dynamic spread must remain below one")
        if self.inventory_skew.enabled and self.connector_name != "okx":
            raise ValueError("Inventory skew is a spot-only account cash signal")
        if self.quote_guards.mode == "bootstrap_then_market":
            if self.initial_anchor is None or self.quote_guards.bootstrap.max_quote > self.total_amount_quote:
                raise ValueError("Bootstrap requires initial_anchor and a budget within ordinary quote allocation")
        if self.quote_guards.enabled and self.max_data_age_seconds > 30:
            raise ValueError("Strict guard freshness cannot exceed the existing 30-second terminal-order cache")
        if self.sideways_range is not None:
            if self.scenario != "sideways" or not self.quote_guards.enabled:
                raise ValueError("Manual range requires sideways with enabled strict quote guards")
            if not self.min_price <= self.sideways_range.lower_price < self.sideways_range.upper_price <= self.max_price:
                raise ValueError("Sideways range must be within absolute price bounds")
            if (self.quote_guards.mode == "bootstrap_then_market"
                    and not self.sideways_range.lower_price <= self.initial_anchor <= self.sideways_range.upper_price):
                raise ValueError("Bootstrap anchor must be inside the manual sideways range")
        if (self.mm_session_id is None) != (self.mm_generation is None) or self.mm_session_id == "":
            raise ValueError("MM session identity and generation must be supplied together")
        if self.scenario == "sideways":
            if self.references:
                raise ValueError("Sideways does not accept references")
        elif (not self.references or len(self.references) > self.max_reference_pairs
              or len({ref.pair for ref in self.references}) != len(self.references)
              or sum(ref.weight for ref in self.references) != Decimal("1")):
            raise ValueError("References require unique pairs within the basket limit and weights totaling 1")
        if self.scenario == "follow_token" and len(self.references) != 1:
            raise ValueError("follow_token requires exactly one reference")
        if self.saved_life_anchor is not None:
            if (set(self.saved_source_anchors) != {ref.pair for ref in self.references}
                    or any(not value.is_finite() or value <= 0 for value in self.saved_source_anchors.values())):
                raise ValueError("Saved anchors must cover the exact reference basket")
        elif self.saved_source_anchors:
            raise ValueError("Saved source anchors require a LIFE anchor")
        if self.min_price >= self.max_price:
            raise ValueError("min_price must be below max_price")
        if self.initial_anchor is not None and not self.min_price <= self.initial_anchor <= self.max_price:
            raise ValueError("initial_anchor must be within price bounds")
        if self.position_mode != PositionMode.HEDGE or (self.connector_name == "okx" and self.leverage != 1):
            raise ValueError("Use HEDGE; spot leverage must be 1")
        if self.connector_name == "okx" and self.max_base_inventory is None:
            raise ValueError("Spot requires max_base_inventory")
        if self.connector_name == "okx_perpetual":
            if self.max_gross_base is None:
                raise ValueError("Perpetual requires max_gross_base")
            if self.perpetual_exposure_budget is None and (self.max_long_base is None or self.max_short_base is None):
                raise ValueError("Perpetual requires long, short and gross exposure caps in fixed mode")
        if not self.skip_rebalance or any(value is not None for value in (
                self.stop_loss, self.take_profit, self.time_limit, self.trailing_stop)):
            raise ValueError("LIFE MM preserves positions; automatic rebalance and exit barriers must be disabled")
        if (not self.total_amount_quote.is_finite() or self.total_amount_quote <= 0
                or self.executor_refresh_time <= 0 or self.cooldown_time < 0):
            raise ValueError("Quote budget and refresh must be positive; cooldown cannot be negative")
        for spreads, amounts in ((self.buy_spreads, self.buy_amounts_pct), (self.sell_spreads, self.sell_amounts_pct)):
            if not spreads or len(spreads) != len(amounts):
                raise ValueError("Each side requires matching quote levels and amounts")
            if any(not Decimal(str(spread)).is_finite() or not 0 < Decimal(str(spread)) < 1 for spread in spreads):
                raise ValueError("Spreads must be finite and between 0 and 1")
            if any(not Decimal(str(amount)).is_finite() or Decimal(str(amount)) <= 0 for amount in amounts):
                raise ValueError("Level allocations must be finite and positive")
        return self

    @property
    def triple_barrier_config(self):
        return super().triple_barrier_config.model_copy(update={"open_order_type": OrderType.LIMIT_MAKER})


def _filled_entry(executor):
    info = getattr(executor, 'custom_info', None)
    if not isinstance(info, dict) or info.get('entry_order_filled') is not True or executor.config.type != 'position_executor':
        return False
    barriers = executor.config.triple_barrier_config
    return all(getattr(barriers, field) is None for field in ('stop_loss', 'take_profit', 'time_limit', 'trailing_stop'))


class LifeMMController(PerpetualReductionMixin, pmm_simple.PMMSimpleController):
    STARTUP_OPERATION_TIMEOUT = 30
    # Allow the bounded PostgreSQL checkout retries and the in-flight transaction
    # to finish. The watchdog still stops a checkpoint stuck beyond this window.
    VOLATILITY_CHECKPOINT_TIMEOUT = 12
    OWN_DEPTH_RECHECK_INTERVAL = .125
    OWN_DEPTH_RECHECK_WINDOW = 1.0
    OWN_DEPTH_HOLD_NS = 250_000_000
    manages_account_settings = True

    def __init__(self, config: LifeMMConfig, *args, **kwargs):
        if config.inventory_reduction.mode == 'close_first' and (not config.runtime_config_managed or not config.mm_session_id):
            raise ValueError('Close-first requires a managed PostgreSQL MM session')
        if config.spread_policy.volatility.defense is not None and (not config.runtime_config_managed or not config.mm_session_id):
            raise ValueError('Volatility defense requires managed PostgreSQL MM session ownership')
        if config.quote_guards.mode == "bootstrap_then_market" and (not config.runtime_config_managed or not config.mm_session_id):
            raise ValueError("Listing bootstrap requires managed MM session ownership")
        super().__init__(config, *args, **kwargs)
        self._executor_progress = asyncio.Event() if config.runtime_config_managed and config.mm_session_id else None
        self._wallet_confirmations = ()
        self._requote: Optional[SpotRequotePacing] = None
        self._spot_depth_limit: Optional[int] = None
        self._spot_fill_priority = {}
        self._next_depth_watch = 0.0
        self._spot_entries = None
        self._spot_retention_entries = None
        self._occupied_depth = None
        self._cancel_capacity_wake_ns = None
        self._quote_retention_deadline_ns = None
        self._last_resting_proof = None
        if self._executor_progress is not None:
            self.executors_update_event = _ExecutorUpdateEvent(self._executor_progress)
        self._bootstrap = (ListingBootstrap(config.quote_guards, anchor=config.initial_anchor, sideways_range=config.sideways_range,
                                            max_gap_seconds=config.max_data_age_seconds)
                           if config.quote_guards.mode == "bootstrap_then_market" else None)
        self._inventory_factors = (Decimal("1"), Decimal("1"), Decimal("1"))
        self._skew_budgets = {}
        self._inventory_status = None
        self._inventory_floor = None
        self._life_anchor = config.saved_life_anchor
        self._source_anchors = dict(config.saved_source_anchors)
        self._reference_calculation = None
        self._validated_quote_ladder = None
        self._stops_requested = set()
        self._account_ready = config.connector_name == "okx"
        self._session_admitted = config.mm_session_id is None
        self._session_admission_reason = None
        self._deferred_account_event: Optional[asyncio.Event] = None
        self._startup_retry = None
        self._startup_stage = "not_started"
        self._startup_retry_sleep = asyncio.sleep
        self._deviation_started = None
        self._quote_guard = QuoteGuard(config.quote_guards, config.sideways_range, max_gap_seconds=config.max_data_age_seconds)
        self._own_depth_recheck_until = 0.
        self._depth_hold: Optional[_DepthHold] = None
        self.quote_guard_recovered: Optional[asyncio.Event] = None
        self._profile_guard_sample: Optional[ProfileGuardSample] = None
        self._spread_policy = SpreadPolicy(config.spread_policy)
        # None: no initial preparation yet; False: use fallback and retry
        # without parking normal freshness/cancellation cycles.
        self._natr_prepared: Optional[bool] = None
        self._volatility_saved_pause = None
        self._volatility_checkpoint = None
        self._last_defense_log = None
        self._effective_spreads = None
        self._quote_diagnostics = None
        self.initialize_reduction()

    @property
    def quote_diagnostics(self):
        """Last proposal evaluation; it is not exchange admission or a live balance check."""
        return deepcopy(self._quote_diagnostics)

    def _reset_quote_diagnostics(self):
        self._reduction_status_cache = None
        self._quote_diagnostics = dict(observed_at=self.market_data_provider.time(),
                                       reasons={'BUY': [], 'SELL': []}, proposed={'BUY': 0, 'SELL': 0})

    def _quote_reason(self, reason, side=None, *, level_id=None, trace_reason=None):
        if side is None or level_id is not None:
            if reason == 'session_not_admitted' and trace_reason is None:
                trace_reason = self._session_admission_reason
            observe_spot_quote_controller(self.config, 'wait', level_id=level_id, reason=trace_reason or reason)
        if self._quote_diagnostics is not None:
            for name in (side.name,) if side is not None else ('BUY', 'SELL'):
                reasons = self._quote_diagnostics['reasons'][name]
                if reason not in reasons:
                    reasons.append(reason)

    def _quote_readiness_reason(self):
        if self._control_error:
            return 'controller_unavailable'
        if not self._session_admitted:
            return 'session_not_admitted'
        if not self.market_data_provider.ready:
            return 'market_data_unavailable'
        if not self.processed_data.get('ready'):
            reason = str(self.processed_data.get('reason') or '').split(':', 1)[0]
            return reason if reason in MM_READINESS_REASONS else 'readiness_unavailable'
        return None

    def _spread_candle_config(self):
        cfg = self.config.spread_policy.volatility
        return CandlesConfig(connector=self.config.connector_name, trading_pair=self.config.trading_pair,
                             interval=cfg.interval, max_records=cfg.length + 102)

    def initialize_candles(self):
        # Optional candles cannot make the shared provider globally unready:
        # this controller applies the explicit static/wait decision itself.
        if self.config.spread_policy.volatility.enabled:
            self.market_data_provider.acquire_candle_feed(self._spread_candle_config(), self)

    def spread_quote_valid(self, side, price, amount, *, level_id=None, retaining=False, resting=False):
        return self._spread_denial(side, price, amount, level_id=level_id, retaining=retaining, resting=resting) is None

    def _spread_denial(self, side, price, amount, *, level_id, retaining, resting):
        if not self.config.spread_policy.enabled:
            return None
        if not self.processed_data.get("ready") and not (
                retaining and (self.processed_data.get("inventory_wait") or self.processed_data.get("depth_wait"))):
            return 'not_ready'
        now = self.market_data_provider.time()
        if self._spread_policy.multiplier(now) is None and self.config.spread_policy.volatility.on_unavailable == "wait":
            return 'candles_unavailable'
        reference = self.processed_data["reference_price"]
        spreads = self._effective_spreads[0 if side == TradeType.BUY else 1]
        actual = (reference - price if side == TradeType.BUY else price - reference) / reference
        connector = self.market_data_provider.get_connector_with_fallback(self.config.connector_name)
        if self._spread_policy.defense is not None:
            if level_id not in self.get_not_active_levels_ids([]) or self.get_trade_type_from_level_id(level_id) != side:
                return 'defense_level'
            index = int(self.get_level_from_level_id(level_id))
            target_price, target_amount = self.get_price_and_amount(level_id)
            if actual < spreads[index] or amount * price > target_price * target_amount:
                return 'defense_limit'
        floor = min(spreads)
        if (resting and self._spread_policy.defense is None and self.config.spread_policy.fee_floor
                and self._effective_spreads is self._spread_policy.effective):
            floor = self._spread_policy.resting_floors[side]
        if actual < floor:
            return 'spread_floor'
        if not self._spread_policy.quote_valid(connector, self.config.trading_pair, side, price, amount, reference):
            return 'fee_floor'
        return None

    def bind_volatility_defense(self, *, paused, checkpoint):
        self._volatility_saved_pause = paused
        self._volatility_checkpoint = checkpoint
        if paused:
            self._spread_policy.defense.state = 'paused'
        else:
            # A cold controller/profile cannot jump past reduced recovery.
            # It may quote conservatively while fresh low-volatility samples
            # qualify normal size; no extra persistent state is needed.
            self._spread_policy.defense.state = 'reduced'
        self._spread_policy.defense.reset_recovery()

    @trace_runtime('controller.policy')
    async def sync_volatility_checkpoint(self):
        if self._spread_policy.defense is None:
            return True
        paused = self._spread_policy.defense.state == 'paused'
        if self._volatility_saved_pause is None or self._volatility_checkpoint is None:
            return False
        if self._volatility_saved_pause == paused:
            return True
        self._control_wait_until = time.monotonic() + self.VOLATILITY_CHECKPOINT_TIMEOUT
        try:
            if not await self._volatility_checkpoint(paused):
                return False
        except Exception:
            self.logger().error('MM volatility checkpoint failed controller=%s', self.config.id,
                                extra={'event': 'mm_volatility_checkpoint_failed', 'scope': self.config.id})
            raise
        finally:
            self._control_wait_until = None
        self._volatility_saved_pause = paused
        return True

    def _spread_status(self, *, reason=None, sample=False):
        now = self.market_data_provider.time()
        result = self._spread_policy.status(now)
        defense = self._spread_policy.defense
        if defense is None:
            return result
        pending = self._volatility_saved_pause is None or self._volatility_saved_pause != (defense.state == 'paused')
        state = defense.state
        if state != 'paused':
            if pending:
                state, reason = 'checkpoint_pending', 'volatility_checkpoint_pending'
            elif reason is not None:
                state = 'waiting'
            elif self._spread_policy.multiplier(now) is None:
                state, reason = ('static_fallback' if self.config.spread_policy.volatility.on_unavailable == 'static' else 'waiting'), 'candles_unavailable'
        else:
            reason = 'volatility_paused'
        labels = dict(normal='Normal order sizing', reduced='Trading with smaller orders',
                      paused='Waiting for volatility to settle', waiting='Waiting for market data',
                      static_fallback='Trading with smaller orders using fallback spreads',
                      checkpoint_pending='Waiting for recovery state confirmation')
        factor = self._spread_policy.size_factor(now) if state in ('normal', 'reduced', 'static_fallback') else Decimal('0')
        value = dict(state=state, reason_code=reason, label=labels[state],
                     next_action=('Monitor working orders and inventory.' if state in ('normal', 'reduced', 'static_fallback') else
                                  'Wait for fresh market data to pass recovery checks. Do not restart to bypass this wait.'),
                     automatic_recovery_expected=state != 'normal' and self._control_error is None,
                     size_factor=factor, effective_allocation_quote=self._quote_budget() if factor else Decimal('0'),
                     evaluated_at=now, recovery_samples=defense.good_samples,
                     recovery_elapsed_seconds=max(0, time.monotonic() - defense.good_since) if defense.good_since is not None else 0,
                     paused_latch_persisted=self._volatility_saved_pause,
                     cancellation_pending=any(executor.id in self._stops_requested or getattr(executor, 'status', None) == RunnableStatus.SHUTTING_DOWN
                                              for executor in self.executors_info))
        result['defense'] = value
        signature = (state, reason)
        if sample and signature != self._last_defense_log:
            log = self.logger().info if state == 'normal' else self.logger().warning
            log('MM volatility defense controller=%s state=%s reason=%s', self.config.id, state, reason or '-',
                extra={'event': 'mm_volatility_defense_changed', 'scope': self.config.id, 'reason_code': reason or state})
            self.logger().debug('MM volatility sizing controller=%s natr=%s factor=%s', self.config.id, result['raw_natr'], factor)
            self._last_defense_log = signature
        return result

    def restore_bootstrap_episode(self, episode):
        if self._bootstrap is not None:
            self._bootstrap.restore(episode or dict(started_at=None, expires_at=None, market_qualified=False),
                                    bound=episode is not None)

    def quote_price_valid(self, price, *, bootstrap=None):
        if not price.is_finite() or not self.config.min_price <= price <= self.config.max_price:
            return False
        bootstrap = self._bootstrap is not None and not self._bootstrap.market_qualified if bootstrap is None else bootstrap
        if bootstrap:
            if not self._bootstrap.lower_price <= price <= self._bootstrap.upper_price:
                return False
            limits = self.config.sideways_range
            if limits is not None and not limits.lower_price <= price <= limits.upper_price:
                return False
        return True

    def check_maker_crossing(self, price, side):
        if self._bootstrap is None:
            return
        book = self.market_data_provider.get_order_book(self.config.connector_name, self.config.trading_pair)
        opposite = book.ask_entries() if side == TradeType.BUY else book.bid_entries()
        first = next(iter(opposite), None)
        if first is not None:
            best = Decimal(str(first.price))
            if not best.is_finite() or (price >= best if side == TradeType.BUY else price <= best):
                raise ValueError("bootstrap_quote_crossing")

    def _observe_reference_deviation(self, status, reference, now):
        # Report one interval through hysteresis, even when depth drops out
        # or a fresh pre-send check sees the excursion before a control tick.
        if self._deviation_started is None:
            if status['reason_code'] != 'reference_deviation':
                return
            self._deviation_started = now
            reason, duration = 'reference_deviation', None
        elif status['ready']:
            reason, duration = 'guard_recovered', int((now - self._deviation_started) * 1000)
            self._deviation_started = None
        else:
            return
        policy = self.config.quote_guards
        self.logger().info('Reference guard pair=%s scenario=%s reason=%s',
                           self.config.trading_pair, self.config.scenario, reason, extra=dict(
                               event='mm_reference_deviation', reason_code=reason, scope=self.config.connector_name,
                               reference_price=str(reference), market_mid=str(status['market_mid']),
                               deviation_bps=str(status['deviation_bps']), max_deviation_bps=str(policy.max_deviation_bps),
                               resume_deviation_bps=str(policy.resume_deviation_bps), duration_ms=duration))

    def _evaluate_guard(self, observation, reference, sample):
        if self._bootstrap is None:
            guard = self._quote_guard
            was_ready = not guard.blocked
            now = time.monotonic()
            status = guard.evaluate(observation, reference, now, sample=sample)
            self._observe_reference_deviation(status, reference, now)
            if was_ready and guard.recovering_own_depth:
                # Brief public/private stream skew needs newer books, not the
                # normal control interval. Do not extend this window on misses.
                self._own_depth_recheck_until = now + self.OWN_DEPTH_RECHECK_WINDOW
                tie = observation.depth_recheck
                if (tie and self._session_admitted and self.config.runtime_config_managed
                        and self.config.connector_name == 'okx' and self._life_anchor is not None):
                    age_ns = int(abs(observation.observed_at - observation.book_at) * 1e9)
                    self._depth_hold = _DepthHold(tie.side, tie.price, time.monotonic_ns() + self.OWN_DEPTH_HOLD_NS - age_ns)
            if not guard.recovering_own_depth:
                self._depth_hold = None
            if not sample and was_ready and guard.blocked and self._executor_progress is not None:
                self._executor_progress.set()
            if not was_ready and not guard.blocked and not self._session_admitted and self.quote_guard_recovered is not None:
                self.quote_guard_recovered.set()
            return status
        return self._bootstrap.evaluate(observation, reference, time.monotonic(), sample=sample,
                                        reference_model=bool(self.config.references),
                                        configured_anchor=self._life_anchor == self.config.initial_anchor)

    def _depth_recheck_allowed(self, observation, reference):
        """A single fixed deadline covers the mismatch and both recovery samples."""
        hold = self._depth_hold
        if hold is None or not self._quote_guard.recovering_own_depth:
            return False
        tie = observation.depth_recheck
        if (time.monotonic_ns() >= hold.deadline_ns or self._spread_policy.defense is not None
                or observation.book_at is None or abs(observation.observed_at - observation.book_at) * 1e9 >= self.OWN_DEPTH_HOLD_NS
                or (tie and (tie.side, tie.price) != (hold.side, hold.price))):
            return False
        midpoint = tie.midpoint if tie else observation.market_mid
        reason, _, inner = self._quote_guard.price_check(midpoint, reference)
        return not reason and inner and self.quote_price_valid(midpoint)

    def _quote_market_observation(self):
        cfg = self.config
        provider = self.market_data_provider
        connector = provider.get_connector_with_fallback(cfg.connector_name)
        if cfg.trading_pair not in connector.trading_rules:
            raise ValueError("reference_pair_unavailable")
        book = provider.get_order_book(cfg.connector_name, cfg.trading_pair)
        sample = self._profile_guard_sample
        if sample is not None and (sample.connector is not connector or sample.book is not book):
            # Prepared recovery samples belong to one feed instance.
            self._quote_guard.invalidate()
            self._profile_guard_sample = None
        observation = observe_market(connector, book, cfg.trading_pair, now=provider.time(),
                                     max_age_seconds=cfg.max_data_age_seconds, max_levels=cfg.quote_guards.max_book_levels,
                                     max_orders=cfg.quote_guards.max_own_orders)
        return connector, book, observation

    def sample_profile_guard(self) -> Optional[ProfileGuardSample]:
        """Sample strict public readiness while the old strategy owns the account."""
        if not self.config.quote_guards.enabled or self._bootstrap is not None or self._life_anchor is not None:
            return None
        cfg = self.config
        try:
            connector, book, observation = self._quote_market_observation()
            for ref in cfg.references:
                self._fresh_price(cfg.reference_connector, ref.pair)
            mid = observation.market_mid
            if mid is None or not cfg.min_price <= mid <= cfg.max_price:
                raise ValueError("Unavailable market price for profile guard")
        except (ValueError, TypeError, ArithmeticError, AttributeError, LookupError, OSError):
            self._quote_guard.invalidate()
            self._profile_guard_sample = None
            return None
        now = time.monotonic()
        # Startup without anchors evaluates the outside midpoint as its reference.
        status = self._quote_guard.evaluate(observation, mid, now, sample=True)
        self._profile_guard_sample = (ProfileGuardSample(now, connector, book, status["ready"])
                                      if self._quote_guard.good_since is not None else None)
        return self._profile_guard_sample

    def use_profile_guard(self, preview, witness: Optional[ProfileGuardSample]) -> str:
        if witness is None or witness is not preview._profile_guard_sample:
            return "guard_sample_unavailable"
        if self.config != preview.config or self._life_anchor is not None or self._bootstrap is not None:
            return "guard_profile_changed"
        if not witness.is_fresh(self.config.max_data_age_seconds):
            return "guard_sample_stale"
        cold_guard, cold_sample = self._quote_guard, self._profile_guard_sample
        # The live guard still checks the remaining recovery delay and fresh samples.
        self._quote_guard = copy(preview._quote_guard)
        self._profile_guard_sample = witness
        current = self.sample_profile_guard()
        if current is not None and current.connector is witness.connector and current.book is witness.book:
            return "guard_ready" if current.ready else "guard_recovering"
        self._quote_guard, self._profile_guard_sample = cold_guard, cold_sample
        return "guard_feed_changed" if current is not None else "guard_recheck_failed"

    def admit_session(self, session_id, generation):
        if (session_id, generation) != (self.config.mm_session_id, self.config.mm_generation):
            raise ValueError("Session admission identity changed")
        resumed = not self._session_admitted
        self._session_admitted = True
        self._session_admission_reason = None
        if resumed:
            self.resume_entry_account_progress()
            if self._executor_progress is not None and self.executors_update_event.is_set():
                self._executor_progress.set()

    def defer_entry_account_progress(self, event):
        # Keep only the wakeup. Account values and fill evidence can change
        # while a report is pending or the session has lost admission.
        self._deferred_account_event = event

    def resume_entry_account_progress(self):
        if self._session_admitted and self._deferred_account_event is not None:
            event, self._deferred_account_event = self._deferred_account_event, None
            event.set()

    @property
    def session_admitted(self):
        return self._session_admitted

    def revoke_session(self, reason=None):
        self._depth_hold = None
        self._spot_fill_priority.clear()
        self._session_admitted = False
        self._session_admission_reason = reason

    def prefetch_spot_fill(self, executor, fill):
        """Request a signed read only if this completed entry still needs one."""
        cfg = self.config
        if (self._session_admitted and not self._control_error and not cfg.manual_kill_switch
                and cfg.connector_name == 'okx' and cfg.trading_pair == executor.config.trading_pair
                and fill.valid_time() and fill.received_ns > 0):
            connector = self.market_data_provider.get_connector_with_fallback('okx')
            fill.prefetch_spot(connector, cfg.trading_pair, executor.config.side, self.market_data_provider.time(),
                               cfg.max_data_age_seconds, getattr(self.market_data_provider, 'connectors', None))

    def notify_spot_outflow_ready(self, trading_pair):
        if (self._executor_progress is not None and self._session_admitted
                and self.config.connector_name == "okx" and self.config.trading_pair == trading_pair
                and self.executors_update_event.is_set()):
            # Reevaluate the current report without manufacturing executor readiness.
            self._executor_progress.set()

    def prepare_session_anchors(self, source_anchors=None):
        """Prepare a copied basket; the host persists all markets before admission."""
        self._life_anchor = None
        self._source_anchors = dict(source_anchors or {})
        self.update_reference()
        if not (self.processed_data.get("ready") or (self.processed_data.get("quote_guard") or {}).get("can_admit")):
            return None
        return dict(self._source_anchors)

    def reference_state(self):
        if self._life_anchor is None:
            raise ValueError("Reference anchors are not ready")
        return {"life": str(self._life_anchor), "sources": {pair: str(price) for pair, price in self._source_anchors.items()}}

    def update_config(self, new_config):
        if not self.config.runtime_config_managed:
            # Preserve the upstream loader/update path while validating the combined settings.
            previous = self.config
            super().update_config(new_config)
            try:
                self.config = LifeMMConfig.model_validate(self.config.model_dump())
            except ValueError:
                self.config = previous
                raise
            if (self.config.quote_guards, self.config.sideways_range, self.config.max_data_age_seconds) != (
                    previous.quote_guards, previous.sideways_range, previous.max_data_age_seconds):
                self._deviation_started = None
                self._quote_guard = QuoteGuard(self.config.quote_guards, self.config.sideways_range,
                                               max_gap_seconds=self.config.max_data_age_seconds)

    def _fresh_price(self, connector_name, pair, initial_anchor=None):
        connector = self.market_data_provider.get_connector_with_fallback(connector_name)
        if pair not in connector.trading_rules:
            raise ValueError(f"reference_pair_unavailable:{connector_name}:{pair}")
        book = self.market_data_provider.get_order_book(connector_name, pair)
        updated_at = max(book.snapshot_uid, book.last_diff_uid)
        # These existing OKX data sources use seconds (spot) and milliseconds (SWAP) as book IDs.
        if connector_name == "okx_perpetual":
            updated_at /= 1000
        age = self.market_data_provider.time() - updated_at
        if updated_at <= 0 or age < -1 or age > float(self.config.max_data_age_seconds):
            raise ValueError(f"stale_reference:{connector_name}:{pair}")
        try:
            bid = Decimal(str(self.market_data_provider.get_price_by_type(connector_name, pair, PriceType.BestBid)))
            ask = Decimal(str(self.market_data_provider.get_price_by_type(connector_name, pair, PriceType.BestAsk)))
        except EnvironmentError:
            bid, ask = Decimal("NaN"), Decimal("NaN")
        if not bid.is_finite() or not ask.is_finite() or not 0 < bid <= ask:
            if initial_anchor is not None:
                # Read both sides before deciding: an empty side must not hide
                # a failure reading the other side. No complete book/DataFrames.
                bid = next(iter(book.bid_entries()), None)
                ask = next(iter(book.ask_entries()), None)
                if bid is None or ask is None:
                    return initial_anchor
            raise ValueError(f"invalid_book:{connector_name}:{pair}")
        return (bid + ask) / 2

    def _inventory_valuation_price(self, guard_status):
        if guard_status is not None:
            bootstrap = guard_status.get("bootstrap")
            if not guard_status["ready"] or (bootstrap and not bootstrap["market_qualified"]):
                raise ValueError("Inventory skew requires a qualified outside price")
            return guard_status["market_mid"]
        # Reuse bounded known-order filtering even if the price guard is off.
        # Neither own quotes nor a model/session/initial anchor value inventory.
        connector = self.market_data_provider.get_connector_with_fallback(self.config.connector_name)
        book = self.market_data_provider.get_order_book(self.config.connector_name, self.config.trading_pair)
        value = observe_market(connector, book, self.config.trading_pair, now=self.market_data_provider.time(),
                               max_age_seconds=self.config.max_data_age_seconds,
                               max_levels=self.config.quote_guards.max_book_levels,
                               max_orders=self.config.quote_guards.max_own_orders)
        if value.market_mid is None:
            raise ValueError("Inventory valuation requires outside two-sided depth")
        return value.market_mid

    def _update_inventory_skew(self, guard_status):
        if not self.config.inventory_skew.enabled:
            return
        connector = self.market_data_provider.get_connector_with_fallback(self.config.connector_name)
        base_asset = self.config.trading_pair.split("-")[0]
        now = self.market_data_provider.time()
        cash = inventory_cash(connector, (base_asset, "USDT"), now, connectors=self.market_data_provider.connectors)
        self._inventory_status = dict(state="neutral", reason_code="inventory_skew_unavailable",
                                      scope="account_cash", base_pct=None, valuation_price=None, cash_quote=None, base_cash=None,
                                      range_mode="portfolio_pct" if self.config.inventory_skew.inventory_range_pct is not None else "order_size",
                                      target_base_pct=self.config.inventory_skew.target_base_pct, inventory_range_pct=None,
                                      buy_multiplier=Decimal("1"), sell_multiplier=Decimal("1"), budget_scale=Decimal("1"),
                                      balance_observed_at=None, evaluated_at=now)
        try:
            if cash is None:
                raise ValueError("Inventory cash observations are unavailable")
            (base, quote), observed_at = cash
            price = self._inventory_valuation_price(guard_status)
            levels = [(level, self.get_trade_type_from_level_id(level), *self._baseline_price_and_amount(level))
                      for level in self.get_not_active_levels_ids([])]
            portfolio_value = base * price + quote
            if self.config.inventory_skew.inventory_range_pct is not None:
                base_range = portfolio_value * self.config.inventory_skew.inventory_range_pct / price
            else:
                base_range = sum((amount for _, _, _, amount in levels), Decimal("0")) * self.config.inventory_skew.inventory_range_multiplier
            buy, sell = inventory_skew_ratios(base, quote, price, self.config.inventory_skew.target_base_pct, base_range)
            # Reuse the same ladder and allocation inputs as the scale calculation.
            totals = {TradeType.BUY: Decimal(0), TradeType.SELL: Decimal(0)}
            proposed = Decimal(0)
            for _, side, p, amount in levels:
                notional = p * amount * (buy if side == TradeType.BUY else sell)
                totals[side] += notional
                proposed += notional
            with localcontext() as context:
                context.rounding = ROUND_DOWN
                scale = min(Decimal("1"), self._quote_budget() / proposed) if proposed > 0 else Decimal("1")
            self._skew_budgets = {side: total * scale for side, total in totals.items()}
            self._inventory_factors = (buy, sell, scale)
            self._inventory_status.update(state="active", reason_code=None, base_pct=base * price / portfolio_value,
                                          inventory_range_pct=min(base_range * price / portfolio_value, Decimal('.5')),
                                          valuation_price=price, cash_quote=quote, base_cash=base, buy_multiplier=buy, sell_multiplier=sell,
                                          budget_scale=scale, balance_observed_at=observed_at)
            if self._inside_sell_band():
                self._inventory_floor = self._minimum_spot_plan(connector, levels)
        except Exception:
            # This optional enhancement never restarts the controller or weakens
            # the ordinary balance, exposure, price or owner/send checks.
            pass
        self.processed_data["inventory_skew"] = self._inventory_status

    def _inside_sell_band(self):
        status = self._inventory_status or {}
        return (status.get('state') == 'active' and status.get('range_mode') == 'portfolio_pct'
                and status['base_pct'] > status['target_base_pct'] - status['inventory_range_pct'])

    @staticmethod
    def _minimum_quantity(rule, price):
        lot = rule.min_base_amount_increment
        with localcontext() as context:
            context.rounding = ROUND_CEILING
            return max(Decimal(1), rule.min_order_size / lot,
                       rule.min_notional_size / (price * lot)).to_integral_value() * lot

    def _minimum_spot_plan(self, connector, levels):
        """Consolidate the smaller side only if every individual level is below the venue minimum."""
        buy, sell, scale = self._inventory_factors
        if 0 < sell < buy:
            side, factor = TradeType.SELL, sell
        elif (0 < buy < sell and self.config.connector_name == 'okx' and self.config.runtime_config_managed
              and self.config.mm_session_id and self._spread_policy.defense is None):
            side, factor = TradeType.BUY, buy
        else:
            return None
        if self._bootstrap is not None and not self._bootstrap.market_qualified:
            return None
        pair = self.config.trading_pair
        try:
            rule = connector.trading_rules[pair]
            planned = [(level, price, amount) for level, direction, price, amount in levels
                       if direction == side and amount > 0]
            if not planned or not rule.min_base_amount_increment.is_finite() or rule.min_base_amount_increment <= 0:
                return None
            budget = Decimal(0)
            for _, price, amount in planned:
                raw_amount = amount * factor * scale
                rounded_price, _, quantity = self._rounded_open_entry(connector, side, price, raw_amount)
                if self._meets_order_minimum(rule, rounded_price, quantity):
                    return None
                budget += price * raw_amount
            choose = min if side == TradeType.SELL else max
            level, price, unskewed_amount = choose(planned, key=lambda row: row[1])
            unskewed_quote = price * unskewed_amount
            passive_price = self._passive_entry_price(side, price)
            price = self._rounded_entry_price(connector, side, passive_price, round_sell_up=True)
            if ((price < passive_price if side == TradeType.SELL else price > passive_price)
                    or price <= 0 or not self.quote_price_valid(price)):
                return None
            quantity = self._minimum_quantity(rule, price)
            if (quantity > rule.max_order_size or connector.quantize_order_amount(pair, quantity) != quantity
                    or not self._meets_order_minimum(rule, price, quantity)):
                return None
            cost = price * quantity
            if cost > unskewed_quote:
                return None
            if side == TradeType.BUY:
                # Never move SELL allocation into new spot outflow.
                return _InventoryFloor(side, level, price, quantity, buy_budget=budget) if cost <= budget else None
            planned_buys = [(price, amount * buy * scale) for _, side, price, amount in levels if side == TradeType.BUY]
            buy_budget = sum((price * amount for price, amount in planned_buys), Decimal(0))
            extra = max(Decimal(0), cost - budget)
            if extra >= buy_budget:
                return None
            with localcontext() as context:
                context.rounding = ROUND_DOWN
                buy_scale = (buy_budget - extra) / buy_budget
            if extra:
                # Do not transfer a deficit only to leave BUY below the venue minimum.
                for buy_price, buy_amount in planned_buys:
                    bid, raw, rounded = self._rounded_open_entry(connector, TradeType.BUY, buy_price, buy_amount * buy_scale)
                    if rounded <= raw and self._meets_order_minimum(rule, bid, rounded):
                        break
                else:
                    return None
            return _InventoryFloor(side, level, price, quantity, buy_scale)
        except (ArithmeticError, AttributeError, EnvironmentError, KeyError, TypeError, ValueError):
            return None

    def _quote_budget(self):
        base = (self.config.quote_guards.bootstrap.max_quote
                if self._bootstrap is not None and not self._bootstrap.market_qualified else self.config.total_amount_quote)
        return base * self._spread_policy.size_factor(self.market_data_provider.time())

    def _check_quote_ladder(self, reference, spread_multiplier, arithmetic):
        cfg = self.config
        bootstrapping = self._bootstrap is not None and not self._bootstrap.market_qualified
        # Bootstrap also checks rounded prices against live opposing depth.
        inputs = None
        if not bootstrapping:
            spreads = tuple(map(tuple, self._effective_spreads)) if cfg.spread_policy.enabled else None
            factor = (self._spread_policy.size_factor(self.market_data_provider.time())
                      if self._spread_policy.defense is not None else None)
            inventory = self._inventory_status or {}
            inputs = (arithmetic, reference, spread_multiplier, cfg.min_price, cfg.max_price,
                      tuple(cfg.buy_spreads), tuple(cfg.sell_spreads), tuple(cfg.buy_amounts_pct),
                      tuple(cfg.sell_amounts_pct), cfg.total_amount_quote, spreads, factor, cfg.inventory_skew.enabled,
                      self._inventory_factors, self._inventory_floor, inventory.get('state'),
                      inventory.get('range_mode'), self._inside_sell_band())
            if inputs == self._validated_quote_ladder:
                return
        for level in self.get_not_active_levels_ids([]):
            price, _ = self.get_price_and_amount(level)
            if not self.quote_price_valid(price):
                raise ValueError("quote_out_of_bounds")
            if bootstrapping:
                connector = self.market_data_provider.get_connector_with_fallback(cfg.connector_name)
                price = connector.quantize_order_price(cfg.trading_pair, price)
                if not self.quote_price_valid(price):
                    raise ValueError("quote_out_of_bounds")
                self.check_maker_crossing(price, self.get_trade_type_from_level_id(level))
        self._validated_quote_ladder = inputs

    @trace_runtime('controller.reference')
    def update_reference(self, *, sample_guard=False, refresh_volatility=True):
        guard_status = None
        depth_wait = False
        self._inventory_factors = (Decimal("1"), Decimal("1"), Decimal("1"))
        self._skew_budgets = {}
        self._inventory_status = None
        self._inventory_floor = None
        spread_multiplier = self.processed_data.get("spread_multiplier", Decimal("1"))
        try:
            if not self._account_ready:
                raise ValueError("perpetual_account_not_confirmed")
            observation = None
            if self.config.quote_guards.enabled:
                _, _, observation = self._quote_market_observation()
                if (observation.market_mid is None and self._bootstrap is None
                        and not (observation.depth_recheck and self._life_anchor is not None)):
                    guard_status = self._evaluate_guard(observation, Decimal("1"), sample_guard)
                    raise ValueError("market_price_unavailable")
            life_price = (observation.market_mid if observation is not None else
                          self._fresh_price(self.config.connector_name, self.config.trading_pair, self.config.initial_anchor))
            sources = {ref.pair: self._fresh_price(self.config.reference_connector, ref.pair)
                       for ref in self.config.references}
            if self._bootstrap is not None and not self._bootstrap.market_qualified:
                life_price = self.config.initial_anchor
                if self._life_anchor is not None and self._life_anchor != life_price:
                    raise ValueError("bootstrap_anchor_mismatch")
            life_anchor = self._life_anchor or life_price
            if life_anchor is None:
                raise ValueError("market_price_unavailable")
            source_anchors = self._source_anchors or sources
            # Freshness is checked above on every call. Memoize only arithmetic
            # on the observed prices and anchors, including Decimal settings.
            context = getcontext()
            arithmetic = (context.prec, context.rounding, context.Emin, context.Emax, context.clamp, tuple(context.traps.values()))
            basket = tuple((ref.weight, sources[ref.pair], source_anchors[ref.pair]) for ref in self.config.references)
            basis = (arithmetic, life_anchor, basket)
            if self._reference_calculation is None or self._reference_calculation[0] != basis:
                reference = life_anchor * (1 + sum(weight * (price / anchor - 1) for weight, price, anchor in basket))
                self._reference_calculation = basis, reference
            else:
                reference = self._reference_calculation[1]
            if not reference.is_finite() or not self.config.min_price <= reference <= self.config.max_price:
                raise ValueError("reference_out_of_bounds")
            if observation is not None:
                guard_status = self._evaluate_guard(observation, reference, sample_guard)
                if not guard_status["ready"] and not guard_status.get("can_admit"):
                    depth_wait = self._depth_recheck_allowed(observation, reference)
                    if not depth_wait:
                        raise ValueError(guard_status["reason_code"])
            self.processed_data = {"reference_price": reference, "spread_multiplier": spread_multiplier, "ready": False,
                                   "quote_guard": guard_status}
            if self.config.spread_policy.enabled:
                provider = self.market_data_provider
                cfg = self.config.spread_policy.volatility
                if cfg.defense is not None and self._volatility_saved_pause is None:
                    raise ValueError('volatility_checkpoint_pending')
                if sample_guard and cfg.enabled:
                    candle = self._spread_candle_config()
                    key = provider._generate_candle_feed_key(candle)
                    # Use existing feed only. Readiness/send checks never create/fetch a feed.
                    if refresh_volatility:
                        self._spread_policy.refresh(provider.candles_feeds.get(key), provider.time())
                    self._spread_policy.sample_defense(provider.time(), time.monotonic())
                if cfg.defense is not None:
                    if self._spread_policy.defense.state == 'paused':
                        raise ValueError('volatility_paused')
                    if self._volatility_saved_pause is not False:
                        raise ValueError('volatility_checkpoint_pending')
                connector = provider.get_connector_with_fallback(self.config.connector_name)
                buy, buy_quote = self.config.get_spreads_and_amounts_in_quote(TradeType.BUY)
                sell, sell_quote = self.config.get_spreads_and_amounts_in_quote(TradeType.SELL)
                if cfg.defense is not None:
                    scale = self._quote_budget() / self.config.total_amount_quote
                    buy_quote, sell_quote = ([value * scale for value in allocations] for allocations in (buy_quote, sell_quote))
                self._effective_spreads = self._spread_policy.compose(
                    connector, self.config.trading_pair, reference, buy, sell, buy_quote, sell_quote, now=provider.time())
            inventory_wait = False
            if (self.config.connector_name == 'okx' and self.config.runtime_config_managed
                    and not self.config.inventory_skew.enabled):
                connector = self.market_data_provider.get_connector_with_fallback('okx')
                inventory_wait = receiving_asset(connector) is None and bool(okx_account_observations.pending_wallet_rechecks(
                    connector, self.config.trading_pair, for_retention=True))
            try:
                self._update_inventory_skew(guard_status)
            except ValueError as error:
                # Keep evaluating independent price guards for resting orders.
                # Defense also needs the skew-adjusted size to validate a quote.
                if (str(error) != 'account_balance_unavailable' or self.config.connector_name != 'okx'
                        or not self.config.runtime_config_managed or self._spread_policy.defense is not None
                        or (self._bootstrap is not None and not self._bootstrap.market_qualified)
                        or (guard_status is not None and not guard_status['ready'])):
                    raise
                inventory_wait = True
            self._check_quote_ladder(reference, spread_multiplier, arithmetic)
            if depth_wait:
                # No admission, new anchors or inventory valuation from a
                # disputed midpoint. Only the retention verifier can use it.
                self.processed_data.update(depth_wait=True, reason=guard_status['reason_code'])
                return
            if inventory_wait:
                # Leave ready=False for every admission path, including queued entries.
                self.processed_data.update(inventory_wait=True, reason='account_balance_unavailable')
                if guard_status and guard_status.get('can_admit'):
                    self.processed_data['quote_guard'] = {**guard_status, 'can_admit': False}
                if self.config.spread_policy.enabled:
                    self.processed_data['spread_policy'] = self._spread_status(reason='account_balance_unavailable', sample=sample_guard)
                return
            # Capture the complete basket together; a missing member never saves partial anchors.
            self._life_anchor, self._source_anchors = life_anchor, dict(source_anchors)
            self._profile_guard_sample = None
            self.processed_data["ready"] = guard_status is None or guard_status["ready"]
            if not self.processed_data["ready"]:
                self.processed_data["reason"] = guard_status["reason_code"]
            if self.config.spread_policy.enabled:
                self.processed_data['spread_policy'] = self._spread_status(reason=self.processed_data.get('reason'), sample=sample_guard)
        except Exception as error:
            self._depth_hold = None
            reason = str(error).split(":", 1)[0]
            if self._spread_policy.defense is not None:
                if sample_guard and reason not in ('volatility_paused', 'volatility_checkpoint_pending'):
                    self._spread_policy.defense.reset_recovery()
                if guard_status is not None:
                    guard_status = {**guard_status, 'can_admit': False}
            if self.config.quote_guards.enabled and guard_status is None:
                guard_status = self._evaluate_guard(
                    MarketObservation(None, None, self.market_data_provider.time(), detail="required_data_unavailable"),
                    Decimal("1"), False)
                guard_status["reason_code"] = reason if reason in MM_READINESS_REASONS else "market_price_unavailable"
            self.processed_data = {"ready": False, "reason": str(error) if reason in MM_READINESS_REASONS else type(error).__name__,
                                   "spread_multiplier": spread_multiplier, "quote_guard": guard_status,
                                   "inventory_skew": self._inventory_status,
                                   "spread_policy": self._spread_status(reason=reason, sample=sample_guard) if self.config.spread_policy.enabled else None,
                                   "internal_error": not isinstance(error, (ValueError, ArithmeticError, OSError))}

    @trace_runtime('controller.indicator')
    async def _prepare_volatility_indicator(self, *, wait=False):
        try:
            self._natr_prepared = (await self._startup_once(prepare_natr) if wait else await prepare_natr(wait=False))
        except Exception:
            self._natr_prepared = False
        if not self._natr_prepared:
            # Preserve the declared static/wait fallback without retrying the
            # failed dependency synchronously on the event loop.
            self._spread_policy.refresh(None, self.market_data_provider.time())

    async def _prepare_cycle(self):
        if self.config.spread_policy.volatility.enabled and not self._natr_prepared:
            await self._prepare_volatility_indicator(wait=self._natr_prepared is None)

    def _refresh_cycle(self):
        self.update_reference(sample_guard=True, refresh_volatility=self._natr_prepared is True)

    async def update_processed_data(self):
        await self._prepare_cycle()
        self._refresh_cycle()

    @trace_runtime('controller.cycle')
    async def control_task(self):
        self._wallet_confirmations = ()
        if self._requote is not None:
            self._requote.wake_ns = None
        self._occupied_depth = None
        self._cancel_capacity_wake_ns = None
        self._quote_retention_deadline_ns = None
        if self._executor_progress is not None:
            self._executor_progress.clear()
            observe_spot_quote_controller(self.config, 'cycle')
        # Run freshness/cancellation even when the generic provider becomes unready.
        await self._prepare_cycle()
        actions = self._cycle_actions()
        if actions is not None:
            await self.send_actions(actions)
        # Let the executor consume cancellations while the transition is
        # persisted. A failed or pending write keeps admission closed.
        if self._spread_policy.defense is not None:
            previous = self._volatility_saved_pause
            if await self.sync_volatility_checkpoint() and previous != self._volatility_saved_pause:
                self.update_reference()

    @admission_snapshot()
    def _cycle_actions(self):
        """Value inventory and size proposals together, after preparation and before queue I/O."""
        self._refresh_cycle()
        report_ready = self.executors_update_event.is_set()
        unavailable = (self._control_error or not self._session_admitted or not self.market_data_provider.ready
                       or not self.processed_data["ready"])
        exposure_reason = None
        if not unavailable and not report_ready:
            _, exposure_reason = self._checked_exposure()
        if unavailable or (exposure_reason and not (self.reduction_enabled and self.reduction_ready())):
            if not unavailable or self.processed_data.get('inventory_wait') or self.processed_data.get('depth_wait'):
                actions = self._retention_actions(wait_for_account=not unavailable)
                if actions is not None:
                    return actions
            self._reset_quote_diagnostics()
            reason = self._quote_readiness_reason() or exposure_reason or 'readiness_unavailable'
            trace_reason = ('own_depth_recovering' if self._quote_guard.recovering_own_depth
                            and reason in ('market_price_unavailable', 'guard_recovering') else None)
            self._quote_reason(reason, trace_reason=trace_reason)
            return self.stop_quote_actions(wait_for_account=not unavailable, reason=reason)
        elif report_ready:
            return self.determine_executor_actions()
        else:
            observe_spot_quote_controller(self.config, 'wait', reason='executor_report_pending')
            return None

    async def _wait_for_control_tick(self):
        if self._executor_progress is None:
            return await super()._wait_for_control_tick()
        delay = self.update_interval
        if self._cancel_capacity_wake_ns is not None:
            delay = min(delay, max(0, (self._cancel_capacity_wake_ns - time.monotonic_ns()) / 1e9))
        if self._requote is not None and self._requote.wake_ns is not None:
            delay = min(delay, max(0, (self._requote.wake_ns - time.monotonic_ns()) / 1e9))
        guard = self._quote_guard
        if guard.recovering_own_depth and time.monotonic() < self._own_depth_recheck_until:
            delay = min(delay, self.OWN_DEPTH_RECHECK_INTERVAL)
            if self.config.connector_name == 'okx':
                try:
                    book = self.market_data_provider.get_order_book('okx', self.config.trading_pair)
                except (KeyError, ValueError):
                    book = None
                wake = getattr(type(book), 'wake_on_depth_after', None)
                if wake is not None:
                    # A wakeup earns no sample. Re-read the book, own orders and
                    # reference together on the next controller turn.
                    with wake(book, guard.own_depth_recovery_after, self._executor_progress):
                        return await self._wait_for_quote_progress(delay)
        elif self._bootstrap is None and guard.blocked and guard.good_since is not None:
            remaining = guard.good_since + float(guard.config.recovery_delay_seconds) - time.monotonic()
            if remaining <= 0 and guard.valid_samples >= 2:
                await asyncio.sleep(0)
                return
            if remaining > 0:
                delay = min(delay, remaining)
        if self._occupied_depth is not None:
            book, stamp = self._occupied_depth
            self._occupied_depth = None
            # Coalesce bursts without losing a full turn after the first
            # update. Wallet, executor and cancellation deadlines still win.
            now = time.monotonic()
            if now < self._next_depth_watch:
                return await self._wait_for_quote_progress(min(delay, self._next_depth_watch - now))
            self._next_depth_watch = now + self.OWN_DEPTH_RECHECK_INTERVAL
            with book.wake_on_depth_after(stamp, self._executor_progress):
                return await self._wait_for_quote_progress(delay)
        await self._wait_for_quote_progress(delay)

    async def _wait_for_quote_progress(self, delay):
        if self._quote_retention_deadline_ns is not None:
            delay = min(delay, max(0, (self._quote_retention_deadline_ns - time.monotonic_ns()) / 1e9))
        if self._wallet_confirmations:
            # A signed read may finish before the next executor publication.
            # Only wake the loop. The next cycle recomputes funds and guards.
            async with asyncio.TaskGroup() as group:
                wallet = group.create_task(okx_account_observations.wait_wallet_confirmations(self._wallet_confirmations))
                progress = group.create_task(self._executor_progress.wait())
                _, pending = await asyncio.wait((wallet, progress), timeout=delay, return_when=asyncio.FIRST_COMPLETED)
                for task in pending:
                    task.cancel()
            return
        wake = self._prefetch_spot_wallet()
        if wake is not None:
            delay = min(delay, wake)
        try:
            await asyncio.wait_for(self._executor_progress.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass  # Periodic freshness and cancellation checks still run without publications.

    def _prefetch_spot_wallet(self, *, create_queued=False):
        if (self._executor_progress is not None and self.config.connector_name == 'okx'
                and self._session_admitted and not self._control_error
                and not self.config.manual_kill_switch and not self.reduction_enabled and self.processed_data.get('ready')):
            markets = getattr(self.market_data_provider, 'connectors', None)
            if isinstance(markets, dict) and 'okx_perpetual' not in markets:
                connector = markets.get('okx')
                prefetch = getattr(type(connector), 'prefetch_quote_wallet', None)
                if prefetch is not None:
                    return prefetch(connector, self.config.trading_pair, create_queued=create_queued)

    @trace_runtime('controller.actions')
    async def send_actions(self, executor_actions):
        event = self.executors_update_event
        revision = event.revision if isinstance(event, _ExecutorUpdateEvent) else None
        await super().send_actions(executor_actions)
        # The generic sender consumes readiness after put(). A publication
        # arriving during a blocked handoff belongs to the next iteration.
        if revision is not None and event.revision != revision:
            event.set()
        if executor_actions and self.config.connector_name == 'okx':
            entries = [a.executor_config for a in executor_actions if isinstance(a, CreateExecutorAction)]
            if entries:
                now = time.monotonic_ns()
                for entry in entries:
                    self._spot_fill_priority.pop((entry.side, entry.level_id), None)
                if self._requote is not None and self._requote.rebuilding(now):
                    self._requote.queued_batch(entries, now)
                self._prefetch_spot_wallet(create_queued=True)

    def _remember_spot_fill(self, config):
        # Ordering hint only. Never skips a wallet wait, cooldown or risk check.
        if (self._session_admitted and self.config.connector_name == 'okx' and self.config.mm_session_id
                and getattr(config, 'connector_name', None) == 'okx'
                and getattr(config, 'mm_session_id', None) == self.config.mm_session_id
                and getattr(config, 'mm_generation', None) == self.config.mm_generation
                and getattr(config, 'controller_id', None) == self.config.id
                and getattr(config, 'trading_pair', None) == self.config.trading_pair
                and isinstance(getattr(config, 'side', None), TradeType)
                and isinstance(getattr(config, 'level_id', None), str)):
            expiry = time.monotonic_ns() + SpotRequotePacing.REPEAT_WINDOW_NS
            self._spot_fill_priority[config.side, config.level_id] = expiry

    def _prune_quote_stops(self, executors, extra=()):
        # A shutting-down executor is no longer actionable, but its native
        # create task can still be waiting at the final send gate.
        resident = {row.id for row in executors if row.is_active or row.status == RunnableStatus.SHUTTING_DOWN}
        resident.update(extra)
        self._stops_requested.intersection_update(resident)

    def _wallet_fill_handoffs(self, executors, selected):
        """Classify completed entries for pacing only. Never suppress a stop or release funds."""
        completed = set()
        try:
            candidates = {}
            resolve = self._spot_entries is not None and self.processed_data.get('retention_denial') == 'order_identity'
            orders = self.market_data_provider.get_connector_with_fallback('okx').in_flight_orders if resolve else None
            seen = set()
            for row in executors:
                if row.id not in selected:
                    continue
                entry = row.config
                if (entry.controller_id != self.config.id or entry.mm_session_id != self.config.mm_session_id
                        or entry.mm_generation != self.config.mm_generation or entry.trading_pair != self.config.trading_pair
                        or entry.connector_name != 'okx' or entry.id != row.id or entry.id in seen
                        or entry.side not in (TradeType.BUY, TradeType.SELL) or not isinstance(entry.level_id, str)):
                    return set()
                seen.add(row.id)
                if _filled_entry(row):
                    completed.add(row.id)
                elif orders is not None:
                    # The tracker can retire the filled order before the next
                    # executor report. Absence alone is never proof of a fill.
                    ids = row.custom_info.get('order_ids')
                    if isinstance(ids, list) and len(ids) == 1 and ids[0] and ids[0] not in orders:
                        candidates[row.id] = row
            if candidates:
                live = self._spot_entries(set(candidates))
                for key, row in candidates.items():
                    current = live[key]
                    if (current.id == key and current.config == row.config and _filled_entry(current)
                            and current.custom_info.get('order_ids') == row.custom_info['order_ids']):
                        completed.add(key)
        except Exception:
            # This optional lookup must never interrupt a safety withdrawal.
            return set()
        return completed

    def _wallet_replacement_levels(self, executors, handoffs, stopped):
        """Pace a mixed side normally unless every withdrawn peer is provably unfilled."""
        levels = {}
        peers = []
        for row in executors:
            if row.id in handoffs:
                levels.setdefault(row.config.side, set()).add(row.config.level_id)
            elif row.id in stopped:
                peers.append(row)
        if peers:
            connector = None
            seen = set()
            for row in peers:
                side = row.config.side
                if side not in levels:
                    continue
                if connector is None:
                    connector = self.market_data_provider.get_connector_with_fallback('okx')
                ids = row.custom_info.get('order_ids')
                order, _ = self._match_entry(connector, row.config, ids, include_pending=False)
                if (order is None or ids != [order.client_order_id] or order.client_order_id in seen
                        or row.config.level_id in levels[side] or order.current_state != OrderState.OPEN
                        or order.order_type != OrderType.LIMIT_MAKER or order.executed_amount_base
                        or order.order_fills or row.is_trading or row.filled_amount_quote):
                    del levels[side]
                else:
                    seen.add(order.client_order_id)
        return {(side, level) for side, entries in levels.items() for level in entries}

    def stop_quote_actions(self, *, wait_for_account=False, retention=None, reason=None):
        executors = retention.executors if retention is not None else self.executors_info
        if (retention is None and self._spot_entries is not None and self.config.connector_name == 'okx'
                and self.config.runtime_config_managed and self.config.mm_session_id):
            # A full withdrawal can precede publication of the same first
            # attempt the retention verifier just saw. Re-read ownership now.
            try:
                connector = self.market_data_provider.connectors['okx']
                extra = self._unpublished_spot_entries(connector, executors, withdrawing=True)
                if extra:
                    executors = (*executors, *extra)
            except Exception:
                # An inconclusive lookup cannot veto stops for published rows.
                pass
        active = {executor.id for executor in executors if executor.is_active}
        if self.reduction_enabled:
            try:
                active.update(row.config.id for row in self._reduction_runtime().executors
                              if row.status in (RunnableStatus.NOT_STARTED, RunnableStatus.RUNNING))
            except (ValueError, ArithmeticError, TypeError, AttributeError):
                pass
        self._prune_quote_stops(executors, active)
        if retention is not None:
            active.difference_update(retention.keep)
        waiting = set()
        if wait_for_account:
            # A completed entry has no resting quote to withdraw. Keep its
            # reservation until the normal account-confirmed handoff.
            waiting = {e.id for e in executors if e.id in active and _filled_entry(e)}
            active.difference_update(waiting)
        actions = [StopExecutorAction(controller_id=self.config.id, executor_id=executor_id, keep_position=True)
                   for executor_id in active - self._stops_requested]
        self._stops_requested.update(active)
        if not self._session_admitted:
            reason = self._session_admission_reason or 'session_not_admitted'
        stages = retention.stages if retention is not None else None
        handoff_count = None
        wallet_timing = None
        if (actions and reason == 'account_balance_unavailable' and self._executor_progress is not None
                and self.config.connector_name == 'okx'):
            markets = getattr(self.market_data_provider, 'connectors', None)
            evidence = getattr(markets.get('okx'), 'wallet_evidence', None) if isinstance(markets, dict) else None
            if isinstance(evidence, okx_account_observations.WalletEvidence):
                wallet_timing = evidence.wait_fields(time.monotonic_ns())
                wallet_timing.update(wallet_book_cause=evidence.book_cause,
                                     wallet_cover_denial=self.processed_data.get('wallet_cover_denial'))
            if retention is not None and retention.retained_sell_peers:
                wallet_timing = dict(wallet_timing or {}, wallet_retained_sell_peers=retention.retained_sell_peers)
            stopped = {action.executor_id for action in actions}
            # A completed entry may have started shutdown before the wallet
            # withdrawal. Its level is still occupied until checkpoint publication.
            retiring = {e.id for e in executors if e.status == RunnableStatus.SHUTTING_DOWN and _filled_entry(e)}
            handoffs = self._wallet_fill_handoffs(executors, stopped | waiting | retiring)
            if stages:
                handoffs.update(key for key in stopped if stages.get(key) == 'fill_handoff')
            if stopped_handoffs := handoffs & stopped:
                stopped.difference_update(stopped_handoffs)
                stages = {**(stages or {}), **dict.fromkeys(stopped_handoffs, 'fill_handoff')}
            # A wallet check can expire a whole side outside ordinary
            # rolling refresh. Only pace the rebuild, never the withdrawal.
            if retention is not None and sum(retention.withdrawals.get(key) == 'quote_refresh'
                                             for key in stopped) >= MAX_READY_SENDS:
                self._spot_depth_limit = MAX_READY_SENDS
            now = time.monotonic_ns()
            for row in executors:
                if row.id in handoffs:
                    self._remember_spot_fill(row.config)
                if row.id in stopped and (retention is None or retention.withdrawals.get(row.id) in (
                        'pending_create', 'quote_balance_unverified', 'base_balance_unverified')):
                    if self._requote is None:
                        self._requote = SpotRequotePacing()
                    self._requote.withdrawn(row.config, now)
            if handoffs and self._requote is not None and self._requote.rebuilding(now):
                try:
                    levels = self._wallet_replacement_levels(executors, handoffs, stopped)
                except Exception:
                    # Never interrupt a stop if optional pacing evidence is unavailable.
                    levels = set()
                self._requote.filled_levels(levels)
                handoff_count = len(levels)
        guard = self.processed_data.get('quote_guard') if reason == 'market_price_unavailable' else None
        detail = guard.get('detail') if isinstance(guard, dict) else None
        observe_spot_withdrawals(
            self.config, executors, actions, reason, wallet_timing=wallet_timing,
            market_detail=detail if isinstance(detail, str) and detail in MARKET_OBSERVATION_FAILURES else None,
            withdrawals=retention.withdrawals if retention is not None else None,
            stages=stages, wallet_handoff_levels=handoff_count,
            policy_reasons=retention.policy_reasons if retention is not None else None,
            retention_denial=self.processed_data.get('retention_denial') if reason == 'account_balance_unavailable' else None,
            retention_detail=self.processed_data.get('retention_detail') if reason == 'account_balance_unavailable' else None,
            retention_executor=self.processed_data.get('retention_executor') if reason == 'account_balance_unavailable' else None,
            wallet_wait_ms=self.processed_data.get('wallet_wait_ms') if reason == 'account_balance_unavailable' else None,
            wallet_last_frame_age_ms=self.processed_data.get('wallet_last_frame_age_ms') if reason == 'account_balance_unavailable' else None,
            wallet_fault_cause=self.processed_data.get('wallet_fault_cause') if reason == 'account_balance_unavailable' else None)
        return actions

    @trace_runtime('controller.proposals')
    @admission_snapshot()
    def determine_executor_actions(self):
        if self.reduction_enabled:
            if self._control_error or not self._session_admitted or not self.processed_data.get('ready') or not self.market_data_provider.ready:
                return self.stop_quote_actions()
            try:
                state = self._reduction_runtime()
                view = self._reduction_view(state)
                safety = self._reduction_refresh_actions(state, view)
                if safety:
                    return safety
                refresh = self._completed_entry_actions() + self._defense_refresh_actions()
                return refresh or (self._create_reduction_actions(state, view) + self.stop_actions_proposal())
            except (ValueError, ArithmeticError, AttributeError, TypeError) as error:
                self._reset_quote_diagnostics()
                self._quote_reason(str(error) if str(error).startswith('reduction_') else 'reduction_basis_unavailable')
                return self.stop_quote_actions(wait_for_account=isinstance(error, PositionEvidenceUnavailable))
        exposure, denial = None, 'readiness_unavailable'
        if self._session_admitted and self.processed_data.get("ready"):
            exposure, denial = self._checked_exposure()
        if denial:
            basis_unavailable = exposure is None and denial != 'readiness_unavailable'
            if basis_unavailable or self.processed_data.get('inventory_wait') or self.processed_data.get('depth_wait'):
                actions = self._retention_actions(wait_for_account=basis_unavailable)
                if actions is not None:
                    return actions
            self._reset_quote_diagnostics()
            reason = self._quote_readiness_reason() or denial
            self._quote_reason(reason)
            return self.stop_quote_actions(wait_for_account=basis_unavailable, reason=reason)
        completed = self._completed_entry_actions()
        refresh = completed + self._defense_refresh_actions()
        if refresh or (self._spread_policy.defense is not None and self._stops_requested):
            if completed:
                reason = 'entry_handoff_priority'
            elif refresh:
                reason = 'defense_refresh_priority'
            else:
                reason = 'defense_retirement_pending'
            observe_spot_quote_controller(self.config, 'wait', reason=reason)
            return refresh
        # Preserve the upstream create-then-stop ordering. Pass a local snapshot
        # only along this synchronous proposal call; public/send gates stay fresh
        # and no snapshot survives the queue await in control_task.
        creates = self._create_actions_proposal(exposure)
        return creates + self.stop_actions_proposal(creates=creates)

    def _completed_entry_actions(self):
        # A fully filled entry has no resting liquidity. Transfer it through the
        # existing hold/shutdown path instead of occupying its level until age60.
        # Fresh native account observations must cover the fill before the entry
        # reservation is released; missing data keeps the ordinary refresh path.
        self._prune_quote_stops(self.executors_info)
        actions = []
        for executor in self.executors_info:
            if not executor.is_active or executor.id in self._stops_requested:
                continue
            if not _filled_entry(executor):
                continue
            info = executor.custom_info
            stamp = info.get('entry_order_last_fill_timestamp')
            if not self._entry_account_covers_fill(executor, stamp, info.get('entry_fill_received_ns', 0),
                                                   info.get('entry_fill_trade_id')):
                observe_spot_quote_entry_stage(executor, 'account_wait_at_ns')
                # Keep this observation only for this proposal. Reporting it must
                # not rerun the account check or request another signed read.
                snapshot = admission_observations(None)
                if snapshot.pending_handoffs is None:
                    snapshot.pending_handoffs = set()
                snapshot.pending_handoffs.add(executor.id)
                continue
            observe_spot_quote_entry_stage(executor, 'account_ready_at_ns')
            observe_spot_quote_entry_stage(executor, 'handoff_requested_at_ns')
            self._remember_spot_fill(executor.config)
            self._stops_requested.add(executor.id)
            actions.append(StopExecutorAction(controller_id=self.config.id, executor_id=executor.id, keep_position=True))
            self.logger().debug('Completed entry handed off for fresh quotes: executor_id=%s level=%s',
                                executor.id, executor.config.level_id,
                                extra={'event': 'mm_entry_handoff', 'reason_code': 'entry_filled', 'scope': 'controller'})
        return actions

    def _entry_account_covers_fill(self, executor, fill_at, received_ns=0, trade_id=None):
        now = self.market_data_provider.time()

        if not isinstance(fill_at, (float, int)) or isinstance(fill_at, bool) or not math.isfinite(fill_at) or fill_at <= 0:
            return False
        if type(received_ns) is not int:
            received_ns = 0
        connector = self.market_data_provider.get_connector_with_fallback(self.config.connector_name)
        cfg = self.config
        waiting = EntryFillEvidence(fill_at, received_ns, trade_id).wait(
            connector, cfg.connector_name, cfg.trading_pair, executor.config.side, now, cfg.max_data_age_seconds,
            getattr(self.market_data_provider, 'connectors', None))
        if waiting and cfg.connector_name == 'okx':
            observe_spot_quote_entry_stage(executor, f'{waiting}_wait_at_ns')
        return waiting is None

    def entry_fill_pending(self, connector, side):
        cfg = self.config
        return bool(cfg.mm_session_id) and entry_fill_wait(
            connector, cfg.connector_name, cfg.trading_pair, side, self.market_data_provider.time(),
            cfg.max_data_age_seconds, getattr(self.market_data_provider, 'connectors', None))

    def notify_entry_account_progress(self, connector):
        # Once the executor retires there may be no more reports to wake a
        # blocked level. Only wake on release, not on every private update.
        cfg = self.config
        if self._executor_progress is not None and refresh_entry_fills(
                connector, cfg.connector_name, cfg.trading_pair, self.market_data_provider.time(),
                cfg.max_data_age_seconds, getattr(self.market_data_provider, 'connectors', None)):
            self._executor_progress.set()

    def _resting_quote_amount(self, executor):
        # Only quote validity uses the acknowledged remainder. Account exposure
        # and pending allocation must continue reserving the full config amount.
        config = executor.config
        try:
            identities = (getattr(executor, 'custom_info', None) or {}).get('order_ids', [])
            if not isinstance(identities, (list, tuple)) or not 1 <= len(identities) <= 3:
                return config.amount
            connector = self.market_data_provider.get_connector_with_fallback(config.connector_name)
            orders = [connector.in_flight_orders.get(identity) for identity in dict.fromkeys(identities)]
            matches = [order for order in orders if order is not None and order.trading_pair == config.trading_pair
                       and order.trade_type == config.side]
            if len(matches) == 1:
                order = matches[0]
                amount, filled = order.amount, order.executed_amount_base
                if (order.exchange_order_id and order.current_state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED)
                        and order.price == quote_price(config) and amount.is_finite() and filled.is_finite()
                        and 0 < filled < amount <= config.amount):
                    return amount - filled
        except (AttributeError, ArithmeticError, TypeError, ValueError):
            pass
        # Missing, ambiguous or inconsistent entry metadata cannot reduce size.
        return config.amount

    def _defense_refresh_actions(self):
        if self._spread_policy.defense is None:
            return []
        self._prune_quote_stops(self.executors_info)
        actions = []
        for executor in self.executors_info:
            if executor.is_active and executor.id not in self._stops_requested and not self.spread_quote_valid(
                    executor.config.side, quote_price(executor.config), self._resting_quote_amount(executor),
                    level_id=executor.config.level_id):
                self._stops_requested.add(executor.id)
                actions.append(StopExecutorAction(controller_id=self.config.id, executor_id=executor.id, keep_position=True))
        observe_spot_withdrawals(self.config, self.executors_info, actions, 'spread_policy_rejected')
        return actions

    @staticmethod
    def _active_quote_reason(config):
        pending = admission_observations(None).pending_handoffs
        return 'entry_fill_pending' if pending and config.id in pending else 'active_executor'

    def get_levels_to_execute(self):
        if self.reduction_enabled:
            return self._reduction_levels()
        levels = super().get_levels_to_execute()
        # An entry retiring for repricing (or awaiting cancel confirmation) still
        # owns its level until terminal bookkeeping completes, without defense.
        pending_levels = set()
        for executor in self.executors_info:
            retiring = executor.status == RunnableStatus.SHUTTING_DOWN
            if retiring:
                pending_levels.add(executor.config.level_id)
            if executor.is_active or retiring:
                level = executor.config.level_id if retiring else executor.custom_info.get('level_id')
                self._quote_reason(self._active_quote_reason(executor.config), executor.config.side, level_id=level,
                                   trace_reason='executor_retiring' if retiring else None)
            elif (executor.close_type == CloseType.STOP_LOSS
                  and self.market_data_provider.time() - executor.close_timestamp < self.config.cooldown_time):
                self._quote_reason('cooldown', executor.config.side, level_id=executor.custom_info.get('level_id'))
        return [level for level in levels if level not in pending_levels]

    def _exposure(self):
        # Publish the exact guard input, not a second reporting-time scan. The
        # reduction source can reconcile queued entries, so collectors must not call it.
        self._risk_exposure_observation = None
        return self._observe_exposure(*self._calculate_exposure())

    def _observe_exposure(self, long, short):
        self._risk_exposure_observation = None
        now = self.market_data_provider.time()
        if (isinstance(now, (int, float)) and not isinstance(now, bool) and math.isfinite(now)
                and all(isinstance(v, Decimal) and v.is_finite() and v >= 0 for v in (long, short))):
            identity = (self.config.id, self.config.connector_name, self.config.trading_pair,
                        self.config.mm_session_id, self.config.mm_generation)
            self._risk_exposure_observation = (now, identity, long, short)
        return long, short

    def _calculate_exposure(self, *, exclude_id=None):
        if self.reduction_enabled:
            return self._reduction_exposure()
        if self.config.connector_name == "okx":
            connector = self.market_data_provider.get_connector_with_fallback(self.config.connector_name)
            long = admission_balance(connector, self.config.trading_pair.split("-")[0],
                                     connectors=self.market_data_provider.connectors).spot_inventory(connector)
            short = Decimal("0")
        else:
            long, short = self._reduction_venue(include_isolated=True)
        # Reserve each active entry through cancellation/hold. is_trading becomes
        # true on the first partial fill, while the remainder can still fill and
        # account updates may lag. Counting its full amount is conservative until
        # the executor terminates; then only the account exposure remains.
        for config in self._reserved_entries(exclude_id):
            if config.side == TradeType.BUY:
                long += config.amount
            elif self.config.connector_name == "okx_perpetual":
                short += config.amount
        if any(not value.is_finite() or value < 0 for value in (long, short)):
            raise ValueError("Invalid account exposure")
        return long, short

    def _within_caps(self, long, short, *, limits=None):
        if self.config.connector_name == "okx":
            return long <= self.config.max_base_inventory
        long_cap, short_cap, gross_cap = limits or (
            self.config.max_long_base, self.config.max_short_base, self.config.max_gross_base)
        return ((long_cap is None or long <= long_cap) and (short_cap is None or short <= short_cap)
                and long + short <= gross_cap)

    def _checked_exposure(self, *, exclude_id=None):
        """A missing balance is not evidence that the inventory cap was reached."""
        try:
            exposure = self._exposure() if exclude_id is None else self._calculate_exposure(exclude_id=exclude_id)
            return exposure, None if self._within_caps(*exposure) else 'inventory_limit'
        except (ValueError, ArithmeticError, TypeError) as error:
            return None, ('account_balance_unavailable' if str(error) == 'account_balance_unavailable'
                          else 'proposal_evaluation_unavailable')

    def exposure_within_caps(self):
        return self._checked_exposure()[1] is None

    def bind_spot_entries(self, source, retention_entries=None):
        self._spot_entries = source
        self._spot_retention_entries = retention_entries

    def _unpublished_spot_entries(self, connector, published, *, withdrawing=False):
        """Join local first attempts for retention or withdrawal, never admission."""
        scope = self.config.mm_session_id, self.config.mm_generation
        known = {row.id for row in published}
        missing = {}
        for order in connector.in_flight_orders.values():
            binding = getattr(order, '_local_quote_scope', None)
            if (not isinstance(binding, tuple) or len(binding) != 4
                    or binding[:2] != (scope, self.config.id) or binding[2] in known):
                continue
            if binding[2] in missing:
                raise ValueError('Duplicate unpublished Spot entry')
            missing[binding[2]] = order
        if not missing:
            return ()
        entries = self._spot_entries(set(missing))
        levels = {row.config.level_id for row in published if row.is_active or row.status == RunnableStatus.SHUTTING_DOWN}
        for identity, order in missing.items():
            row = entries[identity]
            if (row.id != identity or not row.is_active or row.config.connector_name != 'okx'
                    or row.config.trading_pair != self.config.trading_pair or order.trading_pair != self.config.trading_pair
                    or row.custom_info.get('order_ids') != [order.client_order_id]
                    or not matches_quote_scope(order, row.config, scope)):
                raise ValueError('Unverified unpublished Spot entry')
            # The tracker can precede the first report. Resolve a pending
            # create only via the same live task proof as a published entry.
            # The normal retention pass still charges its full reservation.
            if not withdrawing:
                if row.is_trading or row.filled_amount_quote or row.config.level_id in levels:
                    raise ValueError('Ambiguous unpublished Spot level')
                if order.current_state == OrderState.PENDING_CREATE:
                    if (getattr(order, '_spot_wallet_ack', None) is not None
                            or spot_create_stage(connector, order, *scope, entry=row.config) is None):
                        raise ValueError('Unverified unpublished Spot create')
                elif not acknowledged_spot_peer(connector, order, row.config, scope):
                    raise ValueError('Unverified unpublished Spot ACK')
            levels.add(row.config.level_id)
        return tuple(entries[identity] for identity in missing)

    def _spot_retention_executors(self, connector):
        # The initial report can precede place_open_order. Resolve only
        # those entries, without replacing a published report or admitting risk.
        published = self.executors_info
        if self._spot_entries is None:
            return published, ()
        extra = self._unpublished_spot_entries(connector, published)
        if extra:
            published = (*published, *extra)
        unsent = {e.id for e in published if e.is_active and e.custom_info.get('entry_not_submitted') is True
                  and e.custom_info.get('order_ids') == [] and not e.is_trading and e.filled_amount_quote == 0}
        if not unsent:
            return published, ()
        if sum(row.id in unsent for row in published) != len(unsent):
            raise ValueError('Duplicate initial Spot entry')
        try:
            entries = self._spot_entries(unsent)
        except ValueError:
            # The first create can already have failed before the next report.
            # Resolve only exact, zero-fill rejections through the same owner
            # proof as a reported terminal order. Keep the original reservation
            # and withdraw that level; every other first attempt must still resolve.
            if self._spot_retention_entries is None:
                raise
            configs = {row.id: row.config for row in published if row.id in unsent}
            terminal = self._spot_retention_entries(configs)
            scope = self.config.mm_session_id, self.config.mm_generation
            rejected = {identity for identity, order in terminal.items()
                        if order is not None and proved_zero_fill_rejection(order) and order.client_order_id not in connector.in_flight_orders
                        and matches_quote_scope(order, configs[identity], scope)}
            if not rejected:
                raise
            unsent -= rejected
            entries = self._spot_entries(unsent) if unsent else {}
        result, pre_intent = [], set()
        for row in published:
            if row.id not in unsent:
                result.append(row)
                continue
            current = entries[row.id]
            old, new = row.config, current.config
            # First preparation may reprice and shrink the original budget.
            if (old.id != row.id or current.id != row.id
                    or old.model_copy(update=dict(entry_price=new.entry_price, amount=new.amount)) != new
                    or new.amount > old.amount or new.amount * new.entry_price > old.amount * old.entry_price):
                raise ValueError('Spot entry changed scope or budget')
            if not current.is_active:
                # Only a verified first attempt retired before preparation can
                # disappear here. Still reconcile every native order below.
                if current.custom_info.get('entry_not_submitted') is not True or old != new:
                    raise ValueError('Unverified retired Spot entry')
                continue
            if current.custom_info.get('entry_not_submitted') is True:
                pre_intent.add(row.id)
            result.append(current)
        return result, pre_intent

    def spot_quote_retention(self):
        """Return a complete plan (possibly keeping nothing), or None if proof failed."""
        self.processed_data.pop('retention_denial', None)
        self.processed_data.pop('retention_detail', None)
        self.processed_data.pop('retention_executor', None)
        self.processed_data.pop('wallet_fault_cause', None)
        self.processed_data.pop('wallet_cover_denial', None)
        self.processed_data.pop('wallet_wait_ms', None)
        self.processed_data.pop('wallet_last_frame_age_ms', None)

        def reject(code):
            self.processed_data['retention_denial'] = code
            return None

        def reject_entry(entry, detail):
            self.processed_data['retention_detail'] = detail
            self.processed_data['retention_executor'] = diagnostic_executor_id(entry)
            return reject('order_identity')

        cfg = self.config
        reason = self._quote_readiness_reason()
        inventory_wait = self.processed_data.get('inventory_wait') and reason == 'account_balance_unavailable'
        hold = self._depth_hold
        depth_wait = (self.processed_data.get('depth_wait') and hold is not None
                      and reason in ('market_price_unavailable', 'guard_recovering'))
        if (cfg.connector_name != 'okx' or not cfg.runtime_config_managed or not cfg.mm_session_id
                or (self._bootstrap is not None and not self._bootstrap.market_qualified)
                or (not depth_wait and (self.processed_data.get('quote_guard') or {}).get('ready') is False)
                or (reason and not inventory_wait and not depth_wait) or cfg.manual_kill_switch or self.reduction_enabled):
            return reject('scope_or_readiness')
        try:
            markets = self.market_data_provider.connectors
            connector = self.market_data_provider.get_connector_with_fallback('okx')
            if (not isinstance(markets, dict) or markets.get('okx') is not connector or 'okx_perpetual' in markets
                    or not (depth_wait or okx_account_observations.pending_wallet_rechecks(
                        connector, cfg.trading_pair, for_retention=True))):
                return reject('wallet_scope')
            now = self.market_data_provider.time()
            base = admission_balance(connector, cfg.trading_pair.split('-')[0], connectors=markets)
            quote = admission_balance(connector, 'USDT', connectors=markets)
            levels = set(self.get_not_active_levels_ids([]))
            resident, withdrawals, policy_reasons = {}, {}, {}
            matched, venue_ids, filled_sides = set(), set(), set()
            stages = {}
            scoped_transports = set()
            reserved_sell = pending_buy = buy_notional = Decimal(0)
            sell_costs_known = True
            unsubmitted_sell = False
            settled_ladder = True

            def reserve_sell(order, amount, *, local=False):
                nonlocal reserved_sell, sell_costs_known
                debit = retained_sell_debit(connector, order, amount, before_send=local)
                if debit is None:
                    sell_costs_known = False
                reserved_sell += amount if debit is None else debit

            reserved_buys = []
            peer_entries = {}
            local_buys = {}
            retired_buys = {}
            try:
                reports, pre_intent = self._spot_retention_executors(connector)
                executors = tuple(reports)
            except (ValueError, LookupError, RuntimeError):
                self.processed_data['retention_detail'] = 'entry_lookup_unverified'
                return reject('invalid_evidence')
            resolved = None
            handoff_deadline = None
            refresh_deadline = None
            checked_ns = time.monotonic_ns()
            handoffs = []
            other_fill = False
            retired = set()
            for executor in executors:
                stopping = executor.status == RunnableStatus.SHUTTING_DOWN
                if not executor.is_active and not stopping:
                    continue
                entry = executor.config
                age = now - executor.timestamp
                denial = self._quote_executor_denial(entry.id, entry.controller_id, entry.mm_session_id, entry.mm_generation)
                if (executor.status not in (RunnableStatus.RUNNING, RunnableStatus.SHUTTING_DOWN)
                        or entry.side not in (TradeType.BUY, TradeType.SELL)
                        or entry.connector_name != cfg.connector_name or entry.trading_pair != cfg.trading_pair
                        or executor.id != entry.id or denial not in (None, 'executor_stopping')
                        or entry.level_id not in levels or self.get_trade_type_from_level_id(entry.level_id) != entry.side
                        or not entry.amount.is_finite() or entry.amount <= 0
                        or not entry.entry_price.is_finite() or entry.entry_price <= 0
                        or not math.isfinite(age) or age < 0):
                    return reject('executor_scope')
                if entry.id in resident:
                    return reject('duplicate_executor')
                resident[entry.id] = entry.side
                # Reserve even an unsent proposal at full size. Its report can
                # precede the next connector event, and a stop is not an ACK.
                if entry.side == TradeType.BUY:
                    pending_buy += entry.amount
                    buy_notional += entry.amount * entry.entry_price
                identities = executor.custom_info.get('order_ids')
                if (identities == [] and executor.custom_info.get('entry_not_submitted') is True
                        and not executor.is_trading and executor.filled_amount_quote == 0):
                    withdrawals[entry.id] = 'entry_not_submitted'
                    if entry.side == TradeType.SELL:
                        # Only a fresh first-attempt lookup proves there is no
                        # original fee yet. Still reserve the full proposal and
                        # withdraw it. Sent orders always need their original debit.
                        unsubmitted_sell = True
                        debit = (self._spot_entry_debit(connector, entry.side, entry.level_id, entry.entry_price,
                                                        entry.amount, self._quote_reason) if entry.id in pre_intent else None)
                        if debit is None:
                            sell_costs_known = False
                        reserved_sell += debit.total if debit is not None else entry.amount
                    continue
                order, mismatch = self._match_entry(connector, entry, identities, include_pending=True)
                if order is None and self._spot_retention_entries:
                    # The last execution, terminal status and executor report can
                    # arrive in different turns. Reserve the full entry throughout.
                    if resolved is None:
                        resolved = self._spot_retention_entries({
                            row.id: row.config for row in executors
                            if row.is_active or row.status == RunnableStatus.SHUTTING_DOWN})
                    candidate = resolved.get(entry.id)
                    empty_stopping_report = identities == [] and (stopping or denial == 'executor_stopping')
                    reference = executor.custom_info.get('canceled_entry')
                    if stopping and identities == [] and reference is not None:
                        # Archiving can overtake publication. The lookup key
                        # cannot override an invalid or replaced resident leg.
                        settled = settled_spot_cancel(connector, entry, reference)
                        resident_entry = entry.id in resolved
                        if (settled is None or resident_entry and candidate is not settled
                                or not matches_quote_scope(settled, entry, (cfg.mm_session_id, cfg.mm_generation))):
                            return reject_entry(entry, 'resident_cancel_unverified' if resident_entry else 'archived_cancel_unverified')
                        candidate = settled
                    elif (entry.id not in resolved and mismatch == 'entry_not_tracked'
                          and isinstance(identities, list) and len(identities) == 1 and reference is None):
                        # A resident veto always wins. A stale working report
                        # has no venue ID, so require an explicit archive handoff.
                        archived = archived_spot_cancel(connector, entry, identities[0])
                        if archived is not None:
                            candidate, deadline = archived
                            if not matches_quote_scope(candidate, entry, (cfg.mm_session_id, cfg.mm_generation)):
                                return reject_entry(entry, 'archived_cancel_unverified')
                            handoff_deadline = min(handoff_deadline or deadline, deadline)
                    if (candidate is not None and candidate.client_order_id not in retired
                            and candidate.client_order_id not in matched
                            and (not candidate.exchange_order_id or candidate.exchange_order_id not in venue_ids)):
                        identity = candidate.client_order_id
                        reported = identities == [identity]
                        tracked = connector.in_flight_orders.get(identity)
                        if candidate.executed_amount_base:
                            if (not reported or not matches_quote_scope(
                                    candidate, entry, (cfg.mm_session_id, cfg.mm_generation))):
                                return reject_entry(entry, 'terminal_fill_unverified')
                            if tracked is not None:
                                if tracked is not candidate or mismatch != 'entry_fully_executed':
                                    return reject_entry(entry, mismatch or 'entry_conflict')
                                deadline = spot_fill_handoff_deadline(candidate)
                                if deadline is None:
                                    return reject_entry(entry, mismatch)
                                handoff_deadline = min(handoff_deadline or deadline, deadline)
                                matched.add(identity)
                                settled_ladder = False
                            elif not settled_spot_fill(connector, candidate):
                                return reject_entry(entry, 'terminal_fill_unverified')
                            handoffs.append(candidate)
                            filled_sides.add(entry.side)
                            withdrawals[entry.id] = 'fill_pending'
                            stages[entry.id] = 'fill_handoff'
                        elif (tracked is None and (reported or empty_stopping_report)
                              and not executor.is_trading and executor.filled_amount_quote == 0):
                            withdrawals[entry.id] = 'executor_stopping'
                            if entry.side == TradeType.BUY:
                                retired_buys[identity] = candidate
                        else:
                            return reject_entry(entry, 'terminal_report_mismatch')
                        if tracked is None:
                            retired.add(identity)
                        if candidate.exchange_order_id:
                            venue_ids.add(candidate.exchange_order_id)
                        if entry.side == TradeType.SELL:
                            reserve_sell(candidate, entry.amount)
                        continue
                if (order is None or order.order_type != OrderType.LIMIT_MAKER or order.client_order_id in matched
                        or order.exchange_order_id and order.exchange_order_id in venue_ids
                        or connector.in_flight_orders.get(order.client_order_id) is not order):
                    return reject_entry(entry, mismatch or 'entry_conflict')
                settled_ladder &= (order.current_state == OrderState.OPEN or (
                    entry.side == TradeType.BUY and order.current_state == OrderState.PENDING_CANCEL
                    and bool(order.exchange_order_id)))
                policy = 'price_bounds'
                if self.quote_price_valid(order.price):
                    policy = self._spread_denial(
                        entry.side, order.price, order.amount - order.executed_amount_base,
                        level_id=entry.level_id, retaining=True, resting=order.current_state == OrderState.OPEN)
                if policy:
                    policy_reasons[entry.id] = policy
                    # Price eligibility is local. Still count this order's
                    # reservation and any partial fill until cancellation is proven.
                    withdrawals[entry.id] = 'quote_policy'
                if order.current_state == OrderState.OPEN and order.executed_amount_base != 0:
                    return reject('inconsistent_fill')
                if executor.is_trading or order.executed_amount_base or order.current_state == OrderState.PARTIALLY_FILLED:
                    # A fill changes inventory across the side. A pending ACK alone does not.
                    other_fill = True
                    filled_sides.add(entry.side)
                elif stopping or denial:
                    withdrawals[entry.id] = 'executor_stopping'
                elif age >= cfg.executor_refresh_time:
                    # Avoid another freeze/release while waiting for the wallet.
                    # Only an acknowledged order may use its remaining rolling
                    # refresh allowance. All funding and policy checks still apply.
                    slack = self._refresh_slack(executor, now)
                    if order.current_state != OrderState.OPEN or slack <= 0:
                        withdrawals.setdefault(entry.id, 'quote_refresh')
                    else:
                        due = checked_ns + int(slack * 1e9)
                        refresh_deadline = min(refresh_deadline or due, due)
                elif order.current_state != OrderState.OPEN:
                    stage = spot_create_stage(connector, order, entry.mm_session_id, entry.mm_generation, entry=entry)
                    stages[entry.id] = stage or 'unverified'
                    if stage in SPOT_ACK_STAGES and matches_quote_scope(order, entry, (cfg.mm_session_id, cfg.mm_generation)):
                        scoped_transports.add(entry.id)
                    if stage is None:
                        withdrawals[entry.id] = order.current_state.name.lower()
                matched.add(order.client_order_id)
                venue_ids.add(order.exchange_order_id)
                stage = stages.get(entry.id)
                recording_cancel = entry.side == TradeType.BUY and getattr(order, '_managed_terminal_proved', False) is True
                if recording_cancel:
                    withdrawals.setdefault(entry.id, 'pending_cancel')
                elif order.current_state == OrderState.OPEN:
                    peer_entries[entry.id] = (order, entry)
                if entry.side == TradeType.SELL:
                    reserve_sell(order, order.amount, local=stage == 'before_send')
                elif (order.current_state == OrderState.OPEN or recording_cancel
                      or stage in ('before_send', 'recording_send') or stage in SPOT_ACK_STAGES):
                    # The intent can already hold funds before transport starts.
                    reserved_buys.append(order)
                    if stage in ('before_send', 'recording_send') or entry.id in scoped_transports:
                        local_buys[order.client_order_id] = entry
            if not resident or matched != connector.in_flight_orders.keys():
                return reject('unmatched_orders')
            if depth_wait and sum(order.trade_type == hold.side and order.price == hold.price
                                  for order, _ in peer_entries.values()) != 1:
                return reject('order_identity')

            handoff = None
            if handoffs and not other_fill and len(filled_sides) == 1:
                handoff = spot_fill_handoff(connector, cfg.trading_pair, handoffs)
            filled_buys = handoffs if handoff and TradeType.BUY in filled_sides else ()

            def committed_cost(inventory_headroom):
                if not reserved_buys or (TradeType.BUY in filled_sides and not filled_buys):
                    return None
                return retained_spot_buy_cost(connector, reserved_buys, cfg.mm_session_id, cfg.mm_generation,
                                              buy_notional, local_entries=local_buys, retired_buys=retired_buys,
                                              inventory_headroom=inventory_headroom, filled_buys=filled_buys)

            settled_ladder = settled_ladder and not filled_sides
            proof = base.spot_retention_proof(
                connector, quote, reserved_base=reserved_sell, sell_costs_known=sell_costs_known, handoff=handoff,
                unsubmitted_sell=unsubmitted_sell,
                buy_notional=buy_notional, committed_cost=committed_cost,
                scoped_buy_ack=any(resident[key] == TradeType.BUY for key in scoped_transports),
                # A stale zero-fill report still charges both caps. committed_cost
                # verifies any pending cancellation before keeping its BUY peers.
                settled_buys=settled_ladder and len(matched) + len(retired_buys) == len(resident),
                settled_sells=settled_ladder and len(matched) == len(resident),
                inventory_cap=cfg.max_base_inventory - pending_buy, inventory_time=now if cfg.inventory_skew.enabled else None,
                depth_deadline_ns=hold.deadline_ns if depth_wait else None, review_fill=not depth_wait)
            comparison = getattr(getattr(connector, 'wallet_evidence', None), 'comparison', None)
            versions = quote.evidence_ms, base.evidence_ms
            for identity, side in resident.items():
                stage = stages.get(identity)
                # Marker writes and unscoped requests still need exact holds.
                pending = stage == 'recording_send' or stage in SPOT_ACK_STAGES
                peer_ack = (proof.needs_ack(buy=side == TradeType.BUY) and identity in peer_entries and identity not in withdrawals
                            and acknowledged_spot_peer(connector, *peer_entries[identity], (cfg.mm_session_id, cfg.mm_generation)))
                reason = proof.withdrawal_reason(
                    same_side_fill=side in filled_sides, peer_ack=peer_ack,
                    buy=side == TradeType.BUY, before_send=stage == 'before_send', pending=pending,
                    scoped_transport=identity in scoped_transports and not filled_sides, comparison=comparison, versions=versions)
                if reason:
                    withdrawals.setdefault(identity, reason)
            keep = resident.keys() - withdrawals.keys()
            deadline = min(proof.deadline_ns, handoff_deadline) if handoff_deadline else proof.deadline_ns
            if refresh_deadline:
                deadline = min(deadline, refresh_deadline)
            if proof.resting_basis == 'fill_read':
                # Without the candidate the verifier rejected the entire book
                # before individual ACKs could be evaluated.
                evidence = connector.wallet_evidence
                active = evidence.fill_read_mode == 'demo' and connector.trading_environment == 'demo'
                self._observe_fill_review(evidence, resident, keep, withdrawals, deadline, active)
                if not active:
                    raise SpotRetentionDenied('wallet_fault_unverified', wallet_fault_cause='signed_evidence_changed',
                                              wallet_cover_denial='fill_read_inactive')
            if not keep:
                # Preserve the per-level decision even on a full withdrawal.
                causes = set(withdrawals.values())
                denial = 'no_verified_quotes'
                if causes == {'quote_policy'}:
                    denial = 'quote_policy'
                elif causes == {'quote_refresh'}:
                    denial = 'quote_refresh'
                self.processed_data['retention_denial'] = denial
            if depth_wait and (withdrawals or not keep or time.monotonic_ns() >= deadline):
                return reject('no_verified_quotes')
            retained_sells = sum(resident[key] == TradeType.SELL for key in keep) if proof.sell_handoff_covered else 0
            return _SpotRetention(deadline, frozenset(keep), withdrawals, executors, stages, policy_reasons,
                                  retained_sells, 'depth' if depth_wait else proof.resting_basis)
        except SpotRetentionDenied as error:
            self.processed_data['retention_detail'] = str(error)
            self.processed_data['wallet_fault_cause'] = error.wallet_fault_cause
            self.processed_data['wallet_cover_denial'] = error.wallet_cover_denial
            self.processed_data['wallet_wait_ms'] = error.wait_ms
            self.processed_data['wallet_last_frame_age_ms'] = error.frame_age_ms
            return reject('collateral_unverified')
        except (AttributeError, ValueError, TypeError, ArithmeticError, LookupError, MarketReadinessBlocked) as error:
            self.processed_data['retention_detail'] = type(error).__name__
            return reject('invalid_evidence')

    def _watch_wallet(self, connector):
        if self._executor_progress is not None and self.config.connector_name == 'okx':
            self._wallet_confirmations = okx_account_observations.pending_wallet_rechecks(
                connector, self.config.trading_pair, for_retention=True)

    def _observe_fill_review(self, evidence, resident, keep, withdrawals, deadline, active):
        """A missing diagnostic must never change either KEEP or the reference denial."""
        comparison = evidence.comparison
        try:
            keep_ids = tuple(sorted(diagnostic_executor_id(dict(id=key)) for key in keep))
            denied = tuple(sorted((diagnostic_executor_id(dict(id=key)), reason)
                                  for key, reason in withdrawals.items()))
            review = (evidence.snapshot.read_started_ns, deadline, keep_ids, denied)
            if comparison.last_fill_review != review:
                comparison.last_fill_review = review
                comparison.fill_reviews += 1
                comparison.fill_peers += len(keep)
                buys = sum(resident[key] == TradeType.BUY for key in keep)
                self.logger().info('Reviewed Spot peers after a fill read', extra=dict(
                    event='mm_spot_fill_read_review', reason_code='signed_evidence_changed',
                    wallet_fill_applied=active, wallet_retained_buy_peers=buys,
                    wallet_retained_sell_peers=len(keep) - buys,
                    wallet_book_cause=evidence.book_cause, wallet_keep_ids=','.join(keep_ids),
                    wallet_fill_denials=','.join(f'{key}={reason}' for key, reason in denied),
                    wallet_keep_deadline_ns=deadline, **evidence.wait_fields(time.monotonic_ns())))
        except Exception:
            comparison.dropped += 1

    def apply_spot_retention(self, plan):
        if plan.resting_basis and plan.keep:
            evidence = self.market_data_provider.connectors['okx'].wallet_evidence
            read_ns = evidence.in_flight_ns if plan.resting_basis == 'read' else evidence.snapshot.read_started_ns
            proof = (plan.resting_basis, plan.deadline_ns if plan.resting_basis == 'depth' else read_ns)
            if proof != self._last_resting_proof:
                self._last_resting_proof = proof
                buys = sum(row.config.side == TradeType.BUY for row in plan.executors if row.id in plan.keep)
                if plan.resting_basis == 'fill':
                    evidence.metrics.fill_keeps += 1
                    evidence.metrics.fill_buy_peers += buys
                    evidence.metrics.fill_sell_peers += len(plan.keep) - buys
                self.logger().info('Retaining acknowledged Spot orders during verification', extra=dict(
                    event=f'mm_spot_resting_{plan.resting_basis}', wallet_retained_buy_peers=buys,
                    wallet_retained_sell_peers=len(plan.keep) - buys, **evidence.wait_fields(time.monotonic_ns())))
        # Service observation can precede the next controller tick. Wake once
        # so the controller arms its own signed-read waiter and deadline.
        if self._executor_progress is not None and self._quote_retention_deadline_ns != plan.deadline_ns:
            self._executor_progress.set()
        if plan.resting_basis == 'depth':
            self._quote_retention_deadline_ns = plan.deadline_ns
            return []
        return self.stop_quote_actions(retention=plan, reason='account_balance_unavailable')

    def _retention_actions(self, *, wait_for_account):
        # A signed read should wake the controller even if existing orders
        # must be withdrawn. Retention still needs independent funding proof.
        if self.config.connector_name == 'okx' and self._executor_progress is not None:
            self._watch_wallet(self.market_data_provider.get_connector_with_fallback('okx'))
        plan = self.spot_quote_retention()
        if plan is None:
            return None
        self._reset_quote_diagnostics()
        self._quote_reason(self.processed_data['reason'] if self.processed_data.get('depth_wait') else 'account_balance_unavailable')
        if not plan.keep:
            return self.stop_quote_actions(wait_for_account=wait_for_account, retention=plan,
                                           reason='account_balance_unavailable')
        self._quote_retention_deadline_ns = plan.deadline_ns
        return self.apply_spot_retention(plan)

    @admission_snapshot()
    def create_actions_proposal(self):
        if self.reduction_enabled:
            return self._create_reduction_actions()
        return self._create_actions_proposal()

    def _reserved_entries(self, exclude_id=None):
        for executor in self.executors_info:
            if (executor.is_active or executor.status == RunnableStatus.SHUTTING_DOWN) and (
                    exclude_id is None or getattr(executor, 'id', None) != exclude_id):
                yield executor.config

    def _reserved_quote(self, *, side=None, exclude_id=None):
        return sum((config.amount * config.entry_price for config in self._reserved_entries(exclude_id)
                    if side is None or config.side == side), Decimal(0))

    def _planned_spot_buys(self, connector, *, preparing=None):
        from hummingbot.core.order_submission_guard import unreserved_spot_buy_quote

        def earlier_entries():
            for row in self.executors_info:
                if not row.is_active or row.is_trading or row.config.side != TradeType.BUY:
                    continue
                info = row.custom_info or {}
                ids = info.get('order_ids')
                if ids and len(ids) == 1 and row.config.id != preparing:
                    # buy() returns a client ID before the create task starts.
                    yield row.config, ids[0]
                elif preparing is None and info.get('entry_not_submitted') is True:
                    # Preparing peers must never wait on one another's initial reports.
                    yield row.config, None

        return unreserved_spot_buy_quote(connector, earlier_entries())

    def _entry_budget(self, connector, *, exclude_id=None, exposure=None, reject=None, side=None):
        reject = reject or self._quote_reason
        # A queued entry may already be in the executor report. Replace only its
        # reservation, never that of a peer still awaiting cancellation.
        if exposure is None:
            exposure, denial = self._checked_exposure(exclude_id=exclude_id)
            if denial:
                if exclude_id is None and denial == 'account_balance_unavailable':
                    self._watch_wallet(connector)
                reject(denial)
                return None
        elif not self._within_caps(*exposure):
            reject('inventory_limit')
            return None
        spot = self.config.connector_name == 'okx'
        try:
            quote, base = entry_funds(connector, self.config.trading_pair, spot=spot,
                                      connectors=self.market_data_provider.connectors, side=side)
        except ValueError as error:
            if exclude_id is None:
                if isinstance(error, WalletUnavailable) and self._quote_diagnostics is not None:
                    self._quote_diagnostics['wallet_missing'] = {key: list(value) for key, value in error.missing.items()}
                self._watch_wallet(connector)
            reject('account_balance_unavailable')
            return None
        defense = self._spread_policy.defense is not None
        if defense and any(e.status == RunnableStatus.SHUTTING_DOWN for e in self.executors_info):
            reject('allocation_limit', trace_reason='allocation_waiting_retirement')
            return None
        allocation = None
        if self.config.inventory_skew.enabled or defense:
            allocation = self._quote_budget() - self._reserved_quote(exclude_id=exclude_id)
        resizable = (spot and not defense and self.config.runtime_config_managed and bool(self.config.mm_session_id)
                     and (self._bootstrap is None or self._bootstrap.market_qualified))
        return QuoteBudget(*exposure, quote, base, allocation, fit_spot=resizable and self.config.inventory_skew.enabled,
                           fit_outflow=resizable)

    def _spot_entry_debit(self, connector, side, level_id, price, amount, reject):
        try:
            return spot_cash_debit(connector, self.config.trading_pair, side, amount, price)
        except (MarketReadinessBlocked, ArithmeticError, AttributeError, LookupError, TypeError, ValueError):
            reject('fee_basis_unavailable', side, level_id=level_id)
            return None

    def _admit_entry(self, connector, budget, side, level_id, price, amount, *, candidate=None, allocation_limit=None, reject=None):
        """Consume the budget only on acceptance. Native orders have immutable terms."""
        from hummingbot.core.order_submission_guard import recovery_side_permitted, spot_buy_preview

        reject = reject or self._quote_reason
        if budget is None:
            return None
        if not recovery_side_permitted(self.config.connector_name, side):
            reject('uncertain_order_risk_paused', side, level_id=level_id)
            return None
        if self.entry_fill_pending(connector, side):
            reject('entry_fill_pending', side, level_id=level_id)
            return None
        if (side not in (TradeType.BUY, TradeType.SELL) or not price.is_finite() or price <= 0
                or not amount.is_finite() or amount <= 0):
            reject('order_size_rejected', side, level_id=level_id)
            return None
        spot = self.config.connector_name == 'okx'
        buy = side == TradeType.BUY
        available = allocation_limit if allocation_limit is not None else budget.allocation
        reason = 'allocation_limit'
        debit = None
        if spot and self.config.runtime_config_managed:
            debit = self._spot_entry_debit(connector, side, level_id, price, amount, reject)
            if debit is None:
                return None
        if budget.fit_spot:
            free = budget.quote if buy else budget.base
            funded = free if buy else free * price
            if debit is not None and debit.total > free:
                funded = debit.funded_notional(free, side, price)
            if funded < available:
                available = funded
                reason = 'insufficient_quote_balance' if buy else 'insufficient_base_balance'
            if buy and (headroom := (self.config.max_base_inventory - budget.long) * price) < available:
                available = headroom
                reason = 'inventory_limit'
        original_amount = amount
        if available is not None and amount * price > available:
            fitted = (self._fit_managed_spot_amount(connector, candidate, available)
                      if budget.fit_spot and candidate is not None else None)
            if fitted is None:
                reject(reason, side, level_id=level_id,
                       trace_reason='allocation_budget_exhausted' if reason == 'allocation_limit' else None)
                return None
            amount = fitted
        cost = Decimal(0)
        # At transport the durable outflow guard already owns this reservation.
        if candidate is not None and self.config.runtime_config_managed and spot and buy:
            if budget.planned_buy is None:
                reject('spot_outflow_unavailable', side, level_id=level_id)
                return None

            def fit_buy(notional):
                return self._fit_managed_spot_amount(connector, candidate, notional)

            cost, denial, amount = spot_buy_preview(connector, amount, price, (candidate, self.config.id),
                                                    planned_quote=budget.planned_buy,
                                                    fit=fit_buy if budget.fit_outflow else None)
            if cost is None:
                reason = (denial if denial in ('spot_outflow_limit', 'spot_outflow_reconciling', 'spot_outflow_projection_catching_up')
                          else 'spot_outflow_unavailable')
                reject(reason, side, level_id=level_id)
                return None
        if amount != original_amount:
            # A size-dependent fee can change at a lot boundary.
            debit = self._spot_entry_debit(connector, side, level_id, price, amount, reject)
            if debit is None:
                return None
        denial = budget.reserve(side, amount, price, spot=spot, leverage=self.config.leverage,
                                within_caps=self._within_caps, spot_debit=debit.total if debit else None)
        if denial:
            reject(denial, side, level_id=level_id)
            return None
        if buy:
            budget.planned_buy += cost
        return amount

    def _admit_candidate(self, connector, budget, config, *, allocation_limit=None):
        amount = self._admit_entry(connector, budget, config.side, config.level_id, config.entry_price, config.amount,
                                   candidate=config, allocation_limit=allocation_limit)
        if amount is None:
            return None
        return config if amount == config.amount else config.model_copy(update={'amount': amount})

    def _quote_executor_denial(self, executor_id, controller_id, session_id, generation):
        """Local authority can expire before the durable session changes or Stop completes."""
        if not isinstance(executor_id, str) or not executor_id:
            return 'executor_id_invalid'
        if (controller_id, session_id, generation) != (self.config.id, self.config.mm_session_id, self.config.mm_generation):
            return 'executor_scope_changed'
        if self._control_error:
            return 'controller_error'
        if not self._session_admitted:
            # Revocation can also schedule a stop. Prefer the known cause
            # without exposing arbitrary service or exchange messages.
            reason = self._session_admission_reason
            if isinstance(reason, str) and reason in MM_READINESS_REASONS:
                return 'session_' + reason
            return 'session_not_admitted'
        if executor_id in self._stops_requested:
            return 'executor_stopping'
        return None

    def _quote_executor_authorized(self, executor_id, controller_id, session_id, generation):
        return self._quote_executor_denial(executor_id, controller_id, session_id, generation) is None

    def _can_prepare_quote(self, config):
        return (self._quote_executor_authorized(config.id, config.controller_id, config.mm_session_id, config.mm_generation)
                and config.level_id in self.get_not_active_levels_ids([]))

    def quote_executor_denial(self, scope):
        return self._quote_executor_denial(scope.get('id'), scope.get('controller_id'),
                                           scope.get('mm_session_id'), scope.get('mm_generation'))

    def native_entry_denial(self, connector, order, level_id, scope):
        """Revalidate immutable terms without mutating the last proposal's evidence."""
        denial = None

        def reject(reason, *args, **kwargs):
            nonlocal denial
            denial = reason

        try:
            denial = self.quote_executor_denial(scope)
            if denial:
                return denial
            if (scope.get('level_id') != level_id or scope.get('connector_name') != self.config.connector_name
                    or scope.get('trading_pair') != order.trading_pair or scope.get('side') != order.trade_type.value
                    or Decimal(scope['entry_price']) != order.price or Decimal(scope['amount']) < order.amount):
                return 'entry_scope_mismatch'
            budget = self._entry_budget(connector, exclude_id=scope['id'], reject=reject, side=order.trade_type)
            amount = self._admit_entry(connector, budget, order.trade_type, level_id, order.price, order.amount, reject=reject)
            if amount is None:
                return denial or 'entry_unavailable'
            return None
        except (ArithmeticError, TypeError, ValueError, KeyError):
            return 'entry_evidence_invalid'

    def _create_actions_proposal(self, exposure=None):
        from hummingbot.core.order_submission_guard import scoped_sell_wait, spot_outflow_enabled

        observe_spot_quote_controller(self.config, 'evaluate')
        self._reset_quote_diagnostics()
        if not self._session_admitted or not self.processed_data.get("ready") or not self.market_data_provider.ready:
            self._quote_reason(self._quote_readiness_reason() or 'readiness_unavailable')
            return []
        wait = scoped_sell_wait(self.config.connector_name, self.config.trading_pair)
        if wait:
            self._quote_reason('uncertain_order_risk_paused', TradeType.BUY)
            self._quote_reason(wait, TradeType.SELL)
            return []
        try:
            connector = self.market_data_provider.get_connector_with_fallback(self.config.connector_name)
            budget = self._entry_budget(connector, exposure=exposure)
            if budget is None:
                return []
            actions = super().create_actions_proposal()
            rebuilding = self._requote is not None and self._requote.rebuilding(now := time.monotonic_ns())
            # Count unconfirmed entries even when the opposite side is already
            # working. A change of profile or a fill can reopen just one side.
            pace = budget.fit_outflow and (self.spot_depth_waiting
                                           or len(actions) + len(self.executors_info) > MAX_READY_SENDS)
            capped = budget.fit_outflow and spot_outflow_enabled()
            if capped and any(a.executor_config.side == TradeType.BUY for a in actions):
                budget.planned_buy = self._planned_spot_buys(connector)
            if pace or capped:
                # Consume limited BUY room nearest the market first, even for unsorted spreads.
                actions.sort(key=lambda a: -a.executor_config.entry_price if a.executor_config.side == TradeType.BUY
                             else a.executor_config.entry_price if pace else 0)
            if self._inventory_floor is not None:
                actions.sort(key=lambda action: action.executor_config.level_id != self._inventory_floor.level_id)
            if rebuilding:
                staged = {}
                deferred_fills = []
                ready = []
                for action in actions:
                    config = action.executor_config
                    if self._requote.waiting(config, now):
                        self._quote_reason('wallet_requote_wait', config.side, level_id=config.level_id)
                    else:
                        ready.append(action)
                # Give completed levels the first batch. An ordinary peer
                # still consumes a paced turn, even if it is closer to mid.
                if self._inventory_floor is None:
                    ready.sort(key=lambda a: not self._requote.is_handoff(a.executor_config))
                actions = ready
            reserves = self._spot_batch_reserves(connector, actions, budget.allocation) if budget.fit_spot else {}
            accepted = []
            for index, action in enumerate(actions):
                candidate = action.executor_config
                if rebuilding and candidate.side in staged and not self._requote.is_handoff(candidate):
                    if self._has_fill_priority(candidate, now):
                        deferred_fills.append(action)
                    else:
                        self._quote_reason('wallet_requote_wait', candidate.side, level_id=candidate.level_id)
                    continue
                limit = budget.allocation - reserves[index] if index in reserves else None
                config = self._admit_candidate(connector, budget, candidate, allocation_limit=limit)
                if config is None:
                    continue
                if rebuilding:
                    staged[config.side] = len(accepted)
                if config is not action.executor_config:
                    action = action.model_copy(update={'executor_config': config})
                accepted.append(action)
            if rebuilding and deferred_fills:
                self._prioritize_paced_fills(connector, budget, accepted, staged, deferred_fills, now)
            if pace and accepted:
                accepted = self._stage_spot_depth(connector, accepted)
            for action in accepted:
                self._quote_diagnostics['proposed'][action.executor_config.side.name] += 1
            if self.config.connector_name == "okx":
                observe_spot_quote_proposals(accepted)
            return accepted
        except (ValueError, ArithmeticError, TypeError) as error:
            self._quote_diagnostics['proposed'] = {'BUY': 0, 'SELL': 0}
            self._quote_diagnostics['error_type'] = type(error).__name__
            self._quote_reason('account_balance_unavailable' if str(error) == 'account_balance_unavailable'
                               else 'proposal_evaluation_unavailable')
            return []

    @property
    def spot_depth_waiting(self):
        return self._spot_depth_limit is not None

    @staticmethod
    def _balance_spot_depth(actions, pending=None):
        """Stable round robin, retaining price priority within each side."""
        counts = pending.copy() if pending else {TradeType.BUY: 0, TradeType.SELL: 0}

        def turn(action):
            side = action.executor_config.side
            counts[side] += 1
            return counts[side]

        actions.sort(key=turn)

    def _has_fill_priority(self, config, now):
        return self._inventory_floor is None and self._spot_fill_priority.get((config.side, config.level_id), 0) > now

    def _prioritize_paced_fills(self, connector, budget, accepted, staged, deferred, now):
        # Only exchange places within an ordinary paced slot. The nearer quote
        # and the other side must already be funded, even if depth is tight.
        for action in deferred:
            entry = action.executor_config
            index = staged[entry.side]
            scheduled = accepted[index].executor_config
            if not self._requote.is_handoff(scheduled) and not self._has_fill_priority(scheduled, now):
                trial = copy(budget)
                fitted = self._admit_candidate(connector, trial, entry)
                if fitted is not None and fitted.amount == entry.amount:
                    # Account for both substitutions against one allocation.
                    budget = trial
                    accepted[index] = action
                    entry = scheduled
            self._quote_reason('wallet_requote_wait', entry.side, level_id=entry.level_id)

    def _pace_cancel_demand(self, actions, capacity, outstanding, covered):
        """Hold discretionary levels, never a missing side or an admitted fill handoff."""
        free, expiry = capacity
        room = max(0, free - outstanding)
        if room >= len(actions):
            return actions
        now = time.monotonic_ns()
        rebuilding = self._requote is not None and self._requote.rebuilding(now)
        priority = set()
        for action in actions:
            entry = action.executor_config
            if (entry.side not in covered or self._has_fill_priority(entry, now)
                    or (rebuilding and self._requote.is_handoff(entry))):
                priority.add(entry.id)
                covered.add(entry.side)
        optional = max(0, room - len(priority))
        ready = []
        for action in actions:
            entry = action.executor_config
            if entry.id in priority:
                ready.append(action)
            elif optional:
                ready.append(action)
                optional -= 1
            else:
                self._quote_reason('cancel_capacity_wait', entry.side, level_id=entry.level_id)
                # The throttler counts the exact boundary as still occupied.
                self._cancel_capacity_wake_ns = now + int(expiry * 1e9) + 1_000_000
        return ready

    def _stage_spot_depth(self, connector, actions):
        """Rebuild deferred levels from fresh inputs as the last batch opens."""
        pending = {TradeType.BUY: 0, TradeType.SELL: 0}
        pending_creates = {}
        covered = set()
        outstanding = 0
        for row in self.executors_info:
            if not row.is_active or row.status == RunnableStatus.SHUTTING_DOWN:
                continue
            ids = (row.custom_info or {}).get('order_ids')
            # The report immediately after executor creation can precede
            # place_open_order. Count that turn too, before a tracker ID exists.
            order, reason = self._match_entry(connector, row.config, ids, include_pending=True)
            # The level remains occupied until the hold commits, but an explicitly
            # filled, retired entry no longer has a create or cancel awaiting ACK.
            if reason == 'entry_not_tracked' and _filled_entry(row):
                continue
            # A missing tracker ID alone still occupies a pacing slot.
            if order is not None or not _filled_entry(row):
                outstanding += 1
                if row.id not in self._stops_requested and (order is None or order.current_state != OrderState.PENDING_CANCEL):
                    covered.add(row.config.side)
            if order is None or order.current_state in (OrderState.PENDING_CREATE, OrderState.PENDING_CANCEL):
                pending[row.config.side] += 1
                if (order is not None and order.current_state == OrderState.PENDING_CREATE
                        and ids == [order.client_order_id] and not order.executed_amount_base and not order.order_fills
                        and row.id == row.config.id and row.id not in self._stops_requested):
                    pending_creates[row.config.side] = row.id
        limit = self._spot_depth_limit
        if limit is None or not self.executors_info:
            rechecked = getattr(connector, 'recent_wallet_recheck', None)
            recent = rechecked is not None and rechecked(self.config.trading_pair) is True
            limit = 2 if recent else MAX_READY_SENDS
        room = max(0, limit - sum(pending.values()))
        # A stalled side cannot monopolize the writer. Allow the other
        # side one entry even if the previous burst filled every slot.
        if not room and any(not pending[a.executor_config.side] for a in actions):
            room = 1
        # Both sides can reopen while the filled entry still owns its level.
        # Once retired, let that one admitted replacement join the pair within
        # the normal writer bound. Ordinary depth still waits for an ACK.
        if (not room and limit == 2 and MAX_READY_SENDS > limit and all(count == 1 for count in pending.values())
                and self._inventory_floor is None and self._requote is not None and len(actions) == 1
                and self._requote.follows_opening_pair(actions[0].executor_config, time.monotonic_ns(), pending_creates)):
            room = 1

        preview = getattr(connector, 'spot_cancel_slots', None)
        capacity = preview() if room and callable(preview) else None
        if len(actions) > room:
            self._balance_spot_depth(actions, pending)
        # Order only admitted candidates within each side's existing slots.
        # Preserve nearest-price cap allocation, minimum inventory and BUY/SELL fairness.
        if len(actions) > room and room and self._spot_fill_priority and self._inventory_floor is None:
            now = time.monotonic_ns()
            self._spot_fill_priority = {key: expiry for key, expiry in self._spot_fill_priority.items() if expiry > now}
            for side in {key[0] for key in self._spot_fill_priority}:
                slots = [i for i, action in enumerate(actions) if action.executor_config.side == side]
                ranked = sorted((actions[i] for i in slots),
                                key=lambda a: not self._has_fill_priority(a.executor_config, now))
                for index, action in zip(slots, ranked):
                    actions[index] = action
        for action in actions[room:]:
            entry = action.executor_config
            self._quote_reason('proposal_pending_confirmation', entry.side, level_id=entry.level_id)
        ready = actions[:room]
        if isinstance(capacity, tuple):
            ready = self._pace_cancel_demand(ready, capacity, outstanding, covered)
        if len(ready) < len(actions):
            self._spot_depth_limit = limit
        elif not self._stops_requested:
            self._spot_depth_limit = None
        return ready

    def _spot_batch_reserves(self, connector, actions, remaining):
        """Protect later viable lots without spending funds held by retiring orders."""
        working = {e.config.side for e in self.executors_info if e.is_active and e.status != RunnableStatus.SHUTTING_DOWN}
        if len(working) == 1:
            actions.sort(key=lambda action: action.executor_config.side in working)
            return {}
        if len(actions) < 2 or remaining <= 0 or remaining >= self._quote_budget():
            return {}
        if working and sum(a.executor_config.amount * a.executor_config.entry_price for a in actions) <= remaining:
            return {}
        first = actions[0].executor_config
        other = next((i for i, a in enumerate(actions) if a.executor_config.side != first.side), None)
        if other is not None:
            actions.insert(1, actions.pop(other))
        rule = connector.trading_rules[self.config.trading_pair]
        if not rule.min_base_amount_increment.is_finite() or rule.min_base_amount_increment <= 0:
            return {}
        if not working:
            # Preserve the proportional opening pair before funding any depth.
            if other is None:
                return {}
            second = actions[1].executor_config
            cost = first.entry_price * first.amount
            combined = cost + second.entry_price * second.amount
            minimum = self._minimum_quantity(rule, first.entry_price) * first.entry_price
            reserve = self._minimum_quantity(rule, second.entry_price) * second.entry_price
            if combined <= remaining or minimum + reserve > remaining:
                return {}
            return {0: remaining - max(minimum, min(remaining - reserve, remaining * cost / combined))}

        # Concurrent fills can leave several holes on the same side. Only
        # reserve minimum lots that fit, then let each admission use any
        # surplus left by earlier resizing or rejections.
        minimums = []
        free = remaining
        for action in actions:
            price = action.executor_config.entry_price
            minimum = self._minimum_quantity(rule, price) * price
            if minimum > free:
                break
            minimums.append(minimum)
            free -= minimum
        reserves = {}
        protected = Decimal(0)
        for index in range(len(minimums) - 1, 0, -1):
            protected += minimums[index]
            reserves[index - 1] = protected
        return reserves

    def _fit_managed_spot_amount(self, connector, config, remaining_quote):
        """Use free allocation while retaining the full reservation of every working order."""
        if (config.side not in (TradeType.BUY, TradeType.SELL) or remaining_quote <= 0
                or config.triple_barrier_config.open_order_type is not OrderType.LIMIT_MAKER):
            return None
        pair = self.config.trading_pair
        price = config.entry_price
        with localcontext() as context:
            context.rounding = ROUND_DOWN
            amount = connector.quantize_order_amount(pair, remaining_quote / price)
        if (amount >= config.amount or price * amount > remaining_quote
                or not self._meets_order_minimum(connector.trading_rules[pair], price, amount)
                or not self.spread_quote_valid(config.side, price, amount, level_id=config.level_id)):
            return None
        return amount

    def stop_actions_proposal(self, *, creates=()):
        # Revoke send authority as soon as a refresh requests a stop, before
        # the action queue can yield to an in-flight native create.
        actions = self.executors_to_refresh(creates=creates) + self.executors_to_early_stop()
        self._stops_requested.update(action.executor_id for action in actions)
        return actions

    def _refresh_slack(self, executor, now):
        cfg = self.config
        spreads = cfg.buy_spreads if executor.config.side == TradeType.BUY else cfg.sell_spreads
        if len(spreads) < 2:
            return 0
        return cfg.executor_refresh_time + cfg.quote_refresh_max_delay_seconds - (now - executor.timestamp)

    def executors_to_refresh(self, *, creates=()):
        now = self.market_data_provider.time()
        expired = [executor for executor in self.executors_info if executor.is_active
                   and now - executor.timestamp > self.config.executor_refresh_time]
        if not expired:
            return []
        delay = self.config.quote_refresh_max_delay_seconds
        if not delay:
            selected = [StopExecutorAction(controller_id=self.config.id, executor_id=executor.id, keep_position=True)
                        for executor in expired]
            observe_spot_withdrawals(self.config, expired, selected, 'quote_refresh')
            return selected
        active = [executor for executor in self.executors_info if executor.is_active]
        valid = set()
        spot = self.config.connector_name == 'okx' and self.config.runtime_config_managed
        busy = {action.executor_config.side for action in creates} if spot else set()
        connector = self.market_data_provider.get_connector_with_fallback(self.config.connector_name)
        for executor in active:
            order = self._acknowledged_entry(connector, executor.config, (executor.custom_info or {}).get('order_ids'))
            if spot and (order is None or executor.id in self._stops_requested):
                busy.add(executor.config.side)
            if order is not None and (not spot or self.quote_price_valid(order.price)) and self.spread_quote_valid(
                    executor.config.side, quote_price(executor.config), order.amount - order.executed_amount_base,
                    level_id=executor.config.level_id, resting=True):
                valid.add(executor.id)
        mandatory = {executor.id for executor in expired
                     if self._refresh_slack(executor, now) <= 0 or executor.id not in valid}
        selected = [StopExecutorAction(controller_id=self.config.id, executor_id=executor.id, keep_position=True)
                    for executor in expired if executor.id in mandatory]
        sides = {executor.config.side for executor in expired if executor.id in mandatory}
        # Do not schedule an optional release together with a new freeze on
        # the same wallet. Mandatory withdrawals have already been selected.
        sides.update(busy)
        retiring = {executor.config.side for executor in self.executors_info
                    if executor.status == RunnableStatus.SHUTTING_DOWN}
        capacity = getattr(connector, 'can_refresh_spot_quotes', None) if spot else None
        for executor in sorted(expired, key=lambda item: item.timestamp):
            config = executor.config
            # A retiring/pending level cannot protect another quote's removal.
            # Its original timestamp also bounds the wait if replacement stalls.
            if (executor.id in mandatory or config.side in sides or config.side in retiring or not any(
                    peer.id != executor.id and peer.config.side == config.side
                    and peer.id in valid and peer.id not in mandatory for peer in active)):
                continue
            # Only pace discretionary refreshes within their original deadline.
            # Mandatory withdrawals above must never wait for wallet capacity.
            if capacity is not None:
                if capacity() is False:
                    break
                capacity = None
            selected.append(StopExecutorAction(controller_id=self.config.id, executor_id=executor.id, keep_position=True))
            sides.add(config.side)
        observe_spot_withdrawals(self.config, expired, selected, 'quote_refresh')
        return selected

    @classmethod
    def _acknowledged_entry(cls, connector, config, identities, *, include_pending=False):
        return cls._match_entry(connector, config, identities, include_pending=include_pending)[0]

    @staticmethod
    def _match_entry(connector, config, identities, *, include_pending):
        """Return the exact resident order or the first failed identity check."""
        try:
            if not identities:
                return None, 'entry_ids_missing'
            if not isinstance(identities, (list, tuple)) or len(identities) > 3:
                return None, 'entry_ids_invalid'
            orders = [connector.in_flight_orders.get(identity) for identity in dict.fromkeys(identities)]
            matches = [order for order in orders if order is not None and order.trading_pair == config.trading_pair
                       and order.trade_type == config.side]
            if not matches:
                return None, 'entry_not_tracked' if all(order is None for order in orders) else 'entry_scope_mismatch'
            if len(matches) != 1:
                return None, 'entry_conflict'
            order = matches[0]
            acknowledged = order.exchange_order_id and order.current_state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED)
            pending = include_pending and order.current_state in (OrderState.PENDING_CREATE, OrderState.PENDING_CANCEL)
            if not (acknowledged or pending):
                return None, 'entry_state_unverified'
            if order.price != quote_price(config):
                return None, 'entry_price_mismatch'
            if (not order.amount.is_finite() or not order.executed_amount_base.is_finite()
                    or not 0 <= order.executed_amount_base <= order.amount <= config.amount or order.amount <= 0):
                return None, 'entry_size_unverified'
            if order.executed_amount_base == order.amount:
                return None, 'entry_fully_executed'
            return order, None
        except (AttributeError, ArithmeticError, TypeError, ValueError):
            return None, 'entry_data_invalid'

    def frozen_opening_collateral(self, reduction_state=None):
        """Return proven working-order collateral and its account-wide USDT ceiling."""
        connector = self.market_data_provider.get_connector_with_fallback(self.config.connector_name)
        observation = admission_balance(connector, 'USDT', connectors=self.market_data_provider.connectors).frozen_collateral()
        if observation is None:
            return Decimal(0), Decimal(0)
        frozen, updated = observation
        if reduction_state is None:
            residents = ((e.config, (getattr(e, 'custom_info', None) or {}).get('order_ids'), None)
                         for e in self.executors_info if e.is_active and not e.is_trading)
        else:
            residents = ((r.config, r.order_ids, r.orders) for r in reduction_state.executors
                         if not r.applied and r.status == RunnableStatus.RUNNING and quote_effect(r.config) == PositionAction.OPEN)
        covered = {}
        for config, identities, orders in residents:
            if config.connector_name == 'okx' and config.side != TradeType.BUY:
                continue
            if ((config.controller_id, config.mm_session_id, config.mm_generation) !=
                    (self.config.id, self.config.mm_session_id, self.config.mm_generation)):
                continue
            order = self._acknowledged_entry(connector, config, identities)
            if (order is None or order.order_type != OrderType.LIMIT_MAKER
                    or not 0 < order.last_venue_update_ms <= int(updated)):
                continue
            if config.connector_name == 'okx_perpetual' and (
                    order.position != PositionAction.OPEN or order.leverage != config.leverage
                    or (orders is not None and not any(native is order for native in orders))):
                continue
            covered[order.client_order_id] = (order.amount - order.executed_amount_base) * order.price / config.leverage
        return min(frozen, sum(covered.values(), Decimal(0))), frozen

    async def _startup_once(self, operation):
        """One bounded startup await; account mutations must never be retried.

        Use the same task so cancellation cannot strand a successfully acquired
        lock in an unobserved child task. Completion is actual progress before
        the next startup stage; the ordinary control-loop deadline is unchanged.
        """
        self._control_progress_at = time.monotonic()
        self._control_wait_until = self._control_progress_at + self.STARTUP_OPERATION_TIMEOUT + 1
        try:
            async with timeout(self.STARTUP_OPERATION_TIMEOUT):
                return await operation()
        finally:
            self._control_progress_at = time.monotonic()
            self._control_wait_until = None

    async def _startup_read(self, operation):
        """Retry only the supplied read; never replay an enclosing account mutation."""
        attempt, first = 0, time.time()
        while True:
            try:
                result = await self._startup_once(operation)
            except Exception as error:
                if not transient_read(error):
                    self._startup_retry = None
                    raise
                attempt = min(attempt + 1, 60)
                delay = retry_delay(attempt, error)
                self._startup_retry = dict(reason_code="controller_startup_read_retry", scope=f"controller:{self.config.id}",
                                           severity="warning", detail=type(error).__name__, first_seen_at=first,
                                           last_seen_at=time.time(), last_healthy_at=None, retry_count=attempt,
                                           next_retry_at=time.time() + delay, active_fallback=None,
                                           operator_action_required=False)
                self._control_wait_until = time.monotonic() + delay + 1
                await self._startup_retry_sleep(delay)
            else:
                self._startup_retry = None
                return result
            finally:
                self._control_progress_at = time.monotonic()
                self._control_wait_until = None

    @trace_runtime('startup.reference_books')
    async def _acquire_reference_books(self, references):
        connector = self.config.reference_connector
        try:
            result = await self.market_data_provider.acquire_order_books(connector, references, self)
            if not all(result.get(pair, False) for pair in references):
                raise OSError("Reference order books are unavailable")
        except BaseException:
            await self.market_data_provider.release_order_books(connector, references, self)
            raise

    async def prefetch_reference_books(self) -> bool:
        """Warm public subscriptions on the existing Spot connector during reconciliation."""
        config = self.config
        if not (config.runtime_config_managed and config.mm_session_id and config.references
                and config.connector_name == config.reference_connector == 'okx'
                and 'okx' in self.market_data_provider.connectors):
            return False
        try:
            async with timeout(self.STARTUP_OPERATION_TIMEOUT):
                await self._acquire_reference_books([ref.pair for ref in config.references])
        except Exception:
            # The normal startup path handles retries and errors if the public
            # stream was not yet ready during the speculative acquisition.
            return False
        return True

    async def release_reference_books(self):
        references = [ref.pair for ref in self.config.references]
        if references:
            await self.market_data_provider.release_order_books(self.config.reference_connector, references, self)

    async def on_start(self):
        observe_spot_quote_controller(self.config, 'start')
        if self.config.spread_policy.volatility.enabled and not self._natr_prepared:
            self._startup_stage = 'volatility_indicator'
            await self._prepare_volatility_indicator(wait=True)
        if self.config.connector_name == "okx_perpetual":
            connector = self.market_data_provider.get_connector_with_fallback(self.config.connector_name)
            self._startup_stage = 'position_mode_lock'
            await self._startup_once(connector._set_position_mode_lock.acquire)
            try:
                self._startup_stage = "position_mode_read"
                current_mode = await self._startup_read(connector._fetch_account_position_mode)
                if current_mode is None:
                    raise ValueError("Perpetual account mode is unavailable")
                if current_mode != PositionMode.HEDGE:
                    if connector.account_positions or connector.in_flight_orders:
                        raise ValueError("Cannot change account mode with existing orders or positions")
                    self._startup_stage = "position_mode_change"
                    success, reason = await self._startup_once(lambda: connector._trading_pair_position_mode_set(
                        PositionMode.HEDGE, self.config.trading_pair))
                    if not success:
                        raise ValueError(f"Perpetual account mode rejected: {reason}")
                    self._startup_stage = "position_mode_confirmation"
                    if await self._startup_read(connector._fetch_account_position_mode) != PositionMode.HEDGE:
                        raise ValueError("Perpetual account mode was not confirmed")
                connector._perpetual_trading.set_position_mode(PositionMode.HEDGE)
            finally:
                connector._set_position_mode_lock.release()
            self._startup_stage = "leverage_change"
            success, reason = await self._startup_once(lambda: connector._set_trading_pair_leverage(
                self.config.trading_pair, self.config.leverage))
            if not success:
                raise ValueError(f"Perpetual leverage rejected: {reason}")
            connector._perpetual_trading.set_leverage(self.config.trading_pair, self.config.leverage)
            self._account_ready = True
        references = [ref.pair for ref in self.config.references]
        if references:
            source = self.market_data_provider.get_connector_with_fallback(self.config.reference_connector)
            if not source.is_trading_required:
                # Public-only connectors do not start the private trading-rules
                # polling task. Reuse the existing public instrument request.
                self._startup_stage = "reference_metadata"
                await self._startup_read(source._update_trading_rules)

            self._startup_stage = "reference_books"
            await self._startup_read(lambda: self._acquire_reference_books(references))
        self.market_data_provider.acquire_book_recovery(
            self.config.connector_name, [self.config.trading_pair], self, self.config.max_data_age_seconds)
        if references:
            self.market_data_provider.acquire_book_recovery(
                self.config.reference_connector, references, self, self.config.max_data_age_seconds)
        await super().on_start()
        if self.reduction_enabled:
            self._reduction_fee_task = asyncio.create_task(self.poll_reduction_fees(), name='mm-reduction-fees')
        if self.config.connector_name == 'okx_perpetual':
            self._reduction_position_task = asyncio.create_task(self.poll_reduction_positions(), name='mm-reduction-positions')
        self._startup_stage = "ready"

    async def on_stop(self):
        if self._deviation_started is not None:
            duration = int((time.monotonic() - self._deviation_started) * 1000)
            self._deviation_started = None
            self.logger().info('Controller stopped during reference guard pair=%s scenario=%s',
                               self.config.trading_pair, self.config.scenario, extra=dict(
                                   event='mm_reference_deviation', reason_code='controller_stopped',
                                   scope=self.config.connector_name, duration_ms=duration))
        observe_spot_quote_controller(self.config, 'stop')
        if self._reduction_position_task is not None:
            self._reduction_position_task.cancel()
            await asyncio.gather(self._reduction_position_task, return_exceptions=True)
            self._reduction_position_task = None
        if self._reduction_fee_task is not None:
            self._reduction_fee_task.cancel()
            await asyncio.gather(self._reduction_fee_task, return_exceptions=True)
            self._reduction_fee_task = None
            self._reduction_fee_observation = None
        self.market_data_provider.release_book_recovery(self)
        if self.config.spread_policy.volatility.enabled:
            self.market_data_provider.release_candle_feed(self._spread_candle_config(), self)
        await self.release_reference_books()
        super().on_stop()

    def _baseline_price_and_amount(self, level_id):
        if self.config.spread_policy.enabled:
            side = self.get_trade_type_from_level_id(level_id)
            index = int(self.get_level_from_level_id(level_id))
            spread = self._effective_spreads[0 if side == TradeType.BUY else 1][index]
            price = self.processed_data["reference_price"] * (1 + (-1 if side == TradeType.BUY else 1) * spread)
            _, allocations = self.config.get_spreads_and_amounts_in_quote(side)
            amount = Decimal(allocations[index]) / price
        else:
            price, amount = super().get_price_and_amount(level_id)
        if self._bootstrap is not None and not self._bootstrap.market_qualified:
            if not self.config.spread_policy.enabled:
                side = self.get_trade_type_from_level_id(level_id)
                _, allocations = self.config.get_spreads_and_amounts_in_quote(side)
            with localcontext() as context:
                context.rounding = ROUND_DOWN
                amount = (Decimal(allocations[int(self.get_level_from_level_id(level_id))])
                          * self.config.quote_guards.bootstrap.max_quote / self.config.total_amount_quote / price)
        if self._spread_policy.defense is not None:
            with localcontext() as context:
                context.rounding = ROUND_DOWN
                amount *= self._spread_policy.size_factor(self.market_data_provider.time())
        return price, amount

    def get_price_and_amount(self, level_id):
        price, amount = self._baseline_price_and_amount(level_id)
        if self.config.inventory_skew.enabled:
            buy, sell, scale = self._inventory_factors
            side = self.get_trade_type_from_level_id(level_id)
            floor = self._inventory_floor
            if floor is not None and side == floor.side:
                return (floor.price, floor.quantity) if level_id == floor.level_id else (price, Decimal(0))
            status = self._inventory_status or {}
            if side == TradeType.SELL and status.get('range_mode') == 'portfolio_pct' and status.get('state') == 'active' and not self._inside_sell_band():
                return price, Decimal(0)
            with localcontext() as context:
                context.rounding = ROUND_DOWN
                amount = amount * (buy if side == TradeType.BUY else sell) * scale
                if floor is not None:
                    amount *= floor.buy_scale
        return price, amount

    def _rounded_entry_price(self, connector, side, price, *, round_sell_up=False):
        pair = self.config.trading_pair
        rounded = connector.quantize_order_price(pair, price)
        if (round_sell_up or self.config.spread_policy.enabled) and side == TradeType.SELL and rounded < price:
            rounded = connector.quantize_order_price(pair, rounded + connector.get_order_price_quantum(pair, price))
        return rounded

    def _rounded_open_entry(self, connector, side, price, amount):
        rounded = self._rounded_entry_price(connector, side, price)
        if self.config.spread_policy.enabled and rounded > price:
            with localcontext() as context:
                context.rounding = ROUND_DOWN
                amount = amount * price / rounded
        return rounded, amount, connector.quantize_order_amount(self.config.trading_pair, amount)

    @staticmethod
    def _meets_order_minimum(rule, price, quantity):
        return quantity > 0 and quantity >= rule.min_order_size and price * quantity >= rule.min_notional_size

    def _skew_size_reason(self, side, level_id, rule, price, raw, rounded):
        status = self._inventory_status or {}
        if (status.get('state') != 'active' or status.get('range_mode') != 'portfolio_pct'
                or price <= 0 or not 0 <= rounded <= raw):
            return 'order_size_rejected'
        lot = rule.min_base_amount_increment
        if not isinstance(lot, Decimal) or not lot.is_finite() or lot <= 0:
            return 'order_size_rejected'
        name = side.name.lower()
        multiplier = status[f'{name}_multiplier']
        outside = (not self._inside_sell_band() if side == TradeType.SELL else
                   status['base_pct'] >= status['target_base_pct'] + status['inventory_range_pct'])
        if raw == 0 and outside and (side == TradeType.SELL or multiplier == 0):
            return f'inventory_skew_{name}_suppressed'
        if raw > 0 and 0 < multiplier < 1 and not outside:
            # Broken rounding or a level already too small before skew is not a policy wait.
            model_price, baseline = self._baseline_price_and_amount(level_id)
            minimum = self._minimum_quantity(rule, price)
            if raw < minimum <= min(baseline, rule.max_order_size) and minimum * price <= baseline * model_price:
                return f'inventory_skew_{name}_below_minimum'
        return 'order_size_rejected'

    def _record_skew_sizing(self, side, rule, price, reason):
        """Keep the cheapest executable lot across rejected ticks of this proposal only."""
        if self._quote_diagnostics is None or side not in self._skew_budgets:
            return
        minimum = self._minimum_quantity(rule, price)
        if minimum > rule.max_order_size:
            return
        cost = minimum * price
        sizing = self._quote_diagnostics.setdefault('skew_sizing', {})
        if side.name not in sizing or cost < Decimal(sizing[side.name]['minimum_quote']):
            budget = Decimal(0) if reason.endswith('_suppressed') else self._skew_budgets[side]
            sizing[side.name] = dict(budget_quote=str(budget), minimum_quote=str(cost),
                                     minimum_base=str(minimum), price=str(price))

    def get_executor_config(self, level_id, price, amount):
        if self.reduction_enabled:
            return self._make_reduction_config(level_id, price, amount)
        if self.config.runtime_config_managed and self.config.mm_session_id:
            return self._maker_entry_config(level_id, price, amount)
        return self._get_open_executor_config(level_id, price, amount)

    def _get_open_executor_config(self, level_id, price, amount, *, prepared=False, revalidating=False):
        side = self.get_trade_type_from_level_id(level_id)
        if self._inventory_floor is not None and self._inventory_floor.side == side and level_id != self._inventory_floor.level_id:
            observe_spot_quote_controller(self.config, 'wait', level_id=level_id, reason=f'inventory_{side.name.lower()}_floor_priority')
            return None
        if prepared or self.config.inventory_skew.enabled or self.config.spread_policy.enabled:
            connector = self.market_data_provider.get_connector_with_fallback(self.config.connector_name)
            if prepared:
                raw_amount, amount = amount, connector.quantize_order_amount(self.config.trading_pair, amount)
            else:
                price, raw_amount, amount = self._rounded_open_entry(connector, side, price, amount)
            rule = connector.trading_rules[self.config.trading_pair]
            if amount > raw_amount or not self._meets_order_minimum(rule, price, amount):
                reason = self._skew_size_reason(side, level_id, rule, price, raw_amount, amount)
                if not revalidating and reason.startswith('inventory_skew_'):
                    self._record_skew_sizing(side, rule, price, reason)
                self._quote_reason(reason, side, level_id=level_id)
                return None
        if not self.quote_price_valid(price):
            self._quote_reason('quote_price_rejected', side, level_id=level_id)
            return None
        if self.config.spread_policy.enabled:
            try:
                if not self.spread_quote_valid(side, price, amount, level_id=level_id):
                    self._quote_reason('spread_policy_rejected', side, level_id=level_id)
                    return None
            except ValueError:
                self._quote_reason('spread_policy_unavailable', side, level_id=level_id)
                return None
        return super().get_executor_config(level_id, price, amount).model_copy(update={
            "mm_session_id": self.config.mm_session_id, "mm_generation": self.config.mm_generation,
            "use_configured_entry_price": prepared or self.config.spread_policy.enabled
            or (self._inventory_floor is not None and self._inventory_floor.side == side)
            or (self._bootstrap is not None and not self._bootstrap.market_qualified)})

    def _ranked_entry_spreads(self, side):
        if self.config.spread_policy.enabled:
            spreads = self._effective_spreads[0 if side == TradeType.BUY else 1]
            multiplier = Decimal(1)
        else:
            spreads = self.config.buy_spreads if side == TradeType.BUY else self.config.sell_spreads
            multiplier = Decimal(self.processed_data['spread_multiplier'])
        return sorted((Decimal(str(spread)) * multiplier, i) for i, spread in enumerate(spreads))

    def _passive_entry_price(self, side, price, *, level_id=None, verify_book=True, breakeven=None):
        return self._passive_entry_slot(side, price, level_id, verify_book, breakeven)[0]

    def _passive_entry_slot(self, side, price, level_id, verify_book, breakeven=None):
        """Compute the requested price and its outer boundary from one book observation."""
        if verify_book:
            self._fresh_price(self.config.connector_name, self.config.trading_pair)
        kind = PriceType.BestBid if side == TradeType.BUY else PriceType.BestAsk
        maker = Decimal(str(self.market_data_provider.get_price_by_type(
            self.config.connector_name, self.config.trading_pair, kind)))
        if not maker.is_finite() or maker <= 0:
            raise ValueError('market_price_unavailable')
        bound = min if side == TradeType.BUY else max
        if breakeven is not None:
            maker = bound(maker, breakeven)
        if level_id is None or (self._inventory_floor is not None and self._inventory_floor.side == side):
            return bound(price, maker), None

        ranked = self._ranked_entry_spreads(side)
        if len(ranked) < 2:
            return bound(price, maker), None
        # Anchor the nearest level at the passive book. Move its peers by
        # their configured spread differences, with one venue tick minimum.
        index = int(self.get_level_from_level_id(level_id))
        reference = self.processed_data['reference_price']
        direction = -1 if side == TradeType.BUY else 1
        previous = ranked[0][0]
        anchor = bound(reference * (1 + direction * previous), maker)
        connector = self.market_data_provider.get_connector_with_fallback(self.config.connector_name)
        tick = connector.get_order_price_quantum(self.config.trading_pair, price)
        if not tick.is_finite() or tick <= 0:
            raise ValueError('market_price_unavailable')
        for rank, (spread, i) in enumerate(ranked):
            if rank:
                anchor += direction * max(tick, reference * (spread - previous))
            if i == index:
                adjacent = None
                if self.config.connector_name == 'okx' and rank + 1 < len(ranked):
                    adjacent = anchor + direction * max(tick, reference * (ranked[rank + 1][0] - spread))
                return bound(price, anchor), adjacent
            previous = spread
        raise ValueError('invalid quote level')

    def _price_limit_wait(self, connector, level_id, side, price):
        if price_recently_rejected(connector, self.config.trading_pair, side, price):
            self._quote_reason('exchange_price_limit', side, level_id=level_id)
            return True
        return False

    def entry_tick_occupied(self, connector, level_id, side, price, *, order_id=None):
        return self._entry_tick_blocker(connector, level_id, side, price, order_id=order_id) is not None

    def _entry_tick_blocker(self, connector, level_id, side, price, *, order_id=None):
        spreads = self.config.buy_spreads if side == TradeType.BUY else self.config.sell_spreads
        if len(spreads) < 2 or level_id is None:
            return None
        for order in connector.in_flight_orders.values():
            if (order.client_order_id != order_id and order.trading_pair == self.config.trading_pair
                    and order.trade_type == side and order.price == price
                    and order.current_state not in (OrderState.CANCELED, OrderState.FILLED, OrderState.FAILED)):
                if order.current_state == OrderState.PENDING_CANCEL:
                    return 'pending_cancel'
                if order.current_state == OrderState.PENDING_CREATE:
                    return 'pending_create'
                return 'live'
        # A queued peer can own the tick before the connector has its order ID.
        if any(config.level_id != level_id and config.side == side and quote_price(config) == price
               for config in self._reduction_queued.values()):
            return 'queued'
        if any(executor.is_active and not executor.is_trading and executor.config.side == side
               and quote_price(executor.config) == price and not executor.custom_info.get('order_ids')
               and executor.custom_info.get('level_id', getattr(executor.config, 'level_id', None)) != level_id
               for executor in self.executors_info):
            return 'executor'
        return None

    def _watch_occupied_depth(self):
        if self.config.connector_name != 'okx' or self._occupied_depth is not None:
            return
        try:
            book = self.market_data_provider.get_order_book('okx', self.config.trading_pair)
        except (KeyError, ValueError):
            return
        if getattr(type(book), 'wake_on_depth_after', None) and book.last_applied_timestamp is not None:
            self._occupied_depth = book, book.last_applied_timestamp

    def _spare_maker_tick(self, connector, level_id, side, price, adjacent):
        """Use at most one passive tick inside this level's gap, never chase a moving peer."""
        cfg = self.config
        if adjacent is None or cfg.connector_name != 'okx' or self._inventory_floor is not None:
            return None
        pair = cfg.trading_pair
        occupied = [order for order in connector.in_flight_orders.values()
                    if order.trading_pair == pair and order.trade_type == side and order.price == price]
        if len(occupied) != 1:
            return None
        order, = occupied
        peers = [e for e in self.executors_info if e.is_active and not e.is_trading and e.status == RunnableStatus.RUNNING
                 and e.custom_info.get('order_ids') == [order.client_order_id]]
        if len(peers) != 1:
            return None
        peer = peers[0].config
        if (peer.level_id == level_id or not self._can_prepare_quote(peer) or peer.connector_name != cfg.connector_name
                or peer.trading_pair != pair or peer.id != peers[0].id or not order.exchange_order_id
                or connector.in_flight_orders.get(order.client_order_id) is not order
                or not matches_spot_entry(order, peer, order.client_order_id)
                or not acknowledged_spot_peer(connector, order, peer, (cfg.mm_session_id, cfg.mm_generation))):
            return None
        direction = -1 if side == TradeType.BUY else 1
        tick = connector.get_order_price_quantum(pair, price)
        spare = price + direction * tick
        if (not tick.is_finite() or tick <= 0 or spare <= 0 or connector.quantize_order_price(pair, spare) != spare
                or not self.quote_price_valid(spare) or self.entry_tick_occupied(connector, level_id, side, spare)):
            return None
        boundary = self._rounded_entry_price(connector, side, adjacent, round_sell_up=True)
        return spare if direction * (boundary - spare) > 0 else None

    def _maker_entry_config(self, level_id, price, amount, *, original=None):
        side = self.get_trade_type_from_level_id(level_id)
        connector = self.market_data_provider.get_connector_with_fallback(self.config.connector_name)
        managed = self.config.runtime_config_managed and self.config.mm_session_id is not None
        model_price, model_amount = price, amount
        adjacent = None
        public_book = self._bootstrap is None or self._bootstrap.market_qualified
        try:
            if public_book and (original is None or original.triple_barrier_config.open_order_type == OrderType.LIMIT_MAKER):
                price, adjacent = self._passive_entry_slot(side, price, level_id if managed else None,
                                                           verify_book=original is not None)
            if managed:
                price = self._rounded_entry_price(connector, side, price, round_sell_up=public_book)
        except (ValueError, ArithmeticError, EnvironmentError, KeyError, TypeError):
            self._quote_reason('market_price_unavailable', side, level_id=level_id)
            return None
        if not self.quote_price_valid(price) or price <= 0:
            self._quote_reason('quote_price_rejected', side, level_id=level_id)
            return None
        if managed and (blocker := self._entry_tick_blocker(connector, level_id, side, price)):
            spare = None
            if public_book and blocker == 'live':
                try:
                    spare = self._spare_maker_tick(connector, level_id, side, price, adjacent)
                except (ValueError, ArithmeticError, EnvironmentError, LookupError, TypeError):
                    pass  # No verified alternative. Keep the original tick blocked.
            if spare is None:
                if public_book and blocker == 'live':
                    self._watch_occupied_depth()
                self._quote_reason('level_price_occupied', side, level_id=level_id, trace_reason=f'level_price_occupied_{blocker}')
                return None
            price = spare
        if self._price_limit_wait(connector, level_id, side, price):
            return None
        with localcontext() as context:
            context.rounding = ROUND_DOWN
            if price > model_price:
                amount = model_amount * model_price / price
            if original is not None:
                queued_amount = original.amount
                if price > original.entry_price:
                    queued_amount = original.amount * original.entry_price / price
                amount = min(amount, queued_amount)
        if managed:
            rule = connector.trading_rules[self.config.trading_pair]
            amount = min(amount, getattr(rule, 'max_order_size', amount))
        fresh = self._get_open_executor_config(level_id, price, amount, prepared=managed, revalidating=original is not None)
        if fresh is None:
            return None
        cost = fresh.amount * fresh.entry_price
        floor = self._inventory_floor
        if side == TradeType.BUY and floor is not None and floor.buy_budget is not None:
            # Recheck at dispatch as the retiring set can change after proposal.
            reserved = self._reserved_quote(side=side, exclude_id=original.id if original is not None else None)
            if reserved + cost > floor.buy_budget:
                self._quote_reason('allocation_limit', side, level_id=level_id)
                return None
        if (fresh.amount > amount or cost > model_price * model_amount
                or original is not None and cost > original.entry_price * original.amount):
            self._quote_reason('allocation_limit', side, level_id=level_id)
            return None
        return fresh

    @admission_snapshot()
    def prepare_entry_order(self, original):
        """Refresh a queued first entry before any order identity/intent exists.

        Never increase its original base or quote budget. The normal owner and
        pre-transport guards still decide whether the resulting order may send.
        """
        if self.reduction_enabled:
            return self.prepare_reduction_quote(original)
        if not self._can_prepare_quote(original):
            return None
        self.update_reference()
        if not self.processed_data.get('ready') or not self.market_data_provider.ready:
            return None
        price, amount = self.get_price_and_amount(original.level_id)
        fresh = self._maker_entry_config(original.level_id, price, amount, original=original)
        if fresh is None:
            return None
        queued = original.model_copy(update={'entry_price': fresh.entry_price, 'amount': fresh.amount})
        connector = self.market_data_provider.get_connector_with_fallback(self.config.connector_name)
        try:
            budget = self._entry_budget(connector, exclude_id=original.id, side=original.side)
            if budget is not None and budget.fit_outflow and original.side == TradeType.BUY:
                budget.planned_buy = self._planned_spot_buys(connector, preparing=original.id)
            return self._admit_candidate(connector, budget, queued)
        except (ArithmeticError, ValueError, TypeError, KeyError):
            self._quote_reason('proposal_evaluation_unavailable', original.side, level_id=original.level_id)
            return None
