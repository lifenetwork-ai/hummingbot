"""Loop-local account limits for managed maker quotes. No connector I/O."""
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from hummingbot.core.admission_snapshot import receiving_asset
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.order_submission_guard import admission_balance
from hummingbot.core.spot_wallet_policy import SpotFunds, WalletAction, WalletComparison

ZERO = Decimal(0)


class SpotRequotePacing:
    """Slow down replenishment after wallet withdrawals, never stops or final checks."""

    INTERVAL_NS = 200_000_000
    REBUILD_NS = 2_000_000_000
    REPEAT_WINDOW_NS = 5_000_000_000

    def __init__(self):
        self._history = {}
        self._next_side = {}
        self._until = 0
        self._handoffs = set()
        self._opening_pair = None
        self.wake_ns = None

    def withdrawn(self, config, now):
        # Missing quote metadata must never prevent a stop.
        level = getattr(config, 'level_id', None)
        price = getattr(config, 'entry_price', None)
        if not isinstance(level, str) or not level or not isinstance(price, Decimal) or not price.is_finite():
            return
        # One record per ladder level. Small inventory changes must not
        # turn the same price into an immediately eligible replacement.
        last = self._history.get(level)
        delay = 0
        if last and last[0] == price and now - last[1] < self.REPEAT_WINDOW_NS:
            delay = min(self.REBUILD_NS, max(500_000_000, last[2] * 2))
        self._history[level] = (price, now, delay)
        # A slow signed read or cancellation must not use up the pacing
        # window before the first replacement can even be queued.
        self._until = None
        self._handoffs.clear()
        self._opening_pair = None

    def rebuilding(self, now):
        return self._until is None or now < self._until

    def filled_levels(self, levels):
        # Only verified completed levels can bypass the ordinary pacing interval.
        self._handoffs = set(levels)

    def is_handoff(self, config):
        return (config.side, config.level_id) in self._handoffs

    def queued_batch(self, entries, now):
        # Only a pair of ordinary peers in the first wave can precede a late
        # checkpoint. The next batch consumes the opportunity unconditionally.
        self._opening_pair = None
        if (self._until is None and self._handoffs and len(entries) == 2 and entries[0].side != entries[1].side
                and not any(self.is_handoff(entry) for entry in entries)):
            self._opening_pair = {entry.side: entry.id for entry in entries}
        for entry in entries:
            self.queued(entry.side, now, level_id=entry.level_id)

    def follows_opening_pair(self, config, now, pending_creates):
        return (self._opening_pair is not None and self._opening_pair == pending_creates
                and self.is_handoff(config) and now < self._next_side[config.side])

    def _wake_at(self, deadline):
        if self.wake_ns is None or deadline < self.wake_ns:
            self.wake_ns = deadline

    def waiting(self, config, now):
        # Replacing a proven fill does not add a new depth level. Keep the
        # same-price withdrawal backoff even for this first handoff batch.
        deadline = 0 if self.is_handoff(config) else self._next_side.get(config.side, 0)
        last = self._history.get(config.level_id)
        if last and last[0] == config.entry_price:
            deadline = max(deadline, last[1] + last[2])
        if deadline <= now:
            return False
        self._wake_at(deadline)
        return True

    def queued(self, side, now, *, level_id=None):
        # Only a successful queue handoff consumes a turn.
        if self._until is None:
            self._until = now + self.REBUILD_NS
        # A bounded wave may leave other completed levels waiting for a slot.
        self._handoffs.discard((side, level_id))
        self._next_side[side] = now + self.INTERVAL_NS
        self._wake_at(self._next_side[side])


def available_quote(connector, *, spot=None, connectors=None):
    if spot is None:
        spot = getattr(connector, 'name', None) == 'okx'
    return admission_balance(connector, 'USDT', connectors=connectors).spendable(spot=spot)


class WalletUnavailable(ValueError):
    def __init__(self, funds, side):
        super().__init__('account_balance_unavailable')
        missing = tuple(key for key, value in (('quote', funds.quote), ('base', funds.base)) if value is None)
        self.missing = dict.fromkeys(('BUY', 'SELL') if side is None else (side.name,), missing)


def spot_funds(connector, pair, *, connectors=None):
    """Read both dependencies in the same admission turn, including on a partial failure."""
    def sample(asset):
        version = None
        try:
            evidence = admission_balance(connector, asset, connectors=connectors)
            version = evidence.evidence_ms
            return evidence.spendable(spot=True), version
        except ValueError:
            return None, version

    quote, quote_version = sample('USDT')
    base, base_version = sample(pair.split('-')[0])
    return SpotFunds(quote, base, (quote_version, base_version))


def entry_funds(connector, pair, *, spot, connectors=None, side=None):
    if not spot:
        return available_quote(connector, spot=False, connectors=connectors), ZERO
    funds = spot_funds(connector, pair, connectors=connectors)
    # Only the exact native order can budget zero spending in the receiving
    # currency. Proposals and the raw SpotFunds observation still require both.
    if side == TradeType.BUY and receiving_asset(connector) == pair.split('-')[0]:
        funds = SpotFunds(funds.quote, ZERO, funds.versions)
    elif side == TradeType.SELL and receiving_asset(connector) == 'USDT':
        funds = SpotFunds(ZERO, funds.base, funds.versions)
    action = WalletAction.SIZE if side is None else WalletAction.SEND
    unavailable = funds.quote is None or funds.base is None
    comparison = getattr(getattr(connector, 'wallet_evidence', None), 'comparison', None)
    if isinstance(comparison, WalletComparison):
        for buy in ((True, False) if side is None else (side == TradeType.BUY,)):
            comparison.observe('account_balance_unavailable' if unavailable else None, action, buy=buy, funds=funds)
    if unavailable:
        raise WalletUnavailable(funds, side)
    return funds.quote, funds.base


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
    planned_buy: Optional[Decimal] = ZERO
    fit_outflow: bool = False

    def reserve(self, side, amount, price, *, spot, leverage, within_caps, limits=None, closing_fee=None, spot_debit=None):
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
        if spot:
            principal = amount if side == TradeType.SELL else notional
            required = principal if spot_debit is None else spot_debit
            if not required.is_finite() or required < principal:
                return 'fee_basis_unavailable'
        else:
            required = quote_collateral(notional, leverage, closing_fee=closing_fee)
        if spot and side == TradeType.SELL:
            if required > self.base:
                return 'insufficient_base_balance'
            self.base -= required
        else:
            if not required.is_finite() or required < 0 or required > self.quote:
                return 'insufficient_quote_balance'
            self.quote -= required
        self.long, self.short = long, short
        if self.allocation is not None:
            self.allocation -= notional
        return None
