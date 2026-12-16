"""Synchronous OKX wallet evidence for managed quotes, fill handoff and recovery."""
import math
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import Enum, auto

from hummingbot.connector.okx_account_observations import (
    BalanceSnapshot,
    PositionConfirmation,
    balance_trusted,
    confirmed_currency_ms,
)
from hummingbot.core.admission_snapshot import current_balance_samples


def _amount(value):
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
        if result.is_finite() and result >= 0:
            return result
    except (InvalidOperation, TypeError, ValueError):
        pass
    raise ValueError('account_balance_unavailable')


def _timestamp(value):
    return type(value) in (int, float) and math.isfinite(value)


def _wallet_max_age():
    from hummingbot.connector.exchange_py_base import ExchangePyBase
    return 2 * ExchangePyBase.LONG_POLL_INTERVAL


def _venue_ms(seconds):
    ms = seconds * 1000
    nearest = round(ms)
    # Keep the two historical float encodings of an OKX millisecond equivalent.
    return nearest if abs(ms - nearest) <= math.ulp(ms) else ms


class BalanceState(Enum):
    UNKNOWN = auto()
    VERIFIED = auto()
    VERIFIED_ZERO = auto()  # A complete signed wallet omitted this currency.


@dataclass(frozen=True, slots=True)
class BalanceVerifier:
    """Capture one currency without retaining the connector's mutable dictionaries."""
    asset: str
    observed_at: float | None
    cash: Decimal | None
    available_cash: Decimal | None
    venue_ms: int | None
    snapshot: BalanceSnapshot | None
    present: bool
    engine_limit: Decimal | None
    engine_total: Decimal | None
    frozen_quote: tuple | None
    reports_cash: bool
    trusted: bool
    captured_at: float | None
    peer: "BalanceVerifier | None" = None

    @classmethod
    def capture(cls, connector, asset, *, admission=False):
        samples = current_balance_samples()
        if samples is None:
            return cls._read(connector, asset, admission=admission)
        key = (id(connector), asset)
        if key not in samples:
            samples[key] = cls._read(connector, asset, admission=True)
        return samples[key]

    @classmethod
    def _read(cls, connector, asset, *, admission):
        observations = getattr(connector, 'account_balance_observations', None)
        row = observations.get(asset) if isinstance(observations, dict) else None
        snapshot = getattr(connector, 'balance_snapshot', None)
        fields = row if isinstance(row, dict) else {}
        limit = connector.get_available_balance(asset) if admission else None
        # Legacy simulations without a wallet only need the base total for their inventory cap.
        need_total = admission and (asset != 'USDT' or isinstance(snapshot, BalanceSnapshot))
        get_total = getattr(connector, 'get_balance', None) if need_total else None
        total = get_total(asset) if callable(get_total) else None
        frozen = getattr(connector, 'frozen_quote_observation', None) if admission and asset == 'USDT' else None
        return cls(asset, fields.get('observed_at'), fields.get('cash_balance'), fields.get('available_cash'),
                   confirmed_currency_ms(connector, asset),
                   snapshot if isinstance(snapshot, BalanceSnapshot) else None, row is not None, limit, total,
                   frozen if isinstance(frozen, tuple) else None, 'available_cash' in fields,
                   balance_trusted(connector, asset), time.time() if admission else None)

    def state(self, now=None, max_age=None, *, tolerance=0):
        """An absent row is evidence of zero only for a fresh, dated full read."""
        if not self.trusted:
            return BalanceState.UNKNOWN
        now = self.captured_at if now is None else now
        max_age = _wallet_max_age() if max_age is None else max_age
        observed_at = self.observed_at
        if not self.present:
            snapshot = self.snapshot
            if (snapshot is None or snapshot.venue_ms <= 0 or snapshot.read_started_ns <= 0
                    or self.asset in snapshot.currencies):
                return BalanceState.UNKNOWN
            observed_at = snapshot.observed_at
        if not (_timestamp(observed_at) and _timestamp(now) and -tolerance <= now - observed_at <= max_age):
            return BalanceState.UNKNOWN
        return BalanceState.VERIFIED if self.present else BalanceState.VERIFIED_ZERO

    @property
    def evidence_ms(self):
        """A signed omission has no currency row. Only a complete read can date it."""
        if self.present:
            return self.venue_ms
        if self.snapshot is not None and self.snapshot.read_started_ns > 0:
            return self.snapshot.venue_ms or None
        return None

    def compare(self, other):
        """Missing venue times cannot break a tie between two wallet samples."""
        left, right = self.evidence_ms, other.evidence_ms
        if left is None or right is None:
            return 0
        return (left > right) - (left < right)

    def _peer_cash(self, now=None, max_age=None):
        peer = self.peer
        if peer is None or peer.compare(self) < 0:
            return None
        state = peer.state(now, max_age)
        if state is BalanceState.VERIFIED_ZERO:
            return Decimal(0), Decimal(0)
        if state is not BalanceState.VERIFIED:
            raise ValueError('account_balance_unavailable')
        return _amount(peer.cash), _amount(peer.available_cash)

    def _engine_only(self):
        return self.trusted and self.snapshot is None and not self.reports_cash

    def spot_inventory(self):
        """Never let margin equity understate Spot cash when checking the inventory cap."""
        total = _amount(self.engine_total)
        if self._engine_only():
            return total
        state = self.state()
        if state is BalanceState.VERIFIED_ZERO and total == 0:
            inventory = total
        elif state is BalanceState.VERIFIED:
            inventory = max(total, _amount(self.cash))
        else:
            raise ValueError('account_balance_unavailable')
        peer = self._peer_cash()
        return max(inventory, peer[0]) if peer is not None else inventory

    def spendable(self, *, spot, require_cash=False, now=None, max_age=None):
        # The engine may further limit an asset. It may also expose margin
        # equity, which is never additional spending power for a cash order.
        limit = _amount(self.engine_limit)
        if self._engine_only() and max_age is None and not require_cash:
            return limit  # Simulation adapters without native wallet evidence.
        state = self.state(now, max_age)
        if state is BalanceState.VERIFIED_ZERO and not require_cash:
            return Decimal(0)
        if state is not BalanceState.VERIFIED:
            raise ValueError('account_balance_unavailable')
        if not spot:
            return limit
        cash, available = _amount(self.cash), _amount(self.available_cash)
        peer = self._peer_cash(now, max_age)
        if peer is not None:
            # A shared wallet may reduce the Spot budget, never fund it.
            if self.compare(self.peer) == 0 and peer != (cash, available):
                raise ValueError('account_balance_unavailable')
            limit = min(limit, *peer)
        return min(limit, cash, available)

    def frozen_collateral(self):
        if (self.frozen_quote is None or len(self.frozen_quote) != 2
                or not self._engine_only() and self.state() is not BalanceState.VERIFIED):
            return None
        frozen, updated = self.frozen_quote
        if (not isinstance(frozen, Decimal) or not frozen.is_finite() or frozen <= 0
                or type(updated) is not int or updated <= 0):
            return None
        return frozen, updated

    def covers(self, timestamp, received_ns=0):
        """Receipt time fences freshness. Only venue evidence can cover an execution."""
        if not self.trusted or not _timestamp(timestamp) or timestamp <= 0:
            return False
        ms = _venue_ms(timestamp)
        snapshot = self.snapshot
        if (not _timestamp(self.observed_at) or self.observed_at < timestamp
                or self.venue_ms is None or self.venue_ms < ms):
            return False
        return self.venue_ms > ms or (
            snapshot is not None and type(received_ns) is int and 0 < received_ns < snapshot.read_started_ns
            and snapshot.confirmed_times.get(self.asset) == ms)

    @classmethod
    def spot_covers_fill(cls, connector, pair, side, fill_at, received_ns, now, max_age):
        from hummingbot.core.data_type.common import TradeType

        base, quote = pair.split('-')
        for asset, spending_side in ((base, TradeType.SELL), (quote, TradeType.BUY)):
            balance = cls.capture(connector, asset)
            state = balance.state(now, max_age)
            if state is BalanceState.VERIFIED_ZERO and side == spending_side:
                snapshot = balance.snapshot
                ms = _venue_ms(fill_at)
                after_fill = ms == snapshot.venue_ms and 0 < received_ns < snapshot.read_started_ns
                if fill_at <= snapshot.observed_at and (ms < snapshot.venue_ms or after_fill):
                    continue
            if (state is not BalanceState.VERIFIED or not balance.covers(fill_at, received_ns)
                    or not isinstance(balance.cash, Decimal) or not balance.cash.is_finite() or balance.cash < 0):
                return False
        return True

    @staticmethod
    def position_covers_fill(connector, pair, side, fill_at, received_ns, trade_id, now, max_age):
        keys = [key for key, position in connector.account_positions.items()
                if position.trading_pair == pair and position.position_side == side
                and connector.position_observations.get(key, {}).get('margin_mode') == 'cross']
        if len(keys) != 1:
            return False
        key = keys[0]
        stamp = connector.position_observations[key].get('observed_at')
        if not _timestamp(stamp) or stamp < fill_at or not 0 <= now - stamp <= max_age:
            return False
        native_ms = connector.position_update_ms.get(key)
        fill_ms = _venue_ms(fill_at)
        if type(native_ms) is not int or native_ms < fill_ms:
            return False
        confirmation = connector.position_fill_confirmations.get(key)
        if isinstance(confirmation, PositionConfirmation) and type(trade_id) is int and confirmation.trade_id is not None:
            return confirmation.trade_id >= trade_id
        return native_ms > fill_ms or (
            isinstance(confirmation, PositionConfirmation) and 0 < received_ns < confirmation.read_started_ns)


def inventory_cash(connector, assets, now, max_age=None):
    """Optional PMM skew may fall back to neutral, never mask a stale or invalid engine balance."""
    balances = []
    if max_age is None:
        max_age = _wallet_max_age()
    for asset in assets:
        balance = BalanceVerifier.capture(connector, asset, admission=True)
        _amount(balance.engine_total if balance.engine_total is not None else connector.get_balance(asset))
        if (balance.state(now, max_age, tolerance=1) is BalanceState.UNKNOWN
                and not (balance._engine_only() and balance.observed_at is None)):
            raise ValueError('account_balance_unavailable')
        balances.append(balance)
    if any(b.observed_at is None for b in balances):
        return None
    try:
        return tuple(_amount(b.cash) for b in balances), min(b.observed_at for b in balances)
    except ValueError:
        return None
