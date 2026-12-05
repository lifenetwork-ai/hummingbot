import time
from datetime import datetime, timezone
from decimal import Decimal
from functools import partial
from test.e2e.offline.scenarios import mm_cleanup_faults as faults
from test.integration.postgres.test_cleanup_fill_checkpoint import prepare
from test.integration.postgres.test_cleanup_send_authority import prepare as prepare_owned_cleanup
from test.integration.postgres.test_credential_disconnect import disconnect, loaded
from test.integration.postgres.test_credential_store import managed as managed_fixture
from test.integration.postgres.test_ownership import assistant, owned as owned_fixture
from test.integration.postgres.test_recorder import fill, recording as recording_fixture
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bidict import bidict
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from hummingbot.cli.credential_cleanup_runtime import CleanupExchangeRuntime
from hummingbot.cli.credential_disconnect import DisconnectCoordinator
from hummingbot.connector.client_order_tracker import ClientOrderTracker
from hummingbot.connector.credential_adapters import CredentialAdapterError, OKXCredentialAdapter
from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative
from hummingbot.core.cleanup_authority import cleanup_order_scope
from hummingbot.core.data_type.common import OrderType, PositionAction, PositionMode, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState, OrderUpdate
from hummingbot.core.event.events import MarketEvent, SellOrderCompletedEvent
from hummingbot.model.admin_command import AdminCommand
from hummingbot.model.credential_store import CredentialStore
from hummingbot.model.market_state import MarketState
from hummingbot.model.order import Order
from hummingbot.model.order_status import OrderStatus
from hummingbot.model.position import Position
from hummingbot.model.trade_fill import TradeFill

managed = managed_fixture
recording = recording_fixture
owned = owned_fixture


class SQLHarness:
    def __init__(self, engine):
        self.engine = engine

    def sql(self, statement):
        with self.engine.begin() as connection:
            result = connection.execute(text(statement))
            return str(result.scalar()) if result.returns_rows else ''


def test_cleanup_fault_sql_fill_rolls_back_position_and_fee_with_the_fill(recording):
    recorder, manager, market = prepare(recording)
    harness = SQLHarness(manager.engine)
    faults.install_database_fault(harness, 'fill')
    try:
        event = fill(trade_type=TradeType.SELL, order_type=OrderType.MARKET, amount=Decimal('.1'),
                     position=PositionAction.CLOSE.value)
        with pytest.raises(DBAPIError):
            recorder._did_fill_order(MarketEvent.OrderFilled.value, market, event)
        assert faults.database_fault_attempts(harness) == 1
        assert harness.sql('SELECT count(*) FROM trade_fills') == '0'
        assert Decimal(harness.sql("SELECT amount FROM positions WHERE id='long-hold'")) == Decimal('.3')
        assert Decimal(harness.sql("SELECT cum_fees_quote FROM positions WHERE id='long-hold'")) == 0
        assert manager.persistence_healthy is False
    finally:
        faults.disarm_database_fault(harness, 'fill')


@pytest.mark.parametrize('native_id,recorded_intent,committed_amount', [
    ('venue-close', True, Decimal('.3')),
    ('venue-close', True, Decimal('.1')),
    ('venue-close', False, Decimal('.3')),
    (None, True, Decimal('.3')),
])
def test_cleanup_completion_resolves_lost_create_ack_with_durable_fill_evidence(recording, native_id, recorded_intent, committed_amount):
    recorder, manager, market = prepare(recording)
    recorder.cleanup_operation_id = 'disconnect'
    if recorded_intent:
        with manager.get_new_session() as session, session.begin():
            session.add(OrderStatus(order_id='order-1', status='PendingSell', timestamp=1))
    fill_event = fill(trade_type=TradeType.SELL, order_type=OrderType.MARKET, amount=committed_amount,
                      position=PositionAction.CLOSE.value)
    recorder._did_fill_order(MarketEvent.OrderFilled.value, market, fill_event)
    # A cancel request can move the restored tracker to PENDING_CANCEL. The
    # signed FILLED readback then produces Completed without another Created.
    completed = SellOrderCompletedEvent(fill_event.timestamp, 'order-1', 'BTC', 'USDT', Decimal('.3'),
                                        Decimal('30'), OrderType.MARKET, exchange_order_id=native_id)
    recorder._did_complete_order(MarketEvent.SellOrderCompleted.value, market, completed)
    with manager.get_new_session() as session:
        order = session.get(Order, 'order-1')
        resolved = native_id is not None and recorded_intent and committed_amount == order.amount
        assert order.creation_pending is (not resolved)
        assert order.exchange_order_id == (native_id if resolved else None)
        assert order.last_status == 'SellOrderCompleted'
        assert session.query(TradeFill).count() == 1
        assert session.get(Position, 'long-hold').amount == Decimal('.3') - committed_amount


def test_cleanup_fault_sql_removal_audit_rollback_retains_key_and_exactly_one_completion(managed):
    store, actor = loaded(managed)
    root = disconnect(store, actor)
    proof = dict(orders_terminal_verified=True, positions_flat_verified=True, ledger_confirmed=True,
                 consumers_detached=True, observed_at=float(store.store.read()['database_now']), owner_generation=1)
    assert store.progress_disconnect(root['id'], 'owner', 1, stage='detaching', evidence=proof)
    harness = SQLHarness(store.engine)
    faults.install_database_fault(harness, 'removal')
    try:
        with pytest.raises(DBAPIError):
            store.finish_disconnect(root['id'], 'owner', 1, evidence=proof)
        assert faults.database_fault_attempts(harness) == 1
        assert store.load('okx', 'okx', 'demo')['envelope'] is not None
        assert store.operation(root['id'])['status'] == 'applying'
        assert harness.sql("SELECT count(*) FROM admin_audit_events WHERE action='credentials_disconnect' AND outcome='succeeded'") == '0'
    finally:
        faults.disarm_database_fault(harness, 'removal')
    assert store.finish_disconnect(root['id'], 'owner', 1, evidence=proof)
    assert store.load('okx', 'okx', 'demo')['envelope'] is None
    assert harness.sql("SELECT count(*) FROM admin_audit_events WHERE action='credentials_disconnect' AND outcome='succeeded'") == '1'


def cleanup_context(owned):
    scope, order = prepare_owned_cleanup(owned)
    with cleanup_order_scope(scope):
        owned.owner.before_order(owned.market, order)

    exchange = OkxPerpetualDerivative(trading_pairs=['BTC-USDT'], trading_required=False)
    exchange._contract_sizes['BTC-USDT'] = Decimal('.01')
    exchange._set_trading_pair_symbol_map(bidict({'BTC-USDT-SWAP': 'BTC-USDT'}))
    exchange._perpetual_trading.set_position_mode(PositionMode.HEDGE)
    exchange._set_current_timestamp(order.creation_timestamp)
    exchange._order_tracker.start_tracking_order(order)
    exchange.cancel_all = AsyncMock(return_value=[])
    owned.recorder._markets = [exchange]
    owned.recorder.cleanup_operation_id = 'disconnect'
    owned.owner.connectors = {exchange.name: exchange}
    owned.owner._open_orders = AsyncMock(return_value=[])
    with owned.manager.get_new_session() as db, db.begin():
        now = datetime.now(timezone.utc)
        db.add(AdminCommand(id='disconnect', bot_id=owned.store.bot_id,
                            idempotency_key='disconnect', request_hash='cleanup-review',
                            action='credentials_disconnect', expected_version=1,
                            effective_version=2, status='applying', payload={},
                            result={}, created_at=now, updated_at=now))
    core = SimpleNamespace(connector_manager=SimpleNamespace(connectors=owned.owner.connectors), trade_fill_db=owned.manager)
    host = SimpleNamespace(owner=owned.owner, hb=SimpleNamespace(trading_core=core))
    store = CredentialStore(owned.store)
    runtime = CleanupExchangeRuntime(host, store)
    runtime.orders = {order.client_order_id: (exchange, order)}
    return exchange, order, store, runtime


def filled(order, **changes):
    return dict({'tradeId': '41', 'billId': '41', 'ordId': '100', 'clOrdId': order.client_order_id,
                 'instId': 'BTC-USDT-SWAP', 'side': 'sell', 'posSide': 'long', 'fillSz': '5',
                 'fillPx': '100', 'fee': '-.001', 'feeCcy': 'USDT',
                 'ts': str(int(order.creation_timestamp * 1000))}, **changes)


async def acknowledge(exchange, order):
    await exchange._order_tracker._process_order_update(OrderUpdate(
        trading_pair=order.trading_pair, update_timestamp=order.creation_timestamp + .001,
        new_state=OrderState.OPEN, client_order_id=order.client_order_id, exchange_order_id='100'))


def canceled_status(order, client_id):
    return dict(clOrdId=client_id, ordId='100', instId='BTC-USDT-SWAP', side='sell', posSide='long', state='canceled',
                tdMode='cross', ordType='market', uTime=str(int(order.creation_timestamp * 1000)), sz='10', accFillSz='0')


@pytest.mark.parametrize('echo,native_id,instrument,blocked', [
    ('close-1', '100', 'BTC-USDT-SWAP', True),
    ('', '100', 'BTC-USDT-SWAP', True),
    ('', '999', 'BTC-USDT-SWAP', False),
    ('', '100', 'BTC-USDT', False),
])
def test_cleanup_final_open_order_check_matches_native_identity(owned, echo, native_id, instrument, blocked):
    exchange, order, store, runtime = cleanup_context(owned)
    owned.loop.run_until_complete(acknowledge(exchange, order))
    exchange._request_order_update = AsyncMock(return_value={'code': '0', 'data': [canceled_status(order, order.client_order_id)]})
    exchange._request_order_fills = AsyncMock(return_value={'code': '0', 'data': []})
    open_row = dict(clOrdId=echo, ordId=native_id, instId=instrument, state='live')
    owned.owner._open_orders.side_effect = [[], [open_row]]
    if blocked:
        with pytest.raises(CredentialAdapterError, match='cleanup_unknown_orders'):
            owned.loop.run_until_complete(runtime.cancel_orders())
    else:
        owned.loop.run_until_complete(runtime.cancel_orders())
    with owned.manager.get_new_session() as db:
        saved = db.get(Order, order.client_order_id)
        assert saved.last_status == 'OrderCancelled' and saved.exchange_order_id == '100'
    if blocked and not echo:
        owner = owned.owner
        assert not store.disconnect_snapshot('disconnect', owner.owner_uuid, owner.generation)['orders']
        exchange._order_tracker = ClientOrderTracker(exchange)
        runtime.orders.clear()
        owned.owner._open_orders.side_effect = [[open_row], [open_row]]
        with pytest.raises(CredentialAdapterError, match='cleanup_unknown_orders'):
            owned.loop.run_until_complete(runtime.cancel_orders())


@pytest.mark.parametrize('saved_id', ['100', None, '999'])
def test_perpetual_cleanup_correlates_tracker_snapshot_with_durable_native_id(owned, saved_id):
    exchange, order, store, runtime = cleanup_context(owned)
    owned.loop.run_until_complete(acknowledge(exchange, order))
    owner = owned.owner
    snapshot = store.disconnect_snapshot('disconnect', owner.owner_uuid, owner.generation)
    saved = snapshot['tracking_states'][0]['saved_state'][order.client_order_id]
    known = {order.client_order_id: snapshot['orders'][0]}
    assert known[order.client_order_id]['exchange_order_id'] == '100'
    exchange._order_tracker = ClientOrderTracker(exchange)
    states = {order.client_order_id: dict(saved, exchange_order_id=saved_id)}
    exchange._api_get = AsyncMock(return_value={'code': '0', 'data': [canceled_status(order, '')]})
    exchange._request_order_fills = AsyncMock(return_value={'code': '0', 'data': []})
    if saved_id == '999':
        with pytest.raises(CredentialAdapterError, match='cleanup_order_tracking_missing'):
            runtime.restore_orders(exchange, states, known)
        assert not exchange.in_flight_orders
        exchange._api_get.assert_not_awaited()
        return
    restored = runtime.restore_orders(exchange, states, known)[order.client_order_id]
    runtime.orders = {order.client_order_id: (exchange, restored)}
    owned.loop.run_until_complete(runtime.cancel_orders())
    assert exchange._api_get.await_args.kwargs['params']['ordId'] == '100'
    assert not store.disconnect_snapshot('disconnect', owner.owner_uuid, owner.generation)['orders']


def test_restarted_cleanup_keeps_acknowledged_order_until_positive_readback(owned):
    exchange, order, store, runtime = cleanup_context(owned)
    owned.loop.run_until_complete(acknowledge(exchange, order))
    owner = owned.owner
    snapshot = store.disconnect_snapshot('disconnect', owner.owner_uuid, owner.generation)
    exchange._order_tracker = ClientOrderTracker(exchange)
    restored = runtime.restore_orders(exchange, snapshot['tracking_states'][0]['saved_state'],
                                      {order.client_order_id: snapshot['orders'][0]})[order.client_order_id]
    assert restored.exchange_order_id == '100' and not owner.sent_intents

    exchange._request_order_update = AsyncMock(return_value={'code': '51603', 'data': []})
    exchange._request_order_fills = AsyncMock(return_value={'code': '0', 'data': []})
    for _ in range(exchange._order_tracker.lost_order_count_limit + 2):
        owned.loop.run_until_complete(exchange._update_order_status())
    pending = store.disconnect_snapshot('disconnect', owner.owner_uuid, owner.generation)
    assert [row['id'] for row in pending['orders']] == [order.client_order_id]
    assert exchange.in_flight_orders[order.client_order_id] is restored

    created_ms = int(order.creation_timestamp * 1000)
    exchange._request_order_update.return_value = {'code': '0', 'data': [
        dict(clOrdId=order.client_order_id, ordId='100', instId='BTC-USDT-SWAP', side='sell', posSide='long',
             state='filled', uTime=str(created_ms), cTime=str(created_ms), sz='10', accFillSz='10')]}
    exchange._request_order_fills.return_value = {'code': '0', 'data': [filled(order, fillSz='10')]}
    runtime.orders = {order.client_order_id: (exchange, restored)}
    owned.loop.run_until_complete(runtime.cancel_orders())
    settled = store.disconnect_snapshot('disconnect', owner.owner_uuid, owner.generation)
    assert not settled['orders'] and not settled['positions']
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).one().amount == Decimal('.1')


def test_cleanup_full_fills_need_terminal_status_before_advancing(owned, monkeypatch):
    exchange, order, store, runtime = cleanup_context(owned)
    owned.loop.run_until_complete(acknowledge(exchange, order))
    status = dict(clOrdId=order.client_order_id, ordId='100', instId='BTC-USDT-SWAP', side='sell', posSide='long',
                  state='live', uTime=str(int(order.creation_timestamp * 1000)), sz='10', accFillSz='0')
    exchange._request_order_update = AsyncMock(return_value={'code': '0', 'data': [status]})
    exchange._request_order_fills = AsyncMock(return_value={'code': '0', 'data': [filled(order, fillSz='10')]})
    with monkeypatch.context() as clock:
        times = iter([0, 0, 16])
        clock.setattr('hummingbot.cli.credential_cleanup_runtime.time', SimpleNamespace(monotonic=lambda: next(times)))
        with pytest.raises(CredentialAdapterError, match='cleanup_orders_pending'):
            owned.loop.run_until_complete(runtime.cancel_orders())

    assert order.is_done and order.is_open
    owner = owned.owner
    pending = store.disconnect_snapshot('disconnect', owner.owner_uuid, owner.generation)
    assert [row['last_status'] for row in pending['orders']] == ['OrderFilled']
    proof = dict(observed_at=float(pending['state']['database_now']), owner_generation=owner.generation,
                 orders_terminal_verified=True, remaining_order_count=0,
                 account_verified=True, position_checkpoints_verified=True)
    assert not store.progress_disconnect('disconnect', owner.owner_uuid, owner.generation, stage='closing_positions', evidence=proof)

    exchange._request_order_update.return_value = {'code': '0', 'data': [dict(status, state='filled', accFillSz='10')]}
    owned.loop.run_until_complete(runtime.cancel_orders())
    completed = store.disconnect_snapshot('disconnect', owner.owner_uuid, owner.generation)
    assert not completed['orders'] and not completed['positions']
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).one().amount == Decimal('.1')


def test_cleanup_retries_transport_failure_after_committing_the_first_fill_page(owned):
    exchange, order, store, runtime = cleanup_context(owned)
    owned.loop.run_until_complete(acknowledge(exchange, order))
    status = dict(canceled_status(order, order.client_order_id), accFillSz='5.05')
    exchange._request_order_update = AsyncMock(return_value={'code': '0', 'data': [status]})
    bills = [filled(order, tradeId=str(i), billId=str(i), fillSz='.05') for i in range(101, 0, -1)]
    disconnected = True

    async def read_fills(order, *, after=None, **kwargs):
        if after is None:
            return {'code': '0', 'data': bills[:100]}
        assert after == bills[99]['billId']
        if disconnected:
            raise ConnectionResetError('second fill page read lost its connection')
        return {'code': '0', 'data': bills[100:]}

    exchange._request_order_fills = AsyncMock(side_effect=read_fills)
    runtime.prepare = AsyncMock()
    runtime.shutdown = AsyncMock()
    owner = owned.owner
    coordinator = DisconnectCoordinator(store, owner, runtime)
    assert not owned.loop.run_until_complete(coordinator.run('disconnect'))
    progress = store.operation('disconnect')['result']
    assert progress['stage'] == 'waiting_for_dependency' and progress['reason_code'] == 'exchange_unavailable'
    assert progress['next_retry_at']
    pending = store.disconnect_snapshot('disconnect', owner.owner_uuid, owner.generation)
    assert [row['last_status'] for row in pending['orders']] == ['OrderFilled']
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).filter_by(order_id=order.client_order_id).count() == 100

    # A replacement tracker replays the same first page, then gets the missing receipt.
    disconnected = False
    exchange._order_tracker = ClientOrderTracker(exchange)
    restored = runtime.restore_orders(exchange, pending['tracking_states'][0]['saved_state'],
                                      {order.client_order_id: pending['orders'][0]})[order.client_order_id]
    runtime.orders = {restored.client_order_id: (exchange, restored)}
    owned.loop.run_until_complete(runtime.cancel_orders())
    assert not store.disconnect_snapshot('disconnect', owner.owner_uuid, owner.generation)['orders']
    with owned.manager.get_new_session() as db:
        receipts = db.query(TradeFill).filter_by(order_id=order.client_order_id).all()
        assert len(receipts) == 101 and sum(receipt.amount for receipt in receipts) == Decimal('.0505')
        assert db.get(Order, restored.client_order_id).last_status == 'OrderCancelled'


@pytest.mark.parametrize('age_days,archive_only', [(0, False), (4, True)])
def test_restarted_perpetual_cleanup_reads_the_correct_fill_window(owned, monkeypatch, age_days, archive_only):
    exchange, order, store, runtime = cleanup_context(owned)
    owned.loop.run_until_complete(acknowledge(exchange, order))
    owner = owned.owner
    snapshot = store.disconnect_snapshot('disconnect', owner.owner_uuid, owner.generation)
    exchange._order_tracker = ClientOrderTracker(exchange)
    restored = runtime.restore_orders(exchange, snapshot['tracking_states'][0]['saved_state'],
                                      {order.client_order_id: snapshot['orders'][0]})[order.client_order_id]
    runtime.orders = {restored.client_order_id: (exchange, restored)}
    monkeypatch.setattr('hummingbot.connector.okx_account_poll.time', lambda: restored.creation_timestamp + age_days * 86400)
    status = dict(clOrdId=restored.client_order_id, ordId='100', instId='BTC-USDT-SWAP', side='sell', posSide='long',
                  state='canceled', uTime=str(int(restored.creation_timestamp * 1000)), sz='10', accFillSz='5')
    exchange._request_order_update = AsyncMock(return_value={'code': '0', 'data': [status]})

    async def read(order, *, archive=False):
        return {'code': '0', 'data': [filled(order)] if archive is archive_only else []}

    exchange._request_order_fills = AsyncMock(side_effect=read)
    times = iter([0, 0, 16])
    monkeypatch.setattr('hummingbot.cli.credential_cleanup_runtime.time', SimpleNamespace(monotonic=lambda: next(times)))
    owned.loop.run_until_complete(runtime.cancel_orders())
    assert exchange._request_order_fills.await_args.kwargs.get('archive', False) is archive_only
    with owned.manager.get_new_session() as db:
        assert db.get(Order, restored.client_order_id).last_status == 'OrderCancelled'
        assert db.query(TradeFill).one().amount == Decimal('.05')
        assert db.get(Position, 'held-long').amount == Decimal('.05')


@pytest.mark.parametrize('acknowledged', [False, True])
@pytest.mark.parametrize('state,filled_size,terminal', [
    ('filled', '10', 'SellOrderCompleted'),
    ('canceled', '5', 'OrderCancelled'),
])
def test_cleanup_terminal_without_receipts_remains_in_scope_until_readback(owned, acknowledged, state, filled_size, terminal):
    exchange, order, store, runtime = cleanup_context(owned)
    if acknowledged:
        owned.loop.run_until_complete(acknowledge(exchange, order))
    created_ms = int(order.creation_timestamp * 1000)
    exchange._request_order_update = AsyncMock(return_value={'code': '0', 'data': [
        dict(clOrdId=order.client_order_id, ordId='100', instId='BTC-USDT-SWAP',
             side='sell', posSide='long', state=state, tdMode='cross', ordType='market',
             uTime=str(created_ms), cTime=str(created_ms), sz='10', accFillSz=filled_size)]})
    exchange._request_order_fills = AsyncMock(return_value={'code': '0', 'data': []})
    owned.loop.run_until_complete(owned.owner._refresh_orders(exchange, [order]))
    snapshot = store.disconnect_snapshot('disconnect', owned.owner.owner_uuid, owned.owner.generation)
    assert snapshot
    assert [row['id'] for row in snapshot['orders']] == [order.client_order_id]
    assert snapshot['orders'][0]['last_status'] != terminal
    assert snapshot['positions'][0]['amount'] == Decimal('.1')

    exchange._order_tracker = ClientOrderTracker(exchange)
    restored = runtime.restore_orders(exchange, snapshot['tracking_states'][0]['saved_state'],
                                      {order.client_order_id: snapshot['orders'][0]})
    runtime.orders = {identity: (exchange, tracker_order) for identity, tracker_order in restored.items()}
    exchange._request_order_fills.return_value = {'code': '0', 'data': [filled(order, fillSz=filled_size)]}
    owned.loop.run_until_complete(runtime.cancel_orders())
    with owned.manager.get_new_session() as db:
        recorded = db.get(Order, order.client_order_id)
        assert recorded.last_status == terminal
        assert not recorded.creation_pending and recorded.exchange_order_id == '100'
        amount = Decimal(filled_size) * Decimal('.01')
        assert db.query(TradeFill).one().amount == amount
        assert db.get(Position, 'held-long').amount == Decimal('.1') - amount


@pytest.mark.parametrize('durable_fill', [True, False])
def test_cleanup_validates_restored_fills_against_ledger_before_finalizing(owned, durable_fill):
    exchange, order, store, runtime = cleanup_context(owned)
    run = owned.loop.run_until_complete
    run(acknowledge(exchange, order))
    receipt = exchange._parse_trade_update(filled(order), order)
    if durable_fill:
        run(exchange._order_tracker.apply_trade_update(receipt))
    else:
        retained = type(order).from_json(order.to_json())
        assert retained.update_with_trade_update(receipt)
        with owned.manager.get_new_session() as db, db.begin():
            state = db.query(MarketState).filter_by(market=exchange.name, config_file_path='test.yml').one()
            state.saved_state = {**state.saved_state, order.client_order_id: retained.to_json()}

    owner = owned.owner
    snapshot = store.disconnect_snapshot('disconnect', owner.owner_uuid, owner.generation)
    exchange._order_tracker = ClientOrderTracker(exchange)
    restored = runtime.restore_orders(exchange, snapshot['tracking_states'][0]['saved_state'],
                                      {order.client_order_id: snapshot['orders'][0]})[order.client_order_id]
    assert restored.executed_amount_base == Decimal('.05')
    runtime.orders = {order.client_order_id: (exchange, restored)}
    status = dict(canceled_status(order, order.client_order_id), accFillSz='5')
    exchange._request_order_update = AsyncMock(return_value={'code': '0', 'data': [status]})
    exchange._request_order_fills = AsyncMock(return_value={'code': '0', 'data': []})
    run(owner._refresh_orders(exchange, [restored]))
    pending = store.disconnect_snapshot('disconnect', owner.owner_uuid, owner.generation)
    assert [row['id'] for row in pending['orders']] == ([] if durable_fill else [order.client_order_id])
    assert owned.manager.persistence_healthy
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == int(durable_fill)
        assert db.get(Position, 'held-long').amount == (Decimal('.05') if durable_fill else Decimal('.1'))

    exchange._request_order_fills.return_value = {'code': '0', 'data': [filled(order)]}
    run(runtime.cancel_orders())
    assert not store.disconnect_snapshot('disconnect', owner.owner_uuid, owner.generation)['orders']
    assert restored.executed_amount_base == Decimal('.05')
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).one().amount == Decimal('.05')
        assert db.get(Position, 'held-long').amount == Decimal('.05')
        assert db.get(Order, order.client_order_id).last_status == 'OrderCancelled'


def test_cleanup_cannot_count_the_same_durable_fill_twice(owned):
    exchange, order, store, runtime = cleanup_context(owned)
    run = owned.loop.run_until_complete
    run(acknowledge(exchange, order))
    receipt = exchange._parse_trade_update(filled(order), order)
    run(exchange._order_tracker.apply_trade_update(receipt))
    with owned.manager.get_new_session() as db, db.begin():
        state = db.query(MarketState).filter_by(market=exchange.name, config_file_path='test.yml').one()
        saved = state.saved_state[order.client_order_id]
        state.saved_state = {**state.saved_state, order.client_order_id: {
            **saved, 'executed_amount_base': '.1',
            'order_fills': {**saved['order_fills'], 'other-key': receipt.to_json()},
        }}
    owner = owned.owner
    snapshot = store.disconnect_snapshot('disconnect', owner.owner_uuid, owner.generation)
    exchange._order_tracker = ClientOrderTracker(exchange)
    restored = runtime.restore_orders(exchange, snapshot['tracking_states'][0]['saved_state'],
                                      {order.client_order_id: snapshot['orders'][0]})[order.client_order_id]
    status = dict(canceled_status(order, order.client_order_id), accFillSz='10')
    exchange._request_order_update = AsyncMock(return_value={'code': '0', 'data': [status]})
    exchange._request_order_fills = AsyncMock(return_value={'code': '0', 'data': []})
    run(owner._refresh_orders(exchange, [restored]))
    pending = store.disconnect_snapshot('disconnect', owner.owner_uuid, owner.generation)
    assert [row['id'] for row in pending['orders']] == [order.client_order_id]
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).one().amount == Decimal('.05')
        assert db.get(Position, 'held-long').amount == Decimal('.05')


@pytest.mark.parametrize('venue_cumulative', ['10', '5', None])
def test_cleanup_filled_status_requires_matching_native_cumulative_quantity(owned, venue_cumulative):
    exchange, order, store, _ = cleanup_context(owned)
    run = owned.loop.run_until_complete
    run(acknowledge(exchange, order))
    status = dict(canceled_status(order, order.client_order_id), state='filled', accFillSz=venue_cumulative)
    if venue_cumulative is None:
        del status['accFillSz']
    exchange._request_order_update = AsyncMock(return_value={'code': '0', 'data': [status]})
    exchange._request_order_fills = AsyncMock(return_value={'code': '0', 'data': [filled(order, fillSz='10')]})
    run(owned.owner._refresh_orders(exchange, [order]))
    snapshot = store.disconnect_snapshot('disconnect', owned.owner.owner_uuid, owned.owner.generation)
    assert bool(snapshot['orders']) is (venue_cumulative != '10')
    with owned.manager.get_new_session() as db:
        assert (db.get(Order, order.client_order_id).last_status == 'SellOrderCompleted') is (venue_cumulative == '10')
        assert db.query(TradeFill).one().amount == Decimal('.1')


@pytest.mark.parametrize('acknowledged', [False, True])
@pytest.mark.parametrize('conflicting_fields', [
    pytest.param({'instId': 'ETH-USDT-SWAP'}, id='instrument'),
    pytest.param({'side': 'buy', 'posSide': 'short'}, id='opposite-side'),
    pytest.param({'posSide': 'short'}, id='opposite-leg'),
])
def test_cleanup_rejects_terminal_readback_for_a_different_order(owned, acknowledged, conflicting_fields):
    exchange, order, store, runtime = cleanup_context(owned)
    run = owned.loop.run_until_complete
    if acknowledged:
        run(acknowledge(exchange, order))
    status = dict(canceled_status(order, order.client_order_id), cTime=str(int(order.creation_timestamp * 1000)))
    conflict = {**status, **conflicting_fields}
    if not acknowledged:
        conflict['ordId'] = '200'
    exchange._request_order_update = AsyncMock(return_value={'code': '0', 'data': [conflict]})
    exchange._request_order_fills = AsyncMock(return_value={'code': '0', 'data': []})
    with pytest.raises(CredentialAdapterError, match='cleanup_order_identity_mismatch'):
        run(runtime.cancel_orders())
    assert order.exchange_order_id == ('100' if acknowledged else None)
    exchange._request_order_fills.assert_not_called()
    owner = owned.owner
    pending = store.disconnect_snapshot('disconnect', owner.owner_uuid, owner.generation)['orders']
    assert [row['id'] for row in pending] == [order.client_order_id]
    assert pending[0]['creation_pending'] is (not acknowledged)
    assert pending[0]['exchange_order_id'] == ('100' if acknowledged else None)

    exchange._request_order_update.return_value = {'code': '0', 'data': [status]}
    run(runtime.cancel_orders())
    assert not store.disconnect_snapshot('disconnect', owner.owner_uuid, owner.generation)['orders']


def test_cleanup_waits_for_readable_fill_history_even_after_background_status(owned):
    exchange, order, store, runtime = cleanup_context(owned)
    run = owned.loop.run_until_complete
    run(acknowledge(exchange, order))
    status = canceled_status(order, order.client_order_id)
    exchange._request_order_update = AsyncMock(return_value={'code': '0', 'data': [status]})
    exchange._request_order_fills = AsyncMock(return_value={'code': '0', 'data': [filled(order, feeCcy='')]})
    update = run(exchange._request_order_status(order))
    run(exchange._order_tracker._process_order_update(update))
    assert order.is_open
    with pytest.raises(CredentialAdapterError, match='cleanup_orders_pending'):
        run(runtime.cancel_orders())
    assert order.is_open
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == 0
        assert db.get(Order, order.client_order_id).last_status != 'OrderCancelled'

    exchange._request_order_update.return_value = {'code': '0', 'data': [dict(status, accFillSz='5')]}
    exchange._request_order_fills.return_value = {'code': '0', 'data': [filled(order)]}
    run(runtime.cancel_orders())
    owner = owned.owner
    assert not store.disconnect_snapshot('disconnect', owner.owner_uuid, owner.generation)['orders']
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).one().amount == Decimal('.05')


def test_cleanup_commits_terminal_when_recorder_clock_lags_fill(owned):
    exchange, order, store, runtime = cleanup_context(owned)
    run = owned.loop.run_until_complete
    run(acknowledge(exchange, order))
    exchange._set_current_timestamp(time.time() + 60)
    status = dict(canceled_status(order, order.client_order_id), accFillSz='5')
    exchange._request_order_update = AsyncMock(return_value={'code': '0', 'data': [status]})
    exchange._request_order_fills = AsyncMock(return_value={'code': '0', 'data': [filled(order)]})
    run(runtime.cancel_orders())
    owner = owned.owner
    assert not store.disconnect_snapshot('disconnect', owner.owner_uuid, owner.generation)['orders']
    with owned.manager.get_new_session() as db:
        saved = db.get(Order, order.client_order_id)
        receipt = db.query(TradeFill).one()
        assert saved.last_status == 'OrderCancelled'
        assert saved.last_update_timestamp == receipt.timestamp > owned.recorder.db_timestamp
        history = db.query(OrderStatus).filter_by(order_id=order.client_order_id, status='OrderCancelled').one()
        assert history.timestamp == saved.last_update_timestamp


@pytest.mark.parametrize('route', ['status', 'fills', 'positions'])
@pytest.mark.parametrize('http_status', [401, 429, 503, pytest.param(200, id='okx-rate-limit')])
def test_disconnect_classifies_rest_assistant_http_failures(owned, route, http_status, monkeypatch):
    exchange, order, store, runtime = cleanup_context(owned)
    run = owned.loop.run_until_complete
    run(acknowledge(exchange, order))
    if route != 'status':
        exchange._request_order_update = AsyncMock(return_value={'code': '0', 'data': [canceled_status(order, order.client_order_id)]})
    rest, transport = assistant()
    rest._auth = SimpleNamespace(rest_authenticate=AsyncMock(side_effect=lambda request: request))
    response = transport.call.return_value
    response.status = http_status
    response.json = AsyncMock(return_value={'code': '50011', 'data': []})
    response.text = AsyncMock(return_value='{"code":"offline", "data":[]}')
    monkeypatch.setattr(exchange._web_assistants_factory, 'get_rest_assistant', AsyncMock(return_value=rest))
    runtime.prepare = AsyncMock()
    runtime.shutdown = AsyncMock()
    if route == 'positions':
        exchange._request_order_fills = AsyncMock(return_value={'code': '0', 'data': []})
        adapter = OKXCredentialAdapter(environ={'OKX_TRADING_ENV': 'demo', 'OKX_SITE': 'www'})
        runtime.positions = partial(adapter.cleanup_positions, exchange)
    assert not run(DisconnectCoordinator(store, owned.owner, runtime).run('disconnect'))
    assert transport.call.await_count == 1
    endpoints = {'status': '/trade/order', 'fills': '/trade/fills', 'positions': '/account/positions'}
    assert transport.call.await_args.args[0].url.endswith('/api/v5' + endpoints[route])
    result = store.operation('disconnect')['result']
    if http_status == 401:
        assert result['stage'] == 'action_required' and result['operator_action_required']
        assert 'next_retry_at' not in result
        assert result['reason_code'] == 'exchange_credentials_rejected'
    else:
        assert (result['stage'], result['reason_code']) == ('waiting_for_dependency', 'exchange_unavailable')
        assert result['next_retry_at'] and not result['operator_action_required']


@pytest.mark.parametrize('statuses', [(401, 503), (503, 401), (503, 503, 503, 401), (503, 503, 503, 503)])
def test_cleanup_batch_prioritizes_action_required_after_reconciling_all_orders(owned, statuses):
    exchange, _, store, runtime = cleanup_context(owned)
    runtime.prepare = AsyncMock()
    runtime.shutdown = AsyncMock()
    runtime.orders = {f'order-{i}': (exchange, SimpleNamespace(client_order_id=f'order-{i}', is_open=True))
                      for i, _ in enumerate(statuses)}
    failure_by_order = dict(zip(runtime.orders, statuses))
    observed = {}

    async def refresh(connector, orders):
        identity = orders[0].client_order_id
        status = failure_by_order[identity]
        observed[identity] = status
        raise OSError(f'Error executing request GET https://offline.invalid. HTTP status is {status}.')

    owned.owner._refresh_orders = AsyncMock(side_effect=refresh)
    coordinator = DisconnectCoordinator(store, owned.owner, runtime)
    assert not owned.loop.run_until_complete(coordinator.run('disconnect'))
    assert observed == failure_by_order
    result = store.operation('disconnect')['result']
    if 401 in statuses:
        assert (result['stage'], result['reason_code']) == ('action_required', 'exchange_credentials_rejected')
        assert result['operator_action_required'] and 'next_retry_at' not in result
    else:
        assert (result['stage'], result['reason_code']) == ('waiting_for_dependency', 'exchange_unavailable')
        assert result['next_retry_at'] and not result['operator_action_required']


@pytest.mark.parametrize('route', ['per-order', 'pair-history'])
@pytest.mark.parametrize('bad_values', [
    pytest.param({'fillSz': '-5'}, id='negative-size'),
    pytest.param({'instId': 'ETH-USDT-SWAP'}, id='wrong-instrument'),
    pytest.param({'side': 'buy'}, id='wrong-side'),
    pytest.param({'posSide': 'short'}, id='wrong-hedge-leg'),
])
def test_invalid_perpetual_fill_keeps_ledger_and_trade_identity_available(owned, route, bad_values):
    exchange, order, _, _ = cleanup_context(owned)
    owned.loop.run_until_complete(acknowledge(exchange, order))
    valid = filled(order)
    companion = filled(order, tradeId='42', billId='42', fillSz='1')
    fetch = AsyncMock(side_effect=[
        {'code': '0', 'data': [dict(valid, **bad_values), companion]},
        {'code': '0', 'data': [valid, companion]},
    ])
    if route == 'per-order':
        exchange._request_order_fills = fetch

        def poll():
            return exchange._update_orders_fills([order])
    else:
        exchange._api_get = fetch

        def poll():
            return exchange._update_pair_trade_history('BTC-USDT')

    owned.loop.run_until_complete(poll())
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).one().exchange_trade_id == '42'
        assert db.get(Position, 'held-long').amount == Decimal('.09')
    owned.loop.run_until_complete(poll())
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == 2
        assert db.get(Position, 'held-long').amount == Decimal('.04')
