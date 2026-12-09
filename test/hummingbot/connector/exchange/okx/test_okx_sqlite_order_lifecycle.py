import time
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from hummingbot.client.config.client_config_map import ClientConfigMap, MarketDataCollectionConfigMap
from hummingbot.client.config.config_helpers import ClientConfigAdapter
from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
from hummingbot.model.order import Order
from hummingbot.model.sql_connection_manager import SQLConnectionManager, SQLConnectionType
from hummingbot.model.trade_fill import TradeFill


@pytest.mark.asyncio
@pytest.mark.parametrize('drop_receipt', [False, True], ids=['missing-fill', 'missing-receipt'])
async def test_sqlite_order_survives_restart_while_terminal_fill_is_missing(tmp_path, monkeypatch, drop_receipt):
    monkeypatch.delenv('DATABASE_URL', raising=False)
    monkeypatch.delenv('K_SERVICE', raising=False)
    monkeypatch.setattr(MarketsRecorder, '_shared_instance', None)
    db = SQLConnectionManager(ClientConfigAdapter(ClientConfigMap()), SQLConnectionType.TRADE_FILLS,
                              db_path=str(tmp_path / 'orders.sqlite'))
    connector = OkxExchange(okx_api_key='offline', okx_secret_key='offline', okx_passphrase='offline',
                            trading_pairs=['BTC-USDT'])
    recorder = MarketsRecorder(db, [connector], 'test.yml', 'pure_market_making',
                               MarketDataCollectionConfigMap(market_data_collection_enabled=False))
    recorder.start()
    try:
        amount = Decimal('0.12345678')
        price = Decimal('1.12345678')
        order = InFlightOrder(client_order_id='sqlite-order', trading_pair='BTC-USDT', order_type=OrderType.LIMIT,
                              trade_type=TradeType.BUY, amount=amount, price=price,
                              creation_timestamp=time.time())
        connector._order_tracker.start_tracking_order(order)
        connector._order_tracker.TRADE_FILLS_WAIT_TIMEOUT = .01
        connector.exchange_symbol_associated_to_pair = AsyncMock(return_value='BTC-USDT')
        opened = dict(clOrdId=order.client_order_id, instId='BTC-USDT', side='buy', ordId='123',
                      state='live', accFillSz='0', uTime=str(int(time.time() * 1000)))
        terminal = dict(opened, state='filled', accFillSz=str(amount))
        native_fill = dict(instId='BTC-USDT', side='buy', ordId='123', clOrdId=order.client_order_id, tradeId='321',
                           fillSz=str(amount), fillPx=str(price), fee='-.001', feeCcy='USDT', ts=terminal['uTime'])
        connector._api_get = AsyncMock(side_effect=[dict(code='0', data=[opened]), dict(code='0', data=[terminal])])
        await connector._order_tracker.process_order_update(await connector._request_order_status(order))
        if drop_receipt:
            # A lost recorder callback leaves the full fill in memory without its SQLite row.
            recorder.stop()
            await connector._order_tracker.apply_trade_update(connector._trade_update_from_fill(order, native_fill))
            recorder.start()
            assert order.executed_amount_base == amount
        await connector._order_tracker.process_order_update(await connector._request_order_status(order))
        with db.get_new_session() as session:
            assert session.get(Order, order.client_order_id).last_status == 'BuyOrderCreated'
            assert session.scalar(select(func.count()).select_from(TradeFill)) == 0
        if drop_receipt:
            assert order._sqlite_fill_receipts_pending
            await connector._order_tracker.apply_trade_update(connector._trade_update_from_fill(order, native_fill))
            await connector._order_tracker.process_order_update(connector._order_update_from_data(order, terminal))
            assert order.current_state is OrderState.FILLED
            with db.get_new_session() as session:
                assert session.get(Order, order.client_order_id).last_status == 'BuyOrderCompleted'
                assert session.scalars(select(TradeFill)).one().amount == Decimal('.123456')
            return
        with db.get_new_session() as session:
            saved = recorder.get_market_states('test.yml', connector, session).saved_state
        restored = OkxExchange(okx_api_key='offline', okx_secret_key='offline', okx_passphrase='offline',
                               trading_pairs=['BTC-USDT'])
        restored.restore_tracking_states(saved)
        recovered = restored._order_tracker.fetch_tracked_order(order.client_order_id)
        assert recovered.current_state is OrderState.OPEN and recovered.executed_amount_base == 0
        restored_recorder = MarketsRecorder(db, [restored], 'test.yml', 'pure_market_making',
                                            MarketDataCollectionConfigMap(market_data_collection_enabled=False))
        restored_recorder.start()
        try:
            await restored._order_tracker.apply_trade_update(restored._trade_update_from_fill(recovered, native_fill))
            await restored._order_tracker.process_order_update(restored._order_update_from_data(recovered, terminal))
            with db.get_new_session() as session:
                assert session.get(Order, order.client_order_id).last_status == 'BuyOrderCompleted'
                assert session.scalars(select(TradeFill)).one().amount == Decimal('.123456')
        finally:
            restored_recorder.stop()
    finally:
        recorder.stop()
        db.engine.dispose()
