"""Quote and fill authority must survive reordering of private position snapshots."""
import time
from decimal import Decimal
from test.hummingbot.cli.test_reduction_admission import closing_host
from test.hummingbot.connector.derivative.okx_perpetual.test_position_absence_proof import (
    configured,
    position,
    read_positions,
)
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hummingbot.cli.admin_observations import capture_reporting
from hummingbot.core.admission_snapshot import admission_snapshot
from hummingbot.core.balance_verifier import BalanceVerifier
from hummingbot.core.data_type.common import PositionSide
from hummingbot.core.order_submission_guard import session_order_scope

NOW = 1_800_000_000
PAIR = 'BTC-USDT'


@pytest.fixture
def clock(monkeypatch):
    clock = Mock(return_value=NOW)
    monkeypatch.setattr(time, 'time', clock)
    return clock


def frame(age=1, side='long', **values):
    row = dict(position(side), tradeId='55', uTime=str((NOW - 120) * 1000),
               pTime=str((NOW - age) * 1000), liqPx='81', margin='2', upl='3')
    row.update(values)
    return row


def observation(connector):
    item, = connector.position_observations.values()
    return item


@pytest.mark.asyncio
@pytest.mark.parametrize('side', ['long', 'short'])
@pytest.mark.parametrize('older_first', [False, True])
async def test_tied_position_keeps_latest_push_in_either_order(clock, side, older_first):
    _, connector = configured()
    clock.return_value = NOW - 70
    await read_positions(connector, dict(position(side), tradeId='55', uTime=frame()['uTime']))
    clock.return_value = NOW
    newer = frame(1, side)
    older = frame(65, side, liqPx='80', margin='1', upl='-4')
    for row in ((older, newer) if older_first else (newer, older)):
        await connector._process_account_position_event(row)
        clock.return_value += 1
    item = observation(connector)
    assert item['liquidation_price'] == 81 and item['margin'] == 2
    assert item['observed_at'] == NOW - 1
    core = SimpleNamespace(strategy=None, connector_manager=SimpleNamespace(connectors={'okx_perpetual': connector}))
    report, = capture_reporting(core, {})['positions']['okx_perpetual']['items']
    assert (report['liquidation_price'], report['unrealized_pnl']) == ('81', '3')
    assert not connector._poll_notifier.refresh.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('age', [1, 65])
async def test_replay_cannot_extend_fill_or_reduction_authority(clock, age):
    controller, connector = configured()
    await read_positions(connector)
    await connector._process_account_position_event(frame())
    assert controller._reduction_venue() == (Decimal('.2'), 0)
    clock.return_value += 90
    # Keep the independently verified absent leg fresh so it cannot mask a stale LONG.
    connector.position_absence_times[PAIR, PositionSide.SHORT] = clock()
    await connector._process_account_position_event(frame(age))
    assert not BalanceVerifier.position_covers_fill(
        connector, PAIR, PositionSide.LONG, NOW - 120, 1, 55, clock(), 5)
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        controller._reduction_venue()


@pytest.mark.asyncio
async def test_stale_push_before_any_signed_read_cannot_authorize_fill(clock):
    _, connector = configured()
    await connector._process_account_position_event(frame(65))
    assert not BalanceVerifier.position_covers_fill(
        connector, PAIR, PositionSide.LONG, NOW - 120, 1, 55, clock(), 5)


@pytest.mark.asyncio
@pytest.mark.parametrize('push_time', [None, '', 'bad', '0', str((NOW + 60) * 1000), frame()['pTime']])
async def test_unordered_conflict_withdraws_prices_until_refresh(clock, push_time):
    _, connector = configured()
    await connector._process_account_position_event(frame())
    before = observation(connector)['observed_at']
    clock.return_value += 1
    await connector._process_account_position_event(frame(pTime=push_time, liqPx='77'))
    item = observation(connector)
    assert item['liquidation_price'] is None
    assert item['observed_at'] == before
    assert connector._poll_notifier.refresh.is_set()
    await read_positions(connector, dict(position(), uTime=frame()['uTime'], tradeId='55', liqPx='84'))
    assert observation(connector)['liquidation_price'] == 84


@pytest.mark.asyncio
async def test_signed_refresh_fences_delayed_push_but_preserves_newer_quantity(clock):
    _, connector = configured()
    await connector._process_account_position_event(frame(65))
    await read_positions(connector, dict(position(), uTime=frame()['uTime'], tradeId='55', liqPx='84'))
    await connector._process_account_position_event(frame(20))
    assert observation(connector)['liquidation_price'] == 84
    await connector._process_account_position_event(frame(20, pos='4', tradeId='56'))
    assert next(iter(connector.account_positions.values())).amount == Decimal('.4')
    assert next(iter(connector.position_fill_confirmations.values())).trade_id == 56


@pytest.mark.asyncio
async def test_newer_push_while_rest_is_in_flight_fences_older_response(clock):
    _, connector = configured()
    await connector._process_account_position_event(frame(3))

    async def read(**kwargs):
        await connector._process_account_position_event(frame(1, liqPx='82'))
        return dict(code='0', data=[dict(position(), uTime=frame()['uTime'], tradeId='55', liqPx='83')])

    connector._api_get = read
    await connector._update_positions()
    assert observation(connector)['liquidation_price'] == 82


@pytest.mark.asyncio
async def test_reconnected_stream_cannot_replace_signed_prices_or_reconfirm_expired_close(clock):
    host, controller, venue, _, config, order = closing_host()
    _, connector = configured()
    clock.return_value = 1000
    row = dict(position(amount='10'), tradeId='42', uTime='850000', liqPx='80')
    await read_positions(connector, row)
    for field in ('account_positions', 'position_snapshot_times', 'position_observations', 'position_absence_times'):
        setattr(venue, field, getattr(connector, field))
    with session_order_scope('session', 0, level_id=config.level_id, executor=config.model_dump(mode='json')):
        assert host.mm_runtime_order_ready(venue, order)
        # Reconnecting must not grant a fresh admission from a replay.
        clock.return_value += 90
        controller.market_data_provider.time.return_value = clock()
        connector.position_absence_times[PAIR, PositionSide.SHORT] = clock()
        await connector._process_account_position_event(dict(row, pTime='999000', liqPx='78'))
        with admission_snapshot(order, dispatch=True):
            assert not host.mm_runtime_order_ready(venue, order)
            assert host.owner.mm_order_readiness_reason == 'reduction_position_unavailable'
        assert observation(connector)['liquidation_price'] == 80
        await read_positions(connector, row)
        with admission_snapshot(order, dispatch=True):
            assert host.mm_runtime_order_ready(venue, order)


@pytest.mark.asyncio
async def test_replay_does_not_supersede_signed_read_and_newer_missing_price_is_not_backfilled(clock):
    _, connector = configured()
    await connector._process_account_position_event(frame(2))

    async def read(**kwargs):
        await connector._process_account_position_event(frame(2))
        return dict(code='0', data=[dict(position(), uTime=frame()['uTime'], tradeId='55', liqPx='83')])

    connector._api_get = read
    await connector._update_positions()
    assert observation(connector)['liquidation_price'] == 83
    clock.return_value += 2
    await connector._process_account_position_event(frame(-2, liqPx=''))
    assert observation(connector)['liquidation_price'] is None


@pytest.mark.asyncio
async def test_same_push_clock_on_independent_isolated_legs_and_reopen(clock):
    _, connector = configured()
    first = frame(1, mgnMode='isolated', posId='1')
    second = dict(first, posId='2', liqPx='82')
    for row in (first, second, dict(first, pos='0', tradeId='56')):
        await connector._process_account_position_event(row)
    assert observation(connector)['liquidation_price'] == 82
    await connector._process_account_position_event(dict(first, pos='3', tradeId='57', liqPx='83'))
    await connector._process_account_position_event(first)
    assert sorted(item['liquidation_price'] for item in connector.position_observations.values()) == [82, 83]


@pytest.mark.asyncio
async def test_first_numbered_trade_cannot_rewind_a_newer_push(clock):
    _, connector = configured()
    await connector._process_account_position_event(frame(1, tradeId=''))
    await connector._process_account_position_event(frame(65, tradeId='54', liqPx='77'))
    assert observation(connector)['liquidation_price'] == 81
    assert observation(connector)['observed_at'] == NOW - 1
    assert next(iter(connector.position_fill_confirmations.values())).trade_id is None


@pytest.mark.asyncio
async def test_new_execution_without_push_clock_updates_size_but_requires_price_refresh(clock):
    _, connector = configured()
    await connector._process_account_position_event(frame())
    await connector._process_account_position_event(frame(tradeId='56', pos='5', pTime='', liqPx='88'))
    assert next(iter(connector.account_positions.values())).amount == Decimal('.5')
    assert next(iter(connector.position_fill_confirmations.values())).trade_id == 56
    assert observation(connector)['liquidation_price'] is None
    assert observation(connector)['margin'] is None
    assert connector._poll_notifier.refresh.is_set()


@pytest.mark.asyncio
async def test_invalid_push_clock_cannot_publish_unverified_new_size(clock):
    _, connector = configured()
    await connector._process_account_position_event(frame())
    await connector._process_account_position_event(frame(tradeId='56', pos='5', pTime='bad'))
    assert not connector.position_observations and connector._poll_notifier.refresh.is_set()
    await read_positions(connector, dict(position(amount='5'), tradeId='56', uTime=frame()['uTime']))
    assert next(iter(connector.account_positions.values())).amount == Decimal('.5')


@pytest.mark.asyncio
@pytest.mark.parametrize('side', ['long', 'short'])
@pytest.mark.parametrize('new_mark', ['102', None, 'NaN'])
async def test_mark_only_conflict_withdraws_the_snapshot_prices(clock, side, new_mark):
    _, connector = configured()
    await connector._process_account_position_event(frame(side=side, markPx='101'))
    await connector._process_account_position_event(frame(65, side, markPx='100'))
    assert observation(connector)['mark_price'] == 101
    await connector._process_account_position_event(frame(side=side, markPx=new_mark))
    row = observation(connector)
    assert row['observed_at'] == NOW - 1
    assert all(row[key] is None for key in ('mark_price', 'liquidation_price', 'margin'))
    assert connector._poll_notifier.refresh.is_set()
    await read_positions(connector, dict(position(side), tradeId='55', uTime=frame()['uTime'], markPx='104'))
    assert observation(connector)['mark_price'] == 104
