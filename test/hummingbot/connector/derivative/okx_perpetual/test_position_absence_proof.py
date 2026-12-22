"""An unrelated hedge-leg WS update must not discard fresh absence proof."""
import asyncio
import time
from decimal import Decimal
from test.hummingbot.strategy_v2.controllers.test_reduction_controller import maker
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bidict import bidict

from hummingbot.connector import okx_account_observations
from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative
from hummingbot.core.balance_verifier import BalanceVerifier
from hummingbot.core.data_type.common import PositionMode, PositionSide, TradeType


def configured():
    controller, _, _ = maker('1', '0')
    connector = OkxPerpetualDerivative(trading_pairs=['BTC-USDT'], trading_required=False)
    connector._set_trading_pair_symbol_map(bidict({'BTC-USDT-SWAP': 'BTC-USDT'}))
    connector._contract_sizes['BTC-USDT'] = Decimal('.1')
    connector._perpetual_trading.set_position_mode(PositionMode.HEDGE)
    connector.position_snapshot_times['BTC-USDT'] = time.time() - 20
    controller.market_data_provider.time.side_effect = time.time
    controller.market_data_provider.get_connector_with_fallback.return_value = connector
    return controller, connector


def position(side='long', amount='2'):
    return dict(instId='BTC-USDT-SWAP', posSide=side, pos=amount, avgPx='100',
                lever='1', upl='0', mgnMode='cross')


async def read_positions(connector, *rows):
    connector._api_get = AsyncMock(return_value={'code': '0', 'data': list(rows)})
    await connector._update_positions()


@pytest.mark.asyncio
@pytest.mark.parametrize('mark_price', ['101.20', '', '0', '-1', 'NaN', 'Infinity', 'invalid', None])
async def test_position_report_mark_price_comes_from_the_same_account_read(mark_price):
    _, connector = configured()
    rows = [dict(position(side), liqPx='80' if side == 'long' else '120') for side in ('long', 'short')]
    if mark_price is not None:
        for row in rows:
            row['markPx'] = mark_price

    await read_positions(connector, *rows)

    expected = Decimal('101.20') if mark_price == '101.20' else None
    assert connector._api_get.await_count == 1
    assert len(connector.account_positions) == 2
    for key, position_record in connector.account_positions.items():
        observation = connector.position_observations[key]
        assert observation['mark_price'] == expected
        assert observation['liquidation_price'] == Decimal(
            '80' if position_record.position_side == PositionSide.LONG else '120')
        assert observation['observed_at'] > 0

    # The previous price must not carry into a new snapshot that omits it.
    await read_positions(connector, *[dict(position(side), liqPx='80' if side == 'long' else '120')
                                      for side in ('long', 'short')])
    assert all(record['mark_price'] is None for record in connector.position_observations.values())


@pytest.mark.asyncio
@pytest.mark.parametrize('delayed', ['1200', '1300', None, '', 'invalid', '9999999999999999999'])
async def test_mark_push_order_ignores_older_frames_and_withdraws_conflicting_prices(delayed):
    _, connector = configured()
    row = dict(position(), uTime='1100', tradeId='7', pTime='1300', markPx='79', liqPx='80')
    await connector._process_account_position_event(row)
    key, = connector.account_positions
    latest = connector.position_observations[key]
    await connector._process_account_position_event(dict(row, pTime=delayed, markPx='101', liqPx='75'))
    current = connector.position_observations[key]
    assert current['observed_at'] == latest['observed_at'] == 1.3
    if delayed == '1200':
        assert current is latest
        assert current['mark_price'] == Decimal('79')
        assert current['liquidation_price'] == Decimal('80')
    else:
        assert current['mark_price'] is None
        assert current['liquidation_price'] is None
        assert connector._poll_notifier.refresh.is_set()
    await connector._process_account_position_event(dict(row, pTime='1400', markPx='81'))
    assert connector.position_observations[key]['mark_price'] == Decimal('81')


@pytest.mark.asyncio
async def test_mark_push_supersedes_racing_rest_but_later_rest_can_refresh_without_losing_push_order(monkeypatch):
    monkeypatch.setattr(time, 'time', lambda: 1.2)
    _, connector = configured()
    row = dict(position(), uTime='1100', tradeId='7', liqPx='80', markPx='99')
    await read_positions(connector, row)
    key, = connector.account_positions

    async def read(**kwargs):
        monkeypatch.setattr(time, 'time', lambda: 1.4)
        await connector._process_account_position_event(dict(row, pTime='1300', markPx='79'))
        return {'code': '0', 'data': [row]}

    connector._api_get = AsyncMock(side_effect=read)
    await connector._update_positions()
    assert connector.position_observations[key]['mark_price'] == Decimal('79')
    await read_positions(connector, dict(row, markPx='78'))
    refreshed = connector.position_observations[key]
    assert refreshed['mark_price'] == Decimal('78')
    await connector._process_account_position_event(dict(row, pTime='1200'))
    assert connector.position_observations[key] is refreshed

    # A new execution takes precedence over the previous mark's push time.
    await connector._process_account_position_event(dict(row, pos='3', tradeId='8', pTime='1350', markPx='82'))
    assert connector.account_positions[key].amount == Decimal('.3')
    assert connector.position_observations[key]['mark_price'] == Decimal('82')

    # Without a price clock only the new execution quantity is authoritative.
    await connector._process_account_position_event(dict(row, pos='4', tradeId='9', markPx='83'))
    assert connector.account_positions[key].amount == Decimal('.4')
    assert connector.position_observations[key]['mark_price'] is None


@pytest.mark.asyncio
async def test_reconciliation_loads_multiple_position_pairs_in_one_account_read():
    _, connector = configured()
    connector.trading_pairs.append('ETH-USDT')
    connector._set_trading_pair_symbol_map(bidict({'BTC-USDT-SWAP': 'BTC-USDT', 'ETH-USDT-SWAP': 'ETH-USDT'}))
    connector._contract_sizes['ETH-USDT'] = Decimal('.01')
    connector._confirmed_position_mode = PositionMode.HEDGE
    connector._api_get = AsyncMock(return_value=dict(code='0', data=[
        dict(position('short', '9'), instId='ETH-USDT-SWAP'), position(),
    ]))

    await connector.reconcile_position_snapshot()

    connector._api_get.assert_awaited_once_with(path_url='/api/v5/account/positions', params={'instType': 'SWAP'},
                                                is_auth_required=True)
    assert {(p.trading_pair, p.position_side): p.amount for p in connector.account_positions.values()} == {
        ('BTC-USDT', PositionSide.LONG): Decimal('.2'), ('ETH-USDT', PositionSide.SHORT): Decimal('-.09'),
    }
    assert set(connector.position_snapshot_times) == {'BTC-USDT', 'ETH-USDT'}


@pytest.mark.asyncio
@pytest.mark.parametrize('remove_pair', [True, False], ids=['pair-removed', 'individual-read-cancelled'])
async def test_position_refresh_preserves_the_other_pairs_exposure(monkeypatch, remove_pair):
    controller, connector = configured()
    connector.trading_pairs.insert(0, 'ETH-USDT')
    connector._set_trading_pair_symbol_map(bidict({'BTC-USDT-SWAP': 'BTC-USDT', 'ETH-USDT-SWAP': 'ETH-USDT'}))
    current = dict(position(amount='70'), uTime='1200')
    await connector._process_account_position_event(current)
    requested = set()
    started, release = asyncio.Event(), asyncio.Event()

    async def read(*, params, **kwargs):
        requested.add(params['instId'])
        if len(requested) == 2:
            started.set()
        await release.wait()
        if not remove_pair and params['instId'] == 'ETH-USDT-SWAP':
            raise asyncio.CancelledError
        return dict(code='0', data=[current] if params['instId'] == 'BTC-USDT-SWAP' else [])

    connector._api_get = read
    monkeypatch.setattr(connector.order_book_tracker, '_unsubscribe_pair', AsyncMock(return_value=True))
    task = asyncio.create_task(connector._update_positions())
    try:
        await asyncio.wait_for(started.wait(), 1)
        if remove_pair:
            assert await connector.remove_trading_pair('ETH-USDT', require_unsubscribe=True)
    finally:
        release.set()
        await task
    assert controller._reduction_venue() == (Decimal('7'), 0)
    assert ('BTC-USDT', PositionSide.LONG) not in connector.position_absence_times


@pytest.mark.asyncio
async def test_missing_position_confirmation_retries_on_the_short_poll_until_the_fill_is_visible(monkeypatch):
    controller, connector = configured()
    now = 1081
    monkeypatch.setattr(time, 'time', lambda: now)
    controller.market_data_provider.time.side_effect = lambda: now
    connector._user_stream_tracker = SimpleNamespace(last_recv_time=now)
    connector.tick(now)
    connector._poll_notifier.clear()
    executor = SimpleNamespace(config=SimpleNamespace(side=TradeType.BUY))
    received = time.monotonic_ns()

    def confirmed():
        return controller._entry_account_covers_fill(executor, 1081, received, 21)

    assert not confirmed()
    assert connector._poll_notifier.is_set()
    connector._poll_notifier.clear()
    for name in ('_update_balances', '_update_order_status', '_update_trade_history'):
        monkeypatch.setattr(connector, name, AsyncMock())
    read = connector._api_get = AsyncMock(side_effect=[
        dict(code='0', data=[dict(position(), uTime='1080999', tradeId='20')]),
        dict(code='0', data=[dict(position(amount='3'), uTime='1081000', tradeId='21')])])
    await connector._status_polling_loop_fetch_updates()
    for now in range(1082, 1086):
        assert not confirmed()
        assert not connector._poll_notifier.is_set()
        connector.tick(now)
    assert connector._poll_notifier.is_set()
    assert read.await_count == 1
    await connector._status_polling_loop_fetch_updates()
    assert confirmed() and read.await_count == 2
    assert connector._get_poll_interval(now) == connector.LONG_POLL_INTERVAL


@pytest.mark.asyncio
@pytest.mark.parametrize('isolated_first', [False, True])
async def test_cross_and_isolated_positions_share_neither_quantity_nor_fill_evidence(isolated_first):
    controller, connector = configured()
    fill_ms = int(time.time() * 1000) - 100
    cross = dict(position(amount='8'), posId='101', ccy='USDT', uTime=str(fill_ms - 1))
    isolated = dict(position(amount='2'), posId='102', ccy='USDT', mgnMode='isolated', uTime=str(fill_ms + 1))
    executor = SimpleNamespace(config=SimpleNamespace(side=TradeType.BUY))
    await read_positions(connector, cross)
    await connector._process_account_position_event(isolated)
    rows = (isolated, cross) if isolated_first else (cross, isolated)
    await read_positions(connector, *rows)
    assert {connector.position_observations[key]['margin_mode']: value.amount
            for key, value in connector.account_positions.items()} == {'cross': Decimal('.8'), 'isolated': Decimal('.2')}
    assert not controller._entry_account_covers_fill(executor, fill_ms / 1000)
    assert controller._reduction_view().decide(TradeType.SELL).available == Decimal('.8')
    assert controller._exposure() == (Decimal('1'), 0)
    isolated_key = next(key for key, value in connector.position_observations.items() if value['margin_mode'] == 'isolated')
    connector.position_observations[isolated_key]['observed_at'] -= 60
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        controller._exposure()
    assert controller._reduction_view().decide(TradeType.SELL).available == Decimal('.8')
    await connector._process_account_position_event(dict(isolated, pos='0', uTime=str(fill_ms + 3)))
    await connector._process_account_position_event(dict(cross, uTime=str(fill_ms + 2)))
    assert controller._entry_account_covers_fill(executor, fill_ms / 1000)
    assert controller._reduction_venue() == (Decimal('.8'), 0)


@pytest.mark.asyncio
async def test_only_a_matching_or_newer_trade_id_can_confirm_a_tied_cross_fill():
    controller, connector = configured()
    stamp = int(time.time() * 1000) - 100
    executor = SimpleNamespace(config=SimpleNamespace(side=TradeType.BUY))
    position_before = dict(position(), posId='101', tradeId='19', uTime=str(stamp))
    await read_positions(connector, position_before)
    received = time.monotonic_ns()
    assert not controller._entry_account_covers_fill(executor, stamp / 1000, received, 20)
    await read_positions(connector, position_before)
    assert not controller._entry_account_covers_fill(executor, stamp / 1000, received, 20)
    await connector._process_account_position_event(dict(position_before, pos='3', tradeId='20'))
    assert controller._entry_account_covers_fill(executor, stamp / 1000, received, 20)


@pytest.mark.asyncio
async def test_position_without_native_trade_id_can_resolve_a_tie_on_a_post_fill_read():
    controller, connector = configured()
    stamp = int(time.time() * 1000) - 100
    executor = SimpleNamespace(config=SimpleNamespace(side=TradeType.BUY))
    before = dict(position(), uTime=str(stamp))
    await read_positions(connector, before)
    received = time.monotonic_ns()
    assert not controller._entry_account_covers_fill(executor, stamp / 1000, received, 20)
    await read_positions(connector, dict(before, pos='3'))
    assert controller._entry_account_covers_fill(executor, stamp / 1000, received, 20)
    await connector._process_account_position_event(dict(before, pos='3'))
    assert controller._entry_account_covers_fill(executor, stamp / 1000, received, 20)


@pytest.mark.asyncio
async def test_signed_position_without_trade_id_does_not_inherit_a_previous_trade():
    controller, connector = configured()
    stamp = int(time.time() * 1000) - 100
    executor = SimpleNamespace(config=SimpleNamespace(side=TradeType.BUY))
    await read_positions(connector, dict(position(), tradeId='19', uTime=str(stamp - 1)))
    received = time.monotonic_ns()
    await read_positions(connector, dict(position(amount='3'), uTime=str(stamp)))
    assert controller._entry_account_covers_fill(executor, stamp / 1000, received, 20)


@pytest.mark.asyncio
@pytest.mark.parametrize('absent', [False, True], ids=['changed', 'absent'])
async def test_signed_read_fences_a_private_position_waiting_for_contract_size(absent):
    controller, connector = configured()
    connector._contract_sizes.clear()
    waiting = asyncio.Event()
    release = asyncio.Event()

    async def metadata():
        waiting.set()
        await release.wait()

    connector.trading_pair_symbol_map = metadata
    old = dict(position(amount='8'), uTime='1200')
    pending = asyncio.create_task(connector._process_account_position_event(old))
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        connector._contract_sizes['BTC-USDT'] = Decimal('.1')
        rows = [] if absent else [dict(old, pos='3', tradeId='21')]
        await read_positions(connector, *rows)
        release.set()
        await asyncio.wait_for(pending, 1)
        assert controller._reduction_venue() == (Decimal(0) if absent else Decimal('.3'), 0)
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('update', ['ws', 'rest'])
async def test_same_millisecond_close_and_reopen_order_by_native_trade_id(update):
    controller, connector = configured()
    opened = dict(position(amount='8'), posId='101', tradeId='19', uTime='1199')
    flat = dict(opened, pos='0', tradeId='20', uTime='1200')
    reopened = dict(opened, tradeId='21', uTime='1200')
    await read_positions(connector, opened)
    await read_positions(connector, flat)
    apply = connector._process_account_position_event if update == 'ws' else lambda row: read_positions(connector, row)
    await apply(dict(opened, uTime='1200'))
    await apply(dict(opened, tradeId='20', uTime='1200'))
    assert controller._reduction_venue() == (0, 0)
    await apply(reopened)
    assert controller._reduction_venue() == (Decimal('.8'), 0)
    await apply(flat)
    assert controller._reduction_venue() == (Decimal('.8'), 0)


@pytest.mark.asyncio
@pytest.mark.parametrize('side', ['long', 'short'])
@pytest.mark.parametrize('arrival', ['during', 'after', 'reconciliation'])
@pytest.mark.parametrize('amount', ['0', '2'])
async def test_same_tick_position_disagreement_needs_a_new_signed_read(side, arrival, amount):
    controller, connector = configured()
    stamp = int(time.time() * 1000) - 1000
    await read_positions(connector, dict(position(side), uTime=str(stamp - 1)))
    private = dict(position(side, '70'), uTime=str(stamp))
    signed = dict(private, pos=amount)

    async def read(**kwargs):
        if arrival != 'after':
            await connector._process_account_position_event(private)
        return dict(code='0', data=[signed])

    connector._api_get = read
    if arrival == 'reconciliation':
        connector._confirmed_position_mode = PositionMode.HEDGE
        with pytest.raises(TimeoutError, match='superseded'):
            await connector.reconcile_position_snapshot()
    else:
        await connector._update_positions()
        if arrival == 'after':
            await connector._process_account_position_event(private)

    assert connector._poll_notifier.refresh.is_set()
    assert 'BTC-USDT' not in connector.position_snapshot_times
    assert not BalanceVerifier.position_covers_fill(
        connector, 'BTC-USDT', PositionSide[side.upper()], (stamp - 1) / 1000, 1, None, time.time(), 5)
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        controller._reduction_venue()
    await read_positions(connector, signed)
    size = Decimal(amount) / 10
    assert controller._reduction_venue() == ((size, 0) if side == 'long' else (0, size))


@pytest.mark.asyncio
@pytest.mark.parametrize('trade_id,amount,expected', [('20', '8', '.8'), ('19', '2', '.8'), ('21', '2', '.2')])
async def test_inflight_rest_matching_or_ordered_quantity_does_not_force_recheck(trade_id, amount, expected):
    controller, connector = configured()
    private = dict(position(amount='8'), uTime='1200', tradeId='20')

    async def read(**kwargs):
        await connector._process_account_position_event(private)
        return dict(code='0', data=[dict(private, pos=amount, tradeId=trade_id)])

    connector._api_get = read
    await connector._update_positions()
    assert not connector._poll_notifier.refresh.is_set()
    assert controller._reduction_venue() == (Decimal(expected), 0)


@pytest.mark.asyncio
@pytest.mark.parametrize('side', ['long', 'short'])
@pytest.mark.parametrize('source', ['rest', 'stream', 'reconciliation'])
@pytest.mark.parametrize('invalid', ['microseconds', 'future', 'bad', '0'])
async def test_invalid_position_time_cannot_authorize_fills_or_fence_a_valid_close(side, source, invalid):
    controller, connector = configured()
    stamp = int(time.time() * 1000) - 3000
    initial = dict(position(side), uTime=str(stamp), tradeId='10')
    await read_positions(connector, initial)
    invalid_time = {'microseconds': str(stamp * 1000), 'future': str(stamp + 60000)}.get(invalid, invalid)
    bad = dict(initial, pos='70', uTime=invalid_time, tradeId='99')
    if source == 'stream':
        async def feed():
            yield {'arg': {'channel': 'positions'}, 'data': [bad]}

        connector._iter_user_event_queue = feed
        await connector._user_stream_event_listener()
        assert connector._poll_notifier.refresh.is_set()
    elif source == 'reconciliation':
        connector._confirmed_position_mode = PositionMode.HEDGE
        connector._api_get = AsyncMock(return_value=dict(code='0', data=[bad]))
        with pytest.raises(ValueError, match='position snapshot is invalid'):
            await connector.reconcile_position_snapshot()
    else:
        await read_positions(connector, bad)

    assert list(connector.position_update_ms.values()) == [stamp]
    assert [abs(p.amount) for p in connector.account_positions.values()] == [Decimal('.2')]
    assert not BalanceVerifier.position_covers_fill(
        connector, 'BTC-USDT', PositionSide[side.upper()], (stamp + 1000) / 1000, 1, None, time.time(), 5)
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        controller._reduction_venue()
    await read_positions(connector, dict(initial, pos='0', uTime=str(stamp + 2000), tradeId='11'))
    assert controller._reduction_venue() == (0, 0)


@pytest.mark.asyncio
async def test_position_clock_skew_boundary_during_mode_revalidation(monkeypatch):
    controller, connector = configured()
    now = int(time.time())
    monkeypatch.setattr(okx_account_observations, 'time', SimpleNamespace(time=lambda: now))
    limit = now * 1000 + okx_account_observations.WALLET_CLOCK_TOLERANCE_MS
    leg = dict(position(), uTime=str(limit))
    await read_positions(connector, leg)
    assert controller._reduction_venue() == (Decimal('.2'), 0)
    await connector._process_account_position_event(dict(position('net'), uTime=str(limit - 1)))
    with pytest.raises(ValueError, match='timestamp'):
        await connector._process_account_position_event(dict(leg, pos='70', uTime=str(limit + 1)))
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        controller._reduction_venue()
    await read_positions(connector, leg)
    assert controller._reduction_venue() == (Decimal('.2'), 0)


@pytest.mark.asyncio
@pytest.mark.parametrize('side', ['long', 'short'])
@pytest.mark.parametrize('source', ['stream', 'rest'])
async def test_bad_clock_requires_signed_positions_before_private_replay_can_restore_risk(side, source):
    controller, connector = configured()
    stamp = int(time.time() * 1000) - 1000
    row = dict(position(side), uTime=str(stamp), tradeId='20')
    other = dict(position('short' if side == 'long' else 'long'), uTime=str(stamp), tradeId='19')
    await read_positions(connector, row, other)
    bad = dict(row, pos='0', uTime='bad', tradeId='21')
    if source == 'stream':
        with pytest.raises(ValueError, match='timestamp'):
            await connector._process_account_position_event(bad)
    else:
        await read_positions(connector, bad, other)

    for event in (row, other):
        await connector._process_account_position_event(event)
    assert not BalanceVerifier.position_covers_fill(
        connector, 'BTC-USDT', PositionSide[side.upper()], stamp / 1000, 1, 20, time.time(), 5)
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        controller._reduction_venue()

    closed = dict(bad, uTime=str(stamp + 1))
    await read_positions(connector, closed, other)
    assert controller._reduction_venue() == ((0, Decimal('.2')) if side == 'long' else (Decimal('.2'), 0))
    await connector._process_account_position_event(dict(row, uTime=str(stamp + 2), tradeId='22'))
    assert controller._reduction_venue() == (Decimal('.2'), Decimal('.2'))


@pytest.mark.asyncio
async def test_new_private_change_during_clock_recheck_fences_old_read_without_starving_on_replays():
    controller, connector = configured()
    leg = dict(position(), uTime='1100', tradeId='20')
    await read_positions(connector, leg)
    with pytest.raises(ValueError, match='timestamp'):
        await connector._process_account_position_event(dict(leg, uTime='bad'))
    newer = dict(leg, uTime='1200', tradeId='21', pos='5')

    async def read(**kwargs):
        await connector._process_account_position_event(newer)
        return dict(code='0', data=[leg])

    connector._api_get = read
    await connector._update_positions()
    await read_positions(connector, leg)
    assert 'BTC-USDT' not in connector.position_snapshot_times
    assert not connector.position_fill_confirmations
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        controller._reduction_venue()

    async def confirm(**kwargs):
        await connector._process_account_position_event(newer)
        return dict(code='0', data=[newer])

    connector._api_get = confirm
    await connector._update_positions()
    assert controller._reduction_venue() == (Decimal('.5'), 0)
    assert 'BTC-USDT' in connector.position_snapshot_times


@pytest.mark.asyncio
@pytest.mark.parametrize('side', ['long', 'short'])
@pytest.mark.parametrize('malformed', [dict(pos='NaN'), dict(avgPx='bad')])
async def test_failed_private_parse_revokes_startup_proof(side, malformed):
    _, connector = configured()
    connector._confirmed_position_mode = PositionMode.HEDGE
    connector._api_get = AsyncMock(return_value=dict(code='0', data=[]))
    proof = await connector.reconcile_position_snapshot()
    assert connector.position_snapshot_is_current(proof)
    with pytest.raises((ValueError, ArithmeticError)):
        await connector._process_account_position_event(dict(position(side), uTime='1200', **malformed))
    assert not connector.position_snapshot_is_current(proof)
    assert connector._poll_notifier.refresh.is_set()
    assert connector.position_snapshot_is_current(await connector.reconcile_position_snapshot())


@pytest.mark.asyncio
@pytest.mark.parametrize('side', ['long', 'short'])
@pytest.mark.parametrize('transport', ['rest', 'stream'])
@pytest.mark.parametrize('numbered', [True, False])
async def test_isolated_omission_rejects_replay_but_allows_a_new_open(side, transport, numbered):
    controller, connector = configured()
    original = dict(position(side), uTime='1200', mgnMode='isolated', posId='101')
    if numbered:
        original['tradeId'] = '20'
    await read_positions(connector, original)
    await read_positions(connector)
    assert controller._exposure() == (0, 0)
    apply = connector._process_account_position_event if transport == 'stream' else lambda row: read_positions(connector, row)
    await apply(original)
    assert controller._exposure() == (0, 0)
    assert not connector._poll_notifier.refresh.is_set()
    await apply(dict(original, tradeId='21') if numbered else dict(original, uTime='1201'))
    assert controller._exposure() == ((Decimal('.2'), 0) if side == 'long' else (0, Decimal('.2')))
    assert controller._reduction_venue() == (0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize('margin', ['cross', 'isolated'])
@pytest.mark.parametrize('reopened', [False, True])
async def test_signed_recheck_orders_omitted_and_reopened_legs_by_their_own_clock(margin, reopened):
    controller, connector = configured()
    leg = dict(position(), uTime='1100', mgnMode=margin, posId='101', tradeId='20')
    await read_positions(connector, leg)
    await read_positions(connector)
    with pytest.raises(ValueError, match='timestamp'):
        await connector._process_account_position_event(dict(leg, uTime='bad'))
    newer = dict(leg, uTime='1200', pos='5', tradeId='21')
    await connector._process_account_position_event(newer)
    await read_positions(connector, *([newer] if reopened else []))
    assert 'BTC-USDT' in connector.position_snapshot_times
    await read_positions(connector, newer)
    assert controller._exposure() == (Decimal('.5') if reopened else 0, 0)
    await read_positions(connector, dict(newer, tradeId='22', pos='3'))
    assert controller._exposure() == (Decimal('.3'), 0)


@pytest.mark.asyncio
async def test_invalid_private_quantity_at_same_tick_invalidates_the_inflight_read():
    controller, connector = configured()
    leg = dict(position(), uTime='1100')
    await read_positions(connector, leg)

    async def read(**kwargs):
        with pytest.raises(ValueError):
            await connector._process_account_position_event(dict(leg, pos='NaN'))
        return dict(code='0', data=[dict(leg, uTime='1200')])

    connector._api_get = read
    await connector._update_positions()
    assert 'BTC-USDT' not in connector.position_snapshot_times
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        controller._reduction_venue()
    await read_positions(connector, leg)
    assert controller._reduction_venue() == (Decimal('.2'), 0)


@pytest.mark.asyncio
async def test_invalid_private_clock_fences_a_read_started_before_the_fault():
    controller, connector = configured()
    initial = dict(position(), uTime='1000')
    await read_positions(connector, initial)

    async def read(**kwargs):
        with pytest.raises(ValueError, match='timestamp'):
            await connector._process_account_position_event(dict(initial, uTime='bad'))
        return dict(code='0', data=[dict(initial, uTime='1200', pos='7')])

    connector._api_get = read
    await connector._update_positions()
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        controller._reduction_venue()
    await read_positions(connector, dict(initial, uTime='1100', pos='0'))
    assert controller._reduction_venue() == (0, 0)


@pytest.mark.asyncio
async def test_conflicting_same_ms_hedge_quantities_fence_inflight_rest_and_wait_for_fresh_proof():
    controller, connector = configured()
    await read_positions(connector, dict(position(amount='2'), uTime='1000'))
    opened = dict(position(amount='8'), uTime='2000')
    flat = dict(opened, pos='0')
    await connector._process_account_position_event(opened)
    assert controller._reduction_venue() == (Decimal('.8'), 0)
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(**kwargs):
        entered.set()
        await release.wait()
        return dict(code='0', data=[opened])

    connector._api_get = delayed
    pending = asyncio.create_task(connector._update_positions())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await connector._process_account_position_event(flat)
        assert connector._poll_notifier.refresh.is_set()
        with pytest.raises(ValueError, match='reduction_position_unavailable'):
            controller._reduction_venue()
    finally:
        release.set()
        await pending
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        controller._reduction_venue()
    await connector._process_account_position_event(opened)
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        controller._reduction_venue()
    await read_positions(connector, flat)
    assert controller._reduction_venue() == (0, 0)


@pytest.mark.asyncio
async def test_hedge_conflict_does_not_restore_capacity_from_an_older_trade():
    controller, connector = configured()
    await read_positions(connector, dict(position(amount='2'), uTime='1200', tradeId='20'))
    await connector._process_account_position_event(dict(position(amount='1'), uTime='1200'))
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        controller._reduction_venue()

    stale = dict(position(amount='8'), uTime='1200', tradeId='19')
    await connector._process_account_position_event(stale)
    await read_positions(connector, stale)
    assert [entry.amount for entry in connector.account_positions.values()] == [Decimal('.2')]
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        controller._reduction_venue()

    await read_positions(connector, dict(stale, tradeId='21'))
    assert controller._reduction_venue() == (Decimal('.8'), 0)


@pytest.mark.asyncio
async def test_signed_position_omission_cannot_be_undone_by_an_equal_trade_id():
    controller, connector = configured()
    opened = dict(position(amount='8'), uTime='1200', tradeId='20')
    await read_positions(connector, opened)
    await read_positions(connector)
    absence = dict(connector.position_absence_times)

    await read_positions(connector, opened)
    assert controller._reduction_venue() == (0, 0)
    assert connector.position_absence_times[('BTC-USDT', PositionSide.LONG)] == absence[('BTC-USDT', PositionSide.LONG)]

    await read_positions(connector, dict(opened, tradeId='21'))
    assert controller._reduction_venue() == (Decimal('.8'), 0)


@pytest.mark.asyncio
async def test_invalid_peer_snapshot_keeps_absence_ordering_until_fresh_read():
    controller, connector = configured()
    stale_long = dict(position('long', '2'), uTime='1200', tradeId='20')
    await read_positions(connector, stale_long)
    await read_positions(connector)
    assert controller._reduction_venue() == (0, 0)

    await read_positions(connector, dict(position('short', '2'), uTime='1201', avgPx='NaN'))
    await read_positions(connector, stale_long)
    assert not connector.account_positions
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        controller._reduction_venue()
    await read_positions(connector)
    assert controller._reduction_venue() == (0, 0)


@pytest.mark.asyncio
async def test_conflict_keeps_the_newest_private_trade_until_signed_confirmation():
    controller, connector = configured()
    await read_positions(connector, dict(position(amount='2'), uTime='1200', tradeId='20'))
    await connector._process_account_position_event(dict(position(amount='1'), uTime='1200'))
    await connector._process_account_position_event(dict(position(amount='0'), uTime='1200', tradeId='22'))
    # A subsequent undated trade ID must not erase the newer numbered observation.
    await connector._process_account_position_event(dict(position(amount='1'), uTime='1200'))

    await read_positions(connector, dict(position(amount='8'), uTime='1200', tradeId='21'))
    assert [entry.amount for entry in connector.account_positions.values()] == [Decimal('.2')]
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        controller._reduction_venue()

    await read_positions(connector, dict(position(amount='0'), uTime='1200', tradeId='22'))
    assert controller._reduction_venue() == (0, 0)


@pytest.mark.asyncio
async def test_same_millisecond_reopen_without_trade_ids_requires_a_signed_position_read():
    controller, connector = configured()
    before = dict(position(amount='8'), uTime='1199')
    flat = dict(before, pos='0', uTime='1200')
    reopened = dict(before, uTime='1200')
    await read_positions(connector, before)
    await read_positions(connector, flat)
    await connector._process_account_position_event(reopened)
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        controller._reduction_venue()
    await read_positions(connector, reopened)
    assert controller._reduction_venue() == (Decimal('.8'), 0)
    await connector._process_account_position_event(flat)
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        controller._reduction_venue()
    await read_positions(connector, reopened)
    assert controller._reduction_venue() == (Decimal('.8'), 0)


@pytest.mark.asyncio
@pytest.mark.parametrize('delayed', ['ws', 'rest'])
async def test_older_position_cannot_reduce_close_capacity_or_revive_a_closed_leg(delayed):
    controller, connector = configured()
    newest = dict(position(amount='8'), uTime='1200')
    older = dict(position(amount='2'), uTime='1100')

    async def apply(row, transport):
        if transport == 'ws':
            await connector._process_account_position_event(row)
        else:
            connector._api_get = AsyncMock(return_value={'code': '0', 'data': [row]})
            await connector._update_positions()

    await apply(newest, 'rest')
    if delayed == 'rest':
        await apply(newest, 'ws')
    observed = dict(connector.position_observations)
    await apply(older, delayed)
    assert controller._reduction_view().decide(TradeType.SELL).available == Decimal('.8')
    assert connector.position_observations == observed
    await apply(dict(position(amount='0'), uTime='1300'), 'rest')
    await apply(newest, delayed)
    assert controller._reduction_venue() == (0, 0)
    await apply(dict(older, uTime='1400'), delayed)
    assert controller._reduction_venue() == (Decimal('.2'), 0)


@pytest.mark.asyncio
async def test_newer_dated_rest_leg_can_follow_inflight_private_update():
    controller, connector = configured()

    async def read(**kwargs):
        await connector._process_account_position_event(dict(position(amount='2'), uTime='1100'))
        return {'code': '0', 'data': [dict(position(amount='8'), uTime='1200')]}

    connector._api_get = AsyncMock(side_effect=read)
    await connector._update_positions()
    assert controller._reduction_view().decide(TradeType.SELL).available == Decimal('.8')


@pytest.mark.asyncio
async def test_rest_can_update_an_independent_hedge_leg_while_private_long_advances():
    controller, connector = configured()

    async def read(**kwargs):
        await connector._process_account_position_event(dict(position(amount='8'), uTime='1300'))
        return {'code': '0', 'data': [dict(position(amount='2'), uTime='1200'),
                                      dict(position('short', '4'), uTime='1200')]}

    connector._api_get = AsyncMock(side_effect=read)
    await connector._update_positions()
    assert controller._reduction_venue() == (Decimal('.8'), Decimal('.4'))

    async def read_without_short(**kwargs):
        await connector._process_account_position_event(dict(position(amount='8'), uTime='1400'))
        return {'code': '0', 'data': [dict(position(amount='2'), uTime='1200')]}

    connector._api_get = AsyncMock(side_effect=read_without_short)
    await connector._update_positions()
    assert controller._reduction_venue() == (Decimal('.8'), 0)


@pytest.mark.asyncio
async def test_full_omission_rejects_replayed_open_leg_until_a_newer_update():
    controller, connector = configured()
    row = dict(position(amount='8'), uTime='1200')
    await connector._process_account_position_event(row)
    connector._api_get = AsyncMock(return_value={'code': '0', 'data': []})
    await connector._update_positions()
    absence = dict(connector.position_absence_times)
    await connector._process_account_position_event(row)
    assert connector.position_absence_times == absence
    assert controller._reduction_venue() == (0, 0)
    await connector._process_account_position_event(dict(row, uTime='1201'))
    assert controller._reduction_venue() == (Decimal('.8'), 0)


@pytest.mark.asyncio
async def test_malformed_newer_private_leg_cannot_be_confirmed_by_inflight_older_rest():
    controller, connector = configured()
    row = dict(position(amount='8'), uTime='1100')
    await connector._process_account_position_event(row)

    async def read(**kwargs):
        with pytest.raises(ValueError):
            await connector._process_account_position_event(dict(row, pos='NaN', uTime='1400'))
        return {'code': '0', 'data': [dict(row, pos='2', uTime='1200')]}

    connector._api_get = AsyncMock(side_effect=read)
    await connector._update_positions()
    assert next(iter(connector.account_positions.values())).amount == Decimal('.8')
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        controller._reduction_venue()
    await connector._process_account_position_event(dict(row, pos='2', uTime='1500'))
    assert controller._reduction_venue() == (Decimal('.2'), 0)


@pytest.mark.asyncio
@pytest.mark.parametrize('stamp', [None, '1000'])
async def test_perpetual_fill_handoff_waits_for_the_exchange_position_time(stamp):
    controller, connector = configured()
    fill_at = time.time() - 1
    executor = SimpleNamespace(config=SimpleNamespace(side=TradeType.BUY))
    row = position()
    if stamp:
        row['uTime'] = stamp
    connector._api_get = AsyncMock(return_value={'code': '0', 'data': [row]})
    await connector._update_positions()
    assert not controller._entry_account_covers_fill(executor, fill_at)
    await connector._process_account_position_event(dict(row, uTime=str(int(fill_at * 1000) + 1)))
    assert controller._entry_account_covers_fill(executor, fill_at)


@pytest.mark.asyncio
@pytest.mark.parametrize('side', ['long', 'short'])
async def test_ws_racing_rest_preserves_changed_leg_and_proves_only_its_absent_peer(side):
    controller, connector = configured()
    entered, release = asyncio.Event(), asyncio.Event()
    old_snapshot = connector.position_snapshot_times['BTC-USDT']

    async def response(**kwargs):
        entered.set()
        await release.wait()
        return {'code': '0', 'data': [position(side, amount='1')]}

    connector._api_get = AsyncMock(side_effect=response)
    task = asyncio.create_task(connector._update_positions())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        await connector._process_account_position_event(position(side, amount='2'))
        release.set()
        await asyncio.wait_for(task, 1)
        assert connector.position_snapshot_times['BTC-USDT'] == old_snapshot
        assert abs(next(iter(connector.account_positions.values())).amount) == Decimal('.2')
        expected = (Decimal('.2'), Decimal('0')) if side == 'long' else (Decimal('0'), Decimal('.2'))
        assert controller._reduction_venue() == expected
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_native_position_reads_are_serialized_across_callers():
    _, connector = configured()
    entered, release = asyncio.Event(), asyncio.Event()
    active = peak = 0

    async def response(**kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        entered.set()
        try:
            await release.wait()
            return {'code': '0', 'data': []}
        finally:
            active -= 1

    connector._api_get = AsyncMock(side_effect=response)
    tasks = [asyncio.create_task(connector._update_positions())]
    try:
        await asyncio.wait_for(entered.wait(), 1)
        tasks.append(asyncio.create_task(connector._update_positions()))
        for _ in range(10):
            await asyncio.sleep(0)
        assert active == peak == 1
        release.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 1)
        assert active == 0 and connector._api_get.await_count == 2
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('amount', ['0', '2'])
async def test_ws_for_the_absent_leg_invalidates_old_and_inflight_absence_proof(amount):
    controller, connector = configured()
    await connector._process_account_position_event(position())
    key = ('BTC-USDT', PositionSide.SHORT)
    connector.position_absence_times[key] = time.time()
    entered, release = asyncio.Event(), asyncio.Event()

    async def response(**kwargs):
        entered.set()
        await release.wait()
        return {'code': '0', 'data': [position()]}

    connector._api_get = AsyncMock(side_effect=response)
    task = asyncio.create_task(connector._update_positions())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        await connector._process_account_position_event(position('short', amount))
        assert key not in connector.position_absence_times
        release.set()
        await asyncio.wait_for(task, 1)
        assert key not in connector.position_absence_times
        if amount == '0':
            with pytest.raises(ValueError, match='reduction_position_unavailable'):
                controller._reduction_venue()
        else:
            assert controller._reduction_venue() == (Decimal('.2'), Decimal('.2'))
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_nonzero_rest_leg_replaces_its_prior_absence_proof():
    controller, connector = configured()
    key = ('BTC-USDT', PositionSide.SHORT)
    connector.position_absence_times[key] = time.time()
    connector._api_get = AsyncMock(return_value={'code': '0', 'data': [position('short')]})
    await connector._update_positions()
    assert key not in connector.position_absence_times
    assert controller._reduction_venue() == (Decimal('0'), Decimal('.2'))


@pytest.mark.asyncio
@pytest.mark.parametrize('response', [
    {'code': '1', 'data': []}, {'data': []}, {'code': '0', 'data': {}},
    {'code': '0', 'data': [position(), position()]},
    {'code': '0', 'data': [dict(position(), instId='ETH-USDT-SWAP')]},
    {'code': '0', 'data': [dict(position(), posSide='net')]},
    {'code': '0', 'data': [dict(position(), mgnMode='isolated')]},
    {'code': '0', 'data': [dict(position(), pos='NaN')]},
    OSError('positions unavailable'),
])
async def test_failed_or_incomplete_responses_cannot_prove_an_absent_leg(response):
    controller, connector = configured()
    connector._api_get = AsyncMock(side_effect=response) if isinstance(response, Exception) else AsyncMock(return_value=response)
    try:
        await connector._update_positions()
    except (KeyError, ValueError, TypeError, ArithmeticError):
        pass  # Preserve the native parser's rejection of malformed responses.
    assert not connector.position_absence_times
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        controller._reduction_venue()


@pytest.mark.asyncio
@pytest.mark.parametrize('offset', [-11, 1])
async def test_fresh_pair_timestamp_cannot_hide_stale_or_future_absence_evidence(offset):
    controller, connector = configured()
    await connector._process_account_position_event(position())
    connector.position_snapshot_times['BTC-USDT'] = time.time()
    connector.position_absence_times['BTC-USDT', PositionSide.SHORT] = time.time() + offset
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        controller._reduction_venue()
    assert controller.request_reduction_position_refresh()


@pytest.mark.asyncio
async def test_net_position_event_invalidates_both_hedge_absence_proofs():
    controller, connector = configured()
    connector._api_get = AsyncMock(return_value={'code': '0', 'data': []})
    await connector._update_positions()
    assert len(connector.position_absence_times) == 2
    await connector._process_account_position_event(dict(position(), posSide='net'))
    assert not connector.position_absence_times
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        controller._reduction_venue()
    assert connector._poll_notifier.refresh.is_set()
    assert not controller.request_reduction_position_refresh()  # The conflict already requested the signed read.


@pytest.mark.asyncio
@pytest.mark.parametrize('transport', ['rest', 'ws'])
async def test_net_row_cannot_replace_a_hedge_position_or_authorize_a_close(transport):
    controller, connector = configured()
    hedge = dict(position(amount='2'), uTime='1100')
    await read_positions(connector, hedge)
    assert controller._reduction_venue() == (Decimal('.2'), 0)
    net = dict(hedge, posSide='net', pos='8', uTime='1200')
    if transport == 'rest':
        await read_positions(connector, net)
    else:
        await connector._process_account_position_event(net)
    assert [p.amount for p in connector.account_positions.values()] == [Decimal('.2')]
    assert not connector.position_absence_times and not connector.position_fill_confirmations
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        controller._reduction_view().decide(TradeType.SELL)
    await read_positions(connector, dict(hedge, pos='3', uTime='1300'))
    assert controller._reduction_venue() == (Decimal('.3'), 0)


@pytest.mark.asyncio
async def test_only_a_new_hedge_read_can_reaffirm_unchanged_positions_after_a_net_push():
    controller, connector = configured()
    hedge = dict(position(amount='2'), uTime='1100')
    await read_positions(connector, hedge)

    async def old_read(**kwargs):
        await connector._process_account_position_event(dict(hedge, posSide='net', pos='8', uTime='1300'))
        return {'code': '0', 'data': [dict(hedge, pos='3', uTime='1200')]}

    connector._api_get = old_read
    await connector._update_positions()
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        controller._reduction_venue()
    await read_positions(connector, hedge)
    assert controller._reduction_venue() == (Decimal('.2'), 0)


@pytest.mark.asyncio
@pytest.mark.parametrize('repeat_ms, repeat_size, expected_reads', [
    ('1200', '8', 1), ('1100', '8', 1), ('1400', '8', 2), ('1200', '9', 2), (None, '8', 2)])
async def test_net_replay_does_not_strand_hedge_revalidation(repeat_ms, repeat_size, expected_reads):
    ctl, connector = configured()
    hedge = dict(position(amount='3'), uTime='1300')
    net = dict(position('net', '8'), uTime='1200')
    await connector._process_account_position_event(net)
    reads = 0

    async def signed(**kwargs):
        nonlocal reads
        reads += 1
        if reads == 1:
            await connector._process_account_position_event(dict(net, uTime=repeat_ms, pos=repeat_size))
        return {'code': '0', 'data': [hedge]}

    connector._api_get = signed
    await connector._status_polling_loop_fetch_updates(confirmation_only=True)
    assert reads == expected_reads
    assert ctl._reduction_venue() == (Decimal('.3'), 0)
    await connector._process_account_position_event(dict(net, uTime=repeat_ms or '1200', pos=repeat_size))
    assert ctl._reduction_venue() == (Decimal('.3'), 0)
    assert not connector._poll_notifier.refresh.is_set()
    await connector._process_account_position_event(dict(net, uTime='1500'))
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        ctl._reduction_venue()
    assert connector._poll_notifier.refresh.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid', ['missing-code', 'object', 'null-code', 'rejected'])
@pytest.mark.parametrize('amount', ['70', '0'])
async def test_incomplete_position_read_cannot_replace_exposure_or_confirm_a_fill(invalid, amount):
    controller, connector = configured()
    await read_positions(connector, dict(position(), uTime='1000', tradeId='9'))
    assert controller._reduction_venue() == (Decimal('.2'), 0)
    row = dict(position(amount=amount), uTime='1200', tradeId='10')
    response = {'missing-code': dict(data=[row]), 'object': dict(code='0', data=row),
                'null-code': dict(code=None, data=[row]), 'rejected': dict(code='1', data=[row])}[invalid]
    connector._api_get = AsyncMock(return_value=response)
    with pytest.raises(ValueError, match='position snapshot is invalid'):
        await connector._read_account_swap_positions()
    await connector._update_positions()
    assert [p.amount for p in connector.account_positions.values()] == [Decimal('.2')]
    assert not BalanceVerifier.position_covers_fill(
        connector, 'BTC-USDT', PositionSide.LONG, 1.2, 1, 10, time.time(), 5)
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        controller._reduction_venue()
    await read_positions(connector, dict(position(amount='3'), uTime='1100', tradeId='10'))
    assert controller._reduction_venue() == (Decimal('.3'), 0)


@pytest.mark.asyncio
async def test_ambiguous_signed_hedge_snapshot_cannot_reuse_previous_absence():
    controller, connector = configured()
    hedge = position(amount='2')
    await read_positions(connector, hedge)
    await read_positions(connector, hedge, dict(hedge, pos='8'))
    assert [p.amount for p in connector.account_positions.values()] == [Decimal('.2')]
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        controller._reduction_venue()


@pytest.mark.asyncio
@pytest.mark.parametrize('missing_first', [True, False])
async def test_missing_contract_size_does_not_discard_another_markets_snapshot(missing_first):
    controller, connector = configured()
    await read_positions(connector, dict(position(), uTime='1000'))
    connector.trading_pairs.insert(0 if missing_first else 1, 'ETH-USDT')

    async def snapshots(*, params, **kwargs):
        return {'code': '0', 'data': [dict(position(amount='7'), instId=params['instId'], uTime='1200')]}

    connector._api_get = snapshots
    await connector._update_positions()
    assert controller._reduction_venue() == (Decimal('.7'), 0)
    assert 'ETH-USDT' not in connector.position_snapshot_times
    assert ('ETH-USDT', PositionSide.SHORT) not in connector.position_absence_times
    connector._contract_sizes['ETH-USDT'] = Decimal('.01')
    await connector._update_positions()
    assert {p.trading_pair: p.amount for p in connector.account_positions.values()} == {
        'BTC-USDT': Decimal('.7'), 'ETH-USDT': Decimal('.07')}


@pytest.mark.asyncio
async def test_same_fill_can_retry_positions_while_a_native_history_read_is_busy(monkeypatch):
    controller, connector = configured()
    now = 1081
    monkeypatch.setattr(time, 'time', lambda: now)
    controller.market_data_provider.time.side_effect = lambda: now
    connector._user_stream_tracker = SimpleNamespace(last_recv_time=now)
    connector.tick(now)
    connector._poll_notifier.clear()
    received = time.monotonic_ns()
    executor = SimpleNamespace(config=SimpleNamespace(side=TradeType.BUY))
    release = asyncio.Event()
    reads = asyncio.Queue()
    connector._api_get = AsyncMock(side_effect=[
        {'code': '0', 'data': [dict(position(), uTime='1080999', tradeId='20')]},
        {'code': '0', 'data': [dict(position(amount='3'), uTime='1081000', tradeId='21')]}])
    update_positions = connector._update_positions

    async def observe_read():
        await update_positions()
        key = connector._perpetual_trading.position_key('BTC-USDT', PositionSide.LONG)
        reads.put_nowait(connector.position_fill_confirmations[key].trade_id)

    monkeypatch.setattr(connector, '_update_positions', observe_read)
    connector._update_trade_history = AsyncMock(side_effect=release.wait)
    for name in ('_update_order_status', '_update_balances', '_update_time_synchronizer'):
        monkeypatch.setattr(connector, name, AsyncMock())
    assert not controller._entry_account_covers_fill(executor, 1081, received, 21)
    connector._poll_notifier.set()  # A regular poll is also due.
    poll = asyncio.create_task(connector._status_polling_loop())
    try:
        assert await asyncio.wait_for(reads.get(), 2) == 20
        for now in range(1082, 1086):
            assert not controller._entry_account_covers_fill(executor, 1081, received, 21)
            connector.tick(now)
        assert await asyncio.wait_for(reads.get(), 2) == 21
        assert controller._entry_account_covers_fill(executor, 1081, received, 21)
        connector._update_trade_history.assert_awaited_once()
        assert not connector._poll_notifier.is_set()
        assert not release.is_set()
    finally:
        poll.cancel()
        await asyncio.gather(poll, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancelled_rest_read_releases_serialization_without_publishing_absence():
    controller, connector = configured()
    entered, canceled = asyncio.Event(), asyncio.Event()

    async def response(**kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            canceled.set()

    connector._api_get = AsyncMock(side_effect=response)
    task = asyncio.create_task(connector._update_positions())
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert canceled.is_set() and not connector.position_absence_times
    connector._api_get = AsyncMock(return_value={'code': '0', 'data': []})
    await asyncio.wait_for(connector._update_positions(), 1)
    assert controller._reduction_venue() == (Decimal('0'), Decimal('0'))


@pytest.mark.asyncio
@pytest.mark.parametrize('malformed', [
    dict(position(), pos='NaN'),
    {key: value for key, value in position().items() if key != 'pos'},
])
async def test_failed_ws_application_cannot_reuse_a_fresh_old_position_observation(malformed):
    controller, connector = configured()
    await connector._process_account_position_event(position())
    connector._api_get = AsyncMock(return_value={'code': '0', 'data': [position()]})
    await connector._update_positions()
    entered, release = asyncio.Event(), asyncio.Event()

    async def response(**kwargs):
        entered.set()
        await release.wait()
        return {'code': '0', 'data': [position()]}

    connector._api_get = AsyncMock(side_effect=response)
    task = asyncio.create_task(connector._update_positions())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        with pytest.raises((ValueError, KeyError)):
            await connector._process_account_position_event(malformed)
        release.set()
        await asyncio.wait_for(task, 1)
        assert next(iter(connector.account_positions.values())).amount == Decimal('.2')
        assert ('BTC-USDT', PositionSide.SHORT) in connector.position_absence_times
        with pytest.raises(ValueError, match='reduction_position_unavailable'):
            controller._reduction_venue()
        assert connector._poll_notifier.refresh.is_set()
        assert not controller.request_reduction_position_refresh()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_invalid_eth_preserves_btc_close_from_same_private_frame():
    _, connector = configured()
    btc = dict(position(amount='2'), uTime='1000')
    await read_positions(connector, btc)
    connector.trading_pairs.append('ETH-USDT')
    eth = dict(position(amount='3'), instId='ETH-USDT-SWAP', uTime='1100')
    closed = dict(btc, pos='0', uTime='1200')

    async def feed():
        yield {'arg': {'channel': 'positions'}, 'data': [eth, closed]}

    connector._iter_user_event_queue = feed
    connector._sleep = AsyncMock()
    await connector._user_stream_event_listener()
    connector._sleep.assert_not_awaited()
    assert not connector.account_positions


@pytest.mark.asyncio
async def test_pre_conflict_hedge_messages_cannot_reinstate_stale_authority():
    ctl, connector = configured()
    rows = [dict(position('long', '2'), uTime='1000', tradeId='30'),
            dict(position('short', '1'), uTime='1000', tradeId='31')]
    await read_positions(connector, *rows)
    assert ctl._reduction_venue() == (Decimal('.2'), Decimal('.1'))
    await connector._process_account_position_event(dict(position('net', '0'), uTime='2000'))
    with pytest.raises(ValueError):
        ctl._reduction_venue()
    for row in rows:
        await connector._process_account_position_event(dict(row))
    with pytest.raises(ValueError):
        ctl._reduction_venue()
    await read_positions(connector, *rows)
    assert ctl._reduction_venue() == (Decimal('.2'), Decimal('.1'))


@pytest.mark.asyncio
async def test_history_page_exact_lookups_skip_cached_order_traversal():
    from cachetools import TTLCache

    _, connector = configured()

    class CountRows(TTLCache):
        visited = 0

        def items(self):
            for row in super().items():
                self.visited += 1
                yield row

    cache = CountRows(maxsize=1000, ttl=60)
    for i in range(1000):
        cache[str(i)] = object()
    connector._order_tracker._cached_orders = cache
    bills = [dict(billId=str(1000 - i), tradeId=str(1000 - i), ts='1700000000100', clOrdId='')
             for i in range(100)]
    connector._api_get = AsyncMock(side_effect=[dict(code='0', data=bills), dict(code='0', data=[])])
    await connector._update_pair_trade_history('BTC-USDT')
    assert cache.visited == 0


@pytest.mark.asyncio
async def test_idle_fill_confirmation_only_reads_positions_until_general_poll_is_due(monkeypatch):
    _, connector = configured()
    now = 1081
    connector._user_stream_tracker = SimpleNamespace(last_recv_time=now)
    connector.tick(now)
    connector._poll_notifier.clear()
    for name in ('_update_balances', '_update_order_status', '_update_trade_history', '_update_time_synchronizer'):
        monkeypatch.setattr(connector, name, AsyncMock())
    reads = asyncio.Queue()

    async def positions():
        connector._fill_confirmation_pending = False
        reads.put_nowait(None)

    connector._update_positions = positions
    fill = time.monotonic_ns()
    poll = asyncio.create_task(connector._status_polling_loop())
    try:
        for now in (1081, 1085, 1090, 1095):
            connector._user_stream_tracker.last_recv_time = now
            connector.request_fill_confirmation(fill)
            connector.tick(now)
            await asyncio.wait_for(reads.get(), 1)
        for other in (connector._update_balances, connector._update_order_status,
                      connector._update_trade_history, connector._update_time_synchronizer):
            other.assert_not_awaited()
        connector._user_stream_tracker.last_recv_time = 1200
        connector.request_fill_confirmation(fill)
        connector.tick(1200)
        await asyncio.wait_for(reads.get(), 1)
        connector._update_trade_history.assert_awaited_once()
        connector._update_order_status.assert_awaited_once()
        connector._update_balances.assert_awaited_once()
        connector._update_time_synchronizer.assert_awaited_once()
    finally:
        poll.cancel()
        await asyncio.gather(poll, return_exceptions=True)


@pytest.mark.asyncio
async def test_close_during_hedge_revalidation_fences_stale_signed_and_replayed_private_positions():
    controller, connector = configured()
    initial = dict(position(), uTime='1000')
    await read_positions(connector, initial)
    await connector._process_account_position_event(dict(position('net', '0'), uTime='2000'))
    closed = dict(initial, pos='0', uTime='2500')

    async def delayed(**kwargs):
        await connector._process_account_position_event(closed)
        return {'code': '0', 'data': [initial]}

    connector._api_get = delayed
    await connector._update_positions()
    with pytest.raises(ValueError):
        controller._reduction_venue()
    await read_positions(connector, initial)
    with pytest.raises(ValueError):
        controller._reduction_venue()
    await read_positions(connector)
    assert controller._reduction_venue() == (0, 0)
    await connector._process_account_position_event(dict(position('short', '3'), uTime='1900'))
    assert controller._reduction_venue() == (0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('source', ['rest', 'ws'])
async def test_managed_position_progress_wakes_only_after_covering_retired_fill(monkeypatch, side, source):
    from hummingbot.core.entry_fill_guard import EntryFillEvidence, entry_fill_recheck, retain_entry_fill
    from hummingbot.strategy.strategy_v2_base import StrategyV2Base

    monkeypatch.setattr(time, 'time', lambda: 1082.)
    controller, connector = configured()
    controller._session_admitted = True
    controller.market_data_provider.connectors = {'okx_perpetual': connector}
    strategy = SimpleNamespace(connectors=controller.market_data_provider.connectors,
                               controllers={'maker': controller}, _is_stop_triggered=False, _entry_account_progress_tasks=[],
                               controller_reports_error=None, executor_orchestrator=SimpleNamespace(active_executors={}),
                               listen_to_executor_actions=asyncio.Event().wait)
    strategy._watch_entry_account_progress = StrategyV2Base._watch_entry_account_progress.__get__(strategy)
    StrategyV2Base._start_controller_tasks(strategy)
    retain_entry_fill(connector, 'BTC-USDT', side, EntryFillEvidence(1081, time.monotonic_ns(), 21))
    signal = entry_fill_recheck(connector, 'okx_perpetual', 'BTC-USDT', side)
    leg = 'long' if side == TradeType.BUY else 'short'

    async def update(stamp, identity):
        row = dict(position(leg), uTime=stamp, tradeId=identity, pTime=stamp)
        if source == 'rest':
            await read_positions(connector, row)
        else:
            await connector._process_account_position_event(row)
        await asyncio.sleep(0)

    try:
        await update('1080000', '20')
        assert not signal.is_set() and not controller._executor_progress.is_set()
        await update('1081000', '21')
        await asyncio.wait_for(signal.wait(), 1)
        assert controller._executor_progress.is_set()
        assert not controller.entry_fill_pending(connector, side)
    finally:
        tasks = [strategy.listen_to_executor_actions_task, *strategy._entry_account_progress_tasks]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
