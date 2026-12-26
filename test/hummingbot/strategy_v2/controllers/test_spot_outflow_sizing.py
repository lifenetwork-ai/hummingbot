"""Fit managed Spot bids inside the same fee-inclusive window used at dispatch."""
from decimal import Decimal
from test.hummingbot.core.test_spot_outflow import fill, order
from test.hummingbot.strategy_v2.controllers.test_inventory_skew_percent import btc_edge_controller
from types import SimpleNamespace

import pytest

from hummingbot.core import order_submission_guard
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount
from hummingbot.core.spot_outflow import SpotOutflowProjection
from hummingbot.core.spot_outflow_guard import SpotOutflowGuard


def ladder(monkeypatch, remaining, *, slices=1):
    controller, connector = btc_edge_controller('.5', runtime_config_managed=True, mm_session_id='mm', mm_generation=1)
    controller.admit_session('mm', 1)
    guard = SpotOutflowGuard(SimpleNamespace(), dict(
        trading_pair='BTC-USDT', window_seconds=3600, max_net_outflow_quote='500', fee_allowance_rate='.01',
    ))
    guard.identity = lambda: {'account_id': 'same'}
    guard.binding, guard.reason_code = guard.identity(), None
    ledger = SpotOutflowProjection(guard.config, 'BTC-USDT', coverage_start_ms=0, pacing_slices=slices)
    ledger.advance(4000000)
    used = Decimal(500) / slices - Decimal(remaining)
    ledger.add_fill(dict(fill('prior:1', 3999000, price=str(used)), symbol='BTC-USDT'))
    assert ledger.available_quote() == Decimal(remaining)
    guard.projection = ledger
    monkeypatch.setattr(order_submission_guard, 'postgres_requested', lambda: True)
    monkeypatch.setattr(order_submission_guard, '_guard', SimpleNamespace(spot_outflow=guard))
    return controller, connector, guard


def proposals(controller):
    configs = [a.executor_config for a in controller.create_actions_proposal()]
    assert len([c for c in configs if c.side == TradeType.SELL]) == 2
    return [c for c in configs if c.side == TradeType.BUY]


@pytest.mark.parametrize('remaining,slices,count', [('2.0603480917632', 1, 1), ('30', 1, 2), ('2.06', 10, 1)])
def test_buy_fits_nearest_levels_including_fees_without_reserving(monkeypatch, remaining, slices, count):
    controller, connector, guard = ladder(monkeypatch, remaining, slices=slices)
    bids = proposals(controller)
    assert [bid.level_id for bid in bids] == ['buy_0', 'buy_1'][:count]
    lot = connector.trading_rules['BTC-USDT'].min_base_amount_increment
    assert all(bid.amount % lot == 0 for bid in bids)
    required = sum(bid.amount * bid.entry_price * Decimal('1.01') for bid in bids)
    assert required <= Decimal(remaining) < required + lot * bids[-1].entry_price * Decimal('1.01')
    assert not guard.projection.reservations
    assert guard.config.max_net_outflow_quote == 500


@pytest.mark.parametrize('block', ['size', 'notional', 'fee', 'unverified', 'pending'])
def test_unusable_outflow_remainder_does_not_block_sells(monkeypatch, block):
    controller, connector, guard = ladder(monkeypatch, '2.06')
    rule = connector.trading_rules['BTC-USDT']
    if block == 'size':
        rule.min_order_size = Decimal('.0001')
    elif block == 'notional':
        rule.min_notional_size = Decimal('5')
    elif block == 'fee':
        monkeypatch.setattr(guard, '_flat_fee', lambda connector, order: Decimal('1'))
    elif block == 'unverified':
        guard._clock_unverified = True
    elif block == 'pending':
        guard.terminal_pending['prior'] = True
    assert not proposals(controller)
    assert not guard.projection.reservations


def test_queued_buy_refits_after_peer_reservation_and_never_grows(monkeypatch):
    controller, _, guard = ladder(monkeypatch, '30')
    original = proposals(controller)[0].model_copy(update={'controller_id': controller.config.id})
    assert guard.projection.reserve(order('peer', amount='2.7'))
    queued = controller.prepare_entry_order(original)
    assert queued is not None and queued.amount < original.amount
    assert queued.amount * queued.entry_price * Decimal('1.01') <= guard.projection.available_quote()
    guard.projection.release_unsent('peer')
    assert controller.prepare_entry_order(queued).amount <= queued.amount


def test_nearest_buy_wins_even_if_levels_arrive_in_reverse_order(monkeypatch):
    controller, _, _ = ladder(monkeypatch, '2.06')
    monkeypatch.setattr(controller, 'get_levels_to_execute', lambda: ['buy_1', 'buy_0', 'sell_0', 'sell_1'])
    assert [bid.level_id for bid in proposals(controller)] == ['buy_0']
    monkeypatch.setattr(order_submission_guard, 'postgres_requested', lambda: False)
    assert [bid.level_id for bid in proposals(controller)] == ['buy_1', 'buy_0']


@pytest.mark.parametrize('mode', ['bootstrap', 'defense'])
def test_protected_ladders_do_not_shrink_to_fit_outflow(monkeypatch, mode):
    controller, connector, guard = ladder(monkeypatch, '2.06')
    bid = controller.get_executor_config('buy_0', *controller.get_price_and_amount('buy_0'))
    monkeypatch.setattr(controller, '_quote_budget', lambda: Decimal('100'))
    if mode == 'bootstrap':
        controller._bootstrap = SimpleNamespace(market_qualified=False)
    else:
        controller._spread_policy.defense = SimpleNamespace()
    budget = controller._entry_budget(connector, exposure=(Decimal(0), Decimal(0)))
    assert budget is not None
    assert controller._admit_candidate(connector, budget, bid) is None
    assert budget.planned_buy == 0
    assert guard.last_buy_denial == 'spot_outflow_limit'


@pytest.mark.parametrize('small_fee,accepted', [('.10', True), ('.11', False)])
def test_preview_rechecks_actual_flat_fee_after_rounding(monkeypatch, small_fee, accepted):
    _, connector, guard = ladder(monkeypatch, '2.12')

    def fee(base, quote, order_type, side, amount, price, **kwargs):
        flat = Decimal(small_fee if amount <= 2 else '.10')
        return AddedToCostTradeFee(flat_fees=[TokenAmount('USDT', flat)])

    connector.get_fee.side_effect = fee
    cost, denial, amount = guard.preview_candidate(connector, Decimal(3), Decimal(1), fit=lambda notional: notional)
    assert amount == 2
    assert (cost, denial) == ((Decimal('2.12'), None) if accepted else (None, 'spot_outflow_limit'))
    assert guard.preview_with_reason(connector, Decimal(3), Decimal(1)) == (None, 'spot_outflow_limit')
    assert not guard.projection.reservations
