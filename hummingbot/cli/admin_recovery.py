"""Admin-only review/confirm recovery handlers on the existing API worker."""
from typing import Annotated, Any, Dict, List, Literal, Optional

from aiohttp import web
from pydantic import Field, model_validator

from hummingbot.cli.admin_errors import request_id
from hummingbot.cli.admin_models import APIModel, HaltCause, UTCDateTime
from hummingbot.cli.api_documentation import api_operation
from hummingbot.core import drawdown_rearm
from hummingbot.core.halt_diagnostics import halt_cause
from hummingbot.core.recovery import (
    CLIENT_ORDER_ID_PATTERN,
    MAX_UNCERTAIN_REVIEW_ORDERS,
    recovery_blockers,
    uncertain_order_ids,
)
from hummingbot.core.recovery_messages import RECOVERY_MESSAGES
from hummingbot.model.bot_state_store import ControlConflict
from hummingbot.model.recovery_store import RecoveryStore

HARD_BLOCKERS = frozenset({'recovery_stop_required', 'recovery_stop_incomplete', 'recovery_not_halted',
                           'recovery_uncertain_order_scope',
                           'credential_operation_in_progress', 'recovery_pending_mutations',
                           'owner_unavailable', 'recovery_operation_in_progress'})


ClientOrderId = Annotated[str, Field(pattern=CLIENT_ORDER_ID_PATTERN)]


class RecoveryScope(APIModel):
    uncertain_order_id: Optional[ClientOrderId] = Field(
        default_factory=lambda: None,
        description='Exact client order ID for reviewing one expired uncertain OKX Spot order on a stopped session.')


class RecoveryQuery(RecoveryScope):
    uncertain_order_ids: Optional[str] = Field(default_factory=lambda: None, max_length=33 * MAX_UNCERTAIN_REVIEW_ORDERS - 1,
                                               description='Comma-separated client order IDs for reviewing the complete outstanding batch.')

    @model_validator(mode='after')
    def validate_scope(self):
        self.order_ids()
        return self

    def order_ids(self):
        batch = self.uncertain_order_ids.split(',') if self.uncertain_order_ids is not None else None
        return uncertain_order_ids(dict(uncertain_order_id=self.uncertain_order_id, uncertain_order_ids=batch))


class RecoveryCheckRequest(RecoveryScope):
    expected_version: int = Field(ge=0, strict=True)
    uncertain_order_ids: Optional[List[ClientOrderId]] = Field(
        default_factory=lambda: None, min_length=2, max_length=MAX_UNCERTAIN_REVIEW_ORDERS,
        description='Complete batch of distinct expired uncertain OKX Spot client order IDs on a stopped session.')

    @model_validator(mode='after')
    def validate_scope(self):
        uncertain_order_ids(self.model_dump())
        return self


class RecoveryResetRequest(RecoveryCheckRequest):
    check_id: str = Field(min_length=1, max_length=128, strict=True)
    confirmation_token: str = Field(pattern=r'^[a-f0-9]{32}$', strict=True)
    confirm_order_changes: bool = Field(default=False, strict=True,
                                        description='True after reviewing proposed_order_changes, proposed_uncertain_order, proposed_uncertain_orders or pending fill application.')


class SpotOutflowQuery(APIModel):
    buy_limit: Literal['enable', 'disable'] = Field(
        default_factory=lambda: None,
        description='Switch only the rolling USDT Spot BUY limit and pacing. Omit to review a deployed amount change.')


class SpotOutflowReview(SpotOutflowQuery):
    expected_version: int = Field(ge=0, strict=True)
    expected_catalogue_hash: str = Field(pattern=r'^[a-f0-9]{64}$')
    review_id: str = Field(pattern=r'^[a-f0-9]{64}$')
    environment: Literal['demo', 'live']
    trading_pair: str
    window_seconds: int = Field(gt=0, strict=True)
    previous_limit_quote: str
    limit_quote: str


class SpotOutflowConfirmation(SpotOutflowReview):
    confirm: bool = Field(strict=True, description='Must be true to apply the reviewed Spot BUY limit change.')

    @model_validator(mode='after')
    def require_confirmation(self):
        if not self.confirm:
            raise ValueError('Explicit confirmation required')
        return self


class SpotOutflowReceipt(SpotOutflowReview):
    id: str
    effective_version: int


class DrawdownRearmCheckRequest(APIModel):
    expected_version: int = Field(ge=0, strict=True)
    expected_catalogue_hash: Optional[str] = Field(
        default_factory=lambda: None, pattern=r'^[a-f0-9]{64}$',
        description='Hash from /profiles to review and explicitly apply the deployed Demo controller drawdown limit.')


class DrawdownRearmRequest(DrawdownRearmCheckRequest):
    check_id: str = Field(min_length=1, max_length=128, strict=True)
    confirmation_token: str = Field(pattern=r'^[a-f0-9]{32}$', strict=True)


class RecoveryBlocker(APIModel):
    code: str
    detail: str
    next_action: str


class RecoveryPositionValues(APIModel):
    side: Literal['BUY', 'SELL']
    amount: str
    volume_traded_quote: str
    breakeven_price: str
    realized_pnl_quote: str
    unrealized_pnl_quote: str
    cum_fees_quote: str


class RecoveryPositionRepair(APIModel):
    id: str
    controller_id: str
    connector: Literal['okx', 'okx_perpetual']
    pair: str
    before: RecoveryPositionValues
    after: RecoveryPositionValues
    valuation_basis: Literal['reconstructed_average_entry_not_live_pnl']


class RecoveryOrderMetadata(APIModel):
    status: Literal['BuyOrderCreated', 'SellOrderCreated', 'OrderCancelled', 'PendingBuy', 'PendingSell', 'OrderFailure']
    attempt_state: Literal['acknowledged', 'uncertain', 'terminal', 'prepared', 'rejected']
    tracked: bool


class RecoveryOrderRepair(APIModel):
    id: str
    connector: Literal['okx', 'okx_perpetual']
    pair: str
    exchange_order_id: Optional[str]
    side: Literal['BUY', 'SELL']
    position: Literal['NIL', 'OPEN', 'CLOSE']
    amount: str
    price: str
    terminal_timestamp: int = Field(ge=0, description='Native cancellation or last local unsent update timestamp in epoch milliseconds.')
    before: RecoveryOrderMetadata
    after: RecoveryOrderMetadata
    evidence: Literal['native_canceled_zero_fill', 'recorded_cancel_zero_fill', 'prepared_no_transport']


class RecoveryUncertainOrderRepair(APIModel):
    id: str
    connector: Literal['okx']
    pair: str
    side: Literal['BUY', 'SELL']
    amount: str
    price: str
    deadline_ms: int = Field(ge=0, description='Original authenticated request deadline in epoch milliseconds.')
    before: Literal['PendingBuy', 'PendingSell']
    after: Literal['OrderFailure']
    evidence: Literal['expired_submission_and_reconciled_exchange']


class RecoveryOperation(APIModel):
    id: str
    action: Literal['recovery_check', 'recovery_reset', 'drawdown_rearm_check', 'drawdown_rearm']
    status: Literal['accepted', 'applying', 'succeeded', 'failed']
    stage: str
    label: str
    detail: str
    can_recover: bool
    blockers: List[RecoveryBlocker] = Field(default_factory=list)
    proposed_changes: List[RecoveryPositionRepair] = Field(default_factory=list)
    repaired_positions: List[RecoveryPositionRepair] = Field(default_factory=list)
    proposed_order_changes: List[RecoveryOrderRepair] = Field(default_factory=list)
    repaired_orders: List[RecoveryOrderRepair] = Field(default_factory=list)
    proposed_uncertain_order: Optional[RecoveryUncertainOrderRepair] = Field(default_factory=lambda: None)
    repaired_uncertain_order: Optional[RecoveryUncertainOrderRepair] = Field(default_factory=lambda: None)
    proposed_uncertain_orders: List[RecoveryUncertainOrderRepair] = Field(default_factory=list)
    repaired_uncertain_orders: List[RecoveryUncertainOrderRepair] = Field(default_factory=list)
    confirmation_token: Optional[str] = None
    expires_at: Optional[UTCDateTime] = None
    verification: Dict[str, Any] = Field(default_factory=dict)
    trading_state: Literal['stopped'] = 'stopped'
    created_at: UTCDateTime
    updated_at: UTCDateTime


class RecoveryOverview(APIModel):
    halted: bool
    control_version: int
    check_available: bool
    reset_available: bool
    blockers: List[RecoveryBlocker]
    operation: Optional[RecoveryOperation] = None
    cause: Optional[HaltCause] = None


def blocker(code):
    action, detail = RECOVERY_MESSAGES.get(code, ('contact_support', 'Technical review is required before recovery.'))
    return dict(code=code, detail=detail, next_action=action)


def operation_response(row, actor):
    report = row.get('result') or {}
    stage = report.get('stage', 'queued')
    labels = {'queued': ('Recovery queued', 'Wait for the trading service to check this request.'),
              'checking_exchange': ('Checking recovery', 'Checking saved history against the exchange. Trading remains stopped.'),
              'checking_exchange_segment': ('Checking recovery in batches', 'Verification is incomplete. More exchange history is being checked; trading remains stopped.'),
              'waiting_for_exchange': ('Waiting for exchange verification', 'The exchange read will be retried from saved progress. Trading remains stopped.'),
              'waiting_for_credentials': ('Waiting for exchange credentials', 'Recovery will retry loading credentials and resume saved verification. Trading remains stopped.'),
              'waiting_for_storage': ('Waiting for PostgreSQL', 'Recovery will retry PostgreSQL work from saved progress. Trading remains stopped.'),
              'revalidating': ('Recovering', 'Rechecking the reviewed plan before applying verified repairs.'),
              'review_required': ('Ready for review', 'Review the proposed repairs, then confirm recovery. Trading will stay stopped.'),
              'rearmed': ('Drawdown re-armed', 'Trading remains stopped. Start a new session separately when ready.'),
              'blocked': ('Recovery blocked', 'Resolve the listed reasons before running a new recovery check.'),
              'recovered': ('Recovery complete', 'Trading remains stopped. Start a new session separately when ready.')}
    label, detail = labels.get(stage, labels['blocked'])
    if stage == 'review_required' and row['action'] == drawdown_rearm.CHECK:
        label, detail = 'Ready for drawdown review', 'Review the current drawdown before confirming re-arm. Trading will stay stopped.'
    can_recover = bool(report.get('can_recover'))
    token = report.get('confirmation_token')
    if (can_recover or token) and not RecoveryStore.preview_actor_matches(row, actor, uncertain_order_ids(row.get('payload') or {})):
        detail = 'The administrator who requested this review can confirm it.'
        can_recover, token = False, None
    return RecoveryOperation(id=row['id'], action=row['action'], status=row['status'], stage=stage,
                             label=label, detail=detail, can_recover=can_recover,
                             blockers=[blocker(code) for code in report.get('blockers', [])],
                             proposed_changes=report.get('proposed_changes', []), repaired_positions=report.get('repaired_positions', []),
                             proposed_order_changes=report.get('proposed_order_changes', []), repaired_orders=report.get('repaired_orders', []),
                             proposed_uncertain_order=report.get('proposed_uncertain_order'),
                             repaired_uncertain_order=report.get('repaired_uncertain_order'),
                             proposed_uncertain_orders=report.get('proposed_uncertain_orders', []),
                             repaired_uncertain_orders=report.get('repaired_uncertain_orders', []),
                             confirmation_token=token, expires_at=report.get('expires_at'),
                             verification=report.get('verification', {}), created_at=row['created_at'], updated_at=row['updated_at'])


class AdminRecoveryAPI:
    def recovery_store(self):
        if self.host is None or self.host.store is None:
            raise ControlConflict('owner_unavailable', code='owner_unavailable')
        return RecoveryStore(self.host.store)

    @api_operation(operation_id='getRecovery', summary='Read recovery blockers and the latest reviewed operation',
                   tag='Recovery', response_model=RecoveryOverview, query_model=RecoveryQuery)
    async def recovery(self, request):
        query = self.query(request, RecoveryQuery)
        return await self._recovery_overview(query.order_ids(), request['admin_principal'])

    @api_operation(operation_id='reviewSpotOutflowLimit', summary='Review a Spot BUY limit change while stopped',
                   tag='Recovery', response_model=SpotOutflowReview, query_model=SpotOutflowQuery)
    async def spot_outflow_review(self, request):
        query = self.query(request, SpotOutflowQuery)
        review = await self.run_database(self.storage().review_outflow_limit, await self.deployed_profiles(),
                                         request['admin_principal'], query.buy_limit)
        return web.json_response(SpotOutflowReview.model_validate(review).model_dump(mode='json', exclude_unset=True))

    @api_operation(operation_id='confirmSpotOutflowLimit', summary='Adopt the reviewed Spot limit and remain stopped',
                   tag='Recovery', request_model=SpotOutflowConfirmation, response_model=SpotOutflowReceipt,
                   headers=('Idempotency-Key',))
    async def spot_outflow_confirm(self, request):
        payload = await self.access_body(request, SpotOutflowConfirmation)
        key = request.headers.get('Idempotency-Key', '')
        if not 1 <= len(key) <= 128 or any(not 33 <= ord(character) <= 126 for character in key):
            raise ValueError('Idempotency-Key is required')

        async def submit(catalogue):
            return await self.run_control_database(self.storage().confirm_outflow_limit, key, payload.model_dump(exclude_unset=True),
                                                   catalogue, request['admin_principal'], request_id(request))

        result = await submit(self.catalogue)
        if result is None:
            result = await submit(await self.deployed_profiles())
        return web.json_response(SpotOutflowReceipt.model_validate(result).model_dump(mode='json', exclude_unset=True))

    @api_operation(operation_id='getDrawdownRearm', summary='Read the Demo drawdown re-arm prerequisites and latest review',
                   tag='Recovery', response_model=RecoveryOverview)
    async def drawdown_rearm_status(self, request):
        return await self._recovery_overview((), request['admin_principal'], drawdown=True)

    async def _recovery_overview(self, identities, actor, *, drawdown=False):
        store = self.recovery_store()
        state = await self.run_database(store.state.read)
        if state is None:
            raise ControlConflict('owner_unavailable', code='owner_unavailable')
        codes = drawdown_rearm.blockers(state) if drawdown else recovery_blockers(state, uncertain_ids=identities)
        if identities and not await self.run_database(store.uncertain_orders_pending, identities):
            codes.append('recovery_uncertain_order_scope')
        age = state.get('heartbeat_age_s')
        if not state.get('owner_uuid') or age is None or not 0 <= float(age) <= 5:
            codes.append('owner_unavailable')
        if (state['recovery_state'] or {}).get('recovery_operation'):
            codes.append('recovery_operation_in_progress')
        row = await self.run_database(store.latest, uncertain_ids=identities, drawdown=drawdown, actor=actor)
        operation = operation_response(row, actor) if row else None
        reset = bool(operation and operation.can_recover and operation.expires_at is not None
                     and operation.expires_at.timestamp() > float(state['database_now'])
                     and row['expected_version'] == state['control_version']
                     and store._same_owner(state, row['result']['_private']) and not codes)
        check_allowed = not codes if identities or drawdown else not any(code in HARD_BLOCKERS for code in codes)
        model = RecoveryOverview(halted=bool((state['recovery_state'] or {}).get('halt')),
                                 cause=halt_cause(state['recovery_state'] or {}),
                                 control_version=state['control_version'], check_available=check_allowed, reset_available=reset,
                                 blockers=[blocker(code) for code in sorted(set(codes))], operation=operation)
        return web.json_response(model.model_dump(mode='json'))

    @api_operation(operation_id='checkRecovery', summary='Check stopped history and preview verified repairs; does not clear HALT',
                   tag='Recovery', request_model=RecoveryCheckRequest, response_model=RecoveryOperation,
                   status=202, headers=('Idempotency-Key',))
    async def recovery_check(self, request):
        return await self._recovery_request(request, RecoveryCheckRequest, 'recovery_check')

    @api_operation(operation_id='resetRecovery', summary='Revalidate and apply the reviewed technical recovery; leaves trading stopped',
                   tag='Recovery', request_model=RecoveryResetRequest, response_model=RecoveryOperation,
                   status=202, headers=('Idempotency-Key',))
    async def recovery_reset(self, request):
        return await self._recovery_request(request, RecoveryResetRequest, 'recovery_reset')

    @api_operation(operation_id='checkDrawdownRearm', summary='Verify stopped Demo ledger, exchange exposure and current drawdown',
                   tag='Recovery', request_model=DrawdownRearmCheckRequest, response_model=RecoveryOperation,
                   status=202, headers=('Idempotency-Key',))
    async def drawdown_rearm_check(self, request):
        return await self._recovery_request(request, DrawdownRearmCheckRequest, drawdown_rearm.CHECK)

    @api_operation(operation_id='confirmDrawdownRearm', summary='Recheck drawdown, re-arm the existing limits and leave Demo stopped',
                   tag='Recovery', request_model=DrawdownRearmRequest, response_model=RecoveryOperation,
                   status=202, headers=('Idempotency-Key',))
    async def drawdown_rearm_confirm(self, request):
        return await self._recovery_request(request, DrawdownRearmRequest, drawdown_rearm.REARM)

    async def _recovery_request(self, request, model, action):
        payload = await self.access_body(request, model)
        key = request.headers.get('Idempotency-Key', '')
        if not 1 <= len(key) <= 128 or any(not 33 <= ord(character) <= 126 for character in key):
            raise ValueError('Idempotency-Key is required')
        actor = request['admin_principal']
        values = payload.model_dump(exclude_unset=True)
        if action in drawdown_rearm.ACTIONS:
            if catalogue_hash := values.get('expected_catalogue_hash'):
                catalogue = await self.deployed_profiles()
                if catalogue.catalogue_hash() != catalogue_hash:
                    raise ControlConflict('Drawdown catalogue changed. Refresh the deployed profiles.', code='catalogue_changed')
                values['deployed_drawdown_policy'] = catalogue.drawdown_policy()
            else:
                values.pop('expected_catalogue_hash', None)
        row = await self.run_control_database(self.recovery_store().request, action,
                                              key, values, actor, request_id(request))
        return web.json_response(operation_response(row, actor).model_dump(mode='json'), status=202)

    @api_operation(operation_id='getRecoveryOperation', summary='Read exact recovery progress or outcome without contacting the exchange',
                   tag='Recovery', response_model=RecoveryOperation, path_parameters=('operation_id',))
    async def recovery_operation(self, request):
        identity = request.match_info['operation_id']
        if not 1 <= len(identity) <= 128:
            raise ValueError('Invalid recovery operation identity')
        row = await self.run_database(self.recovery_store().get, identity)
        if row is None:
            raise web.HTTPNotFound()
        return web.json_response(operation_response(row, request['admin_principal']).model_dump(mode='json'))
