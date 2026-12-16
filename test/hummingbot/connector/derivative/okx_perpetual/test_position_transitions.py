"""Exercise OKX position transitions with deterministic event histories in connector CI."""
import asyncio
import time
from decimal import Decimal
from itertools import product
from test.hummingbot.connector.derivative.okx_perpetual.test_position_absence_proof import (
    configured,
    position,
    read_positions,
)
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hummingbot.core.data_type.common import PositionMode, TradeType


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['quantity', 'removed', 'extra'])
async def test_startup_proof_rechecks_engine_legs_before_admission(change):
    _, connector = configured()
    connector._confirmed_position_mode = PositionMode.HEDGE
    connector._api_get = AsyncMock(return_value=dict(code='0', data=[position()]))
    proof = await connector.reconcile_position_snapshot()
    key, leg = next(iter(connector.account_positions.items()))
    if change == 'quantity':
        leg.update_position(amount=Decimal('9'))
    elif change == 'removed':
        connector._perpetual_trading.remove_position(key)
    else:
        connector._perpetual_trading.set_position('unexpected', leg)
    assert not connector.position_snapshot_is_current(proof)
    assert connector.position_snapshot_is_current(await connector.reconcile_position_snapshot())


@pytest.mark.asyncio
async def test_position_proof_cannot_move_to_an_unverified_engine_quantity():
    ctl, connector = configured()
    tick = int(time.time() * 1000) - 1000
    row = dict(position(), uTime=str(tick))
    await read_positions(connector, row)
    next(iter(connector.account_positions.values())).update_position(amount=Decimal('9'))
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        ctl._reduction_venue()
    executor = SimpleNamespace(config=SimpleNamespace(side=TradeType.BUY))
    assert not ctl._entry_account_covers_fill(executor, (tick - 1) / 1000)
    await read_positions(connector, row)
    assert ctl._reduction_venue() == (Decimal('.2'), 0)


@pytest.mark.asyncio
@pytest.mark.parametrize('leg', ['long', 'short'])
@pytest.mark.parametrize('source', ['poll', 'startup'])
async def test_invalid_read_after_private_refresh_cannot_mix_old_quantity_and_pending_clock(leg, source):
    ctl, connector = configured()
    connector._confirmed_position_mode = PositionMode.HEDGE
    tick = int(time.time() * 1000) - 2000
    rows = [dict(position(side), uTime=str(tick)) for side in ('long', 'short')]
    await read_positions(connector, *rows)

    async def racing(**kwargs):
        for row in rows:
            await connector._process_account_position_event(dict(row, uTime=str(tick + 100)))
        return dict(code='0', data=[dict(rows[0], uTime='bad')])

    connector._api_get = racing
    if source == 'startup':
        with pytest.raises(ValueError, match='snapshot is invalid'):
            await connector.reconcile_position_snapshot()
    else:
        await connector._update_positions()
    close = dict(position(leg, '0'), uTime=str(tick + 900))
    await connector._process_account_position_event(close)
    executor = SimpleNamespace(config=SimpleNamespace(side=TradeType.BUY if leg == 'long' else TradeType.SELL))
    assert not ctl._entry_account_covers_fill(executor, (tick + 500) / 1000, 1, 123)
    assert len(connector.account_positions) == 2  # Retain risk until signed confirmation.
    with pytest.raises(ValueError, match='reduction_position_unavailable'):
        ctl._reduction_venue()
    await read_positions(connector, close, *(dict(row, uTime=str(tick + 100)) for row in rows if row['posSide'] != leg))
    assert ctl._exposure() == ((0, Decimal('.2')) if leg == 'long' else (Decimal('.2'), 0))


@pytest.mark.asyncio
@pytest.mark.parametrize('leg', ['long', 'short'])
@pytest.mark.parametrize('mode', ['cross', 'isolated'])
@pytest.mark.parametrize('outcome', ['flat', 'replaced', 'invalid'])
@pytest.mark.parametrize('reduction', ['disabled', 'close_first'])
async def test_late_metadata_cannot_publish_over_signed_read(leg, mode, outcome, reduction):
    ctl, connector = configured()
    if reduction == 'disabled':
        ctl.config.inventory_reduction = {'mode': 'disabled'}
    await read_positions(connector)
    assert ctl._exposure() == (0, 0)
    connector._contract_sizes.clear()
    entered, release = asyncio.Event(), asyncio.Event()

    async def metadata():
        entered.set()
        await release.wait()

    connector.trading_pair_symbol_map = metadata
    row = dict(position(leg, '8'), uTime='1200', posId='1234', mgnMode=mode, tradeId='19')
    pending = asyncio.create_task(connector._process_account_position_event(row))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        with pytest.raises(ValueError, match='reduction_position_unavailable'):
            ctl._exposure()
        connector._contract_sizes['BTC-USDT'] = Decimal('.1')
        if outcome == 'flat':
            await read_positions(connector)
        elif outcome == 'replaced':
            await read_positions(connector, dict(row, pos='3', tradeId='20'))
        else:
            await read_positions(connector, dict(row, uTime='bad'))
    finally:
        release.set()
        await pending
    if outcome == 'invalid':
        assert not connector.position_observations and not connector.position_fill_confirmations
        await read_positions(connector)
    await connector._process_account_position_event(row)
    expected = Decimal('.3') if outcome == 'replaced' else Decimal(0)
    assert ctl._exposure() == ((expected, 0) if leg == 'long' else (0, expected))
    await connector._process_account_position_event(dict(row, pos='4', tradeId='21'))
    assert ctl._exposure() == ((Decimal('.4'), 0) if leg == 'long' else (0, Decimal('.4')))


@pytest.mark.asyncio
@pytest.mark.parametrize('leg', ['long', 'short'])
@pytest.mark.parametrize('mode', ['cross', 'isolated'])
async def test_position_state_machine(leg, mode):
    """Enumerate all three-step suffixes after a verified open, checking every prefix.

    The model knows only the signed checkpoint, native execution order and whether
    a new signed read is required. No connector internals drive its expectations.
    """
    events = ('old', 'replay', 'advance', 'fault', 'flat', 'confirm', 'startup')
    for history in product(events, repeat=3):
        ctl, connector = configured()
        connector._confirmed_position_mode = PositionMode.HEDGE
        row = dict(position(leg), uTime='1100', posId='101', mgnMode=mode, tradeId='20')
        await read_positions(connector, row)
        verified, active = True, True
        for index, event in enumerate(history, start=1):
            prefix = history[:index]
            if event == 'fault':
                with pytest.raises(ValueError, match='timestamp'):
                    await connector._process_account_position_event(dict(row, uTime='bad'))
                verified = False
            elif event in ('old', 'replay', 'advance'):
                push = row
                if event == 'old':
                    push = dict(row, pos='99', tradeId=str(int(row['tradeId']) - 1))
                elif event == 'advance':
                    row = push = dict(row, pos=str(int(row['pos']) + 1), tradeId=str(int(row['tradeId']) + 1))
                    active = True
                await connector._process_account_position_event(push)
            else:
                if event == 'flat':
                    active = False
                signed = [row] if active else []
                if event == 'startup':
                    connector._api_get = AsyncMock(return_value=dict(code='0', data=signed))
                    proof = await connector.reconcile_position_snapshot()
                    assert connector.position_snapshot_is_current(proof), prefix
                else:
                    await read_positions(connector, *signed)
                verified = True
            if not verified:
                assert not connector.position_observations and not connector.position_fill_confirmations, prefix
                with pytest.raises(ValueError, match='reduction_position_unavailable'):
                    ctl._exposure()
                continue
            size = Decimal(row['pos']) / 10 if active else Decimal(0)
            expected = (size, 0) if leg == 'long' else (0, size)
            assert ctl._exposure() == expected, prefix
            assert ctl._reduction_venue() == (expected if mode == 'cross' else (0, 0)), prefix
