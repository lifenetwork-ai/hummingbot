import asyncio
import json
from test.hummingbot.cli.test_managed_lifecycle_fixture import exchange, signed
from unittest.mock import Mock

import pytest

from scripts import test_e2e_offline as fixture


@pytest.fixture
def venue_runner():
    with asyncio.Runner(loop_factory=asyncio.new_event_loop) as runner:
        yield runner


@pytest.mark.parametrize('canceled', ['spot', 'swap'])
def test_life_mm_fills_each_market_once_when_a_selected_buy_is_canceled(tmp_path, monkeypatch, venue_runner, canceled):
    venue = exchange()
    harness = fixture.Harness('unused-image', tmp_path, tmp_path)
    harness.exchange_port = 'exchange'
    instruments = {'spot': 'LIFE-USDT', 'swap': 'LIFE-USDT-SWAP'}

    def submit(market, identity, size):
        terms = dict(instId=instruments[market], clOrdId=identity, side='buy', ordType='post_only', px='0.099', sz=size,
                     tdMode='cash' if market == 'spot' else 'cross')
        if market == 'swap':
            terms['posSide'] = 'long'
        reply = venue_runner.run(venue.handle(signed('/api/v5/trade/order', method='POST', data=terms)))
        assert json.loads(reply.text)['code'] == '0'

    for market in instruments:
        submit(market, market, '2')
    # A retry of an already filled market would have another eligible quote.
    other = 'swap' if canceled == 'spot' else 'spot'
    submit(other, 'untouched', '1')
    reads = 0

    def http(container, path, data=None):
        nonlocal reads
        if path == '/ledger':
            reads += 1
            orders = [dict(order) for order in venue.orders.values()]
            if reads == 1:
                orders = [order for order in orders if order['instId'] == instruments['spot']]
            return 200, {'orders': orders}
        assert path == '/control' and reads >= 2 and data['duplicate'] is True
        if data['fill']['clOrdId'] == canceled:
            cancel = dict(clOrdId=canceled, instId=instruments[canceled])
            reply = venue_runner.run(venue.handle(signed('/api/v5/trade/cancel-order', method='POST', data=cancel)))
            assert json.loads(reply.text)['data'][0]['sCode'] == '0'
            submit(canceled, 'replacement', '3')
        reply = venue_runner.run(venue.control(data))
        return reply.status, json.loads(reply.text)

    monkeypatch.setattr(fixture, 'http', http)
    harness.fill_mm_buys()
    assert venue.orders[canceled]['state'] == 'canceled'
    assert venue.orders['untouched']['state'] == 'live'
    assert sorted((fill['clOrdId'], fill['fillSz'], fill['fee']) for fill in venue.fills) == sorted([
        (other, '2', '-0.01'), ('replacement', '3', '-0.01')])


@pytest.mark.parametrize('response', [
    (409, {'error': 'position_not_closeable'}), (500, {'error': 'internal'}), (None, None),
])
def test_life_mm_does_not_repeat_a_fill_on_other_control_failures(tmp_path, monkeypatch, response):
    harness = fixture.Harness('unused-image', tmp_path, tmp_path)
    harness.exchange_port = 'exchange'
    orders = [dict(instId=pair, clOrdId=pair, sz='1', state='live', side='buy')
              for pair in ('LIFE-USDT', 'LIFE-USDT-SWAP')]
    monkeypatch.setattr(harness, 'ledger', lambda: {'orders': orders})
    send = Mock(side_effect=[response])
    monkeypatch.setattr(fixture, 'http', send)
    with pytest.raises(AssertionError, match='LIFE-USDT') as failure:
        harness.fill_mm_buys()
    send.assert_called_once()
    assert f"returned {response[0]} with {response[1]!r}" in str(failure.value)
