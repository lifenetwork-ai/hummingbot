"""Shared execution checks for live OKX fills, signed proofs and restoration."""
import time
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from decimal import Decimal

from hummingbot.connector.okx_account_observations import WALLET_RECHECK_WAIT_NS, venue_update_ms
from hummingbot.connector.okx_order_status import matches_order_market, matches_tracked_order, valid_fill_price
from hummingbot.connector.okx_order_terms import BASE_CURRENCY, OrderTerms, base_quantity, valid_native_id
from hummingbot.core.data_type.common import OrderType, PositionAction, PositionMode
from hummingbot.core.data_type.in_flight_order import OrderState, TradeUpdate


class FillProofError(ValueError):
    """An execution cannot be attributed to this order with valid economics."""


class ForeignOrderProgress(FillProofError):
    """Venue identity or order terms disagree with the tracked order."""


class FillLimitViolation(FillProofError):
    """All fields can be compared, but the execution crossed the order limit."""


class ProofRegressed(IOError):
    """A fresh read must cover all previously observed order progress."""


def matches_fill_order(order, trade):
    """Converted executions need both the local and acknowledged venue identities."""
    return (bool(order.exchange_order_id) and trade.exchange_order_id == order.exchange_order_id
            and trade.client_order_id == order.client_order_id and trade.trading_pair == order.trading_pair)


def same_execution(left, right):
    """REST and websocket timestamps can differ for the same execution."""
    return (left.trade_id == right.trade_id and left.client_order_id == right.client_order_id
            and left.exchange_order_id == right.exchange_order_id and left.trading_pair == right.trading_pair
            and left.same_economics(right))


class FillQuantityExceeded(ValueError):
    """A live read cannot fit the order. Retry without accepting a prefix."""


@dataclass(frozen=True, slots=True)
class CheckedFills:
    # Replayed fills may still need durable receipts after a restart.
    unique: tuple[TradeUpdate, ...]
    fresh: tuple[TradeUpdate, ...]


def check_fill_batch(order, updates, *, evidence: "OrderEvidence | None" = None) -> CheckedFills:
    """Check one correlated read against the union of signed and already applied executions."""
    def conflict():
        if evidence is not None:
            # Invalidate a proof in flight even though the receipt was rejected.
            evidence.conflicts += 1
        raise FillProofError('recovery_fill_conflict')

    signed = evidence.trades if evidence is not None else {}
    total = evidence.observed_total if evidence is not None else Decimal(0)
    seen, fresh = {}, []
    for trade in updates:
        identity = trade.trade_id
        previous = seen.get(identity)
        if previous is not None:
            if not same_execution(previous, trade):
                conflict()
            continue
        seen[identity] = trade
        known = signed.get(identity)
        applied = order.order_fills.get(identity)
        if (known is not None and not same_execution(known, trade)
                or applied is not None and not same_execution(applied, trade)):
            conflict()
        if applied is not None:
            continue
        fresh.append(trade)
        if known is None:
            if not trade.fill_base_amount.is_finite() or trade.fill_base_amount <= 0:
                conflict()
            total += trade.fill_base_amount

    # Only scan the ledger if overlap might change the answer. Cumulative
    # status without execution IDs is a floor, never another fill.
    if fresh and total + order.executed_amount_base > order.amount:
        if evidence is None:
            raise FillQuantityExceeded('Fill exceeds the durable order quantity.')
        total += sum(t.fill_base_amount for key, t in order.order_fills.items() if key not in signed)
        if total > order.amount:
            conflict()
    return CheckedFills(tuple(seen.values()), tuple(fresh))


def recorded_order_state(status, side, amount, filled):
    """Map a local event without losing the direction of a create/completion."""
    if status in ('OrderCancelled', 'OrderExpired'):
        return 'canceled'
    if status == 'OrderFailure':
        return 'failed'
    if side not in ('BUY', 'SELL'):
        return None
    if status == 'OrderFilled':
        return 'filled' if filled == amount else 'partially_filled'
    if status == f'{side.title()}OrderCompleted':
        return 'filled'
    if status == f'{side.title()}OrderCreated':
        return 'live'
    return None


def matches_close_book_cancel(connector, order, row):
    """A sparse cancellation can fence the book, but cannot prove terminal settlement."""
    if (order.position != PositionAction.CLOSE or order.order_type != OrderType.LIMIT_MAKER
            or row.get('state') != 'canceled' or str(row.get('cancelSource')) != '31'
            or not all(key in row for key in ('instId', 'side', 'posSide'))):
        return False
    terms = OrderTerms.tracked(order, perpetual=True)
    if not terms.matches_identity(row, order.exchange_order_id):
        return False
    try:
        size = base_quantity(connector, order.trading_pair, row['sz'], perpetual=True) if 'sz' in row else None
        if terms.differences(row, size, sparse=True):
            return False
        if 'accFillSz' in row:
            filled = base_quantity(connector, order.trading_pair, row['accFillSz'], perpetual=True)
            return valid_order_state(row['state'], terms.amount, filled) == OrderState.CANCELED
        return True
    except (ArithmeticError, KeyError, ValueError, TypeError):
        return False


def matches_empty_cancellation(row, terms: OrderTerms, *, exchange_id, working_amount, require_mode=True):
    """Check the same immutable terms during cold startup and stopped recovery."""
    try:
        filled = Decimal(str(row.get('accFillSz')))
        return (bool(exchange_id) and terms.matches_identity(row, exchange_id) and row.get('state') == 'canceled'
                and not terms.differences(row, working_amount, require_mode=require_mode, require_leg=terms.leg is not None)
                and valid_order_state('canceled', working_amount, filled) == OrderState.CANCELED and not filled)
    except (ArithmeticError, ValueError, TypeError):
        return False


def valid_order_state(state, amount, filled):
    """Quantities must be in the same units, including for perpetual orders."""
    if not amount.is_finite() or amount <= 0 or not filled.is_finite() or not 0 <= filled <= amount:
        return None
    if state == 'live' and filled == 0:
        return OrderState.OPEN
    if state == 'partially_filled' and 0 < filled < amount:
        return OrderState.PARTIALLY_FILLED
    if state == 'filled' and filled == amount:
        return OrderState.FILLED
    if state in ('canceled', 'mmp_canceled') and filled < amount:
        return OrderState.CANCELED
    return None


def _working_amount(order, filled, spot_market_size):
    """Only an explicit OKX Spot base-size amendment can reduce a MARKET fill target."""
    if spot_market_size is None:
        return order.amount
    if (order.order_type != OrderType.MARKET or order.position != PositionAction.NIL
            or not spot_market_size.is_finite() or not filled.is_finite() or not 0 < spot_market_size == filled < order.amount):
        raise FillProofError('recovery_order_state_invalid')
    return spot_market_size


@dataclass(frozen=True, slots=True)
class OrderProgress:
    exchange_id: str
    updated_ms: int
    state: OrderState
    filled: Decimal
    spot_market_size: Decimal | None = None


@dataclass(slots=True)
class OrderEvidence:
    """Per native order. Prior observations can veto, never complete, a fresh proof."""
    latest: OrderProgress | None = None
    minimum: Decimal = Decimal(0)
    trades: dict[str, TradeUpdate] = field(default_factory=dict)
    observed_total: Decimal = Decimal(0)
    conflicts: int = 0
    unresolved_ids: set[str] = field(default_factory=set)

    @property
    def has_observation(self):
        """A signed observation vetoes rejection even before the tracker applies it."""
        return bool(self.latest or self.minimum or self.trades or self.conflicts or self.unresolved_ids)

    def matches_unfilled(self, exchange_id, state):
        latest = self.latest
        return (latest is not None and latest.exchange_id == exchange_id and latest.state == state
                and not (latest.filled or self.minimum or self.trades or self.unresolved_ids or self.conflicts))

    @property
    def snapshot(self):
        # Entries are append-only. Compare without copying history under the recorder lock.
        return self.latest, self.minimum, len(self.trades), self.conflicts

    def require_progress(self, exchange_id, state, filled, *, updated_ms=None):
        previous = self.latest
        if previous and previous.exchange_id != exchange_id:
            raise FillProofError('recovery_order_identity_mismatch')
        if filled < self.minimum or previous and (
                updated_ms is not None and updated_ms < previous.updated_ms
                or previous.state == OrderState.PARTIALLY_FILLED and not filled
                or previous.state.holds_against(state, protect_terminal=True, protect_cancel=False)):
            raise ProofRegressed('The venue order proof regressed')

    def observe(self, row, state, amount, *, spot_market_size=None):
        stamp = venue_update_ms(row)
        if stamp is None:
            raise IOError('Missing venue order update time')
        latest = OrderProgress(str(row['ordId']), stamp, state, amount, spot_market_size)
        try:
            self.require_progress(latest.exchange_id, state, amount, updated_ms=stamp)
        except ProofRegressed:
            # Even an older positive observation disproves a later zero-fill cancel.
            self.minimum = max(self.minimum, amount)
            raise
        self.minimum = max(self.minimum, amount)
        self.latest = latest
        return latest

    def read_page(self, connector, order, page, *, limit, position_side=None):
        """Retain verified observations even if another row is malformed or the next GET fails."""
        trades = []
        invalid = None
        for raw in page:
            try:
                trades.append(verified_trade(connector, order, raw, position_side=position_side))
            except FillProofError as error:
                invalid = invalid or error
        self._remember(order, trades, limit=limit)
        if invalid is not None:
            raise invalid
        return trades

    def _remember(self, order, trades, *, limit):
        incoming = {t.trade_id for t in trades if t.trade_id not in self.trades}
        if len(self.trades) + len(self.unresolved_ids | incoming) > limit:
            raise FillProofError('recovery_fill_scope_limit')
        try:
            checked = check_fill_batch(order, trades, evidence=self)
        except FillProofError:
            # An impossible signed page cannot choose a winner by row order.
            # These IDs veto incomplete proofs but contribute no execution amount.
            self.unresolved_ids.update(incoming)
            raise
        for trade in checked.unique:
            if trade.trade_id in incoming:
                # Tracker fees may be mutated after the read.
                self.trades[trade.trade_id] = trade._replace(fee=deepcopy(trade.fee))
                self.observed_total += trade.fill_base_amount
        self.unresolved_ids.difference_update(incoming)
        self.minimum = max(self.minimum, self.observed_total)

    def covered_by(self, trades):
        return not self.unresolved_ids and self.trades.keys() <= trades.keys()

    def require_coverage(self, trades):
        if not self.covered_by(trades):
            raise ProofRegressed('Previously observed fills are missing from the fresh proof')
        for identity, previous in self.trades.items():
            current = trades[identity]
            if not same_execution(previous, current):
                raise FillProofError('recovery_fill_conflict')

    def checkpoint(self, order):
        # Reference committed executions by ID. A pending receipt is evidence only,
        # never part of order_fills or of the executed quantity on restoration.
        latest = self.latest
        if latest and (not latest.updated_ms or latest.state == OrderState.PARTIALLY_FILLED
                       and not 0 < latest.filled < order.amount):
            latest = None  # A legacy partial may lack a signed timestamp or exact quantity.
        # An empty proof would suppress the legacy partial-order fallback
        # on the next restore. Keep even zero-fill dated venue observations.
        if latest is None and not self.minimum and not self.conflicts:
            return None
        trades = {}
        for key, trade in self.trades.items():
            applied = order.order_fills.get(key)
            trades[key] = None if applied is not None and same_execution(applied, trade) else trade.to_json()
        result = dict(minimum=str(self.minimum), trades=trades, conflicts=self.conflicts, latest=None if latest is None else dict(
            ordId=latest.exchange_id, uTime=latest.updated_ms, state=latest.state.name, filled=str(latest.filled)))
        if latest is not None and latest.spot_market_size is not None:
            result['latest']['spot_market_size'] = str(latest.spot_market_size)
        if self.unresolved_ids:
            result['unresolved_ids'] = sorted(self.unresolved_ids)
        return result

    @classmethod
    def restore(cls, order, saved):
        from hummingbot.core.spot_outflow import MAX_ORDER_FILLS

        evidence = cls(conflicts=saved.get('conflicts', 0))
        if type(evidence.conflicts) is not int or evidence.conflicts < 0:
            raise FillProofError('recovery_fill_conflict')
        latest = saved['latest']
        if latest is not None:
            if not latest['ordId'] or order.exchange_order_id not in (None, latest['ordId']):
                raise FillProofError('recovery_order_identity_mismatch')
            state = OrderState[latest['state']]
            filled = Decimal(latest['filled'])
            amended = None
            if 'spot_market_size' in latest:
                try:
                    amended = Decimal(str(latest['spot_market_size']))
                except ArithmeticError:
                    raise FillProofError('recovery_order_state_invalid') from None
            amount = _working_amount(order, filled, amended)
            venue_state = 'live' if state == OrderState.OPEN else state.name.lower()
            if valid_order_state(venue_state, amount, filled) != state or venue_update_ms(latest) is None:
                raise FillProofError('recovery_order_state_invalid')
            evidence.observe(latest, state, filled, spot_market_size=amended)
        trades = []
        for key, raw in saved['trades'].items():
            trade = order.order_fills.get(key) if raw is None else TradeUpdate.from_json(raw)
            if (trade is None or trade.trade_id != key or not matches_fill_order(order, trade)
                    or not trade.fill_base_amount.is_finite() or trade.fill_base_amount <= 0):
                raise FillProofError('recovery_fill_identity_mismatch')
            trades.append(trade)
        evidence._remember(order, trades, limit=MAX_ORDER_FILLS)
        pending = saved.get('unresolved_ids', [])
        if (not isinstance(pending, list) or len(pending) + len(trades) > MAX_ORDER_FILLS
                or any(not isinstance(key, str) or not key or key in evidence.trades for key in pending)
                or len(set(pending)) != len(pending) or pending and not evidence.conflicts):
            raise FillProofError('recovery_fill_conflict')
        evidence.unresolved_ids.update(pending)
        minimum = Decimal(saved['minimum'])
        if not minimum.is_finite() or not evidence.minimum <= minimum <= order.amount:
            raise FillProofError('recovery_fill_conflict')
        evidence.minimum = minimum
        return evidence


def _covered_spot_fill(order, evidence):
    if (not isinstance(order.exchange_order_id, str) or not order.exchange_order_id.strip()
            or not 0 < order.executed_amount_base == order.amount
            or evidence.conflicts or evidence.minimum > order.amount):
        return False
    try:
        evidence.require_coverage(order.order_fills)
    except (ProofRegressed, FillProofError):
        return False
    return (all(key and key == fill.trade_id and matches_fill_order(order, fill) and fill.fill_base_amount > 0
                for key, fill in order.order_fills.items())
            and sum(fill.fill_base_amount for fill in order.order_fills.values()) == order.amount)


def matches_spot_entry(order, entry, identity):
    """Check the first maker entry against its executor's immutable quote budget."""
    return (order is not None and isinstance(identity, str) and bool(identity.strip())
            and order.client_order_id == identity and order.order_type == OrderType.LIMIT_MAKER
            and order.trading_pair == entry.trading_pair and order.trade_type == entry.side
            and order.price == entry.entry_price and 0 < order.amount <= entry.amount)


@dataclass(frozen=True, slots=True)
class _ArchivedSpotCancel:
    order_key: int
    scope: tuple
    reference: tuple[str, str]
    entry_amount: Decimal
    order_amount: Decimal
    deadline_ns: int


def record_archived_spot_cancel(order, entry):
    """Bind the retired executor to the cached object without extending cache lifetime."""
    if (order is None or order.current_state != OrderState.CANCELED
            or getattr(order, '_managed_terminal_proved', False) is not True or hasattr(order, '_archived_spot_cancel')):
        return
    from hummingbot.core.order_submission_guard import matches_quote_scope

    if matches_quote_scope(order, entry, (entry.mm_session_id, entry.mm_generation)):
        order._archived_spot_cancel = _ArchivedSpotCancel(
            id(order), order._local_quote_scope, (order.client_order_id, order.exchange_order_id),
            entry.amount, order.amount, time.monotonic_ns() + WALLET_RECHECK_WAIT_NS)


def archived_spot_cancel(connector, entry, identity):
    """Bridge a pre-cancel report only while the exact retired leg still has terminal proof."""
    if not isinstance(identity, str) or not identity.strip():
        return None
    order = connector._order_tracker.fetch_cached_order(identity)
    archived = getattr(order, '_archived_spot_cancel', None)
    if (not isinstance(archived, _ArchivedSpotCancel) or archived.order_key != id(order)
            or archived.reference[0] != identity or archived.scope != getattr(order, '_local_quote_scope', None)
            or archived.entry_amount != entry.amount or archived.order_amount != order.amount
            or time.monotonic_ns() >= archived.deadline_ns
            or settled_spot_cancel(connector, entry, archived.reference) is not order):
        return None
    return order, archived.deadline_ns


def settled_spot_cancel(connector, entry, reference):
    """Revalidate a stopping report against the exact terminal cache entry after archive."""
    if not isinstance(reference, tuple) or len(reference) != 2:
        return None
    identity, venue = reference
    if not isinstance(venue, str) or not venue.strip() or not isinstance(identity, str) or not identity.strip():
        return None
    order = connector._order_tracker.fetch_cached_order(identity)
    if (not matches_spot_entry(order, entry, identity) or order.exchange_order_id != venue
            or order.current_state != OrderState.CANCELED or order.order_fills
            or order.executed_amount_base != 0 or order.executed_amount_quote != 0
            or connector._settled_cache_entry(order) is not True):
        return None
    evidence = getattr(order, '_recovery_evidence', None)
    if evidence is not None and evidence.matches_unfilled(venue, OrderState.CANCELED):
        return order


def settled_spot_fill(connector, order):
    """Read-only terminal proof while the executor report still owns the full reservation."""
    evidence = getattr(order, '_recovery_evidence', None)
    latest = evidence.latest if evidence is not None else None
    return (connector.name == 'okx' and order.current_state == OrderState.FILLED
            and latest is not None and latest.state == OrderState.FILLED
            and latest.exchange_id == order.exchange_order_id
            and evidence.minimum == latest.filled == order.amount
            and connector._settled_cache_entry(order) is True and _covered_spot_fill(order, evidence))


def record_spot_fill_receipt(order, trade):
    """Only live recorder commits count. Replays must not renew the handoff window."""
    if not getattr(order, '_local_quote_scope', None):
        return
    if not hasattr(order, '_spot_fill_receipts'):
        order._spot_fill_receipts = {}
    order._spot_fill_receipts[trade.trade_id] = trade
    if order.executed_amount_base == order.amount:
        order._spot_fill_deadline_ns = time.monotonic_ns() + WALLET_RECHECK_WAIT_NS


def committed_spot_fill_receipts(order):
    """Return only the recorder receipts that still match every applied trade by identity."""
    receipts = getattr(order, '_spot_fill_receipts', None)
    if not receipts or len(receipts) != len(order.order_fills) or any(receipts.get(k) is not v for k, v in order.order_fills.items()):
        return None
    return receipts


def spot_fill_handoff_deadline(order):
    """Bound retention of funded peers only. Terminal status still needs its own proof."""
    deadline = getattr(order, '_spot_fill_deadline_ns', 0)
    if (deadline <= time.monotonic_ns()
            or order.current_state not in (OrderState.OPEN, OrderState.PARTIALLY_FILLED, OrderState.PENDING_CANCEL)
            or getattr(order, '_terminal_proof_pending', False)
            or getattr(order, '_restored_fill_receipts_pending', False)):
        return None
    if not committed_spot_fill_receipts(order):
        return None
    evidence = getattr(order, '_recovery_evidence', None) or OrderEvidence()
    latest = evidence.latest
    if latest and (latest.exchange_id != order.exchange_order_id
                   or latest.state not in (OrderState.OPEN, OrderState.PARTIALLY_FILLED, OrderState.FILLED)
                   or latest.state == OrderState.FILLED and latest.filled != order.amount):
        return None
    return deadline if _covered_spot_fill(order, evidence) else None


def _full_execution_ms(connector, order, trades, venue_order):
    """Only a complete, matching execution can explain the disappearance of a stable maker."""
    try:
        if (not valid_native_id(order.exchange_order_id)
                or any(not valid_native_id(t.trade_id) or not matches_fill_order(order, t)
                       or not t.fill_base_amount.is_finite() or t.fill_base_amount <= 0
                       or t.fill_timestamp < order.creation_timestamp or not valid_fill_price(order, t.fill_price)
                       for t in trades)
                or sum(t.fill_base_amount for t in trades) != order.amount):
            return None
        stamp = max(round(t.fill_timestamp * 1000) for t in trades)
        # WS applies the trade before processing the accompanying order status.
        # A status update cannot renew the age of an old execution.
        if venue_order is not None:
            decode_order_progress(connector, order, venue_order, expected_state=OrderState.FILLED,
                                  native_order_type='post_only')
            if (venue_update_ms(venue_order) or 0) < stamp:
                return None
        return stamp
    except (ValueError, TypeError, ArithmeticError, KeyError):
        # Failure to qualify for visibility must never discard an execution.
        return None


@contextmanager
def spot_fill_write(connector, order, trades, *, venue_order=None):
    """Expose a full execution to the book while its writer waits, without changing the ledger."""
    if (connector.name != 'okx' or order.order_type != OrderType.LIMIT_MAKER
            or order.current_state != OrderState.OPEN or order.executed_amount_base or order.order_fills):
        yield
        return

    # A concurrent read must not overwrite another writer or clear it on cancellation.
    executions = {t.trade_id: t for t in trades}
    stamp = _full_execution_ms(connector, order, trades, venue_order) if len(executions) == len(trades) else None
    writes = getattr(order, '_spot_fill_writes', None)
    if writes is None:
        writes = order._spot_fill_writes = {}
    token = object()
    writes[token] = stamp, executions
    try:
        yield
    finally:
        del writes[token]
        if not writes:
            del order._spot_fill_writes


def _writing_spot_full_fill_ms(order, writes, evidence, proof_ms):
    pending = iter(writes.values())
    stamp, trades = next(pending)
    if (not stamp or order.order_fills or order.executed_amount_base
            or not matches_fill_order(order, next(iter(trades.values())))):
        return None
    for other_stamp, other in pending:
        if not other_stamp or other.keys() != trades.keys() or any(
                not same_execution(trade, other[key]) for key, trade in trades.items()):
            return None
        stamp = min(stamp, other_stamp)
    # A matching full status can be newer than the execution it confirms.
    # Keep its existing visibility window, but still check the execution IDs.
    if proof_ms is not None:
        stamp = proof_ms
    if stamp < order.last_venue_update_ms:
        return None
    if evidence is not None:
        try:
            evidence.require_progress(order.exchange_order_id, OrderState.FILLED, order.amount, updated_ms=stamp)
            evidence.require_coverage(trades)
        except (ProofRegressed, FillProofError):
            return None
    return stamp


def pending_spot_full_fill_ms(order):
    """A visibility hint for the public book only. Never settles a fill or releases a hold."""
    writes = getattr(order, '_spot_fill_writes', None)
    verifying = (getattr(order, '_terminal_proof_active', False) is True
                 or getattr(order, '_terminal_proof_pending', False) is True)
    if not (writes or verifying) or order.order_type != OrderType.LIMIT_MAKER:
        return None
    evidence = getattr(order, '_recovery_evidence', None)
    if evidence is not None and (not isinstance(evidence, OrderEvidence) or evidence.conflicts or evidence.unresolved_ids):
        return None
    proof_ms = None
    latest = evidence.latest if verifying and evidence is not None else None
    if (latest and latest.state == OrderState.FILLED
            and latest.exchange_id == order.exchange_order_id and latest.exchange_id
            and latest.filled == evidence.minimum == order.amount and evidence.observed_total <= order.amount
            and latest.updated_ms >= max(order.last_venue_update_ms, int(order.creation_timestamp * 1000))):
        proof_ms = latest.updated_ms
    return _writing_spot_full_fill_ms(order, writes, evidence, proof_ms) if writes else proof_ms


def order_evidence(order):
    # A reused client ID on a new InFlightOrder must start with a clean history.
    evidence = getattr(order, '_recovery_evidence', None)
    if evidence is None:
        evidence = order._recovery_evidence = OrderEvidence()
        if order.current_state == OrderState.PARTIALLY_FILLED and order.exchange_order_id:
            # Older checkpoints can lack the exact cumulative quantity, but a partial
            # observation still rules out a zero-fill cancellation.
            evidence.latest = OrderProgress(order.exchange_order_id, order.last_venue_update_ms,
                                            OrderState.PARTIALLY_FILLED, order.executed_amount_base)
            evidence.minimum = order.executed_amount_base
    return evidence


def decode_order_progress(connector, order, row, *, expected_state=None, native_order_type=None, sparse=True,
                          require_mode=False):
    """Verify supplied terms on a push and require complete terms for a signed managed read."""
    perpetual = connector.name == 'okx_perpetual'
    terms = OrderTerms.tracked(order, perpetual=perpetual)
    managed = native_order_type is not None
    if managed and (not terms.matches_identity(row, order.exchange_order_id) or sparse and not order.exchange_order_id
                    or terms.native_type != native_order_type):
        raise ForeignOrderProgress('recovery_order_identity_mismatch')
    try:
        size = None
        if not sparse or 'sz' in row:
            size = base_quantity(connector, order.trading_pair, row['sz'], perpetual=perpetual)
        filled = base_quantity(connector, order.trading_pair, row['accFillSz'], perpetual=perpetual)
        if not filled.is_finite() or not 0 <= filled <= order.amount:
            raise FillProofError('recovery_order_identity_mismatch')
        if (not managed and not perpetual and expected_state == OrderState.FILLED and filled < order.amount
                and row.get('ordType') == 'market' and row.get('tgtCcy') == BASE_CURRENCY and size is not None):
            terms = replace(terms, amount=_working_amount(order, filled, size))
        if expected_state == OrderState.FILLED and filled != terms.amount:
            raise FillProofError('recovery_order_state_invalid')
        mode = PositionMode.HEDGE if managed else getattr(connector, 'order_position_mode', None)
        differences = terms.differences(row, size, sparse=sparse, require_mode=require_mode, position_mode=mode)
    except FillProofError:
        raise
    except (KeyError, TypeError, ArithmeticError, ValueError) as exc:
        raise FillProofError('recovery_order_identity_mismatch') from exc
    if differences.keys() - {'posSide'}:
        raise ForeignOrderProgress('recovery_order_identity_mismatch')
    if perpetual and (managed and terms.leg is None or 'posSide' in differences):
        raise ForeignOrderProgress('recovery_position_side_mismatch')
    working_amount = terms.amount
    fallback = {OrderState.FILLED: 'filled', OrderState.CANCELED: 'canceled'}.get(expected_state)
    state = valid_order_state(row.get('state', fallback), working_amount, filled)
    if state is None or expected_state is not None and state != expected_state:
        raise FillProofError('recovery_order_state_invalid')
    return state, filled


def observe_native_progress(connector, order, update):
    """Keep a correlated native observation even when the fill callback is still pending."""
    row = (update.misc_updates or {}).get('venue_order') or {}
    native_id = update.exchange_order_id
    if (not native_id or order.exchange_order_id not in (None, native_id)
            or row.get('ordId', native_id) != native_id or row.get('clOrdId') not in (None, '', order.client_order_id)):
        raise FillProofError('recovery_order_identity_mismatch')
    _, filled = decode_order_progress(connector, order, row, expected_state=update.new_state)
    evidence = order_evidence(order)
    if 'ordId' in row or 'uTime' in row:
        amended = filled if update.new_state == OrderState.FILLED and filled < order.amount else None
        evidence.observe(row, update.new_state, filled, spot_market_size=amended)
    elif evidence.latest is not None:
        raise ProofRegressed('A sparse update cannot supersede signed order progress')
    return filled


def validate_fill(order, raw, *, perpetual, position_side=None):
    """Check the original OKX units before any contract or fee conversion."""
    if (not order.exchange_order_id or not matches_tracked_order(raw, order)
            or not matches_order_market(raw, order, instrument_suffix='-SWAP' if perpetual else '')
            or perpetual and raw.get('posSide') != position_side or not raw.get('tradeId')):
        raise FillProofError('recovery_fill_identity_mismatch')
    try:
        fee = Decimal(str(raw.get('fee')))
    except ArithmeticError:
        raise FillProofError('recovery_fill_fee_invalid') from None
    if not raw.get('feeCcy') or not fee.is_finite():
        raise FillProofError('recovery_fill_fee_invalid')
    try:
        size, price = Decimal(str(raw.get('fillSz'))), Decimal(str(raw.get('fillPx')))
    except ArithmeticError:
        raise FillProofError('recovery_fill_values_invalid') from None
    field = 'ts' if raw.get('fillTime') in (None, '', '0', 0) else 'fillTime'
    timestamp = venue_update_ms(raw, field)
    if timestamp is None or not size.is_finite() or size <= 0 or not price.is_finite() or price <= 0:
        raise FillProofError('recovery_fill_values_invalid')
    if not valid_fill_price(order, price):
        raise FillLimitViolation('recovery_fill_values_invalid')
    return timestamp


def verified_trade(connector, order, raw, *, position_side=None):
    perpetual = connector.name == 'okx_perpetual'
    validate_fill(order, raw, perpetual=perpetual, position_side=position_side)
    try:
        trade = (connector._parse_trade_update(raw, order) if perpetual
                 else connector._trade_update_from_fill(order, raw))
    except (KeyError, ValueError, TypeError, ArithmeticError):
        raise FillProofError('recovery_fill_values_invalid') from None
    if not trade.fill_base_amount.is_finite() or trade.fill_base_amount <= 0:
        raise FillProofError('recovery_fill_values_invalid')
    return trade
