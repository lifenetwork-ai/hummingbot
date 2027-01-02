"""Synchronous OKX wallet evidence for managed quotes, fill handoff and recovery."""
import math
import time
from dataclasses import dataclass, replace
from decimal import Decimal, Inexact, InvalidOperation, localcontext
from enum import Enum, auto
from typing import NamedTuple

from hummingbot.connector.okx_account_observations import (
    OMITTED_BALANCE,
    WALLET_RECHECK_WAIT_NS,
    BalanceSnapshot,
    PositionConfirmation,
    WalletReadNeed,
    balance_trusted,
    bounded_private_ms,
    confirmed_currency_ms,
    currency_after_snapshot,
    delayed_usdt_mark,
    live_account_identity,
    pending_spot_fill,
    request_wallet_recheck,
    review_resting_spot_cover,
    shared_account_identity,
    signed_after_frame,
    spot_retention_faults,
)
from hummingbot.connector.okx_position_evidence import position_is_fresh
from hummingbot.connector.okx_scope import OKX_CONNECTORS
from hummingbot.core.admission_snapshot import current_balance_samples, receiving_asset
from hummingbot.core.spot_wallet_policy import SpotRetentionProof


class SpotRetentionDenied(ValueError):
    """Fixed reason for rejecting the entire reservation, without wallet amounts."""

    def __init__(self, reason, *, wallet_fault_cause=None, wallet_cover_denial=None, fault=None, now_ns=None):
        super().__init__(reason)
        self.wallet_fault_cause = wallet_fault_cause
        self.wallet_cover_denial = wallet_cover_denial
        self.wait_ms = (now_ns - fault.retention_started_ns) // 1_000_000 if fault is not None else None
        self.frame_age_ms = (now_ns - fault.received_ns) // 1_000_000 if fault is not None else None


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


def _venue_order(left, right):
    if left is None or right is None:
        return 0
    return (left > right) - (left < right)


class EquityObservation(NamedTuple):
    evidence_ms: int | None
    observation_time: float
    total: Decimal | None
    stale: bool
    signed: bool = False

    @property
    def amounts(self):
        return (self.total,)


def _matching_tick(local, peer, local_signed, peer_signed):
    """Signed reads renew evidence. Two private copies share the first receipt time."""
    if local_signed != peer_signed:
        return local if local_signed else peer
    first, second = local.observation_time or 0, peer.observation_time or 0
    prefer_peer = second > first if local_signed else second < first
    return peer if prefer_peer else local


def select_account_observation(local, peer):
    """Only native time orders conflicting amounts. Receipt time breaks ties after agreement."""
    order = _venue_order(peer.evidence_ms, local.evidence_ms)
    if not order and local.amounts != peer.amounts:
        return None
    if isinstance(local, EquityObservation) and local.evidence_ms == peer.evidence_ms and local.evidence_ms is not None:
        return _matching_tick(local, peer, local.signed, peer.signed)
    if order > 0 or (not order and (peer.observation_time or 0) > (local.observation_time or 0)):
        return peer
    return local


@dataclass(frozen=True, slots=True)
class WalletResolution:
    sample: "BalanceVerifier"
    conflict: bool
    recheck_through_ms: int | None = None
    recheck_on_use: bool = False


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
    equity: Decimal | None = None
    available_equity: Decimal | None = None
    source: str = 'okx_account_balance'
    selected_peer: "BalanceVerifier | None" = None
    undated_frame_ms: int | None = None
    private_bound_ms: int | None = None

    @classmethod
    def observe_shared_wallet(cls, manager_ref, connector, assets):
        """Check only the active pair owned by this manager, independently of proposal timing."""
        manager = manager_ref()
        if manager is None or manager.connectors.get(connector.name) is not connector:
            return
        markets = manager.connectors
        peer = markets.get('okx_perpetual' if connector.name == 'okx' else 'okx')
        if peer is None:
            return
        try:
            live_account_identity(markets)
        except ValueError:
            return  # No shared identity yet. Admission separately requires a matching binding.
        if assets is None:
            # A full read can also dispute a peer row by omitting the currency.
            assets = connector.account_balance_observations.keys() | peer.account_balance_observations.keys()
        for asset in assets:
            # Bypass any in-progress proposal cache and never read engine limits here.
            local = cls._read(connector, asset, admission=False)
            other = cls._read(peer, asset, admission=False)
            local._check_conflict(other, connector, peer, observing=True)

    @classmethod
    def for_account(cls, connector, asset, connectors, *, admission=True):
        """Bind the local execution limits to evidence from the same OKX wallet."""
        from hummingbot.core.order_submission_guard import admission_connectors

        connectors = admission_connectors(connector, connectors)
        local = cls.capture(connector, asset, admission=admission)
        name = getattr(connector, 'name', None)
        if (not isinstance(connectors, dict) or name not in OKX_CONNECTORS
                or connectors.get(name) is not connector or local._engine_only()):
            return local
        peer = connectors.get('okx_perpetual' if name == 'okx' else 'okx')
        if peer is None:
            return local
        identity = live_account_identity(connectors)
        # Only the selected observation is reusable. Check the binding each
        # time and keep the two adapters' engine limits and fill fences distinct.
        samples = current_balance_samples()
        if samples is not None:
            key = (id(connector), id(peer), asset, identity)
            if key in samples:
                return samples[key]
        other = cls.capture(peer, asset, admission=admission)
        decision = local._check_conflict(other, connector, peer)
        if decision.conflict or decision.sample is not local:
            local = replace(local, selected_peer=other if not decision.conflict else None, trusted=not decision.conflict)
        if samples is not None:
            samples[key] = local
        return local

    def _check_conflict(self, other, connector, peer, *, observing=False):
        decision = self.resolve(other)
        if decision.recheck_through_ms is not None and not (observing and decision.recheck_on_use):
            for adapter in (connector, peer):
                request_wallet_recheck(adapter, self.asset, decision.recheck_through_ms)
        return decision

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
        get_available = getattr(connector, 'get_available_balance', None) if admission else None
        limit = get_available(asset) if callable(get_available) else None
        # Legacy simulations without a wallet only need the base total for their inventory cap.
        need_total = admission and (asset != 'USDT' or isinstance(snapshot, BalanceSnapshot))
        get_total = getattr(connector, 'get_balance', None) if need_total else None
        total = get_total(asset) if callable(get_total) else None
        frozen = getattr(connector, 'frozen_quote_observation', None) if admission and asset == 'USDT' else None
        return cls(asset, fields.get('observed_at'), fields.get('cash_balance'), fields.get('available_cash'),
                   confirmed_currency_ms(connector, asset),
                   snapshot if isinstance(snapshot, BalanceSnapshot) else None, row is not None, limit, total,
                   frozen if isinstance(frozen, tuple) else None, 'available_cash' in fields,
                   balance_trusted(connector, asset), time.time() if admission else None,
                   fields.get('equity'), fields.get('available_equity'), fields.get('source', 'okx_account_balance'),
                   undated_frame_ms=fields.get('undated_frame_ms'), private_bound_ms=bounded_private_ms(connector, asset))

    def state(self, now=None, max_age=None, *, tolerance=0):
        """An absent row is evidence of zero only for a fresh, dated full read."""
        if not self.trusted:
            return BalanceState.UNKNOWN
        now = self.captured_at if now is None else now
        max_age = _wallet_max_age() if max_age is None else max_age
        if not self.present and not self.evidence_ms:
            return BalanceState.UNKNOWN
        observed_at = self.observation_time
        if not (_timestamp(observed_at) and _timestamp(now) and -tolerance <= now - observed_at <= max_age):
            return BalanceState.UNKNOWN
        return BalanceState.VERIFIED if self.present else BalanceState.VERIFIED_ZERO

    @property
    def evidence_ms(self):
        """A signed omission has no currency row. Only a complete read can date it."""
        if self.present:
            return self.venue_ms
        snapshot = self.snapshot
        if (snapshot is not None and snapshot.venue_ms > 0 and snapshot.read_started_ns > 0
                and _timestamp(snapshot.observed_at) and self.asset not in snapshot.currencies):
            return snapshot.venue_ms
        return None

    def compare(self, other):
        """Missing venue times cannot break a tie between two wallet samples."""
        return _venue_order(self.evidence_ms, other.evidence_ms)

    @property
    def signed_through_ms(self):
        """Only the current, signed currency row can attest through the account read."""
        if self.venue_ms and self.snapshot and self.snapshot.confirmed_times.get(self.asset) == self.venue_ms:
            return self.snapshot.venue_ms
        return None

    def _recheck_bound(self, change_ms):
        # Retained intervals can constrain a peer recheck, but cannot serve
        # as fresh signed proof for fills or superseding an undated update.
        return self.snapshot.replay_bound(self.asset, self.venue_ms, change_ms) if self.snapshot else None

    @property
    def amounts(self):
        if not self.present and self.evidence_ms:
            return OMITTED_BALANCE
        return self.cash, self.available_cash, self.equity, self.available_equity

    @property
    def observation_time(self):
        return self.observed_at if self.present or not self.snapshot else self.snapshot.observed_at

    def _signed_overlap(self, peer):
        """Handle a currency tick inside the other adapter's signed interval."""
        if not self.present or not peer.present:
            return None
        if self.venue_ms == peer.venue_ms:
            # The original currency tick is itself replayable. A matching
            # private copy must keep the signed row's original receipt time,
            # including after an incomplete retry. Disputes still need both
            # read bounds, and two independent signed reads can renew cash.
            if self.venue_ms is None or self.amounts != peer.amounts:
                return None
            local_signed = self._recheck_bound(self.venue_ms) is not None
            peer_signed = peer._recheck_bound(peer.venue_ms) is not None
            if local_signed or peer_signed or self.snapshot and peer.snapshot:
                return WalletResolution(_matching_tick(self, peer, local_signed, peer_signed), False)
            return None
        if self.venue_ms is None or peer.venue_ms is None:
            signed, dated = (self, peer) if self.venue_ms is None else (peer, self)
            bound = signed.undated_frame_ms
            if not (bound and signed.snapshot and signed.snapshot.venue_ms == bound
                    and signed.asset in signed.snapshot.currencies and signed.snapshot.observed_at is not None):
                return None
            if currency_after_snapshot(dated.venue_ms, bound):
                return WalletResolution(dated, False)
            # A separate signed confirmation keeps its own read fence.
            if dated.signed_through_ms:
                return None
            return WalletResolution(signed, True, bound)
        earlier, later = (self, peer) if self.venue_ms < peer.venue_ms else (peer, self)
        bound = earlier._recheck_bound(later.venue_ms)
        if bound is None:
            return None
        if earlier.amounts != later.amounts:
            return WalletResolution(earlier, True, bound)
        # A matching private replay cannot advance freshness or confirm a fill.
        # A second signed read retains its own currency confirmation.
        if later.signed_through_ms:
            return None
        return WalletResolution(earlier, False)

    def _supersedes_private(self, private):
        # A peer may bound spending in this snapshot only. It cannot clear a
        # connector's own fault or supply a native clock for fill confirmation.
        return (private.private_bound_ms and private.private_bound_ms == private.undated_frame_ms
                and private.present and private.venue_ms is None and self.trusted and self.present
                and signed_after_frame(self.signed_through_ms, self.venue_ms, private.private_bound_ms))

    def resolve(self, peer):
        """Select evidence and the signed recheck required by the same decision."""
        if peer is None:
            return WalletResolution(self, not self.trusted)
        if self._supersedes_private(peer):
            return WalletResolution(self, False)
        if peer._supersedes_private(self):
            return WalletResolution(peer, False)
        fault = not self.trusted or not peer.trusted
        # Legacy read-only projections can be sparse. A native adapter
        # without either a row or a valid signed omission is unverified.
        if not peer.present and not peer.evidence_ms:
            return WalletResolution(self, fault or peer.snapshot is not None)
        if not self.present and not self.evidence_ms:
            return WalletResolution(peer, fault or self.snapshot is not None)
        overlap = self._signed_overlap(peer)
        if overlap is not None:
            return WalletResolution(overlap.sample, True) if fault else overlap
        selected = select_account_observation(self, peer)
        if not fault and selected is None:
            # An undated signed row cannot order conflicting balances. Its
            # account clock still bounds how far both new reads must reach.
            through = max(self._recheck_bound(self.venue_ms) or self.evidence_ms or self.undated_frame_ms or 0,
                          peer._recheck_bound(peer.venue_ms) or peer.evidence_ms or peer.undated_frame_ms or 0)
            # A dated read ending before the undated read may simply lag.
            # Block use, but let a newer private change settle it before
            # admission. Overlapping evidence requires immediate verification.
            lagging = (0 < (self.signed_through_ms or 0) < (peer.undated_frame_ms or 0)
                       or 0 < (peer.signed_through_ms or 0) < (self.undated_frame_ms or 0))
            return WalletResolution(self, True, through or None, recheck_on_use=lagging)
        return WalletResolution(selected or self, fault or selected is None)

    def shared(self, now=None, max_age=None, *, tolerance=0):
        sample = self.selected_peer or self
        if not self.trusted or sample.state(now, max_age, tolerance=tolerance) is BalanceState.UNKNOWN:
            raise ValueError('account_balance_unavailable')
        return sample

    def _engine_only(self):
        return self.trusted and self.snapshot is None and not self.reports_cash

    def inventory_sample(self, connector, now, max_age, *, tolerance=0):
        if connector is not None and receiving_asset(connector) == self.asset:
            # The native order has independent evidence of principal only.
            # Keep state(), shared(), spendable() and all fill proofs untrusted.
            stamp = self.observation_time
            if (self.selected_peer is not None or not self.signed_through_ms or not _timestamp(stamp)
                    or not _timestamp(now) or not -tolerance <= now - stamp <= max_age):
                raise ValueError('account_balance_unavailable')
            return _amount(self.cash), stamp
        sample = self.shared(now, max_age, tolerance=tolerance)
        return sample.amounts[0], sample.observation_time

    def spot_inventory(self, connector=None):
        """Never let margin equity understate Spot cash when checking the inventory cap."""
        total = _amount(self.engine_total)
        if self._engine_only():
            return total
        if connector is not None and receiving_asset(connector) == self.asset:
            principal, _ = self.inventory_sample(connector, self.captured_at, _wallet_max_age())
            return max(total, principal)
        state = self.state()
        if state is BalanceState.VERIFIED_ZERO and total == 0:
            inventory = total
        elif state is BalanceState.VERIFIED:
            inventory = max(total, _amount(self.cash))
        else:
            raise ValueError('account_balance_unavailable')
        return max(inventory, _amount(self.shared().amounts[0]))

    def _signed_cash_hold(self):
        return self.snapshot.spot_cash_hold(self.asset, dict(
            cash_balance=_amount(self.cash), equity=_amount(self.equity),
            available_cash=_amount(self.available_cash), available_equity=_amount(self.available_equity)))

    def _retention_floor(self, hold):
        return min(hold.free_floor, _amount(self.engine_limit), _amount(self.cash),
                   _amount(self.available_cash), _amount(self.available_equity))

    @staticmethod
    def _inventory_after_excess(headroom, hold):
        # The free floor already deducts the excess. Reserve it against
        # the inventory ceiling too, even if every outstanding BUY fills.
        with localcontext() as context:
            context.traps[Inexact] = True
            remaining = headroom - hold.max_excess
        if remaining < 0:
            raise SpotRetentionDenied('inventory_cap')
        return remaining

    def _fill_inventory_headroom(self, connector, headroom, hold, overlap, handoff):
        """A sub-lot mismatch needs both currency clocks to cover the fill in one signed response."""
        if not hold.max_excess:
            return headroom
        if (not overlap or not overlap.fill_checks or overlap.read_ns != self.snapshot.read_started_ns
                or self.venue_ms != overlap.native_ms or self.venue_ms < handoff.latest_venue_ms
                or not hold.bounded(connector, self.asset)):
            raise SpotRetentionDenied('fill_cover_unverified')
        return self._inventory_after_excess(headroom, hold)

    def _retention_deadline_ns(self, fault, *, now, independent_sells=False, resting_deadline=None):
        """Limit an existing reservation to the first dispute and original REST read."""
        if self.trusted or fault.retention_row.native_ms != self.venue_ms:
            raise SpotRetentionDenied('currency_evidence_changed')
        start = fault.retention_read_ns
        first = fault.retention_started_ns
        if first is None or not 0 < start <= first <= fault.received_ns <= now:
            raise SpotRetentionDenied('wallet_clock_invalid')
        deadline = resting_deadline or fault.retention_limit_ns(independent_sells=independent_sells)
        if now >= deadline:
            reason = 'dispute_timeout' if deadline == first + WALLET_RECHECK_WAIT_NS else 'signed_read_expired'
            raise SpotRetentionDenied(reason, fault=fault, now_ns=now)
        other = dict(fault.retention_row.amounts)
        cash, equity = _amount(self.cash), _amount(self.equity)
        other_equity = _amount(other['equity'])
        # A USDT mark can move independently of BTC. It cannot fund a BUY.
        if (cash != _amount(other['cash_balance']) or equity != _amount(self.engine_total)
                or (self.asset != 'USDT' and equity != other_equity)
                or (self.asset == 'USDT' and _amount(other['frozenBal']) > cash)
                or _amount(self.available_cash) > cash or _amount(self.available_equity) > equity
                or _amount(other['available_cash']) > cash or _amount(other['available_equity']) > other_equity):
            raise SpotRetentionDenied('wallet_amount_conflict')
        return deadline

    def spot_retention_proof(self, connector, quote, *, reserved_base, sell_costs_known, buy_notional, inventory_cap,
                             committed_cost, scoped_buy_ack, inventory_time=None, settled_buys=False, settled_sells=False,
                             handoff=None, depth_deadline_ns=None, review_fill=False, unsubmitted_sell=False):
        """Prove base inventory even if every outstanding BUY fills before cancellation."""
        if (self.asset == 'USDT' or quote.asset != 'USDT' or not self.present or not quote.present
                or self.selected_peer is not None or quote.selected_peer is not None or self.snapshot is not quote.snapshot):
            raise SpotRetentionDenied('wallet_snapshot_mismatch')
        cash, equity = _amount(self.cash), _amount(self.equity)
        if equity != _amount(self.engine_total):
            raise SpotRetentionDenied('wallet_amount_conflict')
        if max(cash, equity) > inventory_cap:
            raise SpotRetentionDenied('inventory_cap')
        if not 0 <= reserved_base <= min(cash, equity):
            raise SpotRetentionDenied('base_reservation')

        headroom = inventory_cap - max(cash, equity)

        def buys_covered(free, capacity):
            if free is None or not buy_notional:
                return False
            cost = committed_cost(capacity)
            return cost is not None and 0 < buy_notional <= cost <= free

        if depth_deadline_ns is None:
            faults, failure = spot_retention_faults(connector, self.asset, self.snapshot, handoff=handoff)
        else:
            if not self.trusted or not quote.trusted:
                raise SpotRetentionDenied('wallet_fault_unverified')
            faults, failure = None, None
        if faults is None:
            # The private clock may be ambiguous even though the signed book
            # and every subsequent allocation cover the same resting debits.
            cover = None
            if handoff:
                denial = 'fill_handoff'
            elif not (settled_buys and settled_sells) and not (
                    review_fill and getattr(connector.wallet_evidence.resting_cash, 'peer_book', None)):
                denial = 'unsettled_orders'
            elif depth_deadline_ns is None and failure != 'signed_evidence_changed' and not (
                    failure == 'frame_not_newer' and review_fill and connector.trading_environment == 'demo'
                    and connector.wallet_evidence.fill_read_mode == 'demo'):
                denial = 'fault_ineligible'
            else:
                cover, denial = review_resting_spot_cover(
                    connector, self.asset, self.snapshot, depth_deadline_ns=depth_deadline_ns, review_fill=review_fill)
            if cover is None:
                raise SpotRetentionDenied('wallet_fault_unverified', wallet_fault_cause=failure, wallet_cover_denial=denial)
            if self.trusted:
                self.shared()
            if quote.trusted:
                quote.shared(inventory_time, tolerance=1)
            if _amount(quote.engine_total) != _amount(quote.equity):
                raise SpotRetentionDenied('wallet_amount_conflict')
            deadline, base_hold, quote_hold = cover
            headroom = self._inventory_after_excess(headroom, base_hold)
            proof = SpotRetentionProof.acknowledged(
                deadline, quote_disputed=not quote.trusted, buy=buys_covered(quote._retention_floor(quote_hold), headroom),
                sell=sell_costs_known and reserved_base <= self._retention_floor(base_hold),
                discounted_base=bool(base_hold.max_excess))
            if review_fill:
                resting = connector.wallet_evidence.resting_cash
                if resting.fill_read is not None:
                    return proof._replace(resting_basis='fill_read')
                if resting.peer_book is not None:
                    return proof._replace(resting_basis='pending_peer')
                if failure == 'frame_not_newer':
                    return proof._replace(resting_basis='private_tie')
            return proof
        for balance in (self, quote):
            if balance.asset not in faults:
                balance.shared()
        resting_deadline = None
        if (settled_buys and settled_sells and not handoff and not failure
                and self.signed_through_ms and quote.signed_through_ms
                and (observed_ns := time.monotonic_ns()) >= min(f.retention_deadline_ns for f in faults.values())):
            resting_deadline = WalletReadNeed.resting_deadline_ns(connector, self.snapshot, faults, observed_ns)
        resting_only = resting_deadline is not None
        resting_basis = 'read' if resting_only else None
        base_overlap = faults[self.asset].signed_overlap if self.asset in faults else None
        base_hold = None if self.trusted else faults[self.asset].cash_hold
        if resting_only and self.trusted:
            base_hold = self._signed_cash_hold()
        base_exact = self.trusted or (base_hold is not None and base_hold.exact)
        # A residual cannot prove a freeze. Require the free balance alone
        # to cover every SELL again, including fees and pending cancellations.
        free_base_covers_sells = (sell_costs_known and base_hold is not None
                                  and reserved_base <= _amount(self.engine_limit)
                                  and base_hold.covers_sells(connector, self.asset, reserved_base))
        sells_funded = free_base_covers_sells or (base_exact and not resting_only)
        hold = None if quote.trusted else faults['USDT'].cash_hold
        # Do not clear the clock failure. Pending requests and transports
        # still require a newer frame, even with independent cash cover.
        delayed = (failure == 'frame_not_newer' and (settled_buys or handoff is not None)
                   and buy_notional > 0 and delayed_usdt_mark(connector, faults, handoff=handoff))
        check_buy_cover = failure is None or delayed
        free = None
        if quote.trusted:
            if inventory_time is not None:
                quote.shared(inventory_time, tolerance=1)
                _amount(quote.engine_total)
            available = quote.spendable(spot=True)
            if buy_notional > available and not resting_only:
                raise SpotRetentionDenied('quote_reservation')
            if resting_only or base_overlap is not None or (scoped_buy_ack and not base_exact and sells_funded):
                # A disputed base or a scoped BUY with a base residual
                # requires independent USDT cover including the fee reserve.
                free = min(available, _amount(quote.available_equity))
        elif check_buy_cover and hold is not None:
            # Every signed and private view must independently cover the full
            # committed ladder again, including fees, even between controller ticks.
            free = quote._retention_floor(hold)
        overlap = faults['USDT'].signed_overlap if 'USDT' in faults else None
        delayed_fill = delayed and handoff is not None
        private_fill = delayed_fill or (failure is None and pending_spot_fill(connector, faults, handoff))
        pending_fill = private_fill or overlap is not None and bool(overlap.fill_checks)
        acknowledged_fill = (delayed_fill or (private_fill and handoff.base_credit > 0)
                             or (pending_fill and overlap is not None and overlap.latest_tie is not None))
        if acknowledged_fill:
            resting_basis = 'fill'
        require_peer_ack = acknowledged_fill or base_overlap is not None or overlap is not None and overlap.require_peer_ack
        if base_overlap is not None:
            # A disputed base is never spendable. Only existing, individually
            # acknowledged peers can rely on both full debit floors.
            if pending_fill or handoff:
                raise SpotRetentionDenied('fill_cover_unverified')
            if free is None or (quote.trusted and quote.signed_through_ms is None):
                raise SpotRetentionDenied('quote_cover_unverified')
            sells_funded = free_base_covers_sells
        elif pending_fill or require_peer_ack:
            # Even a fill verified during this read needs independent base
            # cover. Never count proceeds from an outstanding handoff.
            if not self.trusted or self.signed_through_ms is None:
                raise SpotRetentionDenied('base_not_signed')
            if not sell_costs_known:
                raise SpotRetentionDenied('sell_cost_unverified')
            # A local proposal has a calculated debit, not a frozen venue
            # balance. Only independently acknowledged peers can bridge it.
            require_peer_ack |= unsubmitted_sell
            if free is None:
                raise SpotRetentionDenied('quote_cover_unverified')
            base_hold = self._signed_cash_hold()
            if base_hold is None:
                raise SpotRetentionDenied('base_cash_split_unverified')
            # A positive residual is neither a freeze nor free cash. During
            # a proved USDT dispute use only the signed base floor, net of
            # the pending credit, and require an ACK for each resting peer.
            if not base_hold.exact:
                if pending_fill or handoff:
                    if not pending_fill:
                        raise SpotRetentionDenied('fill_cover_unverified')
                    headroom = self._fill_inventory_headroom(connector, headroom, base_hold, overlap, handoff)
                    require_peer_ack = True
                    resting_basis = 'fill'
                elif not overlap or not overlap.delayed_mark:
                    raise SpotRetentionDenied('base_cash_split_unverified')
            base_free = min(self.spendable(spot=True, require_cash=True), base_hold.free_floor)
            with localcontext() as context:
                context.traps[Inexact] = True
                sells_funded = (reserved_base <= base_free - (handoff.base_credit if pending_fill else 0)
                                and base_hold.covers_sells(connector, self.asset, reserved_base))
                if pending_fill:
                    free -= handoff.quote_credit
        funded = check_buy_cover and buys_covered(free, headroom)
        # A local task cannot dispatch during the dispute. covers_sells has
        # already deducted any sub-lot excess from every free-balance floor.
        # A pending venue ACK still needs the stronger evidence below.
        # Beyond the ordinary dispute deadline only individually acknowledged
        # resting peers with full fee-inclusive free cover may remain.
        require_peer_ack |= resting_only
        can_wait = failure is None and sells_funded and not pending_fill and not require_peer_ack
        exact = can_wait and base_exact and (quote.trusted or (hold is not None and hold.exact))
        # A USDT residual alone need not revoke a sent cash SELL. Require
        # the same signed base row and enough free base to cover every
        # outstanding debit again without counting frozen funds.
        independent_sell_cover = (
            can_wait and self.trusted and hold is not None and sell_costs_known and reserved_base > 0
            and self.venue_ms is not None and self.snapshot.confirmed_times.get(self.asset) == self.venue_ms
            and self.snapshot.spot_cash_gaps.get(self.asset) == 0
            and reserved_base <= min(self.spendable(spot=True, require_cash=True), _amount(self.available_equity)))
        # Only the exact scoped transport may wait for its existing ACK.
        # The free floor excludes frozen cash and discounts every sub-lot
        # excess before comparing against the entire fee-inclusive ladder.
        transport_sell_cover = can_wait and free_base_covers_sells and reserved_base > 0
        now_ns = time.monotonic_ns()
        independent_sells = False
        if settled_sells and independent_sell_cover:
            dispute = faults['USDT']
            independent_sells = dispute.protects_resting_sells(
                connector, self.snapshot, _amount(quote.available_cash), _amount(quote.available_equity))
        # On a mixed ladder keep the shorter wakeup until the BUY fence
        # expires. Only the already acknowledged cash SELLs may bridge it.
        # Every BUY stays fully reserved until its terminal proof arrives.
        if independent_sells and buy_notional:
            if now_ns < dispute.retention_deadline_ns:
                independent_sells = False
            else:
                funded = False
        deadlines = [
            balance._retention_deadline_ns(faults[balance.asset], now=now_ns, independent_sells=independent_sells,
                                           resting_deadline=resting_deadline)
            for balance in (self, quote) if balance.asset in faults
        ]
        if pending_fill:
            fill_deadline = handoff.first_ns + WALLET_RECHECK_WAIT_NS
            if now_ns >= fill_deadline:
                raise SpotRetentionDenied('fill_handoff_expired')
            deadlines.append(fill_deadline)
        return SpotRetentionProof(min(deadlines), can_wait_before_send=can_wait, exact_cash_holds=exact,
                                  independent_sell_cover=independent_sell_cover,
                                  transport_buy_cover=can_wait and funded,
                                  transport_sell_cover=transport_sell_cover,
                                  quote_disputed=not quote.trusted, committed_buys_funded=funded, sells_funded=sells_funded,
                                  require_peer_ack=require_peer_ack, resting_basis=resting_basis,
                                  buy_handoff_covered=pending_fill and handoff.base_credit > 0 and funded,
                                  sell_handoff_covered=pending_fill and handoff.quote_credit > 0 and sells_funded)

    def spendable(self, *, spot, require_cash=False, now=None, max_age=None):
        # The engine may further limit an asset. It may also expose margin
        # equity, which is never additional spending power for a cash order.
        limit = _amount(self.engine_limit)
        if self._engine_only() and max_age is None and not require_cash:
            return limit  # Simulation adapters without native wallet evidence.
        state = self.state(now, max_age)
        selected = self.shared(now, max_age)
        if state is BalanceState.VERIFIED_ZERO and not require_cash:
            return Decimal(0)
        if state is not BalanceState.VERIFIED or require_cash and not selected.present:
            raise ValueError('account_balance_unavailable')
        if not selected.present:
            return Decimal(0)
        if not spot:
            # The resolver can prove a newer peer even if our row lacks a
            # currency clock. Only peer margin can further restrict the engine.
            if selected is not self:
                limit = min(limit, _amount(selected.available_equity))
            return limit
        # Shared evidence can restrict the local engine, never extend credit.
        return min(limit, _amount(self.cash), _amount(self.available_cash),
                   _amount(selected.cash), _amount(selected.available_cash))

    def frozen_collateral(self):
        if (self.frozen_quote is None or len(self.frozen_quote) != 2
                or not self._engine_only() and self.state() is not BalanceState.VERIFIED):
            return None
        sample = self.selected_peer
        if sample is not None:
            if sample.compare(self) != 0 or sample.amounts != self.amounts:
                return None
            # Matching cash does not authenticate a replay's local frozen amount.
            if self.venue_ms is not None and self.snapshot and not self.signed_through_ms:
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
        sample = self.selected_peer
        if sample is not None and sample.compare(self) < 0 and sample.venue_ms <= ms:
            return False  # Local private replay. Never borrow the peer's read-start fence.
        snapshot = self.snapshot
        if (not _timestamp(self.observed_at) or self.observed_at < timestamp
                or self.venue_ms is None or self.venue_ms < ms):
            return False
        return self.venue_ms > ms or (
            snapshot is not None and type(received_ns) is int and 0 < received_ns < snapshot.read_started_ns
            and snapshot.confirmed_times.get(self.asset) == ms)

    @classmethod
    def signed_spot_batch_covers(cls, connector, snapshot, pair, checks):
        """Require both dated rows of this GET. No peer, earlier frame or omitted currency can substitute."""
        from hummingbot.core.data_type.common import TradeType

        if not checks:
            return False
        try:
            base, quote = pair.split('-')
            rows = [cls.capture(connector, asset) for asset in (base, quote)]
            if any(row.snapshot is not snapshot or not row.present or not row.venue_ms
                   or snapshot.confirmed_times.get(row.asset) != row.venue_ms for row in rows):
                return False
            for received_ns, scope in checks:
                if (type(received_ns) is not int or not 0 < received_ns < snapshot.read_started_ns
                        or not isinstance(scope, tuple) or len(scope) != 3 or scope[0] != pair
                        or scope[1] not in (TradeType.BUY, TradeType.SELL)
                        or not all(row.covers(scope[2], received_ns) for row in rows)):
                    return False
            return True
        except (ValueError, TypeError, ArithmeticError):
            return False

    @classmethod
    def spot_covers_fill(cls, connector, pair, side, fill_at, received_ns, now, max_age, *, connectors=None):
        return cls.spot_fill_wait(connector, pair, side, fill_at, received_ns, now, max_age, connectors=connectors) is None

    @classmethod
    def spot_fill_wait(cls, connector, pair, side, fill_at, received_ns, now, max_age, *, connectors=None):
        """Return the first unverified leg without exposing account amounts."""
        from hummingbot.core.data_type.common import TradeType

        base, quote = pair.split('-')
        for asset, spending_side, leg in ((base, TradeType.SELL, 'base'), (quote, TradeType.BUY, 'quote')):
            try:
                balance = cls.for_account(connector, asset, connectors, admission=False)
                balance.shared(now, max_age)
            except ValueError:
                return leg
            # Never substitute another adapter's read-start fence for our own.
            state = balance.state(now, max_age)
            if state is BalanceState.VERIFIED_ZERO and side == spending_side:
                snapshot = balance.snapshot
                ms = _venue_ms(fill_at)
                after_fill = ms == snapshot.venue_ms and 0 < received_ns < snapshot.read_started_ns
                if fill_at <= snapshot.observed_at and (ms < snapshot.venue_ms or after_fill):
                    continue
            if (state is not BalanceState.VERIFIED or not balance.covers(fill_at, received_ns)
                    or not isinstance(balance.cash, Decimal) or not balance.cash.is_finite() or balance.cash < 0):
                return leg
        return None

    @staticmethod
    def position_covers_fill(connector, pair, side, fill_at, received_ns, trade_id, now, max_age):
        keys = [key for key, position in connector.account_positions.items()
                if position.trading_pair == pair and position.position_side == side
                and connector.position_observations.get(key, {}).get('margin_mode') == 'cross']
        if len(keys) != 1:
            return False
        key = keys[0]
        stamp = connector.position_observations[key].get('observed_at')
        if not position_is_fresh(stamp, now, max_age) or stamp < fill_at:
            return False
        native_ms = connector.position_update_ms.get(key)
        fill_ms = _venue_ms(fill_at)
        if type(native_ms) is not int or native_ms < fill_ms:
            return False
        confirmation = connector.position_fill_confirmations.get(key)
        if isinstance(confirmation, PositionConfirmation) and confirmation.venue_ms != native_ms:
            return False
        if isinstance(confirmation, PositionConfirmation) and type(trade_id) is int and confirmation.trade_id is not None:
            return confirmation.trade_id >= trade_id
        return native_ms > fill_ms or (
            isinstance(confirmation, PositionConfirmation) and 0 < received_ns < confirmation.read_started_ns)


def inventory_cash(connector, assets, now, max_age=None, *, connectors=None):
    """Optional PMM skew may fall back to neutral, never mask a stale or invalid engine balance."""
    balances = []
    if max_age is None:
        max_age = _wallet_max_age()
    for asset in assets:
        balance = BalanceVerifier.for_account(connector, asset, connectors)
        _amount(balance.engine_total if balance.engine_total is not None else connector.get_balance(asset))
        if balance._engine_only() and balance.observed_at is None:
            balances.append(None)
        else:
            balances.append(balance.inventory_sample(connector, now, max_age, tolerance=1))
    if any(b is None for b in balances):
        return None
    try:
        return tuple(_amount(amount) for amount, _ in balances), min(stamp for _, stamp in balances)
    except ValueError:
        return None


def reporting_wallets(connectors, bindings):
    """Project the same currency decisions without querying engine balances or granting authority."""
    groups = {}
    for name in sorted(bindings):
        binding = bindings[name]
        identity = binding['account_id'], binding['environment']
        rows = getattr(connectors[name], 'account_balance_observations', None)
        if isinstance(rows, dict):
            groups.setdefault(identity, {})[name] = rows.keys()
    for (uid, environment), adapters in groups.items():
        # Stored accounts are keyed by UID and environment. Different sites
        # sharing that key must never overwrite one another as fresh cash.
        mismatch = False
        if len(adapters) > 1:
            try:
                shared_account_identity(bindings, active=adapters)
            except ValueError:
                mismatch = True
        balances = []
        for asset in sorted(set().union(*adapters.values())):
            evidence = [(name, BalanceVerifier.capture(connectors[name], asset)) for name in adapters]
            name, sample = evidence[0]
            peer = evidence[1][1] if len(evidence) > 1 else None
            decision = sample.resolve(peer)
            selected = decision.sample
            if selected is peer:
                name = evidence[1][0]
            if selected.observation_time is None:
                raise KeyError('observed_at')
            cash, free, equity, margin = selected.amounts
            balances.append(dict(currency=asset, connector=name, observed_at=selected.observation_time,
                                 source=selected.source, present_in_latest_snapshot=not (decision.conflict or mismatch),
                                 cash_balance=cash, available_cash=free, equity=equity, available_equity=margin))
        if balances:
            yield uid, environment or 'unknown', adapters.keys(), balances


def reporting_equities(connectors, bindings):
    """Publish the newest account tick, retaining both sources on a tie."""
    def identity(row):
        return row.get('account_id'), row.get('environment'), row.get('site')

    latest = {}
    rows = []
    for name in sorted(bindings):
        connector = connectors[name]
        gap = getattr(connector, 'account_equity_gap', None)
        row = getattr(connector, 'account_equity_conflict', None)
        if not isinstance(row, dict):
            row = getattr(connector, 'account_equity_observation', None)
        # A dated gap supersedes older and clockless totals but still
        # allows a peer to provide a valid total for that exact tick.
        for sample in (row, gap):
            if isinstance(sample, dict) and type(sample.get('venue_ms')) is int:
                key = identity(sample)
                latest[key] = max(latest.get(key, 0), sample['venue_ms'])
        if isinstance(row, dict):
            rows.append((name, row))
    for name, row in rows:
        # Preserve explicit conflicts so the dashboard can explain the block.
        tick = latest.get(identity(row))
        if row.get('conflict') or not tick or row.get('venue_ms') == tick:
            yield dict(row, connector=name)
