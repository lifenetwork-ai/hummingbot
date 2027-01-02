"""Retain OKX account fields already fetched by the connector's normal loop.

Engine balances may represent equity. Keep exchange cash fields for reporting
without changing the connector's trading balance semantics or valuing positions.
"""
import asyncio
import os
import time
from collections import deque
from dataclasses import dataclass, field, replace
from decimal import Decimal, Inexact, InvalidOperation, localcontext
from enum import Enum, auto
from time import monotonic_ns
from types import MappingProxyType
from typing import Mapping, NamedTuple

from hummingbot.connector.okx_scope import OKX_CONNECTORS
from hummingbot.core.spot_wallet_policy import SpotBook, Valuation, WalletComparison

OMITTED_BALANCE = (Decimal(0),) * 4
WALLET_CLOCK_TOLERANCE_MS = 1000
_MARK_SURPLUS_LIMIT = Decimal('1e-8')
WALLET_RECHECK_WAIT_SECONDS = .3
MAX_RETENTION_READ_AGE_NS = 1_000_000_000
WALLET_RECHECK_WAIT_NS = int(WALLET_RECHECK_WAIT_SECONDS * 1e9)
BASE_PREFETCH_INTERVAL_NS = MAX_RETENTION_READ_AGE_NS - WALLET_RECHECK_WAIT_NS


@dataclass(slots=True)
class WalletReadMetrics:
    """Connector lifetime counters. Overlapping currency disputes share one interval."""
    reads: int = 0
    fault_reads: int = 0
    shared_sweeps: int = 0
    inflight_matches: int = 0
    retry_matches: int = 0
    mark_echo_matches: int = 0
    slow_retries: int = 0
    slow_retry_confirmed: int = 0
    prefetch_retries: int = 0
    prefetch_retry_confirmed: int = 0
    capped_equity_matches: int = 0
    cash_preserving_marks: int = 0
    fixed_hold_marks: int = 0
    order_backed_marks: int = 0
    principal_buy_dispatch: int = 0
    principal_sell_dispatch: int = 0
    cash_capped_marks: int = 0
    signed_surplus_marks: int = 0
    urgent_polls: int = 0
    open_peers_skipped: int = 0
    refresh_deferrals: int = 0
    fill_keeps: int = 0
    fill_buy_peers: int = 0
    fill_sell_peers: int = 0
    fault_ns: int = 0
    last_confirmed_ns: dict[str, int] = field(default_factory=dict)
    started_ns: int | None = None

    def settled(self):
        if self.started_ns is not None:
            self.fault_ns += max(0, monotonic_ns() - self.started_ns)
            self.started_ns = None

    def fields(self, now_ns):
        pending_ns = max(0, now_ns - self.started_ns) if self.started_ns is not None else 0
        return dict(wallet_reads_total=self.reads, wallet_fault_reads_total=self.fault_reads, wallet_shared_sweeps_total=self.shared_sweeps,
                    wallet_inflight_matches_total=self.inflight_matches,
                    wallet_retry_matches_total=self.retry_matches,
                    wallet_mark_echo_matches_total=self.mark_echo_matches,
                    wallet_slow_retries_total=self.slow_retries,
                    wallet_slow_retry_confirmed_total=self.slow_retry_confirmed,
                    wallet_prefetch_retries_total=self.prefetch_retries,
                    wallet_prefetch_retry_confirmed_total=self.prefetch_retry_confirmed,
                    wallet_capped_equity_matches_total=self.capped_equity_matches,
                    wallet_cash_preserving_marks_total=self.cash_preserving_marks,
                    wallet_fixed_hold_marks_total=self.fixed_hold_marks,
                    wallet_order_backed_marks_total=self.order_backed_marks,
                    wallet_principal_buy_dispatch_total=self.principal_buy_dispatch,
                    wallet_principal_sell_dispatch_total=self.principal_sell_dispatch,
                    wallet_cash_capped_marks_total=self.cash_capped_marks,
                    wallet_signed_surplus_marks_total=self.signed_surplus_marks,
                    wallet_fill_keeps_total=self.fill_keeps,
                    wallet_fill_buy_peers_total=self.fill_buy_peers,
                    wallet_fill_sell_peers_total=self.fill_sell_peers,
                    wallet_urgent_polls_total=self.urgent_polls,
                    wallet_open_peers_skipped_total=self.open_peers_skipped,
                    wallet_refresh_deferrals_total=self.refresh_deferrals,
                    wallet_fault_ms_total=(self.fault_ns + pending_ns) // 1_000_000)


class PositionConfirmation(NamedTuple):
    venue_ms: int | None
    trade_id: int | None
    read_started_ns: int


def signed_interval_covers(currency_ms, snapshot_ms, change_ms):
    """A signed row last changed at currency_ms covers later changes through the read."""
    return (currency_ms is not None and change_ms is not None
            and currency_ms < change_ms <= (snapshot_ms or 0))


class _CurrencyGuard(NamedTuple):
    """The last signed currency time and the account time that bounded it."""
    floor_ms: int
    through_ms: int


class _MarkPnlConflict(NamedTuple):
    gap_band: str
    upl_changed: bool
    blocker: str


def _mark_pnl_conflict(signed, signed_basis, current_basis, upl_changed):
    """Check both valuations against signed cash whether the basis rose or fell."""
    # The caller has checked both cash fields and the binding limit. A small
    # move between marks alone proves nothing about their distance from cash.
    cash = signed['cash_balance']
    if current_basis < cash:
        blocker = 'lower_basis'
    elif signed_basis < cash:
        blocker = 'signed_basis'
    elif signed_basis - cash >= _MARK_SURPLUS_LIMIT:
        blocker = 'signed_gap_limit'
    elif current_basis - cash >= _MARK_SURPLUS_LIMIT:
        blocker = 'gap_limit'
    elif not upl_changed:
        blocker = 'unchanged_upl'
    elif not 0 < signed['available_cash'] <= signed['available_equity']:
        blocker = 'equity_limit'
    else:
        return None
    gap = abs(current_basis - signed_basis)
    band = ('below_1e-8' if gap < _MARK_SURPLUS_LIMIT else 'below_1e-4' if gap < Decimal('1e-4')
            else 'below_cent' if gap < Decimal('.01') else 'cent_or_more')
    return _MarkPnlConflict(band, upl_changed, blocker)


@dataclass(frozen=True, slots=True, repr=False)
class _SpotMark:
    """Optional independent evidence from the confirmed USDT detail, never collateral."""
    order_margin: Decimal | None
    unrealized: Decimal | None

    def valuation(self, details, signed, current, locked, frozen_floor):
        margin = optional_decimal(details.get('ordFrozen'))
        upl = optional_decimal(details.get('upl'))
        if None in (self.order_margin, margin, self.unrealized, upl):
            return 'mark_fields_missing'
        if margin != self.order_margin or not 0 <= margin <= frozen_floor:
            return 'order_margin_conflict'
        # eq, availEq and frozenBal need not have the same basis. Do not
        # infer a debit from their residual or credit any unrealized gains.
        signed_basis = signed['equity'] - self.unrealized
        current_basis = current['equity'] - upl
        cash_capped = current_basis != signed_basis or signed['available_equity'] != current['available_equity']
        if cash_capped:
            conflict = _mark_pnl_conflict(signed, signed_basis, current_basis, upl != self.unrealized)
            if conflict:
                return conflict
        if any(not 0 <= row['equity'] - row['available_equity'] <= locked for row in (signed, current)):
            return 'mark_equity_bounds'
        return Valuation(margin, frozen_floor, min(locked, _free_cash(signed), _free_cash(current)),
                         cash_capped, signed_basis != signed['cash_balance'])


@dataclass(frozen=True)
class BalanceSnapshot:
    venue_ms: int = 0
    observed_at: float | None = None
    currencies: frozenset[str] = frozenset()
    read_started_ns: int = 0
    confirmed_times: Mapping[str, int] = field(default_factory=dict)
    # Negative evidence only. A retained guard cannot refresh cash or confirm a fill.
    retained_guards: Mapping[str, _CurrencyGuard] = field(default_factory=dict)
    # Cash minus available and frozen. Only a sub-lot base excess can be
    # retained as a negative gap. Never a spendable balance.
    spot_cash_gaps: Mapping[str, Decimal] = field(default_factory=dict, repr=False)
    spot_mark: _SpotMark | None = field(default=None, repr=False)
    spot_book: SpotBook | None = field(default=None, repr=False)

    def __post_init__(self):
        object.__setattr__(self, 'currencies', frozenset(self.currencies))
        object.__setattr__(self, 'confirmed_times', MappingProxyType(dict(self.confirmed_times)))
        object.__setattr__(self, 'spot_cash_gaps', MappingProxyType(dict(self.spot_cash_gaps)))
        object.__setattr__(self, 'retained_guards', MappingProxyType(dict(self.retained_guards)))

    def currency_guard(self, asset):
        if asset in self.confirmed_times:
            return _CurrencyGuard(self.confirmed_times[asset], self.venue_ms)
        return self.retained_guards.get(asset)

    def spot_cash_hold(self, asset, row):
        """Bound retention by the cash split of this signed row. Missing splits grant no cover."""
        return _SpotCashHold.from_row(row, self.spot_cash_gaps.get(asset))

    def ties_omission(self, asset, currency_ms):
        return currency_ms is not None and currency_ms == self.venue_ms and asset not in self.currencies

    def replay_bound(self, asset, currency_ms, change_ms):
        """A replay requires rechecking at least through the original account time."""
        guard = self.currency_guard(asset)
        if guard is not None and guard.floor_ms == currency_ms and (
                change_ms == currency_ms or signed_interval_covers(currency_ms, guard.through_ms, change_ms)):
            return guard.through_ms
        return None

    def after_read(self, snapshot_ms, present, started_ns, confirmed, *, spot_cash_gaps=None, spot_mark=None, spot_book=None):
        """A new full read confirms, retains or removes each currency's evidence.

        Never extend a retained interval to a later account time. Only its
        floor applies if the current row no longer has the same native time.
        Omitted currencies use the absence/fault rules instead.
        """
        retained = {}
        for asset in present - confirmed.keys():
            guard = self.currency_guard(asset)
            if guard is not None:
                retained[asset] = guard
        return BalanceSnapshot(snapshot_ms or self.venue_ms, time.time() if snapshot_ms is not None else None,
                               present, started_ns, confirmed, retained, spot_cash_gaps or {}, spot_mark, spot_book)


class _PrivateConflict(NamedTuple):
    reason: str
    signed_through: int | None
    floor_ms: int | None
    event_ms: int
    native_ms: int
    amounts: tuple

    def same_frame(self, other):
        # A lagging REST read advances its own clock, not the private frame.
        return self._replace(signed_through=other.signed_through) == other

    def same_receipt(self, other):
        return (self.event_ms, self.native_ms, self.amounts) == (other.event_ms, other.native_ms, other.amounts)

    def within_read(self, through_ms):
        return self.native_ms < self.event_ms < through_ms and through_ms - self.event_ms <= WALLET_CLOCK_TOLERANCE_MS

    def follows_usdt_mark(self, previous):
        """Only valuation and frozen funds moved since the preceding disputed row."""
        before, after = dict(previous.amounts), dict(self.amounts)
        return (self.native_ms == previous.native_ms and before['frozenBal'] != after['frozenBal']
                and _available_change(before, after) == 'equity')


class _WalletDecision(Enum):
    WAIT = auto()
    RETRY = auto()
    DEFER = auto()
    CONFIRM = auto()


@dataclass(frozen=True)
class _SpotCashHold:
    """Negative evidence across a single Spot currency dispute, never a source of funds."""
    free_floor: Decimal = field(repr=False)
    exact: bool
    max_excess: Decimal = field(default=Decimal(0), repr=False)

    @classmethod
    def from_row(cls, row, gap, *, previous=None):
        if gap is None:
            return None
        excess = max(Decimal(0), gap.copy_negate())
        free = _free_cash(row)
        if excess:
            # Never spend the discrepancy. Discount it even from the lower
            # of available cash and equity, including on lagging REST reads.
            try:
                with localcontext() as context:
                    context.traps[Inexact] = True
                    free = max(Decimal(0), free - excess)
            except ArithmeticError:
                return None
        if previous is None:
            return cls(free, gap == 0, excess)
        return cls(min(previous.free_floor, free), previous.exact and gap == 0, max(previous.max_excess, excess))

    def bounded(self, connector, asset):
        return not self.max_excess or _below_base_lot(connector, asset, self.max_excess)

    def covers_sells(self, connector, asset, debit):
        return debit <= self.free_floor and self.bounded(connector, asset)


def _free_cash(row):
    cash, available, equity, available_equity = (row.get(key) for key in (
        'cash_balance', 'available_cash', 'equity', 'available_equity'))
    if (None in (cash, available, equity, available_equity)
            or not 0 <= available <= cash or not 0 <= available_equity <= equity):
        return Decimal(0)
    return min(available, available_equity)


@dataclass(frozen=True)
class _SignedOverlap:
    """A rejected REST row can constrain existing quotes, never confirm a wallet."""
    native_ms: int
    amounts: tuple = field(repr=False)
    hold: _SpotCashHold
    private_frame: _PrivateConflict | None = field(repr=False)
    fill_checks: frozenset = field(repr=False)
    consumed_checks: frozenset = field(repr=False)
    resolved_checks: frozenset = field(repr=False)
    require_peer_ack: bool
    assets: frozenset[str]
    read_ns: int
    delayed_mark: bool
    latest_tie: _PrivateConflict | None = field(default=None, repr=False)
    delayed_fill: bool = False

    def constrain_fill(self, connector, frame, through_ms):
        """Fold a same-currency valuation into the minimum cover, independent of arrival order."""
        if (not self.fill_checks or self.assets != {'USDT'} or connector.name != 'okx'
                or frame.native_ms != self.native_ms or frame.event_ms <= self.native_ms
                or not 0 < abs(frame.event_ms - through_ms) <= WALLET_CLOCK_TOLERANCE_MS):
            return None
        signed = dict(self.amounts)
        delayed = frame.event_ms < through_ms
        if delayed:
            # Match the REST-first path. A delayed valuation cannot
            # establish either free limit, even when the book fits both.
            for evidence in (self.private_frame, frame):
                if (not evidence or not evidence.within_read(through_ms)
                        or _available_change(signed, dict(evidence.amounts)) != 'equity'):
                    return None
        row = dict(frame.amounts)
        split = _cash_split_and_gap(connector, 'USDT', row)
        if (_cash_hold_failure(connector, 'USDT', row, split=split, overlap=self)
                or row['available_cash'] != signed['available_cash']):
            return None
        hold = _SpotCashHold.from_row(row, split[1], previous=self.hold)
        if hold is None:
            return None
        return replace(self, hold=hold, require_peer_ack=True, latest_tie=frame, delayed_fill=self.delayed_fill or delayed)


class _OverlapReview(NamedTuple):
    proof: _SignedOverlap | None
    failure: str | None
    diagnostics: dict


class _BalanceFault(NamedTuple):
    """A bad currency update, or an unreadable whole wallet (key None)."""
    currency_ms: int
    account_ms: int
    received_ns: int
    needs_signed_read: bool
    bounded_private: bool
    private_conflict: _PrivateConflict | None = None
    signed_confirmation: asyncio.Event | None = None
    signed_dispute: bool = False
    retention_read_ns: int | None = None
    lagging_retries: int = 0
    retention_started_ns: int | None = None
    # A replacement read can preserve the original wait, never confirm the dispute.
    retention_snapshot: BalanceSnapshot | None = None
    retention_failure: str | None = None
    cash_hold: _SpotCashHold | None = None
    amounts_since_ns: int | None = None
    cash_split_since_ns: int | None = None
    allocation_since_ns: int | None = None
    usdt_mark_only: bool = False
    usdt_cash_capped: bool = False
    signed_overlap: _SignedOverlap | None = None
    signed_mark_echo_ns: int | None = None
    availability_only: bool = False
    # A tie during the GET clears spendable collateral immediately. Keep
    # the preceding split only for validating both rows against that GET.
    prior_frozen: tuple | None = None

    @property
    def retention_row(self):
        return self.signed_overlap or self.private_conflict

    @property
    def replay_frame(self):
        return self.signed_overlap.private_frame if self.signed_overlap else self.private_conflict

    @property
    def retention_deadline_ns(self):
        return self.retention_limit_ns()

    def retention_limit_ns(self, *, independent_sells=False):
        if self.retention_read_ns is None or self.retention_started_ns is None:
            return None
        # A verified cash SELL may bridge one additional USDT recheck.
        # Neither a repeated frame nor a lagging read can renew the first wait.
        age = MAX_RETENTION_READ_AGE_NS + (WALLET_RECHECK_WAIT_NS if independent_sells else 0)
        return min(self.retention_read_ns + age, self.retention_started_ns + WALLET_RECHECK_WAIT_NS)

    def protects_resting_sells(self, connector, snapshot, available_cash, available_equity):
        """Only allow a short USDT recheck for SELLs independently funded in base."""
        if (self.retention_read_ns != snapshot.read_started_ns or self.retention_started_ns is None
                or self.cash_hold is None or self.retention_row is None):
            return False
        other = dict(self.retention_row.amounts)
        if (other['available_cash'] != available_cash
                or self.cash_hold.free_floor != min(available_cash, available_equity)):
            return False
        if self.usdt_mark_only:
            return other['available_equity'] == available_equity
        # A change in availEq can be non-binding for Spot. It is still
        # disputed for every send, pending ACK and BUY. Never revive old proof.
        return (self.usdt_cash_capped and self.retention_started_ns < self.retention_read_ns + MAX_RETENTION_READ_AGE_NS
                and _spot_only_wallet(connector) and _spot_fill_checks(connector) == frozenset()
                and 0 < available_cash <= min(available_equity, other['available_equity']))

    def private_supersedes(self, native_ms):
        return not self.needs_signed_read and (native_ms or 0) > max(self.currency_ms, self.account_ms)

    def follow_private_tie(self, connector, asset, frame, received_ns):
        """Fence the next GET without renewing the first dispute or crediting a private update."""
        overlap = self.signed_overlap
        snapshot = connector.balance_snapshot
        if (not overlap or not overlap.private_frame or not self.signed_dispute
                or self.retention_snapshot is not snapshot or self.retention_read_ns is None
                or frame.reason != 'wallet_private_tie' or frame.native_ms != overlap.native_ms):
            return None
        fence = max(self.account_ms, snapshot.venue_ms, connector._wallet_frame_ms.get(asset, 0))
        if overlap.fill_checks:
            if snapshot.venue_ms < frame.event_ms <= fence:
                return None
            overlap = overlap.constrain_fill(connector, frame, snapshot.venue_ms)
            if overlap is None:
                return None
        else:
            if frame.event_ms <= fence or frame.amounts != overlap.amounts:
                return None
            overlap = replace(overlap, require_peer_ack=True, latest_tie=frame)
        return self._replace(account_ms=max(fence, frame.event_ms), received_ns=received_ns,
                             signed_overlap=overlap, cash_hold=overlap.hold)

    def signed_decision(self, asset, snapshot, started_ns, *, present, matching_freeze=False):
        # A discarded, regressed read has no snapshot. Never use the old
        # published snapshot as if it had been requested after this dispute.
        if snapshot is None or snapshot.venue_ms < max(self.account_ms, self.currency_ms):
            # A dated Spot tie has a retention waiter too. A stale GET must
            # not strand it until the next periodic poll. Retrying never
            # promotes private evidence to signed evidence.
            tie = (self.signed_confirmation is not None and self.private_conflict is not None
                   and self.private_conflict.reason == 'wallet_private_tie')
            if (self.signed_dispute or tie) and self.retention_row and started_ns > self.received_ns:
                if self.lagging_retries == 0:
                    return _WalletDecision.RETRY
                if self.lagging_retries == 1:
                    return _WalletDecision.DEFER
            return _WalletDecision.WAIT
        confirmed = snapshot.confirmed_times.get(asset)
        superseded = self.bounded_private and signed_after_frame(snapshot.venue_ms, confirmed, self.account_ms)
        if started_ns <= self.received_ns and not superseded and not matching_freeze:
            return _WalletDecision.WAIT
        if asset is not None:
            if asset in snapshot.currencies:
                if confirmed is None or confirmed < self.currency_ms:
                    return _WalletDecision.WAIT
            elif present:
                return _WalletDecision.WAIT  # The merge preserved a concurrent private row.
        return _WalletDecision.CONFIRM


class _BalanceConflict(ValueError):
    """A currency needs a new signed read before it can fund an order."""


class _CoveredBalanceConflict(_BalanceConflict):
    """Neither receipt order may let another private frame settle this conflict."""


def confirmed_currency_ms(connector, asset):
    """Only the current row's native time orders currency evidence across adapters."""
    times = getattr(connector, 'balance_observation_times', None)
    native = times.get(asset) if isinstance(times, dict) else None
    stamp = native[1] if isinstance(native, tuple) and len(native) == 2 else None
    return stamp if type(stamp) is int and stamp > 0 else None


def balance_trusted(connector, asset):
    """Faults apply to a single currency or, for unidentified failures, the whole wallet."""
    faults = getattr(connector, 'balance_faults', None)
    return not isinstance(faults, dict) or (None not in faults and asset not in faults)


def pending_wallet_rechecks(connector, pair, *, for_retention=False):
    """An allocation tie may wake resting quotes, never a submission waiter."""
    faults = getattr(connector, 'balance_faults', None)
    if not isinstance(faults, dict) or None in faults:
        return ()
    pending = []
    for asset in pair.split('-'):
        fault = faults.get(asset)
        if fault is not None:
            if not isinstance(fault, _BalanceFault) or fault.signed_confirmation is None:
                return ()
            allocation_tie = fault.private_conflict and fault.private_conflict.reason == 'wallet_private_tie'
            overlap = fault.signed_overlap
            if not for_retention and overlap and overlap.fill_checks and overlap.latest_tie:
                return ()
            if not fault.signed_dispute and not (for_retention and allocation_tie):
                return ()
            pending.append(fault.signed_confirmation)
    return tuple(pending)


def _disputed_spot_fault(fault, asset, snapshot):
    """Bind a local hold to the exact signed wallet validated for retention."""
    if not isinstance(snapshot, BalanceSnapshot):
        return None
    if not isinstance(fault, _BalanceFault) or not fault.retention_read_ns or fault.retention_snapshot is not snapshot:
        return None
    conflict = fault.private_conflict
    if (conflict is None or conflict.reason != 'wallet_signed_conflict'
            or conflict.native_ms != conflict.floor_ms
            or snapshot.confirmed_times.get(asset) != conflict.native_ms):
        return None
    return fault


def spot_principal_observation(connector, asset):
    """Prove only the receiving currency's total, never its spending power or a fill."""
    faults = getattr(connector, 'balance_faults', None)
    if not isinstance(faults, dict) or faults.keys() != {asset} or not _spot_only_wallet(connector):
        return None
    snapshot = connector.balance_snapshot
    fault = _disputed_spot_fault(faults[asset], asset, snapshot)
    if (fault is None or not fault.availability_only or not fault.signed_dispute or fault.signed_overlap
            or fault.signed_confirmation is None or fault.signed_confirmation.is_set()
            or fault.retention_read_ns != snapshot.read_started_ns or fault.retention_deadline_ns is None
            or not snapshot.read_started_ns <= fault.received_ns <= monotonic_ns() < fault.retention_deadline_ns
            or confirmed_currency_ms(connector, asset) != fault.private_conflict.native_ms
            or getattr(connector, '_mm_entry_fills', None) or _spot_fill_checks(connector) != frozenset()):
        return None
    last_fill = getattr(connector, '_last_confirmation_requested_ns', None)
    return fault if type(last_fill) is int and 0 <= last_fill < snapshot.read_started_ns else None


def _freeze_failure(connector, asset, conflict):
    """Check the native clock and principal before evaluating funding for each side."""
    if conflict is None or conflict.reason != 'wallet_signed_conflict' or not conflict.signed_through:
        return 'missing_signed_evidence'
    if conflict.native_ms != conflict.floor_ms:
        return 'currency_time_changed'
    if conflict.event_ms <= conflict.signed_through:
        return 'frame_not_newer'
    return _cash_hold_failure(connector, asset, dict(conflict.amounts))


def _below_base_lot(connector, asset, excess):
    """Only a known OKX Spot base increment can bound an excess for retention."""
    if connector.name != 'okx' or asset == 'USDT':
        return False
    pair = f'{asset}-USDT'
    rules = getattr(connector, 'trading_rules', None)
    rule = rules.get(pair) if isinstance(rules, dict) else None
    lot = getattr(rule, 'min_base_amount_increment', None)
    return (isinstance(lot, Decimal) and lot.is_finite() and 0 < excess < lot
            and getattr(rule, 'trading_pair', None) == pair)


def _retained_split(gap):
    if gap is None:
        return 'unverified'
    if gap < 0:
        return 'above_cash_sub_lot'
    return 'balanced' if not gap else 'below_cash'


def _cash_split_and_gap(connector, asset, values):
    """Classify the Spot cash equation without disclosing private amounts."""
    cash, available, frozen = values['cash_balance'], values['available_cash'], values['frozenBal']
    if None in (cash, available, frozen):
        return 'incomplete', None
    if min(cash, available, frozen) < 0:
        return 'negative', None
    try:
        with localcontext() as context:
            context.traps[Inexact] = True
            gap = cash - (available + frozen)
    except ArithmeticError:
        return 'invalid', None
    if gap < 0 and not _below_base_lot(connector, asset, gap.copy_negate()):
        return 'above_cash', None
    return _retained_split(gap), gap


def _cash_gap_match(snapshot, asset, gap):
    if gap is None or gap < 0 or asset not in snapshot.spot_cash_gaps or snapshot.spot_cash_gaps[asset] < 0:
        return None
    return gap == snapshot.spot_cash_gaps[asset]


def _cash_hold_failure(connector, asset, values, *, split=None, overlap=None):
    # A disputed REST row is excluded from the published snapshot. Its
    # validated split and principal survive only in the original overlap.
    signed = dict(overlap.amounts) if overlap else connector.account_balance_observations.get(asset, {})
    if any(value is None for value in values.values()):
        return 'amount_missing'
    if any(value < 0 for value in values.values()):
        return 'amount_negative'
    cash = values['cash_balance']
    if cash != signed.get('cash_balance'):
        return 'cash_changed'
    # A discrepancy is never collateral. Keep its history across
    # both retry paths so only independently funded orders can survive it.
    _, gap = split or _cash_split_and_gap(connector, asset, values)
    if connector.name == 'okx':
        if gap is None or (not overlap and asset not in connector.balance_snapshot.spot_cash_gaps):
            return 'cash_sum_mismatch'
    elif gap != 0:
        return 'cash_sum_mismatch'
    if values['available_equity'] > values['equity'] or (asset != 'USDT' and values['equity'] != signed.get('equity')):
        return 'equity_conflict'
    return None


def _spot_hold_failure(live, detail, native_ms, started_ns):
    """Verify both legs against the pre-merge principal before publishing a new wallet."""
    asset = detail['ccy']
    previous = live.balance_snapshot
    if started_ns < previous.read_started_ns:
        return 'signed_read_older'
    if previous.confirmed_times.get(asset) != native_ms:
        return 'currency_time_changed'
    fault = _disputed_spot_fault(live.balance_faults[asset], asset, previous)
    if fault is None:
        return live.balance_faults[asset].retention_failure or 'signed_evidence_changed'
    try:
        return (_freeze_failure(live, asset, fault.private_conflict)
                or _cash_hold_failure(live, asset, _conflict_amounts(live, detail)))
    except ValueError:
        return 'amount_invalid'


def _spot_fill_checks(connector, consumed=frozenset(), *, resolved=frozenset()):
    """Combine the in-flight and queued batches without treating either as settled."""
    reading = getattr(connector, '_reading_fill_checks', None)
    # Only a retention review may discount explicitly resolved checks from
    # this read. Never discount a matching request queued for the next read.
    checks = consumed.union(reading - resolved) if isinstance(reading, frozenset) else consumed
    if connector._fill_confirmation_pending:
        pending = getattr(connector, '_pending_fill_checks', None)
        if not isinstance(pending, set) or not pending:
            return None
        checks = checks.union(pending)
    return checks


# One full ten-level ladder per side. Larger batches always use existing verification.
MAX_FILL_READ_CHECKS = 20


@dataclass(frozen=True, slots=True, repr=False)
class _RetiringFill:
    """A pending removal, never an unfilled peer or a source of available funds."""
    identity: str
    ack: tuple
    quote_scope: tuple
    trades: tuple
    deadline_ns: int

    @staticmethod
    def _trades(order):
        # Bind only identities. The tracker retains the trades and fee payloads.
        return tuple((key, id(trade)) for key, trade in order.order_fills.items())

    @classmethod
    def capture(cls, connector, order, pair, checks):
        from hummingbot.core.entry_fill_guard import spot_fill_handoff
        from hummingbot.core.okx_fill_proof import spot_fill_handoff_deadline
        from hummingbot.core.order_submission_guard import spot_fill_ack_matches

        if len(order.order_fills) > MAX_FILL_READ_CHECKS:
            return None
        deadline = spot_fill_handoff_deadline(order)
        if not deadline or not spot_fill_ack_matches(connector, order):
            return None
        handoff = spot_fill_handoff(connector, pair, [order])
        if not handoff or handoff.checks != checks:
            return None
        return cls(order.client_order_id, order._spot_wallet_ack, order._local_quote_scope, cls._trades(order), deadline)

    def settled(self, connector):
        from hummingbot.core.okx_fill_proof import committed_spot_fill_receipts, settled_spot_fill
        from hummingbot.core.order_submission_guard import spot_fill_ack_matches

        try:
            order = connector._order_tracker.fetch_cached_order(self.identity)
            return (order is not None and getattr(order, '_spot_wallet_ack', None) == self.ack
                    and getattr(order, '_local_quote_scope', None) == self.quote_scope
                    and spot_fill_ack_matches(connector, order) and len(order.order_fills) == len(self.trades)
                    and committed_spot_fill_receipts(order) and self._trades(order) == self.trades
                    and settled_spot_fill(connector, order))
        except (ValueError, ArithmeticError, AttributeError, LookupError, TypeError):
            return False


@dataclass(frozen=True, slots=True, repr=False)
class _FillReadBook:
    """One GET's pre-I/O identities. Never publish these as the signed valuation book."""
    book: SpotBook
    acks: tuple
    checks: frozenset
    private_version: int
    request_version: int
    retiring: _RetiringFill | None = None

    @classmethod
    def capture(cls, connector):
        checks = connector._reading_fill_checks
        if len(checks) > MAX_FILL_READ_CHECKS:
            return None, 'batch_limit'
        if not checks or connector.balance_faults:
            return None, 'pending_dispute'
        # Only one exact, fully recorded Demo fill may leave during this GET.
        # Derive the expected peer set before I/O. Any other tracker mutation
        # advances the generation past this projection, even an ABA replacement.
        handoffs = [] if connector.trading_environment == 'demo' and len(checks) == 1 else None
        book, reason = connector._inspect_spot_book(fill_read=True, handoffs=handoffs)
        if not book or not book.terms or len(book.terms) > MAX_FILL_READ_CHECKS:
            return None, reason or 'empty_book'
        retiring = None
        if handoffs:
            try:
                if len(handoffs) == 1:
                    retiring = _RetiringFill.capture(connector, handoffs[0], book.terms[0][2], checks)
            except (ValueError, ArithmeticError, AttributeError, LookupError, TypeError):
                return None, 'invalid_fill_handoff'
            if not retiring:
                return None, 'tracked_execution'
            book = replace(book, generation=book.generation + 1)
        active = connector._order_tracker.active_orders
        acks = tuple(active[term[0]]._spot_wallet_ack for term in book.terms)
        evidence = connector.wallet_evidence
        return cls(book, acks, checks, evidence.private_version, evidence.request_version, retiring), 'fill_read'

    def denial(self, connector):
        """Report the first failed publication check without exposing wallet or order data."""
        from hummingbot.core.balance_verifier import BalanceVerifier

        snapshot = connector.balance_snapshot
        if connector._pending_fill_checks:
            return 'queued_fill'
        if connector._last_confirmation_requested_ns >= snapshot.read_started_ns:
            return 'read_too_early'
        if connector.wallet_evidence.request_version != self.request_version:
            return 'requeued_fill'
        if connector.wallet_evidence.private_version != self.private_version:
            return 'private_update'
        if not snapshot.spot_mark:
            return 'missing_mark'
        if connector.balance_faults:
            return 'pending_dispute'
        if not _spot_only_wallet(connector):
            return 'scope'
        if self.retiring and monotonic_ns() >= self.retiring.deadline_ns:
            return 'expired_retirement'
        current, reason = self.capture(connector)
        if current is None:
            return reason or 'missing_book'
        if self.retiring and not current.retiring:
            if not self.retiring.settled(connector):
                return 'unproved_retirement'
            current = replace(current, retiring=self.retiring)
        if current != self:
            return 'changed_book'
        if not BalanceVerifier.signed_spot_batch_covers(connector, snapshot, self.book.terms[0][2], self.checks):
            return 'uncovered_batch'
        return None


def _demo_peer_book(connector):
    """Seal every debit across an ordinary read. Never substitute this for a signed valuation book."""
    from hummingbot.connector.okx_account_poll import OKXAccountPolling

    evidence = connector.wallet_evidence
    if (connector.trading_environment != 'demo' or evidence.fill_read_mode != 'demo'
            or _spot_fill_checks(connector) != frozenset() or getattr(connector, '_mm_entry_fills', None)
            or not 1 < len(connector._order_tracker.active_orders) <= MAX_FILL_READ_CHECKS):
        return None
    return OKXAccountPolling._inspect_spot_book(connector, retention_only=True)[0]


@dataclass(slots=True, repr=False)
class _RestingCash:
    """Lower bounds for KEEP only. Every private frame can reduce, never replenish, either leg."""
    snapshot: BalanceSnapshot
    holds: dict[str, _SpotCashHold]
    first_dispute_ns: int | None = None
    fill_read: _FillReadBook | None = None
    peer_book: SpotBook | None = None
    request_version: int = 0

    @classmethod
    def capture(cls, connector, fill_read=None, peer_book=None):
        snapshot = connector.balance_snapshot
        if peer_book and (not snapshot.spot_mark or peer_book != _demo_peer_book(connector)):
            return None
        book = peer_book or (fill_read.book if fill_read else snapshot.spot_book)
        if (not isinstance(book, SpotBook) or not book.terms or connector.balance_faults
                or not connector.account_uid or not connector.trading_environment):
            return None
        pair = book.terms[0][2]
        if pair.count('-') != 1 or not pair.endswith('-USDT') or any(term[2] != pair for term in book.terms):
            return None
        holds = {}
        for asset in pair.split('-'):
            if asset not in snapshot.confirmed_times:
                return None
            row = connector.account_balance_observations[asset]
            hold = snapshot.spot_cash_hold(asset, row)
            if hold is None or not hold.bounded(connector, asset):
                return None
            holds[asset] = hold
        return cls(snapshot, holds, fill_read=fill_read, peer_book=peer_book, request_version=connector.wallet_evidence.request_version)

    def constrain(self, connector, asset, values, native_ms, event_ms):
        # Compare before publishing the incoming row. A change in principal
        # or an unbounded allocation invalidates the entire signed basis.
        if (not native_ms or not event_ms or not self.snapshot.confirmed_times[asset] <= native_ms <= event_ms
                or event_ms > self.snapshot.venue_ms + WALLET_CLOCK_TOLERANCE_MS):
            self.holds.clear()
            return
        split = _cash_split_and_gap(connector, asset, values)
        if _cash_hold_failure(connector, asset, values, split=split):
            self.holds.clear()
            return
        self.holds[asset] = _SpotCashHold.from_row(values, split[1], previous=self.holds[asset])

    def constrain_replay(self, connector, asset, detail, native_ms, event_ms):
        # A late frame cannot replace the engine balance. It can still
        # reveal a lower allocation between this signed read and the tie.
        if asset not in self.holds or native_ms < self.snapshot.confirmed_times[asset]:
            return
        try:
            values = _conflict_amounts(connector, detail)
        except (KeyError, TypeError, ValueError, ArithmeticError):
            self.holds.clear()
            return
        self.constrain(connector, asset, values, native_ms, event_ms)

    def dispute(self, asset, frame, received_ns):
        """Only a dated allocation conflict can use this book. A private recovery cannot renew its lease."""
        if asset not in self.holds or frame is None:
            return False
        floor = self.snapshot.confirmed_times[asset]
        through = self.snapshot.venue_ms
        if self.fill_read and (frame.reason != 'wallet_private_tie' or asset != 'USDT'):
            return False
        if frame.reason == 'wallet_signed_conflict':
            if frame.signed_through != through or frame.floor_ms != floor or not floor <= frame.native_ms <= through:
                return False
        elif frame.reason != 'wallet_private_tie' or frame.native_ms <= through:
            return False
        if self.first_dispute_ns is None:
            self.first_dispute_ns = received_ns
        return True

    def review(self, connector, base, now, *, depth_deadline_ns=None, review_fill=False):
        snapshot = self.snapshot
        evidence = connector.wallet_evidence
        first = self.first_dispute_ns
        if self.fill_read and (not review_fill or depth_deadline_ns is not None):
            return None, 'fill_read_ineligible'
        if depth_deadline_ns is not None:
            # Never stack two windows. Public depth can only wait on an
            # unchanged signed book with both wallet legs undisputed.
            if evidence.faults or first is not None or not 0 < snapshot.read_started_ns <= now:
                return None, 'depth_overlap'
            limit = depth_deadline_ns
        else:
            if not evidence.faults or first is None or not 0 < snapshot.read_started_ns <= first <= now:
                return None, 'dispute_clock'
            limit = first + WALLET_RECHECK_WAIT_NS
        if (snapshot is not evidence.snapshot or evidence.faults is not connector.balance_faults
                or self.holds.keys() != {base, 'USDT'} or not evidence.faults.keys() <= self.holds.keys()
                or not _spot_only_wallet(connector) or connector._last_confirmation_requested_ns >= snapshot.read_started_ns
                or getattr(connector, '_mm_entry_fills', None) or _spot_fill_checks(connector) != frozenset()):
            return None, 'scope_changed'
        deadline = min(limit, snapshot.read_started_ns + MAX_RETENTION_READ_AGE_NS)
        if self.fill_read and self.fill_read.retiring:
            retirement = self.fill_read.retiring
            if not retirement.settled(connector):
                return None, 'retirement_unsettled'
            deadline = min(deadline, retirement.deadline_ns)
        # The split discounted each observed excess from its own free floor.
        # Recheck the worst excess against the current pair's lot at KEEP.
        if now >= deadline:
            return None, 'deadline_expired'
        if not self.holds[base].bounded(connector, base):
            return None, 'unbounded_hold'
        if self.peer_book:
            if self.request_version != evidence.request_version:
                return None, 'requeued_fill'
            if not review_fill or depth_deadline_ns is not None or self.peer_book != _demo_peer_book(connector):
                return None, 'book_changed'
        elif connector.spot_wallet_book() != (self.fill_read.book if self.fill_read else snapshot.spot_book):
            return None, 'book_changed'
        if self.fill_read and tuple(getattr(o, '_spot_wallet_ack', None)
                                    for o in connector._order_tracker.active_orders.values()) != self.fill_read.acks:
            return None, 'ack_changed'
        for fault in evidence.faults.values():
            frame = fault.private_conflict
            # Equal private envelope times do not order the allocations. Every
            # candidate constrained the floor before the tie was detected.
            tied = (fault.retention_failure == 'frame_not_newer' and frame is not None
                    and frame.reason == 'wallet_private_tie' and review_fill and not self.fill_read
                    and self.request_version == evidence.request_version
                    and connector.trading_environment == 'demo' and evidence.fill_read_mode == 'demo')
            if (frame is None or fault.currency_ms != (frame.floor_ms or frame.native_ms)
                    or fault.signed_confirmation is None or fault.signed_overlap or (fault.retention_failure and not tied)
                    or not first <= fault.received_ns <= now or frame.event_ms <= snapshot.venue_ms
                    or frame.event_ms != fault.account_ms):
                return None, 'frame_changed'
        return (deadline, self.holds[base], self.holds['USDT']), None


def review_resting_spot_cover(connector, base, snapshot, *, depth_deadline_ns=None, review_fill=False):
    """Take immutable debit floors for this decision without exporting mutable wallet history."""
    resting = getattr(getattr(connector, 'wallet_evidence', None), 'resting_cash', None)
    if isinstance(resting, _RestingCash) and resting.snapshot is snapshot:
        return resting.review(connector, base, monotonic_ns(), depth_deadline_ns=depth_deadline_ns, review_fill=review_fill)
    return None, 'missing_book' if resting is None else 'snapshot_changed'


def resting_spot_cover(connector, base, snapshot, *, depth_deadline_ns=None, review_fill=False):
    cover, _ = review_resting_spot_cover(connector, base, snapshot, depth_deadline_ns=depth_deadline_ns, review_fill=review_fill)
    return cover


def _signed_spot_overlap(live, detail, native_ms, snapshot_ms, started_ns, assets):
    """Review the two views before publishing either, keeping only normalized log fields."""
    asset = detail['ccy']
    base = asset != 'USDT'
    signed = _conflict_amounts(live, detail)
    observation = live.account_balance_observations.get(asset, {})
    private = {key: observation.get(key) for key in signed}
    row_ms = confirmed_currency_ms(live, asset)
    frozen = live.frozen_quote_observation
    tie = live.balance_faults.get('USDT')
    # Only the first private tie received during this very request can
    # contribute a second row. Never revive a previously disputed split.
    if (tie and live.balance_faults.keys() == assets == {'USDT'} and tie.prior_frozen
            and not tie.needs_signed_read and tie.currency_ms == row_ms == native_ms
            and started_ns and started_ns < tie.received_ns and tie.account_ms < (snapshot_ms or 0)):
        frozen = tie.prior_frozen
    elif live.balance_faults:
        tie = None
    if base:
        private['frozenBal'] = observation.get('private_frozen')
    elif frozen and frozen[1] == row_ms:
        private['frozenBal'] = frozen[0]
    frame_ms = observation.get('private_frame_ms')
    snapshot = live.balance_snapshot
    bound = live._wallet_frame_ms.get(asset, native_ms)
    # A valuation-only WS mark can fence an older REST envelope without
    # superseding the last signed cash row. Preserve its original age.
    delayed_mark = (assets == {'USDT'} and native_ms and frame_ms is None
                    and snapshot.confirmed_times.get(asset) == native_ms
                    and snapshot.venue_ms < (snapshot_ms or 0) <= bound <= snapshot.venue_ms + WALLET_CLOCK_TOLERANCE_MS
                    and _available_change(signed, private) == 'equity')
    if delayed_mark and private['frozenBal'] is None:
        # A verified mark clears frozen collateral. The signed residual
        # bounds KEEP only and must never repopulate that collateral.
        private['frozenBal'] = _signed_frozen(snapshot, private)
    ws = _cash_split_and_gap(live, asset, private)
    rest = _cash_split_and_gap(live, asset, signed)
    match = ws[1] == rest[1] if None not in (ws[1], rest[1]) else None
    diagnostics = dict(wallet_row_ms=row_ms, wallet_frame_ms=frame_ms,
                       wallet_cash_split=ws[0], wallet_signed_cash_split=rest[0], wallet_cash_gap_match=match,
                       wallet_cash_change=_cash_change(signed, private, match),
                       wallet_available_change=_available_change(signed, private))

    def deny(reason):
        return _OverlapReview(None, reason, diagnostics)

    if live.balance_faults and tie is None:
        return deny('wallet_disputed')
    # Preserve both cash floors for the controller. A pending fill still
    # vetoes retention unless every waiter matches a proved handoff.
    reading = getattr(live, '_reading_fill_checks', frozenset())
    resolved = reading.intersection(getattr(live, '_resolved_reading_fill_checks', ()))
    if resolved:
        diagnostics['wallet_resolved_fill_checks'] = len(resolved)
    checks = _spot_fill_checks(live, resolved=resolved)
    if checks is None:
        return deny('fill_scope_unknown')
    if checks:
        diagnostics['wallet_overlap_fill_checks'] = len(checks)
    if checks or resolved:
        if frame_ms is None or any(scope is None for _, scope in checks):
            return deny('fill_pending')
        # A pending fill needs signed base cover. Only a fully retired
        # handoff can use independent free floors on both disputed legs.
        if base and checks:
            return deny('fill_pending')
        if (diagnostics['wallet_available_change'] not in ('equity', 'available_equity')
                and (checks or assets == {'USDT'})):
            return deny('fill_cash_changed')
    if not native_ms or row_ms != native_ms:
        return deny('currency_time_changed')
    # The high-water mark fences REST but may belong to a different currency
    # update. Only the envelope attached to this exact row identifies a replay.
    if not delayed_mark and not snapshot.venue_ms < native_ms <= bound < (snapshot_ms or 0):
        return deny('frame_not_newer')
    if base and (frame_ms is None or not native_ms <= frame_ms <= bound):
        return deny('frame_not_newer')
    if private['frozenBal'] is None:
        return deny('frozen_unverified')
    if (private['equity'] != live._account_balances.get(asset)
            or private['available_equity'] != live._account_available_balances.get(asset)):
        return deny('balance_projection')
    hold = None
    for row, split in ((private, ws), (signed, rest)):
        failure = _cash_hold_failure(live, asset, row, split=split)
        if failure:
            return deny(failure)
        hold = _SpotCashHold.from_row(row, split[1], previous=hold)
        if hold is None:
            return deny('cash_sum_mismatch')
    frame = None
    if frame_ms is not None and native_ms <= frame_ms <= bound:
        frame = _PrivateConflict('wallet_signed_conflict', snapshot_ms, native_ms, frame_ms, native_ms,
                                 tuple(private.items()))
    # A fill may have started this very read. Its queue entry disappears
    # when the HTTP call returns, but the account fence must still match.
    consumed = reading - resolved
    require_peer_ack = (assets != {'USDT'} or bool(delayed_mark or resolved)
                        or bool(checks and diagnostics['wallet_available_change'] == 'available_equity'))
    proof = _SignedOverlap(native_ms, tuple(signed.items()), hold, frame, checks, consumed, resolved, require_peer_ack,
                           assets, snapshot.read_started_ns if delayed_mark else started_ns, delayed_mark=delayed_mark)
    if tie:
        proof = proof.constrain_fill(live, tie.private_conflict, snapshot_ms)
        if proof is None or not frame:
            return deny('wallet_disputed')
    return _OverlapReview(proof, None, diagnostics)


def _inside_signed_interval(frame, snapshot):
    return frame.signed_through == snapshot.venue_ms and frame.within_read(snapshot.venue_ms)


def delayed_usdt_mark(connector, faults, *, handoff=None):
    """A delayed mark or frozen-only change can constrain resting BUYs, never fund a send."""
    if faults.keys() != {'USDT'} or not _spot_only_wallet(connector):
        return False
    fault = faults['USDT']
    frame = fault.private_conflict
    snapshot = connector.balance_snapshot
    if frame is None or not _inside_signed_interval(frame, snapshot):
        return False
    checks = _spot_fill_checks(connector)
    if handoff:
        # Only the original signed interval can bridge a pending execution.
        # The controller still charges all debits and excludes its proceeds.
        if (not fault.usdt_mark_only or not checks or not checks <= handoff.checks
                or fault.retention_read_ns != snapshot.read_started_ns
                or not fault.retention_started_ns or handoff.latest_ns > fault.retention_started_ns
                or handoff.latest_venue_ms > frame.native_ms):
            return False
    elif checks != frozenset():
        return False
    # The signed and private views must agree on principal and both free
    # limits. A different residual is unavailable in either view.
    row = dict(frame.amounts)
    if not fault.usdt_mark_only:
        # Only the original delayed frame may differ solely in frozenBal.
        # Do not upgrade this evidence to a mark for pending fills or ACKs.
        signed = connector.account_balance_observations.get('USDT', {})
        if (fault.retention_started_ns != fault.received_ns or fault.retention_read_ns != snapshot.read_started_ns
                or _available_change(signed, row) != 'unchanged'):
            return False
    split = _cash_split_and_gap(connector, 'USDT', row)
    return (_cash_hold_failure(connector, 'USDT', row, split=split) is None
            and _cash_gap_match(snapshot, 'USDT', split[1]) is False)


def pending_spot_fill(connector, faults, handoff):
    """Bind a private USDT dispute to a proved fill while the signed poll is pending."""
    if not handoff or faults.keys() != {'USDT'}:
        return False
    fault = faults['USDT']
    if fault.signed_overlap or handoff.latest_ns > fault.received_ns:
        return False
    if handoff.base_credit:
        # A BUY must precede the original dispute and still be charged
        # against the minimum free USDT seen throughout the episode.
        if (not fault.cash_hold or not fault.retention_started_ns or handoff.latest_ns > fault.retention_started_ns
                or not 0 < fault.private_conflict.event_ms - fault.retention_snapshot.venue_ms <= WALLET_CLOCK_TOLERANCE_MS):
            return False
    elif not handoff.quote_credit or not fault.usdt_mark_only:
        return False
    checks = _spot_fill_checks(connector)
    return bool(checks) and checks <= handoff.checks


def spot_retention_faults(connector, base, snapshot, *, handoff=None):
    """Return eligible disputes and the first reason exact holds cannot be proved."""
    faults = getattr(connector, 'balance_faults', None)
    if not isinstance(faults, dict) or not faults or not faults.keys() <= {base, 'USDT'}:
        return None, 'wallet_scope'
    if any(isinstance(f, _BalanceFault) and f.signed_overlap for f in faults.values()):
        # One atomic read must account for the entire dispute. Never join
        # independent reads, a missing sibling or a later private change.
        for fault in faults.values():
            if (not isinstance(fault, _BalanceFault) or not (overlap := fault.signed_overlap)
                    or overlap.assets != faults.keys() or fault.retention_snapshot is not snapshot
                    or not fault.retention_read_ns or fault.retention_read_ns != overlap.read_ns
                    or not fault.signed_dispute or fault.signed_confirmation is None):
                return None, 'signed_evidence_changed'
        if len(faults) == 2:
            left, right = faults[base].signed_overlap, faults['USDT'].signed_overlap
            if (not left.private_frame or not right.private_frame or left.native_ms != right.native_ms
                    or left.private_frame.event_ms != right.private_frame.event_ms):
                return None, 'signed_evidence_changed'
        overlap = (faults.get('USDT') or faults[base]).signed_overlap
        checks = overlap.fill_checks
        if (overlap.resolved_checks or base in faults or overlap.read_ns != snapshot.read_started_ns
                or (overlap.require_peer_ack and not checks)):
            # A retired waiter cannot stand in for a later execution, even
            # before that execution has requested its own signed poll.
            pending = getattr(connector, '_mm_entry_fills', None)
            if (pending or any(not scope or scope[0] != f'{base}-USDT' for _, scope in overlap.resolved_checks)):
                return None, 'fill_scope_changed'
        if checks != _spot_fill_checks(connector, overlap.consumed_checks):
            return None, 'fill_scope_changed'
        if checks:
            if handoff is None:
                return None, 'fill_handoff_missing'
            if not checks <= handoff.checks:
                return None, 'fill_handoff_mismatch'
            if not faults['USDT'].retention_started_ns or handoff.latest_ns > faults['USDT'].retention_started_ns:
                return None, 'fill_after_dispute'
            if overlap.delayed_fill and (handoff.latest_venue_ms > overlap.native_ms or not _spot_only_wallet(connector)):
                return None, 'fill_cover_unverified'
        elif overlap.require_peer_ack:
            # A completed confirmation can leave both queues empty. Its
            # timestamp must still precede the read underpinning this hold.
            last_fill = getattr(connector, '_last_confirmation_requested_ns', None)
            if type(last_fill) is not int or not 0 <= last_fill < overlap.read_ns:
                return None, 'fill_after_dispute'
        return faults, None
    selected = {}
    failure = None
    for asset, fault in faults.items():
        if (_disputed_spot_fault(fault, asset, snapshot) is None or not fault.signed_dispute
                or fault.signed_confirmation is None):
            cause = fault.retention_failure if isinstance(fault, _BalanceFault) else None
            return None, cause or 'signed_evidence_changed'
        selected[asset] = fault
        failure = failure or _freeze_failure(connector, asset, fault.private_conflict)
    if failure and len({row.private_conflict.event_ms for row in selected.values()}) > 1:
        return None, failure
    return selected, failure


async def wait_wallet_confirmations(confirmations):
    """Wake after both currencies have progressed. Callers still need a fresh admission."""
    for confirmation in confirmations:
        await confirmation.wait()


def bounded_private_ms(connector, asset):
    """Only an otherwise valid private row with a missing clock can use a peer's signed proof."""
    faults = getattr(connector, 'balance_faults', None)
    if isinstance(faults, dict) and None not in faults:
        fault = faults.get(asset)
        if isinstance(fault, _BalanceFault) and fault.bounded_private and not fault.needs_signed_read:
            return fault.account_ms
    return None


def wallet_has_unreported_fault(connector):
    """Rows are resolved with their peer. Whole-wallet faults and absent rows still block reporting."""
    faults = getattr(connector, 'balance_faults', None)
    if not isinstance(faults, dict) or not faults:
        return False
    rows = getattr(connector, 'account_balance_observations', None)
    return None in faults or not isinstance(rows, dict) or any(asset not in rows for asset in faults)


def _currency(detail):
    asset = detail.get('ccy') if isinstance(detail, dict) else None
    return asset if isinstance(asset, str) and asset and asset.strip() == asset else None


def _remember_wallet_frame(connector, details, native_ms, event_ms, replay_bound=None):
    """Keep a lower bound for contradictory REST reads, never a currency or freshness timestamp."""
    if not native_ms or not event_ms or event_ms <= max(native_ms, connector.balance_snapshot.venue_ms):
        return
    asset = details['ccy']
    frames = connector._wallet_frame_ms
    if event_ms <= frames.get(asset, 0):
        return
    fault = connector.balance_faults.get(asset)
    if fault and event_ms >= fault.account_ms:
        if replay_bound and fault.signed_dispute:
            # The amount agrees with the published row, but a disputed change
            # intervened. Reuse the same waiter and fence any in-flight read.
            _request_private_recheck(connector, details, event_ms, native_ms, reason='wallet_signed_conflict',
                                     signed_through=replay_bound, floor_ms=confirmed_currency_ms(connector, asset),
                                     changed_fields='balance_projection')
        else:
            connector.balance_faults[asset] = fault._replace(account_ms=event_ms, retention_read_ns=None)
    frames[asset] = event_ms


def _spot_only_wallet(connector):
    from hummingbot.core.order_submission_guard import admission_connectors

    markets = admission_connectors(connector, None)
    return connector.name == 'okx' and bool(markets) and 'okx_perpetual' not in markets


def _signed_frozen(snapshot, signed, asset='USDT'):
    gap = snapshot.spot_cash_gaps.get(asset)
    if gap is None or gap < 0 or signed.get('cash_balance') is None or signed.get('available_cash') is None:
        return None
    try:
        with localcontext() as context:
            context.traps[Inexact] = True
            return signed['cash_balance'] - signed['available_cash'] - gap
    except ArithmeticError:
        return None


def _apply_spot_mark(connector, details, observation, frozen, native_ms, event_ms):
    """Keep signed cash on a proven valuation change, otherwise return the recheck reason."""
    snapshot = connector.balance_snapshot
    if connector.balance_faults:
        return 'wallet_disputed'
    if _spot_fill_checks(connector) != frozenset():
        return 'fill_pending'
    if not native_ms or snapshot.confirmed_times.get('USDT') != native_ms:
        return 'currency_time'
    if (not snapshot.observed_at or not snapshot.read_started_ns
            or not 0 <= monotonic_ns() - snapshot.read_started_ns < MAX_RETENTION_READ_AGE_NS):
        return 'read_expired'
    if (not event_ms or not 0 < event_ms - snapshot.venue_ms <= WALLET_CLOCK_TOLERANCE_MS
            or event_ms <= connector._wallet_frame_ms.get('USDT', 0)):
        return 'frame_time'
    if not _spot_only_wallet(connector):
        return 'market_scope'
    signed = connector.account_balance_observations['USDT']
    # Only an unchanged cash cap can make a moving availEq irrelevant to
    # spending. Never credit a higher mark or carry a lower equity limit.
    change = _available_change(signed, observation)
    moving_limit = change == 'available_equity'
    if moving_limit and not (0 < signed['available_cash'] == _free_cash(signed) == _free_cash(observation)):
        return 'equity_limit'
    if (change not in ('equity', 'available_equity') or observation['equity'] == signed['equity']
            or connector._account_balances.get('USDT') != signed['equity']
            or connector._account_available_balances.get('USDT') != signed['available_equity']):
        return 'balance_projection'
    gap = snapshot.spot_cash_gaps.get('USDT')
    if gap is None or gap < 0 or frozen is None or frozen < 0:
        return 'allocation_unverified'
    try:
        with localcontext() as context:
            context.traps[Inexact] = True
            locked = signed['cash_balance'] - signed['available_cash']
            # Reconstruct from the signed snapshot, never from a prior private
            # mark. The residual stays unavailable, even if it is non-zero.
            signed_frozen = _signed_frozen(snapshot, signed)
            if signed_frozen is None:
                return 'inexact'
            if not 0 <= signed_frozen <= locked or frozen > locked:
                return 'cash_exceeded'
            signed_hold = signed['equity'] - signed['available_equity'] - signed_frozen
            current_hold = observation['equity'] - observation['available_equity'] - frozen
            mark = snapshot.spot_mark
            if mark and mark.order_margin is not None and optional_decimal(details.get('ordFrozen')) != mark.order_margin:
                return 'order_margin_conflict'
            order_backed = moving_limit or min(signed_hold, current_hold) < 0 or signed_hold != current_hold
            if order_backed:
                if not mark or mark.unrealized is None:
                    return 'hold_negative' if min(signed_hold, current_hold) < 0 else 'hold_changed'
                valuation = mark.valuation(details, signed, observation, locked, min(signed_frozen, frozen))
                if not isinstance(valuation, Valuation):
                    return valuation
                holds = connector.spot_wallet_obligations(snapshot.spot_book)
                if failure := valuation.blocker(holds):
                    return failure
                if valuation.cash_capped:
                    connector._wallet_read_metrics.cash_capped_marks += 1
                    if valuation.signed_surplus:
                        connector._wallet_read_metrics.signed_surplus_marks += 1
            elif signed_hold > min(gap, locked - frozen):
                return 'cash_exceeded'
    except ArithmeticError:
        return 'inexact'
    # Preserve signed freshness. Discard the old collateral and fence lagging REST replies.
    connector.frozen_quote_observation = None
    _remember_wallet_frame(connector, details, native_ms, event_ms)
    connector._wallet_read_metrics.cash_preserving_marks += 1
    if order_backed:
        connector._wallet_read_metrics.order_backed_marks += 1
    elif signed_hold:
        connector._wallet_read_metrics.fixed_hold_marks += 1
    _notify_balance_update(connector)
    return None


def _available_change(signed, current):
    """Compare the two independent limits on Spot cash without crediting a residual."""
    for key in ('cash_balance', 'available_cash', 'available_equity', 'equity'):
        before, after = signed.get(key), current.get(key)
        if before is None or after is None or min(before, after) < 0:
            return 'unverified'
        if before != after:
            return key
    return 'unchanged'


def _invalidate(connector, asset=None, *, currency_ms=None, account_ms=None, bounded_private=False, require_signed=False,
                private_conflict=None, signed_dispute=False, available_change=None):
    faults = connector.balance_faults
    previous = faults.get(asset)
    prior_frozen = getattr(connector, 'frozen_quote_observation', None) if asset == 'USDT' and not faults else None
    if asset in (None, 'USDT'):
        connector.frozen_quote_observation = None
    # A later dated fault cannot establish the order of an earlier undated one.
    needs_signed_read = require_signed or not (currency_ms or account_ms) or bool(previous and previous.needs_signed_read)
    # Existing waiters follow the currency until signed proof clears the latest
    # fault. Only a current local dispute may invite new waiters.
    received_ns = monotonic_ns()
    resting = connector.wallet_evidence.resting_cash
    if resting is not None and not resting.dispute(asset, private_conflict, received_ns):
        connector.wallet_evidence.resting_cash = resting = None
        connector.wallet_evidence.book_cause = "dispute_ineligible"
    confirmation = previous.signed_confirmation if previous else None
    # Even without an eligible resting book the controller must wake on
    # resolution. A dated Spot tie cannot wake a submission waiter or
    # grant KEEP without the independent resting_spot_cover checks.
    spot_tie = private_conflict is not None and private_conflict.reason == 'wallet_private_tie' and connector.name == 'okx'
    if confirmation is None and (signed_dispute or spot_tie):
        confirmation = asyncio.Event()
    # Retaining a lower bound never lets an in-flight GET settle a later receipt.
    if not faults:
        connector.wallet_evidence.begin_wait(received_ns)
    if previous and spot_tie:
        if retained := previous.follow_private_tie(connector, asset, private_conflict, received_ns):
            faults[asset] = retained
            return
    retention_read_ns = retention_started_ns = None
    failure = None
    if (signed_dispute and private_conflict and connector.name == 'okx'
            and private_conflict.signed_through == connector.balance_snapshot.venue_ms):
        snapshot = connector.balance_snapshot
        if previous is None:
            retention_read_ns, retention_started_ns = snapshot.read_started_ns, received_ns
        elif _disputed_spot_fault(previous, asset, snapshot) is None:
            failure = previous.retention_failure or 'signed_evidence_changed'
        elif (asset == 'USDT' and previous.usdt_mark_only and available_change == 'equity'
              and previous.retention_read_ns == snapshot.read_started_ns
              and _inside_signed_interval(previous.private_conflict, snapshot)
              and _inside_signed_interval(private_conflict, snapshot)
              and private_conflict.native_ms == previous.private_conflict.native_ms
              and _spot_fill_checks(connector)):
            # REST arrived first. Keep the original dispute window and
            # intersect cash floors just as for a tie during the GET.
            failure = (_cash_hold_failure(connector, asset, dict(previous.private_conflict.amounts))
                       or _cash_hold_failure(connector, asset, dict(private_conflict.amounts)))
            if failure is None:
                retention_read_ns, retention_started_ns = previous.retention_read_ns, previous.retention_started_ns
        elif private_conflict.event_ms <= previous.account_ms:
            failure = 'frame_not_newer'
        else:
            failure = (_freeze_failure(connector, asset, previous.private_conflict)
                       or _freeze_failure(connector, asset, private_conflict))
            if failure is None:
                retention_read_ns, retention_started_ns = previous.retention_read_ns, previous.retention_started_ns
    # A freeze can change spendable cash without moving the currency clock.
    # Even a later request can receive a snapshot predating that WS frame.
    if private_conflict is not None:
        account_ms = max(account_ms or 0, private_conflict.event_ms)
    frame_ms = connector._wallet_frame_ms.get(asset, 0)
    if private_conflict and frame_ms >= private_conflict.event_ms:
        retention_read_ns = None
        failure = 'frame_not_newer'
    cash_hold = None
    amounts_since_ns = allocation_since_ns = cash_split_since_ns = signed_mark_echo_ns = None
    usdt_mark_only = usdt_cash_capped = availability_only = False
    if retention_read_ns:
        # New envelopes always advance the venue fence. Remember when these
        # exact amounts first appeared, without carrying across an A-B-A change.
        amounts_since_ns = received_ns
        same_row = (previous and previous.private_conflict.amounts == private_conflict.amounts
                    and previous.private_conflict.native_ms == private_conflict.native_ms)
        if same_row:
            amounts_since_ns = previous.amounts_since_ns
        cash_split_since_ns = amounts_since_ns
        if previous and asset == 'USDT' and previous.private_conflict.native_ms == private_conflict.native_ms:
            before, after = dict(previous.private_conflict.amounts), dict(private_conflict.amounts)
            if (before['frozenBal'] == after['frozenBal']
                    and _available_change(before, after) in ('unchanged', 'equity')):
                cash_split_since_ns = previous.cash_split_since_ns
        if previous is None and asset in snapshot.spot_cash_gaps:
            signed = connector.account_balance_observations.get(asset, {})
            cash_hold = snapshot.spot_cash_hold(asset, signed)
        elif previous is not None:
            cash_hold = previous.cash_hold
        if cash_hold is not None:
            row = dict(private_conflict.amounts)
            _, gap = _cash_split_and_gap(connector, asset, row)
            cash_hold = _SpotCashHold.from_row(row, gap, previous=cash_hold)
            # All frames since the signed read must agree on principal, equity
            # and frozen funds. A later echo cannot erase an earlier change.
            signed = connector.account_balance_observations.get(asset, {})
            availability_only = (private_conflict.reason == 'wallet_signed_conflict'
                                 and available_change in ('available_cash', 'available_equity')
                                 and (previous is None or previous.availability_only)
                                 and gap is not None and gap >= 0
                                 and 0 < private_conflict.event_ms - snapshot.venue_ms <= WALLET_CLOCK_TOLERANCE_MS
                                 and _freeze_failure(connector, asset, private_conflict) is None
                                 and row['equity'] == signed.get('equity')
                                 and _signed_frozen(snapshot, signed, asset) == row['frozenBal'])
            # A return to the original amounts cannot erase an intervening
            # debit or release, even if REST exactly matches the final row.
            usdt_mark_only = (asset == 'USDT' and available_change == 'equity'
                              and (previous is None or previous.usdt_mark_only))
            # Only the first frame may establish a non-binding availEq change.
            if (previous is None and asset == 'USDT' and available_change == 'available_equity'
                    and _spot_fill_checks(connector) == frozenset() and _spot_only_wallet(connector)):
                usdt_cash_capped = (signed['equity'] != row['equity']
                                    and 0 < row['available_cash'] == _free_cash(signed) == _free_cash(row))
            # Fence the last allocation separately from the last exact row.
            # A pending fill always requires the stricter exact-row fence.
            allocation_since_ns = received_ns
            if (previous and asset == 'USDT' and not connector._fill_confirmation_pending
                    and (same_row or private_conflict.follows_usdt_mark(previous.private_conflict))):
                allocation_since_ns = previous.allocation_since_ns
                # One valuation-only frame raced a renewal. A later WS echo
                # of the renewed signed row can corroborate the retry. Keep
                # the exact split clock separate and never bridge a debit.
                if (previous.usdt_mark_only and previous.received_ns == retention_started_ns
                        and previous.account_ms < snapshot.venue_ms < private_conflict.event_ms
                        and snapshot.read_started_ns != retention_read_ns and available_change == 'unchanged'
                        and _cash_gap_match(snapshot, asset, gap) is True
                        and _spot_only_wallet(connector) and _spot_fill_checks(connector) == frozenset()):
                    signed_mark_echo_ns = previous.received_ns
    faults[asset] = _BalanceFault(max(currency_ms or 0, previous.currency_ms if previous else 0),
                                  max(account_ms or 0, previous.account_ms if previous else 0, frame_ms),
                                  received_ns, needs_signed_read,
                                  bounded_private and (previous is None or previous.bounded_private), private_conflict,
                                  confirmation, signed_dispute, retention_read_ns, retention_started_ns=retention_started_ns,
                                  retention_snapshot=connector.balance_snapshot if retention_read_ns else None,
                                  retention_failure=failure, cash_hold=cash_hold, amounts_since_ns=amounts_since_ns,
                                  signed_mark_echo_ns=signed_mark_echo_ns, availability_only=availability_only,
                                  cash_split_since_ns=cash_split_since_ns,
                                  allocation_since_ns=allocation_since_ns, usdt_mark_only=usdt_mark_only,
                                  usdt_cash_capped=usdt_cash_capped, prior_frozen=prior_frozen if spot_tie else None)


def _cash_change(previous, current, gap_match):
    """Describe cash movement only. The wallet frame cannot identify an order."""
    principal = previous.get('cash_balance')
    if principal is None or current['cash_balance'] is None:
        return 'unverified'
    if principal != current['cash_balance']:
        return 'principal_changed'
    before, after = previous.get('available_cash'), current['available_cash']
    if gap_match is None or before is None or after is None:
        return 'unverified'
    if not gap_match:
        return 'residual_changed'
    if before == after:
        if previous.get('equity') != current['equity'] or previous.get('available_equity') != current['available_equity']:
            return 'equity_only'
        return 'unchanged'
    return 'freeze' if after < before else 'release'


def _spot_availability_only(connector, asset, fault, amounts, gap):
    """The signed read is mandatory. Only decide if order history is also due."""
    from hummingbot.core.order_submission_guard import spot_wallet_scope

    snapshot = connector.balance_snapshot
    signed = connector.account_balance_observations[asset]
    # _freeze_failure already checked unchanged principal and base equity.
    if (gap is None or gap < 0 or amounts['available_cash'] == signed.get('available_cash')
            or not 0 <= fault.received_ns - snapshot.read_started_ns < MAX_RETENTION_READ_AGE_NS
            or not 0 < fault.private_conflict.event_ms - snapshot.venue_ms <= WALLET_CLOCK_TOLERANCE_MS
            or not _spot_only_wallet(connector) or spot_wallet_scope(connector, disputed_assets=(asset,)) is None):
        return False
    frozen = _signed_frozen(snapshot, signed, asset)
    if asset != 'USDT':
        return frozen == amounts['frozenBal'] and connector.spot_wallet_book() is not None
    # With unchanged equity, preserve the normal sweep for a balanced
    # freeze/release. A residual in both rows isn't proof of a new order.
    if frozen is None or amounts['frozenBal'] == frozen:
        return False
    if amounts['equity'] == signed['equity'] and not (gap > 0 and snapshot.spot_cash_gaps.get(asset, 0) > 0):
        return False
    # Only the identical acknowledged book with BUY debits independently
    # covered by both observations can defer the extra history scan.
    holds = connector.spot_wallet_obligations(snapshot.spot_book)
    return holds.cover_blocker(min(frozen, amounts['frozenBal']), min(_free_cash(signed), _free_cash(amounts))) is None


def _request_balance_verification(connector, asset, currency_ms, account_ms, *, bounded_private=False, require_signed=False,
                                  reason='wallet_invalid_row', private_conflict=None, signed_dispute=False,
                                  changed_fields=None, mark_recheck_reason=None, review=None):
    first_dispute = not connector.balance_faults
    previous = connector.balance_faults.get(asset)
    amounts = available_change = None
    if private_conflict and connector.name == 'okx':
        amounts = dict(private_conflict.amounts)
        available_change = _available_change(connector.account_balance_observations.get(asset, {}), amounts)
    _invalidate(connector, asset, currency_ms=currency_ms, account_ms=account_ms,
                bounded_private=bounded_private, require_signed=require_signed, private_conflict=private_conflict,
                signed_dispute=signed_dispute, available_change=available_change)
    overlap = review.proof if review else None
    if overlap is not None:
        fault = connector.balance_faults[asset]
        snapshot = connector.balance_snapshot
        first = previous.received_ns if previous else fault.received_ns
        connector.balance_faults[asset] = fault._replace(
            signed_overlap=overlap, cash_hold=overlap.hold, retention_read_ns=overlap.read_ns,
            retention_started_ns=first, retention_snapshot=snapshot)
    elif review and review.failure:
        connector.balance_faults[asset] = connector.balance_faults[asset]._replace(retention_failure=review.failure)
    notifier = connector._poll_notifier
    active = getattr(connector, '_active_poll_notifier', None) is notifier
    # A dated local dispute can use the serial reader while order GETs drain,
    # or just after a full sweep if no urgent order status needs a new sweep.
    local_wallet = signed_dispute and reason in ('wallet_signed_conflict', 'wallet_signed_dispute')
    valuation_update = availability_update = False
    split = signed_split = gap_match = change = None
    routine = False
    if amounts is not None:
        split, gap = _cash_split_and_gap(connector, asset, amounts)
        if signed_dispute:
            signed_split = _retained_split(connector.balance_snapshot.spot_cash_gaps.get(asset))
            gap_match = _cash_gap_match(connector.balance_snapshot, asset, gap)
            change = _cash_change(connector.account_balance_observations.get(asset, {}), amounts, gap_match)
            # Severity describes the observation, never permission to spend.
            # Keep the warning if any intermediate allocation was unbalanced.
            fault = _disputed_spot_fault(connector.balance_faults[asset], asset, connector.balance_snapshot)
            verified = fault is not None and _freeze_failure(connector, asset, private_conflict) is None
            if first_dispute and verified:
                signed = connector.account_balance_observations[asset]
                valuation_update = (asset == 'USDT' and amounts['equity'] != signed.get('equity')
                                    and available_change in ('equity', 'available_equity'))
                if not valuation_update:
                    availability_update = _spot_availability_only(connector, asset, fault, amounts, gap)
            routine = (verified and fault.cash_hold is not None and fault.cash_hold.exact
                       and fault.retention_deadline_ns is not None
                       and fault.retention_read_ns <= fault.received_ns < fault.retention_deadline_ns
                       and None not in connector.balance_faults and changed_fields != 'balance_projection'
                       and (change in ('freeze', 'release') or (asset == 'USDT' and change == 'equity_only')))
    if ((private_conflict or signed_dispute) and active
            or local_wallet and connector.can_refresh_wallet_only(valuation_update=valuation_update,
                                                                  availability_update=availability_update)):
        queued = notifier.request_refresh(active=active, wallet=True)
        action = 'wallet' if queued else 'coalesced'
    else:
        action = 'coalesced' if notifier.full_poll else 'full'
        notifier.set(wallet_triggered=local_wallet)
    extra = dict(event='okx_wallet_recheck', reason_code=reason, asset=asset,
                 currency_ms=currency_ms, account_ms=account_ms,
                 wallet_frame_ms=private_conflict.event_ms if private_conflict else None,
                 wallet_row_ms=private_conflict.native_ms if private_conflict else None,
                 wallet_refresh_action=action, wallet_cash_change=change,
                 wallet_available_change=available_change, wallet_mark_recheck_reason=mark_recheck_reason,
                 wallet_read_in_flight=connector.wallet_evidence.in_flight_ns is not None,
                 wallet_cash_capped=connector.balance_faults[asset].usdt_cash_capped,
                 **connector.wallet_evidence.diagnostics(connector.balance_faults[asset].received_ns),
                 wallet_changed_fields=changed_fields, wallet_cash_split=split,
                 wallet_signed_cash_split=signed_split, wallet_cash_gap_match=gap_match)
    extra['wallet_book_cause'] = connector.wallet_evidence.book_cause
    if isinstance(mark_recheck_reason, _MarkPnlConflict):
        extra.update(wallet_mark_recheck_reason='mark_pnl_conflict', wallet_mark_gap_band=mark_recheck_reason.gap_band,
                     wallet_mark_upl_changed=mark_recheck_reason.upl_changed, wallet_mark_blocker=mark_recheck_reason.blocker)
    active_overlap = connector.balance_faults[asset].signed_overlap
    if reason == 'wallet_private_tie' and active_overlap:
        extra.update(wallet_overlap_retention=True, wallet_overlap_fill_checks=len(active_overlap.fill_checks))
    elif (reason == 'wallet_private_tie' and connector.name == 'okx'
          and (connector.wallet_evidence.resting_cash is None or connector.wallet_evidence.resting_cash.fill_read)):
        book = connector.balance_snapshot.spot_book
        extra['wallet_fault_cause'] = 'resting_book_missing' if not book or not book.terms else 'resting_cover_missing'
    if reason == 'wallet_signed_dispute' and connector.name == 'okx' and (review or asset == 'USDT'):
        extra['wallet_overlap_retention'] = overlap is not None
        if review:
            extra.update(review.diagnostics, wallet_fault_cause=review.failure)
    if routine:
        connector.logger().info("OKX Spot wallet allocation changed. Requesting a signed balance read.", extra=extra)
    else:
        connector.logger().warning("Invalid or conflicting OKX wallet row. Requesting a signed balance read.", extra=extra)


def _conflict_amounts(connector, details):
    amounts = _wallet_fields(details)
    amounts['frozenBal'] = _wallet_amount(details.get('frozenBal'))
    if connector.name == 'okx_perpetual' and details['ccy'] == 'USDT':
        amounts['ordFrozen'] = _wallet_amount(details.get('ordFrozen'))
    return amounts


def _repeated_signed_allocation(connector, asset, fault, started_ns):
    """A retry may cover an echo only if the preceding REST row also agrees."""
    # USDT valuation can move during a retry. Both signed rows must still
    # corroborate the uninterrupted cash allocation and frozen amount.
    since = fault.cash_split_since_ns if asset == 'USDT' else fault.amounts_since_ns
    if (asset == 'USDT' and fault.signed_mark_echo_ns and connector.balance_faults.keys() == {'USDT'}
            and _spot_only_wallet(connector)):
        since = fault.signed_mark_echo_ns
    if (_spot_fill_checks(connector) != frozenset() or fault.cash_hold.max_excess
            or since is None or started_ns <= since):
        return False
    # The published row omits frozenBal. With identical cash and availability,
    # the exact signed cash gap also proves the same frozen amount.
    amounts = dict(fault.private_conflict.amounts)
    previous = connector.account_balance_observations.get(asset, {})
    _, gap = _cash_split_and_gap(connector, asset, amounts)
    change = _available_change(previous, amounts)
    return ((change == 'unchanged' or asset == 'USDT' and change == 'equity')
            and _cash_gap_match(connector.balance_snapshot, asset, gap) is True)


def _confirms_inflight_freeze(connector, detail, snapshot_ms, native_ms, started_ns):
    """A newer signed envelope can corroborate a Spot freeze without dating a fill."""
    asset = detail['ccy']
    faults = getattr(connector, 'balance_faults', None)
    if not isinstance(faults, dict) or asset not in faults:
        return False
    fault = _disputed_spot_fault(faults[asset], asset, connector.balance_snapshot)
    if fault is None:
        return False
    conflict = fault.private_conflict
    hold = fault.cash_hold
    if hold is None:
        return False
    # An in-flight read still needs a strictly newer envelope and identical
    # amounts below. Recheck account scope before using the cash cap.
    mark_only = (not connector._fill_confirmation_pending
                 and (fault.usdt_mark_only or (fault.usdt_cash_capped and _spot_only_wallet(connector))))
    if fault.retention_read_ns != connector.balance_snapshot.read_started_ns:
        # An intervening read invalidates the original shortcut. Require
        # independent agreement on both signed reads and the latest frame.
        if not _repeated_signed_allocation(connector, asset, fault, started_ns):
            return False
    elif not hold.exact and not mark_only:
        # A residual never qualifies a read already in flight when cash
        # changed. A later request can cover echoes, USDT marks or a sibling
        # freeze only if it proves the latest envelope and all amounts.
        # Apply the same proof to either Spot currency. A base excess, even
        # below one lot, can only support retention, never early admission.
        since = fault.amounts_since_ns
        if asset == 'USDT' and not connector._fill_confirmation_pending:
            since = fault.allocation_since_ns
        if hold.max_excess or since is None or started_ns <= since:
            return False
    if (conflict.signed_through != connector.balance_snapshot.venue_ms
            or conflict.native_ms != native_ms
            or not snapshot_ms > conflict.event_ms > conflict.signed_through):
        return False
    return (_freeze_failure(connector, asset, conflict) is None
            and tuple(_conflict_amounts(connector, detail).items()) == conflict.amounts)


def _request_private_recheck(connector, details, event_ms, native_ms, *, reason, signed_through=None, floor_ms=None,
                             changed_fields=None, mark_recheck_reason=None):
    """Reuse a pending read only for the same dated balance conflict."""
    key = None
    if native_ms and event_ms and native_ms <= event_ms:
        # The merge already validated the wallet fields. USD marks and decimal
        # formatting do not change the native debit or advance the frame clock.
        key = _PrivateConflict(reason, signed_through, floor_ms, event_ms, native_ms,
                               tuple(_conflict_amounts(connector, details).items()))
        previous = connector.balance_faults.get(details['ccy'])
        if previous and previous.replay_frame:
            frame = previous.replay_frame
            # Until the next signed read the staged row has no signed guard.
            # Its original WS echo therefore arrives as a private tie.
            if previous.signed_overlap and reason == 'wallet_private_tie':
                if frame.same_receipt(key) or previous.signed_overlap.latest_tie == key:
                    return
            elif frame.same_frame(key):
                return
            elif (frame.reason == 'wallet_private_tie' and reason == 'wallet_signed_conflict'
                  and previous.signed_confirmation is not None and previous.lagging_retries
                  and signed_through is not None and frame.event_ms > signed_through and floor_ms == native_ms
                  and frame.same_receipt(key)):
                # A lagging GET changed the classification of the same WS
                # receipt. Fence private updates without restarting its poll.
                if not previous.needs_signed_read:
                    connector.balance_faults[details['ccy']] = previous._replace(needs_signed_read=True)
                return
        if not connector.balance_faults:
            resolved = connector.wallet_evidence.resolved_replays.get(details['ccy'])
            if resolved is not None:
                observation, conflict = resolved
                if (connector.account_balance_observations.get(details['ccy']) is observation
                        and conflict.same_frame(key)):
                    return
    signed = signed_through is not None
    _request_balance_verification(connector, details['ccy'], floor_ms if signed else native_ms,
                                  signed_through if signed else event_ms, require_signed=signed,
                                  reason=reason, private_conflict=key, signed_dispute=signed and key is not None,
                                  changed_fields=changed_fields, mark_recheck_reason=mark_recheck_reason)


def request_wallet_recheck(connector, asset, through_ms, *, currency_ms=None, local_dispute=False, review=None):
    """Latch a dispute once. A replay must not keep moving the read-start fence."""
    faults = getattr(connector, 'balance_faults', None)
    if not isinstance(faults, dict):
        return
    previous = faults.get(asset)
    if (not previous or not previous.needs_signed_read or previous.account_ms < through_ms
            or previous.currency_ms < (currency_ms or 0)):
        covers_previous = review and review.proof and review.proof.latest_tie
        _request_balance_verification(connector, asset, currency_ms, through_ms, require_signed=True,
                                      reason='wallet_signed_dispute', signed_dispute=local_dispute,
                                      review=review if local_dispute and (previous is None or covers_previous) else None)


@dataclass(frozen=True, slots=True, repr=False)
class WalletReadNeed:
    """A periodic Spot sweep may join one already running, sufficiently recent signed GET."""
    started_ns: int
    previous: BalanceSnapshot
    disputes: tuple[tuple[str, _BalanceFault], ...]
    deadline_ns: int
    binding: tuple
    last_fill_ns: int

    @classmethod
    def capture(cls, connector, *, allow_prefetch=False):
        evidence = connector.wallet_evidence
        start = evidence.in_flight_ns
        if (not start or not getattr(connector, 'account_uid', None) or not evidence.lock.locked() or None in evidence.faults
                or _spot_fill_checks(connector) != frozenset()):
            return None
        deadline = start + WALLET_RECHECK_WAIT_NS
        if not evidence.faults:
            # Speculation is eligible only in the serial GET itself. A sweep
            # cannot skip a confirmation on the strength of a prefetch.
            if not allow_prefetch or not evidence.prefetching:
                return None
            deadline = min(deadline, evidence.snapshot.read_started_ns + MAX_RETENTION_READ_AGE_NS)
        for fault in evidence.faults.values():
            if not fault.signed_dispute or fault.signed_confirmation is None or fault.received_ns >= start:
                return None
            deadline = min(deadline, fault.retention_deadline_ns or deadline)
        return cls(start, evidence.snapshot, tuple(evidence.faults.items()), deadline,
                   (connector.account_uid, connector.trading_environment), connector._last_confirmation_requested_ns)

    @classmethod
    def resting_deadline_ns(cls, connector, snapshot, faults, now):
        """Bound KEEP for a stable Spot book during the first post-frame GET.

        The first GET must corroborate principal on the same currency clocks.
        It can straddle the frame locally or return a lagging venue snapshot
        after the frame. Only the first follow-up can bridge the dispute.
        """
        evidence = connector.wallet_evidence
        book = snapshot.spot_book
        if (not isinstance(evidence, WalletEvidence) or evidence.snapshot is not snapshot
                or book is None or not book.terms or not _spot_only_wallet(connector)
                or evidence.episode_reads != 2 or getattr(connector, '_mm_entry_fills', None)):
            return None
        need = cls.capture(connector)
        if (need is None or need.started_ns > now or need.started_ns >= need.deadline_ns
                or len(need.disputes) != len(faults)):
            return None
        deadline = need.started_ns + WALLET_RECHECK_WAIT_NS
        for asset, fault in need.disputes:
            if (faults.get(asset) is not fault or fault.signed_overlap or fault.retention_failure
                    or fault.cash_hold is None or need.last_fill_ns >= fault.retention_read_ns
                    or snapshot.read_started_ns <= fault.retention_read_ns
                    or snapshot.venue_ms <= fault.private_conflict.signed_through):
                return None
            if snapshot.read_started_ns >= fault.received_ns:
                # A GET started after multiple allocations cannot prove
                # which intermediate frame it observed.
                if not (fault.retention_started_ns == fault.received_ns and fault.lagging_retries == 1
                        and snapshot.read_started_ns == evidence.first_read_ns
                        and fault.received_ns < snapshot.read_started_ns < need.started_ns
                        and snapshot.venue_ms < fault.account_ms):
                    return None
            deadline = min(deadline, fault.retention_read_ns + MAX_RETENTION_READ_AGE_NS)
        if now < deadline and connector.spot_wallet_book() == book:
            return deadline
        return None

    def retry_delay(self, connector):
        """Fit two serial p90 trips into the earliest original retention window."""
        evidence = connector.wallet_evidence
        if not evidence.p90_ns or self.started_ns < evidence.retry_after_ns or not _spot_only_wallet(connector):
            return None
        if self.disputes:
            if (evidence.episode_reads != 1
                    or not (len(self.disputes) == 1 or len(self.disputes) == 2 and 'USDT' in evidence.faults)):
                return None
        elif not connector.in_flight_orders:
            return None
        for asset, fault in self.disputes:
            if (_disputed_spot_fault(fault, asset, self.previous) is None or fault.cash_hold is None
                    or _freeze_failure(connector, asset, fault.private_conflict)):
                return None
        # Split the remaining slack when a fixed 20 ms per trip would
        # rule out the second read. Never interrupt before the first p90.
        budget = self.deadline_ns - self.started_ns
        slack = min(20_000_000, budget // 2 - evidence.p90_ns)
        return (budget - evidence.p90_ns - slack) / 1e9 if slack >= 5_000_000 else None

    def covered(self, connector):
        evidence = connector.wallet_evidence
        snapshot = evidence.snapshot
        if (evidence.faults or snapshot is self.previous or snapshot.read_started_ns != self.started_ns
                or not self.started_ns <= monotonic_ns() < self.deadline_ns or snapshot.observed_at is None
                or self.binding != (getattr(connector, 'account_uid', None), connector.trading_environment)
                or self.last_fill_ns != connector._last_confirmation_requested_ns
                or _spot_fill_checks(connector) != frozenset()):
            return False
        # Only the existing signed merge may settle a fault. Reuse its clock
        # rules, never an equal number or a private wakeup alone.
        return all(fault.signed_confirmation.is_set() and fault.signed_decision(
            asset, snapshot, self.started_ns, present=asset in connector.account_balance_observations
        ) is _WalletDecision.CONFIRM for asset, fault in self.disputes)


@dataclass(slots=True)
class WalletEvidence:
    """One connector's signed snapshot, disputed frames and serialized REST lifecycle.

    Requests and latency samples are scheduling evidence only. Only the signed
    merge can publish a new snapshot or settle a disputed balance.
    """
    snapshot: BalanceSnapshot = field(default_factory=BalanceSnapshot)
    faults: dict[str | None, _BalanceFault] = field(default_factory=dict)
    frames: dict[str, int] = field(default_factory=dict)
    resolved_replays: dict = field(default_factory=dict)
    metrics: WalletReadMetrics = field(default_factory=WalletReadMetrics)
    comparison: WalletComparison = field(default_factory=WalletComparison)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    in_flight_ns: int | None = None
    prefetched_read_ns: int | None = None
    prefetching: bool = False
    durations: deque[int] = field(default_factory=lambda: deque(maxlen=16))
    p90_ns: int = 0
    first_read_ns: int | None = None
    episode_rest_ns: int = 0
    episode_reads: int = 0
    retry_after_ns: int = 0
    retry_started_ns: int | None = None
    retry_state: str | None = None
    retry_need: WalletReadNeed | None = None
    resting_cash: _RestingCash | None = None
    private_version: int = 0
    request_version: int = 0
    book_cause: str | None = None
    fill_reads: int = 0
    fill_books: int = 0
    fill_handoffs: int = 0
    fill_read_result: str | None = None
    fill_read_mode: str = field(default_factory=lambda: os.getenv('MM_SPOT_FILL_RETENTION_MODE', 'demo'))

    def new_fill_request(self):
        # Even if a waiter resolves during the same GET, its requeue invalidates
        # the captured batch. Neither set equality nor the maximum receipt suffices.
        self.request_version += 1
        if self.resting_cash and (self.resting_cash.fill_read or self.resting_cash.peer_book):
            self.resting_cash = None
            self.book_cause = 'queued_fill'

    def begin_wait(self, now_ns):
        """One interval across currencies. Count only the overlap of an existing GET."""
        self.metrics.started_ns = now_ns
        self.first_read_ns = now_ns if self.in_flight_ns is not None else None
        self.episode_reads = int(self.in_flight_ns is not None)
        self.episode_rest_ns = 0

    def wait_fields(self, now_ns):
        start = self.metrics.started_ns
        if start is None:
            return {}
        elapsed = max(0, now_ns - start)
        queue = elapsed if self.first_read_ns is None else max(0, self.first_read_ns - start)
        rest = self.episode_rest_ns
        if self.in_flight_ns is not None:
            rest += max(0, now_ns - max(start, self.in_flight_ns))
        return dict(wallet_evidence_version=self.snapshot.read_started_ns, wallet_frame_version=max(self.frames.values(), default=0),
                    wallet_episode_ms=elapsed // 1_000_000, wallet_episode_reads=self.episode_reads,
                    wallet_retry_state=self.retry_state,
                    wallet_reader_wait_ms=queue // 1_000_000, wallet_rest_ms=rest // 1_000_000,
                    wallet_followup_wait_ms=max(0, elapsed - queue - rest) // 1_000_000)

    @property
    def prefetch_interval_ns(self):
        # Leave the full dispute window plus one observed REST trip and
        # 25 ms scheduler slack. Limit speculation to two requests/second.
        lead = min(200_000_000, self.p90_ns + 25_000_000) if self.p90_ns else 0
        return BASE_PREFETCH_INTERVAL_NS - lead

    def observe_latency(self, duration_ns):
        if duration_ns <= 0:
            return
        self.durations.append(duration_ns)
        if len(self.durations) >= 4:
            # Nearest-rank p90. Sort only at publication, never on a controller tick.
            self.p90_ns = sorted(self.durations)[-1 - len(self.durations) // 10]

    def first_fill_retry_delay(self, connector, received_ns, delay):
        """Leave one measured round trip inside the original fill handoff window."""
        if (not self.p90_ns or not getattr(connector, 'account_uid', None) or self.faults
                or self.snapshot.read_started_ns <= received_ns or self.in_flight_ns
                or connector._poll_notifier.refresh.is_set() or connector._poll_notifier.is_set()
                or not _spot_only_wallet(connector)):
            return delay
        now = monotonic_ns()
        remaining = received_ns + WALLET_RECHECK_WAIT_NS - now
        if now < self.retry_after_ns or not 0 < remaining < WALLET_RECHECK_WAIT_NS:
            return delay
        # Allow 20 ms for scheduling and at least 50 ms for currency clocks
        # to advance. This changes one timer, never the number of retries.
        return min(delay, max(.05, (remaining - self.p90_ns - 20_000_000) / 1e9))

    def _count_request(self):
        self.metrics.reads += 1
        if self.faults:
            self.metrics.fault_reads += 1
        if self.metrics.started_ns is not None:
            self.episode_reads += 1
            if self.first_read_ns is None:
                self.first_read_ns = self.in_flight_ns

    def start_retry(self, need, interval):
        # Charge both trips. Do not consume a poll or renew the logical read.
        self.retry_state = "retrying"
        self.retry_started_ns = monotonic_ns()
        self.retry_after_ns = self.retry_started_ns + int(interval * 1e9)
        self.retry_need = need
        if need.disputes:
            self.metrics.slow_retries += 1
        else:
            self.metrics.prefetch_retries += 1
        self._count_request()

    async def read(self, notifier, request):
        self.prefetching = bool(notifier.wallet_refresh and not self.faults and self.prefetched_read_ns
                                and self.prefetched_read_ns == self.snapshot.read_started_ns)
        notifier.consume_wallet_refresh()
        self.retry_need = None
        self.retry_started_ns = None
        self.in_flight_ns = started = monotonic_ns()
        self._count_request()
        try:
            response = await request
        finally:
            finished = monotonic_ns()
            if self.metrics.started_ns is not None:
                self.episode_rest_ns += max(0, finished - max(started, self.metrics.started_ns))
            self.in_flight_ns = None
            self.retry_state = None
            self.prefetching = False
        # One successful trip sizes the next retry. The logical read fence
        # and total wait still include the interrupted request.
        return started, finished - (self.retry_started_ns or started), response

    def diagnostics(self, now_ns):
        return dict(**self.metrics.fields(now_ns), **self.wait_fields(now_ns), **self.comparison.fields(),
                    wallet_fill_reads_total=self.fill_reads, wallet_fill_books_total=self.fill_books,
                    wallet_fill_handoffs_total=self.fill_handoffs, wallet_fill_read_result=self.fill_read_result,
                    wallet_read_p90_ms=self.p90_ns // 1_000_000,
                    wallet_prefetch_after_ms=self.prefetch_interval_ns // 1_000_000,
                    wallet_read_age_ms=max(0, now_ns - self.snapshot.read_started_ns) // 1_000_000
                    if self.snapshot.read_started_ns else None)

    def settle(self, connector, *, discarded_read_ns=None, matching_freezes=None):
        """Settle all currencies against the same signed response, coalescing any retry."""
        snapshot = self.snapshot
        if discarded_read_ns is None:
            self.resolved_replays.clear()
            if snapshot.observed_at is None:
                return
            started_ns = snapshot.read_started_ns
        else:
            snapshot = None
            started_ns = discarded_read_ns
        # Never settle a subset from a concurrent read. Invalid, missing or
        # superseded siblings must leave the ordinary signed recheck in place.
        matched = (bool(matching_freezes) and matching_freezes.keys() == self.faults.keys()
                   and (len(self.faults) == 1 or len(self.faults) == 2 and 'USDT' in self.faults)
                   and any(started_ns <= fault.received_ns for fault in self.faults.values())
                   and all(self.faults[asset] is fault for asset, fault in matching_freezes.items()))
        retry = deferred = False
        retry_deadline = None
        for asset, fault in tuple(self.faults.items()):
            decision = fault.signed_decision(asset, snapshot, started_ns, present=asset in connector.account_balance_observations,
                                             matching_freeze=matched)
            if decision in (_WalletDecision.RETRY, _WalletDecision.DEFER):
                self.faults[asset] = fault._replace(lagging_retries=fault.lagging_retries + 1)
                retry |= decision is _WalletDecision.RETRY
                deferred |= decision is _WalletDecision.DEFER
                if decision is _WalletDecision.DEFER and (deadline := fault.retention_deadline_ns) is not None:
                    retry_deadline = deadline if retry_deadline is None else min(retry_deadline, deadline)
            if decision is not _WalletDecision.CONFIRM:
                continue
            conflict = fault.replay_frame
            if (conflict and conflict.reason == 'wallet_signed_conflict'
                    and snapshot.venue_ms > max(conflict.event_ms, conflict.signed_through)
                    and snapshot.confirmed_times.get(asset) == conflict.floor_ms):
                self.resolved_replays[asset] = (connector.account_balance_observations[asset], conflict)
            del self.faults[asset]
            if fault.signed_confirmation is not None:
                if asset is not None:
                    self.metrics.last_confirmed_ns[asset] = monotonic_ns()
                fault.signed_confirmation.set()
        if snapshot is not None and not self.faults:
            self.metrics.settled()
            if matched:
                self.metrics.inflight_matches += 1
                if any(f.signed_mark_echo_ns and started_ns <= f.received_ns for f in matching_freezes.values()):
                    self.metrics.mark_echo_matches += 1
                if any(f.usdt_cash_capped and started_ns <= f.received_ns for f in matching_freezes.values()):
                    self.metrics.capped_equity_matches += 1
                if any(f.retention_read_ns != f.retention_snapshot.read_started_ns for f in matching_freezes.values()):
                    self.metrics.retry_matches += 1
            connector._poll_notifier.settle_wallet_refresh(matched=matched)
        if retry:
            notifier = connector._poll_notifier
            notifier.request_refresh(active=getattr(connector, '_active_poll_notifier', None) is notifier, wallet=True)
        elif deferred:
            delay = .1
            if retry_deadline is not None:
                now = monotonic_ns()
                if started_ns <= now < retry_deadline:
                    # Reserve the last read's duration and split any remaining
                    # slack between venue catch-up and response-time variation.
                    slack = retry_deadline - now - (now - started_ns)
                    delay = min(delay, max(0, slack) / 2e9)
            connector._poll_notifier.defer_wallet_refresh(connector, delay=delay)


def account_bindings(connectors):
    """Read identity once per live adapter. Never infer a trading environment."""
    bindings = {}
    for name, connector in connectors.items():
        if name not in OKX_CONNECTORS:
            continue
        binding = dict(account_id=getattr(connector, 'account_uid', None),
                       environment=getattr(connector, 'trading_environment', None))
        site = getattr(getattr(connector, 'okx_environment', None), 'site', None)
        if isinstance(site, str):
            binding['site'] = site
        bindings[name] = binding
    return bindings


def shared_account_identity(bindings, *, active):
    """Runtime and reporting require the same UID, environment and OKX site."""
    if (not isinstance(bindings, dict)
            or any((name in active) != (name in bindings) for name in OKX_CONNECTORS)):
        raise ValueError('identity_unavailable')
    identity = None
    for name, binding in bindings.items():
        if name not in OKX_CONNECTORS:
            continue
        if not isinstance(binding, dict):
            raise ValueError('identity_unavailable')
        uid, environment, site = binding.get('account_id'), binding.get('environment'), binding.get('site')
        if (not isinstance(uid, str) or not uid.strip() or environment not in ('live', 'demo')
                or site not in (None, 'www', 'app', 'my')):
            raise ValueError('identity_unavailable')
        if identity is not None and identity != (uid, environment, site):
            raise ValueError('binding_mismatch')
        identity = uid, environment, site
    if identity is None:
        raise ValueError('identity_unavailable')
    return identity


def live_account_identity(connectors):
    return shared_account_identity(account_bindings(connectors), active=connectors)


def account_identity(connectors):
    """Keep the durable risk binding format unchanged."""
    uid, environment, _ = live_account_identity(connectors)
    return dict(account_id=uid, environment=environment)


def record_account_uid(connector, uid):
    """Check rows received before we could identify the shared wallet."""
    if uid and getattr(connector, 'account_uid', None) != str(uid):
        connector.account_uid = str(uid)
        _observe_wallet(connector)


async def observe_account_identity(connector):
    """One authenticated read per connector, retried conservatively on failure."""
    if getattr(connector, "account_uid", None) or time.time() < getattr(connector, "_account_identity_retry_at", 0):
        return
    connector._account_identity_retry_at = time.time() + 60
    try:
        response = await connector._api_get(path_url="/api/v5/account/config", is_auth_required=True)
        uid = response["data"][0].get("uid") if str(response.get("code")) == "0" and response.get("data") else None
    except Exception:
        # Identity is reporting metadata, never a reason to invent an account
        # or discard a successfully fetched balance snapshot.
        return
    record_account_uid(connector, uid)


def optional_decimal(value):
    if value is None or value == "":
        return None
    try:
        amount = Decimal(str(value))
        return amount if amount.is_finite() else None
    except InvalidOperation:
        return None


def _wallet_amount(value):
    if value is None or value == '':
        return None
    amount = optional_decimal(value)
    if amount is None:
        raise ValueError('Invalid OKX wallet amount')
    return amount


def _wallet_fields(details):
    return {
        "cash_balance": _wallet_amount(details.get("cashBal")),
        "available_cash": _wallet_amount(details.get("availBal")),
        "equity": _wallet_amount(details['eq']),
        "available_equity": _wallet_amount(details['availEq']),
    }


def _contradicts_omission(row):
    return (row['cash_balance'], row['available_cash'], row['equity'], row['available_equity']) != OMITTED_BALANCE


def venue_update_ms(details, field='uTime'):
    value = str(details.get(field, ''))
    if len(value) <= 19 and value.isascii() and value.isdigit():
        return int(value) or None
    return None


def valid_account_time(row, stamp, account_ms=None):
    """Bound wallet and position clocks by their enclosing frame or local time plus clock skew."""
    if stamp is None:
        return row.get('uTime') in (None, '')
    upper = account_ms if account_ms is not None else int(time.time() * 1000) + WALLET_CLOCK_TOLERANCE_MS
    return stamp <= upper


async def refresh_account_balances(connector, request):
    """Merge a full REST response with any private updates received during the read."""
    # Requests during I/O stay queued unless this response proves the disputed freeze.
    observations = connector.account_balance_observations
    before = {asset: observations.get(asset) for asset in observations.keys() | connector._account_balances.keys()
              | connector._account_available_balances.keys()}
    equity_version = connector._account_equity_version
    evidence = connector.wallet_evidence
    book = fill_read = cause = peer_book = None
    read_versions = None
    if connector.name == 'okx' and _spot_only_wallet(connector):
        if getattr(connector, '_reading_fill_checks', None):
            cause = 'fill_read'
            if evidence.fill_read_mode in ('shadow', 'demo'):
                fill_read, cause = _FillReadBook.capture(connector)
        else:
            book = connector.spot_wallet_book()
            if book is None:
                _, cause = connector._inspect_spot_book()
                cause = cause or 'missing_book'
                if cause in ('pending_create', 'pending_cancel') and not connector.balance_faults:
                    peer_book = _demo_peer_book(connector)
                    read_versions = evidence.private_version, evidence.request_version
    started_ns, duration_ns, response = await evidence.read(connector._poll_notifier, request)
    if isinstance(response, dict) and 'code' in response and response['code'] != '0':
        raise IOError(response.get('msg', 'OKX account balance request failed'))
    accounts = response.get('data') if isinstance(response, dict) and response.get('code') == '0' else None
    if (not isinstance(accounts, list) or len(accounts) != 1 or not isinstance(accounts[0], dict)
            or not isinstance(accounts[0].get('details'), list)):
        _invalidate(connector)
        raise ValueError('Incomplete OKX account balance snapshot')
    account = accounts[0]
    snapshot_ms = venue_update_ms(account)
    if not valid_account_time(account, snapshot_ms):
        _invalidate(connector)
        raise ValueError('Invalid OKX wallet timestamp')
    if snapshot_ms is None or snapshot_ms >= connector.balance_snapshot.venue_ms:
        try:
            if peer_book and read_versions != (evidence.private_version, evidence.request_version):
                peer_book = None
            _merge_balance_snapshot(connector, account['details'], before, snapshot_ms, started_ns, book, fill_read, cause, peer_book)
        except (KeyError, TypeError, ValueError, ArithmeticError):
            # The entire response was discarded, including otherwise valid changes.
            _invalidate(connector, account_ms=snapshot_ms)
            for row in account['details']:
                asset = _currency(row)
                # Never pin the next valid read behind an impossible currency time.
                if asset and (stamp := venue_update_ms(row)) and valid_account_time(row, stamp, snapshot_ms):
                    _invalidate(connector, asset, currency_ms=stamp, account_ms=snapshot_ms)
            raise
        if snapshot_ms is not None:
            if evidence.retry_need is not None and evidence.retry_need.covered(connector):
                if evidence.retry_need.disputes:
                    evidence.metrics.slow_retry_confirmed += 1
                else:
                    evidence.metrics.prefetch_retry_confirmed += 1
            evidence.observe_latency(duration_ns)
            connector._account_update_ms = max(connector._account_update_ms, snapshot_ms)
    else:
        # A regressed read consumed a poll without publishing a snapshot.
        evidence.settle(connector, discarded_read_ns=started_ns)
        # Re-evaluate pending fills against the unchanged, trusted evidence.
        _notify_balance_update(connector)
    if connector._trading_required:
        await observe_account_identity(connector)
    record_account_equity(connector, account, signed=True, concurrent=connector._account_equity_version != equity_version)


@dataclass(slots=True)
class _WalletUpdate:
    """Stage a full response against the latest WS state, without publishing individual rows."""
    name: str
    balance_snapshot: BalanceSnapshot
    frozen_quote_observation: tuple | None
    _account_balances: dict
    _account_available_balances: dict
    account_balance_observations: dict
    balance_observation_times: dict


def _merge_balance_snapshot(live, details, before, snapshot_ms, started_ns, book, fill_read, cause, peer_book):
    # Each accepted currency replaces its whole observation. Shallow copies
    # preserve the identity checks for private updates during the REST read.
    connector = _WalletUpdate(
        live.name, live.balance_snapshot, live.frozen_quote_observation,
        live._account_balances.copy(), live._account_available_balances.copy(),
        live.account_balance_observations.copy(), live.balance_observation_times.copy())
    observations = connector.account_balance_observations

    def private_may_be_newer(asset):
        # Account ticks can belong to a different currency. Only the
        # affected row can establish overlap with this signed read.
        fault = live.balance_faults.get(asset)
        return bool(fault and fault.bounded_private) or observations.get(asset) is not before.get(asset)

    def overlaps_frame(asset):
        frame_ms = live._wallet_frame_ms.get(asset)
        return frame_ms is not None and (snapshot_ms is None or snapshot_ms < frame_ms
                                         or snapshot_ms == frame_ms and asset not in live.balance_faults)

    present = frozenset(_currency(row) for row in details)
    if len(present) != len(details) or None in present:
        raise ValueError('Invalid currencies in OKX account balance snapshot')
    confirmed = {}
    spot_cash_gaps = {}
    spot_mark = None
    matching_freezes = {}
    hold_checks = {}
    conflicts = {}
    signed_rechecks = {}
    disputed_rows = {}
    for detail in details:
        asset = detail['ccy']
        # Never rewind a currency already confirmed by a signed read. Retain
        # its native floor through retries even when the next full read omits
        # it from confirmed_times. A newer account envelope is not a new row.
        guard = connector.balance_snapshot.currency_guard(asset)
        fault = live.balance_faults.get(asset)
        floor = max(guard.floor_ms if guard else 0, fault.currency_ms if fault else 0)
        native_ms = venue_update_ms(detail)
        if not valid_account_time(detail, native_ms, snapshot_ms):
            raise ValueError('Invalid OKX wallet timestamp')
        if native_ms and native_ms < floor <= (snapshot_ms or 0):
            conflicts[asset] = (floor, snapshot_ms)
            continue
        try:
            accepted = _merge_balance_detail(connector, detail, native_ms=native_ms, private=False, snapshot_ms=snapshot_ms,
                                             concurrent=private_may_be_newer(asset), rechecking=fault is not None,
                                             overlaps_frame=overlaps_frame(asset))
        except _CoveredBalanceConflict:
            # Keep the staged currency time. A rejected replay cannot advance
            # it, and a missing account clock cannot erase a same-ms tie.
            signed_rechecks[asset] = confirmed_currency_ms(connector, asset)
            if live.name == 'okx':
                disputed_rows[asset] = (detail, native_ms)
            continue
        except _BalanceConflict:
            # Keep sibling rows atomic and publish the fault with the staged wallet.
            conflicts[asset] = (native_ms, snapshot_ms)
            continue
        if accepted:
            _, native_ms = connector.balance_observation_times[asset]
            if native_ms is not None and snapshot_ms is not None and native_ms <= snapshot_ms:
                confirmed[asset] = native_ms
                if live.name == 'okx':
                    _, gap = _cash_split_and_gap(live, asset, dict(
                        observations[asset], frozenBal=_wallet_amount(detail.get('frozenBal'))))
                    if gap is not None:
                        spot_cash_gaps[asset] = gap
                        if asset == 'USDT':
                            spot_mark = _SpotMark(optional_decimal(detail.get('ordFrozen')),
                                                  optional_decimal(detail.get('upl')))
                if fault and before.get(asset) is live.account_balance_observations.get(asset):
                    if _confirms_inflight_freeze(live, detail, snapshot_ms, native_ms, started_ns):
                        matching_freezes[asset] = fault
                    if live.name == 'okx' and fault.private_conflict is not None:
                        hold_checks[asset] = (fault.private_conflict, _spot_hold_failure(live, detail, native_ms, started_ns))
    for asset in (before.keys() | observations.keys()) - present:
        asset_ms, confirmed_ms = connector.balance_observation_times.get(asset, (None, None))
        if private_may_be_newer(asset):
            undated = observations.get(asset, {}).get('undated_frame_ms')
            if undated:
                # An older omission cannot date a later private reappearance either.
                conflicts[asset] = (None, max(undated, snapshot_ms or 0))
                continue
            if snapshot_ms is None or confirmed_ms is None or confirmed_ms > snapshot_ms:
                continue
        if snapshot_ms is not None and asset_ms is not None and asset_ms > snapshot_ms:
            continue
        if overlaps_frame(asset) and asset in observations and _contradicts_omission(observations[asset]):
            signed_rechecks[asset] = confirmed_ms
            continue
        if snapshot_ms and confirmed_ms == snapshot_ms and _contradicts_omission(observations[asset]):
            # Remove the engine balance, but the omission cannot establish zero yet.
            signed_rechecks[asset] = None
        connector._account_balances.pop(asset, None)
        connector._account_available_balances.pop(asset, None)
        observations.pop(asset, None)
        if snapshot_ms is None:
            # Removing a row from the engine does not prove the asset was spent.
            conflicts[asset] = (None, snapshot_ms)
            if asset_ms is not None:
                connector.balance_observation_times[asset] = (asset_ms, None)
        else:
            connector.balance_observation_times.pop(asset, None)
        if asset == 'USDT':
            connector.frozen_quote_observation = None
    # Bind every disputed leg to this one response, independent of row order.
    disputed_assets = frozenset(signed_rechecks)
    reviews = {asset: _signed_spot_overlap(live, row, stamp, snapshot_ms, started_ns, disputed_assets)
               for asset, (row, stamp) in disputed_rows.items()}
    connector.balance_snapshot = connector.balance_snapshot.after_read(
        snapshot_ms, present, started_ns, confirmed, spot_cash_gaps=spot_cash_gaps, spot_mark=spot_mark, spot_book=book if spot_mark else None)
    # No await or notification until every balance and confirmation is ready.
    # Controllers can hold references to these maps across refreshes.
    for current, updated in ((live._account_balances, connector._account_balances),
                             (live._account_available_balances, connector._account_available_balances),
                             (live.account_balance_observations, connector.account_balance_observations),
                             (live.balance_observation_times, connector.balance_observation_times)):
        current.clear()
        current.update(updated)
    live.frozen_quote_observation = connector.frozen_quote_observation
    live.wallet_evidence.snapshot = connector.balance_snapshot
    live.wallet_evidence.resting_cash = None
    for asset, (stamp, account_ms) in conflicts.items():
        _request_balance_verification(live, asset, stamp, account_ms, reason='wallet_snapshot_conflict')
    for asset, currency_ms in signed_rechecks.items():
        request_wallet_recheck(live, asset, live.balance_snapshot.venue_ms, currency_ms=currency_ms,
                               local_dispute=snapshot_ms is not None, review=reviews.get(asset))
    live.wallet_evidence.settle(live, matching_freezes=matching_freezes)
    if fill_read and (denial := fill_read.denial(live)) is not None:
        fill_read, cause = None, denial
    evidence = live.wallet_evidence
    evidence.resting_cash = _RestingCash.capture(live, fill_read, peer_book)
    if fill_read and evidence.resting_cash is None:
        cause = 'unbounded_cash'
    evidence.book_cause = cause or ('missing_mark' if book and not spot_mark else None)
    # Count each published confirmation read once, even when the next GET
    # replaces its snapshot before any private tie can trigger a KEEP review.
    if getattr(live, '_reading_fill_checks', None) and evidence.fill_read_mode in ('shadow', 'demo'):
        evidence.fill_reads += 1
        verified = fill_read is not None and evidence.resting_cash is not None
        if verified and fill_read.retiring and fill_read.retiring.identity in live._order_tracker.active_orders:
            # A projected book isn't verified at publication. Only a later
            # KEEP review can prove the terminal receipt and the remaining peers.
            evidence.fill_handoffs += 1
            evidence.fill_read_result = evidence.book_cause = 'pending_retirement'
        else:
            evidence.fill_books += int(verified)
            evidence.fill_read_result = 'verified' if verified else (cause or 'scope')
    # Confirmation takes precedence. Only a surviving dispute can carry its
    # original deadlines, including when the reader scheduled a lagging retry.
    for asset, (conflict, failure) in hold_checks.items():
        fault = live.balance_faults.get(asset)
        if fault is not None and fault.private_conflict is conflict:
            cash_hold = fault.cash_hold
            if cash_hold is not None and failure is None:
                cash_hold = _SpotCashHold.from_row(observations[asset], spot_cash_gaps.get(asset), previous=cash_hold)
            live.balance_faults[asset] = fault._replace(
                retention_snapshot=live.balance_snapshot if failure is None else None,
                retention_failure=failure, cash_hold=cash_hold)
    if snapshot_ms and live._wallet_frame_ms:
        for asset, stamp in tuple(live._wallet_frame_ms.items()):
            if stamp <= snapshot_ms:
                del live._wallet_frame_ms[asset]
    _observe_wallet(live)
    _notify_balance_update(live)


def _observe_wallet(connector, assets=None):
    """Compare committed rows synchronously, before a later frame can replace them."""
    observer = getattr(connector, '_wallet_observer', None)
    if observer is not None:
        observer(connector, assets)


def apply_private_account_update(connector, account):
    if isinstance(account, dict):
        event_ms = venue_update_ms(account)
        if not valid_account_time(account, event_ms):
            _request_balance_verification(connector, None, None, None, reason='wallet_invalid_timestamp')
            return
        record_account_equity(connector, account)
        details = account.get('details', [])
    else:
        event_ms = None
        details = None
    if not isinstance(details, list):
        _invalidate(connector, account_ms=event_ms)
        connector.logger().warning("Incomplete OKX wallet update. Requesting a signed balance read.")
        connector._poll_notifier.set()
        return
    for detail in details:
        apply_balance_detail(connector, detail, event_ms=event_ms)


def apply_balance_detail(connector, detail, *, event_ms=None):
    """Apply one private row, isolating faults so valid siblings can still advance."""
    connector.wallet_evidence.private_version += 1
    asset = _currency(detail)
    native_ms = venue_update_ms(detail) if asset else None
    if asset and not valid_account_time(detail, native_ms, event_ms):
        _request_balance_verification(connector, asset, None, event_ms, require_signed=True,
                                      reason='wallet_invalid_timestamp')
        return False
    try:
        if asset is None:
            raise ValueError("Missing currency")
        accepted = _merge_balance_detail(connector, detail, native_ms=native_ms, private=True, event_ms=event_ms)
    except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
        reason = 'wallet_ambiguous_time' if isinstance(exc, _BalanceConflict) else 'wallet_invalid_row'
        _request_balance_verification(connector, asset, native_ms, event_ms, reason=reason,
                                      require_signed=connector.balance_snapshot.ties_omission(asset, native_ms))
        return False
    fault = connector.balance_faults.get(asset)
    if accepted and fault and fault.private_supersedes(native_ms):
        del connector.balance_faults[asset]
        if fault.signed_confirmation is not None:
            fault.signed_confirmation.set()
        if not connector.balance_faults:
            connector._wallet_read_metrics.settled()
    if accepted:
        _observe_wallet(connector, (asset,))
    return accepted


def currency_after_snapshot(currency_ms, snapshot_ms):
    """An undated signed row is bounded by its account clock, including the boundary."""
    return bool(currency_ms and snapshot_ms and currency_ms > snapshot_ms)


def signed_after_frame(signed_ms, signed_row_ms, frame_ms):
    """A signed currency change must strictly postdate the private frame, not just its receipt."""
    return bool(frame_ms and signed_interval_covers(frame_ms, signed_ms, signed_row_ms))


def _undated_overlap(signed_ms, signed_row_ms, frame_ms, private_row_ms):
    """Order a REST/WS pair by the dated change versus the other row's upper bound.

    A missing currency clock never breaks a tie. Return True for a proven
    signed winner, False for a proven private winner, or None for a conflict.
    """
    if signed_after_frame(signed_ms, signed_row_ms, frame_ms):
        return True
    if currency_after_snapshot(private_row_ms, signed_ms):
        return False
    return None


def _merge_balance_detail(connector, details, *, native_ms, private, snapshot_ms=None, event_ms=None,
                          concurrent=False, rechecking=False, overlaps_frame=False):
    """Publish engine balances and cash evidence from the same accepted currency row."""
    asset = details['ccy']
    previous_ms, confirmed_ms = connector.balance_observation_times.get(asset, (None, None))
    snapshot = connector.balance_snapshot
    # A private change may have arrived before (or during) the signed read.
    # Compare the same interval as for a delayed private frame below. A
    # genuinely newer change must survive an older account response.
    covers_private = (not private and signed_interval_covers(native_ms, snapshot_ms, previous_ms)
                      and confirmed_ms == previous_ms
                      and snapshot.confirmed_times.get(asset) != previous_ms)
    if previous_ms is not None and native_ms is not None and native_ms < previous_ms and not covers_private:
        if private and (resting := connector.wallet_evidence.resting_cash) is not None:
            resting.constrain_replay(connector, asset, details, native_ms, event_ms)
        return False
    previous = connector.account_balance_observations.get(asset, {})
    unordered = native_ms is None and snapshot_ms is None and event_ms is None
    if unordered and (previous or snapshot.venue_ms or previous_ms):
        # Preserve ordered amounts for display. Neither transport can use an
        # unorderable receipt to confirm a fill, collateral or a prior zero.
        if previous:
            connector.account_balance_observations[asset] = previous.copy()
            connector.balance_observation_times[asset] = (previous_ms, None)
            if asset == 'USDT':
                connector.frozen_quote_observation = None
            _notify_balance_update(connector)
        raise _BalanceConflict('Unordered OKX wallet update')
    # An envelope can order undated cash, but cannot attest to the time of a
    # currency change. Keep the last native currency time independent of it.
    undated_through = previous.get('undated_frame_ms', 0)
    if previous and (native_ms is None or confirmed_ms is None):
        signed_previous = (asset in snapshot.currencies and (
            confirmed_ms is not None and snapshot.confirmed_times.get(asset) == confirmed_ms
            or undated_through and undated_through == snapshot.venue_ms))
        if private and signed_previous:
            winner = _undated_overlap(snapshot.venue_ms, confirmed_ms, event_ms, native_ms)
            if winner is True:
                return False
            if winner is None:
                # Preserve the ordered display for older frames. A later
                # envelope may update it, but cannot authorize spending.
                if native_ms or (event_ms or 0) <= snapshot.venue_ms:
                    raise _BalanceConflict('Ambiguous OKX wallet update')
        elif not private and (concurrent or not signed_previous and not rechecking):
            winner = _undated_overlap(snapshot_ms, native_ms, undated_through, confirmed_ms)
            if winner is False:
                return False
            if winner is None:
                raise _BalanceConflict('Ambiguous OKX wallet update')
    # REST reads are serialized, so a subsequent read may confirm a fill
    # within the same millisecond. A WS/REST tie has no such ordering.
    require_match = (not private and native_ms is not None and native_ms == confirmed_ms
                     and (snapshot_ms is None or concurrent
                          or not rechecking and snapshot.confirmed_times.get(asset) != native_ms))
    private_tie = private and native_ms is not None and native_ms == previous_ms
    if native_ms is None:
        if private and not previous and snapshot.venue_ms:
            # A new private row without a currency time cannot safely replace
            # a signed omission. Invalidate that omission before any stale-frame return.
            raise ValueError('Unverified OKX wallet currency')
        private_tie = private and event_ms is not None and event_ms == undated_through
        if private and event_ms is not None and event_ms == confirmed_ms:
            raise _BalanceConflict('Undated OKX wallet row tied with a dated change')
        undated_through = max(undated_through, previous_ms or 0, snapshot.venue_ms)
    if undated_through:
        observed_ms = snapshot_ms or native_ms or event_ms or 0
        if (observed_ms < undated_through or
                observed_ms == undated_through and not private_tie and (native_ms is None or snapshot_ms is None)):
            return False
    omission_tie = False
    if asset not in connector.account_balance_observations:
        absent_through = max(previous_ms or 0, snapshot.venue_ms)
        present_at = native_ms if native_ms is not None else snapshot_ms
        omission_tie = private and snapshot.ties_omission(asset, native_ms)
        if not omission_tie and absent_through and (
                present_at is None or present_at < absent_through or
                present_at == absent_through and (snapshot_ms or 0) <= absent_through):
            return False
    observation = _wallet_fields(details)
    total, available = observation['equity'], observation['available_equity']
    frozen_balance = _wallet_amount(details.get('frozenBal'))
    if private and (resting := connector.wallet_evidence.resting_cash) is not None and asset in resting.holds:
        resting.constrain(connector, asset, dict(observation, frozenBal=frozen_balance), native_ms, event_ms)
    if total is None or available is None:
        available = observation['available_cash']
        if available is None or frozen_balance is None:
            raise ValueError('Incomplete OKX wallet amounts')
        total = available + frozen_balance
    frozen = None
    if asset == 'USDT':
        frozen = _wallet_amount(details.get('ordFrozen')) if connector.name == 'okx_perpetual' else frozen_balance
    if omission_tie:
        if _contradicts_omission(observation):
            _request_private_recheck(connector, details, event_ms, native_ms, reason='wallet_omission_conflict',
                                     signed_through=native_ms)
        return False
    frozen_observation = (frozen, native_ms) if frozen is not None and native_ms else None
    replay_bound = snapshot.replay_bound(asset, confirmed_ms, native_ms) if snapshot_ms is None else None
    if (private and replay_bound and native_ms == previous_ms and (event_ms or 0) <= replay_bound
            and asset != 'USDT' and all(previous.get(k) == v for k, v in observation.items())):
        # Derived base freeze metadata cannot supersede signed confirmation.
        # Even without an envelope, the native amounts must agree.
        _notify_balance_update(connector)
        return False
    # A full read at T may contain an older change time per currency. A private
    # row inside that interval cannot attest to a change *after* the read.
    # Without an account clock, REST has no more authority than a private
    # replay inside the interval, including a repeat of the original row.
    covered = replay_bound is not None
    conflict = False
    if covers_private or covered or require_match or private_tie or overlaps_frame:
        # Compare amounts, not the timestamp paired with the frozen amount.
        prior_frozen = connector.frozen_quote_observation
        frozen_changed = (frozen_observation != prior_frozen if not (covered or covers_private) else
                          frozen != (prior_frozen[0] if prior_frozen else None))
        if (any(previous.get(key) != value for key, value in observation.items())
                or connector._account_balances.get(asset) != total
                or connector._account_available_balances.get(asset) != available
                or (asset == 'USDT' and frozen_changed)):
            if covers_private:
                # Stage the signed row, but do not let it fund an order or
                # confirm a fill until a subsequent signed read resolves it.
                conflict = True
            elif not private:
                # Stage the same signed recheck as a WS replay arriving after REST.
                raise _CoveredBalanceConflict('Conflicting REST and wallet evidence')
            elif covered:
                # Log only normalized field names, never account amounts or raw frames.
                changed = [key for key, value in observation.items() if previous.get(key) != value]
                mark_recheck_reason = None
                if asset == 'USDT' and frozen_changed:
                    changed.append('frozen')
                if changed in (['equity', 'frozen'], ['equity', 'available_equity', 'frozen']):
                    mark_recheck_reason = _apply_spot_mark(connector, details, observation, frozen, native_ms, event_ms)
                    if mark_recheck_reason is None:
                        return False
                _request_private_recheck(connector, details, event_ms, native_ms, reason='wallet_signed_conflict',
                                         signed_through=replay_bound, floor_ms=confirmed_ms,
                                         changed_fields=','.join(changed) or 'balance_projection',
                                         mark_recheck_reason=mark_recheck_reason)
            else:
                _request_private_recheck(connector, details, event_ms, native_ms, reason='wallet_private_tie')
        elif private:
            _remember_wallet_frame(connector, details, native_ms, event_ms, replay_bound)
        if snapshot_ms is None:
            _notify_balance_update(connector)
            return False  # A replay cannot renew freshness or confirm a fill.
    # Receipt time measures freshness. Only the currency's venue update can cover a fill or an order.
    connector.balance_observation_times[asset] = (native_ms or previous_ms, native_ms)
    if asset == 'USDT':
        connector.frozen_quote_observation = frozen_observation
    connector._account_balances[asset] = total
    connector._account_available_balances[asset] = available
    if native_ms is None and (snapshot_ms or event_ms):
        observation['undated_frame_ms'] = snapshot_ms or event_ms
    if private and event_ms and native_ms and connector.name == 'okx':
        observation['private_frame_ms'] = event_ms
        if asset != 'USDT':
            observation['private_frozen'] = frozen_balance
    connector.account_balance_observations[asset] = dict(observation, observed_at=time.time(), source='okx_account_balance')
    if private:
        _remember_wallet_frame(connector, details, native_ms, event_ms)
    _notify_balance_update(connector)
    if conflict:
        raise _CoveredBalanceConflict('Private cash conflicts with covering OKX wallet read')
    if unordered:
        # The initial display sample has no predecessor, but still grants no authority.
        raise _BalanceConflict('Unordered OKX wallet update')
    if private and native_ms is None:
        # The envelope bounds this change but cannot establish its order
        # against a signed response. Preserve it for display until verified.
        _request_balance_verification(connector, asset, None, event_ms, bounded_private=True,
                                      reason='wallet_missing_currency_time')
        return False
    return True


def _notify_balance_update(connector):
    event = getattr(connector, 'account_balance_update_event', None)
    if isinstance(event, asyncio.Event):
        event.set()  # Progress only; consumers must independently validate cash/freshness.


def record_account_equity(connector, payload, *, signed=False, concurrent=False):
    """Read totalEq from the existing REST/WS payload; no requests or balance changes."""
    native_ms = venue_update_ms(payload)
    if native_ms is not None:
        if native_ms < getattr(connector, '_account_update_ms', 0):
            return
        connector._account_update_ms = native_ms
    raw_total = payload.get('totalEq')
    version, previous_ms = getattr(connector, '_account_equity_version', (0, None))
    conflict = getattr(connector, 'account_equity_conflict', None)
    # Once the venue has dated an equity value or its invalidation, an
    # undated total cannot replace it, renew its age or undo a gap.
    if native_ms is None and (previous_ms is not None or concurrent):
        return
    value = optional_decimal(raw_total)
    if value is None:
        # Only a newer account tick can invalidate a dated total. A
        # clockless partial frame with no prior equity carries no evidence
        # and must not suppress an in-flight signed equity observation.
        if native_ms is not None and native_ms == previous_ms:
            return
        if native_ms is None and getattr(connector, 'account_equity_observation', None) is None:
            return
    metadata = dict(observed_at=time.time(), venue_ms=native_ms, signed=signed,
                    account_id=getattr(connector, 'account_uid', None),
                    environment=getattr(connector, 'trading_environment', None),
                    site=getattr(getattr(connector, 'okx_environment', None), 'site', None),
                    source='okx_account_balance_total_eq')
    if native_ms is not None and value is None:
        # Keep the account identity with the invalidation. A different
        # adapter may still hold a locally fresh but older total.
        connector.account_equity_gap = metadata
    if conflict:
        # Missing totalEq carries no evidence, even on a later wallet frame.
        if value is None or native_ms is None or (native_ms <= conflict['venue_ms'] and (not signed or concurrent)):
            return
    elif version and native_ms == previous_ms:
        previous = connector.account_equity_observation
        if previous is not None and previous['total_equity_usd'] == value:
            if not signed:
                return
        elif native_ms and previous is not None and value is not None:
            # Publish a dated conflict, not a gap an older adapter could fill.
            connector.account_equity_conflict = dict(metadata, conflict=True)
            connector._account_equity_version = version + 1, native_ms
            if not concurrent:
                connector.account_equity_observation = None
            return
    connector.account_equity_conflict = None
    if value is not None:
        connector.account_equity_gap = None
    connector._account_equity_version = version + 1, native_ms
    connector.account_equity_observation = None if value is None else dict(metadata, total_equity_usd=value)
