import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hummingbot.connector.exchange.okx.okx_constants import OKX_ORDER_DETAILS_LIMIT_ID, OKX_ORDER_DETAILS_PATH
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

    reader = SimpleNamespace(connector=connector, _api_get=AsyncMock(side_effect=get))
    with pytest.raises(RecoveryBlocked, match='recovery_pending_fills_unproven'):
        await asyncio.wait_for(verify_pending_fills(snapshot, {'okx': reader}), 2)
    assert drained.is_set()
