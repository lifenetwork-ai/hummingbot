"""One process-level send gate for the single PostgreSQL bot.

The connector persists an intent, and REST rechecks ownership after throttling and
authentication, immediately before transport. Only the reviewed OKX connectors are
enabled for the service. Legacy tests/tooling without PG retain existing behavior.
"""
import asyncio
import logging
from contextlib import AsyncExitStack, contextmanager
from contextvars import ContextVar
from decimal import Decimal

from hummingbot.client.config.runtime_config import postgres_requested
from hummingbot.connector.okx_scope import OKX_CONNECTORS
from hummingbot.core.admission_snapshot import (  # noqa: F401
    AdmissionSnapshot,
    SpotReceipt,
    admission_observations,
    admission_snapshot,
    current_dispatch_order,
)
from hummingbot.core.balance_verifier import BalanceVerifier
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.engine_diagnostics import trace_runtime
from hummingbot.core.spot_wallet_policy import BuyObligations

_guard = None
SUPPORTED_CONNECTORS = OKX_CONNECTORS
MAKER_REPRICE_REASONS = ("exchange_price_limit", "level_price_occupied", "order_size_rejected")
_session_scope = ContextVar("mm_order_session_scope", default=None)
_quote_level_scope = ContextVar("mm_order_quote_level", default=None)
_executor_scope = ContextVar("mm_order_executor", default=None)


def admission_connectors(connector, connectors):
    """Use the full owner wallet even when a controller only exposes its own market."""
    owned = getattr(_guard, 'connectors', None)
    if isinstance(owned, dict) and owned.get(getattr(connector, 'name', None)) is connector:
        return owned
    return connectors


def admission_balance(connector, asset, *, connectors=None):
    """Never reuse a pre-commit wallet sample for the final dispatch check."""
    return BalanceVerifier.for_account(connector, asset, connectors)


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
    # Record the decision on this attempt. Owner readiness fields are shared
    # and another order can overwrite them while rejection is being committed.
    blocked_gate: str | None = None
    blocked_reason: str | None = None
    wallet_pending: int | None = None


class CancelNotDispatched(SubmissionBlocked):
    """The owner check prevented the cancel request from reaching the exchange."""


class SessionSubmissionBlocked(SubmissionBlocked):
    """A stopped/superseded session or shutdown no longer permits submission."""


class MarketReadinessBlocked(SubmissionBlocked):
    """Required market/data/exposure readiness currently prevents submission."""

    wallet_rechecks = ()


class MarketDataOrderWait(MarketReadinessBlocked):
    """An unsent managed maker quote needs fresh controller admission."""

    fill_recheck: asyncio.Event | None = None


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

    terminal_recheck: asyncio.Event | None = None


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


def recovery_polls_order(connector, order):
    """A cancel without a venue ID does not settle an uncertain create."""
    if not (order.is_pending_create or (order.is_pending_cancel_confirmation and not order.exchange_order_id)):
        return False
    if (_guard is None
            or getattr(_guard, 'scoped_recovery_enabled', False) is not True or not postgres_requested()
            or _guard.connectors.get(connector.name) is not connector):
        return False
    recovery = _guard.automatic_recovery
    return recovery.isolated and order.client_order_id in recovery.quarantined


def no_ack_or_fill(order):
    """Include proof received before tracker application, without creating evidence."""
    evidence = getattr(order, '_recovery_evidence', None)
    return (getattr(order, 'current_state', None) not in (OrderState.OPEN, OrderState.PARTIALLY_FILLED, OrderState.FILLED)
            and order.exchange_order_id is None and not order.order_fills
            and not getattr(order, 'last_venue_update_ms', None)
            and not getattr(order, '_managed_terminal_proved', False)
            and (evidence is None or not evidence.has_observation)
            and order.executed_amount_base == 0 and order.executed_amount_quote == 0)


def _spot_wallet_owner(connector):
    owner = _guard
    if (owner is None or not postgres_requested() or connector.name != 'okx'
            or owner.connectors.get('okx') is not connector or owner.lost or not owner.allow_new_orders
            or owner.automatic_recovery.active):
        return None
    return owner


def _spot_retention_owner(connector, session_id, generation):
    return _spot_wallet_owner(connector) if session_id and generation is not None else None


def retained_spot_buy_cost(connector, orders, session_id, generation, buy_notional, *, local_entries=None,
                           retired_buys=None, inventory_headroom=None, filled_buys=()):
    """Only the current owner can attest to the original funded Spot entries."""
    owner = _spot_retention_owner(connector, session_id, generation) if orders else None
    if owner is None or getattr(owner, 'spot_outflow', None) is None:
        return None
    try:
        return owner.spot_outflow.retained_buy_cost(connector, orders, (session_id, generation), buy_notional,
                                                    local_entries=local_entries, retired_buys=retired_buys,
                                                    inventory_headroom=inventory_headroom, filled_buys=filled_buys)
    except (ValueError, ArithmeticError, TypeError, LookupError, AttributeError):
        return None


def spot_wallet_scope(connector, *, disputed_assets=()):
    owner = _spot_wallet_owner(connector)
    if owner is None:
        return None
    if disputed_assets:
        # A full account read can include unrelated balances. Only retry
        # a disputed base currency for the owner's managed Spot pair.
        policy = getattr(getattr(owner, 'spot_outflow', None), 'policy', None)
        pair = policy.get('trading_pair') if isinstance(policy, dict) else None
        if any(asset != 'USDT' and pair != f'{asset}-USDT' for asset in disputed_assets):
            return None
    return (id(owner), getattr(owner, 'generation', None), getattr(owner, 'mm_wallet_scope', None),
            getattr(connector, 'account_uid', None), getattr(connector, 'trading_environment', None))


def spot_buy_obligations(connector, book):
    """Read the current owner's existing ledger. Never synthesize an empty projection."""
    owner = _spot_wallet_owner(connector)
    if owner is None or getattr(owner, 'spot_outflow', None) is None or spot_wallet_scope(connector) != book.scope:
        return BuyObligations()
    try:
        return owner.spot_outflow.buy_obligations(connector, book)
    except (ValueError, ArithmeticError, TypeError, LookupError, AttributeError):
        return BuyObligations()


def _spot_create_task(owner, connector, order):
    identity = order.client_order_id
    task = owner._submission_order_tasks.get(id(order))
    if (task is None or task.done() or task.cancelling() or identity in owner.cleanup_intents
            or getattr(order, '_local_submission_in_progress', False) is not True
            or getattr(order, '_okx_poll_after_submission', False)
            or connector.in_flight_orders.get(identity) is not order or not order.is_pending_create or not no_ack_or_fill(order)):
        return None
    return task


def spot_maker_receipt(connector, order):
    """Identify an already prepared cash maker receiving a disputed allocation."""
    from hummingbot.connector.okx_account_observations import spot_principal_observation
    from hummingbot.core.data_type.common import OrderType, PositionAction

    base, _, quote = order.trading_pair.partition('-')
    if not base or base == quote or quote != 'USDT':
        return None
    asset = base if order.trade_type == TradeType.BUY else quote
    dispute = spot_principal_observation(connector, asset)
    if dispute is None:
        return None
    owner = _spot_wallet_owner(connector)
    scope, entry = current_session_scope(), current_executor_scope()
    if (owner is None or scope is None or scope != getattr(owner, 'mm_wallet_scope', None)
            or not isinstance(entry, dict) or current_quote_level() is None
            or (entry.get('mm_session_id'), entry.get('mm_generation')) != scope
            or getattr(order, '_local_quote_scope', None) != (scope, entry.get('controller_id'), entry.get('id'), current_quote_level())
            or entry.get('trading_pair') != order.trading_pair or entry.get('side') != order.trade_type.value
            or order.order_type != OrderType.LIMIT_MAKER or order.position == PositionAction.CLOSE
            or order.trade_type not in (TradeType.BUY, TradeType.SELL)
            or _spot_create_task(owner, connector, order) is None):
        return None
    if spot_wallet_scope(connector, disputed_assets=(base,)) is None:
        return None
    # An existing BUY can still require quote collateral even after a partial fill.
    if asset == quote and any(peer.trade_type == TradeType.BUY for peer in connector.in_flight_orders.values()):
        return None
    return SpotReceipt(connector, asset, dispute)


def recording_spot_send(connector, order):
    """Scheduling only. A live local marker write precedes the transport call."""
    owner = _guard
    if (owner is None or connector.name != 'okx' or owner.lost or owner.connectors.get('okx') is not connector
            or order.client_order_id not in owner.active_intents):
        return False
    task = _spot_create_task(owner, connector, order)
    return (task is not None and getattr(order, '_send_marker_task', None) is task
            and task in owner.submission_tasks and task not in owner.transport_tasks)


def matches_quote_scope(order, entry, scope):
    """Match the controller's resident level to the original create task."""
    return (entry is not None and (entry.mm_session_id, entry.mm_generation) == scope
            and getattr(order, '_local_quote_scope', None) == (scope, entry.controller_id, entry.id, entry.level_id))


SPOT_ACK_STAGES = ('awaiting_ack', 'recording_ack')


def spot_create_stage(connector, order, session_id, generation, *, entry=None):
    """Current task evidence for retention only. A durable marker alone proves no stage."""
    scope = (session_id, generation)
    owner = _spot_retention_owner(connector, *scope)
    if owner is None or (task := _spot_create_task(owner, connector, order)) is None:
        return None
    identity = order.client_order_id
    active = identity in owner.active_intents
    sent = identity in owner.sent_intents
    if active and owner.intent_scopes.get(identity) != scope:
        return None
    if task in owner.transport_tasks:
        return 'awaiting_ack' if active and sent else None
    if not matches_quote_scope(order, entry, scope) or task not in owner.submission_tasks:
        return None
    if getattr(order, '_managed_before_transport', False) is True:
        return 'before_send' if not sent else None
    if active and sent and getattr(order, '_send_marker_task', None) is task:
        return 'recording_send'
    if active and sent and getattr(order, '_create_ack_task', None) is task:
        return 'recording_ack'
    return None


def spot_create_before_send(connector, order, entry):
    return spot_create_stage(connector, order, entry.mm_session_id, entry.mm_generation, entry=entry) == 'before_send'


def spot_create_awaiting_ack(connector, order, session_id, generation):
    """Retention only. A send marker alone can still precede final authorization."""
    return spot_create_stage(connector, order, session_id, generation) == 'awaiting_ack'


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


def spot_wallet_ack_key(owner, order, *, settled_scope=None):
    """In-memory proof only, bound to the committed attempt and the order object."""
    scope = owner.intent_scopes.get(order.client_order_id, settled_scope)
    if not scope or not scope[0] or scope[1] is None:
        return None
    return (owner.owner_uuid, owner.generation, scope, id(order), order.client_order_id, order.exchange_order_id, order.trading_pair, order.trade_type,
            order.order_type, order.amount, order.price, order.creation_timestamp)


def spot_fill_ack_matches(connector, order):
    """Bind a full execution to its original local maker ACK, even after intent pruning."""
    owner = _spot_wallet_owner(connector)
    local = getattr(order, '_local_quote_scope', None)
    scope = getattr(owner, 'mm_wallet_scope', None)
    ack = getattr(order, '_spot_wallet_ack', None)
    return (owner is not None and scope is not None and isinstance(local, tuple) and len(local) == 4
            and local[0] == scope and all(local) and isinstance(ack, tuple) and managed_terminal_order(order)
            and ack == spot_wallet_ack_key(owner, order, settled_scope=scope) and ack[2] == scope
            and order.client_order_id not in owner.automatic_recovery.quarantined)


def acknowledged_spot_peer(connector, order, entry, scope):
    """Keep only a resting order whose original ACK still belongs to this owner and level."""
    owner = _spot_retention_owner(connector, *scope)
    ack = getattr(order, '_spot_wallet_ack', None)
    return (owner is not None and getattr(owner, 'mm_wallet_scope', None) == scope
            and order.current_state == OrderState.OPEN and order.trade_type in (TradeType.BUY, TradeType.SELL)
            and entry is not None and entry.side == order.trade_type
            and not order.order_fills and not order.executed_amount_base and not order.executed_amount_quote
            and not (getattr(order, '_terminal_proof_active', False) or getattr(order, '_terminal_proof_pending', False)
                     or getattr(order, '_restored_fill_receipts_pending', False))
            and matches_quote_scope(order, entry, scope) and managed_terminal_order(order)
            and ack is not None and ack == spot_wallet_ack_key(owner, order, settled_scope=scope) and ack[2] == scope
            and not managed_order_needs_wallet_poll(connector, order, for_mark=True))


def managed_order_needs_wallet_poll(connector, order, *, for_mark=False):
    """Recovery eligibility persists after ACK. Only skip a peer under its current owner."""
    if not getattr(order, '_managed_recovery_order', False):
        return False
    if not managed_terminal_order(order) or _guard.lost or _guard.connectors.get(connector.name) is not connector:
        return True
    if not acknowledged_managed_order(order):
        # sent_intents can outlive the ACK until the next authority read.
        # Never prune it here or change status polling or recovery eligibility.
        ack = getattr(order, '_spot_wallet_ack', None)
        if (not for_mark or connector.name != 'okx' or not ack or order.current_state != OrderState.OPEN
                or ack != spot_wallet_ack_key(_guard, order)):
            return True
    if order.client_order_id in _guard.automatic_recovery.quarantined:
        return True
    # The tracker may still say OPEN while a signed update awaits persistence.
    evidence = getattr(order, '_recovery_evidence', None)
    return (evidence is not None and evidence.has_observation
            and not evidence.matches_unfilled(order.exchange_order_id, OrderState.OPEN))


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
                await stack.enter_async_context(guard.order_write_scope(operation='order_failure'))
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


def spot_outflow_enabled():
    return postgres_requested() and _guard is not None and _guard.spot_outflow is not None


def unreserved_spot_buy_quote(connector, queued=()):
    if not spot_outflow_enabled():
        return Decimal(0)
    return _guard.spot_outflow.unreserved_buy_quote(connector, queued)


def spot_buy_preview(connector, amount, price, quote_scope=None, *, planned_quote=Decimal(0), fit=None):
    """Return the fee-inclusive cost, any denial and the proposed base amount."""
    if not spot_outflow_enabled():
        return Decimal(0), None, amount
    return _guard.spot_outflow.preview_candidate(connector, amount, price, quote_scope, planned_quote=planned_quote, fit=fit)


def fence_session(session) -> None:
    guard = active_guard()
    if guard is not None:
        guard.fence_session(session)
