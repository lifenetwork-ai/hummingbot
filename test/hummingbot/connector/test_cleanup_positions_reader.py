from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import ClientConnectorCertificateError

from hummingbot.connector.credential_adapters import CredentialAdapterError, OKXCredentialAdapter
from hummingbot.core.utils.read_retry import retry_after


def reader(data):
    return SimpleNamespace(name="okx_perpetual", _api_get=AsyncMock(return_value={"code": "0", "data": data}),
                           _format_size_to_amount=lambda pair, size: size * Decimal("0.01"))


@pytest.mark.asyncio
async def test_cleanup_reads_actual_sides_separately_including_pairs_outside_current_yaml():
    connector = reader([dict(instId="BTC-USDT-SWAP", posSide="long", pos="3", mgnMode="cross"),
                        dict(instId="BTC-USDT-SWAP", posSide="short", pos="3", mgnMode="cross")])
    adapter = OKXCredentialAdapter(environ={"OKX_TRADING_ENV": "demo"})
    assert await adapter.cleanup_positions(connector) == {("BTC-USDT", "LONG"): Decimal("0.03"), ("BTC-USDT", "SHORT"): Decimal("0.03")}
    assert connector._api_get.await_args.kwargs["params"] == {"instType": "SWAP"}


@pytest.mark.asyncio
@pytest.mark.parametrize("row", [dict(instId="BTC-USDT-SWAP", posSide="net", pos="1", mgnMode="cross"),
                                 dict(instId="BTC-USDT-SWAP", posSide="long", pos="1", mgnMode="isolated"),
                                 dict(instId="BTC-USD-SWAP", posSide="long", pos="1", mgnMode="cross"),
                                 dict(instId="BTC-USDT-SWAP", posSide="long", pos="NaN", mgnMode="cross")])
async def test_unsupported_or_malformed_exposure_cannot_be_treated_as_flat(row):
    adapter = OKXCredentialAdapter(environ={"OKX_TRADING_ENV": "demo"})
    with pytest.raises(CredentialAdapterError):
        await adapter.cleanup_positions(reader([row]))


@pytest.mark.asyncio
@pytest.mark.parametrize('size', ['0', '1'])
@pytest.mark.parametrize('stamp', ['bad', '9999999999999999'])
async def test_invalid_clock_is_not_signed_position_evidence(size, stamp):
    connector = reader([dict(instId='BTC-USDT-SWAP', posSide='long', pos=size, mgnMode='cross', uTime=stamp)])
    with pytest.raises(CredentialAdapterError, match='cleanup_position_invalid'):
        await OKXCredentialAdapter(environ={'OKX_TRADING_ENV': 'demo'}).cleanup_positions(connector)


@pytest.mark.asyncio
async def test_error_response_does_not_reuse_cached_positions():
    connector = reader([])
    connector._api_get.return_value = {"code": "50011", "data": []}
    with pytest.raises(CredentialAdapterError, match="exchange_unavailable"):
        await OKXCredentialAdapter(environ={"OKX_TRADING_ENV": "demo"}).cleanup_positions(connector)


@pytest.mark.asyncio
async def test_positions_preserves_native_credential_rejection():
    connector = reader([])
    connector._api_get.return_value = {"code": "50111", "data": []}
    with pytest.raises(CredentialAdapterError, match="exchange_credentials_rejected"):
        await OKXCredentialAdapter(environ={"OKX_TRADING_ENV": "demo"}).cleanup_positions(connector)


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['rate_limit', 'tls'])
async def test_positions_preserves_transport_error_classification(fault):
    connector = reader([])
    if fault == 'rate_limit':
        error = OSError('HTTP status is 429. rate limited')
        error.headers = {'Retry-After': '45'}
        reason, delay = 'exchange_unavailable', 45
    else:
        endpoint = SimpleNamespace(host='offline.invalid', port=443, is_ssl=True)
        error = ClientConnectorCertificateError(endpoint, ValueError('certificate hostname mismatch'))
        reason, delay = 'exchange_tls_verification_failed', 0
    connector._api_get.side_effect = error
    with pytest.raises(CredentialAdapterError, match=reason) as caught:
        await OKXCredentialAdapter(environ={'OKX_TRADING_ENV': 'demo'}).cleanup_positions(connector)
    assert retry_after(caught.value) == delay
