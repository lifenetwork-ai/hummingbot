import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from controllers.market_making.life_mm import LifeMMConfig, LifeMMController
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.core.data_type.common import OrderType, PositionMode, PositionSide, TradeType
from hummingbot.core.data_type.order_book import OrderBook
from hummingbot.core.data_type.order_book_row import OrderBookRow
from hummingbot.core.data_type.trade_fee import DeductedFromReturnsTradeFee
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import CloseType


def configuration(**updates):
    values = dict(id="life-spot", min_price="0.01", max_price="1", initial_anchor="0.1",
                  max_base_inventory="10000", max_long_base="10000", max_short_base="10000",
                  max_gross_base="15000", buy_spreads=[0.01], sell_spreads=[0.01])
    values.update(updates)
    return LifeMMConfig(**values)


def make_controller(config):
    provider = MagicMock()
    provider.time.return_value = 1000
    prices = {"LIFE-USDT": Decimal("0.1"), "BTC-USDT": Decimal("100"), "ETH-USDT": Decimal("10")}
    provider.get_price_by_type.side_effect = lambda connector, pair, *args: prices[pair]
    provider.get_order_book.side_effect = lambda connector, pair: SimpleNamespace(snapshot_uid=1000, last_diff_uid=1000)
    provider.get_connector_with_fallback.return_value.order_books = {
        pair: SimpleNamespace(snapshot_uid=1000, last_diff_uid=1000) for pair in prices
    }
    connector = provider.get_connector_with_fallback.return_value
    connector.get_fee.return_value = DeductedFromReturnsTradeFee()
    connector.trading_rules = {pair: TradingRule(pair) for pair in prices}
    if config.runtime_config_managed:
        connector.get_order_price_quantum.return_value = Decimal('0.00000001')
        connector.quantize_order_price.side_effect = lambda pair, value: value
        connector.quantize_order_amount.side_effect = lambda pair, value: value
    connector._set_position_mode_lock = asyncio.Lock()
    connector._fetch_account_position_mode = AsyncMock(return_value=PositionMode.ONEWAY)
    connector.account_positions = {}
    if config.connector_name == 'okx_perpetual':
        connector.position_mode = PositionMode.HEDGE
        connector.position_snapshot_times = {config.trading_pair: 1000}
        connector.position_absence_times = {(config.trading_pair, side): 1000 for side in (PositionSide.LONG, PositionSide.SHORT)}
        connector.position_observations = {}
    connector.in_flight_orders = {}
    balances = {"LIFE": Decimal("1000"), "USDT": Decimal("1000")}
    connector.get_balance.side_effect = lambda asset: balances[asset]
    connector.get_available_balance.side_effect = lambda asset: balances[asset]
    return LifeMMController(config, provider, asyncio.Queue()), prices


@pytest.mark.asyncio
async def test_public_session_revocation_is_idempotent_and_identity_still_fences_admission():
    controller, _ = make_controller(configuration(runtime_config_managed=True, mm_session_id='session', mm_generation=2))
    await controller.update_processed_data()
    assert not controller.session_admitted
    controller.admit_session('session', 2)
    assert controller.session_admitted and controller.create_actions_proposal()
    controller.revoke_session()
    controller.revoke_session()
    assert not controller.session_admitted and controller.create_actions_proposal() == []
    with pytest.raises(ValueError, match='identity'):
        controller.admit_session('session', 1)
    assert not controller.session_admitted


@pytest.mark.asyncio
@pytest.mark.parametrize('wake', ['wallet', 'publication', 'cancel'])
async def test_disputed_spot_budget_wakes_on_signed_progress_without_granting_permission(monkeypatch, wake):
    from controllers.market_making import life_mm

    controller, _ = make_controller(configuration(runtime_config_managed=True, mm_session_id='session', mm_generation=1))
    connector = controller.market_data_provider.get_connector_with_fallback('okx')
    controller.update_interval = 60
    controller.admit_session('session', 1)
    await controller.update_processed_data()
    controller._executor_progress.clear()
    base, quote = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(life_mm, 'entry_funds', MagicMock(side_effect=ValueError))
    monkeypatch.setattr('hummingbot.connector.okx_account_observations.pending_wallet_rechecks',
                        lambda market, pair, *, for_retention: (base, quote) if for_retention else ())
    assert controller.create_actions_proposal() == []
    assert 'account_balance_unavailable' in controller._quote_diagnostics['reasons']['BUY']
    waiting = asyncio.create_task(controller._wait_for_control_tick())
    base.set()
    await asyncio.sleep(0)
    assert not waiting.done()
    if wake == 'cancel':
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
    else:
        (quote if wake == 'wallet' else controller._executor_progress).set()
        await asyncio.wait_for(waiting, 1)
        assert controller.create_actions_proposal() == []
    assert not connector.in_flight_orders
    assert not quote._waiters and not controller._executor_progress._waiters


@pytest.mark.asyncio
async def test_strict_managed_guard_reevaluates_at_its_recovery_deadline(monkeypatch):
    from test.hummingbot.strategy_v2.controllers.test_quote_guard import observation

    from controllers.market_making import life_mm

    controller, _ = make_controller(configuration(runtime_config_managed=True, mm_session_id='session', mm_generation=1,
                                                  quote_guards=dict(enabled=True, max_deviation_bps='200',
                                                                    resume_deviation_bps='100', recovery_delay_seconds='5')))
    current = 10.0
    monkeypatch.setattr(life_mm, 'time', SimpleNamespace(monotonic=lambda: current))
    intervals = []

    async def timeout(awaitable, timeout):
        awaitable.close()
        intervals.append(timeout)
        raise TimeoutError()

    monkeypatch.setattr(life_mm.asyncio, 'wait_for', timeout)
    first = observation()
    reference = first.market_mid
    assert not controller._evaluate_guard(first, reference, True)['ready']
    current = 14.75
    assert not controller._evaluate_guard(observation(timestamp=1004, now=1004), reference, True)['ready']
    await controller._wait_for_control_tick()
    assert intervals == [.25]
    current = 15
    # The controller must run again immediately if its work crossed the deadline.
    await controller._wait_for_control_tick()
    assert intervals == [.25]
    # A current, still-fresh book qualifies at the deadline after two samples.
    # A final authority check cannot advance recovery on its own.
    latest = observation(timestamp=1004, now=1005)
    assert not controller._evaluate_guard(latest, reference, False)['ready']
    assert controller._evaluate_guard(latest, reference, True)['ready']
    await controller._wait_for_control_tick()
    assert intervals[-1] == controller.update_interval
    assert not controller._executor_progress.is_set()
    # A final authority check can discover invalid data between controller
    # ticks. Wake the loop to cancel and resample without qualifying here.
    assert not controller._evaluate_guard(observation(timestamp=980), reference, False)['ready']
    assert controller._executor_progress.is_set()
    controller._executor_progress.clear()
    assert not controller._evaluate_guard(observation(timestamp=980), reference, False)['ready']
    assert not controller._executor_progress.is_set()


@pytest.mark.asyncio
async def test_managed_guard_checks_newer_books_quickly_after_own_depth_skew(monkeypatch):
    from test.hummingbot.strategy_v2.controllers.test_quote_guard import observation, order

    from controllers.market_making import life_mm

    controller, _ = make_controller(configuration(runtime_config_managed=True, mm_session_id='session', mm_generation=1,
                                                  quote_guards=dict(enabled=True, max_deviation_bps='200',
                                                                    resume_deviation_bps='100', recovery_delay_seconds='5')))
    current = 10.0
    monkeypatch.setattr(life_mm, 'time', SimpleNamespace(monotonic=lambda: current))
    intervals = []

    async def timeout(awaitable, timeout):
        awaitable.close()
        intervals.append(timeout)
        raise TimeoutError()

    monkeypatch.setattr(life_mm.asyncio, 'wait_for', timeout)
    reference = Decimal('100')
    controller._evaluate_guard(observation(), reference, True)
    current = 15.0
    assert controller._evaluate_guard(observation(timestamp=1001, now=1001), reference, True)['ready']
    assert not controller._evaluate_guard(observation([order(price='100')], bids=[(99, 100)], timestamp=1002, now=1002),
                                          reference, True)['ready']
    await controller._wait_for_control_tick()
    assert intervals[-1] < controller.update_interval / 2

    # Reinterpreting the same book after a private-order update earns no sample.
    current += intervals[-1]
    same_book = observation(timestamp=1002, now=1002)
    assert controller._evaluate_guard(same_book, reference, True)['recovery_valid_samples'] == 0
    first_new_book = observation(timestamp=1003, now=1003)
    assert not controller._evaluate_guard(first_new_book, reference, True)['ready']
    await controller._wait_for_control_tick()
    assert intervals[-1] < controller.update_interval / 2
    current += intervals[-1]
    second_new_book = observation(timestamp=1004, now=1004)
    assert controller._evaluate_guard(second_new_book, reference, True)['ready']
    assert current - 15.0 <= .25
    await controller._wait_for_control_tick()
    assert intervals[-1] == controller.update_interval

    assert not controller._evaluate_guard(observation([order(price='100')], bids=[(99, 100)], timestamp=1005, now=1005),
                                          reference, True)['ready']
    current += 2
    await controller._wait_for_control_tick()
    assert intervals[-1] == controller.update_interval


@pytest.mark.asyncio
async def test_preparing_shared_anchors_copies_the_basket_without_admitting_quotes():
    config = configuration(runtime_config_managed=True, mm_session_id='session', mm_generation=1, scenario='follow_market',
                           references=[{'pair': 'BTC-USDT', 'weight': '1'}])
    first, _ = make_controller(config)
    second, prices = make_controller(config)
    sources = first.prepare_session_anchors()
    assert sources == {'BTC-USDT': Decimal('100')}
    prices['BTC-USDT'] = Decimal('110')
    copied = second.prepare_session_anchors(sources)
    assert second.processed_data['reference_price'] == Decimal('0.11')
    assert not first.session_admitted and not second.session_admitted
    copied['BTC-USDT'] = Decimal('999')
    sources['BTC-USDT'] = Decimal('888')
    assert first.reference_state()['sources'] == second.reference_state()['sources'] == {'BTC-USDT': '100'}
    prices.pop('BTC-USDT')
    assert second.prepare_session_anchors() is None
    with pytest.raises(ValueError, match='not ready'):
        second.reference_state()


@pytest.mark.asyncio
async def test_spot_outflow_rejection_skips_buy_proposals_but_keeps_funded_sells(monkeypatch):
    controller, _ = make_controller(configuration(runtime_config_managed=True))
    await controller.update_processed_data()
    import hummingbot.core.order_submission_guard as gates
    monkeypatch.setattr(gates, "postgres_requested", lambda: True)
    preview = MagicMock(return_value=(None, "spot_outflow_limit", None))
    monkeypatch.setattr(gates, "_guard", SimpleNamespace(spot_outflow=SimpleNamespace(preview_candidate=preview)))
    actions = controller.create_actions_proposal()
    assert actions and all(action.executor_config.side == TradeType.SELL for action in actions)
    preview.assert_called()


@pytest.mark.asyncio
async def test_weighted_returns_use_saved_life_and_source_anchors():
    config = configuration(scenario="follow_market", references=[
        {"pair": "BTC-USDT", "weight": "0.6"}, {"pair": "ETH-USDT", "weight": "0.4"}])
    controller, prices = make_controller(config)
    await controller.update_processed_data()
    prices.update({"BTC-USDT": Decimal("110"), "ETH-USDT": Decimal("9"), "LIFE-USDT": Decimal("0.5")})
    await controller.update_processed_data()
    assert controller.processed_data["reference_price"] == Decimal("0.102")


@pytest.mark.asyncio
async def test_sideways_keeps_its_anchor():
    controller, prices = make_controller(configuration())
    await controller.update_processed_data()
    prices["LIFE-USDT"] = Decimal("0.5")
    await controller.update_processed_data()
    assert controller.processed_data["reference_price"] == Decimal("0.1")


@pytest.mark.parametrize("updates", [
    {"quote_guards": {"enabled": True}},
    {"quote_guards": {"enabled": True, "max_deviation_bps": "100", "resume_deviation_bps": "50"},
     "max_data_age_seconds": "31"},
    {"sideways_range": {"lower_price": ".09", "upper_price": ".11", "resume_lower_price": ".095", "resume_upper_price": ".105"}},
])
def test_guard_configuration_rejects_missing_thresholds_uncovered_cache_age_or_disabled_range(updates):
    with pytest.raises(ValidationError):
        configuration(**updates)


@pytest.mark.asyncio
async def test_enabled_guard_waits_for_control_samples_and_never_uses_initial_anchor_to_bypass_empty_book(monkeypatch):
    controller, _ = make_controller(configuration(quote_guards=dict(
        enabled=True, max_deviation_bps="200", resume_deviation_bps="100", recovery_delay_seconds="2")))
    book = OrderBook()
    book.apply_snapshot([], [], 1000)
    controller.market_data_provider.get_order_book.return_value = book
    controller.market_data_provider.get_order_book.side_effect = None
    now = [0]
    monkeypatch.setattr("controllers.market_making.life_mm.time.monotonic", lambda: now[0])
    await controller.update_processed_data()
    assert not controller.processed_data["ready"]
    assert controller.processed_data["reason"] == "market_price_unavailable"
    assert controller._life_anchor is None
    book.apply_snapshot([OrderBookRow(.099, 100, 1001)], [OrderBookRow(.101, 100, 1001)], 1001)
    controller.market_data_provider.time.return_value = 1001
    controller.market_data_provider.get_connector_with_fallback.return_value.trading_rules = {}
    # Restore metadata, while the known-order quantity minimum remains realistic.
    from types import SimpleNamespace
    connector = controller.market_data_provider.get_connector_with_fallback.return_value
    connector.name = "okx"
    connector.trading_rules = {"LIFE-USDT": SimpleNamespace(min_order_size=Decimal(".001"), min_base_amount_increment=Decimal(".001"))}
    connector._order_tracker = SimpleNamespace(cached_orders={}, lost_orders={})
    now[0] = 1
    await controller.update_processed_data()
    for _ in range(30):
        now[0] = 100
        controller.update_reference()
    assert not controller.processed_data["ready"]
    book.apply_snapshot([OrderBookRow(.099, 100, 1003)], [OrderBookRow(.101, 100, 1003)], 1003)
    controller.market_data_provider.time.return_value = 1003
    now[0] = 3
    await controller.update_processed_data()
    assert controller.processed_data["ready"]
    assert controller._life_anchor == Decimal(".1")


@pytest.mark.parametrize("updates", [
    {"scenario": "follow_market"},
    {"scenario": "sideways", "references": [{"pair": "BTC-USDT", "weight": "1"}]},
    {"scenario": "follow_token", "references": [{"pair": "BTC-USDT", "weight": "0.5"}, {"pair": "ETH-USDT", "weight": "0.5"}]},
    {"scenario": "follow_market", "references": [{"pair": "BTC-USDT", "weight": "0.9"}]},
    {"scenario": "follow_market", "references": [{"pair": "BTC-USDT", "weight": "0.5"}, {"pair": "BTC-USDT", "weight": "0.5"}]},
    {"scenario": "follow_token", "references": [{"pair": "BTC-USDC", "weight": "1"}]},
    {"scenario": "follow_token", "references": [{"pair": "BTC-USDT", "weight": "NaN"}]},
    {"scenario": "follow_token", "references": [{"pair": "BTC-USDT", "weight": "-1"}]},
    {"min_price": "2", "max_price": "1"},
    {"position_mode": PositionMode.ONEWAY},
    {"skip_rebalance": False},
    {"time_limit": 60},
    {"stop_loss": "0.1"},
    {"leverage": 2},
])
def test_invalid_or_unsafe_configuration_is_rejected(updates):
    with pytest.raises(ValidationError):
        configuration(**updates)


def test_entries_are_explicitly_post_only_and_no_automatic_market_exits():
    config = configuration()
    assert config.triple_barrier_config.open_order_type == OrderType.LIMIT_MAKER
    assert config.triple_barrier_config.stop_loss is None
    assert config.triple_barrier_config.time_limit is None
    assert config.skip_rebalance


def test_repeated_reference_checks_preserve_composed_spread_multiplier():
    controller, _ = make_controller(configuration())
    controller.processed_data["spread_multiplier"] = Decimal("2")
    for _ in range(5):
        controller.update_reference()
    assert controller.processed_data["spread_multiplier"] == Decimal("2")
    assert controller.get_price_and_amount("buy_0")[0] == Decimal(".098")


def test_repeated_quote_checks_reuse_unchanged_ladder_and_validate_new_inputs():
    levels = [level / 1000 for level in range(1, 11)]
    controller, prices = make_controller(configuration(
        scenario="follow_market", references=[{"pair": "BTC-USDT", "weight": "1"}],
        buy_spreads=levels, sell_spreads=levels))
    controller.quote_price_valid = MagicMock(wraps=controller.quote_price_valid)

    for _ in range(3):
        controller.update_reference()
        assert controller.processed_data["ready"]
    assert controller.quote_price_valid.call_count == 20

    prices["BTC-USDT"] = Decimal("101")
    controller.update_reference()
    assert controller.processed_data["reference_price"] == Decimal(".101")
    assert controller.quote_price_valid.call_count == 40

    controller.config.max_price = Decimal(".1015")
    controller.update_reference()
    assert controller.processed_data["reason"] == "quote_out_of_bounds"

    controller.config.max_price = Decimal("1")
    controller.market_data_provider.time.return_value = 1100
    controller.update_reference()
    assert controller.processed_data["reason"].startswith("stale_reference")


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["follow_market", "follow_token"])
async def test_single_pair_follow_modes_are_equivalent(scenario):
    controller, prices = make_controller(configuration(
        scenario=scenario, references=[{"pair": "ETH-USDT", "weight": "1"}]))
    await controller.update_processed_data()
    prices["ETH-USDT"] = Decimal("12")
    await controller.update_processed_data()
    assert controller.processed_data["reference_price"] == Decimal("0.12")


@pytest.mark.asyncio
async def test_stale_basket_member_cancels_quotes_even_if_provider_unready():
    controller, _ = make_controller(configuration(
        scenario="follow_market", references=[{"pair": "BTC-USDT", "weight": "1"}]))
    await controller.update_processed_data()
    controller.executors_info = [SimpleNamespace(id="open", is_active=True)]
    controller.market_data_provider.get_order_book.return_value = SimpleNamespace(snapshot_uid=980, last_diff_uid=980)
    controller.market_data_provider.get_order_book.side_effect = None
    controller.market_data_provider.ready = False
    await controller.control_task()
    actions = controller.actions_queue.get_nowait()
    assert [action.executor_id for action in actions] == ["open"]
    assert actions[0].keep_position
    assert not controller.processed_data["ready"]
    assert "reference_price" not in controller.processed_data
    await controller.control_task()
    assert controller.actions_queue.empty()


def test_periodic_yaml_reload_does_not_overwrite_api_selection():
    controller, _ = make_controller(configuration(runtime_config_managed=True, total_amount_quote="20"))
    controller.update_config(configuration(total_amount_quote="100"))
    assert controller.config.total_amount_quote == Decimal("20")


def test_controller_discovery_returns_the_life_extension():
    assert configuration().get_controller_class() is LifeMMController


@pytest.mark.asyncio
async def test_refresh_preserves_filled_positions():
    controller, _ = make_controller(configuration(executor_refresh_time=10))
    controller.executors_info = [SimpleNamespace(id="filled", is_active=True, is_trading=True, timestamp=980)]
    actions = controller.executors_to_refresh()
    assert len(actions) == 1
    assert actions[0].executor_id == "filled"
    assert actions[0].keep_position


@pytest.mark.asyncio
async def test_instrument_missing_from_exchange_metadata_cannot_quote():
    controller, _ = make_controller(configuration())
    connector = controller.market_data_provider.get_connector_with_fallback.return_value
    connector.trading_rules = {}
    await controller.update_processed_data()
    assert not controller.processed_data["ready"]


@pytest.mark.asyncio
async def test_perpetual_setup_requires_successful_mode_and_leverage_ack():
    controller, _ = make_controller(configuration(connector_name="okx_perpetual", leverage=2))
    connector = controller.market_data_provider.get_connector_with_fallback.return_value
    connector._trading_pair_position_mode_set = AsyncMock(return_value=(False, "rejected"))
    connector._set_trading_pair_leverage = AsyncMock(return_value=(True, ""))
    with pytest.raises(ValueError, match="rejected"):
        await controller.on_start()
    connector._set_trading_pair_leverage.assert_not_awaited()


@pytest.mark.asyncio
async def test_spot_inventory_cap_blocks_buy_but_keeps_funded_sell():
    controller, _ = make_controller(configuration(max_base_inventory="1000"))
    await controller.update_processed_data()
    actions = controller.create_actions_proposal()
    assert [action.executor_config.side for action in actions] == [TradeType.SELL]


@pytest.mark.asyncio
async def test_perpetual_gross_cap_cannot_be_bypassed_by_offsetting_long_and_short():
    controller, _ = make_controller(configuration(connector_name="okx_perpetual", max_gross_base="1500"))
    controller._account_ready = True
    connector = controller.market_data_provider.get_connector_with_fallback.return_value
    connector.account_positions = {
        "long": SimpleNamespace(trading_pair="LIFE-USDT", position_side=PositionSide.LONG, amount=Decimal("1000")),
        "short": SimpleNamespace(trading_pair="LIFE-USDT", position_side=PositionSide.SHORT, amount=Decimal("-1000")),
    }
    connector.position_observations = {key: dict(margin_mode='cross', observed_at=1000) for key in connector.account_positions}
    controller.market_data_provider.get_order_book.return_value = SimpleNamespace(snapshot_uid=1000000, last_diff_uid=1000000)
    controller.market_data_provider.get_order_book.side_effect = None
    await controller.update_processed_data()
    assert controller.create_actions_proposal() == []


@pytest.mark.asyncio
async def test_pending_executor_entry_is_counted_before_its_order_is_visible():
    controller, _ = make_controller(configuration(max_base_inventory="1700", buy_spreads=[0.01, 0.02]))
    await controller.update_processed_data()
    entry = controller.get_executor_config("buy_0", Decimal("0.099"), Decimal("600"))
    controller.executors_info = [SimpleNamespace(id="pending", is_active=True, is_trading=False, status=RunnableStatus.RUNNING,
                                                 config=entry, custom_info={"level_id": "buy_0"})]
    assert all(action.executor_config.side != TradeType.BUY for action in controller.create_actions_proposal())


@pytest.mark.asyncio
async def test_one_stale_reference_blocks_whole_basket_without_partial_anchors():
    controller, _ = make_controller(configuration(scenario="follow_market", references=[
        {"pair": "BTC-USDT", "weight": "0.6"}, {"pair": "ETH-USDT", "weight": "0.4"}]))
    controller.market_data_provider.get_order_book.side_effect = lambda connector, pair: SimpleNamespace(
        snapshot_uid=980 if pair == "ETH-USDT" else 1000, last_diff_uid=0)
    await controller.update_processed_data()
    assert not controller.processed_data["ready"]
    assert controller._source_anchors == {}
    assert controller.create_actions_proposal() == []


@pytest.mark.asyncio
async def test_perpetual_cannot_quote_before_account_confirmation():
    controller, _ = make_controller(configuration(connector_name="okx_perpetual"))
    await controller.update_processed_data()
    assert controller.create_actions_proposal() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("anchor,expected_ready", [("0.1", True), (None, False)])
async def test_empty_listing_book_requires_explicit_initial_anchor(anchor, expected_ready):
    controller, prices = make_controller(configuration(initial_anchor=anchor))
    book = OrderBook()
    book.apply_snapshot([], [], 1000)
    controller.market_data_provider.get_order_book.side_effect = None
    controller.market_data_provider.get_order_book.return_value = book
    prices["LIFE-USDT"] = Decimal("NaN")
    await controller.update_processed_data()
    assert controller.processed_data["ready"] is expected_ready
    if expected_ready:
        assert controller.processed_data["reference_price"] == Decimal("0.1")


@pytest.mark.asyncio
async def test_initial_anchor_never_bypasses_stale_listing_book():
    controller, prices = make_controller(configuration(initial_anchor="0.1"))
    book = OrderBook()
    book.apply_snapshot([], [], 980)
    controller.market_data_provider.get_order_book.side_effect = None
    controller.market_data_provider.get_order_book.return_value = book
    prices["LIFE-USDT"] = Decimal("NaN")
    await controller.update_processed_data()
    assert not controller.processed_data["ready"]


@pytest.mark.asyncio
async def test_quote_bound_violation_cancels_existing_quotes():
    controller, _ = make_controller(configuration(min_price="0.0995"))
    controller.executors_info = [SimpleNamespace(id="old", is_active=True)]
    await controller.control_task()
    assert not controller.processed_data["ready"]
    assert controller.actions_queue.get_nowait()[0].executor_id == "old"


@pytest.mark.asyncio
async def test_initial_anchor_is_only_a_fallback_when_no_life_mid_exists():
    controller, _ = make_controller(configuration(initial_anchor="0.2"))
    await controller.update_processed_data()
    assert controller.processed_data["reference_price"] == Decimal("0.1")


@pytest.mark.asyncio
async def test_confirmed_hedge_and_leverage_allow_perpetual_quotes():
    controller, _ = make_controller(configuration(connector_name="okx_perpetual", leverage=2))
    connector = controller.market_data_provider.get_connector_with_fallback.return_value
    connector._fetch_account_position_mode.return_value = PositionMode.HEDGE
    connector._set_trading_pair_leverage = AsyncMock(return_value=(True, ""))
    await controller.on_start()
    connector._perpetual_trading.set_leverage.assert_called_once_with("LIFE-USDT", 2)
    controller.market_data_provider.get_order_book.side_effect = None
    controller.market_data_provider.get_order_book.return_value = SimpleNamespace(snapshot_uid=1000000, last_diff_uid=1000000)
    await controller.update_processed_data()
    actions = controller.create_actions_proposal()
    assert len(actions) == 2
    assert all(action.executor_config.leverage == 2 for action in actions)
    assert all(action.executor_config.triple_barrier_config.open_order_type == OrderType.LIMIT_MAKER for action in actions)
    worker = controller._reduction_position_task
    assert worker is not None and not worker.done()
    assert controller._reduction_fee_task is None
    await controller.on_stop()
    assert worker.cancelled() and controller._reduction_position_task is None


@pytest.mark.asyncio
async def test_leverage_rejection_keeps_perpetual_entries_blocked():
    controller, _ = make_controller(configuration(connector_name="okx_perpetual", leverage=2))
    connector = controller.market_data_provider.get_connector_with_fallback.return_value
    connector._fetch_account_position_mode.return_value = PositionMode.HEDGE
    connector._set_trading_pair_leverage = AsyncMock(return_value=(False, "rejected"))
    with pytest.raises(ValueError, match="rejected"):
        await controller.on_start()
    await controller.update_processed_data()
    assert controller.create_actions_proposal() == []


@pytest.mark.asyncio
async def test_market_mode_change_with_positions_is_rejected_before_exchange_mutation():
    controller, _ = make_controller(configuration(connector_name="okx_perpetual"))
    connector = controller.market_data_provider.get_connector_with_fallback.return_value
    connector.account_positions = {"held": object()}
    connector._trading_pair_position_mode_set = AsyncMock()
    with pytest.raises(ValueError, match="existing orders or positions"):
        await controller.on_start()
    connector._trading_pair_position_mode_set.assert_not_awaited()


@pytest.mark.asyncio
async def test_pg_session_must_be_admitted_before_executor_creation_and_scope_is_bound():
    controller, _ = make_controller(configuration(mm_session_id="session-1", mm_generation=4))
    await controller.update_processed_data()
    assert controller.create_actions_proposal() == []
    controller.admit_session("session-1", 4)
    actions = controller.create_actions_proposal()
    assert len(actions) == 2
    assert all(action.executor_config.mm_session_id == "session-1" and action.executor_config.mm_generation == 4
               for action in actions)


@pytest.mark.asyncio
async def test_restart_restores_saved_anchors_before_follow_calculation():
    controller, prices = make_controller(configuration(
        scenario="follow_token", references=[{"pair": "ETH-USDT", "weight": "1"}],
        saved_life_anchor="0.1", saved_source_anchors={"ETH-USDT": "5"}))
    prices["ETH-USDT"] = Decimal("10")
    await controller.update_processed_data()
    assert controller.processed_data["reference_price"] == Decimal("0.2")


@pytest.mark.asyncio
async def test_public_reference_connector_fetches_existing_instrument_metadata():
    controller, _ = make_controller(configuration(
        scenario="follow_token", references=[{"pair": "BTC-USDT", "weight": "1"}]))
    connector = controller.market_data_provider.get_connector_with_fallback.return_value
    connector.is_trading_required = False
    connector._update_trading_rules = AsyncMock()
    controller.market_data_provider.acquire_order_books = AsyncMock(return_value={"BTC-USDT": True})
    await controller.on_start()
    connector._update_trading_rules.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("account_balance", [Decimal("1000"), Decimal("1100")])
async def test_partial_spot_fill_keeps_active_entry_reserved_until_hold(account_balance):
    controller, _ = make_controller(configuration(max_base_inventory="1700", buy_spreads=[0.01, 0.02]))
    await controller.update_processed_data()
    connector = controller.market_data_provider.get_connector_with_fallback.return_value
    connector.get_balance.side_effect = lambda asset: account_balance if asset == "LIFE" else Decimal("1000")
    entry = controller.get_executor_config("buy_0", Decimal("0.099"), Decimal("600"))
    partial = SimpleNamespace(id="partial", is_active=True, is_trading=True, status=RunnableStatus.RUNNING, config=entry,
                              custom_info={"level_id": "buy_0"}, close_type=None, close_timestamp=None)
    controller.executors_info = [partial]
    # A 100-LIFE fill has happened, with 500 still resting. The account snapshot
    # may or may not yet contain the fill; neither case releases the reservation.
    assert all(action.executor_config.side != TradeType.BUY for action in controller.create_actions_proposal())
    assert controller._exposure()[0] == account_balance + Decimal("600")
    # is_active turns false as soon as keep_position begins shutdown, before
    # cancel ACK; the remainder must stay reserved through this window.
    partial.is_active = False
    partial.is_trading = False
    partial.status = RunnableStatus.SHUTTING_DOWN
    partial.close_type = CloseType.POSITION_HOLD
    assert all(action.executor_config.side != TradeType.BUY for action in controller.create_actions_proposal())
    assert controller._exposure()[0] == account_balance + Decimal("600")

    # Cancel ACK and final account state leave the 100-base fill in the balance;
    # the original 600-base reservation must not remain after the hold completes.
    partial.status = RunnableStatus.TERMINATED
    connector.get_balance.side_effect = lambda asset: Decimal("1100") if asset == "LIFE" else Decimal("1000")
    assert controller._exposure()[0] == Decimal("1100")
    assert any(action.executor_config.side == TradeType.BUY for action in controller.create_actions_proposal())


@pytest.mark.asyncio
@pytest.mark.parametrize("side", [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize("account_fill", [Decimal("0"), Decimal("100")])
async def test_partial_perpetual_fill_reserves_full_entry_against_gross_cap(side, account_fill):
    controller, _ = make_controller(configuration(
        connector_name="okx_perpetual", max_gross_base="1500",
        buy_spreads=[0.01, 0.02] if side == TradeType.BUY else [0.01],
        sell_spreads=[0.01, 0.02] if side == TradeType.SELL else [0.01]))
    controller._account_ready = True
    controller.market_data_provider.get_order_book.side_effect = None
    controller.market_data_provider.get_order_book.return_value = SimpleNamespace(snapshot_uid=1000000, last_diff_uid=1000000)
    connector = controller.market_data_provider.get_connector_with_fallback.return_value
    connector.account_positions = {
        "long": SimpleNamespace(trading_pair="LIFE-USDT", position_side=PositionSide.LONG,
                                amount=account_fill if side == TradeType.BUY else Decimal("700")),
        "short": SimpleNamespace(trading_pair="LIFE-USDT", position_side=PositionSide.SHORT,
                                 amount=-account_fill if side == TradeType.SELL else Decimal("-700")),
    }
    connector.position_observations = {key: dict(margin_mode='cross', observed_at=1000) for key in connector.account_positions}
    await controller.update_processed_data()
    level = "buy_0" if side == TradeType.BUY else "sell_0"
    entry = controller.get_executor_config(level, Decimal("0.1"), Decimal("600"))
    partial = SimpleNamespace(id="partial", is_active=True, is_trading=True, status=RunnableStatus.RUNNING,
                              config=entry, custom_info={"level_id": level}, close_type=None, close_timestamp=None)
    controller.executors_info = [partial]
    # Gross exposure must not net opposite positions or discard the 500-base
    # remaining entry merely because its first 100-base partial fill arrived.
    assert controller.create_actions_proposal() == []
    assert sum(controller._exposure()) == Decimal("1300") + account_fill
    partial.is_active = False
    partial.is_trading = False
    partial.status = RunnableStatus.SHUTTING_DOWN
    partial.close_type = CloseType.POSITION_HOLD
    assert controller.create_actions_proposal() == []
    assert sum(controller._exposure()) == Decimal("1300") + account_fill
    partial.status = RunnableStatus.TERMINATED
    connector.account_positions["long" if side == TradeType.BUY else "short"].amount = Decimal("100" if side == TradeType.BUY else "-100")
    assert sum(controller._exposure()) == Decimal("800")
    assert controller.create_actions_proposal()


@pytest.mark.asyncio
async def test_decimal_quote_spreads_respect_exact_price_bounds():
    controller, _ = make_controller(configuration(min_price="0.099", max_price="0.101"))
    await controller.update_processed_data()
    assert controller.processed_data["ready"]
    assert controller.get_price_and_amount("buy_0")[0] == Decimal("0.099")
    assert controller.get_price_and_amount("sell_0")[0] == Decimal("0.101")


class ListingBookReadProbe:
    """Real upstream book with counted projections/rows, no timing assertions."""

    def __init__(self, bid_levels, ask_levels, stamp=1000):
        self.book = OrderBook()
        self.book.apply_snapshot([OrderBookRow(.099 - i * .000001, 1, stamp) for i in range(bid_levels)],
                                 [OrderBookRow(.101 + i * .000001, 1, stamp) for i in range(ask_levels)], stamp)
        self.snapshot_uid = self.last_diff_uid = stamp
        self.snapshot_reads = 0
        self.rows = {'bid': 0, 'ask': 0}

    @property
    def snapshot(self):
        self.snapshot_reads += 1
        return self.book.snapshot

    def bid_entries(self):
        for row in self.book.bid_entries():
            self.rows['bid'] += 1
            yield row

    def ask_entries(self):
        for row in self.book.ask_entries():
            self.rows['ask'] += 1
            yield row


@pytest.mark.parametrize('connector', ['okx', 'okx_perpetual'])
@pytest.mark.parametrize('sizes', [(0, 0), (0, 10000), (10000, 0), (2, 2)])
@pytest.mark.parametrize('prices', [('NaN', 'NaN'), ('.11', '.09')])
def test_initial_anchor_fallback_reads_only_first_rows_without_snapshot(connector, sizes, prices):
    item, _ = make_controller(configuration(connector_name=connector))
    probe = ListingBookReadProbe(*sizes, stamp=1000000 if connector == 'okx_perpetual' else 1000)
    provider = item.market_data_provider
    provider.get_order_book.side_effect = None
    provider.get_order_book.return_value = probe
    provider.get_price_by_type.side_effect = [Decimal(value) for value in prices]
    if 0 in sizes:
        assert item._fresh_price(connector, 'LIFE-USDT', Decimal('.1')) == Decimal('.1')
    else:
        with pytest.raises(ValueError, match='invalid_book'):
            item._fresh_price(connector, 'LIFE-USDT', Decimal('.1'))
    assert probe.snapshot_reads == 0
    assert probe.rows == {'bid': min(sizes[0], 1), 'ask': min(sizes[1], 1)}


@pytest.mark.parametrize('stamp', [980, 1002])
def test_fallback_freshness_failure_precedes_book_reads(stamp):
    item, _ = make_controller(configuration())
    probe = ListingBookReadProbe(0, 1000, stamp)
    item.market_data_provider.get_order_book.side_effect = None
    item.market_data_provider.get_order_book.return_value = probe
    with pytest.raises(ValueError, match='stale_reference'):
        item._fresh_price('okx', 'LIFE-USDT', Decimal('.1'))
    assert probe.snapshot_reads == 0 and probe.rows == {'bid': 0, 'ask': 0}


@pytest.mark.parametrize('valid_price,anchor', [(True, Decimal('.2')), (False, None)])
def test_valid_prices_or_missing_explicit_anchor_need_no_book_projection(valid_price, anchor):
    item, _ = make_controller(configuration())
    probe = ListingBookReadProbe(0, 1000)
    provider = item.market_data_provider
    provider.get_order_book.side_effect = None
    provider.get_order_book.return_value = probe
    provider.get_price_by_type.side_effect = [Decimal('.099'), Decimal('.101')] if valid_price else [Decimal('NaN')] * 2
    if valid_price:
        assert item._fresh_price('okx', 'LIFE-USDT', anchor) == Decimal('.100')
    else:
        with pytest.raises(ValueError, match='invalid_book'):
            item._fresh_price('okx', 'LIFE-USDT', anchor)
    assert probe.snapshot_reads == 0 and probe.rows == {'bid': 0, 'ask': 0}


@pytest.mark.parametrize('failed_side', ['bid_entries', 'ask_entries'])
def test_anchor_does_not_hide_failure_reading_either_side_even_if_other_side_empty(monkeypatch, failed_side):
    item, _ = make_controller(configuration())
    probe = ListingBookReadProbe(0, 0)
    provider = item.market_data_provider
    provider.get_order_book.side_effect = None
    provider.get_order_book.return_value = probe
    provider.get_price_by_type.side_effect = [Decimal('NaN')] * 2

    def failed():
        raise OSError('synthetic unreadable book')

    monkeypatch.setattr(probe, failed_side, failed)
    # Apply the same fault to the old full-snapshot projection, so both
    # implementations must propagate the underlying read failure.

    def snapshot(self):
        return list(self.bid_entries()), list(self.ask_entries())

    monkeypatch.setattr(ListingBookReadProbe, 'snapshot', property(snapshot))
    with pytest.raises(OSError, match='synthetic unreadable book'):
        item._fresh_price('okx', 'LIFE-USDT', Decimal('.1'))


@pytest.mark.asyncio
async def test_spot_own_depth_wakes_on_new_books_without_granting_a_sample():
    from test.hummingbot.strategy_v2.controllers.test_quote_guard import order, ready_guard

    from hummingbot.connector.exchange.okx.okx_api_order_book_data_source import OkxSpotOrderBook
    from hummingbot.core.data_type.order_book_message import OrderBookMessage, OrderBookMessageType
    from hummingbot.strategy_v2.utils.quote_guard import observe_market

    controller, _ = make_controller(configuration(runtime_config_managed=True, mm_session_id='session', mm_generation=1))
    book = OkxSpotOrderBook()
    connector = SimpleNamespace(name='okx', in_flight_orders={'own': order(price='100')})

    def evaluate():
        observed = observe_market(connector, book, 'LIFE-USDT', now=book.last_applied_timestamp,
                                  max_age_seconds=1, max_levels=5, max_orders=20)
        return controller._evaluate_guard(observed, Decimal('100'), True)

    controller.market_data_provider.get_order_book.side_effect = lambda *_: book
    controller._quote_guard = guard = ready_guard()
    controller.update_interval = controller.OWN_DEPTH_RECHECK_INTERVAL = 60
    controller.OWN_DEPTH_RECHECK_WINDOW = 60
    levels = dict(trading_pair='LIFE-USDT', update_id=1003, bids=[(99, 20)], asks=[(101, 20)])
    book.restore_from_snapshot_and_diffs(OrderBookMessage(OrderBookMessageType.SNAPSHOT, levels, 1003.1), [])
    assert not evaluate()['ready']
    connector.in_flight_orders.clear()
    assert guard.recovering_own_depth
    controller._executor_progress.clear()
    waiting = asyncio.create_task(controller._wait_for_control_tick())
    await asyncio.sleep(0)
    book.apply_diff_message(OrderBookMessage(OrderBookMessageType.DIFF, levels, 1003.1))
    assert not controller._executor_progress.is_set()
    book.apply_diff_message(OrderBookMessage(OrderBookMessageType.DIFF, levels, 1003.2))
    await asyncio.wait_for(waiting, 1)
    assert guard.blocked and guard.valid_samples == 0
    controller._executor_progress.clear()
    assert not evaluate()['ready']
    # A canceled controller must not be retained by the next public update.
    waiting = asyncio.create_task(controller._wait_for_control_tick())
    await asyncio.sleep(0)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    book.restore_from_snapshot_and_diffs(OrderBookMessage(OrderBookMessageType.SNAPSHOT, levels, 1003.3), [])
    assert not controller._executor_progress.is_set()
    # Book advanced between evaluation and wait. Do not miss that wakeup.
    await asyncio.wait_for(controller._wait_for_control_tick(), 1)
    assert guard.blocked and guard.valid_samples == 1
    assert evaluate()['ready']


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [False, True])
async def test_sideways_drift_reports_one_excursion_until_guard_recovers(monkeypatch, caplog, stop):
    import json

    from hummingbot.logger.service_logging import ServiceFormatter
    from hummingbot.strategy_v2.utils.quote_guard import MarketObservation

    caplog.set_level("INFO")
    controller, _ = make_controller(configuration(quote_guards=dict(
        enabled=True, max_deviation_bps="200", resume_deviation_bps="100", recovery_delay_seconds="2")))
    anchor = controller._life_anchor = Decimal(".1")
    now = 0
    monkeypatch.setattr("controllers.market_making.life_mm.time.monotonic", lambda: now)

    def sample(price):
        observation = MarketObservation(Decimal(price), 1000 + now, 1000 + now, (now,))
        return controller._evaluate_guard(observation, anchor, True)

    for now in (0, 2):
        status = sample(".1")
    assert status["ready"]
    for now in (3, 4, 550):
        assert sample(".11")["reason_code"] == "reference_deviation"
    now = 551
    assert sample(".1015")["reason_code"] == "guard_recovering"
    now = 552
    assert not sample(".1")["ready"]
    now = 554
    if stop:
        await controller.on_stop()
    else:
        assert sample(".1")["ready"]
    assert controller._life_anchor == anchor
    opened, closed = [json.loads(ServiceFormatter("json", {}).format(r)) for r in caplog.records
                      if getattr(r, "event", None) == "mm_reference_deviation"]
    assert opened["reason_code"] == "reference_deviation"
    assert Decimal(opened["reference_price"]) == anchor and Decimal(opened["market_mid"]) == Decimal(".11")
    assert Decimal(opened["deviation_bps"]) > Decimal(opened["max_deviation_bps"]) == 200
    assert Decimal(opened["resume_deviation_bps"]) == 100
    assert closed["reason_code"] == ("controller_stopped" if stop else "guard_recovered")
    assert closed["duration_ms"] == 551000
