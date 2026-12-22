"""Native OKX position validation and per-leg evidence transitions.

An ordering watermark can advance without authorizing trading. Only publication
of a parsed position supplies both an observation and a fill confirmation.
"""
import asyncio
import math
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


def _position_prices(row):
    mark = optional_decimal(row.get('markPx'))
    return dict(margin=optional_decimal(row.get('margin')), liquidation_price=optional_decimal(row.get('liqPx')),
                mark_price=mark if mark is not None and mark > 0 else None)


def position_identity(row):
    """A malformed close must never be routed to a cross leg by default."""
    symbol, side, margin = row.get('instId'), row.get('posSide'), row.get('mgnMode')
    if (not isinstance(symbol, str) or not symbol.endswith('-SWAP') or not symbol[:-5].strip()
            or side not in ('long', 'short', 'net')
            or margin not in ('cross', 'isolated')):
        raise ValueError('OKX SWAP position snapshot is invalid.')
    isolated_id = row.get('posId') if margin == 'isolated' else None
    if margin == 'isolated' and (not isinstance(isolated_id, str) or not isolated_id.strip()):
        raise ValueError('OKX SWAP position snapshot is invalid.')
    return symbol, side, isolated_id


def position_contracts(row):
    """Only net positions encode direction in the sign of the contract count."""
    try:
        size = Decimal(str(row['pos']))
    except (KeyError, ArithmeticError, ValueError, TypeError):
        raise ValueError('OKX SWAP position snapshot is invalid.') from None
    if not size.is_finite() or (row.get('posSide') != 'net' and size < 0):
        raise ValueError('OKX SWAP position snapshot is invalid.')
    return size


class PositionModeConflict(ValueError):
    def __init__(self, row):
        super().__init__('OKX SWAP position conflicts with hedge mode.')
        self.row = row


def cross_hold_compatible(amount, margin_mode):
    """A flat leg contributes no exposure. An open isolated leg cannot back a cross hold."""
    return not amount or margin_mode == 'cross'


def validate_position_rows(rows, *, position_mode=None):
    """Check the entire signed response before using even a single zero leg."""
    if not isinstance(rows, list):
        raise ValueError('OKX SWAP position snapshot is invalid.')
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or not valid_account_time(row, venue_update_ms(row)):
            raise ValueError('OKX SWAP position snapshot is invalid.')
        identity = position_identity(row)
        if position_mode == PositionMode.HEDGE and identity[1] == 'net':
            raise PositionModeConflict(row)
        if identity in seen:
            raise ValueError('OKX SWAP position snapshot is invalid.')
        seen.add(identity)
        position_contracts(row)
    return rows


def swap_position_rows(response, *, position_mode=None):
    if not isinstance(response, dict) or response.get('code') != '0':
        raise ValueError('OKX SWAP position snapshot is invalid.')
    return validate_position_rows(response.get('data'), position_mode=position_mode)


def position_is_fresh(stamp, now, max_age):
    return (type(stamp) in (int, float) and math.isfinite(stamp)
            and type(now) in (int, float) and math.isfinite(now) and 0 <= now - stamp <= max_age)


class PositionEvidenceUnavailable(ValueError):
    def __init__(self):
        super().__init__('reduction_position_unavailable')


def verified_hedge_amounts(connector, pair, now, max_age, *, include_isolated):
    """Require proof of each cross leg or its absence. Only cross can fund a cross close."""
    if connector.position_mode != PositionMode.HEDGE:
        raise PositionEvidenceUnavailable()
    # An isolated push awaiting metadata is not yet visible in account_positions.
    if include_isolated and not connector.position_evidence_is_current(pair):
        raise PositionEvidenceUnavailable()
    amounts = {PositionSide.LONG: Decimal(0), PositionSide.SHORT: Decimal(0)}
    cross = set()
    for key, position in connector.account_positions.items():
        if position.trading_pair != pair:
            continue
        observation = connector.position_observations.get(key)
        if not isinstance(observation, dict):
            raise PositionEvidenceUnavailable()
        mode = observation.get('margin_mode')
        if mode == 'isolated' and not include_isolated:
            continue
        leg, amount = position.position_side, position.amount
        if (leg not in amounts or mode not in ('cross', 'isolated')
                or not position_is_fresh(observation.get('observed_at'), now, max_age)
                or not amount.is_finite() or (leg == PositionSide.LONG and amount < 0)
                or (leg == PositionSide.SHORT and amount > 0)):
            raise PositionEvidenceUnavailable()
        if mode == 'cross':
            if leg in cross:
                raise PositionEvidenceUnavailable()
            cross.add(leg)
        amounts[leg] += abs(amount)
    for leg in amounts:
        if leg not in cross and not position_is_fresh(connector.position_absence_times.get((pair, leg)), now, max_age):
            raise PositionEvidenceUnavailable()
    return amounts[PositionSide.LONG], amounts[PositionSide.SHORT]


def position_trade_id(row):
    identity = str(row.get('tradeId', ''))
    return (int(identity) or None) if identity.isascii() and identity.isdecimal() else None


def position_push_ms(row, stamp):
    """pTime orders observations of an unchanged position, never executions."""
    push = venue_update_ms(row, 'pTime')
    if push is not None and (stamp is None or push >= stamp) and valid_account_time(row, push):
        return push
    return None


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
    push_ms: int | None = None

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
        self.update_event = asyncio.Event()
        self.legs: dict[str, PositionEvidence] = {}
        self.observations = _FieldView(self, 'observation')
        self.confirmations = _FieldView(self, 'confirmation')
        self.update_ms = _FieldView(self, 'venue_ms')
        self.snapshots = {}
        self.absence = {}
        self.versions = {}
        self.rechecks = {}
        self._unidentified: dict[tuple[str, str, str], PositionEvidence] = {}

    def invalidate_identity(self, pair, row):
        self.invalidate(pair)
        side = row.get('posSide')
        if side not in ('long', 'short', 'net') or venue_update_ms(row) is None:
            return
        # A missing posId on an isolated update cannot supersede cross.
        # Only an unknown margin mode needs to fence both possible modes.
        margin = row.get('mgnMode')
        modes = (margin,) if margin in ('cross', 'isolated') else ('cross', 'isolated')
        for mode in modes:
            identity = row['instId'], side, mode
            previous = self._unidentified.get(identity, PositionEvidence(pair))
            if previous.accepts(row, raced=False, complete=True, matches_current=None):
                self._unidentified[identity] = previous.staged(row)

    def accepts(self, key, row, *, raced, complete, matches_current):
        bound = self._unidentified.get((row['instId'], row['posSide'], row['mgnMode']))
        if bound and not bound.accepts(row, raced=False, complete=True, matches_current=None):
            return False
        leg = self.legs.get(key)
        if leg is None:
            return not raced
        return leg.accepts(row, raced=raced, complete=complete, matches_current=matches_current)

    def current(self, key, record):
        position = self.trading.account_positions.get(key)
        return (record.pair not in self.rechecks and position is not None
                and position.trading_pair == record.pair and position.position_side == record.side
                and position.amount == record.amount)

    def skip_private_replay(self, key, row, push_ms, *, request_refresh, matches_current):
        """Run after quantity validation, before advancing the in-flight REST fence."""
        leg = self.legs.get(key)
        if (leg is None or leg.observation is None or not self.current(key, leg)
                or venue_update_ms(row) != leg.venue_ms):
            return False
        identity = position_trade_id(row)
        if identity is not None and leg.trade_id is not None and identity > leg.trade_id:
            return False
        if leg.venue_ms is None:
            try:
                if not matches_current():
                    return False
            except (KeyError, ValueError, ArithmeticError):
                # Defer malformed or cold legs to the normal staging path,
                # which fences this leg without erasing its peer's absence.
                return False
        observation = leg.observation
        if push_ms is not None and leg.push_ms is None:
            # Do not displace a signed observation with a queued push
            # from before the read completed. Both values are Unix time.
            return push_ms <= observation['observed_at'] * 1000
        if push_ms is not None and push_ms != leg.push_ms:
            return push_ms < leg.push_ms

        # Equal or missing clocks cannot renew authority. If the optional
        # fields disagree, withdraw them together until a new observation.
        prices = _position_prices(row)
        if (any(observation.get(key) is not None for key in prices)
                and any(observation.get(key) != value for key, value in prices.items())):
            self.advance(leg.pair)
            self.legs[key] = replace(leg, observation=dict(observation, liquidation_price=None, margin=None, mark_price=None))
            request_refresh()
        return True

    def outside_pairs(self, configured):
        """Account risk also includes updates that never reached the position cache."""
        pairs = set(self.rechecks)
        pairs.update(leg.pair for leg in self.legs.values() if leg.pending or leg.observation is not None)
        pairs.update(position.trading_pair for position in self.trading.account_positions.values())
        return pairs.difference(configured)

    def matches_engine(self, pairs, *, account=False):
        """Reject pending, removed or externally changed legs for the requested scope."""
        if not pairs.isdisjoint(self.rechecks) or (account and self.outside_pairs(pairs)):
            return False
        positions = self.trading.account_positions
        for key, leg in self.legs.items():
            if leg.pair in pairs and (leg.pending or (leg.observation is not None and not self.current(key, leg))):
                return False
        return all(key in self.observations for key, position in positions.items() if position.trading_pair in pairs)

    def complete(self, pair, observed_keys, *, configured=True):
        # Include private positions still waiting for contract metadata.
        known = {key for key, position in self.trading.account_positions.items() if position.trading_pair == pair}
        known.update(key for key, leg in self.legs.items()
                     if leg.pair == pair and (leg.pending or leg.observation is not None))
        for key in known - observed_keys:
            self.omit(key, pair)
        self.rechecks.pop(pair, None)
        if configured:
            self.snapshots[pair] = time.time()
        else:
            self.snapshots.pop(pair, None)
            for side in (PositionSide.LONG, PositionSide.SHORT):
                self.absence.pop((pair, side), None)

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

    def publish_private(self, pair, key, row, position, *, previous, push_ms, request_refresh):
        # Execution ordering can establish a new size even without a price clock.
        if position is not None and push_ms is None and (row.get('liqPx') or row.get('margin') or row.get('markPx')):
            row = dict(row, liqPx=None, margin=None, markPx=None)
            request_refresh()
        self.publish(pair, key, row, position, previous=previous, push_ms=push_ms)

    def publish(self, pair, key, row, position, read_started_ns=0, previous=None, *, push_ms=None):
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
        now = time.time()
        observed_at = min(now, push_ms / 1000) if push_ms is not None else now
        observation = dict(observed_at=observed_at, margin_mode=row.get('mgnMode') or None, **_position_prices(row))
        proof = PositionEvidence(
            pair, leg.venue_ms, leg.trade_id, observation=observation, side=position.position_side,
            amount=position.amount, confirmation=PositionConfirmation(stamp, identity, read_started_ns),
            push_ms=push_ms)
        self.trading.set_position(key, position)
        if row.get('mgnMode') != 'isolated':
            self.absence.pop((pair, position.position_side), None)
        self.legs[key] = proof
        self.update_event.set()
