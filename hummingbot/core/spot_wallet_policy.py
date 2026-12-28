"""Immutable evidence for one synchronous Spot decision. No owner, tracker or I/O."""
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum, auto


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
