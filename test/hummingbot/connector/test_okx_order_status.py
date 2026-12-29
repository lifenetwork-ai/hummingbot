"""Only authoritative absence can release the existing lost-order tracking."""
import asyncio
import time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from bidict import bidict

from hummingbot.connector.derivative.okx_perpetual import okx_perpetual_constants, okx_perpetual_web_utils
from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative
from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
from hummingbot.connector.okx_order_status import (
    OKXFillHistoryIncomplete,
    OKXOrderNotFoundError,
    apply_order_event,
    check_order_submission,
    fill_pages,
    order_status_data,
)
from hummingbot.core.api_throttler.data_types import TaskLog
from hummingbot.core.bot_ownership import BotOwnership
from hummingbot.core.data_type.common import OrderType, PositionAction, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState


@pytest.mark.asyncio
@pytest.mark.parametrize('times_out', [False, True], ids=['cancelled-child', 'batch-timeout'])
async def test_cancel_all_preserves_other_acknowledgments(monkeypatch, times_out):
    connector = OkxExchange('', '', '', trading_pairs=['BTC-USDT'])
    for identity in ('first', 'interrupted', 'last'):
        order = InFlightOrder(identity, 'BTC-USDT', OrderType.LIMIT, TradeType.SELL, Decimal('1'), 100,
                              Decimal('100'), exchange_order_id='venue-' + identity)
        order.current_state = OrderState.OPEN
        connector._order_tracker.start_tracking_order(order)

    async def cancel(_pair, identity):
        if identity == 'interrupted':
            if times_out:
                await asyncio.Future()
            raise asyncio.CancelledError
        return identity

    monkeypatch.setattr(connector, '_execute_cancel', cancel)
    results = await connector.cancel_all(.05 if times_out else 2)
    assert {result.order_id: result.success for result in results} == {
        'first': True, 'interrupted': False, 'last': True}


@pytest.mark.asyncio
@pytest.mark.parametrize('state, immediate', [('live', False), ('partially_filled', False), ('canceled', True)])
async def test_private_event_before_ack_only_wakes_an_immediate_poll_for_terminal_evidence(state, immediate):
    exchange = OkxExchange('', '', '', trading_pairs=[])
    order = InFlightOrder('order', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal('1'), 100,
                          Decimal('100'))
    order._local_submission_in_progress = True
    exchange._order_tracker.start_tracking_order(order)
    states = dict(live=OrderState.OPEN, partially_filled=OrderState.PARTIALLY_FILLED, canceled=OrderState.CANCELED)
    parser = AsyncMock()

    row = dict(clOrdId='order', ordId='111', instId='BTC-USDT', side='buy', state=state)
    await apply_order_event(exchange, row, states, parser)

    assert exchange._poll_notifier.is_set() is immediate
    assert order.exchange_order_id is None and not order.order_fills
    parser.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('connector', [OkxExchange, OkxPerpetualDerivative])
async def test_private_fill_write_timeout_keeps_processing_other_order_updates(connector):
    spot = connector is OkxExchange
    exchange = connector('', '', '', trading_pairs=[]) if spot else connector(trading_pairs=[])
    if not spot:
        exchange._contract_sizes['BTC-USDT'] = Decimal('1')
    tracker = exchange._order_tracker
    for identity, native in [('fill', '101'), ('cancel', '102'), ('next', '103')]:
        tracker.start_tracking_order(InFlightOrder(identity, 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY,
                                                   Decimal('1'), 100, Decimal('100'), exchange_order_id=native))
    tracker.apply_trade_update = AsyncMock(side_effect=TimeoutError('timed out writing fill'))
    tracker.process_order_update = Mock()
    exchange._sleep = AsyncMock()

    async def events():
        inst = 'BTC-USDT' if spot else 'BTC-USDT-SWAP'
        fill = dict(clOrdId='fill', ordId='101', state='filled', uTime='101000', instId=inst, side='buy',
                    posSide='long', tradeId='1', fillSz='1', fillPx='100', fillFee='-.01', fillFeeCcy='USDT')
        cancel = dict(clOrdId='cancel', ordId='102', instId=inst, side='buy', posSide='long',
                      state='canceled', uTime='101001', accFillSz='0')
        following = dict(cancel, clOrdId='next', ordId='103', uTime='101002')
        yield dict(arg={'channel': 'orders'}, data=[fill, cancel])
        yield dict(arg={'channel': 'orders'}, data=[following])

    exchange._iter_user_event_queue = events
    await exchange._user_stream_event_listener()

    tracker.apply_trade_update.assert_awaited_once()
    assert [call.args[0].client_order_id for call in tracker.process_order_update.call_args_list] == ['cancel', 'next']
    assert exchange._poll_notifier.is_set()
    exchange._sleep.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('connector_class', [OkxExchange, OkxPerpetualDerivative])
@pytest.mark.parametrize('different_ack', [False, True])
async def test_cancel_and_status_target_native_id_when_client_id_was_reused(connector_class, different_ack):
    spot = connector_class is OkxExchange
    exchange = connector_class('', '', '', trading_pairs=[]) if spot else connector_class(trading_pairs=[])
    symbol = 'BTC-USDT' if spot else 'BTC-USDT-SWAP'
    exchange._set_trading_pair_symbol_map(bidict({symbol: 'BTC-USDT'}))
    order = InFlightOrder('reused', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal('1'), 100,
                          Decimal('100'), exchange_order_id='111')
    old = dict(clOrdId='reused', ordId='111', instId=symbol, side='buy', state='canceled', uTime='101000', accFillSz='0')
    if not spot:
        old['posSide'] = 'net'
    newer = dict(old, ordId='222', state='live')

    async def get(*, params, **kwargs):
        assert params['instId'] == symbol
        return dict(code='0', data=[old if params.get('ordId') == '111' else newer])

    async def cancel(*, data, **kwargs):
        assert data['instId'] == symbol and data.get('ordId') == '111'
        if different_ack:
            return dict(code='0', data=[dict(newer, sCode='0')])
        return dict(code='1', data=[dict(old, sCode='51401')])

    exchange._api_get, exchange._api_post = get, cancel
    reply = await exchange._request_order_status(order)
    assert reply.exchange_order_id == '111' and reply.new_state is OrderState.CANCELED
    if different_ack:
        with pytest.raises(IOError, match='does not match'):
            await exchange._place_cancel(order.client_order_id, order)
    else:
        assert await exchange._place_cancel(order.client_order_id, order)


@pytest.mark.asyncio
@pytest.mark.parametrize('native_id', [None, '222'])
async def test_pair_history_requires_the_fill_to_belong_to_the_acknowledged_order(native_id):
    exchange = OkxPerpetualDerivative(trading_pairs=['BTC-USDT'], trading_required=False)
    exchange._contract_sizes['BTC-USDT'] = Decimal('.1')
    exchange._set_current_timestamp(100)
    order = InFlightOrder('reused', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal('1'), 100,
                          Decimal('100'), exchange_order_id=native_id, position=PositionAction.OPEN)
    exchange._order_tracker.start_tracking_order(order)
    trade = dict(instId='BTC-USDT-SWAP', ordId='111', clOrdId='reused', side='buy', posSide='long', tradeId='77',
                 billId='88', fee='0', feeCcy='USDT', fillSz='2', fillPx='100', ts='99000')
    exchange._api_get = AsyncMock(return_value=dict(code='0', data=[trade]))
    await exchange._update_pair_trade_history('BTC-USDT')
    assert not order.order_fills and order.executed_amount_base == 0
    order.update_exchange_order_id('222')
    trade.update(ordId='222', ts='101000')
    await exchange._update_pair_trade_history('BTC-USDT')
    await exchange._update_pair_trade_history('BTC-USDT')
    assert order.executed_amount_base == Decimal('.2') and set(order.order_fills) == {'77'}


@pytest.mark.asyncio
async def test_spot_fill_history_requires_every_row_to_parse_in_cleanup():
    exchange = OkxExchange('', '', '', trading_pairs=[])
    order = InFlightOrder('order', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal('1'), 100,
                          Decimal('100'), exchange_order_id='111')
    valid = dict(instId='BTC-USDT', ordId='111', clOrdId='order', side='buy', tradeId='77',
                 fee='0', feeCcy='USDT', fillSz='1', fillPx='100', ts='101000')
    invalid = dict(valid, tradeId='78', feeCcy='')
    exchange._request_order_fills = AsyncMock(return_value=dict(code='0', data=[invalid, valid]))
    assert [trade.trade_id for trade in await exchange._all_trade_updates_for_order(order)] == ['77']
    with pytest.raises(OKXFillHistoryIncomplete):
        await anext(exchange._trade_update_pages(order, strict=True))


@pytest.mark.asyncio
@pytest.mark.parametrize('connector', [OkxExchange, OkxPerpetualDerivative])
@pytest.mark.parametrize('return_err', [True, False])
async def test_signed_get_refreshes_timestamp_once_on_native_expiry(connector, return_err):
    exchange = (connector('', '', '', trading_pairs=[]) if connector is OkxExchange else connector(trading_pairs=[]))
    expired = dict(code='50102', data=[], msg='Timestamp request expired')
    error = IOError('Error executing request GET. HTTP status is 401. Error: {"code": "50102"}')
    transport = AsyncMock()
    transport.execute_request.side_effect = [expired if return_err else error, dict(code='0', data=[])]
    exchange._web_assistants_factory.get_rest_assistant = AsyncMock(return_value=transport)
    exchange._update_time_synchronizer = AsyncMock()
    assert await exchange._api_get(path_url='/api/v5/account/balance', is_auth_required=True,
                                   return_err=return_err) == dict(code='0', data=[])
    exchange._update_time_synchronizer.assert_awaited_once()
    assert transport.execute_request.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('connector', [OkxExchange, OkxPerpetualDerivative])
async def test_expired_concurrent_reads_share_one_clock_refresh_and_never_replay_a_post(connector):
    exchange = connector('', '', '', trading_pairs=[]) if connector is OkxExchange else connector(trading_pairs=[])
    expired = dict(code='50102', data=[])
    received = asyncio.Event()
    calls = 0

    async def reply(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            received.set()
        await received.wait()
        return expired

    transport = AsyncMock()
    transport.execute_request.side_effect = reply
    exchange._web_assistants_factory.get_rest_assistant = AsyncMock(return_value=transport)
    exchange._update_time_synchronizer = AsyncMock()
    reads = [exchange._api_get(path_url='/api/v5/account/balance', is_auth_required=True, return_err=True)
             for _ in range(2)]
    assert await asyncio.wait_for(asyncio.gather(*reads), 2) == [expired, expired]
    assert calls == 4
    assert await exchange._api_post(path_url='/api/v5/trade/order', is_auth_required=True, return_err=True) == expired
    assert calls == 5
    exchange._update_time_synchronizer.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('connector', [OkxExchange, OkxPerpetualDerivative])
async def test_pending_cancel_status_precedes_cached_history_and_still_reads_late_fills(connector):
    exchange = (connector('', '', '', trading_pairs=[]) if connector is OkxExchange else connector(trading_pairs=[]))
    orders = [InFlightOrder(name, 'BTC-USDT', OrderType.LIMIT, TradeType.BUY, Decimal('1'), 100,
                            Decimal('100'), exchange_order_id=name, initial_state=state)
              for name, state in [('pending', OrderState.PENDING_CANCEL), ('closed', OrderState.CANCELED)]]
    for order in orders:
        order._managed_recovery_order = True
        exchange._order_tracker.start_tracking_order(order)
    exchange._order_tracker.stop_tracking_order('closed')
    calls = []

    async def fills(tracked, *, on_invalid):
        calls.append(('fills', tracked.client_order_id))
        yield []

    async def status(tracked_order):
        calls.append(('status', tracked_order.client_order_id))
        raise asyncio.TimeoutError

    exchange._trade_update_pages = fills
    exchange._request_order_status = status
    await exchange._update_order_status()
    assert calls.index(('status', 'pending')) < calls.index(('fills', 'closed'))
    assert sorted(calls) == [('fills', 'closed'), ('fills', 'pending'), ('status', 'pending')]


@pytest.mark.asyncio
@pytest.mark.parametrize('connector', [OkxExchange, OkxPerpetualDerivative])
async def test_open_status_waits_only_for_its_own_fills_and_bounds_concurrency(connector):
    exchange = connector('', '', '', trading_pairs=[]) if connector is OkxExchange else connector(trading_pairs=[])
    ids = ['slow', 'one', 'two', 'three', 'four', 'five']
    for identity in ids:
        exchange._order_tracker.start_tracking_order(InFlightOrder(
            identity, 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal('.1'), 100, Decimal('100'),
            exchange_order_id=identity, initial_state=OrderState.OPEN))
    finished, started = set(), []
    release_fill, release_status, saturated = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def fills(order, *, on_invalid):
        if order.client_order_id == 'slow':
            await release_fill.wait()
        yield []
        finished.add(order.client_order_id)

    async def status(tracked_order):
        started.append(tracked_order.client_order_id)
        if len(started) == 3:
            saturated.set()
        await release_status.wait()
        raise asyncio.TimeoutError

    exchange._trade_update_pages = fills
    exchange._request_order_status = status
    poll = asyncio.create_task(exchange._update_order_status())
    try:
        await asyncio.wait_for(saturated.wait(), 2)
        assert len(started) == 3 and set(started) <= finished
        assert 'slow' not in started
    finally:
        release_status.set()
        release_fill.set()
        await asyncio.wait_for(poll, 2)
    assert sorted(started) == sorted(ids)


@pytest.mark.asyncio
async def test_active_spot_fills_are_polled_while_pending_cancel_status_is_blocked():
    exchange = OkxExchange('', '', '', trading_pairs=['BTC-USDT'], trading_required=False)
    for identity, state in [('canceling', OrderState.PENDING_CANCEL), ('working', OrderState.OPEN)]:
        exchange._order_tracker.start_tracking_order(InFlightOrder(
            identity, 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal('.1'), 100, Decimal('100'),
            exchange_order_id=identity, initial_state=state))
    cancel_read_started, release_cancel_read, live_fills_started = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def status(tracked_order):
        if tracked_order.client_order_id == 'canceling':
            cancel_read_started.set()
            await release_cancel_read.wait()
        raise asyncio.TimeoutError

    async def fills(tracked_order, *, on_invalid):
        if tracked_order.client_order_id == 'working':
            live_fills_started.set()
        yield []

    exchange._request_order_status = status
    exchange._trade_update_pages = fills
    poll = asyncio.create_task(exchange._update_order_status())
    try:
        await asyncio.wait_for(cancel_read_started.wait(), 1)
        await asyncio.wait_for(live_fills_started.wait(), 1)
        assert not poll.done()
    finally:
        release_cancel_read.set()
        await asyncio.wait_for(poll, 2)


@pytest.mark.asyncio
async def test_cancel_ack_during_a_poll_does_not_wait_for_unrelated_fills():
    exchange = OkxExchange('', '', '', trading_pairs=['BTC-USDT'], trading_required=False)
    for identity in ('working', 'cancel-now'):
        exchange._order_tracker.start_tracking_order(InFlightOrder(
            identity, 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal('.1'), 100, Decimal('100'),
            exchange_order_id=identity, initial_state=OrderState.OPEN))
    fill_started, release_fill, status_read = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def fills(*, order, **kwargs):
        if order.client_order_id == 'working':
            fill_started.set()
            await release_fill.wait()
        return {'code': '0', 'data': []}

    async def status(*, tracked_order):
        if tracked_order.client_order_id == 'cancel-now':
            status_read.set()
        raise asyncio.TimeoutError

    exchange._place_cancel = AsyncMock(return_value=True)
    exchange._request_order_fills = fills
    exchange._request_order_status = status
    exchange._update_all_balances = AsyncMock()
    exchange._update_time_synchronizer = AsyncMock()
    exchange._poll_notifier.set()
    poll = exchange._status_polling_task = asyncio.create_task(exchange._status_polling_loop())
    try:
        await asyncio.wait_for(fill_started.wait(), 2)
        assert await exchange._execute_order_cancel_and_process_update(exchange.in_flight_orders['cancel-now'])
        await asyncio.wait_for(status_read.wait(), 1)
        assert not release_fill.is_set()
    finally:
        release_fill.set()
        await exchange.stop_network()
        await asyncio.gather(poll, return_exceptions=True)
        await exchange._web_assistants_factory.close()


@pytest.mark.asyncio
async def test_okx_fill_reads_are_concurrent_and_bounded():
    exchange = OkxExchange('', '', '', trading_pairs=['BTC-USDT'], trading_required=False)
    ids = ('slow', 'ready', 'peer', 'queued')
    started = asyncio.Queue()
    release = {identity: asyncio.Event() for identity in ids}
    for identity in ids:
        exchange._order_tracker.start_tracking_order(InFlightOrder(
            identity, 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal('.1'), 100, Decimal('100'),
            exchange_order_id=identity, initial_state=OrderState.OPEN))

    async def fills(*, order, **kwargs):
        started.put_nowait(order.client_order_id)
        await release[order.client_order_id].wait()
        return {'code': '0', 'data': []}

    exchange._request_order_fills = fills
    exchange._request_order_status = AsyncMock(side_effect=asyncio.TimeoutError)
    poll = asyncio.create_task(exchange._update_order_status())
    try:
        assert [await asyncio.wait_for(started.get(), 1) for _ in range(3)] == list(ids[:3])
        assert started.empty()
        release['ready'].set()
        assert await asyncio.wait_for(started.get(), 1) == 'queued'
        assert not release['slow'].is_set()
    finally:
        for event in release.values():
            event.set()
        await asyncio.wait_for(poll, 2)


@pytest.mark.asyncio
async def test_pending_ack_status_does_not_wait_for_unrelated_fill_requests():
    exchange = OkxExchange('', '', '', trading_pairs=['BTC-USDT'], trading_required=False)
    fill_started, release_fill = asyncio.Event(), asyncio.Event()
    for identity, state, native_id in [('working', OrderState.OPEN, '11'), ('restored', OrderState.PENDING_CREATE, None),
                                       ('unadmitted', OrderState.PENDING_CREATE, None)]:
        tracked = InFlightOrder(identity, 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal('.1'), 100,
                                Decimal('100'), exchange_order_id=native_id, initial_state=state)
        tracked._local_submission_in_progress = identity == 'unadmitted'
        exchange._order_tracker.start_tracking_order(tracked)

    async def fills(*, order, **kwargs):
        if order.client_order_id == 'working':
            fill_started.set()
            await release_fill.wait()
        return {'code': '0', 'data': []}

    async def status(tracked_order):
        if tracked_order.client_order_id == 'restored':
            return exchange._order_update_from_data(tracked_order, dict(clOrdId='restored', ordId='12', state='live', uTime='100001'))
        raise asyncio.TimeoutError

    exchange._request_order_fills = fills
    exchange._request_order_status = AsyncMock(side_effect=status)
    poll = asyncio.create_task(exchange._update_order_status())
    try:
        await asyncio.wait_for(fill_started.wait(), 1)
        restored = exchange.in_flight_orders['restored']
        assert await asyncio.wait_for(restored.get_exchange_order_id(), 1) == '12'
        assert restored.current_state == OrderState.OPEN
        assert not poll.done()
    finally:
        release_fill.set()
        await asyncio.wait_for(poll, 2)
    assert [call.kwargs['tracked_order'].client_order_id for call in exchange._request_order_status.await_args_list] == ['restored', 'working']


@pytest.mark.asyncio
@pytest.mark.parametrize('perpetual', [False, True])
@pytest.mark.parametrize('pending_state', [OrderState.PENDING_CREATE, OrderState.PENDING_CANCEL])
async def test_urgent_order_status_reads_are_concurrent_and_bounded(perpetual, pending_state):
    exchange = (OkxPerpetualDerivative(trading_pairs=['BTC-USDT'], trading_required=False) if perpetual
                else OkxExchange('', '', '', trading_pairs=['BTC-USDT'], trading_required=False))
    if perpetual:
        exchange._contract_sizes['BTC-USDT'] = Decimal('1')
    ids = ('slow', 'ready', 'peer', 'queued')
    started = asyncio.Queue()
    release = {identity: asyncio.Event() for identity in ids}
    canceling = pending_state is OrderState.PENDING_CANCEL
    confirmed_state = OrderState.CANCELED if canceling else OrderState.OPEN
    venue_state = 'canceled' if canceling else 'live'
    for index, identity in enumerate(ids, 11):
        exchange._order_tracker.start_tracking_order(InFlightOrder(
            identity, 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal('.1'), 100, Decimal('100'),
            exchange_order_id=str(index) if canceling else None, initial_state=pending_state))

    async def status(order):
        identity = order.client_order_id
        started.put_nowait(identity)
        await release[identity].wait()
        if identity != 'ready':
            raise asyncio.TimeoutError
        row = dict(clOrdId=identity, ordId='12', instId=order.trading_pair, side='buy',
                   state=venue_state, uTime='100001', accFillSz='0')
        if perpetual:
            row.update(instId=order.trading_pair + '-SWAP', posSide='net')
        return {'code': '0', 'data': [row]}

    confirmed = asyncio.Event()
    tracker = exchange._order_tracker
    process_update = tracker.process_order_update

    def track_confirmation(update):
        task = process_update(update)
        if update.client_order_id == 'ready':
            task.add_done_callback(lambda _: confirmed.set())
        return task

    tracker.process_order_update = track_confirmation
    exchange._request_order_update = AsyncMock(side_effect=status)
    exchange._request_order_fills = AsyncMock(return_value={'code': '0', 'data': []})
    poll = asyncio.create_task(exchange._update_order_status())
    try:
        assert {await asyncio.wait_for(started.get(), 2) for _ in range(3)} == set(ids[:3])
        assert started.empty()
        ready = exchange.in_flight_orders['ready']
        release['ready'].set()
        await asyncio.wait_for(confirmed.wait(), 2)
        assert ready.current_state is confirmed_state and ready.exchange_order_id == '12'
        assert await asyncio.wait_for(started.get(), 2) == 'queued'
        assert not release['slow'].is_set()
    finally:
        for event in release.values():
            event.set()
        await asyncio.wait_for(poll, 2)
    assert exchange._request_order_update.await_count == len(ids)


@pytest.mark.asyncio
async def test_pending_cancel_status_does_not_wait_for_the_perpetual_fills_budget(monkeypatch):
    exchange = OkxPerpetualDerivative(trading_pairs=['BTC-USDT'], trading_required=False)
    exchange._set_trading_pair_symbol_map(bidict({'BTC-USDT-SWAP': 'BTC-USDT'}))
    exchange._contract_sizes['BTC-USDT'] = Decimal('1')
    order = InFlightOrder('pending', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal('1'), 100,
                          Decimal('100'), exchange_order_id='1', initial_state=OrderState.PENDING_CANCEL)
    exchange._order_tracker.start_tracking_order(order)
    fill_limit_id = okx_perpetual_web_utils.get_rest_api_limit_id_for_endpoint(
        'GET', okx_perpetual_constants.REST_USER_TRADE_RECORDS[okx_perpetual_constants.ENDPOINT])
    throttle = exchange._throttler
    fill_limit, _ = throttle.get_related_limits(fill_limit_id)
    throttle._task_logs.extend(TaskLog(time.time(), fill_limit, 1) for _ in range(fill_limit.limit))
    status_read = asyncio.Event()

    async def read(*, throttler_limit_id, **kwargs):
        async with throttle.execute_task(throttler_limit_id):
            if throttler_limit_id == fill_limit_id:
                return dict(code='0', data=[])
            status_read.set()
            row = dict(clOrdId='pending', ordId='1', instId='BTC-USDT-SWAP', side='buy',
                       posSide='net', state='canceled', uTime='101000', accFillSz='0')
            return {'code': '0', 'data': [row]}

    rest = SimpleNamespace(execute_request=read)
    monkeypatch.setattr(exchange._web_assistants_factory, 'get_rest_assistant', AsyncMock(return_value=rest))
    poll = asyncio.create_task(exchange._update_order_status())
    try:
        await asyncio.wait_for(status_read.wait(), 1)
        throttle._task_logs.clear()
        await asyncio.wait_for(poll, 2)
        assert (fill_limit.limit, fill_limit.time_interval) == (60, 2)
        assert order.current_state is OrderState.CANCELED
    finally:
        poll.cancel()
        await asyncio.gather(poll, return_exceptions=True)


@pytest.mark.parametrize('code,rows', [
    ('1', [{'sCode': '0'}]), (None, [{'sCode': '0'}]), ('0', [{'sCode': '0'}] * 2),
    ('0', [{}]), ('0', []), ('0', [None]), ('0', [{'sCode': '0', 'ordId': ' '}])])
def test_single_order_ack_requires_one_successful_result(code, rows):
    data = [dict({'clOrdId': 'order', 'ordId': '123'}, **row) if row is not None else row for row in rows]
    with pytest.raises(IOError):
        check_order_submission({'code': code, 'data': data}, 'order')


@pytest.mark.asyncio
@pytest.mark.parametrize('last', [[], [{'billId': '100'}], [{'billId': '101'}], [{}], [{'billId': '97', 'ordId': 'other'}]],
                         ids=['exact-page', 'repeated-boundary', 'newer-bill', 'missing-id', 'different-order'])
async def test_fill_pagination_accepts_only_older_bills_for_the_requested_order(last):
    page = [dict(billId=str(i), ordId='venue') for i in range(199, 99, -1)]
    following = [{'ordId': 'venue', **bill} for bill in last]
    fetch = AsyncMock(side_effect=[dict(code='0', data=page), dict(code='0', data=following)])
    pages = fill_pages(fetch, order_id='venue')
    assert await anext(pages) == page
    if following:
        with pytest.raises(IOError):
            await anext(pages)
    else:
        assert [rest async for rest in pages] == [[]]
    fetch.assert_awaited_with(after='100')


@pytest.mark.parametrize("connector", [OkxExchange, OkxPerpetualDerivative])
@pytest.mark.parametrize("response", [
    {"code": "0", "data": []}, {"code": "0", "data": None}, {}, [],
    {"code": "50011", "data": []}, {"code": "50113", "data": []},
    {"code": "51603"}, {"code": "51603", "data": [{"state": "live"}]},
    {"code": "0", "data": [None]},
])
@pytest.mark.asyncio
async def test_ambiguous_response_is_not_order_absence(connector, response):
    source = SimpleNamespace(_request_order_update=AsyncMock(return_value=response))
    with pytest.raises(IOError) as error:
        await connector._request_order_status(source, SimpleNamespace())
    assert not connector._is_order_not_found_during_status_update_error(source, error.value)


@pytest.mark.parametrize("connector", [OkxExchange, OkxPerpetualDerivative])
@pytest.mark.asyncio
async def test_network_timeout_is_not_order_absence(connector):
    source = SimpleNamespace(_request_order_update=AsyncMock(side_effect=asyncio.TimeoutError))
    with pytest.raises(asyncio.TimeoutError) as error:
        await connector._request_order_status(source, SimpleNamespace())
    assert not connector._is_order_not_found_during_status_update_error(source, error.value)


def test_only_explicit_absence_has_the_typed_error():
    with pytest.raises(OKXOrderNotFoundError):
        order_status_data({"code": "51603", "data": []})
    value = {"state": "live", "ordId": "id"}
    assert order_status_data({"code": "0", "data": [value]}) == value


@pytest.mark.parametrize("connector", [OkxExchange, OkxPerpetualDerivative])
def test_status_error_retains_existing_time_sync_detection(connector):
    with pytest.raises(IOError) as error:
        order_status_data({"code": "50113", "msg": "private-message", "data": []})
    assert connector._is_request_exception_related_to_time_synchronizer(None, error.value)
    assert "private-message" not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize('connector', [OkxExchange, OkxPerpetualDerivative])
@pytest.mark.parametrize('missing', [False, True])
async def test_stale_status_read_cannot_update_replacement(connector, missing):
    spot = connector is OkxExchange
    exchange = connector('', '', '', trading_pairs=[]) if spot else connector(trading_pairs=[])
    tracker = exchange._order_tracker
    old = InFlightOrder('reused', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal('1'), 100,
                        Decimal('100'), exchange_order_id='111', initial_state=OrderState.OPEN)
    replacement = InFlightOrder('reused', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal('1'), 120,
                                Decimal('100'))
    tracker.start_tracking_order(old)

    async def status(order):
        assert order is old
        tracker.start_tracking_order(replacement)
        if missing:
            return dict(code='51603', data=[])
        return dict(code='0', data=[dict(instId='BTC-USDT' if spot else 'BTC-USDT-SWAP', clOrdId='reused',
                                         ordId='111', state='live', side='buy', uTime='110000', cTime='100000',
                                         posSide='long', ordType='post_only', px='100', sz='1', accFillSz='0')])

    exchange._request_order_update = status
    await exchange._update_orders_with_error_handler([old], exchange._handle_update_error_for_active_order)
    await asyncio.sleep(0)
    assert replacement.current_state is OrderState.PENDING_CREATE
    assert replacement.exchange_order_id is None
    assert 'reused' not in tracker._order_not_found_records


@pytest.mark.asyncio
@pytest.mark.parametrize('connector', [OkxExchange, OkxPerpetualDerivative])
async def test_overlapping_lost_and_regular_polls_share_fill_read(connector):
    exchange = connector('', '', '', trading_pairs=[]) if connector is OkxExchange else connector(trading_pairs=[])
    lost = InFlightOrder('lost', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal('1'), 100,
                         Decimal('100'), exchange_order_id='111', initial_state=OrderState.FAILED)
    exchange._order_tracker.restore_tracking_states({'lost': lost.to_json()})
    started, release = asyncio.Event(), asyncio.Event()

    async def fills(order):
        started.set()
        await release.wait()
        return dict(code='0', data=[])

    exchange._request_order_fills = AsyncMock(side_effect=fills)
    exchange._request_order_status = AsyncMock(side_effect=asyncio.TimeoutError)
    regular = asyncio.create_task(exchange._update_order_status())
    try:
        await asyncio.wait_for(started.wait(), 2)
        other = asyncio.create_task(exchange._update_lost_orders_status())
        await asyncio.sleep(0)
    finally:
        release.set()
        await asyncio.wait_for(regular, 2)
    await asyncio.wait_for(other, 2)
    assert exchange._request_order_fills.await_count == 1
    await exchange._update_lost_orders_status()
    assert exchange._request_order_fills.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('connector', [OkxExchange, OkxPerpetualDerivative])
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('overfill', [False, True])
async def test_private_invalid_fill_defers_status_and_can_be_corrected(connector, side, overfill):
    spot = connector is OkxExchange
    exchange = connector('', '', '', trading_pairs=[]) if spot else connector(trading_pairs=[])
    if not spot:
        exchange._contract_sizes['BTC-USDT'] = Decimal('1')
    order = InFlightOrder('maker', 'BTC-USDT', OrderType.LIMIT_MAKER, side, Decimal('2'), 100,
                          Decimal('100'), exchange_order_id='111', initial_state=OrderState.OPEN)
    exchange._order_tracker.start_tracking_order(order)
    buy = side == TradeType.BUY
    row = dict(instId='BTC-USDT' if spot else 'BTC-USDT-SWAP', clOrdId='maker', ordId='111', side=side.name.lower(),
               posSide='long' if buy else 'short', tradeId='77', fillSz='1', fillFee='0', fillFeeCcy='USDT',
               fillPx='101' if buy else '99', state='partially_filled', uTime='110000')

    if overfill:
        row.update(fillSz='3', fillPx='100')

    async def receive():
        if spot:
            await apply_order_event(exchange, row, {'partially_filled': OrderState.PARTIALLY_FILLED},
                                    exchange._trade_update_from_fill)
        else:
            await exchange._process_order_event_message(row)
        await asyncio.sleep(0)

    await receive()
    assert not order.order_fills and exchange._poll_notifier.is_set()
    assert order.current_state == OrderState.OPEN
    row.update(fillSz='1', fillPx='99' if buy else '101')
    await receive()
    assert order.executed_amount_base == 1


@pytest.mark.asyncio
async def test_replacement_between_status_dispatch_and_processing_ignores_old_ack():
    exchange = OkxExchange('', '', '', trading_pairs=[])
    tracker = exchange._order_tracker
    order = InFlightOrder('reused', 'BTC-USDT', OrderType.LIMIT, TradeType.BUY, Decimal('1'), 100, Decimal('100'))
    tracker.start_tracking_order(order)
    update = exchange._order_update_from_data(order, dict(state='live', ordId='111', uTime='110000'))
    task = tracker.process_order_update(update)
    replacement = InFlightOrder('reused', 'BTC-USDT', OrderType.LIMIT, TradeType.BUY, Decimal('1'), 120, Decimal('100'))
    tracker.start_tracking_order(replacement)
    await task
    assert replacement.current_state is OrderState.PENDING_CREATE and replacement.exchange_order_id is None


@pytest.mark.asyncio
async def test_shared_poll_retries_a_rejected_page_instead_of_reusing_it():
    exchange = OkxExchange('', '', '', trading_pairs=[])
    order = InFlightOrder('maker', 'BTC-USDT', OrderType.LIMIT, TradeType.BUY, Decimal('1'), 100,
                          Decimal('100'), exchange_order_id='111', initial_state=OrderState.OPEN)
    exchange._order_tracker.start_tracking_order(order)
    started, release = asyncio.Event(), asyncio.Event()
    sizes = iter(['2', '1'])

    async def read(order):
        size = next(sizes)
        started.set()
        await release.wait()
        fill = dict(instId='BTC-USDT', clOrdId='maker', ordId='111', side='buy', tradeId='77',
                    fillSz=size, fee='0', feeCcy='USDT', fillPx='100', ts='110000')
        return dict(code='0', data=[fill])

    exchange._request_order_fills = read
    first = asyncio.create_task(exchange._poll_order_fills(order))
    await asyncio.wait_for(started.wait(), 2)
    second = asyncio.create_task(exchange._poll_order_fills(order))
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait_for(asyncio.gather(first, second), 2)
    assert order.executed_amount_base == order.amount and set(order.order_fills) == {'77'}


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel_leader', [True, False])
async def test_shared_fill_read_recovers_after_reader_cancellation(cancel_leader):
    exchange = OkxExchange('', '', '', trading_pairs=[])
    order = InFlightOrder('lost', 'BTC-USDT', OrderType.LIMIT, TradeType.BUY, Decimal('1'), 100, Decimal('100'),
                          exchange_order_id='111', initial_state=OrderState.FAILED)
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def read(order):
        calls.append(order.client_order_id)
        started.set()
        await release.wait()
        return dict(code='0', data=[])

    exchange._request_order_fills = read
    first = asyncio.create_task(exchange._poll_order_fills(order))
    await asyncio.wait_for(started.wait(), 2)
    second = asyncio.create_task(exchange._poll_order_fills(order))
    await asyncio.sleep(0)
    cancelled, remaining = (first, second) if cancel_leader else (second, first)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    release.set()
    await asyncio.wait_for(remaining, 2)
    assert not exchange._fill_reads
    assert len(calls) == (2 if cancel_leader else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize('connector', [OkxExchange, OkxPerpetualDerivative])
async def test_new_order_receives_ack_and_fill_after_terminal_client_id_reuse(connector):
    spot = connector is OkxExchange
    exchange = connector('', '', '', trading_pairs=[]) if spot else connector(trading_pairs=[])
    if not spot:
        exchange._contract_sizes['BTC-USDT'] = Decimal('.01')
    tracker = exchange._order_tracker
    old = InFlightOrder('reuse', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal('1'), 100,
                        Decimal('100'), exchange_order_id='111', initial_state=OrderState.CANCELED)
    tracker.start_tracking_order(old)
    tracker.stop_tracking_order(old.client_order_id)
    new = InFlightOrder('reuse', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal('1'), 120, Decimal('100'))
    tracker.start_tracking_order(new)
    row = dict(state='live', clOrdId='reuse', ordId='222', instId='BTC-USDT' if spot else 'BTC-USDT-SWAP',
               side='buy', posSide='long', uTime='122000', cTime='120000')
    exchange._request_order_update = AsyncMock(return_value=dict(code='0', data=[row]))
    await tracker.process_order_update(await exchange._request_order_status(new))
    assert new.current_state is OrderState.OPEN and new.exchange_order_id == '222'
    assert tracker.all_fillable_orders['reuse'] is tracker.fetch_fillable_order('reuse') is new
    fill = dict(row, tradeId='2', fee='0', feeCcy='USDT', fillPx='100', fillSz='.1' if spot else '10', ts='123000')
    exchange._request_order_fills = AsyncMock(return_value=dict(code='0', data=[fill]))
    await exchange._update_orders_fills([new])
    assert new.executed_amount_base == Decimal('.1') and not old.order_fills


@pytest.mark.asyncio
@pytest.mark.parametrize('connector', [OkxExchange, OkxPerpetualDerivative])
async def test_proved_cached_history_coalesces_only_successful_reads_and_keeps_late_fills(connector, monkeypatch):
    spot = connector is OkxExchange
    exchange = connector('', '', '', trading_pairs=[]) if spot else connector(trading_pairs=[])
    if not spot:
        exchange._contract_sizes['BTC-USDT'] = Decimal('.01')
    tracker = exchange._order_tracker
    order = InFlightOrder('closed', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal('1'), 100,
                          Decimal('100'), exchange_order_id='111', initial_state=OrderState.CANCELED)
    order._managed_terminal_proved = True
    tracker.start_tracking_order(order)
    tracker.stop_tracking_order('closed')
    fill = dict(clOrdId='closed', ordId='111', instId='BTC-USDT' if spot else 'BTC-USDT-SWAP',
                side='buy', posSide='long', tradeId='2', fee='0', feeCcy='USDT', fillPx='100',
                fillSz='.1' if spot else '10', ts='123000')
    empty = dict(code='0', data=[])
    mixed = dict(code='0', data=[dict(fill, fee=''), fill])
    exchange._request_order_fills = AsyncMock(side_effect=[IOError(), empty, mixed, mixed, empty, empty])
    now = time.monotonic()
    monkeypatch.setattr('hummingbot.connector.okx_account_poll.monotonic', lambda: now, raising=False)
    for _ in range(4):
        await exchange._update_order_status()
    assert exchange._request_order_fills.await_count == 2
    now += exchange.SHORT_POLL_INTERVAL
    await exchange._update_order_status()
    assert order.executed_amount_base == Decimal('.1')
    # A malformed sibling must not hide a valid execution or suppress retries.
    await exchange._update_order_status()
    await exchange._update_order_status()
    assert exchange._request_order_fills.await_count == 5
    order._terminal_proof_pending = True
    await exchange._update_order_status()
    assert exchange._request_order_fills.await_count == 6


@pytest.mark.asyncio
@pytest.mark.parametrize('bad_bill', ['102', '201'])
async def test_full_page_cannot_skip_or_replay_a_bill_inside_the_page(bad_bill):
    page = [dict(billId=str(i), ordId='venue') for i in range(200, 100, -1)]
    page[-1]['billId'] = bad_bill
    fetch = AsyncMock(return_value=dict(code='0', data=page))
    with pytest.raises(IOError, match='cursor'):
        await anext(fill_pages(fetch, order_id='venue'))
    fetch.assert_awaited_once()


@pytest.mark.asyncio
async def test_isolated_recovery_owns_only_its_pending_status_reads(monkeypatch):
    from hummingbot.core import order_submission_guard

    exchange = OkxExchange('', '', '', trading_pairs=['BTC-USDT'], trading_required=False)
    recovery = SimpleNamespace(isolated=True, quarantined={'unknown': {}})
    guard = SimpleNamespace(scoped_recovery_enabled=True, connectors={'okx': exchange}, automatic_recovery=recovery)
    monkeypatch.setattr(order_submission_guard, '_guard', guard)
    monkeypatch.setattr(order_submission_guard, 'postgres_requested', lambda: True)
    for key in ('unknown', 'peer'):
        order = InFlightOrder(key, 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal('1'), 100, Decimal('100'))
        exchange._order_tracker.start_tracking_order(order)
    reads = []

    async def status(tracked_order):
        reads.append(tracked_order.client_order_id)
        raise OKXOrderNotFoundError('51603')

    exchange._request_order_status = status
    exchange._handle_update_error_for_active_order = AsyncMock()
    for _ in range(5):
        await exchange._update_order_status()
    assert reads == ['peer'] * 5
    # Proof may have learned an ordId but still be waiting for the fill pages.
    exchange.in_flight_orders['unknown'].update_exchange_order_id('123')
    exchange._request_order_fills = AsyncMock(return_value={'code': '0', 'data': []})
    await exchange._update_order_status()
    assert reads == ['peer'] * 6
    exchange._request_order_fills.assert_awaited_once()
    recovery.quarantined.clear()
    await exchange._update_order_status()
    assert sorted(reads[-2:]) == ['peer', 'unknown']


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
async def test_rotation_cancel_does_not_restart_polling_unknown_create(monkeypatch, side):
    from hummingbot.core import order_submission_guard as guard

    exchange = OkxExchange('', '', '', trading_pairs=['BTC-USDT'], trading_required=False)
    identity = 'lost-ack'
    order = InFlightOrder(identity, 'BTC-USDT', OrderType.LIMIT_MAKER, side, Decimal('1'), time.time(), Decimal('100'))
    exchange._order_tracker.start_tracking_order(order)
    recovery = SimpleNamespace(isolated=True, quarantined={identity: {}})
    owner = SimpleNamespace(scoped_recovery_enabled=True, connectors={'okx': exchange}, automatic_recovery=recovery,
                            sent_intents={identity})
    monkeypatch.setattr(guard, '_guard', owner)
    monkeypatch.setattr(guard, 'postgres_requested', lambda: True)
    exchange.exchange_symbol_associated_to_pair = AsyncMock(return_value='BTC-USDT')
    exchange._api_post = AsyncMock(return_value={'code': '1', 'data': [{'clOrdId': identity, 'ordId': '', 'sCode': '51400'}]})
    exchange._request_order_status = AsyncMock(side_effect=OKXOrderNotFoundError('51603'))
    exchange._handle_update_error_for_active_order = AsyncMock()
    assert await exchange._execute_order_cancel_and_process_update(order)
    await asyncio.sleep(0)
    assert order.is_pending_cancel_confirmation
    for _ in range(5):
        await exchange._update_order_status()
    exchange._request_order_status.assert_not_awaited()
    # An acknowledged order awaiting cancellation still needs normal terminal readback.
    order.update_exchange_order_id('123')
    exchange._request_order_fills = AsyncMock(return_value={'code': '0', 'data': []})
    await exchange._update_order_status()
    exchange._request_order_status.assert_awaited_once()
    exchange._api_post.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('connector', [OkxExchange, OkxPerpetualDerivative])
async def test_shutdown_proof_owns_only_its_exact_cancel_reads_until_drained(connector):
    exchange = connector('', '', '', trading_pairs=[]) if connector is OkxExchange else connector(trading_pairs=[])
    order, peer = [InFlightOrder(name, 'BTC-USDT', OrderType.LIMIT, TradeType.BUY, Decimal('1'), 100,
                                 Decimal('100'), exchange_order_id=name, initial_state=OrderState.PENDING_CANCEL)
                   for name in ('target', 'peer')]
    for tracked in (order, peer):
        exchange._order_tracker.start_tracking_order(tracked)
    exchange._request_order_status = AsyncMock(side_effect=asyncio.TimeoutError)
    errors = AsyncMock()
    barrier = asyncio.Future()
    proof = asyncio.create_task(BotOwnership._refresh_orders(exchange, [order], cancellation=barrier))
    try:
        await asyncio.sleep(0)
        await exchange._read_cancel_statuses([order, peer], errors, after_ack=True)
        await exchange._update_orders_with_error_handler([order], errors)
        exchange._request_order_status.assert_awaited_once_with(tracked_order=peer)
    finally:
        proof.cancel()
        await asyncio.gather(proof, return_exceptions=True)
        barrier.cancel()
    await exchange._read_cancel_statuses([order], errors, after_ack=True)
    exchange._request_order_status.assert_awaited_with(tracked_order=order)


@pytest.mark.asyncio
@pytest.mark.parametrize('connector', [OkxExchange, OkxPerpetualDerivative])
async def test_shutdown_cancel_burst_keeps_both_fresh_proofs_without_urgent_duplicates(connector):
    exchange = connector('', '', '', trading_pairs=[]) if connector is OkxExchange else connector(trading_pairs=[])
    orders = [InFlightOrder(str(i), 'BTC-USDT', OrderType.LIMIT, side, Decimal('1'), 100, Decimal('100'),
                            exchange_order_id=f'venue-{i}', initial_state=OrderState.PENDING_CANCEL)
              for i, side in enumerate([TradeType.BUY, TradeType.SELL] * 10)]
    for order in orders:
        exchange._order_tracker.start_tracking_order(order)

    async def status(tracked_order):
        return SimpleNamespace(exchange_order_id=tracked_order.exchange_order_id)

    exchange._request_order_status = AsyncMock(side_effect=status)
    exchange._all_trade_updates_for_order = AsyncMock(return_value=[])
    exchange._order_tracker.process_order_update = AsyncMock()

    async def cancel():
        await exchange._read_cancel_statuses(orders, AsyncMock(), after_ack=True)

    await BotOwnership._refresh_orders(exchange, orders, cancellation=asyncio.create_task(cancel()), worker_limit=10)
    await BotOwnership._refresh_orders(exchange, orders, worker_limit=10)
    for read in (exchange._request_order_status, exchange._all_trade_updates_for_order):
        assert read.await_count == 2 * len(orders)
        for order in orders:
            assert sum(call.args == (order,) for call in read.await_args_list) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('connector', [OkxExchange, OkxPerpetualDerivative])
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
async def test_shutdown_verified_cancel_can_progress_before_slow_peer(connector, side):
    exchange = connector('', '', '', trading_pairs=[]) if connector is OkxExchange else connector(trading_pairs=[])
    orders = [InFlightOrder(name, 'BTC-USDT', OrderType.LIMIT_MAKER, side, Decimal('1'), 100, Decimal('100'),
                            exchange_order_id='venue-' + name, initial_state=OrderState.OPEN)
              for name in ('slow', 'rejected', 'fast')]
    for order in orders:
        exchange._order_tracker.start_tracking_order(order)
    barrier = asyncio.Future()
    read = asyncio.Queue()

    async def status(order):
        read.put_nowait(order)
        return SimpleNamespace(exchange_order_id=order.exchange_order_id)

    exchange._request_order_status = AsyncMock(side_effect=status)
    exchange._all_trade_updates_for_order = AsyncMock(return_value=[])
    recorded = asyncio.Future()
    recorded.set_result(None)
    exchange._order_tracker.process_order_update = Mock(return_value=recorded)
    exchange._place_cancel = AsyncMock(side_effect=[False, True, True])
    proof = asyncio.create_task(BotOwnership._refresh_orders(exchange, orders, cancellation=barrier, worker_limit=1))
    try:
        await asyncio.sleep(0)
        assert not await exchange._execute_order_cancel_and_process_update(orders[1])
        assert await exchange._execute_order_cancel_and_process_update(orders[2])
        assert await exchange._execute_order_cancel_and_process_update(orders[2])
        # One worker, and the only successful ACK came last in the list.
        assert await asyncio.wait_for(read.get(), 1) is orders[2]
        assert not barrier.done() and not proof.done()
        barrier.set_result(True)
        await asyncio.wait_for(proof, 1)
        assert [read.get_nowait(), read.get_nowait()] == orders[:2]
        assert read.empty()
        assert exchange._all_trade_updates_for_order.await_count == len(orders)
        assert not exchange._shutdown_reads
    finally:
        barrier.cancel()
        proof.cancel()
        await asyncio.gather(proof, return_exceptions=True)


@pytest.mark.asyncio
async def test_failed_cancel_barrier_never_releases_unknown_or_replaced_orders():
    exchange = OkxExchange('', '', '', trading_pairs=[])
    orders = [InFlightOrder(name, 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.SELL, Decimal('1'), 100,
                            Decimal('100'), exchange_order_id=venue, initial_state=OrderState.OPEN)
              for name, venue in [('unknown', None), ('replaced', 'venue')]]
    barrier = asyncio.Future()
    exchange._place_cancel = AsyncMock(return_value=True)
    exchange._order_tracker.process_order_update = Mock()
    exchange._request_order_status = AsyncMock()
    proof = asyncio.create_task(BotOwnership._refresh_orders(exchange, orders, cancellation=barrier))
    try:
        await asyncio.sleep(0)
        orders[0].update_exchange_order_id('late')
        orders[1].update_exchange_order_id('other')
        for order in orders:
            await exchange._execute_order_cancel_and_process_update(order)
        await asyncio.sleep(0)
        barrier.set_exception(OSError('cancel failed'))
        with pytest.raises(OSError, match='cancel failed'):
            await asyncio.wait_for(proof, 1)
        exchange._request_order_status.assert_not_awaited()
        assert not exchange._shutdown_reads
    finally:
        barrier.cancel()
        proof.cancel()
        await asyncio.gather(proof, return_exceptions=True)
