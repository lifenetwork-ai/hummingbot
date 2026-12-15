"""One process-level send gate for the single PostgreSQL bot.

The connector persists an intent, and REST rechecks ownership after throttling and
authentication, immediately before transport. Only the reviewed OKX connectors are
enabled for the service. Legacy tests/tooling without PG retain existing behavior.
"""
import asyncio
import logging
from contextlib import AsyncExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from decimal import Decimal

from hummingbot.client.config.runtime_config import postgres_requested
from hummingbot.core.balance_verifier import BalanceVerifier
from hummingbot.core.engine_diagnostics import trace_runtime

_guard = None
_admission = ContextVar("order_admission", default=None)
SUPPORTED_CONNECTORS = ("okx", "okx_perpetual")
MAKER_REPRICE_REASONS = ("exchange_price_limit", "level_price_occupied", "order_size_rejected")
_session_scope = ContextVar("mm_order_session_scope", default=None)
_quote_level_scope = ContextVar("mm_order_quote_level", default=None)
_executor_scope = ContextVar("mm_order_executor", default=None)


@dataclass(slots=True)
class AdmissionSnapshot:
    """Observations only. A decision is never cached or shared across gates."""
    order: object = None
    controllers: tuple | None = None
    reductions: dict = field(default_factory=dict)
    dispatch: bool = False
    balances: dict = field(default_factory=dict)

    def resolve(self, load, connector, pair):
        if self.controllers is None:
            self.controllers = tuple(load())
        return next((value for value in self.controllers
                     if (value.config.connector_name, value.config.trading_pair) == (connector.name, pair)), None)

    def reduction_for(self, controller):
        key = controller.config.id
        if key not in self.reductions:
            self.reductions[key] = controller._reduction_runtime()
        return self.reductions[key]


@contextmanager
def admission_snapshot(order, *, dispatch=False):
    """Share observations only across synchronous checks of one order at one gate."""
    scope = AdmissionSnapshot(order, dispatch=dispatch)
    token = _admission.set(scope)
    try:
        yield
    finally:
        # A task created during a callback may have inherited the context.
        # Never let it retain a previous decision's observations.
        scope.order = None
        scope.controllers = None
        scope.reductions.clear()
        scope.balances.clear()
        _admission.reset(token)


def admission_balance(connector, asset):
    """Never reuse a pre-commit wallet sample for the final dispatch check."""
    scope = _admission.get()
    if scope is None or scope.order is None:
        return BalanceVerifier.capture(connector, asset, admission=True)
    key = (id(connector), asset)
    if key not in scope.balances:
        scope.balances[key] = BalanceVerifier.capture(connector, asset, admission=True)
    return scope.balances[key]


def current_dispatch_order():
    """Only this exact order is still local inside the synchronous post-marker gate."""
    scope = _admission.get()
    return scope.order if scope is not None and scope.dispatch else None


def admission_observations(order):
    scope = _admission.get()
    return scope if scope is not None and order is not None and scope.order is order else AdmissionSnapshot(order)


@contextmanager
def session_order_scope(session_id, generation, *, level_id=None, executor=None):
    """Carry executor authority into connector tasks, including delayed retries."""
    token = _session_scope.set((session_id, generation) if session_id is not None else None)
    level_token = _quote_level_scope.set(level_id if session_id is not None else None)
    executor_token = _executor_scope.set(executor)
    try:
        yield
    finally:
        _session_scope.reset(token)
        _quote_level_scope.reset(level_token)
        _executor_scope.reset(executor_token)


def current_session_scope():
    return _session_scope.get()


def current_quote_level():
    return _quote_level_scope.get()


def current_executor_scope():
    return _executor_scope.get()


class SubmissionBlocked(RuntimeError):
    pass


class CancelNotDispatched(SubmissionBlocked):
    """The owner check prevented the cancel request from reaching the exchange."""


class SessionSubmissionBlocked(SubmissionBlocked):
    """A stopped/superseded session or shutdown no longer permits submission."""


class MarketReadinessBlocked(SubmissionBlocked):
    """Required market/data/exposure readiness currently prevents submission."""


class MarketDataOrderWait(MarketReadinessBlocked):
    """An unsent managed maker quote needs fresh controller admission."""


class PositionCheckpointOrderWait(MarketReadinessBlocked):
    """An unsent Spot maker SELL is waiting for a fresh position checkpoint."""


class IntentAdmissionBusy(MarketReadinessBlocked):
    """Initial ownership fence contended, with a confirmed unsent rollback."""

    def __init__(self, message, *, cancellation=None, ownership_evidence=None):
        super().__init__(message)
        self.cancellation = cancellation
        self.ownership_evidence = ownership_evidence


class SpotOutflowBlocked(MarketReadinessBlocked):
    """The current cash BUY cannot fit within its unchanged outflow cap."""


class SpotOutflowPending(MarketReadinessBlocked):
    """Cash BUY waits for clock catch-up or proof of a prior order's outcome."""


class QuoteRefreshRequired(SubmissionBlocked):
    """The fresh pre-transport spread check rejected a configured entry quote."""


def submission_block_log_context(error_type, error_message=None):
    """Classify the existing failure-event type; unknown failures stay errors."""
    if error_type == "SpotOutflowPending" and error_message == "spot_outflow_reconciling":
        return logging.WARNING, "spot_outflow_reconciling"
    if error_type == "QuoteRefreshRequired" and error_message in MAKER_REPRICE_REASONS:
        return logging.WARNING, error_message
    return {
        "SessionSubmissionBlocked": (logging.INFO, "session_submission_closed"),
        "MarketReadinessBlocked": (logging.WARNING, "market_not_ready"),
        "MarketDataOrderWait": (logging.WARNING, "market_not_ready"),
        "PositionCheckpointOrderWait": (logging.WARNING, "position_checkpoint_order_wait"),
        "IntentAdmissionBusy": (logging.WARNING, "intent_admission_busy"),
        "SpotOutflowBlocked": (logging.WARNING, "spot_outflow_limit"),
        "SpotOutflowPending": (logging.WARNING, "spot_outflow_projection_catching_up"),
        "QuoteRefreshRequired": (logging.WARNING, "spread_policy_quote_rejected"),
        "SubmissionBlocked": (logging.ERROR, "submission_safety_blocked"),
        "OwnershipLost": (logging.ERROR, "ownership_lost"),
    }.get(error_type)


def install_guard(guard) -> None:
    global _guard
    _guard = guard


def active_guard():
    if not postgres_requested():
        return None
    if _guard is None:
        raise SubmissionBlocked("PostgreSQL trading requires the service ownership gate.")
    return _guard


async def before_order(connector, order) -> None:
    guard = active_guard()
    if guard is not None:
        await guard.admit_order(connector, order)


async def before_rest(request):
    if not postgres_requested() or not request.is_auth_required or request.method.value in ("GET", "HEAD"):
        return None
    guard = active_guard()
    token = await guard.authorize_rest(request)
    guard.transport_started()
    return guard, token, request


async def after_rest(context, response) -> None:
    if context is not None:
        guard, token, request = context
        if token is not None:
            await guard.finish_account_mutation(token, response)
        else:
            await guard.record_transport_receipt(request, response)


async def failed_rest(context) -> None:
    if context is not None:
        guard, token, request = context
        async with guard.order_write_scope():
            if token is not None:
                await guard.account_mutation_failed(token)
            else:
                await guard.mutation_transport_failed(request)


def completed_rest(context) -> None:
    if context is not None:
        context[0].transport_finished()


def unresolved_submission(client_order_id):
    """Repeated not-found is not terminal evidence for an ambiguous native send."""
    return postgres_requested() and _guard is not None and client_order_id in _guard.sent_intents


def no_ack_or_fill(order):
    return (not order.exchange_order_id and not order.order_fills
            and order.executed_amount_base == 0 and order.executed_amount_quote == 0)


def has_rejection_proof(owner, order):
    """Exact owner evidence of no send or a correlated, committed exchange rejection."""
    if owner is None or owner.lost or order is None:
        return False
    identity = order.client_order_id
    return ((owner.unsent_rejections.get(identity) is order or owner.exchange_rejections.get(identity) is order)
            and identity not in owner.sent_intents and identity not in owner.active_intents
            and no_ack_or_fill(order))


def proved_zero_fill_rejection(order):
    return postgres_requested() and has_rejection_proof(_guard, order) and order.is_failure


def managed_terminal_order(order):
    return postgres_requested() and _guard is not None and getattr(order, '_managed_recovery_order', False) is True


def acknowledged_managed_order(order):
    return (managed_terminal_order(order) and bool(order.exchange_order_id)
            and not order.is_pending_create and not unresolved_submission(order.client_order_id))


def scoped_sell_wait(connector_name, pair):
    if (connector_name == 'okx' and postgres_requested() and _guard is not None
            and getattr(_guard, 'scoped_recovery_enabled', False) is True):
        recovery = _guard.automatic_recovery
        if recovery.isolated:
            return recovery.sell_wait_reason(pair)
    return None


def recovery_side_permitted(connector_name, side):
    """Proposal filtering only; both durable send gates remain authoritative."""
    if not postgres_requested() or _guard is None or getattr(_guard, 'scoped_recovery_enabled', False) is not True:
        return True
    recovery = _guard.automatic_recovery
    if not recovery.active:
        return True
    return recovery.isolated and connector_name == 'okx' and side.name == 'SELL'


@trace_runtime('order.proof', order_parameter='order')
async def verify_terminal_update(connector, order, update):
    return await _guard.automatic_recovery.terminal_update(connector, order, update)


def terminal_proof_conflict(reason):
    _guard.require_recovery(reason)


async def cancel_failed(connector, order):
    guard = _guard
    if not postgres_requested() or guard is None:
        return False
    if guard.consume_handled_cancel_failure(order.client_order_id):
        return True
    async with guard.order_write_scope():
        return _guard is not guard or await guard.cancel_failed(connector, order)


def order_failed(connector, order, exception=None) -> bool:
    """Return true only when a managed transport may still have venue effects."""
    if postgres_requested() and _guard is not None:
        if exception is None:
            return bool(_guard.order_failed(connector, order))
        else:
            return bool(_guard.order_failed(connector, order, exception))
    return False


def confirmed_rejected_create(connector, order):
    """Only the original native create may publish a failure after cancellation."""
    guard = _guard
    return (postgres_requested() and has_rejection_proof(guard, order)
            and guard.pending_local_create(connector, order))


async def resolve_order_failure(connector, order, exception=None) -> bool:
    guard = _guard
    if not postgres_requested() or guard is None:
        return False
    if confirmed_rejected_create(connector, order):
        return False  # The final send gate already retired this intent.
    # A second cancellation can interrupt the wait for the writer. Retry only
    # acquisition, never the write, and retain the original submit task identity.
    cancelled = None
    async with AsyncExitStack() as stack:
        while _guard is guard:
            try:
                await stack.enter_async_context(guard.order_write_scope())
                break
            except asyncio.CancelledError as error:
                cancelled = error
        unresolved = _guard is not guard or await guard.resolve_order_failure(connector, order, exception)
    if cancelled is not None:
        raise cancelled
    return _guard is not guard or unresolved


def fill_committed(row) -> None:
    if postgres_requested() and _guard is not None:
        _guard.fill_committed(row)


def spot_outflow_creation_committed(engine, connector, event):
    outflow = getattr(_guard, 'spot_outflow', None)
    if outflow is not None and _guard.engine is engine and postgres_requested():
        outflow.creation_committed(connector, event)


def spot_outflow_terminal_committed(connector, order):
    outflow = getattr(_guard, 'spot_outflow', None)
    if outflow is not None and postgres_requested():
        outflow.terminal_committed(connector, order)


def spot_buy_preview(connector, amount, price, quote_scope=None, *, planned_quote=Decimal(0)):
    """Return the proposed quote cost and any denial reason."""
    if not postgres_requested() or _guard is None or _guard.spot_outflow is None:
        return Decimal(0), None
    return _guard.spot_outflow.preview_with_reason(connector, amount, price, quote_scope, planned_quote=planned_quote)


def fence_session(session) -> None:
    guard = active_guard()
    if guard is not None:
        guard.fence_session(session)
