"""Optional spreads reuse fee conversion, NATR and the existing controller."""
import json
import random
from collections import deque
from decimal import Decimal
from test.hummingbot.strategy_v2.controllers.test_life_mm import configuration, make_controller
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
import pytest

from hummingbot.core import engine_diagnostics, order_submission_guard
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount
from hummingbot.core.web_assistant.connections.data_types import RESTMethod
from hummingbot.strategy_v2.utils.mm_spread import SpreadPolicy, SpreadPolicyConfig, natr_value


def feed(rows=20, *, now=1200, width=.002):
    return SimpleNamespace(interval_in_seconds=60, _candles=deque([
        [now - (rows - i) * 60, .1, .1 + width, .1 - width, .1, 100, 0, 0, 0, 0]
        for i in range(rows)], maxlen=200))


def dynamic(**values):
    return SpreadPolicyConfig(volatility={**dict(enabled=True, length=5, target_natr='.01',
                                                 min_multiplier='.5', max_multiplier='3'), **values})


@pytest.mark.parametrize('length', [2, 5, 14, 100])
def test_natr_matches_pandas_ta_for_valid_candle_windows(length):
    import pandas_ta as ta

    rng = random.Random(1749)
    candles = []
    for _ in range(length + 100):
        close = rng.uniform(60000, 70000)
        candles.append(dict(high=close + rng.uniform(0, 850), low=close - rng.uniform(0, 850), close=close))
    frame = pd.DataFrame(candles)
    with_flat_candle = frame.copy()
    with_flat_candle.loc[length, ['high', 'low']] = frame.loc[length, 'close']
    flat = pd.DataFrame({'high': [1.] * (length + 1), 'low': [1.] * (length + 1), 'close': [1.] * (length + 1)})

    for window in (frame, frame.iloc[:length + 1], with_flat_candle, flat):
        expected = ta.natr(window['high'], window['low'], window['close'], length=length, talib=False)
        assert natr_value(window, length) == Decimal(str(expected.iloc[-1])) / 100


def test_dynamic_requires_explicit_fallback_and_valid_limits():
    with pytest.raises(ValueError):
        dynamic(on_unavailable='static')
    with pytest.raises(ValueError):
        dynamic(on_unavailable='wait', min_multiplier='4')
    config = dynamic(on_unavailable='static', fallback_buy_spreads=['.01'], fallback_sell_spreads=['.02'])
    assert config.volatility.fallback_buy_spreads == [Decimal('.01')]


def test_completed_candles_ignore_forming_cache_natr_and_expire(monkeypatch):
    policy = SpreadPolicy(dynamic(on_unavailable='wait'))
    source = feed()
    source._candles.append([1200, .1, 1000, 0, .1, 1, 0, 0, 0, 0])
    provider = MagicMock()
    calls = []
    original = pd.DataFrame
    # A quote/send readiness check must never reconstruct a DataFrame.
    monkeypatch.setattr('hummingbot.strategy_v2.utils.mm_spread.natr_value', lambda frame, length: calls.append(1) or Decimal('.02'))
    policy.refresh(source, 1201)
    assert policy.multiplier(1201) == 2
    policy.refresh(source, 1202)
    assert len(calls) == 1
    assert policy.multiplier(1400) is None
    assert not provider.mock_calls and original is pd.DataFrame


def test_candle_warmup_flat_shock_stale_reordered_and_recovery():
    policy = SpreadPolicy(dynamic(on_unavailable='wait'))
    policy.refresh(feed(rows=2), 1200)
    assert policy.multiplier(1200) is None
    policy.refresh(feed(width=0), 1200)
    assert policy.multiplier(1200) == Decimal('.5')
    policy.refresh(feed(now=1260, width=.08), 1260)
    assert policy.multiplier(1260) == 3
    broken = feed(now=1320)
    broken._candles[-2][0] = broken._candles[-3][0]
    policy.refresh(broken, 1320)
    assert policy.multiplier(1320) is None
    policy.refresh(feed(now=1380), 1380)
    assert policy.multiplier(1380) is not None


@pytest.mark.parametrize('token', ['LIFE', 'USDT'])
def test_fee_floor_covers_maker_roundtrip_with_original_currency_flat_fees(token):
    policy = SpreadPolicy(SpreadPolicyConfig(fee_floor=True))
    connector = MagicMock()
    connector.get_fee.return_value = AddedToCostTradeFee(percent=Decimal('.01'), percent_token=token,
                                                         flat_fees=[TokenAmount(token=token, amount=Decimal('.001'))])
    spreads = policy.compose(connector, 'LIFE-USDT', Decimal('.1'), [Decimal('.0001')], [Decimal('.0001')],
                             [Decimal('50')], [Decimal('50')], now=1200)
    for side, values in zip((TradeType.BUY, TradeType.SELL), spreads):
        price = Decimal('.1') * (1 + (-1 if side == TradeType.BUY else 1) * values[0])
        assert policy.quote_valid(connector, 'LIFE-USDT', side, price, Decimal('50') / price, Decimal('.1'))
    assert connector.get_fee.call_args.kwargs['is_maker'] is True


def test_unknown_fee_currency_blocks_and_rebates_do_not_narrow_spreads():
    policy = SpreadPolicy(SpreadPolicyConfig(fee_floor=True))
    connector = MagicMock()
    connector.get_fee.return_value = AddedToCostTradeFee(percent=Decimal('.001'), percent_token='OTHER')
    with pytest.raises(ValueError, match='fee_basis_unavailable'):
        policy.compose(connector, 'LIFE-USDT', Decimal('.1'), [Decimal('.01')], [Decimal('.01')], [50], [50], now=1)
    connector.get_fee.return_value = AddedToCostTradeFee(percent=Decimal('-.01'))
    assert policy.compose(connector, 'LIFE-USDT', Decimal('.1'), [Decimal('.01')], [Decimal('.02')], [50], [50], now=1) == ([Decimal('.01')], [Decimal('.02')])


@pytest.mark.asyncio
async def test_controller_fallback_fee_floor_and_dynamic_recovery_keep_anchor_and_send_cache():
    config = configuration(spread_policy=dict(fee_floor=True, volatility=dict(
        enabled=True, length=5, target_natr='.01', on_unavailable='static',
        fallback_buy_spreads=['.0001'], fallback_sell_spreads=['.0001'])))
    controller, _ = make_controller(config)
    connector = controller.market_data_provider.get_connector_with_fallback.return_value
    connector.get_fee.return_value = AddedToCostTradeFee(percent=Decimal('.002'))
    source = feed(rows=2, now=960)
    controller.market_data_provider.candles_feeds = {'okx_LIFE-USDT_1m': source}
    controller.market_data_provider._generate_candle_feed_key.return_value = 'okx_LIFE-USDT_1m'
    await controller.update_processed_data()
    assert controller.processed_data['ready']
    assert controller.processed_data['spread_policy']['state'] == 'static_fallback'
    assert controller.processed_data['reference_price'] == Decimal('.1')
    assert controller.get_price_and_amount('sell_0')[0] > Decimal('.1002')
    # The conservative fee padding used to propose a SELL also applies to new
    # BUYs, but a resting BUY at this price already covers its exact maker fee.
    assert controller.spread_quote_valid(TradeType.BUY, Decimal('.0998'), Decimal(1), resting=True)
    assert not controller.spread_quote_valid(TradeType.BUY, Decimal('.0998'), Decimal(1))
    assert not controller.spread_quote_valid(TradeType.BUY, Decimal('.09981'), Decimal(1), resting=True)
    source._candles = feed(now=960)._candles
    await controller.update_processed_data()
    assert controller.processed_data['spread_policy']['state'] == 'dynamic'
    for _ in range(10):
        controller.update_reference()
    assert controller.processed_data['spread_policy']['state'] == 'dynamic'
    assert controller.processed_data['reference_price'] == Decimal('.1')
    controller.market_data_provider.time.return_value = 1500
    controller.update_reference()
    assert controller.processed_data['spread_policy']['state'] == 'static_fallback'


@pytest.mark.asyncio
async def test_wait_policy_recovers_without_restart_and_rejects_final_fee_rounding():
    controller, _ = make_controller(configuration(spread_policy=dict(fee_floor=True, volatility=dict(
        enabled=True, length=5, target_natr='.01', on_unavailable='wait'))))
    connector = controller.market_data_provider.get_connector_with_fallback.return_value
    connector.get_fee.return_value = AddedToCostTradeFee(percent=Decimal('.002'))
    source = feed(rows=2, now=960)
    controller.market_data_provider.candles_feeds = {'okx_LIFE-USDT_1m': source}
    controller.market_data_provider._generate_candle_feed_key.return_value = 'okx_LIFE-USDT_1m'
    await controller.update_processed_data()
    assert not controller.processed_data['ready']
    assert controller.processed_data['reason'] == 'candles_unavailable'
    source._candles = feed(now=960)._candles
    await controller.update_processed_data()
    assert controller.processed_data['ready']
    assert not controller.spread_quote_valid(TradeType.SELL, Decimal('.10001'), Decimal('10'))


def test_optional_candle_ownership_shares_feed_without_blocking_static_fallback():
    from unittest.mock import patch

    from hummingbot.data_feed.candles_feed.data_types import CandlesConfig
    from hummingbot.data_feed.market_data_provider import MarketDataProvider
    provider = MarketDataProvider({})
    config = CandlesConfig(connector='okx', trading_pair='LIFE-USDT')
    candle = MagicMock(ready=False, max_records=500)
    with patch('hummingbot.data_feed.market_data_provider.CandlesFactory.get_candle', return_value=candle):
        first, second = object(), object()
        provider.acquire_candle_feed(config, first)
        provider.acquire_candle_feed(config, second)
        assert provider.ready  # Explicit static/wait policy is controller-local.
        candle.start.assert_called_once()
        provider.release_candle_feed(config, first)
        candle.stop.assert_not_called()
        provider.release_candle_feed(config, second)
        candle.stop.assert_called_once()
        assert not provider.candles_feeds


def test_existing_unmanaged_candle_feed_retains_original_readiness_and_lifecycle():
    from unittest.mock import patch

    from hummingbot.data_feed.candles_feed.data_types import CandlesConfig
    from hummingbot.data_feed.market_data_provider import MarketDataProvider
    provider = MarketDataProvider({})
    config = CandlesConfig(connector='okx', trading_pair='LIFE-USDT')
    candle = MagicMock(ready=False, max_records=500)
    with patch('hummingbot.data_feed.market_data_provider.CandlesFactory.get_candle', return_value=candle):
        provider.initialize_candles_feed(config)
        owner = object()
        provider.acquire_candle_feed(config, owner)
        assert not provider.ready
        provider.release_candle_feed(config, owner)
        candle.stop.assert_not_called()
        assert provider.candles_feeds


@pytest.mark.parametrize('value', ['NaN', 'Infinity', '-1'])
def test_invalid_indicator_selects_wait_and_recovers(monkeypatch, value):
    policy = SpreadPolicy(dynamic(on_unavailable='wait'))
    monkeypatch.setattr('hummingbot.strategy_v2.utils.mm_spread.natr_value', lambda *args: Decimal(value))
    policy.refresh(feed(), 1200)
    assert policy.multiplier(1200) is None
    monkeypatch.setattr('hummingbot.strategy_v2.utils.mm_spread.natr_value', lambda *args: Decimal('.01'))
    policy.refresh(feed(), 1200)
    assert policy.multiplier(1200) == 1


@pytest.mark.asyncio
async def test_spread_enabled_uses_original_configured_entry_path_and_unknown_fee_recovers():
    controller, _ = make_controller(configuration(spread_policy=dict(fee_floor=True)))
    connector = controller.market_data_provider.get_connector_with_fallback.return_value
    connector.get_fee.return_value = AddedToCostTradeFee(percent=Decimal('.001'), percent_token='OTHER')
    await controller.update_processed_data()
    assert not controller.processed_data['ready'] and controller.processed_data['reason'] == 'fee_basis_unavailable'
    connector.get_fee.return_value = AddedToCostTradeFee(percent=Decimal('.001'))
    await controller.update_processed_data()
    price, amount = controller.get_price_and_amount('buy_0')
    connector.quantize_order_price.side_effect = lambda pair, value: value
    connector.quantize_order_amount.side_effect = lambda pair, value: value
    connector.trading_rules['LIFE-USDT'] = SimpleNamespace(min_order_size=Decimal('.001'), min_notional_size=Decimal('0'))
    executor = controller.get_executor_config('buy_0', price, amount)
    assert executor.use_configured_entry_price
    assert controller.spread_quote_valid(TradeType.BUY, price, amount)


@pytest.mark.asyncio
async def test_sell_tick_rounding_cannot_narrow_the_composed_spread():
    from decimal import ROUND_DOWN
    controller, _ = make_controller(configuration(spread_policy=dict(fee_floor=True), buy_spreads=[.00001], sell_spreads=[.00001]))
    connector = controller.market_data_provider.get_connector_with_fallback.return_value
    connector.get_fee.return_value = AddedToCostTradeFee(percent=Decimal('.002'))
    connector.quantize_order_price.side_effect = lambda pair, price: price.quantize(Decimal('.0001'), rounding=ROUND_DOWN)
    connector.get_order_price_quantum.return_value = Decimal('.0001')
    connector.quantize_order_amount.side_effect = lambda pair, value: value
    connector.trading_rules['LIFE-USDT'] = SimpleNamespace(min_order_size=Decimal('.001'), min_notional_size=Decimal('0'))
    await controller.update_processed_data()
    price, amount = controller.get_price_and_amount('sell_0')
    executor = controller.get_executor_config('sell_0', price, amount)
    assert executor is not None
    assert executor.entry_price == Decimal('.1003')
    assert executor.entry_price * executor.amount <= price * amount
    assert controller.spread_quote_valid(TradeType.SELL, executor.entry_price, executor.amount)


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
async def test_spot_proposal_correlates_before_orchestrator_sets_config_controller_id(monkeypatch, side):
    controller, _ = make_controller(configuration(
        runtime_config_managed=True, mm_session_id='session', mm_generation=2, spread_policy={'fee_floor': True},
    ))
    connector = controller.market_data_provider.get_connector_with_fallback.return_value
    connector.get_fee.return_value = AddedToCostTradeFee(percent=Decimal('.001'))
    connector.quantize_order_price.side_effect = lambda pair, value: value
    connector.quantize_order_amount.side_effect = lambda pair, value: value
    connector.trading_rules['LIFE-USDT'] = SimpleNamespace(min_order_size=Decimal('.001'), min_notional_size=Decimal('0'))
    await controller.update_processed_data()
    controller.admit_session('session', 2)
    side_name = side.name.lower()
    level = f'{side_name}_0'
    price, amount = controller.get_price_and_amount(level)
    previous = controller.get_executor_config(level, price, amount).model_copy(
        update={'controller_id': controller.config.id},
    )

    clock = [1_000_000_000]
    tracer = engine_diagnostics.EngineDiagnostics(clock=lambda: clock[0])
    monkeypatch.setattr(engine_diagnostics, '_ACTIVE', tracer)
    engine_diagnostics.observe_spot_quote_fill(
        SimpleNamespace(config=previous, _completed_entry_fill_timestamp=lambda: 1), 'filled',
    )
    clock[0] += 40_000_000
    action, = (action for action in controller.create_actions_proposal() if action.executor_config.side == side)
    assert action.executor_config.controller_id == 'main'
    dispatch_config = action.executor_config.model_copy(update={'controller_id': action.controller_id})
    request = SimpleNamespace(
        throttler_limit_id='/api/v5/trade/order', method=RESTMethod.POST, is_auth_required=True,
        data=json.dumps({'clOrdId': 'replacement', 'side': side_name, 'ordType': 'post_only'}),
    )
    clock[0] += 5_000_000
    engine_diagnostics.observe_spot_quote_executor(dispatch_config, 'created')
    with order_submission_guard.session_order_scope('session', 2, executor=dispatch_config.model_dump()):
        clock[0] += 5_000_000
        engine_diagnostics.observe_spot_quote_submit('replacement')
        clock[0] += 10_000_000
        dispatch = engine_diagnostics.observe_spot_quote_dispatch(request)
    clock[0] += 5_000_000
    engine_diagnostics.observe_spot_quote_response(dispatch)
    clock[0] += 5_000_000
    engine_diagnostics.observe_spot_quote_open(
        SimpleNamespace(name='okx'),
        SimpleNamespace(client_order_id='replacement', exchange_order_id='native',
                        amount=dispatch_config.amount, executed_amount_base=Decimal('0')),
    )
    opened = tracer.snapshot()['submission_recent'][-1]
    assert opened['operation'] == f'quote.{side_name}_open'
    assert opened['first_proposal_at_ns'] == 1_040_000_000
    assert opened['replacement_proposal_at_ns'] == opened['first_proposal_at_ns']
    assert opened['replacement_created_at_ns'] == 1_045_000_000
    assert opened['replacement_submit_at_ns'] == 1_050_000_000
    assert opened['sent_at_ns'] == 1_060_000_000
    assert opened['http_response_at_ns'] == 1_065_000_000
    assert opened['fill_to_open_ms'] == 70


@pytest.mark.asyncio
async def test_spot_buy_proposal_budgets_all_levels_and_their_fees(monkeypatch):
    from hummingbot.core.spot_outflow import SpotOutflowProjection
    from hummingbot.core.spot_outflow_guard import SpotOutflowGuard

    controller, _ = make_controller(configuration(
        runtime_config_managed=True, mm_session_id='session', mm_generation=2,
        buy_spreads=[.01, .02], buy_amounts_pct=[Decimal(1), Decimal(1)],
    ))
    connector = controller.market_data_provider.get_connector_with_fallback.return_value
    connector.get_fee.return_value = AddedToCostTradeFee(
        percent=Decimal('.001'), flat_fees=[TokenAmount('USDT', Decimal('1'))],
    )
    connector.quantize_order_price.side_effect = lambda pair, value: value
    connector.quantize_order_amount.side_effect = lambda pair, value: value
    connector.trading_rules['LIFE-USDT'] = SimpleNamespace(min_order_size=Decimal('.001'), min_notional_size=Decimal(0))
    await controller.update_processed_data()
    controller.admit_session('session', 2)

    terms = [controller.get_price_and_amount(level) for level in ('buy_0', 'buy_1')]
    total_before_flat_fees = sum(price * amount * Decimal('1.01') for price, amount in terms)
    guard = SpotOutflowGuard(None, dict(
        trading_pair='LIFE-USDT', window_seconds=60, fee_allowance_rate='.01', max_net_outflow_quote=total_before_flat_fees + 1,
    ))
    guard.identity = lambda: {'account_id': 'offline'}
    guard.binding, guard.reason_code = guard.identity(), None
    guard.projection = SpotOutflowProjection(guard.config, 'LIFE-USDT', coverage_start_ms=0)
    guard.projection.advance(1000000)
    monkeypatch.setattr(order_submission_guard, '_guard', SimpleNamespace(spot_outflow=guard))
    monkeypatch.setattr(order_submission_guard, 'postgres_requested', lambda: True)

    for _ in range(2):
        actions = controller.create_actions_proposal()
        bids = [a.executor_config for a in actions if a.executor_config.side == TradeType.BUY]
        assert [bid.level_id for bid in bids] == ['buy_0', 'buy_1']
        assert bids[0].amount == terms[0][1] and bids[1].amount < terms[1][1]
        required = sum(bid.amount * bid.entry_price * Decimal('1.01') + 1 for bid in bids)
        assert 0 <= guard.projection.available_quote() - required < Decimal('1e-12')
        assert any(action.executor_config.side == TradeType.SELL for action in actions)
        assert 'spot_outflow_limit' not in controller.quote_diagnostics['reasons']['BUY']
        assert not guard.projection.reservations


@pytest.mark.asyncio
async def test_spot_outflow_trace_correlates_only_the_blocked_buy_level(monkeypatch):
    from test.hummingbot.core.test_spot_outflow import fill

    from hummingbot.core.spot_outflow import SpotOutflowProjection
    from hummingbot.core.spot_outflow_guard import SpotOutflowGuard

    controller, _ = make_controller(configuration(
        runtime_config_managed=True, mm_session_id='session', mm_generation=2, spread_policy={'fee_floor': True},
        buy_spreads=[.01, .02], buy_amounts_pct=[Decimal(3), Decimal(1)],
    ))
    connector = controller.market_data_provider.get_connector_with_fallback.return_value
    connector.get_fee.return_value = AddedToCostTradeFee(percent=Decimal('.001'))
    connector.quantize_order_price.side_effect = lambda pair, value: value
    connector.quantize_order_amount.side_effect = lambda pair, value: value
    connector.trading_rules['LIFE-USDT'] = SimpleNamespace(min_order_size=Decimal('.001'), min_notional_size=Decimal('0'))
    await controller.update_processed_data()
    controller.admit_session('session', 2)
    previous = {level: controller.get_executor_config(level, *controller.get_price_and_amount(level)).model_copy(
        update={'controller_id': controller.config.id}) for level in ('buy_0', 'buy_1')}
    amounts = {level: config.amount * config.entry_price * Decimal('1.01') for level, config in previous.items()}
    budget = (amounts['buy_0'] + amounts['buy_1']) / 2
    guard = SpotOutflowGuard(
        None, dict(trading_pair='LIFE-USDT', window_seconds=60, max_net_outflow_quote=budget * 2, fee_allowance_rate='.01'),
    )
    guard.identity = lambda: {'account_id': 'offline'}
    guard.binding, guard.reason_code = guard.identity(), None
    guard.projection = SpotOutflowProjection(guard.config, 'LIFE-USDT', coverage_start_ms=0)
    guard.projection.advance(1000000)
    guard.projection.add_fill(fill('old', 941000, price=str(budget)))
    monkeypatch.setattr(order_submission_guard, '_guard', SimpleNamespace(spot_outflow=guard))
    monkeypatch.setattr(order_submission_guard, 'postgres_requested', lambda: True)
    clock = [1_000_000_000]
    tracer = engine_diagnostics.EngineDiagnostics(clock=lambda: clock[0])
    monkeypatch.setattr(engine_diagnostics, '_ACTIVE', tracer)
    for level, config in previous.items():
        engine_diagnostics.observe_spot_quote_fill(
            SimpleNamespace(config=config, _completed_entry_fill_timestamp=lambda: 1), level)

    for at in (1_030_000_000, 1_040_000_000):
        clock[0] = at
        assert [action.executor_config.level_id for action in controller.create_actions_proposal()
                if action.executor_config.side == TradeType.BUY] == ['buy_0']
    guard.projection.advance(1002000)
    clock[0] = 1_060_000_000
    for action in controller.create_actions_proposal():
        if action.executor_config.side != TradeType.BUY:
            continue
        config = action.executor_config.model_copy(update={'controller_id': action.controller_id})
        level = config.level_id
        request = SimpleNamespace(throttler_limit_id='/api/v5/trade/order', method=RESTMethod.POST, is_auth_required=True,
                                  data=json.dumps(dict(clOrdId=f'new-{level}', side='buy', ordType='post_only')))
        with order_submission_guard.session_order_scope('session', 2, executor=config.model_dump()):
            engine_diagnostics.observe_spot_quote_dispatch(request)
        engine_diagnostics.observe_spot_quote_open(
            SimpleNamespace(name='okx'),
            SimpleNamespace(client_order_id=f'new-{level}', exchange_order_id='venue', amount=config.amount,
                            executed_amount_base=Decimal(0)),
        )

    opened = {row['replaces']: row for row in tracer.snapshot()['submission_recent'] if row['operation'] == 'quote.buy_open'}
    higher, lower = (opened[engine_diagnostics._identity(level)] for level in ('buy_0', 'buy_1'))
    assert 'outflow_preview' not in higher
    refused, eligible = lower['outflow_preview']
    assert refused['at_ns'] == 1_030_000_000 and refused['reason_code'] == 'spot_outflow_limit'
    assert 0 <= Decimal(refused['remaining_quote']) < Decimal('1e-12')
    assert Decimal(refused['required_quote']) == amounts['buy_1']
    assert eligible['at_ns'] == 1_060_000_000 and eligible['reason_code'] is None
    assert Decimal(eligible['required_quote']) <= Decimal(eligible['remaining_quote'])


@pytest.mark.asyncio
async def test_sell_replacement_trace_distinguishes_controller_wait_and_level_balance(monkeypatch):
    controller, _ = make_controller(configuration(
        runtime_config_managed=True, mm_session_id='session', mm_generation=2, spread_policy={'fee_floor': True},
        sell_spreads=[.01, .02], sell_amounts_pct=[Decimal(1), Decimal(3)],
    ))
    connector = controller.market_data_provider.get_connector_with_fallback.return_value
    connector.get_fee.return_value = AddedToCostTradeFee(percent=Decimal('.001'))
    connector.quantize_order_price.side_effect = lambda pair, value: value
    connector.quantize_order_amount.side_effect = lambda pair, value: value
    connector.trading_rules['LIFE-USDT'] = SimpleNamespace(min_order_size=Decimal('.001'), min_notional_size=Decimal('0'))
    await controller.update_processed_data()
    controller.admit_session('session', 2)
    fills = {
        level: controller.get_executor_config(level, *controller.get_price_and_amount(level)).model_copy(
            update={'controller_id': controller.config.id}) for level in ('sell_0', 'sell_1')
    }
    clock, records = [1_000_000_000], []
    tracer = engine_diagnostics.EngineDiagnostics(clock=lambda: clock[0], emit=records.append)
    tracer._started = True
    monkeypatch.setattr(engine_diagnostics, '_ACTIVE', tracer)
    for level, config in fills.items():
        engine_diagnostics.observe_spot_quote_fill(SimpleNamespace(
            config=config, _completed_entry_fill_timestamp=lambda: 1), level)
        engine_diagnostics.observe_spot_quote_handoff(config, 'release_report_at_ns', level)
    retired = fills['sell_1'].model_copy(update={'mm_generation': 1})
    engine_diagnostics.observe_spot_quote_fill(SimpleNamespace(
        config=retired, _completed_entry_fill_timestamp=lambda: 1), 'retired-generation')
    engine_diagnostics.observe_spot_quote_handoff(retired, 'release_report_at_ns', 'retired-generation')

    clock[0] += 2_000_000_000
    await controller.control_task()  # No new executor report yet.
    clock[0] += 100_000_000
    await controller.control_task()
    assert controller.actions_queue.empty()
    first_debit = fills['sell_0'].amount * (1 + connector.get_fee.return_value.percent)
    connector.get_available_balance.side_effect = lambda asset: first_debit if asset == 'LIFE' else Decimal(1000)
    controller.executors_update_event.set()
    clock[0] = 4_000_000_000
    await controller.control_task()
    actions = controller.actions_queue.get_nowait()
    assert [action.executor_config.level_id for action in actions if action.executor_config.side is TradeType.SELL] == ['sell_0']

    clock[0] += 4_000_000_000
    tracer._beat_ns = clock[0]
    tracer.watch_once()
    warning, = [row for row in records if row['event'] == 'spot_sell_replacement_slow']
    waits = {row['order']: row for row in warning['pending']}
    lower, higher = (waits[engine_diagnostics._identity(level)] for level in ('sell_0', 'sell_1'))
    old = waits[engine_diagnostics._identity('retired-generation')]
    assert 'proposal_waits' not in old and 'first_controller_cycle_at_ns' not in old
    assert [row['reason_code'] for row in lower['proposal_waits']] == ['executor_report_pending', 'proposed']
    assert [row['reason_code'] for row in higher['proposal_waits']] == ['executor_report_pending', 'insufficient_base_balance']
    assert higher['proposal_waits'][0]['last_observed_at_ns'] == 3_100_000_000
    assert higher['fill_at_ns'] == 1_000_000_000 and higher['first_controller_cycle_at_ns'] == 3_000_000_000
    assert higher['first_proposal_evaluation_at_ns'] == 4_000_000_000
    assert higher['max_controller_cycle_gap_ms'] == 2000

    connector.get_available_balance.side_effect = lambda asset: Decimal(1000)
    controller.executors_update_event.set()
    await controller.control_task()
    actions = controller.actions_queue.get_nowait()
    action, = [action for action in actions if action.executor_config.level_id == 'sell_1']
    config = action.executor_config.model_copy(update={'controller_id': action.controller_id})
    request = SimpleNamespace(throttler_limit_id='/api/v5/trade/order', method=RESTMethod.POST, is_auth_required=True,
                              data=json.dumps(dict(clOrdId='new-sell', side='sell', ordType='post_only')))
    with order_submission_guard.session_order_scope('session', 2, executor=config.model_dump()):
        engine_diagnostics.observe_spot_quote_dispatch(request)
    engine_diagnostics.observe_spot_quote_open(
        SimpleNamespace(name='okx'),
        SimpleNamespace(client_order_id='new-sell', exchange_order_id='venue', amount=config.amount,
                        executed_amount_base=Decimal(0)),
    )
    opened = tracer.snapshot()['submission_recent'][-1]
    assert opened['operation'] == 'quote.sell_open'
    assert [row['reason_code'] for row in opened['proposal_waits']] == [
        'executor_report_pending', 'insufficient_base_balance', 'proposed',
    ]
    assert opened['last_controller_cycle_at_ns'] == 8_000_000_000
    assert opened['max_controller_cycle_gap_ms'] == 4000


@pytest.mark.asyncio
async def test_amount_rounding_cannot_bypass_flat_fee_coverage():
    controller, _ = make_controller(configuration(spread_policy=dict(fee_floor=True)))
    connector = controller.market_data_provider.get_connector_with_fallback.return_value
    connector.get_fee.return_value = AddedToCostTradeFee(flat_fees=[TokenAmount(token='USDT', amount=Decimal('.1'))])
    connector.quantize_order_price.side_effect = lambda pair, value: value
    connector.quantize_order_amount.return_value = Decimal('.001')
    connector.trading_rules['LIFE-USDT'] = SimpleNamespace(min_order_size=Decimal('.001'), min_notional_size=Decimal('0'))
    await controller.update_processed_data()
    price, amount = controller.get_price_and_amount('sell_0')
    assert controller.get_executor_config('sell_0', price, amount) is None


def test_perpetual_fee_uses_existing_required_open_position_signature():
    from unittest.mock import create_autospec

    from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative
    from hummingbot.core.data_type.common import PositionAction
    connector = create_autospec(OkxPerpetualDerivative, instance=True)
    connector.name = 'okx_perpetual'
    connector.get_fee.return_value = AddedToCostTradeFee(percent=Decimal('.001'))
    policy = SpreadPolicy(SpreadPolicyConfig(fee_floor=True))
    values = policy.compose(connector, 'LIFE-USDT', Decimal('.1'), [.01], [.01], [50], [50], now=1)
    assert values == ([Decimal('.01')], [Decimal('.01')])
    assert connector.get_fee.call_args.kwargs['position_action'] == PositionAction.OPEN


@pytest.mark.parametrize('side,price', [(TradeType.BUY, '.09999'), (TradeType.SELL, '.10001')])
def test_one_leg_cannot_borrow_the_other_legs_fee_coverage(side, price):
    connector = MagicMock()
    connector.get_fee.return_value = AddedToCostTradeFee(percent=Decimal('.01'))
    policy = SpreadPolicy(SpreadPolicyConfig(fee_floor=True))
    assert not policy.quote_valid(connector, 'LIFE-USDT', side, Decimal(price), Decimal('100'), Decimal('.1'))


@pytest.mark.asyncio
async def test_dynamic_shock_still_obeys_absolute_quote_bounds_and_recovers():
    controller, _ = make_controller(configuration(max_price='.1012', spread_policy=dict(volatility=dict(
        enabled=True, length=5, target_natr='.01', on_unavailable='wait'))))
    provider = controller.market_data_provider
    source = feed(now=960, width=.08)
    provider.candles_feeds = {'okx_LIFE-USDT_1m': source}
    provider._generate_candle_feed_key.return_value = 'okx_LIFE-USDT_1m'
    await controller.update_processed_data()
    assert not controller.processed_data['ready'] and controller.processed_data['reason'] == 'quote_out_of_bounds'
    source._candles = feed(now=1020, width=.0001)._candles
    provider.time.return_value = 1021
    provider.get_order_book.side_effect = lambda *args: SimpleNamespace(snapshot_uid=1021, last_diff_uid=1021)
    await controller.update_processed_data()
    assert controller.processed_data['ready']
    assert controller.processed_data['reference_price'] == Decimal('.1')


def test_candle_gap_recovers_once_required_contiguous_tail_returns():
    policy = SpreadPolicy(dynamic(on_unavailable='wait'))
    source = feed(now=1200)
    policy.refresh(source, 1200)
    # Keep old history, miss two intervals, then receive six completed candles.
    tail = feed(rows=6, now=1680)
    source._candles.extend(tail._candles)
    policy.refresh(source, 1680)
    assert policy.multiplier(1680) is not None


@pytest.mark.parametrize('bootstrap', [False, True])
@pytest.mark.parametrize('enabled', [False, True])
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('precision', [9, 28])
def test_quote_calculation_keeps_decimal_results_with_one_effective_allocation_read(
        monkeypatch, bootstrap, enabled, side, precision):
    from decimal import ROUND_DOWN, ROUND_UP, localcontext
    from test.hummingbot.strategy_v2.controllers.test_listing_bootstrap import guard

    updates = dict(buy_spreads=[.004, .009, .018], sell_spreads=[.005, .012, .02],
                   buy_amounts_pct=['.5', '.3', '.2'], sell_amounts_pct=['.4', '.35', '.25'],
                   total_amount_quote='123.456789', spread_policy={'fee_floor': enabled})
    if bootstrap:
        updates.update(quote_guards=guard().config.model_dump(), runtime_config_managed=True,
                       mm_session_id='session', mm_generation=0)
    item, _ = make_controller(configuration(**updates))
    item.processed_data = dict(reference_price=Decimal('.123456789123456789'), spread_multiplier=Decimal('1.2'))
    item._effective_spreads = ([Decimal('.006'), Decimal('.011'), Decimal('.021')],
                               [Decimal('.007'), Decimal('.014'), Decimal('.023')])
    original = type(item.config).get_spreads_and_amounts_in_quote
    reads = []

    def measured(config, trade_type):
        reads.append(trade_type)
        return original(config, trade_type)

    monkeypatch.setattr(type(item.config), 'get_spreads_and_amounts_in_quote', measured)
    for budget in ('123.456789', '145.678912'):
        item.config.total_amount_quote = Decimal(budget)
        with localcontext() as ctx:
            ctx.prec, ctx.rounding = precision, ROUND_UP
            bases, allocations = original(item.config, side)
            for index in range(3):
                sign = -1 if side == TradeType.BUY else 1
                spread = item._effective_spreads[0 if sign == -1 else 1][index] if enabled else (
                    Decimal(str(bases[index])) * item.processed_data['spread_multiplier'])
                expected_price = item.processed_data['reference_price'] * (1 + sign * spread)
                expected_amount = Decimal(allocations[index]) / expected_price
                if bootstrap:
                    with localcontext() as inner:
                        inner.rounding = ROUND_DOWN
                        expected_amount = (Decimal(allocations[index]) * item.config.quote_guards.bootstrap.max_quote
                                           / item.config.total_amount_quote / expected_price)
                reads.clear()
                actual = item._baseline_price_and_amount(f'{side.name.lower()}_{index}')
                assert actual == (expected_price, expected_amount)
                # The disabled-policy branch retains upstream delegation. Only
                # effective-spread quotes must avoid the superseded calculation.
                assert reads == [side] * (2 if bootstrap and not enabled else 1)
