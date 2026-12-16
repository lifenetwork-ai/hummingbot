"""Loop-local account limits for managed maker quotes. No connector I/O."""
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from hummingbot.core.data_type.common import TradeType
from hummingbot.core.order_submission_guard import admission_balance

ZERO = Decimal(0)


def available_quote(connector, *, spot=None, connectors=None):
    if spot is None:
        spot = getattr(connector, 'name', None) == 'okx'
    return admission_balance(connector, 'USDT', connectors=connectors).spendable(spot=spot)


def entry_funds(connector, pair, *, spot, connectors=None):
    quote = available_quote(connector, spot=spot, connectors=connectors)
    base = admission_balance(connector, pair.split('-')[0], connectors=connectors).spendable(spot=True) if spot else ZERO
    return quote, base


def quote_collateral(notional, leverage, *, closing_fee=None):
    if closing_fee is not None:
        return notional * closing_fee.rate + closing_fee.flat_quote
    return notional / leverage


@dataclass(slots=True)
class QuoteBudget:
    """A fresh budget for one proposal batch, queued quote or native check."""
    long: Decimal
    short: Decimal
    quote: Decimal
    base: Decimal
    allocation: Optional[Decimal]
    fit_spot: bool = False
    planned_buy: Decimal = ZERO

    def reserve(self, side, amount, price, *, spot, leverage, within_caps, limits=None, closing_fee=None):
        """Consume only accepted quotes. A close reserves fees but never releases exposure."""
        if (side not in (TradeType.BUY, TradeType.SELL) or not price.is_finite() or price <= 0
                or not amount.is_finite() or amount <= 0):
            return 'order_size_rejected'
        notional = amount * price
        if self.allocation is not None and notional > self.allocation:
            return 'allocation_limit'
        long, short = self.long, self.short
        if closing_fee is None:
            if side == TradeType.BUY:
                long += amount
            elif not spot:
                short += amount
            if not within_caps(long, short, limits=limits):
                return 'inventory_limit'
        if spot and side == TradeType.SELL:
            if amount > self.base:
                return 'insufficient_base_balance'
            self.base -= amount
        else:
            required = quote_collateral(notional, leverage, closing_fee=closing_fee)
            if not required.is_finite() or required < 0 or required > self.quote:
                return 'insufficient_quote_balance'
            self.quote -= required
        self.long, self.short = long, short
        if self.allocation is not None:
            self.allocation -= notional
        return None
