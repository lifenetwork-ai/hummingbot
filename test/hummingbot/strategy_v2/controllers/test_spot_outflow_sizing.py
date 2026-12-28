"""Fit managed Spot bids inside the same fee-inclusive window used at dispatch."""
from decimal import Decimal
from test.hummingbot.core.test_spot_outflow import fill, order
from test.hummingbot.strategy_v2.controllers.test_inventory_skew_percent import btc_edge_controller
from types import SimpleNamespace

import pytest

from hummingbot.core import order_submission_guard
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount
from hummingbot.core.spot_outflow import SpotOutflowProjection
from hummingbot.core.spot_outflow_guard import SpotOutflowGuard
from hummingbot.strategy_v2.models.base import RunnableStatus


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


@pytest.mark.parametrize('phase', ['queued', 'scheduled', 'creating', 'reserved', 'retired'])
@pytest.mark.parametrize('remaining', ['6.8439687853872', '30'])
def test_multiple_cycles_share_one_buy_remainder_before_intent(monkeypatch, phase, remaining):
    controller, connector, guard = ladder(monkeypatch, remaining)
    connector.name = "okx"
    connector.in_flight_orders = {}
    monkeypatch.setattr(guard, '_flat_fee', lambda connector, order: Decimal('.1'))
    first = proposals(controller)[0].model_copy(update={'controller_id': controller.config.id})
    # An initial report can survive until after its real order has been reserved.
    if phase != 'retired':
        controller.executors_info = [SimpleNamespace(
            id=first.id, is_active=True, is_trading=False, status=RunnableStatus.RUNNING, config=first,
            custom_info=dict(level_id=first.level_id, entry_not_submitted=True, order_ids=[]))]
    if phase == 'scheduled':
        # buy() has returned an ID, but the create task has not run yet.
        controller.executors_info[0].custom_info = dict(level_id=first.level_id, order_ids=['first'])
    if phase in ('creating', 'reserved'):
        peer = InFlightOrder('first', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY,
                             first.amount, 1000, first.entry_price)
        peer._managed_before_transport = True
        peer._local_quote_scope = (('mm', 1), first.controller_id, first.id, first.level_id)
        connector.in_flight_orders = {'first': peer}
        if phase == 'reserved':
            guard.before_order(connector, peer, {'database_now': 4000})
            assert "first" in guard.projection.reservations
    before = guard.projection.available_quote()
    bids = proposals(controller)
    assert guard.projection.available_quote() == before
    if phase == 'retired':
        assert bids[0].level_id == 'buy_0'
        return
    if phase == 'queued':
        assert controller.prepare_entry_order(first) is not None
    assert [bid.level_id for bid in bids] == (['buy_1'] if remaining == '30' else [])
    total = sum(guard.projection.required_quote(bid.amount, bid.entry_price, Decimal('.1')) for bid in [first, *bids])
    assert Decimal(remaining) - Decimal('.001') < total <= Decimal(remaining)


def test_pending_native_bid_refits_preparation_and_unknown_fee_only_blocks_buys(monkeypatch):
    controller, connector, guard = ladder(monkeypatch, '30')
    original = proposals(controller)[0].model_copy(update={'controller_id': controller.config.id})
    peer = InFlightOrder('creating', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY,
                         Decimal('.0004'), 1000, Decimal(60000))
    connector.in_flight_orders = {'creating': peer}
    queued = controller.prepare_entry_order(original)
    assert queued is not None and queued.amount < original.amount
    assert queued.amount * queued.entry_price * Decimal('1.01') <= 30 - Decimal(24) * Decimal('1.01')

    def missing_fee(connector, order):
        if order is peer:
            raise ValueError('unavailable')
        return Decimal(0)

    monkeypatch.setattr(guard, '_flat_fee', missing_fee)
    assert not proposals(controller)
    assert controller.prepare_entry_order(original) is None
    assert not guard.projection.reservations


@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
def test_spot_spread_and_cash_debit_share_an_exact_maker_fee_only_within_one_decision(monkeypatch, side):
    from hummingbot.core.admission_snapshot import admission_snapshot
    from hummingbot.core.uncertain_order_reservations import spot_cash_debit

    controller, connector, guard = ladder(monkeypatch, '30')
    connector.name = 'okx'
    connector.get_fee.reset_mock()
    price = Decimal(60000)
    reference = price + (100 if side == TradeType.BUY else -100)
    amount = Decimal('.0001')

    def valid():
        return controller._spread_policy.quote_valid(connector, 'BTC-USDT', side, price, amount, reference)

    with admission_snapshot():
        assert valid()
        spot_cash_debit(connector, 'BTC-USDT', side, amount, price)
        if side == TradeType.BUY:
            assert guard.preview(connector, amount, price) is not None
        assert connector.get_fee.call_count == 1
        spot_cash_debit(connector, 'BTC-USDT', side, amount * 2, price)
        assert connector.get_fee.call_count == 2
    connector.get_fee.return_value = AddedToCostTradeFee(percent=Decimal('.01'))
    with admission_snapshot():
        assert not valid()
        assert connector.get_fee.call_count == 3


@pytest.mark.parametrize("field,value", [("amount", Decimal("-1")), ("price", Decimal("NaN"))])
def test_invalid_pending_terms_never_increase_buy_room_or_block_sells(monkeypatch, field, value):
    controller, connector, guard = ladder(monkeypatch, '30')
    peer = InFlightOrder('creating', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY,
                         Decimal('.0004'), 1000, Decimal(60000))
    setattr(peer, field, value)
    connector.in_flight_orders = {'creating': peer}
    assert not proposals(controller)
    assert guard.projection.available_quote() == Decimal('30')


def test_completed_level_never_displaces_the_nearest_buy_when_outflow_is_tight(monkeypatch):
    controller, _, _ = ladder(monkeypatch, '2.06')
    completed = controller.get_executor_config('buy_1', Decimal('99'), Decimal('0.1'))
    completed.controller_id = controller.config.id
    controller._remember_spot_fill(completed)
    assert (TradeType.BUY, 'buy_1') in controller._spot_fill_priority
    assert [bid.level_id for bid in proposals(controller)] == ['buy_0']


@pytest.mark.parametrize('remaining, expected', [('2.06', 'buy_0'), ('30', 'buy_0'), ('100', 'buy_1')])
def test_paced_fill_priority_uses_only_fully_funded_slots(monkeypatch, remaining, expected):
    from hummingbot.strategy_v2.utils.mm_admission import SpotRequotePacing

    controller, _, guard = ladder(monkeypatch, remaining)
    completed = controller.get_executor_config('buy_1', Decimal('99'), Decimal('0.1'))
    completed.controller_id = controller.config.id
    controller._remember_spot_fill(completed)
    controller._requote = SpotRequotePacing()
    controller._requote.withdrawn(controller.get_executor_config('buy_0', Decimal('100'), Decimal('0.1')), 1)
    wave = controller.create_actions_proposal()
    assert [a.executor_config.level_id for a in wave if a.executor_config.side == TradeType.BUY] == [expected]
    assert sum(a.executor_config.side == TradeType.SELL for a in wave) == 1
    assert not guard.projection.reservations
