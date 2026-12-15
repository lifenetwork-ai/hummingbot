"""Crash boundaries use the real recorder, PostgreSQL fences and V2 accounting."""
import asyncio
import json
import threading
import time
from contextlib import ExitStack, asynccontextmanager, contextmanager, nullcontext
from decimal import Decimal
from test.integration.postgres.test_ownership import owned as owned_fixture
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from aiohttp import ClientPayloadError
from sqlalchemy import event, select, text
from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeout

from hummingbot.core.data_type.common import TradeType
from hummingbot.model.executors import Executors
from hummingbot.model.position import Position
from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator
from hummingbot.strategy_v2.executors.position_executor.data_types import PositionExecutorConfig
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import CloseType
from hummingbot.strategy_v2.models.executors_info import ExecutorInfo

owned = owned_fixture


@pytest.mark.parametrize('blocker', [
    None, 'manual_halt', 'reason', 'pending_mutation',
    'drawdown', 'financial_mismatch', 'binding_mismatch', 'missing_checkpoint',
])
def test_successor_rechecks_shutdown_fence_after_runtime_was_drained(owned, blocker):
    from hummingbot.core.bot_ownership import BotOwnership
    from hummingbot.model.order import Order
    from hummingbot.model.runtime_journal import RuntimeCheckpoint

    # Profile-switch cleanup can finish during host teardown after its first
    # deadline. It clears runtime_active while retaining the prior HALT fence.
    with owned.engine.begin() as connection:
        connection.execute(text("UPDATE bot_state SET config_type='mm-session'"))
    assert owned.recorder.ensure_runtime_checkpoint()
    recovery = dict(owned.store.read()['recovery_state'], runtime_active=False,
                    halt=True, halt_kind='shutdown_pending')
    if blocker == 'manual_halt':
        recovery['halt_kind'] = 'manual'
    if blocker == 'reason':
        recovery['reason'] = 'operator_review_required'
    if blocker == 'pending_mutation':
        recovery['pending_mutations'] = True
    if blocker == 'drawdown':
        recovery['strategy_checkpoints'] = {'test.yml': {'_is_stop_triggered': True}}
    with owned.engine.begin() as connection:
        connection.execute(text("UPDATE bot_state SET recovery_state=CAST(:value AS jsonb)"),
                           {'value': json.dumps(recovery)})
    with owned.manager.get_new_session() as db, db.begin():
        checkpoint = db.get(RuntimeCheckpoint, 'test.yml')
        if blocker == 'missing_checkpoint':
            db.delete(checkpoint)
        elif blocker in ('financial_mismatch', 'binding_mismatch'):
            setattr(checkpoint, 'financial_hash' if blocker == 'financial_mismatch' else 'bindings_hash', 'unverified')
    previous_generation = owned.owner.generation
    owned.owner.release()
    successor = BotOwnership(owned.engine, owned.store.bot_id)
    try:
        assert successor.try_acquire()
        state = owned.store.read()
        assert state['owner_generation'] == previous_generation + 1
        assert state['control_version'] == 1 and state['desired_state'] == 'running'
        assert bool(state['recovery_state'].get('halt')) is (blocker is not None)
        if blocker is None:
            assert 'halt_kind' not in state['recovery_state']
            assert state['recovery_state']['automatic_recovery']['phase'] == 'bootstrapping_recovery'
        else:
            assert state['recovery_state']['halt_kind'] == recovery['halt_kind']
        # Acquisition only opens the normal reconciliation path, never the
        # submission gate or an independent order/financial writer.
        assert not successor.allow_new_orders
        with owned.manager.get_new_session() as db:
            assert db.query(Order).count() == 0
            assert db.query(Position).count() == 0
    finally:
        successor.release()


def test_attempt_is_durable_before_transport_and_contains_no_auth_headers(owned):
    from test.integration.postgres.test_ownership import assistant, intent, send

    from hummingbot.model.runtime_journal import SubmissionAttempt, digest
    order = intent(owned)
    rest, transport = assistant()

    async def receipt(request):
        with owned.engine.connect() as connection:
            attempt = connection.execute(select(SubmissionAttempt)).mappings().one()
        assert attempt['state'] == 'possibly_sent'
        assert attempt['payload_hash'] == digest(__import__('json').loads(request.data))
        assert attempt['deadline_ms'] == int(request.headers['expTime'])
        assert attempt['context']['order']['client_order_id'] == order.client_order_id
        assert 'headers' not in attempt['context']
        return transport.call.return_value

    transport.call.side_effect = receipt
    owned.loop.run_until_complete(send(rest))


@pytest.fixture
def managed_native(owned, expiry_code=None, *, perpetual=False, side=TradeType.BUY, connection_reset=False,
                   expect_cancelled=False):
    from test.integration.postgres.test_ownership import assistant

    from bidict import bidict

    from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative
    from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
    from hummingbot.connector.markets_recorder import MarketsRecorder
    from hummingbot.connector.trading_rule import TradingRule
    from hummingbot.core.data_type.common import OrderType, PositionAction, PositionMode
    from hummingbot.core.order_submission_guard import session_order_scope
    session = dict(id='mm-auto', generation=0, status='running', started_at=time.time() - 1,
                   expires_at=time.time() + 120, step_expires_at=time.time() + 120)
    with owned.engine.begin() as connection:
        connection.execute(text("UPDATE bot_state SET config_type='mm-session', mm_session=CAST(:value AS jsonb)"),
                           {'value': json.dumps(session)})
    owned.owner.mm_ready_check = lambda: True
    if perpetual:
        exchange = OkxPerpetualDerivative(okx_perpetual_api_key='offline', okx_perpetual_secret_key='offline',
                                          okx_perpetual_passphrase='offline', trading_pairs=['BTC-USDT'])
        exchange._contract_sizes['BTC-USDT'] = Decimal('.01')
        exchange._perpetual_trading.set_position_mode(PositionMode.HEDGE)
    else:
        exchange = OkxExchange(okx_api_key='offline', okx_secret_key='offline', okx_passphrase='offline',
                               trading_pairs=['BTC-USDT'])
    symbol = 'BTC-USDT-SWAP' if perpetual else 'BTC-USDT'
    exchange._set_current_timestamp(1700000000)
    exchange._set_trading_pair_symbol_map(bidict({symbol: 'BTC-USDT'}))
    exchange._trading_rules['BTC-USDT'] = TradingRule('BTC-USDT', min_order_size=Decimal('.00001'),
                                                      min_price_increment=Decimal('.1'),
                                                      min_base_amount_increment=Decimal('.00001'))
    recorder = MarketsRecorder(owned.manager, [exchange], 'test.yml', 'pure_market_making',
                               owned.recorder._market_data_collection_config)
    recorder.start()
    owned.owner.connectors = {exchange.name: exchange}
    assert recorder.ensure_runtime_checkpoint()
    config = executor_info('auto', side=side.name).config.model_copy(
        update={'mm_session_id': 'mm-auto', 'mm_generation': 0, 'connector_name': exchange.name})
    rest, transport = assistant()
    response = transport.call.return_value
    rest._auth = exchange.authenticator
    response.status = 200 if expiry_code else 429
    body = ({'code': '1', 'data': [dict(clOrdId='auto-order', ordId='', sCode=expiry_code, sMsg='expired')]}
            if expiry_code else {'code': '50013', 'data': []})
    response.text = AsyncMock(return_value=json.dumps(body))
    response.json = AsyncMock(return_value=body)
    if connection_reset:
        owned.owner.scoped_recovery_enabled = True
        owned.owner.automatic_recovery.status['cold_recovery_supported'] = True
        transport.call.side_effect = ConnectionResetError('Connection reset before the order response')

    async def create():
        extra = {'position_action': PositionAction.OPEN} if perpetual else {}
        with session_order_scope('mm-auto', 0, executor=config.model_dump(mode='json')):
            await exchange._create_order(side, 'auto-order', 'BTC-USDT', Decimal('.1'),
                                         OrderType.LIMIT_MAKER, Decimal('100'), **extra)
        await asyncio.sleep(0)

    with patch.object(exchange._web_assistants_factory, 'get_rest_assistant', AsyncMock(return_value=rest)):
        with pytest.raises(asyncio.CancelledError) if expect_cancelled else nullcontext():
            owned.loop.run_until_complete(create())
        yield owned, exchange, recorder, transport
    recorder.stop()
    owned.loop.run_until_complete(exchange._web_assistants_factory.close())


@pytest.mark.parametrize('perpetual', [False, True], ids=['spot', 'swap'])
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('cause', ['expiry', 'cancel', 'runtime'])
@pytest.mark.usefixtures('concurrent_sql_workers')
def test_retires_unsent_intent_with_one_free_connection(owned, monkeypatch, perpetual, side, cause, run_test_worker):
    from hummingbot.core.order_submission_guard import SessionSubmissionBlocked, SubmissionBlocked
    from hummingbot.model.order import Order
    from hummingbot.model.runtime_journal import SubmissionAttempt

    owner = owned.owner
    authorize = owner.authorize_rest
    read = owner._execute_owner_read
    entered, release = threading.Event(), threading.Event()
    blocked = False
    reader = None

    def hold_owner_read(*args):
        entered.set()
        assert release.wait(10)
        return read(*args)

    async def block_before_send(request):
        nonlocal reader, blocked
        if cause == 'expiry':
            with owned.engine.begin() as db:
                db.execute(text("UPDATE bot_state SET mm_session=jsonb_set(mm_session, '{step_expires_at}', '1')"))
        elif cause == 'runtime':
            monkeypatch.setattr(owner, 'runtime_ready_check', lambda: False)
        monkeypatch.setattr(owner, '_execute_owner_read', hold_owner_read)
        reader = asyncio.create_task(owner._read_owner_async(identity_only=True))
        assert await run_test_worker(entered.wait, 3)
        pool = owned.engine.pool
        for _ in range(pool.size() - pool.checkedout() - 1):
            stack.enter_context(owned.engine.connect())
        assert pool.size() - pool.checkedout() == 1
        if cause == 'cancel':
            blocked = True
            asyncio.current_task().cancel()
            await asyncio.sleep(0)
        try:
            return await authorize(request)
        except SubmissionBlocked as error:
            blocked = type(error) is (SessionSubmissionBlocked if cause == 'expiry' else SubmissionBlocked)
            raise

    monkeypatch.setattr(owner, 'authorize_rest', block_before_send)
    with ExitStack() as stack:
        try:
            fixture = contextmanager(managed_native.__wrapped__)(owned, perpetual=perpetual, side=side,
                                                                 expect_cancelled=cause == 'cancel')
            _, exchange, _, transport = stack.enter_context(fixture)
        finally:
            release.set()
            if reader is not None:
                owned.loop.run_until_complete(reader)
        transport.call.assert_not_awaited()
    assert blocked
    assert 'auto-order' not in exchange.in_flight_orders
    assert exchange._order_tracker.fetch_cached_order('auto-order').is_failure
    assert owned.manager.persistence_healthy
    assert owner.allow_new_orders and 'auto-order' not in owner.active_intents
    assert not owned.store.read()['recovery_state'].get('halt')
    with owned.manager.get_new_session() as db:
        order = db.get(Order, 'auto-order')
        attempt = db.get(SubmissionAttempt, 'auto-order')
        assert order.last_status == 'OrderFailure' and not order.creation_pending
        assert attempt.state == 'terminal'
        assert attempt.payload_hash is None and attempt.deadline_ms is None and attempt.receipt is None


@pytest.mark.parametrize('guard', [None, 'credential_operation', 'manual_halt'])
def test_verified_stopped_handover_releases_only_prior_runtime_fence(owned, monkeypatch, guard):
    from test.integration.postgres.test_recovery_uncertain import seed_uncertain

    from hummingbot.core.bot_ownership import BotOwnership
    from hummingbot.core.recovery import recovery_blockers
    from hummingbot.model.order import Order
    from hummingbot.model.recovery_store import RecoveryStore
    from hummingbot.model.runtime_journal import SubmissionAttempt

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store = RecoveryStore(owned.store)
    identity = seed_uncertain(store, sell_last=True)
    fence = dict(runtime_active=True, shutdown_incomplete=True, halt=True, halt_kind='shutdown_pending')
    if guard == 'credential_operation':
        fence['credential_operation'] = {'action': 'credentials_set'}
    elif guard == 'manual_halt':
        fence.update(halt_kind='manual', reason='operator_review_required')
    owned.owner._mutate_recovery(lambda state: state.update(fence))
    with owned.engine.begin() as db:
        db.execute(text("UPDATE bot_state SET desired_state='stopped', acknowledged_version=control_version"))
    before = owned.store.read()
    owned.owner.release()
    successor = BotOwnership(owned.engine, owned.store.bot_id)
    try:
        assert successor.try_acquire()
        stopped = owned.store.read()
        assert stopped['owner_generation'] == before['owner_generation'] + 1
        assert stopped['control_version'] == stopped['acknowledged_version'] == before['control_version']
        if guard:
            assert stopped['recovery_state']['shutdown_incomplete'] and stopped['recovery_state']['runtime_active']
            assert recovery_blockers(stopped, uncertain_order=True)
        else:
            assert not recovery_blockers(stopped, uncertain_order=True)
            assert store.operation_snapshot({'uncertain_order_id': identity})['uncertain_order']['side'] == 'SELL'
        assert not successor.allow_new_orders
        with owned.manager.get_new_session() as db:
            assert db.get(Order, identity).creation_pending
            assert db.get(SubmissionAttempt, identity).state == 'uncertain'
    finally:
        successor.release()


@pytest.mark.parametrize('stale', [False, True], ids=['matching-fill', 'reused-client-id'])
def test_delayed_submission_ack_preserves_only_the_matching_fill(managed_native, monkeypatch, stale):
    from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
    from hummingbot.model.market_state import MarketState
    from hummingbot.model.order import Order
    from hummingbot.model.trade_fill import TradeFill

    context, exchange, _, _ = managed_native
    order = exchange.in_flight_orders['auto-order']
    order._local_submission_in_progress = True
    updates = []
    submit = exchange._order_tracker.process_order_update
    created = int(order.creation_timestamp * 1000)
    execution = created - 120000 if stale else created + 2000
    native = dict(instId='BTC-USDT', side='buy', clOrdId=order.client_order_id, ordId='111' if stale else '222',
                  tdMode='cash', ordType='post_only', state='partially_filled', sz='.1', px='100', accFillSz='.02',
                  cTime=str(execution - 1000), uTime=str(execution))
    fill = dict(native, tradeId='777', fillSz='.02', fillPx='100', fillFee='0', fillFeeCcy='USDT',
                fillTime=str(execution))

    def capture(update):
        task = submit(update)
        updates.append(task)
        return task

    async def stream():
        yield dict(arg={'channel': 'orders'}, data=[fill])

    async def delayed_ack(**kwargs):
        await exchange._user_stream_event_listener()
        assert not exchange._poll_notifier.is_set()
        assert order.exchange_order_id is None and not order.order_fills
        await exchange._update_orders_with_error_handler([order], exchange._handle_update_error_for_active_order)
        await asyncio.gather(*updates)
        assert order.exchange_order_id == (None if stale else '222')
        return '222', (created + 1000) / 1000

    monkeypatch.setattr(exchange._order_tracker, 'process_order_update', capture)
    monkeypatch.setattr(exchange, '_iter_user_event_queue', stream)
    monkeypatch.setattr(exchange, '_place_order', delayed_ack)
    monkeypatch.setattr(exchange, '_request_order_update', AsyncMock(return_value=dict(code='0', data=[native])))
    proof = dict(fill, fee='0', feeCcy='USDT', ts=str(execution))
    fill_page = dict(code='0', data=[] if stale else [proof])
    monkeypatch.setattr(exchange, '_request_order_fills', AsyncMock(return_value=fill_page))
    exchange._poll_notifier.clear()
    context.loop.run_until_complete(exchange._place_order_and_process_update(order))
    assert exchange._poll_notifier.is_set()
    context.loop.run_until_complete(exchange._update_orders_fills([order]))
    with context.manager.get_new_session() as db:
        fills = db.query(TradeFill).filter_by(order_id=order.client_order_id).all()
        checkpoint = db.query(MarketState).filter_by(market='okx').one().saved_state
        restored = InFlightOrder.from_json(checkpoint[order.client_order_id])
        saved = db.get(Order, order.client_order_id)
        assert order.exchange_order_id == restored.exchange_order_id == saved.exchange_order_id == '222'
        assert order.current_state is restored.current_state is (OrderState.OPEN if stale else OrderState.PARTIALLY_FILLED)
        expected_amount = Decimal(0 if stale else '.02')
        assert order.executed_amount_base == restored.executed_amount_base == expected_amount
        assert [row.amount for row in fills] == ([] if stale else [expected_amount])


@pytest.mark.parametrize('state', ['OPEN', 'PARTIALLY_FILLED', 'FILLED', 'CANCELED'])
def test_verified_unknown_send_recovers_automatically_without_a_second_post(managed_native, state):
    from hummingbot.core.automatic_recovery import AutomaticOrderRecovery
    from hummingbot.model.order import Order
    from hummingbot.model.trade_fill import TradeFill
    context, exchange, recorder, transport = managed_native
    recovery = context.owner.automatic_recovery
    assert isinstance(recovery, AutomaticOrderRecovery)
    assert not context.store.read()['recovery_state'].get('halt')
    assert recovery.active and not context.owner.allow_new_orders
    cold_recovery_supported = recovery.status['cold_recovery_supported']
    amount = Decimal('.04') if state == 'PARTIALLY_FILLED' else Decimal('.1') if state == 'FILLED' else Decimal(0)
    status = dict(clOrdId='auto-order', ordId='venue-auto', instId='BTC-USDT', side='buy',
                  ordType='post_only', px='100', sz='.1', accFillSz=str(amount), uTime='1700000001000',
                  state={'OPEN': 'live', 'PARTIALLY_FILLED': 'partially_filled', 'FILLED': 'filled', 'CANCELED': 'canceled'}[state])
    trades = []
    if state in ('PARTIALLY_FILLED', 'FILLED'):
        trades = [dict(tradeId='fill-auto', ordId='venue-auto', instId='BTC-USDT', side='buy',
                       fillSz=str(amount), fillPx='100', fee='-.01', feeCcy='USDT', ts='1700000001000')]
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    with patch.object(exchange, '_request_order_update', AsyncMock(return_value={'code': '0', 'data': [status]})), \
            patch.object(exchange, '_request_order_fills', AsyncMock(return_value={'code': '0', 'data': trades})):
        context.loop.run_until_complete(recovery.step(core, force=True))
    assert not recovery.active and context.owner.allow_new_orders
    saved_recovery = context.store.read()['recovery_state']
    assert not saved_recovery.get('halt')
    assert saved_recovery['automatic_recovery'] == recovery.status
    assert recovery.status['phase'] == 'idle' and recovery.status['cold_recovery_supported'] is cold_recovery_supported
    assert all(recovery.status.get(key) is None for key in ('order_id', 'started_at', 'next_retry_at', 'last_progress_at'))
    assert recovery.resume_scope is None
    with context.manager.get_new_session() as db:
        saved = db.get(Order, 'auto-order')
        assert not saved.creation_pending and saved.exchange_order_id == 'venue-auto'
        assert db.query(TradeFill).count() == len(trades)
        from hummingbot.model.admin_access import AdminAuditEvent
        assert db.query(AdminAuditEvent).filter_by(action='automatic_recovery_resumed').count() == 1
    assert transport.call.await_count == 1


@pytest.mark.parametrize('interrupt', [False, True])
def test_recovery_commits_complete_fill_proof_as_one_transaction(managed_native, interrupt):
    from hummingbot.core.event.event_logger import EventLogger
    from hummingbot.core.event.events import MarketEvent
    from hummingbot.model.trade_fill import TradeFill

    context, exchange, recorder, _ = managed_native
    recovery = context.owner.automatic_recovery
    order = exchange.in_flight_orders['auto-order']
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    venue = dict(clOrdId='auto-order', ordId='venue-auto', instId='BTC-USDT', side='buy', ordType='post_only',
                 px='100', sz='.1', accFillSz='.09', uTime='1700000001004', state='partially_filled')
    fills = [dict(tradeId=f'fill-{index}', ordId='venue-auto', instId='BTC-USDT', side='buy', fillSz='.03',
                  fillPx='100', fee='-.01', feeCcy='USDT', ts=str(1700000001000 + index)) for index in range(3)]
    commits, fill_transactions = [], set()
    stage = recorder._stage_fill
    published = EventLogger()
    exchange.add_listener(MarketEvent.OrderFilled, published)

    def stage_fill(session, event_tag, market, evt, *args, **kwargs):
        if interrupt and evt.exchange_trade_id == 'fill-1':
            raise OSError('injected second fill failure')
        return stage(session, event_tag, market, evt, *args, **kwargs)

    def before_sql(connection, cursor, statement, parameters, execution_context, executemany):
        if statement.startswith('INSERT INTO trade_fills'):
            fill_transactions.add(connection)

    def commit(connection):
        if connection in fill_transactions:
            fill_transactions.remove(connection)
            commits.append(recorder.order_writes.locked())

    event.listen(context.engine, 'before_cursor_execute', before_sql)
    event.listen(context.engine, 'commit', commit)
    try:
        with (
            patch.object(exchange, '_request_order_update', AsyncMock(return_value={'code': '0', 'data': [venue]})),
            patch.object(exchange, '_request_order_fills', AsyncMock(return_value={'code': '0', 'data': fills})),
            patch.object(recorder, '_stage_fill', side_effect=stage_fill),
            pytest.raises(OSError, match='second fill failure') if interrupt else nullcontext(),
        ):
            context.loop.run_until_complete(recovery._merge(core, exchange, recovery._attempt('auto-order'), order))
            if not interrupt:
                context.loop.run_until_complete(recovery._merge(core, exchange, recovery._attempt('auto-order'), order))
    finally:
        event.remove(context.engine, 'before_cursor_execute', before_sql)
        event.remove(context.engine, 'commit', commit)
        exchange.remove_listener(MarketEvent.OrderFilled, published)
    assert commits == ([] if interrupt else [True])
    assert [fill.exchange_trade_id for fill in published.event_log] == ([] if interrupt else ['fill-0', 'fill-1', 'fill-2'])
    with context.manager.get_new_session() as db:
        assert db.query(TradeFill).filter_by(order_id='auto-order').count() == (0 if interrupt else 3)
    assert order.executed_amount_base == Decimal('0' if interrupt else '.09')


@pytest.mark.parametrize('venue', ['spot', 'swap'])
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('history', ['matched', 'absent'])
def test_lost_ack_uses_terminal_history_for_managed_orders_without_scoped_admission(owned, venue, side, history):
    from hummingbot.core.data_type.in_flight_order import OrderState
    from hummingbot.model.order import Order
    from hummingbot.model.runtime_journal import SubmissionAttempt
    from hummingbot.model.trade_fill import TradeFill

    perpetual = venue == 'swap'
    fixture = managed_native.__wrapped__(owned, perpetual=perpetual, side=side)
    context, exchange, recorder, transport = next(fixture)
    try:
        order = exchange.in_flight_orders['auto-order']
        stamp = str(int(order.creation_timestamp * 1000) + 1000)
        size = '10' if perpetual else '.1'
        pos_side = ('long' if side == TradeType.BUY else 'short') if perpetual else 'net'
        instrument = 'BTC-USDT-SWAP' if perpetual else 'BTC-USDT'
        terminal = dict(clOrdId=order.client_order_id, ordId='123', instId=instrument, side=side.name.lower(),
                        ordType='post_only', tdMode='cross' if perpetual else 'cash', posSide=pos_side,
                        px='100', sz=size, accFillSz=size, cTime=stamp, uTime=stamp, state='filled')
        fill = dict(tradeId='late-fill', ordId='123', instId=instrument, side=side.name.lower(), posSide=pos_side,
                    fillSz=size, fillPx='100', fee='-.01', feeCcy='USDT', ts=stamp)
        matched = history == 'matched'

        async def get(*, path_url, params, is_auth_required, **kwargs):
            assert is_auth_required and params['instId'] == instrument
            if path_url == '/api/v5/trade/order':
                return {'code': '51603', 'data': []}
            assert params['instType'] == ('SWAP' if perpetual else 'SPOT')
            if path_url in ('/api/v5/trade/orders-history', '/api/v5/trade/orders-history-archive'):
                assert params['ordType'] == 'post_only' and int(params['begin']) <= int(stamp) <= int(params['end'])
                return {'code': '0', 'data': [terminal] if matched else []}
            assert path_url in ('/api/v5/trade/fills', '/api/v5/trade/fills-history') and params['ordId'] == '123'
            return {'code': '0', 'data': [fill]}

        recovery = context.owner.automatic_recovery
        core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
        assert not recovery.isolated and not context.owner.allow_new_orders
        with patch.object(exchange, '_api_get', AsyncMock(side_effect=get)) as signed_get:
            context.loop.run_until_complete(recovery.step(core, force=True))
            context.loop.run_until_complete(recovery.step(core, force=True))
        assert any(call.kwargs['path_url'] == '/api/v5/trade/orders-history' for call in signed_get.await_args_list)
        assert order.current_state is (OrderState.FILLED if matched else OrderState.PENDING_CREATE)
        assert context.owner.allow_new_orders is matched and not context.store.read()['recovery_state'].get('halt')
        with context.manager.get_new_session() as db:
            assert db.get(SubmissionAttempt, order.client_order_id).state == ('terminal' if matched else 'uncertain')
            assert db.get(Order, order.client_order_id).creation_pending is not matched
            saved = db.query(TradeFill).filter_by(order_id=order.client_order_id).all()
            assert len(saved) == int(matched)
            if matched:
                assert (saved[0].trade_type, saved[0].amount, saved[0].trade_fee_in_quote) == (side.name, Decimal('.1'), Decimal('.01'))
        assert transport.call.await_count == 1
    finally:
        fixture.close()


def test_repeated_not_found_does_not_retire_an_uncertain_native_order(managed_native):
    from hummingbot.connector.okx_order_status import OKXOrderNotFoundError
    from hummingbot.core.data_type.in_flight_order import OrderState
    context, exchange, recorder, transport = managed_native

    async def observe():
        for _ in range(10):
            await exchange._order_tracker.process_order_not_found('auto-order')
        with (patch.object(exchange, '_request_order_update', AsyncMock(side_effect=OKXOrderNotFoundError('51603'))),
              patch.object(exchange, '_request_recovery_order_history', AsyncMock(return_value={'code': '0', 'data': []}))):
            await context.owner.automatic_recovery.step(SimpleNamespace(markets_recorder=recorder,
                                                                        trade_fill_db=context.manager), force=True)
    context.loop.run_until_complete(observe())
    assert exchange.in_flight_orders['auto-order'].current_state == OrderState.PENDING_CREATE
    assert context.owner.automatic_recovery.active and not context.owner.allow_new_orders
    assert transport.call.await_count == 1


@pytest.mark.parametrize('stage', ['restore', 'project'])
def test_cold_recovery_retries_checkout_without_setting_halt(owned, monkeypatch, stage):
    from test.integration.postgres.test_ownership import reconciliation_core

    owner = owned.owner
    core = reconciliation_core(owned)
    recovery = owner.automatic_recovery
    recovery.status['phase'] = 'bootstrapping_recovery'
    monkeypatch.setattr(owner, '_open_orders', AsyncMock(return_value=[]))
    reader_name = '_read_bootstrap' if stage == 'restore' else '_read_unapplied_fill_attempts'
    original = getattr(recovery, reader_name)
    attempts = []

    def read(*args):
        attempts.append(threading.get_ident())
        if len(attempts) == 1:
            raise PoolTimeout('Temporary pool checkout exhaustion')
        return original(*args)

    monkeypatch.setattr(recovery, reader_name, read)
    owned.loop.run_until_complete(asyncio.wait_for(owner.reconcile(core), timeout=5))
    assert len(attempts) == 2 and all(thread != threading.get_ident() for thread in attempts)
    assert not owned.store.read()['recovery_state'].get('halt')
    assert not owner.lost and owner.allow_new_orders


@pytest.mark.parametrize('stage', ['restore', 'project'])
@pytest.mark.parametrize('outcome', ['recover', 'owner_lost', 'stop'])
def test_cold_recovery_retries_a_disconnected_reader_only_under_the_same_owner(owned, monkeypatch, stage, outcome):
    from test.integration.postgres.test_ownership import reconciliation_core

    from hummingbot.core.bot_ownership import OwnershipLost

    owner = owned.owner
    recovery = owner.automatic_recovery
    recovery.status['phase'] = 'bootstrapping_recovery'
    monkeypatch.setattr(owner, '_open_orders', AsyncMock(return_value=[]))
    reader_name = '_read_bootstrap' if stage == 'restore' else '_read_unapplied_fill_attempts'
    original = getattr(recovery, reader_name)
    backend_pid = owner.backend_pid
    calls = []
    disconnected, release = asyncio.Event(), threading.Event()

    def read(*args):
        calls.append(owner.allow_new_orders)
        if len(calls) == 1:
            with owned.engine.connect() as db:
                reader_pid = db.scalar(text('SELECT pg_backend_pid()'))
                assert reader_pid != backend_pid
                with owned.engine.begin() as killer:
                    if outcome == 'owner_lost':
                        assert killer.scalar(text('SELECT pg_terminate_backend(:pid)'), {'pid': backend_pid})
                    assert killer.scalar(text('SELECT pg_terminate_backend(:pid)'), {'pid': reader_pid})
                try:
                    db.execute(text('SELECT 1'))
                except DBAPIError as error:
                    assert error.connection_invalidated
                    if outcome == 'stop':
                        owned.loop.call_soon_threadsafe(disconnected.set)
                        assert release.wait(4)
                    raise
        return original(*args)

    async def stop_during_read():
        task = asyncio.create_task(owner.reconcile(reconciliation_core(owned)))
        try:
            await asyncio.wait_for(disconnected.wait(), 3)
            task.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

    monkeypatch.setattr(recovery, reader_name, read)
    if outcome == 'stop':
        owned.loop.run_until_complete(stop_during_read())
        assert calls == [False] and not owner.allow_new_orders and not owner.lost
        assert not owned.store.read()['recovery_state'].get('halt')
        return

    startup = asyncio.wait_for(owner.reconcile(reconciliation_core(owned)), 5)
    if outcome == 'recover':
        owned.loop.run_until_complete(startup)
        assert calls == [False, False]
        assert owner.backend_pid == backend_pid and owner.allow_new_orders and not owner.lost
        assert not owned.store.read()['recovery_state'].get('halt')
    else:
        with pytest.raises(OwnershipLost):
            owned.loop.run_until_complete(startup)
        assert calls == [False]
        assert owner.lost and not owner.allow_new_orders


@pytest.mark.parametrize('transient', [False, True])
def test_cold_order_proof_retries_payload_loss_but_not_auth_rejection(owned, monkeypatch, transient):
    recovery = owned.owner.automatic_recovery
    order = SimpleNamespace(client_order_id='bootstrap')
    attempt = {'context': {'executor': {'connector_name': 'okx'}}}
    recovery.bootstrap_orders = {order.client_order_id: (attempt, order)}
    error = ClientPayloadError('truncated response') if transient else OSError('GET returned HTTP status is 401.')
    merge = AsyncMock(side_effect=[error, None])
    waiting = AsyncMock()
    monkeypatch.setattr(recovery, '_merge', merge)
    monkeypatch.setattr(recovery, 'note_bootstrap_wait', waiting)
    proof = asyncio.wait_for(recovery._prove_bootstrap_orders(SimpleNamespace()), 4)

    if transient:
        owned.loop.run_until_complete(proof)
        assert merge.await_count == 2
        waiting.assert_awaited_once()
    else:
        with pytest.raises(OSError) as caught:
            owned.loop.run_until_complete(proof)
        assert caught.value is error
        merge.assert_awaited_once()
        waiting.assert_not_awaited()


def test_recovery_retries_an_initial_pool_timeout_without_exiting_the_observer(managed_native):
    context, exchange, recorder, transport = managed_native
    owner = context.owner
    recovery = owner.automatic_recovery
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    venue = dict(clOrdId='auto-order', ordId='venue-auto', instId='BTC-USDT', side='buy', ordType='post_only',
                 px='100', sz='.1', accFillSz='0', uTime='1700000001000', state='live')
    read_cohort = recovery._read_cohort

    def read():
        if cohort.call_count == 1:
            raise PoolTimeout('Recovery checkout unavailable')
        return read_cohort()

    async def exercise():
        started = time.monotonic()
        recovery.poll(core)
        await asyncio.wait_for(asyncio.wait({recovery.task}), 3)
        assert recovery.next_poll > started
        recovery.next_poll = float('inf')
        recovery.poll(core)  # The service must be able to collect the completed task.
        assert recovery.task is None
        assert recovery.active and not owner.allow_new_orders and not owner.lost
        assert recovery.status['reason_code'] == 'recovery_storage_busy'
        status.assert_not_awaited()
        recovery.next_poll = 0
        recovery.poll(core)
        await asyncio.wait_for(asyncio.wait({recovery.task}), 3)
        recovery.poll(core)
        assert recovery.task is None and not recovery.active and owner.allow_new_orders

    with (
        patch.object(recovery, '_read_cohort', side_effect=read) as cohort,
        patch.object(exchange, '_request_order_update', AsyncMock(return_value={'code': '0', 'data': [venue]})) as status,
        patch.object(exchange, '_request_order_fills', AsyncMock(return_value={'code': '0', 'data': []})),
    ):
        context.loop.run_until_complete(exercise())
    assert transport.call.await_count == 1
    assert not context.store.read()['recovery_state'].get('halt')


@pytest.fixture
def disconnected_spot(owned, request):
    yield from managed_native.__wrapped__(owned, side=request.param, connection_reset=True)


@pytest.mark.parametrize('connection_reset', [True, False], ids=['transport-failure', 'response-error'])
def test_uncertain_submission_locks_recovery_once_off_loop(owned, connection_reset):
    threads = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        if 'locked_recovery AS MATERIALIZED' in statement:
            threads.append(threading.get_ident())

    event.listen(owned.engine, 'before_cursor_execute', capture)
    fixture = managed_native.__wrapped__(owned, connection_reset=connection_reset)
    try:
        context, exchange, _, transport = next(fixture)
        assert context.owner.automatic_recovery.active
        assert 'auto-order' in context.owner.sent_intents and 'auto-order' in exchange.in_flight_orders
        assert transport.call.await_count == 1
    finally:
        fixture.close()
        event.remove(owned.engine, 'before_cursor_execute', capture)
    assert len(threads) == 1 and threads[0] != threading.get_ident()


@pytest.mark.parametrize('settle', ['confirmed_cancel', 'stop'])
@pytest.mark.parametrize('disconnected_spot', [TradeType.BUY, TradeType.SELL], ids=['buy', 'sell'], indirect=True)
def test_random_step_resumes_uncertain_spot_recovery_on_the_same_owner(disconnected_spot, settle):
    from hummingbot.connector.okx_order_status import OKXOrderNotFoundError
    from hummingbot.core.order_submission_guard import SessionSubmissionBlocked
    from hummingbot.model.order import Order
    from hummingbot.model.runtime_journal import SubmissionAttempt
    from hummingbot.model.trade_fill import TradeFill

    context, exchange, recorder, transport = disconnected_spot
    owner = context.owner
    owner_generation = owner.generation
    recovery = owner.automatic_recovery
    assert recovery.active and not recovery.isolated and not owner.allow_new_orders
    assert transport.call.await_count == 1
    with context.manager.get_new_session() as db:
        attempt = db.get(SubmissionAttempt, 'auto-order')
        assert attempt.state == 'uncertain' and attempt.receipt is None

    core = SimpleNamespace(strategy=SimpleNamespace(config=None, controllers={}), trade_fill_db=context.manager,
                           markets_recorder=recorder, connector_manager=SimpleNamespace(connectors={'okx': exchange}),
                           KILL_TIMEOUT=20)
    missing, proved = asyncio.Event(), asyncio.Event()
    side = exchange.in_flight_orders['auto-order'].trade_type.name.lower()
    cancellation = dict(clOrdId='auto-order', ordId='venue-auto', instId='BTC-USDT', side=side,
                        ordType='post_only', px='100', sz='.1', accFillSz='0', uTime='1700000001000', state='canceled')

    async def read_status(*args, **kwargs):
        if not proved.is_set():
            missing.set()
            raise OKXOrderNotFoundError('51603')
        return {'code': '0', 'data': [cancellation]}

    async def shutdown(**kwargs):
        await core.after_order_cancellation()
        return True

    core.shutdown = shutdown

    async def scenario():
        # Observe the venue miss, then advance the scheduler's step without
        # changing the session, control version or PostgreSQL owner.
        await recovery.step(core, force=True)
        assert recovery.status['reason_code'] == 'order_not_found_inconclusive'
        missing.clear()
        state = context.store.read()
        session = dict(state['mm_session'], generation=1, step_index=1, status='preparing')
        with context.engine.begin() as connection:
            connection.execute(text('UPDATE bot_state SET mm_session=CAST(:session AS jsonb)'),
                               {'session': json.dumps(session)})
        await recovery.close()
        assert await owner.shutdown_core(core)
        assert owner.generation == owner_generation and not context.store.read()['recovery_state'].get('halt')
        await owner.prepare(state['control_version'], state['config_file_path'])
        task = asyncio.create_task(owner.reconcile(core))
        try:
            await asyncio.wait_for(missing.wait(), 2)
            reported = {}
            async with asyncio.timeout(2):
                while not task.done():
                    # Recovery updates its in-memory status before the worker commits it.
                    saved_state = await asyncio.to_thread(context.store.read)
                    reported = saved_state['recovery_state']['automatic_recovery']
                    if (reported['phase'], reported['reason_code']) == ('bootstrapping_recovery', 'order_not_found_inconclusive'):
                        break
                    await asyncio.sleep(.01)
            if task.done():
                await task
            assert not owner.allow_new_orders and not context.store.read()['recovery_state'].get('halt')
            assert reported['phase'] == 'bootstrapping_recovery' and reported['reason_code'] == 'order_not_found_inconclusive'
            with context.manager.get_new_session() as db:
                assert db.get(Order, 'auto-order').creation_pending and db.query(TradeFill).count() == 0
            if settle == 'stop':
                owner.scoped_recovery_enabled = False  # Retaining an intent while stopped needs no trading opt-in.
                with context.engine.begin() as connection:
                    connection.execute(text("UPDATE bot_state SET desired_state='stopped', control_version=control_version+1"))
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert await owner.shutdown_core(core)
                assert not owner.allow_new_orders and recovery.status['phase'] == 'settled_stopped'
                with context.manager.get_new_session() as db:
                    assert db.get(Order, 'auto-order').creation_pending
            else:
                proved.set()
                await asyncio.wait_for(task, 3)
                assert owner.allow_new_orders and not recovery.active and recovery.resume_scope is None
                with pytest.raises(SessionSubmissionBlocked):
                    owner._check_mm_authority(context.store.read(), ('mm-auto', 0))
                with context.manager.get_new_session() as db:
                    saved = db.get(Order, 'auto-order')
                    assert not saved.creation_pending and saved.exchange_order_id == 'venue-auto'
                    assert db.get(SubmissionAttempt, 'auto-order').state == 'terminal'
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    with patch.object(type(exchange), 'ready', PropertyMock(return_value=True)), \
            patch.object(owner, '_open_orders', AsyncMock(return_value=[])), \
            patch.object(exchange, '_request_order_update', AsyncMock(side_effect=read_status)), \
            patch.object(exchange, '_request_order_fills', AsyncMock(return_value={'code': '0', 'data': []})), \
            patch.object(exchange, '_api_get', AsyncMock(return_value={'code': '0', 'data': []})):
        context.loop.run_until_complete(scenario())
    assert not context.store.read()['recovery_state'].get('halt')
    assert transport.call.await_count == 1


@pytest.mark.parametrize('scope', ['drawdown', 'managed', 'foreign_pair', 'foreign_session', 'missing_controller',
                                   'foreign_drawdown'])
def test_crash_after_send_recovers_from_new_journal_without_lifetime_replay(managed_native, scope):
    from hummingbot.core.bot_ownership import BotOwnership
    from hummingbot.core.order_submission_guard import install_guard
    from hummingbot.model.runtime_journal import RuntimeJournal
    from hummingbot.model.trade_fill import TradeFill
    context, exchange, recorder, transport = managed_native
    context.owner.release()  # Same durable boundary as the physical process lock disappearing.
    successor = BotOwnership(context.engine, 'hummingbot')
    assert successor.try_acquire()
    try:
        install_guard(successor)
        assert not context.store.read()['recovery_state'].get('halt')
        asyncio.run(successor.prepare(1, 'test.yml'))
        successor.connectors = {'okx': exchange}
        strategy = orchestrator()
        if scope not in ('drawdown', 'foreign_drawdown'):
            strategy.strategy.config.mm_drawdown_scope = None
            strategy.strategy.controllers['maker'] = SimpleNamespace(config=executor_info('auto').config.model_copy(
                update={'mm_session_id': 'mm-auto', 'mm_generation': 0}))
            if scope == 'foreign_pair':
                strategy.strategy.controllers['maker'].config.trading_pair = 'ETH-USDT'
            elif scope == 'foreign_session':
                strategy.strategy.controllers['maker'].config.mm_session_id = 'another-session'
            elif scope == 'missing_controller':
                strategy.strategy.controllers.clear()
        elif scope == 'foreign_drawdown':
            strategy.strategy.config.mm_drawdown_scope['maker'].trading_pair = 'ETH-USDT'
        core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager,
                               strategy=SimpleNamespace(executor_orchestrator=strategy))
        status = dict(clOrdId='auto-order', ordId='venue-auto', instId='BTC-USDT', side='buy', ordType='post_only',
                      px='100', sz='.1', accFillSz='.1', uTime='1700000001000', state='filled')
        trade = dict(tradeId='fill-auto', ordId='venue-auto', instId='BTC-USDT', side='buy',
                     fillSz='.1', fillPx='100', fee='-.01', feeCcy='USDT', ts='1700000001000')
        with patch.object(exchange, '_request_order_update', AsyncMock(return_value={'code': '0', 'data': [status]})), \
                patch.object(exchange, '_request_order_fills', AsyncMock(return_value={'code': '0', 'data': [trade]})):
            context.loop.run_until_complete(successor.automatic_recovery.restore(core))
            if scope not in ('drawdown', 'managed'):
                from hummingbot.core.order_submission_guard import SubmissionBlocked
                with pytest.raises(SubmissionBlocked, match='recovery_position_application_conflict'):
                    context.loop.run_until_complete(successor.automatic_recovery.project(core))
                assert recorder.get_all_positions() == []
                with context.manager.get_new_session() as db:
                    assert db.query(RuntimeJournal).filter_by(kind='fill', applied=False).count() == 1
                return
            context.loop.run_until_complete(successor.automatic_recovery.project(core))
            context.loop.run_until_complete(successor.automatic_recovery.project(core))
        held = recorder.get_all_positions()
        assert len(held) == 1 and held[0].amount == Decimal('.1') and held[0].cum_fees_quote == Decimal('.01')
        with context.manager.get_new_session() as db:
            assert db.query(TradeFill).count() == 1
            assert db.query(RuntimeJournal).filter_by(kind='fill', applied=False).count() == 0
        assert transport.call.await_count == 1
    finally:
        successor.release()
        install_guard(context.owner)


@pytest.mark.parametrize('source', ['bootstrap', 'journal'])
def test_project_verifies_fresh_terminal_orders_with_bounded_workers(owned, monkeypatch, source):
    from hummingbot.core.automatic_recovery import MAX_RECOVERY_WORKERS
    from hummingbot.core.data_type.common import OrderType
    from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
    from hummingbot.model.runtime_journal import RuntimeJournal, SubmissionAttempt

    recovery = owned.owner.automatic_recovery
    count = MAX_RECOVERY_WORKERS + 2
    orders, attempts = {}, []
    for index in range(count):
        identity = str(index)
        order = InFlightOrder(identity, 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY,
                              Decimal('.1'), 1700000000, price=Decimal('100'), initial_state=OrderState.CANCELED)
        config = executor_info(identity).config.model_copy(update={'mm_session_id': 'mm-auto', 'mm_generation': 0})
        context = dict(executor=config.model_dump(mode='json'), session=['mm-auto', 0],
                       order=order.to_json(), credential_fingerprint='offline')
        attempts.append(dict(order_id=identity, state='terminal', context=context))
        orders[identity] = order
    if source == 'bootstrap':
        recovery.bootstrap_orders.update((attempt['order_id'], (attempt, orders[attempt['order_id']])) for attempt in attempts)
    else:
        with owned.engine.begin() as db:
            db.execute(SubmissionAttempt.__table__.insert(), attempts)
            db.execute(RuntimeJournal.__table__.insert(), [
                dict(event_key='fill:' + identity, kind='fill', order_id=identity, applied=False, payload={})
                for identity in orders])
    owned.market._order_tracker.fetch_order.side_effect = orders.get
    strategy = orchestrator()
    strategy.update_positions_from_done_executors = AsyncMock()
    strategy._update_cached_performance = MagicMock()
    core = SimpleNamespace(markets_recorder=owned.recorder, strategy=SimpleNamespace(executor_orchestrator=strategy))
    started = []
    concurrent = peak_concurrent = 0

    async def exercise():
        ready = asyncio.Event()

        async def merge(core, connector, attempt, order):
            nonlocal concurrent, peak_concurrent
            started.append(order.client_order_id)
            concurrent += 1
            peak_concurrent = max(peak_concurrent, concurrent)
            try:
                if len(started) == MAX_RECOVERY_WORKERS:
                    ready.set()
                await ready.wait()
                strategy.update_positions_from_done_executors.assert_not_awaited()
                return SimpleNamespace(new_state=OrderState.CANCELED), []
            finally:
                concurrent -= 1

        monkeypatch.setattr(recovery, '_merge', merge)
        await asyncio.wait_for(recovery.project(core), timeout=2)

    with patch.object(recovery, '_attempt', side_effect=AssertionError('unexpected per-order PostgreSQL lookup')), \
            patch.object(owned.recorder, 'applied_position_executors', wraps=owned.recorder.applied_position_executors) as applied:
        owned.loop.run_until_complete(exercise())
    assert set(started) == set(orders) and len(started) == count
    assert peak_concurrent == MAX_RECOVERY_WORKERS
    if source == 'journal':
        applied.assert_called_once_with(list(orders))
        assert [call.args[0]['maker'][0].id for call in strategy.update_positions_from_done_executors.await_args_list] == list(orders)
    else:
        applied.assert_not_called()
        strategy.update_positions_from_done_executors.assert_not_awaited()


def test_incomplete_native_hold_cannot_consume_a_larger_durable_fill(managed_native):
    from hummingbot.core.data_type.in_flight_order import OrderState, OrderUpdate, TradeUpdate
    from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount
    from hummingbot.model.runtime_journal import RuntimeJournal
    context, exchange, recorder, transport = managed_native
    order = exchange.in_flight_orders['auto-order']
    order.update_exchange_order_id('venue-auto')
    trade = TradeUpdate('fill-auto', 'auto-order', 'venue-auto', 'BTC-USDT', 1700000001,
                        Decimal(100), Decimal('.1'), Decimal(10),
                        AddedToCostTradeFee(flat_fees=[TokenAmount('USDT', Decimal('.01'))]))

    async def fill():
        exchange._order_tracker.process_trade_update(trade)
        await exchange._order_tracker.process_order_update(OrderUpdate('BTC-USDT', 1700000001,
                                                                       OrderState.FILLED, 'auto-order', 'venue-auto'))
    context.loop.run_until_complete(fill())
    runtime = orchestrator()
    info = executor_info('auto', amount='.05')
    runtime.active_executors['maker'] = [SimpleNamespace(config=info.config, executor_info=info)]
    with pytest.raises(ValueError, match='[Ff]ill|[Cc]overage'):
        runtime._update_positions_from_done_executors({'maker': [info]})
    assert recorder.get_all_positions() == []
    with context.manager.get_new_session() as db:
        assert db.query(RuntimeJournal).filter_by(kind='fill', applied=False).count() == 1
    assert runtime.positions_held['maker'] == []


@pytest.mark.parametrize('interruption', ['stop', 'risk_halt', 'owner_loss'])
def test_newer_authority_wins_over_a_successful_delayed_proof(managed_native, interruption):
    from hummingbot.core.bot_ownership import BotOwnership, OwnershipLost
    context, exchange, recorder, transport = managed_native
    status = dict(clOrdId='auto-order', ordId='venue-auto', instId='BTC-USDT', side='buy', ordType='post_only',
                  px='100', sz='.1', accFillSz='0', uTime='1700000001000', state='live')
    successor = None

    async def scenario():
        nonlocal successor
        entered, finish = asyncio.Event(), asyncio.Event()

        async def delayed(*args, **kwargs):
            entered.set()
            await finish.wait()
            return {'code': '0', 'data': [status]}
        with patch.object(exchange, '_request_order_update', AsyncMock(side_effect=delayed)), \
                patch.object(exchange, '_request_order_fills', AsyncMock(return_value={'code': '0', 'data': []})):
            task = asyncio.create_task(context.owner.automatic_recovery.step(
                SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager), force=True))
            await asyncio.wait_for(entered.wait(), 2)
            if interruption == 'stop':
                with context.engine.begin() as connection:
                    connection.execute(text("UPDATE bot_state SET desired_state='stopped', control_version=control_version+1"))
            elif interruption == 'risk_halt':
                context.owner.require_recovery('drawdown_controller_limit')
            else:
                with context.engine.begin() as connection:
                    assert connection.scalar(text('SELECT pg_terminate_backend(:pid, 3000)'),
                                             {'pid': context.owner.backend_pid})
                successor = BotOwnership(context.engine, 'hummingbot')
                assert successor.try_acquire()
            finish.set()
            if interruption == 'owner_loss':
                with pytest.raises(OwnershipLost):
                    await task
            else:
                await task
    try:
        context.loop.run_until_complete(scenario())
        assert not context.owner.allow_new_orders
        state = context.store.read()
        if interruption == 'stop':
            assert state['desired_state'] == 'stopped' and state['control_version'] == 2
            assert not state['recovery_state'].get('halt')
        elif interruption == 'risk_halt':
            assert state['recovery_state']['halt'] and state['recovery_state']['reason'] == 'drawdown_controller_limit'
        else:
            assert state['owner_uuid'] == successor.owner_uuid
        assert transport.call.await_count == 1
    finally:
        if successor is not None:
            successor.release()


@pytest.mark.parametrize('source', ['private_stream', 'durable_order'])
def test_newer_cancel_wins_while_recovery_waits_to_commit_a_live_proof(managed_native, source):
    from hummingbot.core.data_type.in_flight_order import OrderState, OrderUpdate
    from hummingbot.model.order import Order
    from hummingbot.model.runtime_journal import SubmissionAttempt

    context, exchange, recorder, _ = managed_native
    recovery = context.owner.automatic_recovery
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    venue = dict(clOrdId='auto-order', ordId='venue-auto', instId='BTC-USDT', side='buy', ordType='post_only',
                 px='100', sz='.1', accFillSz='0', uTime='1700000001000', state='live')
    order = exchange.in_flight_orders['auto-order']
    original_scope = context.owner.order_write_scope

    async def exercise():
        ready, resume = asyncio.Event(), asyncio.Event()

        @asynccontextmanager
        async def scope(*, received_evidence=False):
            if asyncio.current_task() is proof and order.current_state is OrderState.OPEN:
                ready.set()
                await resume.wait()
            async with original_scope(received_evidence=received_evidence):
                yield

        with patch.object(context.owner, 'order_write_scope', scope):
            proof = asyncio.create_task(recovery._merge(core, exchange, recovery._attempt('auto-order'), order))
            try:
                await asyncio.wait_for(ready.wait(), 3)
                if source == 'private_stream':
                    canceled = dict(venue, state='canceled', uTime='1700000002000')
                    await exchange._order_tracker.process_order_update(OrderUpdate(
                        'BTC-USDT', 1700000002, OrderState.CANCELED, 'auto-order', 'venue-auto', {'venue_order': canceled}))
                    assert order.current_state is OrderState.CANCELED
                else:
                    with context.manager.get_new_session() as db, db.begin():
                        db.get(Order, 'auto-order').last_status = 'OrderCancelled'
                    assert order.current_state is OrderState.OPEN
            finally:
                resume.set()
                with pytest.raises(IOError, match='older than'):
                    await proof

    with (
        patch.object(exchange, '_request_order_update', AsyncMock(return_value={'code': '0', 'data': [venue]})),
        patch.object(exchange, '_request_order_fills', AsyncMock(return_value={'code': '0', 'data': []})),
    ):
        context.loop.run_until_complete(exercise())
    with context.manager.get_new_session() as db:
        assert db.get(Order, 'auto-order').last_status == 'OrderCancelled'
        assert db.get(SubmissionAttempt, 'auto-order').state == 'uncertain'
    assert recovery.active and not context.owner.allow_new_orders


def test_recovery_account_binding_reads_and_proof_commit_run_on_workers(managed_native):
    context, exchange, recorder, _ = managed_native
    recovery = context.owner.automatic_recovery
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    venue = dict(clOrdId='auto-order', ordId='venue-auto', instId='BTC-USDT', side='buy', ordType='post_only',
                 px='100', sz='.1', accFillSz='0', uTime='1700000001000', state='live')
    loop_thread = threading.get_ident()
    binding_reads, proof_writes = [], []

    def capture(connection, cursor, statement, parameters, execution_context, executemany):
        if 'FROM exchange_credentials' in statement and 'exchange_credentials.envelope' not in statement:
            binding_reads.append(threading.get_ident())
        if statement.startswith('UPDATE submission_attempts SET state=') and parameters.get('state') == 'acknowledged':
            proof_writes.append(threading.get_ident())

    event.listen(context.engine, 'before_cursor_execute', capture)
    try:
        with (
            patch.object(exchange, '_request_order_update', AsyncMock(return_value={'code': '0', 'data': [venue]})),
            patch.object(exchange, '_request_order_fills', AsyncMock(return_value={'code': '0', 'data': []})),
        ):
            context.loop.run_until_complete(recovery.step(core, force=True))
    finally:
        event.remove(context.engine, 'before_cursor_execute', capture)
    assert context.owner.allow_new_orders and not recovery.active
    assert len(binding_reads) == 3 and len(proof_writes) == 1
    assert loop_thread not in binding_reads + proof_writes


def test_recovery_binding_read_does_not_hold_the_native_writer(managed_native):
    context, exchange, recorder, _ = managed_native
    recovery = context.owner.automatic_recovery
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    venue = dict(clOrdId='auto-order', ordId='venue-auto', instId='BTC-USDT', side='buy', ordType='post_only',
                 px='100', sz='.1', accFillSz='0', uTime='1700000001000', state='live')
    entered, release = asyncio.Event(), threading.Event()
    bindings = recovery._bindings

    def read_bindings(*, connection=None):
        if connection is None:
            context.loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
        return bindings(connection=connection)

    async def exercise():
        order = exchange.in_flight_orders['auto-order']
        proof = asyncio.create_task(recovery._merge(core, exchange, recovery._attempt('auto-order'), order))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            async with asyncio.timeout(2):
                async with recorder.native_order_write(exchange):
                    assert not proof.done()
        finally:
            release.set()
            await proof

    with (
        patch.object(recovery, '_bindings', side_effect=read_bindings),
        patch.object(exchange, '_request_order_update', AsyncMock(return_value={'code': '0', 'data': [venue]})),
        patch.object(exchange, '_request_order_fills', AsyncMock(return_value={'code': '0', 'data': []})),
    ):
        context.loop.run_until_complete(exercise())


def test_verified_stopped_attempt_allows_a_later_explicit_start_with_fresh_scope(managed_native):
    context, exchange, recorder, transport = managed_native
    previous = context.owner.automatic_recovery
    status = dict(clOrdId='auto-order', ordId='venue-auto', instId='BTC-USDT', side='buy', ordType='post_only',
                  px='100', sz='.1', accFillSz='0', uTime='1700000001000', state='canceled')
    core = SimpleNamespace(strategy=SimpleNamespace(config=None, controllers={}), trade_fill_db=context.manager,
                           markets_recorder=recorder, connector_manager=SimpleNamespace(connectors={'okx': exchange}))
    with context.engine.begin() as connection:
        connection.execute(text("UPDATE bot_state SET desired_state='stopped', control_version=2"))
    with patch.object(exchange, '_request_order_update', AsyncMock(return_value={'code': '0', 'data': [status]})), \
            patch.object(exchange, '_request_order_fills', AsyncMock(return_value={'code': '0', 'data': []})):
        context.loop.run_until_complete(previous.step(core, force=True))
    assert previous.status['phase'] == 'settled_stopped' and not context.owner.allow_new_orders
    with context.engine.begin() as connection:
        connection.execute(text("UPDATE bot_state SET desired_state='running', control_version=3, "
                                "mm_session=jsonb_set(mm_session,'{id}','\"new-session\"')"))
    context.owner.version = 3
    with patch.object(type(exchange), 'ready', PropertyMock(return_value=True)), \
            patch.object(context.owner, '_open_orders', AsyncMock(return_value=[])), \
            patch.object(exchange, '_api_get', AsyncMock(return_value={'code': '0', 'data': []})) as position_read:
        context.loop.run_until_complete(context.owner.reconcile(core))
    position_read.assert_awaited_once_with(path_url='/api/v5/account/positions', params={'instType': 'SWAP'},
                                           is_auth_required=True, limit_id='/api/v5/account/config')
    assert context.owner.automatic_recovery is not previous
    assert not context.owner.automatic_recovery.active and context.owner.automatic_recovery.resume_scope is None
    assert context.owner.allow_new_orders and not context.store.read()['recovery_state'].get('halt')
    context.owner._check_mm_authority(context.store.read(), ('new-session', 0))
    assert transport.call.await_count == 1


def test_large_lifetime_history_does_not_enter_incremental_handover_scope(managed_native):
    from hummingbot.model.runtime_journal import can_bootstrap
    context, exchange, recorder, transport = managed_native
    with context.engine.begin() as connection:
        connection.execute(text("""
            INSERT INTO orders (id, config_file_path, strategy, market, symbol, base_asset, quote_asset,
              creation_timestamp, order_type, amount, leverage, price, last_status, last_update_timestamp, creation_pending)
            SELECT 'old-' || n, 'test.yml', 'pure_market_making', 'okx', 'BTC-USDT', 'BTC', 'USDT',
              1600000000000, 'LIMIT_MAKER', .1, 1, 100, 'OrderCancelled', 1600000001000, false
            FROM generate_series(1, 10000) n
        """))
    with context.manager.get_new_session() as session:
        assert can_bootstrap(session, context.store.read())
    pending = context.owner.automatic_recovery._bootstrap_pending(SimpleNamespace(trade_fill_db=context.manager))
    assert [row['order_id'] for row in pending] == ['auto-order']


@pytest.mark.parametrize('overlap', [True, False], ids=['private-proof-in-flight', 'missing-terminal-row'])
def test_terminal_recovery_waits_for_committed_cancellation(managed_native, overlap):
    from hummingbot.core.data_type.in_flight_order import OrderState, OrderUpdate
    from hummingbot.model.order import Order
    from hummingbot.model.runtime_journal import SubmissionAttempt

    context, exchange, recorder, transport = managed_native
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    recovery = context.owner.automatic_recovery
    raw = dict(clOrdId='auto-order', ordId='123', instId='BTC-USDT', side='buy', ordType='post_only', tdMode='cash',
               px='100', sz='.1', accFillSz='0', uTime='1700000001000', state='live')

    async def exercise():
        await recovery.step(core, force=True)
        assert context.owner.allow_new_orders
        order = exchange.in_flight_orders['auto-order']
        with patch.object(exchange, '_place_cancel', AsyncMock(side_effect=asyncio.TimeoutError)):
            await exchange._execute_order_cancel(order)
        assert recovery.active and not context.owner.allow_new_orders
        raw.update(state='canceled', uTime='1700000002000')
        cancel = OrderUpdate(order.trading_pair, 1700000002, OrderState.CANCELED, 'auto-order', '123', {'venue_order': raw})
        if overlap:
            entered, release = asyncio.Event(), asyncio.Event()

            async def stalled_read(*args, **kwargs):
                entered.set()
                await release.wait()
                raise IOError('Retry the private proof')

            with patch.object(recovery, '_read_durable_fills', stalled_read):
                private = exchange._order_tracker.process_order_update(cancel)
                try:
                    await asyncio.wait_for(entered.wait(), 3)
                    await asyncio.wait_for(recovery.step(core, force=True), 5)
                finally:
                    release.set()
                    await private
            assert order._terminal_proof_pending
        else:
            with pytest.raises(IOError):
                await recovery._record_verified(core, recovery._attempt('auto-order'), cancel, [])
        with context.manager.get_new_session() as db:
            assert db.get(Order, 'auto-order').last_status == 'BuyOrderCreated'
            assert db.get(SubmissionAttempt, 'auto-order').state == 'uncertain'
        assert recovery.active and not context.owner.allow_new_orders
        await recovery.step(core, force=True)

    with (
        patch.object(exchange, '_request_order_update', AsyncMock(return_value=dict(code='0', data=[raw]))),
        patch.object(exchange, '_request_order_fills', AsyncMock(return_value=dict(code='0', data=[]))),
    ):
        context.loop.run_until_complete(exercise())
    with context.manager.get_new_session() as db:
        assert db.get(Order, 'auto-order').last_status == 'OrderCancelled'
        assert db.get(SubmissionAttempt, 'auto-order').state == 'terminal'
    assert not recovery.active and context.owner.allow_new_orders
    assert 'auto-order' not in exchange.in_flight_orders and transport.call.await_count == 1


def test_lost_cancel_response_reconciles_the_same_native_order_without_manual_halt(managed_native):
    from hummingbot.model.admin_access import AdminAuditEvent
    from hummingbot.model.runtime_journal import SubmissionAttempt

    context, exchange, recorder, transport = managed_native
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    recovery = context.owner.automatic_recovery

    async def reconcile_with_contended_recorder():
        proof_recorded, writer_acquired, resume_waiting = (asyncio.Event() for _ in range(3))
        recorder_scope = context.owner.order_write_scope
        record_verified = recovery._record_verified

        async def record(*args):
            await record_verified(*args)
            proof_recorded.set()

        @asynccontextmanager
        async def scope(*, received_evidence=False):
            if asyncio.current_task() is reconciliation and proof_recorded.is_set():
                await writer_acquired.wait()
                resume_waiting.set()
            async with recorder_scope(received_evidence=received_evidence):
                yield

        with patch.object(recovery, '_record_verified', side_effect=record), patch.object(context.owner, 'order_write_scope', scope):
            reconciliation = asyncio.create_task(recovery.step(core, force=True))
            try:
                await asyncio.wait_for(proof_recorded.wait(), 5)
                async with recorder_scope():
                    writer_acquired.set()
                    await asyncio.wait_for(resume_waiting.wait(), 5)
                    with context.manager.get_new_session() as db:
                        assert db.get(SubmissionAttempt, 'auto-order').state == 'terminal'
                        # The first resume was for the original create.
                        resumes = db.query(AdminAuditEvent).filter_by(action='automatic_recovery_resumed', target_id='auto-order')
                        assert resumes.count() == 1
                    assert recovery.active and not context.owner.allow_new_orders
                    assert not context.store.read()['recovery_state'].get('halt')
                await asyncio.wait_for(reconciliation, 5)
            finally:
                if not reconciliation.done():
                    reconciliation.cancel()
                    await asyncio.gather(reconciliation, return_exceptions=True)

    status = dict(clOrdId='auto-order', ordId='venue-auto', instId='BTC-USDT', side='buy', ordType='post_only',
                  px='100', sz='.1', accFillSz='0', uTime='1700000001000', state='live')
    with patch.object(exchange, '_request_order_update', AsyncMock(side_effect=lambda *a, **k: {'code': '0', 'data': [dict(status)]})), \
            patch.object(exchange, '_request_order_fills', AsyncMock(return_value={'code': '0', 'data': []})):
        context.loop.run_until_complete(recovery.step(core, force=True))
        assert context.owner.allow_new_orders
        order = exchange.in_flight_orders['auto-order']
        with patch.object(exchange, '_place_cancel', AsyncMock(side_effect=asyncio.TimeoutError)) as cancel:
            context.loop.run_until_complete(exchange._execute_order_cancel(order))
        assert recovery.active and not context.owner.allow_new_orders
        assert not context.store.read()['recovery_state'].get('halt')
        status['state'] = 'canceled'
        context.loop.run_until_complete(reconcile_with_contended_recorder())
        assert context.owner.allow_new_orders and not recovery.active
        assert not context.store.read()['recovery_state'].get('halt')
        with context.manager.get_new_session() as db:
            assert db.query(AdminAuditEvent).filter_by(action='automatic_recovery_resumed', target_id='auto-order').count() == 2
        assert cancel.await_count == 1 and transport.call.await_count == 1


@pytest.mark.parametrize('terminal_websocket', [False, True])
def test_cancel_transport_loss_preserves_terminal_proof_or_records_pause_once(managed_native, terminal_websocket, caplog):
    from hummingbot.core.data_type.in_flight_order import OrderState, OrderUpdate
    from hummingbot.model.order import Order
    from hummingbot.model.runtime_journal import SubmissionAttempt

    context, exchange, recorder, transport = managed_native
    recovery = context.owner.automatic_recovery
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    venue = dict(clOrdId='auto-order', ordId='venue-auto', instId='BTC-USDT', side='buy', ordType='post_only',
                 px='100', sz='.1', accFillSz='0', uTime='1700000001000', state='live')
    with (
        patch.object(exchange, '_request_order_update', AsyncMock(return_value={'code': '0', 'data': [venue]})),
        patch.object(exchange, '_request_order_fills', AsyncMock(return_value={'code': '0', 'data': []})),
    ):
        context.loop.run_until_complete(recovery.step(core, force=True))
    assert context.owner.allow_new_orders and not recovery.active
    order = exchange.in_flight_orders['auto-order']
    loop_thread = threading.get_ident()
    pauses = []

    def capture(connection, cursor, statement, parameters, execution_context, executemany):
        if statement.startswith('UPDATE submission_attempts SET state=') and parameters.get('state') == 'uncertain':
            pauses.append(threading.get_ident())

    async def lose_reply(request):
        if terminal_websocket:
            canceled = dict(venue, state='canceled', uTime='1700000002000')
            await exchange._order_tracker.process_order_update(OrderUpdate(
                'BTC-USDT', 1700000002, OrderState.CANCELED, 'auto-order', 'venue-auto', {'venue_order': canceled}))
            with context.manager.get_new_session() as db:
                assert db.get(SubmissionAttempt, 'auto-order').state == 'terminal'
        raise ConnectionResetError('lost cancel response')

    transport.call.side_effect = lose_reply
    event.listen(context.engine, 'before_cursor_execute', capture)
    try:
        context.loop.run_until_complete(exchange._execute_order_cancel(order))
    finally:
        event.remove(context.engine, 'before_cursor_execute', capture)
    assert recovery.active is not terminal_websocket
    assert context.owner.allow_new_orders is terminal_websocket
    assert not context.store.read()['recovery_state'].get('halt')
    with context.manager.get_new_session() as db:
        assert db.get(SubmissionAttempt, 'auto-order').state == ('terminal' if terminal_websocket else 'uncertain')
        if terminal_websocket:
            assert db.get(Order, 'auto-order').last_status == 'OrderCancelled'
    assert len(pauses) == int(not terminal_websocket) and loop_thread not in pauses
    assert ('Cancel outcome awaits reconciliation:' in caplog.text) is not terminal_websocket


def test_cancel_ack_does_not_retire_a_managed_order_before_terminal_fill_proof(managed_native):
    from hummingbot.core.data_type.in_flight_order import OrderState
    context, exchange, recorder, transport = managed_native
    order = exchange.in_flight_orders['auto-order']
    with patch.object(exchange, '_place_cancel', AsyncMock(return_value=True)), patch.object(
            type(exchange), 'is_cancel_request_in_exchange_synchronous', new_callable=PropertyMock,
            return_value=True):
        context.loop.run_until_complete(exchange._execute_order_cancel_and_process_update(order))
        context.loop.run_until_complete(asyncio.sleep(0))
    assert order.current_state == OrderState.PENDING_CANCEL
    assert 'auto-order' in exchange.in_flight_orders


def test_bounded_admission_backpressure_clears_after_a_durable_ack_without_halt(owned):
    from test.integration.postgres.test_ownership import intent
    from test.integration.postgres.test_recorder import create

    from hummingbot.core.automatic_recovery import MAX_ATTEMPTS
    from hummingbot.core.event.events import MarketEvent
    from hummingbot.core.order_submission_guard import MarketReadinessBlocked
    from hummingbot.model.order import Order
    for index in range(MAX_ATTEMPTS):
        intent(owned, 'queued-' + str(index))
    with pytest.raises(MarketReadinessBlocked):
        intent(owned, 'overflow')
    assert owned.owner.allow_new_orders and not owned.store.read()['recovery_state'].get('halt')
    with owned.manager.get_new_session() as session:
        assert session.query(Order).count() == MAX_ATTEMPTS
    event = create()
    event.order_id = 'queued-0'
    event.price = Decimal('100')
    owned.recorder._did_create_order(MarketEvent.BuyOrderCreated.value, owned.market, event)
    intent(owned, 'after-ack')
    assert not owned.store.read()['recovery_state'].get('halt')


def test_environment_change_cannot_inherit_the_old_automatic_checkpoint(managed_native, monkeypatch):
    from hummingbot.core.bot_ownership import BotOwnership
    from hummingbot.model.runtime_journal import environment_identity
    context, exchange, recorder, transport = managed_native
    old_mode = environment_identity()['mode']
    context.owner.release()
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo' if old_mode == 'live' else 'live')
    successor = BotOwnership(context.engine, 'hummingbot')
    assert successor.try_acquire()
    try:
        assert successor.check_owner()['recovery_state']['halt']
        assert not successor.allow_new_orders
    finally:
        successor.release()


def test_positive_proof_repairs_a_pubsub_failure_before_the_recorder_transaction(managed_native):
    from hummingbot.model.trade_fill import TradeFill
    context, exchange, recorder, transport = managed_native
    status = dict(clOrdId='auto-order', ordId='venue-auto', instId='BTC-USDT', side='buy', ordType='post_only',
                  px='100', sz='.1', accFillSz='.1', uTime='1700000001000', state='filled')
    trade = dict(tradeId='fill-auto', ordId='venue-auto', instId='BTC-USDT', side='buy',
                 fillSz='.1', fillPx='100', fee='-.01', feeCcy='USDT', ts='1700000001000')
    with patch.object(exchange, '_request_order_update', AsyncMock(return_value={'code': '0', 'data': [status]})), \
            patch.object(exchange, '_request_order_fills', AsyncMock(return_value={'code': '0', 'data': [trade]})), \
            patch.object(recorder._fill_order_forwarder, '_to_function', side_effect=ValueError('before-session fault')):
        context.loop.run_until_complete(context.owner.automatic_recovery.step(
            SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager), force=True))
    with context.manager.get_new_session() as session:
        saved = session.query(TradeFill).one()
        assert saved.amount == Decimal('.1') and saved.trade_fee['flat_fees'][0]['amount'] == '0.01'
    assert context.manager.persistence_healthy and context.owner.allow_new_orders
    assert not context.store.read()['recovery_state'].get('halt') and transport.call.await_count == 1


def executor_info(identity, side='BUY', amount='.1', price='100', fee='.01'):
    config = PositionExecutorConfig(id=identity, timestamp=1700000000, connector_name='okx',
                                    trading_pair='BTC-USDT', side=TradeType[side],
                                    amount=Decimal(amount), entry_price=Decimal(price), controller_id='maker')
    return ExecutorInfo(id=identity, timestamp=config.timestamp, type=config.type, status=RunnableStatus.TERMINATED,
                        close_type=CloseType.POSITION_HOLD, close_timestamp=1700000001000, config=config,
                        net_pnl_pct=Decimal(0), net_pnl_quote=Decimal(0), cum_fees_quote=Decimal(fee),
                        filled_amount_quote=Decimal(amount) * Decimal(price), is_active=False, is_trading=False,
                        controller_id='maker', custom_info={'held_position_orders': [{
                            'client_order_id': identity + '-order', 'trade_type': side,
                            'executed_amount_base': amount,
                            'executed_amount_quote': str(Decimal(amount) * Decimal(price)),
                            'cumulative_fee_paid_quote': fee}]})


def orchestrator():
    strategy = SimpleNamespace(controllers={'maker': object()}, markets={'okx': {'BTC-USDT'}},
                               connectors={}, current_timestamp=1700000002, market_data_provider=MagicMock(),
                               config=SimpleNamespace(mm_drawdown_scope={
                                   'maker': SimpleNamespace(connector_name='okx', trading_pair='BTC-USDT')}))
    strategy.market_data_provider.get_price_by_type.return_value = Decimal(110)
    return ExecutorOrchestrator(strategy)


@pytest.mark.parametrize('drawdown', [True, False])
def test_held_transfer_is_durable_before_executor_can_be_retired(owned, drawdown):
    runtime = orchestrator()
    info = executor_info('first')
    if not drawdown:
        runtime.strategy.config.mm_drawdown_scope = None
        info.config.mm_session_id = 'managed-without-drawdown'
        info.config.mm_generation = 0
        from test.integration.postgres.test_recorder import fill

        from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount
        from hummingbot.core.event.events import MarketEvent
        owned.recorder._did_fill_order(MarketEvent.OrderFilled.value, owned.market,
                                       fill(order_id='first-order', amount=Decimal('.1'), price=Decimal('100'),
                                            trade_fee=AddedToCostTradeFee(flat_fees=[TokenAmount('USDT', Decimal('.01'))])))
    runtime.active_executors['maker'] = [SimpleNamespace(config=info.config, executor_info=info)]
    runtime._update_positions_from_done_executors({'maker': [info]})
    # Simulate process loss here: neither explicit Stop nor store_all_positions ran.
    with owned.engine.connect() as connection:
        position = connection.execute(select(Position)).mappings().one()
        executor = connection.execute(select(Executors)).mappings().one()
    assert position['amount'] == Decimal('.1')
    assert position['cum_fees_quote'] == Decimal('.01')
    assert executor['id'] == 'first'
    restarted = orchestrator()
    assert restarted.positions_held['maker'][0].net_amount_base == Decimal('.1')
    # A repeated terminal event after a commit whose acknowledgement was lost must
    # not add its quantity/fees to the already-restored hold a second time.
    restarted.active_executors['maker'] = [SimpleNamespace(config=info.config, executor_info=info)]
    restarted._update_positions_from_done_executors({'maker': [info]})
    assert restarted.positions_held['maker'][0].net_amount_base == Decimal('.1')


@pytest.mark.parametrize('missing', ['fill', 'order'])
def test_managed_hold_cannot_certify_ram_execution_without_durable_financial_evidence(managed_native, missing):
    from hummingbot.model.order import Order
    from hummingbot.model.runtime_journal import RuntimeJournal
    context, _, recorder, _ = managed_native
    runtime = orchestrator()
    info = executor_info('auto' if missing == 'fill' else 'missing')
    info.config.mm_session_id, info.config.mm_generation = 'mm-auto', 0
    runtime.active_executors['maker'] = [SimpleNamespace(config=info.config, executor_info=info)]
    # PubSub can update native RAM before a recorder callback fails. A healthy
    # persistence latch alone cannot certify this nonzero native execution.
    assert context.manager.persistence_healthy
    with pytest.raises(ValueError, match='[Ff]ill coverage|[Dd]urable order'):
        runtime._update_positions_from_done_executors({'maker': [info]})
    assert not recorder.get_all_positions() and not runtime.positions_held['maker']
    with context.manager.get_new_session() as db:
        assert not db.get(Order, 'auto-order').position_applied
        assert not db.query(RuntimeJournal).filter_by(kind='hold').first()


def test_native_transfer_order_preserves_basis_across_a_crash(owned):
    runtime = orchestrator()
    infos = [executor_info('buy-a', amount='1', price='100'),
             executor_info('sell', side='SELL', amount='.5', price='110'),
             executor_info('buy-b', amount='.5', price='120')]
    runtime.active_executors['maker'] = [SimpleNamespace(config=i.config, executor_info=i) for i in infos]
    for info in infos:
        runtime._update_positions_from_done_executors({'maker': [info]})
    restarted = orchestrator()
    held = restarted.positions_held['maker'][0]
    assert held.net_amount_base == Decimal('1')
    assert held.avg_entry_price == Decimal('110')
    assert held.realized_pnl_quote == Decimal('5')
    assert held.cum_fees_quote == Decimal('.03')


@pytest.mark.parametrize('perpetual', [False, True], ids=['spot', 'swap'])
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('source', ['rest', 'websocket'])
def test_stale_zero_cancel_cannot_retire_a_partially_filled_order(owned, perpetual, side, source):
    from hummingbot.core.data_type.in_flight_order import OrderState, OrderUpdate
    from hummingbot.model.order import Order
    from hummingbot.model.trade_fill import TradeFill

    with contextmanager(managed_native.__wrapped__)(owned, perpetual=perpetual, side=side) as native:
        context, exchange, recorder, transport = native
        order = exchange.in_flight_orders['auto-order']
        raw = dict(clOrdId=order.client_order_id, ordId='123', instId='BTC-USDT-SWAP' if perpetual else 'BTC-USDT',
                   side=side.name.lower(), posSide=('long' if side == TradeType.BUY else 'short') if perpetual else 'net',
                   ordType='post_only', px='100', sz='10' if perpetual else '.1', accFillSz='4' if perpetual else '.04',
                   cTime='1700000000000', uTime='1700000001000', state='canceled', tdMode='cross' if perpetual else 'cash')
        old = dict(raw, accFillSz='0', uTime='1700000000500')
        fill = dict(tradeId='late', ordId='123', instId=raw['instId'], side=raw['side'], posSide=raw['posSide'],
                    fillSz=raw['accFillSz'], fillPx='100', fee='-.01', feeCcy='USDT', ts=raw['uTime'])

        def notify(row):
            update = OrderUpdate(order.trading_pair, int(row['uTime']) / 1000, OrderState.CANCELED,
                                 order.client_order_id, '123', {'venue_order': row, 'venue_update_ms': int(row['uTime'])})
            context.loop.run_until_complete(exchange._order_tracker.process_order_update(update))

        with patch.object(exchange, '_request_order_update', AsyncMock()) as status, \
                patch.object(exchange, '_request_order_fills', AsyncMock()) as trades:
            status.side_effect = [dict(code='0', data=[row]) for row in (raw if source == 'rest' else old, old)]
            trades.return_value = dict(code='0', data=[])
            if source == 'rest':
                core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
                context.loop.run_until_complete(context.owner.automatic_recovery.step(core, force=True))
            else:
                notify(raw)
            assert not getattr(order, '_managed_terminal_proved', False)
            assert order.client_order_id in exchange.in_flight_orders
            status.side_effect = None
            status.return_value = dict(code='0', data=[old])
            notify(old)  # A later poll must not bypass the pending proof via the zero-fill fast path.
            assert order._terminal_proof_pending and order.client_order_id in exchange.in_flight_orders
            with context.manager.get_new_session() as db:
                assert db.get(Order, order.client_order_id).last_status != 'OrderCancelled'
                assert not db.query(TradeFill).count()
            status.return_value = dict(code='0', data=[raw])
            trades.return_value = dict(code='0', data=[fill])
            notify(raw)
        assert order.current_state == OrderState.CANCELED and order.executed_amount_base == Decimal('.04')
        with context.manager.get_new_session() as db:
            assert db.get(Order, order.client_order_id).last_status == 'OrderCancelled'
            assert db.query(TradeFill).one().amount == Decimal('.04')
        assert transport.call.await_count == 1 and not context.store.read()['recovery_state'].get('halt')


def test_cancel_terminal_waits_for_the_complete_fill_set_then_persists_before_retiring(managed_native):
    from hummingbot.core.data_type.in_flight_order import OrderState, OrderUpdate
    from hummingbot.model.trade_fill import TradeFill
    context, exchange, recorder, transport = managed_native
    order = exchange.in_flight_orders['auto-order']
    raw = dict(clOrdId='auto-order', ordId='venue-auto', instId='BTC-USDT', side='buy',
               ordType='post_only', px='100', sz='.1', accFillSz='.04', uTime='1700000001000', state='canceled')
    fill = dict(tradeId='cancel-fill', ordId='venue-auto', instId='BTC-USDT', side='buy',
                fillSz='.04', fillPx='100', fee='-.01', feeCcy='USDT', ts='1700000001000')
    terminal = OrderUpdate('BTC-USDT', 1700000001, OrderState.CANCELED, 'auto-order', 'venue-auto', {'venue_order': raw})
    with patch.object(exchange, '_request_order_update', AsyncMock(return_value={'code': '0', 'data': [raw]})), \
            patch.object(exchange, '_request_order_fills', AsyncMock(return_value={'code': '0', 'data': []})):
        context.loop.run_until_complete(exchange._order_tracker.process_order_update(terminal))
    assert not order.is_done and 'auto-order' in exchange.in_flight_orders
    with patch.object(exchange, '_request_order_update', AsyncMock(return_value={'code': '0', 'data': [raw]})), \
            patch.object(exchange, '_request_order_fills', AsyncMock(return_value={'code': '0', 'data': [fill]})):
        context.loop.run_until_complete(exchange._order_tracker.process_order_update(terminal))
    assert order.current_state == OrderState.CANCELED and order.executed_amount_base == Decimal('.04')
    with context.manager.get_new_session() as session:
        saved = session.query(TradeFill).one()
        assert saved.amount == Decimal('.04') and Decimal(saved.trade_fee['flat_fees'][0]['amount']) == Decimal('.01')
    assert not context.store.read()['recovery_state'].get('halt')
    assert not context.owner.terminal_tasks


def test_complete_private_zero_cancel_keeps_the_fast_path_without_extra_rest(managed_native):
    from hummingbot.core.data_type.in_flight_order import OrderState, OrderUpdate
    context, exchange, recorder, transport = managed_native
    raw = dict(clOrdId='auto-order', ordId='venue-auto', instId='BTC-USDT', side='buy',
               ordType='post_only', px='100', sz='.1', accFillSz='0', uTime='1700000001000', state='canceled')
    terminal = OrderUpdate('BTC-USDT', 1700000001, OrderState.CANCELED, 'auto-order', 'venue-auto', {'venue_order': raw})
    loop_thread = threading.get_ident()
    owner_reads = []

    def capture(connection, cursor, statement, parameters, execution_context, executemany):
        if 'AS backend_pid' in statement or 'AS owner_present' in statement:
            owner_reads.append(threading.get_ident())

    event.listen(context.engine, 'before_cursor_execute', capture)
    try:
        with patch.object(exchange, '_request_order_update', AsyncMock(side_effect=AssertionError('Unexpected REST read'))):
            context.loop.run_until_complete(exchange._order_tracker.process_order_update(terminal))
    finally:
        event.remove(context.engine, 'before_cursor_execute', capture)
    assert len(owner_reads) == 1 and owner_reads[0] != loop_thread
    assert 'auto-order' not in exchange.in_flight_orders
    assert not context.store.read()['recovery_state'].get('halt')


def test_terminal_update_can_retry_after_postgres_pool_exhaustion(managed_native, caplog):
    from hummingbot.core.data_type.in_flight_order import OrderState, OrderUpdate

    context, exchange, _, _ = managed_native
    order = exchange.in_flight_orders['auto-order']
    raw = dict(clOrdId='auto-order', ordId='venue-auto', instId='BTC-USDT', side='buy',
               ordType='post_only', px='100', sz='.1', accFillSz='0', uTime='1700000001000', state='canceled')
    update = OrderUpdate('BTC-USDT', 1700000001, OrderState.CANCELED, 'auto-order', 'venue-auto', {'venue_order': raw})
    with patch.object(exchange, '_request_order_update', AsyncMock(side_effect=AssertionError('Unexpected REST read'))) as read:
        with ExitStack() as stack:
            pool = context.engine.pool
            for _ in range(pool.size() - pool.checkedout()):
                stack.enter_context(context.engine.connect())
            context.loop.run_until_complete(exchange._order_tracker.process_order_update(update))
        assert not order.is_done and order._terminal_proof_pending
        assert not context.owner.lost and not context.owner.terminal_tasks
        assert 'Terminal order evidence pending' in caplog.text
        assert 'Unhandled error in background task' not in caplog.text
        context.loop.run_until_complete(exchange._order_tracker.process_order_update(update))
        read.assert_not_awaited()
    assert order.current_state is OrderState.CANCELED and not order._terminal_proof_pending
    assert not context.store.read()['recovery_state'].get('halt')


@pytest.mark.parametrize('arrival', ['before_read', 'during_read', 'before_write', 'late_partial', 'sparse'])
def test_newer_fill_observation_blocks_stale_cancel(managed_native, arrival):
    from hummingbot.core.data_type.in_flight_order import OrderState, OrderUpdate

    context, exchange, _, _ = managed_native
    order = exchange.in_flight_orders['auto-order']
    order.update_exchange_order_id('123')
    raw = dict(clOrdId='auto-order', ordId='123', instId='BTC-USDT', side='buy', tdMode='cash',
               ordType='post_only', px='100', sz='.1', accFillSz='0', uTime='1700000001000', state='canceled')
    partial = arrival in ('before_read', 'late_partial', 'sparse')
    stamp = 1700000000500 if arrival == 'late_partial' else 1700000002000
    newer = dict(raw, accFillSz='.04', uTime=str(stamp), state='partially_filled' if partial else 'canceled')
    if arrival == 'sparse':
        del newer['px'], newer['sz']
    signal = OrderUpdate('BTC-USDT', stamp / 1000, OrderState.PARTIALLY_FILLED if partial else OrderState.CANCELED,
                         'auto-order', '123', {'venue_order': newer, 'venue_update_ms': stamp})
    cancel = OrderUpdate('BTC-USDT', 1700000001, OrderState.CANCELED, 'auto-order', '123',
                         {'venue_order': raw} if arrival == 'before_write' else None)
    tracker = exchange._order_tracker
    apply_update = tracker._apply_native_order_update

    async def write(*args):
        if arrival == 'before_write':
            await tracker.process_order_update(signal)
        await apply_update(*args)

    async def read(*args, **kwargs):
        if arrival == 'during_read' or arrival == 'late_partial' and status.await_count == 2:
            await tracker.process_order_update(signal)
        return {'code': '0', 'data': [raw]}

    async def run():
        if arrival in ('before_read', 'sparse'):
            await tracker.process_order_update(signal)
        await tracker.process_order_update(cancel)

    with patch.object(tracker, '_apply_native_order_update', write), \
            patch.object(exchange, '_request_order_update', AsyncMock(side_effect=read)) as status, \
            patch.object(exchange, '_request_order_fills', AsyncMock(return_value={'code': '0', 'data': []})):
        context.loop.run_until_complete(run())
    assert order.client_order_id in exchange.in_flight_orders and order._terminal_proof_pending
    assert not getattr(order, '_managed_terminal_proved', False)
    assert status.await_count <= 2
    assert not context.store.read()['recovery_state'].get('halt')


def test_duplicate_terminal_messages_share_one_inflight_proof(managed_native):
    from hummingbot.core.data_type.in_flight_order import OrderState, OrderUpdate
    context, exchange, recorder, transport = managed_native
    entered, release = asyncio.Event(), asyncio.Event()
    raw = dict(clOrdId='auto-order', ordId='venue-auto', instId='BTC-USDT', side='buy',
               ordType='post_only', px='100', sz='.1', accFillSz='0', uTime='1700000001000', state='canceled')

    async def read(*args, **kwargs):
        entered.set()
        await release.wait()
        return {'code': '0', 'data': [raw]}

    async def run():
        update = OrderUpdate('BTC-USDT', 1700000001, OrderState.CANCELED, 'auto-order', 'venue-auto')
        first = exchange._order_tracker.process_order_update(update)
        await entered.wait()
        second = exchange._order_tracker.process_order_update(update)
        await asyncio.sleep(0)
        try:
            assert exchange._request_order_update.await_count == 1, 'Duplicate terminal event started another REST proof'
        finally:
            release.set()
            await asyncio.gather(first, second)
    with patch.object(exchange, '_request_order_update', AsyncMock(side_effect=read)), \
            patch.object(exchange, '_request_order_fills', AsyncMock(return_value={'code': '0', 'data': []})):
        context.loop.run_until_complete(run())
    assert not context.owner.terminal_tasks


def test_terminal_proofs_bound_concurrent_venue_reads(managed_native):
    from hummingbot.core import automatic_recovery as module
    from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, OrderUpdate
    context, exchange, recorder, transport = managed_native
    started, release = asyncio.Event(), asyncio.Event()
    active, peak = 0, 0

    async def proof(connector, order, **options):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if active == 3:
            started.set()
        try:
            await release.wait()
            return OrderUpdate(order.trading_pair, 1700000001, OrderState.CANCELED, order.client_order_id), []
        finally:
            active -= 1

    async def run():
        tasks = []
        for index in range(6):
            order = InFlightOrder.from_json(exchange.in_flight_orders['auto-order'].to_json())
            order.client_order_id = 'bounded-' + str(index)
            update = OrderUpdate(order.trading_pair, 1700000001, OrderState.CANCELED, order.client_order_id)
            tasks.append(asyncio.create_task(context.owner.automatic_recovery.terminal_update(exchange, order, update)))
        try:
            await asyncio.wait_for(started.wait(), 3)
            assert peak == 3, 'Terminal proofs exceeded their bounded concurrency'
        finally:
            release.set()
            await asyncio.gather(*tasks)
    with patch.object(module, 'read_order_proof', proof):
        context.loop.run_until_complete(run())
    assert not context.owner.terminal_tasks
