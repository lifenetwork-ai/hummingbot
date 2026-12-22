"""Venue proof uses native Spot/contract conversions and exact original fees."""
import asyncio
import json
import time
from contextlib import asynccontextmanager
from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative
from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
from hummingbot.core.automatic_recovery import (
    AutomaticOrderRecovery,
    observe_managed_update,
    proof_covers_local,
    read_order_proof,
)
from hummingbot.core.data_type.common import OrderType, PositionAction, PositionMode, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, OrderUpdate
from hummingbot.core.order_submission_guard import SubmissionBlocked


def venue(perpetual):
    connector = OkxPerpetualDerivative(trading_pairs=['BTC-USDT'], trading_required=False) if perpetual else OkxExchange(
        okx_api_key='offline', okx_secret_key='offline', okx_passphrase='offline', trading_pairs=['BTC-USDT'], trading_required=False)
    if perpetual:
        connector._contract_sizes['BTC-USDT'] = Decimal('.01')
    order = InFlightOrder('client', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal('.1'),
                          1700000000, Decimal(100), position=PositionAction.OPEN if perpetual else PositionAction.NIL)
    status = dict(clOrdId='client', ordId='venue', instId='BTC-USDT-SWAP' if perpetual else 'BTC-USDT',
                  side='buy', posSide='long' if perpetual else 'net', ordType='post_only', px='100',
                  sz='10' if perpetual else '.1', accFillSz='10' if perpetual else '.1',
                  state='filled', uTime='1700000001000')
    fill = dict(tradeId='trade', billId='bill', ordId='venue', instId=status['instId'], side='buy',
                posSide=status['posSide'], fillPx='100', fillSz=status['sz'],
                fee='-.0001234567890123456789', feeCcy='USDT', ts='1700000001000')
    connector._request_order_update = AsyncMock(side_effect=lambda *a, **k: {'code': '0', 'data': [deepcopy(status)]})
    connector._request_order_fills = AsyncMock(side_effect=lambda *a, **k: {'code': '0', 'data': [deepcopy(fill)]})
    return connector, order, status, fill


ORDER_EFFECTS = [
    (PositionAction.NIL, TradeType.BUY, 'net'), (PositionAction.NIL, TradeType.SELL, 'net'),
    (PositionAction.OPEN, TradeType.BUY, 'long'), (PositionAction.OPEN, TradeType.SELL, 'short'),
    (PositionAction.CLOSE, TradeType.SELL, 'long'), (PositionAction.CLOSE, TradeType.BUY, 'short'),
]


def order_effect(position, side, leg):
    connector, order, status, fill = venue(position != PositionAction.NIL)
    order.trade_type, order.position = side, position
    status['side'] = fill['side'] = side.name.lower()
    status['posSide'] = fill['posSide'] = leg
    return connector, order, status, fill


@pytest.mark.asyncio
@pytest.mark.parametrize('perpetual', [False, True])
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('improved', [False, True])
async def test_recovery_enforces_limit_in_the_order_direction(perpetual, side, improved):
    connector, order, status, fill = venue(perpetual)
    order.trade_type = side
    status['side'] = fill['side'] = side.name.lower()
    if perpetual and side == TradeType.SELL:
        status['posSide'] = fill['posSide'] = 'short'
    fill['fillPx'] = '99' if (side == TradeType.BUY) == improved else '101'
    if improved:
        _, trades = await read_order_proof(connector, order)
        assert len(trades) == 1
    else:
        with pytest.raises(SubmissionBlocked, match='recovery_fill_values_invalid'):
            await read_order_proof(connector, order)


@pytest.mark.asyncio
@pytest.mark.parametrize('interruption', [None, 'stop', 'new_pause'])
async def test_resume_keeps_recovery_active_until_fenced_commit(interruption):
    waiting, release = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def recorder_write():
        waiting.set()
        await release.wait()
        yield

    row = dict(desired_state='running', control_version=1, config_file_path='mm.yml', recovery_state={}, pending_intents=[])
    owner = Mock(version=1, config_file_path='mm.yml', allow_new_orders=False, scoped_recovery_enabled=False,
                 shutdown_requested=False, mm_ready_check=None, order_write_scope=recorder_write, stopping=lambda: False,
                 observe_state=AsyncMock(return_value=row))
    recovery = AutomaticOrderRecovery(owner)
    recovery.status.update(phase='reconciling', order_id='canceling-order')
    recovery._read_cohort = Mock(return_value=([], []))
    recovery._audit = Mock()

    async def write(change):
        connection = SimpleNamespace(scalar=Mock(return_value=False))
        _, result = change(connection, row, row['recovery_state'])
        return result, None

    owner._drain_recovery_write = AsyncMock(side_effect=write)
    core = SimpleNamespace(trade_fill_db=SimpleNamespace(assert_persistence_healthy=Mock()), markets_recorder=Mock())
    task = asyncio.create_task(recovery.step(core, force=True))
    try:
        await asyncio.wait_for(waiting.wait(), 5)
        assert recovery.active
        assert recovery.status['order_id'] == 'canceling-order'
        assert not owner.allow_new_orders
        if interruption == 'stop':
            row.update(desired_state='stopped', control_version=2)
        elif interruption == 'new_pause':
            recovery.status = dict(recovery.status, order_id='new-canceling-order')
    finally:
        release.set()
        await task
    if interruption is None:
        assert not recovery.active and owner.allow_new_orders
        assert row['recovery_state']['automatic_recovery']['phase'] == 'idle'
    else:
        assert recovery.active and not owner.allow_new_orders
        assert recovery.status['order_id'] == ('new-canceling-order' if interruption == 'new_pause' else 'canceling-order')
        assert 'automatic_recovery' not in row['recovery_state']
        recovery._audit.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('position,side,leg', ORDER_EFFECTS)
@pytest.mark.parametrize('case', ['filled', 'canceled', 'absent', 'duplicate', 'wrong_price', 'missing_time',
                                  'wrong_mode', 'unavailable', 'incomplete_fills', 'changed'])
async def test_unknown_send_requires_positive_terminal_history_and_fills(position, side, leg, case):
    from hummingbot.connector.okx_order_status import OKXOrderNotFoundError

    perpetual = position != PositionAction.NIL
    connector, order, status, fill = order_effect(position, side, leg)
    row = dict(status, cTime='1700000000000', tdMode='cross' if perpetual else 'cash')
    second = dict(row)
    if case == 'canceled':
        row.update(state='canceled', accFillSz='0')
        second = dict(row)
        connector._request_order_fills.return_value = {'code': '0', 'data': []}
        connector._request_order_fills.side_effect = None
    elif case == 'wrong_price':
        row['px'] = '101'
    elif case == 'missing_time':
        del row['cTime']
    elif case == 'wrong_mode':
        row['tdMode'] = 'isolated'
    elif case == 'incomplete_fills':
        fill['fillSz'] = '4' if perpetual else '.04'
    elif case == 'changed':
        second.update(state='canceled', accFillSz='0')
    rows = [] if case == 'absent' else [row, row] if case == 'duplicate' else [row]
    connector._request_order_update.side_effect = OKXOrderNotFoundError('51603')
    first = None if case == 'unavailable' else {'code': '0', 'data': rows}
    connector._request_recovery_order_history = AsyncMock(side_effect=[
        first, {'code': '0', 'data': [] if case == 'absent' else [second]}])
    if case in ('filled', 'canceled'):
        proof, trades = await read_order_proof(connector, order, terminal_history=True)
        assert proof.new_state == (OrderState.CANCELED if case == 'canceled' else OrderState.FILLED)
        assert proof.exchange_order_id == 'venue'
        assert len(trades) == (0 if case == 'canceled' else 1)
        assert connector._request_recovery_order_history.await_count == 2
    else:
        with pytest.raises(IOError if case in ('absent', 'unavailable', 'incomplete_fills', 'changed') else SubmissionBlocked):
            await read_order_proof(connector, order, terminal_history=True)
        if case in ('absent', 'duplicate', 'wrong_price', 'missing_time', 'wrong_mode', 'unavailable'):
            connector._request_order_fills.assert_not_awaited()
            assert order.exchange_order_id is None
    assert not order.order_fills


@pytest.mark.asyncio
async def test_terminal_swap_history_cannot_bind_the_wrong_hedge_leg():
    connector, order, status, _ = venue(True)
    connector._request_order_update = AsyncMock(return_value={'code': '51603', 'data': []})
    row = dict(status, cTime='1700000000000', tdMode='cross', posSide='short')
    connector._request_recovery_order_history = AsyncMock(return_value={'code': '0', 'data': [row]})

    with pytest.raises(SubmissionBlocked, match='recovery_position_side_mismatch'):
        await read_order_proof(connector, order, terminal_history=True)
    connector._request_order_fills.assert_not_awaited()
    assert order.exchange_order_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize('state_changes', [False, True])
async def test_acknowledged_spot_poll_rechecks_history_once_after_the_fill_read(monkeypatch, state_changes):
    from hummingbot.core import order_submission_guard as guard

    connector, order, status, fill = venue(False)
    order.current_state = OrderState.OPEN
    order._managed_recovery_order = True
    order.update_exchange_order_id(status['ordId'])
    connector._order_tracker.start_tracking_order(order)
    monkeypatch.setattr(guard, 'acknowledged_managed_order', lambda current: current is order)
    row = dict(status, cTime='1700000000000', tdMode='cash')
    connector._request_order_update = AsyncMock(return_value={'code': '51603', 'data': []})
    connector._request_recovery_order_history = AsyncMock(side_effect=lambda *_: {'code': '0', 'data': [dict(row)]})

    async def fills(*args, **kwargs):
        if state_changes:
            row.update(state='canceled', accFillSz='0')
        return {'code': '0', 'data': [fill]}

    connector._request_order_fills = AsyncMock(side_effect=fills)
    update = await connector._request_order_status(order)
    assert update.misc_updates['spot_terminal_history'] is True
    proof = read_order_proof(connector, order, terminal_history=True, first_terminal_history=update.misc_updates['venue_order'])
    if state_changes:
        with pytest.raises(IOError, match='recovery_order_history_changed'):
            await proof
    else:
        terminal, trades = await proof
        assert terminal.new_state is OrderState.FILLED and [trade.trade_id for trade in trades] == [fill['tradeId']]
    connector._request_order_fills.assert_awaited_once()
    assert connector._request_recovery_order_history.await_count == connector._request_order_update.await_count == 2
    assert order.current_state is OrderState.OPEN and not order.order_fills


@pytest.mark.asyncio
async def test_changed_history_retains_higher_fill_before_next_direct_poll():
    connector, order, status, _ = venue(False)
    status.update(state='canceled', accFillSz='.04', tdMode='cash', cTime='1700000000000')
    stale = dict(status, accFillSz='0')
    connector._request_order_fills = AsyncMock(return_value={'code': '0', 'data': []})
    with pytest.raises(IOError, match='recovery_order_history_changed'):
        await read_order_proof(connector, order, terminal_history=True, first_terminal_history=stale)
    status.update(accFillSz='0')
    with pytest.raises(IOError):
        await read_order_proof(connector, order)


@pytest.mark.asyncio
@pytest.mark.parametrize('perpetual', [False, True])
@pytest.mark.parametrize('change', ['older', 'less', 'reopened', 'terminal_changed', 'progress'])
async def test_direct_order_proof_requires_monotonic_exchange_evidence(perpetual, change):
    connector, order, first, fill = venue(perpetual)
    first.update(tdMode='cross' if perpetual else 'cash')
    last = dict(first, uTime='1700000001001')
    if change == 'older':
        last.update(uTime='1700000000999')
    elif change == 'less':
        first.update(state='partially_filled', accFillSz='4' if perpetual else '.04')
        last.update(state='canceled', accFillSz='0')
    elif change == 'reopened':
        first.update(state='canceled', accFillSz='0')
        last.update(state='live', accFillSz='0')
    elif change == 'terminal_changed':
        first.update(state='canceled', accFillSz='0')
    else:
        first.update(state='live', accFillSz='0')
    connector._request_order_update = AsyncMock(side_effect=[dict(code='0', data=[row]) for row in (first, last)])
    connector._request_order_fills = AsyncMock(return_value=dict(code='0', data=[fill] if last['accFillSz'] != '0' else []))
    if change == 'progress':
        status, trades = await read_order_proof(connector, order)
        assert status.new_state == OrderState.FILLED and len(trades) == 1
    else:
        with pytest.raises(IOError):
            await read_order_proof(connector, order)
        assert not order.order_fills


@pytest.mark.asyncio
@pytest.mark.parametrize('perpetual', [False, True])
@pytest.mark.parametrize('invalid', ['mode', 'live_with_fill', 'empty_partial', 'full_partial', 'full_cancel'])
async def test_inconsistent_native_evidence_cannot_bind_an_order(perpetual, invalid):
    connector, order, status, _ = venue(perpetual)
    if invalid == 'mode':
        status['tdMode'] = 'isolated' if perpetual else 'cross'
    elif invalid == 'live_with_fill':
        status['state'] = 'live'
    elif invalid == 'full_cancel':
        status['state'] = 'canceled'
    else:
        status['state'] = 'partially_filled'
        if invalid == 'empty_partial':
            status['accFillSz'] = '0'
    with pytest.raises(SubmissionBlocked):
        await read_order_proof(connector, order)
    connector._request_order_fills.assert_not_awaited()
    assert order.exchange_order_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize('perpetual', [False, True])
async def test_full_proof_keeps_contract_quantity_and_original_fee_exact(perpetual):
    connector, order, _, _ = venue(perpetual)
    status, trades = await read_order_proof(connector, order)
    assert status.new_state == OrderState.FILLED and status.exchange_order_id == 'venue'
    assert len(trades) == 1 and trades[0].fill_base_amount == Decimal('.1')
    assert trades[0].fee.flat_fees[0].amount == Decimal('.0001234567890123456789')
    assert not order.order_fills  # A read proof never applies its own financial effects.


@pytest.mark.asyncio
@pytest.mark.parametrize('perpetual', [False, True])
@pytest.mark.parametrize('field,value', [('clOrdId', 'other'), ('ordId', ''), ('instId', 'ETH-USDT'),
                                         ('side', 'sell'), ('px', '101'), ('sz', '999'), ('ordType', 'market')])
async def test_status_identity_or_economic_mismatch_is_not_recovery_authority(perpetual, field, value):
    connector, order, status, _ = venue(perpetual)
    status[field] = value
    with pytest.raises(SubmissionBlocked):
        await read_order_proof(connector, order)
    assert not order.order_fills


@pytest.mark.asyncio
@pytest.mark.parametrize('field,value', [('ordId', 'wrong'), ('instId', 'ETH-USDT-SWAP'),
                                         ('posSide', 'short'), ('side', 'sell'), ('fee', 'NaN')])
async def test_fill_scope_or_invalid_fee_never_enters_native_tracker(field, value):
    connector, order, _, fill = venue(True)
    fill[field] = value
    with pytest.raises(SubmissionBlocked):
        await read_order_proof(connector, order)
    assert not order.order_fills


@pytest.mark.asyncio
async def test_lagging_fill_visibility_is_retryable_not_absence():
    connector, order, _, fill = venue(False)
    fill['fillSz'] = '.04'
    with pytest.raises(IOError, match='coverage'):
        await read_order_proof(connector, order)
    assert not order.order_fills


@pytest.mark.asyncio
@pytest.mark.parametrize('perpetual', [False, True])
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('lost_last_read', [False, True])
async def test_positive_fills_survive_an_incomplete_proof(perpetual, side, lost_last_read):
    connector, order, status, fill = venue(perpetual)
    order.trade_type = side
    for row in (status, fill):
        row['side'] = side.name.lower()
        if perpetual and side == TradeType.SELL:
            row['posSide'] = 'short'
    status.update(state='canceled', accFillSz='0')
    fill['fillSz'] = '4' if perpetual else '.04'
    if lost_last_read:
        connector._request_order_update.side_effect = [dict(code='0', data=[status]), TimeoutError()]
    with pytest.raises(IOError):
        await read_order_proof(connector, order)
    assert not order.order_fills and not order.executed_amount_base
    stale = OrderUpdate(order.trading_pair, 1700000001, OrderState.CANCELED, 'client', 'venue', {'venue_order': status})
    with pytest.raises(IOError):
        observe_managed_update(connector, order, stale)
    connector._request_order_update = AsyncMock(return_value=dict(code='0', data=[status]))
    connector._request_order_fills = AsyncMock(return_value=dict(code='0', data=[]))
    with pytest.raises(IOError):
        await read_order_proof(connector, order)
    status.update(accFillSz=fill['fillSz'], uTime='1700000002000')
    connector._request_order_fills.return_value = dict(code='0', data=[fill, fill])
    terminal, trades = await read_order_proof(connector, order)
    assert terminal.new_state is OrderState.CANCELED
    assert [trade.fill_base_amount for trade in trades] == [Decimal('.04')]


@pytest.mark.asyncio
@pytest.mark.parametrize('perpetual', [False, True])
@pytest.mark.parametrize('bill', ['101', '200', '', 'invalid'])
async def test_short_final_fill_page_cannot_replay_a_previous_bill(perpetual, bill):
    connector, order, _, fill = venue(perpetual)
    page = [dict(fill, tradeId=str(n), billId=str(n), fillSz='.1' if perpetual else '.001') for n in range(200, 100, -1)]
    connector._request_order_fills = AsyncMock(side_effect=[
        dict(code='0', data=page), dict(code='0', data=[dict(page[0], billId=bill)])])
    with pytest.raises(IOError):
        await read_order_proof(connector, order)
    assert connector._request_order_fills.await_args.kwargs['after'] == '101'
    assert not order.order_fills


@pytest.mark.asyncio
@pytest.mark.parametrize('tail', [False, True])
async def test_full_fill_page_is_paginated_before_completeness_is_accepted(tail):
    connector, order, status, fill = venue(False)
    page = [dict(fill, tradeId=str(n), billId=str(n), fillSz='.001') for n in range(198, 98, -1)]
    last = []
    if tail:
        page[0]['fillSz'] = '.0005'
        last.append(dict(page[0], tradeId='98', billId='98'))
    connector._request_order_fills = AsyncMock(side_effect=[{'code': '0', 'data': page}, {'code': '0', 'data': last}])
    _, trades = await read_order_proof(connector, order)
    assert len(trades) == 100 + len(last) and connector._request_order_fills.await_args_list[1].kwargs['after'] == '99'
    assert sum(trade.fill_base_amount for trade in trades) == Decimal(status['accFillSz'])


@pytest.mark.asyncio
async def test_incomplete_page_scan_preserves_fill_floor_and_stops_at_budget(monkeypatch):
    connector, order, status, fill = venue(False)
    status.update(state='canceled', accFillSz='0')
    page = [dict(fill, tradeId=str(n), billId=str(n), fillSz='.0004') for n in range(200, 100, -1)]
    monkeypatch.setattr('hummingbot.core.automatic_recovery.MAX_ORDER_PROOF_PAGES', 1)
    connector._request_order_fills = AsyncMock(side_effect=[
        dict(code='0', data=page), dict(code='0', data=[dict(page[0], tradeId='100', billId='100')])])
    with pytest.raises(SubmissionBlocked, match='recovery_fill_scope_limit'):
        await read_order_proof(connector, order)
    assert connector._request_order_fills.await_count == 2
    assert connector._request_order_fills.await_args.kwargs['limit'] == 1
    connector._request_order_fills = AsyncMock(return_value={'code': '0', 'data': []})
    with pytest.raises(IOError):
        await read_order_proof(connector, order)
    assert not order.order_fills


@pytest.mark.asyncio
async def test_older_rest_snapshot_cannot_regress_a_newer_native_terminal_state():
    connector, order, _, _ = venue(False)
    status, trades = await read_order_proof(connector, order)
    order.current_state = OrderState.CANCELED
    with pytest.raises(IOError, match='older'):
        proof_covers_local(order, status, trades)
    order.current_state = OrderState.PARTIALLY_FILLED
    order.order_fills['not-visible-yet'] = trades[0]
    with pytest.raises(IOError, match='Newer'):
        proof_covers_local(order, OrderUpdate('BTC-USDT', 1700000001, OrderState.OPEN, 'client', 'venue'), trades)


@pytest.mark.asyncio
async def test_spot_history_finds_exact_order_on_the_second_page(monkeypatch):
    from hummingbot.core import order_submission_guard

    connector, order, status, _ = venue(False)
    order.current_state = OrderState.OPEN
    order._managed_recovery_order = True
    order.update_exchange_order_id('700')
    connector._order_tracker.start_tracking_order(order)
    monkeypatch.setattr(order_submission_guard, 'acknowledged_managed_order', lambda current: current is order)
    connector._request_order_update = AsyncMock(return_value={'code': '51603', 'data': []})
    match = dict(status, ordId='700', cTime='1700000000000', tdMode='cash')
    other = [dict(match, clOrdId=f'other-{i}', ordId=str(801 - i)) for i in range(100)]
    pages = []

    async def history(*, params, **kwargs):
        pages.append(dict(params))
        return {'code': '0', 'data': [match] if params.get('after') == other[-1]['ordId'] else other}

    connector._api_get = history
    connector.exchange_symbol_associated_to_pair = AsyncMock(return_value='BTC-USDT')
    update = await connector._request_order_status(order)
    assert update.new_state is OrderState.FILLED
    assert pages == [pages[0], {**pages[0], 'after': other[-1]['ordId']}]
    assert 'after' not in pages[0]


@pytest.mark.asyncio
@pytest.mark.parametrize('perpetual', [False, True])
@pytest.mark.parametrize('days,route', [(1, 'fills'), (4, 'fills-history')])
async def test_order_age_selects_a_scoped_fill_endpoint(perpetual, days, route):
    connector, order, status, fill = venue(perpetual)
    age = int(time.time() - days * 86400)
    order.creation_timestamp = age
    status['uTime'] = str((age + 1) * 1000)
    fill['ts'] = status['uTime']
    connector.exchange_symbol_associated_to_pair = AsyncMock(return_value=status['instId'])
    paths = []

    async def transport(*, path_url, params, is_auth_required, **kwargs):
        assert is_auth_required and params['ordId'] == 'venue' and params['instId'] == status['instId']
        assert params['instType'] == ('SWAP' if perpetual else 'SPOT')
        if route == 'fills-history':
            assert 'clOrdId' not in params
        paths.append(path_url)
        return {'code': '0', 'data': [fill] if path_url == f'/api/v5/trade/{route}' else []}

    if perpetual:
        connector._api_get = transport
    else:
        connector._api_request = transport
    connector._request_order_fills = type(connector)._request_order_fills.__get__(connector)
    await read_order_proof(connector, order, terminal_history=True)
    assert paths == [f'/api/v5/trade/{route}']


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['replayed-page', 'ambiguous-client-id', 'no-cursor', 'scope-limit', 'bad-response'])
async def test_spot_history_requires_complete_unambiguous_pagination(monkeypatch, case):
    from hummingbot.core import automatic_recovery

    connector, order, status, _ = venue(False)
    match = dict(status, cTime='1700000000000', tdMode='cash', ordId='800')
    page = [dict(match, clOrdId=f'other-{i}', ordId=str(800 - i)) for i in range(100)]
    page[0] = match
    next_page = [dict(match, ordId='700')]
    expected = 'recovery_order_identity_mismatch'
    if case == 'replayed-page':
        next_page, expected = page, 'recovery_order_history_cursor_invalid'
    elif case == 'no-cursor':
        page[-1]['ordId'], expected = '', 'recovery_order_history_cursor_invalid'
    elif case == 'scope-limit':
        monkeypatch.setattr(automatic_recovery, 'MAX_ORDER_PROOF_PAGES', 1)
        expected = 'recovery_order_history_scope_incomplete'
    elif case == 'bad-response':
        expected = 'recovery_order_history_unavailable'
    connector._request_recovery_order_history = AsyncMock(side_effect=[
        {'code': '0', 'data': page}, {'code': '50013' if case == 'bad-response' else '0', 'data': next_page}])
    with pytest.raises((IOError, SubmissionBlocked), match=expected):
        await automatic_recovery.read_terminal_order_history(connector, order)


@pytest.mark.asyncio
@pytest.mark.parametrize('recent_cancel', [False, True])
async def test_old_spot_order_checks_available_history_and_verifies_fills(recent_cancel):
    connector, order, status, fill = venue(False)
    order.creation_timestamp = int(time.time()) - 8 * 86400
    created_ms = int(order.creation_timestamp * 1000)
    status.update(tdMode='cash', cTime=str(created_ms), uTime=str(created_ms + 1000))
    fill['ts'] = status['uTime']
    if recent_cancel:
        status.update(state='canceled', accFillSz='0', uTime=str(int(time.time() * 1000)))
        connector._request_order_fills = AsyncMock(return_value={'code': '0', 'data': []})
    connector._request_order_update = AsyncMock(return_value={'code': '51603', 'data': []})
    connector.exchange_symbol_associated_to_pair = AsyncMock(return_value=status['instId'])
    routes = []

    async def history(*, path_url, params, is_auth_required, **kwargs):
        assert is_auth_required and params['instId'] == status['instId'] and params['ordType'] == 'post_only'
        assert int(params['begin']) <= created_ms <= int(params['end'])
        route = path_url.rsplit('/', 1)[-1]
        routes.append(route)
        found = route == ('orders-history' if recent_cancel else 'orders-history-archive')
        return {'code': '0', 'data': [status] if found else []}

    connector._api_get = history
    terminal, trades = await read_order_proof(connector, order, terminal_history=True)
    assert terminal.new_state is (OrderState.CANCELED if recent_cancel else OrderState.FILLED)
    assert [trade.trade_id for trade in trades] == ([] if recent_cancel else [fill['tradeId']])
    assert routes == (['orders-history'] if recent_cancel else ['orders-history', 'orders-history-archive']) * 2


@pytest.mark.asyncio
async def test_spot_archive_starts_its_own_pagination_after_complete_recent_history():
    from hummingbot.core.automatic_recovery import read_terminal_order_history

    connector, order, status, _ = venue(False)
    stamp = str(int(order.creation_timestamp * 1000))
    match = dict(status, ordId='700', tdMode='cash', cTime=stamp, uTime=stamp)
    calls = []

    async def history(order, *, after=None, archive=False):
        calls.append((archive, after))
        if after:
            rows = [match] if archive else []
        else:
            start = 800 if archive else 200
            rows = [dict(clOrdId='external', ordId=str(start - i)) for i in range(100)]
        return {'code': '0', 'data': rows}

    connector._request_recovery_order_history = history
    assert await read_terminal_order_history(connector, order) == match
    assert calls == [(False, None), (False, '101'), (True, None), (True, '701')]


@pytest.mark.asyncio
@pytest.mark.parametrize('swap', [False, True])
@pytest.mark.parametrize('known,echo,native_id,accepted', [
    (None, 'other', 'venue', False), (None, '', 'venue', False), (None, 'client', None, False),
    ('venue', 'client', 'other', False), ('venue', 'other', 'venue', False), ('venue', '', 'venue', True)])
async def test_poll_after_submission_requires_matching_order_identity(swap, known, echo, native_id, accepted):
    connector, order, status, _ = venue(swap)
    if known:
        order.update_exchange_order_id(known)
    status.update(clOrdId=echo, ordId=native_id, state='live')
    connector._request_order_update = AsyncMock(return_value={'code': '0', 'data': [status]})
    if accepted:
        update = await connector._request_order_status(order)
        assert update.new_state is OrderState.OPEN and update.exchange_order_id == known
        assert not (update.misc_updates or {}).get('venue_update_ms')
    else:
        with pytest.raises(IOError):
            await connector._request_order_status(order)
    assert order.exchange_order_id == known


@pytest.mark.asyncio
@pytest.mark.parametrize('swap', [False, True])
@pytest.mark.parametrize('timestamp,ack_client,native_id,expected', [
    ('1000300', 'client', '123', 1000.3), (None, 'client', '123', 0), ('bad', 'client', '123', 0),
    ('1000300', 'other', '123', None), ('1000300', None, '123', None),
    ('1000300', 'client', '', None), ('1000300', 'client', None, None)])
async def test_native_ack_separates_accepted_order_id_from_collateral_time(swap, timestamp, ack_client, native_id, expected):
    connector, order, _, _ = venue(swap)
    connector._set_current_timestamp(1000)
    row = {'sCode': '0', 'ordId': native_id, 'clOrdId': ack_client, 'ts': timestamp}
    transport = AsyncMock(return_value={'code': '0', 'data': [row]})
    connector.exchange_symbol_associated_to_pair = AsyncMock(return_value='BTC-USDT-SWAP' if swap else 'BTC-USDT')
    if swap:
        connector._api_post = transport
    else:
        connector._api_request = transport
    place = connector._place_order(order.client_order_id, order.trading_pair, order.amount, order.trade_type,
                                   order.order_type, order.price, position_action=PositionAction.OPEN)
    if expected is None:
        with pytest.raises(IOError):
            await place
    else:
        assert await place == ('123', expected)
    transport.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('perpetual', [False, True])
@pytest.mark.parametrize('overflow', [False, True])
async def test_full_proof_budget_requires_empty_tail_before_settlement(perpetual, overflow, monkeypatch):
    connector, order, status, fill = venue(perpetual)
    monkeypatch.setattr('hummingbot.core.automatic_recovery.MAX_ORDER_PROOF_PAGES', 1)
    page = [dict(fill, tradeId=str(n), billId=str(n), fillSz='.1' if perpetual else '.001') for n in range(200, 100, -1)]
    tail = [dict(page[0], tradeId='100', billId='100')] if overflow else []
    connector._request_order_fills = AsyncMock(side_effect=[dict(code='0', data=page), dict(code='0', data=tail)])
    if overflow:
        with pytest.raises(SubmissionBlocked, match='recovery_fill_scope_limit'):
            await read_order_proof(connector, order)
    else:
        update, trades = await read_order_proof(connector, order)
        assert update.new_state == OrderState.FILLED and len(trades) == 100
    assert connector._request_order_fills.await_count == 2
    assert connector._request_order_fills.await_args.kwargs['after'] == '101'
    assert connector._request_order_fills.await_args.kwargs['limit'] == 1


@pytest.mark.asyncio
async def test_full_page_with_more_fills_than_first_snapshot_checks_final_status(monkeypatch):
    connector, order, status, fill = venue(False)
    monkeypatch.setattr('hummingbot.core.automatic_recovery.MAX_ORDER_PROOF_PAGES', 1)
    first = dict(status, state='partially_filled', accFillSz='.09', uTime='1700000000500')
    connector._request_order_update.side_effect = [dict(code='0', data=[first]), dict(code='0', data=[status])]
    page = [dict(fill, tradeId=str(n), billId=str(n), fillSz='.001') for n in range(200, 100, -1)]
    connector._request_order_fills.side_effect = [dict(code='0', data=page), dict(code='0', data=[])]
    update, trades = await read_order_proof(connector, order)
    assert update.new_state is OrderState.FILLED and len(trades) == 100


@pytest.mark.asyncio
@pytest.mark.parametrize('position,side,leg', ORDER_EFFECTS)
@pytest.mark.parametrize('restart', [False, True])
@pytest.mark.parametrize('change', ['trade_id', 'fee', 'price', 'timestamp', 'missing'])
async def test_retry_keeps_signed_fills_after_final_status_timeout(position, side, leg, restart, change):
    connector, order, status, fill = order_effect(position, side, leg)
    response = dict(code='0', data=[status])
    connector._request_order_update.side_effect = [response, TimeoutError(), response, response]
    with pytest.raises(TimeoutError):
        await read_order_proof(connector, order)
    assert not order.order_fills
    if restart:
        order = InFlightOrder.from_json(json.loads(json.dumps(order.to_json())))
    assert order.client_order_id == 'client' and order.exchange_order_id == 'venue'
    assert order.position == position and order._recovery_evidence.minimum == order.amount
    if change == 'missing':
        # The status is still present but the previously seen fill disappears.
        connector._request_order_fills.side_effect = [dict(code='0', data=[])]
        with pytest.raises(IOError, match='recovery_fill_coverage_incomplete'):
            await read_order_proof(connector, order)
        assert not order.order_fills and order.executed_amount_base == 0
        connector._request_order_update.side_effect = [response, response]
        connector._request_order_fills.side_effect = [dict(code='0', data=[fill])]
        update, trades = await read_order_proof(connector, order)
        proof_covers_local(order, update, trades)
        trade, = trades
        assert order.update_with_trade_update(trade)
        restored = InFlightOrder.from_json(json.loads(json.dumps(order.to_json())))
        assert not restored.update_with_trade_update(trade)
        assert restored.executed_amount_base == order.amount and len(restored.order_fills) == 1
        return
    changes = {'trade_id': dict(tradeId='other'), 'fee': dict(fee='-.02'),
               'price': dict(fillPx='99' if side == TradeType.BUY else '101'), 'timestamp': dict(ts='1700000000999')}
    fill.update(changes[change])
    if change == 'timestamp':
        _, trades = await read_order_proof(connector, order)
        assert [trade.trade_id for trade in trades] == ['trade']
    else:
        with pytest.raises(SubmissionBlocked, match='recovery_fill_conflict'):
            await read_order_proof(connector, order)
        assert order._recovery_evidence.minimum == order.amount
    assert not order.order_fills


@pytest.mark.asyncio
async def test_retry_requires_fresh_union_and_rechecks_inflight_proof():
    connector, order, status, fill = venue(False)
    status.update(state='partially_filled', accFillSz='.04')
    fill['fillSz'] = '.04'
    first, trades = await read_order_proof(connector, order)
    other = dict(fill, tradeId='other')
    connector._request_order_fills = AsyncMock(return_value=dict(code='0', data=[other]))
    with pytest.raises(IOError):
        await read_order_proof(connector, order)
    with pytest.raises(IOError):
        proof_covers_local(order, first, trades)
    status.update(state='canceled', accFillSz='.08', uTime='1700000002000')
    connector._request_order_fills.return_value['data'] = [other, fill]
    terminal, proved = await read_order_proof(connector, order)
    assert terminal.new_state == OrderState.CANCELED
    assert {trade.trade_id for trade in proved} == {'trade', 'other'}
    assert not order.order_fills


@pytest.mark.asyncio
@pytest.mark.parametrize('perpetual', [False, True])
@pytest.mark.parametrize('change', ['full_cancel', 'contradictory_state', 'valid'])
async def test_native_terminal_uses_same_progress_rules_as_recovery(perpetual, change):
    connector, order, status, _ = venue(perpetual)
    proof, trades = await read_order_proof(connector, order)
    assert order.update_with_trade_update(trades[0])
    if change == 'full_cancel':
        status['state'] = 'canceled'
    if change != 'valid':
        proof = proof._replace(new_state=OrderState.CANCELED, misc_updates={'venue_order': status})
    assert connector._order_tracker._terminal_fills_complete(order, proof) is (change == 'valid')


@pytest.mark.asyncio
async def test_signed_fill_evidence_is_detached_and_reused_client_ids_are_independent():
    connector, order, _, _ = venue(False)
    status, trades = await read_order_proof(connector, order)
    trades[0].fee.flat_fees.clear()
    with pytest.raises(SubmissionBlocked, match='recovery_fill_conflict'):
        proof_covers_local(order, status, trades)
    new_connector, new_order, new_status, new_fill = venue(False)
    new_status['ordId'] = new_fill['ordId'] = 'replacement'
    new_fill['fee'] = '-.2'
    _, fresh = await read_order_proof(new_connector, new_order)
    assert fresh[0].exchange_order_id == 'replacement'


@pytest.mark.asyncio
@pytest.mark.parametrize('perpetual', [False, True])
async def test_native_terminal_cannot_bypass_newer_partial_observation(perpetual):
    connector, order, status, fill = venue(perpetual)
    status.update(state='partially_filled', accFillSz='5' if perpetual else '.05')
    fill['fillSz'] = status['accFillSz']
    proof, trades = await read_order_proof(connector, order)
    assert order.update_with_trade_update(trades[0])
    for stamp, valid in [('1700000000001', False), ('1700000001001', True)]:
        row = dict(status, state='canceled', uTime=stamp)
        terminal = proof._replace(new_state=OrderState.CANCELED, misc_updates={'venue_order': row})
        assert connector._order_tracker._terminal_fills_complete(order, terminal) is valid


@pytest.mark.asyncio
@pytest.mark.parametrize('perpetual', [False, True])
@pytest.mark.parametrize('first_state', ['partially_filled', 'canceled'])
async def test_native_retry_cannot_forget_reported_quantity_before_fill_arrives(perpetual, first_state):
    from hummingbot.connector.okx_order_status import order_update_evidence

    connector, order, status, fill = venue(perpetual)
    order.update_exchange_order_id('venue')
    order.current_state = OrderState.OPEN
    tracker = connector._order_tracker
    tracker.start_tracking_order(order)
    size = '5' if perpetual else '.05'

    async def push(state, quantity, stamp):
        row = dict(status, state=state, accFillSz=quantity, uTime=str(stamp))
        progress = OrderState.PARTIALLY_FILLED if state == 'partially_filled' else OrderState.CANCELED
        await tracker.process_order_update(OrderUpdate(order.trading_pair, stamp / 1000, progress,
                                                       'client', 'venue', order_update_evidence(order, row)))

    await push(first_state, size, 1700000001000)
    await push('canceled', '0', 1700000001001)
    assert order.is_open and not order.order_fills
    fill['fillSz'] = size
    trade = connector._parse_trade_update(fill, order) if perpetual else connector._trade_update_from_fill(order, fill)
    assert order.update_with_trade_update(trade)
    await push('canceled', size, 1700000001002)
    assert order.current_state is OrderState.CANCELED


@pytest.mark.asyncio
@pytest.mark.parametrize('perpetual', [False, True])
@pytest.mark.parametrize('state,quantity', [('partially_filled', '0'), ('partially_filled', 'full'), ('live', 'partial')])
async def test_invalid_working_progress_cannot_acknowledge_new_order(perpetual, state, quantity):
    from hummingbot.connector.okx_order_status import order_update_evidence

    connector, order, status, _ = venue(perpetual)
    tracker = connector._order_tracker
    tracker.start_tracking_order(order)
    size = {'full': status['sz'], 'partial': '5' if perpetual else '.05', '0': '0'}[quantity]
    status.update(state=state, accFillSz=size)
    progress = OrderState.PARTIALLY_FILLED if state == 'partially_filled' else OrderState.OPEN
    await tracker.process_order_update(OrderUpdate(order.trading_pair, 1700000001, progress,
                                                   'client', 'venue', order_update_evidence(order, status)))
    assert order.is_pending_create and order.exchange_order_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['foreign_native', 'foreign_client', 'foreign_pair', 'duplicate', 'extra', 'wrong_local'])
async def test_commit_revalidates_exact_fill_scope_after_read(change):
    connector, order, _, _ = venue(False)
    proof, trades = await read_order_proof(connector, order)
    trade = trades[0]
    if change == 'wrong_local':
        order.order_fills[trade.trade_id] = trade._replace(exchange_order_id='another')
    elif change in ('duplicate', 'extra'):
        trades.append(trade if change == 'duplicate' else trade._replace(trade_id='extra'))
    else:
        changed = {'foreign_native': dict(exchange_order_id='another'), 'foreign_client': dict(client_order_id='another'),
                   'foreign_pair': dict(trading_pair='ETH-USDT')}
        trades[0] = trade._replace(**changed[change])
    with pytest.raises(SubmissionBlocked, match='recovery_fill_conflict'):
        proof_covers_local(order, proof, trades)


@pytest.mark.asyncio
@pytest.mark.parametrize('perpetual', [False, True])
@pytest.mark.parametrize('stale', ['older', 'smaller', 'legacy_zero'])
async def test_checkpoint_preserves_partial_progress_before_fill_details(perpetual, stale):
    from hummingbot.connector.okx_order_status import order_update_evidence

    connector, order, row, fill = venue(perpetual)
    order.update_exchange_order_id('venue')
    order.current_state = OrderState.OPEN
    connector._order_tracker.start_tracking_order(order)

    async def push(order, state, quantity, stamp):
        status = dict(row, state=state, accFillSz=quantity, uTime=str(stamp))
        progress = OrderState.PARTIALLY_FILLED if state == 'partially_filled' else OrderState.CANCELED
        await connector._order_tracker.process_order_update(OrderUpdate(
            order.trading_pair, stamp / 1000, progress, 'client', 'venue', order_update_evidence(order, status)))

    size = '5' if perpetual else '.05'
    await push(order, 'partially_filled', size, 1700000001000)
    saved = connector.tracking_states
    if stale == 'legacy_zero':
        saved['client'].pop('okx_order_evidence', None)
    connector = venue(perpetual)[0]
    connector.restore_tracking_states(saved)
    order = connector._order_tracker.fetch_tracked_order('client')
    assert order.current_state == OrderState.PARTIALLY_FILLED and not order.order_fills
    if stale != 'legacy_zero':
        fill['fillSz'] = size if stale == 'older' else ('2' if perpetual else '.02')
        trade = connector._parse_trade_update(fill, order) if perpetual else connector._trade_update_from_fill(order, fill)
        assert order.update_with_trade_update(trade)
    await push(order, 'canceled', '0' if stale == 'legacy_zero' else fill['fillSz'],
               1700000000999 if stale == 'older' else 1700000001001)
    assert order.is_open
    if stale != 'older':
        fill.update(tradeId='rest', fillSz=size if stale == 'legacy_zero' else ('3' if perpetual else '.03'))
        trade = connector._parse_trade_update(fill, order) if perpetual else connector._trade_update_from_fill(order, fill)
        assert order.update_with_trade_update(trade)
    await push(order, 'canceled', size, 1700000001002)
    assert order.current_state == OrderState.CANCELED


@pytest.mark.asyncio
async def test_checkpoint_preserves_uncommitted_signed_fill_without_publishing_it():
    connector, order, row, fill = venue(False)
    response = dict(code='0', data=[row])
    connector._request_order_update.side_effect = [response, TimeoutError(), response, response]
    with pytest.raises(TimeoutError):
        await read_order_proof(connector, order)
    restored = InFlightOrder.from_json(json.loads(json.dumps(order.to_json())))
    assert not restored.order_fills and restored.executed_amount_base == 0
    fill['fee'] = '-.02'
    with pytest.raises(SubmissionBlocked, match='recovery_fill_conflict'):
        await read_order_proof(connector, restored)


@pytest.mark.asyncio
async def test_checkpoint_reuses_committed_receipts_and_rejects_inconsistent_progress():
    from hummingbot.core.okx_fill_proof import FillProofError

    connector, order, _, _ = venue(False)
    _, trades = await read_order_proof(connector, order)
    assert order.update_with_trade_update(trades[0])
    saved = json.loads(json.dumps(order.to_json()))
    proof = saved['okx_order_evidence']
    assert proof['trades'] == {'trade': None}
    restored = InFlightOrder.from_json(saved)
    assert restored._recovery_evidence.trades['trade'].same_economics(trades[0])
    assert restored.executed_amount_base == order.amount
    proof['latest']['filled'] = '-1'
    with pytest.raises(FillProofError):
        InFlightOrder.from_json(saved)
    proof['latest']['filled'] = '.1'
    del saved['order_fills']['trade']
    with pytest.raises(FillProofError):
        InFlightOrder.from_json(saved)


@pytest.mark.asyncio
@pytest.mark.parametrize('perpetual', [False, True])
@pytest.mark.parametrize('change', ['fee', 'id', 'timestamp'])
async def test_signed_read_checks_already_applied_receipt_before_final_status(perpetual, change):
    connector, order, row, fill = venue(perpetual)
    order.update_exchange_order_id('venue')
    trade = connector._parse_trade_update(fill, order) if perpetual else connector._trade_update_from_fill(order, fill)
    assert order.update_with_trade_update(trade)
    fill.update({'fee': {'fee': '-.2'}, 'id': {'tradeId': 'other'}, 'timestamp': {'ts': '1700000000999'}}[change])
    connector._request_order_update.side_effect = [dict(code='0', data=[row]), TimeoutError()]
    if change == 'timestamp':
        with pytest.raises(TimeoutError):
            await read_order_proof(connector, order)
    else:
        with pytest.raises(SubmissionBlocked, match='recovery_fill_conflict'):
            await read_order_proof(connector, order)
        assert connector._request_order_update.await_count == 1
    restored = InFlightOrder.from_json(order.to_json(include_fee_totals=False))
    assert restored.order_fills.keys() == {'trade'}
    assert bool(restored._recovery_evidence.conflicts) is (change != 'timestamp')


@pytest.mark.asyncio
@pytest.mark.parametrize('perpetual', [False, True])
async def test_live_replay_counts_signed_and_committed_trade_only_once(perpetual):
    connector, order, row, fill = venue(perpetual)
    row.update(state='partially_filled', accFillSz='3' if perpetual else '.03')
    fill['fillSz'] = row['accFillSz']
    _, trades = await read_order_proof(connector, order)
    assert order.update_with_trade_update(trades[0])
    order = InFlightOrder.from_json(json.loads(json.dumps(order.to_json(include_fee_totals=False))))
    tracker = connector._order_tracker
    tracker.start_tracking_order(order)
    fill.update(tradeId='rest', fillSz='7' if perpetual else '.07')
    rest = connector._parse_trade_update(fill, order) if perpetual else connector._trade_update_from_fill(order, fill)
    assert await tracker.apply_trade_updates(order, [trades[0], rest, rest])
    assert set(order.order_fills) == {'trade', 'rest'}
    assert order.executed_amount_base == order.amount


@pytest.mark.asyncio
async def test_conflicting_live_fill_invalidates_inflight_status_read_until_fresh_proof():
    connector, order, row, fill = venue(False)
    tracker = connector._order_tracker
    tracker.start_tracking_order(order)

    async def status(tracked):
        if connector._request_order_update.await_count == 2:
            conflict = connector._trade_update_from_fill(order, dict(fill, fee='-.2'))
            with pytest.raises(ValueError, match='conflicting'):
                await tracker.apply_trade_update(conflict)
        return dict(code='0', data=[row])

    connector._request_order_update.side_effect = status
    with pytest.raises(IOError, match='recovery_fill_coverage_incomplete'):
        await read_order_proof(connector, order)
    assert not order.order_fills
    proof, trades = await read_order_proof(connector, order)
    proof_covers_local(order, proof, trades)
    assert [trade.trade_id for trade in trades] == ['trade']


@pytest.mark.asyncio
@pytest.mark.parametrize('perpetual', [False, True])
@pytest.mark.parametrize('reverse', [False, True])
async def test_impossible_signed_page_keeps_prior_evidence_without_choosing_a_prefix(perpetual, reverse):
    from hummingbot.core.okx_fill_proof import order_evidence

    connector, order, _, fill = venue(perpetual)
    prior = dict(fill, fillSz='2' if perpetual else '.02')
    first = dict(fill, tradeId='a', fillSz='5' if perpetual else '.05')
    second = dict(fill, tradeId='b', fillSz='4' if perpetual else '.04')
    connector._request_order_fills = AsyncMock(return_value=dict(code='0', data=[prior]))
    with pytest.raises(IOError, match='recovery_fill_coverage_incomplete'):
        await read_order_proof(connector, order)
    evidence = order_evidence(order)
    connector._request_order_fills.return_value['data'] = [second, first] if reverse else [first, second]
    with pytest.raises(SubmissionBlocked, match='recovery_fill_conflict'):
        await read_order_proof(connector, order)
    assert set(evidence.trades) == {'trade'} and evidence.observed_total == Decimal('.02')
    assert evidence.conflicts == 1 and not order.order_fills
    order = InFlightOrder.from_json(json.loads(json.dumps(order.to_json(include_fee_totals=False))))
    evidence = order_evidence(order)
    with pytest.raises(IOError):
        evidence.require_coverage(evidence.trades)
    assert evidence.unresolved_ids == {'a', 'b'}
    connector._request_order_fills.return_value['data'] = [prior, dict(first, fillSz=second['fillSz']), second]
    proof, trades = await read_order_proof(connector, order)
    proof_covers_local(order, proof, trades)
    assert evidence.observed_total == order.amount and not evidence.unresolved_ids


@pytest.mark.asyncio
@pytest.mark.parametrize('field', ['exchange_order_id', 'trading_pair'])
async def test_direct_okx_fill_cannot_cross_native_order_or_market(field):
    connector, order, _, fill = venue(False)
    order.update_exchange_order_id('venue')
    tracker = connector._order_tracker
    tracker.start_tracking_order(order)
    update = connector._trade_update_from_fill(order, fill)
    tracker.process_trade_update(update._replace(**{field: 'other'}))
    assert not order.order_fills and order.executed_amount_base == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('pending', [['a', 'a'], ['trade'], [None], [''], 'a'])
async def test_restored_fill_conflict_requires_well_formed_disjoint_ids(pending):
    from hummingbot.core.okx_fill_proof import FillProofError, OrderEvidence

    connector, order, _, fill = venue(False)
    order.update_exchange_order_id('venue')
    trade = connector._trade_update_from_fill(order, fill)
    saved = dict(latest=None, minimum='.1', trades={'trade': trade.to_json()}, conflicts=1, unresolved_ids=pending)
    with pytest.raises(FillProofError, match='recovery_fill_conflict'):
        OrderEvidence.restore(order, saved)


@pytest.mark.asyncio
@pytest.mark.parametrize('perpetual,changed', [(False, {'side': 'sell'}), (False, {'instId': 'ETH-USDT'}),
                                               (True, {'posSide': 'short'}), (True, {'instId': 'BTC-USDT'})])
async def test_sparse_progress_cannot_bind_foreign_market_or_leg(perpetual, changed):
    from hummingbot.core.okx_fill_proof import FillProofError, observe_native_progress, order_evidence

    connector, order, row, _ = venue(perpetual)
    order.update_exchange_order_id('venue')
    row.pop('px')
    row.update(changed)
    update = OrderUpdate(order.trading_pair, 1700000001, OrderState.FILLED, 'client', 'venue', {'venue_order': row})
    with pytest.raises(FillProofError):
        observe_native_progress(connector, order, update)
    assert observe_managed_update(connector, order, update) is None
    assert order_evidence(order).latest is None and order_evidence(order).minimum == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('missing,changed', [('px', {'posSide': 'net'}), ('px', {'sz': '9'}),
                                             ('sz', {'px': '99'}), ('px', {'tdMode': 'cash'}),
                                             ('px', {'ordType': 'market'}), ('px', {})])
async def test_managed_sparse_progress_checks_every_present_order_field(missing, changed):
    from hummingbot.core.okx_fill_proof import order_evidence

    connector, order, row, _ = venue(True)
    order.update_exchange_order_id('venue')
    row.pop(missing)
    row.update(changed)
    update = OrderUpdate(order.trading_pair, 1700000001, OrderState.FILLED, 'client', 'venue', {'venue_order': row})
    assert observe_managed_update(connector, order, update) is None
    assert order_evidence(order).minimum == (Decimal(0) if changed else order.amount)


@pytest.mark.asyncio
@pytest.mark.parametrize('perpetual', [True, False])
async def test_reduced_market_fill_needs_spot_amendment_proof_across_restart(perpetual):
    from hummingbot.core.okx_fill_proof import FillProofError, observe_native_progress, order_evidence

    connector, order, row, _ = venue(perpetual)
    order.order_type = OrderType.MARKET
    order.update_exchange_order_id('venue')
    size = '5' if perpetual else '.05'
    row.update(ordType='market', tgtCcy='base_ccy', sz=size, accFillSz=size)
    update = OrderUpdate(order.trading_pair, 1700000001, OrderState.FILLED, order.client_order_id,
                         'venue', misc_updates={'venue_order': row})
    raw = order.to_json()
    raw['okx_order_evidence'] = dict(latest=dict(ordId='venue', uTime=1700000001000, state='FILLED', filled='.05'),
                                     minimum='.05', trades={})
    if perpetual:
        with pytest.raises(FillProofError, match='recovery_order_state_invalid'):
            observe_native_progress(connector, order, update)
    else:
        assert observe_native_progress(connector, order, update) == Decimal('.05')
        restored = InFlightOrder.from_json(json.loads(json.dumps(order.to_json())))
        assert order_evidence(restored).latest == order_evidence(order).latest
        assert restored.amount == Decimal('.1')
    with pytest.raises(FillProofError, match='recovery_order_state_invalid'):
        InFlightOrder.from_json(raw)
    invalid_sizes = [None, True, 'not-a-size', '.04', 'NaN']
    if perpetual:
        invalid_sizes.append('.05')
    for invalid in invalid_sizes:
        raw['okx_order_evidence']['latest']['spot_market_size'] = invalid
        with pytest.raises(FillProofError, match='recovery_order_state_invalid'):
            InFlightOrder.from_json(raw)


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
async def test_spot_cash_cancel_does_not_treat_private_feed_pos_side_as_a_swap_leg(side):
    from hummingbot.core.automatic_recovery import observe_managed_update

    connector, order, row, _ = venue(False)
    order.trade_type = side
    order.update_exchange_order_id('venue')
    row.update(side=side.name.lower(), posSide='long', tdMode='cash', state='canceled', accFillSz='0')
    update = OrderUpdate(order.trading_pair, 1700000001, OrderState.CANCELED, 'client', 'venue', {'venue_order': row})
    assert observe_managed_update(connector, order, update) is not None
    row['tdMode'] = 'cross'
    with pytest.raises(SubmissionBlocked, match='recovery_order_identity_mismatch'):
        observe_managed_update(connector, order, update)


@pytest.mark.asyncio
@pytest.mark.parametrize('side,action,leg', [
    (TradeType.BUY, PositionAction.OPEN, 'long'), (TradeType.SELL, PositionAction.CLOSE, 'long'),
    (TradeType.SELL, PositionAction.OPEN, 'short'), (TradeType.BUY, PositionAction.CLOSE, 'short'),
])
@pytest.mark.parametrize('change', [{}, {'posSide': 'net'}, {'tdMode': 'cash'}, {'sz': '11'}, {'ordType': 'limit'}])
async def test_hedge_terms_agree_at_send_push_restart_and_recovery(side, action, leg, change):
    from hummingbot.connector.okx_order_terms import OrderTerms, order_payload
    from hummingbot.core.automatic_recovery import decode_order_evidence
    from hummingbot.core.okx_fill_proof import FillProofError, matches_empty_cancellation, observe_native_progress

    connector, order, row, _ = venue(True)
    connector._confirmed_position_mode = PositionMode.HEDGE
    order.position, order.trade_type = action, side
    order.update_exchange_order_id('venue')
    row.update(side=side.name.lower(), posSide=leg, tdMode='cross', state='canceled', accFillSz='0')
    row.update(change)
    terms = OrderTerms.tracked(order, perpetual=True)
    request = {k: row[k] for k in ('clOrdId', 'instId', 'side', 'posSide', 'tdMode', 'ordType', 'sz', 'px')}
    generated = order_payload('client', 'BTC-USDT-SWAP', side, OrderType.LIMIT_MAKER, Decimal('100'), Decimal(10),
                              perpetual=True, position_action=action, position_mode=PositionMode.HEDGE)
    assert (generated == request) == (not change)
    assert terms.matches_request(connector, order.trading_pair, request) == (not change)
    size = connector._format_size_to_amount(order.trading_pair, Decimal(row['sz']))
    assert matches_empty_cancellation(row, terms, exchange_id='venue', working_amount=size) == (not change)
    update = OrderUpdate(order.trading_pair, 1700000001, OrderState.CANCELED, 'client', 'venue', {'venue_order': row})
    if change:
        with pytest.raises(SubmissionBlocked):
            decode_order_evidence(connector, order, row)
        with pytest.raises(FillProofError):
            observe_native_progress(connector, order, update)
    else:
        assert decode_order_evidence(connector, order, row) == (OrderState.CANCELED, Decimal(0))
        assert observe_native_progress(connector, order, update) == 0


@pytest.mark.asyncio
async def test_incomplete_private_push_does_not_invalidate_a_signed_observation():
    from hummingbot.core.okx_fill_proof import order_evidence

    connector, order, row, _ = venue(False)
    order.update_exchange_order_id('venue')
    event = OrderUpdate(order.trading_pair, 1700000001, OrderState.FILLED, 'client', 'venue', {'venue_order': row})
    assert observe_managed_update(connector, order, event) is not None
    before = order_evidence(order).snapshot
    row.pop('accFillSz')
    assert observe_managed_update(connector, order, event) is None
    assert order_evidence(order).snapshot == before


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['rest', 'ws'])
@pytest.mark.parametrize('change', [
    {}, {'ordType': 'market'}, {'tdMode': 'cash'}, {'sz': '8'}, {'px': '111'}, {'px': 'bad'}, {'accFillSz': '10'},
])
async def test_revalidate_close_cancel_before_fencing_book(source, change):
    from hummingbot.core.automatic_recovery import decode_order_evidence

    connector, order, row, _ = venue(True)
    order.position = PositionAction.CLOSE
    order.update_exchange_order_id('venue')
    order._managed_recovery_order = True
    row.update(posSide='short', tdMode='cross', cancelSource='31', state='canceled', accFillSz='0')
    row.update(change)
    if source == 'rest':
        del connector._request_order_update  # Exercise the connector, not the fixture's stub.
        connector.exchange_symbol_associated_to_pair = AsyncMock(return_value=row['instId'])
        connector._api_get = AsyncMock(return_value={'code': '0', 'data': [row]})
        await connector._request_order_update(order)
    else:
        connector._order_tracker.start_tracking_order(order)
        connector._order_tracker.process_order_update = Mock()
        await connector._process_order_event_message(row)
    if change:
        with pytest.raises(SubmissionBlocked):
            decode_order_evidence(connector, order, row)
    else:
        assert decode_order_evidence(connector, order, row) == (OrderState.CANCELED, 0)
    assert connector.post_only_close_cancel_ms(order.trading_pair, order.trade_type) == (
        None if change else int(row['uTime']))


@pytest.mark.asyncio
@pytest.mark.parametrize('perpetual', [False, True])
@pytest.mark.parametrize('case', ['live', 'partial', 'absent', 'duplicate', 'wrong_price', 'wrong_mode',
                                  'missing_time', 'old', 'missing_fill', 'changed'])
async def test_fallback_live_order_still_requires_identity_and_fresh_fill_proof(perpetual, case):
    from hummingbot.connector.okx_order_status import OKXOrderNotFoundError

    connector, order, status, fill = venue(perpetual)
    connector._request_order_update = AsyncMock(return_value=dict(code='51603', data=[]))
    connector._request_recovery_order_history = AsyncMock(return_value=dict(code='0', data=[]))
    row = dict(status, cTime='1700000000000', tdMode='cross' if perpetual else 'cash',
               state='live', accFillSz='0', instType='SWAP' if perpetual else 'SPOT')
    if case in ('partial', 'missing_fill'):
        row.update(state='partially_filled', accFillSz='5' if perpetual else '.05')
        fill['fillSz'] = row['accFillSz']
    if case != 'partial':
        connector._request_order_fills = AsyncMock(return_value=dict(code='0', data=[]))
    if case == 'wrong_price':
        row['px'] = '101'
    if case == 'wrong_mode':
        row['tdMode'] = 'isolated'
    if case == 'missing_time':
        del row['cTime']
    if case == 'old':
        row['cTime'] = '1699999999000'
    rows = [] if case == 'absent' else [row, row] if case == 'duplicate' else [row]
    pending = AsyncMock(side_effect=[rows, [] if case == 'changed' else rows])

    async def prove():
        return await read_order_proof(connector, order, terminal_history=True, open_orders=pending)

    if case in ('live', 'partial'):
        proof, trades = await prove()
        assert proof.new_state == (OrderState.OPEN if case == 'live' else OrderState.PARTIALLY_FILLED)
        assert len(trades) == int(case == 'partial')
        assert pending.await_count == 2
        connector._request_order_fills.assert_awaited_once()
    else:
        error = OKXOrderNotFoundError if case in ('absent', 'changed') else IOError if case == 'missing_fill' else SubmissionBlocked
        with pytest.raises(error):
            await prove()
        if case not in ('changed', 'missing_fill'):
            assert order.exchange_order_id is None
            connector._request_order_fills.assert_not_awaited()
