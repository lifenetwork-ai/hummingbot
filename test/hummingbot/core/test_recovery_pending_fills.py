import asyncio
import time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hummingbot.cli.recovery_runtime import RecoveryReader
from hummingbot.connector.exchange.okx.okx_constants import OKX_ORDER_DETAILS_LIMIT_ID, OKX_ORDER_DETAILS_PATH
from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
from hummingbot.core.automatic_recovery import MAX_RECOVERY_WORKERS
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
from hummingbot.core.recovery import RecoveryBlocked
from hummingbot.core.recovery_pending_fills import verify_pending_fills
from hummingbot.model.runtime_journal import credential_fingerprint


def pending_orders(count):
    connector = SimpleNamespace(name='okx', authenticator=SimpleNamespace(api_key='offline'))
    items, responses = [], {}
    for index in range(count):
        identity, exchange_id = f'client-{index}', str(index + 1)
        order = InFlightOrder(client_order_id=identity, exchange_order_id=exchange_id, trading_pair='BTC-USDT',
                              order_type=OrderType.LIMIT_MAKER, trade_type=TradeType.BUY, amount=Decimal('1'),
                              price=Decimal('100'), creation_timestamp=1700000000, initial_state=OrderState.FILLED)
        order.executed_amount_base = order.amount
        items.append(dict(id=identity, pair=order.trading_pair, credential_fingerprint=credential_fingerprint(connector),
                          executor={'custom_info': {'held_position_orders': [order.to_json()]}},
                          fills=[{'journal_id': count - index}]))
        native = dict(clOrdId=identity, ordId=exchange_id, instId=order.trading_pair, side='buy',
                      ordType='post_only', tdMode='cash', sz='1', px='100', accFillSz='1', state='filled')
        responses[identity] = dict(code='0', data=[native])
    return connector, {'pending_fill_transfers': items}, responses


@pytest.mark.asyncio
async def test_pending_fill_uses_the_saved_native_id_when_client_id_was_reused():
    connector, snapshot, responses = pending_orders(1)
    filled = responses['client-0']['data'][0]
    later = dict(filled, ordId='2', state='live', accFillSz='0')

    async def read(*, params, **kwargs):
        return dict(code='0', data=[filled if params.get('ordId') == '1' else later])

    assert await verify_pending_fills(snapshot, {'okx': SimpleNamespace(connector=connector, _api_get=read)}) == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize('archive', ['matches', 'reused_id', 'wrong_id', 'missing'])
async def test_pending_fill_checks_positive_archived_order_on_explicit_absence(archive):
    connector = OkxExchange('offline', 'offline', 'offline', trading_pairs=[], trading_required=False)
    _, snapshot, responses = pending_orders(1)
    item = snapshot['pending_fill_transfers'][0]
    item['credential_fingerprint'] = credential_fingerprint(connector)
    saved = item['executor']['custom_info']['held_position_orders'][0]
    saved['creation_timestamp'] = int(time.time()) - 8 * 86400
    stamp = int(saved['creation_timestamp'] * 1000)
    native = dict(responses[item['id']]['data'][0], cTime=str(stamp), uTime=str(stamp + 10))
    if archive == 'wrong_id':
        native['ordId'] = 'other'
    rows = [native] if archive != 'missing' else []
    if archive == 'reused_id':
        rows.insert(0, dict(native, ordId='2', cTime=str(stamp + 5000), uTime=str(stamp + 6000),
                            state='canceled', accFillSz='0'))
    paths = []

    async def read(*, path_url, params, is_auth_required, **kwargs):
        assert is_auth_required and params['instId'] == item['pair']
        paths.append(path_url.rsplit('/', 1)[-1])
        if paths[-1] == 'order':
            return dict(code='51603', data=[])
        assert params['ordType'] == 'post_only' and int(params['begin']) <= stamp <= int(params['end'])
        return dict(code='0', data=rows if paths[-1] == 'orders-history-archive' else [])

    connector._api_get = read
    proof = verify_pending_fills(snapshot, {'okx': RecoveryReader(connector)})
    if archive in ('matches', 'reused_id'):
        assert await proof == [1]
    else:
        with pytest.raises(RecoveryBlocked, match='recovery_pending_fills_unproven'):
            await proof
    assert paths == ['order', 'orders-history', 'orders-history-archive']


@pytest.mark.asyncio
@pytest.mark.parametrize('response,blocker', [
    ({'code': '51603', 'data': [{}]}, 'recovery_pending_fills_unproven'),
    ({'code': '0', 'data': [{'ordId': '2', 'clOrdId': 'other'}]}, 'recovery_pending_fills_unproven'),
    ({'code': '50013', 'data': []}, 'recovery_exchange_unavailable'),
])
async def test_pending_fill_does_not_consult_history_on_invalid_or_unavailable_status(response, blocker):
    connector, snapshot, _ = pending_orders(1)
    reader = SimpleNamespace(connector=connector, _api_get=AsyncMock(return_value=response),
                             _request_recovery_order_history=AsyncMock())
    with pytest.raises(RecoveryBlocked, match=blocker):
        await verify_pending_fills(snapshot, {'okx': reader})
    reader._request_recovery_order_history.assert_not_awaited()


@pytest.mark.asyncio
async def test_pending_fill_proof_runs_bounded_reads_in_the_order_details_bucket():
    count = MAX_RECOVERY_WORKERS + 2
    connector, snapshot, responses = pending_orders(count)
    in_flight = 0
    saturated, release = asyncio.Event(), asyncio.Event()

    async def get(*, path_url, params, is_auth_required, return_err, limit_id):
        nonlocal in_flight
        assert path_url == OKX_ORDER_DETAILS_PATH and limit_id == OKX_ORDER_DETAILS_LIMIT_ID
        assert is_auth_required and return_err
        in_flight += 1
        try:
            assert in_flight <= MAX_RECOVERY_WORKERS
            if in_flight == MAX_RECOVERY_WORKERS:
                saturated.set()
            await release.wait()
            return responses[params['clOrdId']]
        finally:
            in_flight -= 1

    reader = SimpleNamespace(connector=connector, _api_get=AsyncMock(side_effect=get))

    async def confirm_parallelism():
        try:
            await asyncio.wait_for(saturated.wait(), 2)
            assert reader._api_get.await_count == MAX_RECOVERY_WORKERS
        finally:
            release.set()

    gate = asyncio.create_task(confirm_parallelism())
    try:
        assert await verify_pending_fills(snapshot, {'okx': reader}) == list(range(1, count + 1))
        await gate
    finally:
        gate.cancel()
        await asyncio.gather(gate, return_exceptions=True)
    assert reader._api_get.await_count == count and in_flight == 0


@pytest.mark.asyncio
async def test_unproven_pending_fill_cancels_and_drains_other_reads():
    connector, snapshot, _ = pending_orders(2)
    reading, drained = asyncio.Event(), asyncio.Event()

    async def get(*, params, **kwargs):
        if params['clOrdId'] == 'client-0':
            reading.set()
            try:
                await asyncio.Future()
            finally:
                drained.set()
        await reading.wait()
        return dict(code='51603', data=[])

    reader = SimpleNamespace(connector=connector, _api_get=AsyncMock(side_effect=get),
                             _request_recovery_order_history=AsyncMock(return_value={'code': '0', 'data': []}))
    with pytest.raises(RecoveryBlocked, match='recovery_pending_fills_unproven'):
        await asyncio.wait_for(verify_pending_fills(snapshot, {'okx': reader}), 2)
    assert drained.is_set()
