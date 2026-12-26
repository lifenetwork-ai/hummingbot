from decimal import Decimal
from test.hummingbot.strategy_v2.controllers.test_life_mm import configuration, make_controller
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hummingbot.core.data_type.common import TradeType
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import CloseType


@pytest.mark.asyncio
@pytest.mark.parametrize('connector_name', ['okx', 'okx_perpetual'])
async def test_insufficient_cash_reports_actual_filtered_sides_without_changing_proposals(connector_name):
    controller, _ = make_controller(configuration(connector_name=connector_name))
    controller._account_ready = True
    if connector_name == 'okx_perpetual':
        controller.market_data_provider.get_order_book.side_effect = None
        controller.market_data_provider.get_order_book.return_value = SimpleNamespace(snapshot_uid=1000000, last_diff_uid=1000000)
    connector = controller.market_data_provider.get_connector_with_fallback.return_value
    connector.get_available_balance.side_effect = lambda asset: Decimal('0') if asset == 'USDT' else Decimal('1000')
    await controller.update_processed_data()
    actions = controller.create_actions_proposal()
    diagnostics = controller.quote_diagnostics
    assert diagnostics['observed_at'] == 1000
    assert diagnostics['reasons']['BUY'] == ['insufficient_quote_balance']
    assert diagnostics['proposed']['BUY'] == 0
    if connector_name == 'okx':
        assert [action.executor_config.side for action in actions] == [TradeType.SELL]
        assert diagnostics['proposed']['SELL'] == 1
    else:
        assert actions == []
        assert diagnostics['reasons']['SELL'] == ['insufficient_quote_balance']


@pytest.mark.asyncio
async def test_inventory_and_base_shortage_have_side_specific_reasons_and_clear_after_recovery():
    controller, _ = make_controller(configuration(max_base_inventory='1000'))
    connector = controller.market_data_provider.get_connector_with_fallback.return_value
    connector.get_available_balance.side_effect = lambda asset: Decimal('0') if asset == 'LIFE' else Decimal('1000')
    await controller.update_processed_data()
    assert controller.create_actions_proposal() == []
    assert controller.quote_diagnostics['reasons'] == {'BUY': ['inventory_limit'], 'SELL': ['insufficient_base_balance']}
    connector.get_balance.side_effect = lambda asset: Decimal('10')
    connector.get_available_balance.side_effect = lambda asset: Decimal('1000')
    assert len(controller.create_actions_proposal()) == 2
    assert controller.quote_diagnostics['reasons'] == {'BUY': [], 'SELL': []}


@pytest.mark.asyncio
@pytest.mark.parametrize('denial,reason', [
    ('spot_outflow_limit', 'spot_outflow_limit'),
    ('spot_outflow_reconciling', 'spot_outflow_reconciling'),
    ('spot_outflow_projection_catching_up', 'spot_outflow_projection_catching_up'),
    ('internal failure detail', 'spot_outflow_unavailable'),
])
async def test_outflow_block_is_observed_without_a_second_preview_or_execution(monkeypatch, denial, reason):
    controller, _ = make_controller(configuration(runtime_config_managed=True))
    await controller.update_processed_data()
    import hummingbot.core.order_submission_guard as guard
    preview = MagicMock(return_value=(None, denial, None))
    monkeypatch.setattr(guard, 'spot_buy_preview', preview)
    actions = controller.create_actions_proposal()
    assert len(actions) == 1 and preview.call_count == 1
    assert controller.quote_diagnostics['reasons']['BUY'] == [reason]
    assert controller.quote_diagnostics['proposed'] == {'BUY': 0, 'SELL': 1}


@pytest.mark.asyncio
async def test_readiness_and_sizing_rejections_are_diagnostics_not_new_trading_actions(monkeypatch):
    controller, _ = make_controller(configuration())
    await controller.update_processed_data()
    monkeypatch.setattr(controller, 'quote_price_valid', lambda price: False)
    assert controller.create_actions_proposal() == []
    assert controller.quote_diagnostics['reasons'] == {'BUY': ['quote_price_rejected'], 'SELL': ['quote_price_rejected']}
    controller.processed_data.update(ready=False, reason='stale_reference: BTC-USDT')
    assert controller.create_actions_proposal() == []
    assert controller.quote_diagnostics['reasons'] == {'BUY': ['stale_reference'], 'SELL': ['stale_reference']}


@pytest.mark.asyncio
async def test_upstream_active_level_and_cooldown_rules_remain_authoritative():
    controller, _ = make_controller(configuration())
    await controller.update_processed_data()
    buy = controller.get_executor_config('buy_0', Decimal('.099'), Decimal('10'))
    sell = controller.get_executor_config('sell_0', Decimal('.101'), Decimal('10'))
    controller.executors_info = [
        SimpleNamespace(is_active=True, status=RunnableStatus.RUNNING, custom_info={'level_id': 'buy_0'}, config=buy),
        SimpleNamespace(is_active=False, status=RunnableStatus.TERMINATED, custom_info={'level_id': 'sell_0'},
                        close_type=CloseType.STOP_LOSS, close_timestamp=995, config=sell)]
    assert controller.create_actions_proposal() == []
    assert controller.quote_diagnostics['reasons'] == {'BUY': ['active_executor'], 'SELL': ['cooldown']}


@pytest.mark.asyncio
async def test_proposal_error_records_class_only_and_clears_on_recovery(monkeypatch):
    import json

    controller, _ = make_controller(configuration())
    await controller.update_processed_data()
    with monkeypatch.context() as context:
        context.setattr(controller, 'get_price_and_amount', MagicMock(side_effect=ValueError('SECRET=not-public')))
        assert controller.create_actions_proposal() == []
        assert controller.quote_diagnostics['error_type'] == 'ValueError'
        assert 'SECRET' not in json.dumps(controller.quote_diagnostics)
    assert controller.create_actions_proposal()
    assert controller.quote_diagnostics.get('error_type') is None


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
async def test_native_denial_is_separate_from_last_proposal(side):
    controller, _ = make_controller(configuration())
    await controller.update_processed_data()
    actions = controller.create_actions_proposal()
    entry = next(action.executor_config for action in actions if action.executor_config.side == side)
    snapshot = controller.quote_diagnostics
    scope = dict(entry.model_dump(mode='json'), controller_id=controller.config.id)
    order = SimpleNamespace(trading_pair=entry.trading_pair, trade_type=side, amount=entry.amount, price=entry.entry_price)
    connector = controller.market_data_provider.get_connector_with_fallback.return_value
    assert controller.native_entry_denial(connector, order, entry.level_id, scope) is None
    assert controller.native_entry_denial(connector, order, 'wrong', scope) == 'entry_scope_mismatch'
    connector.get_available_balance.side_effect = lambda asset: Decimal(0)
    reason = 'insufficient_quote_balance' if side == TradeType.BUY else 'insufficient_base_balance'
    assert controller.native_entry_denial(connector, order, entry.level_id, scope) == reason
    controller._stops_requested.add(entry.id)
    assert controller.native_entry_denial(connector, order, entry.level_id, scope) == 'executor_stopping'
    controller._stops_requested.clear()
    for changes, code in [({'id': ''}, 'executor_id_invalid'), ({'mm_generation': 100}, 'executor_scope_changed')]:
        assert controller.native_entry_denial(connector, order, entry.level_id, {**scope, **changes}) == code
    controller._control_error = True
    assert controller.native_entry_denial(connector, order, entry.level_id, scope) == 'controller_error'
    controller._control_error = False
    controller.revoke_session('account_balance_unavailable')
    controller._stops_requested.add(entry.id)
    assert controller.native_entry_denial(connector, order, entry.level_id, scope) == 'session_account_balance_unavailable'
    controller._stops_requested.clear()
    controller.revoke_session('private-input')
    assert controller.native_entry_denial(connector, order, entry.level_id, scope) == 'session_not_admitted'
    assert controller.quote_diagnostics == snapshot
