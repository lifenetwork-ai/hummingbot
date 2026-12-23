from decimal import Decimal
from test.hummingbot.core.test_spot_outflow import fill, order, policy
from test.hummingbot.core.test_spot_outflow_cooperative import guarded

import pytest

from hummingbot.client.config.runtime_config import RuntimeConfigurationError, RuntimeSettings
from hummingbot.core.spot_outflow import SpotOutflowProjection


def projection(slices=2):
    value = SpotOutflowProjection(policy(), 'LIFE-USDT', coverage_start_ms=0, pacing_slices=slices)
    value.advance(20000)
    return value


def test_rolling_slice_replays_fills_and_charges_pending_once():
    p = projection()
    rows = [fill('old', 14000, price='40'), fill('new', 16000, price='30')]
    for row in rows * 2:
        p.add_fill(row)
    assert p.status()['remaining_quote'] == 20
    assert not p.reserve(order('big', '2'))
    assert p.reserve(order('small', '1'))
    assert p.status()['remaining_quote'] == Decimal('9.90')
    p.advance(21000)
    assert not p.within_limit(10)
    p.advance(21001)
    assert p.status()['remaining_quote'] == Decimal('19.90')
    assert not p.within_limit(20)  # full window remains binding
    rebuilt = projection()
    rebuilt.advance(21001)
    for row in reversed(rows):
        rebuilt.add_fill(row)
    assert rebuilt.reserve(order('small', '1'))
    assert rebuilt.status() == p.status()


def test_preview_status_and_dispatch_agree_on_pacing_and_wait(monkeypatch):
    p = projection()
    p.add_fill(fill('buy', 17000, price='49'))
    guard, _ = guarded(p)
    monkeypatch.setattr(guard, '_flat_fee', lambda *args: Decimal('.1'))
    assert guard.preview(None, Decimal('1'), Decimal('10')) is None
    assert not p.reserve(order('too_big', '1'), Decimal('.1'))
    status = guard.status()
    # Positive headroom can still admit a smaller BUY. This denial is size-specific.
    assert status['ready'] and status['buy_allowed']
    assert status['pacing_window_ms'] == 5000 and status['pacing_limit_quote'] == 50
    assert status['next_buy_required_quote'] == Decimal('10.2')
    assert status['next_buy_at_ms'] == 22001
    guard._clock_unverified = True
    assert guard.status()['next_buy_at_ms'] is None
    guard._clock_unverified = False
    p.advance(22001)
    assert guard.status()['next_buy_at_ms'] is None
    assert guard.preview(None, Decimal('1'), Decimal('10')) == Decimal('10.2')


def test_estimate_expires_tied_sell_credits_together_and_never_spends_reservations():
    p = projection(1)
    assert p.reserve(order('held', '1'))
    for row in (fill('a', 11000, price='20'), fill('b', 11000, 'SELL', price='30'),
                fill('c', 13000, price='30'), fill('d', 15000, price='65')):
        p.add_fill(row)
    assert p.next_buy_at_ms(Decimal('10')) == 23001
    assert p.next_buy_at_ms(Decimal('90')) is None
    p.add_fill(fill('future', 21000))
    assert p.next_buy_at_ms(Decimal('10')) is None


def test_pacing_enforces_partial_clock_catchup_barrier():
    p = projection()
    for index in range(10):
        p.add_fill(fill(str(index), 19000))
    p.advance(30000, max_work=1)
    assert p.catching_up() and not p.reserve(order('early', '1'))
    assert p.next_buy_at_ms(Decimal('10')) is None
    while p.catching_up():
        p.advance(30000, max_work=1)
    assert p.status()['remaining_quote'] == 50


def test_pacing_is_opt_in_and_invalid_values_fail_startup():
    env = {'DATABASE_URL': 'postgresql://unused/db'}
    assert RuntimeSettings.from_environment(env).spot_buy_pacing_slices == 1
    env['MM_SPOT_BUY_PACING_SLICES'] = '4'
    assert RuntimeSettings.from_environment(env).spot_buy_pacing_slices == 4
    for bad in ('0', '25', '1.5', 'bad'):
        env['MM_SPOT_BUY_PACING_SLICES'] = bad
        with pytest.raises(RuntimeConfigurationError):
            RuntimeSettings.from_environment(env)


def test_rolling_hour_credit_expiry_and_small_residual_wait_for_affordable_quote():
    from hummingbot.core.spot_outflow import SpotOutflowConfig

    cfg = SpotOutflowConfig(window_seconds=3600, max_net_outflow_quote='500', fee_allowance_rate='.01')
    p = SpotOutflowProjection(cfg, 'LIFE-USDT', coverage_start_ms=0)
    p.advance(4_000_000)
    for identity, stamp, side, price in (
        ('sell', 401000, 'SELL', '300'), ('first', 402000, 'BUY', '202.13766'),
        ('second', 417000, 'BUY', '81.95'), ('last', 419000, 'BUY', '417.95234'),
    ):
        p.add_fill(fill(identity, stamp, side, price))
    p.advance(4_001_001)
    assert p.net == Decimal('702.04')
    p.advance(4_002_001)
    assert p.status()['remaining_quote'] == Decimal('.09766')
    assert p.next_buy_at_ms(Decimal('63.66')) == 4_017_001
    p.advance(4_017_001)
    assert p.within_limit(Decimal('63.66'))


def test_large_expiry_tie_does_not_report_partial_estimate(monkeypatch):
    from hummingbot.core import spot_outflow

    p = projection(1)
    for index in range(10):
        p.add_fill(fill(str(index), 19000))
    monkeypatch.setattr(spot_outflow, 'ADVANCE_BATCH', 5)
    assert p.next_buy_at_ms(Decimal('10')) is None
    assert p.net == 100 and len(p.expiry) == 10


@pytest.mark.parametrize("slices", [1, 2, 3, 4, 12, 24])
def test_random_expiries_match_direct_window_sums_including_ties(slices):
    from random import Random

    rng = Random(slices)
    p = projection(slices)
    cash = []
    for idx in range(120):
        stamp = rng.randrange(100, 200) * 100
        cost = rng.randrange(-5, 10) or 1
        cash.append((stamp, cost))
        p.add_fill(fill(f'fill-{idx}', stamp, 'BUY' if cost > 0 else 'SELL', price=str(abs(cost))))

    def remaining(at):
        def room(width, cap):
            return cap - max(0, sum(cost for stamp, cost in cash if at - width <= stamp < at))

        return max(0, min(room(10000, Decimal(100)), room(-(-10000 // slices), Decimal(100) / slices)))

    expiries = sorted({stamp + width + 1 for stamp, _ in cash for width in (10000, -(-10000 // slices))})
    required = Decimal('3.1')
    for now in range(20000, 30000, 317):
        p.advance(now, max_work=3)
        while p.catching_up():
            p.advance(now, max_work=3)
        assert p.status()['remaining_quote'] == remaining(now)
        assert p.within_limit(required) == (remaining(now) >= required)
        estimate = next((t for t in expiries if t > now and remaining(t) >= required), None)
        assert p.next_buy_at_ms(required) == (estimate if remaining(now) < required else None)


def test_planned_level_never_borrows_headroom_or_publishes_hypothetical_eligibility(monkeypatch):
    p = projection()
    guard, _ = guarded(p)
    monkeypatch.setattr(guard, '_flat_fee', lambda *args: Decimal(0))
    assert guard.preview(None, Decimal('2'), Decimal('10'), planned_quote=Decimal(30)) is None
    assert guard.status()['next_buy_required_quote'] is None
    assert guard.status()['next_buy_at_ms'] is None
    assert not p.reservations
