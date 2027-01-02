"""Percentage bands reuse upstream sizing and preserve archived multiplier policy."""
import hashlib
import json
from decimal import Decimal
from pathlib import Path
from test.hummingbot.strategy_v2.controllers.test_inventory_skew import controller, sizes
from test.hummingbot.strategy_v2.controllers.test_life_mm import configuration, make_controller
from types import SimpleNamespace

import pytest

from hummingbot.cli.admin_models import InventorySkewStatus
from hummingbot.client.config.mm_profiles import MMProfilesConfig
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.utils.inventory_skew import InventorySkewConfig


def percent_controller(pct='.5019', budget='100', **updates):
    # 100,000 quote cash value; a 100 quote proposal must not define the band.
    pct = Decimal(pct)
    item, connector, prices = controller(base=str(pct * 1000000), cash=str((1 - pct) * 100000),
                                         max_base_inventory='1000000', **updates)
    item.config.total_amount_quote = Decimal(budget)
    item.config.inventory_skew = InventorySkewConfig(enabled=True, target_base_pct='.5', inventory_range_pct='.02')
    item.update_reference()
    return item, connector, prices


@pytest.mark.parametrize('pct,buy,sell', [
    ('.47', '2', '0'), ('.48', '2', '0'), ('.49', '1.5', '.5'), ('.5', '1', '1'),
    ('.5019', '.905', '1.095'), ('.51', '.5', '1.5'), ('.52', '0', '2'), ('.53', '0', '2'),
])
def test_percent_band_matches_target_and_one_sided_boundaries(pct, buy, sell):
    item, _, _ = percent_controller(pct)
    assert_band_sizing(item, buy, sell)


def assert_band_sizing(item, buy, sell):
    status = item.processed_data['inventory_skew']
    assert abs(status['buy_multiplier'] - Decimal(buy)) < Decimal('1e-12')
    assert abs(status['sell_multiplier'] - Decimal(sell)) < Decimal('1e-12')
    actions = item.create_actions_proposal()
    assert actions
    expected_sides = {side for side, value in ((TradeType.BUY, buy), (TradeType.SELL, sell)) if Decimal(value) > 0}
    assert {action.executor_config.side for action in actions} == expected_sides


@pytest.mark.parametrize('budget', ['20', '100', '1000'])
def test_percent_band_is_independent_of_quote_budget_and_uses_existing_sizing(budget):
    item, _, _ = percent_controller(budget=budget)
    status = item.processed_data['inventory_skew']
    assert status['buy_multiplier'] == pytest.approx(Decimal('.905'), abs=Decimal('1e-12'))
    values = sizes(item)
    assert all(value > 0 for value in values.values())
    assert sum(values.values()) <= Decimal(budget)
    assert values[TradeType.SELL] > values[TradeType.BUY]


def test_observed_demo_inventory_no_longer_suppresses_buy_in_percent_mode():
    item, connector, _ = percent_controller()
    connector.account_balance_observations['LIFE']['cash_balance'] = Decimal('368393.01059750526')
    connector.account_balance_observations['USDT']['cash_balance'] = Decimal('36560.724422436106')
    item.update_reference()
    assert 0 < item.processed_data['inventory_skew']['buy_multiplier'] < 1
    item.config.inventory_skew = InventorySkewConfig(enabled=True)
    item.update_reference()
    assert item.processed_data['inventory_skew']['buy_multiplier'] == 0


def test_btc_demo_snapshot_proposes_both_sides_with_realistic_lots_inside_budget():
    from test.hummingbot.strategy_v2.controllers.test_quote_guard import book
    item, prices = make_controller(configuration(
        trading_pair='BTC-USDT', min_price='1', max_price='1000000', initial_anchor='63816.75',
        total_amount_quote='100', max_base_inventory='2', buy_spreads=[.001, .002], sell_spreads=[.001, .002],
        inventory_skew=dict(enabled=True, inventory_range_pct='.02')))
    prices['BTC-USDT'] = Decimal('63816.75')
    connector = item.market_data_provider.get_connector_with_fallback.return_value
    base, cash = Decimal('.577266956712'), Decimal('36560.724422436106')
    connector.account_balance_observations = {
        'BTC': dict(cash_balance=base, observed_at=1000), 'USDT': dict(cash_balance=cash, observed_at=1000)}
    connector.get_balance.side_effect = lambda asset: base if asset == 'BTC' else cash
    connector.get_available_balance.side_effect = connector.get_balance.side_effect
    connector.quantize_order_price.side_effect = lambda pair, price: price.quantize(Decimal('.01'))
    connector.quantize_order_amount.side_effect = lambda pair, amount: (amount // Decimal('.00000001')) * Decimal('.00000001')
    connector.trading_rules['BTC-USDT'] = TradingRule('BTC-USDT', min_order_size=Decimal('.00001'), min_notional_size=Decimal('5'))
    connector._order_tracker = SimpleNamespace(cached_orders={}, lost_orders={})
    target = book(bids=[(63816.5, 10)], asks=[(63817, 10)], timestamp=1000)
    connector.order_books['BTC-USDT'] = target
    item.market_data_provider.get_order_book.side_effect = lambda *args: target
    item.update_reference()
    actions = item.create_actions_proposal()
    assert [a.executor_config.side for a in actions].count(TradeType.BUY) == 2
    assert [a.executor_config.side for a in actions].count(TradeType.SELL) == 2
    notionals = [a.executor_config.amount * a.executor_config.entry_price for a in actions]
    assert all(value >= 5 for value in notionals) and sum(notionals) <= 100
    item.config.inventory_skew = InventorySkewConfig(enabled=True)
    item.update_reference()
    assert item.processed_data['inventory_skew']['buy_multiplier'] == 0
    assert all(a.executor_config.side == TradeType.SELL for a in item.create_actions_proposal())


def btc_edge_controller(pct, *, fee_floor=True, **updates):
    from test.hummingbot.strategy_v2.controllers.test_quote_guard import book
    item, prices = make_controller(configuration(
        trading_pair='BTC-USDT', min_price='1', max_price='1000000', initial_anchor='63816.75',
        total_amount_quote='100', max_base_inventory='2',
        buy_spreads=updates.pop('buy_spreads', [.001, .002]), sell_spreads=updates.pop('sell_spreads', [.001, .002]),
        inventory_skew=dict(enabled=True, inventory_range_pct='.02'), spread_policy=dict(fee_floor=fee_floor), **updates))
    prices['BTC-USDT'] = Decimal('63816.75')
    connector = item.market_data_provider.get_connector_with_fallback.return_value
    base = Decimal(pct) * 100000 / prices['BTC-USDT']
    cash = (1 - Decimal(pct)) * 100000
    connector.account_balance_observations = {
        'BTC': dict(cash_balance=base, observed_at=1000), 'USDT': dict(cash_balance=cash, observed_at=1000)}
    connector.get_balance.side_effect = lambda asset: base if asset == 'BTC' else cash
    connector.get_available_balance.side_effect = connector.get_balance.side_effect
    connector.get_fee.return_value = AddedToCostTradeFee(percent=Decimal('.0008'))
    lot = Decimal('.00000001')
    connector.quantize_order_price.side_effect = lambda trading_pair, price: (price // Decimal('.1')) * Decimal('.1')
    connector.get_order_price_quantum.return_value = Decimal('.1')
    connector.quantize_order_amount.side_effect = lambda trading_pair, amount: (amount // lot) * lot
    connector.trading_rules['BTC-USDT'] = TradingRule('BTC-USDT', min_order_size=Decimal('.00002'),
                                                      min_price_increment=Decimal('.1'), min_base_amount_increment=lot)
    connector._order_tracker = SimpleNamespace(cached_orders={}, lost_orders={})
    target = book(bids=[(63816.5, 10)], asks=[(63817, 10)], timestamp=1000)
    connector.order_books['BTC-USDT'] = target
    item.market_data_provider.get_order_book.side_effect = lambda *args: target
    item.update_reference()
    return item, connector


@pytest.mark.parametrize('pct, borrows_from_buy', [('.4802', True), ('.4809', False)])
def test_btc_edge_keeps_one_exchange_minimum_sell_within_allocation(pct, borrows_from_buy):
    item, _ = btc_edge_controller(pct)
    buy_multiplier, sell_multiplier, scale = item._inventory_factors
    original_buy = sum(price * amount * buy_multiplier * scale for price, amount in (
        item._baseline_price_and_amount(level) for level in ('buy_0', 'buy_1')))
    original_sell = sum(price * amount * sell_multiplier * scale for price, amount in (
        item._baseline_price_and_amount(level) for level in ('sell_0', 'sell_1')))
    actions = [action.executor_config for action in item.create_actions_proposal()]
    sell, = [config for config in actions if config.side == TradeType.SELL]
    deficit = max(Decimal(0), sell.entry_price * sell.amount - original_sell)
    proposed_buy = sum(price * amount for price, amount in (
        item.get_price_and_amount(level) for level in ('buy_0', 'buy_1')))
    assert (deficit > 0) is borrows_from_buy
    assert abs(proposed_buy - (original_buy - deficit)) < Decimal('1e-20')
    assert sell.amount == Decimal('.00002')
    assert len([config for config in actions if config.side == TradeType.BUY]) == 2
    assert sum(config.amount * config.entry_price for config in actions) <= 100
    assert sell.use_configured_entry_price
    queued = sell.model_copy(update={'controller_id': item.config.id})
    assert item.prepare_entry_order(queued) == queued


def test_btc_minimum_sell_uses_a_fixed_passive_price_without_a_fee_floor():
    item, _ = btc_edge_controller('.4802', fee_floor=False)
    sell, = [a.executor_config for a in item.create_actions_proposal() if a.executor_config.side == TradeType.SELL]
    assert sell.entry_price >= max(Decimal('63817'), item._baseline_price_and_amount(sell.level_id)[0])
    assert sell.use_configured_entry_price
    queued = sell.model_copy(update={'controller_id': item.config.id})
    assert item.prepare_entry_order(queued) == queued


def test_btc_at_lower_inventory_band_does_not_restore_sell():
    item, _ = btc_edge_controller('.48')
    assert all(action.executor_config.side == TradeType.BUY for action in item.create_actions_proposal())
    assert 'inventory_skew_sell_suppressed' in item.quote_diagnostics['reasons']['SELL']


@pytest.mark.parametrize('pct,reason', [
    ('.5199', 'inventory_skew_buy_below_minimum'),
    ('.52', 'inventory_skew_buy_suppressed'),
    ('.53', 'inventory_skew_buy_suppressed'),
])
def test_upper_inventory_band_explains_missing_buy_without_increasing_its_budget(pct, reason):
    item, _ = btc_edge_controller(pct, runtime_config_managed=True, mm_session_id='mm', mm_generation=1)
    item.admit_session('mm', 1)
    actions = item.create_actions_proposal()
    assert actions and all(a.executor_config.side == TradeType.SELL for a in actions)
    assert item.quote_diagnostics['reasons']['BUY'] == [reason]


def test_missing_lot_cannot_explain_a_rejected_buy_as_inventory_policy():
    item, connector = btc_edge_controller('.5199')
    rule = connector.trading_rules['BTC-USDT']
    rule.min_base_amount_increment = Decimal('0')
    assert item._skew_size_reason(TradeType.BUY, 'buy_0', rule, Decimal(63816),
                                  Decimal('.000001'), Decimal(0)) == 'order_size_rejected'


def test_skew_does_not_mask_an_invalid_buy_rounding_or_an_undersized_baseline():
    item, connector = btc_edge_controller('.51')
    connector.trading_rules['BTC-USDT'] = TradingRule(
        'BTC-USDT', min_order_size=Decimal('.001'), min_base_amount_increment=Decimal('.00000001'))
    item.update_reference()
    item.create_actions_proposal()
    assert item.quote_diagnostics['reasons']['BUY'] == ['order_size_rejected']
    connector.quantize_order_amount.side_effect = lambda _, qty: qty + Decimal('.001')
    item.create_actions_proposal()
    assert item.quote_diagnostics['reasons']['BUY'] == ['order_size_rejected']


@pytest.mark.parametrize('reserved,expected', [('98', True), ('99', False)])
def test_btc_minimum_sell_respects_existing_buy_reservations(reserved, expected):
    item, _ = btc_edge_controller('.4802')
    active_buy = SimpleNamespace(is_active=True, is_trading=False, status=RunnableStatus.RUNNING,
                                 custom_info={'level_id': 'buy_0'}, config=SimpleNamespace(
                                     side=TradeType.BUY, amount=Decimal(reserved) / 64000, entry_price=Decimal(64000)))
    item.executors_info = [active_buy]
    actions = [action.executor_config for action in item.create_actions_proposal()]
    assert any(config.side == TradeType.SELL for config in actions) is expected
    assert Decimal(reserved) + sum(config.amount * config.entry_price for config in actions) <= 100
    if not expected:
        assert 'allocation_limit' in item.quote_diagnostics['reasons']['SELL']


@pytest.mark.parametrize('reserved,has_sell', [('80', True), ('99', False)])
def test_managed_sell_uses_only_allocatable_remainder(reserved, has_sell, monkeypatch):
    from controllers.market_making import life_mm

    waits = []
    monkeypatch.setattr(life_mm, 'observe_spot_quote_controller',
                        lambda config, stage, **detail: waits.append(detail.get('reason')))
    item, connector = btc_edge_controller('.5', runtime_config_managed=True, mm_session_id='mm', mm_generation=1)
    item.admit_session('mm', 1)
    _, original = item.get_price_and_amount('sell_0')
    item.executors_info = [SimpleNamespace(
        is_active=True, is_trading=False, status=RunnableStatus.RUNNING, custom_info={'level_id': 'buy_0'},
        config=SimpleNamespace(side=TradeType.BUY, amount=Decimal(reserved) / 64000, entry_price=Decimal(64000)),
    )]
    actions = item.create_actions_proposal()
    sells = [action.executor_config for action in actions if action.executor_config.side is TradeType.SELL]
    assert Decimal(reserved) + sum(action.executor_config.amount * action.executor_config.entry_price
                                   for action in actions) <= 100
    if has_sell:
        sell, = sells
        remaining = Decimal(100) - Decimal(reserved)
        assert connector.trading_rules['BTC-USDT'].min_order_size <= sell.amount < original
        assert Decimal(0) <= remaining - sell.amount * sell.entry_price < Decimal('.001')
        armed = item.prepare_entry_order(sell.model_copy(update={'controller_id': item.config.id}))
        assert armed is not None and armed.amount * armed.entry_price <= remaining
    else:
        assert sells == []
        assert 'allocation_budget_exhausted' in waits


def test_btc_minimum_sell_never_exceeds_available_base():
    item, connector = btc_edge_controller('.4802')
    available_quote = connector.get_available_balance('USDT')
    connector.get_available_balance.side_effect = lambda asset: Decimal('.00001999') if asset == 'BTC' else available_quote
    assert all(action.executor_config.side == TradeType.BUY for action in item.create_actions_proposal())
    assert 'insufficient_base_balance' in item.quote_diagnostics['reasons']['SELL']


@pytest.mark.parametrize('change', ['maker_price', 'inventory_boundary'])
def test_btc_queued_minimum_sell_revalidates_original_budget_and_inventory(change):
    from hummingbot.core.data_type.common import PriceType

    item, connector = btc_edge_controller('.4802')
    sell, = [a.executor_config for a in item.create_actions_proposal() if a.executor_config.side == TradeType.SELL]
    queued = sell.model_copy(update={'controller_id': item.config.id})
    if change == 'maker_price':
        item.market_data_provider.get_price_by_type.side_effect = lambda name, pair, kind: (
            sell.entry_price + Decimal('1') if kind == PriceType.BestAsk else Decimal('63816.75'))
    else:
        connector.account_balance_observations['BTC']['cash_balance'] *= Decimal('.99')
    assert item.prepare_entry_order(queued) is None


def test_btc_edge_floor_cannot_turn_an_unfunded_level_into_a_sell():
    item, connector = btc_edge_controller('.4802')
    connector.trading_rules['BTC-USDT'] = TradingRule(
        'BTC-USDT', min_order_size=Decimal('.001'), min_base_amount_increment=Decimal('.00000001'))
    item.update_reference()
    assert not any(a.executor_config.side == TradeType.SELL for a in item.create_actions_proposal())
    # Even the original level cannot fund the minimum. Skew is not the cause.
    assert item.quote_diagnostics['reasons']['SELL'] == ['order_size_rejected']
    assert 'skew_sizing' not in item.quote_diagnostics


@pytest.mark.parametrize('value', ['0', '-.01', '.50001', '2', 'NaN', 'Infinity'])
def test_percent_range_must_be_a_finite_fraction_of_cash_value(value):
    with pytest.raises(ValueError):
        InventorySkewConfig(inventory_range_pct=value)


@pytest.mark.parametrize('target', ['0', '.01', '.99', '1'])
def test_percent_band_must_fit_either_side_of_target(target):
    with pytest.raises(ValueError):
        InventorySkewConfig(target_base_pct=target, inventory_range_pct='.02')


def test_modes_cannot_be_combined_and_percent_configuration_round_trips():
    with pytest.raises(ValueError, match='inventory_range'):
        InventorySkewConfig(inventory_range_pct='.02', inventory_range_multiplier='1')
    config = InventorySkewConfig(enabled=True, inventory_range_pct='.02')
    archived = config.model_dump(mode='json')
    assert 'inventory_range_multiplier' not in archived
    assert InventorySkewConfig.model_validate(archived) == config
    legacy = InventorySkewConfig().model_dump(mode='json')
    assert legacy == dict(enabled=False, target_base_pct='0.5', inventory_range_multiplier='1')
    schema = InventorySkewConfig.model_json_schema(mode='serialization')
    assert all('default' not in schema['properties'][name] for name in ('inventory_range_pct', 'inventory_range_multiplier'))


def test_percent_status_describes_effective_band_without_claiming_readiness():
    item, connector, _ = percent_controller()
    status = InventorySkewStatus.model_validate(item.processed_data['inventory_skew']).model_dump(mode='json')
    assert status['range_mode'] == 'portfolio_pct'
    assert Decimal(status['target_base_pct']) == Decimal('.5')
    assert Decimal(status['inventory_range_pct']) == Decimal('.02')
    connector.account_balance_observations['USDT']['cash_balance'] = None
    item.update_reference()
    status = item.processed_data['inventory_skew']
    assert status['state'] == 'neutral' and status['inventory_range_pct'] is None


def test_percent_skew_retains_minimum_lot_balance_and_hard_cap_checks():
    item, connector, _ = percent_controller()
    connector.trading_rules['LIFE-USDT'] = TradingRule('LIFE-USDT', min_order_size=Decimal('1000000'))
    assert not item.create_actions_proposal()
    item, connector, _ = percent_controller()
    item.config.max_base_inventory = Decimal('1')
    assert not item.create_actions_proposal()
    connector.get_balance.side_effect = lambda asset: Decimal('NaN')
    item.update_reference()
    assert not item.processed_data['ready'] and not item.create_actions_proposal()


@pytest.mark.parametrize('active_quote,has_room', [('40', True), ('90', False)])
def test_percent_skew_keeps_outflow_fence_and_partial_active_budget(monkeypatch, active_quote, has_room):
    item, _, _ = percent_controller(runtime_config_managed=True)
    import hummingbot.core.order_submission_guard as gates
    monkeypatch.setattr(gates, 'postgres_requested', lambda: True)
    outflow = SimpleNamespace(preview_candidate=lambda *args, **kwargs: (None, 'spot_outflow_limit', None))
    monkeypatch.setattr(gates, '_guard', SimpleNamespace(spot_outflow=outflow))
    funded_sells = item.create_actions_proposal()
    assert funded_sells and all(a.executor_config.side == TradeType.SELL for a in funded_sells)
    pending = SimpleNamespace(is_active=True, is_trading=True, status=RunnableStatus.RUNNING,
                              custom_info={'level_id': 'buy_0'},
                              config=SimpleNamespace(side=TradeType.BUY, amount=Decimal(active_quote) * 10, entry_price=Decimal('.1')))
    item.executors_info = [pending]
    actions = item.create_actions_proposal()
    assert bool(actions) is has_room
    assert Decimal(active_quote) + sum((a.executor_config.amount * a.executor_config.entry_price for a in actions), Decimal('0')) <= 100


def test_percent_band_uses_current_cash_value_and_remains_spot_only():
    item, connector, _ = percent_controller()
    initial = item.processed_data['inventory_skew']['buy_multiplier']
    for observation in connector.account_balance_observations.values():
        observation['cash_balance'] *= 10
    item.update_reference()
    assert abs(item.processed_data['inventory_skew']['buy_multiplier'] - initial) < Decimal('1e-12')
    with pytest.raises(ValueError, match='spot'):
        configuration(connector_name='okx_perpetual', inventory_skew=dict(enabled=True, inventory_range_pct='.02'))


@pytest.mark.asyncio
async def test_archived_legacy_catalogue_keeps_hash_and_percent_snapshot_round_trips():
    path = Path(__file__).resolve().parents[4] / 'deploy/cloudrun/conf/life_mm_profiles.yaml'
    original = await MMProfilesConfig.load(path)
    archived = original.model_dump(mode='json')
    for market in archived['markets'].values():
        market['inventory_skew'] = dict(enabled=False, target_base_pct='0.5', inventory_range_multiplier='1')
    old_hash = hashlib.sha256(json.dumps(archived, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()
    restored = MMProfilesConfig.model_validate(archived)
    assert restored.catalogue_hash() == old_hash
    restored.markets['spot'].inventory_skew = InventorySkewConfig(enabled=True, inventory_range_pct='.02')
    percent = MMProfilesConfig.model_validate(restored.model_dump(mode='json'))
    assert percent.catalogue_hash() == restored.catalogue_hash() != old_hash
    assert MMProfilesConfig.model_validate(archived).catalogue_hash() == old_hash


@pytest.mark.asyncio
@pytest.mark.parametrize('pct,buy,sell', [
    ('.40', '2', '0'), ('.48', '1.2', '.8'), ('.50', '1', '1'), ('.52', '.8', '1.2'), ('.60', '0', '2'),
])
async def test_demo_selects_percent_band_for_spot_only(pct, buy, sell):
    path = Path(__file__).resolve().parents[4] / 'deploy/cloudrun/demo/life_mm_profiles.yaml'
    catalogue = await MMProfilesConfig.load(path)
    skew = catalogue.markets['spot'].inventory_skew
    assert skew.enabled
    assert not catalogue.markets['perpetual'].inventory_skew.enabled
    item, _, _ = percent_controller(pct)
    item.config.inventory_skew = skew
    item.update_reference()
    assert_band_sizing(item, buy, sell)


@pytest.mark.parametrize('reserved,denied', [('80', False), ('99', False), ('80', True)])
def test_managed_buy_fits_free_allocation_before_outflow_preview(reserved, denied, monkeypatch):
    from hummingbot.core import order_submission_guard

    item, connector = btc_edge_controller('.5', runtime_config_managed=True, mm_session_id='mm', mm_generation=1)
    item.admit_session('mm', 1)
    item.executors_info = [SimpleNamespace(
        is_active=True, is_trading=False, status=RunnableStatus.RUNNING, custom_info={'level_id': 'sell_0'},
        config=SimpleNamespace(side=TradeType.SELL, amount=Decimal(reserved) / 64000, entry_price=Decimal(64000)),
    )]
    seen = []
    remaining = Decimal(100) - Decimal(reserved)

    def preview(connector, amount, price, scope, *, planned_quote, fit=None):
        seen.append(amount * price)
        return (None, 'spot_outflow_limit', amount) if denied else (amount * price, None, amount)

    monkeypatch.setattr(order_submission_guard, 'spot_buy_preview', preview)
    actions = [action.executor_config for action in item.create_actions_proposal()]
    assert sum(config.amount * config.entry_price for config in actions) <= remaining
    buys = [config for config in actions if config.side == TradeType.BUY]
    if reserved == '99':
        assert not buys and not seen
    elif denied:
        assert not buys and seen and max(seen) <= remaining
    else:
        buy, = buys
        assert seen == [buy.amount * buy.entry_price]
        assert 0 <= remaining - seen[0] < Decimal('.001')
        assert buy.amount >= connector.trading_rules['BTC-USDT'].min_order_size
        armed = item.prepare_entry_order(buy.model_copy(update={'controller_id': item.config.id}))
        assert armed is not None and armed.amount * armed.entry_price <= remaining


@pytest.mark.parametrize('pct, can_buy', [('.5191', True), ('.5198', False), ('.52', False)])
def test_managed_dusty_bids_only_consolidate_within_the_buy_budget(pct, can_buy):
    item, connector = btc_edge_controller(pct, runtime_config_managed=True, mm_session_id='mm', mm_generation=1)
    item.admit_session('mm', 1)
    buy, _, scale = item._inventory_factors
    budget = sum(p * q * buy * scale for p, q in (item._baseline_price_and_amount(k) for k in ('buy_0', 'buy_1')))
    proposals = [a.executor_config for a in item.create_actions_proposal()]
    buys = [c for c in proposals if c.side == TradeType.BUY]
    assert len(buys) == int(can_buy)
    assert sum(c.entry_price * c.amount for c in proposals) <= 100
    assert any(c.side == TradeType.SELL for c in proposals)
    if can_buy:
        bid, = buys
        assert bid.entry_price * bid.amount <= budget
        assert bid.amount == connector.trading_rules['BTC-USDT'].min_order_size
        queued = bid.model_copy(update={'controller_id': item.config.id})
        assert item.prepare_entry_order(queued) == queued


def test_consolidated_bid_cannot_reuse_a_retiring_bid_allocation():
    item, _ = btc_edge_controller('.5191', runtime_config_managed=True, mm_session_id='mm', mm_generation=1)
    item.admit_session('mm', 1)
    bid, = [a.executor_config for a in item.create_actions_proposal() if a.executor_config.side == TradeType.BUY]
    item.executors_info = [SimpleNamespace(
        id='retiring', is_active=False, is_trading=False, status=RunnableStatus.SHUTTING_DOWN,
        close_type=None, custom_info={'level_id': 'buy_1'},
        config=bid.model_copy(update={'level_id': 'buy_1', 'entry_price': Decimal('63000')}))]
    assert {a.executor_config.side for a in item.create_actions_proposal()} == {TradeType.SELL}
    assert item.prepare_entry_order(bid.model_copy(update={'controller_id': item.config.id})) is None


def test_consolidated_bid_still_obeys_outflow_limit_without_blocking_asks(monkeypatch):
    from hummingbot.core import order_submission_guard

    item, _ = btc_edge_controller('.5191', runtime_config_managed=True, mm_session_id='mm', mm_generation=1)
    item.admit_session('mm', 1)
    seen = []

    def deny(connector, amount, price, scope, *, planned_quote, fit=None):
        seen.append(amount)
        return None, 'spot_outflow_limit', amount

    monkeypatch.setattr(order_submission_guard, 'spot_buy_preview', deny)
    assert {a.executor_config.side for a in item.create_actions_proposal()} == {TradeType.SELL}
    assert len(seen) == 1


def retiring_quotes(reserved):
    return [
        SimpleNamespace(
            id=side.name, is_active=False, is_trading=False, status=RunnableStatus.SHUTTING_DOWN,
            close_type=None, custom_info={'level_id': side.name.lower() + '_1'},
            config=SimpleNamespace(level_id=side.name.lower() + '_1', side=side,
                                   amount=Decimal(reserved) / 64000, entry_price=Decimal(64000)))
        for side in (TradeType.BUY, TradeType.SELL)
    ]


@pytest.mark.parametrize('cash,base', [('5', '.1'), ('100', '.00008'), ('5', '.00008')])
def test_retiring_quotes_share_budget_within_available_cash_and_base(cash, base):
    item, connector = btc_edge_controller('.5', runtime_config_managed=True, mm_session_id='mm', mm_generation=1)
    item.admit_session('mm', 1)
    item.executors_info = retiring_quotes('40')
    connector.get_available_balance.side_effect = lambda asset: Decimal(cash if asset == 'USDT' else base)
    proposals = [a.executor_config for a in item.create_actions_proposal()]
    assert {c.side for c in proposals} == {TradeType.BUY, TradeType.SELL}
    assert sum(c.entry_price * c.amount for c in proposals) <= 20
    assert sum(c.entry_price * c.amount for c in proposals if c.side == TradeType.BUY) <= Decimal(cash)
    assert sum(c.amount for c in proposals if c.side == TradeType.SELL) <= Decimal(base)
    for config in proposals:
        assert config.amount >= connector.trading_rules['BTC-USDT'].min_order_size
        queued = config.model_copy(update={'controller_id': item.config.id})
        assert item.prepare_entry_order(queued) == queued


@pytest.mark.parametrize('cash,base,blocked,reason', [
    ('1', '.1', TradeType.BUY, 'insufficient_quote_balance'),
    ('100', '.00001', TradeType.SELL, 'insufficient_base_balance'),
])
def test_retiring_quotes_never_round_up_to_an_unfunded_lot(cash, base, blocked, reason):
    item, connector = btc_edge_controller('.5', runtime_config_managed=True, mm_session_id='mm', mm_generation=1)
    item.admit_session('mm', 1)
    item.executors_info = retiring_quotes('40')
    connector.get_available_balance.side_effect = lambda asset: Decimal(cash if asset == 'USDT' else base)
    proposals = [a.executor_config for a in item.create_actions_proposal()]
    assert {c.side for c in proposals} == {TradeType.BUY, TradeType.SELL} - {blocked}
    assert reason in item._quote_diagnostics['reasons'][blocked.name]


@pytest.mark.parametrize('reserved', ['40', '48.5'])
def test_both_sides_retiring_reserve_full_cost_but_share_remaining_budget(reserved):
    item, connector = btc_edge_controller('.5', runtime_config_managed=True, mm_session_id='mm', mm_generation=1)
    item.admit_session('mm', 1)
    item.executors_info = retiring_quotes(reserved)
    proposals = [a.executor_config for a in item.create_actions_proposal()]
    assert {c.side for c in proposals} == {TradeType.BUY, TradeType.SELL}
    assert sum(c.entry_price * c.amount for c in proposals) + Decimal(reserved) * 2 <= 100
    for config in proposals:
        assert config.amount >= connector.trading_rules['BTC-USDT'].min_order_size
        queued = config.model_copy(update={'controller_id': item.config.id})
        assert item.prepare_entry_order(queued) == queued


@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('change', ['balance', 'allocation', 'recovery', 'partial_balance'])
def test_dispatch_revalidates_the_same_constraints_as_proposal(monkeypatch, side, change):
    from hummingbot.core import order_submission_guard

    item, connector = btc_edge_controller('.5', runtime_config_managed=True, mm_session_id='mm', mm_generation=1)
    item.admit_session('mm', 1)
    retiring = retiring_quotes('50')
    item.executors_info = retiring[:1]
    original = next(a.executor_config for a in item.create_actions_proposal() if a.executor_config.side == side)
    queued = original.model_copy(update={'controller_id': item.config.id})
    if change == 'allocation':
        item.executors_info = retiring
    elif change == 'recovery':
        monkeypatch.setattr(order_submission_guard, 'recovery_side_permitted', lambda *_: False)
    else:
        remaining = Decimal('0') if change == 'balance' else Decimal('.00008')
        connector.get_available_balance.side_effect = lambda asset: remaining * queued.entry_price if asset == 'USDT' else remaining
    result = item.prepare_entry_order(queued)
    if change == 'partial_balance':
        assert result is not None and Decimal('.00002') <= result.amount <= remaining < queued.amount
    else:
        assert result is None


def test_spot_inventory_headroom_limits_size_at_proposal_and_dispatch():
    item, _ = btc_edge_controller('.5', runtime_config_managed=True, mm_session_id='mm', mm_generation=1)
    item.admit_session('mm', 1)
    item.executors_info = retiring_quotes('40')
    long, _ = item._exposure()
    item.config.max_base_inventory = long + Decimal('.00008')
    buy, = [a.executor_config for a in item.create_actions_proposal() if a.executor_config.side == TradeType.BUY]
    assert buy.amount == Decimal('.00008')
    item.config.max_base_inventory = long + Decimal('.00004')
    queued = buy.model_copy(update={'controller_id': item.config.id})
    assert item.prepare_entry_order(queued).amount == Decimal('.00004')
    item.config.max_base_inventory = long + Decimal('.00001')
    assert item.prepare_entry_order(queued) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
async def test_native_gate_rechecks_without_resizing_or_double_counting(monkeypatch, side):
    from test.hummingbot.cli.test_mm_service import setup_host

    from hummingbot.core.data_type.common import OrderType, PositionAction
    from hummingbot.core.order_submission_guard import session_order_scope

    item, connector = btc_edge_controller('.5', runtime_config_managed=True, mm_session_id='mm', mm_generation=1)
    item.admit_session('mm', 1)
    item.executors_info = retiring_quotes('40')
    entry = next(a.executor_config for a in item.create_actions_proposal() if a.executor_config.side == side)
    entry.controller_id = item.config.id
    item.executors_info.append(SimpleNamespace(id=entry.id, is_active=True, is_trading=False,
                                               config=entry, custom_info={'level_id': entry.level_id}))
    connector.name = 'okx'
    order = SimpleNamespace(client_order_id='pending', trading_pair=entry.trading_pair, trade_type=side,
                            amount=entry.amount, price=entry.entry_price, position=PositionAction.OPEN,
                            order_type=OrderType.LIMIT_MAKER)
    host, _, _ = await setup_host()
    monkeypatch.setattr(host, '_mm_controllers', lambda: [item])
    monkeypatch.setattr(host, 'mm_runtime_ready', lambda **kwargs: True)
    scope = entry.model_dump(mode='json')
    for field, value in [('connector_name', 'other'), ('trading_pair', 'ETH-USDT'), ('side', None),
                         ('entry_price', '1'), ('amount', '0')]:
        with session_order_scope('mm', 1, level_id=entry.level_id, executor={**scope, field: value}):
            assert not host.mm_runtime_order_ready(connector, order), field
    with session_order_scope('mm', 1, level_id=entry.level_id, executor=scope):
        assert host.mm_runtime_order_ready(connector, order)
        connector.get_available_balance.side_effect = lambda _: Decimal('.00004')
        assert not host.mm_runtime_order_ready(connector, order)
        assert order.amount == entry.amount


def working_spot_quote(connector, side, index, notional):
    from hummingbot.core.data_type.common import OrderType
    from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState

    level = f'{side.name.lower()}_{index}'
    price = Decimal(63000 - index if side == TradeType.BUY else 64000 + index)
    pair = 'BTC-USDT'
    amount = connector.quantize_order_amount(pair, Decimal(notional) / price)
    config = SimpleNamespace(id=level, trading_pair=pair, side=side, level_id=level, amount=amount, entry_price=price)
    connector.in_flight_orders[level] = InFlightOrder(
        level, pair, OrderType.LIMIT_MAKER, side, amount, 999, price, 'ack-' + level, OrderState.OPEN)
    return SimpleNamespace(id=level, is_active=True, is_trading=False, status=RunnableStatus.RUNNING, close_type=None,
                           custom_info={'level_id': level, 'order_ids': [level]}, config=config)


@pytest.mark.parametrize('working_buy,working_sell', [('1.32', '94.84'), ('94.84', '1.32')])
def test_managed_refill_reserves_room_for_both_sides_with_existing_quotes(working_buy, working_sell):
    item, connector = btc_edge_controller('.5', runtime_config_managed=True, mm_session_id='mm', mm_generation=1)
    item.admit_session('mm', 1)
    item.executors_info = [working_spot_quote(connector, TradeType.BUY, 1, working_buy),
                           working_spot_quote(connector, TradeType.SELL, 1, working_sell)]
    proposals = [a.executor_config for a in item.create_actions_proposal()]
    assert {c.side for c in proposals} == {TradeType.BUY, TradeType.SELL}
    assert item._reserved_quote() + sum(c.entry_price * c.amount for c in proposals) <= 100
    for config in proposals:
        assert config.amount >= connector.trading_rules['BTC-USDT'].min_order_size
        queued = config.model_copy(update={'controller_id': item.config.id})
        assert item.prepare_entry_order(queued) == queued


@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('occupied,levels', [('47.42', [0, 2]), ('48.4', [0]), ('49', [])])
def test_two_fills_on_one_side_share_remaining_allocation_with_a_live_peer(side, occupied, levels):
    item, connector = btc_edge_controller('.5', runtime_config_managed=True, mm_session_id='mm', mm_generation=1,
                                          **{side.name.lower() + '_spreads': [.001, .002, .004]})
    item.admit_session('mm', 1)
    other = TradeType.SELL if side == TradeType.BUY else TradeType.BUY
    item.executors_info = [working_spot_quote(connector, side, 1, '1.32'),
                           working_spot_quote(connector, other, 0, occupied),
                           working_spot_quote(connector, other, 1, occupied)]
    proposals = [a.executor_config for a in item.create_actions_proposal()]
    assert [c.level_id for c in proposals] == [f'{side.name.lower()}_{index}' for index in levels]
    assert item._reserved_quote() + sum(c.entry_price * c.amount for c in proposals) <= 100
    assert all(c.amount >= connector.trading_rules['BTC-USDT'].min_order_size for c in proposals)


@pytest.mark.parametrize('pct,side,reason', [
    ('.47999', 'SELL', 'suppressed'), ('.48', 'SELL', 'suppressed'), ('.48001', 'SELL', 'below_minimum'),
    ('.51999', 'BUY', 'below_minimum'), ('.52', 'BUY', 'suppressed'), ('.52001', 'BUY', 'suppressed'),
])
def test_inventory_edge_explains_missing_side_in_the_same_proposal(pct, side, reason):
    from hummingbot.cli.admin_models import QuoteSideActivity
    from hummingbot.core.mm_quote_activity import quote_activity
    from hummingbot.core.overview_coverage import eligibility_evidence

    # On the lower edge a SELL top-up would leave both BUY levels below the minimum.
    weights = dict(buy_amounts_pct=[.75, .75], sell_amounts_pct=[49.25, 49.25]) if side == 'SELL' else {}
    item, _ = btc_edge_controller(pct, runtime_config_managed=True, mm_session_id='mm', mm_generation=1, **weights)
    item.admit_session('mm', 1)
    actions = item.create_actions_proposal()
    assert actions and all(a.executor_config.side.name != side for a in actions)
    proposal = item.quote_diagnostics
    assert proposal['reasons'][side] == [f'inventory_skew_{side.lower()}_{reason}']
    observation = dict(valid=True, eligible=True, slo_scope_valid=True, session_admitted=True, connector='okx',
                       bid_ids=[], ask_ids=[], proposal=proposal, pair='BTC-USDT',
                       pending_orders={side: dict(submission_pending=0, cancel_confirmation=0)})
    assert eligibility_evidence(observation, now=1000, running=True) == ('inventory', None)
    activity = quote_activity(observation, now=1000, previous=None, delta=0, continuous=False, monitoring=True, warning_seconds=20)
    sizing = QuoteSideActivity.model_validate(activity['sides'][side]).diagnosis.skew_sizing
    expected = Decimal('0') if reason == 'suppressed' else Decimal('.025' if side == 'BUY' else '.04925')
    assert abs(sizing.budget_quote - expected) < Decimal('1e-12')
    assert sizing.minimum_base == Decimal('.00002')
    assert Decimal('1.26') < sizing.minimum_quote < Decimal('1.30')
    assert sizing.minimum_quote == sizing.minimum_base * sizing.price
    assert sizing.budget_quote < sizing.minimum_quote


def test_sell_size_rejection_requires_a_valid_pre_skew_level_like_buy():
    item, connector = btc_edge_controller('.49')
    rule = connector.trading_rules['BTC-USDT']
    rule.min_base_amount_increment = Decimal(0)
    assert item._skew_size_reason(TradeType.SELL, 'sell_0', rule, Decimal(64000),
                                  Decimal('.000001'), Decimal(0)) == 'order_size_rejected'


def test_skew_evidence_prices_the_cheapest_actual_lot_and_expires_with_the_proposal():
    item, connector = btc_edge_controller('.5199', runtime_config_managed=True, mm_session_id='mm', mm_generation=1)
    item.admit_session('mm', 1)
    rule = connector.trading_rules['BTC-USDT']
    rule.min_notional_size = Decimal('2')
    item.update_reference()
    item.create_actions_proposal()
    sizing = item.quote_diagnostics['skew_sizing']['BUY']
    minimum, price = Decimal(sizing['minimum_base']), Decimal(sizing['price'])
    assert minimum > rule.min_order_size
    assert (minimum - rule.min_base_amount_increment) * price < rule.min_notional_size <= minimum * price
    assert Decimal(sizing['minimum_quote']) == minimum * price
    item.processed_data['ready'] = False
    item.create_actions_proposal()
    assert 'skew_sizing' not in item.quote_diagnostics
