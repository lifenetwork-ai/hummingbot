"""A native quote burst must leave loop turns for health and revocation checks."""
import asyncio
import json
import threading
import time
from contextlib import contextmanager
from decimal import Decimal
from test.integration.postgres.test_ownership import accept_native_order, assistant, owned as owned_fixture
from test.integration.postgres.test_performance import report
from test.integration.postgres.test_spot_outflow import setup
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web
from bidict import bidict
from psycopg2 import OperationalError
from sqlalchemy import event, func

from hummingbot.cli.service import ServiceHost
from hummingbot.cli.service_processes import probe_health
from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.core import bot_ownership, engine_diagnostics
from hummingbot.core.bot_ownership import OwnershipLost
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, OrderUpdate
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee
from hummingbot.core.halt_diagnostics import halt_cause
from hummingbot.core.order_submission_guard import (
    retained_spot_buy_cost,
    session_order_scope,
    spot_create_awaiting_ack,
    spot_create_stage,
)
from hummingbot.model.exchange_credential import ExchangeCredential
from hummingbot.model.market_state import MarketState
from hummingbot.model.order import Order
from hummingbot.model.order_status import OrderStatus
from hummingbot.model.ownership_lock_observation import observe_ownership_locks
from hummingbot.model.runtime_journal import RuntimeJournal, SubmissionAttempt

owned = owned_fixture


@pytest.fixture
def native(owned, request):
    exchange = OkxExchange(okx_api_key='offline', okx_secret_key='offline', okx_passphrase='offline',
                           trading_pairs=['LIFE-USDT'])
    exchange._set_current_timestamp(time.time())
    exchange._set_trading_pair_symbol_map(bidict({'LIFE-USDT': 'LIFE-USDT'}))
    exchange._trading_rules['LIFE-USDT'] = TradingRule('LIFE-USDT', min_order_size=Decimal('.01'),
                                                       min_price_increment=Decimal('.01'),
                                                       min_base_amount_increment=Decimal('.01'))
    exchange.get_fee = MagicMock(return_value=AddedToCostTradeFee(percent=Decimal('.001')))
    recorder = MarketsRecorder(owned.manager, [exchange], 'test.yml', 'pure_market_making',
                               owned.recorder._market_data_collection_config)
    recorder.start()
    context = SimpleNamespace(**{**vars(owned), 'market': exchange, 'recorder': recorder})
    owned.owner.connectors = {'okx': exchange}
    session, _ = setup(context, max_net_outflow_quote=getattr(request, 'param', '1000'))
    rest, transport = assistant()
    rest._auth = exchange.authenticator
    transport.call.side_effect = accept_native_order
    try:
        with patch.object(exchange._web_assistants_factory, 'get_rest_assistant', AsyncMock(return_value=rest)):
            yield SimpleNamespace(**vars(context), session=session, transport=transport)
    finally:
        recorder.stop()
        owned.loop.run_until_complete(exchange._web_assistants_factory.close())


@pytest.mark.parametrize('echo,venue_id', [('different', '927'), ('requested', ''), ('requested', None)])
def test_ambiguous_native_ack_keeps_sent_intent_pending(native, echo, venue_id):
    during_transport = []

    def awaiting_ack():
        return spot_create_awaiting_ack(native.market, native.market.in_flight_orders['requested'],
                                        native.session.id, native.session.generation)

    async def reply(request):
        assert json.loads(request.data)['clOrdId'] == 'requested'
        during_transport.append(awaiting_ack())
        response = MagicMock(status=200)
        response.json = AsyncMock(return_value={'code': '0', 'data': [dict(clOrdId=echo, ordId=venue_id, sCode='0')]})
        return response

    native.transport.call.side_effect = reply

    async def submit():
        with session_order_scope(native.session.id, native.session.generation):
            await native.market._create_order(TradeType.BUY, 'requested', 'LIFE-USDT', Decimal('5'),
                                              OrderType.LIMIT_MAKER, Decimal('10'))

    native.loop.run_until_complete(submit())
    native.transport.call.assert_awaited_once()
    assert native.market.in_flight_orders['requested'].current_state is OrderState.PENDING_CREATE
    assert during_transport == [True] and not awaiting_ack()
    with native.manager.get_new_session() as db:
        order = db.get(Order, 'requested')
        assert order.creation_pending and order.exchange_order_id is None
        assert db.get(SubmissionAttempt, 'requested').state in ('possibly_sent', 'uncertain')


@pytest.mark.parametrize('stage', ['intent', 'final'])
@pytest.mark.parametrize('outcome', ['drained', 'revoked'])
def test_known_terminal_backlog_keeps_buy_out_of_writer_until_proof(native, monkeypatch, stage, outcome):
    monkeypatch.setattr(bot_ownership, 'WALLET_RECHECK_WAIT_SECONDS', 5)
    owner, market = native.owner, native.market
    guard = owner.spot_outflow
    place = market._place_order_and_process_update
    recheck = guard.terminal_recheck_for
    waiting = native.loop.create_future()
    reads = []
    read = owner._read_order_authority

    def observe_recheck(order):
        progress = recheck(order)
        if progress is not None and order.client_order_id == 'BUY' and not waiting.done():
            waiting.set_result(progress)
        return progress

    async def counted(*args, **kwargs):
        boundary = 'final' if kwargs.get('client_id') is not None else 'intent'
        if asyncio.current_task() is buy and boundary == stage:
            reads.append(bool(guard.terminal_pending))
        return await read(*args, **kwargs)

    async def prepare(order, **kwargs):
        if stage == 'final' and order.trade_type == TradeType.BUY:
            guard.mark_terminal_pending('previous')
        return await place(order=order, **kwargs)

    monkeypatch.setattr(owner, '_read_order_authority', counted)
    monkeypatch.setattr(market, '_place_order_and_process_update', prepare)
    monkeypatch.setattr(guard, 'terminal_recheck_for', observe_recheck)

    async def submit(side):
        with session_order_scope(native.session.id, native.session.generation):
            await market._create_order(side, side.name, 'LIFE-USDT', Decimal('5'), OrderType.LIMIT_MAKER, Decimal('10'))

    async def exercise():
        nonlocal buy
        if stage == 'intent':
            guard.mark_terminal_pending('previous')
        buy = asyncio.create_task(submit(TradeType.BUY))
        try:
            # At the final gate, BUY must first commit its PostgreSQL intent.
            # Synchronize on its real proof subscription, outside the writer.
            progress = await _wait_for_submission_barrier(f'{stage} BUY terminal proof', waiting, buy)
            assert not progress.is_set()
            assert 'BUY' not in owner.sent_intents
            assert guard.projection.reserved() == (Decimal('50.5') if stage == 'final' else 0)
            assert not native.recorder.order_writes.locked()
            await submit(TradeType.SELL)
            assert market.in_flight_orders['SELL'].current_state == OrderState.OPEN
            assert not buy.done()
            if outcome == 'revoked':
                owner.mm_ready_check = lambda: False
        finally:
            guard._forget_terminal_order('previous')
            if not waiting.done() and not buy.done():
                buy.cancel()
                await asyncio.gather(buy, return_exceptions=True)
            else:
                await buy

    buy = None
    native.loop.run_until_complete(exercise())
    assert reads == [False]
    assert native.transport.call.await_count == (2 if outcome == 'drained' else 1)
    assert guard.projection.reserved() == (Decimal('50.5') if outcome == 'drained' else 0)


@pytest.mark.parametrize('native', ['101'], indirect=True)
@pytest.mark.parametrize('stage', ['intent', 'final', 'dispatch'])
@pytest.mark.parametrize('outcome', ['drained', 'revoked', 'timeout'])
def test_native_buy_rechecks_terminal_backlog_only_before_send_marker(native, monkeypatch, stage, outcome):
    guard = native.owner.spot_outflow
    original = guard._check_order
    checks = []
    held = []
    key = 'waiting-buy'

    def check(connector, order, row, *, reserve=False, dispatch=False):
        current = 'dispatch' if dispatch else 'intent' if reserve else 'final'
        if current == stage and stage not in checks:
            guard.mark_terminal_pending('previous')
            held.append(guard.projection.reserved())
            if outcome != 'timeout':
                asyncio.get_running_loop().call_soon(finish)
        checks.append(current)
        return original(connector, order, row, reserve=reserve, dispatch=dispatch)

    def finish():
        if outcome == 'revoked':
            native.owner.mm_ready_check = lambda: False
        guard._forget_terminal_order('previous')

    monkeypatch.setattr(guard, '_check_order', check)

    async def submit():
        with session_order_scope(native.session.id, native.session.generation):
            await native.market._create_order(TradeType.BUY, key, 'LIFE-USDT', Decimal('5'),
                                              OrderType.LIMIT_MAKER, Decimal('10'))

    native.loop.run_until_complete(submit())
    assert held == [Decimal(0) if stage == 'intent' else Decimal('50.5')]
    if outcome == 'drained' and stage != 'dispatch':
        native.transport.call.assert_awaited_once()
        assert checks.count(stage) == 2 and checks.count('dispatch') == 1
        assert guard.projection.reserved() == Decimal('50.5')
        assert native.market.in_flight_orders[key].current_state == OrderState.OPEN
    else:
        native.transport.call.assert_not_awaited()
        assert checks.count(stage) == 1
        assert guard.projection.reserved() == 0
    assert bool(guard.terminal_pending) == (outcome == 'timeout')


@pytest.mark.parametrize('native', ['101'], indirect=True)
def test_wallet_recheck_between_native_intent_and_transport(native, monkeypatch):
    scope = native.session.id, native.session.generation
    place = native.market._place_order_and_process_update
    costs = []
    entry = SimpleNamespace(mm_session_id=scope[0], mm_generation=scope[1], controller_id='c', id='e', level_id='buy_1')

    async def before_transport(order, **kwargs):
        if order.client_order_id == 'local':
            orders = list(native.market.in_flight_orders.values())
            assert 'local' in native.owner.active_intents and 'local' not in native.owner.sent_intents
            costs.append(retained_spot_buy_cost(native.market, orders, *scope, Decimal('100'),
                                                local_entries={'local': entry}))
        return await place(order=order, **kwargs)

    monkeypatch.setattr(native.market, '_place_order_and_process_update', before_transport)
    record = native.owner._record_send_attempt

    async def during_marker(key, *args):
        result = await record(key, *args)
        if key == 'local':
            from hummingbot.core.order_submission_guard import spot_create_before_send

            order = native.market.in_flight_orders[key]
            assert not spot_create_before_send(native.market, order, entry)
            assert not spot_create_awaiting_ack(native.market, order, *scope)
            assert native.transport.call.await_count == 1
            costs.append(retained_spot_buy_cost(native.market, list(native.market.in_flight_orders.values()),
                                                *scope, Decimal('100'), local_entries={key: entry}))
        return result

    monkeypatch.setattr(native.owner, '_record_send_attempt', during_marker)

    async def submit():
        for key in ('open', 'local'):
            executor = dict(controller_id='c', id='e', level_id='buy_1') if key == 'local' else None
            with session_order_scope(*scope, level_id='buy_1' if executor else None, executor=executor):
                await native.market._create_order(TradeType.BUY, key, 'LIFE-USDT', Decimal('5'),
                                                  OrderType.LIMIT_MAKER, Decimal('10'))

    native.loop.run_until_complete(submit())
    assert costs == [Decimal('101'), Decimal('101')]
    assert not hasattr(native.market.in_flight_orders['local'], '_send_marker_task')
    assert native.owner.spot_outflow.projection.reserved() == Decimal('101')
    assert native.transport.call.await_count == 2


@pytest.mark.parametrize('native', ['101'], indirect=True)
def test_wallet_recheck_counts_native_buy_once_between_dispatch_and_ack(native):
    scope = native.session.id, native.session.generation
    during_transport = []

    async def inspect_hold(request):
        orders = list(native.market.in_flight_orders.values())
        during_transport.append(retained_spot_buy_cost(native.market, orders, *scope, Decimal(50 * len(orders))))
        return await accept_native_order(request)

    native.transport.call.side_effect = inspect_hold

    async def submit():
        for key in ('open', 'pending'):
            with session_order_scope(*scope):
                await native.market._create_order(TradeType.BUY, key, 'LIFE-USDT', Decimal('5'),
                                                  OrderType.LIMIT_MAKER, Decimal('10'))

    native.loop.run_until_complete(submit())
    assert during_transport == [None, Decimal('101')]
    assert native.owner.spot_outflow.projection.reserved() == Decimal('101')
    assert all(order.current_state == OrderState.OPEN for order in native.market.in_flight_orders.values())


def test_first_native_buy_can_wait_only_with_its_own_transport_scope(native, monkeypatch):
    scope = native.session.id, native.session.generation
    entry = SimpleNamespace(mm_session_id=scope[0], mm_generation=scope[1], controller_id='c', id='e', level_id='buy_1',
                            type='position_executor', connector_name='okx', trading_pair='LIFE-USDT', side='BUY')
    costs = []
    stages = []

    def inspect_hold():
        # Exercise the production submit task and the actual recorder reservation
        # before any peer has opened. A different level cannot borrow this hold.
        order = native.market.in_flight_orders['first']
        stages.append(spot_create_stage(native.market, order, *scope, entry=entry))
        assert order.is_pending_create and not order.exchange_order_id
        for level in ('buy_1', 'buy_2'):
            candidate = SimpleNamespace(**{**vars(entry), 'level_id': level})
            costs.append(retained_spot_buy_cost(native.market, [order], *scope, Decimal(50),
                                                local_entries={'first': candidate}))

    async def transport(request):
        inspect_hold()
        return await accept_native_order(request)

    record = native.recorder.record_order_acknowledgement

    async def acknowledge(*args, **kwargs):
        inspect_hold()
        await record(*args, **kwargs)

    native.transport.call.side_effect = transport
    monkeypatch.setattr(native.recorder, 'record_order_acknowledgement', acknowledge)

    async def submit():
        with session_order_scope(*scope, level_id=entry.level_id, executor=vars(entry)):
            await native.market._create_order(TradeType.BUY, 'first', 'LIFE-USDT', Decimal('5'),
                                              OrderType.LIMIT_MAKER, Decimal('10'))

    native.loop.run_until_complete(submit())
    assert stages == ['awaiting_ack', 'recording_ack']
    assert costs == [Decimal('50.5'), None] * 2
    native.transport.call.assert_awaited_once()
    assert native.owner.spot_outflow.projection.reserved() == Decimal('50.5')
    assert native.market.in_flight_orders['first'].current_state == OrderState.OPEN
    assert not hasattr(native.market.in_flight_orders['first'], '_create_ack_task')


def test_committed_spot_hold_keeps_original_scope_after_pending_intents_drain(native):
    scope = native.session.id, native.session.generation

    async def submit():
        for key in ('first-buy', 'second-buy'):
            with session_order_scope(*scope):
                await native.market._create_order(TradeType.BUY, key, 'LIFE-USDT', Decimal('5'),
                                                  OrderType.LIMIT_MAKER, Decimal('10'))

    native.loop.run_until_complete(submit())
    orders = list(native.market.in_flight_orders.values())
    assert len(orders) == 2 and all(order.current_state == OrderState.OPEN for order in orders)
    assert 'first-buy' not in native.owner.intent_scopes
    assert retained_spot_buy_cost(native.market, orders, *scope, Decimal('100')) == Decimal('101')
    assert retained_spot_buy_cost(native.market, orders, scope[0], scope[1] + 1, Decimal('100')) is None
    assert native.transport.call.await_count == 2


def _tracking_read(statement):
    return 'FROM market_states' in statement or 'JOIN market_states' in statement


async def _wait_for_submission_barrier(name, reached, *tasks):
    """Allow for worker startup, but fail immediately if submission exits before the hook."""
    done, _ = await asyncio.wait([reached, *tasks], timeout=10, return_when=asyncio.FIRST_COMPLETED)
    for task in tasks:
        if task in done:
            await task
            pytest.fail(f'Submission finished before the expected {name} barrier')
    assert reached in done, f'Submission did not reach the expected {name} barrier'
    return reached.result()


async def wait_for_sql_barrier(reached, *tasks):
    return await _wait_for_submission_barrier('SQL', reached, *tasks)


async def wait_for_submission_event(name, event, *tasks):
    waiter = asyncio.create_task(event.wait())
    try:
        await _wait_for_submission_barrier(name, waiter, *tasks)
    finally:
        if not waiter.done():
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)


@contextmanager
def _pause_intent_sql(native, matches, probe=None):
    """Signal the engine from the first matching SQL call without borrowing another recorder worker."""
    reached = native.loop.create_future()
    release = threading.Event()
    claimed = threading.Lock()

    def hold(connection, cursor, statement, *args):
        if matches(statement) and claimed.acquire(blocking=False):
            assert threading.current_thread() is not threading.main_thread()
            result = probe() if probe else None
            native.loop.call_soon_threadsafe(reached.set_result, result)
            assert release.wait(4), 'Engine did not release the paused intent SQL'

    async def wait(*tasks):
        return await wait_for_sql_barrier(reached, *tasks)

    event.listen(native.engine, 'before_cursor_execute', hold)
    try:
        yield wait, release
    finally:
        release.set()
        event.remove(native.engine, 'before_cursor_execute', hold)


@pytest.mark.parametrize(('after_probe', 'final_state'), [
    ('send', 'acknowledged'), ('stop', 'terminal'), ('cancel', 'terminal'),
])
@pytest.mark.parametrize('read', ['authority', 'tracking'])
@pytest.mark.usefixtures('single_sql_worker')
def test_slow_intent_read_keeps_engine_live_until_durable_admission(native, after_probe, final_state, read):
    order_id = 'slow-intent'
    original_reply = native.transport.call.side_effect

    def matches(statement):
        return 'AS pending_intents' in statement if read == 'authority' else _tracking_read(statement)

    async def venue(request):
        with native.manager.get_new_session() as db:
            assert db.get(Order, order_id).creation_pending
            assert db.get(SubmissionAttempt, order_id).state == 'possibly_sent'
        return await original_reply(request)

    async def exercise():
        host = SimpleNamespace(stop=asyncio.Event(), phase='running', observer_progress_at=None)

        async def live(request):
            return await ServiceHost.health(host, request)

        app = web.Application()
        app.router.add_get('/live', live)
        server = web.AppRunner(app)
        await server.setup()
        await web.TCPSite(server, '127.0.0.1', 0).start()
        port = server.addresses[0][1]

        def probe():
            return probe_health(port, '/live')

        with _pause_intent_sql(native, matches, probe) as (wait, release):
            with session_order_scope(native.session.id, native.session.generation):
                order = asyncio.create_task(native.market._create_order(
                    TradeType.BUY, order_id, 'LIFE-USDT', Decimal('5'), OrderType.LIMIT_MAKER, Decimal('10')))
            try:
                healthy, detail = await wait(order)
                assert healthy, detail
                native.transport.call.assert_not_awaited()
                with native.manager.get_new_session() as db:
                    assert db.get(Order, order_id) is None and db.get(SubmissionAttempt, order_id) is None
                if after_probe == 'stop':
                    native.owner.begin_shutdown()
                elif after_probe == 'cancel':
                    order.cancel()
                    await asyncio.sleep(0)
                    assert not order.done() and order in native.owner.submission_tasks
            finally:
                release.set()
                results = await asyncio.gather(order, return_exceptions=True)
                await server.cleanup()
        if after_probe == 'cancel':
            assert isinstance(results[0], asyncio.CancelledError)
        else:
            assert results == [None]

    with patch.object(native.transport.call, 'side_effect', venue):
        native.loop.run_until_complete(exercise())
    sent = after_probe == 'send'
    assert native.transport.call.await_count == int(sent)
    with native.manager.get_new_session() as db:
        order = db.get(Order, order_id)
        attempt = db.get(SubmissionAttempt, order_id)
        if read == 'authority' and not sent:
            assert order is None and attempt is None
        else:
            assert not order.creation_pending and attempt.state == final_state
    assert not native.owner.submission_tasks and not native.store.read()['recovery_state'].get('halt')


def test_cancel_during_intent_fence_does_not_retry_a_confirmed_rollback(native):
    def matches(statement):
        return 'FOR SHARE NOWAIT' in statement

    async def exercise():
        with native.engine.connect() as blocker:
            blocker.exec_driver_sql('SELECT bot_id FROM bot_state FOR UPDATE')
            with session_order_scope(native.session.id, native.session.generation):
                order = asyncio.create_task(native.market._create_order(
                    TradeType.BUY, 'busy-cancel', 'LIFE-USDT', Decimal('5'), OrderType.LIMIT_MAKER, Decimal('10')))
            try:
                await wait(order)
                order.cancel()
                await asyncio.sleep(0)
                assert not order.done()
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(order, 2)
            finally:
                release.set()
                blocker.rollback()
                if not order.done():
                    order.cancel()
                    await asyncio.gather(order, return_exceptions=True)

    with _pause_intent_sql(native, matches) as (wait, release):
        native.loop.run_until_complete(exercise())
    native.transport.call.assert_not_awaited()
    with native.manager.get_new_session() as db:
        assert db.query(Order).count() == db.query(SubmissionAttempt).count() == 0
    assert not native.owner.active_intents and not native.owner.submission_tasks
    assert native.owner.spot_outflow.status()['reserved_quote'] == 0
    assert native.manager.persistence_healthy and not native.store.read()['recovery_state'].get('halt')


@pytest.mark.parametrize('stage', ['checkpoint', 'insert'])
def test_slow_intent_rolls_back_if_original_owner_lock_disappears(native, stage):
    order = InFlightOrder('lost-lock', 'LIFE-USDT', OrderType.LIMIT_MAKER, TradeType.BUY,
                          Decimal('5'), time.time(), Decimal('10'))
    native.market._order_tracker.start_tracking_order(order)

    def matches(statement):
        return _tracking_read(statement) if stage == 'checkpoint' else statement.startswith('INSERT INTO orders')

    async def exercise():
        with session_order_scope(native.session.id, native.session.generation):
            admitting = asyncio.create_task(native.owner.admit_order(native.market, order))
        try:
            await wait(admitting)
            native.owner.connection.exec_driver_sql('SELECT pg_advisory_unlock_all()')
            native.owner.connection.commit()
        finally:
            release.set()
        with pytest.raises(OwnershipLost):
            await admitting

    with _pause_intent_sql(native, matches) as (wait, release):
        native.loop.run_until_complete(exercise())
    assert native.owner.lost and not native.manager.persistence_healthy
    native.transport.call.assert_not_awaited()
    with native.manager.get_new_session() as db:
        assert db.query(Order).count() == db.query(SubmissionAttempt).count() == 0


def test_native_eight_quote_burst_allows_health_callback_between_admissions(native, monkeypatch):
    monkeypatch.setattr(bot_ownership, 'MAX_INTENT_BATCH', 1)
    admitted, probe_counts = [], []
    original = native.recorder.persist_order_intent

    async def record(*args):
        result = await original(*args)
        admitted.append(args[1].client_order_id)
        if len(admitted) == 1:
            asyncio.get_running_loop().call_soon(lambda: probe_counts.append(len(admitted)))
        return result

    async def burst():
        with session_order_scope(native.session.id, native.session.generation):
            tasks = [
                asyncio.create_task(native.market._create_order(
                    TradeType.BUY, 'burst-' + str(i), 'LIFE-USDT', Decimal('5'), OrderType.LIMIT_MAKER, Decimal('10')))
                for i in range(8)]
        await asyncio.gather(*tasks)
        await asyncio.sleep(0)
        assert not native.owner.submission_tasks

    with patch.object(native.recorder, 'persist_order_intent', side_effect=record):
        native.loop.run_until_complete(burst())
    assert len(admitted) == native.transport.call.await_count == 8
    assert probe_counts == [1], f'Health callback waited behind {probe_counts} synchronous admissions'
    with native.manager.get_new_session() as db:
        assert db.query(Order).count() == db.query(SubmissionAttempt).count() == 8
        assert not db.query(Order).filter(Order.creation_pending.is_(True)).count()
        assert {x.state for x in db.query(SubmissionAttempt)} == {'acknowledged'}
    assert not native.store.read()['recovery_state'].get('halt')


@pytest.mark.parametrize('size', [1, 4])
def test_worker_intent_coalesces_metadata_reads_under_both_owner_fences(native, size):
    authority_reads, worker_fences, worker_reads = [], [], []
    metadata_writes = []
    binding = dict(connector='okx', environment='demo', account_id='test-account', version=7)
    with native.engine.begin() as connection:
        connection.execute(ExchangeCredential.__table__.insert().values(
            **binding, bot_id=native.store.bot_id, exchange='okx', state='active',
            envelope={'test': True}, changed_by='test', changed_at=func.clock_timestamp()))

    def observe_fence(connection, cursor, statement, parameters, context, executemany):
        if threading.current_thread() is threading.main_thread():
            return
        if 'AS pending_intents' in statement:
            authority_reads.append(statement)
        elif 'FOR SHARE NOWAIT' in statement or 'SELECT 1 FROM pg_locks' in statement:
            worker_fences.append(statement)
        elif statement.startswith('SELECT'):
            worker_reads.append(statement)
        elif 'INSERT INTO submission_attempts' in statement:
            metadata_writes.append(statement)

    async def admit():
        orders = [InFlightOrder(f'intent-round-trips-{i}', 'LIFE-USDT', OrderType.LIMIT_MAKER, TradeType.BUY,
                                Decimal('5'), time.time(), Decimal('10')) for i in range(size)]
        for order in orders:
            native.market._order_tracker.start_tracking_order(order)
        with session_order_scope(native.session.id, native.session.generation):
            await asyncio.gather(*(native.owner.admit_order(native.market, order) for order in orders))

    event.listen(native.engine, 'before_cursor_execute', observe_fence)
    try:
        native.loop.run_until_complete(admit())
    finally:
        event.remove(native.engine, 'before_cursor_execute', observe_fence)

    authority, = authority_reads
    assert 'SELECT 1 FROM pg_locks' in authority
    assert len(worker_fences) == 2, worker_fences
    first, last = worker_fences
    assert 'FOR SHARE NOWAIT' in first and 'SELECT 1 FROM pg_locks' in first
    assert 'existing_intent' in first and 'FROM orders' in first
    assert 'SELECT 1 FROM pg_locks' in last and 'FOR SHARE' not in last
    read, = worker_reads
    assert all(table in read for table in ('exchange_credentials', 'market_states', 'orders'))
    assert 'exchange_credentials.envelope' not in read
    assert 'market_states.saved_state' not in read
    write, = metadata_writes
    assert 'INSERT INTO order_statuses' in write and 'INSERT INTO runtime_journal' in write
    with native.manager.get_new_session() as db:
        assert all(order.creation_pending for order in db.query(Order))
        attempts = db.query(SubmissionAttempt).all()
        assert len(attempts) == size and all(attempt.state == 'prepared' for attempt in attempts)
        assert all(attempt.context['bindings'] == [binding] for attempt in attempts)
        events = db.query(RuntimeJournal).filter_by(kind='intent', applied=True).all()
        assert {row.event_key for row in events} == {'intent:' + attempt.order_id for attempt in attempts}
        assert set(db.query(MarketState).one().saved_state) == {attempt.order_id for attempt in attempts}
    native.transport.call.assert_not_awaited()


def test_native_intent_and_ack_flush_each_snapshot_with_its_order(native):
    flushed, intent_transactions, observation_transactions = [], [], []
    queued = InFlightOrder('queued-sibling', 'LIFE-USDT', OrderType.LIMIT_MAKER, TradeType.BUY,
                           Decimal('5'), time.time(), Decimal('10'))
    native.market._order_tracker.start_tracking_order(queued)

    def observe_flush(session, *_):
        if session.info.get('worker_order_owner') is native.owner:
            rows = {type(row).__name__ for row in set(session.new) | set(session.dirty)}
            flushed.append((rows, session.connection().get_transaction()))

    def observe_metadata(connection, cursor, statement, *_):
        if 'INSERT INTO submission_attempts' in statement and 'INSERT INTO order_statuses' in statement:
            assert 'INSERT INTO runtime_journal' in statement
            intent_transactions.append(connection.get_transaction())
        if 'UPDATE submission_attempts' in statement and 'INSERT INTO order_statuses' in statement:
            observation_transactions.append(connection.get_transaction())

    async def send():
        with session_order_scope(native.session.id, native.session.generation):
            await native.market._create_order(TradeType.BUY, 'combined-snapshot', 'LIFE-USDT',
                                              Decimal('5'), OrderType.LIMIT_MAKER, Decimal('10'))

    event.listen(native.manager._session_cls, 'before_flush', observe_flush)
    event.listen(native.engine, 'after_cursor_execute', observe_metadata)
    try:
        native.loop.run_until_complete(send())
    finally:
        event.remove(native.manager._session_cls, 'before_flush', observe_flush)
        event.remove(native.engine, 'after_cursor_execute', observe_metadata)

    assert len(flushed) == 2, flushed
    (intent_rows, intent_transaction), (ack_rows, ack_transaction) = flushed
    assert {'Order', 'MarketState'} <= intent_rows
    assert intent_transaction is not None and intent_transactions == [intent_transaction]
    assert {'Order', 'MarketState'} <= ack_rows
    assert ack_transaction is not None and observation_transactions == [ack_transaction]
    native.transport.call.assert_awaited_once()
    with native.manager.get_new_session() as db:
        order = db.get(Order, 'combined-snapshot')
        assert order.exchange_order_id == 'venue-combined-snapshot' and not order.creation_pending
        assert db.get(SubmissionAttempt, order.id).state == 'acknowledged'
        assert db.query(MarketState).one().saved_state == {order.id: native.market.tracking_states[order.id]}
        assert db.get(Order, queued.client_order_id) is None


@pytest.mark.parametrize('size', [8, 20])
def test_native_burst_commits_bounded_intent_batches_before_sending(native, size):
    batches, authority_reads, accept_ms = [], [], []
    covered = set()
    started = None
    reply = native.transport.call.side_effect

    def observe_authority(connection, cursor, statement, params, *args):
        if 'public.bot_state' in statement and 'creation_pending IS true' in statement:
            if 'send_order_id' in params:
                covered.add(params['send_order_id'])
                covered.update(params.get('peer_ids', ()))
            assert connection is not native.owner.connection
            assert threading.current_thread() is not threading.main_thread()
            authority_reads.append('AS prepared_send_context' not in statement)
            time.sleep(.008)  # Measure with the extra owner round trips visible.

    def inspect_flush(session, *_):
        orders = {row.id for row in session.new if isinstance(row, Order) and row.creation_pending}
        if orders:
            batches.append(orders)
            assert sum(isinstance(row, MarketState) for row in set(session.new) | set(session.dirty)) == 1

    async def venue(request):
        accept_ms.append((time.perf_counter() - started) * 1000)
        order_id = json.loads(request.data)['clOrdId']
        with native.manager.get_new_session() as db:
            attempt = db.get(SubmissionAttempt, order_id)
            assert attempt.state == 'possibly_sent' and attempt.context['executor']['id'] == order_id
            batch, = [batch for batch in batches if order_id in batch]
            assert {identity for identity in batch if db.get(Order, identity) is not None} == batch
            journal = db.query(RuntimeJournal).filter(RuntimeJournal.order_id.in_(batch), RuntimeJournal.kind == 'intent')
            assert {row.order_id: row.payload['executor_id'] for row in journal} == {key: key for key in batch}
        return await reply(request)

    async def burst():
        nonlocal started
        tasks = []
        started = time.perf_counter()
        for index in range(size):
            identity = f'batch-{index}'
            with session_order_scope(native.session.id, native.session.generation, executor={'id': identity}):
                tasks.append(asyncio.create_task(native.market._create_order(
                    TradeType.BUY if index % 2 == 0 else TradeType.SELL,
                    identity, 'LIFE-USDT', Decimal('4'), OrderType.LIMIT_MAKER, Decimal('10'))))
        await asyncio.gather(*tasks)

    event.listen(native.manager._session_cls, 'before_flush', inspect_flush)
    event.listen(native.engine, 'after_cursor_execute', observe_authority)
    try:
        with patch.object(native.transport.call, 'side_effect', venue):
            native.loop.run_until_complete(burst())
    finally:
        event.remove(native.manager._session_cls, 'before_flush', inspect_flush)
        event.remove(native.engine, 'after_cursor_execute', observe_authority)
    report(f'native_burst_owner_reads_{size}', dict(reads=len(authority_reads), accept_ms=accept_ms))
    assert batches == [{f'batch-{i}' for i in range(start, min(start + 10, size))} for start in range(0, size, 10)]
    assert native.transport.call.await_count == size
    assert covered == {f'batch-{i}' for i in range(size)}
    assert len(batches) < len(authority_reads) <= len(batches) + size
    assert sum(authority_reads) == len(batches)


def test_batch_updates_each_connector_snapshot_with_its_own_intents(native):
    swap = MagicMock()
    swap.name, swap.display_name = 'okx_perpetual', 'okx_perpetual'
    swap.account_uid, swap.trading_environment = native.market.account_uid, native.market.trading_environment
    swap.okx_environment = native.market.okx_environment
    swap.authenticator = SimpleNamespace(api_key='offline-perpetual')
    native.recorder._markets.append(swap)
    native.owner.connectors[swap.name] = swap
    spot_order, swap_order = [
        InFlightOrder(identity, 'LIFE-USDT', OrderType.LIMIT_MAKER, TradeType.SELL,
                      Decimal('5'), time.time(), Decimal('10'))
        for identity in ('batched-spot', 'batched-perp')
    ]
    native.market._order_tracker.start_tracking_order(spot_order)
    swap.in_flight_orders = {swap_order.client_order_id: swap_order}
    swap.tracking_states = {swap_order.client_order_id: swap_order.to_json()}

    async def admit():
        with session_order_scope(native.session.id, native.session.generation):
            await asyncio.gather(native.owner.admit_order(native.market, spot_order),
                                 native.owner.admit_order(swap, swap_order))

    native.loop.run_until_complete(admit())
    with native.manager.get_new_session() as db:
        assert {row.market: set(row.saved_state) for row in db.query(MarketState)} == {
            'okx': {'batched-spot'}, 'okx_perpetual': {'batched-perp'}}
        assert {row.order_id: row.state for row in db.query(SubmissionAttempt)} == {
            'batched-spot': 'prepared', 'batched-perp': 'prepared'}
    native.transport.call.assert_not_awaited()


def test_cancelled_batch_leader_before_write_releases_peers_to_retry(native):
    prepare = native.owner._prepare_order_intent

    def cancel_leader(connector, order, **kwargs):
        result = prepare(connector, order, **kwargs)
        if order.client_order_id == 'cancel-leader-0':
            asyncio.current_task().cancel()
        return result

    async def burst():
        with session_order_scope(native.session.id, native.session.generation):
            outcomes = await asyncio.gather(*(native.market._create_order(
                TradeType.BUY, f'cancel-leader-{i}', 'LIFE-USDT', Decimal('5'), OrderType.LIMIT_MAKER, Decimal('10'))
                for i in range(4)), return_exceptions=True)
        assert isinstance(outcomes[0], asyncio.CancelledError)
        assert outcomes[1:] == [None, None, None]
        assert not native.owner.submission_tasks and not native.owner.submission_admission.locked()

    with patch.object(native.owner, '_prepare_order_intent', side_effect=cancel_leader):
        native.loop.run_until_complete(burst())
    with native.manager.get_new_session() as db:
        assert {row.order_id: row.state for row in db.query(SubmissionAttempt)} == {
            f'cancel-leader-{index}': 'acknowledged' for index in range(1, 4)}
    assert native.transport.call.await_count == 3
    assert not native.store.read()['recovery_state'].get('halt')


@pytest.mark.parametrize('interrupt', ['cancel-peer', 'lose-ownership'])
def test_intent_batch_drains_after_cancellation_or_ownership_loss(native, interrupt):
    async def burst():
        with session_order_scope(native.session.id, native.session.generation):
            tasks = [asyncio.create_task(native.market._create_order(
                TradeType.BUY, f'interrupted-{i}', 'LIFE-USDT', Decimal('5'), OrderType.LIMIT_MAKER, Decimal('10')))
                for i in range(4)]
        try:
            await wait(*tasks)
            native.transport.call.assert_not_awaited()
            if interrupt == 'cancel-peer':
                tasks[1].cancel()
                await asyncio.sleep(0)
                assert not tasks[1].done() and tasks[1] in native.owner.submission_tasks
            else:
                native.owner.connection.exec_driver_sql('SELECT pg_advisory_unlock_all()')
                native.owner.connection.commit()
        finally:
            release.set()
            outcomes = await asyncio.gather(*tasks, return_exceptions=True)
        if interrupt == 'cancel-peer':
            assert isinstance(outcomes[1], asyncio.CancelledError)
        assert not native.owner.submission_tasks and not native.owner.submission_admission.locked()

    with _pause_intent_sql(native, _tracking_read) as (wait, release):
        native.loop.run_until_complete(burst())
    with native.manager.get_new_session() as db:
        if interrupt == 'cancel-peer':
            sent = {json.loads(call.args[0].data)['clOrdId'] for call in native.transport.call.await_args_list}
            assert sent == {'interrupted-0', 'interrupted-2', 'interrupted-3'}
            assert 'interrupted-1' not in native.market.in_flight_orders
            assert db.get(SubmissionAttempt, 'interrupted-1').state == 'terminal'
            assert native.manager.persistence_healthy
        else:
            native.transport.call.assert_not_awaited()
            assert db.query(Order).count() == db.query(SubmissionAttempt).count() == 0
            assert native.owner.lost and not native.manager.persistence_healthy


@pytest.mark.parametrize('native', ['120'], indirect=True)
def test_intent_batch_reserves_spot_budget_in_order(native):
    async def burst():
        with session_order_scope(native.session.id, native.session.generation):
            await asyncio.gather(*(native.market._create_order(
                TradeType.BUY, f'limited-{i}', 'LIFE-USDT', Decimal('5'), OrderType.LIMIT_MAKER, Decimal('10'))
                for i in range(4)))

    native.loop.run_until_complete(burst())
    assert [json.loads(call.args[0].data)['clOrdId'] for call in native.transport.call.await_args_list] == [
        'limited-0', 'limited-1']
    with native.manager.get_new_session() as db:
        assert {row.order_id for row in db.query(SubmissionAttempt)} == {'limited-0', 'limited-1'}
    assert native.owner.spot_outflow.status()['reserved_quote'] == Decimal('101')


@pytest.mark.parametrize('committed', [False, True], ids=['rolled-back', 'commit-reply-lost'])
def test_intent_batch_commit_failure_keeps_every_order_behind_send_gate(native, monkeypatch, committed):
    batch_size = 10
    failure_drivers = []
    driver_class = type(native.owner.connection.connection.driver_connection)
    commit = driver_class.commit

    def inspect_flush(session, *_):
        orders = [r for r in session.new if isinstance(r, Order) and r.creation_pending]
        if len(orders) == batch_size:
            failure_drivers.append(session.connection().connection.driver_connection)

    def disconnect(driver):
        if driver in failure_drivers:
            failure_drivers.remove(driver)
            if committed:
                commit(driver)
            driver.close()
            raise OperationalError('test lost intent batch COMMIT response')
        return commit(driver)

    async def burst():
        with session_order_scope(native.session.id, native.session.generation):
            await asyncio.gather(*(native.market._create_order(
                TradeType.BUY, f'bad-commit-{i}', 'LIFE-USDT', Decimal('5'), OrderType.LIMIT_MAKER, Decimal('10'))
                for i in range(batch_size)))

    monkeypatch.setattr(driver_class, 'commit', disconnect)
    event.listen(native.manager._session_cls, 'before_flush', inspect_flush)
    try:
        native.loop.run_until_complete(burst())
    finally:
        event.remove(native.manager._session_cls, 'before_flush', inspect_flush)
    native.transport.call.assert_not_awaited()
    cause = halt_cause(native.store.read()['recovery_state'])
    assert cause['reason_code'] == 'order_outcome_unknown'
    assert cause['runtime_reason_code'] == 'intent_batch_write_unconfirmed'
    assert not native.owner.allow_new_orders and not native.manager.persistence_healthy
    assert not native.owner.submission_tasks
    with native.manager.get_new_session() as db:
        assert db.query(Order).count() == batch_size * committed
        assert db.query(SubmissionAttempt).count() == batch_size * committed
        assert db.query(RuntimeJournal).filter_by(kind='intent').count() == batch_size * committed
        assert db.query(OrderStatus).filter_by(status='PendingBuy').count() == batch_size * committed
        assert all(row.state == 'prepared' and row.payload_hash is None for row in db.query(SubmissionAttempt))


def test_intent_journal_conflict_rolls_back_orders_and_checkpoint_before_transport(native):
    with native.engine.begin() as db:
        db.execute(RuntimeJournal.__table__.insert().values(
            event_key='intent:collision', kind='intent', order_id='collision', applied=True, payload={'executor_id': 'old'}))

    async def burst():
        with session_order_scope(native.session.id, native.session.generation):
            await asyncio.gather(*(native.market._create_order(
                TradeType.SELL, identity, 'LIFE-USDT', Decimal('1'), OrderType.LIMIT_MAKER, Decimal('10'))
                for identity in ('peer', 'collision')))

    native.loop.run_until_complete(burst())
    native.transport.call.assert_not_awaited()
    assert not native.manager.persistence_healthy and not native.owner.allow_new_orders
    with native.manager.get_new_session() as db:
        assert db.query(Order).count() == db.query(SubmissionAttempt).count() == 0
        assert db.query(OrderStatus).count() == db.query(MarketState).count() == 0
        assert db.query(RuntimeJournal).one().payload == {'executor_id': 'old'}


def test_stop_between_native_admissions_prevents_the_rest_of_the_burst(native):
    original = native.recorder.persist_order_intents
    admitted = []

    async def record(intents):
        result = await original(intents)
        admitted.extend(intent.order.client_order_id for intent in intents)
        asyncio.get_running_loop().call_soon(native.owner.begin_shutdown)
        return result

    async def burst():
        with session_order_scope(native.session.id, native.session.generation):
            tasks = [
                asyncio.create_task(native.market._create_order(
                    TradeType.BUY, 'stopped-' + str(i), 'LIFE-USDT', Decimal('5'), OrderType.LIMIT_MAKER, Decimal('10')))
                for i in range(12)]
        await asyncio.gather(*tasks)
        await asyncio.sleep(0)
        assert not native.owner.submission_tasks

    with patch.object(native.recorder, 'persist_order_intents', side_effect=record):
        native.loop.run_until_complete(burst())
    # Stop now runs before the first order's final send fence too. Its prepared
    # intent must be rejected durably instead of crossing the transport gate.
    assert admitted == [f'stopped-{i}' for i in range(10)]
    native.transport.call.assert_not_awaited()
    with native.manager.get_new_session() as db:
        assert db.query(Order).count() == db.query(SubmissionAttempt).count() == 10
        assert not db.query(Order).filter(Order.creation_pending.is_(True)).count()
        assert {row.state for row in db.query(SubmissionAttempt)} == {'terminal'}
    assert not native.store.read()['recovery_state'].get('halt')


def test_native_burst_paired_callback_wait_with_real_postgres(native, monkeypatch):
    from test.integration.postgres.test_performance import queries, report

    from hummingbot.core import order_submission_guard as gates
    monkeypatch.setattr(bot_ownership, 'MAX_INTENT_BATCH', 1)
    original_record, persist_intent = native.recorder.record_order_intent, native.recorder.persist_order_intent
    current = gates.before_order

    async def predecessor(connector, order):
        gates.active_guard().before_order(connector, order)

    # The same bounded synthetic round-trip cost is present in both schedules.
    def delayed_roundtrip(*args):
        time.sleep(.002)

    async def run(legacy):
        admitted, receipt = [], {}
        started = time.perf_counter()

        def observe_admission(order):
            admitted.append(order.client_order_id)
            if len(admitted) == 1:
                queued_at = time.perf_counter()

                def probe():
                    receipt.update(admissions_before_probe=len(admitted),
                                   callback_wait_ms=(time.perf_counter() - queued_at) * 1000)

                asyncio.get_running_loop().call_soon(probe)

        def record(market, order):
            original_record(market, order)
            observe_admission(order)

        async def persist(market, order):
            result = await persist_intent(market, order)
            observe_admission(order)
            return result

        with patch.object(native.recorder, 'record_order_intent', side_effect=record), \
                patch.object(native.recorder, 'persist_order_intent', side_effect=persist), \
                patch.object(gates, 'before_order', predecessor if legacy else current), \
                queries(native.engine) as statements:
            with session_order_scope(native.session.id, native.session.generation):
                tasks = [asyncio.create_task(native.market._create_order(
                    TradeType.BUY, f'paired-{legacy}-{i}', 'LIFE-USDT', Decimal('5'),
                    OrderType.LIMIT_MAKER, Decimal('10'))) for i in range(8)]
            await asyncio.gather(*tasks)
            await asyncio.sleep(0)
        receipt['burst_completion_ms'] = (time.perf_counter() - started) * 1000
        receipt['sql_statements'] = len(statements)
        assert len(admitted) == 8
        return receipt

    event.listen(native.engine, 'after_cursor_execute', delayed_roundtrip)
    try:
        before = native.loop.run_until_complete(run(True))
        after = native.loop.run_until_complete(run(False))
    finally:
        event.remove(native.engine, 'after_cursor_execute', delayed_roundtrip)
    assert before['admissions_before_probe'] == 8 and after['admissions_before_probe'] == 1
    assert native.transport.call.await_count == 16
    with native.manager.get_new_session() as db:
        assert db.query(Order).count() == db.query(SubmissionAttempt).count() == 16
        assert not db.query(Order).filter(Order.creation_pending.is_(True)).count()
        assert all(row.amount == Decimal('5') and row.price == Decimal('10') for row in db.query(Order))
    report('submission_admission_callback_wait', dict(before=before, after=after, injected_sql_delay_seconds=.002,
                                                      scope='Native connector and real PostgreSQL; not Cloud HTTP latency'))


@pytest.mark.parametrize('retirement', ['canceled', 'removed'])
def test_native_order_retired_while_queued_cannot_leave_an_intent_or_halt(native, retirement):
    async def run():
        await native.owner.submission_admission.acquire()
        with session_order_scope(native.session.id, native.session.generation):
            task = asyncio.create_task(native.market._create_order(
                TradeType.BUY, 'retired', 'LIFE-USDT', Decimal('5'), OrderType.LIMIT_MAKER, Decimal('10')))
        await asyncio.sleep(0)
        assert task in native.owner.submission_tasks
        if retirement == 'canceled':
            native.market._order_tracker.process_order_update(OrderUpdate(
                trading_pair='LIFE-USDT', update_timestamp=time.time(), new_state=OrderState.CANCELED,
                client_order_id='retired'))
        else:
            native.market.stop_tracking_order('retired')
        native.owner.submission_admission.release()
        await task
        await asyncio.sleep(0)
        assert not native.owner.submission_tasks

    native.loop.run_until_complete(run())
    native.transport.call.assert_not_awaited()
    with native.manager.get_new_session() as db:
        assert db.query(Order).count() == db.query(SubmissionAttempt).count() == 0
    assert not native.store.read()['recovery_state'].get('halt')


@pytest.mark.parametrize('legacy', [True, False], ids=['predecessor', 'candidate'])
def test_fresh_burst_callback_and_completion_work(native, legacy, monkeypatch):
    """Equal empty ledgers avoid growing the candidate's workload after a replay."""
    from test.integration.postgres.test_performance import queries, report

    from hummingbot.core import order_submission_guard as gates
    monkeypatch.setattr(bot_ownership, 'MAX_INTENT_BATCH', 1)
    current, original_record = gates.before_order, native.recorder.record_order_intent
    persist_intent = native.recorder.persist_order_intent
    admitted, timing = [], {}

    async def predecessor(connector, order):
        gates.active_guard().before_order(connector, order)

    def observe_admission(order):
        admitted.append(order.client_order_id)
        if len(admitted) == 1:
            queued_at = time.perf_counter()

            def observe():
                timing.update(admissions_before_callback=len(admitted),
                              callback_wait_ms=(time.perf_counter() - queued_at) * 1000)

            asyncio.get_running_loop().call_soon(observe)

    def record(market, order):
        original_record(market, order)
        observe_admission(order)

    async def persist(market, order):
        result = await persist_intent(market, order)
        observe_admission(order)
        return result

    def delay(*args):
        time.sleep(.002)

    async def run():
        with session_order_scope(native.session.id, native.session.generation):
            tasks = [asyncio.create_task(native.market._create_order(
                TradeType.BUY, 'fresh-' + str(i), 'LIFE-USDT', Decimal('5'),
                OrderType.LIMIT_MAKER, Decimal('10'))) for i in range(8)]
        await asyncio.gather(*tasks)
        await asyncio.sleep(0)

    event.listen(native.engine, 'after_cursor_execute', delay)
    try:
        with patch.object(native.recorder, 'record_order_intent', side_effect=record), \
                patch.object(native.recorder, 'persist_order_intent', side_effect=persist), \
                patch.object(gates, 'before_order', predecessor if legacy else current), queries(native.engine) as statements:
            started = time.perf_counter()
            native.loop.run_until_complete(run())
            timing.update(burst_completion_ms=(time.perf_counter() - started) * 1000, sql_statements=len(statements))
    finally:
        event.remove(native.engine, 'after_cursor_execute', delay)
    assert timing['admissions_before_callback'] == (8 if legacy else 1)
    assert len(admitted) == native.transport.call.await_count == 8
    with native.manager.get_new_session() as db:
        assert db.query(Order).count() == db.query(SubmissionAttempt).count() == 8
        assert not db.query(Order).filter(Order.creation_pending.is_(True)).count()
    report('fresh_burst_predecessor' if legacy else 'fresh_burst_candidate', timing)


def test_first_ownership_conflict_retries_after_a_short_shared_cooldown(native, caplog):
    from hummingbot.logger.service_logging import ServiceFormatter

    observe_ownership_locks(native.engine)
    schedule = []
    release_busy = native.owner._release_busy_intent
    deferred = asyncio.Event()

    def record_retry(order):
        now = time.monotonic()
        with patch.object(bot_ownership, 'time', SimpleNamespace(monotonic=lambda: now)):
            release_busy(order)
        schedule.append(native.owner._intent_admission_retry_at - now)
        deferred.set()

    async def run():
        with native.engine.begin() as blocker:
            blocker.exec_driver_sql('SELECT bot_id FROM bot_state FOR UPDATE',
                                    execution_options={'ownership_row_writer': 'test_writer'}).all()
            with session_order_scope(native.session.id, native.session.generation):
                order = asyncio.create_task(native.market._create_order(
                    TradeType.BUY, 'brief-owner-conflict', 'LIFE-USDT', Decimal('5'),
                    OrderType.LIMIT_MAKER, Decimal('10')))
            await asyncio.wait_for(deferred.wait(), 2)
            native.transport.call.assert_not_awaited()
            assert native.manager.persistence_healthy
            assert not native.owner.active_intents and not native.owner.sent_intents
        await asyncio.wait_for(order, 2)

    with patch.object(native.owner, '_release_busy_intent', side_effect=record_retry):
        native.loop.run_until_complete(run())

    delay, = schedule
    assert 0 < delay <= .05, f'First retry was deferred for {delay:.3f}s'
    warning, = [record for record in caplog.records if getattr(record, 'event', None) == 'intent_admission_waiting']
    evidence = json.loads(ServiceFormatter('json', {}).format(warning))
    assert evidence['ownership_writer_overlap'] == 'test_writer'
    assert evidence['ownership_writer_observed_us'] > 0
    assert evidence['ownership_check_finished_at_ns'] >= evidence['ownership_check_started_at_ns']
    native.transport.call.assert_awaited_once()
    with native.manager.get_new_session() as db:
        assert db.query(SubmissionAttempt).one().state == 'acknowledged'
    assert not native.store.read()['recovery_state'].get('halt')


@pytest.mark.parametrize('after_wait', ['send', 'stop', 'retire', 'reprice'])
def test_native_intent_contention_waits_on_same_identity_and_rechecks_authority(native, after_wait, monkeypatch):
    from hummingbot.core.order_submission_guard import QuoteRefreshRequired

    diagnostics = engine_diagnostics.EngineDiagnostics()
    monkeypatch.setattr(engine_diagnostics, '_ACTIVE', diagnostics)

    async def run():
        blocker = native.engine.connect()
        tx = blocker.begin()
        blocker.exec_driver_sql('SELECT bot_id FROM bot_state FOR UPDATE').all()
        task = None
        try:
            with session_order_scope(native.session.id, native.session.generation):
                task = asyncio.create_task(native.market._create_order(
                    TradeType.BUY, 'busy-native', 'LIFE-USDT', Decimal('5'), OrderType.LIMIT_MAKER, Decimal('10')))
            async with asyncio.timeout(3):
                while sum(phase['operation'] == 'order.intent' and phase['error']
                          for phase in diagnostics.snapshot()['submission_recent']) < 2:
                    await asyncio.sleep(.01)
            assert not task.done(), 'A proven unsent conflict must wait instead of triggering executor retries'
            assert task in native.owner.submission_tasks and not native.owner.submission_admission.locked()
            native.transport.call.assert_not_awaited()
            assert native.manager.persistence_healthy
            assert not native.owner.active_intents and not native.owner.sent_intents
            assert native.owner.spot_outflow.status()['reserved_quote'] == 0
            assert 'busy-native' in native.market.in_flight_orders
            with native.manager.get_new_session() as db:
                assert db.query(Order).count() == db.query(SubmissionAttempt).count() == 0
            if after_wait == 'stop':
                native.owner.begin_shutdown()
            elif after_wait == 'retire':
                native.market.stop_tracking_order('busy-native')
            elif after_wait == 'reprice':
                native.owner.mm_quote_check = MagicMock(side_effect=QuoteRefreshRequired('price changed while waiting'))
            tx.commit()
            await asyncio.wait_for(task, 2)
            await asyncio.sleep(.02)
        finally:
            if tx.is_active:
                tx.rollback()
            blocker.close()
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        assert not native.owner.submission_tasks and not native.owner.submission_admission.locked()

    native.loop.run_until_complete(run())
    sends = int(after_wait == 'send')
    phases = diagnostics.snapshot()['submission_recent']
    admission, = [phase for phase in phases if phase['operation'] == 'order.admission']
    intents = [phase for phase in phases if phase['operation'] == 'order.intent']
    expected_backoff_ms = sum(bot_ownership.INTENT_ADMISSION_RETRY_DELAYS[:2]) * 1000
    assert admission['ownership_backoff_ms'] >= expected_backoff_ms - 10
    assert admission['admission_slot_wait_ms'] >= 0
    assert admission['recorder_lock_wait_ms'] >= 0
    assert len(intents) == 2 + sends
    assert all(0 <= phase['ownership_row_check_ms'] <= phase['duration_ms'] for phase in intents)
    assert all(phase['order'] == admission['order'] for phase in intents)
    assert native.transport.call.await_count == sends
    with native.manager.get_new_session() as db:
        assert db.query(Order).count() == db.query(SubmissionAttempt).count() == sends
        if sends:
            assert db.query(Order).one().id == 'busy-native'
            assert db.query(SubmissionAttempt).one().state == 'acknowledged'
            assert native.owner._intent_admission_retry_index == 0
    assert native.manager.persistence_healthy and not native.store.read()['recovery_state'].get('halt')


@pytest.mark.parametrize(('hold_seconds', 'required_cooldowns'), [(.065, 1), (1.35, 2)], ids=['short-lock', 'sustained-lock'])
@pytest.mark.parametrize('fixed', [True, False], ids=['fixed', 'adaptive'])
def test_eight_native_waiters_share_cooldown_without_failures_or_duplicate_sends(
        native, hold_seconds, required_cooldowns, fixed, monkeypatch):
    from test.integration.postgres.test_performance import report

    from hummingbot.core.event.event_forwarder import EventForwarder
    from hummingbot.core.event.event_logger import EventLogger
    from hummingbot.core.event.events import MarketEvent

    if fixed:
        monkeypatch.setattr(bot_ownership, 'INTENT_ADMISSION_RETRY_DELAYS', (.5,), raising=False)
    diagnostics = engine_diagnostics.EngineDiagnostics()
    monkeypatch.setattr(engine_diagnostics, '_ACTIVE', diagnostics)
    failures, attempts, accepted = EventLogger(), [], {}
    first_attempt = asyncio.Event()
    cooldown_released = asyncio.Event()
    released_deadlines = set()
    admission = native.owner.submission_admission
    release_admission = admission.release
    buy_created = EventForwarder(lambda update: accepted.setdefault(update.order_id, time.monotonic()))
    native.market.add_listener(MarketEvent.OrderFailure, failures)
    native.market.add_listener(MarketEvent.BuyOrderCreated, buy_created)
    blocked = [False]

    def fence(connection, cursor, statement, *args):
        if blocked[0] and 'FOR SHARE' in statement and 'NOWAIT' in statement:
            attempts.append((time.monotonic(), native.owner._intent_admission_retry_at))
            if len(attempts) == 1:
                native.loop.call_soon_threadsafe(first_attempt.set)

    def release_slot():
        release_admission()
        deadline = native.owner._intent_admission_retry_at
        if blocked[0] and deadline and not admission.locked():
            released_deadlines.add(deadline)
            if len(released_deadlines) >= required_cooldowns:
                cooldown_released.set()

    monkeypatch.setattr(admission, 'release', release_slot)

    async def run():
        with session_order_scope(native.session.id, native.session.generation):
            await native.market._create_order(
                TradeType.SELL, 'resting-sell', 'LIFE-USDT', Decimal('5'), OrderType.LIMIT_MAKER, Decimal('10.1'))
        assert native.market.in_flight_orders['resting-sell'].current_state is OrderState.OPEN
        tasks = []
        with native.engine.begin() as blocker:
            blocker.exec_driver_sql('SELECT bot_id FROM bot_state FOR UPDATE').all()
            blocked[0] = True
            started = time.monotonic()
            with session_order_scope(native.session.id, native.session.generation):
                tasks = [
                    asyncio.create_task(native.market._create_order(
                        TradeType.BUY, f'waiting-{i}', 'LIFE-USDT', Decimal('5'), OrderType.LIMIT_MAKER, Decimal('10')))
                    for i in range(8)
                ]
            try:
                await asyncio.wait_for(first_attempt.wait(), 2)
                await asyncio.sleep(hold_seconds)
                # A retry may hold the slot when the hold timer wakes. Check
                # completed cooldown transitions while the real row is locked.
                await asyncio.wait_for(cooldown_released.wait(), 5)
                blocked_attempts = tuple(attempts)
                assert all(not t.done() for t in tasks)
                assert native.transport.call.await_count == 1 and not accepted and not failures.event_log
                deadlines = [deadline for _, deadline in blocked_attempts]
                assert len(set(deadlines)) == len(deadlines), 'Waiters must share one attempt per cooldown'
                assert all(attempted >= deadline for attempted, deadline in blocked_attempts)
            except BaseException:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
        blocked[0] = False
        try:
            await asyncio.wait_for(asyncio.gather(*tasks), 5)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        assert native.market.in_flight_orders['resting-sell'].current_state is OrderState.OPEN
        return started, len(blocked_attempts)

    event.listen(native.engine, 'before_cursor_execute', fence)
    try:
        started, blocked_attempt_count = native.loop.run_until_complete(run())
    finally:
        event.remove(native.engine, 'before_cursor_execute', fence)
        native.market.remove_listener(MarketEvent.OrderFailure, failures)
        native.market.remove_listener(MarketEvent.BuyOrderCreated, buy_created)
    assert not failures.event_log and native.transport.call.await_count == 9
    order_ids = {f'waiting-{i}' for i in range(8)}
    assert set(accepted) == order_ids
    with native.manager.get_new_session() as db:
        assert {x.id for x in db.query(Order)} == order_ids | {'resting-sell'}
        assert db.query(SubmissionAttempt).count() == 9
        assert {x.state for x in db.query(SubmissionAttempt)} == {'acknowledged'}
    assert native.manager.persistence_healthy and not native.store.read()['recovery_state'].get('halt')
    admissions = [row for row in diagnostics.snapshot()['submission_recent']
                  if row['operation'] == 'order.admission' and row['at_ns'] >= int(started * 1e9)]
    assert len(admissions) == len(order_ids)
    # With eight orders the nearest-rank p95 is the largest observation.
    report(f'admission_backoff_{hold_seconds}_{"fixed" if fixed else "adaptive"}', dict(
        samples=len(admissions), blocked_attempts=blocked_attempt_count,
        admission_p95_ms=max(row['duration_ms'] for row in admissions),
        buy_quote_gap_ms=(min(accepted.values()) - started) * 1000,
        scope='Real PostgreSQL, native connector, simulated venue acknowledgement'))


@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('gate', ['intent', 'final', 'dispatch'])
@pytest.mark.parametrize('outcome', ['covered', 'revoked', 'timeout'])
def test_native_entry_fill_recheck_before_send_only(native, monkeypatch, side, gate, outcome):
    from hummingbot.core.entry_fill_guard import (
        EntryFillEvidence,
        entry_fill_recheck,
        entry_fill_wait,
        retain_entry_fill,
    )

    owner, exchange = native.owner, native.market
    authority = owner._check_mm_authority
    key, pair = 'waiting-fill', 'LIFE-USDT'
    checks, writer_held = [], []
    evidence = EntryFillEvidence(1001, 1, 45)

    def publish():
        writer_held.append(native.recorder.order_writes.locked())
        exchange.account_balance_observations = {
            asset: dict(observed_at=1002, cash_balance=Decimal('100')) for asset in ('LIFE', 'USDT')}
        exchange.balance_observation_times = {asset: (1002000, 1002000) for asset in ('LIFE', 'USDT')}
        if outcome == 'revoked':
            owner.mm_order_ready_check = lambda *_: False
        assert not entry_fill_wait(exchange, 'okx', pair, side, 1002, 5, owner.connectors)

    def check(*args, **kwargs):
        stage = kwargs.get('gate')
        if stage == gate and stage not in checks:
            retain_entry_fill(exchange, pair, side, evidence)
            signal = entry_fill_recheck(exchange, 'okx', pair, side)
            wait = signal.wait

            async def wait_for_account():
                # Publish only once the submitter actually starts waiting.
                if outcome != 'timeout':
                    asyncio.get_running_loop().call_soon(publish)
                await wait()

            monkeypatch.setattr(signal, 'wait', wait_for_account)
        checks.append(stage)
        return authority(*args, **kwargs)

    def ready(connector, order):
        if entry_fill_wait(connector, 'okx', pair, side, 1002, 5, owner.connectors):
            owner.mm_order_readiness_reason = 'entry_admission_changed'
            owner.mm_entry_denial = 'entry_fill_pending'
            return False
        return True

    monkeypatch.setattr(owner, '_check_mm_authority', check)
    owner.mm_order_ready_check = ready

    async def submit():
        with session_order_scope(native.session.id, native.session.generation):
            await exchange._create_order(side, key, pair, Decimal('5'), OrderType.LIMIT_MAKER, Decimal('10'))

    native.loop.run_until_complete(submit())
    if outcome == 'covered' and gate != 'dispatch':
        native.transport.call.assert_awaited_once()
        assert exchange.in_flight_orders[key].current_state == OrderState.OPEN
        assert owner.spot_outflow.projection.reserved() == (Decimal('50.5') if side == TradeType.BUY else 0)
    else:
        native.transport.call.assert_not_awaited()
        assert owner.spot_outflow.projection.reserved() == 0
    if outcome != 'timeout' and gate != 'dispatch':
        assert checks.count(gate) == 2
        assert writer_held == [False]
    else:
        assert checks.count(gate) == 1
