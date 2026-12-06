"""A slow history read must not starve native position freshness requests."""
import asyncio
from test.hummingbot.strategy_v2.controllers.test_reduction_controller import maker
from unittest.mock import AsyncMock

import pytest

from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative


@pytest.mark.asyncio
@pytest.mark.parametrize('during', ['time_sync', 'positions'])
async def test_position_refresh_during_native_poll_only_repeats_the_required_read(during):
    connector = OkxPerpetualDerivative(trading_pairs=['BTC-USDT'], trading_required=False)
    entered, release = asyncio.Event(), asyncio.Event()
    completed = asyncio.Queue()

    async def pause():
        entered.set()
        await release.wait()

    connector._update_time_synchronizer = AsyncMock(side_effect=pause if during == 'time_sync' else None)
    connector._update_positions = AsyncMock(side_effect=pause if during == 'positions' else None)
    connector._update_trade_history = AsyncMock()
    connector._update_balances = AsyncMock()
    connector._update_order_status = AsyncMock()
    fetch = connector._status_polling_loop_fetch_updates

    async def observe_poll(**kwargs):
        await fetch(**kwargs)
        completed.put_nowait(None)

    connector._status_polling_loop_fetch_updates = observe_poll
    task = asyncio.create_task(connector._status_polling_loop())
    try:
        connector._poll_notifier.set()
        await asyncio.wait_for(entered.wait(), 1)
        assert connector.request_position_refresh()
        release.set()
        await asyncio.wait_for(completed.get(), 1)
        connector._update_time_synchronizer.assert_awaited_once()
        connector._update_order_status.assert_awaited_once()
        connector._update_balances.assert_awaited_once()
        connector._update_trade_history.assert_awaited_once()
        assert connector._update_positions.await_count == (2 if during == 'positions' else 1)
        assert connector.request_position_refresh()  # Idle worker still wakes.
        await asyncio.wait_for(completed.get(), 1)
        connector._update_balances.assert_awaited_once()
        assert connector._update_positions.await_count == (3 if during == 'positions' else 2)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_canceled_poll_cannot_clear_the_active_poll_after_a_network_restart():
    connector = OkxPerpetualDerivative(trading_pairs=['BTC-USDT'], trading_required=False)
    entered = asyncio.Queue()
    release_old = asyncio.Event()

    async def sync():
        entered.put_nowait(None)
        try:
            await asyncio.Event().wait()
        finally:
            await release_old.wait()

    connector._update_time_synchronizer = sync
    old = connector._status_polling_task = asyncio.create_task(connector._status_polling_loop())
    tasks = [old]
    try:
        connector._poll_notifier.set()
        await asyncio.wait_for(entered.get(), 1)
        await connector.stop_network()
        tasks.append(asyncio.create_task(connector._status_polling_loop()))
        connector._poll_notifier.set()
        await asyncio.wait_for(entered.get(), 1)
        release_old.set()
        await asyncio.gather(old, return_exceptions=True)
        assert connector.request_position_refresh()
        assert not connector._poll_notifier.is_set()
    finally:
        release_old.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_position_request_is_served_while_the_same_account_poll_waits_for_history():
    controller, _, _ = maker('1', '0')
    connector = OkxPerpetualDerivative(trading_pairs=['BTC-USDT'], trading_required=False)
    controller.market_data_provider.get_connector_with_fallback.return_value = connector
    connector._poll_notifier.set()  # The native poll is already active.
    first, second, history = asyncio.Event(), asyncio.Event(), asyncio.Event()
    reads = 0

    async def positions():
        nonlocal reads
        reads += 1
        connector.position_snapshot_times['BTC-USDT'] = controller.market_data_provider.time()
        (first if reads == 1 else second).set()

    connector._update_positions = AsyncMock(side_effect=positions)
    connector._update_trade_history = AsyncMock(side_effect=history.wait)
    connector._update_order_status = AsyncMock()
    connector._update_balances = AsyncMock()
    task = asyncio.create_task(connector._status_polling_loop_fetch_updates())
    try:
        await asyncio.wait_for(first.wait(), 1)
        controller.market_data_provider.time.return_value = 1011
        controller.request_reduction_position_refresh()
        await asyncio.wait_for(second.wait(), .1)
        assert not task.done() and not history.is_set()
        assert connector.position_snapshot_times['BTC-USDT'] == 1011
        assert connector._update_trade_history.await_count == 1
        assert connector._update_order_status.await_count == 1
        assert connector._update_balances.await_count == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_requests_during_a_position_read_coalesce_into_one_serial_followup():
    connector = OkxPerpetualDerivative(trading_pairs=['BTC-USDT'], trading_required=False)
    entered, release = asyncio.Event(), asyncio.Event()
    reads = active = peak = 0

    async def positions():
        nonlocal reads, active, peak
        reads += 1
        active += 1
        peak = max(peak, active)
        try:
            if reads == 1:
                entered.set()
                await release.wait()
        finally:
            active -= 1

    connector._update_positions = AsyncMock(side_effect=positions)
    for method in ('_update_trade_history', '_update_order_status', '_update_balances'):
        setattr(connector, method, AsyncMock())
    task = asyncio.create_task(connector._status_polling_loop_fetch_updates())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        assert connector.request_position_refresh()
        assert not any(connector.request_position_refresh() for _ in range(20))
        release.set()
        await asyncio.wait_for(task, 1)
        assert reads == 2 and peak == 1 and active == 0
        assert not connector._poll_notifier.refresh.is_set()
        for method in ('_update_trade_history', '_update_order_status', '_update_balances'):
            getattr(connector, method).assert_awaited_once()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['history', 'positions', 'cancel'])
async def test_failed_or_cancelled_poll_drains_all_native_readers(failure):
    connector = OkxPerpetualDerivative(trading_pairs=['BTC-USDT'], trading_required=False)
    entered, release = asyncio.Event(), asyncio.Event()
    active, canceled = set(), set()

    async def read(name):
        active.add(name)
        if len(active) == 4:
            entered.set()
        try:
            await release.wait()
            if name == failure:
                raise OSError('account read unavailable')
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            canceled.add(name)
            raise
        finally:
            active.remove(name)

    for method, name in (('_update_trade_history', 'history'), ('_update_order_status', 'orders'),
                         ('_update_balances', 'balances'), ('_update_positions', 'positions')):
        async def native_read(name=name):
            return await read(name)
        setattr(connector, method, AsyncMock(side_effect=native_read))
    task = asyncio.create_task(connector._status_polling_loop_fetch_updates())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        if failure == 'cancel':
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
        else:
            release.set()
            with pytest.raises(OSError, match='account read unavailable'):
                await asyncio.wait_for(task, 1)
        assert not active
        assert canceled == {'history', 'orders', 'balances', 'positions'} - {failure}
        assert connector.position_snapshot_times == {}
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_spot_post_fill_balance_can_refresh_while_order_status_waits():
    import time

    from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
    from hummingbot.core.web_assistant.connections.connections_factory import ConnectionsFactory

    connector = OkxExchange('', '', '', trading_pairs=['BTC-USDT'], trading_required=False)
    connector._web_assistants_factory._connections_factory = object.__new__(ConnectionsFactory)
    balances = asyncio.Queue()
    entered, release = asyncio.Event(), asyncio.Event()

    async def signed(*args, **kwargs):
        balances.put_nowait(1)
        return {'code': '0', 'data': [{'uTime': '1700000001000', 'details': []}]}

    async def status():
        entered.set()
        await release.wait()

    connector._api_request = signed
    connector._update_order_status = status
    connector._update_time_synchronizer = AsyncMock()
    connector._poll_notifier.set()
    task = asyncio.create_task(connector._status_polling_loop())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.wait_for(balances.get(), 2)
        connector.request_fill_confirmation(time.monotonic_ns())
        await asyncio.wait_for(balances.get(), 1)
        assert not release.is_set()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await connector._web_assistants_factory.close()
