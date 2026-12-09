import asyncio
import time
from decimal import Decimal
from test.integration.postgres.test_ownership import assistant, intent, owned as _owned, reconciliation_core, send
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative
from hummingbot.connector.exchange.okx import okx_constants as SPOT
from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
from hummingbot.connector.okx_order_status import (
    OKXInsufficientFundsRejection,
    apply_order_event,
    check_order_submission,
)
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.core.bot_ownership import BotOwnership
from hummingbot.core.data_type.common import OrderType, PositionAction, PositionMode, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.data_type.order_book import OrderBook
from hummingbot.core.order_submission_guard import SubmissionBlocked
from hummingbot.model.order import Order
from hummingbot.model.position import Position
from hummingbot.model.runtime_journal import SubmissionAttempt
from hummingbot.model.trade_fill import TradeFill

owned = _owned


class ReadySpot(OkxExchange):
    @property
    def ready(self):
        return True


class ReadySwap(OkxPerpetualDerivative):
    @property
    def ready(self):
        return True


def spot_fixture(owned, order_age):
    core = reconciliation_core(owned)
    order = intent(owned)
    order.creation_timestamp = time.time() - order_age
    order.update_exchange_order_id('123')
    order.current_state = OrderState.OPEN
    with owned.manager.get_new_session() as session, session.begin():
        row = session.get(Order, order.client_order_id)
        row.creation_pending, row.exchange_order_id, row.last_status = False, '123', 'BuyOrderCreated'
        row.creation_timestamp = int(order.creation_timestamp * 1000)
    connector = ReadySpot(okx_api_key='offline', okx_secret_key='offline', okx_passphrase='offline', trading_pairs=['BTC-USDT'])
    connector.exchange_symbol_associated_to_pair = AsyncMock(return_value='BTC-USDT')
    core.connector_manager.connectors = {connector.name: connector}
    owned.recorder._markets = [connector]
    native_fill = dict(instId='BTC-USDT', side='buy', ordId='123', clOrdId=order.client_order_id, tradeId='10',
                       fillSz='0.1', fillPx='100', fee='-.001', feeCcy='USDT', ts=str(int(order.creation_timestamp * 1000) + 1000))
    return core, order, connector, native_fill


def signed_spot_get(order, native_fill, *, archive_only=False):

    async def get(*, path_url, **kwargs):
        assert kwargs['is_auth_required']
        if path_url.endswith('/order'):
            return dict(code='0', data=[dict(instId='BTC-USDT', side='buy', ordId='123',
                                             clOrdId=order.client_order_id, state='filled', sz='0.1',
                                             accFillSz='0.1', uTime=native_fill['ts'])])
        if path_url.endswith('/fills-history') or path_url.endswith('/fills') and not archive_only:
            return dict(code='0', data=[native_fill])
        assert path_url.endswith(('/orders-pending', '/fills', '/positions'))
        return dict(code='0', data=[])
    return AsyncMock(side_effect=get)


def test_startup_restores_missing_durable_fill_before_admission(owned):
    core, order, connector, native_fill = spot_fixture(owned, 600)
    assert order.update_with_trade_update(connector._trade_update_from_fill(order, native_fill))
    connector.restore_tracking_states({order.client_order_id: order.to_json()})
    restored = connector.in_flight_orders[order.client_order_id]
    assert restored is not order and restored.is_open and restored.executed_amount_base == Decimal('.1')
    connector._api_get = signed_spot_get(order, native_fill)

    owned.loop.run_until_complete(asyncio.wait_for(owned.owner.reconcile(core), 5))

    assert any(call.kwargs['path_url'].endswith('/fills') for call in connector._api_get.await_args_list)
    with owned.manager.get_new_session() as session:
        assert session.get(Order, order.client_order_id).last_status == 'BuyOrderCompleted'
        fill = session.scalars(select(TradeFill)).one()
        assert fill.exchange_trade_id == '10' and fill.amount == Decimal('.1')
    assert owned.owner.allow_new_orders
    assert not owned.store.read()['recovery_state'].get('halt')


def test_startup_reads_archived_fill_of_legacy_spot_order(owned):
    core, order, connector, native_fill = spot_fixture(owned, 4 * 86400)
    connector._order_tracker.start_tracking_order(order)
    connector._api_get = signed_spot_get(order, native_fill, archive_only=True)

    owned.loop.run_until_complete(asyncio.wait_for(owned.owner.reconcile(core), 5))

    paths = [call.kwargs['path_url'] for call in connector._api_get.await_args_list]
    assert '/api/v5/trade/fills-history' in paths and '/api/v5/trade/fills' not in paths
    assert order.current_state is OrderState.FILLED and owned.owner.allow_new_orders
    with owned.manager.get_new_session() as session:
        assert session.scalars(select(TradeFill)).one().amount == Decimal('.1')


@pytest.mark.parametrize('config_fails', [False, True])
def test_hedge_startup_when_background_poll_observes_matching_hold(owned, config_fails):
    core = reconciliation_core(owned)
    connector = ReadySwap(trading_pairs=['BTC-USDT'])
    connector.exchange_symbol_associated_to_pair = AsyncMock(return_value='BTC-USDT-SWAP')
    connector._contract_sizes['BTC-USDT'] = Decimal('.1')
    core.connector_manager.connectors = {connector.name: connector}
    owned.recorder._markets = [connector]
    with owned.manager.get_new_session() as session, session.begin():
        session.add(Position(id='hold', controller_id='owner', connector_name=connector.name, side='BUY',
                             trading_pair='BTC-USDT', timestamp=int(time.time() * 1000), volume_traded_quote=Decimal(0),
                             amount=Decimal('.2'), breakeven_price=Decimal(100), unrealized_pnl_quote=Decimal(0),
                             realized_pnl_quote=Decimal(0), cum_fees_quote=Decimal(0)))
    hold, = owned.recorder.get_all_positions(connector_name=connector.name)
    core.strategy.executor_orchestrator = SimpleNamespace(
        initialize_initial_positions=lambda: None,
        positions_held={'owner': [SimpleNamespace(connector_name=hold.connector_name,
                                                  trading_pair=hold.trading_pair, net_amount_base=hold.amount)]})
    queries = []
    config_seen = False

    async def get(*, path_url, **kwargs):
        nonlocal config_seen
        assert kwargs['is_auth_required']
        queries.append((path_url, kwargs.get('params')))
        if path_url.endswith('/config'):
            if config_fails and not config_seen:
                config_seen = True
                raise OSError('GET returned HTTP status is 503.')
            return dict(code='0', data=[dict(posMode='long_short_mode')])
        if path_url.endswith('/positions'):
            return dict(code='0', data=[dict(instId='BTC-USDT-SWAP', posSide='long', pos='2', upl='0',
                                             avgPx='100', lever='1', posId='1901', mgnMode='cross')])
        assert path_url.endswith('/orders-pending')
        return dict(code='0', data=[])

    connector._api_get = AsyncMock(side_effect=get)
    connector._api_post = AsyncMock()

    async def exercise():
        await connector._initialize_position_mode()
        assert connector.position_mode is (PositionMode.ONEWAY if config_fails else PositionMode.HEDGE)
        await connector._update_positions()
        assert [position.amount for position in connector.account_positions.values()] == [hold.amount]
        await owned.owner.reconcile(core)

    owned.loop.run_until_complete(asyncio.wait_for(exercise(), 5))
    assert any(params == {'instType': 'SWAP'} for _, params in queries)
    assert owned.owner.allow_new_orders
    assert not owned.store.read()['recovery_state'].get('halt')
    connector._api_post.assert_not_awaited()


def test_startup_rejects_open_native_id_that_is_not_the_restored_id(owned):
    core, order, connector, native_fill = spot_fixture(owned, 600)
    connector._order_tracker.start_tracking_order(order)
    calls = []

    async def get(*, path_url, **kwargs):
        assert kwargs['is_auth_required']
        calls.append((path_url, kwargs.get('params')))
        if path_url.endswith('/orders-pending'):
            return dict(code='0', data=[dict(instId='BTC-USDT', side='buy', ordId='456',
                                             clOrdId=order.client_order_id, state='live')])
        if path_url.endswith('/order'):
            assert kwargs['params']['ordId'] == '123'
            return dict(code='0', data=[dict(instId='BTC-USDT', side='buy', ordId='123', clOrdId=order.client_order_id,
                                             state='canceled', accFillSz='0', uTime=native_fill['ts'])])
        assert path_url.endswith(('/fills', '/positions'))
        return dict(code='0', data=[])
    connector._api_get = AsyncMock(side_effect=get)
    connector._api_post = AsyncMock()
    with pytest.raises(SubmissionBlocked, match='untracked'):
        owned.loop.run_until_complete(asyncio.wait_for(owned.owner.reconcile(core), 5))
    assert not owned.owner.allow_new_orders and owned.store.read()['recovery_state']['halt']
    assert not any(path.endswith('/order') for path, _ in calls)
    assert order.current_state is OrderState.OPEN
    connector._api_post.assert_not_awaited()


@pytest.mark.parametrize('starting', [True, False], ids=['startup', 'shutdown'])
def test_reconciliation_waits_for_native_terminal_status_even_with_full_local_fill(owned, starting):
    core, order, connector, native_fill = spot_fixture(owned, 600)
    owned.owner.connectors = {connector.name: connector}
    connector._order_tracker.start_tracking_order(order)
    connector._set_current_timestamp(time.time())
    canceled = False
    reads = 0

    async def get(*, path_url, **kwargs):
        nonlocal reads
        assert kwargs['is_auth_required'] and not owned.owner.allow_new_orders
        if path_url.endswith('/order'):
            reads += 1
        if path_url.endswith(('/order', '/orders-pending')):
            return dict(code='0', data=[dict(instId='BTC-USDT', side='buy', ordId='123',
                                             clOrdId=order.client_order_id, uTime=native_fill['ts'],
                                             state='filled' if canceled and reads > 1 else 'partially_filled',
                                             accFillSz='0.1' if canceled and reads > 1 else '0.05')])
        if path_url.endswith('/fills'):
            return dict(code='0', data=[native_fill])
        assert path_url.endswith('/positions')
        return dict(code='0', data=[])

    async def cancel(*args, **kwargs):
        nonlocal canceled
        assert not owned.owner.allow_new_orders
        assert order.is_open and order.executed_amount_base == Decimal('.1')
        canceled = True
        return dict(code='0', data=[dict(clOrdId=order.client_order_id, ordId='123', sCode='0')])

    connector._api_get = AsyncMock(side_effect=get)
    connector._api_post = AsyncMock(side_effect=cancel)

    async def exercise():
        if starting:
            await owned.owner.reconcile(core)
        else:
            await connector._order_tracker.apply_trade_update(connector._trade_update_from_fill(order, native_fill))

            async def shutdown(**kwargs):
                await connector.cancel_all(timeout_seconds=1)
                await core.after_order_cancellation()
                return True

            core.shutdown = shutdown
            assert await owned.owner.shutdown_core(core, timeout=4)

    owned.loop.run_until_complete(asyncio.wait_for(exercise(), 5))
    assert reads == 2 and order.current_state is OrderState.FILLED
    assert owned.owner.allow_new_orders is starting
    assert not owned.store.read()['recovery_state'].get('halt')
    connector._api_post.assert_awaited_once()


def test_spot_private_cancel_rejects_conflicting_instrument_and_side(owned):
    _, order, connector, native_fill = spot_fixture(owned, 600)
    connector._order_tracker.start_tracking_order(order)
    connector._api_get = AsyncMock()

    async def exercise():
        await apply_order_event(connector, dict(instId='ETH-USDT', side='sell', ordId='123',
                                                clOrdId=order.client_order_id, state='canceled',
                                                accFillSz='0', uTime=native_fill['ts']),
                                SPOT.ORDER_STATE, connector._trade_update_from_fill)
        assert connector._poll_notifier.is_set()
    owned.loop.run_until_complete(asyncio.wait_for(exercise(), 5))
    assert order.is_open
    with owned.manager.get_new_session() as session:
        assert session.get(Order, order.client_order_id).last_status == 'BuyOrderCreated'
    connector._api_get.assert_not_awaited()


def test_shutdown_drains_inflight_private_terminal_proof(owned, monkeypatch):
    core, order, connector, native_fill = spot_fixture(owned, 600)
    owned.owner.connectors = {connector.name: connector}
    order._managed_recovery_order = True
    connector._order_tracker.start_tracking_order(order)
    terminal = dict(instId='BTC-USDT', side='buy', ordId='123', clOrdId=order.client_order_id,
                    state='canceled', accFillSz='0', uTime=native_fill['ts'])

    async def get(*, path_url, **kwargs):
        assert kwargs['is_auth_required']
        return dict(code='0', data=[terminal] if path_url.endswith('/order') else [])

    entered, release = asyncio.Event(), asyncio.Event()

    async def prove(connector, order, update):
        entered.set()
        await release.wait()
        return update

    connector._api_get = AsyncMock(side_effect=get)
    monkeypatch.setattr('hummingbot.core.order_submission_guard.verify_terminal_update', prove)
    refresh = owned.owner._refresh_orders

    async def readback(*args, **kwargs):
        try:
            await refresh(*args, **kwargs)
        finally:
            release.set()

    monkeypatch.setattr(owned.owner, '_refresh_orders', readback)

    async def shutdown(**kwargs):
        await core.after_order_cancellation()
        return True

    async def exercise():
        update = await connector._request_order_status(order)
        proof = connector._order_tracker.process_order_update(update)
        try:
            await entered.wait()
            core.shutdown = shutdown
            assert await owned.owner.shutdown_core(core, timeout=4)
            await proof
        finally:
            release.set()
            await asyncio.gather(proof, return_exceptions=True)

    owned.loop.run_until_complete(asyncio.wait_for(exercise(), 5))
    assert order.current_state is OrderState.CANCELED
    recovery = owned.store.read()['recovery_state']
    assert not recovery['runtime_active'] and not recovery.get('halt')


@pytest.mark.parametrize('leg', ['short', 'net'])
def test_perpetual_signed_cancel_rejects_conflicting_hedge_leg(owned, leg):
    _, order, _, native_fill = spot_fixture(owned, 600)
    connector = ReadySwap(trading_pairs=['BTC-USDT'])
    connector.exchange_symbol_associated_to_pair = AsyncMock(return_value='BTC-USDT-SWAP')
    connector._contract_sizes['BTC-USDT'] = Decimal('.1')
    connector._perpetual_trading.set_position_mode(PositionMode.HEDGE)
    owned.recorder._markets = [connector]
    owned.owner.connectors = {connector.name: connector}
    order.position = PositionAction.OPEN
    with owned.manager.get_new_session() as session, session.begin():
        row = session.get(Order, order.client_order_id)
        row.market, row.position = connector.name, order.position.value
    connector._order_tracker.start_tracking_order(order)
    connector._api_get = AsyncMock(return_value=dict(code='0', data=[dict(
        instId='BTC-USDT-SWAP', side='buy', posSide=leg, ordId='123', clOrdId=order.client_order_id,
        state='canceled', accFillSz='0', uTime=native_fill['ts'])]))
    with pytest.raises(IOError, match='position leg'):
        owned.loop.run_until_complete(connector._request_order_status(order))
    assert order.is_open


def test_stale_signed_open_response_preserves_terminal_tracker(owned):
    _, order, connector, native_fill = spot_fixture(owned, 600)
    connector._order_tracker.start_tracking_order(order)
    as_of = int(native_fill['ts'])
    common = dict(instId='BTC-USDT', side='buy', ordId='123', clOrdId=order.client_order_id, accFillSz='0')
    connector._api_get = AsyncMock(side_effect=[
        dict(code='0', data=[dict(common, state='live', uTime=str(as_of))]),
        dict(code='0', data=[dict(common, state='canceled', uTime=str(as_of + 1))]),
    ])

    async def exercise():
        stale = await connector._request_order_status(order)
        await connector._order_tracker.process_order_update(await connector._request_order_status(order))
        assert order.is_cancelled and connector._order_tracker.fetch_cached_order(order.client_order_id) is order
        await connector._order_tracker.process_order_update(stale)
    owned.loop.run_until_complete(asyncio.wait_for(exercise(), 5))
    with owned.manager.get_new_session() as session:
        assert session.get(Order, order.client_order_id).last_status == 'OrderCancelled'
    assert order.current_state is OrderState.CANCELED
    assert order.client_order_id not in connector.in_flight_orders


def test_legacy_acknowledged_spot_remains_tracked_after_negative_status(owned):
    _, order, connector, _ = spot_fixture(owned, 600)
    connector._order_tracker.start_tracking_order(order)
    connector._set_current_timestamp(time.time())
    connector._api_get = AsyncMock(return_value=dict(code='51603', data=[]))

    async def exercise():
        for _ in range(connector._order_tracker.lost_order_count_limit + 1):
            await connector._update_orders()
    owned.loop.run_until_complete(asyncio.wait_for(exercise(), 5))
    with owned.manager.get_new_session() as session:
        assert session.get(Order, order.client_order_id).last_status == 'BuyOrderCreated'
    assert connector._order_tracker.fetch_lost_order(order.client_order_id) is None
    assert connector.in_flight_orders[order.client_order_id] is order
    assert connector._order_tracker.needs_short_status_poll()
    assert owned.owner.allow_new_orders


@pytest.mark.asyncio
async def test_oneway_swap_close_sets_reduce_only():
    connector = ReadySwap(trading_pairs=['BTC-USDT'])
    connector.exchange_symbol_associated_to_pair = AsyncMock(return_value='BTC-USDT-SWAP')
    connector._contract_sizes['BTC-USDT'] = Decimal('.1')
    connector._perpetual_trading.set_position_mode(PositionMode.ONEWAY)
    connector._api_post = AsyncMock(return_value=dict(code='0', data=[dict(ordId='123', clOrdId='probe', sCode='0')]))
    for action in [PositionAction.OPEN, PositionAction.CLOSE]:
        await connector._place_order('probe', 'BTC-USDT', Decimal('.2'), TradeType.SELL,
                                     OrderType.LIMIT, Decimal('100'), position_action=action)
    open_request, close_request = connector._api_post.await_args_list
    assert 'reduceOnly' not in open_request.kwargs['data']
    assert close_request.kwargs['data'] == dict(open_request.kwargs['data'], reduceOnly=True)


def test_explicit_insufficient_funds_rejection_retires_the_durable_intent(owned):
    order = intent(owned)
    rest, transport = assistant()
    raw = dict(code='1', data=[dict(clOrdId=order.client_order_id, ordId='', sCode='51008')])
    transport.call.return_value.json.return_value = raw

    async def exercise():
        response = await send(rest)
        with pytest.raises(OKXInsufficientFundsRejection) as rejection:
            check_order_submission(response, order.client_order_id)
        assert not await owned.owner.resolve_order_failure(owned.market, order, rejection.value)

    owned.loop.run_until_complete(asyncio.wait_for(exercise(), 5))
    with owned.manager.get_new_session() as session:
        attempt = session.get(SubmissionAttempt, order.client_order_id)
        assert attempt.state == 'rejected'
        assert attempt.receipt['order']['sCode'] == '51008'
        assert not session.get(Order, order.client_order_id).creation_pending
    assert not owned.store.read()['recovery_state'].get('halt')
    assert owned.owner.allow_new_orders
    assert transport.call.await_count == 1


def test_empty_spot_book_retires_unsent_market_order(owned):
    _, _, connector, _ = spot_fixture(owned, 600)
    connector.order_books['BTC-USDT'] = OrderBook()
    connector._trading_rules['BTC-USDT'] = TradingRule(
        'BTC-USDT', min_order_size=Decimal('.01'), min_notional_size=Decimal('1'),
        min_base_amount_increment=Decimal('.01'), min_price_increment=Decimal('.01'))
    connector._api_request = AsyncMock()

    owned.loop.run_until_complete(connector._create_order(
        TradeType.BUY, 'empty-book-order', 'BTC-USDT', Decimal('.2'), OrderType.MARKET, price=Decimal('NaN')))

    assert 'empty-book-order' not in connector.in_flight_orders
    assert connector._order_tracker.fetch_cached_order('empty-book-order').is_failure
    assert 'empty-book-order' not in owned.owner.active_intents
    with owned.manager.get_new_session() as session:
        assert session.get(Order, 'empty-book-order') is None
    connector._api_request.assert_not_awaited()


def test_spot_market_size_amendment_settles_from_exact_durable_fills(owned):
    _, order, connector, native_fill = spot_fixture(owned, 600)
    order.order_type = OrderType.MARKET
    with owned.manager.get_new_session() as session, session.begin():
        session.get(Order, order.client_order_id).order_type = 'MARKET'
    connector._order_tracker.start_tracking_order(order)
    native_fill['fillSz'] = '0.08'

    async def get(*, path_url, **kwargs):
        assert kwargs['is_auth_required']
        if path_url.endswith('/order'):
            return dict(code='0', data=[dict(instId='BTC-USDT', side='buy', ordId='123', clOrdId=order.client_order_id,
                                             state='filled', ordType='market', tgtCcy='base_ccy', sz='0.08',
                                             accFillSz='0.08', uTime=native_fill['ts'])])
        if path_url.endswith('/fills'):
            return dict(code='0', data=[native_fill])
        raise AssertionError(path_url)

    connector._api_get = AsyncMock(side_effect=get)
    owned.loop.run_until_complete(BotOwnership._refresh_orders(connector, [order]))
    assert order.executed_amount_base == Decimal('.08')
    assert order.current_state is OrderState.FILLED
    with owned.manager.get_new_session() as session:
        assert session.get(Order, order.client_order_id).last_status == 'BuyOrderCompleted'
        assert session.scalars(select(TradeFill)).one().amount == Decimal('.08')


@pytest.mark.parametrize('status', [500, 503])
def test_initial_spot_get_retries_transient_server_error(owned, status):
    core, order, connector, _ = spot_fixture(owned, 600)
    reads = 0

    async def get(*, path_url, **kwargs):
        nonlocal reads
        assert kwargs['is_auth_required']
        if path_url.endswith('/orders-pending'):
            reads += 1
            if reads == 1:
                raise OSError(f'GET returned HTTP status is {status}.')
        else:
            assert path_url.endswith('/positions')
        return dict(code='0', data=[])
    connector._api_get = AsyncMock(side_effect=get)
    owned.loop.run_until_complete(asyncio.wait_for(owned.owner.reconcile(core), 5))
    assert reads == 2 and owned.owner.allow_new_orders
    assert not owned.store.read()['recovery_state'].get('halt')
