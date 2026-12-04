"""Only authoritative absence can release the existing lost-order tracking."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative
from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
from hummingbot.connector.okx_order_status import (
    OKXOrderNotFoundError,
    check_order_submission,
    fill_pages,
    order_status_data,
)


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
