"""Synchronous OKX wallet evidence for managed quotes, fill handoff and recovery."""
import math
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from hummingbot.connector.okx_account_observations import BalanceSnapshot, PositionConfirmation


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
    frozen_quote: tuple | None
    reports_cash: bool
    trusted: bool
    captured_at: float | None

    @classmethod
    def capture(cls, connector, asset, *, admission=False):
        observations = getattr(connector, 'account_balance_observations', None)
        row = observations.get(asset) if isinstance(observations, dict) else None
        times = getattr(connector, 'balance_observation_times', None)
        native = times.get(asset) if isinstance(times, dict) else None
        confirmed = native[1] if isinstance(native, tuple) and len(native) == 2 else None
        snapshot = getattr(connector, 'balance_snapshot', None)
        faults = getattr(connector, 'balance_faults', None)
        trusted = not isinstance(faults, dict) or (None not in faults and asset not in faults)
        fields = row if isinstance(row, dict) else {}
        limit = connector.get_available_balance(asset) if admission else None
        frozen = getattr(connector, 'frozen_quote_observation', None) if admission and asset == 'USDT' else None
        return cls(asset, fields.get('observed_at'), fields.get('cash_balance'), fields.get('available_cash'),
                   confirmed if type(confirmed) is int and confirmed > 0 else None,
                   snapshot if isinstance(snapshot, BalanceSnapshot) else None, row is not None, limit,
                   frozen if isinstance(frozen, tuple) else None, 'available_cash' in fields,
                   trusted, time.time() if admission else None)

    def fresh(self, now, max_age, *, tolerance=0):
        return (self.trusted and _timestamp(self.observed_at) and _timestamp(now)
                and -tolerance <= now - self.observed_at <= max_age)

    def _usable(self, now=None, max_age=None):
        if not self.trusted:
            return False
        if self.snapshot is None and not self.reports_cash and max_age is None:
            return True  # Simulation adapters without native wallet evidence.
        return self.fresh(self.captured_at if now is None else now,
                          _wallet_max_age() if max_age is None else max_age)

    def spendable(self, *, spot, require_cash=False, now=None, max_age=None):
        # The engine may further limit an asset. It may also expose margin
        # equity, which is never additional spending power for a cash order.
        limit = _amount(self.engine_limit)
        if self.trusted and self.snapshot is not None and not self.present and not require_cash:
            return Decimal(0)
        if not self._usable(now, max_age):
            raise ValueError('account_balance_unavailable')
        if not spot:
            return limit
        if require_cash or self.snapshot is not None or self.reports_cash:
            return min(limit, _amount(self.cash), _amount(self.available_cash))
        # Legacy simulation providers only expose engine balances.
        return limit

    def frozen_collateral(self):
        if self.frozen_quote is None or len(self.frozen_quote) != 2 or not self._usable():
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
            if not balance.trusted:
                return False
            if not balance.present and side == spending_side and balance.snapshot is not None:
                if balance.snapshot.confirms_zero(asset, _venue_ms(fill_at), now, max_age, received_ns):
                    continue
            if (not balance.fresh(now, max_age) or not balance.covers(fill_at, received_ns)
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
        _amount(connector.get_balance(asset))
        balance = BalanceVerifier.capture(connector, asset)
        if not balance.trusted or (balance.observed_at is not None and not balance.fresh(now, max_age, tolerance=1)):
            raise ValueError('account_balance_unavailable')
        balances.append(balance)
    if any(b.observed_at is None for b in balances):
        return None
    try:
        return tuple(_amount(b.cash) for b in balances), min(b.observed_at for b in balances)
    except ValueError:
        return None
