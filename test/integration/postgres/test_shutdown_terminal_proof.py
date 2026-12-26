"""Shutdown reuses one strong proof per phase, never across the checkpoint."""
import asyncio
import copy
import threading
from contextlib import ExitStack, asynccontextmanager
from decimal import Decimal
from test.hummingbot.strategy_v2.controllers.test_quote_guard import order as make_order
from test.integration.postgres.test_ownership import owned as _owned, reconciliation_core
from test.integration.postgres.test_spot_outflow import buy, setup
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text

from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
from hummingbot.connector.okx_order_status import OKX_RATE_LIMIT_CODE, OKXRateLimitError
from hummingbot.core.bot_ownership import OwnershipLost
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.data_type.trade_fee import TradeFeeSchema
from hummingbot.core.event.events import BuyOrderCreatedEvent, MarketEvent
from hummingbot.core.order_submission_guard import SubmissionBlocked
from hummingbot.core.rate_oracle.rate_oracle import RateOracle
from hummingbot.model.db_migration.postgres.locks import OWNER_KEY, OWNER_NAMESPACE
from hummingbot.model.order import Order
from hummingbot.model.trade_fill import TradeFill

owned = _owned


@pytest.mark.parametrize('failure', ['status', 'fills', 'http-rate-limit', 'okx-rate-limit',
                                     'persistent', 'unauthorized', 'malformed'])
def test_prepared_cutover_retries_only_transient_venue_reads(owned, failure):
    core = reconciliation_core(owned)
    core.strategy.executor_orchestrator = object()
    core.cancel_outstanding_orders = AsyncMock(return_value=True)
    order = make_order('sell', TradeType.SELL, state=OrderState.CANCELED, exchange_id='venue-sell')
    owned.market.in_flight_orders = {order.client_order_id: order}
    owned.market._order_tracker.process_order_update = AsyncMock()
    status = SimpleNamespace(exchange_order_id=order.exchange_order_id)
    unavailable = OSError('Error executing request GET offline. HTTP status is 503. Error: unavailable')
    if failure == 'persistent':
        statuses = [unavailable] * 3
    elif failure == 'unauthorized':
        statuses = [OSError('Error executing request GET offline. HTTP status is 401. Error: unauthorized'), status]
    elif failure == 'malformed':
        statuses = [OSError('Malformed OKX order-status data.'), status]
    elif failure == 'http-rate-limit':
        statuses = [OSError('HTTP status is 429. rate limited'), status, status]
    elif failure == 'okx-rate-limit':
        statuses = [OKXRateLimitError('OKX temporarily rate limited the order status'), status, status]
    else:
        statuses = [unavailable, status, status] if failure == 'status' else [status, status]
    owned.market._request_order_status = AsyncMock(side_effect=statuses)
    owned.market._all_trade_updates_for_order = AsyncMock(side_effect=[unavailable, [], []] if failure == 'fills' else [[], []])

    async def shutdown(**kwargs):
        assert kwargs['keep_market_data']
        proof = await core.before_position_checkpoint({'sell': ('okx', order)})
        assert set(proof) == {'sell'}
        await core.after_order_cancellation()
        return True

    core.shutdown = shutdown
    if failure in ('status', 'fills', 'http-rate-limit', 'okx-rate-limit'):
        assert owned.loop.run_until_complete(owned.owner.shutdown_core(core, keep_market_data=True))
        assert owned.market._request_order_status.await_count == (2 if failure == 'fills' else 3)
        assert owned.market._all_trade_updates_for_order.await_count == (3 if failure == 'fills' else 2)
        assert owned.market._order_tracker.process_order_update.await_count == 2
        assert not owned.store.read()['recovery_state'].get('halt')
    else:
        with pytest.raises(OSError):
            owned.loop.run_until_complete(owned.owner.shutdown_core(core, keep_market_data=True))
        assert owned.market._request_order_status.await_count == (3 if failure == 'persistent' else 1)
        owned.market._all_trade_updates_for_order.assert_not_awaited()
        owned.market._order_tracker.process_order_update.assert_not_awaited()
        assert owned.store.read()['recovery_state']['halt']
    assert not owned.owner.allow_new_orders


@pytest.mark.parametrize('prepared_handoff, read_slots', [(False, 6), (True, 10)])
def test_sideways_rollover_proves_twenty_orders_with_bounded_shared_reads(owned, prepared_handoff, read_slots):
    core = reconciliation_core(owned)
    core.strategy.executor_orchestrator = object()
    core.cancel_outstanding_orders = AsyncMock(return_value=True)
    orders = [make_order(str(i), TradeType.BUY if i < 10 else TradeType.SELL,
                         state=OrderState.CANCELED, exchange_id=f'venue-{i}') for i in range(20)]
    owned.market.in_flight_orders = {order.client_order_id: order for order in orders}
    owned.market._all_trade_updates_for_order = AsyncMock(return_value=[])
    owned.market._order_tracker.process_order_update = AsyncMock()
    active = peak = 0

    async def status(order):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(.005)
            return SimpleNamespace(exchange_order_id=order.exchange_order_id)
        finally:
            active -= 1

    owned.market._request_order_status = AsyncMock(side_effect=status)

    async def shutdown(**kwargs):
        proof = await core.before_position_checkpoint({
            order.client_order_id: ('okx', order) for order in orders})
        assert set(proof) == set(owned.market.in_flight_orders)
        await core.after_order_cancellation()
        return True

    core.shutdown = shutdown
    assert owned.loop.run_until_complete(owned.owner.shutdown_core(core, keep_market_data=prepared_handoff))
    assert peak == read_slots
    assert [call.args[0] for call in owned.market._request_order_status.await_args_list].count(orders[0]) == 2
    assert owned.market._all_trade_updates_for_order.await_count == 40
    assert owned.market._order_tracker.process_order_update.await_count == 40
    assert not owned.store.read()['recovery_state'].get('halt')


@pytest.mark.parametrize('paused_stage', ['initial', 'final'])
def test_only_one_shutdown_owns_the_checkpoint_lifecycle(owned, monkeypatch, paused_stage):
    core = reconciliation_core(owned)
    core.shutdown = AsyncMock(return_value=True)
    write_checkpoint = owned.owner._write_shutdown_recovery

    async def exercise():
        paused, resume = asyncio.Event(), asyncio.Event()

        async def hold_checkpoint(change, deadline, *, stage):
            if stage == paused_stage:
                paused.set()
                await resume.wait()
            return await write_checkpoint(change, deadline, stage=stage)

        write = AsyncMock(side_effect=hold_checkpoint)
        monkeypatch.setattr(owned.owner, '_write_shutdown_recovery', write)
        first = asyncio.create_task(owned.owner.shutdown_core(core, timeout=8))
        try:
            await asyncio.wait_for(paused.wait(), 2)
            assert owned.owner._core_shutdown_task is None
            before = write.await_count
            assert not await asyncio.wait_for(owned.owner.shutdown_core(core, timeout=8), 1)
            assert write.await_count == before
            with pytest.raises(SubmissionBlocked, match='Drain runtime shutdown'):
                owned.owner.release()
            resume.set()
            assert await asyncio.wait_for(first, 2)
        finally:
            resume.set()
            await asyncio.gather(first, return_exceptions=True)
        core.shutdown.assert_awaited_once()
        assert [call.kwargs['stage'] for call in write.await_args_list] == ['initial', 'final']
        recovery = owned.store.read()['recovery_state']
        assert not recovery.get('halt') and not recovery.get('shutdown_incomplete')

    owned.loop.run_until_complete(exercise())


@pytest.mark.parametrize('deadline_expires', [False, True])
def test_cancelled_shutdown_drains_the_child_without_losing_ownership(owned, deadline_expires):
    core = reconciliation_core(owned)

    async def exercise():
        entered, draining, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        completed = False
        child = None

        async def shutdown(**kwargs):
            nonlocal child, completed
            child = asyncio.current_task()
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                draining.set()
                await release.wait()
                completed = True
                raise

        core.shutdown = AsyncMock(side_effect=shutdown)
        parent = asyncio.create_task(owned.owner.shutdown_core(core, timeout=1.5 if deadline_expires else 8))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            parent.cancel()
            await asyncio.wait_for(draining.wait(), 2)
            parent.cancel()
            await asyncio.sleep(0)
            assert not parent.done()
            assert not await owned.owner.shutdown_core(core, timeout=8)
            with pytest.raises(SubmissionBlocked, match='Drain runtime shutdown'):
                owned.owner.release()
            assert owned.store.read()['recovery_state']['shutdown_incomplete']
            if not deadline_expires:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(parent), 3)
            if deadline_expires:
                assert not child.done()
                with pytest.raises(SubmissionBlocked, match='Drain runtime shutdown'):
                    owned.owner.release()
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await child
            assert completed and owned.owner._core_shutdown_task is None
            core.shutdown.assert_awaited_once()
        finally:
            release.set()
            if not parent.done() and not parent.cancelling():
                parent.cancel()
            await asyncio.gather(parent, return_exceptions=True)
            if child is not None:
                if not child.done() and not child.cancelling():
                    child.cancel()
                await asyncio.gather(child, return_exceptions=True)

    owned.loop.run_until_complete(exercise())


def canceled_buy(owned, monkeypatch, *, delayed=False):
    session, _ = setup(owned, window_seconds=3600)
    order = buy(owned, session)
    order.update_exchange_order_id('42')
    order.current_state = OrderState.CANCELED
    # Use the projection's database clock so setup latency cannot move the
    # simulated fill ahead of the end of its observed cashflow window.
    stamp = str(owned.owner.spot_outflow.projection.now_ms - 100)
    state = dict(ordId='42', clOrdId='a', instId='LIFE-USDT', side='buy', sz='5', px='10',
                 state='canceled', accFillSz='2', uTime=stamp, tdMode='cash', ordType='post_only')
    fills = [dict(tradeId='1', billId='1', ordId='42', instId='LIFE-USDT', side='buy',
                  fillSz='2', fillPx='10', fee='-.2', feeCcy='USDT', ts=stamp)]
    requests = []
    elapsed = 0
    clock_origin = owned.loop.time()

    async def read(kind, data):
        nonlocal elapsed
        requests.append(kind)
        if delayed:
            # Deterministic venue latency on the native 8s deadline; no wall
            # sleeps and no change to the financial/database monotonic clocks.
            elapsed += 1.25
        await asyncio.sleep(0)
        return dict(code='0', data=copy.deepcopy(data))

    if delayed:
        monkeypatch.setattr(owned.loop, 'time', lambda: clock_origin + elapsed)

    async def status(order):
        return await read('status', [state])

    async def trades(*args, **kwargs):
        return await read('fills', fills)
    owned.market._request_order_update = AsyncMock(side_effect=status)
    owned.market._request_order_fills = AsyncMock(side_effect=trades)
    for name in ('_request_order_status', '_order_update_from_data', '_all_trade_updates_for_order',
                 '_trade_update_pages', '_fill_pages_for_order', '_trade_update_from_fill'):
        setattr(owned.market, name, MethodType(getattr(OkxExchange, name), owned.market))
    owned.market.trade_fee_schema.return_value = TradeFeeSchema()
    monkeypatch.setattr(RateOracle.get_instance(), '_prices', {'LIFE-USDT': Decimal('10')})
    owned.market._order_tracker.start_tracking_order(order)

    async def terminal(update):
        order.update_with_order_update(update)
    owned.market._order_tracker.process_order_update = AsyncMock(side_effect=terminal)
    core = reconciliation_core(owned)
    core.strategy.executor_orchestrator = object()
    core.cancel_outstanding_orders = AsyncMock(return_value=True)
    return core, order, state, fills, requests


@pytest.mark.parametrize('fault', ['cross', 'market', 'missing_mode', 'missing_type', 'changed_mode',
                                   'changed_type', 'worse_price', 'canceled_full'])
def test_conflicting_spot_proof_keeps_reservation_and_writes_no_fills(owned, monkeypatch, fault):
    _, order, state, fills, requests = canceled_buy(owned, monkeypatch)
    guard = owned.owner.spot_outflow
    reserved = guard.projection.reserved()
    if fault == 'cross':
        state['tdMode'] = 'cross'
    elif fault == 'market':
        state['ordType'] = 'market'
    elif fault.startswith('missing'):
        state.pop('tdMode' if fault == 'missing_mode' else 'ordType')
    elif fault.startswith('changed'):
        read = owned.market._request_order_update.side_effect

        async def changed(order):
            if 'status' in requests:
                state.update({'tdMode': 'cross'} if fault == 'changed_mode' else {'ordType': 'market'})
            return await read(order)
        owned.market._request_order_update.side_effect = changed
    elif fault == 'worse_price':
        fills[0]['fillPx'] = '11'
    else:
        state['accFillSz'] = fills[0]['fillSz'] = '5'
    with pytest.raises(ValueError):
        owned.loop.run_until_complete(guard.refresh_canceled_order(owned.market, order))
    assert guard.projection.reserved() == reserved > 0
    assert order.client_order_id in guard.terminal_pending
    assert not order.order_fills
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == 0


def test_cutover_retries_the_same_canceled_buy_recheck_without_replaying_fills(owned, monkeypatch):
    core, order, _, _, requests = canceled_buy(owned, monkeypatch)
    read_status = owned.market._request_order_update.side_effect

    async def status(order):
        if requests.count('status') == 1 and 'unavailable' not in requests:
            requests.append('unavailable')
            raise OSError('Error executing request GET offline. HTTP status is 503.')
        return await read_status(order)

    owned.market._request_order_update.side_effect = status

    async def shutdown(**kwargs):
        proof = await core.before_position_checkpoint({'a': ('okx', order)})
        assert Decimal(proof['a']['executed_amount_base']) == 2
        await core.after_order_cancellation()
        return True

    core.shutdown = shutdown
    assert owned.loop.run_until_complete(owned.owner.shutdown_core(core, keep_market_data=True))
    assert requests == ['status', 'fills', 'unavailable', 'status', 'status', 'fills']
    assert owned.owner.spot_outflow.status()['reserved_quote'] == 0
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == 1
    assert not owned.store.read()['recovery_state'].get('halt')


@pytest.mark.parametrize('status,retry_after,attempts', [(503, None, 3), (503, '30', 1), (401, None, 1)])
def test_cutover_prefetch_does_not_restart_an_exhausted_read_budget(owned, monkeypatch, status, retry_after, attempts):
    core, order, _, fills, _ = canceled_buy(owned, monkeypatch)
    unavailable = OSError(f'HTTP status is {status}. fills unavailable')
    if retry_after is not None:
        unavailable.headers = {'Retry-After': retry_after}

    async def fetch_fills(*args, **kwargs):
        if owned.market._request_order_fills.await_count <= attempts:
            raise unavailable
        return dict(code='0', data=fills)

    owned.market._request_order_fills.side_effect = fetch_fills

    async def shutdown(**kwargs):
        await core.before_position_checkpoint({'a': ('okx', order)})
        await core.after_order_cancellation()
        return True

    core.shutdown = shutdown
    with pytest.raises(OSError) as caught:
        owned.loop.run_until_complete(owned.owner.shutdown_core(core, timeout=8, keep_market_data=True))
    assert caught.value is unavailable
    assert owned.market._request_order_fills.await_count == attempts
    assert owned.store.read()['recovery_state']['halt']
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == 0


@pytest.mark.parametrize('native_state', [OrderState.CANCELED, OrderState.PENDING_CANCEL, OrderState.OPEN, OrderState.PARTIALLY_FILLED])
def test_one_strong_canceled_buy_proof_per_phase_fits_native_shutdown_deadline(owned, monkeypatch, native_state):
    core, order, _, _, requests = canceled_buy(owned, monkeypatch, delayed=True)
    order.current_state = native_state
    snapshots = []

    async def shutdown(**kwargs):
        proof = await core.before_position_checkpoint({'a': ('okx', order)})
        snapshots.append(proof['a'])
        await core.after_order_cancellation()
        return True

    core.shutdown = shutdown
    assert owned.loop.run_until_complete(owned.owner.shutdown_core(core, timeout=8))
    # Strong status/fills/status proof before the snapshot; fresh status/fills
    # again afterward. The old status/fills + status/fills/status duplicates
    # cost 8.75s before checkpoint validation has completed.
    assert requests == ['status', 'fills', 'status', 'status', 'fills']
    assert Decimal(snapshots[0]['executed_amount_base']) == 2
    assert order.executed_amount_quote == 20
    assert owned.owner.spot_outflow.status()['recorded_net_outflow_quote'] == Decimal('20.2')
    assert owned.owner.spot_outflow.status()['reserved_quote'] == 0
    assert not owned.store.read()['recovery_state'].get('halt')
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == 1


@pytest.mark.parametrize('lock_lost', [False, True])
def test_stop_proves_canceled_buy_while_the_owner_read_and_pool_overlap(owned, monkeypatch, lock_lost):
    core, order, _, _, requests = canceled_buy(owned, monkeypatch)
    owner = owned.owner
    entered, release = asyncio.Event(), threading.Event()
    execute_read = owner._execute_owner_read
    wait_owner_read = owner._wait_owner_read

    def hold_read(connection, statement, parameters):
        owned.loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        if lock_lost:
            with connection.begin():
                assert connection.scalar(text('SELECT pg_advisory_unlock(:namespace, :key)'),
                                         {'namespace': OWNER_NAMESPACE, 'key': OWNER_KEY})
        return execute_read(connection, statement, parameters)

    async def shutdown(**kwargs):
        waiting_for_owner = owned.loop.create_future()

        async def report_owner_wait():
            if not waiting_for_owner.done():
                waiting_for_owner.set_result(None)
            return await wait_owner_read()

        with monkeypatch.context() as patch:
            patch.setattr(owner, '_execute_owner_read', hold_read)
            keepalive = asyncio.create_task(owner._read_owner_async(identity_only=True))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                patch.setattr(owner, '_wait_owner_read', report_owner_wait)
                with ExitStack() as connections:
                    pool = owned.engine.pool
                    for _ in range(pool.size() - pool.checkedout()):
                        connections.enter_context(owned.engine.connect())
                    proof = asyncio.create_task(core.before_position_checkpoint({'a': ('okx', order)}))
                    done, _ = await asyncio.wait({proof, waiting_for_owner}, timeout=2, return_when=asyncio.FIRST_COMPLETED)
                    if proof in done:
                        await proof  # Surface a premature ownership failure.
                    assert done == {waiting_for_owner} and not requests
                    assert not owner.allow_new_orders
            finally:
                release.set()
                await asyncio.gather(keepalive, return_exceptions=True)
        assert Decimal((await proof)['a']['executed_amount_base']) == 2
        await core.after_order_cancellation()
        return True

    core.shutdown = shutdown
    owned.store.control(expected_version=1, desired_state='stopped')
    if lock_lost:
        with pytest.raises(OwnershipLost) as error:
            owned.loop.run_until_complete(owner.shutdown_core(core))
        assert error.value.reason_code == 'ownership_identity_mismatch'
        assert owner.lost and not requests
        assert owned.store.read()['recovery_state']['halt']
        assert owner.spot_outflow.status()['reserved_quote'] > 0
        return
    assert owned.loop.run_until_complete(owner.shutdown_core(core))
    assert requests == ['status', 'fills', 'status', 'status', 'fills']
    assert owner.spot_outflow.status()['reserved_quote'] == 0
    assert not owner.lost
    assert not owned.store.read()['recovery_state'].get('halt')
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == 1


def test_fresh_post_checkpoint_proof_still_detects_a_late_fill(owned, monkeypatch):
    core, order, state, fills, requests = canceled_buy(owned, monkeypatch)

    async def shutdown(**kwargs):
        proof = await core.before_position_checkpoint({'a': ('okx', order)})
        assert Decimal(proof['a']['executed_amount_base']) == 2
        state['accFillSz'] = '3'
        state['uTime'] = str(int(state['uTime']) + 1)
        fills.append(dict(fills[0], tradeId='2', billId='2', fillSz='1', fee='-.1', ts=state['uTime']))
        await core.after_order_cancellation()
        return True

    core.shutdown = shutdown
    with pytest.raises(SubmissionBlocked, match='Position checkpoint changed'):
        owned.loop.run_until_complete(owned.owner.shutdown_core(core, timeout=8))
    assert requests == ['status', 'fills', 'status', 'status', 'fills']
    assert order.executed_amount_base == 3
    assert not owned.owner.allow_new_orders
    assert owned.store.read()['recovery_state']['halt']


@pytest.mark.parametrize('fills_changed', [False, True])
@pytest.mark.parametrize('shutdown', [False, True])
def test_terminal_proof_prefetches_fills_and_reloads_a_page_behind_status(owned, monkeypatch, fills_changed, shutdown):
    _, order, state, fills, requests = canceled_buy(owned, monkeypatch)
    guard = owned.owner.spot_outflow
    read_status = owned.market._request_order_update.side_effect
    read_fills = owned.market._request_order_fills.side_effect
    first_page = asyncio.Event()
    statuses = 0

    async def status(order):
        nonlocal statuses
        statuses += 1
        if statuses == 1:
            # Only the overlap of the two venue reads is under test here.
            try:
                await asyncio.wait_for(first_page.wait(), timeout=1)
            except asyncio.TimeoutError:
                pytest.fail("The fill prefetch did not start while the first status read was waiting")
            if fills_changed:
                state['accFillSz'] = '3'
                fills.append(dict(fills[0], tradeId='2', billId='2', fillSz='1'))
        return await read_status(order)

    async def trades(*args, **kwargs):
        result = await read_fills(*args, **kwargs)
        first_page.set()
        return result

    owned.market._request_order_update.side_effect = status
    owned.market._request_order_fills.side_effect = trades
    proof = (guard.refresh_canceled_order(owned.market, order) if shutdown else guard.reconcile_terminal())
    assert owned.loop.run_until_complete(proof)
    assert requests.count('status') == 2
    assert requests.count('fills') == 1 + int(fills_changed)
    assert order.executed_amount_base == (3 if fills_changed else 2)


@pytest.mark.parametrize('visible_on_retry', [False, True])
@pytest.mark.parametrize('shutdown', [False, True])
def test_terminal_fill_coverage_rechecks_once_before_backing_off(owned, monkeypatch, visible_on_retry, shutdown):
    core, order, _, fills, _ = canceled_buy(owned, monkeypatch)
    guard = owned.owner.spot_outflow
    attempts = 0

    async def trades(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        visible = fills if visible_on_retry and attempts >= 3 else []
        if not visible:
            assert order.client_order_id in guard.projection.reservations
        return dict(code='0', data=visible)

    owned.market._request_order_fills.side_effect = trades
    if shutdown:
        async def stop(**kwargs):
            await core.before_position_checkpoint({'a': ('okx', order)})
            await core.after_order_cancellation()
            return True

        core.shutdown = stop
        cutover = owned.owner.shutdown_core(core, timeout=8, keep_market_data=True)
        if visible_on_retry:
            assert owned.loop.run_until_complete(cutover)
            assert order.executed_amount_base == 2
        else:
            with pytest.raises(ValueError, match='Terminal cumulative fills are incomplete'):
                owned.loop.run_until_complete(cutover)
        assert bool(owned.store.read()['recovery_state'].get('halt')) is not visible_on_retry
    else:
        assert owned.loop.run_until_complete(guard.reconcile_terminal()) is visible_on_retry
    # Speculative page, ordered page, one visibility retry, and a fresh post-checkpoint read.
    assert attempts == 3 + int(shutdown and visible_on_retry)
    assert (order.client_order_id not in guard.projection.reservations) is visible_on_retry
    if not shutdown and not visible_on_retry:
        assert guard.terminal_reason_code() == 'spot_outflow_terminal_fill_coverage'
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == int(visible_on_retry)


@pytest.mark.parametrize('limited_read', ['status', 'fills', 'recheck'])
def test_prepared_cutover_retries_native_rate_limit_in_spot_terminal_proof(owned, monkeypatch, limited_read):
    core, order, _, _, _ = canceled_buy(owned, monkeypatch)
    status = owned.market._request_order_update.side_effect
    fills = owned.market._request_order_fills.side_effect
    target = [limited_read]

    async def read_status(order):
        stage = 'status' if owned.market._request_order_update.await_count == 1 else 'recheck'
        if target == [stage]:
            target.clear()
            return dict(code=OKX_RATE_LIMIT_CODE, data=[])
        return await status(order)

    async def read_fills(*args, **kwargs):
        if target == ['fills']:
            target.clear()
            return dict(code=OKX_RATE_LIMIT_CODE, data=[])
        return await fills(*args, **kwargs)

    async def stop(**kwargs):
        await core.before_position_checkpoint({'a': ('okx', order)})
        await core.after_order_cancellation()
        return True

    core.shutdown = stop
    owned.market._request_order_update.side_effect = read_status
    owned.market._request_order_fills.side_effect = read_fills
    assert owned.loop.run_until_complete(owned.owner.shutdown_core(core, timeout=8, keep_market_data=True))
    assert owned.market._request_order_update.await_count == (3 if limited_read == 'fills' else 4)
    assert owned.market._request_order_fills.await_count == (3 if limited_read == 'fills' else 2)
    assert order.executed_amount_base == 2 and not target
    assert not owned.store.read()['recovery_state'].get('halt')


@pytest.mark.parametrize('proof', ['committed', 'zero', 'missing_creation', 'missing_fill', 'mixed_fills', 'conflicting_fee'])
def test_terminal_proof_reuses_exact_commits_and_records_only_missing_evidence(owned, monkeypatch, proof):
    _, order, state, fills, requests = canceled_buy(owned, monkeypatch)
    recorder, market = owned.recorder, owned.market
    guard = owned.owner.spot_outflow
    if proof == 'zero':
        state['accFillSz'] = '0'
        fills.clear()
    if proof == 'mixed_fills':
        state['accFillSz'] = '3'
        fills.append(dict(fills[0], tradeId='2', billId='2', fillSz='1', fee='-.1'))
    if proof != 'missing_creation':
        recorder._did_create_order(MarketEvent.BuyOrderCreated.value, market, BuyOrderCreatedEvent(
            timestamp=order.creation_timestamp, type=order.order_type, trading_pair=order.trading_pair,
            amount=order.amount, price=order.price, order_id=order.client_order_id,
            creation_timestamp=order.creation_timestamp, exchange_order_id=order.exchange_order_id))
    if fills and proof != 'missing_fill':
        update = market._trade_update_from_fill(order, fills[0])
        # The private order feed reports the order update time, while the
        # fills endpoint uses the timestamp of the execution.
        update = update._replace(fill_timestamp=update.fill_timestamp - .05)
        assert owned.loop.run_until_complete(market._order_tracker._apply_recorded_page(recorder, order, (update,)))
    if proof == 'conflicting_fee':
        original_fee = fills[0]['fee']
        fills[0]['fee'] = '-.3'
    creation = AsyncMock(wraps=recorder.persist_order_update)
    fill = AsyncMock(wraps=recorder.persist_fill)
    monkeypatch.setattr(recorder, 'persist_order_update', creation)
    monkeypatch.setattr(recorder, 'persist_fill', fill)

    assert owned.loop.run_until_complete(guard.reconcile_terminal()) is (proof != 'conflicting_fee')
    # A contradiction with a committed receipt must stop before the second GET or any write.
    assert requests == (['status', 'fills'] if proof == 'conflicting_fee' else ['status', 'fills', 'status'])
    assert creation.await_count == int(proof == 'missing_creation')
    assert fill.await_count == int(proof in ('missing_fill', 'mixed_fills'))
    with owned.manager.get_new_session() as db:
        assert not db.get(Order, order.client_order_id).creation_pending
        assert db.query(TradeFill).count() == len(fills)
    if proof == 'conflicting_fee':
        assert order.client_order_id in guard.terminal_pending
        assert guard.projection.reserved() == Decimal('30.3')
        fills[0]['fee'] = original_fee
        assert owned.loop.run_until_complete(guard.reconcile_terminal())
        assert fill.await_count == 0
        assert guard.projection.reserved() == 0
    else:
        assert order.client_order_id not in guard.terminal_pending
        assert guard.projection.reserved() == 0
        assert guard.projection.net == sum((-Decimal(raw['fee']) + Decimal(raw['fillSz']) * Decimal(raw['fillPx'])
                                           for raw in fills), Decimal(0))


def test_changed_terminal_terms_keep_reservation_and_checkpoint_fence(owned, monkeypatch):
    core, order, state, _, requests = canceled_buy(owned, monkeypatch)
    state['px'] = '11'

    async def shutdown(**kwargs):
        await core.before_position_checkpoint({'a': ('okx', order)})
        return True

    core.shutdown = shutdown
    with pytest.raises((ValueError, SubmissionBlocked)):
        owned.loop.run_until_complete(owned.owner.shutdown_core(core, timeout=8))
    assert owned.owner.spot_outflow.projection.reservations['a'].committed == 0
    assert not owned.owner.allow_new_orders
    assert owned.store.read()['recovery_state']['halt']


@pytest.mark.parametrize('fault', ['changed_final', 'incomplete', 'duplicate', 'binding', 'replacement', 'owner'])
def test_shared_proof_cannot_accept_partial_or_foreign_evidence(owned, monkeypatch, fault):
    from hummingbot.core.bot_ownership import OwnershipLost
    core, order, state, fills, requests = canceled_buy(owned, monkeypatch)
    raw_read = owned.market._request_order_update.side_effect
    raw_fills = owned.market._request_order_fills.side_effect

    async def status(order):
        if fault == 'changed_final' and requests.count('status'):
            state['uTime'] = str(int(state['uTime']) + 1)
        return await raw_read(order)

    async def trades(*args, **kwargs):
        result = await raw_fills(*args, **kwargs)
        if fault == 'binding':
            owned.market.account_uid = 'different-account'
        elif fault == 'replacement':
            owned.owner.spot_outflow.orders['a'] = (owned.market, object())
        elif fault == 'owner':
            owned.owner.release()
        return result

    if fault == 'incomplete':
        state['accFillSz'] = '3'
    if fault == 'duplicate':
        fills.append(copy.deepcopy(fills[0]))
    owned.market._request_order_update.side_effect = status
    owned.market._request_order_fills.side_effect = trades

    async def shutdown(**kwargs):
        await core.before_position_checkpoint({'a': ('okx', order)})
        return True
    core.shutdown = shutdown
    with pytest.raises((ValueError, SubmissionBlocked, OwnershipLost)):
        owned.loop.run_until_complete(owned.owner.shutdown_core(core, timeout=8))
    assert 'a' in owned.owner.spot_outflow.orders
    assert owned.owner.spot_outflow.projection.reservations['a'].committed == 0
    assert not owned.owner.allow_new_orders
    assert owned.store.read()['recovery_state']['halt']
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == 0


def test_shared_terminal_proof_retains_future_committed_fill_reservations(owned, monkeypatch):
    _, order, _, fills, _ = canceled_buy(owned, monkeypatch)
    guard = owned.owner.spot_outflow
    now = guard.projection.now_ms
    fills[0]['ts'] = str(now + 2000)
    assert owned.loop.run_until_complete(guard.refresh_canceled_order(owned.market, order))
    assert not guard.orders
    assert guard.projection.reservations['a'].terminal_amount == 2
    assert guard.projection.reservations['a'].committed == 0
    assert guard.projection.reserved() > 20  # No premature removal of future cash risk.
    guard.projection.advance(now + 2001)
    assert not guard.projection.reservations and guard.projection.net == Decimal('20.2')


def test_cancelled_shared_proof_drains_its_request_without_releasing_reservation(owned, monkeypatch):
    from hummingbot.core.bot_ownership import BotOwnership
    _, order, _, _, _ = canceled_buy(owned, monkeypatch)
    entered = asyncio.Event()
    active = 0

    async def unavailable(order):
        nonlocal active
        active += 1
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            active -= 1
    owned.market._request_order_update.side_effect = unavailable

    async def run():
        task = asyncio.create_task(BotOwnership._refresh_orders(
            owned.market, [order], terminal_guard=owned.owner.spot_outflow))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    owned.loop.run_until_complete(run())
    assert active == 0
    assert 'a' in owned.owner.spot_outflow.orders and 'a' in owned.owner.spot_outflow.terminal_pending
    assert owned.owner.spot_outflow.projection.reservations['a'].committed == 0


def test_spot_terminal_proof_releases_read_slot_before_recording(owned, monkeypatch):
    from hummingbot.core.bot_ownership import BotOwnership

    _, order, _, _, requests = canceled_buy(owned, monkeypatch)
    record = owned.recorder.native_order_write

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        limiter = asyncio.Semaphore(1)

        @asynccontextmanager
        async def pause_recording(connector, *, operation):
            if operation == 'outflow_terminal_proof':
                entered.set()
                await release.wait()
            async with record(connector, operation=operation):
                yield

        monkeypatch.setattr(owned.recorder, 'native_order_write', pause_recording)
        proof = asyncio.create_task(BotOwnership._refresh_orders(
            owned.market, [order], limiter=limiter, terminal_guard=owned.owner.spot_outflow))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert requests.count('status') == 2 and requests.count('fills') == 1
            await asyncio.wait_for(limiter.acquire(), 2)
            limiter.release()
            assert not proof.done()
        finally:
            release.set()
            await proof

    owned.loop.run_until_complete(run())
    assert order.executed_amount_base == 2
    assert order.client_order_id not in owned.owner.spot_outflow.orders


def test_spot_terminal_proof_releases_read_slot_during_retry_backoff(owned, monkeypatch):
    from hummingbot.core.bot_ownership import BotOwnership

    _, order, _, _, _ = canceled_buy(owned, monkeypatch)
    limited, retrying = asyncio.Event(), asyncio.Event()
    native_status = owned.market._request_order_update.side_effect

    async def status(order):
        if not limited.is_set():
            limited.set()
            error = OSError('HTTP status is 429. rate limited')
            error.headers = {'Retry-After': '1'}
            raise error
        retrying.set()
        return await native_status(order)

    owned.market._request_order_update.side_effect = status

    async def run():
        limiter = asyncio.Semaphore(1)
        proof = asyncio.create_task(BotOwnership._refresh_orders(
            owned.market, [order], limiter=limiter, terminal_guard=owned.owner.spot_outflow,
            retry_deadline=asyncio.get_running_loop().time() + 4))
        try:
            await asyncio.wait_for(limited.wait(), 2)
            await asyncio.wait_for(limiter.acquire(), .7)
            limiter.release()
            assert not retrying.is_set()
            await asyncio.wait_for(proof, 3)
        finally:
            proof.cancel()
            await asyncio.gather(proof, return_exceptions=True)

    owned.loop.run_until_complete(run())
    assert order.executed_amount_base == 2
    assert order.client_order_id not in owned.owner.spot_outflow.orders


@pytest.mark.parametrize('fault', ['binding', 'owner', 'native_quantity'])
def test_callback_yield_cannot_release_a_shared_proof_after_authority_changes(owned, monkeypatch, fault):
    from hummingbot.core.bot_ownership import OwnershipLost
    _, order, _, _, _ = canceled_buy(owned, monkeypatch)
    native_update = owned.market._order_tracker.process_order_update.side_effect

    async def update(status):
        await native_update(status)
        if fault == 'binding':
            owned.market.account_uid = 'different-account'
        elif fault == 'owner':
            owned.owner.release()
        else:
            order.executed_amount_base = Decimal('1')
        await asyncio.sleep(0)
    owned.market._order_tracker.process_order_update.side_effect = update
    with pytest.raises((ValueError, SubmissionBlocked, OwnershipLost)):
        owned.loop.run_until_complete(owned.owner.spot_outflow.refresh_canceled_order(owned.market, order))
    assert 'a' in owned.owner.spot_outflow.orders
    assert owned.owner.spot_outflow.projection.reservations['a'].terminal_amount is None
    # The actual fill was committed before the callback; its original fee is
    # retained even though authority to release the remaining cash was lost.
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == 1


@pytest.mark.parametrize('fault', ['stale', 'concurrent', 'during_callback', 'fresh'])
def test_spot_release_requires_current_applied_terminal_proof(owned, monkeypatch, fault):
    from hummingbot.core.automatic_recovery import observe_managed_update

    _, order, state, fills, _ = canceled_buy(owned, monkeypatch)
    guard = owned.owner.spot_outflow
    reserved = guard.projection.reserved()
    order.current_state = OrderState.PENDING_CANCEL
    order._managed_recovery_order = True
    del owned.market._order_tracker.process_order_update  # Exercise the real tracker's early returns.
    state.update(tdMode='cash', ordType='post_only', accFillSz='0')
    fills.clear()

    def newer_observation():
        row = dict(state, state='partially_filled', accFillSz='2', uTime=str(int(state['uTime']) + 100))
        observe_managed_update(owned.market, order, owned.market._order_update_from_data(order, row))

    if fault == 'stale':
        newer_observation()
    elif fault == 'concurrent':
        order._terminal_proof_active = True
    elif fault == 'during_callback':
        async def apply(update):
            order.update_with_order_update(update)
            newer_observation()

        owned.market._order_tracker.process_order_update = apply

    accepted = owned.loop.run_until_complete(guard.refresh_canceled_order(owned.market, order))
    if fault == 'fresh':
        assert accepted and order.current_state == OrderState.CANCELED
        assert not guard.projection.reserved()
    else:
        assert not accepted
        assert guard.projection.reserved() == reserved > 0
        assert order.client_order_id in guard.terminal_pending
        assert order.client_order_id in guard.orders
        if fault == 'concurrent':
            order._terminal_proof_active = False
            assert owned.loop.run_until_complete(guard.refresh_canceled_order(owned.market, order))
            assert order.current_state == OrderState.CANCELED
            assert not guard.projection.reserved()


@pytest.mark.parametrize('days', [0, 4])
def test_spot_proof_selects_one_history_window_for_prefetch_and_retry(owned, monkeypatch, days):
    _, order, _, _, _ = canceled_buy(owned, monkeypatch)
    order.creation_timestamp -= days * 86400
    reads = []
    original = owned.market._request_order_fills.side_effect

    async def history(*args, **kwargs):
        reads.append(kwargs.get('archive', False))
        if len(reads) == 1 or reads[-1] != bool(days):
            return dict(code='0', data=[])
        return await original(*args, **kwargs)

    owned.market._request_order_fills.side_effect = history
    assert owned.loop.run_until_complete(owned.owner.spot_outflow.refresh_canceled_order(owned.market, order))
    assert reads == [bool(days)] * 2


@pytest.mark.parametrize('case', ['exact', 'extra', 'multi'])
def test_terminal_proof_reads_the_tail_once_even_if_page_one_matches_status(owned, monkeypatch, case):
    _, order, state, base, _ = canceled_buy(owned, monkeypatch)
    guard = owned.owner.spot_outflow
    order._managed_recovery_order = True
    reserved = guard.projection.reserved()
    head = [dict(base[0], tradeId=str(i), billId=str(i), fillSz='.02', fee='-.001') for i in range(200, 100, -1)]
    tail = [] if case == 'exact' else [dict(head[0], tradeId='100', billId='100')]
    if case == 'multi':
        state['accFillSz'] = '2.02'
    pages = []

    async def read(order, after=None, **kwargs):
        pages.append(after)
        return dict(code='0', data=head if after is None else tail)

    owned.market._request_order_fills = AsyncMock(side_effect=read)
    settled = owned.loop.run_until_complete(guard.reconcile_terminal())
    assert settled is (case != 'extra')
    assert pages == [None, '101']
    assert guard.projection.reserved() == (0 if settled else reserved)
    assert (order.client_order_id in guard.terminal_pending) is not settled
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == (len(head) + len(tail) if settled else 0)


@pytest.mark.parametrize('conflict', ['missing', 'replaced', 'fee'])
def test_terminal_proof_cannot_lose_observed_trades_on_retry(owned, monkeypatch, conflict):
    _, order, state, base, _ = canceled_buy(owned, monkeypatch)
    guard = owned.owner.spot_outflow
    order._managed_recovery_order = True
    reserved = guard.projection.reserved()
    state['accFillSz'] = '0'
    retry = [] if conflict == 'missing' else [dict(base[0], **(
        {'tradeId': '2'} if conflict == 'replaced' else {'fee': '-.3'}))]
    reads = AsyncMock(return_value=dict(code='0', data=base))
    owned.market._request_order_fills = reads
    assert not owned.loop.run_until_complete(guard.reconcile_terminal())
    if retry:
        state['accFillSz'] = '2'
    reads.return_value = dict(code='0', data=retry)
    assert not owned.loop.run_until_complete(guard.reconcile_terminal())
    assert guard.projection.reserved() == reserved > 0
    assert order.client_order_id in guard.terminal_pending
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == 0
    complete = base + retry if conflict == 'replaced' else base
    state['accFillSz'] = str(2 * len(complete))
    reads.return_value = dict(code='0', data=complete)
    assert owned.loop.run_until_complete(guard.reconcile_terminal())
    assert not guard.projection.reserved()
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == len(complete)


@pytest.mark.parametrize('interruption', ['status_failed', 'status_live', 'recheck_more'])
def test_terminal_proof_keeps_positive_evidence_when_status_is_inconclusive(owned, monkeypatch, interruption):
    _, order, state, base, _ = canceled_buy(owned, monkeypatch)
    guard = owned.owner.spot_outflow
    reserved = guard.projection.reserved()
    state['accFillSz'] = '0'
    ready = asyncio.Event()

    async def fills(*args, **kwargs):
        ready.set()
        return dict(code='0', data=[] if interruption == 'recheck_more' else base)

    async def status(order):
        await ready.wait()
        if interruption == 'status_failed':
            raise OSError('status unavailable')
        if interruption == 'status_live':
            return dict(code='0', data=[dict(state, state='live')])
        if owned.market._request_order_update.await_count == 2:
            return dict(code='0', data=[dict(state, accFillSz='2')])
        return dict(code='0', data=[state])

    owned.market._request_order_update = AsyncMock(side_effect=status)
    owned.market._request_order_fills = AsyncMock(side_effect=fills)
    assert not owned.loop.run_until_complete(guard.reconcile_terminal())
    owned.market._request_order_update = AsyncMock(return_value=dict(code='0', data=[state]))
    owned.market._request_order_fills = AsyncMock(return_value=dict(code='0', data=[]))
    assert not owned.loop.run_until_complete(guard.reconcile_terminal())
    assert guard.projection.reserved() == reserved > 0
    state['accFillSz'] = '2'
    owned.market._request_order_fills.return_value['data'] = base
    assert owned.loop.run_until_complete(guard.reconcile_terminal())
    assert not guard.projection.reserved()


@pytest.mark.parametrize('first_state', ['partially_filled', 'canceled'])
def test_outflow_rejects_regression_across_terminal_retries(owned, monkeypatch, first_state):
    _, order, state, base, _ = canceled_buy(owned, monkeypatch)
    guard = owned.owner.spot_outflow
    order._managed_recovery_order = True
    reserved = guard.projection.reserved()
    state['state'] = first_state
    owned.market._request_order_fills = AsyncMock(return_value=dict(code='0', data=[]))
    run = owned.loop.run_until_complete
    assert not run(guard.reconcile_terminal())
    state.update(state='canceled', accFillSz='0', uTime=str(int(state['uTime']) + 1))
    assert not run(guard.reconcile_terminal())
    assert guard.projection.reserved() == reserved > 0
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == 0
    state.update(accFillSz='2', uTime=str(int(state['uTime']) + 1))
    owned.market._request_order_fills.return_value['data'] = base
    assert run(guard.reconcile_terminal())
    assert not guard.projection.reserved()
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == 1


def test_outflow_retry_honors_signed_fill_seen_by_interrupted_recovery(owned, monkeypatch):
    from hummingbot.core.automatic_recovery import read_order_proof

    _, order, state, fills, _ = canceled_buy(owned, monkeypatch)
    guard = owned.owner.spot_outflow
    order._managed_recovery_order = True
    reserved = guard.projection.reserved()
    run = owned.loop.run_until_complete
    response = dict(code='0', data=[state])
    owned.market._request_order_update = AsyncMock(side_effect=[response, TimeoutError()])
    with pytest.raises(TimeoutError):
        run(read_order_proof(owned.market, order))
    owned.market._request_order_update = AsyncMock(return_value=response)
    owned.market._request_order_fills = AsyncMock(return_value=dict(code='0', data=[dict(fills[0], fee='-.3')]))
    assert not run(guard.reconcile_terminal())
    assert guard.projection.reserved() == reserved > 0
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == 0
    owned.market._request_order_fills.return_value['data'] = fills
    assert run(guard.reconcile_terminal())
    assert not guard.projection.reserved()
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == 1


def test_live_buy_proof_reports_separate_read_record_and_release_timings(owned, monkeypatch, caplog):
    import json
    import logging

    from hummingbot.logger.service_logging import ServiceFormatter

    _, order, _, _, requests = canceled_buy(owned, monkeypatch)
    guard = owned.owner.spot_outflow
    with caplog.at_level(logging.INFO, logger='hummingbot.core.spot_outflow_guard'):
        assert owned.loop.run_until_complete(guard.reconcile_terminal())
    assert requests.count('status') == 2 and requests.count('fills') == 1
    assert order.client_order_id not in guard.terminal_pending
    record, = [row for row in caplog.records if getattr(row, 'event', None) == 'spot_terminal_proof_timing']
    payload = json.loads(ServiceFormatter('json', {}).format(record))
    for key in ('proof_status_us', 'proof_fills_us', 'proof_recheck_us', 'proof_record_us', 'proof_release_us'):
        assert 0 <= payload[key] <= payload['proof_total_us']
    assert payload['reason_code'] == 'verified'
