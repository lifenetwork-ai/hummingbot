"""Immutable evidence for one synchronous Spot decision. No owner, tracker or I/O."""
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum, auto
from typing import Literal, NamedTuple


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

    def cover_blocker(self, frozen_floor: Decimal, funding_limit: Decimal):
        # Proved absence is not evidence explaining a changed hold.
        if self.state is not ObligationState.VERIFIED or self.principal is None or self.cost is None:
            return self.blocker or 'mark_reservation_unverified'
        if not 0 < self.principal <= self.cost <= funding_limit or self.principal > frozen_floor:
            return 'mark_reservation_short'
        return None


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
    cash_capped: bool
    signed_surplus: bool

    def blocker(self, holds: BuyObligations):
        floor = min(self.frozen_floor, self.margin) if self.cash_capped else self.frozen_floor
        return holds.cover_blocker(floor, self.funding_limit)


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
    buy_handoff_covered: bool
    sell_handoff_covered: bool
    require_peer_ack: bool
    resting_basis: Literal['read', 'allocation', 'allocation_dust', 'fill', 'fill_read', 'pending_peer', 'private_tie'] | None = None

    @classmethod
    def acknowledged(cls, deadline_ns, *, buy, sell, quote_disputed, discounted_base=False):
        """Independent cover only keeps eligible peers with their original venue ACK."""
        return cls(deadline_ns, can_wait_before_send=False, exact_cash_holds=False, independent_sell_cover=False,
                   transport_buy_cover=False, transport_sell_cover=False, quote_disputed=quote_disputed,
                   committed_buys_funded=buy, sells_funded=sell, buy_handoff_covered=False,
                   sell_handoff_covered=False, require_peer_ack=True,
                   resting_basis='allocation_dust' if discounted_base else 'allocation')

    def needs_ack(self, *, buy):
        return self.require_peer_ack or (not buy and self.sell_handoff_covered)

    def withdrawal_reason(self, *, buy, before_send, pending, scoped_transport, same_side_fill=False,
                          peer_ack=False, comparison=None, versions=(None, None)):
        reference = self.blocker(buy=buy, before_send=before_send, pending=pending, scoped_transport=scoped_transport,
                                 same_side_fill=same_side_fill, peer_ack=peer_ack)
        if isinstance(comparison, WalletComparison):
            comparison.observe(reference, WalletAction.KEEP, buy=buy, retention=self, before_send=before_send,
                               pending=pending, scoped_transport=scoped_transport, same_side_fill=same_side_fill,
                               peer_ack=peer_ack, versions=versions)
        return reference

    def blocker(self, *, buy, before_send, pending, scoped_transport, same_side_fill=False, peer_ack=False):
        if self.require_peer_ack and not peer_ack:
            return 'ack_unverified'
        handoff_covered = self.buy_handoff_covered if buy else self.sell_handoff_covered and peer_ack
        if same_side_fill and (not handoff_covered or before_send or pending):
            return 'fill_pending'
        if scoped_transport and (self.transport_buy_cover if buy else self.transport_sell_cover):
            return None
        if before_send:
            return None if self.can_wait_before_send else 'pending_create'
        if buy and (self.quote_disputed or self.require_peer_ack) and (pending or not self.committed_buys_funded):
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


def decide_wallet(action, *, buy, funds=None, retention=None, versions=(None, None), independent_sell=False,
                  before_send=False, pending=False, scoped_transport=False, same_side_fill=False, peer_ack=False):
    """Decide the wallet dependency only. No result grants transport or frees a hold."""
    if action is WalletAction.KEEP:
        if retention is None:
            return WalletDecision(action, buy, 'unverified_executor', ('reservation',), (None, None))
        blocker = retention.blocker(buy=buy, before_send=before_send, pending=pending, scoped_transport=scoped_transport,
                                    same_side_fill=same_side_fill, peer_ack=peer_ack)
        dependency = {'quote_balance_unverified': 'quote', 'base_balance_unverified': 'base'}.get(blocker, 'reservation')
        return WalletDecision(action, buy, blocker, (dependency,) if blocker else (), versions, retention.deadline_ns)
    if action not in (WalletAction.SIZE, WalletAction.SEND) or funds is None:
        return WalletDecision(action, buy, 'account_balance_unavailable', ('quote', 'base'), (None, None))
    # A local sizing experiment may use proved base alone. Never propagate
    # this exemption into admission, a shared wallet, fees or inventory skew.
    need_quote = action is WalletAction.SEND or buy or not independent_sell
    missing = (('quote',) if need_quote and funds.quote is None else ()) + (('base',) if funds.base is None else ())
    return WalletDecision(action, buy, 'account_balance_unavailable' if missing else None, missing, funds.versions)


@dataclass(slots=True)
class WalletComparison:
    """Lifetime counts and one bounded mismatch per connector, with no balances or identities."""
    enabled: bool = True
    compared: int = 0
    differences: int = 0
    unsupported: int = 0
    dropped: int = 0
    last: WalletDecision | None = None
    previous: str | None = None
    fill_peers: int = 0
    fill_reviews: int = 0
    last_fill_review: tuple | None = None

    def observe(self, reference, action, *, buy, **inputs):
        if not self.enabled:
            return
        try:
            decision = decide_wallet(action, buy=buy, **inputs)
            if decision.blocker != reference:
                self.differences += 1
                self.unsupported += int(decision.allowed)
                self.last, self.previous = decision, reference
            self.compared += 1
        except Exception:
            # Neither the outcome nor the lifetime of a live order depends on a comparison.
            self.dropped += 1

    def fields(self):
        fields = dict(wallet_fill_reviews_total=self.fill_reviews, wallet_fill_peers_total=self.fill_peers,
                      wallet_shadow_total=self.compared, wallet_shadow_differences_total=self.differences,
                      wallet_shadow_unsupported_total=self.unsupported, wallet_shadow_dropped_total=self.dropped)
        if self.last is not None:
            row = self.last
            fields.update(wallet_shadow_last=':'.join((row.action.name.lower(), 'buy' if row.buy else 'sell',
                                                      self.previous or 'allowed', row.blocker or 'allowed', ','.join(row.missing))),
                          wallet_shadow_quote_ms=row.versions[0], wallet_shadow_base_ms=row.versions[1])
        return fields
