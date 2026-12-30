import asyncio
import json
import time
from decimal import Decimal
from itertools import product
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from hummingbot.cli.admin_observations import capture_reporting, reporting_view
from hummingbot.connector import okx_account_observations
from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative
from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.core.balance_verifier import BalanceVerifier, inventory_cash
from hummingbot.core.data_type.common import OrderType, PositionAction, TradeType
from hummingbot.core.order_submission_guard import admission_balance, admission_snapshot
from hummingbot.strategy_v2.utils.mm_admission import available_quote, entry_funds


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
    assert admission_balance(connector, 'BTC').trusted is (rest_amount == '2')
    assert connector._poll_notifier.full_poll is (rest_amount != '2')
    await read_wallet(connector, 1400, cash('BTC', rest_amount, 1200))
    assert admission_balance(connector, 'BTC').spendable(spot=True) == Decimal(rest_amount)


@pytest.mark.asyncio
async def test_same_ms_private_replay_cannot_change_frozen_base_after_a_signed_read(connector):
    row = dict(cash('BTC', '.5', 1200), eq='', availEq='', frozenBal='.3')
    await read_wallet(connector, 1300, row)
    await private_account_update(connector, dict(uTime='1200', details=[dict(row, frozenBal='0')]))
    assert connector.get_balance('BTC') == Decimal('.8')
    assert connector.get_available_balance('BTC') == Decimal('.5')
    assert admission_balance(connector, 'BTC').trusted
    # A newer envelope carrying the same contradictory currency row is not an old replay.
    await private_account_update(connector, dict(uTime='1400', details=[dict(row, frozenBal='0')]))
    assert not admission_balance(connector, 'BTC').trusted
    assert connector._poll_notifier.full_poll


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
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
async def test_spot_fill_retries_stale_cash_without_a_clock_tick(monkeypatch, side):
    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    monkeypatch.setattr(connector, '_fill_retry_delays', (.01, .01))
    connector._update_order_status = AsyncMock()
    connector._api_get = AsyncMock(side_effect=[
        dict(code='0', data=[dict(uTime=str(tick), details=[cash('BTC', 1, tick), cash('USDT', 100, tick)])])
        for tick in (1999, 1999, 2000)
    ])
    received = time.monotonic_ns()
    event = connector.account_balance_update_event
    task = asyncio.create_task(connector._status_polling_loop())
    try:
        for attempt in range(3):
            for _ in range(10):
                connector.request_fill_confirmation(received)
            await asyncio.wait_for(event.wait(), 1)
            event.clear()
            assert BalanceVerifier.spot_covers_fill(
                connector, 'BTC-USDT', side, 2, received, time.time(), 10) is (attempt == 2)
        # A still-uncovered consumer cannot restart the fast path indefinitely.
        connector.request_fill_confirmation(received)
        assert connector._fill_retry is None
        assert connector._api_get.await_count == 3
        connector._update_order_status.assert_not_awaited()
        assert connector._get_poll_interval(time.time()) == connector.SHORT_POLL_INTERVAL
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
async def test_delayed_currency_clock_keeps_one_bounded_wallet_retry_across_levels(side, monkeypatch):
    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    notifier = connector._poll_notifier
    received = time.monotonic_ns()
    connector.request_fill_confirmation(received)
    loop = asyncio.get_running_loop()
    scheduled = []

    def schedule(delay, callback, *args):
        handle = asyncio.Handle(callback, args, loop)
        scheduled.append((delay, callback, args, handle))
        return handle

    # Advance the timer explicitly. A newer account clock cannot date USDT.
    elapsed = 0
    while elapsed < 8:
        notifier.clear()
        await notifier.read(lambda: read_wallet(
            connector, 3000 + int(elapsed * 1000), cash('BTC', 1, 2000), cash('USDT', 100, 1999)))
        assert not BalanceVerifier.spot_covers_fill(connector, 'BTC-USDT', side, 2, received, time.time(), 10)
        with monkeypatch.context() as patch:
            patch.setattr(loop, 'call_later', schedule)
            for level in range(10):
                connector.request_fill_confirmation(received, scope=level)
        assert len(scheduled) == 1
        delay, callback, args, handle = scheduled.pop()
        assert .25 <= delay <= 1 and not handle.cancelled()
        if elapsed < 1:
            assert delay == .25  # Keep the first second responsive across all levels.
        elapsed += delay
        callback(*args)
        assert notifier.refresh.is_set()
    notifier.clear()
    await notifier.read(lambda: read_wallet(connector, 13000, cash('BTC', 1, 2000), cash('USDT', 100, 2000)))
    assert BalanceVerifier.spot_covers_fill(connector, 'BTC-USDT', side, 2, received, time.time(), 10)
    assert connector._fill_retry is None and not notifier.refresh.is_set()


@pytest.mark.asyncio
async def test_spot_balance_read_or_new_fill_supersedes_a_pending_retry():
    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    notifier = connector._poll_notifier
    connector.request_fill_confirmation(1)
    notifier.clear()
    await notifier.read(lambda: read_wallet(connector, 1000, cash('BTC', 1, 1000)))
    connector.request_fill_confirmation(1)
    first = connector._fill_retry
    connector.request_fill_confirmation(2)
    assert first.cancelled() and notifier.refresh.is_set()
    notifier.clear()
    await notifier.read(lambda: read_wallet(connector, 1100, cash('BTC', 1, 1100)))
    connector.request_fill_confirmation(1)
    second = connector._fill_retry
    await read_wallet(connector, 1200, cash('BTC', 1, 1200))
    assert second.cancelled()
    assert not notifier.refresh.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('arrival', ['before', 'during', 'after'])
@pytest.mark.parametrize('evidence', ['overlap', 'tie', 'omission'])
async def test_signed_wallet_wait_is_independent_of_private_arrival(connector, arrival, evidence):
    stamp = 1100 if evidence == 'overlap' else 1200
    rows = [] if evidence == 'omission' else [cash('USDT', 1, 1000 if evidence == 'overlap' else stamp)]
    frame = dict(uTime=str(stamp), details=[cash('USDT', 90, stamp)])
    await interleave_wallet(connector, arrival, dict(uTime='1200', details=rows), frame)
    assert_quote_blocked(connector)
    event, = okx_account_observations.pending_wallet_rechecks(connector, 'BTC-USDT')
    await read_wallet(connector, 1150, cash('USDT', 80, 1150))
    assert not event.is_set()
    assert_quote_blocked(connector)
    await read_wallet(connector, 1300, cash('USDT', 80, 1300))
    assert event.is_set()
    assert available_quote(connector) == 80


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['private', 'signed', 'regressed_currency'])
async def test_signed_wallet_waiters_survive_invalid_updates_without_accepting_new_waiters(connector, source):
    pending = okx_account_observations.pending_wallet_rechecks
    await read_wallet(connector, 1100, cash('USDT', 10, 1100))
    await private_account_update(connector, dict(uTime='1100', details=[cash('USDT', 9, 1100)]))
    event, = pending(connector, 'BTC-USDT')
    waiters = [asyncio.create_task(event.wait()) for _ in range(2)]
    try:
        await asyncio.sleep(0)
        broken = dict(cash('USDT', 8, 1150), eq='invalid')
        if source == 'private':
            await private_account_update(connector, dict(uTime='1150', details=[broken]))
        elif source == 'signed':
            with pytest.raises((ValueError, ArithmeticError)):
                await read_wallet(connector, 1150, broken)
        else:
            await read_wallet(connector, 1150, cash('USDT', 8, 1000))
        assert pending(connector, 'BTC-USDT') == ()
        assert_quote_blocked(connector)
        await read_wallet(connector, 1120, cash('USDT', 10, 1120))
        assert_quote_blocked(connector)
        assert not event.is_set()

        await read_wallet(connector, 1200, cash('USDT', 7, 1200))
        assert available_quote(connector) == 7
        assert event.is_set()
        assert await asyncio.gather(*waiters) == [True, True]
        assert pending(connector, 'BTC-USDT') == ()
    finally:
        for waiter in waiters:
            waiter.cancel()
        await asyncio.gather(*waiters, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('asset', ['BTC', 'USDT'])
async def test_repeated_private_frame_does_not_restart_lagging_signed_retries(connector, asset):
    original = cash(asset, 10, 1000)
    await read_wallet(connector, 1100, original)
    frame = dict(uTime='1800', details=[dict(original, availBal='7', availEq='7')])
    await private_account_update(connector, frame)
    confirmation, = okx_account_observations.pending_wallet_rechecks(connector, 'BTC-USDT')
    notifier = connector._poll_notifier
    connector._active_poll_notifier = notifier
    reads = []

    async def lagging_read():
        reads.append(1200 + 100 * len(reads))
        await read_wallet(connector, reads[-1], original)
        if len(reads) <= 3:
            await private_account_update(connector, frame)

    try:
        await notifier.read(lagging_read)
    finally:
        connector._active_poll_notifier = None
    assert reads == [1200, 1300]
    assert not confirmation.is_set()
    assert not admission_balance(connector, asset).trusted

    await private_account_update(connector, dict(frame, uTime='1900'))
    await read_wallet(connector, 1800, original)
    assert not confirmation.is_set()
    await read_wallet(connector, 1900, original)
    assert confirmation.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('age_ms,read_ms,delay_ms', [
    (10, 25, 100), (10, 85, 22.5), (10, 110, 0), (10, 160, 100),
    (800, 65, 2.5),  # The original signed snapshot expires before the dispute window.
])
async def test_spot_retry_leaves_room_for_one_more_signed_read(monkeypatch, age_ms, read_ms, delay_ms):
    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    original = cash('BTC', 10, 1000)
    now = 1_000_000_000
    monkeypatch.setattr(okx_account_observations, 'monotonic_ns', lambda: now)
    await read_wallet(connector, 1100, original)
    now += age_ms * 1_000_000
    await private_account_update(connector, dict(uTime='1400', details=[dict(original, availBal='7', availEq='7')]))
    confirmation, = okx_account_observations.pending_wallet_rechecks(connector, 'BTC-USDT')
    notifier = connector._active_poll_notifier = connector._poll_notifier
    notifier.clear()
    calls = []

    async def request(**kwargs):
        nonlocal now
        calls.append(now)
        now += read_ms * 1_000_000
        stamp = '1200' if len(calls) <= 2 else '1500'
        return dict(code='0', data=[dict(uTime=stamp, details=[original])])

    connector._api_get = request
    now += 1
    schedule = Mock()
    with monkeypatch.context() as patch:
        patch.setattr(asyncio.get_running_loop(), 'call_later', schedule)
        await notifier.read(connector._update_balances)
    assert len(calls) == 2 and not confirmation.is_set()
    assert not admission_balance(connector, 'BTC').trusted
    schedule.assert_called_once()
    delay, wake = schedule.call_args.args
    assert delay == pytest.approx(delay_ms / 1000, abs=1e-6)
    now += round(delay * 1_000_000_000)
    wake()
    assert notifier.refresh.is_set()
    await notifier.read(connector._update_balances)
    assert len(calls) == 3 and confirmation.is_set()
    if read_ms == 85:
        assert now - calls[0] < okx_account_observations.WALLET_RECHECK_WAIT_NS
    assert admission_balance(connector, 'BTC').trusted


@pytest.mark.asyncio
@pytest.mark.parametrize('asset', ['BTC', 'USDT'])
async def test_signed_recheck_must_cover_the_newer_disputed_frame(connector, asset):
    original = cash(asset, 10, 1000)
    await read_wallet(connector, 1100, original)
    await private_account_update(connector, dict(uTime='1300', details=[dict(original, availBal='7', availEq='7')]))
    confirmation, = okx_account_observations.pending_wallet_rechecks(connector, 'BTC-USDT')

    # The currency clock did not move, but REST still predates the freeze.
    notifier = connector._poll_notifier
    connector._active_poll_notifier = notifier
    reads = []

    async def lagging_read():
        reads.append(1)
        assert len(reads) <= 2
        await read_wallet(connector, 1200, original)

    try:
        await notifier.read(lagging_read)
    finally:
        connector._active_poll_notifier = None
    assert len(reads) == 2
    assert not confirmation.is_set()
    assert not admission_balance(connector, asset).trusted
    await read_wallet(connector, 1300, dict(original, availBal='7', availEq='7'))
    assert confirmation.is_set()
    assert admission_balance(connector, asset).trusted
    assert connector.get_available_balance(asset) == 7


@pytest.mark.asyncio
async def test_signed_recheck_waiters_follow_conflicting_rows_until_both_currencies_are_proven():
    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    assets = ('BTC', 'USDT')
    await read_wallet(connector, 1100, *(cash(asset, 10, 1100) for asset in assets))
    await private_account_update(connector, dict(uTime='1100', details=[cash(asset, 9, 1100) for asset in assets]))
    pending = okx_account_observations.pending_wallet_rechecks
    base, quote = pending(connector, 'BTC-USDT')
    assert pending(connector, 'ETH-USDC') == ()
    await private_account_update(connector, dict(uTime='1100', details=[cash('BTC', 8, 1100)]))
    await read_wallet(connector, 1000, *(cash(asset, 10, 1000) for asset in assets))
    assert pending(connector, 'BTC-USDT') == (base, quote)
    assert not base.is_set() and not quote.is_set()
    await read_wallet(connector, 1200, *(cash(asset, 10, 1200) for asset in assets))
    assert base.is_set() and quote.is_set()
    assert pending(connector, 'BTC-USDT') == ()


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

    connector.account_uid = 'A'
    connector.trading_environment = 'demo'
    connector._trading_required = True
    monkeypatch.setattr(okx_account_observations, 'observe_account_identity', observe_identity)
    await read_wallet(connector, 1200, cash('USDT', 90, 1200))
    connector._trading_required = False
    assert dashboard_equity(connector)['unavailable_reason'] == 'account_equity_unavailable'
    older = dict(uTime='1000', totalEq='50', details=[cash('USDT', 50, 1000)])
    connector._api_get = connector._api_request = AsyncMock(return_value=dict(code='0', data=[older]))
    await connector._update_balances()
    assert connector.get_balance('USDT') == 90
    # Neither the clockless 95 nor the older 50 can bridge the dated gap.
    assert connector.account_equity_observation is None
    assert dashboard_equity(connector)['value'] is None
    await private_account_update(connector, dict(uTime='1300', totalEq='80'))
    assert dashboard_equity(connector)['value']['total_usd'] == 80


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
async def test_failed_identity_lookup_is_rate_limited_and_cannot_bind_different_accounts(connector):
    peer = SimpleNamespace(account_uid='peer', trading_environment=connector.trading_environment)
    connector._api_get = AsyncMock(side_effect=[IOError('offline'), dict(code='0', data=[])])
    await okx_account_observations.observe_account_identity(connector)
    await okx_account_observations.observe_account_identity(connector)
    connector._api_get.assert_awaited_once()
    connector._account_identity_retry_at = 0
    await okx_account_observations.observe_account_identity(connector)
    assert getattr(connector, 'account_uid', None) is None
    connector.account_uid = 'other'
    with pytest.raises(ValueError, match='binding_mismatch'):
        okx_account_observations.account_identity({'okx': connector, 'okx_perpetual': peer})


@pytest.mark.asyncio
@pytest.mark.parametrize('frame', [None, dict(details={})])
async def test_malformed_private_frame_requires_signed_wallet(connector, frame):
    await read_wallet(connector, 1000, cash('USDT', 100, 1000))
    okx_account_observations.apply_private_account_update(connector, frame)
    assert_quote_blocked(connector)
    assert connector._poll_notifier.full_poll
    await read_wallet(connector, 1200, cash('USDT', 5, 1200))
    assert available_quote(connector) == 5


@pytest.mark.asyncio
async def test_rejected_or_incomplete_rest_reads_cannot_clear_a_wallet_fault(connector):
    await read_wallet(connector, 1000, cash('USDT', 100, 1000))
    with pytest.raises(ValueError, match='Invalid currencies'):
        await read_wallet(connector, 1100, cash('USDT', 5, 1100), {})
    connector._api_get = connector._api_request = AsyncMock(return_value=dict(code='1', msg='offline'))
    with pytest.raises(IOError, match='offline'):
        await connector._update_balances()
    assert_quote_blocked(connector)
    with pytest.raises(ValueError, match='Incomplete OKX wallet amounts'):
        await read_wallet(connector, 1200, dict(ccy='USDT', eq='', availEq=''))
    assert_quote_blocked(connector)
    await read_wallet(connector, 1300, cash('USDT', 4, 1300))
    assert available_quote(connector) == 4


@pytest.mark.asyncio
async def test_omission_cannot_clear_fault_while_newer_private_row_survives(connector):
    await private_account_update(connector, dict(details=[cash('USDT', 100, 1400)]))
    await private_account_update(connector, dict(details=[cash('USDT', 'NaN', 1400)]))
    await read_wallet(connector, 1300)
    assert connector.get_balance('USDT') == 100
    assert_quote_blocked(connector)

    async def read(**kwargs):
        await private_account_update(connector, dict(uTime='1600', details=[cash('USDT', 1, '')]))
        return dict(code='0', data=[dict(uTime='1500', details=[])])

    connector._api_get = connector._api_request = AsyncMock(side_effect=read)
    await connector._update_balances()
    assert connector.get_balance('USDT') == 1
    assert_quote_blocked(connector)
    await read_wallet(connector, 1700)
    assert available_quote(connector) == 0


@pytest.mark.asyncio
async def test_undated_omission_cannot_clear_initial_undated_fault(connector):
    await private_account_update(connector, dict(details=[cash('USDT', 10, '')]))
    await read_wallet(connector, '')
    assert_quote_blocked(connector)
    await read_wallet(connector, 1200)
    assert available_quote(connector) == 0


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
    with pytest.raises(ValueError, match='account_balance_unavailable'):
        available_quote(connector)
    await read_wallet(connector, 2001, cash('BTC', 1, 2001), cash('USDT', 20, 2001))
    assert connector.get_available_balance('BTC') == 1
    assert connector.get_available_balance('USDT') == 20
    assert available_quote(connector) == 20
    assert connector.account_balance_update_event.is_set()


@pytest.mark.asyncio
async def test_signed_confirmation_map_is_immutable(connector):
    await read_wallet(connector, 1000, cash('BTC', 1, 1000))
    with pytest.raises(TypeError):
        connector.balance_snapshot.confirmed_times['BTC'] = 2000


def assert_quote_blocked(connector):
    with pytest.raises(ValueError, match='account_balance_unavailable'):
        available_quote(connector)


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['rest', 'ws'])
@pytest.mark.parametrize('previous', [False, True])
async def test_unordered_wallet_evidence_never_funds_orders(connector, source, previous):
    if previous:
        await read_wallet(connector, 1000, cash('USDT', 100, 1000))
        assert available_quote(connector) == 100
    rows = [cash('USDT', 1, ''), cash('BTC', 2, 1100)]
    if source == 'rest':
        await read_wallet(connector, '', *rows)
    else:
        await private_account_update(connector, dict(details=rows))
    assert_quote_blocked(connector)
    assert connector._poll_notifier.full_poll
    assert connector.get_available_balance('USDT') == (100 if previous else 1)
    assert admission_balance(connector, 'BTC').spendable(spot=True) == 2
    # A subsequent private event alone cannot settle an unordered receipt.
    await private_account_update(connector, dict(details=[cash('USDT', 5, 1200)]))
    assert_quote_blocked(connector)
    await read_wallet(connector, 1300, cash('USDT', 5, 1200), cash('BTC', 2, 1100))
    assert available_quote(connector) == 5


@pytest.mark.asyncio
async def test_undated_signed_read_cannot_settle_a_concurrent_private_change(connector):
    await read_wallet(connector, 1000, cash('USDT', 100, 1000))

    async def read(**kwargs):
        await private_account_update(connector, dict(uTime='1100', details=[cash('USDT', 50, 1100)]))
        return dict(code='0', data=[dict(details=[cash('USDT', 1, '')])])

    connector._api_get = connector._api_request = read
    await connector._update_balances()
    assert_quote_blocked(connector)
    assert connector.get_available_balance('USDT') == 50
    assert connector.balance_observation_times['USDT'] == (1100, None)
    await read_wallet(connector, 1200, cash('USDT', 1, 1200))
    assert available_quote(connector) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('amounts', [(1, 100), (100, 1)])
async def test_first_unordered_private_rows_never_establish_spendable_cash(connector, amounts):
    for amount in amounts:
        await private_account_update(connector, dict(details=[cash('USDT', amount, '')]))
        assert_quote_blocked(connector)
        assert connector._poll_notifier.full_poll
    await read_wallet(connector, 1200, cash('USDT', 4, 1200))
    assert available_quote(connector) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize('amount', ['.5', 'NaN'])
async def test_reappearance_without_currency_time_revokes_zero_even_during_read(connector, amount):
    await read_wallet(connector, 1100, cash('BTC', 1, 1100))

    async def read(**kwargs):
        await private_account_update(connector, dict(uTime='1200', details=[cash('USDT', amount, '')]))
        return dict(code='0', data=[dict(uTime='1300', details=[cash('BTC', 1, 1300)])])

    connector._api_get = connector._api_request = AsyncMock(side_effect=read)
    await connector._update_balances()
    assert_quote_blocked(connector)
    assert connector._poll_notifier.full_poll
    assert not BalanceVerifier.spot_covers_fill(connector, 'BTC-USDT', TradeType.BUY, .9, 1, time.time(), 5)
    await read_wallet(connector, 1400, cash('BTC', 1, 1400))
    assert available_quote(connector) == 0
    assert BalanceVerifier.spot_covers_fill(connector, 'BTC-USDT', TradeType.BUY, .9, 1, time.time(), 5)


@pytest.mark.asyncio
async def test_undated_invalid_cash_needs_a_new_signed_read(connector):
    await read_wallet(connector, 1000, cash('USDT', 100, 1000))
    await private_account_update(connector, dict(details=[cash('USDT', 'NaN', '')]))
    assert_quote_blocked(connector)
    assert connector._poll_notifier.full_poll
    await private_account_update(connector, dict(details=[cash('USDT', 'NaN', 1050)]))
    await private_account_update(connector, dict(details=[cash('USDT', 70, 1100)]))
    assert_quote_blocked(connector)
    await read_wallet(connector, 1200, cash('USDT', 5, 1100))
    assert available_quote(connector) == 5


@pytest.mark.asyncio
async def test_single_detail_and_wallet_stream_enforce_the_same_tie_rule(connector):
    connector._update_balance_from_details(cash('USDT', 1, 1100))
    connector._update_balance_from_details(cash('USDT', 100, 1100))
    assert_quote_blocked(connector)
    assert connector._poll_notifier.full_poll


@pytest.mark.asyncio
async def test_undated_rows_with_the_same_account_time_cannot_disagree(connector):
    for value in (1, 100):
        await private_account_update(connector, dict(uTime='1100', details=[cash('USDT', value, '')]))
    assert_quote_blocked(connector)
    assert connector._poll_notifier.full_poll


@pytest.mark.asyncio
@pytest.mark.parametrize('amounts', [(1, 100), (100, 1)])
@pytest.mark.parametrize('split', [False, True])
async def test_conflicting_private_wallet_rows_block_in_either_order(connector, amounts, split):
    await read_wallet(connector, 1000, cash('USDT', 50, 1000))
    rows = [cash('USDT', value, 1100) for value in amounts]
    if split:
        await private_account_update(connector, dict(details=[rows.pop(0)]))
    await private_account_update(connector, dict(details=[*rows, cash('BTC', 2, 1100)]))
    assert_quote_blocked(connector)
    assert connector._poll_notifier.full_poll
    assert admission_balance(connector, 'BTC').spendable(spot=True) == 2
    await read_wallet(connector, 1200, cash('USDT', 5, 1100))
    assert available_quote(connector) == 5


@pytest.mark.asyncio
@pytest.mark.parametrize('baseline', ['private', 'signed', 'omitted'])
@pytest.mark.parametrize('change', ['replay', 'cashBal', 'availBal', 'eq', 'availEq', 'frozen', 'envelope'])
async def test_private_conflict_during_signed_recheck(connector, baseline, change):
    initial = cash('USDT', 10, 1100)
    if baseline == 'private':
        await private_account_update(connector, dict(uTime='1100', details=[initial]))
    elif baseline == 'signed':
        await read_wallet(connector, 1100, initial)
    else:
        await read_wallet(connector, 1100)

    row = cash('USDT', 11, 1100)
    await private_account_update(connector, dict(uTime='1100', details=[row]))
    assert_quote_blocked(connector)
    assert connector._poll_notifier.full_poll
    connector._poll_notifier.clear()  # The poller has started servicing this fault.

    repeated = row.copy()
    if change == 'frozen':
        repeated['frozenBal' if connector.name == 'okx' else 'ordFrozen'] = '1'
    elif change not in ('replay', 'envelope'):
        repeated[change] = '9'
    frame = dict(uTime='1200' if change == 'envelope' else '1100', details=[repeated])
    signed = cash('USDT', 12, 1300)
    await interleave_wallet(connector, 'during', dict(uTime='1300', details=[signed]), frame)
    if change == 'replay':
        assert available_quote(connector) == 12
        assert not connector._poll_notifier.full_poll
    else:
        assert_quote_blocked(connector)
        assert connector._poll_notifier.full_poll
        await read_wallet(connector, 1300, signed)
        assert available_quote(connector) == 12


@pytest.mark.asyncio
@pytest.mark.parametrize('row,stamp', [
    (cash('USDT', 'NaN', 1100), '1100'),
    (cash('USDT', 11, 1100), ''),
    (cash('USDT', 11, ''), '1100'),
])
async def test_unidentifiable_private_conflict_still_requires_new_read(connector, row, stamp):
    await private_account_update(connector, dict(uTime='1100', details=[cash('USDT', 10, 1100)]))
    frame = dict(uTime=stamp, details=[row])
    await private_account_update(connector, frame)
    assert_quote_blocked(connector)
    signed = cash('USDT', 12, 1100)
    await interleave_wallet(connector, 'during', dict(uTime='1300', details=[signed]), frame)
    assert_quote_blocked(connector)
    await read_wallet(connector, 1300, signed)
    assert available_quote(connector) == 12


@pytest.mark.asyncio
async def test_private_conflict_survives_failed_read_without_replaying_poll(connector, caplog):
    await private_account_update(connector, dict(uTime='1100', details=[cash('BTC', 10, 1100)]))
    frame = dict(uTime='1100', details=[cash('BTC', 11, 1100)])
    await private_account_update(connector, frame)
    connector._poll_notifier.clear()

    async def failed_read():
        await private_account_update(connector, frame)
        raise IOError('offline')

    with pytest.raises(IOError, match='offline'):
        await okx_account_observations.refresh_account_balances(connector, failed_read())
    assert not admission_balance(connector, 'BTC').trusted
    assert connector._get_poll_interval(0) == connector.SHORT_POLL_INTERVAL
    await interleave_wallet(connector, 'during', dict(uTime='1300', details=[cash('BTC', 12, 1300)]), frame)
    assert admission_balance(connector, 'BTC').spendable(spot=True) == 12
    assert not connector._poll_notifier.full_poll
    assert [record.reason_code for record in caplog.records
            if getattr(record, 'event', None) == 'okx_wallet_recheck'] == ['wallet_private_tie']


@pytest.mark.asyncio
async def test_repeated_malformed_frozen_amount_cannot_resolve_signed_omission(connector):
    await read_wallet(connector, 1100)
    row = dict(cash('USDT', 11, 1100), frozenBal='NaN', ordFrozen='NaN')
    frame = dict(uTime='1100', details=[row])
    await private_account_update(connector, frame)
    assert_quote_blocked(connector)
    await interleave_wallet(connector, 'during', dict(uTime='1300', details=[]), frame)
    assert_quote_blocked(connector)
    await private_account_update(connector, dict(uTime='1400', details=[cash('USDT', 20, 1400)]))
    assert_quote_blocked(connector)
    await read_wallet(connector, 1500)
    assert available_quote(connector) == 0


@pytest.mark.asyncio
async def test_identical_private_replay_does_not_renew_cash(connector):
    await private_account_update(connector, dict(details=[cash('USDT', 10, 1100)]))
    first = connector.account_balance_observations['USDT']
    await private_account_update(connector, dict(details=[cash('USDT', '10.00', 1100)]))
    assert connector.account_balance_observations['USDT'] is first
    assert not connector._poll_notifier.full_poll
    assert available_quote(connector) == 10


@pytest.mark.asyncio
@pytest.mark.parametrize('bad_row', [cash('USDT', 'NaN', 1100), {}], ids=['asset', 'wallet'])
async def test_reporting_marks_only_untrusted_cash_stale_until_confirmed(connector, bad_row):
    core = SimpleNamespace(connector_manager=SimpleNamespace(connectors={connector.name: connector}), strategy=None)

    def stale_currencies(report):
        view = reporting_view(dict(database_now=time.time(), owner_uuid='test', heartbeat_age_s=1,
                                   status=dict(running=True, reporting=report)))
        balances = {row['currency']: row for row in view['accounts'][0]['balances']}
        assert set(balances) == {'USDT', 'BTC'}
        return {asset for asset, row in balances.items() if row['stale']}

    await read_wallet(connector, 1000, cash('USDT', 100, 1000), cash('BTC', 2, 1000))
    previous = capture_reporting(core, None)
    await private_account_update(connector, dict(details=[bad_row]))
    blocked = capture_reporting(core, previous)
    assert not stale_currencies(previous)
    assert stale_currencies(blocked) == ({'USDT'} if bad_row else {'USDT', 'BTC'})
    await read_wallet(connector, 1200, cash('USDT', 5, 1100), cash('BTC', 2, 1000))
    assert not stale_currencies(capture_reporting(core, blocked))


@pytest.mark.asyncio
async def test_untrusted_wallet_blocks_funding_and_fill_handoff_until_new_evidence(connector):
    await read_wallet(connector, 1000, cash('BTC', 1, 1000), cash('USDT', 100, 1000))
    with admission_snapshot(object()):
        assert available_quote(connector) == 100
    bad = dict(cash('USDT', 80, 1200), availBal='NaN')
    await private_account_update(connector, dict(uTime='1200', details=[bad, cash('BTC', 2, 1200)]))
    assert connector.get_available_balance('USDT') == 100
    assert connector._poll_notifier.full_poll
    with admission_snapshot(object(), dispatch=True):
        assert admission_balance(connector, 'BTC').spendable(spot=True) == 2
        assert_quote_blocked(connector)
    now = connector.account_balance_observations['BTC']['observed_at']
    assert not BalanceVerifier.spot_covers_fill(connector, 'BTC-USDT', TradeType.BUY, .9, 1, now, 5)
    with pytest.raises(ValueError, match='account_balance_unavailable'):
        inventory_cash(connector, ('BTC', 'USDT'), now, 5)
    for stamp in (1100, 1200):
        await private_account_update(connector, dict(uTime=str(stamp), details=[cash('USDT', 99, stamp)]))
        assert_quote_blocked(connector)
    await private_account_update(connector, dict(uTime='1300', details=[cash('USDT', 4, 1300)]))
    assert available_quote(connector) == 4


@pytest.mark.asyncio
async def test_untrusted_wallet_requires_new_evidence_not_an_inflight_reply(connector):
    await read_wallet(connector, 1000, cash('USDT', 100, 1000))

    async def read(**kwargs):
        await private_account_update(connector, dict(uTime='1200', details=[cash('USDT', 'NaN', 1200)]))
        return dict(code='0', data=[dict(uTime='1200', details=[cash('USDT', 90, 1200)])])

    connector._api_get = connector._api_request = AsyncMock(side_effect=read)
    await connector._update_balances()
    assert_quote_blocked(connector)
    await read_wallet(connector, 1300, cash('USDT', 99, 1100))
    assert_quote_blocked(connector)
    await read_wallet(connector, 1400, cash('USDT', 3, 1200))
    assert available_quote(connector) == 3


@pytest.mark.asyncio
async def test_untrusted_wallet_unknown_currency_requires_full_resync(connector):
    await read_wallet(connector, 1000, cash('USDT', 100, 1000))
    await private_account_update(connector, dict(uTime='1200', details=[{}]))
    await private_account_update(connector, dict(uTime='1300', details=[cash('USDT', 99, 1300)]))
    assert_quote_blocked(connector)
    await read_wallet(connector, 1400, cash('USDT', 5, 1400))
    assert available_quote(connector) == 5


@pytest.mark.asyncio
async def test_untrusted_wallet_missing_signed_data_cannot_reuse_previous_cash(connector):
    await read_wallet(connector, 1000, cash('USDT', 100, 1000))
    connector._api_get = connector._api_request = AsyncMock(return_value={'code': '0'})
    with pytest.raises(ValueError, match='Incomplete OKX account balance snapshot'):
        await connector._update_balances()
    assert_quote_blocked(connector)
    await read_wallet(connector, 1300, cash('USDT', 10, 1300))
    assert available_quote(connector) == 10


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['rest', 'ws'])
@pytest.mark.parametrize('clock', ['past-envelope', 'future-row', 'future-account', 'missing-envelope'])
async def test_invalid_wallet_clock_cannot_fund_dispatch_or_poison_recovery(connector, source, clock):
    tick = int(time.time() * 1000) - 3000
    await read_wallet(connector, tick, cash('USDT', 0, tick), cash('BTC', 1, tick))
    stamp = {'past-envelope': tick + 1001, 'future-account': tick + 1000}.get(clock, tick * 1000)
    envelope = {'future-account': tick * 1000, 'missing-envelope': ''}.get(clock, tick + 1000)
    frame = dict(uTime=str(envelope), totalEq='100', details=[
        cash('BTC', 2, tick + 1000), cash('USDT', 100, stamp)])
    if source == 'rest':
        connector._api_get = connector._api_request = AsyncMock(return_value=dict(code='0', data=[frame]))
        with pytest.raises(ValueError, match='wallet timestamp'):
            await connector._update_balances()
    else:
        await private_account_update(connector, frame)
    with admission_snapshot(object(), dispatch=True):
        assert_quote_blocked(connector)
        assert not admission_balance(connector, 'USDT').covers((tick + 500) / 1000, 1)
    assert connector.get_available_balance('USDT') == 0
    assert connector.get_balance('BTC') == (2 if source == 'ws' and clock != 'future-account' else 1)
    assert connector.balance_observation_times['USDT'] == (tick, tick)
    await read_wallet(connector, tick + 2000, cash('USDT', 0, tick + 2000), cash('BTC', 2, tick + 2000))
    with admission_snapshot(object(), dispatch=True):
        assert available_quote(connector) == 0
    assert connector._account_update_ms == tick + 2000
    await read_wallet(connector, tick + 2500, cash('USDT', 7, tick + 2500))
    assert available_quote(connector) == 7


@pytest.mark.asyncio
async def test_wallet_local_clock_tolerance_does_not_relax_account_ordering(connector, monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(okx_account_observations, 'time', SimpleNamespace(time=lambda: now))
    limit = now * 1000 + okx_account_observations.WALLET_CLOCK_TOLERANCE_MS
    await read_wallet(connector, limit, cash('USDT', 1, limit))
    assert available_quote(connector) == 1
    await private_account_update(connector, dict(uTime=str(limit + 1), details=[cash('USDT', 100, limit + 1)]))
    assert_quote_blocked(connector)
    await read_wallet(connector, limit, cash('USDT', 1, limit))
    assert admission_balance(connector, 'USDT').trusted
    await private_account_update(connector, dict(uTime=str(limit - 1), details=[cash('USDT', 2, limit)]))
    assert_quote_blocked(connector)
    assert connector.get_available_balance('USDT') == 1


@pytest.mark.asyncio
async def test_untrusted_wallet_signed_row_cannot_be_repaired_with_older_currency_evidence(connector):
    await read_wallet(connector, 1000, cash('USDT', 100, 1000))
    with pytest.raises(ValueError, match='Invalid OKX wallet amount'):
        await read_wallet(connector, 1500, cash('USDT', 'NaN', 1200))
    await read_wallet(connector, 1600, cash('USDT', 80, 1100))
    assert_quote_blocked(connector)
    await read_wallet(connector, 1700, cash('USDT', 10, 1200))
    assert available_quote(connector) == 10


@pytest.mark.asyncio
async def test_expired_wallet_cannot_fund_orders_or_supply_frozen_collateral(connector, monkeypatch):
    await read_wallet(connector, 1000, dict(cash('USDT', 50, 1000), frozenBal='5', ordFrozen='5'))
    assert available_quote(connector) == 50
    assert admission_balance(connector, 'USDT').frozen_collateral() == (5, 1000)
    later = connector.balance_snapshot.observed_at + 3600
    monkeypatch.setattr(okx_account_observations.time, 'time', lambda: later)
    assert_quote_blocked(connector)
    assert admission_balance(connector, 'USDT').frozen_collateral() is None
    await read_wallet(connector, 2000, cash('USDT', 10, 2000))
    assert available_quote(connector) == 10


@pytest.mark.asyncio
async def test_wallet_resync_retries_a_full_poll_even_with_fill_confirmation_pending(connector):
    connector._user_stream_tracker = SimpleNamespace(last_recv_time=12)
    await read_wallet(connector, 1000, cash('USDT', 100, 1000))
    assert connector._get_poll_interval(12) == connector.LONG_POLL_INTERVAL
    await private_account_update(connector, dict(details=[cash('USDT', 'NaN', 1200)]))
    connector._poll_notifier.clear()
    await read_wallet(connector, 1100, cash('USDT', 80, 1100))
    assert_quote_blocked(connector)
    assert connector._get_poll_interval(12) == connector.SHORT_POLL_INTERVAL
    connector._fill_confirmation_pending = True
    connector._last_timestamp = 11
    connector._notify_status_poll(12)
    assert connector._poll_notifier.full_poll
    await read_wallet(connector, 1300, cash('USDT', 50, 1300))
    connector._fill_confirmation_pending = False
    assert connector._get_poll_interval(12) == connector.LONG_POLL_INTERVAL


@pytest.mark.asyncio
@pytest.mark.parametrize('stamp', [1200, ''])
async def test_wallet_resync_does_not_use_a_pre_fault_zero_confirmation(connector, stamp):
    await read_wallet(connector, 1000, cash('BTC', 1, 1000))
    now = connector.balance_snapshot.observed_at
    assert BalanceVerifier.spot_covers_fill(connector, 'BTC-USDT', TradeType.BUY, .9, 1, now, 5)
    await private_account_update(connector, dict(details=[cash('USDT', 'NaN', stamp)]))
    assert not BalanceVerifier.spot_covers_fill(connector, 'BTC-USDT', TradeType.BUY, .9, 1, now, 5)
    await read_wallet(connector, 1300, cash('BTC', 1, 1000))
    now = connector.balance_snapshot.observed_at
    assert BalanceVerifier.spot_covers_fill(connector, 'BTC-USDT', TradeType.BUY, .9, 1, now, 5)


@pytest.mark.asyncio
@pytest.mark.parametrize('overlap', [False, True])
async def test_signed_currency_newer_than_undated_private_frame_wins(connector, overlap):
    await read_wallet(connector, 1000, cash('USDT', 100, 1000))
    frame = dict(uTime='2000', totalEq='90', details=[cash('USDT', 90, '')])
    if not overlap:
        await private_account_update(connector, frame)

    async def read(**kwargs):
        if overlap:
            await private_account_update(connector, frame)
        return dict(code='0', data=[dict(uTime='3000', totalEq='1', details=[cash('USDT', 1, 3000)])])

    connector._api_get = connector._api_request = read
    await connector._update_balances()
    assert connector.account_equity_observation['total_equity_usd'] == 1
    assert available_quote(connector) == 1
    assert connector.balance_snapshot.confirmed_times['USDT'] == 3000


@pytest.mark.asyncio
@pytest.mark.parametrize('private_ms,rest_ms', [(2000, ''), ('', ''), ('', 2000)])
async def test_ambiguous_concurrent_wallet_needs_fresh_signed_read(connector, private_ms, rest_ms):
    await read_wallet(connector, 1000, cash('USDT', 100, 1000))

    async def read(**kwargs):
        await private_account_update(connector, dict(uTime='2000', details=[cash('USDT', 90, private_ms)]))
        return dict(code='0', data=[dict(uTime='3000', details=[cash('USDT', 1, rest_ms), cash('BTC', 2, 3000)])])

    connector._api_get = connector._api_request = read
    await connector._update_balances()
    assert_quote_blocked(connector)
    assert connector._poll_notifier.full_poll
    assert admission_balance(connector, 'BTC').spendable(spot=True) == 2
    await read_wallet(connector, 3100, cash('USDT', 1, 3100))
    assert available_quote(connector) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('snapshot_ms', ['', '2000', '3000'])
async def test_concurrent_omission_cannot_fund_an_undated_private_row(connector, snapshot_ms):
    await read_wallet(connector, 1000, cash('USDT', 100, 1000))

    async def read(**kwargs):
        await private_account_update(connector, dict(uTime='2000', details=[cash('USDT', 90, '')]))
        return dict(code='0', data=[dict(uTime=snapshot_ms, details=[])])

    connector._api_get = connector._api_request = read
    await connector._update_balances()
    assert_quote_blocked(connector)
    await read_wallet(connector, 3100)
    assert available_quote(connector) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('frame_ms', [1100, 1200, None])
async def test_private_cash_inside_signed_snapshot_cannot_raise_spending_power(connector, frame_ms):
    await read_wallet(connector, 1200, cash('USDT', 1, 1000), cash('BTC', 2, 1200))
    signed = connector.account_balance_observations['USDT']
    await private_account_update(connector, dict(uTime=frame_ms, details=[cash('USDT', 90, 1100)]))
    assert connector.account_balance_observations['USDT'] is signed
    assert connector.get_available_balance('USDT') == 1
    assert not admission_balance(connector, 'USDT').trusted
    assert admission_balance(connector, 'BTC').trusted
    assert connector._poll_notifier.full_poll
    await read_wallet(connector, 1300, cash('USDT', 1, 1000), cash('BTC', 2, 1200))
    assert available_quote(connector) == 1


@pytest.mark.asyncio
async def test_delayed_private_cash_agreement_does_not_renew_signed_evidence(connector):
    await read_wallet(connector, 1200, cash('USDT', 1, 1000))
    signed = connector.account_balance_observations['USDT']
    await private_account_update(connector, dict(uTime=1100, details=[cash('USDT', 1, 1100)]))
    assert connector.account_balance_observations['USDT'] is signed
    assert available_quote(connector) == 1
    await private_account_update(connector, dict(uTime=1300, details=[cash('USDT', 90, 1300)]))
    assert available_quote(connector) == 90


@pytest.mark.asyncio
async def test_private_replay_cannot_renew_equity_but_signed_read_can(connector, monkeypatch):
    clock = Mock(return_value=1000)
    monkeypatch.setattr(okx_account_observations, 'time', SimpleNamespace(time=clock))
    frame = dict(uTime='1100', totalEq='90', details=[cash('USDT', 90, 1100)])
    await private_account_update(connector, frame)
    clock.return_value = 1065
    await private_account_update(connector, frame)
    assert connector.account_equity_observation['observed_at'] == 1000
    connector._api_get = connector._api_request = AsyncMock(return_value=dict(code='0', data=[frame]))
    await connector._update_balances()
    assert connector.account_equity_observation['observed_at'] == 1065


@pytest.mark.asyncio
@pytest.mark.parametrize('agree', [False, True])
async def test_signed_read_covering_private_cash_requires_consistent_amounts(connector, agree):
    await private_account_update(connector, dict(uTime='1100', details=[cash('USDT', 90, 1100)]))
    amount = 90 if agree else 1
    await read_wallet(connector, 1200, cash('USDT', amount, 1000), cash('BTC', 2, 1200))
    assert admission_balance(connector, 'USDT').trusted is agree
    assert admission_balance(connector, 'BTC').trusted
    if not agree:
        assert connector._poll_notifier.full_poll
        with pytest.raises(ValueError):
            available_quote(connector)
    await read_wallet(connector, 1300, cash('USDT', amount, 1000))
    assert available_quote(connector) == amount
    assert connector.balance_snapshot.confirmed_times['USDT'] == 1000


@pytest.mark.asyncio
@pytest.mark.parametrize('older_last', [True, False])
@pytest.mark.parametrize('tie', [True, False])
async def test_overview_orders_total_equity_by_venue_time(monkeypatch, older_last, tie):
    from hummingbot.cli.admin_overview import _account_equity

    spot = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    swap = OkxPerpetualDerivative(trading_pairs=[], trading_required=False)
    rows = [(spot, 1, 999000), (swap, 100, 999000 if tie else 998500)]
    for i, (adapter, value, tick) in enumerate(rows if older_last else reversed(rows)):
        adapter.account_uid = 'A'
        adapter.trading_environment = 'demo'
        frame = dict(uTime=str(tick), totalEq=str(value), details=[cash('USDT', 1, tick)])
        monkeypatch.setattr(okx_account_observations, 'time', SimpleNamespace(time=Mock(return_value=1000 + i)))
        adapter._api_get = adapter._api_request = AsyncMock(return_value=dict(code='0', data=[frame]))
        await adapter._update_balances()
    manager = SimpleNamespace(connectors={'okx': spot, 'okx_perpetual': swap})
    report = capture_reporting(SimpleNamespace(connector_manager=manager, strategy=None), None)
    view = reporting_view(dict(database_now=1002, owner_uuid='owner', heartbeat_age_s=1,
                               status=dict(running=True, reporting=report)))
    scope = SimpleNamespace(account_ids=['A'], environment='demo', site=spot.okx_environment.site)
    result = _account_equity(view, scope, now=1002, reason=None)
    if tie:
        assert result['unavailable_reason'] == 'account_equity_source_conflict'
    else:
        assert result['value']['total_usd'] == 1
        assert result['observed_at'] == (1000 if older_last else 1001)


@pytest.mark.asyncio
@pytest.mark.parametrize('private_first', [False, True])
async def test_overlapping_conflict_needs_signed_confirmation_in_both_orders(connector, private_first):
    frame = dict(uTime='1100', details=[cash('USDT', 90, 1100)])
    if private_first:
        await private_account_update(connector, frame)
    await read_wallet(connector, 1200, cash('USDT', 1, 1000))
    if not private_first:
        await private_account_update(connector, frame)
    await private_account_update(connector, dict(uTime='1300', details=[cash('USDT', 80, 1300)]))
    assert_quote_blocked(connector)
    await read_wallet(connector, 1400, cash('USDT', 80, 1300))
    assert available_quote(connector) == 80


@pytest.mark.asyncio
async def test_omission_and_explicit_zero_at_same_time_agree():
    spot = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    swap = OkxPerpetualDerivative(trading_pairs=[], trading_required=False)
    for adapter in (spot, swap):
        adapter.account_uid = 'A'
        adapter.trading_environment = 'demo'
    await read_wallet(spot, 1200, cash('BTC', 0, 1200))
    await read_wallet(swap, 1200, cash('USDT', 50, 1200))
    await private_account_update(spot, dict(uTime='1300', details=[cash('USDT', 50, 1300)]))
    manager = SimpleNamespace(connectors={'okx': spot, 'okx_perpetual': swap})
    report = capture_reporting(SimpleNamespace(connector_manager=manager, strategy=None), None)
    assert not report['balance_conflict']
    assert report['accounts'][0]['balances'][0]['cash_balance'] == '0'


@pytest.mark.asyncio
@pytest.mark.parametrize('arrival', ['before', 'during', 'after'])
@pytest.mark.parametrize('stamp', [990, 1000, 1100, 1200, 1210])
@pytest.mark.parametrize('signed', [None, 0, 90])
@pytest.mark.parametrize('private', [0, 90])
async def test_wallet_receipt_order_matrix(connector, arrival, stamp, signed, private):
    frame = dict(uTime=str(stamp), details=[cash('USDT', private, stamp)])

    async def read(**kwargs):
        if arrival == 'during':
            await private_account_update(connector, frame)
        rows = [] if signed is None else [cash('USDT', signed, 1000)]
        return dict(code='0', data=[dict(uTime='1200', details=rows)])

    if arrival == 'before':
        await private_account_update(connector, frame)
    connector._api_get = connector._api_request = read
    await connector._update_balances()
    if arrival == 'after':
        await private_account_update(connector, frame)
    sample = admission_balance(connector, 'USDT')
    if signed is None and stamp == 1200 and private:
        assert not sample.trusted
        with pytest.raises(ValueError, match='account_balance_unavailable'):
            sample.spendable(spot=connector.name == 'okx')
        await read_wallet(connector, 1300)
        assert available_quote(connector) == 0
    elif signed is not None and 1000 <= stamp <= 1200 and private != signed:
        assert not sample.trusted
        with pytest.raises(ValueError):
            sample.spendable(spot=connector.name == 'okx')
        await read_wallet(connector, 1300, cash('USDT', signed, 1000))
        assert available_quote(connector) == signed
    else:
        assert sample.trusted
        assert available_quote(connector) == (private if stamp > 1200 else signed or 0)


@pytest.mark.asyncio
@pytest.mark.parametrize('first,second', [(100, 0), (0, 100)])
async def test_regressed_signed_currency_cannot_rewind_confirmation(connector, first, second):
    await read_wallet(connector, 1100, cash('USDT', first, 1100))
    for tick in (1200, 1200, 1300):
        await read_wallet(connector, tick, cash('USDT', second, 1000), cash('BTC', 1, tick))
        assert not admission_balance(connector, 'USDT').trusted
        assert admission_balance(connector, 'BTC').trusted
        with pytest.raises(ValueError):
            available_quote(connector)
    await read_wallet(connector, 1400, cash('USDT', second, 1350))
    assert available_quote(connector) == second


def linked_wallets():
    spot = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    swap = OkxPerpetualDerivative(trading_pairs=[], trading_required=False)
    for adapter in (spot, swap):
        adapter.account_uid = 'A'
        adapter.trading_environment = 'demo'
    return spot, swap


@pytest.mark.asyncio
@pytest.mark.parametrize('peer', ['newer', 'fault', 'omitted', 'different_account'])
async def test_owner_wallet_scope_agrees_across_skew_fill_and_sibling_dispatch(monkeypatch, peer):
    from hummingbot.core import order_submission_guard

    spot, swap = linked_wallets()
    owner = SimpleNamespace(connectors={spot.name: spot, swap.name: swap})
    monkeypatch.setattr(order_submission_guard, '_guard', owner)
    # A profile provider can expose only its trading connector.
    provider = {spot.name: spot}
    for adapter in (spot, swap):
        await read_wallet(adapter, 1100, cash('BTC', 10, 1100), cash('USDT', 20, 1100))
    with admission_snapshot():
        assert entry_funds(spot, 'BTC-USDT', spot=True, connectors=provider) == (20, 10)
    if peer == 'different_account':
        swap.account_uid = 'B'
    if peer == 'omitted':
        await read_wallet(swap, 1200, cash('USDT', 20, 1100))
    else:
        await private_account_update(swap, dict(uTime='1200', details=[
            cash('BTC', 'bad' if peer == 'fault' else 4, 1200)]))
    with admission_snapshot(object(), dispatch=True):
        if peer in ('fault', 'different_account'):
            with pytest.raises(ValueError):
                inventory_cash(spot, ('BTC', 'USDT'), time.time(), connectors=provider)
            assert not BalanceVerifier.spot_covers_fill(
                spot, 'BTC-USDT', TradeType.SELL, 1, 1, time.time(), 60, connectors=provider)
            with pytest.raises(ValueError):
                entry_funds(spot, 'BTC-USDT', spot=True, connectors=provider)
        else:
            expected = 0 if peer == 'omitted' else 4
            assert inventory_cash(spot, ('BTC', 'USDT'), time.time(), connectors=provider)[0] == (expected, 20)
            assert entry_funds(spot, 'BTC-USDT', spot=True, connectors=provider) == (20, expected)
    # Each sibling must sample again even if the previous dispatch passed.
    swap.account_uid = 'A'
    await read_wallet(swap, 1400, cash('BTC', 2, 1400), cash('USDT', 20, 1100))
    with admission_snapshot(object(), dispatch=True):
        assert entry_funds(spot, 'BTC-USDT', spot=True, connectors=provider) == (20, 2)


@pytest.mark.asyncio
async def test_shared_wallet_resolves_once_per_asset_and_gate_but_rechecks_binding(monkeypatch):
    spot, swap = linked_wallets()
    markets = {spot.name: spot, swap.name: swap}
    for adapter, tick in ((spot, 1100), (swap, 1200)):
        await read_wallet(adapter, tick, cash('BTC', 10, tick), cash('USDT', 20, tick))
    calls = []
    resolve = BalanceVerifier.resolve

    def count(sample, other):
        calls.append(sample.asset)
        return resolve(sample, other)

    monkeypatch.setattr(BalanceVerifier, 'resolve', count)
    for dispatch in (False, True):
        calls.clear()
        with admission_snapshot(object(), dispatch=dispatch):
            assert inventory_cash(spot, ('BTC', 'USDT'), time.time(), connectors=markets)[0] == (10, 20)
            assert admission_balance(spot, 'BTC', connectors=markets).spot_inventory() == 10
            assert entry_funds(spot, 'BTC-USDT', spot=True, connectors=markets) == (20, 10)
            assert BalanceVerifier.spot_covers_fill(
                spot, 'BTC-USDT', TradeType.SELL, 1, 1, time.time(), 60, connectors=markets)
            assert calls == ['BTC', 'USDT']
            swap.account_uid = 'B'
            with pytest.raises(ValueError, match='binding_mismatch'):
                admission_balance(spot, 'BTC', connectors=markets)
            swap.account_uid = 'A'


@pytest.mark.asyncio
@pytest.mark.parametrize('asset', ['BTC', 'USDT'])
@pytest.mark.parametrize('reverse', [True, False])
async def test_peer_fault_wins_over_last_good_timestamp_in_all_views(asset, reverse):
    spot, swap = linked_wallets()
    for adapter, tick in ((spot, 1200), (swap, 1100)):
        await read_wallet(adapter, tick, cash('BTC', 100, tick), cash('USDT', 100, tick))
    await private_account_update(swap, dict(uTime='1300', details=[dict(cash(asset, 0, 1300), eq='bad')]))
    markets = {a.name: a for a in ((swap, spot) if reverse else (spot, swap))}
    core = SimpleNamespace(connector_manager=SimpleNamespace(connectors=markets), strategy=None)
    report = capture_reporting(core, None)
    balances = {b['currency']: b['present_in_latest_snapshot'] for b in report['accounts'][0]['balances']}
    assert report['balance_conflict'] and not balances[asset] and sum(balances.values()) == 1
    for adapter in markets.values():
        with pytest.raises(ValueError):
            admission_balance(adapter, asset, connectors=markets).spendable(spot=adapter is spot)
    assert not BalanceVerifier.spot_covers_fill(spot, 'BTC-USDT', TradeType.BUY, 1, 1, time.time(), 60, connectors=markets)
    with pytest.raises(ValueError):
        inventory_cash(spot, ('BTC', 'USDT'), time.time(), connectors=markets)
    await read_wallet(swap, 1400, cash(asset, 0, 1400))
    assert not capture_reporting(core, None)['balance_conflict']


@pytest.mark.asyncio
@pytest.mark.parametrize('reverse', [True, False])
async def test_equity_conflict_cannot_expose_an_older_peer(reverse):
    spot, swap = linked_wallets()
    adapters = (swap, spot) if reverse else (spot, swap)

    await private_account_update(swap, dict(uTime='1100', totalEq='1000'))
    for amount in ('500', '400', '500'):
        await private_account_update(spot, dict(uTime='1200', totalEq=amount))
    assert dashboard_equity(*adapters)['unavailable_reason'] == 'account_equity_source_conflict'
    await private_account_update(spot, dict(uTime='1250', details=[]))
    assert dashboard_equity(*adapters)['unavailable_reason'] == 'account_equity_source_conflict'
    await private_account_update(swap, dict(uTime='1300', totalEq='300'))
    assert dashboard_equity(*adapters)['value']['total_usd'] == 300


@pytest.mark.asyncio
@pytest.mark.parametrize('arrival', ['before', 'during', 'after'])
@pytest.mark.parametrize('tick', [1100, 1200, 1300])
@pytest.mark.parametrize('ws_total', ['100', '500'])
async def test_equity_order_matrix_including_signed_recheck(connector, arrival, tick, ws_total):
    frame = dict(uTime=str(tick), totalEq=ws_total, details=[])
    full = dict(code='0', data=[dict(uTime='1200', totalEq='100', details=[])])

    async def read(**kwargs):
        if arrival == 'during':
            await private_account_update(connector, frame)
        return full

    connector.account_uid = 'A'
    connector.trading_environment = 'demo'
    if arrival == 'before':
        await private_account_update(connector, frame)
    connector._api_get = connector._api_request = read
    await connector._update_balances()
    if arrival == 'after':
        await private_account_update(connector, frame)
    host = SimpleNamespace(connector_manager=SimpleNamespace(connectors={connector.name: connector}), strategy=None)
    row, = capture_reporting(host, None)['account_equities']
    if tick == 1200 and ws_total != '100':
        assert row['conflict'] and 'total_equity_usd' not in row
        connector._api_get = connector._api_request = AsyncMock(return_value=full)
        await connector._update_balances()
        row, = capture_reporting(host, None)['account_equities']
    assert row['total_equity_usd'] == (ws_total if tick > 1200 else '100')


@pytest.mark.asyncio
@pytest.mark.parametrize('arrival', ['before', 'during', 'after'])
@pytest.mark.parametrize('field', ['cashBal', 'availBal', 'eq', 'availEq', 'frozen'])
@pytest.mark.parametrize('newer_ws', [False, True])
async def test_tied_cash_and_collateral_conflicts_require_signed_confirmation(connector, arrival, field, newer_ws):
    if field == 'frozen':
        field = 'ordFrozen' if connector.name == 'okx_perpetual' else 'frozenBal'
    signed = cash('USDT', 50, 1200)
    frame = dict(uTime='1200', details=[{**signed, field: '1'}])

    await interleave_wallet(connector, arrival, dict(uTime='1200', details=[signed]), frame)
    assert not admission_balance(connector, 'USDT').trusted
    assert admission_balance(connector, 'USDT').frozen_collateral() is None
    assert connector._poll_notifier.full_poll
    if newer_ws:
        signed = cash('USDT', 80, 1300)
        await private_account_update(connector, dict(uTime='1300', details=[signed, cash('BTC', 2, 1300)]))
        assert admission_balance(connector, 'BTC').trusted
        assert not admission_balance(connector, 'USDT').covers(1.25)
        assert_quote_blocked(connector)
        await read_wallet(connector, '', signed)
        assert_quote_blocked(connector)
    await read_wallet(connector, 1400, signed)
    assert available_quote(connector) == (80 if newer_ws else 50)


@pytest.mark.asyncio
@pytest.mark.parametrize('account_ms', ['', 1200])
@pytest.mark.parametrize('arrival', ['before', 'during'])
async def test_tied_rest_dispute_cannot_be_settled_by_regressed_currency_time(connector, account_ms, arrival):
    await interleave_wallet(connector, arrival, dict(uTime=account_ms, details=[cash('BTC', 0, 1100)]),
                            dict(uTime='1100', details=[cash('BTC', 90, 1100)]))
    assert not admission_balance(connector, 'BTC').trusted
    # A newer account envelope carrying an older currency row still cannot
    # resolve the tie, even when the amount agrees with the private frame.
    await read_wallet(connector, 1300, cash('BTC', 90, 1000))
    assert not admission_balance(connector, 'BTC').trusted
    await read_wallet(connector, 1400, cash('BTC', 90, 1100))
    assert admission_balance(connector, 'BTC').spendable(spot=True) == 90


async def interleave_wallet(connector, arrival, signed, frame):
    async def read(**kwargs):
        if arrival == 'during':
            await private_account_update(connector, frame)
        return dict(code='0', data=[signed])

    if arrival == 'before':
        await private_account_update(connector, frame)
    connector._api_get = connector._api_request = read
    await connector._update_balances()
    if arrival == 'after':
        await private_account_update(connector, frame)


@pytest.mark.asyncio
@pytest.mark.parametrize('arrival', ['before', 'during', 'after'])
@pytest.mark.parametrize('asset', ['USDT', 'BTC'])
@pytest.mark.parametrize('warm', [False, True])
@pytest.mark.parametrize('rest_tick,ws_tick,envelope', [
    pytest.param(1000, 1000, None, id='missing-private-envelope'),
    pytest.param(None, '', 1300, id='omitted-undated-return'),
    pytest.param(None, '', 1200, id='omitted-undated-tie'),
    pytest.param(None, '', 1100, id='omitted-undated-overlap'),
    pytest.param('', 1200, 1200, id='missing-signed-time'),
    pytest.param('', 1100, 1100, id='private-inside-undated-snapshot'),
    pytest.param(1200, '', 1200, id='missing-private-time'),
    pytest.param(1000, '', 1100, id='undated-private-inside-snapshot'),
])
async def test_incomplete_wallet_ordering_blocks_only_uncertain_currency(
        connector, arrival, asset, warm, rest_tick, ws_tick, envelope):
    if warm:
        await read_wallet(connector, 800, cash(asset, 30, 800))
    other = 'BTC' if asset == 'USDT' else 'USDT'
    rows = [cash(other, 2, 1200)]
    if rest_tick is not None:
        rows.append(cash(asset, 90, rest_tick))
    frame = dict(details=[cash(asset, 0 if rest_tick is not None else 90, ws_tick)])
    if envelope is not None:
        frame['uTime'] = str(envelope)
    await interleave_wallet(connector, arrival, dict(uTime='1200', details=rows), frame)
    assert connector._poll_notifier.full_poll
    sample = admission_balance(connector, asset)
    assert not sample.trusted
    assert not sample.covers(.9)
    assert sample.frozen_collateral() is None
    with pytest.raises(ValueError, match='account_balance_unavailable'):
        sample.spendable(spot=connector.name == 'okx')
    with pytest.raises(ValueError, match='account_balance_unavailable'):
        inventory_cash(connector, (other, asset), time.time())
    assert admission_balance(connector, other).spendable(spot=True) == 2
    core = SimpleNamespace(connector_manager=SimpleNamespace(connectors={connector.name: connector}), strategy=None)
    report = capture_reporting(core, None)
    assert report['balance_conflict']
    await read_wallet(connector, 1400, cash(asset, 7, 1400), cash(other, 2, 1200))
    assert admission_balance(connector, asset).spendable(spot=connector.name == 'okx') == 7
    assert not capture_reporting(core, report)['balance_conflict']


@pytest.mark.asyncio
@pytest.mark.parametrize('arrival', ['before', 'during', 'after'])
@pytest.mark.parametrize('signed_is_newer', [True, False])
async def test_dated_currency_strictly_after_other_envelope_wins(connector, arrival, signed_is_newer):
    signed = dict(uTime='1200', details=[cash('USDT', 40, 1200 if signed_is_newer else '')])
    frame = dict(uTime='1100' if signed_is_newer else '1300',
                 details=[cash('USDT', 30, '' if signed_is_newer else 1300)])
    await interleave_wallet(connector, arrival, signed, frame)
    assert available_quote(connector) == (40 if signed_is_newer else 30)


@pytest.mark.asyncio
@pytest.mark.parametrize('arrival', ['before', 'during', 'after'])
@pytest.mark.parametrize('stamp', ['1200', None])
@pytest.mark.parametrize('partial', [{}, {'totalEq': None}, {'totalEq': ''}])
async def test_missing_equity_cannot_erase_or_refresh_dated_total(connector, arrival, stamp, partial, monkeypatch):
    clock = Mock(return_value=1000)
    monkeypatch.setattr(okx_account_observations, 'time', SimpleNamespace(time=clock))
    signed = dict(uTime='1200', totalEq='90', details=[cash('USDT', 90, 1200)])
    frame = dict(details=signed['details'], **partial)
    if stamp:
        frame['uTime'] = stamp
    await interleave_wallet(connector, arrival, signed, frame)
    clock.return_value = 1020
    await private_account_update(connector, frame)
    core = SimpleNamespace(connector_manager=SimpleNamespace(connectors={connector.name: connector}), strategy=None)
    row, = capture_reporting(core, None)['account_equities']
    assert row['total_equity_usd'] == '90'
    assert row['observed_at'] == 1000
    await private_account_update(connector, dict(uTime='1300', details=[]))
    assert not capture_reporting(core, None)['account_equities']


@pytest.mark.asyncio
async def test_bounded_private_frame_cannot_downgrade_an_earlier_fault(connector):
    await read_wallet(connector, 900, cash('USDT', 30, 900))

    async def read(**kwargs):
        await private_account_update(connector, dict(uTime='1000', details=[cash('USDT', 'NaN', 1000)]))
        await private_account_update(connector, dict(uTime='1100', details=[cash('USDT', 10, '')]))
        return dict(code='0', data=[dict(uTime='1200', details=[cash('USDT', 20, 1200)])])

    connector._api_get = connector._api_request = read
    await connector._update_balances()
    assert_quote_blocked(connector)
    await read_wallet(connector, 1300, cash('USDT', 20, 1200))
    assert available_quote(connector) == 20


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['okx', 'okx_perpetual'])
@pytest.mark.parametrize('other_first', [True, False])
@pytest.mark.parametrize('asset,other', [('USDT', 'BTC'), ('BTC', 'USDT')])
async def test_other_currency_tick_cannot_hide_undated_wallet_change(source, other_first, asset, other):
    markets = {adapter.name: adapter for adapter in linked_wallets()}
    for adapter in markets.values():
        await read_wallet(adapter, 1000, cash(asset, 90, 1000), cash(other, 2, 1000))
    changed = markets[source]
    frames = [dict(uTime='1200', details=[cash(asset, 0, '')]), dict(uTime='1300', details=[cash(other, 1, 1300)])]
    for frame in reversed(frames) if other_first else frames:
        await private_account_update(changed, frame)
    assert changed._poll_notifier.full_poll
    core = SimpleNamespace(connector_manager=SimpleNamespace(connectors=markets), strategy=None)
    assert capture_reporting(core, None)['balance_conflict']
    for adapter in markets.values():
        spot = adapter.name == 'okx'
        if spot or asset == 'USDT':
            with pytest.raises(ValueError, match='account_balance_unavailable'):
                entry_funds(adapter, 'BTC-USDT', spot=spot, connectors=markets)
        assert admission_balance(adapter, other, connectors=markets).spendable(spot=spot) == 1
    await read_wallet(changed, 1400, cash(asset, 0, 1400), cash(other, 1, 1300))
    assert not capture_reporting(core, None)['balance_conflict']
    for adapter in markets.values():
        assert admission_balance(adapter, asset, connectors=markets).spendable(spot=adapter.name == 'okx') == 0


def dashboard_equity(*adapters):
    from hummingbot.cli.admin_overview import _account_equity

    core = SimpleNamespace(connector_manager=SimpleNamespace(connectors={a.name: a for a in adapters}), strategy=None)
    now = time.time()
    view = reporting_view(dict(database_now=now, owner_uuid='owner', heartbeat_age_s=1,
                               status=dict(running=True, reporting=capture_reporting(core, None))))
    scope = SimpleNamespace(account_ids=['A'], environment='demo', site=adapters[0].okx_environment.site)
    return _account_equity(view, scope, now=now, reason=None)


@pytest.mark.asyncio
@pytest.mark.parametrize('arrival', ['before', 'during', 'after'])
@pytest.mark.parametrize('undated', ['90', '900'])
async def test_dated_equity_wins_without_refresh_from_clockless_total(connector, arrival, undated, monkeypatch):
    connector.account_uid = 'A'
    connector.trading_environment = 'demo'
    clock = Mock(return_value=1000)
    monkeypatch.setattr(okx_account_observations, 'time', SimpleNamespace(time=clock))
    frame = dict(totalEq=undated, details=[])
    await interleave_wallet(connector, arrival, dict(uTime='1200', totalEq='90', details=[]), frame)
    clock.return_value = 1020
    await private_account_update(connector, frame)
    row = connector.account_equity_observation
    assert (row['venue_ms'], row['total_equity_usd'], row['observed_at']) == (1200, 90, 1000)


@pytest.mark.asyncio
@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('partial', [{}, {'totalEq': ''}, {'totalEq': 'NaN'}])
async def test_equity_gap_suppresses_older_peer_until_verified(reverse, partial):
    current, peer = linked_wallets()
    if reverse:
        current, peer = peer, current
    await private_account_update(peer, dict(uTime='1100', totalEq='1000'))
    await private_account_update(current, dict(uTime='1200', totalEq='90'))
    assert dashboard_equity(current, peer)['value']['total_usd'] == 90
    await private_account_update(current, dict(uTime='1300', **partial))
    for late in (dict(uTime='1250', totalEq='1000'), dict(totalEq='900')):
        await private_account_update(peer, late)
        assert dashboard_equity(current, peer)['unavailable_reason'] == 'account_equity_unavailable'
    await private_account_update(peer, dict(uTime='1400', totalEq='60'))
    assert dashboard_equity(current, peer)['value']['total_usd'] == 60


@pytest.mark.asyncio
async def test_equity_gap_is_scoped_and_accepts_a_same_tick_total():
    current, peer = linked_wallets()
    await private_account_update(current, dict(uTime='1200', details=[]))
    await private_account_update(peer, dict(totalEq='900'))
    assert dashboard_equity(current, peer)['value'] is None
    await private_account_update(peer, dict(uTime='1200', totalEq='90'))
    assert dashboard_equity(current, peer)['value']['total_usd'] == 90
    current.account_uid = 'other'
    await private_account_update(current, dict(uTime='1300', details=[]))
    assert dashboard_equity(current, peer)['value']['total_usd'] == 90


@pytest.mark.asyncio
@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('first_signed', [False, True])
async def test_peer_equity_replay_cannot_refresh_a_stale_tick(reverse, first_signed, monkeypatch):
    first, peer = linked_wallets()[::(-1 if reverse else 1)]
    now = time.time()
    clock = Mock(return_value=now - 300)
    monkeypatch.setattr(okx_account_observations, 'time', SimpleNamespace(time=clock))
    frame = dict(uTime='1100', totalEq='90', details=[cash('USDT', 90, 1100)])
    if first_signed:
        first._api_get = first._api_request = AsyncMock(return_value=dict(code='0', data=[frame]))
        await first._update_balances()
    else:
        await private_account_update(first, frame)
    clock.return_value = now
    await private_account_update(peer, frame)
    assert dashboard_equity(first, peer)['unavailable_reason'] == 'account_equity_unavailable'
    peer._api_get = peer._api_request = AsyncMock(return_value=dict(code='0', data=[frame]))
    await peer._update_balances()
    assert dashboard_equity(first, peer)['observed_at'] == now
    assert dashboard_equity(first, peer)['value']['total_usd'] == 90


@pytest.mark.asyncio
@pytest.mark.parametrize('clockless', ['90', '900'])
async def test_clockless_peer_cannot_override_or_refresh_dated_equity(clockless, monkeypatch):
    current, peer = linked_wallets()
    now = time.time()
    clock = Mock(return_value=now - 10)
    monkeypatch.setattr(okx_account_observations, 'time', SimpleNamespace(time=clock))
    await private_account_update(current, dict(uTime='1200', totalEq='90'))
    clock.return_value = now
    await private_account_update(peer, dict(totalEq=clockless))
    observed = dashboard_equity(current, peer)
    assert observed['observed_at'] == now - 10
    assert observed['value']['total_usd'] == 90


@pytest.mark.asyncio
async def test_unrelated_currency_tick_does_not_prevent_signed_recheck(connector):
    await private_account_update(connector, dict(uTime='1100', details=[cash('USDT', 90, 1100)]))
    await read_wallet(connector, 1200, cash('USDT', 0, 1100))
    assert_quote_blocked(connector)
    await private_account_update(connector, dict(uTime='1400', details=[cash('BTC', 1, 1400)]))
    await read_wallet(connector, 1300, cash('USDT', 0, 1100))
    assert available_quote(connector) == 0
    assert admission_balance(connector, 'BTC').spendable(spot=True) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('split', [False, True], ids=['same', 'across'])
@pytest.mark.parametrize('private_name', ['okx', 'okx_perpetual'])
@pytest.mark.parametrize('arrival', ['before', 'during', 'after'])
@pytest.mark.parametrize('asset', ['BTC', 'USDT'])
@pytest.mark.parametrize('tick', [1100, 1200])
async def test_signed_interval_conflict_blocks_all_wallet_consumers(split, private_name, arrival, asset, tick):
    markets = {a.name: a for a in linked_wallets()}
    private = markets[private_name]
    signed = next(a for a in markets.values() if a is not private) if split else private
    other = 'USDT' if asset == 'BTC' else 'BTC'
    for adapter in markets.values():
        await read_wallet(adapter, 900, cash(asset, 0, 900), cash(other, 2, 900))
    frame = dict(uTime=str(tick), details=[cash(asset, 90, tick)])

    async def read(**kwargs):
        if arrival == 'during':
            await private_account_update(private, frame)
        return dict(code='0', data=[dict(uTime='1200', details=[cash(asset, 0, 1000), cash(other, 2, 900)])])

    if arrival == 'before':
        await private_account_update(private, frame)
    signed._api_get = signed._api_request = read
    await signed._update_balances()
    if arrival == 'after':
        await private_account_update(private, frame)

    core = SimpleNamespace(connector_manager=SimpleNamespace(connectors=markets), strategy=None)
    report = capture_reporting(core, None)
    assert report['balance_conflict']
    stale = {r['currency'] for r in report['accounts'][0]['balances'] if not r['present_in_latest_snapshot']}
    assert stale == {asset}
    if split:
        assert not any(a._poll_notifier.full_poll for a in markets.values())
    for adapter in markets.values():
        sample = admission_balance(adapter, asset, connectors=markets)
        if split:
            assert not sample.trusted
        with pytest.raises(ValueError, match='account_balance_unavailable'):
            sample.spendable(spot=adapter.name == 'okx')
        assert not sample.covers(.8)
        assert sample.frozen_collateral() is None
    with pytest.raises(ValueError, match='account_balance_unavailable'):
        inventory_cash(private, (asset, other), time.time(), connectors=markets)
    assert not BalanceVerifier.spot_covers_fill(
        markets['okx'], 'BTC-USDT', TradeType.BUY, .8, 1, time.time(), 60, connectors=markets)
    assert private._poll_notifier.full_poll and signed._poll_notifier.full_poll
    if split:
        await read_wallet(signed, 1250, cash(asset, 90, tick), cash(other, 2, 900))
        with pytest.raises(ValueError, match='account_balance_unavailable'):
            admission_balance(signed, asset, connectors=markets).shared()
    await private_account_update(private, dict(uTime='1300', details=[cash(asset, 50, 1300)]))
    assert not admission_balance(private, asset, connectors=markets).trusted
    for adapter in markets.values():
        await read_wallet(adapter, 1400, cash(asset, 7, 1400), cash(other, 2, 900))
    assert not capture_reporting(core, report)['balance_conflict']
    assert admission_balance(private, asset, connectors=markets).spendable(spot=private.name == 'okx') == 7


@pytest.mark.asyncio
@pytest.mark.parametrize('in_flight', [False, True], ids=['older-snapshot', 'started-before-dispute'])
async def test_shared_conflict_requires_fresh_signed_proof_on_both_adapters(in_flight):
    spot, swap = linked_wallets()
    markets = {a.name: a for a in (spot, swap)}
    row = cash('USDT', 90, 1100)
    await private_account_update(spot, dict(uTime='1100', details=[row]))
    await read_wallet(swap, 1200, cash('USDT', 0, 1000))

    def detect():
        with pytest.raises(ValueError, match='account_balance_unavailable'):
            available_quote(spot, connectors=markets)

    async def read(**kwargs):
        if in_flight:
            detect()
        return dict(code='0', data=[dict(uTime='1200' if in_flight else '1199', details=[row])])

    if not in_flight:
        detect()
    spot._api_get = read
    await spot._update_balances()
    await read_wallet(swap, 1300, row)
    detect()
    await read_wallet(spot, 1300, row)
    assert available_quote(spot, connectors=markets) == 90


@pytest.mark.asyncio
@pytest.mark.parametrize('tick,amount', [(990, 90), (1100, 10), (1200, 10), (1201, 90)])
async def test_shared_signed_interval_allows_agreement_and_ordered_changes(tick, amount):
    spot, swap = linked_wallets()
    markets = {a.name: a for a in (spot, swap)}
    await read_wallet(swap, 1200, cash('USDT', 10, 1000))
    await private_account_update(spot, dict(uTime=str(tick), details=[cash('USDT', amount, tick)]))
    assert available_quote(spot, connectors=markets) == (90 if tick > 1200 else 10)
    assert not spot._poll_notifier.full_poll and not swap._poll_notifier.full_poll


@pytest.mark.asyncio
@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('tick', [1000, 1001, 1100, 1200])
@pytest.mark.parametrize('retry', [False, True])
async def test_covered_private_replay_on_peer_cannot_renew_or_confirm_cash(reverse, tick, retry, monkeypatch):
    spot, swap = linked_wallets()
    signed, private = (spot, swap) if reverse else (swap, spot)
    markets = {a.name: a for a in (spot, swap)}
    now = time.time()
    clock = Mock(return_value=now - 10)
    monkeypatch.setattr(okx_account_observations, 'time', SimpleNamespace(time=clock))
    row = dict(cash('USDT', 10, 1000), frozenBal='2', ordFrozen='2')
    await read_wallet(signed, 1200, row)
    clock.return_value = now
    if retry:
        await read_wallet(signed, '', row)
    replay = dict(row, uTime=str(tick))
    await private_account_update(private, dict(uTime='1250', details=[replay]))
    sample = admission_balance(private, 'USDT', connectors=markets)
    assert not sample.covers(1, 1)
    assert not sample.covers(1.05)
    assert sample.covers(.95)
    for adapter in markets.values():
        balance = admission_balance(adapter, 'USDT', connectors=markets)
        assert balance.shared(now, 60).observed_at == now - 10
        with pytest.raises(ValueError, match='account_balance_unavailable'):
            balance.shared(now, 5)
        with pytest.raises(ValueError, match='account_balance_unavailable'):
            inventory_cash(adapter, ['USDT'], now, 5, connectors=markets)
    assert sample.frozen_collateral() is None
    core = SimpleNamespace(connector_manager=SimpleNamespace(connectors=markets), strategy=None)
    assert capture_reporting(core, None)['accounts'][0]['balances'][0]['observed_at'] == now - 10
    await read_wallet(private, 1300, replay)
    confirmed = admission_balance(private, 'USDT', connectors=markets)
    assert confirmed.covers(1, 1)
    assert confirmed.covers(1.05) is (tick > 1050)
    assert confirmed.shared(now, 5).observed_at == now


@pytest.mark.asyncio
@pytest.mark.parametrize('reverse', [False, True])
async def test_shared_private_duplicate_uses_first_receipt_until_signed_read(reverse, monkeypatch):
    first, second = linked_wallets()
    if reverse:
        first, second = second, first
    markets = {a.name: a for a in (first, second)}
    now = time.time()
    clock = Mock(return_value=now - 1000)
    monkeypatch.setattr(okx_account_observations, 'time', SimpleNamespace(time=clock))
    row = dict(cash('USDT', 10, 1000), frozenBal='2', ordFrozen='2')
    await private_account_update(first, dict(uTime='1000', details=[row]))
    clock.return_value = now
    await private_account_update(second, dict(uTime='1300', details=[row]))
    for adapter in markets.values():
        with pytest.raises(ValueError, match='account_balance_unavailable'):
            available_quote(adapter, connectors=markets)
        assert admission_balance(adapter, 'USDT', connectors=markets).frozen_collateral() is None
    await read_wallet(second, 1400, row)
    assert available_quote(second, connectors=markets) == 10
    assert admission_balance(second, 'USDT', connectors=markets).frozen_collateral() == (2, 1000)


@pytest.mark.asyncio
@pytest.mark.parametrize('arrival', ['before', 'during', 'after'])
@pytest.mark.parametrize('partial', [{}, {'totalEq': ''}, {'totalEq': 'NaN'}])
async def test_dated_equity_gap_always_suppresses_clockless_total(connector, arrival, partial):
    connector.account_uid = 'A'
    connector.trading_environment = 'demo'
    await interleave_wallet(connector, arrival, dict(uTime='1200', details=[], **partial), dict(totalEq='900'))
    assert dashboard_equity(connector)['unavailable_reason'] == 'account_equity_unavailable'
    await private_account_update(connector, dict(totalEq='900'))
    assert dashboard_equity(connector)['value'] is None
    await private_account_update(connector, dict(uTime='1200', totalEq='90'))
    assert dashboard_equity(connector)['value']['total_usd'] == 90


@pytest_asyncio.fixture
async def managed_wallets(monkeypatch):
    from hummingbot.core import connector_manager

    settings = Mock()
    settings.conn_init_parameters.return_value = {}
    manager = connector_manager.ConnectorManager(Mock())
    monkeypatch.setattr(connector_manager, 'RateOracle', Mock())
    monkeypatch.setattr(connector_manager.AllConnectorSettings, 'get_connector_settings',
                        lambda: {'okx': settings, 'okx_perpetual': settings})
    for adapter in linked_wallets():
        monkeypatch.setattr(connector_manager, 'get_connector_class', Mock(return_value=Mock(return_value=adapter)))
        manager.create_connector(adapter.name, [], api_keys={'api_key': 'test'})
    return manager


@pytest.mark.asyncio
@pytest.mark.parametrize('private_name', ['okx', 'okx_perpetual'])
@pytest.mark.parametrize('arrival', ['before', 'during', 'after'])
@pytest.mark.parametrize('observe', ['none', 'dashboard', 'admission'])
async def test_shared_dispute_survives_next_frame_without_intermediate_gate(managed_wallets, private_name, arrival, observe):
    markets = managed_wallets.connectors
    private = markets[private_name]
    signed = next(c for c in markets.values() if c is not private)
    for adapter in markets.values():
        await read_wallet(adapter, 900, cash('USDT', 10, 900), cash('BTC', 1, 900))
    frame = dict(uTime='1100', details=[cash('USDT', 90, 1100)])

    async def read(**kwargs):
        if arrival == 'during':
            await private_account_update(private, frame)
        return dict(code='0', data=[dict(uTime='1200', details=[cash('USDT', 0, 1000), cash('BTC', 1, 900)])])

    if arrival == 'before':
        await private_account_update(private, frame)
    signed._api_get = signed._api_request = read
    await signed._update_balances()
    if arrival == 'after':
        await private_account_update(private, frame)
    core = SimpleNamespace(connector_manager=managed_wallets, strategy=None)
    if observe == 'dashboard':
        assert capture_reporting(core, None)['balance_conflict']
    if observe == 'admission':
        with pytest.raises(ValueError, match='account_balance_unavailable'):
            available_quote(private, connectors=markets)
    await private_account_update(private, dict(uTime='1300', details=[cash('USDT', 80, 1300)]))
    assert all(c._poll_notifier.full_poll for c in markets.values())
    with admission_snapshot(dispatch=True):
        with pytest.raises(ValueError, match='account_balance_unavailable'):
            available_quote(private, connectors=markets)
        assert admission_balance(private, 'BTC', connectors=markets).shared().cash == 1
    assert capture_reporting(core, None)['balance_conflict']
    for adapter in markets.values():
        await read_wallet(adapter, 1400, cash('USDT', 80, 1300), cash('BTC', 1, 900))
    assert available_quote(private, connectors=markets) == 80


@pytest.mark.asyncio
@pytest.mark.parametrize('private_first', [True, False])
@pytest.mark.parametrize('tick,amount', [(1100, 40), (1100, 30), (1200, 40), (1300, 30)])
async def test_shared_currency_without_signed_tick_uses_account_bound(managed_wallets, private_first, tick, amount):
    markets = managed_wallets.connectors
    spot, swap = markets['okx'], markets['okx_perpetual']
    for adapter in markets.values():
        await read_wallet(adapter, 900, cash('USDT', 10, 900), cash('BTC', 2, 900))
    frame = dict(uTime=str(tick), details=[cash('USDT', amount, tick), cash('BTC', 1, 1100)])
    if private_first:
        await private_account_update(spot, frame)
    await read_wallet(swap, 1200, cash('USDT', 40, ''), cash('BTC', 1, 1100))
    if not private_first:
        await private_account_update(spot, frame)
    allowed = tick > 1200
    assert BalanceVerifier.spot_covers_fill(
        spot, 'BTC-USDT', TradeType.BUY, 1.05, 1, time.time(), 60, connectors=markets) is allowed
    report = capture_reporting(SimpleNamespace(connector_manager=managed_wallets, strategy=None), None)
    assert report['balance_conflict'] is not allowed
    if allowed:
        assert available_quote(spot, connectors=markets) == amount
        assert available_quote(swap, connectors=markets) == min(40, amount)
        assert not any(c._poll_notifier.full_poll for c in markets.values())
    else:
        assert all(c._poll_notifier.full_poll for c in markets.values())
        with pytest.raises(ValueError, match='account_balance_unavailable'):
            available_quote(spot, connectors=markets)


@pytest.mark.asyncio
@pytest.mark.parametrize('cash_free,margin_free', [(90, 0), (0, 30), (10, 90)])
async def test_undated_signed_margin_uses_peer_equity_and_never_extends_engine_limit(
        managed_wallets, cash_free, margin_free):
    markets = managed_wallets.connectors
    spot, swap = markets['okx'], markets['okx_perpetual']
    for adapter in markets.values():
        await read_wallet(adapter, 900, cash('USDT', 10, 900))
    await read_wallet(swap, 1200, cash('USDT', 40, ''))
    row = dict(cash('USDT', cash_free, 1300), eq='100', availEq=str(margin_free))
    await private_account_update(spot, dict(uTime='1300', details=[row]))
    assert available_quote(swap, connectors=markets) == min(40, margin_free)


@pytest.mark.asyncio
@pytest.mark.parametrize('arrival', ['before', 'during', 'after'])
@pytest.mark.parametrize('invalid', ['NaN', 'Infinity', 'bad'])
async def test_invalid_equity_does_not_erase_valid_total_at_same_tick(connector, arrival, invalid):
    connector.account_uid = 'A'
    connector.trading_environment = 'demo'
    await interleave_wallet(connector, arrival, dict(uTime='1200', totalEq='90', details=[]),
                            dict(uTime='1200', totalEq=invalid))
    assert dashboard_equity(connector)['value']['total_usd'] == 90
    await private_account_update(connector, dict(uTime='1201', totalEq=invalid))
    assert dashboard_equity(connector)['value'] is None


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['identity', 'position_mode'])
async def test_shared_dispute_checked_when_identity_arrives(managed_wallets, source):
    spot, swap = managed_wallets.connectors.values()
    swap.account_uid = None
    await read_wallet(swap, 1200, cash('USDT', 0, 1000))
    await private_account_update(spot, dict(uTime='1100', details=[cash('USDT', 90, 1100)]))
    assert not spot._poll_notifier.full_poll and not swap._poll_notifier.full_poll
    swap._api_get = AsyncMock(return_value=dict(code='0', data=[dict(uid='A', posMode='net_mode')]))
    if source == 'identity':
        await okx_account_observations.observe_account_identity(swap)
    else:
        await swap._fetch_account_position_mode()
    assert swap.account_uid == 'A'
    assert spot._poll_notifier.full_poll and swap._poll_notifier.full_poll


@pytest.mark.asyncio
@pytest.mark.parametrize('unrelated', ['uid', 'environment', 'site', 'removed'])
async def test_shared_wallet_observer_ignores_unrelated_adapters(managed_wallets, unrelated):
    spot, swap = managed_wallets.connectors.values()
    if unrelated == 'uid':
        spot.account_uid = 'B'
    elif unrelated == 'environment':
        spot.trading_environment = 'live'
    elif unrelated == 'site':
        spot.okx_environment = SimpleNamespace(site='my' if swap.okx_environment.site != 'my' else 'www')
    else:
        managed_wallets.remove_connector(spot.name)
    await read_wallet(swap, 1200, cash('USDT', 0, 1000))
    await private_account_update(spot, dict(uTime='1100', details=[cash('USDT', 90, 1100)]))
    assert not spot._poll_notifier.full_poll and not swap._poll_notifier.full_poll


@pytest.mark.asyncio
@pytest.mark.parametrize('rest_name', ['okx', 'okx_perpetual'])
@pytest.mark.parametrize('ws_name', ['okx', 'okx_perpetual'])
@pytest.mark.parametrize('arrival', ['before', 'during', 'after'])
@pytest.mark.parametrize('rest_tick,rest_amount', [(None, 0)] + [
    (tick, amount) for tick in ('', 1000, 1100, 1200) for amount in (0, 100)])
@pytest.mark.parametrize('ws_tick', ['', 950, 1000, 1100, 1200, 1300])
@pytest.mark.parametrize('ws_amount', [0, 100])
async def test_wallet_decision_matrix(managed_wallets, rest_name, ws_name, arrival, rest_tick, rest_amount, ws_tick, ws_amount):
    """A missing currency, an undated row and an explicit zero are distinct wallet evidence."""
    markets = managed_wallets.connectors
    if rest_name == ws_name:
        managed_wallets.remove_connector('okx' if rest_name == 'okx_perpetual' else 'okx_perpetual')
    signed, private = markets[rest_name], markets[ws_name]
    for adapter in markets.values():
        await read_wallet(adapter, 900, cash('USDT', 10, 900), cash('BTC', 1, 900))
    rows = [cash('BTC', 1, 1150)]
    if rest_tick is not None:
        rows.append(cash('USDT', rest_amount, rest_tick))
    frame = dict(uTime=str(ws_tick or 1100), details=[cash('USDT', ws_amount, ws_tick), cash('BTC', 1, 900)])

    async def read(**kwargs):
        if arrival == 'during':
            await private_account_update(private, frame)
        return dict(code='0', data=[dict(uTime='1200', details=rows)])

    if arrival == 'before':
        await private_account_update(private, frame)
    signed._api_get = signed._api_request = read
    await signed._update_balances()
    if arrival == 'after':
        await private_account_update(private, frame)

    # Decide from the payloads, independently of the verifier or the order of arrival.
    if ws_tick == 1300:
        expected = ws_amount
    elif rest_tick is None:
        expected = None if (not ws_tick or (ws_tick == 1200 and ws_amount)) else 0
    elif not ws_tick:
        expected = rest_amount if rest_tick == 1200 else None
    elif not rest_tick or (rest_tick <= ws_tick and rest_amount != ws_amount):
        expected = None
    else:
        expected = rest_amount

    polls = [a._poll_notifier.full_poll for a in markets.values()]
    report = capture_reporting(SimpleNamespace(connector_manager=managed_wallets, strategy=None), None)
    assert report['balance_conflict'] is (expected is None)
    assert polls == [a._poll_notifier.full_poll for a in markets.values()]
    if expected is None:
        assert any(polls)
        if ws_tick and ws_tick == (1200 if rest_tick is None else rest_tick):
            assert all(polls)
    else:
        balances = {row['currency']: row for row in report['accounts'][0]['balances']}
        if 'USDT' in balances:
            assert balances['USDT']['present_in_latest_snapshot']
            assert Decimal(balances['USDT']['cash_balance']) == expected
        else:
            assert rest_tick is None and expected == 0
    with admission_snapshot(dispatch=True):
        for adapter in markets.values():
            sample = admission_balance(adapter, 'USDT', connectors=markets)
            if expected is None:
                with pytest.raises(ValueError, match='account_balance_unavailable'):
                    available_quote(adapter, connectors=markets)
                with pytest.raises(ValueError, match='account_balance_unavailable'):
                    inventory_cash(adapter, ['USDT'], time.time(), connectors=markets)
                assert not sample.covers(.8)
                assert sample.frozen_collateral() is None
            else:
                assert sample.shared().amounts[0] == expected
                assert inventory_cash(adapter, ['USDT'], time.time(), connectors=markets)[0] == (expected,)
                assert available_quote(adapter, connectors=markets) <= expected
                if adapter is signed and not ws_tick and rest_tick == 1200:
                    assert available_quote(adapter, connectors=markets) == rest_amount


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['private', 'rest'])
@pytest.mark.parametrize('tick', [1000, 1001, 1199, 1200])
@pytest.mark.parametrize('agree', [False, True])
async def test_clockless_retry_preserves_interval_without_renewing_proof(connector, monkeypatch, source, tick, agree):
    now = time.time()
    clock = Mock(return_value=now - 10)
    monkeypatch.setattr(okx_account_observations, 'time', SimpleNamespace(time=clock))
    await read_wallet(connector, 1200, cash('USDT', 1, 1000))
    clock.return_value = now
    for _ in range(2):
        await read_wallet(connector, '', cash('USDT', 1, 1000))
    row = cash('USDT', 1 if agree else 90, tick)
    if source == 'private':
        await private_account_update(connector, dict(uTime='1300', details=[row]))
    else:
        await read_wallet(connector, '', row)
    sample = admission_balance(connector, 'USDT')
    assert connector.get_available_balance('USDT') == 1
    assert sample.observed_at == now - 10
    assert not sample.covers(1, 1)
    assert sample.trusted is agree
    if not agree:
        assert connector._poll_notifier.full_poll
        assert_quote_blocked(connector)
        await private_account_update(connector, dict(uTime='1300', details=[cash('USDT', 90, 1300)]))
        assert_quote_blocked(connector)
    await read_wallet(connector, 1400, cash('USDT', 90, 1300))
    assert available_quote(connector) == 90


@pytest.mark.asyncio
async def test_clockless_retry_cannot_refresh_newer_private_row(connector, monkeypatch):
    now = time.time()
    clock = Mock(return_value=now - 1000)
    monkeypatch.setattr(okx_account_observations, 'time', SimpleNamespace(time=clock))
    await read_wallet(connector, 1200, cash('USDT', 0, 1000))
    row = cash('USDT', 90, 1300)
    await private_account_update(connector, dict(uTime='1300', details=[row]))
    clock.return_value = now
    await read_wallet(connector, '', row)
    assert_quote_blocked(connector)
    await read_wallet(connector, 1400, row)
    assert available_quote(connector) == 90


@pytest.mark.asyncio
@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('tick', [1000, 1100, 1200])
async def test_clockless_retry_keeps_peer_replay_blocked(managed_wallets, reverse, tick):
    markets = managed_wallets.connectors
    signed, private = markets.values()
    if reverse:
        signed, private = private, signed
    await read_wallet(signed, 1200, cash('USDT', 0, 1000))
    await read_wallet(signed, '', cash('USDT', 0, 1000))
    row = cash('USDT', 90, tick)
    await private_account_update(private, dict(uTime='1300', details=[row]))
    for adapter in markets.values():
        assert not admission_balance(adapter, 'USDT', connectors=markets).trusted
        assert adapter._poll_notifier.full_poll
    assert capture_reporting(SimpleNamespace(connector_manager=managed_wallets, strategy=None), None)['balance_conflict']
    await read_wallet(signed, 1300, row)
    if tick == 1200:
        with pytest.raises(ValueError, match='wallet timestamp'):
            await read_wallet(private, 1199, row)
    else:
        await read_wallet(private, 1199, row)
    assert not admission_balance(signed, 'USDT', connectors=markets).trusted
    await read_wallet(private, 1300, row)
    assert available_quote(signed, connectors=markets) == 90


@pytest.mark.asyncio
async def test_generated_wallet_histories_cannot_fund_entry_from_old_evidence(connector):
    """Exhaust every three-step history following a signed zero, including repeated and reordered frames."""
    async def read(stamp, *rows):
        async def response():
            return dict(code='0', data=[dict(uTime=stamp, details=list(rows))])
        await okx_account_observations.refresh_account_balances(connector, response())

    events = ('retry', 'missing', 'older', 'equal', 'inside', 'boundary', 'agree',
              'rest-agree', 'rest-conflict', 'undated', 'missing-currency-time', 'read')
    for index, history in enumerate(product(events, repeat=3)):
        # Disjoint time ranges allow reusing the adapter without clearing its internal state.
        start = 1000 + index * 1000
        end = start + 200

        await read(end, cash('USDT', 0, start))
        assert available_quote(connector) == 0, history
        for event in history:
            if event == 'missing':
                await read('')
            elif event == 'missing-currency-time':
                await read(end, cash('USDT', 0, ''))
            elif event in ('rest-agree', 'rest-conflict'):
                await read('', cash('USDT', 0 if event == 'rest-agree' else 90, start + 100))
            elif event in ('retry', 'read'):
                await read(end if event == 'read' else '', cash('USDT', 0, start))
            else:
                tick = {'older': start - 1, 'equal': start, 'inside': start + 100,
                        'boundary': end, 'agree': end, 'undated': ''}[event]
                row = cash('USDT', 0 if event == 'agree' else 90, tick)
                okx_account_observations.apply_private_account_update(connector, dict(uTime=end, details=[row]))
            sample = admission_balance(connector, 'USDT')
            assert not sample.covers((start + 50) / 1000), (history, event)
            if sample.trusted:
                assert available_quote(connector) == 0, (history, event)
            else:
                assert_quote_blocked(connector)
        # The block must not outlive a new, unambiguous signed confirmation.
        await read(end + 2, cash('USDT', 90, end + 1))
        assert available_quote(connector) == 90, history


@pytest.mark.asyncio
@pytest.mark.parametrize('middle', ['rest', 'private'])
async def test_signed_floor_survives_undated_rows_and_retries(connector, middle):
    await read_wallet(connector, 1100, cash('USDT', 100, 1100))
    for stamp in (1200, 1250):
        if middle == 'rest':
            await read_wallet(connector, stamp, cash('USDT', 100, ''))
        else:
            await private_account_update(connector, dict(uTime=str(stamp), details=[cash('USDT', 100, '')]))
    assert not admission_balance(connector, 'USDT').covers(1)
    for stamp in (1300, 1350):
        await read_wallet(connector, stamp, cash('USDT', 0, 1000), cash('BTC', 3, stamp))
        assert connector._poll_notifier.full_poll
        assert admission_balance(connector, 'BTC').trusted
        assert not admission_balance(connector, 'USDT').trusted
        with pytest.raises(ValueError, match='account_balance_unavailable'):
            available_quote(connector)
    await read_wallet(connector, 1400, cash('USDT', 30, 1400))
    assert available_quote(connector) == 30


@pytest.mark.asyncio
@pytest.mark.parametrize('arrival', ['before', 'during', 'after'])
@pytest.mark.parametrize('amount', [0, 5])
async def test_omission_tie_cannot_release_spot_inventory_or_confirm_sell(arrival, amount):
    spot, _ = linked_wallets()
    await read_wallet(spot, 900, cash('BTC', 1, 900), cash('USDT', 100, 900))
    await interleave_wallet(spot, arrival, dict(uTime='1200', details=[cash('USDT', 100, 1200)]),
                            dict(uTime='1200', details=[cash('BTC', amount, 1200)]))
    assert spot._poll_notifier.full_poll is bool(amount)
    assert BalanceVerifier.spot_covers_fill(spot, 'BTC-USDT', TradeType.SELL, 1.1, 1, time.time(), 60) is (not amount)
    assert available_quote(spot) == 100
    if amount:
        with pytest.raises(ValueError, match='account_balance_unavailable'):
            admission_balance(spot, 'BTC').spot_inventory()
        await private_account_update(spot, dict(uTime='1250', details=[cash('BTC', 2, 1250)]))
        assert not admission_balance(spot, 'BTC').trusted
    await read_wallet(spot, 1300, cash('BTC', 2, 1250), cash('USDT', 100, 1200))
    assert admission_balance(spot, 'BTC').spot_inventory() == 2


@pytest.mark.asyncio
async def test_lagging_signed_peer_rechecks_only_if_still_ambiguous_at_admission(managed_wallets):
    markets = managed_wallets.connectors
    spot, swap = markets.values()
    await read_wallet(spot, 900, cash('USDT', 10, 900))
    await read_wallet(swap, 1200, cash('USDT', 40, ''))
    report = capture_reporting(SimpleNamespace(connector_manager=managed_wallets, strategy=None), None)
    assert report['balance_conflict']
    assert not any(c._poll_notifier.full_poll for c in markets.values())
    with pytest.raises(ValueError, match='account_balance_unavailable'):
        available_quote(swap, connectors=markets)
    assert all(c._poll_notifier.full_poll for c in markets.values())


@pytest.mark.asyncio
@pytest.mark.parametrize('tick', ['', 1100])
@pytest.mark.parametrize('reverse', [False, True])
async def test_unordered_signed_peers_request_both_reads_and_require_fresh_proof(managed_wallets, tick, reverse):
    markets = managed_wallets.connectors
    a, b = markets.values()
    if reverse:
        a, b = b, a
    await read_wallet(a, 1200, cash('USDT', 100, tick))
    await read_wallet(b, 1200, cash('USDT', 0, ''))
    assert all(adapter._poll_notifier.full_poll for adapter in markets.values())
    for adapter in markets.values():
        adapter._poll_notifier.clear()
        with pytest.raises(ValueError, match='account_balance_unavailable'):
            available_quote(adapter, connectors=markets)
        assert not adapter._poll_notifier.full_poll
    await read_wallet(a, 1300, cash('USDT', 50, 1300))
    with pytest.raises(ValueError, match='account_balance_unavailable'):
        available_quote(a, connectors=markets)
    await read_wallet(b, 1300, cash('USDT', 50, 1300))
    assert available_quote(a, connectors=markets) == 50


@pytest.mark.asyncio
@pytest.mark.parametrize('omission', [False, True])
async def test_shared_tie_requires_both_rechecks_through_disputed_read(managed_wallets, omission):
    markets = managed_wallets.connectors
    signed, private = markets.values()
    row = cash('USDT', 90, 1200 if omission else 1100)
    await private_account_update(private, dict(uTime='1200', details=[row]))
    rows = [cash('BTC', 1, 900)] if omission else [cash('USDT', 0, 1100)]
    await read_wallet(signed, 1200, *rows)
    assert all(adapter._poll_notifier.full_poll for adapter in markets.values())
    # A read from the other adapter covering only the currency tick cannot
    # settle a dispute that extended through the signed account timestamp.
    if not omission:
        await read_wallet(private, 1150, row)
    await read_wallet(signed, 1300, row)
    with pytest.raises(ValueError, match='account_balance_unavailable'):
        available_quote(signed, connectors=markets)
    await read_wallet(private, 1300, row)
    assert available_quote(signed, connectors=markets) == 90


@pytest.mark.asyncio
@pytest.mark.parametrize('private_name', ['okx', 'okx_perpetual'])
async def test_shared_signed_proof_only_restricts_local_budget_while_peer_is_active(managed_wallets, private_name):
    markets = managed_wallets.connectors
    private = markets[private_name]
    signed = next(c for c in markets.values() if c is not private)
    core = SimpleNamespace(connector_manager=managed_wallets, strategy=None)
    for adapter in markets.values():
        await read_wallet(adapter, 900, cash('USDT', 10, 900))
    await private_account_update(private, dict(uTime='1100', details=[cash('USDT', 40, '')]))
    await private_account_update(signed, dict(uTime='1200', details=[cash('USDT', 90, 1200)]))
    assert capture_reporting(core, None)['balance_conflict']
    with pytest.raises(ValueError, match='account_balance_unavailable'):
        available_quote(private, connectors=markets)
    await read_wallet(signed, 1300, cash('USDT', 90, 1200))
    assert not capture_reporting(core, None)['balance_conflict']
    assert available_quote(private, connectors=markets) == 40
    assert inventory_cash(private, ['USDT'], time.time(), connectors=markets)[0] == (90,)
    assert not admission_balance(private, 'USDT', connectors=markets).covers(1.1)
    managed_wallets.remove_connector(signed.name)
    assert capture_reporting(core, None)['balance_conflict']
    with pytest.raises(ValueError, match='account_balance_unavailable'):
        available_quote(private, connectors=markets)


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['currency', 'wallet'])
async def test_newer_peer_proof_cannot_override_an_independent_fault(managed_wallets, fault):
    markets = managed_wallets.connectors
    signed, private = markets.values()
    for adapter in markets.values():
        await read_wallet(adapter, 900, cash('USDT', 10, 900))
    bad_row = cash('USDT', 'NaN', 1000) if fault == 'currency' else {'ccy': ''}
    await private_account_update(private, dict(uTime='1000', details=[bad_row]))
    await private_account_update(private, dict(uTime='1100', details=[cash('USDT', 40, '')]))
    await read_wallet(signed, 1300, cash('USDT', 90, 1200))
    assert capture_reporting(SimpleNamespace(connector_manager=managed_wallets, strategy=None), None)['balance_conflict']
    for adapter in markets.values():
        with pytest.raises(ValueError, match='account_balance_unavailable'):
            available_quote(adapter, connectors=markets)


@pytest.mark.asyncio
async def test_wallet_replay_metadata_cannot_starve_signed_recheck(connector):
    await read_wallet(connector, 1200, cash('USDT', 10, 1100))
    conflict = dict(cash('USDT', 11, 1100), eqUsd='11.1')
    await private_account_update(connector, dict(uTime='1200', details=[conflict]))
    assert_quote_blocked(connector)
    connector._poll_notifier.clear()
    # USD conversion changes without a new native balance or account clock.
    replay = dict(conflict, eqUsd='11.2', cashBal='11.00')
    await interleave_wallet(connector, 'during', dict(uTime='1300', details=[cash('USDT', 12, 1300)]),
                            dict(uTime='1200', details=[replay]))
    assert not connector._poll_notifier.full_poll
    assert available_quote(connector) == 12


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['duplicate', 'amount', 'frame', 'intervening', 'equal_clock'])
async def test_only_exact_replay_after_later_signed_recheck_preserves_wallet_readiness(connector, change):
    await read_wallet(connector, 1200, cash('USDT', 10, 1100))
    disputed = dict(uTime='1200', details=[cash('USDT', 11, 1100)])
    await private_account_update(connector, disputed)
    assert_quote_blocked(connector)
    await read_wallet(connector, 1200 if change == 'equal_clock' else 1300, cash('USDT', 10, 1100))
    assert available_quote(connector) == 10
    if change == 'amount':
        disputed['details'] = [cash('USDT', 9, 1100)]
    if change == 'frame':
        disputed['uTime'] = '1300'
    if change == 'intervening':
        await read_wallet(connector, 1400, cash('USDT', 12, 1100))
    connector._poll_notifier.clear()
    before = connector.account_balance_observations['USDT']
    await private_account_update(connector, disputed)
    if change == 'duplicate':
        assert not connector._poll_notifier.full_poll
        assert available_quote(connector) == 10
        assert connector.account_balance_observations['USDT'] is before
    else:
        assert_quote_blocked(connector)


@pytest.mark.asyncio
@pytest.mark.parametrize('arrival', ['before', 'during', 'after'])
async def test_active_poll_rereads_disputed_wallet_before_order_status_finishes(connector, arrival):
    signed = dict(uTime='1200', details=[cash('USDT', 1, 1000)])
    frame = dict(uTime='1100', details=[cash('USDT', 90, 1100)])
    if arrival == 'before':
        await private_account_update(connector, frame)
    release = asyncio.Event()
    confirmed = asyncio.Event()
    calls = []

    async def balances(**kwargs):
        calls.append(kwargs['path_url'])
        if len(calls) == 1:
            if arrival == 'during':
                await private_account_update(connector, frame)
            if arrival == 'after':
                asyncio.get_running_loop().call_soon(apply_frame)
            return dict(code='0', data=[signed])
        confirmed.set()
        return dict(code='0', data=[dict(uTime='1300', details=[cash('USDT', 80, 1300)])])

    def apply_frame():
        okx_account_observations.apply_private_account_update(connector, frame)

    connector._api_get = balances
    connector._update_time_synchronizer = AsyncMock()
    connector._update_positions = connector._update_trade_history = AsyncMock()
    connector._update_order_status = release.wait
    connector._poll_notifier.set()
    task = asyncio.create_task(connector._status_polling_loop())
    try:
        await asyncio.wait_for(confirmed.wait(), 1)
        assert available_quote(connector) == 80
        assert len(calls) == 2
        assert not connector._poll_notifier.full_poll
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('frozen,split,match', [
    ('6.85841', 'balanced', False), ('6.85841001', 'above_cash', None),
    ('6.85840999', 'below_cash', False), ('5.85841', 'below_cash', True), ('', 'incomplete', None)])
async def test_spot_wallet_log_classifies_private_cash_without_amounts(caplog, frozen, split, match):
    from hummingbot.logger.service_logging import ServiceFormatter

    market = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    await read_wallet(market, 1300, dict(cash('USDT', 10, 1100), availBal='9'))
    detail = dict(cash('USDT', 10, 1100), availBal='3.14159', frozenBal=frozen)
    await private_account_update(market, dict(uTime='1400', details=[detail]))
    record, = [r for r in caplog.records if getattr(r, 'event', None) == 'okx_wallet_recheck']
    line = ServiceFormatter('json', {}).format(record)
    assert json.loads(line)['wallet_cash_split'] == split
    assert json.loads(line).get('wallet_cash_gap_match') is match
    assert '3.14159' not in line and '6.8584' not in line and '5.8584' not in line


@pytest.mark.asyncio
async def test_signed_dispute_log_distinguishes_private_clocks_and_balance_fields(connector, caplog):
    from hummingbot.logger.service_logging import ServiceFormatter

    await read_wallet(connector, 1300, cash('USDT', 10, 1100))
    detail = dict(cash('USDT', 10, 1100), availBal='3.14159')
    await private_account_update(connector, dict(uTime='1200', details=[detail]))
    record, = [r for r in caplog.records if getattr(r, 'event', None) == 'okx_wallet_recheck']
    line = ServiceFormatter('json', {}).format(record)
    logged = json.loads(line)
    assert logged['account_ms'] == 1300
    assert logged['wallet_frame_ms'] == 1200
    assert logged['wallet_row_ms'] == 1100
    assert logged['wallet_changed_fields'] == 'available_cash'
    assert '3.14159' not in line


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['recent', 'due', 'scheduled', 'clock_reset', 'cancel', 'cancel_no_ack', 'missing_ack'])
async def test_spot_wallet_dispute_after_full_poll_rechecks_cash_without_repeating_recent_sweep(monkeypatch, case):
    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    notifier = connector._poll_notifier
    now = [100.]
    monkeypatch.setattr('hummingbot.connector.okx_account_poll.monotonic', lambda: now[0])
    connector._time_synchronizer.add_time_offset_ms_sample(100)
    connector._update_order_status = AsyncMock()
    connector._api_get = AsyncMock(side_effect=[
        dict(code='0', data=[dict(uTime='1200', details=[cash('USDT', 10, 1100)])]),
        dict(code='0', data=[dict(uTime='1400', details=[cash('USDT', 9, 1400)])]),
    ])
    notifier.set()
    await connector._run_status_poll(notifier)
    if case == 'scheduled':
        notifier.set()
    if case == 'clock_reset':
        connector._time_synchronizer.clear_time_offset_ms_samples()
    if case in ('cancel', 'cancel_no_ack', 'missing_ack'):
        connector.in_flight_orders['urgent'] = SimpleNamespace(
            is_pending_create=case == 'missing_ack', is_pending_cancel_confirmation=case != 'missing_ack',
            exchange_order_id='1' if case == 'cancel' else None)
    now[0] += connector.SHORT_POLL_INTERVAL if case == 'due' else .1
    await private_account_update(connector, dict(uTime='1200', details=[cash('USDT', 11, 1100)]))
    assert_quote_blocked(connector)
    assert notifier.is_set()
    await connector._run_status_poll(notifier)
    assert available_quote(connector) == 9
    assert connector._api_get.await_count == 2
    assert connector._update_order_status.await_count == (1 if case == 'recent' else 2)


@pytest.mark.asyncio
async def test_signed_conflict_is_rechecked_while_unrelated_order_read_is_blocked(connector):
    await read_wallet(connector, 1200, cash('USDT', 10, 1100))
    notifier = connector._poll_notifier
    connector._active_poll_notifier = notifier
    slow_order = asyncio.Event()
    first, rechecked = asyncio.Event(), asyncio.Event()

    async def confirm():
        if not first.is_set():
            first.set()
        else:
            await read_wallet(connector, 1400, cash('USDT', 9, 1400))
            rechecked.set()

    poll = asyncio.create_task(notifier.read(confirm, slow_order.wait))
    try:
        await asyncio.wait_for(first.wait(), 2)
        await private_account_update(connector, dict(uTime='1200', details=[cash('USDT', 11, 1100)]))
        assert_quote_blocked(connector)
        await asyncio.wait_for(rechecked.wait(), 2)
        assert available_quote(connector) == 9
        assert not poll.done() and not notifier.full_poll
    finally:
        slow_order.set()
        await poll
        connector._active_poll_notifier = None


@pytest.mark.asyncio
@pytest.mark.parametrize('interruption', ['none', 'resolved', 'replaced'])
async def test_slow_signed_wallet_gets_one_coalesced_followup(connector, monkeypatch, interruption):
    original = [cash(asset, 10, 1000) for asset in ('BTC', 'USDT')]
    await read_wallet(connector, 1100, *original)
    notifier = connector._poll_notifier
    scheduled = []
    loop = asyncio.get_running_loop()

    def schedule(delay, callback, *args):
        assert 0 < delay < okx_account_observations.WALLET_RECHECK_WAIT_SECONDS
        handle = Mock()
        scheduled.append((handle, callback, args))
        return handle

    monkeypatch.setattr(loop, 'call_later', schedule)
    await private_account_update(connector, dict(uTime='1300', details=[dict(row, availBal='7') for row in original]))
    notifier.clear()
    connector._active_poll_notifier = notifier
    await notifier.read(lambda: read_wallet(connector, 1200, *original))
    connector._active_poll_notifier = None
    assert_quote_blocked(connector)
    assert not notifier.refresh.is_set()
    (handle, callback, args), = scheduled
    if interruption == 'resolved':
        await read_wallet(connector, 1400, *original)
    elif interruption == 'replaced':
        connector._poll_notifier = type(notifier)()
    if not handle.cancel.called:
        callback(*args)
    if interruption != 'none':
        assert not notifier.is_set() and not connector._poll_notifier.is_set()
        return
    assert notifier.is_set() and notifier.wallet_refresh and not notifier.full_poll
    assert_quote_blocked(connector)
    await notifier.read(lambda: read_wallet(connector, 1250, *original))
    assert len(scheduled) == 1 and not notifier.refresh.is_set()
    assert_quote_blocked(connector)
    await read_wallet(connector, 1400, *original)
    assert not connector.balance_faults


@pytest.mark.asyncio
async def test_wallet_recheck_resumes_serial_reader_without_a_tick(connector):
    rows = [cash(asset, 10, 1000) for asset in ('BTC', 'USDT')]
    await read_wallet(connector, 1100, *rows)
    responses = [dict(code='0', data=[dict(uTime=str(t), details=rows)]) for t in (1200, 1200, 1400)]
    connector._api_request = connector._api_get = AsyncMock(side_effect=responses)
    connector._update_trade_history = connector._update_order_status = AsyncMock()
    connector._update_time_synchronizer = connector._refresh_positions = AsyncMock()
    await private_account_update(connector, dict(uTime='1300', details=[dict(row, availBal='7') for row in rows]))
    assert_quote_blocked(connector)
    base, quote = okx_account_observations.pending_wallet_rechecks(connector, 'BTC-USDT')
    task = asyncio.create_task(connector._status_polling_loop())
    try:
        await asyncio.wait_for(asyncio.gather(base.wait(), quote.wait()), timeout=2)
        assert connector._api_get.await_count == 3
        assert all(admission_balance(connector, asset).trusted for asset in ('BTC', 'USDT'))
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['wallet', 'full_poll', 'fill_first', 'fill_after', 'during_read', 'stale'])
async def test_signed_read_covers_only_preexisting_wallet_wakeup(case):
    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    row = cash('USDT', 10, 1000)
    await read_wallet(connector, 1100, row)
    notifier = connector._active_poll_notifier = connector._poll_notifier
    notifier.clear()
    reads = []

    async def dispute():
        private = dict(row, availBal='7', availEq='7', frozenBal='2')
        await private_account_update(connector, dict(uTime='1200', details=[private]))
        assert notifier.wallet_refresh

    async def earlier_read():
        if case == 'fill_first':
            connector.request_fill_confirmation(1)
        if case != 'during_read':
            await dispute()
        if case == 'full_poll':
            notifier.set()
        if case == 'fill_after':
            connector.request_fill_confirmation(1)

    async def request(**kwargs):
        reads.append(1)
        assert len(reads) <= 2
        if case == 'during_read' and len(reads) == 1:
            await dispute()
        stamp = '1150' if case == 'stale' and len(reads) == 1 else '1400'
        return dict(code='0', data=[dict(uTime=stamp, details=[row])])

    connector._api_get = connector._api_request = request
    await notifier.read(connector._update_balances, earlier_read)
    assert not connector.balance_faults
    assert len(reads) == (1 if case in ('wallet', 'full_poll') else 2)
    assert notifier.full_poll == (case == 'full_poll')


@pytest.mark.asyncio
@pytest.mark.parametrize('asset', ['BTC', 'USDT'])
@pytest.mark.parametrize('case', ['match', 'fill_first', 'fill_after', 'tie', 'stale', 'amount', 'frozen',
                                  'currency', 'cash', 'prior_fault', 'older_frame', 'second_frame', 'full_poll',
                                  'missing_frozen', 'negative', 'excess_cash', 'excess_equity', 'perpetual', 'sibling_fault',
                                  'stable_gap', 'gap_opens', 'gap_returns_to_zero', 'sub_lot_excess'])
async def test_inflight_spot_read_confirms_only_a_matching_newer_freeze(asset, case):
    connector = (OkxPerpetualDerivative(trading_pairs=[], trading_required=False) if case == 'perpetual'
                 else OkxExchange('', '', '', trading_pairs=[], trading_required=False))
    row = cash(asset, 10, 1000)
    if case == 'stable_gap':
        row.update(availBal='9', availEq='9')
    await read_wallet(connector, 1100, row)
    if case == 'prior_fault':
        await private_account_update(connector, dict(uTime='1150', details=[dict(row, eq='bad')]))
    private = dict(row, availBal='7', availEq='7', frozenBal='3')
    if case in ('stable_gap', 'gap_opens'):
        private['frozenBal'] = '2'
    if case == 'sub_lot_excess':
        connector.trading_rules['BTC-USDT'] = TradingRule('BTC-USDT', min_base_amount_increment=Decimal('1e-8'))
        private['frozenBal'] = '3.000000000001'
    if case == 'cash':
        private['cashBal'] = '9'
    elif case == 'missing_frozen':
        del private['frozenBal']
    elif case == 'negative':
        private['frozenBal'] = '-1'
    elif case == 'excess_equity':
        private['availEq'] = '11'
    elif case == 'excess_cash':
        private['availBal'] = '11'
    signed = dict(private, availBal=private['availBal'] + '.00')
    if case == 'amount':
        signed['availEq'] = '8'
    elif case == 'frozen':
        signed['frozenBal'] = '4'
    elif case == 'currency':
        signed['uTime'] = '1201'
    account_ms = {'tie': 1200, 'stale': 1199}.get(case, 1300)
    notifier = connector._poll_notifier
    notifier.clear()
    connector._active_poll_notifier = notifier
    reads, confirmations = [], []

    async def request(**kwargs):
        reads.append(1)
        assert len(reads) <= 2
        if len(reads) == 1:
            if case == 'fill_first':
                connector.request_fill_confirmation(1)
            if case == 'gap_returns_to_zero':
                await private_account_update(connector, dict(uTime='1150', details=[dict(private, frozenBal='2')]))
            frame = dict(uTime='1090' if case == 'older_frame' else '1200', details=[private])
            await private_account_update(connector, frame)
            if case == 'full_poll':
                notifier.set()
            if case == 'sibling_fault':
                await private_account_update(connector, dict(uTime='1200', details=[dict(cash('ETH', 1, 1200), eq='bad')]))
                assert 'ETH' in connector.balance_faults
            if case == 'second_frame':
                await private_account_update(connector, dict(frame, uTime='1201'))
            if case == 'fill_after':
                connector.request_fill_confirmation(1)
            confirmations.extend(okx_account_observations.pending_wallet_rechecks(connector, 'BTC-USDT'))
            assert not admission_balance(connector, asset).trusted
            return dict(code='0', data=[dict(uTime=str(account_ms), details=[signed])])
        assert confirmations[0].is_set() is (case in ('fill_first', 'fill_after'))
        return dict(code='0', data=[dict(uTime='1400', details=[cash(asset, 8, 1400)])])

    connector._api_get = connector._api_request = request
    try:
        await notifier.read(connector._update_balances)
    finally:
        connector._active_poll_notifier = None
    reused = case in ('match', 'full_poll', 'second_frame')
    assert len(reads) == (1 if reused else 2)
    assert confirmations[0].is_set()
    assert connector.get_available_balance(asset) == (7 if reused else 8)
    assert admission_balance(connector, asset).trusted
    if reused:
        assert notifier.full_poll is (case == 'full_poll')
        assert connector.balance_snapshot.confirmed_times[asset] == 1000
        assert not notifier.wallet_refresh and not notifier.refresh.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('asset', ['BTC', 'USDT'])
@pytest.mark.parametrize('sequence', ['return', 'release-return', 'return-release'])
@pytest.mark.parametrize('arrival', ['before', 'during', 'after', 'across'])
async def test_unchanged_wallet_frame_fences_lagging_signed_cash(connector, asset, sequence, arrival):
    # Availability can change twice without the currency clock moving. The
    # latest frame agrees with the original read, not with the lagging one.
    free = cash(asset, 10, 1000)
    locked = dict(free, availBal='7', availEq='7', frozenBal='3', ordFrozen='3')
    other = 'BTC' if asset == 'USDT' else 'USDT'
    sibling = cash(other, 20, 1000)
    await read_wallet(connector, 1100, locked, sibling)
    frames = {'release': dict(uTime='1200', details=[free]), 'return': dict(uTime='1400', details=[locked])}
    events = sequence.split('-')

    async def apply(events):
        for name in events:
            await private_account_update(connector, frames[name])

    async def request(**kwargs):
        if arrival == 'during':
            await apply(events)
        elif arrival == 'across':
            await apply(events[1:])
        return dict(code='0', data=[dict(uTime='1300', details=[free, sibling])])

    if arrival == 'before':
        await apply(events)
    elif arrival == 'across':
        await apply(events[:1])
    connector._api_get = connector._api_request = request
    await connector._update_balances()
    if arrival == 'after':
        await apply(events)
    with pytest.raises(ValueError, match='account_balance_unavailable'):
        admission_balance(connector, asset).spendable(spot=connector.name == 'okx')
    assert admission_balance(connector, other).trusted
    confirmation, = okx_account_observations.pending_wallet_rechecks(connector, 'BTC-USDT')
    await read_wallet(connector, 1399, free, sibling)
    assert not confirmation.is_set()
    assert not admission_balance(connector, asset).trusted
    await read_wallet(connector, 1500, locked, sibling)
    assert confirmation.is_set()
    balance = admission_balance(connector, asset)
    assert balance.spendable(spot=connector.name == 'okx') == 7
    assert balance.venue_ms == 1000 and not balance.covers(1.4, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize('asset', ['BTC', 'USDT'])
@pytest.mark.parametrize('lagging', ['omission', 'same', 'undated', 'new_tick'])
async def test_unchanged_wallet_frame_survives_intermediate_reads(connector, asset, lagging):
    row = cash(asset, 7, 1000)
    await read_wallet(connector, 1100, row)
    old = connector.account_balance_observations[asset]
    await private_account_update(connector, dict(uTime='1400', details=[row]))
    assert connector.account_balance_observations[asset] is old
    assert not admission_balance(connector, asset).covers(1.4, 1)
    assert not connector.balance_faults
    if lagging == 'same':
        await read_wallet(connector, 1200, row)
        assert admission_balance(connector, asset).trusted
    rows = [] if lagging == 'omission' else [cash(asset, 10, 1250 if lagging == 'new_tick' else 1000)]
    await read_wallet(connector, '' if lagging == 'undated' else 1300, *rows)
    assert not admission_balance(connector, asset).trusted
    await read_wallet(connector, 1500, cash(asset, 8, 1500))
    assert admission_balance(connector, asset).spendable(spot=connector.name == 'okx') == 8


@pytest.mark.asyncio
@pytest.mark.parametrize('asset', ['BTC', 'USDT'])
@pytest.mark.parametrize('signed_ms', [1400, 1500])
async def test_return_to_original_freeze_during_recheck_requires_new_proof(connector, asset, signed_ms):
    free = cash(asset, 10, 1000)
    locked = dict(free, availBal='7', availEq='7', frozenBal='3', ordFrozen='3')
    await read_wallet(connector, 1100, locked)
    await private_account_update(connector, dict(uTime='1200', details=[free]))
    confirmation, = okx_account_observations.pending_wallet_rechecks(connector, 'BTC-USDT')
    connector._poll_notifier.clear()
    await interleave_wallet(connector, 'during', dict(uTime=str(signed_ms), details=[free]),
                            dict(uTime='1400', details=[locked]))
    assert not confirmation.is_set()
    assert not admission_balance(connector, asset).trusted
    assert connector._poll_notifier.is_set()
    await read_wallet(connector, 1600, locked)
    assert confirmation.is_set()
    assert admission_balance(connector, asset).spendable(spot=connector.name == 'okx') == 7


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['paired', 'staggered', 'reverse', 'changed', 'mismatch', 'missing', 'tie', 'invalid'])
async def test_inflight_spot_read_requires_complete_matching_freezes(case):
    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    initial = [cash('BTC', 10, 1000), cash('USDT', 100, 1000)]
    await read_wallet(connector, 1100, *initial)
    btc = dict(initial[0], availBal='9', availEq='9', frozenBal='1')
    quote = dict(initial[1], availBal='90', availEq='90', frozenBal='10')
    notifier = connector._poll_notifier
    notifier.clear()
    connector._active_poll_notifier = notifier
    reads, confirmations = [], []

    async def request(**kwargs):
        reads.append(1)
        assert len(reads) <= 2
        if len(reads) == 2:
            assert not any(event.is_set() for event in confirmations)
            # A currency returning after a signed omission needs a newer native timestamp.
            return dict(code='0', data=[dict(uTime='1400', details=[dict(row, uTime='1350') for row in initial])])
        rows = [btc, quote]
        if case == 'reverse':
            rows.reverse()
        if case == 'invalid':
            quote['frozenBal'] = '1000'
        if case in ('staggered', 'reverse', 'tie'):
            for stamp, row in zip(('1200', '1250'), rows):
                await private_account_update(connector, dict(uTime=stamp, details=[row]))
        else:
            await private_account_update(connector, dict(uTime='1200', details=rows))
        if case == 'changed':
            rows[0] = dict(btc, availBal='8', availEq='8', frozenBal='2')
            await private_account_update(connector, dict(uTime='1250', details=[rows[0]]))
        confirmations.extend(okx_account_observations.pending_wallet_rechecks(connector, 'BTC-USDT'))
        assert len(confirmations) == 2
        if case == 'mismatch':
            rows[1] = initial[1]
        if case == 'missing':
            rows.pop()
        return dict(code='0', data=[dict(uTime='1250' if case == 'tie' else '1300', details=rows[::-1])])

    connector._api_get = connector._api_request = request
    try:
        await notifier.read(connector._update_balances)
    finally:
        connector._active_poll_notifier = None
    reused = case in ('paired', 'staggered', 'reverse', 'changed')
    assert len(reads) == (1 if reused else 2)
    assert all(event.is_set() for event in confirmations)
    assert not connector.balance_faults
    assert connector.get_available_balance('USDT') == (90 if reused else 100)


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['wallet', 'fill', 'full', 'stale'])
async def test_wallet_poll_reuses_signed_read_before_poll_loop_runs(case):
    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    row = cash('USDT', 10, 1000)
    await read_wallet(connector, 1100, row)
    notifier = connector._poll_notifier
    notifier.last_full_started = time.monotonic()
    connector._time_synchronizer.add_time_offset_ms_sample(100)
    await private_account_update(connector, dict(uTime='1200', details=[dict(row, availBal='7', availEq='7')]))
    assert notifier.is_set() and notifier.wallet_refresh and not notifier.full_poll
    if case == 'fill':
        connector.request_fill_confirmation(1)
    elif case == 'full':
        notifier.set()
    await read_wallet(connector, 1150 if case == 'stale' else 1400, row)
    assert bool(connector.balance_faults) is (case == 'stale')
    assert notifier.is_set() is (case != 'wallet')
    assert notifier.refresh.is_set() is (case in ('fill', 'stale'))
    assert notifier.full_poll is (case == 'full')


@pytest.mark.asyncio
@pytest.mark.parametrize('history', [False, True])
@pytest.mark.parametrize('case', ['covered', 'stale', 'fill', 'new_dispute'])
async def test_spot_wallet_poll_queued_behind_signed_read_rechecks_wakeup(monkeypatch, case, history):
    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    row = cash('USDT', 10, 1000)
    await read_wallet(connector, 1100, row)
    notifier = connector._active_poll_notifier = connector._poll_notifier
    sweep_done, history_done = asyncio.Event(), asyncio.Event()
    if history:
        async def full_read(**kwargs):
            sweep_done.set()
            return dict(code='0', data=[dict(uTime='1150', details=[row])])

        connector._api_get = full_read
        connector._update_time_synchronizer = AsyncMock()
        connector._update_order_status = history_done.wait
        poll = asyncio.create_task(connector._status_polling_loop_fetch_updates())
        await asyncio.wait_for(sweep_done.wait(), 1)
    await private_account_update(connector, dict(uTime='1200', details=[dict(row, availBal='7', availEq='7')]))
    assert notifier.refresh.is_set() and notifier.wallet_refresh
    entered, queued, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []
    acquire = connector._balance_read_lock.acquire

    async def observe_queue():
        if connector._balance_read_lock.locked():
            queued.set()
        return await acquire()

    async def request(**kwargs):
        calls.append(True)
        if len(calls) == 1:
            entered.set()
            await release.wait()
        stamp = '1150' if case == 'stale' and len(calls) == 1 else '1400'
        return dict(code='0', data=[dict(uTime=stamp, details=[row])])

    connector._api_get = request
    monkeypatch.setattr(connector._balance_read_lock, 'acquire', observe_queue)
    independent = asyncio.create_task(connector._update_balances())
    if not history:
        poll = asyncio.create_task(connector._status_polling_loop_fetch_updates(confirmation_only=True))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.wait_for(queued.wait(), 1)
        assert not poll.done()
        if case == 'fill':
            connector.request_fill_confirmation(1)
        elif case == 'new_dispute':
            await private_account_update(connector, dict(uTime='1300', details=[dict(row, availBal='6', availEq='6')]))
    finally:
        release.set()
        history_done.set()
        await asyncio.wait_for(asyncio.gather(independent, poll), 2)
    assert len(calls) == (1 if case == 'covered' else 2)
    assert not connector.balance_faults and not notifier.refresh.is_set()
    assert not connector._fill_confirmation_pending


@pytest.mark.asyncio
@pytest.mark.parametrize('followup', ['wallet', 'fill', 'none'])
async def test_settled_wallet_wakeup_during_history_does_not_repeat_signed_read(monkeypatch, followup):
    poll = OkxExchange('', '', '', trading_pairs=[], trading_required=False)._poll_notifier
    waiting, history, confirmed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    wait = poll.refresh.wait
    calls = []

    async def observe_wait():
        waiting.set()
        await wait()

    async def confirm():
        calls.append(True)
        confirmed.set()

    monkeypatch.setattr(poll.refresh, 'wait', observe_wait)
    task = asyncio.create_task(poll.read(confirm, history.wait))
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        waiting.clear()
        confirmed.clear()
        poll.request_refresh(active=True, wallet=True)
        poll.consume_wallet_refresh()
        poll.settle_wallet_refresh(matched=True)
        if followup != 'none':
            poll.request_refresh(active=True, wallet=followup == 'wallet')
            await asyncio.wait_for(confirmed.wait(), 1)
        await asyncio.wait_for(waiting.wait(), 1)
        assert len(calls) == (1 if followup == 'none' else 2)
    finally:
        history.set()
        await asyncio.wait_for(task, 1)


@pytest.mark.asyncio
async def test_wallet_poll_reuses_pending_wake_without_hiding_the_next_fill():
    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    poll = connector._poll_notifier
    waiter = asyncio.create_task(poll.wait())
    try:
        await asyncio.sleep(0)
        poll.request_refresh(active=False, wallet=True)
        poll.consume_wallet_refresh()
        poll.settle_wallet_refresh(matched=False)
        await asyncio.sleep(0)
        assert not waiter.done()
        connector.request_fill_confirmation(1)
        assert await asyncio.wait_for(waiter, 1)
        assert poll.is_set() and poll.refresh.is_set()
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('local', [True, False])
async def test_wallet_poll_reuses_recent_sweep_only_for_local_dispute(local):
    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    poll = connector._poll_notifier
    connector._time_synchronizer.add_time_offset_ms_sample(100)
    poll.last_full_started = time.monotonic()
    okx_account_observations.request_wallet_recheck(connector, 'BTC', 1200, currency_ms=1100, local_dispute=local)
    assert poll.is_set()
    assert poll.wallet_refresh is local
    assert poll.full_poll is not local
    assert not admission_balance(connector, 'BTC').trusted


@pytest.mark.asyncio
async def test_wallet_poll_reuses_one_read_for_two_cash_movements(caplog):
    from hummingbot.logger.service_logging import ServiceFormatter

    caplog.set_level('INFO')
    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    base = cash('BTC', 10, 1000)
    quote = dict(cash('USDT', 10, 1000), availBal='6', availEq='6', frozenBal='4')
    await read_wallet(connector, 1100, base, quote)
    poll = connector._poll_notifier
    connector._time_synchronizer.add_time_offset_ms_sample(100)
    poll.last_full_started = time.monotonic()
    await private_account_update(connector, dict(uTime='1200', details=[
        dict(base, availBal='7', availEq='7', frozenBal='3'), cash('USDT', 10, 1000)]))
    logged = [json.loads(ServiceFormatter('json', {}).format(r)) for r in caplog.records
              if getattr(r, 'event', None) == 'okx_wallet_recheck']
    assert {r['asset']: r['wallet_cash_change'] for r in logged} == {'BTC': 'freeze', 'USDT': 'release'}
    assert sorted(r['wallet_refresh_action'] for r in logged) == ['coalesced', 'wallet']
    assert len(okx_account_observations.pending_wallet_rechecks(connector, 'BTC-USDT')) == 2
    connector._api_get = AsyncMock(return_value=dict(code='0', data=[dict(uTime='1300', details=[base, quote])]))
    await connector._run_status_poll(poll)
    connector._api_get.assert_awaited_once()
    assert not connector.balance_faults


@pytest.mark.asyncio
@pytest.mark.parametrize('case,change,level', [
    ('freeze', 'freeze', 'INFO'), ('release', 'release', 'INFO'),
    ('principal', 'principal_changed', 'WARNING'), ('residual', 'residual_changed', 'WARNING'),
    ('stale', 'freeze', 'WARNING'), ('expired_read', 'freeze', 'WARNING'), ('bad_equity', 'freeze', 'WARNING'),
    ('sub_lot', 'unverified', 'WARNING'), ('mark', 'equity_only', 'INFO')])
async def test_wallet_recheck_distinguishes_cash_movements_without_granting_credit(monkeypatch, caplog, case, change, level):
    from hummingbot.logger.service_logging import ServiceFormatter

    caplog.set_level('INFO')
    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    asset = 'BTC' if case == 'sub_lot' else 'USDT'
    connector.trading_rules['BTC-USDT'] = TradingRule('BTC-USDT', min_base_amount_increment=Decimal('1e-8'))
    before = dict(cash(asset, 10, 1000), availBal='9', availEq='9', frozenBal='1')
    row = dict(before, availBal='7', availEq='7', frozenBal='3')
    if case == 'release':
        before, row = row, before
    elif case == 'residual':
        before.update(frozenBal='0.6')
        row.update(frozenBal='2.5')
    elif case == 'principal':
        row.update(cashBal='11')
    elif case == 'bad_equity':
        row.update(availEq='11')
    elif case == 'sub_lot':
        row.update(frozenBal='3.000000000001')
    elif case == 'mark':
        row = dict(before, eq='10.125')
    await read_wallet(connector, 1100, before)
    if case == 'expired_read':
        expired = connector.balance_snapshot.read_started_ns + okx_account_observations.MAX_RETENTION_READ_AGE_NS
        monkeypatch.setattr(okx_account_observations, 'monotonic_ns', lambda: expired)
    await private_account_update(connector, dict(uTime='1090' if case == 'stale' else '1200', details=[row]))
    entry, = [r for r in caplog.records if getattr(r, 'event', None) == 'okx_wallet_recheck']
    assert entry.wallet_cash_change == change
    assert entry.levelname == level
    assert '10.125' not in ServiceFormatter('json', {}).format(entry)
    assert not admission_balance(connector, asset).trusted
    assert connector._poll_notifier.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('fill', [False, True])
async def test_buffered_wallet_wake_can_settle_without_swallowing_a_fill(fill):
    poll = OkxExchange('', '', '', trading_pairs=[], trading_required=False)._poll_notifier
    confirm = AsyncMock()

    def settle():
        poll.consume_wallet_refresh()
        poll.settle_wallet_refresh(matched=True)
        if fill:
            poll.request_refresh(active=True)

    poll.request_refresh(active=True, wallet=True)
    asyncio.get_running_loop().call_soon(settle)
    await poll.read(confirm)
    assert confirm.await_count == int(fill)
    assert not poll.refresh.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('first', ['BTC', 'USDT'])
@pytest.mark.parametrize('case', ['buffered', 'late', 'fill'])
async def test_spot_recheck_batches_buffered_sibling_before_signed_read(first, case):
    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    poll = connector._active_poll_notifier = connector._poll_notifier
    rows = {asset: cash(asset, 10, 1000) for asset in ('BTC', 'USDT')}
    await read_wallet(connector, 1100, *rows.values())
    sibling = 'BTC' if first == 'USDT' else 'USDT'
    starts = []

    def frame(asset):
        rows[asset] = dict(rows[asset], availBal='8', availEq='8', frozenBal='1.9')
        okx_account_observations.apply_private_account_update(connector, dict(uTime='1200', details=[rows[asset]]))
        assert not admission_balance(connector, asset).trusted

    async def request(**kwargs):
        starts.append(set(connector.balance_faults))
        assert len(starts) <= 2
        if len(starts) == 1:
            if case == 'late':
                frame(sibling)
            elif case == 'fill':
                connector.request_fill_confirmation(1)
            await asyncio.sleep(0)
        return dict(code='0', data=[dict(uTime='1300', details=list(rows.values()))])

    connector._api_get = request
    frame(first)
    if case != 'late':
        asyncio.get_running_loop().call_soon(frame, sibling)
    await poll.read(connector._update_balances)
    assert len(starts) == (1 if case == 'buffered' else 2)
    assert starts[0] == ({first} if case == 'late' else {'BTC', 'USDT'})
    assert not connector.balance_faults
    assert not poll.refresh.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('asset,peer', [('USDT', 'BTC'), ('BTC', 'USDT')])
@pytest.mark.parametrize('case', ['repeat', 'changed', 'rest_differs', 'tied', 'intervening', 'first_during_read',
                                  'fill', 'sibling', 'sub_lot_excess', 'peer_during_read', 'perpetual'])
async def test_signed_read_after_last_cash_change_can_cover_repeated_residual_frame(asset, peer, case):
    connector = (OkxPerpetualDerivative(trading_pairs=[], trading_required=False) if case == 'perpetual'
                 else OkxExchange('', '', '', trading_pairs=[], trading_required=False))
    before = dict(cash(asset, 10, 1000), availBal='9', availEq='9')
    sibling = cash(peer, 10, 1000)
    await read_wallet(connector, 1100, before, sibling)
    changed = dict(before, availBal='7', availEq='7', frozenBal='2.5')
    if case == 'sub_lot_excess':
        connector.trading_rules['BTC-USDT'] = TradingRule('BTC-USDT', min_base_amount_increment=Decimal('1e-8'))
        changed['frozenBal'] = '3.000000000001'
    other = dict(changed, availBal='6', availEq='6', frozenBal='3.5')
    notifier = connector._poll_notifier
    notifier.clear()
    connector._active_poll_notifier = notifier
    reads = []

    async def frame(stamp, row):
        await private_account_update(connector, dict(uTime=str(stamp), details=[row]))

    async def request(**kwargs):
        reads.append(1)
        assert len(reads) <= 2
        if len(reads) == 2:
            assert admission_balance(connector, asset).trusted is (case == 'fill')
            return dict(code='0', data=[dict(uTime='1500', details=[cash(asset, 8, 1400)])])
        if case in ('intervening', 'first_during_read'):
            await frame(1220, other if case == 'intervening' else changed)
        signed_peer = sibling
        if case == 'peer_during_read':
            # Only the other currency changed during I/O.
            signed_peer = dict(sibling, availBal='9', availEq='9', frozenBal='1')
            await frame(1250, signed_peer)
        else:
            await frame(1250, other if case == 'changed' else changed)
        if case == 'sibling':
            await frame(1260, dict(cash(peer, 1, 1200), eq='bad'))
        if case == 'fill':
            connector.request_fill_confirmation(1)
        assert not admission_balance(connector, asset).trusted
        signed = other if case in ('changed', 'rest_differs') else changed
        return dict(code='0', data=[dict(uTime='1250' if case == 'tied' else '1300', details=[signed, signed_peer])])

    connector._api_get = connector._api_request = request
    try:
        if case != 'first_during_read':
            await frame(1200, changed)
        await notifier.read(connector._update_balances)
    finally:
        connector._active_poll_notifier = None
    assert len(reads) == (1 if case in ('repeat', 'peer_during_read') else 2)
    assert admission_balance(connector, asset).trusted
    assert not connector.balance_faults
    if len(reads) == 1:
        assert connector.get_available_balance(asset) == 7
        assert not admission_balance(connector, asset).covers(1.2, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['allocation', 'cash_changed', 'stale_stream', 'scheduled', 'fill', 'overdue',
                                  'price_only', 'mark_with_available_equity', 'overstated', 'undated', 'urgent'])
async def test_spot_mark_recheck_uses_signed_wallet_without_extra_order_sweep(monkeypatch, case):
    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    poll = connector._poll_notifier
    now = 1000.
    connector._set_current_timestamp(now)
    connector._user_stream_tracker = SimpleNamespace(last_recv_time=now if case != 'stale_stream' else 1.)
    connector._time_synchronizer.add_time_offset_ms_sample(100)
    monkeypatch.setattr('hummingbot.connector.okx_account_poll.monotonic', lambda: now)
    monkeypatch.setattr('hummingbot.connector.okx_account_poll.time', lambda: now)
    row = dict(cash('USDT', 10, 1100), availBal='8', availEq='8', frozenBal='1')
    await read_wallet(connector, 1200, row)
    poll.last_full_started = now - (connector.LONG_POLL_INTERVAL if case == 'overdue' else 6.)
    newer = dict(row, eq='9.9', frozenBal='1.1')
    if case == 'cash_changed':
        newer['cashBal'] = '11'
    elif case == 'mark_with_available_equity':
        newer.update(availEq='8.1')
    elif case == 'allocation':
        newer.update(availBal='7', availEq='7')
    elif case == 'overstated':
        newer['frozenBal'] = '3'
    elif case == 'scheduled':
        poll.set()
    elif case == 'fill':
        connector.request_fill_confirmation(1)
    elif case == 'urgent':
        connector.in_flight_orders['urgent'] = SimpleNamespace(
            is_open=True, is_pending_create=False, is_pending_cancel_confirmation=True, client_order_id='urgent')
    await private_account_update(connector, dict(uTime='' if case == 'undated' else '1300', details=[newer]))
    assert_quote_blocked(connector)
    assert poll.is_set()
    wallet_only = case in ('price_only', 'mark_with_available_equity')
    assert poll.full_poll is not wallet_only
    if wallet_only:
        connector._update_order_status = AsyncMock()
        connector._api_get = AsyncMock(return_value=dict(code='0', data=[dict(uTime='1400', details=[newer])]))
        await connector._run_status_poll(poll)
        assert available_quote(connector) == 8
        assert connector._api_get.await_count == 1
        connector._update_order_status.assert_not_awaited()
        assert poll.last_full_started == now - 6
        # Further marks must neither force an early sweep nor starve the one due.
        due = poll.last_full_started + connector.LONG_POLL_INTERVAL
        for stamp, now, update in [(1500, due - 1, row), (1700, due, newer)]:
            connector._set_current_timestamp(now)
            connector._user_stream_tracker.last_recv_time = now
            await private_account_update(connector, dict(uTime=str(stamp), details=[update]))
            assert_quote_blocked(connector)
            assert poll.full_poll is (now == due)
            connector._api_get.return_value = dict(code='0', data=[dict(uTime=str(stamp + 100), details=[update])])
            await connector._run_status_poll(poll)
            assert available_quote(connector) == 8
        assert connector._api_get.await_count == 3
        connector._update_order_status.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'mark', 'second_mark', 'intervening_cash', 'intervening_equity', 'available_equity',
    'principal', 'frozen_only', 'tie', 'stale', 'different_signed', 'fill', 'peer_fault', 'perpetual'])
async def test_inflight_signed_read_corroborates_only_unchanged_spot_usdt_availability(case):
    connector = (OkxPerpetualDerivative(trading_pairs=[], trading_required=False) if case == 'perpetual'
                 else OkxExchange('', '', '', trading_pairs=[], trading_required=False))
    original = dict(cash('USDT', 100, 1000), availBal='80', availEq='79', frozenBal='10')
    await read_wallet(connector, 1100, original)
    update = dict(original, eq='99', frozenBal='11')
    if case == 'available_equity':
        update['availEq'] = '78'
    elif case == 'principal':
        update['cashBal'] = '101'
    elif case == 'frozen_only':
        update['eq'] = '100'
    poll = connector._active_poll_notifier = connector._poll_notifier
    reads = []
    confirmations = []

    async def request(**kwargs):
        reads.append(1)
        assert len(reads) <= 2
        if len(reads) == 2:
            assert not confirmations[0].is_set()
            return dict(code='0', data=[dict(uTime='1400', details=[update])])
        if case in ('intervening_cash', 'intervening_equity', 'second_mark'):
            prior = dict(original, eq='98', frozenBal='12')
            if case == 'intervening_cash':
                prior['availBal'] = '78'
            elif case == 'intervening_equity':
                prior['availEq'] = '80'
            await private_account_update(connector, dict(uTime='1150', details=[prior]))
        await private_account_update(connector, dict(uTime='1200', details=[update]))
        confirmations.extend(okx_account_observations.pending_wallet_rechecks(connector, 'BTC-USDT'))
        if case == 'fill':
            connector.request_fill_confirmation(1)
        if case == 'peer_fault':
            await private_account_update(connector, dict(uTime='1250', details=[dict(cash('BTC', 1, 1100), eq='bad')]))
        assert not admission_balance(connector, 'USDT').trusted
        stamp = {'tie': '1200', 'stale': '1199'}.get(case, '1300')
        signed = dict(update, frozenBal='12') if case == 'different_signed' else update
        return dict(code='0', data=[dict(uTime=stamp, details=[signed])])

    connector._api_get = connector._api_request = request
    try:
        await poll.read(connector._update_balances)
    finally:
        connector._active_poll_notifier = None
    assert len(reads) == (1 if case in ('mark', 'second_mark') else 2)
    assert confirmations[0].is_set() and not connector.balance_faults
    assert not admission_balance(connector, 'USDT').covers(1.2, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'mark', 'series', 'cash_roundtrip', 'equity_roundtrip', 'frozen_only', 'fill', 'different', 'tie', 'stale',
])
async def test_signed_recheck_after_cash_change_can_cover_usdt_marks_during_io(case):
    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    original = dict(cash('USDT', 100, 1000), availBal='80', availEq='79', frozenBal='10')
    await read_wallet(connector, 1100, original)
    debit = dict(original, availBal='70', availEq='69', frozenBal='20')
    await private_account_update(connector, dict(uTime='1200', details=[debit]))
    confirmation, = okx_account_observations.pending_wallet_rechecks(connector, 'BTC-USDT')
    poll = connector._active_poll_notifier = connector._poll_notifier
    reads = []
    final = dict(debit, eq='99', frozenBal='21')

    async def request(**kwargs):
        reads.append(1)
        assert len(reads) <= 2
        assert not confirmation.is_set()
        if len(reads) == 2:
            return dict(code='0', data=[dict(uTime='1400', details=[final])])
        if case in ('series', 'cash_roundtrip', 'equity_roundtrip', 'frozen_only'):
            prior = dict(debit, eq='98', frozenBal='22')
            if case == 'cash_roundtrip':
                prior['availBal'] = '68'
            elif case == 'equity_roundtrip':
                prior['availEq'] = '68'
            elif case == 'frozen_only':
                prior['eq'] = debit['eq']
            await private_account_update(connector, dict(uTime='1220', details=[prior]))
        await private_account_update(connector, dict(uTime='1250', details=[final]))
        if case == 'fill':
            connector.request_fill_confirmation(1)
        assert not admission_balance(connector, 'USDT').trusted
        stamp = {'tie': '1250', 'stale': '1249'}.get(case, '1300')
        return dict(code='0', data=[dict(uTime=stamp, details=[debit if case == 'different' else final])])

    connector._api_get = connector._api_request = request
    try:
        await poll.read(connector._update_balances)
    finally:
        connector._active_poll_notifier = None
    assert len(reads) == (1 if case in ('mark', 'series') else 2)
    assert confirmation.is_set() and not connector.balance_faults
    assert available_quote(connector) == 69
    assert not admission_balance(connector, 'USDT').covers(1.2, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize('asset', ['USDT', 'BTC'])
@pytest.mark.parametrize('case', ['echo', 'changed', 'roundtrip', 'tie', 'stale', 'different', 'prior_differs',
                                  'prior_frozen', 'prior_clock', 'fill', 'sibling', 'excess', 'valuation', 'valuation_fill', 'valuation_frozen', 'valuation_cash'])
async def test_wallet_recheck_after_second_debit_covers_only_a_verified_echo(monkeypatch, asset, case):
    """00592 timing pattern with synthetic amounts and a 300 ms retention deadline."""
    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    now = 1_000_000_000
    monkeypatch.setattr(okx_account_observations, 'monotonic_ns', lambda: now)
    original = cash(asset, 10, 1000)
    await read_wallet(connector, 1100, original)
    first = dict(original, availBal='9', availEq='9', frozenBal='0.5')
    final = dict(original, availBal='7', availEq='7', frozenBal='2.5')
    if case == 'excess':
        connector.trading_rules['BTC-USDT'] = TradingRule('BTC-USDT', min_base_amount_increment=Decimal('1e-8'))
        final['frozenBal'] = '3.000000000001'

    async def frame(ms, row):
        nonlocal now
        now = ms * 1_000_000
        await private_account_update(connector, dict(uTime=str(ms), details=[row]))

    poll = connector._active_poll_notifier = connector._poll_notifier
    await frame(1200, first)
    waiter, = okx_account_observations.pending_wallet_rechecks(connector, 'BTC-USDT')
    deadline = connector.balance_faults[asset].retention_deadline_ns
    reads = []

    async def request(**kwargs):
        nonlocal now
        reads.append(now)
        assert len(reads) <= 3 and not waiter.is_set()
        assert not admission_balance(connector, asset).trusted
        if len(reads) == 1:
            await frame(1288, final)
            prior = {'prior_differs': first, 'prior_frozen': dict(final, frozenBal='2'),
                     'prior_clock': dict(final, uTime='1150')}.get(case, final)
            now = 1_310_000_000
            return dict(code='0', data=[dict(uTime='1300', details=[prior])])
        if len(reads) == 2:
            if case == 'roundtrip':
                await frame(1350, first)
            if case.startswith('valuation'):
                if case == 'valuation_cash':
                    await frame(1350, first)
                latest = dict(final, eq='9.99')
                if case == 'valuation_frozen':
                    latest['frozenBal'] = '2'
                await frame(1397, latest)
            else:
                latest = final
                await frame(1397, first if case == 'changed' else final)
            if case in ('fill', 'valuation_fill'):
                connector.request_fill_confirmation(1)
            elif case == 'sibling':
                other = 'BTC' if asset == 'USDT' else 'USDT'
                await frame(1400, dict(cash(other, 1, 1370), eq='bad'))
            if case == 'echo':
                assert connector.balance_faults[asset].retention_deadline_ns == deadline
            now = 1_420_000_000
            stamp = {'tie': '1397', 'stale': '1396'}.get(case, '1410')
            row = first if case in ('different', 'changed') else latest
            return dict(code='0', data=[dict(uTime=stamp, details=[row])])
        now = 1_530_000_000
        return dict(code='0', data=[dict(uTime='1520', details=[cash(asset, 7, 1510)])])

    connector._api_get = request
    now += 1_000_000
    try:
        await poll.read(connector._update_balances)
        if case == 'prior_clock':
            # A regressed currency requires a full poll, not a wallet-only retry.
            assert poll.full_poll and not waiter.is_set() and len(reads) == 2
            now += 1_000_000
            await connector._update_balances()
    finally:
        connector._active_poll_notifier = None
    assert waiter.is_set() and not connector.balance_faults
    verified = case == 'echo' or (asset == 'USDT' and case == 'valuation')
    assert len(reads) == (2 if verified else 3)
    assert connector._wallet_read_metrics.fields(now)['wallet_retry_matches_total'] == int(verified)
    if verified:
        assert now < deadline
        assert not admission_balance(connector, asset).covers(1.2, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize('last_frame', ['mark', 'cash', 'roundtrip', 'reading_fill'])
async def test_three_usdt_frames_before_retention_deadline(monkeypatch, last_frame):
    """Replay 00608 frame/receipt offsets with synthetic amounts. Logs contain no balances."""
    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    now = 1_000_000_000
    monkeypatch.setattr(okx_account_observations, 'monotonic_ns', lambda: now)
    original = cash('USDT', 10, 1000)
    await read_wallet(connector, 1100, original)
    first = dict(original, availBal='9', availEq='9', frozenBal='0.5')
    second = dict(original, availBal='7', availEq='7', frozenBal='2.5')
    last = first if last_frame == 'cash' else dict(second, eq='9.99')

    async def frame(offset, stamp, row):
        nonlocal now
        now = (1200 + offset) * 1_000_000
        await private_account_update(connector, dict(uTime=str(stamp), details=[row]))

    poll = connector._active_poll_notifier = connector._poll_notifier
    await frame(0, 1200, first)
    deadline = connector.balance_faults['USDT'].retention_deadline_ns
    reads = []

    async def request(**kwargs):
        nonlocal now
        reads.append(now)
        assert not admission_balance(connector, 'USDT').trusted
        if len(reads) == 1:
            await frame(81, 1306, second)
            if last_frame == 'reading_fill':
                connector.request_fill_confirmation(now)
            now = 1_305_000_000
            return dict(code='0', data=[dict(uTime='1320', details=[second])])
        if len(reads) == 2:
            if last_frame == 'roundtrip':
                await frame(140, 1360, first)
            await frame(176, 1401, last)
            if last_frame == 'reading_fill':
                assert connector._reading_fill_checks and not connector._fill_confirmation_pending
            assert connector.balance_faults['USDT'].retention_deadline_ns == deadline
            now = 1_400_000_000
            return dict(code='0', data=[dict(uTime='1420', details=[last])])
        assert len(reads) == 3
        now = 1_530_000_000
        return dict(code='0', data=[dict(uTime='1530', details=[cash('USDT', 7, 1510)])])

    connector._api_get = request
    now += 6_000_000
    try:
        await poll.read(connector._update_balances)
    finally:
        connector._active_poll_notifier = None
    assert len(reads) == (2 if last_frame == 'mark' else 3)
    assert (now < deadline) == (last_frame == 'mark')
    assert not connector.balance_faults


@pytest.mark.asyncio
async def test_spot_wallet_counters_measure_overlapping_faults_once(monkeypatch, caplog):
    from hummingbot.logger.service_logging import ServiceFormatter

    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    base = cash('BTC', 10, 1000)
    quote = dict(cash('USDT', 100, 1000), availBal='80', availEq='79', frozenBal='10')
    changed = dict(base, availEq='8', availBal='8', frozenBal='1')
    marked = dict(quote, eq='98.73149', frozenBal='11')
    now = 1_000_000_000
    monkeypatch.setattr(okx_account_observations, 'monotonic_ns', lambda: now)
    await read_wallet(connector, 1100, base, quote)
    now += 10_000_000
    await private_account_update(connector, dict(uTime='1200', details=[changed]))
    now += 10_000_000

    async def signed(**kwargs):
        nonlocal now
        now += 10_000_000
        await private_account_update(connector, dict(uTime='1250', details=[marked]))
        now += 50_000_000
        return dict(code='0', data=[dict(uTime='1300', details=[changed, marked])])

    connector._api_get = signed
    await connector._update_balances()
    assert not connector.balance_faults
    now += 1_000_000_000
    await private_account_update(connector, dict(uTime='1500', details=[quote]))
    lines = [ServiceFormatter('json', {}).format(r) for r in caplog.records if getattr(r, 'event', '') == 'okx_wallet_recheck']
    assert '98.73149' not in ''.join(lines)
    first, during, after = map(json.loads, lines)
    assert first['wallet_available_change'] == 'available_cash'
    assert during['wallet_available_change'] == 'equity'
    assert during['wallet_read_in_flight'] and not after['wallet_read_in_flight']
    assert during['wallet_fault_ms_total'] == 20
    assert after['wallet_fault_ms_total'] == 70
    assert after['wallet_reads_total'] == 2
    assert after['wallet_fault_reads_total'] == 1
    assert after['wallet_inflight_matches_total'] == 1
    assert after['wallet_retry_matches_total'] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'up', 'down', 'fixed_hold_up', 'fixed_hold_down', 'cash', 'available', 'margin', 'frozen_only',
    'rounding', 'signed_gap', 'negative_hold', 'over_cash', 'hold_over_cash',
    'tied', 'older', 'fill', 'expired', 'shared', 'unbound', 'unverified_peer', 'future', 'missing',
])
async def test_spot_valuation_requires_exact_evidence_before_reusing_signed_cash(monkeypatch, caplog, case):
    from hummingbot.core import order_submission_guard
    from hummingbot.logger.service_logging import ServiceFormatter

    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    markets = {'okx': connector}
    if case == 'shared':
        markets['okx_perpetual'] = object()
    monkeypatch.setattr(order_submission_guard, '_guard', None if case == 'unbound' else SimpleNamespace(connectors=markets))
    original = dict(cash('USDT', 100, 1000), availBal='80', availEq='79', eq='89', frozenBal='10')
    if case in ('signed_gap', 'fixed_hold_up', 'fixed_hold_down', 'hold_over_cash'):
        original.update(eq='89.5')
    elif case == 'negative_hold':
        original.update(eq='88.5')
    await read_wallet(connector, 1100, original)
    snapshot = connector.balance_snapshot
    signed = connector.account_balance_observations['USDT']
    changed = dict(original, eq='90', frozenBal='11')
    if case == 'down':
        changed.update(eq='88', frozenBal='9')
    elif case == 'fixed_hold_up':
        changed.update(eq='90.5')
    elif case == 'fixed_hold_down':
        changed.update(eq='88.5', frozenBal='9')
    elif case == 'negative_hold':
        changed.update(eq='89.5')
    elif case == 'cash':
        changed.update(cashBal='101')
    elif case == 'available':
        changed.update(availBal='79')
    elif case == 'margin':
        changed.update(availEq='78', frozenBal='12')
    elif case == 'frozen_only':
        changed.update(eq='89')
    elif case == 'rounding':
        changed.update(eq='90.00000000000000000000000000001')
    elif case == 'over_cash':
        changed.update(eq='100', frozenBal='21')
    elif case == 'hold_over_cash':
        changed.update(eq='99.5', frozenBal='20')
    elif case == 'missing':
        changed.pop('frozenBal')
    elif case == 'expired':
        monkeypatch.setattr(okx_account_observations, 'monotonic_ns',
                            lambda: snapshot.read_started_ns + okx_account_observations.MAX_RETENTION_READ_AGE_NS)
    elif case == 'fill':
        connector.request_fill_confirmation(1)
    elif case == 'unverified_peer':
        okx_account_observations.request_wallet_recheck(connector, 'BTC', 1100)
    stamp = {'tied': '1100', 'older': '1099', 'future': '2101'}.get(case, '1200')
    await private_account_update(connector, dict(uTime=stamp, details=[changed]))
    assert connector.balance_snapshot is snapshot
    assert connector.account_balance_observations['USDT'] is signed
    assert connector.frozen_quote_observation is None
    if case not in ('up', 'down', 'fixed_hold_up', 'fixed_hold_down'):
        assert 'USDT' in connector.balance_faults
        assert connector._poll_notifier.is_set()
        expected = {'signed_gap': 'hold_changed', 'negative_hold': 'hold_negative',
                    'rounding': 'inexact', 'over_cash': 'cash_exceeded', 'hold_over_cash': 'cash_exceeded',
                    'expired': 'read_expired',
                    'shared': 'market_scope', 'fill': 'fill_pending', 'unverified_peer': 'wallet_disputed',
                    'tied': 'frame_time', 'older': 'frame_time', 'future': 'frame_time'}
        if case in expected:
            record = next(r for r in caplog.records if getattr(r, 'asset', '') == 'USDT')
            logged = json.loads(ServiceFormatter('json', {}).format(record))
            assert logged['wallet_mark_recheck_reason'] == expected[case]
        return
    assert not connector.balance_faults and not connector._poll_notifier.is_set()
    assert available_quote(connector) == 79
    assert not admission_balance(connector, 'USDT').covers(1.2, 1)
    assert connector._wallet_frame_ms['USDT'] == 1200
    assert connector._wallet_read_metrics.cash_preserving_marks == 1
    # A later liquidity change must still fence cash until the signed read.
    debit = dict(changed, availBal='75')
    await private_account_update(connector, dict(uTime='1300', details=[debit]))
    assert_quote_blocked(connector)
    record = next(r for r in caplog.records if getattr(r, 'asset', '') == 'USDT')
    logged = json.loads(ServiceFormatter('json', {}).format(record))
    assert logged['wallet_fixed_hold_marks_total'] == int(case.startswith('fixed_hold'))
    await read_wallet(connector, 1400, debit)
    assert available_quote(connector) == 75


@pytest.mark.asyncio
@pytest.mark.parametrize('hold', [Decimal(0), Decimal('.5')])
async def test_spot_valuation_does_not_authorize_a_lagging_signed_debit_or_clear_an_existing_fault(monkeypatch, caplog, hold):
    from hummingbot.core import order_submission_guard
    from hummingbot.logger.service_logging import ServiceFormatter

    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    monkeypatch.setattr(order_submission_guard, '_guard', SimpleNamespace(connectors={'okx': connector}))
    row = dict(cash('USDT', 100, 1000), availBal='80', availEq='79', eq=str(89 + hold), frozenBal='10')
    await read_wallet(connector, 1100, row)
    marked = dict(row, eq=str(88 + hold), frozenBal='9')
    await private_account_update(connector, dict(uTime='1200', details=[marked]))
    await private_account_update(connector, dict(uTime='1250', details=[dict(row, eq=str(87 + hold), frozenBal='8')]))
    assert available_quote(connector) == 79 and connector._wallet_frame_ms['USDT'] == 1250
    # A reply predating the latest frame must not replace the signed cash.
    await read_wallet(connector, 1220, dict(row, availBal='75'))
    assert_quote_blocked(connector)
    await private_account_update(connector, dict(uTime='1300', details=[marked]))
    assert_quote_blocked(connector)
    await read_wallet(connector, 1400, marked)
    assert available_quote(connector) == 79
    records = [r for r in caplog.records if getattr(r, 'event', '') == 'okx_wallet_recheck']
    assert json.loads(ServiceFormatter('json', {}).format(records[-1]))['wallet_cash_preserving_marks_total'] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['recent', 'scheduled_first', 'scheduled_after', 'overdue', 'clock_reset', 'fill', 'stale_ws'])
async def test_spot_wallet_recheck_polls_urgent_orders_without_repeating_healthy_peers(monkeypatch, case):
    from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState

    connector = OkxExchange('', '', '', trading_pairs=['BTC-USDT'], trading_required=False)
    notifier = connector._poll_notifier
    now = 1000.
    monkeypatch.setattr('hummingbot.connector.okx_account_poll.monotonic', lambda: now)
    monkeypatch.setattr('hummingbot.connector.okx_account_poll.time', lambda: now + .252)
    connector._set_current_timestamp(now)
    connector._user_stream_tracker = SimpleNamespace(last_recv_time=now + .250)
    connector._time_synchronizer.add_time_offset_ms_sample(100)
    await read_wallet(connector, 1200, cash('USDT', 10, 1100))
    notifier.last_full_started = now - .5
    states = dict(peer=OrderState.OPEN, cancel=OrderState.PENDING_CANCEL, create=OrderState.PENDING_CREATE,
                  missing=OrderState.OPEN, terminal=OrderState.OPEN, partial=OrderState.PARTIALLY_FILLED,
                  execution=OrderState.OPEN, restored=OrderState.OPEN, recovery=OrderState.OPEN)
    for key, state in states.items():
        order = InFlightOrder(key, 'BTC-USDT', OrderType.LIMIT, TradeType.BUY, Decimal(1), now - 10, Decimal(2),
                              exchange_order_id=None if key == 'create' else 'venue-' + key, initial_state=state)
        connector._order_tracker.start_tracking_order(order)
    connector.in_flight_orders['terminal']._terminal_proof_pending = True
    connector.in_flight_orders['execution'].executed_amount_base = Decimal('0.5')  # trade before status
    connector.in_flight_orders['restored']._restored_fill_receipts_pending = True
    connector.in_flight_orders['recovery']._managed_recovery_order = True
    connector._order_tracker._order_not_found_records['missing'] = 1
    if case == 'scheduled_first':
        notifier.set()
    row = dict(cash('USDT', 10, 1100), availBal='8', availEq='8', frozenBal='2')
    await private_account_update(connector, dict(uTime='1300', details=[row]))
    assert_quote_blocked(connector)
    if case == 'scheduled_after':
        notifier.set()
    elif case == 'overdue':
        now += connector.SHORT_POLL_INTERVAL
    elif case == 'clock_reset':
        connector._time_synchronizer.clear_time_offset_ms_samples()
    elif case == 'fill':
        connector.request_fill_confirmation(1)
    elif case == 'stale_ws':
        connector._user_stream_tracker.last_recv_time = 1.
    connector._api_get = AsyncMock(return_value=dict(code='0', data=[dict(uTime='1400', details=[cash('USDT', 8, 1400)])]))
    connector._poll_order_fills = AsyncMock()
    connector._request_order_status = AsyncMock()
    connector._order_tracker.process_order_update = Mock()
    assert notifier.is_set()
    await connector._run_status_poll(notifier)
    assert available_quote(connector) == 8
    connector._api_get.assert_awaited_once()
    expected = sorted(set(states) - ({'peer'} if case == 'recent' else set()))
    assert sorted(call.args[0].client_order_id for call in connector._poll_order_fills.await_args_list) == expected
    assert sorted(call.kwargs['tracked_order'].client_order_id for call in connector._request_order_status.await_args_list) == expected
    assert notifier.last_full_started == (now - .5 if case == 'recent' else now)
    counters = connector._wallet_read_metrics.fields(time.monotonic_ns())
    assert counters['wallet_urgent_polls_total'] == counters['wallet_open_peers_skipped_total'] == int(case == 'recent')
    # A partial refresh must not suppress the next normal sweep.
    notifier.set()
    connector._poll_order_fills.reset_mock()
    await connector._run_status_poll(notifier)
    assert connector._poll_order_fills.await_count == len(states)
    assert notifier.last_full_started == now


@pytest.mark.asyncio
@pytest.mark.parametrize('pending', [
    'cancel', 'sent', 'quarantine', 'missing', 'fill', 'terminal', 'conflict', 'none', 'lost', 'replaced',
])
async def test_urgent_wallet_poll_distinguishes_recovery_eligibility_from_pending_proof(monkeypatch, pending):
    from hummingbot.core import order_submission_guard as guard
    from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
    from hummingbot.core.okx_fill_proof import order_evidence
    from hummingbot.model.runtime_journal import mark_prepared_order

    connector = OkxExchange('', '', '', trading_pairs=['BTC-USDT'], trading_required=False)
    recovery = SimpleNamespace(quarantined={'0': {}} if pending == 'quarantine' else {})
    owner = SimpleNamespace(connectors={'okx': connector if pending != 'replaced' else object()},
                            sent_intents={'0'} if pending == 'sent' else set(),
                            automatic_recovery=recovery, lost=pending == 'lost')
    monkeypatch.setattr(guard, '_guard', owner)
    monkeypatch.setattr(guard, 'postgres_requested', lambda: True)
    for i in range(20):
        side = TradeType.BUY if i < 10 else TradeType.SELL
        state = OrderState.PENDING_CANCEL if i == 0 and pending == 'cancel' else OrderState.OPEN
        order = InFlightOrder(str(i), 'BTC-USDT', OrderType.LIMIT_MAKER, side, Decimal(1), 1000., Decimal(2),
                              exchange_order_id=f'venue-{i}', initial_state=state)
        mark_prepared_order(order, dict(session=['session', 1], credential_fingerprint='offline', reservation={},
                                        executor=dict(type='position_executor', connector_name='okx', side=side.name,
                                                      mm_session_id='session', mm_generation=1),
                                        order=dict(trade_type=side.name, order_type='LIMIT_MAKER', position='NIL')))
        assert order._managed_recovery_order
        connector._order_tracker.start_tracking_order(order)
        order_evidence(order).observe(dict(ordId=order.exchange_order_id, uTime='1000'), OrderState.OPEN, Decimal(0))
    # Signed progress can precede the tracker callback, including a zero-fill terminal update.
    evidence = order_evidence(connector.in_flight_orders['0'])
    if pending == 'fill':
        evidence.observe(dict(ordId='venue-0', uTime='1001'), OrderState.PARTIALLY_FILLED, Decimal('.1'))
    elif pending == 'terminal':
        evidence.observe(dict(ordId='venue-0', uTime='1001'), OrderState.CANCELED, Decimal(0))
    elif pending == 'conflict':
        evidence.unresolved_ids.add('unknown-fill')
    elif pending == 'missing':
        connector._order_tracker._order_not_found_records['0'] = 1
    connector._poll_order_fills = AsyncMock()
    connector._request_order_status = AsyncMock()
    connector._order_tracker.process_order_update = Mock()
    await connector._update_order_status(urgent_only=True)
    expected = [] if pending == 'none' else ['0']
    if pending in ('lost', 'replaced'):
        expected = sorted(connector.in_flight_orders)
    statuses = connector._request_order_status.await_args_list
    assert sorted(call.args[0].client_order_id for call in connector._poll_order_fills.await_args_list) == expected
    assert sorted(call.kwargs['tracked_order'].client_order_id for call in statuses) == expected
    assert connector._wallet_read_metrics.open_peers_skipped == 20 - len(expected)
    connector._poll_order_fills.reset_mock()
    connector._request_order_status.reset_mock()
    await connector._update_order_status()
    assert connector._poll_order_fills.await_count == connector._request_order_status.await_count == 20


@pytest.mark.asyncio
@pytest.mark.parametrize('age, fresh', [
    (0, True), (.001, True), (60, True), (60.001, False), (-.001, False), (None, False),
])
async def test_wallet_stream_clock_uses_receive_time_not_last_strategy_tick(monkeypatch, age, fresh):
    from hummingbot.core.web_assistant.connections.ws_connection import WSConnection
    from hummingbot.core.web_assistant.ws_assistant import WSAssistant

    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    connector._time_synchronizer.add_time_offset_ms_sample(100)
    connector._set_current_timestamp(1000.)
    now = 1000.252
    monkeypatch.setattr('hummingbot.connector.okx_account_poll.time', lambda: now)
    ws = WSConnection(None)
    connector._user_stream_tracker.data_source._ws_assistant = WSAssistant(ws)
    if age is not None:
        monkeypatch.setattr('hummingbot.core.web_assistant.connections.ws_connection.time',
                            SimpleNamespace(time=lambda: now - age))
        ws._update_last_recv_time(None)
    poll = connector._poll_notifier
    poll.last_full_started = time.monotonic() - 6
    assert connector.can_refresh_wallet_only(valuation_update=True) is fresh
    poll.last_full_started = time.monotonic() - .5
    poll.set(wallet_triggered=True)
    assert connector._can_limit_wallet_poll(poll) is fresh
    connector._set_current_timestamp(float('nan'))  # detached from the regular polling clock
    assert not connector._can_limit_wallet_poll(poll)
    poll.clear()
    poll.last_full_started = time.monotonic() - 6
    assert not connector.can_refresh_wallet_only(valuation_update=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'lower', 'higher', 'at_cap', 'prior_below', 'below', 'intervening_debit', 'cash', 'margin_only',
    'wrong_equity', 'wrong_frozen', 'tied', 'older', 'fill', 'shared', 'attach_perp', 'unbound', 'peer_fault',
])
async def test_inflight_signed_read_confirms_cash_capped_equity_only_with_matching_proof(monkeypatch, case):
    from hummingbot.core import order_submission_guard

    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    markets = {'okx': connector}
    if case == 'shared':
        markets['okx_perpetual'] = object()
    monkeypatch.setattr(order_submission_guard, '_guard', None if case == 'unbound' else SimpleNamespace(connectors=markets))
    original = dict(cash('USDT', 100, 1000), availBal='80', availEq='79' if case == 'prior_below' else '85', frozenBal='10')
    await read_wallet(connector, 1100, original)
    update = dict(original, eq='98', frozenBal='9', availEq={'higher': '86', 'at_cap': '80', 'below': '79'}.get(case, '84'))
    if case == 'cash':
        update['availBal'] = '79'
    if case == 'margin_only':
        update['eq'] = original['eq']
    poll = connector._active_poll_notifier = connector._poll_notifier
    reads = []

    async def request(**kwargs):
        reads.append(1)
        assert len(reads) <= 2
        if len(reads) == 2:
            assert 'USDT' in connector.balance_faults and not BalanceVerifier.capture(connector, 'USDT').trusted
            return dict(code='0', data=[dict(uTime='1400', details=[update])])
        if case == 'intervening_debit':
            await private_account_update(connector, dict(uTime='1150', details=[dict(update, availEq='69')]))
        await private_account_update(connector, dict(uTime='1200', details=[update]))
        assert 'USDT' in connector.balance_faults and not BalanceVerifier.capture(connector, 'USDT').trusted
        if case == 'fill':
            connector.request_fill_confirmation(1)
        if case == 'peer_fault':
            await private_account_update(connector, dict(uTime='1250', details=[dict(cash('BTC', 1, 1100), eq='bad')]))
        if case == 'attach_perp':
            markets['okx_perpetual'] = object()
        signed = dict(update)
        if case == 'wrong_equity':
            signed['availEq'] = '83'
        if case == 'wrong_frozen':
            signed['frozenBal'] = '8'
        return dict(code='0', data=[dict(uTime={'tied': '1200', 'older': '1199'}.get(case, '1300'), details=[signed])])

    connector._api_get = request
    try:
        await poll.read(connector._update_balances)
    finally:
        connector._active_poll_notifier = None
    matched = case in ('lower', 'higher', 'at_cap')
    assert len(reads) == (1 if matched else 2)
    assert connector._wallet_read_metrics.fields(time.monotonic_ns())['wallet_capped_equity_matches_total'] == int(matched)
    assert not connector.balance_faults
    if matched:
        assert available_quote(connector) == 80
    assert connector.account_balance_observations['USDT']['available_equity'] == Decimal(update['availEq'])
    assert not BalanceVerifier.capture(connector, 'USDT').covers(1.2, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', ['hold_negative', 'hold_changed'])
@pytest.mark.parametrize('case', [
    'stable', 'margin', 'pnl', 'invalid_pnl', 'missing_pnl', 'missing_margin', 'signed_missing', 'uncovered',
    'borrowed', 'frozen_short', 'debit', 'credit', 'equity_limit', 'low_equity', 'cancel', 'sell_cancel', 'partial',
    'terminal', 'missing_order', 'new_order', 'roundtrip', 'pending_create', 'ack_missing', 'reservation_missing', 'wrong_ack',
    'fill_read', 'fill_pending', 'expired', 'perpetual', 'quarantined', 'recovery', 'lost_owner', 'tied',
])
async def test_spot_mark_requires_independent_margin_pnl_and_live_order_evidence(monkeypatch, caplog, reason, case):
    from test.hummingbot.connector.okx_lifecycle_replay import managed_spot_book, mark_rows

    from hummingbot.core.data_type.in_flight_order import OrderState
    from hummingbot.logger.service_logging import ServiceFormatter

    original, changed = mark_rows(1000, reason)
    with managed_spot_book() as (market, owner):
        buy = market.in_flight_orders['buy']
        if case == 'signed_missing':
            original.pop('ordFrozen')
        elif case == 'new_order':
            market.in_flight_orders.pop('buy')
        await read_wallet(market, 1100, original)
        snapshot = market.balance_snapshot
        saved = market.account_balance_observations['USDT']
        if case == 'roundtrip':
            other = SimpleNamespace(client_order_id='temporary')
            market._order_tracker.start_tracking_order(other)
            market._order_tracker.stop_tracking_order(other.client_order_id)
        elif case == 'new_order':
            market.in_flight_orders['buy'] = buy
        elif case == 'cancel':
            buy.current_state = OrderState.PENDING_CANCEL
        elif case == 'sell_cancel':
            market.in_flight_orders['sell'].current_state = OrderState.PENDING_CANCEL
        elif case == 'partial':
            buy.executed_amount_base = Decimal('.01')
        elif case == 'terminal':
            owner.spot_outflow.mark_terminal_pending('buy')
        elif case == 'missing_order':
            market._order_tracker._order_not_found_records['buy'] = 1
        elif case == 'pending_create':
            buy.current_state = OrderState.PENDING_CREATE
        elif case == 'ack_missing':
            owner.spot_outflow._recorded_creations.clear()
        elif case == 'reservation_missing':
            owner.spot_outflow.projection.reservations.clear()
        elif case == 'wrong_ack':
            buy.exchange_order_id = 'changed'
        elif case == 'fill_read':
            market._reading_fill_checks = frozenset({(1, None)})
        elif case == 'fill_pending':
            market.request_fill_confirmation(1)
        elif case == 'expired':
            monkeypatch.setattr(okx_account_observations, 'monotonic_ns',
                                lambda: snapshot.read_started_ns + okx_account_observations.MAX_RETENTION_READ_AGE_NS)
        elif case == 'perpetual':
            peer = OkxPerpetualDerivative(trading_pairs=[], trading_required=False)
            peer.account_uid, peer.trading_environment = market.account_uid, market.trading_environment
            owner.connectors[peer.name] = peer
        elif case == 'quarantined':
            owner.automatic_recovery.quarantined.add('buy')
        elif case == 'recovery':
            owner.automatic_recovery.active = True
        elif case == 'lost_owner':
            owner.lost = True
        elif case == 'missing_pnl':
            changed.pop('upl')
        elif case == 'missing_margin':
            changed.pop('ordFrozen')
        changed.update({
            'margin': dict(ordFrozen='6'), 'pnl': dict(upl='-10.01'), 'invalid_pnl': dict(upl='NaN'),
            'uncovered': dict(frozenBal='21'), 'borrowed': dict(eq='101', upl='1'),
            'frozen_short': dict(frozenBal='4'), 'debit': dict(availBal='78'), 'credit': dict(availBal='81'),
            'equity_limit': dict(availEq='78'), 'low_equity': dict(eq='78', upl='-22')
        }.get(case, {}))
        frame = dict(uTime='1100' if case == 'tied' else '1200', details=[changed])
        await private_account_update(market, frame)
        assert market.balance_snapshot is snapshot and market.account_balance_observations['USDT'] is saved
        assert market.frozen_quote_observation is None
        assert bool(market.balance_faults) == (case != 'stable')
        if case != 'stable':
            assert_quote_blocked(market)
            assert market._poll_notifier.is_set()
            return

        assert available_quote(market) == 79 and not market._poll_notifier.is_set()
        assert not admission_balance(market, 'USDT').covers(1.2, 1)
        assert market._wallet_frame_ms['USDT'] == 1200
        assert market._wallet_read_metrics.cash_preserving_marks == 1
        await read_wallet(market, 1150, dict(original, availBal='75'))
        assert_quote_blocked(market)
        record = next(r for r in caplog.records if getattr(r, 'event', '') == 'okx_wallet_recheck')
        logged = json.loads(ServiceFormatter('json', {}).format(record))
        assert logged['wallet_order_backed_marks_total'] == 1
        assert 'venue-buy' not in str(logged) and '-11.5' not in str(logged)
        await read_wallet(market, 1300, dict(changed, availBal='75'))
        assert available_quote(market) == 75


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['exact_fee', 'below_fee', 'untracked_buy', 'changed_margin_fixed_hold',
                                  'unconfirmed_send', 'sell_terminal', 'lost_order', 'negative_margin'])
async def test_spot_mark_never_counts_locked_funds_or_bypasses_order_uncertainty(case):
    from test.hummingbot.connector.okx_lifecycle_replay import managed_spot_book, mark_rows

    original, changed = mark_rows(1000, 'hold_negative')
    with managed_spot_book() as (market, owner):
        if case in ('exact_fee', 'below_fee'):
            # Full BUY cost with the configured fee envelope is 5.05.
            for row in (original, changed):
                row.update(availBal='5.05' if case == 'exact_fee' else '5.0499', availEq='5.05')
        elif case == 'negative_margin':
            original['ordFrozen'] = changed['ordFrozen'] = '-1'
        elif case == 'changed_margin_fixed_hold':
            original.update(eq='89', upl='-11')
            changed['ordFrozen'] = '6'
        await read_wallet(market, 1100, original)
        if case == 'untracked_buy':
            owner.spot_outflow.orders.pop('buy')
        elif case == 'unconfirmed_send':
            owner.sent_intents.add('sell')
        elif case == 'sell_terminal':
            market.in_flight_orders['sell']._terminal_proof_pending = True
        elif case == 'lost_order':
            market._order_tracker._lost_orders['lost'] = market.in_flight_orders['buy']
        await private_account_update(market, dict(uTime='1200', details=[changed]))
        if case == 'exact_fee':
            assert not market.balance_faults
            assert market._wallet_read_metrics.order_backed_marks == 1
            assert available_quote(market) == Decimal('5.05')
        else:
            assert_quote_blocked(market)
            assert market._poll_notifier.is_set()
        assert market.frozen_quote_observation is None
        assert owner.spot_outflow.projection.reserved() == Decimal('5.05')


@pytest.mark.asyncio
@pytest.mark.parametrize('upl, band', [
    ('-10.000000000001', 'below_1e-8'), ('-9.99999999', 'below_1e-4'),
    ('-10.0001', 'below_cent'), ('-10.01', 'cent_or_more'), ('-11.5', 'cent_or_more'),
])
async def test_mark_conflict_reports_only_magnitude_band_and_keeps_the_signed_gate(caplog, upl, band):
    from test.hummingbot.connector.okx_lifecycle_replay import managed_spot_book, mark_rows

    from hummingbot.logger.service_logging import ServiceFormatter

    original, changed = mark_rows(1000, 'hold_negative')
    with managed_spot_book() as (market, _):
        await read_wallet(market, 1100, original)
        await private_account_update(market, dict(uTime='1200', details=[dict(changed, upl=upl)]))
        assert_quote_blocked(market)
        record = next(r for r in caplog.records if getattr(r, 'event', '') == 'okx_wallet_recheck')
        logged = json.loads(ServiceFormatter('json', {}).format(record))
        assert logged['wallet_mark_recheck_reason'] == 'mark_pnl_conflict'
        assert logged['wallet_mark_gap_band'] == band
        assert logged['wallet_mark_upl_changed'] == (upl != original['upl'])
        assert upl not in str(logged) and original['upl'] not in str(logged)


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'cash_cap', 'above_cap', 'debit', 'equity_cap', 'changed_cap', 'unchanged_upl', 'larger_gap',
    'signed_short', 'frozen_short', 'margin_short', 'fee_short', 'pending_cancel', 'lost_ack', 'reading_fill', 'shared',
])
async def test_spot_mark_surplus_cannot_fund_a_quote_or_mask_a_debit(case, caplog):
    from test.hummingbot.connector.okx_lifecycle_replay import managed_spot_book, mark_rows

    from hummingbot.core.data_type.in_flight_order import OrderState

    original, changed = mark_rows(1000, 'hold_negative')
    # USDT cash is the binding limit, with a small *positive* residual
    # over cash in the private valuation. It must never be credited.
    original['availEq'] = changed['availEq'] = '81' if case == 'above_cap' else '80'
    changed['upl'] = '-10.000000000001'
    if case == 'debit':
        changed['upl'] = '-9.999999999999'
    elif case == 'equity_cap':
        original['availEq'] = changed['availEq'] = '79'
    elif case == 'changed_cap':
        changed['availBal'] = '79'
    elif case == 'unchanged_upl':
        changed.update(eq='88.500000000001', upl=original['upl'])
    elif case == 'larger_gap':
        changed['upl'] = '-10.00000001'
    elif case == 'signed_short':
        original['upl'] = '-11.499999999999'
    elif case == 'frozen_short':
        changed['frozenBal'] = '4'
    elif case == 'margin_short':
        original['ordFrozen'] = changed['ordFrozen'] = '4'
    elif case == 'fee_short':
        original['availBal'] = changed['availBal'] = '5.0499'
        original['availEq'] = changed['availEq'] = '5.05'
    with managed_spot_book() as (market, owner):
        await read_wallet(market, 1100, original)
        snapshot = market.balance_snapshot
        if case == 'pending_cancel':
            market.in_flight_orders['buy'].current_state = OrderState.PENDING_CANCEL
        elif case == 'lost_ack':
            owner.spot_outflow._recorded_creations.clear()
        elif case == 'reading_fill':
            market._reading_fill_checks = frozenset({(1, None)})
        elif case == 'shared':
            peer = OkxPerpetualDerivative(trading_pairs=[], trading_required=False)
            peer.account_uid, peer.trading_environment = market.account_uid, market.trading_environment
            owner.connectors[peer.name] = peer
        await private_account_update(market, dict(uTime='1200', details=[changed]))
        assert market.balance_snapshot is snapshot
        assert market.frozen_quote_observation is None
        assert owner.spot_outflow.projection.reserved() == Decimal('5.05')
        if case not in ('cash_cap', 'above_cap'):
            assert 'USDT' in market.balance_faults
            assert market._wallet_read_metrics.cash_capped_marks == 0
            blocker = {'debit': 'lower_basis', 'signed_short': 'signed_basis', 'equity_cap': 'equity_limit',
                       'larger_gap': 'gap_limit', 'unchanged_upl': 'unchanged_upl'}.get(case)
            if blocker:
                from hummingbot.logger.service_logging import ServiceFormatter

                record = next(r for r in caplog.records if getattr(r, 'event', '') == 'okx_wallet_recheck')
                logged = json.loads(ServiceFormatter('json', {}).format(record))
                assert logged['wallet_mark_blocker'] == blocker
                assert changed['upl'] not in str(logged)
            assert_quote_blocked(market)
            assert market._poll_notifier.is_set()
            return
        assert not market.balance_faults and not market._poll_notifier.is_set()
        assert available_quote(market) == 80
        assert market.get_balance('USDT') == Decimal('88.5')
        assert not admission_balance(market, 'USDT').covers(1.2, 1)
        assert market._wallet_read_metrics.cash_capped_marks == 1
        await read_wallet(market, 1150, dict(original, availBal='75'))
        assert_quote_blocked(market)


_MARK_OFFSETS = ('-1e-12', '0', '1e-12', '2e-12', '9.999e-9', '1e-8', '1.0001e-8')


@pytest.mark.asyncio
@pytest.mark.parametrize('rest,ws', [(a, b) for a, b in product(_MARK_OFFSETS, repeat=2) if a != b])
async def test_spot_mark_checks_each_basis_against_cash_in_both_directions(rest, ws, caplog):
    from test.hummingbot.connector.okx_lifecycle_replay import managed_spot_book, mark_rows

    from hummingbot.logger.service_logging import ServiceFormatter

    original, changed = mark_rows(1000, 'hold_negative')
    original.update(availEq='80', upl=str(Decimal(original['upl']) - Decimal(rest)))
    changed.update(availEq='80', upl=str(Decimal(changed['upl']) - Decimal(ws)))
    safe = {'0', '1e-12', '2e-12', '9.999e-9'}
    retain = rest in safe and ws in safe
    with managed_spot_book() as (market, owner):
        await read_wallet(market, 1100, original)
        snapshot = market.balance_snapshot
        await private_account_update(market, dict(uTime='1200', details=[changed]))
        assert market.balance_snapshot is snapshot
        assert owner.spot_outflow.projection.reserved() == Decimal('5.05')
        assert market.frozen_quote_observation is None
        assert market._poll_notifier.is_set() is not retain
        if retain:
            assert not market.balance_faults
            assert available_quote(market) == 80
            assert market.get_balance('USDT') == Decimal('88.5')
            assert not admission_balance(market, 'USDT').covers(1.2, 1)
        else:
            assert_quote_blocked(market)
            record = next(r for r in caplog.records if getattr(r, 'event', '') == 'okx_wallet_recheck')
            logged = json.loads(ServiceFormatter('json', {}).format(record))
            assert logged['wallet_mark_recheck_reason'] == 'mark_pnl_conflict'
            if ws == '-1e-12':
                assert logged['wallet_mark_blocker'] == 'lower_basis'
            elif rest == '-1e-12':
                assert logged['wallet_mark_blocker'] == 'signed_basis'
            elif rest not in safe:
                assert logged['wallet_mark_blocker'] == 'signed_gap_limit'
            else:
                assert logged['wallet_mark_blocker'] == 'gap_limit'
        metrics = market._wallet_read_metrics.fields(time.monotonic_ns())
        assert metrics['wallet_cash_capped_marks_total'] == int(retain)
        assert metrics['wallet_signed_surplus_marks_total'] == int(retain and rest != '0')


@pytest.mark.asyncio
@pytest.mark.parametrize('conflict', ['drift', 'cash', 'availBal', 'availEq', 'margin', 'cancel', 'fill', 'late_read'])
async def test_spot_mark_reversals_never_move_the_cash_anchor_or_hide_a_conflict(conflict, caplog):
    from test.hummingbot.connector.okx_lifecycle_replay import managed_spot_book, mark_rows

    from hummingbot.core.data_type.in_flight_order import OrderState
    from hummingbot.logger.service_logging import ServiceFormatter

    original, changed = mark_rows(1000, 'hold_negative')
    original.update(availEq='80', upl='-11.500000000005')
    changed.update(availEq='80', upl='-10.000000000001')
    with managed_spot_book() as (market, owner):
        await read_wallet(market, 1100, original)
        snapshot = market.balance_snapshot
        await private_account_update(market, dict(uTime='1200', details=[changed]))
        await private_account_update(market, dict(uTime='1250', details=[dict(changed, upl='-10.000000009')]))
        assert not market.balance_faults and not market._poll_notifier.is_set()
        assert market.balance_snapshot is snapshot and available_quote(market) == 80
        if conflict == 'late_read':
            await read_wallet(market, 1225, dict(original, availBal='75'))
        else:
            if conflict == 'cancel':
                market.in_flight_orders['buy'].current_state = OrderState.PENDING_CANCEL
            elif conflict == 'fill':
                market.request_fill_confirmation(1)
            changed.update({
                'drift': dict(upl='-10.000000011'), 'cash': dict(cashBal='99.999999999999'),
                'availBal': dict(availBal='79.999999999999'), 'availEq': dict(availEq='79.999999999999'),
                'margin': dict(ordFrozen='5.000000000001'),
            }.get(conflict, {}))
            await private_account_update(market, dict(uTime='1300', details=[changed]))
        assert_quote_blocked(market)
        assert owner.spot_outflow.projection.reserved() == Decimal('5.05')
        assert market._wallet_read_metrics.cash_capped_marks == 2
        if conflict == 'drift':
            record = next(r for r in caplog.records if getattr(r, 'event', '') == 'okx_wallet_recheck')
            logged = json.loads(ServiceFormatter('json', {}).format(record))
            assert logged['wallet_signed_surplus_marks_total'] == 2
            assert logged['wallet_mark_blocker'] == 'gap_limit'


@pytest.mark.asyncio
@pytest.mark.parametrize('response_ms', [1150, 1200, 1300])
@pytest.mark.parametrize('basis', ['-10.000000000001', '-10.000000000003'])
async def test_spot_mark_during_signed_read_still_fences_old_or_tied_cash(response_ms, basis):
    from test.hummingbot.connector.okx_lifecycle_replay import managed_spot_book, mark_rows

    original, changed = mark_rows(1000, 'hold_changed')
    original.update(availEq='80', upl='-10.500000000002')
    changed.update(availEq='80', upl=basis)
    with managed_spot_book() as (market, _):
        await read_wallet(market, 1100, original)
        poll = market._active_poll_notifier = market._poll_notifier
        reads = []

        async def request(**kwargs):
            reads.append(1)
            assert len(reads) <= 2
            if len(reads) == 1:
                await private_account_update(market, dict(uTime='1200', details=[changed]))
                assert available_quote(market) == 80
                assert market._wallet_frame_ms['USDT'] == 1200
                assert market.balance_snapshot.venue_ms == 1100
                return dict(code='0', data=[dict(uTime=str(response_ms), details=[dict(changed, availBal='75')])])
            assert_quote_blocked(market)
            return dict(code='0', data=[dict(uTime='1400', details=[dict(changed, availBal='74')])])

        market._api_get = request
        try:
            await poll.read(market._update_balances)
        finally:
            market._active_poll_notifier = None
        assert len(reads) == (1 if response_ms > 1200 else 2)
        assert available_quote(market) == (75 if response_ms > 1200 else 74)
        assert not market.balance_faults


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['debit', 'release', 'stale', 'overdue', 'principal', 'freeze', 'pending_fill',
                                  'lost_order', 'scheduled', 'shared', 'other_pair', 'recovery', 'expired_read',
                                  'pending_cancel', 'terminal', 'unconfirmed', 'conflict'])
async def test_base_availability_rechecks_signed_cash_without_advancing_order_sweep(monkeypatch, case):
    from hummingbot.core import order_submission_guard as guard
    from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
    from hummingbot.core.okx_fill_proof import order_evidence

    connector = OkxExchange('', '', '', trading_pairs=['BTC-USDT'], trading_required=False)
    markets = {'okx': connector}
    if case == 'shared':
        markets['okx_perpetual'] = object()
    owner = SimpleNamespace(connectors=markets, lost=False, allow_new_orders=True, sent_intents=set(),
                            automatic_recovery=SimpleNamespace(active=case == 'recovery', quarantined={}),
                            spot_outflow=SimpleNamespace(policy={'trading_pair': 'ETH-USDT' if case == 'other_pair' else 'BTC-USDT'}))
    monkeypatch.setattr(guard, '_guard', owner)
    monkeypatch.setattr(guard, 'postgres_requested', lambda: True)
    now = 1000.
    monkeypatch.setattr('hummingbot.connector.okx_account_poll.time', lambda: now)
    monkeypatch.setattr('hummingbot.connector.okx_account_poll.monotonic', lambda: now)
    connector._time_synchronizer.add_time_offset_ms_sample(100)
    connector._set_current_timestamp(now)
    connector._user_stream_tracker = SimpleNamespace(last_recv_time=1. if case == 'stale' else now)
    old = dict(cash('BTC', 10, 1100), availBal='8', availEq='8', frozenBal='1')
    await read_wallet(connector, 1200, old)
    poll = connector._poll_notifier
    poll.last_full_started = now - (connector.LONG_POLL_INTERVAL if case == 'overdue' else 6.)
    for i in range(20):
        side = TradeType.BUY if i < 10 else TradeType.SELL
        order = InFlightOrder(str(i), 'BTC-USDT', OrderType.LIMIT_MAKER, side, Decimal('.01'), now - 10, Decimal(2),
                              exchange_order_id=f'venue-{i}', initial_state=OrderState.OPEN)
        order._managed_recovery_order = True
        connector._order_tracker.start_tracking_order(order)
    if case == 'terminal':
        order._terminal_proof_pending = True
    elif case == 'pending_cancel':
        order.current_state = OrderState.PENDING_CANCEL
    elif case == 'unconfirmed':
        owner.sent_intents.add(order.client_order_id)
    elif case == 'conflict':
        order_evidence(order).conflicts += 1
    available = '9' if case == 'release' else '7'
    changed = dict(old, availBal=available, availEq=available)
    if case == 'principal':
        changed.update(cashBal='9', eq='9')
    elif case == 'freeze':
        changed['frozenBal'] = '2'
    elif case == 'pending_fill':
        connector.request_fill_confirmation(1)
    elif case == 'lost_order':
        connector._order_tracker._lost_orders['lost'] = object()
    elif case == 'scheduled':
        poll.set()
    elif case == 'expired_read':
        expired = connector.balance_snapshot.read_started_ns + okx_account_observations.MAX_RETENTION_READ_AGE_NS
        monkeypatch.setattr(okx_account_observations, 'monotonic_ns', lambda: expired)
    await private_account_update(connector, dict(uTime='1300', details=[changed]))
    assert 'BTC' in connector.balance_faults
    if case != 'shared':
        assert not admission_balance(connector, 'BTC').trusted
    assert poll.is_set()
    if case not in ('debit', 'release'):
        assert poll.full_poll
        if case not in ('terminal', 'pending_cancel', 'unconfirmed', 'conflict', 'overdue'):
            return
    else:
        assert not poll.full_poll
    connector._poll_order_fills = AsyncMock()
    connector._request_order_status = AsyncMock()
    connector._order_tracker.process_order_update = Mock()
    connector._api_get = AsyncMock(return_value=dict(code='0', data=[dict(uTime='1400', details=[changed])]))
    await connector._run_status_poll(poll)
    connector._api_get.assert_awaited_once()
    if case in ('debit', 'release'):
        connector._poll_order_fills.assert_not_awaited()
        connector._request_order_status.assert_not_awaited()
        assert poll.last_full_started == now - 6
    else:
        assert connector._poll_order_fills.await_count == connector._request_order_status.await_count == 20
        assert poll.last_full_started == now
    assert admission_balance(connector, 'BTC').spendable(spot=True) == Decimal(available)


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['higher', 'lower', 'binding', 'previously_binding', 'debit', 'margin', 'upl',
                                  'missing_ack', 'cash', 'pending_fill', 'shared'])
async def test_spot_mark_moving_available_equity_preserves_only_cash_bound_capacity(case):
    from test.hummingbot.connector.okx_lifecycle_replay import managed_spot_book, mark_rows

    original, changed = mark_rows(1000, 'hold_negative')
    original['availEq'], changed['availEq'] = ('82', '81') if case == 'lower' else ('81', '82')
    if case == 'binding':
        changed['availEq'] = '79.999999999999'
    elif case == 'previously_binding':
        original['availEq'] = '79'
    elif case == 'debit':
        changed['upl'] = '-9.999999999999'
    elif case == 'margin':
        changed['ordFrozen'] = '4'
    elif case == 'upl':
        changed.pop('upl')
    elif case == 'cash':
        changed['availBal'] = '79.999999999999'
    with managed_spot_book() as (market, owner):
        await read_wallet(market, 1100, original)
        snapshot = market.balance_snapshot
        if case == 'missing_ack':
            owner.spot_outflow._recorded_creations.clear()
        elif case == 'pending_fill':
            market._reading_fill_checks = frozenset({(1, None)})
        elif case == 'shared':
            peer = OkxPerpetualDerivative(trading_pairs=[], trading_required=False)
            peer.account_uid, peer.trading_environment = market.account_uid, market.trading_environment
            owner.connectors[peer.name] = peer
        await private_account_update(market, dict(uTime='1200', details=[changed]))
        assert market.balance_snapshot is snapshot
        assert market.frozen_quote_observation is None
        if case in ('higher', 'lower'):
            assert not market.balance_faults and not market._poll_notifier.is_set()
            assert market._wallet_read_metrics.cash_capped_marks == 1
            assert available_quote(market) == 80
            assert market.get_balance('USDT') == Decimal('88.5')
            assert not admission_balance(market, 'USDT').covers(1.2, 1)
        else:
            assert 'USDT' in market.balance_faults and market._poll_notifier.is_set()
            assert_quote_blocked(market)


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['debit', 'release', 'principal', 'lost_ack', 'cancel', 'fill', 'shared',
                                  'overdue', 'stale', 'scheduled', 'expired', 'low_cover', 'peer_changed',
                                  'fixed_debit', 'fixed_release', 'fixed_short', 'fixed_partial', 'fixed_fee',
                                  'fixed_balanced', 'fixed_signed_balanced'])
async def test_spot_quote_allocation_rechecks_cash_without_rescanning_an_unchanged_book(monkeypatch, case):
    from test.hummingbot.connector.okx_lifecycle_replay import managed_spot_book, mark_rows

    from hummingbot.core.data_type.in_flight_order import OrderState

    now = 1000.
    monkeypatch.setattr('hummingbot.connector.okx_account_poll.monotonic', lambda: now)
    monkeypatch.setattr('hummingbot.connector.okx_account_poll.time', lambda: now)
    original, changed = mark_rows(1000, 'hold_negative')
    changed.update(availBal='81' if case in ('release', 'fixed_release') else '78', availEq='77')
    if case.startswith('fixed_'):
        changed.update(eq=original['eq'], upl=original['upl'])
    if case == 'fixed_short':
        changed['frozenBal'] = '4.99'
    if case == 'fixed_fee':
        changed['availEq'] = '5'
    if case == 'fixed_balanced':
        changed['frozenBal'] = '22'
    if case == 'fixed_signed_balanced':
        original['frozenBal'] = '20'
    with managed_spot_book() as (market, owner):
        poll = market._poll_notifier
        market._set_current_timestamp(now)
        market._user_stream_tracker = SimpleNamespace(last_recv_time=now if case != 'stale' else 1.)
        market._time_synchronizer.add_time_offset_ms_sample(100)
        await read_wallet(market, 1100, original)
        poll.last_full_started = now - (market.LONG_POLL_INTERVAL if case == 'overdue' else 6.)
        if case == 'fixed_partial':
            market.in_flight_orders['buy'].current_state = OrderState.PARTIALLY_FILLED
        elif case == 'principal':
            changed['cashBal'] = '101'
        elif case == 'lost_ack':
            owner.spot_outflow._recorded_creations.clear()
        elif case == 'cancel':
            market.in_flight_orders['buy'].current_state = OrderState.PENDING_CANCEL
        elif case == 'fill':
            market.request_fill_confirmation(1)
        elif case == 'shared':
            peer = OkxPerpetualDerivative(trading_pairs=[], trading_required=False)
            peer.account_uid, peer.trading_environment = market.account_uid, market.trading_environment
            owner.connectors[peer.name] = peer
        elif case == 'scheduled':
            poll.set()
        elif case == 'expired':
            expired = market.balance_snapshot.read_started_ns + okx_account_observations.MAX_RETENTION_READ_AGE_NS
            monkeypatch.setattr(okx_account_observations, 'monotonic_ns', lambda: expired)
        elif case == 'low_cover':
            changed['frozenBal'] = '4.99'
        elif case == 'peer_changed':
            market._order_tracker.stop_tracking_order('sell')
        await private_account_update(market, dict(uTime='1200', details=[changed]))
        assert 'USDT' in market.balance_faults and poll.is_set()
        if case not in ('debit', 'release', 'fixed_debit', 'fixed_release'):
            assert poll.full_poll
            return
        assert_quote_blocked(market)
        assert not poll.full_poll
        market._update_order_status = AsyncMock()
        market._api_get = AsyncMock(return_value=dict(code='0', data=[dict(uTime='1300', details=[changed])]))
        await market._run_status_poll(poll)
        market._api_get.assert_awaited_once()
        market._update_order_status.assert_not_awaited()
        assert poll.last_full_started == now - 6
        assert not market.balance_faults and available_quote(market) == 77


@pytest.mark.asyncio
@pytest.mark.parametrize('asset', ['BTC', 'USDT'])
@pytest.mark.parametrize('case', ['newer', 'regressed', 'repeated'])
async def test_spot_private_tie_rechecks_lagging_rest_without_waiting_for_a_clock_tick(asset, case):
    wallet = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    original = cash(asset, 10, 1000)
    await read_wallet(wallet, 1100, original)
    first = cash(asset, 10, 1200)
    await private_account_update(wallet, dict(uTime='1250', details=[first]))
    tie = dict(uTime='1500', details=[dict(first, availBal='9', availEq='9', frozenBal='1')])
    await private_account_update(wallet, tie)
    waiter, = okx_account_observations.pending_wallet_rechecks(wallet, 'BTC-USDT', for_retention=True)
    assert not okx_account_observations.pending_wallet_rechecks(wallet, 'BTC-USDT')
    notifier = wallet._active_poll_notifier = wallet._poll_notifier
    notifier.clear()
    reads = []

    async def confirm():
        assert not waiter.is_set() and not admission_balance(wallet, asset).trusted
        stamp = (1099 if case == 'regressed' else 1300) if not reads or case == 'repeated' else 1600
        reads.append(stamp)
        await read_wallet(wallet, stamp, original if stamp < 1100 else first)
        if case == 'repeated':
            await private_account_update(wallet, tie)

    try:
        await notifier.read(confirm)
        if case == 'repeated':
            assert reads == [1300, 1300]
            assert not waiter.is_set() and notifier._wallet_retry is not None
            await read_wallet(wallet, 1600, first)
        else:
            assert reads == [1099 if case == 'regressed' else 1300, 1600]
        assert waiter.is_set() and not wallet.balance_faults
        assert not notifier.refresh.is_set() and notifier._wallet_retry is None
    finally:
        notifier.consume_wallet_refresh()
        wallet._active_poll_notifier = None
