"""Eligibility is independent of readiness, elapsed coverage and quote turnover."""
import json
import random

import pytest

from hummingbot.core.mm_liquidity import LiquidityObserver, rolling_coverage


def sample(observer, at, *, restriction=None, valid=True, quotes=True, pending=False, generation=0, sell_only=False):
    reasons = {'BUY': [restriction] if restriction else ['active_executor'], 'SELL': []}
    market = dict(valid=valid, eligible=True, slo_scope_valid=True, session_admitted=True, two_sided=quotes, connector='okx', pair='BTC-USDT',
                  bid_ids=['bid'] if quotes else [], ask_ids=['ask'] if quotes or sell_only else [],
                  proposal=dict(observed_at=at, reasons=reasons, proposed={'BUY': 1, 'SELL': 1}),
                  pending_orders={'BUY': {'submission_pending': int(pending)}, 'SELL': {}},
                  working_orders=[], best_bid=None, best_ask=None, bid_notional=None, ask_notional=None,
                  spread_bps=None)
    return observer.observe(dict(session_id='session', generation=generation, profile_id='profile',
                                 started_at=1000, status='running'), {'spot': market},
                            now=at, monotonic_now=at, owner_generation=1)


def test_restriction_does_not_turn_elapsed_coverage_into_the_eligible_slo():
    observer = LiquidityObserver()
    for at in range(1000, 2801):
        frame = sample(observer, at, restriction='inventory_limit' if at <= 1900 else None, quotes=at > 1900)
    value = rolling_coverage(frame, 'spot', now=2800)
    # The state change itself is unknown; neither endpoint owns the whole interval.
    assert value['eligible_seconds'] == 899
    assert value['restricted_seconds'] == 900
    assert value['eligibility_unknown_seconds'] == 1
    assert value['conditional_eligible_fraction'] == 1
    assert value['conservative_eligible_fraction'] == pytest.approx(899 / 900)
    assert value['rolling_30m_fraction'] == pytest.approx(899 / 1800)
    assert value['restriction_seconds']['inventory'] == 900


def test_verified_restricted_and_eligible_buckets_keep_distinct_denominators():
    # Independently specified, fully proved one-second intervals. The observer
    # transition test above separately verifies its uncertain boundary is lost
    # to unknown, rather than optimistically inventing this complete evidence.
    buckets = {}
    for second in range(1000, 2800):
        eligible = int(second >= 1900)
        buckets[str(second)] = [second, second + 1, 1, eligible, eligible, eligible,
                                0, 1 - eligible, 0, 0, 0]
    frame = dict(started_at=1000, _coverage_buckets={"spot": buckets})
    value = rolling_coverage(frame, "spot", now=2800)
    assert value["eligible_seconds"] == value["restricted_seconds"] == 900
    assert value["two_sided_eligible_seconds"] == 900
    assert value["eligibility_unknown_seconds"] == 0
    assert value["rolling_30m_fraction"] == .5
    assert value["conditional_eligible_fraction"] == value["conservative_eligible_fraction"] == 1
    assert value["measurement_ready"] is True


def test_missing_evidence_never_becomes_successful_eligible_time():
    observer = LiquidityObserver()
    for at in range(1000, 2801):
        frame = sample(observer, at, valid=at <= 1900)
    value = rolling_coverage(frame, 'spot', now=2800)
    assert value['eligible_seconds'] == 900
    assert value['eligibility_unknown_seconds'] == 900
    assert value['conditional_eligible_fraction'] == 1
    assert value['conservative_eligible_fraction'] == .5
    assert value['measurement_ready'] is True


@pytest.mark.parametrize('reason', [None, 'wallet_requote_wait', 'cancel_capacity_wait'])
def test_pending_ack_is_missing_eligible_quotes_rather_than_a_guard_exception(reason):
    observer = LiquidityObserver()
    sample(observer, 1000, restriction=reason, quotes=False, pending=True)
    frame = sample(observer, 1002, restriction=reason, quotes=False, pending=True)
    value = rolling_coverage(frame, 'spot', now=1002)
    assert value['eligible_seconds'] == 2
    assert value['two_sided_eligible_seconds'] == 0
    assert value['restricted_seconds'] == 0
    assert value['conditional_eligible_fraction'] == 0
    assert value['measurement_ready'] is False


@pytest.mark.parametrize('reason,policy,unknown', [
    ('spot_outflow_limit', 2, 0),
    ('spot_outflow_reconciling', 0, 2),
    ('spot_outflow_projection_catching_up', 0, 2),
    ('spot_outflow_blocked', 0, 2),
])
def test_only_proven_outflow_limit_is_excluded_from_coverage(reason, policy, unknown):
    observer = LiquidityObserver()
    sample(observer, 1000, restriction=reason, quotes=False)
    frame = sample(observer, 1002, restriction=reason, quotes=False)
    value = rolling_coverage(frame, 'spot', now=1002)
    assert value['restriction_seconds']['policy'] == policy
    assert value['eligibility_unknown_seconds'] == unknown


def test_legacy_history_does_not_prove_eligibility_from_readiness_counters():
    frame = dict(started_at=1000, _coverage_history={'spot': [dict(start=1000, end=2800, two_sided=True)]})
    value = rolling_coverage(frame, 'spot', now=2800)
    assert value['rolling_30m_fraction'] == 1
    assert value['eligible_seconds'] == 0
    assert value['eligibility_unknown_seconds'] == 1800
    assert value['conditional_eligible_fraction'] is None
    assert value['measurement_ready'] is False


@pytest.mark.parametrize('reason,group', [('inventory_limit', 'inventory'),
                                          ('insufficient_quote_balance', 'balance'),
                                          ('bootstrap_band', 'bootstrap'),
                                          ('reference_deviation', 'guard')])
def test_fresh_restrictions_are_bounded_and_do_not_excuse_unknown_data(reason, group):
    observer = LiquidityObserver()
    sample(observer, 1000, restriction=reason, quotes=False)
    frame = sample(observer, 1002, restriction=reason, quotes=False)
    value = rolling_coverage(frame, 'spot', now=1002)
    assert value['restricted_seconds'] == 2
    assert value['restriction_seconds'][group] == 2
    assert value['conditional_eligible_fraction'] is None


def test_readiness_and_old_or_unproven_proposals_are_not_funding_evidence():
    from hummingbot.core.overview_coverage import eligibility

    observer = LiquidityObserver()
    sample(observer, 1000, quotes=False)
    observation = observer.previous['spot']
    assert eligibility(observation, now=1000, running=True) == 'eligible'
    observation['slo_scope_valid'] = False
    assert eligibility(observation, now=1000, running=True) == 'unknown'
    observation['slo_scope_valid'] = True
    observation['session_admitted'] = False
    assert eligibility(observation, now=1000, running=True) == 'unknown'
    observation['proposal']['reasons']['BUY'] = ['bootstrap_band']
    assert eligibility(observation, now=1000, running=True) == 'bootstrap'
    observation['proposal']['reasons']['BUY'] = ['active_executor']
    observation['session_admitted'] = True
    assert eligibility(observation, now=1006, running=True) == 'unknown'
    assert eligibility(observation, now=999, running=True) == 'unknown'
    observation['proposal']['proposed'] = {'BUY': 0, 'SELL': 0}
    assert eligibility(observation, now=1000, running=True) == 'unknown'
    observation['proposal']['reasons']['BUY'] = ['inventory_limit', 'account_balance_unavailable']
    assert eligibility(observation, now=1000, running=True) == 'unknown'


@pytest.mark.parametrize('side', ['BUY', 'SELL'])
def test_spot_skew_size_reason_alone_does_not_exclude_a_missing_side_from_the_slo(side):
    from hummingbot.core.overview_coverage import eligibility

    observer = LiquidityObserver()
    sample(observer, 1000, quotes=False)
    observation = observer.previous['spot']
    observation['proposal']['proposed'][side] = 0
    observation['proposal']['reasons'][side] = [f'inventory_skew_{side.lower()}_below_minimum']
    assert eligibility(observation, now=1000, running=True) == 'unknown'
    observation['proposal']['proposed'][side] = 1
    assert eligibility(observation, now=1000, running=True) == 'eligible'
    observation['proposal']['reasons'][side] = [f'inventory_skew_{side.lower()}_suppressed']
    assert eligibility(observation, now=1000, running=True) == 'inventory'
    observation['proposal']['reasons'][side].append('order_size_rejected')
    assert eligibility(observation, now=1000, running=True) == 'unknown'


def test_full_window_high_frequency_churn_preserves_counts_with_bounded_checkpoints():
    """A hand-built interval oracle does not reuse projection/classifier helpers."""
    generator = random.Random(82)
    observer = LiquidityObserver()
    previous = None
    intervals = []
    for step in range(3603):
        at = 1000 + step / 2
        state = generator.choice(['eligible', 'inventory', 'unknown'])
        frame = sample(observer, at, restriction='inventory_limit' if state == 'inventory' else None,
                       valid=state != 'unknown')
        if previous is not None:
            old_time, old_state = previous
            if state != 'unknown' and old_state != 'unknown':
                intervals.append((old_time, at, state if state == old_state else 'unknown'))
        previous = (at, state)
    end = at
    # Fractional rolling-edge buckets are intentionally unknown, not proportionally guessed.
    start = end - 1800
    known_start = int(start) + (start != int(start))
    expected = {'eligible': 0., 'inventory': 0., 'unknown': 0.}
    observed = 0.
    for first, last, state in intervals:
        overlap = max(0., min(last, end) - max(first, known_start))
        observed += overlap
        expected[state] += overlap
    value = rolling_coverage(frame, 'spot', now=end)
    assert value['full_window'] is True
    assert value['observed_seconds'] == pytest.approx(observed)
    assert value['eligible_seconds'] == pytest.approx(expected['eligible'])
    assert value['restricted_seconds'] == pytest.approx(expected['inventory'])
    assert value['eligibility_unknown_seconds'] == pytest.approx(1800 - expected['eligible'] - expected['inventory'])
    assert sum(row['eligible_seconds'] for row in value['per_minute']) == pytest.approx(value['eligible_seconds'])
    assert len(frame['_coverage_buckets']['spot']) <= 1801
    assert len(json.dumps(frame)) < 512 * 1024


def test_noncanonical_bucket_keys_cannot_credit_the_same_second_twice():
    row = [1000, 1001, 1, 1, 1, 1, 0, 0, 0, 0, 0]
    frame = dict(started_at=1000, _coverage_buckets={'spot': {'1000': row, '01000': row}})
    value = rolling_coverage(frame, 'spot', now=2800)
    assert value['observed_seconds'] == 0
    assert value['eligible_seconds'] == 0
    assert value['eligibility_unknown_seconds'] == 1800


def test_occupied_tick_needs_independent_funding_and_does_not_hide_missing_evidence():
    from hummingbot.core.overview_coverage import eligibility

    observer = LiquidityObserver()
    sample(observer, 1000, quotes=False)
    observation = observer.previous['spot']
    reasons = observation['proposal']['reasons']
    reasons['SELL'] = ['level_price_occupied']
    assert eligibility(observation, now=1000, running=True) == 'eligible'
    observation['proposal']['proposed']['SELL'] = 0
    assert eligibility(observation, now=1000, running=True) == 'unknown'
    reasons['BUY'] = ['spot_outflow_limit']
    assert eligibility(observation, now=1000, running=True) == 'policy'
    reasons['SELL'].append('account_balance_unavailable')
    assert eligibility(observation, now=1000, running=True) == 'unknown'


def test_unverified_intervals_report_bounded_causes_without_credit_or_raw_codes(caplog):
    import logging

    observer = LiquidityObserver()
    with caplog.at_level(logging.INFO, logger='hummingbot.core.mm_liquidity'):
        for i in range(61):
            reason = ('account_balance_unavailable' if i < 10 else 'private-input' if i < 20
                      else 'spot_outflow_limit' if i < 30 else None)
            frame = sample(observer, 1000 + i, restriction=reason)
    records = [r for r in caplog.records if getattr(r, 'event', None) == 'mm_eligibility_unknown']
    record, = records
    assert record.scope == 'spot'
    assert record.elapsed_ms == 21000
    assert 'account_balance_unavailable' in record.message and 'transition' in record.message
    assert 'private-input' not in record.message
    assert rolling_coverage(frame, 'spot', now=1060)['eligibility_unknown_seconds'] == 21


def test_sustained_unknown_eligibility_visible_at_warning_with_bounded_transition_detail(caplog):
    import logging

    observer = LiquidityObserver()
    with caplog.at_level(logging.WARNING, logger='hummingbot.core.mm_liquidity'):
        for i in range(121):
            reason = 'account_balance_unavailable' if i % 2 and i < 60 or i == 91 else None
            frame = sample(observer, 1000 + i, restriction=reason)
    record, brief = [r for r in caplog.records if getattr(r, 'event', None) == 'mm_eligibility_unknown']
    assert brief.elapsed_ms == 2000 and brief.reason_code == 'transition_account_balance_unavailable'
    assert record.elapsed_ms == 60000
    assert 'transition_account_balance_unavailable' in record.message
    assert rolling_coverage(frame, 'spot', now=1120)['eligibility_unknown_seconds'] == 62


@pytest.mark.parametrize('reason,expected', [
    (None, 2), ('inventory_limit', 0), ('entry_fill_pending', 0), ('account_balance_unavailable', 0),
])
def test_session_and_rolling_eligibility_use_identical_evidence(reason, expected):
    observer = LiquidityObserver()
    sample(observer, 1000, restriction=reason)
    frame = sample(observer, 1002, restriction=reason)
    market = frame['markets']['spot']
    assert market['observed_seconds'] == market['two_sided_seconds'] == 2
    assert market['eligible_seconds'] == rolling_coverage(frame, 'spot', now=1002)['eligible_seconds'] == expected


def test_running_transition_and_clock_drift_credit_only_common_eligible_time():
    observer = LiquidityObserver()
    session = dict(session_id='session', generation=0, profile_id='profile', started_at=1000)
    for at, mono, status in [(1000, 0, 'starting'), (1001, 1, 'running'), (1002, 2.5, 'running')]:
        market = dict(valid=True, eligible=True, slo_scope_valid=True, session_admitted=True, two_sided=True,
                      bid_ids=['bid'], ask_ids=['ask'], proposal=dict(observed_at=at, reasons={'BUY': [], 'SELL': []}))
        frame = observer.observe(dict(session, status=status), {'spot': market}, now=at, monotonic_now=mono, owner_generation=1)
    assert rolling_coverage(frame, 'spot', now=1002)['eligible_seconds'] == frame['markets']['spot']['eligible_seconds'] == 1


@pytest.mark.parametrize('ids,proposed,pending', [
    ('bad', 0, {}), ([], True, {}), ([], 0, {'submission_pending': True}), ([''], 0, {}), ([], 0, 'bad'),
])
def test_invalid_funding_evidence_cannot_prove_eligibility(ids, proposed, pending):
    from hummingbot.core.overview_coverage import eligibility

    market = dict(valid=True, eligible=True, slo_scope_valid=True, session_admitted=True,
                  bid_ids=ids, ask_ids=['ask'], pending_orders={'BUY': pending},
                  proposal=dict(observed_at=1000, reasons={'BUY': [], 'SELL': []}, proposed={'BUY': proposed}))
    assert eligibility(market, now=1000, running=True) == 'unknown'


def test_brief_unknown_and_sampling_gap_are_visible_without_changing_coverage(caplog):
    observer = LiquidityObserver()
    for tick in range(61):
        if 10 < tick < 17:
            continue
        frame = sample(observer, 1000 + tick, restriction='spot_outflow_reconciling' if tick == 30 else None)
    record, = [r for r in caplog.records if getattr(r, 'event', None) == 'mm_eligibility_unknown']
    assert "'transition_spot_outflow_reconciling': 2.0" in record.getMessage()
    assert "'sampling_gap': 7.0" in record.getMessage()
    assert record.elapsed_ms == 9000
    assert rolling_coverage(frame, 'spot', now=1060)['eligibility_unknown_seconds'] == 9


def test_brief_unknown_flushes_once_when_session_stops(caplog):
    observer = LiquidityObserver()
    sample(observer, 1000)
    sample(observer, 1000.25, restriction='account_balance_unavailable')
    sample(observer, 1000.5)
    for now in (1001, 1002):
        observer.observe(dict(session_id='session', generation=0, profile_id='profile', started_at=1000, status='stopped'),
                         observer.previous, now=now, monotonic_now=now, owner_generation=1)
    record, = [r for r in caplog.records if getattr(r, 'event', None) == 'mm_eligibility_unknown']
    assert record.elapsed_ms == 500 and record.reason_code == 'transition_account_balance_unavailable'


def test_depth_restriction_with_working_orders_and_loss_of_last_bid_cross_minute(caplog):
    import logging

    observer = LiquidityObserver()
    with caplog.at_level(logging.INFO, logger='hummingbot.core.mm_liquidity'):
        for i in range(61):
            sample(observer, 1000 + i, restriction='spot_outflow_limit')
        for i in range(61, 121):
            sample(observer, 1000 + i, quotes=False, sell_only=True,
                   restriction='account_balance_unavailable' if i >= 70 else 'spot_outflow_limit')
    first, second = [r for r in caplog.records if getattr(r, 'event', None) == 'mm_working_depth']
    assert first.two_sided_ms == first.restricted_two_sided_ms == first.buy_add_blocked_ms == 60000
    assert first.buy_missing_ms == first.eligibility_unknown_ms == 0
    assert second.buy_missing_ms == 59000 and second.eligibility_unknown_ms == 51000
    assert second.two_sided_ms == 0


@pytest.mark.parametrize('side', ['BUY', 'SELL'])
def test_inventory_minimum_requires_verified_whole_side_shortfall(side):
    from hummingbot.core.overview_coverage import eligibility_evidence

    observer = LiquidityObserver()
    sample(observer, 1000, quotes=False)
    obs = observer.previous['spot']
    proposal = obs['proposal']
    other = 'SELL' if side == 'BUY' else 'BUY'
    proposal['proposed'][side] = 0
    code = f'inventory_skew_{side.lower()}_below_minimum'
    proposal['reasons'][side] = [code]
    sizing = dict(budget_quote='0.35004', minimum_quote='0.9344', price='46720', minimum_base='0.00002')
    proposal['skew_sizing'] = {side: sizing}
    pending = obs['pending_orders'][side] = dict(submission_pending=0, cancel_confirmation=0)

    def check(now=1000):
        return eligibility_evidence(obs, now=now, running=True)

    assert check() == ('inventory', None)
    assert check(1006) == ('unknown', 'proposal_stale')
    for budget in ('0.9344', '1', '-1', 'NaN', 'Infinity', None, True):
        sizing['budget_quote'] = budget
        assert check()[0] == 'unknown'
    sizing['budget_quote'] = '0.35004'
    sizing['price'] = '46721'
    assert check()[0] == 'unknown'
    sizing['price'] = '46720'
    obs['pending_orders'][side] = {}
    assert check()[0] == 'unknown'
    obs['pending_orders'][side] = pending
    for field in pending:
        pending[field] = 1
        assert check()[0] == 'eligible'
        pending[field] = 0
    ids = obs['bid_ids' if side == 'BUY' else 'ask_ids']
    ids.append('live')
    assert check()[0] == 'eligible'
    ids.clear()
    proposal['proposed'][side] = 1
    assert check()[0] == 'eligible'
    proposal['proposed'][side] = 0
    for conflict in ('active_executor', 'account_balance_unavailable', 'order_size_rejected'):
        proposal['reasons'][side] = [code, conflict]
        assert check()[0] == 'unknown'
    proposal['reasons'][side] = [code]
    proposal['proposed'][other] = 0
    assert check() == ('unknown', f'{other.lower()}_evidence_missing')


@pytest.mark.parametrize('side', ['BUY', 'SELL'])
def test_skew_restricted_seconds_exclude_only_proved_intervals_and_never_create_quotes(side):
    observer = LiquidityObserver()
    session = dict(session_id='session', generation=0, profile_id='profile', started_at=1000, status='running')
    for at in (1000, 1002, 1004):
        pending = {side: dict(submission_pending=0, cancel_confirmation=0)}
        reasons = {'BUY': [], 'SELL': []}
        reasons[side] = [f'inventory_skew_{side.lower()}_below_minimum']
        sizing = dict(budget_quote='0.35', minimum_quote='0.9344', minimum_base='0.00002', price='46720')
        proposal = dict(observed_at=at, reasons=reasons, proposed={'BUY': 0, 'SELL': 0},
                        skew_sizing={side: sizing} if at != 1004 else {})
        market = dict(valid=True, eligible=True, slo_scope_valid=True, session_admitted=True, two_sided=False,
                      connector='okx', pair='BTC-USDT', bid_ids=[] if side == 'BUY' else ['bid'],
                      ask_ids=[] if side == 'SELL' else ['ask'], proposal=proposal, pending_orders=pending)
        frame = observer.observe(session, {'spot': market}, now=at, monotonic_now=at, owner_generation=1)
    result = rolling_coverage(frame, 'spot', now=1004)
    assert result['restriction_seconds']['inventory'] == 2
    assert result['eligibility_unknown_seconds'] == 2
    assert result['eligible_seconds'] == result['two_sided_eligible_seconds'] == 0
    assert result['conditional_eligible_fraction'] is None
    assert frame['markets']['spot']['two_sided_seconds'] == 0
