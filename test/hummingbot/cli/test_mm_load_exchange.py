import json
from test.e2e.offline.exchange import Exchange
from unittest.mock import patch

import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize('path,query,expected', [
    ('/api/v5/market/ticker', {'instId': 'LIFE-USDT'}, {'LIFE-USDT': '0.1'}),
    ('/api/v5/market/tickers', {'instType': 'SWAP'}, {'BTC-USDT-SWAP': '100', 'LIFE-USDT-SWAP': '0.1'}),
    ('/api/v5/market/tickers', {'instType': 'SPOT'}, {'BTC-USDT': '100', 'LIFE-USDT': '0.1'}),
])
async def test_public_tickers_follow_requested_instruments_and_fixture_prices(path, query, expected):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    fixtures = {key: {'data': [{'instId': f'{base}-USDT{suffix}'} for base in ('BTC', 'LIFE')]}
                for key, suffix in [('instruments', ''), ('perpetual_instruments', '-SWAP')]}
    exchange = Exchange(fixtures=fixtures)
    request = SimpleNamespace(path=path, method='GET', query=query, headers={}, text=AsyncMock(return_value=''))
    response = json.loads((await exchange.handle(request)).text)
    assert {row['instId']: row['last'] for row in response['data']} == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["canceled", "filled"])
async def test_fill_candidate_canceled_after_ledger_read_cannot_reopen_terminal_order(state):
    fixtures = dict(order_event={"arg": {"channel": "orders"}, "data": [{}]}, balances={"data": [{"details": []}]})
    with patch("test.e2e.offline.exchange.Path.read_text", return_value=json.dumps(fixtures)):
        exchange = Exchange()
    order = dict(instId="LIFE-USDT", clOrdId="one", ordId="1", state=state,
                 accFillSz="0", sz="1", side="buy", px="0.1")
    exchange.orders["one"] = order
    response = await exchange.control({"fill": {"clOrdId": "one", "amount": "0.001", "fee": "0.000001"}})
    assert response.status == 409
    assert order["state"] == state and order["accFillSz"] == "0"
    assert exchange.fills == []


@pytest.mark.asyncio
async def test_cancel_can_reproducibly_fill_once_before_its_terminal_ack():
    import base64
    import hashlib
    import hmac
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    fixtures = dict(order_event={"arg": {"channel": "orders"}, "data": [{}]}, balances={"data": [{"details": []}]})
    exchange = Exchange(fixtures=fixtures)
    order = dict(instId="LIFE-USDT", clOrdId="one", ordId="1", state="live",
                 accFillSz="0", sz="1", side="buy", px="0.1", uTime="1")
    exchange.orders['one'] = order
    await exchange.control({'fill_on_cancel': [dict(clOrdId='one', amount='.001', fee='.000001')]})
    path, raw = '/api/v5/trade/cancel-order', json.dumps(dict(clOrdId='one'))
    signature = base64.b64encode(hmac.new(b'offline-secret', ('1POST' + path + raw).encode(), hashlib.sha256).digest()).decode()
    request = SimpleNamespace(path=path, path_qs=path, method='POST', query={},
                              headers={'OK-ACCESS-KEY': 'offline-key', 'OK-ACCESS-TIMESTAMP': '1',
                                       'OK-ACCESS-SIGN': signature, 'OK-ACCESS-PASSPHRASE': 'offline-pass'},
                              text=AsyncMock(return_value=raw))
    await exchange.handle(request)
    await exchange.handle(request)
    assert order['state'] == 'canceled'
    assert order['accFillSz'] == '0.001'
    assert len(exchange.fills) == 1
    assert int(exchange.fills[0]['ts']) <= int(order['cancel_terminal_ms'])


@pytest.mark.asyncio
@pytest.mark.parametrize('instrument,changed', [('LIFE-USDT', {'LIFE', 'USDT'}), ('LIFE-USDT-SWAP', {'USDT'})])
async def test_private_fill_dates_only_changed_currency_balances(instrument, changed):
    details = [dict(ccy=asset, eq='100', uTime='1') for asset in ('LIFE', 'BTC', 'USDT')]
    exchange = Exchange(fixtures=dict(order_event=dict(arg=dict(channel='orders'), data=[{}]),
                                      balances=dict(data=[dict(uTime='1', details=details)])))
    exchange.orders['one'] = dict(instId=instrument, clOrdId='one', ordId='1', state='live', posSide='long',
                                  accFillSz='0', sz='1', side='buy', px='0.1')
    response = await exchange.control({'fill': dict(clOrdId='one', amount='0.5', fee='0.001')})
    assert response.status == 200
    fill, = exchange.fills
    account, = exchange.fixtures['balances']['data']
    assert account['uTime'] == fill['ts']
    assert {row['ccy']: row['uTime'] for row in account['details']} == {
        asset: fill['ts'] if asset in changed else '1' for asset in ('LIFE', 'BTC', 'USDT')}


@pytest.mark.asyncio
async def test_perpetual_fill_snapshot_is_not_changed_by_a_later_cancel_during_publication():
    fixtures = dict(order_event={"arg": {"channel": "orders"}, "data": [{}]}, balances={"data": [{"details": []}]})
    with patch("test.e2e.offline.exchange.Path.read_text", return_value=json.dumps(fixtures)):
        exchange = Exchange()
    order = dict(instId="LIFE-USDT-SWAP", clOrdId="one", ordId="1", state="live", posSide="long",
                 accFillSz="0", sz="1", side="buy", px="0.1")
    exchange.orders["one"] = order
    events = []

    async def publish(message):
        events.append(message)
        if message["arg"]["channel"] == "positions":
            order["state"] = "canceled"
    exchange.broadcast = publish
    response = await exchange.control({"fill": {"clOrdId": "one", "amount": "0.1", "fee": "0.000001"}})
    assert response.status == 200
    fill_event = next(event for event in events if event["arg"]["channel"] == "orders")
    assert fill_event["data"][0]["state"] == "partially_filled"
    assert order["state"] == "canceled"


@pytest.mark.asyncio
async def test_failed_burst_measurement_always_restores_the_steady_feed(monkeypatch):
    import sys
    from test.e2e.offline import load_health, load_trace
    from unittest.mock import AsyncMock
    with patch.dict(sys.modules, {'load_trace': load_trace, 'load_health': load_health}):
        from test.e2e.offline.load_client import measure_market_burst
    controls = []
    ledgers = iter([dict(market_update_count=0, observed_at_monotonic=0),
                    dict(market_update_count=4990, observed_at_monotonic=10)])

    async def exchange(path, payload=None):
        if path == '/control':
            controls.append(payload['target_updates_per_second'])
            return {}
        return next(ledgers)
    monkeypatch.setattr('test.e2e.offline.load_client.asyncio.sleep', AsyncMock())
    with pytest.raises(AssertionError, match='Burst feed'):
        await measure_market_burst(exchange, 100)
    assert controls == [500, 100]


@pytest.mark.asyncio
async def test_emitter_counts_only_delivered_book_frames_under_burst_load():
    import asyncio
    fixtures = dict(balances={'data': [{'details': []}]})
    with patch('test.e2e.offline.exchange.Path.read_text', return_value=json.dumps(fixtures)):
        exchange = Exchange()
    messages = []
    await exchange.control({'market_diagnostics': True})

    class Socket:
        closed = False

        async def send_json(self, message):
            messages.append(message)
    socket = Socket()
    exchange.socket_args[socket] = [dict(channel='books', instId='LIFE-USDT'), dict(channel='candle1s', instId='LIFE-USDT')]
    exchange.target_updates_per_second = 500
    task = asyncio.create_task(exchange.market_updates())
    try:
        await asyncio.sleep(.1)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert exchange.market_update_count > 0
    assert exchange.market_update_count == sum(row['arg']['channel'] == 'books' for row in messages)
    assert exchange.market_diagnostics.snapshot()['delivered_frames'] == exchange.market_update_count


@pytest.mark.asyncio
@pytest.mark.parametrize('closing_channel', ['books', 'candle1s'])
async def test_closed_transport_during_market_send_does_not_kill_other_subscribers(closing_channel):
    import asyncio

    from aiohttp import ClientConnectionResetError
    with patch('test.e2e.offline.exchange.Path.read_text', return_value=json.dumps({})):
        exchange = Exchange()
    delivered = asyncio.Event()
    messages = []

    class ClosingSocket:
        closed = False  # The transport closes after the initial closed check.

        async def send_json(self, message):
            raise ClientConnectionResetError('Cannot write to closing transport')

    class HealthySocket:
        closed = False

        async def send_json(self, message):
            messages.append(message)
            delivered.set()

    closing, healthy = ClosingSocket(), HealthySocket()
    await exchange.control({'market_diagnostics': True})
    exchange.socket_args[closing] = [dict(channel=closing_channel, instId='LIFE-USDT')]
    exchange.socket_args[healthy] = [dict(channel='books', instId='LIFE-USDT')]
    exchange.sockets[closing] = {closing_channel}
    exchange.target_updates_per_second = 500
    task = asyncio.create_task(exchange.market_updates())
    waiting = asyncio.create_task(delivered.wait())
    try:
        done, _ = await asyncio.wait((task, waiting), timeout=2, return_when=asyncio.FIRST_COMPLETED)
        assert waiting in done and not task.done(), 'A closed client killed the simulator market feed'
        assert closing not in exchange.socket_args and closing not in exchange.sockets
        assert exchange.market_update_count == len(messages) > 0
        diagnostics = exchange.market_diagnostics.snapshot()
        assert diagnostics['delivered_frames'] == len(messages)
        assert diagnostics['failed_frames'] == (1 if closing_channel == 'books' else 0)
    finally:
        task.cancel()
        waiting.cancel()
        await asyncio.gather(task, waiting, return_exceptions=True)


@pytest.mark.asyncio
async def test_hot_load_reads_do_not_serialize_the_growing_exchange_ledger():
    from types import SimpleNamespace
    with patch('test.e2e.offline.exchange.Path.read_text', return_value=json.dumps({})):
        exchange = Exchange()
    exchange.orders = {str(i): dict(clOrdId=str(i), state='canceled') for i in range(1000)}
    exchange.orders['live'] = dict(clOrdId='live', state='live')
    exchange.orders['partial'] = dict(clOrdId='partial', state='partially_filled')
    exchange.fills = [{'tradeId': str(i)} for i in range(1000)]
    exchange.requests = [{'path': '/large-history'}] * 1000
    exchange.market_update_count = 1234
    metrics = json.loads((await exchange.handle(SimpleNamespace(path='/market-metrics', method='GET'))).text)
    working = json.loads((await exchange.handle(SimpleNamespace(path='/working-orders', method='GET'))).text)
    assert set(metrics) == {'market_update_count', 'observed_at_monotonic'}
    assert metrics['market_update_count'] == 1234 and metrics['observed_at_monotonic'] > 0
    assert set(working) == {'orders'}
    assert {row['clOrdId'] for row in working['orders']} == {'live', 'partial'}
    assert len(exchange.orders) == 1002 and len(exchange.fills) == 1000


@pytest.mark.asyncio
@pytest.mark.parametrize('position_side,close_side', [('long', 'sell'), ('short', 'buy')])
async def test_simulator_close_fill_reduces_only_its_hedge_side(position_side, close_side):
    from decimal import Decimal
    exchange = Exchange(fixtures=dict(order_event={'arg': {'channel': 'orders'}, 'data': [{}]}, balances={'data': [{'details': []}]}))
    exchange.positions[('LIFE-USDT-SWAP', position_side)] = dict(instId='LIFE-USDT-SWAP', posSide=position_side,
                                                                 pos='10', avgPx='0.1', notionalUsd='0.01', lever='1', upl='0', mgnMode='cross')
    exchange.orders['close'] = dict(instId='LIFE-USDT-SWAP', clOrdId='close', ordId='1', state='live', posSide=position_side,
                                    accFillSz='0', sz='3', side=close_side, px='0.1')
    response = await exchange.control({'fill': {'clOrdId': 'close', 'amount': '3', 'fee': '0.000001'}})
    assert response.status == 200
    assert Decimal(exchange.positions[('LIFE-USDT-SWAP', position_side)]['pos']) == 7
    assert exchange.fills[0]['fillSz'] == '3'
