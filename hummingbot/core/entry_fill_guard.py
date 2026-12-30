"""Keep account evidence independent of the lifetime of an OKX entry executor."""
import asyncio
import math
from dataclasses import dataclass
from decimal import Decimal, Inexact, localcontext
from typing import NamedTuple

from hummingbot.connector.okx_order_status import valid_fill_price
from hummingbot.core.balance_verifier import BalanceVerifier, _venue_ms
from hummingbot.core.data_type.common import PositionSide, TradeType


class EntryFillEvidence(NamedTuple):
    timestamp: float
    received_ns: int
    trade_id: int | None

    @classmethod
    def from_trade(cls, trade, received_ns):
        identity = str(trade.trade_id)
        number = int(identity) if identity.isascii() and identity.isdecimal() else None
        return cls(trade.fill_timestamp, received_ns, number or None)

    @classmethod
    def from_orders(cls, orders):
        latest = None
        for order in orders:
            if not order.order_fills:
                return None
            for trade in order.order_fills.values():
                fill = cls.from_trade(trade, order.last_fill_received_ns)
                if not fill.valid_time():
                    return None
                latest = fill if latest is None else latest.merge(fill)
        return latest

    def valid_time(self):
        return type(self.timestamp) in (int, float) and math.isfinite(self.timestamp) and self.timestamp > 0

    def merge(self, other):
        # A signed read in progress at the last receipt cannot prove all
        # executions, even if they have the same venue millisecond.
        if not self.valid_time():
            return self
        if not other.valid_time():
            return other
        trade = max(self.trade_id, other.trade_id) if self.trade_id and other.trade_id else None
        return EntryFillEvidence(max(self.timestamp, other.timestamp), max(self.received_ns, other.received_ns), trade)

    def wait(self, connector, name, pair, side, now, max_age, connectors, *, observe_only=False):
        if not self.valid_time():
            return 'timestamp'
        pending = _pending(connector)
        current = pending.get((pair, side))
        if current and not observe_only:
            current.requested = True
        # A resting partial needs a fence immediately. Only a blocked admission,
        # handoff or dispatch waiter needs signed I/O and its bounded retries.
        request = not observe_only or (current and (current.requested or current.released is not None))
        try:
            reason = self._account_wait(connector, name, pair, side, now, max_age, connectors, request)
        except (ValueError, ArithmeticError, AttributeError, TypeError):
            return 'account'
        if reason is None:
            if current and current.evidence == self:
                _release(pending, pair, side)
            # A later SELL can leave a signed zero in place of the
            # earlier BUY's base row (and conversely for quote cash).
            if name == 'okx':
                opposite = TradeType.SELL if side == TradeType.BUY else TradeType.BUY
                older = pending.get((pair, opposite))
                if older and older.evidence.precedes(self):
                    _release(pending, pair, opposite)
        return reason

    def prefetch_spot(self, connector, pair, side, now, max_age, connectors):
        # Use the normal high-water mark for simultaneous fills. Leave both
        # reservation release and retry ownership to the existing waiters.
        current = _pending(connector).get((pair, side))
        evidence = self.merge(current.evidence) if current else self
        scheduled = getattr(connector, 'fill_confirmation_scheduled', None)
        if callable(scheduled) and scheduled(evidence.confirmation_key(pair, side)) is True:
            return
        if evidence.valid_time():
            evidence._account_wait(connector, 'okx', pair, side, now, max_age, connectors, True)

    def precedes(self, other):
        return self.valid_time() and other.valid_time() and _venue_ms(self.timestamp) < _venue_ms(other.timestamp)

    def confirmation_key(self, pair, side):
        return self.received_ns, (pair, side, self.timestamp)

    def _account_wait(self, connector, name, pair, side, now, max_age, connectors, request):
        if name == 'okx':
            reason = BalanceVerifier.spot_fill_wait(connector, pair, side, self.timestamp, self.received_ns,
                                                    now, max_age, connectors=connectors)
            update = getattr(connector, 'request_fill_confirmation' if reason else 'resolve_fill_confirmation', None)
            if (not reason or request) and self.received_ns > 0 and callable(update):
                received, scope = self.confirmation_key(pair, side)
                update(received, scope=scope)
            return reason
        leg = PositionSide.LONG if side == TradeType.BUY else PositionSide.SHORT
        if BalanceVerifier.position_covers_fill(connector, pair, leg, *self, now, max_age):
            return None
        update = getattr(connector, 'request_fill_confirmation', None)
        if request and self.received_ns > 0 and callable(update):
            update(self.received_ns)
        return 'position'


@dataclass(slots=True)
class _PendingEntry:
    evidence: EntryFillEvidence
    released: asyncio.Event | None = None
    requested: bool = False


def _pending(connector):
    pending = getattr(connector, '_mm_entry_fills', None)
    return pending if isinstance(pending, dict) else {}


class SpotFillHandoff(NamedTuple):
    """Negative evidence for keeping peers only. Never release a fill or fund a new order."""
    checks: frozenset
    first_ns: int
    latest_ns: int
    latest_venue_ms: int | float
    base_credit: Decimal
    quote_credit: Decimal


def spot_fill_handoff(connector, pair, orders):
    """Bind already proved full entries to the entire outstanding account fence."""
    if not orders:
        return None
    side = orders[0].trade_type
    pending = _pending(connector)
    if set(pending) != {(pair, side)}:
        return None
    combined = None
    checks = set()
    credit = Decimal(0)
    with localcontext() as context:
        context.traps[Inexact] = True
        for order in orders:
            evidence = EntryFillEvidence.from_orders((order,))
            if (order.trading_pair != pair or order.trade_type != side or evidence is None
                    or type(evidence.received_ns) is not int or evidence.received_ns <= 0):
                return None
            checks.add(evidence.confirmation_key(pair, side))
            combined = evidence if combined is None else combined.merge(evidence)
            # Exclude the entire incoming credit even if the new wallet
            # already includes it. Keep charging the original order debits.
            amount = Decimal(0)
            for trade in order.order_fills.values():
                if (not valid_fill_price(order, trade.fill_price)
                        or trade.fill_quote_amount != trade.fill_price * trade.fill_base_amount):
                    return None
                amount += trade.fill_quote_amount
            if not 0 < amount == order.executed_amount_quote:
                return None
            credit += order.executed_amount_base if side == TradeType.BUY else amount
    if pending[pair, side].evidence != combined:
        return None
    checks.add(combined.confirmation_key(pair, side))
    return SpotFillHandoff(frozenset(checks), min(t for t, _ in checks), combined.received_ns, _venue_ms(combined.timestamp),
                           credit if side == TradeType.BUY else Decimal(0),
                           credit if side == TradeType.SELL else Decimal(0))


def _release(pending, pair, side):
    current = pending.pop((pair, side))
    if current.released is not None:
        current.released.set()


def retain_entry_fill(connector, pair, side, evidence):
    """One high-water mark per market/side, including across controller replacement."""
    pending = getattr(connector, '_mm_entry_fills', None)
    if not isinstance(pending, dict):
        pending = connector._mm_entry_fills = {}
    key = pair, side
    old = pending.get(key)
    if old is None:
        pending[key] = _PendingEntry(evidence)
    else:
        old.evidence = old.evidence.merge(evidence)


def _directions(name, side):
    return (side,) if name == 'okx' and side is not None else (TradeType.BUY, TradeType.SELL)


def entry_fill_recheck(connector, name, pair, side):
    """Share one notification until the latest evidence is covered. Never grant permission."""
    pending = _pending(connector)
    for direction in _directions(name, side):
        current = pending.get((pair, direction))
        if current:
            if current.released is None:
                current.released = asyncio.Event()
            return current.released


def refresh_entry_fills(connector, name, pair, now, max_age, connectors):
    """Return whether account progress unblocked an entry on this pair."""
    pending = _pending(connector)
    if not pending:
        return False
    before = len(pending)
    waiting = entry_fill_wait(connector, name, pair, None, now, max_age, connectors, observe_only=True)
    return len(pending) < before and (name == 'okx' or not waiting)


def entry_fill_wait(connector, name, pair, side, now, max_age, connectors, *, observe_only=False):
    """Block only new risk. Spot spends on the filled side, hedge legs share a gross cap."""
    pending = _pending(connector)
    if not pending:
        return False
    directions = (TradeType.BUY, TradeType.SELL)
    if name == 'okx':
        if side is not None and (pair, side) not in pending:
            return False
        buy, sell = (pending.get((pair, direction)) for direction in directions)
        if buy and sell and buy.evidence.precedes(sell.evidence):
            directions = directions[::-1]
    for direction in directions:
        current = pending.get((pair, direction))
        if current is not None:
            current.evidence.wait(connector, name, pair, direction, now, max_age, connectors, observe_only=observe_only)
        if name == 'okx' and side == direction:
            return (pair, side) in pending
    return any((pair, direction) in pending for direction in _directions(name, side))
