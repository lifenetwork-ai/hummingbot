import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from hummingbot.connector import okx_account_observations
from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative
from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
from hummingbot.core.data_type.common import OrderType, PositionAction, TradeType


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
async def test_equity_only_wallet_event_preserves_existing_balances(connector):
    await read_wallet(connector, 1000, cash('USDT', 100, 1000))
    await private_account_update(connector, dict(totalEq='327.55', uTime='2000'))
    assert connector.account_equity_observation['total_equity_usd'] == Decimal('327.55')
    assert connector.get_available_balance('USDT') == 100
    assert not connector._poll_notifier.full_poll


@pytest.mark.asyncio
async def test_invalid_wallet_row_preserves_siblings_and_requests_signed_balance(connector):
    await read_wallet(connector, 1000, cash('USDT', 100, 1000))

    async def stream():
        yield dict(arg={'channel': 'account'}, data=[
            dict(uTime='2000', details=[dict(cash('ETH', 1, 2000), eq='invalid'), cash('USDT', 5, 2000)])])

    connector._iter_user_event_queue = stream
    connector._sleep = AsyncMock()
    await connector._user_stream_event_listener()
    assert connector.get_available_balance('USDT') == 5
    assert connector.balance_observation_times['USDT'] == (2000, 2000)
    assert connector._poll_notifier.full_poll
    connector._sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_undated_private_cash_cannot_roll_back_an_ordered_wallet(connector):
    await read_wallet(connector, 2200, cash('LIFE', 90, 2200))
    for account_ms in ('2100', '2200'):
        await private_account_update(connector, dict(uTime=account_ms, details=[cash('LIFE', 10, '')]))
        assert connector.get_balance('LIFE') == connector.get_available_balance('LIFE') == 90
        assert connector.balance_observation_times['LIFE'] == (2200, 2200)
    await read_wallet(connector, 2200, cash('LIFE', 10, ''))
    assert connector.get_balance('LIFE') == 90
    assert connector.balance_observation_times['LIFE'] == (2200, 2200)
    await private_account_update(connector, dict(details=[cash('LIFE', 10, '')]))
    assert connector.get_balance('LIFE') == 90
    assert connector.balance_observation_times['LIFE'] == (2200, None)

    # A genuinely later envelope can update the displayed cash. Only a dated
    # currency row can confirm a fill, and earlier frames cannot undo it.
    await private_account_update(connector, dict(uTime='2300', details=[cash('LIFE', 110, '')]))
    assert connector.get_balance('LIFE') == 110
    assert connector.balance_observation_times['LIFE'][1] is None
    await private_account_update(connector, dict(uTime='2250', details=[cash('LIFE', 10, 2250)]))
    assert connector.get_balance('LIFE') == 110
    await read_wallet(connector, 2400, cash('LIFE', 100, 2275))
    assert connector.get_balance('LIFE') == 100
    assert connector.balance_observation_times['LIFE'] == (2275, 2275)
    assert connector.balance_snapshot.confirmed_times['LIFE'] == 2275


@pytest.mark.asyncio
async def test_full_wallet_can_restore_a_currency_changed_in_the_millisecond_of_omission(connector):
    await read_wallet(connector, 1200, cash('USDT', 100, 1200))
    btc = cash('BTC', '.5', 1200)
    await private_account_update(connector, dict(uTime='1200', details=[btc]))
    assert connector.get_balance('BTC') == 0
    await read_wallet(connector, 1200, btc)
    assert connector.get_balance('BTC') == 0
    await read_wallet(connector, 1300, btc, cash('USDT', 90, 1300))
    assert connector.get_balance('BTC') == Decimal('.5')
    # An old private replay at this timestamp cannot undo the confirmed full read.
    await private_account_update(connector, dict(uTime='1200', details=[cash('BTC', 0, 1200)]))
    assert connector.get_balance('BTC') == Decimal('.5')


@pytest.mark.asyncio
@pytest.mark.parametrize('rest_amount', ['2', '1'], ids=['agrees', 'conflicts'])
async def test_signed_wallet_confirms_only_agreeing_private_changes_at_the_same_time(connector, rest_amount):
    async def read(**kwargs):
        await private_account_update(connector, dict(uTime='1200', details=[cash('BTC', 2, 1200)]))
        return dict(code='0', data=[dict(uTime='1300', details=[cash('BTC', rest_amount, 1200)])])

    connector._api_get = connector._api_request = AsyncMock(side_effect=read)
    await connector._update_balances()
    assert connector.get_balance('BTC') == Decimal(2)
    assert connector.balance_snapshot.confirmed_times == ({'BTC': 1200} if rest_amount == '2' else {})


@pytest.mark.asyncio
async def test_same_ms_private_replay_cannot_change_frozen_base_after_a_signed_read(connector):
    row = dict(cash('BTC', '.5', 1200), eq='', availEq='', frozenBal='.3')
    await read_wallet(connector, 1300, row)
    await private_account_update(connector, dict(uTime='1200', details=[dict(row, frozenBal='0')]))
    assert connector.get_balance('BTC') == Decimal('.8')
    assert connector.get_available_balance('BTC') == Decimal('.5')


@pytest.mark.asyncio
@pytest.mark.parametrize('transport', ['rest', 'ws'])
@pytest.mark.parametrize('fill_time', ['1001000', None, '', '0'])
async def test_fill_uses_execution_time_with_legacy_fallback(connector, transport, fill_time):
    perp = isinstance(connector, OkxPerpetualDerivative)
    order = SimpleNamespace(client_order_id='entry', exchange_order_id='1', trading_pair='BTC-USDT',
                            order_type=OrderType.LIMIT_MAKER, price=Decimal('100'),
                            trade_type=TradeType.BUY, position=PositionAction.OPEN)
    row = dict(clOrdId='entry', ordId='1', tradeId='7', instId='BTC-USDT-SWAP' if perp else order.trading_pair,
               posSide='long', side='buy', state='filled',
               fillPx='100', fillSz='1', fillFee='-0.01', fillFeeCcy='USDT', fee='-0.01', feeCcy='USDT',
               fillTime=fill_time, uTime='1001005', ts='1001008')
    if fill_time is None:
        del row['fillTime']
    if perp:
        connector._contract_sizes[order.trading_pair] = Decimal('.1')
    if transport == 'rest':
        trade = connector._parse_trade_update(row, order) if perp else connector._trade_update_from_fill(order, row)
    else:
        connector._order_tracker.start_tracking_order(order)
        connector._order_tracker.stop_tracking_order(order.client_order_id)
        connector._order_tracker.apply_trade_update = AsyncMock()
        if perp:
            await connector._process_order_event_message(row)
        else:
            async def stream():
                yield dict(arg=dict(channel='orders'), data=[row])
            connector._iter_user_event_queue = stream
            await connector._user_stream_event_listener()
        trade = connector._order_tracker.apply_trade_update.await_args.args[0]
    expected_ms = 1001000 if fill_time == '1001000' else int(row['ts' if transport == 'rest' else 'uTime'])
    assert round(trade.fill_timestamp * 1000) == expected_ms


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid_field, invalid_value', [
    ('clOrdId', 'external'), ('fillFee', 'invalid'), ('fillFee', 'NaN'), ('fillPx', 'Infinity'), ('ordId', 'foreign')])
async def test_order_frame_delivers_valid_fill_after_bad_row(connector, invalid_field, invalid_value):
    tracker = connector._order_tracker
    for identity in ('entry', 'other'):
        tracker.start_tracking_order(SimpleNamespace(client_order_id=identity, exchange_order_id=identity,
                                                     trading_pair='BTC-USDT', trade_type=TradeType.BUY,
                                                     order_type=OrderType.LIMIT_MAKER, price=Decimal('100'),
                                                     position=PositionAction.OPEN))
    tracker.apply_trade_update = AsyncMock()
    tracker.process_order_update = Mock()
    perpetual = isinstance(connector, OkxPerpetualDerivative)
    if perpetual:
        connector._contract_sizes['BTC-USDT'] = Decimal('.1')
    good = dict(clOrdId='entry', ordId='entry', tradeId='7', instId='BTC-USDT-SWAP' if perpetual else 'BTC-USDT',
                posSide='long', side='buy', state='partially_filled',
                fillPx='100', fillSz='1', fillFee='-.01', fillFeeCcy='USDT', fillTime='1001000', uTime='1001010')
    bad = dict(good, clOrdId='other', ordId='other')
    bad[invalid_field] = invalid_value
    if invalid_field == 'clOrdId':
        del bad['tradeId']

    async def stream():
        yield dict(arg=dict(channel='orders'), data=[bad, good])

    connector._iter_user_event_queue = stream
    connector._sleep = AsyncMock()
    await connector._user_stream_event_listener()
    tracker.apply_trade_update.assert_awaited_once()
    assert tracker.apply_trade_update.await_args.args[0].trade_id == '7'
    connector._sleep.assert_not_awaited()
    assert connector._poll_notifier.full_poll is (invalid_field != 'clOrdId')


@pytest.mark.asyncio
async def test_warm_account_poll_confirms_new_fill_while_clock_is_blocked(connector, monkeypatch):
    clock_started, release_clock = asyncio.Event(), asyncio.Event()
    reads = asyncio.Queue()

    async def clock():
        clock_started.set()
        await release_clock.wait()

    async def confirm():
        reads.put_nowait(None)

    connector._time_synchronizer.add_time_offset_ms_sample(100)
    monkeypatch.setattr(connector, '_update_time_synchronizer', clock)
    method = '_update_positions' if isinstance(connector, OkxPerpetualDerivative) else '_update_all_balances'
    monkeypatch.setattr(connector, method, confirm)
    for name in ('_update_order_status', '_update_trade_history', '_update_balances'):
        if hasattr(connector, name):
            monkeypatch.setattr(connector, name, AsyncMock())
    task = asyncio.create_task(connector._status_polling_loop())
    try:
        connector._poll_notifier.set()
        await asyncio.wait_for(clock_started.wait(), 2)
        await asyncio.wait_for(reads.get(), 2)
        connector.request_fill_confirmation(42)
        await asyncio.wait_for(reads.get(), 2)
        connector._update_order_status.assert_awaited_once()
        assert not release_clock.is_set()
    finally:
        release_clock.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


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


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid', [
    {'eq': 'invalid'}, {'availBal': 'invalid'}, {'cashBal': 'NaN'},
    {'eq': '', 'availEq': 'invalid'}, {'eq': 'Infinity', 'availEq': ''},
    {'frozenBal': 'NaN', 'ordFrozen': 'NaN'},
])
async def test_invalid_full_wallet_never_publishes_a_partial_generation(connector, invalid):
    await read_wallet(connector, 1000, cash('BTC', '.1', 1000), cash('USDT', 100, 1000))
    before = connector.balance_snapshot
    rows = connector.account_balance_observations.copy()
    connector.account_balance_update_event = asyncio.Event()
    broken = cash('USDT', 20, 2000)
    broken.update(invalid)
    with pytest.raises((ValueError, ArithmeticError)):
        await read_wallet(connector, 2000, cash('BTC', 1, 2000), broken)
    assert connector.balance_snapshot is before
    assert connector.account_balance_observations == rows
    assert connector.get_available_balance('BTC') == Decimal('.1')
    assert connector.balance_observation_times['BTC'] == (1000, 1000)
    assert not connector.account_balance_update_event.is_set()
    await read_wallet(connector, 2001, cash('BTC', 1, 2001), cash('USDT', 20, 2001))
    assert connector.get_available_balance('BTC') == 1
    assert connector.get_available_balance('USDT') == 20
    assert connector.account_balance_update_event.is_set()


@pytest.mark.asyncio
async def test_signed_confirmation_map_is_immutable(connector):
    await read_wallet(connector, 1000, cash('BTC', 1, 1000))
    with pytest.raises(TypeError):
        connector.balance_snapshot.confirmed_times['BTC'] = 2000
