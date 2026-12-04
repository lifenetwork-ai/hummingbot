import asyncio
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative
from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
from hummingbot.core.data_type.common import OrderType, PositionAction, TradeType


@pytest.mark.asyncio
@pytest.mark.parametrize('perpetual', [False, True])
async def test_okx_limit_size_is_checked_in_venue_units_before_submission(monkeypatch, perpetual):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    pair = 'LIFE-USDT'
    common = dict(instId=pair, baseCcy='LIFE', quoteCcy='USDT', instType='SPOT', state='live', minSz='1', lotSz='1', tickSz='0.01', maxLmtSz='10')
    if perpetual:
        venue = OkxPerpetualDerivative(okx_perpetual_api_key='', okx_perpetual_secret_key='', okx_perpetual_passphrase='',
                                       trading_pairs=[pair], trading_required=False)
        common.update(instId=pair + '-SWAP', instType='SWAP', ctVal='0.1', ctValCcy='LIFE', settleCcy='USDT', ctType='linear')
    else:
        venue = OkxExchange('', '', '', trading_pairs=[pair], trading_required=False)
    try:
        metadata = dict(data=[common])
        venue._initialize_trading_pair_symbols_from_exchange_info(metadata)
        rule, = await venue._format_trading_rules(metadata)
        venue._trading_rules[pair] = rule

        def acknowledge(data, **kwargs):
            return dict(code='0', data=[dict(clOrdId=data['clOrdId'], sCode='0', ordId='123')])

        capture = AsyncMock(side_effect=acknowledge)
        if perpetual:
            monkeypatch.setattr(venue, '_api_post', capture)
        else:
            monkeypatch.setattr(venue, '_api_request', capture)
        unit = Decimal('.1') if perpetual else Decimal('1')
        base = 11 * unit
        await venue._create_order(TradeType.BUY, 'localreview', pair, base, OrderType.LIMIT_MAKER, Decimal('1'),
                                  **({'position_action': PositionAction.OPEN} if perpetual else {}))
        capture.assert_not_awaited()
        assert rule.max_order_size == 10 * unit
        for kind, size in [(OrderType.LIMIT, 10), (OrderType.LIMIT_MAKER, 10), (OrderType.MARKET, 11)]:
            await venue._create_order(TradeType.BUY, kind.name, pair, size * unit, kind, Decimal('1'),
                                      **({'position_action': PositionAction.OPEN} if perpetual else {}))
            capture.assert_awaited_once()
            assert Decimal(capture.await_args.kwargs['data']['sz']) == size
            capture.reset_mock()
        await asyncio.sleep(0)
    finally:
        await venue._web_assistants_factory.close()
