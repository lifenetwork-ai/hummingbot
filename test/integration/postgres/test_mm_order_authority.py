"""Exercise controller withdrawal and OKX order terms through the durable send gate."""
import time
from decimal import Decimal
from test.integration.postgres.test_mm_joint_send_readiness import jointly_ready
from test.integration.postgres.test_ownership import assistant, owned as _owned
from test.integration.postgres.test_reduction_transport import send
from types import SimpleNamespace

import pytest

from hummingbot.core.data_type.common import OrderType, PositionAction, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder
from hummingbot.core.order_submission_guard import SubmissionBlocked, session_order_scope
from hummingbot.strategy_v2.models.base import RunnableStatus

owned = _owned


@pytest.mark.parametrize('venue', ['okx', 'okx_perpetual'])
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('change', [
    'none', 'no_spread', 'revoke', 'stop', 'wrong_mode', 'wrong_mode_no_spread', 'missing_mode',
    'lost_scope', 'extra_algo', 'stop_before_intent', 'revoke_before_intent', 'stop_during_marker', 'revoke_during_marker',
])
def test_opening_authority_after_intent(owned, monkeypatch, venue, side, change):
    host, controllers = jointly_ready(owned, False)
    controller = next(item for item in controllers if item.config.connector_name == venue)
    connector = controller.market_data_provider.get_connector_with_fallback(venue)
    connector.name = connector.display_name = venue
    connector.authenticator = SimpleNamespace(api_key='offline-test-only')
    connector._format_size_to_amount.side_effect = lambda pair, size: Decimal(size)
    connector.in_flight_orders = {}
    connector.get_order_price_quantum.return_value = Decimal('.00000001')
    connector.quantize_order_price.side_effect = lambda pair, value: value
    connector.quantize_order_amount.side_effect = lambda pair, value: value
    owned.recorder._markets = [connector]
    owned.owner.connectors = {venue: connector}
    owned.owner.mm_order_ready_check = host.mm_runtime_order_ready
    if change in ('no_spread', 'wrong_mode_no_spread'):
        owned.owner.mm_quote_check = None

    entry = next(action.executor_config for action in controller.create_actions_proposal()
                 if action.executor_config.side == side)
    entry.controller_id = controller.config.id
    identity = 'pending-maker'
    order = InFlightOrder(identity, entry.trading_pair, OrderType.LIMIT_MAKER, side, entry.amount,
                          time.time(), entry.entry_price, position=PositionAction.OPEN, leverage=entry.leverage)
    connector.in_flight_orders[identity] = order
    connector.tracking_states = {identity: order.to_json()}
    controller.executors_info = [SimpleNamespace(
        id=entry.id, is_active=True, is_trading=False, status=RunnableStatus.RUNNING,
        config=entry, custom_info={'level_id': entry.level_id, 'order_ids': [identity]})]
    data = dict(clOrdId=identity, instId=order.trading_pair, side=side.name.lower(), sz=str(order.amount),
                px=str(order.price), ordType='post_only', tdMode='cash')
    if venue == 'okx_perpetual':
        data.update(instId=order.trading_pair + '-SWAP', tdMode='cross', posSide='long' if side == TradeType.BUY else 'short')
    rest, transport = assistant()
    with session_order_scope('joint-session', 0, level_id=entry.level_id, executor=entry.model_dump(mode='json')):
        if change in ('stop_before_intent', 'revoke_before_intent'):
            if change == 'stop_before_intent':
                assert controller.stop_quote_actions()
            else:
                controller.revoke_session()
            with pytest.raises(SubmissionBlocked):
                owned.owner.before_order(connector, order)
            assert identity not in owned.owner.sent_intents
            transport.call.assert_not_awaited()
            return
        owned.owner.before_order(connector, order)
        if change in ('none', 'no_spread'):
            owned.loop.run_until_complete(send(rest, data))
            transport.call.assert_awaited_once()
            return
        if change in ('stop_during_marker', 'revoke_during_marker'):
            commit = owned.owner._record_send_attempt

            async def interrupt(*args, **kwargs):
                await commit(*args, **kwargs)
                if change == 'stop_during_marker':
                    assert controller.stop_quote_actions()
                else:
                    controller.revoke_session()

            monkeypatch.setattr(owned.owner, '_record_send_attempt', interrupt)
            with pytest.raises(SubmissionBlocked):
                owned.loop.run_until_complete(send(rest, data))
            transport.call.assert_not_awaited()
            assert identity in owned.owner.sent_intents
            return
        if change == 'revoke':
            controller.revoke_session()
        elif change == 'stop':
            assert controller.stop_quote_actions()
        elif change in ('wrong_mode', 'wrong_mode_no_spread'):
            if venue == 'okx_perpetual':
                data['posSide'] = 'short' if side == TradeType.BUY else 'long'
            else:
                data['tdMode'] = 'cross'
        elif change == 'missing_mode':
            del data['tdMode']
        elif change == 'extra_algo':
            data['attachAlgoOrds'] = [{'tpTriggerPx': '110', 'tpOrdPx': '-1'}]
        with pytest.raises(SubmissionBlocked):
            if change == 'lost_scope':
                with session_order_scope('joint-session', 0):
                    owned.loop.run_until_complete(send(rest, data))
            else:
                owned.loop.run_until_complete(send(rest, data))
    transport.call.assert_not_awaited()
    assert identity not in owned.owner.sent_intents
