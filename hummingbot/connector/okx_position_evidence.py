"""Native OKX position validation and per-leg evidence transitions.

An ordering watermark can advance without authorizing trading. Only publication
of a parsed position supplies both an observation and a fill confirmation.
"""
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import NamedTuple

from hummingbot.connector.okx_account_observations import (
    PositionConfirmation,
    optional_decimal,
    valid_account_time,
    venue_update_ms,
)
from hummingbot.core.data_type.common import PositionMode, PositionSide


def validate_position_rows(rows):
    """Check the entire signed response before using even a single zero leg."""
    if not isinstance(rows, list):
        raise ValueError('OKX SWAP position snapshot is invalid.')
    for row in rows:
        if not isinstance(row, dict) or not valid_account_time(row, venue_update_ms(row)):
            raise ValueError('OKX SWAP position snapshot is invalid.')
        try:
            size = Decimal(str(row['pos']))
        except (KeyError, ArithmeticError, ValueError, TypeError):
            raise ValueError('OKX SWAP position snapshot is invalid.') from None
        if not size.is_finite():
            raise ValueError('OKX SWAP position snapshot is invalid.')
    return rows


def swap_position_rows(response):
    if not isinstance(response, dict) or response.get('code') != '0':
        raise ValueError('OKX SWAP position snapshot is invalid.')
    return validate_position_rows(response.get('data'))


def position_trade_id(row):
    identity = str(row.get('tradeId', ''))
    return (int(identity) or None) if identity.isascii() and identity.isdecimal() else None


class HedgeQuantityConflict(NamedTuple):
    amount: Decimal
    trade_id: int | None
    confirmed_absent: bool = False


@dataclass(frozen=True, slots=True)
class PositionEvidence:
    """One replacement per transition. Object identity also fences delayed reads."""
    pair: str
    venue_ms: int | None = None
    trade_id: int | None = None
    conflict: HedgeQuantityConflict | None = None
    observation: dict | None = None
    confirmation: PositionConfirmation | None = None
    pending: bool = False
    side: PositionSide | None = None
    amount: Decimal | None = None

    def staged(self, row):
        stamp = venue_update_ms(row)
        changed = stamp is not None and stamp != self.venue_ms
        trade_id = position_trade_id(row) or (None if changed else self.trade_id)
        return PositionEvidence(self.pair, stamp or self.venue_ms, trade_id,
                                None if changed else self.conflict, pending=True)

    def accepts(self, row, *, raced, complete, matches_current):
        stamp = venue_update_ms(row)
        if self.venue_ms is None:
            return not raced
        if stamp != self.venue_ms:
            return stamp is not None and stamp > self.venue_ms
        identity = position_trade_id(row)
        ordered = identity is not None and self.trade_id is not None
        if ordered and identity < self.trade_id:
            return False
        conflict = self.conflict
        if conflict is not None:
            if conflict.confirmed_absent:
                if identity is not None and conflict.trade_id is not None and identity > conflict.trade_id:
                    return True
                return complete and not raced and Decimal(str(row['pos'])) == 0
            return complete and not raced and (
                conflict.trade_id is None or identity is not None and identity >= conflict.trade_id)
        if ordered and identity > self.trade_id:
            return True
        return not raced and (complete or matches_current())


class _FieldView(Mapping):
    """Existing readers can look up a field in O(1) without a second writable index."""

    def __init__(self, state, field):
        self.state, self.field = state, field

    def __getitem__(self, key):
        record = self.state.legs[key]
        value = getattr(record, self.field)
        if value is None:
            raise KeyError(key)
        if self.field != 'venue_ms' and not self.state.current(key, record):
            raise KeyError(key)
        return value

    def __iter__(self):
        return (key for key in self.state.legs if key in self)

    def __len__(self):
        return sum(1 for _ in self)


class PositionState:
    """The engine retains quantities while their authority is withdrawn."""

    def __init__(self, trading):
        self.trading = trading
        self.legs: dict[str, PositionEvidence] = {}
        self.observations = _FieldView(self, 'observation')
        self.confirmations = _FieldView(self, 'confirmation')
        self.update_ms = _FieldView(self, 'venue_ms')
        self.snapshots = {}
        self.absence = {}
        self.versions = {}
        self.rechecks = {}

    def current(self, key, record):
        position = self.trading.account_positions.get(key)
        return (record.pair not in self.rechecks and position is not None
                and position.trading_pair == record.pair and position.position_side == record.side
                and position.amount == record.amount)

    def matches_engine(self, pairs, *, account=False):
        """Reject pending, removed or externally changed legs for the requested scope."""
        if not pairs.isdisjoint(self.rechecks):
            return False
        positions = self.trading.account_positions
        for key, leg in self.legs.items():
            if leg.pair in pairs and (leg.pending or (leg.observation is not None and not self.current(key, leg))):
                return False
        return all(key in self.observations if position.trading_pair in pairs else not account
                   for key, position in positions.items())

    def complete(self, pair, observed_keys):
        # Include private positions still waiting for contract metadata.
        known = {key for key, position in self.trading.account_positions.items() if position.trading_pair == pair}
        known.update(key for key, leg in self.legs.items()
                     if leg.pair == pair and (leg.pending or leg.observation is not None))
        for key in known - observed_keys:
            self.omit(key, pair)
        self.rechecks.pop(pair, None)
        self.snapshots[pair] = time.time()

    def advance(self, pair):
        self.versions[pair] = self.versions.get(pair, 0) + 1

    def invalidate(self, pair):
        # A malformed response invalidates the entire pair, including private
        # updates received during that response and legs still awaiting metadata.
        self.advance(pair)
        self.snapshots.pop(pair, None)
        self.rechecks.setdefault(pair, {})
        for key in tuple(self.absence):
            if key[0] == pair:
                del self.absence[key]
        for key, leg in self.legs.items():
            if leg.pair == pair:
                self.legs[key] = replace(leg, observation=None, confirmation=None)

    def stage(self, key, pair, row):
        previous = self.legs.get(key) or PositionEvidence(pair)
        self.legs[key] = previous.staged(row)
        return self.legs[key]

    def dispute(self, key, conflict):
        leg = self.legs[key]
        self.advance(leg.pair)
        self.snapshots.pop(leg.pair, None)
        self.legs[key] = replace(leg, observation=None, confirmation=None, conflict=conflict, pending=True)

    def omit(self, key, pair):
        previous = self.legs.get(key) or PositionEvidence(pair)
        conflict = None
        if self.trading.position_mode == PositionMode.HEDGE and (previous.venue_ms is not None or previous.conflict is not None):
            last = previous.conflict.trade_id if previous.conflict else None
            conflict = HedgeQuantityConflict(Decimal(0), max(last or 0, previous.trade_id or 0) or None, True)
        self.trading.remove_position(key)
        self.legs[key] = PositionEvidence(pair, previous.venue_ms, previous.trade_id, conflict)

    def publish(self, pair, key, row, position, read_started_ns=0, previous=None):
        """Commit quantity and evidence together, without yielding to other writers."""
        leg = (self.legs.get(key) or PositionEvidence(pair)).staged(row)
        if position is None:
            if leg.trade_id is not None or (leg.conflict and leg.conflict.confirmed_absent):
                self.legs[key] = leg
                self.omit(key, pair)
            else:
                self.trading.remove_position(key)
                self.legs[key] = PositionEvidence(pair, leg.venue_ms, leg.trade_id)
            return
        stamp, identity = venue_update_ms(row), position_trade_id(row)
        if previous is None:
            previous = self.confirmations.get(key)
        current = self.trading.account_positions.get(key)
        if (not read_started_ns and previous is not None and current is not None
                and (position.position_side, position.amount) == (current.position_side, current.amount)
                and (stamp, identity) == (previous.venue_ms, previous.trade_id)):
            read_started_ns = previous.read_started_ns
        observation = dict(observed_at=time.time(), margin_mode=row.get('mgnMode') or None,
                           margin=optional_decimal(row.get('margin')), liquidation_price=optional_decimal(row.get('liqPx')))
        proof = PositionEvidence(
            pair, leg.venue_ms, leg.trade_id, observation=observation, side=position.position_side,
            amount=position.amount, confirmation=PositionConfirmation(stamp, identity, read_started_ns))
        self.trading.set_position(key, position)
        if row.get('mgnMode') != 'isolated':
            self.absence.pop((pair, position.position_side), None)
        self.legs[key] = proof
