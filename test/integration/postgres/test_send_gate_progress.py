"""The final native send fence must leave loop turns without skipping durable proof."""
import asyncio
import json
import threading
import time
from copy import deepcopy
from decimal import Decimal
from test.integration.postgres.test_ownership import (
    Throttler,
    accept_native_order,
    assistant,
    intent,
    owned as owned_fixture,
    seed_sent_attempt,
)
from test.integration.postgres.test_performance import queries, report
from test.integration.postgres.test_submission_admission_fairness import (
    native as native_fixture,
    wait_for_sql_barrier,
    wait_for_submission_event,
)
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web
from psycopg2 import OperationalError
from sqlalchemy import event, insert, select, text, update
from sqlalchemy.exc import DBAPIError, TimeoutError as SQLTimeout

from hummingbot.cli.service import ServiceHost
from hummingbot.cli.service_processes import probe_health
from hummingbot.core.bot_ownership import ORDER_PATH, OwnershipLost, _SendConnection
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, OrderUpdate, TradeUpdate
from hummingbot.core.data_type.order_book import OrderBook
from hummingbot.core.data_type.order_book_row import OrderBookRow
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee
from hummingbot.core.event.event_logger import EventLogger
from hummingbot.core.event.events import MarketEvent, OrderCancelledEvent
from hummingbot.core.order_submission_guard import QuoteRefreshRequired, SubmissionBlocked, session_order_scope
from hummingbot.core.uncertain_order_reservations import authorize_cash_sell
from hummingbot.core.web_assistant.connections.data_types import RESTMethod
from hummingbot.model.bot_state import BotState
from hummingbot.model.market_state import MarketState
from hummingbot.model.order import Order
from hummingbot.model.runtime_journal import SubmissionAttempt, digest
from hummingbot.model.trade_fill import TradeFill
from hummingbot.strategy_v2.executors.position_executor.data_types import PositionExecutorConfig
from hummingbot.strategy_v2.utils.quote_guard import observe_market

owned = owned_fixture
native = native_fixture


async def send(rest, identity):
    return await rest.execute_request(
        url='https://offline.invalid' + ORDER_PATH, method=RESTMethod.POST,
        throttler_limit_id='order', is_auth_required=True,
        data=dict(clOrdId=identity, instId='BTC-USDT', side='buy', sz='0.1'))


async def cancel_order(rest, identity='order-1'):
    return await rest.execute_request(
        url='https://offline.invalid/api/v5/trade/cancel-order', method=RESTMethod.POST,
        throttler_limit_id='cancel', is_auth_required=True, data={'clOrdId': identity})


def test_legacy_final_marker_offloads_io_and_rechecks_a_committed_stop(owned):
    order = intent(owned)
    rest, transport = assistant()
    entered, release = asyncio.Event(), threading.Event()
    allowed = []

    def pause(connection, cursor, statement, parameters, *_):
        if statement.startswith('UPDATE submission_attempts') and 'possibly_sent' in parameters.values():
            owned.loop.call_soon_threadsafe(entered.set)
            allowed.append(release.wait(1))

    async def run():
        submission = asyncio.create_task(send(rest, order.client_order_id))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert transport.call.await_count == 0
            assert owned.store.control(expected_version=1, desired_state='stopped') == 2
        finally:
            release.set()
            result, = await asyncio.gather(submission, return_exceptions=True)
        assert isinstance(result, SubmissionBlocked)

    event.listen(owned.engine, 'before_cursor_execute', pause)
    try:
        owned.loop.run_until_complete(run())
    finally:
        event.remove(owned.engine, 'before_cursor_execute', pause)
    assert allowed == [True]
    transport.call.assert_not_awaited()
    assert order.client_order_id not in owned.owner.sent_intents
    with owned.manager.get_new_session() as db:
        attempt = db.get(SubmissionAttempt, order.client_order_id)
        assert attempt.state == 'prepared' and attempt.payload_hash is None


def test_final_authority_reads_reduction_mode_without_market_templates(native):
    with native.engine.begin() as connection:
        session = connection.scalar(select(BotState.mm_session))
        markets = session['catalogue']['markets']
        markets['spot']['inventory_reduction'] = {'mode': 'close_first', 'unrelated': 'x' * 4096}
        markets['perpetual']['unrelated'] = 'x' * 4096
        connection.execute(update(BotState).values(mm_session=session))

    async def exercise():
        async with _SendConnection() as lease:
            row = await native.owner._read_send_authority('future-order', lease)
        projected = row['mm_session']['catalogue']['markets']
        assert len(json.dumps(projected)) < 256
        assert projected['spot']['inventory_reduction'] == {'mode': 'close_first'}
        with pytest.raises(SubmissionBlocked, match='Close-first order authority'):
            native.owner._check_mm_authority(row, (native.session.id, native.session.generation))

    native.loop.run_until_complete(exercise())


@pytest.mark.parametrize('field,reads', [('recovery_state', 2), ('mm_session', 3)])
def test_submission_authority_bounds_large_checkpoint_reads(native, field, reads):
    """Compare buffer visits with one detoast of the same out-of-line JSONB value."""
    state = dict(halt=False, halt_kind=None, reason='true', shutdown_incomplete=False,
                 pending_mutations=[{'id': 'pending'}], listing_bootstrap={'phase': 'active'})
    statement, params = native.owner._owner_read_statement(
        include_pending=True, order_authority=True, send_order_id='prepared', pooled=True)

    def buffers(db, sql, args):
        plan = db.execute(text('EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) ' + sql), args).scalar_one()[0]['Plan']
        return plan['Shared Hit Blocks'] + plan['Shared Read Blocks']

    with native.engine.begin() as db:
        db.execute(update(BotState).values(recovery_state=state))
        small = buffers(db, statement.text, params)
        before = db.execute(statement, params).mappings().one()
        assert before['recovery_state'] == state
        path = '{history}' if field == 'recovery_state' else '{catalogue,history}'
        db.execute(text(f"""
            UPDATE bot_state SET {field} = jsonb_set({field}, :path,
                (SELECT to_jsonb(string_agg(md5(i::text), '')) FROM generate_series(1, 8192) i))
        """), {'path': path})
        after = db.execute(statement, params).mappings().one()
        assert after[field] == before[field]
        single = buffers(db, f'SELECT jsonb_typeof({field}) FROM bot_state', {})
        large = buffers(db, statement.text, params)
        report(f'authority-{field}', dict(small=small, large=large, single=single))
        assert db.scalar(text(f'SELECT pg_column_size({field}) FROM bot_state')) > 256 * 1024
        assert large - small <= reads * single, (small, large, single)


@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
def test_spot_marker_does_not_force_wallet_sweep_before_transport(native, monkeypatch, side):
    market, owner = native.market, native.owner
    market._time_synchronizer.add_time_offset_ms_sample(market._time_synchronizer.time_offset_ms)
    marker, venue = owner._record_send_attempt, native.transport.call.side_effect
    observations = []

    def observe():
        order = market.in_flight_orders['poll-boundary']
        market._poll_notifier.last_full_started = time.monotonic()
        observations.append((market._can_poll_order_status(order), market.can_refresh_wallet_only()))

    async def record(*args):
        await marker(*args)
        # The marker is durable, but the final admission check can still block I/O.
        observe()
        order = market.in_flight_orders['poll-boundary']
        with monkeypatch.context() as patcher:
            patcher.setattr(order, '_okx_poll_after_submission', True, raising=False)
            observe()
        with monkeypatch.context() as patcher:
            patcher.setattr(order, '_send_marker_task', None)
            observe()

    async def dispatch(request):
        observe()
        return await venue(request)

    async def run():
        with session_order_scope(native.session.id, native.session.generation):
            await market._create_order(side, 'poll-boundary', 'LIFE-USDT', Decimal('1'),
                                       OrderType.LIMIT_MAKER, Decimal('10'))

    monkeypatch.setattr(owner, '_record_send_attempt', record)
    native.transport.call.side_effect = dispatch
    native.loop.run_until_complete(run())
    # An explicit recovery poll, an unproven marker task and actual transport
    # must all keep the ordinary urgent order check.
    assert observations == [(False, True), (True, False), (True, False), (True, False)]
    native.transport.call.assert_awaited_once()


def test_duplicate_native_tracking_does_not_queue_a_recorder_write(native):
    async def exercise():
        with session_order_scope(native.session.id, native.session.generation):
            await native.market._create_order(TradeType.SELL, 'duplicate-update', 'LIFE-USDT', Decimal('1'),
                                              OrderType.LIMIT_MAKER, Decimal('10'))
        order = native.market.in_flight_orders['duplicate-update']
        update = OrderUpdate(order.trading_pair, time.time(), OrderState.OPEN, order.client_order_id, order.exchange_order_id)
        assert order.current_state is OrderState.OPEN
        async with native.recorder.order_writes:
            await asyncio.wait_for(native.market._order_tracker.process_order_update(update), .5)
        assert order.current_state is OrderState.OPEN

    native.loop.run_until_complete(exercise())


@pytest.mark.usefixtures('single_sql_worker')
def test_slow_cancel_owner_proof_leaves_live_probe_responsive(owned, run_test_worker):
    entered, release = threading.Event(), threading.Event()
    rest, transport = assistant()

    def pause(connection, cursor, statement, parameters, context, executemany):
        if 'pg_locks' in statement and 'bot_state' in statement:
            entered.set()
            assert release.wait(2)

    def probe(port):
        try:
            assert entered.wait(2)
            return probe_health(port, '/live')
        finally:
            release.set()

    async def exercise():
        host = SimpleNamespace(stop=asyncio.Event(), phase='running', observer_progress_at=None)
        app = web.Application()
        app.router.add_get('/live', ServiceHost.health.__get__(host))
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, '127.0.0.1', 0).start()
        port = runner.addresses[0][1]
        try:
            check = run_test_worker(probe, port)
            cancel = asyncio.create_task(cancel_order(rest))
            healthy, detail = await check
            await cancel
            assert healthy, detail
        finally:
            await runner.cleanup()

    event.listen(owned.engine, 'before_cursor_execute', pause)
    try:
        owned.loop.run_until_complete(exercise())
    finally:
        event.remove(owned.engine, 'before_cursor_execute', pause)
    transport.call.assert_awaited_once()


@pytest.mark.usefixtures('single_sql_worker')
def test_cancelled_owner_proof_drains_before_releasing_its_slot_without_transport(owned):
    entered, release = asyncio.Event(), threading.Event()
    rest, transport = assistant()

    def pause(connection, cursor, statement, parameters, context, executemany):
        if 'owner_present' in statement:
            owned.loop.call_soon_threadsafe(entered.set)
            assert release.wait(3)

    async def exercise():
        task = asyncio.create_task(cancel_order(rest))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done() and task in owned.owner.submission_tasks
            assert owned.owner._cancel_proof_lock.locked()
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled() and task not in owned.owner.submission_tasks
        assert not owned.owner._cancel_proof_lock.locked()

    event.listen(owned.engine, 'before_cursor_execute', pause)
    try:
        owned.loop.run_until_complete(exercise())
    finally:
        event.remove(owned.engine, 'before_cursor_execute', pause)
    transport.call.assert_not_awaited()


def test_pooled_cancel_proof_failure_closes_the_attempt_and_keeps_current_owner(owned):
    rest, transport = assistant()

    def fail(connection, cursor, statement, parameters, context, executemany):
        if 'owner_present' in statement:
            raise SQLTimeout('offline read timeout')

    event.listen(owned.engine, 'before_cursor_execute', fail)
    try:
        with pytest.raises(SubmissionBlocked, match='Could not verify ownership'):
            owned.loop.run_until_complete(cancel_order(rest))
        transport.call.assert_not_awaited()
        assert not owned.owner.lost and owned.owner.allow_new_orders
        assert not owned.owner.submission_tasks and not owned.owner._cancel_proof_lock.locked()
    finally:
        event.remove(owned.engine, 'before_cursor_execute', fail)
    owned.loop.run_until_complete(cancel_order(rest))
    transport.call.assert_awaited_once()


def test_cancelling_a_queued_cancel_does_not_wait_for_the_previous_proof(owned):
    started, release = asyncio.Event(), threading.Event()
    rest, transport = assistant()
    proofs = []

    def pause(connection, cursor, statement, *_):
        if 'owner_present' in statement:
            proofs.append(statement)
            owned.loop.call_soon_threadsafe(started.set)
            assert release.wait(4)

    async def exercise():
        first = asyncio.create_task(cancel_order(rest, 'first'))
        queued = None
        try:
            await asyncio.wait_for(started.wait(), 2)
            queued = asyncio.create_task(cancel_order(rest, 'queued'))
            async with asyncio.timeout(2):
                while owned.owner._queued_cancel_proof is None:
                    await asyncio.sleep(0)
            queued.cancel()
            done, _ = await asyncio.wait({queued}, timeout=.5)
            assert done and queued.cancelled() and not first.done()
            assert owned.owner._queued_cancel_proof is None
            transport.call.assert_not_awaited()
        finally:
            release.set()
            await asyncio.gather(first, *((queued,) if queued is not None else ()), return_exceptions=True)
        assert len(proofs) == 1
        transport.call.assert_awaited_once()

    event.listen(owned.engine, 'before_cursor_execute', pause)
    try:
        owned.loop.run_until_complete(exercise())
    finally:
        event.remove(owned.engine, 'before_cursor_execute', pause)


async def acknowledged_sell(native, identity):
    config = PositionExecutorConfig(
        id='cancel-executor', timestamp=time.time(), connector_name='okx', trading_pair='LIFE-USDT',
        side=TradeType.SELL, amount=Decimal('1'), entry_price=Decimal('10'), controller_id='maker',
        mm_session_id=native.session.id, mm_generation=native.session.generation)
    with session_order_scope(native.session.id, native.session.generation, executor=config.model_dump(mode='json')):
        await native.market._create_order(TradeType.SELL, identity, 'LIFE-USDT', Decimal('1'),
                                          OrderType.LIMIT_MAKER, Decimal('10'))
    with native.manager.get_new_session() as db:
        assert db.get(SubmissionAttempt, identity).state == 'acknowledged'
    native.transport.call.reset_mock()
    return native.market.in_flight_orders[identity]


def test_wallet_recheck_skips_managed_peers_after_durable_ack(native, monkeypatch):
    market = native.market
    fills, status = AsyncMock(), AsyncMock()

    async def exercise():
        peer = await acknowledged_sell(native, 'peer')
        cancel = await acknowledged_sell(native, 'cancel')
        assert peer._managed_recovery_order and cancel._managed_recovery_order
        assert peer.client_order_id not in native.owner.sent_intents
        cancel.current_state = OrderState.PENDING_CANCEL
        monkeypatch.setattr(market, '_poll_order_fills', fills)
        monkeypatch.setattr(market, '_request_order_status', status)
        monkeypatch.setattr(market._order_tracker, 'process_order_update', MagicMock())
        await market._update_order_status(urgent_only=True)
        fills.assert_awaited_once_with(cancel)
        status.assert_awaited_once_with(tracked_order=cancel)
        assert market._wallet_read_metrics.open_peers_skipped == 1

    native.loop.run_until_complete(exercise())


@pytest.mark.parametrize('failure', ['ownership', 'transport', 'http'])
def test_cancel_only_marks_the_order_uncertain_if_the_request_could_reach_okx(native, monkeypatch, failure):
    identity = 'cancel-proof'
    dispatched = failure != 'ownership'
    recovery = native.owner.automatic_recovery
    pause = AsyncMock(wraps=recovery.pause_transports)
    monkeypatch.setattr(recovery, 'pause_transports', pause)

    def fail_proof(connection, cursor, statement, *_):
        if 'owner_present' in statement:
            raise SQLTimeout('offline read timeout')

    async def exercise():
        order = await acknowledged_sell(native, identity)
        if failure == 'transport':
            native.transport.call.side_effect = ConnectionResetError('response lost')
        elif failure == 'http':
            native.transport.call.side_effect = None
            native.transport.call.return_value = SimpleNamespace(status=503, text=AsyncMock(return_value='unavailable'))
        else:
            event.listen(native.engine, 'before_cursor_execute', fail_proof)
        try:
            assert await native.market._execute_order_cancel(order) is None
        finally:
            if not dispatched:
                event.remove(native.engine, 'before_cursor_execute', fail_proof)
        assert native.transport.call.await_count == int(dispatched)
        if dispatched:
            pause.assert_awaited_once_with((identity,), cancel=True)
        else:
            pause.assert_not_awaited()
        assert not native.owner.lost and native.owner.allow_new_orders is not dispatched
        assert native.owner.automatic_recovery.status.get('reason_code') == ('cancel_outcome_unknown' if dispatched else None)
        assert order.current_state is OrderState.OPEN
        with native.manager.get_new_session() as db:
            assert db.get(SubmissionAttempt, identity).state == ('uncertain' if dispatched else 'acknowledged')

    native.loop.run_until_complete(exercise())


@pytest.mark.parametrize('cancel_waiter', [None, 0, 1], ids=['no-timeout', 'first-times-out', 'second-times-out'])
def test_overlapping_cancels_share_one_native_request(native, cancel_waiter):
    async def exercise():
        order = await acknowledged_sell(native, 'overlapping-cancel')
        entered, release = asyncio.Event(), asyncio.Event()

        async def venue(request):
            assert request.url.endswith('/cancel-order')
            entered.set()
            await release.wait()
            return await accept_native_order(request)

        native.transport.call.side_effect = venue
        first = asyncio.create_task(native.market._execute_cancel(order.trading_pair, order.client_order_id))
        tasks = [first]
        try:
            await asyncio.wait_for(entered.wait(), 2)
            second = asyncio.create_task(native.market._execute_cancel(order.trading_pair, order.client_order_id))
            tasks.append(second)
            await asyncio.sleep(0)
            active = tasks.copy()
            if cancel_waiter is not None:
                waiting = active.pop(cancel_waiter)
                waiting.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await waiting
                assert not active[0].done()
            release.set()
            assert await asyncio.wait_for(asyncio.gather(*active), 2) == [order.client_order_id] * len(active)
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)
        native.transport.call.assert_awaited_once()
        assert not native.owner.automatic_recovery.active
        assert native.owner.allow_new_orders

    native.loop.run_until_complete(exercise())


def test_last_cancel_waiter_drains_recovery_before_another_request(native, monkeypatch):
    async def exercise():
        order = await acknowledged_sell(native, 'cancel-drain')
        venue_called, recording, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        recovery = native.owner.automatic_recovery
        pause = recovery.pause_transports

        async def venue(_request):
            venue_called.set()
            await asyncio.Event().wait()

        async def slow_pause(*args, **kwargs):
            recording.set()
            await release.wait()
            return await pause(*args, **kwargs)

        monkeypatch.setattr(recovery, 'pause_transports', slow_pause)
        native.transport.call.side_effect = venue
        attempt = asyncio.create_task(native.market._execute_order_cancel(order))
        try:
            await asyncio.wait_for(venue_called.wait(), 2)
            attempt.cancel()
            await asyncio.wait_for(recording.wait(), 2)
            attempt.cancel()
            await asyncio.sleep(0)
            assert not attempt.done()
            assert await asyncio.wait_for(native.market._execute_order_cancel(order), 2) is None
            native.transport.call.assert_awaited_once()
        finally:
            release.set()
            await asyncio.gather(attempt, return_exceptions=True)
        assert attempt.cancelled()
        assert recovery.status['reason_code'] == 'cancel_outcome_unknown'
        with native.manager.get_new_session() as db:
            assert db.get(SubmissionAttempt, order.client_order_id).state == 'uncertain'
        native.transport.call.side_effect = accept_native_order
        assert await native.market._execute_order_cancel(order) == order.client_order_id
        assert native.transport.call.await_count == 2

    native.loop.run_until_complete(exercise())


@pytest.mark.parametrize('interruption', [None, 'waiter', 'owner'])
@pytest.mark.usefixtures('single_sql_worker')
def test_queued_cancels_share_a_proof_but_later_cancels_need_a_fresh_one(owned, interruption, run_test_worker):
    proofs = []
    entered = [asyncio.Event(), asyncio.Event()]
    release = [threading.Event(), threading.Event()]
    rest, transport = assistant()
    interrupted_waiter = interruption == 'waiter'
    lost_owner = interruption == 'owner'

    def pause(connection, cursor, statement, *_):
        if 'owner_present' not in statement:
            return
        index = len(proofs)
        proofs.append(statement)
        if index < len(entered):
            owned.loop.call_soon_threadsafe(entered[index].set)
            assert release[index].wait(4)

    def revoke():
        with owned.engine.begin() as connection:
            assert connection.scalar(text('SELECT pg_terminate_backend(:pid)'), {'pid': owned.owner.backend_pid})

    async def exercise():
        burst = [asyncio.create_task(cancel_order(rest, f'burst-{i}')) for i in range(20)]
        late = None
        try:
            await asyncio.wait_for(entered[0].wait(), 2)
            if interrupted_waiter:
                burst[0].cancel()
            late = asyncio.create_task(cancel_order(rest, 'later'))
            transport.call.assert_not_awaited()
            release[0].set()
            _, pending = await asyncio.wait(burst, timeout=2)
            assert not pending
            results = await asyncio.gather(*burst, return_exceptions=True)
            assert burst[0].cancelled() is interrupted_waiter
            assert not any(isinstance(result, BaseException) for result in results[int(interrupted_waiter):])
            await asyncio.wait_for(entered[1].wait(), 2)
            assert not late.done()
            assert transport.call.await_count == 20 - int(interrupted_waiter)
            if lost_owner:
                await run_test_worker(revoke)
            release[1].set()
            if lost_owner:
                with pytest.raises(OwnershipLost):
                    await asyncio.wait_for(late, 2)
            else:
                await asyncio.wait_for(late, 2)
        finally:
            for gate in release:
                gate.set()
            if late is not None:
                burst.append(late)
            await asyncio.gather(*burst, return_exceptions=True)
        assert len(proofs) == 2 and transport.call.await_count == 21 - int(interrupted_waiter) - int(lost_owner)

    event.listen(owned.engine, 'before_cursor_execute', pause)
    try:
        owned.loop.run_until_complete(exercise())
    finally:
        event.remove(owned.engine, 'before_cursor_execute', pause)


@pytest.mark.parametrize('blocked_attempts', [1, 5])
def test_fill_prewrite_contention_retries_quickly_without_releasing_the_send_fence(native, monkeypatch, blocked_attempts):
    ready, proceed, last_backoff, retry = (asyncio.Event() for _ in range(4))
    authorize, reply = native.owner.authorize_rest, native.transport.call.side_effect
    sleep = asyncio.sleep
    delays = []

    async def queue_peer(request):
        if json.loads(request.data)['clOrdId'] == 'peer':
            ready.set()
            await proceed.wait()
        return await authorize(request)

    async def observe_backoff(delay, result=None):
        if asyncio.current_task().get_name() == 'fill-write' and delay > 0:
            assert native.recorder.order_writes.locked()
            delays.append(delay)
            if len(delays) == blocked_attempts:
                last_backoff.set()
                await retry.wait()
            return result
        return await sleep(delay, result)

    async def venue(request):
        if json.loads(request.data)['clOrdId'] == 'peer':
            with native.manager.get_new_session() as db:
                assert db.query(TradeFill).count() == 1
        return await reply(request)

    async def submit(identity):
        with session_order_scope(native.session.id, native.session.generation):
            await native.market._create_order(TradeType.BUY, identity, 'LIFE-USDT', Decimal('5'),
                                              OrderType.LIMIT_MAKER, Decimal('10'))

    async def exercise():
        await submit('existing')
        peer = asyncio.create_task(submit('peer'))
        await asyncio.wait_for(ready.wait(), 2)
        update = TradeUpdate('trade', 'existing', 'venue-existing', 'LIFE-USDT', native.market.current_timestamp,
                             Decimal('10'), Decimal('1'), Decimal('10'), AddedToCostTradeFee())
        with native.engine.begin() as blocker:
            blocker.execute(text('SELECT bot_id FROM bot_state FOR UPDATE'))
            writer = asyncio.create_task(native.market._order_tracker.apply_trade_update(update), name='fill-write')
            await asyncio.wait_for(last_backoff.wait(), 3)
            proceed.set()
            await sleep(0)
            assert not peer.done() and native.transport.call.await_count == 1
        retry.set()
        await asyncio.gather(writer, peer)

    monkeypatch.setattr(native.owner, 'authorize_rest', queue_peer)
    monkeypatch.setattr(asyncio, 'sleep', observe_backoff)
    native.transport.call.side_effect = venue
    native.loop.run_until_complete(asyncio.wait_for(exercise(), 6))
    assert delays == [.0125, .025, .05, .1, .1][:blocked_attempts]
    assert native.transport.call.await_count == 2
    assert not native.owner.terminal_tasks and not native.recorder.order_writes.locked()
    assert not native.store.read()['recovery_state'].get('halt')


def test_intent_and_send_read_pending_orders_with_fresh_owner_authority(owned):
    with queries(owned.engine) as admission:
        intent(owned)
    rest, transport = assistant()
    with queries(owned.engine) as placement:
        owned.loop.run_until_complete(send(rest, 'order-1'))

    for statements in (admission, placement):
        pending_reads = [sql for sql in statements if sql.lstrip().upper().startswith('SELECT')
                         and 'creation_pending IS true' in sql]
        combined = [sql for sql in pending_reads if 'public.bot_state' in sql and 'pg_locks' in sql]
        assert len(combined) == 1, pending_reads
        assert 'LIMIT' in combined[0]  # Preserve the sentinel for an over-capacity recovery ledger.
        assert not [sql for sql in pending_reads if 'orders.id AS orders_id, orders.market AS orders_market' in sql]

    transport.call.assert_awaited_once()


def test_native_order_authority_reads_only_the_risk_fields_it_uses(owned):
    intent(owned)
    recovery = dict(owned.store.read()['recovery_state'])
    recovery['unrelated_history'] = {'records': ['historical value'] * 40000}
    with owned.engine.begin() as connection:
        connection.execute(update(BotState).values(recovery_state=recovery))

    with queries(owned.engine) as statements:
        projected = owned.owner.check_owner(new_risk=True, include_pending=True, order_authority=True)
    assert projected['pending_intents'] == [['order-1', 'okx']]
    assert 'unrelated_history' not in projected['recovery_state']
    assert len(statements) == 1 and 'pg_locks' in statements[0]
    assert owned.owner.check_owner()['recovery_state']['unrelated_history'] == recovery['unrelated_history']

    rest, transport = assistant()
    with queries(owned.engine) as statements:
        owned.loop.run_until_complete(send(rest, 'order-1'))
    [authority] = [statement for statement in statements if 'creation_pending IS true' in statement]
    assert 'jsonb_build_object' in authority
    transport.call.assert_awaited_once()


@pytest.mark.parametrize('over_capacity', [False, True])
def test_final_owner_read_blocks_pending_orders_added_after_admission(owned, over_capacity):
    from hummingbot.core.automatic_recovery import MAX_ATTEMPTS

    intent(owned)
    with owned.engine.begin() as connection:
        pending = dict(connection.execute(select(Order).where(Order.id == 'order-1')).mappings().one())
        count = MAX_ATTEMPTS if over_capacity else 1
        connection.execute(insert(Order), [{**pending, 'id': f'unknown-{i}'} for i in range(count)])

    rest, transport = assistant()
    reason = 'exceeds its bounded scope' if over_capacity else 'Unresolved order submission'
    with pytest.raises(SubmissionBlocked, match=reason):
        owned.loop.run_until_complete(send(rest, 'order-1'))
    transport.call.assert_not_awaited()
    assert owned.store.read()['recovery_state']['halt']
    with owned.manager.get_new_session() as db:
        assert db.get(SubmissionAttempt, 'order-1').state == 'prepared'


async def authorize(owned, *, headers=None):
    data = dict(clOrdId='order-1', instId='BTC-USDT', side='buy', sz='0.1')
    request = SimpleNamespace(url='https://offline.invalid' + ORDER_PATH, data=json.dumps(data), headers=headers)
    await owned.owner.authorize_rest(request)
    return data, int(request.headers['expTime'])


def test_send_transition_uses_one_journal_roundtrip_and_keeps_immutable_context(owned):
    intent(owned)
    with owned.manager.get_new_session() as db:
        original = dict(db.get(SubmissionAttempt, 'order-1').context)
    with queries(owned.engine) as statements:
        payload, deadline = owned.loop.run_until_complete(authorize(owned))
    journal = [sql for sql in statements if sql.startswith('UPDATE submission_attempts')]
    assert len(journal) == 1 and 'pg_locks' in journal[0] and 'FOR SHARE' in journal[0]
    with owned.manager.get_new_session() as db:
        row = db.get(SubmissionAttempt, 'order-1')
        assert row.state == 'possibly_sent' and row.context == original
        assert row.payload_hash == digest(payload) and row.deadline_ms == deadline and row.receipt is None
    assert owned.owner.sent_intents == {'order-1'}


def test_native_final_send_commits_before_transport(native, monkeypatch):
    from hummingbot.core import engine_diagnostics

    tracer = engine_diagnostics.EngineDiagnostics()
    monkeypatch.setattr(engine_diagnostics, '_ACTIVE', tracer)
    transitions = []
    venue = native.transport.call.side_effect

    def observe(connection, cursor, statement, parameters, *_):
        if statement.startswith('UPDATE submission_attempts') and 'possibly_sent' in parameters.values():
            raw = connection.connection.driver_connection
            transitions.append((raw.get_backend_pid(), raw.autocommit))

    async def dispatch(request):
        identity = json.loads(request.data)['clOrdId']
        with native.manager.get_new_session() as db:
            row = db.get(SubmissionAttempt, identity)
            assert row.state == 'possibly_sent'
            assert row.payload_hash == digest(json.loads(request.data))
        assert not native.owner.connection.connection.driver_connection.autocommit
        return await venue(request)

    async def exercise():
        with session_order_scope(native.session.id, native.session.generation):
            await native.market._create_order(TradeType.SELL, 'one-write', 'LIFE-USDT', Decimal('1'),
                                              OrderType.LIMIT_MAKER, Decimal('10'))

    event.listen(native.engine, 'before_cursor_execute', observe)
    try:
        with patch.object(native.transport.call, 'side_effect', dispatch):
            native.loop.run_until_complete(exercise())
    finally:
        event.remove(native.engine, 'before_cursor_execute', observe)
    native.transport.call.assert_awaited_once()
    [(backend_pid, autocommit)] = transitions
    assert backend_pid != native.owner.backend_pid and autocommit
    with native.manager.get_new_session() as db:
        assert db.get(SubmissionAttempt, 'one-write').state == 'acknowledged'
    submit, = [row for row in tracer.snapshot()['submission_recent'] if row['operation'] == 'order.submit']
    assert submit['dispatch_state'] == 'dispatched'
    assert submit['ready_to_dispatch_ms'] >= 0
    assert 'blocked_resolution_ms' not in submit


def assert_unsent_terminal(native, identity):
    assert identity not in native.market.in_flight_orders
    cached = native.market._order_tracker.fetch_cached_order(identity)
    assert cached.is_failure and cached is native.owner.unsent_rejections[identity]
    assert identity not in native.owner.active_intents and identity not in native.owner.sent_intents
    assert identity not in native.owner.spot_outflow.orders
    with native.manager.get_new_session() as db:
        order = db.get(Order, identity)
        assert not order.creation_pending and order.last_status == 'OrderFailure'
        assert db.get(SubmissionAttempt, identity).state == 'terminal'


@pytest.mark.parametrize('after_marker', [False, True])
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
def test_blocked_native_order_is_not_an_unresolved_venue_order(native, after_marker, side):
    from hummingbot.core.admin_reconciliation import ReconciliationRequest, perform_check
    from hummingbot.model.admin_store import AdminStore

    identity = 'blocked-life-' + side.name
    authorize = native.owner.authorize_rest
    mark = native.owner._record_send_attempt

    async def change_readiness(request):
        native.owner.mm_ready_check = lambda: False
        return await authorize(request)

    async def change_after_commit(*args, **kwargs):
        await mark(*args, **kwargs)
        native.owner.mm_ready_check = lambda: False

    async def exercise():
        with session_order_scope(native.session.id, native.session.generation):
            await native.market._create_order(side, identity, 'LIFE-USDT', Decimal('5'),
                                              OrderType.LIMIT_MAKER, Decimal('10'))

    gate = ('_record_send_attempt', change_after_commit) if after_marker else ('authorize_rest', change_readiness)
    with patch.object(native.owner, gate[0], side_effect=gate[1]):
        native.loop.run_until_complete(exercise())
    native.transport.call.assert_not_awaited()
    assert_unsent_terminal(native, identity)
    with native.manager.get_new_session() as db:
        attempt = db.get(SubmissionAttempt, identity)
        assert (attempt.payload_hash is not None) is after_marker
        assert attempt.receipt is None

    store = AdminStore(native.store)
    core = SimpleNamespace(strategy=None, connector_manager=SimpleNamespace(connectors={'okx': native.market}))
    request = ReconciliationRequest(market='spot')

    def check(on_read=None):
        with patch.object(native.market, '_api_get', AsyncMock(side_effect=on_read, return_value={'code': '0', 'data': []})):
            return native.loop.run_until_complete(perform_check(store, core, request))

    report = check()
    assert report['state'] == 'matched', report
    assert report['markets'][0]['orders_checked'] == 0
    assert store.order(identity)['order']['failure_reason'] == 'prepared_no_transport'

    async def contradict_proof(**kwargs):
        with native.manager.get_new_session() as db, db.begin():
            attempt = db.get(SubmissionAttempt, identity)
            if after_marker:
                attempt.deadline_ms += 1
            else:
                attempt.receipt = {'http_status': 504}
        return {'code': '0', 'data': []}

    assert check(contradict_proof)['markets'][0]['reasons'] == ['local_state_changed_during_check']
    assert check()['markets'][0]['reasons'] == ['unresolved_local_order_identity']
    assert store.order(identity)['order']['failure_reason'] is None


@pytest.mark.parametrize('stage,cancel', [('authority', False), ('journal', False), ('authority', True)])
def test_native_send_leaves_the_loop_live_during_postgres_io(native, stage, cancel):
    entered, release = native.loop.create_future(), threading.Event()
    observations = []
    initially_checked_out = native.engine.pool.checkedout()

    def pause(connection, cursor, statement, parameters, *_):
        final_read = 'prepared_send_context' in statement and 'send_order_id' in parameters
        journal_write = statement.startswith('UPDATE submission_attempts') and 'possibly_sent' in parameters.values()
        selected = final_read if stage == 'authority' else journal_write
        if selected:
            native.loop.call_soon_threadsafe(entered.set_result, None)
            observations.append(release.wait(.6))

    async def exercise():
        with session_order_scope(native.session.id, native.session.generation):
            task = asyncio.create_task(native.market._create_order(
                TradeType.SELL, 'slow-final-' + stage, 'LIFE-USDT', Decimal('1'),
                OrderType.LIMIT_MAKER, Decimal('10')))
        try:
            await wait_for_sql_barrier(entered, task)
            native.transport.call.assert_not_awaited()
            if cancel:
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done()
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=cancel)
        assert task.cancelled() is cancel

    event.listen(native.engine, 'before_cursor_execute', pause)
    try:
        native.loop.run_until_complete(exercise())
    finally:
        event.remove(native.engine, 'before_cursor_execute', pause)
    assert observations == [True]
    assert native.transport.call.await_count == int(not cancel)
    assert native.engine.pool.checkedout() == initially_checked_out
    if cancel:
        # The cancelled SELL remains fillable in the tracker cache. Its local
        # no-send proof must free enough base for a funded replacement.
        now = time.time()
        native.market.account_balance_observations['LIFE'] = dict(
            observed_at=now, cash_balance=Decimal('1.01'), available_cash=Decimal('1.01'))
        native.market._account_available_balances['LIFE'] = Decimal('1.01')
        replacement = InFlightOrder('replacement', 'LIFE-USDT', OrderType.LIMIT_MAKER, TradeType.SELL,
                                    Decimal('1'), now, Decimal('10'))
        authorize_cash_sell(native.market, replacement, {}, now=now, max_age=10,
                            owner=native.owner)
        assert_unsent_terminal(native, 'slow-final-' + stage)
        assert native.loop.run_until_complete(acknowledged_sell(native, 'replacement')).exchange_order_id


@pytest.mark.parametrize('action', ['stop', 'cancel', 'version', 'unlock', 'lost_reply'])
@pytest.mark.usefixtures('single_sql_worker')
def test_pooled_mm_send_marker_keeps_transport_closed_during_fence_changes(native, action, run_test_worker):
    entered, release = native.loop.create_future(), threading.Event()
    order_id = 'fenced-worker-order'
    marker = []
    initially_checked_out = native.engine.pool.checkedout()

    def on_marker(connection, cursor, statement, parameters, *_):
        if statement.startswith('UPDATE submission_attempts') and 'possibly_sent' in parameters.values():
            marker.append(connection.connection.driver_connection.get_backend_pid())
            if action == 'lost_reply':
                connection.invalidate()
                raise OperationalError('test lost marker response')
            native.loop.call_soon_threadsafe(entered.set_result, None)
            assert release.wait(3)

    def advance_version():
        with native.engine.begin() as connection:
            connection.execute(update(BotState).values(control_version=native.owner.version + 1))

    async def exercise():
        with session_order_scope(native.session.id, native.session.generation):
            task = asyncio.create_task(native.market._create_order(
                TradeType.SELL, order_id, 'LIFE-USDT', Decimal('1'), OrderType.LIMIT_MAKER, Decimal('10')))
        try:
            if action != 'lost_reply':
                await wait_for_sql_barrier(entered, task)
                if action == 'stop':
                    native.owner.begin_shutdown()
                elif action == 'cancel':
                    task.cancel()
                    await asyncio.sleep(0)
                    assert not task.done() and native.recorder.order_writes.locked()
                elif action == 'version':
                    await run_test_worker(advance_version)
                else:
                    native.owner.connection.exec_driver_sql('SELECT pg_advisory_unlock_all()')
                    native.owner.connection.commit()
                native.transport.call.assert_not_awaited()
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=(action == 'cancel'))
        assert task.cancelled() is (action == 'cancel')

    hook = 'after_cursor_execute' if action == 'lost_reply' else 'before_cursor_execute'
    event.listen(native.engine, hook, on_marker)
    try:
        native.loop.run_until_complete(exercise())
    finally:
        event.remove(native.engine, hook, on_marker)
    [backend_pid] = marker
    assert backend_pid != native.owner.backend_pid
    native.transport.call.assert_not_awaited()
    assert native.engine.pool.checkedout() == initially_checked_out
    with native.manager.get_new_session() as db:
        attempt = db.get(SubmissionAttempt, order_id)
        marked = action not in ('version', 'unlock')
        assert (attempt.payload_hash is not None) is marked
        assert attempt.receipt is None
        if action in ('stop', 'cancel'):
            assert order_id not in native.market.in_flight_orders
            assert native.market._order_tracker.fetch_cached_order(order_id).is_failure
            assert attempt.state == 'terminal'
            order = db.get(Order, order_id)
            assert not order.creation_pending and order.last_status == 'OrderFailure'
        else:
            assert attempt.state in (('possibly_sent', 'uncertain') if marked else ('prepared', 'terminal'))
    if action == 'unlock':
        assert native.owner.lost


@pytest.mark.parametrize('conflict', ['receipt', 'hash', 'deadline', 'ack', 'uncertain'])
def test_no_dispatch_proof_cannot_override_conflicting_durable_evidence(native, conflict):
    identity = 'marker-conflict'

    async def change_evidence():
        with native.manager.get_new_session() as db, db.begin():
            attempt = db.get(SubmissionAttempt, identity)
            if conflict == 'receipt':
                attempt.receipt = {'http_status': 504}
            elif conflict == 'hash':
                attempt.payload_hash = 'x' * 64
            elif conflict == 'deadline':
                attempt.deadline_ms += 1
            elif conflict == 'ack':
                db.get(Order, identity).exchange_order_id = 'late-ack'
            else:
                attempt.state = 'uncertain'
        native.owner.allow_new_orders = False

    async def exercise():
        with session_order_scope(native.session.id, native.session.generation):
            await native.market._create_order(
                TradeType.SELL, identity, 'LIFE-USDT', Decimal('1'), OrderType.LIMIT_MAKER, Decimal('10'))

    with patch.object(native.owner, '_drain_mm_drawdown_checkpoint', change_evidence):
        native.loop.run_until_complete(exercise())
    native.transport.call.assert_not_awaited()
    assert identity not in native.owner.unsent_rejections
    with native.manager.get_new_session() as db:
        assert db.get(SubmissionAttempt, identity).state in ('possibly_sent', 'uncertain')
        assert db.get(Order, identity).creation_pending


def test_pooled_send_marker_row_lock_timeout_releases_the_proven_unsent_intent(native):
    entered, aborted = native.loop.create_future(), asyncio.Event()
    release = threading.Event()
    order_id = 'worker-row-lock'

    def pause_marker(connection, cursor, statement, parameters, *_):
        if statement.startswith('UPDATE submission_attempts') and 'possibly_sent' in parameters.values():
            native.loop.call_soon_threadsafe(entered.set_result, None)
            assert release.wait(3)

    def report_abort(context):
        if (context.statement and context.statement.startswith('UPDATE submission_attempts')
                and getattr(context.original_exception, 'pgcode', None) == '55P03'):
            native.loop.call_soon_threadsafe(aborted.set)

    async def exercise():
        with session_order_scope(native.session.id, native.session.generation):
            task = asyncio.create_task(native.market._create_order(
                TradeType.SELL, order_id, 'LIFE-USDT', Decimal('1'), OrderType.LIMIT_MAKER, Decimal('10')))
        try:
            await wait_for_sql_barrier(entered, task)
            with native.engine.begin() as control:
                control.execute(select(BotState.bot_id).with_for_update())
                release.set()
                await asyncio.wait_for(aborted.wait(), 3)
        finally:
            release.set()
            await task

    event.listen(native.engine, 'before_cursor_execute', pause_marker)
    event.listen(native.engine, 'handle_error', report_abort)
    try:
        native.loop.run_until_complete(exercise())
    finally:
        event.remove(native.engine, 'before_cursor_execute', pause_marker)
        event.remove(native.engine, 'handle_error', report_abort)
    native.transport.call.assert_not_awaited()
    assert order_id not in native.owner.sent_intents
    assert native.owner.allow_new_orders and not native.owner.lost
    assert not native.store.read()['recovery_state'].get('halt')
    with native.manager.get_new_session() as db:
        attempt = db.get(SubmissionAttempt, order_id)
        assert attempt.payload_hash is None and attempt.receipt is None
        assert not db.get(Order, order_id).creation_pending


@pytest.mark.parametrize('change', ['context', 'advisory_lock', 'credentials'])
def test_implicit_send_marker_requires_durable_context_owner_and_credentials(owned, change):
    intent(owned)
    with owned.manager.get_new_session() as db:
        context = db.get(SubmissionAttempt, 'order-1').context
    if change == 'context':
        with owned.engine.begin() as db:
            db.execute(update(SubmissionAttempt).where(SubmissionAttempt.order_id == 'order-1').values(
                context={**context, 'generation': -1}))
    elif change == 'advisory_lock':
        owned.owner.connection.exec_driver_sql('SELECT pg_advisory_unlock_all()')
        owned.owner.connection.commit()
    else:
        context = dict(
            context, session=['mm', 0], order={**context['order'], 'order_type': 'LIMIT_MAKER'},
            executor={'type': 'position_executor', 'connector_name': 'okx', 'side': 'BUY', 'mm_session_id': 'mm',
                      'mm_generation': 0},
            credential_fingerprint=digest(['credential_identity', context['environment'], 'okx', 'expected-key']),
        )
        with owned.engine.begin() as db:
            db.execute(update(SubmissionAttempt).where(SubmissionAttempt.order_id == 'order-1').values(context=context))
    reason = 'Authenticated transport identity' if change == 'credentials' else None
    with pytest.raises(OwnershipLost if change == 'advisory_lock' else SubmissionBlocked, match=reason):
        owned.loop.run_until_complete(authorize(owned, headers={'OK-ACCESS-KEY': 'other-key'}))
    assert not owned.owner.sent_intents
    assert not owned.owner.connection.connection.driver_connection.autocommit
    with owned.manager.get_new_session() as db:
        row = db.get(SubmissionAttempt, 'order-1')
        assert row.state == 'prepared' and row.payload_hash is None


def test_send_transition_checks_advisory_lock_after_final_authority_read(owned):
    intent(owned)
    rest, transport = assistant()
    original = owned.owner._record_send_attempt

    async def lose_lock(identity, *args):
        owned.owner.connection.exec_driver_sql('SELECT pg_advisory_unlock_all()')
        owned.owner.connection.commit()
        return await original(identity, *args)

    with patch.object(owned.owner, '_record_send_attempt', side_effect=lose_lock) as record:
        with pytest.raises(OwnershipLost) as error:
            owned.loop.run_until_complete(send(rest, 'order-1'))
        record.assert_called_once()
    assert error.value.reason_code == 'ownership_identity_mismatch'
    transport.call.assert_not_awaited()
    assert owned.owner.lost and not owned.owner.sent_intents
    with owned.manager.get_new_session() as db:
        row = db.get(SubmissionAttempt, 'order-1')
        assert row.state == 'prepared' and row.payload_hash is None and row.deadline_ms is None


@pytest.mark.parametrize('receipt_count,expected_writes', [(1, 1), (4, 1), (10, 1), (12, 2)])
def test_pending_transport_receipts_share_a_write_and_preserve_native_evidence(owned, receipt_count, expected_writes):
    identities = [f'receipt-{i}' for i in range(receipt_count)]
    for identity in identities:
        intent(owned, identity)
        seed_sent_attempt(owned, identity)

    async def receive():
        async with owned.recorder.order_writes:
            tasks = []
            for i, identity in enumerate(identities):
                body = {'code': '0', 'data': [{'ordId': f'venue-{i}', 'sCode': '0', 'clOrdId': identity}]}
                if i == 3:
                    body = {'code': '50013', 'data': []}
                response = SimpleNamespace(status=503 if i == 3 else 200, json=AsyncMock(return_value=body))
                request = SimpleNamespace(url='https://offline.invalid' + ORDER_PATH, data=json.dumps({'clOrdId': identity}))
                tasks.append(asyncio.create_task(owned.owner.record_transport_receipt(request, response)))
            await asyncio.sleep(0)
            assert all(not task.done() for task in tasks)
        await asyncio.gather(*tasks)

    with queries(owned.engine) as statements:
        owned.loop.run_until_complete(receive())
    writes = [sql for sql in statements if 'UPDATE submission_attempts SET receipt=' in sql]
    assert len(writes) == expected_writes
    assert [sql for sql in statements if 'pg_locks' in sql] == writes
    with owned.manager.get_new_session() as db:
        for i, identity in enumerate(identities):
            entry = db.get(SubmissionAttempt, identity)
            assert entry.state == 'possibly_sent' and entry.deadline_ms == 123456
            expected = {'http_status': 200, 'code': '0', 'order': {'ordId': f'venue-{i}', 'sCode': '0', 'clOrdId': identity}}
            assert entry.receipt == ({'http_status': 503, 'code': '50013'} if i == 3 else expected)


def test_received_transport_evidence_passes_queued_recorder_work(owned):
    intent(owned)
    seed_sent_attempt(owned, 'order-1')
    request = SimpleNamespace(url='https://offline.invalid' + ORDER_PATH, data='{"clOrdId":"order-1"}')
    response = SimpleNamespace(status=200, json=AsyncMock(return_value={'code': '0'}))
    observed = []

    async def maintenance():
        async with owned.recorder.order_writes:
            with owned.manager.get_new_session() as db:
                observed.append(db.get(SubmissionAttempt, 'order-1').receipt)

    async def exercise():
        async with owned.recorder.order_writes:
            queued = asyncio.create_task(maintenance())
            await asyncio.sleep(0)
            receipt = asyncio.create_task(owned.owner.record_transport_receipt(request, response))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        await asyncio.gather(queued, receipt)

    owned.loop.run_until_complete(exercise())
    assert observed == [{'http_status': 200, 'code': '0'}]


def test_transport_receipt_batch_commits_in_one_statement_or_leaves_every_receipt_unchanged(owned):
    for identity in ('first', 'second'):
        intent(owned, identity)
        seed_sent_attempt(owned, identity)
    receipt = {'http_status': 200, 'code': '0'}
    statements = []

    def capture(connection, _cursor, sql, _parameters, _context, _executemany):
        if 'UPDATE submission_attempts' in sql:
            statements.append(connection.connection.driver_connection.autocommit)

    event.listen(owned.engine, 'before_cursor_execute', capture)
    try:
        assert owned.owner._write_order_receipts({'first': receipt, 'missing': receipt}) == 0
        with owned.manager.get_new_session() as db:
            assert all(row.receipt is None for row in db.query(SubmissionAttempt))
        assert owned.owner._write_order_receipts({'first': receipt, 'second': receipt}) == 2
    finally:
        event.remove(owned.engine, 'before_cursor_execute', capture)
    assert statements == [True, True]
    with owned.manager.get_new_session() as db:
        assert {row.order_id: row.receipt for row in db.query(SubmissionAttempt)} == {'first': receipt, 'second': receipt}


def test_later_receipt_does_not_pass_an_already_waiting_send(owned, monkeypatch):
    intent(owned, 'ready')
    intent(owned, 'in-flight')
    seed_sent_attempt(owned, 'in-flight')
    request = SimpleNamespace(url='https://offline.invalid' + ORDER_PATH, data='{"clOrdId":"in-flight"}')
    response = SimpleNamespace(status=200, json=AsyncMock(return_value={'code': '0'}))
    rest, transport = assistant()
    send_queued, receipt_queued = asyncio.Event(), asyncio.Event()
    observed = []
    acquire = owned.recorder.order_writes.acquire
    write_receipts = owned.owner._write_order_receipts
    record_attempt = owned.owner._record_send_attempt

    async def observe_queue(**kwargs):
        operation = kwargs.get('operation')
        if operation == 'final_authority':
            send_queued.set()
        elif operation == 'transport_receipt':
            receipt_queued.set()
        return await acquire(**kwargs)

    async def record(identity, *args):
        await record_attempt(identity, *args)
        observed.append(identity)

    def receipts(batch):
        written = write_receipts(batch)
        observed.extend(batch)
        return written

    async def exercise():
        async with owned.recorder.order_writes:
            placement = asyncio.create_task(send(rest, 'ready'))
            await asyncio.wait_for(send_queued.wait(), 2)
            receipt = asyncio.create_task(owned.owner.record_transport_receipt(request, response))
            await asyncio.wait_for(receipt_queued.wait(), 2)
        await asyncio.gather(placement, receipt)

    monkeypatch.setattr(owned.recorder.order_writes, 'acquire', observe_queue)
    monkeypatch.setattr(owned.owner, '_write_order_receipts', receipts)
    monkeypatch.setattr(owned.owner, '_record_send_attempt', record)
    owned.loop.run_until_complete(asyncio.wait_for(exercise(), 6))
    assert observed == ['ready', 'in-flight', 'ready']
    transport.call.assert_awaited_once()
    with owned.manager.get_new_session() as db:
        assert all(row.state == 'possibly_sent' and row.receipt['http_status'] == 200 for row in db.query(SubmissionAttempt))


def test_cancelled_transport_waits_until_its_received_evidence_is_durable(owned):
    intent(owned)
    response = SimpleNamespace(status=200, json=AsyncMock(return_value={'code': '0'}))
    request = SimpleNamespace(url='https://offline.invalid' + ORDER_PATH, data='{"clOrdId":"order-1"}')
    seed_sent_attempt(owned, 'order-1')

    async def receive():
        async with owned.recorder.order_writes:
            waiting = asyncio.create_task(owned.owner.record_transport_receipt(request, response))
            await asyncio.sleep(0)
            waiting.cancel()
            await asyncio.sleep(0)
            assert not waiting.done()
        with pytest.raises(asyncio.CancelledError):
            await waiting

    owned.loop.run_until_complete(receive())
    with owned.manager.get_new_session() as db:
        assert db.get(SubmissionAttempt, 'order-1').receipt == {'http_status': 200, 'code': '0'}


@pytest.mark.parametrize('lose_owner', [False, True])
def test_receipt_worker_leaves_event_loop_free_and_drains_before_releasing_writer(owned, lose_owner):
    intent(owned)
    seed_sent_attempt(owned, 'order-1')
    request = SimpleNamespace(url='https://offline.invalid' + ORDER_PATH, data='{"clOrdId":"order-1"}')
    response = SimpleNamespace(status=200, json=AsyncMock(return_value={'code': '0'}))
    loop_thread = threading.get_ident()
    workers = []
    later_writer = asyncio.Event()

    def capture_receipt(connection, cursor, sql, parameters, context, executemany):
        if 'UPDATE submission_attempts SET receipt=' in sql:
            assert threading.get_ident() != loop_thread, 'Transport receipt blocked the event loop'
            workers.append(connection.connection.driver_connection.get_backend_pid())

    async def maintenance():
        async with owned.recorder.order_writes:
            later_writer.set()

    async def exercise():
        with owned.engine.begin() as locker:
            locker.execute(select(SubmissionAttempt.order_id).where(SubmissionAttempt.order_id == 'order-1').with_for_update())
            pending = asyncio.create_task(owned.owner.record_transport_receipt(request, response))
            queued = None
            try:
                async with asyncio.timeout(3):
                    while not pending.done() and not (workers and locker.scalar(
                            text('SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))'), {'pid': workers[0]})):
                        await asyncio.sleep(.01)
                if not pending.done():
                    writer = owned.owner._order_receipt_writer
                    if lose_owner:
                        owned.owner.connection.exec_driver_sql('SELECT pg_advisory_unlock_all()')
                        owned.owner.connection.commit()
                    else:
                        writer.cancel()
                    queued = asyncio.create_task(maintenance())
                    await asyncio.sleep(0)
                    assert not writer.done() and not pending.done() and not later_writer.is_set()
            finally:
                locker.commit()
                try:
                    if lose_owner:
                        with pytest.raises(OwnershipLost):
                            await pending
                    else:
                        await pending
                finally:
                    if queued is not None:
                        await queued

    event.listen(owned.engine, 'before_cursor_execute', capture_receipt)
    try:
        owned.loop.run_until_complete(exercise())
    finally:
        event.remove(owned.engine, 'before_cursor_execute', capture_receipt)
    assert later_writer.is_set()
    assert owned.owner.lost is lose_owner
    with owned.manager.get_new_session() as db:
        expected = None if lose_owner else {'http_status': 200, 'code': '0'}
        assert db.get(SubmissionAttempt, 'order-1').receipt == expected


def test_receipt_writer_cancelled_before_first_turn_releases_transport(owned):
    intent(owned)
    seed_sent_attempt(owned, 'order-1')
    request = SimpleNamespace(url='https://offline.invalid' + ORDER_PATH, data='{"clOrdId":"order-1"}')
    response = SimpleNamespace(status=200, json=AsyncMock(return_value={'code': '0'}))

    async def receive():
        pending = asyncio.create_task(owned.owner.record_transport_receipt(request, response))
        await asyncio.sleep(0)
        writer = owned.owner._order_receipt_writer
        writer.cancel()
        done, _ = await asyncio.wait({pending}, timeout=.2)
        if not done:
            # Unstick teardown if the writer never signals its waiting transports.
            _, _, outcome = owned.owner._order_receipts.popleft()
            outcome.set_result(None)
            await pending
        assert done
        assert pending.cancelled()
        assert owned.owner._order_receipt_writer is None

    owned.loop.run_until_complete(receive())
    with owned.manager.get_new_session() as db:
        assert db.get(SubmissionAttempt, 'order-1').receipt is None


@pytest.mark.parametrize('failure', ['missing-attempt', 'lost-owner'])
def test_receipt_batch_rejects_partial_writes_and_lost_ownership(owned, failure):
    intent(owned)
    seed_sent_attempt(owned, 'order-1')
    if failure == 'lost-owner':
        intent(owned, 'order-2')
        seed_sent_attempt(owned, 'order-2')

    async def receive():
        async with owned.recorder.order_writes:
            requests = []
            for identity in ('order-1', 'order-2'):
                request = SimpleNamespace(url='https://offline.invalid' + ORDER_PATH, data=json.dumps({'clOrdId': identity}))
                response = SimpleNamespace(status=200, json=AsyncMock(return_value={'code': '0'}))
                requests.append(asyncio.create_task(owned.owner.record_transport_receipt(request, response)))
            await asyncio.sleep(0)
            if failure == 'lost-owner':
                owned.owner.connection.exec_driver_sql('SELECT pg_advisory_unlock_all()')
                owned.owner.connection.commit()
        return await asyncio.gather(*requests, return_exceptions=True)

    outcomes = owned.loop.run_until_complete(receive())
    expected = OwnershipLost if failure == 'lost-owner' else SubmissionBlocked
    assert len(outcomes) == 2 and all(type(result) is expected for result in outcomes)
    assert owned.owner.lost is (failure == 'lost-owner')
    with owned.manager.get_new_session() as db:
        assert all(row.state == 'possibly_sent' and row.receipt is None for row in db.query(SubmissionAttempt))


@pytest.mark.parametrize('committed', [False, True], ids=['receipt-not-delivered', 'receipt-reply-lost'])
def test_receipt_commit_failure_never_returns_an_ack_or_repeats_transport(owned, committed):
    intent(owned)
    raw = owned.owner.connection.connection.driver_connection
    attempted = []

    def disconnect(cursor, statement, parameters, context):
        if 'UPDATE submission_attempts SET receipt=' in statement:
            attempted.append(statement)
            receipt_session = cursor.connection
            assert receipt_session is not raw and receipt_session.autocommit
            if committed:
                cursor.execute(statement, parameters)
            receipt_session.close()
            raise OperationalError('test lost implicit receipt response')

    event.listen(owned.engine, 'do_execute', disconnect)
    rest, transport = assistant()
    try:
        with pytest.raises(DBAPIError):
            owned.loop.run_until_complete(send(rest, 'order-1'))
    finally:
        event.remove(owned.engine, 'do_execute', disconnect)
    assert len(attempted) == 1 and not owned.owner.transport_tasks
    transport.call.assert_awaited_once()
    assert owned.owner.check_owner()['recovery_state']['halt']
    with owned.manager.get_new_session() as db:
        row = db.get(SubmissionAttempt, 'order-1')
        assert row.state == 'possibly_sent'
        assert (row.receipt is not None) is committed


def test_final_send_burst_leaves_a_health_turn_between_durable_gates(owned):
    for i in range(8):
        intent(owned, 'burst-' + str(i))
    rest, transport = assistant()
    sent, probe = [], []
    original = owned.owner._record_send_attempt

    async def record(identity, *args):
        await original(identity, *args)
        sent.append(identity)
        if len(sent) == 1:
            asyncio.get_running_loop().call_soon(lambda: probe.append(len(sent)))

    async def run():
        await asyncio.gather(*(send(rest, 'burst-' + str(i)) for i in range(8)))
        await asyncio.sleep(0)
        assert not owned.owner.submission_tasks and not owned.owner.transport_tasks

    with patch.object(owned.owner, '_record_send_attempt', side_effect=record):
        owned.loop.run_until_complete(run())
    assert transport.call.await_count == len(sent) == 8
    assert probe == [1], f'Health callback waited behind {probe} final send gates'
    with owned.manager.get_new_session() as db:
        assert {row.state for row in db.query(SubmissionAttempt)} == {'possibly_sent'}
        assert all(row.receipt['http_status'] == 200 for row in db.query(SubmissionAttempt))


def test_stop_callback_between_final_gates_blocks_the_unsent_siblings(owned):
    for i in range(8):
        intent(owned, 'stop-' + str(i))
    rest, transport = assistant()
    original = owned.owner._record_send_attempt
    sent = []

    async def record(identity, *args):
        await original(identity, *args)
        sent.append(identity)
        if len(sent) == 1:
            asyncio.get_running_loop().call_soon(owned.owner.begin_shutdown)

    async def run():
        return await asyncio.gather(*(send(rest, 'stop-' + str(i)) for i in range(8)), return_exceptions=True)

    with patch.object(owned.owner, '_record_send_attempt', side_effect=record):
        results = owned.loop.run_until_complete(run())
    assert transport.call.await_count == len(sent) == 1
    assert sum(isinstance(value, SubmissionBlocked) for value in results) == 7
    with owned.manager.get_new_session() as db:
        assert db.query(SubmissionAttempt).filter_by(state='prepared').count() == 7
        assert db.query(SubmissionAttempt).filter_by(state='possibly_sent').count() == 1
    assert not owned.store.read()['recovery_state'].get('halt')


def test_cancel_queued_final_gate_cannot_mark_sent_or_call_transport(owned):
    intent(owned)
    rest, transport = assistant()

    async def run():
        await owned.recorder.order_writes.acquire()
        task = asyncio.create_task(send(rest, 'order-1'))
        try:
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            transport.call.assert_not_awaited()
            assert task in owned.owner.submission_tasks
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            owned.recorder.order_writes.release()
            await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)
        assert not owned.owner.submission_tasks and not owned.owner.transport_tasks

    owned.loop.run_until_complete(run())
    assert not owned.owner.sent_intents
    with owned.manager.get_new_session() as db:
        row = db.get(SubmissionAttempt, 'order-1')
        assert row.state == 'prepared' and row.payload_hash is None and row.receipt is None


@pytest.mark.parametrize('change', ['owner', 'generation', 'state'])
def test_failed_transition_validation_leaves_the_entire_journal_row_unchanged(owned, change):
    intent(owned)
    with owned.engine.begin() as connection:
        if change == 'state':
            connection.execute(update(SubmissionAttempt).values(state='uncertain'))
        else:
            with owned.manager.get_new_session() as db:
                context = deepcopy(db.get(SubmissionAttempt, 'order-1').context)
            context['owner_uuid' if change == 'owner' else 'generation'] = 'other' if change == 'owner' else -1
            connection.execute(update(SubmissionAttempt).values(context=context))
    with owned.manager.get_new_session() as db:
        before = {c.name: getattr(db.get(SubmissionAttempt, 'order-1'), c.name) for c in SubmissionAttempt.__table__.columns}
    with pytest.raises(SubmissionBlocked):
        owned.loop.run_until_complete(authorize(owned))
    with owned.manager.get_new_session() as db:
        after = {c.name: getattr(db.get(SubmissionAttempt, 'order-1'), c.name) for c in SubmissionAttempt.__table__.columns}
    assert after == before and not owned.owner.sent_intents


@pytest.mark.parametrize('committed', [False, True], ids=['statement-not-delivered', 'statement-reply-lost'])
def test_send_marker_failure_never_reaches_transport_or_retries_an_uncertain_send(owned, committed):
    order = intent(owned)
    order._managed_before_transport = True
    faults = []
    hook = 'after_cursor_execute' if committed else 'before_cursor_execute'

    def lose_reply(connection, cursor, statement, *_):
        if statement.startswith('UPDATE submission_attempts') and 'payload_hash' in statement:
            faults.append(True)
            connection.invalidate()
            raise OperationalError('test lost send marker response')

    rest, transport = assistant()
    event.listen(owned.engine, hook, lose_reply)
    try:
        with pytest.raises(DBAPIError):
            owned.loop.run_until_complete(send(rest, 'order-1'))
    finally:
        event.remove(owned.engine, hook, lose_reply)
    assert order._managed_before_transport is False
    assert not hasattr(order, '_send_marker_task')
    assert faults == [True] and owned.owner.sent_intents == {'order-1'}
    with owned.manager.get_new_session() as db:
        row = db.get(SubmissionAttempt, 'order-1')
        assert row.state == ('possibly_sent' if committed else 'prepared')
        assert (row.payload_hash is not None) is committed
    with pytest.raises(SubmissionBlocked):
        owned.loop.run_until_complete(send(rest, 'order-1'))
    transport.call.assert_not_awaited()
    assert not owned.owner.lost


async def _start_throttled_order(native, side, order_id):
    """Pause after PostgreSQL intent persistence, before the final send fence."""
    entered, release = asyncio.Event(), asyncio.Event()
    rest, transport = assistant(Throttler(entered, release))
    rest._auth = native.market.authenticator
    with (session_order_scope(native.session.id, native.session.generation),
          patch.object(native.market._web_assistants_factory, 'get_rest_assistant', AsyncMock(return_value=rest))):
        task = asyncio.create_task(native.market._create_order(
            side, order_id, 'LIFE-USDT', Decimal('5'), OrderType.LIMIT_MAKER, Decimal('10')))
        try:
            await wait_for_submission_event('REST throttle', entered, task)
        except BaseException:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
    return task, release, transport


def test_native_quote_remains_local_until_the_final_journal_write(native):
    order_id = 'local-before-send'
    record = native.owner._record_send_attempt
    now = native.market.current_timestamp
    book = OrderBook()
    update_id = int(now)
    book.apply_snapshot([OrderBookRow(9.9, 5, update_id)], [OrderBookRow(10, 5, update_id)], update_id)

    def outside_price(connector, order):
        return observe_market(connector, book, order.trading_pair, now=now, max_age_seconds=10,
                              max_levels=5, max_orders=20).market_mid

    native.owner.mm_order_ready_check = lambda connector, order: outside_price(connector, order) is not None

    async def record_attempt(*args):
        order = native.market.in_flight_orders[order_id]
        assert order._managed_before_transport is False
        assert outside_price(native.market, order) is None
        return await record(*args)

    async def run():
        task, release, transport = await _start_throttled_order(native, TradeType.SELL, order_id)
        try:
            order = native.market.in_flight_orders[order_id]
            assert order._managed_before_transport is True
            assert '_managed_before_transport' not in order.to_json()
            transport.call.assert_not_awaited()
        finally:
            release.set()
            await asyncio.wait_for(task, 2)
        transport.call.assert_awaited_once()
        native.transport.call.assert_not_awaited()

    with patch.object(native.owner, '_record_send_attempt', side_effect=record_attempt) as gate:
        native.loop.run_until_complete(run())
        gate.assert_awaited_once()


@pytest.mark.parametrize('breach', [False, True])
def test_drawdown_checkpoint_that_overlaps_send_marker_fences_transport(native, breach):
    entered, release = asyncio.Event(), asyncio.Event()
    identity = 'drawdown-before-transport'

    async def drain_checkpoint():
        entered.set()
        await release.wait()

    async def exercise():
        with session_order_scope(native.session.id, native.session.generation):
            submit = asyncio.create_task(native.market._create_order(
                TradeType.SELL, identity, 'LIFE-USDT', Decimal('5'), OrderType.LIMIT_MAKER, Decimal('10')))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            with native.manager.get_new_session() as db:
                assert db.get(SubmissionAttempt, identity).state == 'possibly_sent'
            native.transport.call.assert_not_awaited()
            if breach:
                native.owner.allow_new_orders = False
        finally:
            release.set()
            await asyncio.wait_for(submit, 3)

    with patch.object(native.owner, '_drain_mm_drawdown_checkpoint', drain_checkpoint):
        native.loop.run_until_complete(exercise())
    assert native.transport.call.await_count == int(not breach)
    if breach:
        with native.manager.get_new_session() as db:
            attempt = db.get(SubmissionAttempt, identity)
            assert attempt.state == 'terminal' and attempt.receipt is None
            assert attempt.payload_hash and attempt.deadline_ms
            order = db.get(Order, identity)
            assert not order.creation_pending and order.last_status == 'OrderFailure'
        assert identity not in native.owner.sent_intents | native.owner.active_intents
        assert not native.owner.automatic_recovery.active


@pytest.mark.parametrize('cancel_during_commit', [False, True])
@pytest.mark.parametrize('spread_rejected', [False, True], ids=['readiness', 'spread'])
@pytest.mark.usefixtures('single_sql_worker')
def test_final_readiness_rejection_keeps_engine_live_until_durable_resolution(
        native, cancel_during_commit, spread_rejected, run_test_worker, monkeypatch):
    from hummingbot.core import engine_diagnostics

    tracer = engine_diagnostics.EngineDiagnostics()
    monkeypatch.setattr(engine_diagnostics, '_ACTIVE', tracer)
    identity = 'readiness-rejected'
    commit_entered, release_commit = threading.Event(), threading.Event()
    ready, advance_to_final_gate = asyncio.Event(), asyncio.Event()
    authorize = native.owner.authorize_rest

    async def authorize_after_readiness_changes(request):
        ready.set()
        await advance_to_final_gate.wait()
        return await authorize(request)

    def locate_rejection(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith('UPDATE submission_attempts') and parameters.get('state') == 'rejected':
            connection.info['test_hold_rejection'] = True

    def hold_commit(connection):
        if connection.info.pop('test_hold_rejection', False):
            commit_entered.set()
            assert release_commit.wait(4), 'Engine did not release the rejection commit'

    async def exercise():
        host = SimpleNamespace(stop=asyncio.Event(), phase='running', observer_progress_at=None)
        app = web.Application()
        app.router.add_get('/live', ServiceHost.health.__get__(host))
        server = web.AppRunner(app)
        await server.setup()
        await web.TCPSite(server, '127.0.0.1', 0).start()

        def read_health():
            assert commit_entered.wait(3)
            return probe_health(server.addresses[0][1], '/live')

        health = run_test_worker(read_health)
        with session_order_scope(native.session.id, native.session.generation):
            task = asyncio.create_task(native.market._create_order(
                TradeType.BUY, identity, 'LIFE-USDT', Decimal('5'), OrderType.LIMIT_MAKER, Decimal('10')))
        try:
            await asyncio.wait_for(ready.wait(), 2)
            if spread_rejected:
                native.owner.mm_quote_check = MagicMock(side_effect=QuoteRefreshRequired('spread_policy_quote_rejected'))
            else:
                native.owner.mm_ready_check = lambda: False
            advance_to_final_gate.set()
            healthy, detail = await health
            assert healthy, detail
            native.transport.call.assert_not_awaited()
            assert task in native.owner.submission_tasks
            assert identity in native.owner.spot_outflow.orders
            with native.manager.get_new_session() as db:
                assert db.get(Order, identity).creation_pending
                assert db.get(SubmissionAttempt, identity).state == 'prepared'
            if cancel_during_commit:
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done()
        finally:
            release_commit.set()
            advance_to_final_gate.set()
            result, = await asyncio.gather(task, return_exceptions=True)
            await asyncio.gather(health, return_exceptions=True)
            await server.cleanup()
        if cancel_during_commit:
            assert isinstance(result, asyncio.CancelledError)
        else:
            assert result is None

    event.listen(native.engine, 'before_cursor_execute', locate_rejection)
    event.listen(native.engine, 'commit', hold_commit)
    try:
        with patch.object(native.owner, 'authorize_rest', side_effect=authorize_after_readiness_changes):
            native.loop.run_until_complete(asyncio.wait_for(exercise(), 7))
    finally:
        event.remove(native.engine, 'before_cursor_execute', locate_rejection)
        event.remove(native.engine, 'commit', hold_commit)
    native.transport.call.assert_not_awaited()
    assert_unsent_terminal(native, identity)
    assert not native.store.read()['recovery_state'].get('halt')
    submit, = [row for row in tracer.snapshot()['submission_recent'] if row['operation'] == 'order.submit']
    assert submit['dispatch_state'] == 'blocked'
    assert submit['blocked_resolution_ms'] > 0
    assert 'ready_to_dispatch_ms' not in submit


@pytest.mark.parametrize('cause', ['expiry', 'cancel', 'runtime'])
@pytest.mark.parametrize('conflict', ['owner_lock_lost', 'possibly_sent', 'local_fill', 'recorder_changed'])
def test_cannot_release_intent_without_ownership_and_no_send_proof(owned, monkeypatch, conflict, cause):
    from hummingbot.core.order_submission_guard import SessionSubmissionBlocked, resolve_order_failure

    order = intent(owned, order_type=OrderType.LIMIT_MAKER)
    identity = order.client_order_id
    if conflict == 'possibly_sent':
        seed_sent_attempt(owned, identity)
        # The durable marker must prevail even if the local set is stale.
        owned.owner.sent_intents.remove(identity)
    elif conflict == 'local_fill':
        order.executed_amount_base = Decimal('0.01')
    elif conflict == 'recorder_changed':
        monkeypatch.setattr(owned.recorder, '_markets', [])
    else:
        owned.owner.connection.exec_driver_sql('SELECT pg_advisory_unlock_all()')
        owned.owner.connection.commit()

    error = {'expiry': SessionSubmissionBlocked('expired step'), 'cancel': None,
             'runtime': SubmissionBlocked('runtime unavailable')}[cause]
    assert owned.loop.run_until_complete(resolve_order_failure(owned.market, order, error))
    assert identity in owned.owner.active_intents
    assert not owned.owner.allow_new_orders
    with owned.manager.get_new_session() as db:
        assert db.get(Order, identity).creation_pending
        expected_state = 'possibly_sent' if conflict == 'possibly_sent' else 'prepared'
        assert db.get(SubmissionAttempt, identity).state == expected_state


@pytest.mark.parametrize('committed', [False, True])
@pytest.mark.parametrize('rejection', ['quote', 'step_expiry'])
def test_failed_local_rejection_commit_keeps_the_reservation_and_closes_admission(native, committed, rejection, caplog):
    identity = 'uncertain-rejection'
    authorize = native.owner.authorize_rest
    commit_attempts = []

    async def authorize_after_readiness_changes(request):
        if rejection == 'step_expiry':
            with native.engine.begin() as db:
                db.execute(text("UPDATE bot_state SET mm_session=jsonb_set(mm_session, '{step_expires_at}', '1')"))
        else:
            native.owner.mm_quote_check = MagicMock(side_effect=QuoteRefreshRequired('spread_policy_quote_rejected'))
        return await authorize(request)

    def locate_rejection(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith('UPDATE submission_attempts') and parameters.get('state') == 'rejected':
            connection.info['test_fail_rejection'] = True

    def fail_commit(connection):
        if connection.info.pop('test_fail_rejection', False):
            commit_attempts.append(connection)
            if committed:
                connection.connection.driver_connection.commit()
            raise OperationalError('Synthetic lost COMMIT outcome')

    async def exercise():
        with session_order_scope(native.session.id, native.session.generation):
            await native.market._create_order(TradeType.BUY, identity, 'LIFE-USDT', Decimal('5'),
                                              OrderType.LIMIT_MAKER, Decimal('10'))

    event.listen(native.engine, 'before_cursor_execute', locate_rejection)
    event.listen(native.engine, 'commit', fail_commit)
    try:
        with patch.object(native.owner, 'authorize_rest', side_effect=authorize_after_readiness_changes):
            native.loop.run_until_complete(asyncio.wait_for(exercise(), 5))
    finally:
        event.remove(native.engine, 'before_cursor_execute', locate_rejection)
        event.remove(native.engine, 'commit', fail_commit)
    assert len(commit_attempts) == 1
    native.transport.call.assert_not_awaited()
    assert identity in native.owner.active_intents and identity in native.owner.spot_outflow.orders
    assert native.market.in_flight_orders[identity].is_pending_create
    assert not native.manager.persistence_healthy and not native.owner.allow_new_orders
    assert native.store.read()['recovery_state']['halt']
    failure, = [record for record in caplog.records if getattr(record, 'event', None) == 'unsent_intent_rejection_failed']
    assert failure.order_id == identity and failure.error_type == 'OperationalError'
    assert 'Synthetic lost COMMIT outcome' not in failure.getMessage()
    with native.manager.get_new_session() as db:
        assert db.get(Order, identity).creation_pending is not committed
        assert db.get(SubmissionAttempt, identity).state == ('rejected' if committed else 'prepared')


def test_cancel_during_local_failure_publication_waits_for_tracker(native, monkeypatch):
    identity = 'cancel-during-publication'
    publishing, release = asyncio.Event(), asyncio.Event()
    process = native.market._order_tracker._process_order_update

    async def reject(request):
        raise QuoteRefreshRequired('spread_policy_quote_rejected')

    async def pause(update, **kwargs):
        if update.client_order_id == identity and update.new_state == OrderState.FAILED:
            publishing.set()
            await release.wait()
        await process(update, **kwargs)

    async def run():
        with session_order_scope(native.session.id, native.session.generation):
            task = asyncio.create_task(native.market._create_order(
                TradeType.BUY, identity, 'LIFE-USDT', Decimal('1'), OrderType.LIMIT_MAKER, Decimal('10')))
        try:
            await asyncio.wait_for(publishing.wait(), 3)
            task.cancel()
            await asyncio.sleep(0)
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()

    monkeypatch.setattr(native.owner, 'authorize_rest', reject)
    monkeypatch.setattr(native.market._order_tracker, '_process_order_update', pause)
    failures = EventLogger()
    native.market.add_listener(MarketEvent.OrderFailure, failures)
    try:
        native.loop.run_until_complete(run())
    finally:
        native.market.remove_listener(MarketEvent.OrderFailure, failures)
    native.transport.call.assert_not_awaited()
    assert [failure.order_id for failure in failures.event_log] == [identity]
    assert_unsent_terminal(native, identity)


def test_cancel_after_dispatch_keeps_the_order_available_for_late_ack(native):
    identity = 'cancel-after-dispatch'
    dispatched = asyncio.Event()

    async def lost_reply(request):
        dispatched.set()
        await asyncio.Event().wait()

    native.transport.call.side_effect = lost_reply

    async def run():
        with session_order_scope(native.session.id, native.session.generation):
            task = asyncio.create_task(native.market._create_order(
                TradeType.SELL, identity, 'LIFE-USDT', Decimal('1'), OrderType.LIMIT_MAKER, Decimal('10')))
        try:
            await asyncio.wait_for(dispatched.wait(), 3)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()

    native.loop.run_until_complete(run())
    native.transport.call.assert_awaited_once()
    assert native.market.in_flight_orders[identity].is_pending_create
    assert identity not in native.owner.unsent_rejections
    with native.manager.get_new_session() as db:
        assert db.get(Order, identity).creation_pending
        assert db.get(SubmissionAttempt, identity).state in ('possibly_sent', 'uncertain')


@pytest.mark.parametrize('retirement', ['task_cancel', 'repeated_cancel', 'tracker_cancel', 'tracker_remove'])
@pytest.mark.parametrize('waiting_at', ['throttle', 'final_queue'])
def test_native_final_queue_resolves_proven_unsent_cancellation_and_retirement(native, retirement, waiting_at, monkeypatch):
    cancel_task = retirement in ('task_cancel', 'repeated_cancel')
    writer = native.recorder.order_writes
    acquire = writer.acquire
    queued = {name: asyncio.Event() for name in ('tracker_update', 'final_authority', 'order_failure')}

    async def observe_queue(**kwargs):
        operation = kwargs.get('operation')
        if writer.locked() and operation in queued:
            queued[operation].set()
        return await acquire(**kwargs)

    async def run():
        task, release, transport = await _start_throttled_order(native, TradeType.BUY, 'cancel-at-send')
        terminal = None
        await writer.acquire()
        try:
            monkeypatch.setattr(writer, 'acquire', observe_queue)
            if retirement == 'tracker_cancel':
                terminal = native.market._order_tracker.process_order_update(OrderUpdate(
                    trading_pair='LIFE-USDT', update_timestamp=native.market.current_timestamp,
                    new_state=OrderState.CANCELED, client_order_id='cancel-at-send'))
                await wait_for_submission_event('tracker cancellation', queued['tracker_update'], terminal, task)
            if waiting_at == 'final_queue':
                release.set()
                await wait_for_submission_event('final authority', queued['final_authority'], task)
            assert task in native.owner.submission_tasks and not native.owner.sent_intents
            transport.call.assert_not_awaited()
            if cancel_task:
                task.cancel()
                if retirement == 'repeated_cancel':
                    await wait_for_submission_event('cancellation cleanup', queued['order_failure'], task)
                    task.cancel()
            elif retirement == 'tracker_remove':
                native.market.stop_tracking_order('cancel-at-send')
        finally:
            release.set()
            writer.release()
            result, = await asyncio.gather(task, return_exceptions=True)
            if terminal is not None:
                await terminal
        if cancel_task:
            assert isinstance(result, asyncio.CancelledError)
        else:
            assert result is None
        transport.call.assert_not_awaited()
        native.transport.call.assert_not_awaited()
        assert not native.owner.submission_tasks and not native.owner.transport_tasks

    native.loop.run_until_complete(run())
    with native.manager.get_new_session() as db:
        order = db.get(Order, 'cancel-at-send')
        assert not order.creation_pending
        assert order.last_status == ('OrderCancelled' if retirement == 'tracker_cancel' else 'OrderFailure')
        row = db.get(SubmissionAttempt, 'cancel-at-send')
        assert row.payload_hash is None and row.receipt is None
        assert row.state == 'terminal'
    if cancel_task:
        assert_unsent_terminal(native, 'cancel-at-send')
    assert not native.store.read()['recovery_state'].get('halt')


def test_cancel_during_throttle_retires_intent_before_sibling_admission(native):
    identity = 'local-cancel-first'

    async def run():
        waiting, release, transport = await _start_throttled_order(native, TradeType.BUY, identity)
        with session_order_scope(native.session.id, native.session.generation):
            try:
                await native.market._order_tracker.process_order_update(OrderUpdate(
                    'LIFE-USDT', native.market.current_timestamp, OrderState.CANCELED, identity))
                await native.market._create_order(
                    TradeType.SELL, 'sibling-after-cancel', 'LIFE-USDT', Decimal('1'), OrderType.LIMIT_MAKER, Decimal('10'))
                native.transport.call.assert_awaited_once()
                assert not native.store.read()['recovery_state'].get('halt')
                assert identity not in native.owner.active_intents and identity not in native.owner.spot_outflow.orders
                with native.manager.get_new_session() as db:
                    order, attempt = db.get(Order, identity), db.get(SubmissionAttempt, identity)
                    assert not order.creation_pending and order.last_status == 'OrderCancelled'
                    assert attempt.state == 'terminal' and attempt.payload_hash is None and attempt.receipt is None
            finally:
                release.set()
                await asyncio.wait_for(waiting, 2)
        native.transport.call.assert_awaited_once()
        transport.call.assert_not_awaited()

    native.loop.run_until_complete(run())


@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('checkpoint', [True, False])
def test_prepared_rejection_bounds_reads_and_keeps_sibling_orders(owned, side, checkpoint):
    from hummingbot.core.order_submission_guard import resolve_order_failure

    sibling = intent(owned, 'keep')
    order = intent(owned, 'reject', side=side, order_type=OrderType.LIMIT_MAKER)
    if not checkpoint:
        with owned.engine.begin() as db:
            db.execute(MarketState.__table__.delete())
    with queries(owned.engine) as statements:
        assert not owned.loop.run_until_complete(resolve_order_failure(owned.market, order))
    with owned.manager.get_new_session() as db:
        assert not db.get(Order, order.client_order_id).creation_pending
        assert db.get(SubmissionAttempt, order.client_order_id).state == 'rejected'
        assert db.get(SubmissionAttempt, sibling.client_order_id).state == 'prepared'
        saved = db.query(MarketState).one_or_none()
        if checkpoint:
            assert set(saved.saved_state) == {sibling.client_order_id}
        else:
            assert saved is None
    # Lock intent, post-lock fill + checkpoint + owner proof, final owner proof.
    reads = [sql for sql in statements if sql.startswith('SELECT')]
    assert len(reads) == 3, [sql[:100] for sql in reads]
    assert 'FOR UPDATE' in reads[0]
    assert 'trade_fills' in reads[1] and 'market_states' in reads[1] and 'FOR SHARE NOWAIT' in reads[1]
    assert 'pg_locks' in reads[-1]


def test_prepared_rejection_checks_durable_fills_even_without_a_checkpoint(owned):
    order = intent(owned)
    identity = order.client_order_id
    with owned.engine.begin() as db:
        db.execute(MarketState.__table__.delete())
        db.execute(insert(TradeFill).values(
            order_id=identity, exchange_trade_id='late', timestamp=1700000000123,
            config_file_path=owned.owner.config_file_path, strategy='test', market=owned.market.display_name,
            symbol='BTC-USDT', base_asset='BTC', quote_asset='USDT', trade_type='BUY', order_type='LIMIT',
            price=order.price, amount=Decimal('.01'), trade_fee={}))

    with pytest.raises(ValueError, match='no durable transport attempt'):
        owned.loop.run_until_complete(owned.recorder.reject_prepared_order(owned.market, identity))
    with owned.manager.get_new_session() as db:
        assert db.get(Order, identity).creation_pending
        assert db.get(SubmissionAttempt, identity).state == 'prepared'
        assert db.query(TradeFill).filter_by(order_id=identity).count() == 1


@pytest.mark.parametrize('transport_marked', [False, True])
def test_prepared_rejection_preserves_local_cancel_only_without_a_send_marker(owned, transport_marked):
    order = intent(owned)
    identity = order.client_order_id
    if transport_marked:
        seed_sent_attempt(owned, identity)
    event = OrderCancelledEvent(1700000001, identity)
    owned.recorder._did_cancel_order(MarketEvent.OrderCancelled.value, owned.market, event)

    async def retire():
        async with owned.owner.order_write_scope():
            await owned.recorder.reject_prepared_order(owned.market, identity)

    if transport_marked:
        with pytest.raises(ValueError, match='no durable transport attempt or fill'):
            owned.loop.run_until_complete(retire())
    else:
        owned.loop.run_until_complete(retire())

    with owned.manager.get_new_session() as db:
        saved = db.get(Order, identity)
        attempt = db.get(SubmissionAttempt, identity)
        assert saved.last_status == 'OrderCancelled' and attempt.state == 'terminal'
        assert saved.creation_pending is transport_marked
        assert (attempt.payload_hash is not None) is transport_marked


def test_missing_tracker_with_a_durable_send_marker_still_requires_reconciliation(owned):
    intent(owned)
    seed_sent_attempt(owned, 'order-1')
    owned.market.in_flight_orders.pop('order-1')
    rest, transport = assistant()
    with pytest.raises(SubmissionBlocked, match='reconciliation'):
        owned.loop.run_until_complete(send(rest, 'order-1'))
    transport.call.assert_not_awaited()
    assert owned.store.read()['recovery_state']['halt']
    with owned.manager.get_new_session() as db:
        assert db.get(SubmissionAttempt, 'order-1').state == 'possibly_sent'


@pytest.mark.parametrize("body, reviewable", [
    ("<html>Forbidden</html>", True),
    ({"code": "", "data": []}, True),
    ({"code": "0", "data": []}, False),
    ({"data": [{"ordId": "first"}, {"ordId": "second"}]}, False),
    ({"data": {"ordId": "unexpected"}}, False),
    ({"ordId": "outside-data"}, False),
    ({"result": {"ordId": "nested"}}, False),
    ([{"ordId": "not-an-envelope"}], False),
])
def test_403_transport_receipt_never_discards_ambiguous_order_data(owned, body, reviewable):
    from hummingbot.model.recovery_uncertain import receipt_kind

    identity = 'receipt-403'
    intent(owned, identity)
    seed_sent_attempt(owned, identity)
    request = SimpleNamespace(url='https://offline.invalid' + ORDER_PATH, data=json.dumps({'clOrdId': identity}))
    response = SimpleNamespace(status=403, json=AsyncMock(return_value=body))
    owned.loop.run_until_complete(owned.owner.record_transport_receipt(request, response))
    with owned.manager.get_new_session() as db:
        attempt = db.get(SubmissionAttempt, identity)
        assert attempt.state == 'possibly_sent'
        assert (receipt_kind(identity, 'PendingSell', attempt.receipt) == 'transport') is reviewable
        assert 'Forbidden' not in str(attempt.receipt)


@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('outcome', ['disputed', 'settled', 'stopping'])
def test_wallet_change_during_marker_reports_exact_gate_and_retires_only_unsent(native, monkeypatch, side, outcome):
    from test.hummingbot.connector.test_okx_account_observations import cash, private_account_update, read_wallet

    from hummingbot.connector.okx_account_observations import pending_wallet_rechecks
    from hummingbot.core import engine_diagnostics

    tracer = engine_diagnostics.EngineDiagnostics()
    monkeypatch.setattr(engine_diagnostics, '_ACTIVE', tracer)
    owner, market = native.owner, native.market
    commit = owner._record_send_attempt
    identity = 'wallet-during-marker'
    failures = EventLogger()
    market.add_listener(MarketEvent.OrderFailure, failures)
    stamp = int(time.time() * 1000) - 500
    base = cash('LIFE', 500, stamp - 60000)
    quote = cash('USDT', 10000, stamp - 60000)
    changed = dict(quote, availBal='9998', availEq='9998', frozenBal='2')

    async def change(*args):
        await commit(*args)
        await private_account_update(market, dict(uTime=str(stamp + 300), details=[changed]))
        assert pending_wallet_rechecks(market, 'LIFE-USDT')
        if outcome == 'settled':
            with patch.object(market, '_api_request'), patch.object(market, '_api_get'):
                await read_wallet(market, stamp + 400, base, changed)

    def ready(connector, order):
        if pending_wallet_rechecks(connector, order.trading_pair):
            owner.mm_order_readiness_reason = 'entry_admission_changed'
            owner.mm_entry_denial = 'executor_stopping' if outcome == 'stopping' else 'account_balance_unavailable'
            return False
        return True

    async def exercise():
        with patch.object(market, '_api_request'), patch.object(market, '_api_get'):
            await read_wallet(market, stamp, base, quote)
        with session_order_scope(native.session.id, native.session.generation):
            await market._create_order(side, identity, 'LIFE-USDT', Decimal('1'), OrderType.LIMIT_MAKER, Decimal('10'))

    monkeypatch.setattr(owner, '_record_send_attempt', change)
    monkeypatch.setattr(owner, 'mm_order_ready_check', ready)
    native.loop.run_until_complete(exercise())
    submit, = [row for row in tracer.snapshot()['submission_recent'] if row['operation'] == 'order.submit']
    if outcome == 'settled':
        native.transport.call.assert_awaited_once()
        assert submit['dispatch_state'] == 'dispatched' and 'blocked_gate' not in submit
        return
    native.transport.call.assert_not_awaited()
    assert_unsent_terminal(native, identity)
    failure, = failures.event_log
    assert failure.error_type == ('MarketDataOrderWait' if outcome == 'disputed' else 'SessionSubmissionBlocked')
    if outcome == 'disputed':
        assert failure.error_message == 'account_balance_unavailable'
    assert submit['dispatch_state'] == 'blocked' and submit['blocked_gate'] == 'dispatch'
    assert submit['blocked_reason'] == ('executor_stopping' if outcome == 'stopping' else 'account_balance_unavailable')
    assert submit['wallet_pending'] == 1
    assert identity not in json.dumps(submit)


@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
def test_dispute_during_authority_read_must_release_writer_before_marker(native, monkeypatch, side):
    from test.hummingbot.connector.test_okx_account_observations import cash, private_account_update, read_wallet

    from hummingbot.connector.okx_account_observations import pending_wallet_rechecks

    owner, market = native.owner, native.market
    authority, commit = owner._read_send_authority, owner._record_send_attempt
    stamp = int(time.time() * 1000) - 500
    base, quote = cash('LIFE', 500, stamp), cash('USDT', 10000, stamp)
    changed = dict(quote, availBal='9998', availEq='9998', frozenBal='2')
    reads, markers = [], []
    disputed = asyncio.Event()

    async def inject(*args, **kwargs):
        row = await authority(*args, **kwargs)
        reads.append(True)
        if len(reads) == 1:
            await private_account_update(market, dict(uTime=str(stamp + 100), details=[changed]))
            assert pending_wallet_rechecks(market, 'LIFE-USDT')
            disputed.set()
        return row

    async def record(*args, **kwargs):
        markers.append(bool(pending_wallet_rechecks(market, 'LIFE-USDT')))
        return await commit(*args, **kwargs)

    async def confirm():
        await asyncio.wait_for(disputed.wait(), 2)
        # A separate writer must be able to run while the original quote waits.
        async with owner._order_recorder().order_writes.write('wallet_probe'):
            with patch.object(market, '_api_request'), patch.object(market, '_api_get'):
                await read_wallet(market, stamp + 200, base, changed)

    async def exercise():
        with patch.object(market, '_api_request'), patch.object(market, '_api_get'):
            await read_wallet(market, stamp, base, quote)
        with session_order_scope(native.session.id, native.session.generation):
            await asyncio.wait_for(asyncio.gather(confirm(), market._create_order(
                side, 'during-read', 'LIFE-USDT', Decimal('1'), OrderType.LIMIT_MAKER, Decimal('10'))), 4)

    monkeypatch.setattr(owner, '_read_send_authority', inject)
    monkeypatch.setattr(owner, '_record_send_attempt', record)
    native.loop.run_until_complete(exercise())
    assert markers == [False] and len(reads) == 2
    native.transport.call.assert_awaited_once()


@pytest.mark.parametrize('change', ['heartbeat', 'stop', 'session', 'owner', 'reservation', 'mutation', 'display'])
def test_split_publication_preserves_shared_marker_proof_only_for_heartbeat(native, monkeypatch, change):
    """Insert a real commit between a peer's shared read and marker, without a timing race."""
    owner = native.owner
    store = owner.store
    store.reporting_mode = 'split'
    session = native.session.model_dump(mode='json', exclude={'catalogue'})
    options = dict(owner_uuid=owner.owner_uuid, owner_generation=owner.generation, version=owner.version,
                   save_balances=False, revision='test')
    status = dict(phase='running', running=True, mm_session=session)
    assert store.publish(**options, status=dict(status))
    read = owner._read_send_authority
    passes = []

    async def intervene(*args, **kwargs):
        row = await read(*args, **kwargs)
        passes.append(row['control_version'])
        if len(passes) == 1:
            with native.engine.connect() as db:
                row['shared_owner_xmin'] = db.scalar(text('SELECT xmin::text FROM bot_state'))
            if change == 'heartbeat':
                assert store.publish(**options, status=dict(status))
            elif change == 'stop':
                store.control(expected_version=owner.version, desired_state='stopped')
            elif change == 'display':
                assert store.publish_display(dict(owner_uuid=owner.owner_uuid, owner_generation=owner.generation,
                                                  version=owner.version, session=session, revision='test', sequence=1,
                                                  lifecycle=dict(running=True, phase='running'),
                                                  captured_at=time.time() - .05, display={'mm_markets': []}))
            elif change == 'reservation':
                from hummingbot.core.spot_outflow import Reservation

                # A restored peer hold consumes the entire previously visible capacity.
                ledger = owner.spot_outflow.projection
                ledger.reservations['peer'] = Reservation(Decimal('100'), Decimal('10'), Decimal(0))
                assert not ledger.within_limit()
            elif change == 'mutation':
                with native.engine.begin() as db:
                    db.execute(text("UPDATE bot_state SET recovery_state = recovery_state || "
                                    """'{"pending_mutations":[{"id":"blocked"}]}'::jsonb"""))
            elif change == 'session':
                with native.engine.begin() as db:
                    db.execute(text("UPDATE bot_state SET mm_session=jsonb_set(mm_session,'{generation}','999')"))
            else:
                with native.engine.begin() as db:
                    db.execute(text('UPDATE bot_state SET owner_generation=owner_generation+1'))
        return row

    monkeypatch.setattr(owner, '_read_send_authority', intervene)

    async def submit():
        with session_order_scope(native.session.id, native.session.generation):
            await native.market._create_order(TradeType.BUY, 'report-race', 'LIFE-USDT', Decimal('1'),
                                              OrderType.LIMIT_MAKER, Decimal('10'))

    try:
        native.loop.run_until_complete(asyncio.wait_for(submit(), 5))
    except (OwnershipLost, SubmissionBlocked):
        assert change not in ('heartbeat', 'display')
    assert native.transport.call.await_count == int(change in ('heartbeat', 'display'))
    if change in ('heartbeat', 'display'):
        assert len(passes) == 1
