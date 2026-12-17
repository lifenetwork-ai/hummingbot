"""The same OKX position must carry the same evidence at every lifecycle boundary."""
import asyncio
import time
from datetime import datetime, timezone
from decimal import Decimal
from test.hummingbot.connector.derivative.okx_perpetual.test_position_absence_proof import (
    configured,
    position,
    read_positions,
)
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hummingbot.connector.credential_adapters import CredentialAdapterError, OKXCredentialAdapter
from hummingbot.core.admin_reconciliation import ReconciliationRequest, check_market
from hummingbot.core.bot_ownership import BotOwnership
from hummingbot.core.data_type.common import PositionMode
from hummingbot.core.order_submission_guard import SubmissionBlocked


def runtime(reduction=False):
    controller, connector = configured()
    connector._confirmed_position_mode = PositionMode.HEDGE
    if not reduction:
        controller.config.inventory_reduction = {'mode': 'disabled'}
    return controller, connector


async def admin(connector, rows, expected):
    async def read(path_url, **kwargs):
        return dict(code='0', data=[] if path_url.endswith('orders-pending') else rows)

    connector._api_get = read
    return await check_market(connector, 'perpetual', dict(truncated=False, orders=[], fills=[]),
                              ReconciliationRequest(), (expected, False), datetime.now(timezone.utc))


@pytest.mark.asyncio
@pytest.mark.parametrize('side', ['long', 'short'])
@pytest.mark.parametrize('change', [
    {'mgnMode': None, 'pos': '0'}, {'mgnMode': 'bad', 'pos': '0'}, {'mgnMode': 'isolated'},
    {'pos': '-2'}, {'posSide': 'unknown'}, {'uTime': 'bad'},
])
@pytest.mark.parametrize('boundary', ['stream', 'poll', 'startup', 'admin', 'recovery'])
async def test_invalid_position_cannot_erase_risk_or_look_verified(side, change, boundary):
    ctl, connector = runtime()
    initial = dict(position(side, '28'), uTime='1000', tradeId='20')
    connector._api_get = AsyncMock(return_value=dict(code='0', data=[initial]))
    proof = await connector.reconcile_position_snapshot()
    assert not ctl.exposure_within_caps()
    row = {**initial, 'uTime': '1100', 'tradeId': '21', **change}
    if row.get('mgnMode') is None:
        del row['mgnMode']
    connector._api_get = AsyncMock(return_value=dict(code='0', data=[row]))
    if boundary == 'admin':
        # Even if absolute quantity matches the ledger, a bad leg cannot prove a match.
        key = ('BTC-USDT', 'LONG' if row['posSide'] == 'long' else 'SHORT')
        expected = {key: abs(Decimal(row['pos'])) / 10} if Decimal(row['pos']) else {}
        result = await admin(connector, [row], expected)
        assert not result['complete'] and result['state'] != 'matched'
        return
    if boundary == 'recovery':
        with pytest.raises(CredentialAdapterError):
            await OKXCredentialAdapter(environ={'OKX_TRADING_ENV': 'demo'}).cleanup_positions(connector)
        return
    if boundary == 'stream':
        try:
            await connector._process_account_position_event(row)
        except ValueError:
            pass  # The native listener catches rejected frames.
        assert connector._poll_notifier.refresh.is_set()
    elif boundary == 'poll':
        await connector._update_positions()
    else:
        with pytest.raises(ValueError):
            await connector.reconcile_position_snapshot()
    assert not connector.position_snapshot_is_current(proof)
    assert [abs(p.amount) for p in connector.account_positions.values()] == [Decimal('2.8')]
    assert not ctl.exposure_within_caps()
    assert not connector.position_fill_confirmations
    await read_positions(connector, dict(initial, pos='1', uTime='1200', tradeId='22'))
    assert ctl.exposure_within_caps()


@pytest.mark.asyncio
@pytest.mark.parametrize('reduction', [True, False])
@pytest.mark.parametrize('side', ['long', 'short', 'flat'])
async def test_position_freshness_and_reconnect_apply_before_entry_even_without_reduction(monkeypatch, reduction, side):
    now = time.time()
    monkeypatch.setattr(time, 'time', lambda: now)
    ctl, connector = runtime(reduction)
    rows = [] if side == 'flat' else [dict(position(side), uTime='1200')]
    await read_positions(connector, *rows)
    assert ctl.exposure_within_caps()
    assert not ctl.request_reduction_position_refresh()
    now += 300
    assert not ctl.exposure_within_caps()
    assert ctl.request_reduction_position_refresh()
    connector._api_get = AsyncMock(side_effect=ConnectionError())
    await connector._update_positions()
    assert not ctl.exposure_within_caps()
    await read_positions(connector, *rows)
    assert ctl.exposure_within_caps()


@pytest.mark.asyncio
@pytest.mark.parametrize('leg', ['long', 'short'])
async def test_bad_private_margin_fences_inflight_read_until_next_signed_confirmation(leg):
    ctl, connector = runtime()
    original = dict(position(leg, '28'), uTime='1200')
    await read_positions(connector, original)
    entered, resume = asyncio.Event(), asyncio.Event()

    async def delayed(**kwargs):
        entered.set()
        await resume.wait()
        return dict(code='0', data=[])

    connector._api_get = delayed
    task = asyncio.create_task(connector._update_positions())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        with pytest.raises(ValueError):
            await connector._process_account_position_event(dict(original, pos='0', mgnMode='', uTime='1201'))
    finally:
        resume.set()
        await task
    assert not ctl.exposure_within_caps()
    assert not connector.position_absence_times
    await read_positions(connector)
    assert ctl.exposure_within_caps()


@pytest.mark.asyncio
@pytest.mark.parametrize('side', ['long', 'short'])
async def test_matching_leg_survives_fresh_startup_and_agrees_with_admin_and_recovery(side):
    ctl, connector = runtime()
    row = dict(position(side, '3'), uTime='1200', tradeId='23')
    expected = {('BTC-USDT', side.upper()): Decimal('0.3')}
    await read_positions(connector, row)
    await connector._process_account_position_event(dict(row, tradeId='22', pos='7'))
    before = ctl._exposure()
    assert before == ((Decimal('.3'), 0) if side == 'long' else (0, Decimal('.3')))
    ctl, connector = runtime()
    connector._api_get = AsyncMock(return_value=dict(code='0', data=[row]))
    proof = await connector.reconcile_position_snapshot()
    assert connector.position_snapshot_is_current(proof) and ctl._exposure() == before
    assert (await admin(connector, [row], expected))['state'] == 'matched'
    adapter = OKXCredentialAdapter(environ={'OKX_TRADING_ENV': 'demo'})
    assert await adapter.cleanup_positions(connector) == expected
    assert ctl._exposure() == before


@pytest.mark.asyncio
@pytest.mark.parametrize('side', ['long', 'short'])
async def test_duplicate_leg_cannot_be_summed_into_a_matching_balance(side):
    ctl, connector = runtime()
    row = dict(position(side), uTime='1200')
    await read_positions(connector, row, row)
    assert not ctl.exposure_within_caps()
    with pytest.raises(ValueError):
        await connector.reconcile_position_snapshot()
    adapter = OKXCredentialAdapter(environ={'OKX_TRADING_ENV': 'demo'})
    with pytest.raises(CredentialAdapterError):
        await adapter.cleanup_positions(connector)
    expected = {('BTC-USDT', side.upper()): Decimal('.4')}
    assert not (await admin(connector, [row, row], expected))['complete']


@pytest.mark.asyncio
@pytest.mark.parametrize('size', ['0', '3', '-3'])
async def test_net_observation_cannot_verify_a_hedge_account_even_if_flat(size):
    _, connector = runtime()
    row = dict(position('net', size), uTime='1200')
    leg = 'SHORT' if size.startswith('-') else 'LONG'
    expected = {('BTC-USDT', leg): abs(Decimal(size)) / 10} if size != '0' else {}
    review = await admin(connector, [row], expected)
    assert not review['complete']
    with pytest.raises(CredentialAdapterError):
        await OKXCredentialAdapter(environ={'OKX_TRADING_ENV': 'demo'}).cleanup_positions(connector)


@pytest.mark.asyncio
@pytest.mark.parametrize('symbol', ['BTC-USDT-SWAP', 'ETH-USDT-SWAP'])
@pytest.mark.parametrize('side', ['net', 'long'])
async def test_recovery_reader_uses_verified_account_mode_even_for_flat_rows(symbol, side):
    from hummingbot.cli.recovery_runtime import RecoveryReader
    from hummingbot.core.recovery_venue import VenueProof

    _, connector = runtime()
    # A read-only connector starts in the default mode. Recovery verifies the
    # account by signed GET and must not depend on a trading loop updating it.
    connector._perpetual_trading.set_position_mode(PositionMode.ONEWAY)
    connector._confirmed_position_mode = None
    row = dict(position(side, '0'), instId=symbol)

    async def read(path_url, **kwargs):
        if path_url == '/api/v5/account/config':
            return dict(code='0', data=[dict(uid='123', posMode='long_short_mode', acctLv='2')])
        assert path_url == '/api/v5/account/positions' and kwargs['params'] == {'instType': 'SWAP'}
        return dict(code='0', data=[row])

    connector._api_get = read
    venue = VenueProof({connector.name: RecoveryReader(connector)}, {connector.name: dict(account_id='www:123')},
                       route='', since=0, end=0, max_pages=1)
    await venue.verify_accounts()
    if side == 'net':
        with pytest.raises(CredentialAdapterError, match='cleanup_position_invalid'):
            await venue.exposure({})
    else:
        await venue.exposure({})


@pytest.mark.asyncio
@pytest.mark.parametrize('side', ['long', 'short'])
@pytest.mark.parametrize('boundary', ['startup', 'admin', 'recovery'])
@pytest.mark.parametrize('cross_size', ['0', '2'])
async def test_isolated_position_cannot_complete_an_equal_cross_hold(side, boundary, cross_size):
    ctl, connector = runtime()
    rows = [dict(position(side, '3'), mgnMode='isolated', posId='101')]
    if cross_size != '0':
        rows.append(position(side, cross_size))
    total = (Decimal(cross_size) + 3) / 10
    expected = {('BTC-USDT', side.upper()): total}
    connector._api_get = AsyncMock(return_value=dict(code='0', data=rows))
    if boundary == 'admin':
        result = await admin(connector, rows, expected)
        assert not result['complete'] and result['state'] == 'incomplete'
        assert 'unsupported_position_margin_mode' in result['reasons']
    elif boundary == 'recovery':
        with pytest.raises(CredentialAdapterError, match='unsupported_cleanup_mode'):
            await OKXCredentialAdapter(environ={'OKX_TRADING_ENV': 'demo'}).cleanup_positions(connector)
    else:
        await connector.reconcile_position_snapshot()
        hold = SimpleNamespace(connector_name=connector.name, trading_pair='BTC-USDT',
                               net_amount_base=total if side == 'long' else -total)
        orchestrator = SimpleNamespace(positions_held={'maker': [hold]})
        core = SimpleNamespace(strategy=SimpleNamespace(executor_orchestrator=orchestrator))
        with pytest.raises(SubmissionBlocked):
            BotOwnership._verify_positions(core, connector)
        assert sum(ctl._exposure()) == total
        assert sum(ctl._reduction_venue()) == Decimal(cross_size) / 10


@pytest.mark.asyncio
@pytest.mark.parametrize('symbol', ['BTC-USDT-SWAP', 'ETH-USDT-SWAP'])
async def test_conflicting_account_snapshot_requires_signed_hedge_reconfirmation(symbol):
    _, connector = runtime()
    empty = dict(code='0', data=[])
    connector._api_get = AsyncMock(side_effect=[
        empty,
        dict(code='0', data=[dict(position('net', '0'), instId=symbol)]),
        dict(code='0', data=[dict(posMode='net_mode')]),
        dict(code='0', data=[dict(posMode='long_short_mode')]),
        empty,
    ])
    proof = await connector.reconcile_position_snapshot()
    with pytest.raises(ValueError):
        await connector.reconcile_position_snapshot()
    assert not connector.position_snapshot_is_current(proof)
    with pytest.raises(SubmissionBlocked, match='position mode'):
        await connector.reconcile_position_snapshot()
    assert connector.position_mode == PositionMode.HEDGE
    fresh = await connector.reconcile_position_snapshot()
    assert connector.position_snapshot_is_current(fresh)
    assert [call.kwargs['path_url'].split('/')[-1] for call in connector._api_get.await_args_list] == [
        'positions', 'positions', 'config', 'config', 'positions']
