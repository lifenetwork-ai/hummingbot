"""Validation shared by signed order proofs and read-only ledger comparisons."""
from copy import deepcopy
from dataclasses import dataclass, field
from decimal import Decimal

from hummingbot.connector.okx_account_observations import venue_update_ms
from hummingbot.connector.okx_order_status import matches_order_market, matches_tracked_order, valid_fill_price
from hummingbot.core.data_type.common import OrderType
from hummingbot.core.data_type.in_flight_order import OrderState, TradeUpdate


class FillProofError(ValueError):
    """An execution cannot be attributed to this order with valid economics."""


class FillLimitViolation(FillProofError):
    """All fields can be compared, but the execution crossed the order limit."""


class ProofRegressed(IOError):
    """A fresh read must cover all previously observed order progress."""


def same_execution(left, right):
    """REST and websocket timestamps can differ for the same execution."""
    return (left.trade_id == right.trade_id and left.client_order_id == right.client_order_id
            and left.exchange_order_id == right.exchange_order_id and left.trading_pair == right.trading_pair
            and left.same_economics(right))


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


@dataclass(frozen=True, slots=True)
class OrderProgress:
    exchange_id: str
    updated_ms: int
    state: OrderState
    filled: Decimal


@dataclass(slots=True)
class OrderEvidence:
    """Per native order. Prior observations can veto, never complete, a fresh proof."""
    latest: OrderProgress | None = None
    minimum: Decimal = Decimal(0)
    trades: dict[str, TradeUpdate] = field(default_factory=dict)
    observed_total: Decimal = Decimal(0)
    conflicts: int = 0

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
                or previous.state in (OrderState.CANCELED, OrderState.FILLED) and state != previous.state):
            raise ProofRegressed('The venue order proof regressed')

    def observe(self, row, state, amount):
        stamp = venue_update_ms(row)
        if stamp is None:
            raise IOError('Missing venue order update time')
        latest = OrderProgress(str(row['ordId']), stamp, state, amount)
        try:
            self.require_progress(latest.exchange_id, state, amount, updated_ms=stamp)
        except ProofRegressed:
            # Even an older positive observation disproves a later zero-fill cancel.
            self.minimum = max(self.minimum, amount)
            raise
        self.minimum = max(self.minimum, amount)
        self.latest = latest
        return latest

    def remember(self, order, trade, *, limit):
        self.check_incoming(order, (trade,))
        if trade.trade_id in self.trades:
            return
        if len(self.trades) >= limit:
            raise FillProofError('recovery_fill_scope_limit')
        # The tracker may mutate fees after a read. Keep the signed economics detached.
        self.trades[trade.trade_id] = trade._replace(fee=deepcopy(trade.fee))
        self.observed_total += trade.fill_base_amount
        self.minimum = max(self.minimum, self.observed_total)

    def require_coverage(self, trades):
        if not self.trades.keys() <= trades.keys():
            raise ProofRegressed('Previously observed fills are missing from the fresh proof')
        for identity, previous in self.trades.items():
            current = trades[identity]
            if not same_execution(previous, current):
                raise FillProofError('recovery_fill_conflict')

    def _conflict(self):
        # A rejected receipt cannot be added to the total, but must still veto
        # a local-only release or a proof already in flight.
        self.conflicts += 1
        raise FillProofError('recovery_fill_conflict')

    def check_incoming(self, order, updates):
        """A live page may be incomplete, but must fit alongside all signed and applied fills."""
        total = self.observed_total
        new = {}
        for trade in updates:
            identity = trade.trade_id
            known = self.trades.get(identity) or new.get(identity)
            applied = order.order_fills.get(identity)
            if (known is not None and not same_execution(known, trade)
                    or applied is not None and not same_execution(applied, trade)):
                self._conflict()
            if known is not None or applied is not None:
                continue
            if not trade.fill_base_amount.is_finite() or trade.fill_base_amount <= 0:
                self._conflict()
            total += trade.fill_base_amount
            new[identity] = trade
        # Only scan the ledger when overlap could change the answer. A reported
        # cumulative quantity without trade IDs is a floor, not another execution.
        if new and total + order.executed_amount_base > order.amount:
            total += sum(t.fill_base_amount for key, t in order.order_fills.items() if key not in self.trades)
            if total > order.amount:
                self._conflict()

    def checkpoint(self, order):
        # Reference committed executions by ID. A pending receipt is evidence only,
        # never part of order_fills or of the executed quantity on restoration.
        latest = self.latest
        if latest and (not latest.updated_ms or latest.state == OrderState.PARTIALLY_FILLED
                       and not 0 < latest.filled < order.amount):
            latest = None  # A legacy partial may lack a signed timestamp or exact quantity.
        trades = {}
        for key, trade in self.trades.items():
            applied = order.order_fills.get(key)
            trades[key] = None if applied is not None and same_execution(applied, trade) else trade.to_json()
        return dict(minimum=str(self.minimum), trades=trades, conflicts=self.conflicts, latest=None if latest is None else dict(
            ordId=latest.exchange_id, uTime=latest.updated_ms, state=latest.state.name, filled=str(latest.filled)))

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
            amount = order.amount
            if (order.order_type == OrderType.MARKET and state == OrderState.FILLED
                    and filled.is_finite() and filled < amount):
                amount = filled  # OKX may reduce the working size of a market order.
            venue_state = 'live' if state == OrderState.OPEN else state.name.lower()
            if valid_order_state(venue_state, amount, filled) != state or venue_update_ms(latest) is None:
                raise FillProofError('recovery_order_state_invalid')
            evidence.observe(latest, state, filled)
        for key, raw in saved['trades'].items():
            trade = order.order_fills.get(key) if raw is None else TradeUpdate.from_json(raw)
            if (trade is None or trade.trade_id != key or trade.client_order_id != order.client_order_id
                    or trade.exchange_order_id != order.exchange_order_id or trade.trading_pair != order.trading_pair
                    or not trade.fill_base_amount.is_finite() or trade.fill_base_amount <= 0):
                raise FillProofError('recovery_fill_identity_mismatch')
            evidence.remember(order, trade, limit=MAX_ORDER_FILLS)
        minimum = Decimal(saved['minimum'])
        if not minimum.is_finite() or not evidence.minimum <= minimum <= order.amount:
            raise FillProofError('recovery_fill_conflict')
        evidence.minimum = minimum
        return evidence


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


def observe_native_progress(connector, order, update):
    """Keep a correlated native observation even when the fill callback is still pending."""
    row = (update.misc_updates or {}).get('venue_order') or {}
    native_id = update.exchange_order_id
    if (not native_id or order.exchange_order_id not in (None, native_id)
            or row.get('ordId', native_id) != native_id or row.get('clOrdId') not in (None, '', order.client_order_id)):
        raise FillProofError('recovery_order_identity_mismatch')
    filled = Decimal(str(row['accFillSz']))
    if connector.name == 'okx_perpetual':
        filled = connector._format_size_to_amount(order.trading_pair, filled)
    working_amount = order.amount
    if (connector.name == 'okx' and order.order_type == OrderType.MARKET and update.new_state == OrderState.FILLED
            and row.get('ordType') == 'market' and row.get('tgtCcy') == 'base_ccy' and filled < order.amount):
        # OKX can reduce a Spot market order to the available balance.
        working_amount = Decimal(str(row['sz']))
    state = row.get('state', 'filled' if update.new_state == OrderState.FILLED else 'canceled')
    if valid_order_state(state, working_amount, filled) != update.new_state:
        raise FillProofError('recovery_order_state_invalid')
    evidence = order_evidence(order)
    if 'ordId' in row or 'uTime' in row:
        evidence.observe(row, update.new_state, filled)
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
