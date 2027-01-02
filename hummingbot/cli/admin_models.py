"""HTTP contracts shared by validation, serialization and handler OpenAPI metadata."""
import math
import re
from datetime import date, datetime, timezone
from decimal import Decimal
from functools import lru_cache
from typing import Annotated, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, TypeAdapter, field_validator, model_validator

from controllers.market_making.life_mm import ReferencePair
from hummingbot.cli.admin_overview_models import OverviewSupplement
from hummingbot.client.config.mm_profiles import DurationMode, MarketMode, MMProfilesConfig
from hummingbot.core.admin_reconciliation import ReconciliationRequest
from hummingbot.core.control_errors import RequestError
from hummingbot.core.mm_drawdown import MMDrawdownMarket
from hummingbot.core.mm_session import MMSessionRequest, MMSessionStatus
from hummingbot.core.spot_outflow import SpotOutflowPolicy
from hummingbot.model.mm_event import MMEventSource
from hummingbot.strategy_v2.models.executors import CloseType
from hummingbot.strategy_v2.models.executors_info import PerformanceReport


def _as_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc)


# Apply the Python callback only to timestamps, including timestamps in mappings.
UTCDateTime = Annotated[datetime, PlainSerializer(_as_utc, return_type=datetime, when_used="json")]


class APIModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


@lru_cache(maxsize=128)
def _observed_pair_assets(pair):
    """Immutable display metadata only; never cache status, account or trading rules."""
    return tuple(pair.split('-')) if re.fullmatch(r'[A-Z0-9][A-Z0-9._]*-[A-Z0-9][A-Z0-9._]*', pair) else (None, None)


class RuntimeIncident(APIModel):
    reason_code: str
    scope: str
    severity: Literal["warning", "error"]
    detail: Optional[str] = None
    first_seen_at: UTCDateTime
    last_seen_at: UTCDateTime
    last_healthy_at: Optional[UTCDateTime] = None
    retry_count: int
    next_retry_at: Optional[UTCDateTime] = None
    active_fallback: Optional[str] = None
    operator_action_required: bool


class ServiceStatus(APIModel):
    reason_code: Optional[str] = None
    observed_at: Optional[UTCDateTime] = None
    state_source: Literal["postgres", "process"]
    persisted_state_available: bool
    phase: str
    observer_age_seconds: Optional[float] = None
    incidents: List[RuntimeIncident] = Field(default_factory=list)
    stale: bool = False


class FieldError(APIModel):
    path: str
    code: str


class ErrorResponse(APIModel):
    error: str
    code: Optional[str] = None
    request_id: Optional[str] = None
    retry: Optional[Literal["fix_request", "refresh_state", "same_request", "wait", "contact_support", "reconnect"]] = None
    retry_after_seconds: Optional[int] = None
    fields: List[FieldError] = Field(default_factory=list)
    detail: Optional[str] = None
    service: Optional[ServiceStatus] = None


class StartCommand(APIModel):
    action: Literal["start"]
    expected_version: int = Field(ge=0, strict=True)
    expected_catalogue_hash: Optional[str] = Field(default=None, pattern=r"^[a-f0-9]{64}$",
                                                   description="Precondition from /profiles. Send it to reject an unseen YAML revision; this does not override configuration.")
    market_mode: MarketMode
    selection: Literal["fixed", "random"] = Field(default="fixed", description="Fixed runs one profile; random chooses timed steps from a profile pool.")
    profile_id: Optional[str] = Field(default=None, description="Deployed profile ID for fixed selection, such as follow_market, sideways or follow_token. Omit for random.")
    duration_mode: Optional[DurationMode] = Field(default=None, description='Omit/null to use the YAML default mode; explicit duration_seconds without a mode selects timed. Until stopped requires YAML permission and must omit duration_seconds.')
    duration_seconds: Optional[int] = Field(default=None, gt=0, strict=True, description="Timed-session duration within YAML bounds; omit for its default. Must be absent/null for until_stopped.")

    def session_request(self, catalogue):
        values = self.model_dump(exclude={"action", "expected_version", "expected_catalogue_hash", "session_id"}, exclude_none=True)
        mode = self.duration_mode or ('timed' if self.duration_seconds is not None else catalogue.default_duration_mode)
        values['duration_mode'] = mode
        if mode == 'until_stopped':
            if self.duration_seconds is not None:
                raise RequestError('Until stopped cannot include duration_seconds', code='duration_mode_conflict', field='duration_seconds')
            values['duration_seconds'] = None
        else:
            values["duration_seconds"] = self.duration_seconds or catalogue.default_duration_seconds
        return MMSessionRequest.model_validate(values)


class SwitchCommand(StartCommand):
    action: Literal["switch"]
    session_id: str = Field(min_length=1, max_length=128)


class StopCommand(APIModel):
    action: Literal["stop"]
    expected_version: int = Field(ge=0, strict=True)
    session_id: str = Field(min_length=1, max_length=128)


CommandRequest = Annotated[Union[StartCommand, SwitchCommand, StopCommand], Field(discriminator="action")]
COMMAND_REQUEST = TypeAdapter(CommandRequest)


class RecordedStartCommand(StartCommand):
    """Read-only compatibility with receipts created before YAML-only commands."""
    references: Optional[List[ReferencePair]] = None
    profile_ids: Optional[List[str]] = None
    step_duration_seconds: Optional[int] = None


class RecordedSwitchCommand(RecordedStartCommand):
    action: Literal["switch"]
    session_id: str


RecordedCommand = Annotated[Union[RecordedStartCommand, RecordedSwitchCommand, StopCommand], Field(discriminator="action")]


class CommandResponse(APIModel):
    id: str
    action: Literal["start", "switch", "stop"]
    session_id: str
    expected_version: int
    effective_version: int
    status: Literal["accepted", "applying", "succeeded", "failed", "superseded"]
    payload: RecordedCommand = Field(description="Original receipt, including historical overrides when present. These legacy fields are not accepted on new commands.")
    error: Optional[str] = None
    created_at: UTCDateTime
    updated_at: UTCDateTime


class PageQuery(APIModel):
    limit: int = Field(default=100, ge=1, le=500)
    cursor: Optional[str] = Field(default=None, max_length=2048)


class CommandsQuery(PageQuery):
    action: Optional[Literal["start", "switch", "stop"]] = None
    status: Optional[Literal["accepted", "applying", "succeeded", "failed", "superseded"]] = None
    session_id: Optional[str] = Field(default=None, min_length=1, max_length=128)


class CommandsPage(APIModel):
    items: List[CommandResponse]
    next_cursor: Optional[str]


class SessionRecoveryHistory(APIModel):
    started_by_recovery: bool = False
    stopped_by_recovery: bool = False
    recovery_previous_session_id: Optional[str] = None
    recovery_next_session_id: Optional[str] = None


class SessionSummary(SessionRecoveryHistory):
    id: str
    request: MMSessionRequest
    config_hash: str
    profile_id: str
    status: Literal["preparing", "running", "stopping", "stopped", "expired", "replaced", "unknown"]
    state_source: Literal["current_session", "last_recorded_transition"]
    is_current: bool
    created_at: UTCDateTime
    last_event_at: UTCDateTime
    configuration_url: str
    events_url: str


class SessionsPage(APIModel):
    items: List[SessionSummary]
    next_cursor: Optional[str]
    current_session_id: Optional[str]
    coverage: Literal["recorded_session_creations"] = Field(description="Legacy sessions without a creation event may be absent. This is not historical quote coverage.")


class ConfigurationPolicy(APIModel):
    profile_settings: Literal["yaml_only"] = "yaml_only"
    session_controls: List[str] = Field(default_factory=lambda: ["market_mode", "selection", "profile_id", 'duration_mode', "duration_seconds"])
    restart_behavior: Literal["restore_persisted_session"] = "restore_persisted_session"
    yaml_change_behavior: Literal["new_sessions_only"] = "new_sessions_only"
    bound_policies_require_review: bool = True
    random_settings_source: Literal["yaml"] = "yaml"


class RuntimeIdentity(APIModel):
    trading_environment: Literal["live", "demo", "unknown"]
    revision: Optional[str] = None
    basis: Literal["process_configuration"] = "process_configuration"


class ProfilesResponse(APIModel):
    catalogue: MMProfilesConfig
    market_modes: List[MarketMode]
    duration_modes: List[DurationMode] = Field(default_factory=lambda: ['timed'])
    reporting_timezone: str
    catalogue_hash: Optional[str] = None
    configuration_policy: ConfigurationPolicy = Field(default_factory=ConfigurationPolicy)
    process_identity: Optional[RuntimeIdentity] = None


class SessionConfigurationResponse(SessionRecoveryHistory):
    session_id: str
    source: Literal["current_session", "session_created_event"]
    profile_id: str
    profile_context: Literal["current", "at_creation"]
    config_hash: str
    catalogue_hash: str
    catalogue: MMProfilesConfig
    request: MMSessionRequest
    legacy_overrides: List[str]
    configuration_policy: ConfigurationPolicy = Field(default_factory=ConfigurationPolicy)


class ReferenceAnchors(APIModel):
    life: Decimal
    sources: Dict[str, Decimal]


class SessionState(APIModel):
    id: str
    request: MMSessionRequest
    config_hash: str
    profile_id: str
    generation: int
    step_index: int
    status: MMSessionStatus
    started_at: Optional[UTCDateTime]
    expires_at: Optional[UTCDateTime]
    step_expires_at: Optional[UTCDateTime]
    anchors: Dict[str, ReferenceAnchors]


class BootstrapGuardStatus(APIModel):
    state: Literal["bootstrap", "market_guarded", "waiting"]
    price_source: Literal["configured_anchor", "reference_model", "market_book"] = Field(
        description="Configured/model anchor is not independent market fair value.")
    anchor: Decimal
    lower_price: Decimal
    upper_price: Decimal
    max_quote: Decimal
    started_at: Optional[UTCDateTime]
    expires_at: Optional[UTCDateTime]
    remaining_seconds: Optional[float]
    market_qualified: bool
    qualification_started_at: Optional[UTCDateTime]
    qualification_valid_samples: int
    qualification_ready: bool
    external_bid_quote: Decimal
    external_ask_quote: Decimal
    market_spread_bps: Optional[Decimal]
    market_breakout_available: bool


class QuoteGuardStatus(APIModel):
    enabled: bool
    mode: Literal["strict", "bootstrap_then_market"]
    bootstrap: Optional[BootstrapGuardStatus] = None
    can_admit: bool = False
    qualification_pending: bool = False
    ready: bool
    reason_code: Optional[str]
    data_quality: Literal["known_order_filtered", "unavailable"] = Field(
        description="Known-order filtering is a bounded observation, not proof of independent fair value.")
    detail: Optional[str]
    market_mid: Optional[Decimal]
    deviation_bps: Optional[Decimal]
    book_observed_at: Optional[UTCDateTime]
    evaluated_at: UTCDateTime
    recovery_started_at: Optional[UTCDateTime]
    recovery_valid_samples: int


class InventorySkewStatus(APIModel):
    state: Literal["active", "neutral"]
    reason_code: Optional[str]
    scope: Literal["account_cash"] = Field(description="Observed spot cash inventory; not an isolated campaign wallet.")
    base_pct: Optional[Decimal]
    target_base_pct: Optional[Decimal] = Field(default=None, description='Target base fraction of observed base+quote account cash value; null in older observations.')
    range_mode: Optional[Literal['order_size', 'portfolio_pct']] = Field(default=None, description='Range calculation policy; null in older observations.')
    inventory_range_pct: Optional[Decimal] = Field(default=None, description='Effective half-width as a fraction of observed cash value, capped at 0.5 like upstream. Null when skew cannot be evaluated; not a claim that orders can be admitted.')
    valuation_price: Optional[Decimal]
    base_cash: Optional[Decimal]
    cash_quote: Optional[Decimal]
    buy_multiplier: Decimal
    sell_multiplier: Decimal
    budget_scale: Decimal
    balance_observed_at: Optional[UTCDateTime]
    evaluated_at: UTCDateTime


class VolatilityDefenseStatus(APIModel):
    state: Literal['normal', 'reduced', 'paused', 'waiting', 'static_fallback', 'checkpoint_pending', 'unavailable']
    reason_code: Optional[str]
    label: str
    next_action: str
    automatic_recovery_expected: bool = Field(description='Conditional on fresh data and the existing session/ownership/risk gates. Not an ETA or a HALT reset.')
    size_factor: Decimal
    effective_allocation_quote: Decimal
    evaluated_at: UTCDateTime
    recovery_samples: int = Field(ge=0)
    recovery_elapsed_seconds: float = Field(ge=0)
    paused_latch_persisted: Optional[bool]
    cancellation_pending: Optional[bool] = Field(description='Executor cancellation/retirement pending; not proof that all exchange orders have been removed. Null when observation is stale.')


class SpreadPolicyStatus(APIModel):
    enabled: bool
    fee_floor: bool
    state: Literal["disabled", "static", "dynamic", "static_fallback", "waiting"]
    multiplier: Optional[Decimal]
    completed_at: Optional[UTCDateTime]
    valid_until: Optional[UTCDateTime]
    buy_spreads: List[Decimal]
    sell_spreads: List[Decimal]
    raw_natr: Optional[Decimal] = Field(default=None, description='Fresh completed-candle NATR as a fraction, before multiplier clamping; null when unavailable.')
    defense: Optional[VolatilityDefenseStatus] = None
    stale: bool = False


class SkewSizing(APIModel):
    budget_quote: Decimal = Field(ge=0, description='Whole-side quote allocation after inventory skew and budget scaling, before floor transfers or reservations.')
    minimum_quote: Decimal = Field(gt=0, description='Smallest lot-rounded order notional across evaluated rejected prices, excluding fees.')
    minimum_base: Decimal = Field(gt=0, description='Minimum order quantity in the base asset at this price.')
    price: Decimal = Field(gt=0, description='Evaluated order price for this minimum.')


class QuoteWaitDiagnosis(APIModel):
    skew_sizing: Optional[SkewSizing] = Field(default=None, description='Spot sizing from the same proposal as the wait reason. Null for unavailable or older evidence.')
    stage: Literal['cancel_confirmation', 'submission_pending', 'executor_report', 'executor_activity',
                   'cooldown', 'proposal_confirmation', 'trading_conditions', 'unknown']
    source: Literal['order_tracker', 'executor_event', 'controller_observation', 'unavailable']
    observed_seconds: float = Field(ge=0, allow_inf_nan=False,
                                    description='Consecutive sampled time in this stage, not order age, wire latency or measured downtime. Resets on observation boundaries.')
    next_action: str = Field(description='English operator guidance; does not grant or change trading authority.')
    error_type: Optional[str] = Field(default=None, max_length=80, pattern=r'^[A-Za-z_][A-Za-z0-9_]*$',
                                      description='Fresh proposal exception class only; never exception text or a guessed root cause.')


class QuoteSideActivity(APIModel):
    state: Literal['working', 'blocked', 'pending', 'unavailable', 'idle']
    order_count: Optional[int] = Field(ge=0)
    proposed_count: Optional[int] = Field(ge=0, description='Last controller proposals, not exchange-accepted orders; null when outdated.')
    pending_create_count: Optional[int] = Field(default=None, ge=0, description='Current order-tracker submissions awaiting exchange acknowledgement; null when unavailable or legacy.')
    pending_cancel_count: Optional[int] = Field(default=None, ge=0, description='Current order-tracker cancellations awaiting exchange confirmation; null when unavailable or legacy.')
    reason_codes: List[str]
    detail: str
    diagnosis: Optional[QuoteWaitDiagnosis] = Field(default=None,
                                                    description='Read-only local evidence for a missing side; null for working, idle, stale or legacy observations. Pending does not prove exchange admission.')


class QuoteActivity(APIModel):
    state: Literal['orders_working', 'one_sided', 'no_quotes', 'unavailable', 'idle']
    label: str
    detail: str
    fill_observation: Literal['fills_on_working_orders', 'no_fills_on_working_orders', 'not_applicable', 'unavailable']
    fill_observation_basis: Literal['current_working_orders'] = Field(description='Only current acknowledged working orders; not session fill history.')
    no_quote_seconds: Optional[float] = Field(ge=0, description='Continuously sampled absence of all working quotes; resets on gaps, restart or generation change.')
    warning_after_seconds: float = Field(ge=0, description='Deployment monitoring threshold; 0 disables warnings. Does not change trading limits.')
    warning_active: bool
    proposal_observed_at: Optional[UTCDateTime]
    sides: Dict[Literal['BUY', 'SELL'], QuoteSideActivity]


class InventoryReductionSide(APIModel):
    effect: Optional[Literal['OPEN', 'CLOSE']]
    target_leg: Literal['LONG', 'SHORT']
    owned_base: Optional[Decimal] = Field(ge=0)
    venue_base: Decimal = Field(ge=0)
    reserved_base: Decimal = Field(ge=0)
    available_base: Decimal = Field(ge=0)
    reason_code: Optional[str]


class InventoryReductionStatus(APIModel):
    mode: Literal['close_first']
    price_mode: Literal['breakeven']
    observed_at: Optional[UTCDateTime]
    stale: bool
    fee_ready: Optional[bool]
    sides: Dict[Literal['BUY', 'SELL'], InventoryReductionSide]


class MarketReadiness(APIModel):
    market: Literal["spot", "perpetual"]
    connector: str
    pair: str
    base_asset: Optional[str] = Field(default=None, description='Base asset of this observed pair; null for an unrecognized pair. Independent of readiness, never a reference-basket asset.')
    quote_asset: Optional[str] = Field(default=None, description='Quote asset of this observed pair; null for an unrecognized pair. Use balance.currency and fee.token for those observations.')
    ready: bool
    admitted: bool
    reference_price: Optional[Decimal]
    reason: Optional[str]
    quote_guard: Optional[QuoteGuardStatus] = None
    inventory_skew: Optional[InventorySkewStatus] = None
    spread_policy: Optional[SpreadPolicyStatus] = None
    inventory_reduction: Optional[InventoryReductionStatus] = Field(default=None,
                                                                    description='Last local reduction-capacity evaluation; null when disabled. Never order admission or current quote availability.')

    @model_validator(mode='before')
    @classmethod
    def observed_pair_assets(cls, value):
        if isinstance(value, dict):
            pair = value.get('pair')
            assets = _observed_pair_assets(pair) if isinstance(pair, str) and len(pair) <= 120 else (None, None)
            return {**value, 'base_asset': assets[0], 'quote_asset': assets[1]}
        return value


class FundingSyncStatus(APIModel):
    state: Literal["not_configured", "waiting", "backfilling", "observed", "unavailable"]
    account_id: Optional[str] = None
    environment: Optional[Literal["live", "demo"]] = None
    pairs: List[str] = Field(default_factory=list)
    covered_from_ms: Optional[int] = Field(default=None, description="Start of the verified bill-read interval; UTC epoch milliseconds.")
    covered_until_ms: Optional[int] = Field(default=None, description="Exclusive end of the committed interval; not lifetime-history coverage.")
    last_success_ms: Optional[int] = None
    backfill_pending: bool = False
    stale: bool = True
    history_gap_from_ms: Optional[int] = None
    history_gap_until_ms: Optional[int] = None
    error: Optional[str] = None
    legacy_history_unverified: Optional[bool] = None
    source: Literal["okx_account_bills"] = "okx_account_bills"


class DrawdownControllerStatus(APIModel):
    peak_quote: Optional[Decimal]
    pnl_quote: Optional[Decimal]
    drawdown_quote: Optional[Decimal]


class DrawdownStatus(APIModel):
    enabled: bool
    ready: bool
    stale: bool
    metric: Literal["covered_v2_report_drawdown"] = Field(description="Covered bot V2 report peak drawdown; not account equity or campaign profit.")
    reason_code: Optional[str]
    breached_controller_id: Optional[str] = None
    observed_at: Optional[UTCDateTime] = None
    global_pnl_quote: Optional[Decimal] = None
    global_peak_quote: Optional[Decimal] = None
    global_drawdown_quote: Optional[Decimal] = None
    max_global_drawdown_quote: Optional[Decimal]
    max_controller_drawdown_quote: Optional[Decimal]
    scope: Dict[str, MMDrawdownMarket]
    controllers: Dict[str, DrawdownControllerStatus]
    fees: Literal["executor_and_held_trade_quote_fees"]
    funding: Literal["excluded"]
    operator_action_required: bool


class SpotOutflowBinding(APIModel):
    account_id: str
    environment: Literal["live", "demo"]
    trading_pair: str


class SpotOutflowStatus(APIModel):
    ready: bool
    stale: bool
    buy_limit_enabled: bool = Field(default=True, strict=True,
                                    description='Whether the rolling USDT Spot BUY ceiling and its pacing are enforced.')
    buy_allowed: bool
    reason_code: Optional[str]
    observed_at: Optional[UTCDateTime]
    policy: SpotOutflowPolicy
    binding: Optional[SpotOutflowBinding]
    recorded_net_outflow_quote: Optional[Decimal]
    reserved_quote: Optional[Decimal]
    remaining_quote: Optional[Decimal]
    non_usdt_fees: Dict[str, Decimal]
    window_start_ms: Optional[int]
    window_end_ms: Optional[int]
    coverage_start_ms: Optional[int]
    fill_count: int
    pacing_window_ms: Optional[int] = None
    pacing_limit_quote: Optional[Decimal] = None
    next_buy_required_quote: Optional[Decimal] = None
    next_buy_at_ms: Optional[int] = None
    last_buy_denial: Optional[str] = None
    pending_terminal_orders: int = 0


class ActionAvailability(APIModel):
    allowed: bool
    reason_code: Optional[str] = None
    detail: str


class OperatorStatus(APIModel):
    state: Literal["unavailable", "needs_attention", "stopped", "preparing", "switching", "stopping", "waiting", "running"]
    label: str
    detail: str
    next_action: Literal["wait", "contact_support", "start", "monitor", "check_recovery"]


class ObservationStatus(APIModel):
    stale: bool
    session_matches: bool
    observed_at: Optional[UTCDateTime] = None
    reason_code: Optional[str] = None


class HaltCause(APIModel):
    reason_code: str
    current_reason_code: str
    category: Literal['technical', 'risk', 'shutdown', 'unknown']
    label: str
    detail: str
    occurred_at: Optional[UTCDateTime] = None
    revision: Optional[str] = None
    evidence_source: Literal['persisted', 'legacy_reason', 'unavailable']
    automatic_recovery_expected: bool
    cleanup_incomplete: bool
    runtime_reason_code: Optional[str] = None
    component: Optional[str] = None
    task: Optional[str] = None
    task_state: Optional[Literal['completed', 'failed', 'cancelled', 'stalled']] = None


class RecoverySummary(APIModel):
    halted: bool
    pending_mutations: bool
    next_action: Literal["none", "contact_support", "check_recovery", "wait"]
    detail: str
    reset_available: bool = False
    check_available: bool = False
    status_url: str = "/api/v1/admin/recovery"
    cause: Optional[HaltCause] = None


class AutomaticRecoveryStatus(APIModel):
    cold_recovery_supported: bool = False
    isolated: bool = False
    quarantined_orders: int = Field(default=0, ge=0, le=64)
    order_ids: List[str] = Field(default_factory=list, max_length=64, description="Complete isolated order scope when available.")
    retry_count: int = Field(default_factory=int, ge=0, description="Recovery retries scheduled during this incident.")
    admission_mode: Literal['paused', 'funded_spot_sell'] = 'paused'
    reserved_base: Dict[str, Decimal] = Field(default_factory=dict)
    reserved_quote_worst_case: Decimal = Decimal('0')
    phase: Literal['idle', 'reconciling', 'bootstrapping_recovery', 'waiting_for_readiness', 'settled_stopped', 'manual_required']
    reason_code: Optional[str] = None
    operator_required: bool = False
    stale: bool = False
    started_at: Optional[float] = None
    next_retry_at: Optional[float] = None
    last_progress_at: Optional[float] = None
    order_id: Optional[str] = None


class OrderRecoverySupervisorStatus(APIModel):
    order_id: str
    session_id: str


class StatusResponse(APIModel):
    overview: Optional[OverviewSupplement] = Field(default=None, description="Optional account/session reporting observations. Null if projection is unavailable; individual missing metrics remain null. Never controls trading.")
    automatic_recovery: Optional[AutomaticRecoveryStatus] = None
    order_recovery_supervisor: Optional[OrderRecoverySupervisorStatus] = Field(
        default=None, description="An active scoped Stop-to-Start attempt on this API process for the reported session.")
    quote_activity: Dict[Literal['spot', 'perpetual'], QuoteActivity] = Field(default_factory=dict)
    process_identity: Optional[RuntimeIdentity] = None
    owner_identity: Optional[RuntimeIdentity] = None
    observation: Optional[ObservationStatus] = None
    operator: Optional[OperatorStatus] = None
    actions: Dict[Literal["start", "switch", "stop"], ActionAvailability] = Field(default_factory=dict)
    recovery: Optional[RecoverySummary] = None
    session_configuration_url: Optional[str] = None
    spot_outflow: Optional[SpotOutflowStatus] = None
    drawdown: Optional[DrawdownStatus] = None
    service: Optional[ServiceStatus] = None
    funding_sync: Optional[FundingSyncStatus] = None
    bot_id: str
    desired_state: Literal["running", "stopped"]
    control_version: int
    acknowledged_version: int
    running: bool
    phase: str
    owner_available: bool
    heartbeat_age_seconds: Optional[float]
    session: Optional[SessionState] = None
    observed_session: Optional[SessionState] = None
    markets: List[MarketReadiness] = Field(default_factory=list)
    server_time: Optional[UTCDateTime] = None
    time_remaining_seconds: Optional[float] = None
    error: Optional[str] = None


class HistoryQuery(APIModel):
    market: Literal["spot", "perpetual", "all"] = "all"
    pair: Optional[str] = Field(default=None, max_length=120, pattern=r"^[A-Z0-9][A-Z0-9._]*-[A-Z0-9][A-Z0-9._]*$")
    from_time: Optional[UTCDateTime] = Field(default=None, alias="from")
    to_time: Optional[UTCDateTime] = Field(default=None, alias="to")
    limit: int = Field(default=100, ge=1, le=500)
    cursor: Optional[str] = Field(default=None, max_length=2048)

    def filters(self):
        for value in (self.from_time, self.to_time):
            if value is not None and value.tzinfo is None:
                raise ValueError("History timestamps require an explicit timezone")
        if self.from_time is not None and self.to_time is not None and self.from_time >= self.to_time:
            raise ValueError("History range must be non-empty and half-open")
        return dict(market=self.market, pair=self.pair, limit=self.limit, cursor=self.cursor,
                    start_ms=math.ceil(self.from_time.timestamp() * 1000) if self.from_time else None,
                    end_ms=math.ceil(self.to_time.timestamp() * 1000) if self.to_time else None)


class OrdersQuery(HistoryQuery):
    state: Literal["open", "closed", "all"] = "all"

    def filters(self):
        return {**super().filters(), "state": self.state}


class FillsQuery(HistoryQuery):
    order_id: Optional[str] = Field(default=None, min_length=1, max_length=128)

    def filters(self):
        return {**super().filters(), "order_id": self.order_id}


class OrderDetailQuery(APIModel):
    timeline_limit: int = Field(default=100, ge=1, le=500)


class OrderView(APIModel):
    id: str
    market: Literal["spot", "perpetual"]
    connector: str
    pair: str
    side: Optional[Literal["BUY", "SELL"]]
    amount: Decimal
    price: Decimal
    order_type: str
    position: Optional[str]
    leverage: int
    status: str
    creation_pending: bool
    exchange_order_id: Optional[str]
    created_at: UTCDateTime
    updated_at: UTCDateTime
    recorded_filled_amount: Optional[Decimal] = None
    recorded_remaining_amount: Optional[Decimal] = Field(default=None, description="Original amount minus recorded fills, not exchange resting quantity. Can remain positive after cancellation; null for provisional/inconsistent orders.")
    progress_basis: Optional[Literal["recorded_fills_only", "provisional_order", "inconsistent_recording"]] = None
    failure_reason: Optional[str] = Field(default=None, description="Verified order rejection reason, or null when evidence is unavailable.")
    exchange_error_code: Optional[str] = Field(default=None, description="Correlated exchange rejection code, or null when unavailable.")


class OrdersPage(APIModel):
    items: List[OrderView]
    next_cursor: Optional[str]


class OrderTimeline(APIModel):
    id: int
    timestamp: UTCDateTime
    status: str


class OrderDetail(APIModel):
    order: OrderView
    timeline: List[OrderTimeline]
    timeline_truncated: bool
    fills_url: str


class FeeAmount(APIModel):
    token: str
    amount: Decimal


class RecordedFee(APIModel):
    fee_type: Optional[str] = None
    percent: Decimal = Decimal("0")
    percent_token: Optional[str] = None
    flat_fees: List[FeeAmount] = Field(default_factory=list)


class FillView(APIModel):
    id: str
    order_id: str
    market: Literal["spot", "perpetual"]
    connector: str
    pair: str
    side: Literal["BUY", "SELL"]
    price: Decimal
    amount: Decimal
    timestamp: UTCDateTime
    leverage: int
    position: Optional[str]
    fee: RecordedFee
    fee_in_quote: Optional[Decimal]
    quote_currency: str
    conversion_status: Literal["recorded", "unavailable", "legacy_ambiguous"]


class FillsPage(APIModel):
    items: List[FillView]
    next_cursor: Optional[str]


class ReferencePairsQuery(APIModel):
    search: str = Field(default="", max_length=120, pattern=r"^[a-zA-Z0-9._-]*$")
    after: str = Field(default="", max_length=120, pattern=r"^[A-Z0-9._-]*$")
    limit: int = Field(default=100, ge=1, le=500)


class ReferencePairsResponse(APIModel):
    connector: Literal["okx"] = "okx"
    price_source: Literal["spot_order_book_midpoint"] = "spot_order_book_midpoint"
    items: List[str]
    next_after: Optional[str]
    observed_at: Optional[UTCDateTime]
    stale: bool


class MarketQuery(APIModel):
    market: Literal["spot", "perpetual", "all"] = "all"


class BalanceObservation(APIModel):
    currency: str
    cash_balance: Optional[Decimal]
    available_cash: Optional[Decimal]
    equity: Optional[Decimal]
    available_equity: Optional[Decimal]
    observed_at: UTCDateTime
    source: Literal["okx_account_balance"]
    connector: str
    stale: bool
    present_in_latest_snapshot: bool = True


class AccountBalances(APIModel):
    account_id: Optional[str]
    environment: str
    identity_verified: bool
    balances: List[BalanceObservation]


class BalancesResponse(APIModel):
    scope: Literal["account"] = "account"
    accounts: List[AccountBalances]
    server_time: UTCDateTime
    owner_available: bool


class BalanceChangesQuery(APIModel):
    period: Literal["days", "session"] = "days"
    start_day: Optional[date] = Field(default=None, alias="from", description="Inclusive local reporting date.")
    end_day: Optional[date] = Field(default=None, alias="to", description="Exclusive local reporting date.")

    @model_validator(mode="after")
    def validate_period(self):
        if self.period == "session" and (self.start_day is not None or self.end_day is not None):
            raise ValueError("Session balance comparisons do not accept reporting dates")
        return self


class BalanceChange(APIModel):
    currency: str
    opening_cash: Optional[str]
    opening_observed_at: Optional[UTCDateTime]
    closing_cash: Optional[str]
    closing_observed_at: Optional[UTCDateTime]
    delta_cash: Optional[str]
    reason_code: Optional[Literal["opening_missing", "closing_missing", "closing_stale"]]


class BalanceChangesResponse(APIModel):
    period: Literal["days", "session"]
    start_day: Optional[date]
    end_day: Optional[date]
    reporting_timezone: str
    session_id: Optional[str]
    session_started_at: Optional[UTCDateTime]
    account_id: Optional[str]
    environment: Optional[Literal["demo", "live"]]
    server_time: UTCDateTime
    flow_history: Literal["unverified"]
    reason_code: Optional[Literal["account_identity_unavailable", "session_unavailable", "opening_missing", "closing_missing"]]
    rows: List[BalanceChange]


class PositionObservation(APIModel):
    pair: str
    side: Literal["LONG", "SHORT"]
    amount: Decimal
    entry_price: Decimal
    unrealized_pnl: Decimal
    leverage: Decimal
    margin_mode: Optional[str] = None
    margin: Optional[Decimal] = None
    liquidation_price: Optional[Decimal] = None
    mark_price: Optional[Decimal] = None
    observed_at: Optional[UTCDateTime] = None
    stale: bool


class PositionMarket(APIModel):
    market: Literal["spot", "perpetual"]
    connector: str
    coverage: Literal["observed", "unavailable", "not_applicable"]
    observed_at: Optional[UTCDateTime] = None
    stale: bool = True
    source: Literal["okx_account_positions"] = "okx_account_positions"
    pair_observations: Dict[str, UTCDateTime] = Field(default_factory=dict)
    items: List[PositionObservation] = Field(default_factory=list)


class PositionsResponse(APIModel):
    markets: List[PositionMarket]
    server_time: UTCDateTime
    owner_available: bool


class PerformanceObservation(APIModel):
    controller_id: str
    connector: str
    pair: str
    market: Literal["spot", "perpetual"]
    observed_at: UTCDateTime
    source: Literal["v2_controller_report_cache"]
    valuation_basis: Literal["executor_and_position_hold_reports"]
    # Reuse the upstream report model; no second PnL calculation.
    report: PerformanceReport
    stale: bool

    @field_validator("report", mode="before")
    @classmethod
    def decode_persisted_close_type_keys(cls, value):
        # JSONB stringifies numeric enum map keys. Rehydrate the upstream enum
        # before its report model validates; do not recalculate performance.
        if isinstance(value, dict) and "close_type_counts" in value:
            value = {**value, "close_type_counts": {
                CloseType(int(key)) if isinstance(key, str) and key.isdecimal() else key: count
                for key, count in value["close_type_counts"].items()}}
        return value


class PerformanceMarket(APIModel):
    market: Literal["spot", "perpetual"]
    coverage: Literal["observed", "unavailable"]
    funding_status: Literal["not_applicable", "observed_only"]
    observations: List[PerformanceObservation]
    daily_statistics_url: str


class PerformanceResponse(APIModel):
    scope: Literal["controller_lifetime_and_active_exposure"] = "controller_lifetime_and_active_exposure"
    markets: List[PerformanceMarket]
    server_time: UTCDateTime
    owner_available: bool


class DailyQuery(MarketQuery):
    start_day: Optional[date] = Field(default=None, alias="from", description="Inclusive local reporting date; defaults to seven days before the exclusive end.")
    end_day: Optional[date] = Field(default=None, alias="to", description="Exclusive local reporting date; defaults to tomorrow. Maximum range: 90 days.")
    pair: Optional[str] = Field(default=None, max_length=120, pattern=r"^[A-Z0-9][A-Z0-9._]*-USDT$")


class DailyFee(APIModel):
    currency: str
    paid: Decimal
    rebates: Decimal
    net: Decimal


class DailyBucket(APIModel):
    day: date
    observed_at: UTCDateTime
    last_event_at: Optional[UTCDateTime]
    fill_count: int
    buy_volume_base: Decimal
    sell_volume_base: Decimal
    buy_volume_quote: Decimal
    sell_volume_quote: Decimal
    converted_fill_count: int
    unconverted_fill_count: int
    percentage_fee_fill_count: int
    fee_in_usdt: Optional[Decimal]
    fees: List[DailyFee]
    funding_paid: Optional[Decimal] = Field(description="Observed settlement payments; null when no settlement basis is recorded. Consult funding_sync coverage.")
    funding_received: Optional[Decimal] = Field(description="Observed settlement receipts; null when no settlement basis is recorded. Consult funding_sync coverage.")
    source: Literal["recorder_tables"] = "recorder_tables"


class DailyMarket(APIModel):
    market: Literal["spot", "perpetual"]
    connector: str
    funding_status: Literal["not_applicable", "observed_only"]
    days: List[DailyBucket]


class DailyBalance(APIModel):
    account_id: str
    environment: str
    currency: str
    reporting_timezone: str
    day: date
    observed_at: UTCDateTime
    updated_at: UTCDateTime
    connector: str
    source: str
    cash_balance: Optional[Decimal]
    available_cash: Optional[Decimal]
    equity: Optional[Decimal]
    available_equity: Optional[Decimal]


class DailyResponse(APIModel):
    start_day: date
    end_day: date
    reporting_timezone: str
    server_time: UTCDateTime
    freshness: Literal['fresh', 'stale'] = Field(default='fresh', description='Fresh database/cached observation or explicitly degraded last-good fallback. server_time remains the original database observation time.')
    observation_age_seconds: Optional[float] = Field(default=None, ge=0, lt=60, description='Age of a stale fallback; never more than 60 seconds from the original observation.')
    retry_after_seconds: Optional[int] = Field(default=None, ge=1, le=5, description='Suggested refresh delay for a stale fallback.')
    message: Optional[str] = None
    coverage: Literal["observed_recorder_events"]
    balance_scope: Literal["account_last_observed"]
    trade_storage_scale: Optional[int] = Field(default=None, description="PostgreSQL NUMERIC has no fixed storage scale.")
    funding_precision: Literal["decimal_bills_with_legacy_float"] = "decimal_bills_with_legacy_float"
    funding_sync: Optional[FundingSyncStatus] = None
    markets: List[DailyMarket]
    balances: List[DailyBalance]


class ReconciliationDifference(APIModel):
    kind: str
    local: Optional[str]
    exchange: Optional[str]
    order_id: Optional[str] = None
    fill_id: Optional[str] = None
    pair: Optional[str] = None
    side: Optional[str] = None


class ReconciliationMarket(APIModel):
    market: Literal["spot", "perpetual"]
    state: Literal["matched", "mismatch", "incomplete", "unavailable"]
    complete: bool
    local_observed_at: Optional[UTCDateTime]
    exchange_observed_at: Optional[UTCDateTime]
    orders_checked: int
    fills_checked: int
    positions_checked: int
    reasons: List[str]
    differences: List[ReconciliationDifference]


class ReconciliationReport(APIModel):
    scope: Literal["bot_owned_orders_and_configured_perpetual_exposure"] = "bot_owned_orders_and_configured_perpetual_exposure"
    state: Literal["not_checked", "checking", "matched", "mismatch", "incomplete", "unavailable"] = "not_checked"
    started_at: Optional[UTCDateTime] = None
    finished_at: Optional[UTCDateTime] = None
    markets: List[ReconciliationMarket] = Field(default_factory=list)


class ReconciliationReceipt(APIModel):
    id: str
    session_id: Optional[str] = Field(default=None, description='MM session when the check was requested. Null without a recorded session. The comparison still covers the requested account scope.')
    status: Literal["accepted", "applying", "succeeded", "failed"]
    payload: ReconciliationRequest
    created_at: UTCDateTime
    updated_at: UTCDateTime
    error: Optional[str] = None
    report: ReconciliationReport


class ReconciliationResponse(APIModel):
    check: Optional[ReconciliationReceipt] = None
    report: ReconciliationReport = Field(default_factory=ReconciliationReport)


class MMEventsQuery(APIModel):
    limit: int = Field(default=100, ge=1, le=500)
    cursor: Optional[str] = Field(default=None, max_length=2048)
    event_type: Optional[str] = Field(default=None, min_length=1, max_length=64)
    source: Optional[MMEventSource] = None
    exclude_event_type: Optional[str] = Field(default=None, min_length=1, max_length=64,
                                              description="Exclude this event type before pagination.")

    @model_validator(mode="after")
    def validate_event_filters(self):
        if self.exclude_event_type is not None and self.exclude_event_type == self.event_type:
            raise ValueError("Cannot include and exclude the same event type")
        return self


class MMEventView(APIModel):
    id: int
    bot_id: str
    session_id: str
    event_key: str
    event_type: str
    source: str
    principal: Optional[str]
    generation: int
    control_version: int
    old_profile: Optional[str]
    new_profile: Optional[str]
    payload: dict
    created_at: UTCDateTime


class MMEventsPage(APIModel):
    session_id: str
    history_complete: bool = Field(description="A recorded session-start configuration exists; guard changes are sampled observations.")
    coverage: Literal["recorded_transitions_since_migration"]
    items: List[MMEventView]
    next_cursor: Optional[str]


class LiquidityQuery(MarketQuery):
    session_id: Optional[str] = Field(default=None, min_length=1, max_length=128)


class LiquidityWorkingOrder(APIModel):
    side: Literal["BUY", "SELL"]
    price: Decimal
    remaining_quantity: Decimal
    remaining_notional: Decimal
    order_type: str
    state: Literal["OPEN", "PARTIALLY_FILLED"]


class LiquidityMarket(APIModel):
    connector: Optional[str]
    pair: Optional[str]
    valid: bool
    eligible: bool
    reason_code: Optional[str]
    best_bid: Optional[Decimal]
    best_ask: Optional[Decimal]
    bid_notional: Optional[Decimal]
    ask_notional: Optional[Decimal]
    spread_bps: Optional[Decimal]
    two_sided: bool
    observed_seconds: float
    eligible_seconds: float
    two_sided_seconds: float
    elapsed_seconds: float
    unknown_seconds: float
    two_sided_fraction_of_elapsed: Optional[float]
    buy_order_count: Optional[int] = Field(default=None, ge=0)
    sell_order_count: Optional[int] = Field(default=None, ge=0)
    working_orders_with_fills: Optional[int] = Field(default=None, ge=0)
    # Null means legacy/unavailable; [] is a fresh observation with no acknowledged own orders.
    working_orders: Optional[List[LiquidityWorkingOrder]] = None
    quote_activity: Optional[QuoteActivity] = None


class LiquidityResponse(APIModel):
    state: Literal["observed", "unavailable"]
    session_id: Optional[str]
    generation: Optional[int] = None
    profile_id: Optional[str] = None
    coverage_started_at: Optional[UTCDateTime] = None
    started_at: Optional[UTCDateTime] = None
    observed_at: Optional[UTCDateTime] = None
    ended_at: Optional[UTCDateTime] = None
    measurement: Literal["sampled_owner_observations"]
    markets: Dict[Literal["spot", "perpetual"], LiquidityMarket]
