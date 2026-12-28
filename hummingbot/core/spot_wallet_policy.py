"""Immutable evidence for one synchronous Spot decision. No owner, tracker or I/O."""
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum, auto
from typing import NamedTuple


class ObligationState(Enum):
    UNKNOWN = auto()
    PROVED_ZERO = auto()
    VERIFIED = auto()


@dataclass(frozen=True, slots=True, repr=False)
class BuyObligations:
    state: ObligationState = ObligationState.UNKNOWN
    principal: Decimal | None = None
    cost: Decimal | None = None
    blocker: str | None = 'mark_reservation_unverified'


@dataclass(frozen=True, slots=True, repr=False)
class SpotBook:
    scope: tuple
    generation: int
    terms: tuple


@dataclass(frozen=True, slots=True, repr=False)
class Valuation:
    margin: Decimal
    frozen_floor: Decimal
    funding_limit: Decimal
    basis_changed: bool
    signed_surplus: bool

    def blocker(self, holds: BuyObligations):
        # Preserve the original positive-reservation requirement even for an
        # empty book. Proved absence is not evidence explaining a changed hold.
        if holds.state is not ObligationState.VERIFIED or holds.principal is None or holds.cost is None:
            return holds.blocker or 'mark_reservation_unverified'
        if (not 0 < holds.principal <= holds.cost <= self.funding_limit or holds.principal > self.frozen_floor
                or self.basis_changed and holds.principal > self.margin):
            return 'mark_reservation_short'
        return None


class SpotRetentionProof(NamedTuple):
    deadline_ns: int
    can_wait_before_send: bool
    exact_cash_holds: bool
    independent_sell_cover: bool
    transport_buy_cover: bool
    transport_sell_cover: bool
    quote_disputed: bool
    committed_buys_funded: bool
    sells_funded: bool

    def withdrawal_reason(self, *, buy, before_send, pending, scoped_transport):
        return decide_wallet(WalletAction.KEEP, buy=buy, retention=self, before_send=before_send,
                             pending=pending, scoped_transport=scoped_transport).blocker

    def blocker(self, *, buy, before_send, pending, scoped_transport):
        if scoped_transport and (self.transport_buy_cover if buy else self.transport_sell_cover):
            return None
        if before_send:
            return None if self.can_wait_before_send else 'pending_create'
        if buy and self.quote_disputed and (pending or not self.committed_buys_funded):
            return 'quote_balance_unverified'
        if not buy and not self.sells_funded:
            return 'base_balance_unverified'
        if pending and not self.exact_cash_holds and (buy or not self.independent_sell_cover):
            return 'pending_create'
        return None


class WalletAction(Enum):
    KEEP = auto()
    SIZE = auto()
    SEND = auto()


@dataclass(frozen=True, slots=True, repr=False)
class SpotFunds:
    quote: Decimal | None
    base: Decimal | None
    versions: tuple[int | None, int | None]


@dataclass(frozen=True, slots=True)
class WalletDecision:
    action: WalletAction
    buy: bool
    blocker: str | None
    missing: tuple[str, ...]
    versions: tuple[int | None, int | None]
    deadline_ns: int | None = None

    @property
    def allowed(self):
        return self.blocker is None


def decide_wallet(action, *, buy, funds=None, retention=None, independent_sell=False,
                  before_send=False, pending=False, scoped_transport=False):
    """Decide the wallet dependency only. No result grants transport or frees a hold."""
    if action is WalletAction.KEEP:
        if retention is None:
            return WalletDecision(action, buy, 'unverified_executor', ('reservation',), (None, None))
        blocker = retention.blocker(buy=buy, before_send=before_send, pending=pending, scoped_transport=scoped_transport)
        dependency = {'quote_balance_unverified': 'quote', 'base_balance_unverified': 'base'}.get(blocker, 'reservation')
        return WalletDecision(action, buy, blocker, (dependency,) if blocker else (), (None, None), retention.deadline_ns)
    if action not in (WalletAction.SIZE, WalletAction.SEND) or funds is None:
        return WalletDecision(action, buy, 'account_balance_unavailable', ('quote', 'base'), (None, None))
    # A local sizing experiment may use proved base alone. Never propagate
    # this exemption into admission, a shared wallet, fees or inventory skew.
    need_quote = action is WalletAction.SEND or buy or not independent_sell
    missing = (('quote',) if need_quote and funds.quote is None else ()) + (('base',) if funds.base is None else ())
    return WalletDecision(action, buy, 'account_balance_unavailable' if missing else None, missing, funds.versions)
