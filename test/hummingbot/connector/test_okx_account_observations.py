import asyncio
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative
from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange


@pytest_asyncio.fixture(params=["spot", "perpetual"])
async def connector(request):
    if request.param == "spot":
        return OkxExchange("", "", "", trading_pairs=[], trading_required=False)
    return OkxPerpetualDerivative(trading_pairs=[], trading_required=False)


def detail(currency="USDT"):
    return dict(ccy=currency, cashBal="100", availBal="60", frozenBal="40", eq="120", availEq="80", uTime="1700000000000")


async def private_account_update(connector, payload):
    if isinstance(connector, OkxPerpetualDerivative):
        connector._process_wallet_event_message(payload)
    else:
        async def stream():
            yield dict(arg=dict(channel='account'), data=[payload])
        connector._iter_user_event_queue = stream
        await connector._user_stream_event_listener()


@pytest.mark.asyncio
async def test_private_balance_wins_over_inflight_older_rest_snapshot_and_omissions(connector):
    started, release = asyncio.Event(), asyncio.Event()
    original = {**detail(), 'availEq': '100', 'frozenBal': '0'}
    connector._update_balance_from_details(original)
    connector._update_balance_from_details(detail('BTC'))

    async def read(**kwargs):
        started.set()
        await release.wait()
        return dict(code='0', data=[dict(totalEq='100', details=[original])])

    connector._api_get = connector._api_request = read
    task = asyncio.create_task(connector._update_balances())
    try:
        await started.wait()
        newer = {**original, 'availEq': '40', 'frozenBal': '60', 'uTime': '1700000001000'}
        await private_account_update(connector, dict(totalEq='95', details=[newer, {**newer, 'ccy': 'LIFE'}]))
    finally:
        release.set()
        await task
    assert connector.get_available_balance('USDT') == 40
    assert connector.account_equity_observation['total_equity_usd'] == 95
    assert set(connector.account_balance_observations) == {'USDT', 'LIFE'}
    connector._update_balance_from_details(original)
    assert connector.get_available_balance('USDT') == 40
    connector._api_get = connector._api_request = AsyncMock(return_value=dict(code='0', data=[dict(details=[newer])]))
    await connector._update_balances()
    assert set(connector.account_balance_observations) == {'USDT'}
    confirmed = connector.balance_observation_times['USDT']
    connector._update_balance_from_details(newer)
    assert connector.balance_observation_times['USDT'] == confirmed
    connector._update_balance_from_details({**newer, 'ccy': 'LIFE'})
    assert 'LIFE' not in connector.account_balance_observations


@pytest.mark.asyncio
async def test_older_account_snapshot_cannot_remove_new_cash_or_restore_stale_equity(connector):
    current = {**detail(), 'uTime': '1700000001000'}
    await private_account_update(connector, dict(
        uTime=current['uTime'], totalEq='95', details=[current, {**current, 'ccy': 'LIFE'}]))
    older = dict(uTime=detail()['uTime'], totalEq='140', details=[detail()])
    connector._api_get = connector._api_request = AsyncMock(return_value=dict(code='0', data=[older]))
    await connector._update_balances()
    assert set(connector.account_balance_observations) == {'USDT', 'LIFE'}
    assert connector.account_equity_observation['total_equity_usd'] == 95

    await private_account_update(connector, dict(uTime='1700000002000', details=[]))
    await private_account_update(connector, older)
    assert connector.account_equity_observation is None


@pytest.mark.asyncio
async def test_observation_preserves_cash_separately_from_engine_equity(connector):
    connector._update_balance_from_details(detail())
    assert connector.get_balance("USDT") == Decimal("120")
    observation = getattr(connector, "account_balance_observations", {}).get("USDT")
    assert observation is not None, "Balance API needs raw wallet cash; engine balances contain equity"
    assert observation["cash_balance"] == Decimal("100")
    assert observation["available_cash"] == Decimal("60")
    assert observation["equity"] == Decimal("120")
    assert observation["available_equity"] == Decimal("80")
    assert observation["observed_at"] > 0


@pytest.mark.asyncio
async def test_absent_cash_is_unavailable_and_ws_update_keeps_other_assets(connector):
    connector._update_balance_from_details(detail("LIFE"))
    update = detail()
    update.pop("cashBal")
    connector._update_balance_from_details(update)
    observations = getattr(connector, "account_balance_observations", {})
    assert set(observations) == {"LIFE", "USDT"}
    assert observations["USDT"]["cash_balance"] is None


@pytest.mark.asyncio
async def test_full_balance_snapshot_removes_absent_assets_and_perpetual_fetches_life(connector):
    connector._update_balance_from_details(detail("LIFE"))
    response = dict(code="0", data=[dict(details=[detail()])])
    connector._api_get = connector._api_request = AsyncMock(return_value=response)
    await connector._update_balances()
    assert set(getattr(connector, "account_balance_observations", {})) == {"USDT"}
    # The unified account endpoint must not restrict the perpetual UI to collateral.
    assert "ccy" not in (connector._api_get.call_args.kwargs.get("params") or {})


@pytest.mark.asyncio
async def test_private_account_identity_is_cached_without_exposing_credentials(connector):
    from hummingbot.connector.okx_account_observations import observe_account_identity
    connector._api_get = AsyncMock(return_value={"code": "0", "data": [{"uid": "account-17", "mainUid": "parent-1", "label": "private"}]})
    await observe_account_identity(connector)
    await observe_account_identity(connector)
    assert getattr(connector, "account_uid", None) == "account-17"
    connector._api_get.assert_awaited_once()
    assert connector._api_get.call_args.kwargs["is_auth_required"]


@pytest.mark.asyncio
async def test_rest_balance_records_whole_account_usd_without_an_extra_request(connector):
    connector.account_uid = 'account-17'
    connector._api_get = connector._api_request = AsyncMock(return_value=dict(
        code='0', data=[dict(totalEq='12345.12345678', details=[detail()])]))
    await connector._update_balances()
    assert connector.account_equity_observation['total_equity_usd'] == Decimal('12345.12345678')
    assert connector.account_equity_observation['account_id'] == 'account-17'
    connector._api_get.assert_awaited_once()
    assert connector.get_balance('USDT') == Decimal('120')


@pytest.mark.asyncio
async def test_ws_balance_records_current_total_and_clears_absent_equity(connector):
    connector.account_uid = 'account-17'
    await private_account_update(connector, dict(totalEq='900.125', details=[detail()]))
    assert connector.account_equity_observation['total_equity_usd'] == Decimal('900.125')
    assert connector.get_balance('USDT') == Decimal('120')
    await private_account_update(connector, dict(details=[detail()]))
    assert connector.account_equity_observation is None
