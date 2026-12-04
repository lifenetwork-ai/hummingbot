import asyncio
from decimal import Decimal
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from hummingbot.connector import okx_account_observations
from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative
from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange


@pytest_asyncio.fixture(params=["spot", "perpetual"])
async def connector(request):
    if request.param == "spot":
        return OkxExchange("", "", "", trading_pairs=[], trading_required=False)
    return OkxPerpetualDerivative(trading_pairs=[], trading_required=False)


def detail(currency="USDT"):
    return dict(ccy=currency, cashBal="100", availBal="60", frozenBal="40", eq="120", availEq="80", uTime="1700000000000")


def cash(currency, amount, stamp):
    return dict(ccy=currency, cashBal=str(amount), availBal=str(amount), eq=str(amount), availEq=str(amount),
                frozenBal='0', ordFrozen='0', uTime=str(stamp))


async def read_wallet(connector, stamp, *details):
    connector._api_get = connector._api_request = AsyncMock(return_value=dict(
        code='0', data=[dict(uTime=str(stamp), details=list(details))]))
    await connector._update_balances()


async def private_account_update(connector, payload):
    if isinstance(connector, OkxPerpetualDerivative):
        connector._process_wallet_event_message(payload)
    else:
        async def stream():
            yield dict(arg=dict(channel='account'), data=[payload])
        connector._iter_user_event_queue = stream
        await connector._user_stream_event_listener()


@pytest.mark.asyncio
@pytest.mark.parametrize('during_read', [False, True])
async def test_full_snapshot_omission_orders_private_cash_by_venue_time(connector, monkeypatch, during_read):
    monkeypatch.setattr(okx_account_observations, 'time', Mock(time=lambda: 1.25, time_ns=lambda: 1_000_000_000))
    update = dict(uTime='1100', details=[cash('BTC', '.5', 1100)])
    if not during_read:
        await private_account_update(connector, dict(uTime='800', details=[cash('BTC', '.5', 800)]))

    async def read(**kwargs):
        if during_read:
            await private_account_update(connector, update)
        return dict(code='0', data=[dict(uTime='1200', details=[cash('USDT', 100, 1200)])])

    connector._api_get = connector._api_request = read
    await connector._update_balances()
    await private_account_update(connector, update)
    assert connector.get_available_balance('BTC') == 0
    assert 'BTC' not in connector.account_balance_observations
    await private_account_update(connector, dict(uTime='1300', details=[cash('BTC', '.25', 1300)]))
    assert connector.get_available_balance('BTC') == Decimal('.25')


@pytest.mark.asyncio
async def test_undated_cash_cannot_reverse_dated_absence_or_confirm_a_fill(connector):
    await read_wallet(connector, 1200, cash('USDT', 100, 1200))
    btc = cash('BTC', '.5', '')
    await private_account_update(connector, dict(details=[btc]))
    await read_wallet(connector, '', btc)
    assert 'BTC' not in connector.account_balance_observations
    await read_wallet(connector, 1300, btc)
    assert connector.get_available_balance('BTC') == Decimal('.5')
    assert connector.balance_observation_times['BTC'][1] is None


@pytest.mark.asyncio
async def test_newer_private_update_for_other_currencies_does_not_hide_a_full_omission(connector):
    await private_account_update(connector, dict(uTime='1000', details=[cash('BTC', '.5', 1000)]))
    await private_account_update(connector, dict(
        uTime='1300', totalEq='90', details=[cash('USDT', 90, 1300), cash('LIFE', 8, '')]))
    await read_wallet(connector, 1200, cash('USDT', 100, 1200))
    await private_account_update(connector, dict(uTime='1100', details=[cash('BTC', '.5', 1100)]))
    assert set(connector.account_balance_observations) == {'USDT', 'LIFE'}
    assert connector.get_available_balance('USDT') == 90
    assert connector.account_equity_observation['total_equity_usd'] == 90


@pytest.mark.asyncio
@pytest.mark.parametrize('rest_ms, expected', [(1200, 90), (1000, 70), (1100, 70)])
async def test_equity_and_cash_follow_the_newest_ordered_account_update(connector, rest_ms, expected):
    async def read(**kwargs):
        await private_account_update(connector, dict(uTime='1100', totalEq='70', details=[cash('USDT', 70, 1100)]))
        return dict(code='0', data=[dict(uTime=str(rest_ms), totalEq='90', details=[cash('USDT', 90, rest_ms)])])

    connector._api_get = connector._api_request = read
    await connector._update_balances()
    assert connector.get_balance('USDT') == expected
    assert connector.account_equity_observation['total_equity_usd'] == expected


@pytest.mark.asyncio
async def test_older_equity_cannot_follow_a_full_read_interrupted_by_an_undated_event(connector, monkeypatch):
    async def observe_identity(_):
        await private_account_update(connector, dict(totalEq='95', details=[]))

    connector._trading_required = True
    monkeypatch.setattr(okx_account_observations, 'observe_account_identity', observe_identity)
    await read_wallet(connector, 1200, cash('USDT', 90, 1200))
    connector._trading_required = False
    older = dict(uTime='1000', totalEq='50', details=[cash('USDT', 50, 1000)])
    connector._api_get = connector._api_request = AsyncMock(return_value=dict(code='0', data=[older]))
    await connector._update_balances()
    assert connector.get_balance('USDT') == 90
    assert connector.account_equity_observation['total_equity_usd'] == 95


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
