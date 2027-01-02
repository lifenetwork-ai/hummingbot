"""Bounded second buckets for reporting only; no order admission calls."""
import math
from itertools import islice

from hummingbot.core.mm_quote_activity import skew_sizing
from hummingbot.core.mm_readiness import PENDING_QUOTE_REASONS

WINDOW = 1800
GROUPS = ('balance', 'inventory', 'bootstrap', 'guard', 'policy')
RESTRICTIONS = {
    'insufficient_quote_balance': 'balance', 'insufficient_base_balance': 'balance',
    'reduction_fee_balance_unavailable': 'balance', 'inventory_limit': 'inventory',
    'inventory_skew_buy_suppressed': 'inventory', 'inventory_skew_sell_suppressed': 'inventory',
    'spot_outflow_limit': 'policy', 'volatility_paused': 'guard',
    'reference_deviation': 'guard', 'reference_out_of_bounds': 'guard',
    'quote_out_of_bounds': 'guard', 'sideways_breakout': 'guard',
    'guard_recovering': 'guard', 'exchange_price_limit': 'guard',
    'spread_policy_rejected': 'guard', 'quote_price_rejected': 'guard',
    'reduction_price_not_profitable': 'guard', 'reduction_price_rejected': 'guard',
    'bootstrap_not_started': 'bootstrap', 'bootstrap_expired': 'bootstrap',
    'bootstrap_band': 'bootstrap', 'bootstrap_range': 'bootstrap',
    'bootstrap_quote_crossing': 'bootstrap',
}
NORMAL_WAITS = PENDING_QUOTE_REASONS | {
    'allocation_limit', 'reduction_reserved', 'level_price_occupied',
    'inventory_skew_buy_below_minimum', 'inventory_skew_sell_below_minimum',
}

# Only bounded local codes may enter the per-minute diagnostic.
_UNVERIFIED_REASONS = ('entry_fill_pending', 'account_balance_unavailable', 'spot_outflow_reconciling', 'spot_outflow_projection_catching_up',
                       'spot_outflow_unavailable', 'uncertain_order_risk_paused', 'market_data_unavailable',
                       'session_not_admitted', 'order_size_rejected')


def _valid_row(row):
    if (len(row) != 6 + len(GROUPS)
            or any(type(value) not in (int, float) or not math.isfinite(value) for value in row)):
        return False
    first, last, observed, two, eligible, eligible_two, *restricted = row
    return (first < last <= math.floor(first) + 1 and min(row[2:]) >= 0
            and observed <= last - first + 1e-7 and two <= observed + 1e-7
            and eligible_two <= min(two, eligible) + 1e-7
            and eligible + sum(restricted) <= observed + 1e-7)


class CoverageBucket(tuple):
    """Immutable numeric row built from a sample or a validated checkpoint."""

    __slots__ = ()

    def __new__(cls, values):
        row = super().__new__(cls, values)
        if not _valid_row(row):
            raise ValueError('invalid_coverage_bucket')
        return row


def skew_restricts_side(observation, side):
    """A single undersized level does not prove the whole side is below minimum."""
    proposal = observation['proposal']
    if (observation.get('connector') != 'okx'
            or proposal['reasons'][side] != [f'inventory_skew_{side.lower()}_below_minimum']):
        return False
    counts = proposal.get('proposed')
    proposed = counts.get(side) if isinstance(counts, dict) else None
    pending_orders = observation.get('pending_orders')
    pending = pending_orders.get(side) if isinstance(pending_orders, dict) else None
    working = observation.get('bid_ids' if side == 'BUY' else 'ask_ids')
    if not isinstance(working, (list, tuple)) or working or not isinstance(pending, dict):
        return False
    evidence = (proposed, pending.get('submission_pending'), pending.get('cancel_confirmation'))
    if any(type(count) is not int or count != 0 for count in evidence):
        return False
    sizing = skew_sizing(proposal, side)
    return sizing is not None and 0 < sizing['budget_quote'] < sizing['minimum_quote']


def eligibility(observation, *, now, running):
    return eligibility_evidence(observation, now=now, running=running)[0]


def eligibility_evidence(observation, *, now, running):
    """Return the coverage state and a safe reason if the evidence is incomplete."""
    if running is not True or observation.get('valid') is not True or observation.get('slo_scope_valid') is not True:
        return 'unknown', 'scope_unavailable'
    proposal = observation.get('proposal')
    if not isinstance(proposal, dict):
        return 'unknown', 'proposal_missing'
    stamp = proposal.get('observed_at')
    if type(stamp) not in (int, float) or not math.isfinite(stamp) or not 0 <= now - stamp <= 5:
        return 'unknown', 'proposal_stale'
    reasons = proposal.get('reasons')
    if not isinstance(reasons, dict):
        return 'unknown', 'reasons_invalid'
    codes = set()
    for side in ('BUY', 'SELL'):
        raw = reasons.get(side)
        if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
            return 'unknown', 'reasons_invalid'
        codes.update(raw)
    readiness = str(observation.get('reason_code') or '').split(':', 1)[0]
    if readiness:
        codes.add(readiness)
    # Missing valuation/private/balance evidence must not be excused by a guard.
    if codes - RESTRICTIONS.keys() - NORMAL_WAITS:
        return 'unknown', next((reason for reason in _UNVERIFIED_REASONS if reason in codes), 'other_wait')
    for group in GROUPS:
        if any(RESTRICTIONS.get(code) == group for code in codes):
            return group, None
    if observation.get('eligible') is not True or observation.get('session_admitted') is not True:
        return 'unknown', 'not_admitted'
    counts = proposal.get('proposed')
    pending_orders = observation.get('pending_orders')
    restricted = False
    for side, ids in (('BUY', 'bid_ids'), ('SELL', 'ask_ids')):
        pending = pending_orders.get(side) if isinstance(pending_orders, dict) else None
        proposed = counts.get(side) if isinstance(counts, dict) else None
        working = observation.get(ids)
        funded = (isinstance(working, (list, tuple)) and any(isinstance(item, str) and item for item in working)
                  or type(proposed) is int and proposed > 0
                  or isinstance(pending, dict) and any(
                      type(pending.get(key)) is int and pending[key] > 0 for key in ('submission_pending', 'cancel_confirmation')))
        if not funded:
            if not skew_restricts_side(observation, side):
                return 'unknown', 'buy_evidence_missing' if side == 'BUY' else 'sell_evidence_missing'
            restricted = True
    return ('inventory' if restricted else 'eligible'), None


def add_interval(buckets, *, start, end, state, two_sided):
    """At most 1,801 buckets independent of sample frequency/state churn.

    Layout: first/last time, observed, two-sided, eligible, eligible two-sided,
    then restriction seconds in GROUPS order. Partial rolling-edge buckets are
    left unknown, because fractional distribution cannot be reconstructed.
    """
    while start < end:
        second = math.floor(start)
        stop = min(end, second + 1)
        duration = stop - start
        key = str(second)
        previous = buckets.get(key)
        row = list(previous) if previous is not None else [start, stop, 0., 0., 0., 0.] + [0.] * len(GROUPS)
        row[1] = max(row[1], stop)
        row[2] += duration
        if two_sided:
            row[3] += duration
        if state == 'eligible':
            row[4] += duration
            if two_sided:
                row[5] += duration
        elif state in GROUPS:
            row[6 + GROUPS.index(state)] += duration
        buckets[key] = CoverageBucket(row)
        start = stop


def project_buckets(buckets, *, start, end):
    """Validate private checkpoints and aggregate once, rather than once per minute."""
    if not isinstance(buckets, dict) or len(buckets) > WINDOW + 1:
        return None
    grouped = {}
    for key, row in buckets.items():
        # Only an immutable local row has already passed the numeric checks.
        # The containing map is mutable, so its key always needs verification.
        if type(row) is not CoverageBucket and (not isinstance(row, list) or not _valid_row(row)):
            return None
        second = math.floor(row[0])
        if not isinstance(key, str) or str(second) != key:
            return None
        if row[0] < start or row[1] > end:
            continue
        minute = second // 60 * 60
        target = grouped.get(minute)
        if target is None:
            target = grouped[minute] = []
        target.append(row)
    # Sum at most 60 rows per minute in C. Keep the first two timestamp
    # columns out of the aggregates and preserve the empty-window shape.
    minutes = {minute: [math.fsum(column) for column in islice(zip(*rows), 2, None)]
               for minute, rows in grouped.items()}
    totals = [math.fsum(column) for column in zip(*minutes.values())] if minutes else [0.] * (4 + len(GROUPS))
    return totals, minutes


def eligibility_fields(values, duration, *, full_window):
    observed, two, eligible, eligible_two, *groups = values
    restricted = sum(groups)
    unknown = max(0., duration - eligible - restricted)
    denominator = eligible + unknown
    return dict(eligible_seconds=eligible, two_sided_eligible_seconds=eligible_two,
                restricted_seconds=restricted, restriction_seconds=dict(zip(GROUPS, groups)),
                eligibility_unknown_seconds=unknown,
                conditional_eligible_fraction=min(1., eligible_two / eligible) if eligible > 0 else None,
                conservative_eligible_fraction=min(1., eligible_two / denominator) if eligible > 0 and denominator > 0 else None,
                measurement_ready=full_window and eligible > 0,
                measurement_reason=None if full_window and eligible > 0 else 'partial_window' if not full_window else 'no_eligible_time')
