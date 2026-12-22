"""Keep account evidence independent of the lifetime of an OKX entry executor."""
import math
from typing import NamedTuple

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

    def wait(self, connector, name, pair, side, now, max_age, connectors):
        if not self.valid_time():
            return 'timestamp'
        try:
            reason = self._account_wait(connector, name, pair, side, now, max_age, connectors)
        except (ValueError, ArithmeticError, AttributeError, TypeError):
            return 'account'
        if reason is None:
            pending = getattr(connector, '_mm_entry_fills', None)
            if isinstance(pending, dict):
                if pending.get((pair, side)) == self:
                    del pending[pair, side]
                # A later SELL can leave a signed zero in place of the
                # earlier BUY's base row (and conversely for quote cash).
                if name == 'okx':
                    opposite = TradeType.SELL if side == TradeType.BUY else TradeType.BUY
                    older = pending.get((pair, opposite))
                    if older is not None and older.precedes(self):
                        del pending[pair, opposite]
        return reason

    def precedes(self, other):
        return self.valid_time() and other.valid_time() and _venue_ms(self.timestamp) < _venue_ms(other.timestamp)

    def _account_wait(self, connector, name, pair, side, now, max_age, connectors):
        if name == 'okx':
            reason = BalanceVerifier.spot_fill_wait(connector, pair, side, self.timestamp, self.received_ns,
                                                    now, max_age, connectors=connectors)
            update = getattr(connector, 'request_fill_confirmation' if reason else 'resolve_fill_confirmation', None)
            if self.received_ns > 0 and callable(update):
                update(self.received_ns, scope=(pair, side, self.timestamp))
            return reason
        leg = PositionSide.LONG if side == TradeType.BUY else PositionSide.SHORT
        if BalanceVerifier.position_covers_fill(connector, pair, leg, *self, now, max_age):
            return None
        request = getattr(connector, 'request_fill_confirmation', None)
        if self.received_ns > 0 and callable(request):
            request(self.received_ns)
        return 'position'


def retain_entry_fill(connector, pair, side, evidence):
    """One high-water mark per market/side, including across controller replacement."""
    pending = getattr(connector, '_mm_entry_fills', None)
    if not isinstance(pending, dict):
        pending = connector._mm_entry_fills = {}
    key = pair, side
    old = pending.get(key)
    pending[key] = evidence if old is None else old.merge(evidence)


def entry_fill_wait(connector, name, pair, side, now, max_age, connectors):
    """Block only new risk. Spot spends on the filled side, hedge legs share a gross cap."""
    pending = getattr(connector, '_mm_entry_fills', None)
    if not isinstance(pending, dict) or not pending:
        return False
    directions = (TradeType.BUY, TradeType.SELL)
    if name == 'okx':
        if side is not None and (pair, side) not in pending:
            return False
        buy, sell = (pending.get((pair, direction)) for direction in directions)
        if buy and sell and buy.precedes(sell):
            directions = directions[::-1]
    for direction in directions:
        evidence = pending.get((pair, direction))
        if evidence is not None:
            evidence.wait(connector, name, pair, direction, now, max_age, connectors)
        if name == 'okx' and side == direction:
            return (pair, side) in pending
    return any((pair, direction) in pending for direction in directions)
