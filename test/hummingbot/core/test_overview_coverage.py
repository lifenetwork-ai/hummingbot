import pytest

from hummingbot.core.mm_liquidity import LiquidityObserver, copy_liquidity_checkpoint, rolling_coverage


def observer_sample(observer, *, at, mono, owner=1, generation=0, valid=True, quotes=True, quote_id='quote'):
    session = dict(session_id='session', generation=generation, profile_id='profile', started_at=1000, status='running')
    market = dict(valid=valid, eligible=True, two_sided=quotes,
                  bid_ids=[f'bid-{quote_id}'] if quotes else [], ask_ids=[f'ask-{quote_id}'] if quotes else [],
                  best_bid=None, best_ask=None, bid_notional=None, ask_notional=None,
                  spread_bps=None, connector='okx', pair='LIFE-USDT', working_orders=None,
                  pending_orders=None)
    return observer.observe(session, {'spot': market}, now=at, monotonic_now=mono, owner_generation=owner)


def test_partial_window_uses_known_history_and_unknown_gaps_in_denominator():
    observer = LiquidityObserver()
    observer_sample(observer, at=1000, mono=0)
    frame = observer_sample(observer, at=1002, mono=2)

    result = rolling_coverage(frame, 'spot', now=1002)

    assert result['window_start'] == 1000
    assert result['window_end'] == 1002
    assert result['elapsed_seconds'] == 2
    assert result['observed_seconds'] == 2
    assert result['two_sided_seconds'] == 2
    assert result['unknown_seconds'] == 0
    assert result['rolling_30m_fraction'] == 1
    assert result['target_fraction'] is None
    assert result['full_window'] is False


def test_valid_coverage_buckets_skip_the_legacy_interval_scan(monkeypatch):
    import hummingbot.core.mm_liquidity as liquidity

    observer = LiquidityObserver()
    observer_sample(observer, at=1000, mono=0)
    frame = observer_sample(observer, at=1002, mono=2)
    expected = rolling_coverage(frame, 'spot', now=1002)

    def reject_legacy_scan(*args, **kwargs):
        raise AssertionError('Modern coverage should use its valid second buckets')

    monkeypatch.setattr(liquidity, '_valid_intervals', reject_legacy_scan)
    assert rolling_coverage(frame, 'spot', now=1002) == expected


@pytest.mark.parametrize('buckets', [{'spot': {'1000': [float('nan')]}}, ['invalid']])
def test_corrupt_coverage_buckets_fall_back_to_valid_legacy_intervals(buckets):
    frame = {'started_at': 1000, '_coverage_history': {'spot': [
        {'start': 1000, 'end': 1002, 'two_sided': True},
    ]}}
    corrupt = {**frame, '_coverage_buckets': buckets}

    assert rolling_coverage(corrupt, 'spot', now=1003) == rolling_coverage(frame, 'spot', now=1003)


def test_full_window_exactly_clips_old_interval_at_rolling_edge():
    frame = {
        'session_id': 'session', 'started_at': 0, 'ended_at': None,
        '_coverage_history': {'spot': [
            {'start': 999, 'end': 1001, 'two_sided': True},
            {'start': 1001, 'end': 2800, 'two_sided': False},
        ]},
    }

    result = rolling_coverage(frame, 'spot', now=2800, target_fraction=0.9)

    assert result['window_start'] == 1000
    assert result['window_end'] == 2800
    assert result['elapsed_seconds'] == 1800
    assert result['observed_seconds'] == 1800
    assert result['two_sided_seconds'] == 1
    assert result['rolling_30m_fraction'] == 1 / 1800
    assert result['target_fraction'] == 0.9
    assert result['full_window'] is True
    assert {key: result['per_minute'][0][key] for key in ('minute_ts', 'observed_seconds', 'unknown_seconds', 'two_sided_seconds')} == {
        'minute_ts': 960, 'observed_seconds': 20, 'unknown_seconds': 0, 'two_sided_seconds': 1,
    }
    assert result['per_minute'][0]['eligibility_unknown_seconds'] == 20


def test_invalid_observation_leaves_explicit_unknown_interval():
    observer = LiquidityObserver()
    observer_sample(observer, at=1000, mono=0)
    observer_sample(observer, at=1002, mono=2)
    observer_sample(observer, at=1004, mono=4, valid=False)
    frame = observer_sample(observer, at=1006, mono=6)

    result = rolling_coverage(frame, 'spot', now=1006)

    assert result['observed_seconds'] == 2
    assert result['two_sided_seconds'] == 2
    assert result['unknown_seconds'] == 4
    assert result['rolling_30m_fraction'] == 2 / 6


def test_restart_restores_history_but_does_not_credit_across_restart_gap():
    observer = LiquidityObserver()
    observer_sample(observer, at=1000, mono=0)
    checkpoint = observer_sample(observer, at=1002, mono=2)
    restarted = LiquidityObserver(checkpoint)
    observer_sample(restarted, at=1010, mono=0)
    frame = observer_sample(restarted, at=1012, mono=2)

    result = rolling_coverage(frame, 'spot', now=1012)

    assert result['observed_seconds'] == 4
    assert result['two_sided_seconds'] == 4
    assert result['unknown_seconds'] == 8


def test_full_window_checkpoint_is_detached_from_later_samples_and_restart():
    from copy import deepcopy

    observer = LiquidityObserver()
    # A full rolling window, including a partially credited edge bucket.
    observer_sample(observer, at=1000, mono=0)
    for index in range(1, 1801):
        observer_sample(observer, at=1000 + index, mono=index)
    frame = observer_sample(observer, at=2800.5, mono=1800.5)
    original = deepcopy(frame)
    before = rolling_coverage(frame, 'spot', now=2800.5)
    assert before['full_window'] and before['observed_seconds'] > 1799
    observer_sample(observer, at=2800.75, mono=1800.75)
    assert frame == original

    # Mutating an already delivered checkpoint cannot rewrite resident history.
    frame['_coverage_buckets']['spot']['2800'] = [0, 0, 999]
    frame['markets']['spot']['two_sided_seconds'] = 0
    assert observer.frame['_coverage_buckets']['spot']['2800'][2] == .75
    assert observer.frame['markets']['spot']['two_sided_seconds'] > 1800

    restarted = LiquidityObserver(original)
    original['_coverage_buckets']['spot'].clear()
    restored = observer_sample(restarted, at=2801, mono=0)
    after = rolling_coverage(restored, 'spot', now=2801)
    assert after['observed_seconds'] > 1798
    assert after['unknown_seconds'] >= .5  # Never credit the restart gap.


def test_checkpoint_copy_detaches_unrecognized_legacy_rows():
    incompatible = [1000, {'old_evidence': [1]}]
    copied = copy_liquidity_checkpoint({'_coverage_buckets': {'spot': {'1000': incompatible}}})
    incompatible[1]['old_evidence'].append(2)
    assert copied['_coverage_buckets']['spot']['1000'] == [1000, {'old_evidence': [1]}]


def test_projection_validates_numeric_evidence_once_but_always_checks_bucket_identity(monkeypatch):
    from hummingbot.core import overview_coverage as coverage

    buckets = {}
    coverage.add_interval(buckets, start=1000, end=2800, state='eligible', two_sided=True)
    raw = {key: list(row) for key, row in buckets.items()}
    expected = coverage.project_buckets(raw, start=1000.5, end=2799.5)
    with monkeypatch.context() as patch:
        patch.setattr(coverage, '_valid_row', lambda _: pytest.fail('revalidated immutable numeric row'))
        assert coverage.project_buckets(buckets, start=1000.5, end=2799.5) == expected
    assert coverage.project_buckets({'999': buckets['1000']}, start=999, end=2800) is None
    raw['1000'][2] = float('nan')
    assert coverage.project_buckets(raw, start=1000, end=2800) is None
    with pytest.raises(ValueError):
        coverage.CoverageBucket(raw['1000'])


def test_rolling_checkpoint_shares_unchanged_immutable_rows_across_publication():
    import json

    observer = LiquidityObserver()
    observer_sample(observer, at=1000, mono=0)
    first = observer_sample(observer, at=1001.25, mono=1.25)
    publication = copy_liquidity_checkpoint(first)
    second = observer_sample(observer, at=1001.75, mono=1.75)
    first_rows = publication['_coverage_buckets']['spot']
    second_rows = second['_coverage_buckets']['spot']
    assert isinstance(first_rows['1000'], tuple)
    assert first_rows['1000'] is second_rows['1000']
    assert first_rows['1001'] is not second_rows['1001']
    assert first_rows['1001'][2] == .25
    assert second_rows['1001'][2] == .75
    assert rolling_coverage(second, 'spot', now=1002) == rolling_coverage(
        json.loads(json.dumps(second)), 'spot', now=1002)

    first['_coverage_buckets']['spot'].clear()
    assert set(first_rows) == {'1000', '1001'}


def test_legacy_checkpoint_never_reconstructs_history_from_cumulative_totals():
    legacy = {
        'session_id': 'session', 'started_at': 0, 'ended_at': None,
        'markets': {'spot': {'observed_seconds': 700, 'two_sided_seconds': 650}},
    }

    result = rolling_coverage(legacy, 'spot', now=2000)

    assert result['observed_seconds'] == 0
    assert result['two_sided_seconds'] == 0
    assert result['unknown_seconds'] == 1800
    assert result['rolling_30m_fraction'] == 0


def test_owner_and_generation_changes_leave_unknown_gaps():
    observer = LiquidityObserver()
    observer_sample(observer, at=1000, mono=0)
    observer_sample(observer, at=1002, mono=2)
    observer_sample(observer, at=1004, mono=4, owner=2, generation=1)
    frame = observer_sample(observer, at=1006, mono=6, owner=2, generation=1)

    result = rolling_coverage(frame, 'spot', now=1006)

    assert result['observed_seconds'] == 4
    assert result['two_sided_seconds'] == 4
    assert result['unknown_seconds'] == 2


def test_duplicate_and_out_of_order_wall_clock_samples_do_not_credit_intervals():
    observer = LiquidityObserver()
    observer_sample(observer, at=1000, mono=0)
    observer_sample(observer, at=1000, mono=1)
    duplicate_frame = observer_sample(observer, at=1002, mono=2)
    duplicate_result = rolling_coverage(duplicate_frame, 'spot', now=1002)
    assert duplicate_result['observed_seconds'] == 0

    rollback = LiquidityObserver()
    observer_sample(rollback, at=1000, mono=0)
    observer_sample(rollback, at=999, mono=1)
    rollback_frame = observer_sample(rollback, at=1002, mono=2)
    rollback_result = rolling_coverage(rollback_frame, 'spot', now=1002)
    assert rollback_result['observed_seconds'] == 0


def test_stopped_session_clips_window_to_recorded_end():
    frame = {
        'session_id': 'session', 'started_at': 0, 'ended_at': 1500,
        '_coverage_history': {'spot': [{'start': 0, 'end': 1500, 'two_sided': True}]},
    }

    result = rolling_coverage(frame, 'spot', now=3000)

    assert result['window_end'] == 1500
    assert result['window_start'] == 0
    assert result['elapsed_seconds'] == 1500
    assert result['full_window'] is False
    assert result['observed_seconds'] == 1500


def test_high_frequency_history_is_bounded_and_corrupt_history_is_unknown():
    observer = LiquidityObserver()
    frame = None
    for index in range(1802):
        frame = observer_sample(observer, at=1000 + index / 1000, mono=index / 1000,
                                quote_id=index // 2)
    assert len(frame['_coverage_buckets']['spot']) <= 1801
    observed = rolling_coverage(frame, 'spot', now=1001.801)
    assert abs(observed['observed_seconds'] - 1.801) < 1e-7

    corrupt = {**frame, '_coverage_history': {'spot': [{'start': 1, 'end': float('nan'), 'two_sided': True}]},
               '_coverage_buckets': {'spot': {'1': [float('nan')]}}}
    result = rolling_coverage(corrupt, 'spot', now=2801.801)
    assert result['observed_seconds'] == 0
    assert result['unknown_seconds'] == result['elapsed_seconds']


def test_private_coverage_history_is_not_returned_by_existing_liquidity_api():
    from hummingbot.core.mm_liquidity import liquidity_view

    observer = LiquidityObserver()
    observer_sample(observer, at=1000, mono=0)
    frame = observer_sample(observer, at=1002, mono=2)
    row = dict(database_now=1002, heartbeat_age_s=0, owner_uuid='owner',
               mm_session=dict(id='session', generation=0), status={'mm_liquidity': frame})

    response = liquidity_view(row)

    assert '_coverage_history' not in response


def test_minute_projection_preserves_partial_edges_and_small_restrictions():
    import math

    from hummingbot.core.overview_coverage import add_interval, project_buckets

    buckets = {}
    add_interval(buckets, start=0, end=1800, state='balance', two_sided=False)
    for second in range(1, 1799):
        buckets[str(second)] = [second, second + 1, 1., 0., 0., 0., 0.1, 0., 0., 0., 0.]
    totals, minutes = project_buckets(buckets, start=.25, end=1799.9)
    assert len(minutes) == 30 and totals[0] == 1798
    assert minutes[0][4] == minutes[1740][4] == math.fsum([.1] * 59)
    assert minutes[60][4] == 6
    assert math.isclose(totals[4], 179.8, abs_tol=1e-12)
