"""An exact durable venue rejection can resolve a lost local failure callback."""
import asyncio
import threading
import time
from contextlib import contextmanager
from copy import deepcopy
from decimal import Decimal
from test.integration.postgres.test_automatic_recovery import (
    managed_native as managed_native_fixture,
    owned as owned_fixture,
)
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import event, select, update

from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.okx_order_status import OKXOrderNotFoundError
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.event.events import MarketEvent
from hummingbot.model.order import Order
from hummingbot.model.runtime_journal import SubmissionAttempt

managed_native = managed_native_fixture
owned = owned_fixture


def receipt(identity='auto-order', code='50037'):
    return dict(http_status=200, code='1', order=dict(clOrdId=identity, ordId='', sCode=code))


@pytest.fixture
def rejection_writers(pg_engine):
    threads = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith('INSERT INTO admin_audit') and parameters.get('action') == 'automatic_recovery_order_rejected':
            threads.append(threading.get_ident())

    event.listen(pg_engine, 'before_cursor_execute', capture)
    try:
        yield threads
    finally:
        event.remove(pg_engine, 'before_cursor_execute', capture)


@pytest.mark.parametrize('code', ['50036', '50037', '51006', '51138'])
def test_cold_recovery_consumes_only_correlated_rejection_receipt_atomically(managed_native, code, rejection_writers):
    context, exchange, recorder, transport = managed_native
    proof = receipt(code=code)
    with context.engine.begin() as db:
        db.execute(update(SubmissionAttempt).values(receipt=proof))
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    recovery = context.owner.automatic_recovery
    with patch.object(exchange, '_request_order_update', AsyncMock(side_effect=AssertionError('No REST needed'))) as read:
        context.loop.run_until_complete(recovery.restore(core))
        context.loop.run_until_complete(recovery.restore(core))
    with context.manager.get_new_session() as db:
        order = db.get(Order, 'auto-order')
        assert not order.creation_pending and order.exchange_order_id is None
        assert order.last_status == 'OrderFailure'
        attempt = db.get(SubmissionAttempt, 'auto-order')
        assert attempt.state == 'terminal' and attempt.receipt == proof
    assert 'auto-order' not in exchange.in_flight_orders
    assert 'auto-order' not in context.owner.active_intents
    assert 'auto-order' not in context.owner.sent_intents
    assert not recovery.bootstrap_orders
    assert len(rejection_writers) == 1 and rejection_writers[0] != threading.get_ident()
    assert transport.call.await_count == 1
    read.assert_not_awaited()
    assert not context.store.read()['recovery_state'].get('halt')


@pytest.mark.parametrize('prepared', [False, True], ids=['rejection', 'prepared'])
@pytest.mark.parametrize('source', ['live', 'checkpoint', 'intent'])
def test_cold_recovery_cannot_erase_unapplied_venue_proof(managed_native, prepared, source):
    from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
    from hummingbot.core.okx_fill_proof import order_evidence
    from hummingbot.core.order_submission_guard import SubmissionBlocked
    from hummingbot.model.market_state import MarketState

    context, exchange, recorder, transport = managed_native
    identity = 'auto-order'
    live = exchange.in_flight_orders[identity]
    order = live if source == 'live' else InFlightOrder.from_json(live.to_json())
    # The status was read, but verification was interrupted before applying it.
    order_evidence(order).observe(dict(ordId='venue', uTime='1700000001000'), OrderState.OPEN, Decimal(0))
    assert not order.exchange_order_id and not order.order_fills
    with context.manager.get_new_session() as db, db.begin():
        attempt = db.get(SubmissionAttempt, identity)
        if prepared:
            attempt.state = 'prepared'
            attempt.payload_hash = attempt.deadline_ms = attempt.receipt = None
        else:
            attempt.receipt = receipt()
        if source == 'intent':
            attempt.context = dict(attempt.context, order=order.to_json())
        if source == 'checkpoint':
            saved = db.query(MarketState).filter_by(market=exchange.display_name).one()
            saved.saved_state = {**saved.saved_state, identity: order.to_json()}
        before = deepcopy((attempt.state, attempt.receipt, attempt.context))
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    with pytest.raises((SubmissionBlocked, ValueError), match='recovery_order_identity_mismatch|conflicts with'):
        context.loop.run_until_complete(context.owner.automatic_recovery.restore(core))
    with context.manager.get_new_session() as db:
        attempt = db.get(SubmissionAttempt, identity)
        assert (attempt.state, attempt.receipt, attempt.context) == before
        assert db.get(Order, identity).creation_pending
        if source == 'checkpoint':
            saved = db.query(MarketState).filter_by(market=exchange.display_name).one()
            assert saved.saved_state[identity] == order.to_json()
    assert live is exchange.in_flight_orders[identity]
    assert transport.call.await_count == 1


def test_cold_recovery_reads_one_binding_cohort_then_rechecks_each_rejection(managed_native):
    context, exchange, recorder, _ = managed_native
    with context.engine.begin() as db:
        db.execute(update(SubmissionAttempt).values(receipt=receipt()))
        order = dict(db.execute(select(Order.__table__)).mappings().one())
        attempt = dict(db.execute(select(SubmissionAttempt.__table__)).mappings().one())
        for index in range(3):
            identity = f'bootstrap-binding-{index}'
            recovery_context = deepcopy(attempt['context'])
            recovery_context['order']['client_order_id'] = identity
            db.execute(Order.__table__.insert().values({**order, 'id': identity}))
            db.execute(SubmissionAttempt.__table__.insert().values({
                **attempt, 'order_id': identity, 'context': recovery_context, 'receipt': receipt(identity)}))
    threads = []

    def capture(connection, cursor, statement, parameters, execution_context, executemany):
        if statement.startswith('SELECT') and 'FROM exchange_credentials' in statement:
            threads.append(threading.get_ident())

    event.listen(context.engine, 'before_cursor_execute', capture)
    try:
        core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
        context.loop.run_until_complete(context.owner.automatic_recovery.restore(core))
    finally:
        event.remove(context.engine, 'before_cursor_execute', capture)
    assert not exchange.in_flight_orders
    assert len(threads) == 5 and threading.get_ident() not in threads


@pytest.mark.parametrize('change', ['identity', 'exchange_id', 'http', 'busy', 'missing', 'changed'])
def test_recorder_rejects_insufficient_or_stale_expiry_receipts_without_mutation(managed_native, change):
    context, exchange, recorder, _ = managed_native
    proof = receipt()
    if change == 'identity':
        proof['order']['clOrdId'] = 'foreign'
    elif change == 'exchange_id':
        proof['order']['ordId'] = 'venue-order'
    elif change == 'http':
        proof['http_status'] = 503
    elif change == 'busy':
        proof['order']['sCode'] = '50013'
    elif change == 'missing':
        del proof['order']
    with context.engine.begin() as db:
        db.execute(update(SubmissionAttempt).values(receipt=proof))
    supplied = receipt() if change == 'changed' else proof
    if change == 'changed':
        supplied['code'] = '0'
    with pytest.raises(ValueError):
        recorder.reject_unsent_order(exchange, 'auto-order', require_existing=True, rejection_receipt=supplied)
    with context.manager.get_new_session() as db:
        assert db.get(Order, 'auto-order').creation_pending
        assert db.get(SubmissionAttempt, 'auto-order').state == 'uncertain'
    assert 'auto-order' in exchange.in_flight_orders


def test_bootstrap_not_found_escalates_without_settling_or_resending(managed_native):
    context, exchange, recorder, transport = managed_native
    recovery = context.owner.automatic_recovery
    recovery.status['started_at'] = time.time() - 301
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    with patch.object(exchange, '_request_order_update', AsyncMock(side_effect=OKXOrderNotFoundError('51603'))), \
            patch.object(exchange, '_request_recovery_order_history', AsyncMock(return_value={'code': '0', 'data': []})), \
            patch('hummingbot.core.automatic_recovery.asyncio.sleep', AsyncMock(side_effect=asyncio.CancelledError)):
        with pytest.raises(asyncio.CancelledError):
            context.loop.run_until_complete(recovery.restore(core))
    state = context.store.read()['recovery_state']['automatic_recovery']
    assert state['operator_required'] is True
    assert state['reason_code'] == 'order_not_found_inconclusive'
    assert state['order_id'] == 'auto-order'
    assert state['phase'] == 'bootstrapping_recovery'
    with context.engine.connect() as db:
        assert db.execute(select(SubmissionAttempt.state)).scalar_one() == 'uncertain'
    assert 'auto-order' in exchange.in_flight_orders
    assert transport.call.await_count == 1


@pytest.mark.parametrize('worker', [False, True])
def test_expired_rejection_commit_failure_rolls_back_intent_tracker_and_audit(managed_native, worker):
    from hummingbot.model.admin_access import AdminAccessStore, AdminAuditEvent
    from hummingbot.model.market_state import MarketState
    context, exchange, recorder, _ = managed_native
    proof = receipt()
    with context.engine.begin() as db:
        db.execute(update(SubmissionAttempt).values(receipt=proof))
    with context.manager.get_new_session() as db:
        before = db.query(MarketState).filter_by(config_file_path='test.yml', market='okx').one().saved_state
    original = AdminAccessStore.audit

    def fail_after_insert(self, *args, **kwargs):
        original(self, *args, **kwargs)
        raise OSError('transaction interrupted')

    with patch.object(AdminAccessStore, 'audit', fail_after_insert), pytest.raises(OSError):
        if worker:
            context.loop.run_until_complete(recorder.reject_exchange_order(exchange, 'auto-order', rejection_receipt=proof))
        else:
            recorder.reject_unsent_order(exchange, 'auto-order', require_existing=True, rejection_receipt=proof)
    with context.manager.get_new_session() as db:
        assert db.get(Order, 'auto-order').creation_pending
        assert db.get(SubmissionAttempt, 'auto-order').state == 'uncertain'
        assert db.query(MarketState).filter_by(config_file_path='test.yml', market='okx').one().saved_state == before
        assert db.query(AdminAuditEvent).filter_by(action='automatic_recovery_order_rejected').count() == 0
    assert not context.manager.persistence_healthy


def test_expired_rejection_is_idempotent_before_tracker_callback(managed_native):
    from hummingbot.model.admin_access import AdminAuditEvent
    context, exchange, recorder, _ = managed_native
    proof = receipt()
    with context.engine.begin() as db:
        db.execute(update(SubmissionAttempt).values(receipt=proof))
    recorder.reject_unsent_order(exchange, 'auto-order', require_existing=True, rejection_receipt=proof)
    recorder.reject_unsent_order(exchange, 'auto-order', require_existing=True, rejection_receipt=proof)
    with context.manager.get_new_session() as db:
        assert not db.get(Order, 'auto-order').creation_pending
        assert db.get(SubmissionAttempt, 'auto-order').state == 'rejected'
        assert db.query(AdminAuditEvent).filter_by(action='automatic_recovery_order_rejected').count() == 1


@pytest.mark.parametrize('code', ['50037', '51006'])
def test_successor_replays_rejection_receipt_without_second_send_or_financial_change(owned, code):
    from hummingbot.core.bot_ownership import BotOwnership
    from hummingbot.core.order_submission_guard import install_guard
    from hummingbot.model.runtime_journal import RuntimeCheckpoint, financial_hash
    fixture = managed_native_fixture.__wrapped__(owned, perpetual=code == '51006')
    context, exchange, recorder, transport = next(fixture)
    try:
        with context.engine.begin() as db:
            db.execute(update(SubmissionAttempt).values(receipt=receipt(code=code)))
        with context.manager.get_new_session() as db:
            before = financial_hash(db), db.get(RuntimeCheckpoint, 'test.yml').payload
        context.owner.release()
        successor = BotOwnership(context.engine, 'hummingbot')
        assert successor.try_acquire()
        try:
            install_guard(successor)
            asyncio.run(successor.prepare(1, 'test.yml'))
            successor.connectors = {exchange.name: exchange}
            with patch.object(exchange, '_request_order_update', AsyncMock(side_effect=AssertionError('No REST needed'))):
                context.loop.run_until_complete(successor.automatic_recovery.restore(
                    SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)))
            assert not context.store.read()['recovery_state'].get('halt')
            with context.manager.get_new_session() as db:
                assert (financial_hash(db), db.get(RuntimeCheckpoint, 'test.yml').payload) == before
                assert not db.get(Order, 'auto-order').creation_pending
            assert transport.call.await_count == 1
        finally:
            successor.release()
            install_guard(context.owner)
    finally:
        fixture.close()


@pytest.mark.parametrize('conflict', ['acknowledged', 'fill'])
def test_positive_expiry_cannot_override_conflicting_durable_financial_evidence(managed_native, conflict):
    from decimal import Decimal

    from hummingbot.model.trade_fill import TradeFill
    context, exchange, recorder, _ = managed_native
    proof = receipt()
    with context.engine.begin() as db:
        db.execute(update(SubmissionAttempt).values(receipt=proof))
        if conflict == 'acknowledged':
            db.execute(update(Order).values(exchange_order_id='venue-order'))
        else:
            db.execute(TradeFill.__table__.insert().values(
                config_file_path='test.yml', strategy='pure_market_making', market='okx', symbol='BTC-USDT',
                base_asset='BTC', quote_asset='USDT', timestamp=1700000000000, order_id='auto-order',
                trade_type='BUY', order_type='LIMIT_MAKER', price=Decimal('100'), amount=Decimal('.01'),
                trade_fee={}, exchange_trade_id='fill', position='NIL'))
    with pytest.raises(ValueError):
        recorder.reject_unsent_order(exchange, 'auto-order', require_existing=True, rejection_receipt=proof)
    with context.manager.get_new_session() as db:
        assert db.get(Order, 'auto-order').creation_pending
        assert db.get(SubmissionAttempt, 'auto-order').state == 'uncertain'
        assert db.query(TradeFill).count() == (1 if conflict == 'fill' else 0)


@pytest.mark.parametrize('code', ['50036', '50037'])
def test_native_transport_expiry_never_enters_unknown_outcome_recovery(owned, code, rejection_writers):
    fixture = managed_native_fixture.__wrapped__(owned, expiry_code=code)
    context, exchange, recorder, transport = next(fixture)
    try:
        assert 'auto-order' not in exchange.in_flight_orders
        assert not context.owner.automatic_recovery.active
        assert 'auto-order' not in context.owner.sent_intents
        assert 'auto-order' not in context.owner.active_intents
        assert not context.store.read()['recovery_state'].get('halt')
        assert len(rejection_writers) == 1 and rejection_writers[0] != threading.get_ident()
        with context.manager.get_new_session() as db:
            assert not db.get(Order, 'auto-order').creation_pending
            saved = db.get(SubmissionAttempt, 'auto-order')
            assert saved.state == 'terminal' and saved.receipt == receipt(code=code)
        assert transport.call.await_count == 1
    finally:
        fixture.close()


@pytest.mark.parametrize('perpetual,code,side', [
    (True, '51006', TradeType.BUY),
    (False, '51006', TradeType.SELL),
    (False, '51137', TradeType.BUY),
    (False, '51138', TradeType.SELL),
])
def test_native_price_rejection_settles_without_pausing_trading(owned, perpetual, code, side, monkeypatch, caplog):
    from hummingbot.connector import okx_order_status
    from hummingbot.core.data_type.common import OrderType, PositionAction
    from hummingbot.core.order_submission_guard import QuoteRefreshRequired, session_order_scope
    from hummingbot.model.admin_access import AdminAuditEvent
    from hummingbot.model.trade_fill import TradeFill

    monkeypatch.setattr(okx_order_status, 'monotonic', lambda: 1000)
    fixture = managed_native_fixture.__wrapped__(owned, expiry_code=code, perpetual=perpetual, side=side)
    context, exchange, _, transport = next(fixture)
    try:
        assert context.owner.allow_new_orders
        assert not context.owner.automatic_recovery.active
        assert not context.store.read()['recovery_state'].get('halt')
        assert 'auto-order' not in exchange.in_flight_orders
        assert 'auto-order' not in context.owner.sent_intents
        with context.manager.get_new_session() as db:
            order = db.get(Order, 'auto-order')
            assert order.market == exchange.name and order.last_status == 'OrderFailure'
            assert not order.creation_pending and order.exchange_order_id is None
            saved = db.get(SubmissionAttempt, 'auto-order')
            assert saved.state == 'terminal' and saved.receipt == receipt(code=code)
            assert db.query(TradeFill).count() == 0
            audit = db.query(AdminAuditEvent).filter_by(action='automatic_recovery_order_rejected').one()
            assert audit.reason_code == 'exchange_price_limit'
        # A different native identity at the same tick must stop before HTTP,
        # even if its controller already prepared it before the first reply.
        extra = {'position_action': PositionAction.OPEN} if perpetual else {}
        with session_order_scope('mm-auto', 0), patch.object(exchange, '_on_order_failure', wraps=exchange._on_order_failure) as failure:
            context.loop.run_until_complete(exchange._create_order(
                side, 'same-tick', 'BTC-USDT', Decimal('.1'), OrderType.LIMIT_MAKER, Decimal('100.09'), **extra))
        reason = failure.call_args.kwargs['exception']
        assert isinstance(reason, QuoteRefreshRequired) and str(reason) == 'exchange_price_limit'
        assert [getattr(r, 'price_limit_source', None) for r in caplog.records
                if getattr(r, 'reason_code', None) == 'exchange_price_limit'] == ['venue', 'local']
        assert transport.call.await_count == 1
    finally:
        fixture.close()


@pytest.mark.parametrize('perpetual', [False, True], ids=['spot', 'swap'])
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('code,error_type', [
    ('51006', 'QuoteRefreshRequired'),
    ('50037', 'OKXExpiredOrderRejection'),
    ('51008', 'OKXInsufficientFundsRejection'),
])
def test_cancel_during_exchange_rejection_publishes_original_failure_once(
        owned, monkeypatch, perpetual, side, code, error_type):
    interrupted = threading.Event()
    failures = []
    publish = MarketsRecorder.publish_recorded_order_event

    def record(recorder, market, tag, payload):
        if tag == MarketEvent.OrderFailure:
            failures.append((payload.order_id, payload.error_type))
        publish(recorder, market, tag, payload)

    def cancel_creator():
        task, = owned.owner.submission_tasks
        task.cancel()
        interrupted.set()

    def interrupt(connection, cursor, statement, parameters, *_):
        if statement.startswith('INSERT INTO admin_audit') and parameters.get('action') == 'automatic_recovery_order_rejected':
            owned.loop.call_soon_threadsafe(cancel_creator)
            assert interrupted.wait(3)

    monkeypatch.setattr(MarketsRecorder, 'publish_recorded_order_event', record)
    event.listen(owned.engine, 'before_cursor_execute', interrupt)
    try:
        with contextmanager(managed_native_fixture.__wrapped__)(
                owned, expiry_code=code, side=side, perpetual=perpetual, expect_cancelled=True) as native:
            _, exchange, _, transport = native
            transport.call.assert_awaited_once()
            assert failures == [('auto-order', error_type)]
            assert 'auto-order' not in exchange.in_flight_orders
            cached = exchange._order_tracker.fetch_cached_order('auto-order')
            assert cached.is_failure and owned.owner.exchange_rejections['auto-order'] is cached
            assert 'auto-order' not in owned.owner.unsent_rejections
            assert 'auto-order' not in owned.owner.sent_intents | owned.owner.active_intents
            assert not owned.owner.automatic_recovery.active and not owned.store.read()['recovery_state'].get('halt')
            with owned.manager.get_new_session() as db:
                order = db.get(Order, 'auto-order')
                assert order.last_status == 'OrderFailure' and not order.creation_pending
                attempt = db.get(SubmissionAttempt, 'auto-order')
                assert attempt.state == 'terminal' and attempt.receipt == receipt(code=code)
    finally:
        event.remove(owned.engine, 'before_cursor_execute', interrupt)
