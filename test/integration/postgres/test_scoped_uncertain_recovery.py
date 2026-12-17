"""A busy venue cannot grant duplicate authority or stop funded cash reduction."""
import asyncio
import threading
import time
from decimal import Decimal
from test.integration.postgres.test_automatic_recovery import managed_native as managed_native_fixture
from test.integration.postgres.test_ownership import owned as owned_fixture
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from aiohttp import ClientPayloadError
from sqlalchemy import event, text
from sqlalchemy.exc import TimeoutError as PoolTimeout

from hummingbot.connector.okx_account_observations import confirmed_currency_ms
from hummingbot.connector.okx_order_status import OKXOrderNotFoundError
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder
from hummingbot.core.order_submission_guard import MarketReadinessBlocked, SubmissionBlocked

managed_native = managed_native_fixture
base_owned = owned_fixture


@pytest.fixture
def owned(base_owned):
    base_owned.owner.scoped_recovery_enabled = True
    return base_owned


def observe_cash(exchange, asset, amount, observed_at, *, native_ms=None):
    with patch('hummingbot.connector.okx_account_observations.time') as clock:
        clock.time.return_value = observed_at
        exchange._update_balance_from_details(dict(
            ccy=asset, cashBal=amount, eq=amount, availEq=amount, availBal=amount, frozenBal='0',
            uTime=str(int(observed_at * 1000) if native_ms is None else native_ms)))


def isolate(context, exchange, recorder, *, btc_balance='.5'):
    from hummingbot.connector.markets_recorder import MarketsRecorder
    MarketsRecorder._shared_instance = recorder
    context.owner.scoped_recovery_enabled = True
    context.owner.automatic_recovery.status['cold_recovery_supported'] = True
    context.owner._mutate_recovery(lambda state: state.update(spot_outflow={
        'policy': {'max_net_outflow_quote': '50'}}))
    exchange._account_available_balances['BTC'] = Decimal(btc_balance)
    assert context.owner.automatic_recovery.pause('auto-order')
    # Admission compares this synthetic snapshot to the PostgreSQL clock.
    observed_at = float(context.owner.check_owner()['database_now'])
    observe_cash(exchange, 'BTC', btc_balance, observed_at)
    return observed_at


def assert_wallet_gate(owner, exchange):
    # The same wallet and reservation must yield the same decision after handoff.
    candidate = InFlightOrder('wallet-check', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.SELL,
                              Decimal('.1'), time.time(), Decimal('100'))
    # These are two distinct venue changes, even when the database reads
    # share a millisecond. Keep the receipt clock on real database time.
    native_ms = confirmed_currency_ms(exchange, 'BTC')
    assert native_ms is not None
    for available in ('.01', '.5'):
        now = float(owner.check_owner()['database_now'])
        native_ms = max(native_ms + 1, int(now * 1000))
        with patch('hummingbot.connector.okx_account_observations.time') as clock:
            clock.time.return_value = now
            exchange._update_balance_from_details(dict(
                ccy='BTC', cashBal='.5', eq='.5', availEq='.5', availBal=available,
                frozenBal=str(Decimal('.5') - Decimal(available)), uTime=str(native_ms)))
        if available == '.01':
            with pytest.raises(MarketReadinessBlocked, match='uncertain_base_reserved'):
                owner.automatic_recovery.authorize_isolated_order(exchange, candidate)
        else:
            owner.automatic_recovery.authorize_isolated_order(exchange, candidate)


def test_busy_order_keeps_reservation_and_does_not_close_all_admission(managed_native):
    context, exchange, recorder, transport = managed_native
    isolate(context, exchange, recorder)
    recovery = context.owner.automatic_recovery
    assert recovery.isolated and context.owner.allow_new_orders
    order = InFlightOrder('independent-sell', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.SELL,
                          Decimal('.1'), time.time(), Decimal('100'))
    recovery.authorize_isolated_order(exchange, order)
    with pytest.raises(MarketReadinessBlocked):
        order.trade_type = TradeType.BUY
        recovery.authorize_isolated_order(exchange, order)
    assert exchange.in_flight_orders['auto-order'].exchange_order_id is None
    assert transport.call.await_count == 1
    assert not context.store.read()['recovery_state'].get('halt')


def test_not_found_keeps_isolation_and_positive_proofs_never_resend(managed_native):
    context, exchange, recorder, transport = managed_native
    isolate(context, exchange, recorder)
    recovery = context.owner.automatic_recovery
    with patch.object(exchange, '_request_order_update', AsyncMock(side_effect=OKXOrderNotFoundError('51603'))), \
            patch.object(exchange, '_request_recovery_order_history', AsyncMock(return_value={'code': '0', 'data': []})):
        context.loop.run_until_complete(recovery.step(SimpleNamespace(markets_recorder=recorder,
                                                                      trade_fill_db=context.manager), force=True))
    assert recovery.isolated and recovery.active and context.owner.allow_new_orders
    assert recovery.status['operator_required'] is False
    assert recovery.next_poll > time.monotonic()
    assert transport.call.await_count == 1
    assert exchange.in_flight_orders['auto-order'].exchange_order_id is None


@pytest.mark.parametrize('rotation_order', [TradeType.BUY, TradeType.SELL], ids=['buy', 'sell'], indirect=True)
@pytest.mark.parametrize('older', [False, True], ids=['matching-creation', 'reused-id-before-creation'])
def test_positive_spot_history_replay_settles_only_the_matching_attempt(rotation_order, older):
    from hummingbot.model.order import Order
    from hummingbot.model.runtime_journal import SubmissionAttempt
    from hummingbot.model.trade_fill import TradeFill

    context, exchange, recorder, transport = rotation_order
    isolate(context, exchange, recorder)
    recovery = context.owner.automatic_recovery
    order = exchange.in_flight_orders['auto-order']
    side = order.trade_type.name.lower()
    stamp = str(int(order.creation_timestamp * 1000) - (15000 if older else 0))
    history = dict(clOrdId='auto-order', ordId='venue-auto', instId='BTC-USDT', side=side,
                   ordType='post_only', px='100', sz='.1', tdMode='cash', state='filled', accFillSz='.1',
                   cTime=stamp, uTime=stamp)
    fill = dict(tradeId='fill-auto', ordId='venue-auto', instId='BTC-USDT', side=side,
                fillSz='.1', fillPx='100', fee='-.01', feeCcy='USDT', ts=stamp)
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    with patch.object(exchange, '_request_order_update', AsyncMock(side_effect=OKXOrderNotFoundError('51603'))), \
            patch.object(exchange, '_request_recovery_order_history', AsyncMock(return_value={'code': '0', 'data': [history]})), \
            patch.object(context.owner, '_open_orders', AsyncMock(return_value=[])) as pending, \
            patch.object(exchange, '_request_order_fills', AsyncMock(return_value={'code': '0', 'data': [fill]})):
        context.loop.run_until_complete(recovery.step(core, force=True))
        context.loop.run_until_complete(recovery.step(core, force=True))
    assert pending.await_count == int(older)
    with context.manager.get_new_session() as db:
        saved = db.get(Order, order.client_order_id)
        assert saved.creation_pending is older
        assert saved.exchange_order_id == (None if older else history['ordId'])
        assert db.get(SubmissionAttempt, order.client_order_id).state == ('uncertain' if older else 'terminal')
        assert db.query(TradeFill).count() == (0 if older else 1)
    assert recovery.isolated is older
    assert transport.call.await_count == 1


def test_stop_and_persistence_failure_never_become_scoped_authority(managed_native):
    context, exchange, recorder, _ = managed_native
    isolate(context, exchange, recorder)
    order = InFlightOrder('sell', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.SELL,
                          Decimal('.1'), time.time(), Decimal('100'))
    context.manager.persistence_healthy = False
    with pytest.raises(Exception):
        context.owner.automatic_recovery.authorize_isolated_order(exchange, order)
    context.manager.persistence_healthy = True
    with context.engine.begin() as db:
        db.execute(text("update bot_state set desired_state='stopped',control_version=control_version+1"))
    with pytest.raises(Exception):
        context.owner.automatic_recovery.authorize_isolated_order(exchange, order)


@pytest.mark.parametrize('rotation_order', [TradeType.BUY, TradeType.SELL], ids=['buy', 'sell'], indirect=True)
def test_cold_restore_returns_with_unknown_reservation_instead_of_waiting_forever(rotation_order):
    import asyncio

    from hummingbot.core.bot_ownership import BotOwnership, OwnershipLost
    from hummingbot.core.order_submission_guard import install_guard
    from hummingbot.model.order import Order
    from hummingbot.model.runtime_journal import SubmissionAttempt

    context, exchange, recorder, transport = rotation_order
    isolate(context, exchange, recorder)
    assert_wallet_gate(context.owner, exchange)
    started = time.time() - 360
    context.owner._mutate_recovery(lambda state: state['automatic_recovery'].update(started_at=started))
    with context.engine.begin() as db:
        db.execute(text('SELECT pg_terminate_backend(:pid)'), {'pid': context.owner.backend_pid})
    with pytest.raises(OwnershipLost) as first:
        context.owner.check_owner()
    with pytest.raises(OwnershipLost) as later:
        context.owner.check_owner()
    assert later.value.reason_code == first.value.reason_code == 'ownership_database_error'
    successor = BotOwnership(context.engine, 'hummingbot', scoped_recovery=True)
    assert successor.try_acquire()
    try:
        install_guard(successor)
        asyncio.run(successor.prepare(1, 'test.yml'))
        successor.connectors = {'okx': exchange}
        core = attached_core(context, exchange, recorder)
        recovery = successor.automatic_recovery

        async def restore_and_poll():
            await asyncio.wait_for(recovery.restore(core), 2)
            recovery.attach_quarantined_entries(core)
            executor, = core.strategy.executor_orchestrator.active_executors['maker']
            try:
                order = exchange.in_flight_orders['auto-order']
                assert executor._open_order.order is order and executor.config.side == order.trade_type
                await recovery.step(core, force=True)
            finally:
                executor.stop()

        with patch.object(exchange, '_request_order_update', AsyncMock(side_effect=OKXOrderNotFoundError('51603'))), \
                patch.object(exchange, '_request_recovery_order_history', AsyncMock(return_value={'code': '0', 'data': []})):
            context.loop.run_until_complete(restore_and_poll())
        assert recovery.isolated
        assert_wallet_gate(successor, exchange)
        status = recovery.status
        assert status['started_at'] <= started
        assert status['operator_required'] and status['order_id'] == 'auto-order'
        assert status['reserved_quote_worst_case'] == context.owner.automatic_recovery.status['reserved_quote_worst_case']
        assert status['reserved_base'] == context.owner.automatic_recovery.status['reserved_base']
        assert not context.store.read()['recovery_state'].get('halt')
        # Returning from restore is not terminal proof or permission to repeat POST.
        with context.manager.get_new_session() as db:
            assert db.get(Order, 'auto-order').creation_pending
            assert db.get(SubmissionAttempt, 'auto-order').state == 'uncertain'
        assert 'auto-order' in exchange.in_flight_orders and transport.call.await_count == 1
    finally:
        successor.release()
        install_guard(context.owner)


@pytest.mark.parametrize('rotation_order', [TradeType.BUY, TradeType.SELL], ids=['buy', 'sell'], indirect=True)
@pytest.mark.parametrize('changed_after_auth', [
    False, True, 'payload', 'stale_balance', 'fee', 'bound', 'stop', 'risk', 'key', 'binding',
    'cash_during_marker', 'frozen_during_marker', 'invalid_during_marker',
    'undated_during_marker', 'high_last_during_marker', 'low_last_during_marker',
    'aged_during_marker', 'renewed_during_marker', 'expired_during_marker',
])
def test_native_sell_rechecks_reservations_after_auth_before_transport(rotation_order, changed_after_auth, monkeypatch):
    import asyncio
    import json
    from test.integration.postgres.test_automatic_recovery import executor_info
    from test.integration.postgres.test_performance import queries

    from hummingbot.core.order_submission_guard import session_order_scope
    from hummingbot.model.exchange_credential import ExchangeCredential
    from hummingbot.model.order import Order

    context, exchange, recorder, transport = rotation_order
    isolate(context, exchange, recorder)
    rest = exchange._web_assistants_factory.get_rest_assistant
    # The fixture supplies this same authenticated assistant to native _create_order.
    assistant = context.loop.run_until_complete(rest())
    response = transport.call.return_value
    response.status = 200
    response.json = AsyncMock(return_value={'code': '0', 'data': [{'clOrdId': 'safe-sell', 'ordId': 'venue-sell', 'sCode': '0'}]})
    response.text = AsyncMock(return_value=json.dumps({'code': '0', 'data': [{'clOrdId': 'safe-sell', 'ordId': 'venue-sell', 'sCode': '0'}]}))
    original = assistant._auth.rest_authenticate

    async def authenticate(request):
        request = await original(request)
        if changed_after_auth is True:
            exchange._account_available_balances['BTC'] = Decimal('0')
        elif changed_after_auth == 'payload':
            body = json.loads(request.data)
            body['side'] = 'buy'
            request.data = json.dumps(body)
        elif changed_after_auth == 'stale_balance':
            exchange.account_balance_observations['BTC']['observed_at'] -= 10
        elif changed_after_auth == 'fee':
            from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount
            exchange.get_fee = lambda *args, **kwargs: AddedToCostTradeFee(flat_fees=[TokenAmount('BTC', Decimal('1'))])
        elif changed_after_auth == 'bound':
            context.owner._mutate_recovery(lambda state: state['spot_outflow']['policy'].update(max_net_outflow_quote='1'))
        elif changed_after_auth == 'stop':
            with context.engine.begin() as db:
                db.execute(text("UPDATE bot_state SET desired_state='stopped',control_version=control_version+1"))
        elif changed_after_auth == 'risk':
            context.owner.require_recovery('drawdown_controller_limit')
        elif changed_after_auth == 'key':
            exchange.okx_api_key = 'changed-account-key'
        elif changed_after_auth == 'binding':
            with context.engine.begin() as db:
                db.execute(ExchangeCredential.__table__.insert().values(
                    bot_id=context.store.bot_id, exchange='okx', connector='okx', environment='live',
                    account_id='www:changed-account', version=1, state='active', envelope={'test': True},
                    changed_by='test', changed_at=text('clock_timestamp()')))
        return request

    config = executor_info('sale').config.model_copy(update={
        'side': TradeType.SELL, 'mm_session_id': 'mm-auto', 'mm_generation': 0, 'level_id': 'sell_0'})

    async def create():
        with session_order_scope('mm-auto', 0, level_id=config.level_id, executor=config.model_dump(mode='json')):
            await exchange._create_order(TradeType.SELL, 'safe-sell', 'BTC-USDT', Decimal('.1'),
                                         OrderType.LIMIT_MAKER, Decimal('100'))
        await asyncio.sleep(0)

    if isinstance(changed_after_auth, str) and changed_after_auth.endswith('_during_marker'):
        commit = context.owner._record_send_attempt

        async def interrupt(identity, payload, deadline, prepared, authority, *args):
            await commit(identity, payload, deadline, prepared, authority, *args)
            private_amounts = {
                'invalid_during_marker': ['NaN'], 'undated_during_marker': ['NaN'],
                'high_last_during_marker': ['.01', '.5'], 'low_last_during_marker': ['.5', '.01'],
            }
            if changed_after_auth in private_amounts:
                from hummingbot.connector.okx_account_observations import apply_private_account_update
                stamp = str(exchange.balance_observation_times['BTC'][0] + 1)
                if changed_after_auth == 'undated_during_marker':
                    stamp = ''
                with patch('hummingbot.connector.okx_account_observations.time') as clock:
                    clock.time.return_value = float(authority['database_now'])
                    apply_private_account_update(exchange, dict(uTime=stamp, details=[
                        dict(ccy='BTC', cashBal='.5', eq='.5', availEq='.5', availBal=value, frozenBal='0', uTime=stamp)
                        for value in private_amounts[changed_after_auth]]))
                return
            if changed_after_auth == 'frozen_during_marker':
                # Equity stays unchanged, but only .01 BTC remains spendable.
                with patch('hummingbot.connector.okx_account_observations.time') as clock:
                    clock.time.return_value = float(authority['database_now'])
                    exchange._update_balance_from_details(dict(
                        ccy='BTC', cashBal='.5', eq='.5', availEq='.5', availBal='.01', frozenBal='.49',
                        uTime=str(exchange.balance_observation_times['BTC'][0] + 1)))
                return
            if changed_after_auth == 'cash_during_marker':
                exchange._account_available_balances['BTC'] = Decimal('0')
                return
            # Advance only the owner's clock. The balance may age or be
            # refreshed by the account stream while the marker is in flight.
            elapsed = 7 if changed_after_auth == 'expired_during_marker' else 2
            clock = Mock(wraps=time)
            clock.monotonic.side_effect = lambda: time.monotonic() + elapsed
            monkeypatch.setattr('hummingbot.core.bot_ownership.time', clock)
            observed = -4 if changed_after_auth == 'aged_during_marker' else elapsed - 1
            exchange.account_balance_observations['BTC']['observed_at'] = float(authority['database_now']) + observed

        monkeypatch.setattr(context.owner, '_record_send_attempt', interrupt)

    recovery = context.owner.automatic_recovery
    authorize = recovery.authorize_isolated_order
    validation_reads = []

    def record_validation(*args, **kwargs):
        with queries(context.engine) as statements:
            try:
                return authorize(*args, **kwargs)
            finally:
                validation_reads.append(statements)

    with (patch.object(assistant._auth, 'rest_authenticate', authenticate),
          patch.object(recovery, 'authorize_isolated_order', record_validation), queries(context.engine) as statements):
        context.loop.run_until_complete(create())
    allowed = changed_after_auth in (False, 'renewed_during_marker')
    assert transport.call.await_count == (2 if allowed else 1)
    if allowed:
        assert [len(reads) for reads in validation_reads] == [0, 0, 0]
        authority = [sql for sql in statements if 'pg_locks' in sql and 'AS pending_intents' in sql]
        assert len(authority) == 2
        assert all('submission_attempts' in sql and 'exchange_credentials' in sql for sql in authority)
    with context.manager.get_new_session() as db:
        original_order = db.get(Order, 'auto-order')
        assert original_order.creation_pending and original_order.exchange_order_id is None
        sale = db.get(Order, 'safe-sell')
        assert sale is not None
        assert sale.exchange_order_id == ('venue-sell' if allowed else None)
    state = context.store.read()['recovery_state']
    assert bool(state.get('halt')) is (changed_after_auth == 'risk')
    if changed_after_auth == 'risk':
        assert state['reason'] == 'drawdown_controller_limit'


def attached_core(context, exchange, recorder):
    from controllers.market_making.life_mm import LifeMMController
    from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator
    from hummingbot.strategy_v2.executors.position_executor.data_types import PositionExecutorConfig

    class Controller:
        _entry_account_covers_fill = LifeMMController._entry_account_covers_fill

    attempt = context.owner.automatic_recovery._pending()[0]
    config = PositionExecutorConfig.model_validate(attempt['context']['executor'])
    controller = Controller()
    controller.config = config.model_copy(update={'max_data_age_seconds': 5})
    controller.market_data_provider = SimpleNamespace(time=time.time, get_connector_with_fallback=lambda _: exchange)
    strategy = SimpleNamespace(config=SimpleNamespace(mm_drawdown_scope=None), connectors={'okx': exchange},
                               controllers={'maker': controller}, current_timestamp=time.time(), markets={'okx': {'BTC-USDT'}},
                               market_data_provider=SimpleNamespace(time=time.time, get_price_by_type=lambda *args: Decimal('100')),
                               buy=Mock(), sell=Mock())
    strategy.executor_orchestrator = ExecutorOrchestrator(strategy)
    return SimpleNamespace(strategy=strategy, markets_recorder=recorder, trade_fill_db=context.manager,
                           KILL_TIMEOUT=1, cancel_outstanding_orders=AsyncMock())


def test_restored_entry_never_reposts_and_cancel_does_not_reopen_it(managed_native):
    import asyncio

    from hummingbot.core.data_type.in_flight_order import OrderState
    from hummingbot.core.event.events import OrderCancelledEvent

    context, exchange, recorder, transport = managed_native
    isolate(context, exchange, recorder)
    core = attached_core(context, exchange, recorder)

    async def observe():
        context.owner.automatic_recovery.attach_quarantined_entries(core)
        executor, = core.strategy.executor_orchestrator.active_executors['maker']
        await asyncio.sleep(.01)
        order = exchange.in_flight_orders['auto-order']
        assert executor._open_order.order is order and not order.is_done
        order.current_state = OrderState.CANCELED
        executor.process_order_canceled_event(None, exchange, OrderCancelledEvent(time.time(), 'auto-order'))
        await executor.control_task()
        executor.place_open_order()  # No old-ID or replacement POST can be synthesized.
        assert transport.call.await_count == 1
        core.strategy.buy.assert_not_called()
        core.strategy.sell.assert_not_called()
        executor.stop()
    context.loop.run_until_complete(observe())


def test_clean_shutdown_keeps_durable_unknown_intent_without_a_false_halt(managed_native):
    from hummingbot.model.order import Order
    from hummingbot.model.runtime_journal import SubmissionAttempt
    context, exchange, recorder, transport = managed_native
    isolate(context, exchange, recorder)
    before = dict(context.owner.automatic_recovery.status)
    core = attached_core(context, exchange, recorder)
    loop_thread = threading.get_ident()
    loop_ready = threading.Event()
    cohort_read = threading.Event()

    def observe_cohort(connection, cursor, statement, *args):
        if statement.lstrip().startswith('SELECT submission_attempts.order_id'):
            assert threading.get_ident() != loop_thread, 'Shutdown read the uncertainty cohort on the event loop'
            context.loop.call_soon_threadsafe(loop_ready.set)
            assert loop_ready.wait(2), 'PostgreSQL blocked the event loop during shutdown'
            cohort_read.set()

    async def initial_checkpoint(deadline):
        event.listen(context.engine, 'before_cursor_execute', observe_cohort)
        return True

    async def shutdown(**kwargs):
        assert cohort_read.is_set()
        event.remove(context.engine, 'before_cursor_execute', observe_cohort)
        assert not core.strategy.executor_orchestrator.active_executors['maker']
        await core.before_position_checkpoint({})
        await core.after_order_cancellation()
        return True

    core.shutdown = shutdown

    async def observe():
        context.owner.automatic_recovery.attach_quarantined_entries(core)
        with patch.object(exchange, '_request_order_update', AsyncMock(side_effect=OKXOrderNotFoundError('51603'))) as read:
            assert await context.owner.shutdown_core(core, after_initial_checkpoint=initial_checkpoint)
            read.assert_not_awaited()
    try:
        context.loop.run_until_complete(observe())
    finally:
        if event.contains(context.engine, 'before_cursor_execute', observe_cohort):
            event.remove(context.engine, 'before_cursor_execute', observe_cohort)
    state = context.store.read()['recovery_state']
    assert not state.get('halt') and not state.get('shutdown_incomplete') and not state['runtime_active']
    assert state['automatic_recovery']['phase'] == 'settled_stopped'
    for key in ('isolated', 'quarantined_orders', 'admission_mode', 'reserved_base', 'reserved_quote_worst_case', 'order_id'):
        assert state['automatic_recovery'][key] == before[key]
    assert not context.owner.allow_new_orders and transport.call.await_count == 1
    with context.manager.get_new_session() as db:
        assert db.get(Order, 'auto-order').creation_pending
        assert db.get(SubmissionAttempt, 'auto-order').state == 'uncertain'


@pytest.mark.parametrize('blocked_read', ['control', 'physical_control', 'cohort'])
def test_uncertainty_read_does_not_extend_shutdown_deadline(managed_native, monkeypatch, blocked_read):
    context, exchange, recorder, _ = managed_native
    isolate(context, exchange, recorder)
    core = attached_core(context, exchange, recorder)
    core.shutdown = AsyncMock(return_value=True)
    owner = context.owner
    started = asyncio.Event()
    release = threading.Event()
    completed = asyncio.Event()
    if blocked_read == 'cohort':
        target, method = owner.automatic_recovery, '_read_cohort'
    else:
        target, method = owner, '_execute_owner_read' if blocked_read == 'physical_control' else '_select_pooled_owner'
    original = getattr(target, method)

    def read(*args, **kwargs):
        context.loop.call_soon_threadsafe(started.set)
        try:
            assert release.wait(5)
            return original(*args, **kwargs)
        finally:
            context.loop.call_soon_threadsafe(completed.set)

    async def initial_checkpoint(deadline):
        if blocked_read == 'physical_control':
            def busy(*args, **kwargs):
                raise PoolTimeout('forced pooled observation miss')

            monkeypatch.setattr(owner, '_select_pooled_owner', busy)
        monkeypatch.setattr(target, method, read)
        return True

    async def exercise():
        owner.automatic_recovery.attach_quarantined_entries(core)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 1.5
        stopping = asyncio.create_task(owner.shutdown_core(core, deadline=deadline, after_initial_checkpoint=initial_checkpoint))
        try:
            await asyncio.wait_for(started.wait(), 2)
            done, _ = await asyncio.wait({stopping}, timeout=max(0, deadline - loop.time()) + .25)
            assert stopping in done, 'A read-only worker outlived the Stop deadline and blocked its caller'
            assert not stopping.result() and not completed.is_set()
            if blocked_read == 'physical_control':
                with pytest.raises(SubmissionBlocked, match='Drain the physical ownership read'):
                    owner.release()
        finally:
            release.set()
            await asyncio.wait_for(completed.wait(), 2)
            await asyncio.gather(stopping, return_exceptions=True)
            await owner._wait_owner_read()

    context.loop.run_until_complete(exercise())
    core.shutdown.assert_not_awaited()
    assert core.strategy.executor_orchestrator.active_executors['maker']
    assert owner.connection is not None and not owner.allow_new_orders
    assert context.store.read()['recovery_state']['shutdown_incomplete']


@pytest.fixture
def rotation_order(base_owned, request, monkeypatch):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    base_owned.owner.scoped_recovery_enabled = True
    yield from managed_native_fixture.__wrapped__(base_owned, side=request.param)


@pytest.mark.parametrize('rotation_order', [TradeType.BUY, TradeType.SELL], ids=['buy', 'sell'], indirect=True)
def test_random_rotation_keeps_engine_up_when_an_uncertain_spot_order_is_not_found(rotation_order):
    import asyncio
    from random import Random
    from test.hummingbot.client.config.test_mm_profiles import CATALOGUE

    from sqlalchemy import update

    from hummingbot.cli.service import ServiceHost
    from hummingbot.client.config.mm_profiles import MMProfilesConfig
    from hummingbot.client.config.runtime_config import RuntimeSettings
    from hummingbot.core.mm_session import MMSession, MMSessionRequest
    from hummingbot.core.trading_core import TradingCore
    from hummingbot.model.bot_state import BotState
    from hummingbot.model.order import Order
    from hummingbot.model.runtime_journal import SubmissionAttempt, can_bootstrap
    from hummingbot.model.trade_fill import TradeFill

    context, exchange, recorder, transport = rotation_order
    owner = context.owner
    order = exchange.in_flight_orders['auto-order']
    owner.automatic_recovery.status['cold_recovery_supported'] = True
    owner._mutate_recovery(lambda state: state.update(spot_outflow=dict(
        policy=dict(trading_pair='BTC-USDT', max_net_outflow_quote='50', window_seconds=300, fee_allowance_rate='0.01'),
        binding=dict(account_id='www:offline-account', environment='demo', trading_pair='BTC-USDT'),
        coverage_start_ms=0)))
    assert owner.automatic_recovery.pause(order.client_order_id)
    assert owner.automatic_recovery.isolated

    catalogue = context.loop.run_until_complete(MMProfilesConfig.load(CATALOGUE))
    session = MMSession.create(catalogue, MMSessionRequest(market_mode='spot', selection='random', duration_seconds=600,
                                                           step_duration_seconds=60), rng=Random(1), session_id='mm-auto')
    now = float(context.store.read()['database_now'])
    session.status = 'running'
    session.started_at, session.step_expires_at, session.expires_at = now - 61, now - 1, now + 539
    with context.engine.begin() as db:
        db.execute(update(BotState).where(BotState.bot_id == context.store.bot_id).values(mm_session=session.model_dump(mode='json')))
    initial = context.store.read()
    with context.manager.get_new_session() as db:
        assert can_bootstrap(db, initial)
        assert db.get(SubmissionAttempt, order.client_order_id).receipt['code'] == '50013'
    assert not initial['recovery_state'].get('halt')

    core = TradingCore({}, enable_gateway_monitor=False)
    core.connector_manager.connectors['okx'] = exchange
    core.markets_recorder, core.trade_fill_db = recorder, context.manager
    core.strategy = SimpleNamespace(controllers={})
    host = ServiceHost(RuntimeSettings.from_environment({'DATABASE_URL': 'postgresql://unused/test'}),
                       asyncio.Event(), Mock())
    host.owner, host.store, host.engine = owner, context.store, context.engine
    host.hb = SimpleNamespace(trading_core=core)
    host.running, host.phase, host.applied_version = True, 'reconciling_orders', 1
    host.applied_mm_identity = (session.id, session.generation)
    host.validate_selection = host.publish_status = host.poll_reconciliation = AsyncMock()
    host.start_strategy = AsyncMock(return_value=True)
    host.poll_funding = host.poll_outflow = host.capture_overview_observation = Mock()

    # Use the real OKX status parser, shutdown and host logic. Keep the order
    # live in the tracker to model a cancel without terminal evidence.
    venue_status = AsyncMock(return_value={'code': '51603', 'msg': 'order absent', 'data': []})
    with patch.object(exchange, '_request_order_update', venue_status), \
            patch.object(exchange, 'cancel_all', AsyncMock(return_value=[])):
        context.loop.run_until_complete(host.observe_once())
    row = context.store.read()
    assert row['mm_session']['step_index'] == row['mm_session']['generation'] == 1
    assert row['owner_uuid'] == owner.owner_uuid and not owner.allow_new_orders
    with context.manager.get_new_session() as db:
        saved = db.get(Order, order.client_order_id)
        assert saved.creation_pending and saved.exchange_order_id is None
        assert saved.last_status == ('PendingBuy' if order.trade_type == TradeType.BUY else 'PendingSell')
        assert db.get(SubmissionAttempt, order.client_order_id).state == 'uncertain'
        assert db.query(TradeFill).count() == 0
    assert transport.call.await_count == 1

    venue_status.assert_not_awaited()
    assert host.phase == 'starting' and not row['recovery_state'].get('shutdown_incomplete') and not row['recovery_state'].get('halt')
    assert row['recovery_state']['automatic_recovery']['admission_mode'] == 'funded_spot_sell'


@pytest.mark.parametrize('rotation_order', [TradeType.SELL], ids=['sell'], indirect=True)
def test_late_spot_sell_fill_is_recorded_once_after_not_found(rotation_order):
    from hummingbot.model.runtime_journal import SubmissionAttempt
    from hummingbot.model.trade_fill import TradeFill

    context, exchange, recorder, transport = rotation_order
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    recovery = context.owner.automatic_recovery
    order = exchange.in_flight_orders['auto-order']
    stamp = str(int(order.creation_timestamp * 1000))
    history = dict(clOrdId=order.client_order_id, ordId='late-sell', instId='BTC-USDT', side='sell', ordType='post_only',
                   tdMode='cash', sz='.1', px='100', accFillSz='.1', cTime=stamp, uTime=stamp, state='filled')
    fill = dict(tradeId='filled-once', ordId='late-sell', instId='BTC-USDT', side='sell', fillSz='.1', fillPx='100',
                fee='-.01', feeCcy='USDT', ts=stamp)
    with patch.object(exchange, '_request_order_update', AsyncMock(side_effect=OKXOrderNotFoundError('51603'))), \
            patch.object(exchange, '_request_recovery_order_history', AsyncMock(return_value={'code': '0', 'data': []})) as read_history, \
            patch.object(exchange, '_request_order_fills', AsyncMock(return_value={'code': '0', 'data': [fill]})):
        context.loop.run_until_complete(recovery.step(core, force=True))
        assert recovery.status['reason_code'] == 'order_not_found_inconclusive' and not context.owner.allow_new_orders
        read_history.return_value = {'code': '0', 'data': [history]}
        context.loop.run_until_complete(recovery.step(core, force=True))
        context.loop.run_until_complete(recovery.step(core, force=True))
    with context.manager.get_new_session() as db:
        assert db.get(SubmissionAttempt, order.client_order_id).state == 'terminal'
        saved = db.query(TradeFill).one()
        assert saved.order_id == order.client_order_id and saved.amount == Decimal('.1') and saved.trade_type == 'SELL'
    assert transport.call.await_count == 1


@pytest.mark.parametrize('rotation_order', [TradeType.BUY, TradeType.SELL], ids=['buy', 'sell'], indirect=True)
def test_restored_partial_cancel_waits_for_account_then_holds_original_fee_once(rotation_order):
    from hummingbot.model.trade_fill import TradeFill
    context, exchange, recorder, transport = rotation_order
    isolate(context, exchange, recorder)
    core = attached_core(context, exchange, recorder)
    side = exchange.in_flight_orders['auto-order'].trade_type
    status = dict(clOrdId='auto-order', ordId='venue-auto', instId='BTC-USDT', side=side.name.lower(), ordType='post_only',
                  px='100', sz='.1', accFillSz='.04', uTime='1700000001000', state='canceled')
    trade = dict(tradeId='partial-fill', ordId='venue-auto', instId='BTC-USDT', side=side.name.lower(),
                 fillSz='.04', fillPx='100', fee='-.01', feeCcy='USDT', ts='1700000001000')

    async def observe():
        context.owner.automatic_recovery.attach_quarantined_entries(core)
        executor, = core.strategy.executor_orchestrator.active_executors['maker']
        with patch.object(exchange, '_request_order_update', AsyncMock(return_value={'code': '0', 'data': [status]})), \
                patch.object(exchange, '_request_order_fills', AsyncMock(return_value={'code': '0', 'data': [trade]})):
            await context.owner.automatic_recovery._merge(core, exchange,
                                                          context.owner.automatic_recovery._pending()[0],
                                                          exchange._order_tracker.fetch_order('auto-order'))
        await executor.control_task()
        assert not executor.is_closed  # USDT account observation has not covered the execution.
        observe_cash(exchange, 'USDT', '104.01', time.time(), native_ms=int(trade['ts']) - 1)
        await executor.control_task()
        assert not executor.is_closed
        observe_cash(exchange, 'USDT', '100', time.time())
        await executor.control_task()
        assert executor.is_closed
        core.strategy.executor_orchestrator._update_positions_from_done_executors()
        core.strategy.executor_orchestrator._update_positions_from_done_executors()
        held, = core.strategy.executor_orchestrator.positions_held['maker']
        assert held.net_amount_base == Decimal('.04' if side == TradeType.BUY else '-.04')
        assert held.cum_fees_quote == Decimal('.01')
        core.strategy.buy.assert_not_called()
        core.strategy.sell.assert_not_called()
    context.loop.run_until_complete(observe())
    with context.manager.get_new_session() as db:
        assert db.query(TradeFill).filter_by(order_id='auto-order').count() == 1
    assert transport.call.await_count == 1


def clone_pending(context, identity, *, state='uncertain'):
    """Seed the durable snapshot of another concurrent send at the crash boundary."""
    from copy import deepcopy

    from sqlalchemy import inspect

    from hummingbot.model.order import Order
    from hummingbot.model.runtime_journal import SubmissionAttempt
    with context.manager.get_new_session() as db, db.begin():
        for model, key in ((Order, 'id'), (SubmissionAttempt, 'order_id')):
            original = db.get(model, 'auto-order')
            values = {column.key: deepcopy(getattr(original, column.key)) for column in inspect(model).columns}
            values[key] = identity
            if model is SubmissionAttempt:
                values['state'] = state
                values['context']['order']['client_order_id'] = identity
                values['context']['executor']['id'] = identity
            db.add(model(**values))


def test_possibly_sent_sibling_is_reserved_without_worker_racing_transport(managed_native):
    context, exchange, recorder, transport = managed_native
    isolate(context, exchange, recorder)
    clone_pending(context, 'concurrent', state='possibly_sent')
    order = InFlightOrder('sale', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.SELL,
                          Decimal('.35'), time.time(), Decimal('100'))
    with pytest.raises(MarketReadinessBlocked, match='uncertain_base_reserved'):
        context.owner.automatic_recovery.authorize_isolated_order(exchange, order)
    assert [row['order_id'] for row in context.owner.automatic_recovery._pending()] == ['auto-order']
    assert transport.call.await_count == 1


def test_inconclusive_first_order_does_not_starve_later_positive_proof(managed_native):
    context, exchange, recorder, _ = managed_native
    isolate(context, exchange, recorder)
    clone_pending(context, 'later')
    recovery = context.owner.automatic_recovery
    recovery._isolate(recovery._pending())
    calls = []

    async def merge(core, connector, attempt, order):
        calls.append(attempt['order_id'])
        if attempt['order_id'] == 'auto-order':
            raise OKXOrderNotFoundError('51603')
        return None  # The proof boundary is exercised independently in the partial-fill test.

    with patch.object(recovery, '_merge', merge):
        context.loop.run_until_complete(recovery.step(SimpleNamespace(markets_recorder=recorder,
                                                                      trade_fill_db=context.manager), force=True))
    assert calls == ['auto-order', 'later']
    assert recovery.isolated and not context.store.read()['recovery_state'].get('halt')


@pytest.mark.parametrize('scoped', [False, True])
def test_slow_venue_proof_does_not_delay_a_sibling_commit(managed_native, scoped):
    from hummingbot.model.runtime_journal import SubmissionAttempt

    context, exchange, recorder, transport = managed_native
    if scoped:
        isolate(context, exchange, recorder)
    clone_pending(context, 'later-order')
    recovery = context.owner.automatic_recovery
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    started, release, later_committed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    record_verified = recovery._record_verified

    async def status(order):
        identity = order.client_order_id
        if identity == 'auto-order':
            started.set()
            await release.wait()
        venue = dict(clOrdId=identity, ordId='venue-' + identity, instId='BTC-USDT', side='buy',
                     ordType='post_only', px='100', sz='.1', accFillSz='0', uTime='1700000001000', state='live')
        return {'code': '0', 'data': [venue]}

    async def record(core, attempt, update, trades):
        await record_verified(core, attempt, update, trades)
        if attempt['order_id'] == 'later-order':
            later_committed.set()

    async def exercise():
        sweep = asyncio.create_task(recovery.step(core, force=True))
        try:
            await asyncio.wait_for(started.wait(), 3)
            await asyncio.wait_for(later_committed.wait(), 3)
            assert not sweep.done()
            with context.manager.get_new_session() as session:
                assert session.get(SubmissionAttempt, 'auto-order').state == 'uncertain'
                assert session.get(SubmissionAttempt, 'later-order').state == 'acknowledged'
        finally:
            release.set()
            await sweep

    with (
        patch.object(exchange, '_request_order_update', AsyncMock(side_effect=status)),
        patch.object(exchange, '_request_order_fills', AsyncMock(return_value={'code': '0', 'data': []})),
        patch.object(recovery, '_record_verified', side_effect=record),
    ):
        context.loop.run_until_complete(exercise())
    assert transport.call.await_count == 1 and not recovery.active


@pytest.mark.parametrize('scoped', [False, True])
def test_truncated_venue_proof_preserves_sibling_commit(managed_native, scoped):
    from hummingbot.model.runtime_journal import SubmissionAttempt

    context, exchange, recorder, transport = managed_native
    if scoped:
        isolate(context, exchange, recorder)
    clone_pending(context, 'later-order')
    recovery = context.owner.automatic_recovery
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    sibling_started, release_sibling = asyncio.Event(), asyncio.Event()

    async def status(order):
        if order.client_order_id == 'auto-order':
            await sibling_started.wait()
            asyncio.get_running_loop().call_later(.05, release_sibling.set)
            raise ClientPayloadError('truncated order-status response')
        sibling_started.set()
        await release_sibling.wait()
        venue = dict(clOrdId='later-order', ordId='venue-later-order', instId='BTC-USDT', side='buy',
                     ordType='post_only', px='100', sz='.1', accFillSz='0', uTime='1700000001000', state='live')
        return {'code': '0', 'data': [venue]}

    with (
        patch.object(exchange, '_request_order_update', AsyncMock(side_effect=status)),
        patch.object(exchange, '_request_order_fills', AsyncMock(return_value={'code': '0', 'data': []})),
    ):
        context.loop.run_until_complete(recovery.step(core, force=True))
    with context.manager.get_new_session() as db:
        assert db.get(SubmissionAttempt, 'auto-order').state == 'uncertain'
        assert db.get(SubmissionAttempt, 'later-order').state == 'acknowledged'
    assert recovery.active and recovery.isolated is scoped
    assert not context.store.read()['recovery_state'].get('halt') and transport.call.await_count == 1


@pytest.mark.parametrize('scoped', [False, True])
def test_runtime_recovery_honors_venue_retry_after(managed_native, scoped):
    context, exchange, recorder, transport = managed_native
    if scoped:
        isolate(context, exchange, recorder)
    else:
        clone_pending(context, 'rate-limited-sibling')
    recovery = context.owner.automatic_recovery
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    rate_limited = OSError('GET returned HTTP status is 429.')
    rate_limited.headers = {'Retry-After': '8'}
    limited_at = []

    async def status(order):
        if not scoped and order.client_order_id == 'auto-order':
            raise OSError('GET returned HTTP status is 503.')
        limited_at.append(time.monotonic())
        raise rate_limited

    with (
        patch.object(exchange, '_request_order_update', AsyncMock(side_effect=status)) as lookup,
        patch('hummingbot.core.automatic_recovery.random.uniform', return_value=1),
    ):
        context.loop.run_until_complete(recovery.step(core, force=True))
        assert recovery.next_poll >= limited_at[0] + 8
        context.loop.run_until_complete(recovery.step(core))
        assert lookup.await_count == (1 if scoped else 2)
    assert recovery.active and transport.call.await_count == 1


@pytest.mark.parametrize('arrives_during_proof', [False, True])
def test_new_uncertain_order_keeps_existing_venue_cooldown(managed_native, arrives_during_proof):
    from hummingbot.model.runtime_journal import SubmissionAttempt

    context, exchange, recorder, transport = managed_native
    owner, recovery = context.owner, context.owner.automatic_recovery
    assert not recovery.isolated
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    limited = OSError('GET returned HTTP status is 429.')
    limited.headers = {'Retry-After': '8'}
    attempted, limited_at = [], []

    async def add_uncertain_order():
        clone_pending(context, 'later-order', state='possibly_sent')
        async with owner.order_write_scope():
            assert await recovery.pause_transports(('later-order',))

    async def status(order):
        identity = order.client_order_id
        attempted.append(identity)
        if identity == 'auto-order':
            if arrives_during_proof and not limited_at:
                await add_uncertain_order()
            limited_at.append(time.monotonic())
            raise limited
        venue = dict(clOrdId=identity, ordId='venue-later-order', instId='BTC-USDT', side='buy',
                     ordType='post_only', px='100', sz='.1', accFillSz='0', uTime='1700000001000', state='live')
        return {'code': '0', 'data': [venue]}

    async def exercise():
        await recovery.step(core)
        if not arrives_during_proof:
            assert recovery.next_poll >= limited_at[0] + 8
            await add_uncertain_order()
        await recovery.step(core)
        assert attempted == ['auto-order', 'later-order', 'later-order']
        assert recovery.next_poll >= limited_at[0] + 8
        assert recovery.active and not owner.allow_new_orders
        await recovery.step(core, force=True)
        assert attempted.count('auto-order') == 1
        deadline = recovery.next_poll
        with patch('hummingbot.core.automatic_recovery.time', SimpleNamespace(monotonic=lambda: deadline, time=time.time)):
            await recovery.step(core)
        assert attempted == ['auto-order', 'later-order', 'later-order', 'auto-order']

    with (
        patch.object(exchange, '_request_order_update', AsyncMock(side_effect=status)),
        patch.object(exchange, '_request_order_fills', AsyncMock(return_value={'code': '0', 'data': []})),
    ):
        context.loop.run_until_complete(exercise())
    with context.manager.get_new_session() as db:
        assert db.get(SubmissionAttempt, 'auto-order').state == 'uncertain'
        assert db.get(SubmissionAttempt, 'later-order').state == 'acknowledged'
    assert not context.store.read()['recovery_state'].get('halt')
    assert transport.call.await_count == 1


def test_recovery_cancels_and_drains_the_bounded_venue_workers(managed_native):
    from hummingbot.model.runtime_journal import SubmissionAttempt

    context, exchange, recorder, transport = managed_native
    for index in range(4):
        clone_pending(context, f'other-{index}')
    recovery = context.owner.automatic_recovery
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    ready = asyncio.Event()
    entered, exited = set(), set()

    async def read(order):
        entered.add(order.client_order_id)
        if len(entered) == 3:
            ready.set()
        try:
            await asyncio.Future()
        finally:
            exited.add(order.client_order_id)

    async def exercise():
        sweep = asyncio.create_task(recovery.step(core, force=True))
        try:
            await asyncio.wait_for(ready.wait(), 3)
            assert len(entered) == 3
        finally:
            sweep.cancel()
            with pytest.raises(asyncio.CancelledError):
                await sweep

    with patch.object(exchange, '_request_order_update', AsyncMock(side_effect=read)):
        context.loop.run_until_complete(exercise())
    assert entered == exited and len(exited) == 3
    with context.manager.get_new_session() as session:
        assert session.query(SubmissionAttempt).filter_by(state='uncertain').count() == 5
    assert transport.call.await_count == 1 and not context.owner.allow_new_orders


def test_cold_recovery_consults_each_order_before_retrying_not_found(managed_native):
    from hummingbot.model.runtime_journal import SubmissionAttempt

    context, exchange, recorder, transport = managed_native
    clone_pending(context, 'later-order')
    recovery = context.owner.automatic_recovery
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    first_waiting = asyncio.Event()
    notes = recovery.note_bootstrap_wait
    read_bootstrap = recovery._read_bootstrap
    calls = []

    def ordered_bootstrap(*args):
        anchors, attempts, bindings = read_bootstrap(*args)
        return anchors, sorted(attempts, key=lambda attempt: attempt['order_id']), bindings

    async def read(order):
        identity = order.client_order_id
        calls.append(identity)
        if identity == 'auto-order':
            raise OKXOrderNotFoundError('51603')
        venue = dict(clOrdId=identity, ordId='venue-later', instId='BTC-USDT', side='buy', ordType='post_only',
                     px='100', sz='.1', accFillSz='0', uTime='1700000001000', state='live')
        return {'code': '0', 'data': [venue]}

    async def note(*args, **kwargs):
        await notes(*args, **kwargs)
        first_waiting.set()

    async def exercise():
        restoring = asyncio.create_task(recovery.restore(core))
        try:
            await asyncio.wait_for(first_waiting.wait(), 3)
            assert calls.count('auto-order') == 1 and calls.count('later-order') == 2
            with context.manager.get_new_session() as session:
                assert session.get(SubmissionAttempt, 'auto-order').state == 'uncertain'
                assert session.get(SubmissionAttempt, 'later-order').state == 'acknowledged'
            assert not restoring.done()
        finally:
            restoring.cancel()
            with pytest.raises(asyncio.CancelledError):
                await restoring

    with (
        patch.object(exchange, '_request_order_update', AsyncMock(side_effect=read)),
        patch.object(exchange, '_request_recovery_order_history', AsyncMock(return_value={'code': '0', 'data': []})),
        patch.object(exchange, '_request_order_fills', AsyncMock(return_value={'code': '0', 'data': []})),
        patch.object(recovery, '_read_bootstrap', side_effect=ordered_bootstrap),
        patch.object(recovery, 'note_bootstrap_wait', side_effect=note),
    ):
        context.loop.run_until_complete(exercise())
    assert transport.call.await_count == 1 and not context.owner.allow_new_orders


def test_previous_owner_and_current_risk_halt_cannot_use_scoped_admission(managed_native):
    from hummingbot.core.bot_ownership import BotOwnership, OwnershipLost
    from hummingbot.core.order_submission_guard import SubmissionBlocked
    context, exchange, recorder, transport = managed_native
    isolate(context, exchange, recorder)
    order = InFlightOrder('sale', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.SELL,
                          Decimal('.1'), time.time(), Decimal('100'))
    context.owner._mutate_recovery(lambda state: state.update(halt=True, halt_kind='manual'))
    with pytest.raises(SubmissionBlocked):
        context.owner.automatic_recovery.authorize_isolated_order(exchange, order)
    context.owner.release()
    successor = BotOwnership(context.engine, context.store.bot_id, scoped_recovery=True)
    try:
        assert successor.try_acquire()
        with pytest.raises((OwnershipLost, SubmissionBlocked)):
            context.owner.automatic_recovery.authorize_isolated_order(exchange, order)
    finally:
        successor.release()
    assert transport.call.await_count == 1


@pytest.mark.parametrize('change', ['other_bot', 'missing_original_fee'])
def test_foreign_or_legacy_intent_cannot_grant_scoped_authority(managed_native, change):
    from hummingbot.model.runtime_journal import SubmissionAttempt
    context, exchange, recorder, transport = managed_native
    isolate(context, exchange, recorder)
    from copy import deepcopy
    with context.manager.get_new_session() as db, db.begin():
        row = db.get(SubmissionAttempt, 'auto-order')
        saved = deepcopy(row.context)
        if change == 'other_bot':
            saved['bot_id'] = 'another-bot'
        else:
            saved['reservation'].pop('cash_buy_fee')
        row.context = saved
    order = InFlightOrder('sale', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.SELL,
                          Decimal('.1'), time.time(), Decimal('100'))
    with pytest.raises(MarketReadinessBlocked):
        context.owner.automatic_recovery.authorize_isolated_order(exchange, order)
    assert not context.owner.allow_new_orders and not context.owner.automatic_recovery.isolated
    assert not context.store.read()['recovery_state'].get('halt') and transport.call.await_count == 1


def test_disconnect_handoff_keeps_original_reservation_and_never_restores_send_authority(managed_native):
    from copy import deepcopy
    from datetime import datetime, timezone

    from hummingbot.core.admin_identity import Principal
    from hummingbot.core.order_submission_guard import SubmissionBlocked
    from hummingbot.model.credential_store import CredentialStore
    from hummingbot.model.exchange_credential import ExchangeCredential
    from hummingbot.model.runtime_journal import (
        RuntimeCheckpoint,
        SubmissionAttempt,
        binding_hash,
        bindings,
        can_bootstrap,
    )

    context, exchange, recorder, transport = managed_native
    with context.manager.get_new_session() as db, db.begin():
        db.add(ExchangeCredential(bot_id=context.store.bot_id, exchange='okx', connector='okx', environment='live',
                                  version=1, account_id='www:offline', state='active', envelope={'fixture': 'ciphertext'},
                                  changed_by='fixture', changed_at=datetime.now(timezone.utc)))
        db.flush()
        row = db.get(SubmissionAttempt, 'auto-order')
        saved = deepcopy(row.context)
        saved['bindings'] = bindings(db, context.store.bot_id)
        row.context = saved
        db.get(RuntimeCheckpoint, 'test.yml').bindings_hash = binding_hash(db, context.store.bot_id)
    isolate(context, exchange, recorder)
    core = attached_core(context, exchange, recorder)
    store = CredentialStore(context.store)
    # The native-order fixture has only the small final-gate session projection.
    # Use a full persisted session for the actual credential command decoder.
    import json
    from random import Random
    from test.hummingbot.client.config.test_mm_profiles import CATALOGUE

    from hummingbot.client.config.mm_profiles import MMProfilesConfig
    from hummingbot.core.mm_session import MMSession, MMSessionRequest
    catalogue = context.loop.run_until_complete(MMProfilesConfig.load(CATALOGUE))
    current_session = MMSession.create(catalogue, MMSessionRequest(market_mode='spot', profile_id='follow_market',
                                                                   duration_seconds=600), rng=Random(1), session_id='mm-auto')
    with context.engine.begin() as db:
        db.execute(text('UPDATE bot_state SET mm_session=CAST(:value AS jsonb)'),
                   {'value': json.dumps(current_session.model_dump(mode='json'))})
    receipt = store.accept_disconnect(Principal('basic:operator', 'basic', 'admin'), exchange='okx', connector='okx',
                                      environment='live', expected_version=1, expected_control_version=1,
                                      idempotency_key='disconnect-test', request_id='disconnect-test')
    with context.manager.get_new_session() as db:
        state = context.store.read()
        assert not can_bootstrap(db, state)  # Revoking is still blocked for ordinary trading.
        assert can_bootstrap(db, state, retiring=True)
        risk_stopped = deepcopy(state)
        risk_stopped['recovery_state']['strategy_checkpoints'] = {'test.yml': {'_is_stop_triggered': True}}
        assert not can_bootstrap(db, risk_stopped, retiring=True)

    async def shutdown(**kwargs):
        if core.before_position_checkpoint:
            await core.before_position_checkpoint({})
        await core.after_order_cancellation()
        return True

    core.shutdown = shutdown

    async def observe():
        context.owner.automatic_recovery.attach_quarantined_entries(core)
        with patch.object(exchange, '_request_order_update', AsyncMock(side_effect=OKXOrderNotFoundError('51603'))) as read:
            assert await context.owner.shutdown_core(core, timeout=2)
            # Cleanup retains the same obligation after adopting its own recorder
            # attribution, with no strategy/executor and no trading permission.
            core.strategy = None
            context.owner.config_file_path = 'credentials_cleanup'
            assert await context.owner.shutdown_core(core, timeout=2)
            read.assert_not_awaited()
    context.loop.run_until_complete(observe())
    order = InFlightOrder('sale', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.SELL,
                          Decimal('.1'), time.time(), Decimal('100'))
    with pytest.raises(SubmissionBlocked):
        context.owner.automatic_recovery.authorize_isolated_order(exchange, order)
    state = context.store.read()
    assert not state['recovery_state'].get('halt') and not state['recovery_state']['runtime_active']
    assert state['recovery_state']['credential_operation']['id'] == receipt['id']
    assert not context.owner.allow_new_orders and transport.call.await_count == 1
    assert store.load('okx', 'okx', 'live')['state'] == 'revoking'
    assert store.load('okx', 'okx', 'live')['envelope'] is not None


@pytest.mark.parametrize('code', ['50037', '51006', '51008'])
@pytest.mark.parametrize('late_ack', [False, True])
def test_scoped_sell_after_rejection_requires_unchanged_evidence(managed_native, code, late_ack):
    import json
    from test.integration.postgres.test_automatic_recovery import executor_info

    from hummingbot.core.order_submission_guard import session_order_scope

    context, exchange, recorder, transport = managed_native
    # Seed exactly one balance covering the quarantined BUY and one SELL.
    # Two different balances can share a venue millisecond and block admission.
    stamp = isolate(context, exchange, recorder, btc_balance='.25')
    recovery = context.owner.automatic_recovery
    assert exchange.get_available_balance('BTC') == Decimal('.25')
    # A later rejection must not consume the replacement's budget.
    exchange._set_current_timestamp(stamp + .01)
    response = transport.call.return_value
    response.status = 200

    def submit(identity, price, reply):
        response.json = AsyncMock(return_value=reply)
        response.text = AsyncMock(return_value=json.dumps(reply))
        config = executor_info(identity, side='SELL', price=price).config.model_copy(update={
            'mm_session_id': 'mm-auto', 'mm_generation': 0, 'level_id': 'sell_0'})
        with session_order_scope('mm-auto', 0, level_id=config.level_id, executor=config.model_dump(mode='json')):
            context.loop.run_until_complete(exchange._create_order(
                TradeType.SELL, identity, 'BTC-USDT', Decimal('.1'), OrderType.LIMIT_MAKER, Decimal(price)))

    submit('rejected', '100', dict(code='1', data=[dict(clOrdId='rejected', ordId='', sCode=code, sMsg='rejected')]))
    assert transport.call.await_count == 2
    rejected = exchange._order_tracker.fetch_cached_order('rejected')
    assert rejected is context.owner.exchange_rejections['rejected'] and rejected.is_failure
    assert rejected.last_update_timestamp > stamp
    if late_ack:
        rejected.exchange_order_id = 'late-ack'

    submit('replacement', '101', dict(code='0', data=[dict(clOrdId='replacement', ordId='venue-next', sCode='0')]))
    assert set(recovery.quarantined) == {'auto-order'}
    if late_ack:
        assert transport.call.await_count == 2
        assert 'replacement' not in exchange.in_flight_orders
    else:
        assert transport.call.await_count == 3
        assert exchange.in_flight_orders['replacement'].exchange_order_id == 'venue-next'
