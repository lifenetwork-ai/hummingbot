"""A live but incomplete stream uses native REST, committed fills and owner fences."""
import asyncio
import threading
from contextlib import contextmanager, nullcontext
from decimal import Decimal
from test.integration.postgres.test_automatic_recovery import managed_native as _managed_native, owned as _owned
from test.integration.postgres.test_performance import queries
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import pytest
from sqlalchemy import event, select

from hummingbot.cli.credential_cleanup_runtime import CleanupExchangeRuntime
from hummingbot.connector.client_order_tracker import ClientOrderTracker
from hummingbot.connector.okx_order_status import OKXOrderNotFoundError
from hummingbot.core.bot_ownership import OwnershipLost
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, OrderUpdate
from hummingbot.model.order import Order
from hummingbot.model.order_status import OrderStatus
from hummingbot.model.runtime_journal import RuntimeJournal
from hummingbot.model.trade_fill import TradeFill

managed_native, owned = _managed_native, _owned


@pytest.mark.parametrize('perpetual', [False, True])
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('state', [OrderState.OPEN, OrderState.PARTIALLY_FILLED])
def test_first_ack_during_cancel_is_durable_without_reopening(owned, perpetual, side, state):
    with contextmanager(managed_native.__wrapped__)(owned, perpetual=perpetual, side=side) as (_, exchange, recorder, _):
        order = exchange.in_flight_orders['auto-order']
        tracker = exchange._order_tracker
        assert order.is_pending_create and not order.exchange_order_id
        ack = OrderUpdate(order.trading_pair, 1700000002, state, order.client_order_id, 'venue-auto')

        async def cancel_then_ack():
            await tracker.process_order_update(OrderUpdate(
                order.trading_pair, 1700000001, OrderState.PENDING_CANCEL, order.client_order_id))
            await tracker.process_order_update(ack)
            await tracker.process_order_update(ack)

        owned.loop.run_until_complete(cancel_then_ack())
        assert order.is_pending_cancel_confirmation and order.exchange_order_id == 'venue-auto'
        with owned.manager.get_new_session() as db:
            saved = db.get(Order, order.client_order_id)
            assert saved.exchange_order_id == order.exchange_order_id and not saved.creation_pending
            status = side.name.title() + 'OrderCreated'
            assert saved.last_status == status
            assert db.query(OrderStatus).filter_by(order_id=order.client_order_id, status=status).count() == 1
            snapshot = recorder.get_market_states('test.yml', exchange, db).saved_state
        restored = ClientOrderTracker(exchange)
        restored.restore_tracking_states(snapshot)
        recovered = restored.fetch_tracked_order(order.client_order_id)
        assert recovered.exchange_order_id == order.exchange_order_id
        assert recovered.is_pending_cancel_confirmation and restored.needs_short_status_poll()


@pytest.fixture
def acknowledged_spot(managed_native, monkeypatch):
    context, exchange, recorder, transport = managed_native
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    live = dict(clOrdId='auto-order', ordId='venue-auto', instId='BTC-USDT', side='buy', ordType='post_only',
                tdMode='cash', px='100', sz='.1', accFillSz='0', uTime='1700000001000', state='live')
    monkeypatch.setattr(exchange, '_request_order_update', AsyncMock(return_value={'code': '0', 'data': [live]}))
    monkeypatch.setattr(exchange, '_request_order_fills', AsyncMock(return_value={'code': '0', 'data': []}))
    context.loop.run_until_complete(context.owner.automatic_recovery.step(core, force=True))
    order = exchange.in_flight_orders['auto-order']
    assert order.current_state is OrderState.OPEN
    assert context.owner.automatic_recovery._attempt(order.client_order_id)['state'] == 'acknowledged'
    yield context, exchange, core, order, live
    assert transport.call.await_count == 1


def spot_bill(index, size='.0001'):
    return dict(tradeId=str(index), billId=str(20000 + index), ordId='venue-auto', clOrdId='auto-order',
                instId='BTC-USDT', side='buy', fillSz=size, fillPx='100', fee='-.001', feeCcy='USDT',
                ts=str(1700000010000 + index))


@pytest.mark.parametrize('replay_kind,changes', [
    ('timestamp', {'ts': '1700000010999'}), ('fee', {'fee': '-.002'}),
])
def test_terminal_cancellation_compares_duplicate_fill_economics(acknowledged_spot, replay_kind, changes):
    context, exchange, _, order, live = acknowledged_spot
    bill = spot_bill(701, '.03')
    terminal = dict(live, state='canceled', accFillSz='.03', uTime='1700000012000')
    exchange._request_order_update.return_value = {'code': '0', 'data': [terminal]}
    exchange._request_order_fills.return_value = {'code': '0', 'data': [bill, dict(bill, **changes)]}

    async def poll_terminal():
        await exchange._order_tracker.process_order_update(await exchange._request_order_status(order))

    context.loop.run_until_complete(poll_terminal())
    recovery = context.store.read()['recovery_state']
    conflict = replay_kind == 'fee'
    assert bool(recovery.get('halt')) is conflict
    if conflict:
        assert recovery['halt_diagnostic']['reason_code'] == 'recovery_fill_conflict'
    with context.manager.get_new_session() as db:
        assert db.get(Order, order.client_order_id).last_status == ('BuyOrderCreated' if conflict else 'OrderCancelled')
        fills = db.query(TradeFill).filter_by(order_id=order.client_order_id)
        if conflict:
            assert fills.count() == 0
        else:
            receipt = fills.one()
            assert (receipt.amount, receipt.exchange_trade_id) == (Decimal('.03'), bill['tradeId'])
            assert order.order_fills[bill['tradeId']].fill_timestamp == int(bill['ts']) / 1000


@pytest.mark.parametrize('changed', [{'fillSz': '.04'}, {'fee': '-.002'}, {'fillPx': '103'}],
                         ids=['amount', 'fee', 'price'])
def test_conflicting_duplicate_fill_requests_recovery_without_rewriting_ledger(acknowledged_spot, monkeypatch, changed):
    context, exchange, _, order, _ = acknowledged_spot
    original = spot_bill(701, '.03')
    fetch = AsyncMock()
    monkeypatch.setattr(exchange, '_request_order_fills', fetch)
    for row, halted in [(original, False), (dict(original, ts='1700000010999'), False), (dict(original, **changed), True)]:
        fetch.return_value = {'code': '0', 'data': [row]}
        context.loop.run_until_complete(exchange._update_orders_fills([order]))
        recovery = context.store.read()['recovery_state']
        assert bool(recovery.get('halt')) is halted
    assert recovery['halt_diagnostic']['reason_code'] == 'recovery_fill_conflict'
    assert not context.owner.allow_new_orders
    assert order.executed_amount_base == Decimal('.03')
    with context.manager.get_new_session() as db:
        saved = db.query(TradeFill).filter_by(order_id=order.client_order_id).one()
        assert (saved.amount, saved.price, saved.trade_fee_in_quote) == (Decimal('.03'), Decimal('100'), Decimal('.001'))


@pytest.mark.parametrize('state_type, venue_type', [(OrderType.LIMIT_MAKER, 'post_only'), (OrderType.LIMIT, 'limit')])
@pytest.mark.parametrize('acknowledged, partially_filled', [(False, False), (True, False), (True, True)])
def test_cleanup_spot_history_requires_acknowledged_native_identity(
        acknowledged_spot, monkeypatch, state_type, venue_type, acknowledged, partially_filled):
    context, exchange, core, order, live = acknowledged_spot
    from test.hummingbot.cli.test_cleanup_exchange_runtime import runtime as isolated_cleanup

    core.markets_recorder.cleanup_operation_id = 'disconnect'
    exchange._order_tracker = ClientOrderTracker(exchange)
    saved = dict(order.to_json(), order_type=state_type.name)
    restored = CleanupExchangeRuntime.restore_orders(exchange, {order.client_order_id: saved}, {
        order.client_order_id: dict(symbol=order.trading_pair, amount=order.amount, creation_pending=not acknowledged,
                                    exchange_order_id=order.exchange_order_id if acknowledged else None)})[order.client_order_id]
    monkeypatch.setattr(exchange, '_request_order_update', AsyncMock(return_value={'code': '51603', 'data': []}))
    history = dict(live, state='canceled', ordType=venue_type, cTime=str(int(order.creation_timestamp * 1000)),
                   accFillSz='.03' if partially_filled else '0')
    history_read = AsyncMock(return_value={'code': '0', 'data': [history]})
    monkeypatch.setattr(exchange, '_request_recovery_order_history', history_read)
    monkeypatch.setattr(exchange, 'cancel_all', AsyncMock(return_value=[]))
    if not acknowledged:
        with pytest.raises(OKXOrderNotFoundError):
            context.loop.run_until_complete(exchange._request_order_status(restored))
        history_read.assert_not_awaited()
        return

    instance, _ = isolated_cleanup()
    instance.core.connector_manager.connectors = {'okx': exchange}
    instance.orders = {restored.client_order_id: (exchange, restored)}
    instance.owner._refresh_orders = context.owner._refresh_orders
    if partially_filled:
        fills = AsyncMock(side_effect=[{'code': '0', 'data': []}, {'code': '0', 'data': [spot_bill(701, '.03')]}])
        monkeypatch.setattr(exchange, '_request_order_fills', fills)
        context.loop.run_until_complete(context.owner._refresh_orders(exchange, [restored]))
        assert not restored.is_done
        history_read.reset_mock()
    context.loop.run_until_complete(instance.cancel_orders())
    history_read.assert_awaited_once()
    with context.manager.get_new_session() as db:
        assert db.get(Order, order.client_order_id).last_status == 'OrderCancelled'
        if partially_filled:
            assert [call.kwargs['archive'] for call in fills.await_args_list] == [True, True]
            assert db.query(TradeFill).filter_by(order_id=order.client_order_id).one().amount == Decimal('.03')


@pytest.mark.parametrize('state,quantity,expected', [
    ('canceled', '0', OrderState.CANCELED), ('filled', '.1', OrderState.FILLED),
])
def test_cleanup_terminal_proof_survives_delayed_live_poll(acknowledged_spot, monkeypatch, state, quantity, expected):
    context, exchange, core, order, live = acknowledged_spot
    core.markets_recorder.cleanup_operation_id = 'disconnect'
    exchange._order_tracker = ClientOrderTracker(exchange)
    restored = CleanupExchangeRuntime.restore_orders(exchange, {order.client_order_id: order.to_json()}, {
        order.client_order_id: dict(symbol=order.trading_pair, amount=order.amount, creation_pending=False,
                                    exchange_order_id=order.exchange_order_id)})[order.client_order_id]
    history = dict(live, state=state, accFillSz=quantity, cTime=str(int(order.creation_timestamp * 1000)), uTime='1700000012000')
    monkeypatch.setattr(exchange, '_request_recovery_order_history', AsyncMock(return_value={'code': '0', 'data': [history]}))
    if state == 'filled':
        exchange._request_order_fills.return_value = {'code': '0', 'data': [spot_bill(701, quantity)]}

    async def replay():
        entered, release = asyncio.Event(), asyncio.Event()

        async def status(*args, **kwargs):
            if entered.is_set():
                return {'code': '51603', 'data': []}
            entered.set()
            await release.wait()
            return {'code': '0', 'data': [live]}

        exchange._request_order_update.side_effect = status
        stale = asyncio.create_task(exchange._request_order_status(restored))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await context.owner._refresh_orders(exchange, [restored])
            assert restored.current_state is expected
        finally:
            release.set()
            previous = await stale
        await exchange._order_tracker.process_order_update(previous)
        assert restored.current_state is expected
        saved = type(restored).from_json(restored.to_json())
        assert exchange._order_tracker._late_order_update(saved, previous)

    context.loop.run_until_complete(replay())
    with context.manager.get_new_session() as db:
        assert db.get(Order, order.client_order_id).last_status == ('OrderCancelled' if state == 'canceled' else 'BuyOrderCompleted')


def test_overfill_keeps_observed_quantity_and_can_accept_corrected_receipt(acknowledged_spot, monkeypatch):
    context, exchange, _, order, _ = acknowledged_spot
    fetch = AsyncMock()
    monkeypatch.setattr(exchange, '_request_order_fills', fetch)
    for row, expected in [(spot_bill(701, '.07'), Decimal('.07')),
                          (spot_bill(702, '.05'), Decimal('.07')),
                          (spot_bill(702, '.03'), Decimal('.10'))]:
        fetch.return_value = {'code': '0', 'data': [row]}
        context.loop.run_until_complete(exchange._update_orders_fills([order]))
        with context.manager.get_new_session() as db:
            assert sum(fill.amount for fill in db.query(TradeFill).filter_by(order_id=order.client_order_id)) == expected
        assert order.executed_amount_base == expected
        assert context.manager.persistence_healthy


@pytest.mark.parametrize('path', ['poll', 'refresh', 'proof'])
@pytest.mark.parametrize('count', [8, 32])
def test_one_fill_page_uses_bounded_sql_and_publishes_after_commit(acknowledged_spot, path, count, monkeypatch):
    context, exchange, core, order, live = acknowledged_spot
    recorder = core.markets_recorder
    bills = [spot_bill(701 + i) for i in range(count)]
    amount = count * Decimal('.0001')
    exchange._request_order_fills.return_value = dict(code='0', data=bills)
    exchange._request_order_update.return_value = dict(code='0', data=[
        dict(live, state='partially_filled', accFillSz=str(amount), uTime='1700000012000')])
    published, commits = [], []
    publish = recorder.publish_recorded_order_event

    def observe(market, tag, payload):
        if tag.name == 'OrderFilled':
            published.append((payload.exchange_trade_id, len(commits)))
        return publish(market, tag, payload)

    def committed(connection):
        commits.append(True)

    async def exercise():
        if path == 'poll':
            await exchange._update_orders_fills([order])
        elif path == 'refresh':
            await context.owner._refresh_orders(exchange, [order])
        else:
            updates = [exchange._trade_update_from_fill(order, bill) for bill in bills]
            async with recorder.native_order_write(exchange):
                await exchange._order_tracker.persist_proved_trades(recorder, order, updates)

    monkeypatch.setattr(recorder, 'publish_recorded_order_event', observe)
    event.listen(context.engine, 'commit', committed)
    try:
        with queries(context.engine) as statements:
            context.loop.run_until_complete(exercise())
        assert len(commits) == 1
        assert len(statements) <= 14
        with queries(context.engine) as replay:
            context.loop.run_until_complete(exercise())
        assert len(replay) <= (8 if path == 'proof' else 0)
    finally:
        event.remove(context.engine, 'commit', committed)
    assert published == [(bill['tradeId'], 1) for bill in bills]
    assert order.executed_amount_base == amount
    with context.manager.get_new_session() as db:
        assert db.query(TradeFill).filter_by(order_id=order.client_order_id).count() == count
        assert db.query(RuntimeJournal).filter_by(order_id=order.client_order_id, kind='fill').count() == count
        assert db.query(OrderStatus).filter_by(order_id=order.client_order_id, status='OrderFilled').count() == 1


@contextmanager
def acknowledged_native(owned, perpetual, side):
    with contextmanager(managed_native.__wrapped__)(owned, perpetual=perpetual, side=side) as native:
        context, exchange, recorder, _ = native
        order = exchange.in_flight_orders['auto-order']
        raw = dict(clOrdId=order.client_order_id, ordId='123', instId='BTC-USDT-SWAP' if perpetual else 'BTC-USDT',
                   side=side.name.lower(), posSide=('long' if side == TradeType.BUY else 'short') if perpetual else 'net',
                   ordType='post_only', px='100', sz='10' if perpetual else '.1', accFillSz='0',
                   cTime='1700000000000', uTime='1700000001000', state='live', tdMode='cross' if perpetual else 'cash')
        core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
        with patch.object(exchange, '_request_order_update', AsyncMock(return_value=dict(code='0', data=[raw]))), \
                patch.object(exchange, '_request_order_fills', AsyncMock(return_value=dict(code='0', data=[]))) as fills:
            context.loop.run_until_complete(context.owner.automatic_recovery.step(core, force=True))
            assert order.current_state is OrderState.OPEN
            yield context, exchange, order, raw, fills


@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('path', ['page', 'push'])
def test_committed_spot_fills_only_bridge_the_original_handoff_window(owned, side, path, monkeypatch):
    from hummingbot.core import okx_fill_proof

    with acknowledged_native(owned, False, side) as (context, exchange, order, raw, fills):
        order._local_quote_scope = (('session', 3), 'maker', 'entry', 'level')
        bills = [dict(spot_bill(i, '.05'), ordId=raw['ordId'], side=raw['side']) for i in (1, 2)]
        now = 1_000_000_000
        monkeypatch.setattr(okx_fill_proof, 'time', SimpleNamespace(monotonic_ns=lambda: now))

        async def apply():
            if path == 'page':
                fills.return_value = dict(code='0', data=bills)
                await exchange._update_orders_fills([order])
            else:
                for bill in bills:
                    trade = exchange._trade_update_from_fill(order, bill)
                    await exchange._order_tracker.apply_trade_update(trade)

        run = context.loop.run_until_complete
        assert okx_fill_proof.spot_fill_handoff_deadline(order) is None
        run(apply())
        deadline = okx_fill_proof.spot_fill_handoff_deadline(order)
        assert deadline == now + okx_fill_proof.WALLET_RECHECK_WAIT_NS
        assert not okx_fill_proof.settled_spot_fill(exchange, order)
        assert order.current_state == OrderState.OPEN
        now = deadline - 1
        run(apply())
        assert okx_fill_proof.spot_fill_handoff_deadline(order) == deadline
        now = deadline
        assert okx_fill_proof.spot_fill_handoff_deadline(order) is None
        assert exchange.in_flight_orders[order.client_order_id] is order
        with context.manager.get_new_session() as db:
            assert db.query(TradeFill).filter_by(order_id=order.client_order_id).count() == 2


@pytest.mark.parametrize('perpetual', [False, True], ids=['spot', 'swap'])
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
def test_active_page_preserves_side_and_contract_units_on_replay(owned, perpetual, side):
    with acknowledged_native(owned, perpetual, side) as (context, exchange, order, raw, fills):
        bills = [dict(spot_bill(i, '1' if perpetual else '.01'), ordId='123', instId=raw['instId'],
                      side=raw['side'], posSide=raw['posSide']) for i in range(1, 5)]
        fills.return_value = dict(code='0', data=[*bills, bills[0]])
        with queries(context.engine) as statements:
            context.loop.run_until_complete(exchange._update_orders_fills([order]))
            context.loop.run_until_complete(exchange._update_orders_fills([order]))
        assert order.executed_amount_base == Decimal('.04')
        assert len(statements) <= 14
        with context.manager.get_new_session() as db:
            rows = db.query(TradeFill).filter_by(order_id=order.client_order_id).all()
            assert len(rows) == 4
            assert all(row.amount == Decimal('.01') and row.trade_type == side.name for row in rows)


@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('perpetual', [False, True])
@pytest.mark.parametrize('reverse', [False, True])
def test_impossible_fill_page_never_commits_a_prefix_and_can_be_corrected(owned, side, perpetual, reverse):
    with acknowledged_native(owned, perpetual, side) as (context, exchange, order, raw, fills):
        half = '5' if perpetual else '.05'
        for size, expected in [('7' if perpetual else '.07', 0), (half, 2), (half, 2)]:
            bills = [dict(spot_bill(i, value), ordId='123', instId=raw['instId'], side=raw['side'],
                          posSide=raw['posSide']) for i, value in enumerate((size, half), 100)]
            if reverse:
                bills.reverse()
            fills.return_value = dict(code='0', data=bills)
            context.loop.run_until_complete(exchange._update_orders_fills([order]))
            assert len(order.order_fills) == expected
            assert order.executed_amount_base == (order.amount if expected else 0)
            assert not context.store.read()['recovery_state'].get('halt')
            with context.manager.get_new_session() as db:
                assert db.query(TradeFill).filter_by(order_id=order.client_order_id).count() == expected
                assert db.query(RuntimeJournal).filter_by(kind='fill').count() == expected


def test_restored_page_rechecks_prior_receipts_once_before_batching_new_fills(acknowledged_spot):
    context, exchange, _, order, _ = acknowledged_spot
    bills = [spot_bill(i) for i in range(1, 10)]
    exchange._request_order_fills.return_value = dict(code='0', data=bills[:1])
    context.loop.run_until_complete(exchange._update_orders_fills([order]))
    exchange.restore_tracking_states({order.client_order_id: order.to_json()})
    restored = exchange.in_flight_orders[order.client_order_id]
    assert restored._restored_fill_receipts_pending
    exchange._request_order_fills.return_value = dict(code='0', data=bills)
    with queries(context.engine) as statements:
        context.loop.run_until_complete(exchange._update_orders_fills([restored]))
    assert not restored._restored_fill_receipts_pending
    assert restored.executed_amount_base == Decimal('.0009')
    assert len(statements) <= 15


@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('rollback', [False, True])
def test_spot_book_during_fill_commit_keeps_uncommitted_execution_out_of_ledger(owned, side, rollback):
    from test.hummingbot.strategy_v2.controllers.test_quote_guard import book

    from hummingbot.strategy_v2.utils.quote_guard import observe_market

    with acknowledged_native(owned, False, side) as (context, exchange, order, raw, _):
        bills = [dict(spot_bill(i, '.05'), ordId=raw['ordId'], side=raw['side']) for i in (1, 2)]
        trades = [exchange._trade_update_from_fill(order, bill) for bill in bills]
        before = order.to_json()
        now = 1700000011
        snapshot = book(timestamp=now)
        committing = context.loop.create_future()
        release = threading.Event()

        def sample():
            return observe_market(exchange, snapshot, order.trading_pair, now=now, max_age_seconds=10,
                                  max_levels=5, max_orders=10)

        def hold_commit(session):
            if session.info.get('worker_order_owner') is context.owner:
                context.loop.call_soon_threadsafe(committing.set_result, None)
                assert release.wait(5)
                if rollback:
                    raise RuntimeError('rollback staged fills')

        async def exercise():
            assert sample().detail == 'inconsistent_own_depth'
            task = asyncio.create_task(exchange._order_tracker.apply_trade_updates(order, trades))
            try:
                done, _ = await asyncio.wait((committing, task), timeout=5, return_when=asyncio.FIRST_COMPLETED)
                assert committing in done and not task.done()
                assert sample().market_mid == 100
                assert order.to_json() == before
                with context.manager.get_new_session() as db:
                    assert db.query(TradeFill).count() == 0
            finally:
                release.set()
                if rollback:
                    with pytest.raises(RuntimeError, match='rollback staged fills'):
                        await task
                else:
                    assert await task

        event.listen(context.manager._session_cls, 'before_commit', hold_commit)
        try:
            context.loop.run_until_complete(exercise())
        finally:
            event.remove(context.manager._session_cls, 'before_commit', hold_commit)
        assert order.executed_amount_base == (0 if rollback else order.amount)
        assert sample().market_mid == (None if rollback else 100)
        with context.manager.get_new_session() as db:
            assert db.query(TradeFill).count() == (0 if rollback else 2)


@pytest.mark.parametrize('failure', ['owner', 'commit'])
def test_live_page_failure_never_publishes_an_uncommitted_fill(acknowledged_spot, failure):
    context, exchange, core, order, _ = acknowledged_spot
    updates = [exchange._trade_update_from_fill(order, spot_bill(i)) for i in range(8)]
    before = order.to_json()

    def fail(session, *args):
        if failure == 'owner':
            context.owner.connection.invalidate()
        else:
            raise RuntimeError('synthetic commit failure')

    hook = 'after_flush' if failure == 'owner' else 'before_commit'
    event.listen(context.manager._session_cls, hook, fail)
    try:
        with patch.object(core.markets_recorder, 'finish_recorded_fill') as ack, \
                patch.object(core.markets_recorder, 'publish_recorded_order_event') as publish:
            with pytest.raises(OwnershipLost if failure == 'owner' else RuntimeError):
                context.loop.run_until_complete(exchange._order_tracker.apply_trade_updates(order, updates))
            ack.assert_not_called()
            publish.assert_not_called()
    finally:
        event.remove(context.manager._session_cls, hook, fail)
    assert order.to_json() == before
    with context.engine.connect() as db:
        assert not db.execute(select(TradeFill.exchange_trade_id)).all()
        assert not db.execute(select(RuntimeJournal.id).where(RuntimeJournal.kind == 'fill')).all()
        assert not db.execute(select(OrderStatus.id).where(OrderStatus.status == 'OrderFilled')).all()


@pytest.mark.parametrize('count', [1, 3])
@pytest.mark.parametrize('new_id', [None, 'replacement'])
def test_waiting_page_cannot_apply_to_reused_order_id(acknowledged_spot, monkeypatch, count, new_id):
    context, exchange, core, order, _ = acknowledged_spot
    tracker, recorder = exchange._order_tracker, core.markets_recorder
    fills = [exchange._trade_update_from_fill(order, spot_bill(i)) for i in range(count)]
    waiting = asyncio.Event()
    acquire = recorder.order_writes.acquire

    async def queued(**kwargs):
        waiting.set()
        return await acquire(**kwargs)

    async def exercise():
        async with recorder.order_writes:
            monkeypatch.setattr(recorder.order_writes, 'acquire', queued)
            task = asyncio.create_task(tracker.apply_trade_updates(order, fills))
            await asyncio.wait_for(waiting.wait(), 2)
            tracker.start_tracking_order(InFlightOrder(
                order.client_order_id, order.trading_pair, order.order_type, order.trade_type,
                order.amount, order.creation_timestamp + 60, order.price, exchange_order_id=new_id))
        await asyncio.wait_for(task, 2)

    context.loop.run_until_complete(exercise())
    assert not tracker.fetch_fillable_order(order.client_order_id).order_fills
    with context.engine.connect() as db:
        assert not db.execute(select(TradeFill.exchange_trade_id)).all()


def test_combined_read_is_checked_before_splitting_writer_batches(acknowledged_spot):
    from hummingbot.connector.okx_order_status import FILL_PAGE_SIZE

    context, exchange, _, order, _ = acknowledged_spot
    updates = [exchange._trade_update_from_fill(order, spot_bill(i)) for i in range(FILL_PAGE_SIZE)]
    updates.append(exchange._trade_update_from_fill(order, spot_bill(FILL_PAGE_SIZE, '.1')))
    assert not context.loop.run_until_complete(exchange._order_tracker.apply_trade_updates(order, updates))
    assert not order.order_fills
    with context.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == 0


def test_page_revalidated_after_concurrent_proof_cannot_fall_back_to_partial_writes(acknowledged_spot, monkeypatch):
    context, exchange, core, order, _ = acknowledged_spot
    tracker, recorder = exchange._order_tracker, core.markets_recorder
    page = [exchange._trade_update_from_fill(order, spot_bill(i, '.04')) for i in (1, 2)]
    concurrent = exchange._trade_update_from_fill(order, spot_bill(3, '.05'))
    waiting = asyncio.Event()
    acquire = recorder.order_writes.acquire

    async def queued(**kwargs):
        waiting.set()
        return await acquire(**kwargs)

    async def exercise():
        async with recorder.native_order_write(exchange):
            monkeypatch.setattr(recorder.order_writes, 'acquire', queued)
            task = asyncio.create_task(tracker.apply_trade_updates(order, page))
            await asyncio.wait_for(waiting.wait(), 2)
            await tracker.persist_proved_trade(recorder, order, concurrent)
        assert not await asyncio.wait_for(task, 2)

    context.loop.run_until_complete(exercise())
    assert set(order.order_fills) == {'3'}
    with context.manager.get_new_session() as db:
        assert db.query(TradeFill).filter_by(order_id=order.client_order_id).one().exchange_trade_id == '3'


def test_native_fill_batch_respects_ledger_quantity_even_if_tracker_missed_existing_fill(acknowledged_spot):
    context, exchange, core, order, _ = acknowledged_spot
    recorder = core.markets_recorder
    tracker = exchange._order_tracker
    first = exchange._trade_update_from_fill(order, spot_bill(701, '.07'))
    fills = [exchange._trade_update_from_fill(order, spot_bill(identity, '.02')) for identity in (702, 703)]
    before = order.to_json()
    context.loop.run_until_complete(tracker.apply_trade_update(first))
    tracker.restore_tracking_states({order.client_order_id: before})

    async def apply():
        async with recorder.native_order_write(exchange):
            await tracker.persist_proved_trades(recorder, order, fills)

    with pytest.raises(ValueError, match='exceeds the durable order quantity'):
        context.loop.run_until_complete(apply())
    with context.manager.get_new_session() as db:
        row = db.query(TradeFill).filter_by(order_id=order.client_order_id).one()
        assert (row.exchange_trade_id, row.amount) == ('701', Decimal('.07'))


@pytest.mark.parametrize('invalid', [dict(fillSz='0'), dict(fillSz='-.02'), dict(fillSz='NaN'),
                                     dict(fillPx='0'), dict(fillPx='101'), dict(side='sell'), dict(instId='ETH-USDT')])
def test_invalid_rest_fill_does_not_consume_the_trade_id(acknowledged_spot, monkeypatch, invalid):
    context, exchange, _, order, _ = acknowledged_spot
    fetch = AsyncMock()
    monkeypatch.setattr(exchange, '_request_order_fills', fetch)

    valid = spot_bill(33, '.02')
    companion = spot_bill(34, '.01')
    for index, row in enumerate((dict(valid, **invalid), valid, valid)):
        fetch.return_value = dict(code='0', data=[row, companion])
        context.loop.run_until_complete(exchange._update_orders_fills([order]))
        assert order.executed_amount_base == (Decimal('.01') if index == 0 else Decimal('.03'))

    with context.manager.get_new_session() as db:
        fills = db.query(TradeFill).filter_by(order_id=order.client_order_id).order_by(TradeFill.exchange_trade_id).all()
        assert [(fill.exchange_trade_id, fill.amount, fill.price, fill.trade_type) for fill in fills] == [
            ('33', Decimal('.02'), Decimal('100'), 'BUY'), ('34', Decimal('.01'), Decimal('100'), 'BUY')]


def test_queued_fill_still_matches_the_tracked_native_order_before_commit(acknowledged_spot):
    context, exchange, _, order, _ = acknowledged_spot
    tracker = exchange._order_tracker
    matching = exchange._trade_update_from_fill(order, spot_bill(33, '.02'))
    foreign = matching._replace(exchange_order_id='older-order')

    async def apply():
        await tracker.apply_trade_update(foreign)
        assert not order.order_fills
        with context.manager.get_new_session() as db:
            assert db.query(TradeFill).filter_by(order_id=order.client_order_id).count() == 0
        await tracker.apply_trade_update(matching)
        await tracker.apply_trade_update(matching)

    context.loop.run_until_complete(apply())
    with context.manager.get_new_session() as db:
        fill = db.query(TradeFill).filter_by(order_id=order.client_order_id).one()
        assert fill.amount == order.executed_amount_base == Decimal('.02')


def test_live_poll_cannot_use_history_for_an_unacknowledged_order(managed_native, monkeypatch):
    context, exchange, _, _ = managed_native
    order = exchange.in_flight_orders['auto-order']
    order.update_exchange_order_id('unproved')
    monkeypatch.setattr(exchange, '_request_order_update', AsyncMock(return_value={'code': '51603', 'data': []}))
    history = AsyncMock()
    monkeypatch.setattr(exchange, '_request_recovery_order_history', history)
    context.loop.run_until_complete(exchange._update_orders())
    history.assert_not_awaited()
    with context.manager.get_new_session() as db:
        assert db.get(Order, order.client_order_id).creation_pending


@pytest.mark.parametrize('cold', [False, True], ids=['live', 'restart'])
@pytest.mark.parametrize('wrong_id', [False, True], ids=['matched', 'wrong-exchange-id'])
def test_acknowledged_spot_checks_exact_terminal_history_on_explicit_absence(
        acknowledged_spot, monkeypatch, cold, wrong_id):
    from hummingbot.connector.client_order_tracker import ClientOrderTracker
    from hummingbot.core.bot_ownership import BotOwnership
    from hummingbot.core.order_submission_guard import SubmissionBlocked, install_guard

    context, exchange, core, order, live = acknowledged_spot
    run = context.loop.run_until_complete
    terminal = dict(live, state='canceled', cTime=str(int(order.creation_timestamp * 1000)),
                    ordId='unrelated' if wrong_id else order.exchange_order_id)
    exchange._request_order_update.return_value = {'code': '51603', 'data': []}
    history = AsyncMock(return_value={'code': '0', 'data': [terminal]})
    monkeypatch.setattr(exchange, '_request_recovery_order_history', history)

    async def poll():
        update = await exchange._request_order_status(order)
        await exchange._order_tracker.process_order_update(update)

    successor = None
    try:
        if cold:
            context.owner.release()
            successor = BotOwnership(context.engine, 'hummingbot')
            assert successor.try_acquire()
            install_guard(successor)
            run(successor.prepare(1, 'test.yml'))
            successor.connectors = {'okx': exchange}
            monkeypatch.setattr(exchange, '_order_tracker', ClientOrderTracker(exchange))
            monkeypatch.setattr(successor.automatic_recovery, 'note_bootstrap_wait',
                                AsyncMock(side_effect=AssertionError('Matched history must not wait for another poll')))
            operation = successor.automatic_recovery.restore(core)
        else:
            operation = poll()
        if wrong_id:
            with pytest.raises(SubmissionBlocked, match='recovery_order_identity_mismatch'):
                run(operation)
        else:
            run(operation)
        assert history.await_count > 0
        with context.manager.get_new_session() as db:
            saved = db.get(Order, order.client_order_id)
            assert saved.exchange_order_id == live['ordId']
            assert saved.last_status == ('BuyOrderCreated' if wrong_id else 'OrderCancelled')
            assert db.query(TradeFill).count() == 0
    finally:
        if successor is not None:
            successor.release()
            install_guard(context.owner)


@pytest.mark.parametrize('proved,stale_state', [('filled', 'live'), ('filled', 'canceled'), ('canceled', 'filled')])
def test_proved_terminal_order_survives_an_older_inflight_poll(acknowledged_spot, proved, stale_state):
    context, exchange, _, order, live = acknowledged_spot
    tracker = exchange._order_tracker
    expected = OrderState.FILLED if proved == 'filled' else OrderState.CANCELED

    async def replay():
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed(order):
            entered.set()
            await release.wait()
            return {'code': '0', 'data': [dict(live, state=stale_state, accFillSz='.1' if stale_state == 'filled' else '0')]}

        exchange._request_order_update.side_effect = delayed
        stale = asyncio.create_task(exchange._request_order_status(order))
        try:
            await entered.wait()
            terminal = dict(live, state=proved, uTime='1700000010001')
            if proved == 'filled':
                bill = spot_bill(1, '.1')
                await tracker.apply_trade_update(exchange._trade_update_from_fill(order, bill))
                terminal['accFillSz'] = '.1'
            await tracker.process_order_update(exchange._order_update_from_data(order, terminal))
            assert order.current_state is expected and order.client_order_id not in exchange.in_flight_orders
        finally:
            release.set()
            old_status = await stale
        await tracker.process_order_update(old_status)
        await tracker.process_order_update(old_status._replace(new_state=OrderState.FAILED))
        restored = type(order).from_json(order.to_json())
        assert tracker._late_order_update(restored, old_status)

    context.loop.run_until_complete(replay())
    assert tracker.fetch_cached_order(order.client_order_id).current_state is expected
    with context.manager.get_new_session() as db:
        assert db.get(Order, order.client_order_id).last_status == ('BuyOrderCompleted' if proved == 'filled' else 'OrderCancelled')
        assert db.query(TradeFill).filter_by(order_id=order.client_order_id).count() == int(proved == 'filled')


def test_history_fill_waits_for_receipts_and_can_be_projected_after_owner_loss(acknowledged_spot, monkeypatch):
    from test.integration.postgres.test_automatic_recovery import orchestrator

    from hummingbot.connector.client_order_tracker import ClientOrderTracker
    from hummingbot.core.bot_ownership import BotOwnership
    from hummingbot.core.order_submission_guard import install_guard
    from hummingbot.core.rate_oracle.rate_oracle import RateOracle
    from hummingbot.model.runtime_journal import RuntimeJournal

    context, exchange, core, order, live = acknowledged_spot
    run = context.loop.run_until_complete
    monkeypatch.setattr(RateOracle.get_instance(), '_prices', {'BTC-USDT': Decimal('100')})
    bill = spot_bill(1, '.1')
    terminal = dict(live, state='filled', accFillSz='.1', cTime=str(int(order.creation_timestamp * 1000)), uTime=bill['ts'])
    exchange._request_order_update.return_value = {'code': '51603', 'data': []}
    history = AsyncMock(return_value={'code': '0', 'data': [terminal]})
    monkeypatch.setattr(exchange, '_request_recovery_order_history', history)

    async def poll():
        update = await exchange._request_order_status(order)
        await exchange._order_tracker.process_order_update(update)

    history.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        run(poll())
    assert order.is_open and exchange._order_tracker.needs_short_status_poll()
    history.side_effect = None
    run(poll())
    assert order.is_open and order._terminal_proof_pending
    exchange._request_order_fills.return_value = {'code': '0', 'data': [bill]}
    run(poll())
    assert order.current_state is OrderState.FILLED

    context.owner.release()
    successor = BotOwnership(context.engine, 'hummingbot')
    try:
        assert successor.try_acquire()
        install_guard(successor)
        run(successor.prepare(1, 'test.yml'))
        successor.connectors = {'okx': exchange}
        core.strategy = SimpleNamespace(executor_orchestrator=orchestrator())
        monkeypatch.setattr(exchange, '_order_tracker', ClientOrderTracker(exchange))
        monkeypatch.setattr(successor.automatic_recovery, 'note_bootstrap_wait',
                            AsyncMock(side_effect=AssertionError('Complete historical proof must settle')))
        run(successor.automatic_recovery.restore(core))
        run(successor.automatic_recovery.project(core))
        run(successor.automatic_recovery.project(core))
        position, = core.markets_recorder.get_all_positions()
        assert (position.amount, position.cum_fees_quote) == (Decimal('.1'), Decimal('.001'))
        with context.manager.get_new_session() as db:
            assert db.query(TradeFill).filter_by(order_id=order.client_order_id).count() == 1
            assert db.query(RuntimeJournal).filter_by(kind='hold', applied=True).count() == 1
            assert db.query(RuntimeJournal).filter_by(kind='fill', order_id=order.client_order_id, applied=False).count() == 0
    finally:
        successor.release()
        install_guard(context.owner)


def test_partial_fill_pages_commit_and_replay_without_duplicate_writes(acknowledged_spot, monkeypatch):
    context, exchange, core, order, _ = acknowledged_spot
    bills = [spot_bill(i) for i in range(101, 0, -1)]
    second_page = {'code': '50011', 'data': []}

    async def page(order, *, after=None, limit=100):
        return {'code': '0', 'data': bills[:100]} if after is None else second_page

    monkeypatch.setattr(exchange, '_request_order_fills', page)
    recorder = core.markets_recorder
    writer = Mock(wraps=recorder.native_order_lock)
    monkeypatch.setattr(recorder, 'native_order_lock', writer)
    pages = [(None, 1, 100), (None, 0, 100), ({'code': '0', 'data': bills[100:]}, 1, 101), (None, 0, 101)]
    for response, expected_writes, expected_total in pages:
        if response is not None:
            second_page = response
        writer.reset_mock()
        context.loop.run_until_complete(exchange._update_orders_fills([order]))
        with context.manager.get_new_session() as db:
            assert db.query(TradeFill).filter_by(order_id=order.client_order_id).count() == expected_total
        assert order.executed_amount_base == Decimal('.0001') * expected_total
        assert writer.call_count == expected_writes


@pytest.mark.parametrize('missing_status', [True, False], ids=['new-fills-during-absence', 'paged-live-fills'])
def test_live_fill_receipts_survive_until_positive_terminal_status(managed_native, missing_status):
    context, exchange, recorder, transport = managed_native
    run = context.loop.run_until_complete
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    identity = 'auto-order'
    native = dict(clOrdId=identity, ordId='venue-auto', instId='BTC-USDT', side='buy', ordType='post_only',
                  px='100', sz='.1', accFillSz='0', uTime='1700000001000', state='live')
    bills = []

    async def read_fills(order, *, after=None, limit=100, archive=False):
        rows = [bill for bill in reversed(bills) if after is None or int(bill['billId']) < int(after)]
        return dict(code='0', data=rows[:int(limit)])

    status = AsyncMock(return_value=dict(code='0', data=[native]))
    with patch.object(exchange, '_request_order_update', status), patch.object(exchange, '_request_order_fills', read_fills), \
            patch.object(exchange, '_request_recovery_order_history', AsyncMock(return_value={'code': '0', 'data': []})):
        run(context.owner.automatic_recovery.step(core, force=True))
        order = exchange.in_flight_orders[identity]
        assert order.current_state == OrderState.OPEN
        count = 4 if missing_status else 101
        if missing_status:
            status.return_value = dict(code='51603', data=[])
        for i in range(1, count + 1):
            bills.append(dict(tradeId=str(i), billId=str(20000 + i), ordId=native['ordId'], clOrdId=identity,
                              instId=native['instId'], side='buy', fillSz='.0001', fillPx='100',
                              fee='-.001', feeCcy='USDT', ts=str(1700000001000 + i)))
            if missing_status:
                run(exchange._update_order_status())
        # A duplicate page must neither add a fill nor turn an acknowledged order into a failure.
        run(exchange._update_order_status())
        assert exchange.in_flight_orders.get(identity) is order
        quantity = Decimal('.0001') * count
        assert order.executed_amount_base == quantity
        with context.manager.get_new_session() as db:
            receipts = db.query(TradeFill).filter_by(order_id=identity).all()
            assert len(receipts) == count and sum(row.amount for row in receipts) == quantity
            assert all(row.trade_fee['flat_fees'] == [{'token': 'USDT', 'amount': '0.001'}] for row in receipts)
            assert db.get(Order, identity).last_status != 'OrderFailure'
        last_fill_ms = int(bills[-1]['ts'])
        native.update(state='partially_filled', accFillSz=str(quantity), uTime=str(last_fill_ms))
        status.return_value = dict(code='0', data=[native])

        async def observe_partial():
            await exchange._update_orders()
            while order.current_state != OrderState.PARTIALLY_FILLED:
                await asyncio.sleep(.001)

        run(asyncio.wait_for(observe_partial(), 3))
        assert order.current_state == OrderState.PARTIALLY_FILLED
        native.update(state='canceled', uTime=str(last_fill_ms + 1))

        async def finish():
            await exchange._update_orders()
            while identity in exchange.in_flight_orders:
                await asyncio.sleep(.001)

        run(asyncio.wait_for(finish(), 5))
        with context.manager.get_new_session() as db:
            assert db.get(Order, identity).last_status == 'OrderCancelled'
            assert db.query(TradeFill).filter_by(order_id=identity).count() == count
        assert transport.call.await_count == 1


def test_active_order_survives_intermittent_status_read_failures(managed_native):
    context, exchange, recorder, transport = managed_native
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    identity = 'auto-order'
    live = dict(code='0', data=[dict(
        clOrdId=identity, ordId='venue-auto', instId='BTC-USDT', side='buy', ordType='post_only',
        px='100', sz='.1', accFillSz='0', uTime='1700000001000', state='live')])
    with patch.object(exchange, '_request_order_update', AsyncMock(return_value=live)) as status, \
            patch.object(exchange, '_request_order_fills', AsyncMock(return_value=dict(code='0', data=[]))):
        context.loop.run_until_complete(context.owner.automatic_recovery.step(core, force=True))
        order = exchange.in_flight_orders[identity]
        assert order.current_state == OrderState.OPEN and identity not in context.owner.sent_intents
        with context.manager.get_new_session() as db:
            before = db.get(Order, identity).last_status
        for error in (TimeoutError(), OSError('gateway unavailable'), {'code': '50011', 'data': []},
                      {'code': '0', 'data': []}):
            status.side_effect = [error, live]
            context.loop.run_until_complete(exchange._update_order_status())
            assert not exchange._order_tracker._order_not_found_records.get(identity)
            context.loop.run_until_complete(exchange._update_order_status())
        assert order.current_state == OrderState.OPEN and identity not in exchange._order_tracker.lost_orders
        with context.manager.get_new_session() as db:
            assert db.get(Order, identity).last_status == before
        assert transport.call.await_count == 1


@contextmanager
def expect_entry_completion(exchange, order):
    """Exercise the executor callback before the recorder retires the native order."""
    from hummingbot.strategy_v2.executors.position_executor.data_types import (
        PositionExecutorConfig,
        TripleBarrierConfig,
    )
    from hummingbot.strategy_v2.executors.position_executor.position_executor import PositionExecutor
    from hummingbot.strategy_v2.models.base import RunnableStatus
    from hummingbot.strategy_v2.models.executors import TrackedOrder

    config = PositionExecutorConfig(
        timestamp=order.creation_timestamp, connector_name=exchange.name, trading_pair=order.trading_pair,
        mm_session_id='mm-auto', mm_generation=0, side=order.trade_type, amount=order.amount,
        entry_price=order.price, use_configured_entry_price=True,
        triple_barrier_config=TripleBarrierConfig(open_order_type=order.order_type))
    notified = Mock()
    executor = PositionExecutor(SimpleNamespace(connectors={exchange.name: exchange},
                                                notify_executor_entry_filled=notified), config)
    executor._status = RunnableStatus.RUNNING
    executor._open_order = TrackedOrder(order.client_order_id)
    executor._open_order.order = order
    executor.register_events()
    try:
        yield
        notified.assert_called_once_with(executor)
        assert executor.spot_retention_entry() is order
    finally:
        executor.unregister_events()


@pytest.mark.parametrize('outcome', ['zero_cancel', 'partial_cancel', 'filled', 'missing_fill', 'not_found'])
def test_missing_ws_terminal_is_polled_and_only_complete_receipts_retire_the_order(managed_native, outcome):
    from hummingbot.core.okx_fill_proof import settled_spot_fill

    context, exchange, recorder, transport = managed_native
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    status = dict(clOrdId='auto-order', ordId='venue-auto', instId='BTC-USDT', side='buy', ordType='post_only',
                  px='100', sz='.1', accFillSz='0', uTime='1700000001000', state='live')
    fills = []
    identity = context.owner.owner_uuid, context.owner.generation, context.owner.backend_pid
    with patch.object(exchange, '_request_order_update', AsyncMock(side_effect=lambda *a, **k: {'code': '0', 'data': [dict(status)]})), \
            patch.object(exchange, '_request_recovery_order_history', AsyncMock(return_value={'code': '0', 'data': []})), \
            patch.object(exchange, '_request_order_fills', AsyncMock(side_effect=lambda *a, **k: {'code': '0', 'data': list(fills)})):
        context.loop.run_until_complete(context.owner.automatic_recovery.step(core, force=True))
        order = exchange.in_flight_orders['auto-order']
        assert order.current_state == OrderState.OPEN
        with patch.object(exchange, '_place_cancel', AsyncMock(return_value=True)):
            context.loop.run_until_complete(exchange._execute_order_cancel_and_process_update(order))
            context.loop.run_until_complete(asyncio.sleep(0))
        assert order.current_state == OrderState.PENDING_CANCEL and not order.is_done
        with context.manager.get_new_session() as db:
            assert db.query(TradeFill).count() == 0

        quantity = '.04' if outcome == 'partial_cancel' else '.1' if outcome in ('filled', 'missing_fill') else '0'
        status.update(state='filled' if outcome in ('filled', 'missing_fill') else 'canceled', accFillSz=quantity)
        if outcome in ('partial_cancel', 'filled'):
            fills.append(dict(tradeId='native-fill', billId='1', ordId='venue-auto', fillSz=quantity,
                              instId='BTC-USDT', side='buy', fillPx='100', fee='-.01', feeCcy='USDT', ts='1700000001000'))
        if outcome == 'partial_cancel':
            status.update(state='partially_filled')
            context.loop.run_until_complete(exchange._update_order_status())
            context.loop.run_until_complete(asyncio.sleep(0))
            assert order.current_state == OrderState.PENDING_CANCEL and order.executed_amount_base == Decimal('.04')
            status.update(state='canceled')
        if outcome == 'not_found':
            exchange._request_order_update.return_value = None
            exchange._request_order_update.side_effect = lambda *a, **k: {'code': '51603', 'data': []}

        async def run():
            # Another topic/heartbeat keeps WS fresh; no order event is delivered.
            exchange._last_timestamp = 121
            exchange._poll_notifier.clear()
            exchange.tick(125)
            assert exchange._poll_notifier.is_set()
            await exchange._update_order_status()
            if outcome in ('missing_fill', 'not_found'):
                for _ in range(100):
                    await asyncio.sleep(.001)
                    if not context.owner.terminal_tasks:
                        break
                assert 'auto-order' in exchange.in_flight_orders and not order.is_done
                assert exchange._get_poll_interval(125) == 5
                if outcome == 'missing_fill':
                    assert order._terminal_proof_pending
            else:
                async def terminal():
                    while 'auto-order' in exchange.in_flight_orders:
                        await asyncio.sleep(.001)
                await asyncio.wait_for(terminal(), 3)
                assert exchange._get_poll_interval(125) == 120

        # Reuse the native tracker rather than replacing it with a test writer.
        completion = expect_entry_completion(exchange, order) if outcome == 'filled' else nullcontext()
        with patch.object(type(exchange._user_stream_tracker), 'last_recv_time', new_callable=PropertyMock, return_value=125), completion:
            context.loop.run_until_complete(run())
        context.owner.check_owner()
        assert identity == (context.owner.owner_uuid, context.owner.generation, context.owner.backend_pid)
        assert transport.call.await_count == 1  # Initial ambiguous submission; no replacement POST.
        assert settled_spot_fill(exchange, order) is (outcome == 'filled')
        with context.manager.get_new_session() as db:
            saved = db.get(Order, 'auto-order')
            receipts = db.query(TradeFill).filter_by(order_id='auto-order').all()
            if outcome in ('missing_fill', 'not_found'):
                assert saved.last_status not in ('OrderCancelled', 'BuyOrderCompleted', 'OrderFailure')
                assert not receipts
            else:
                assert saved.last_status == ('BuyOrderCompleted' if outcome == 'filled' else 'OrderCancelled')
                assert len(receipts) == int(Decimal(quantity) > 0)
                if receipts:
                    assert receipts[0].amount == Decimal(quantity)
                    assert receipts[0].trade_fee['flat_fees'] == [{'token': 'USDT', 'amount': '0.01'}]


@pytest.mark.parametrize('field,value', [('trade_type', 'SELL'), ('market', 'okx_perpetual')])
def test_terminal_proof_rejects_mismatched_durable_receipt(acknowledged_spot, field, value):
    context, exchange, _, order, live = acknowledged_spot
    exchange._request_order_fills.return_value = dict(code='0', data=[spot_bill(1, '.02')])
    context.loop.run_until_complete(exchange._update_orders_fills([order]))
    with context.engine.begin() as db:
        assert db.execute(TradeFill.__table__.update().where(TradeFill.order_id == order.client_order_id)
                          .values(**{field: value})).rowcount == 1
    live.update(state='canceled', accFillSz='.02', uTime='1700000012000')
    status = context.loop.run_until_complete(exchange._request_order_status(order))
    context.loop.run_until_complete(exchange._order_tracker.process_order_update(status))
    assert order.is_open and not getattr(order, '_managed_terminal_proved', False)
    assert context.store.read()['recovery_state']['halt_diagnostic']['reason_code'] == 'recovery_fill_conflict'


@pytest.mark.parametrize('changes', [dict(fee='-.07'), dict(fillSz='.03'), dict(fillPx='99')])
def test_conflicting_page_is_rejected_before_first_write(acknowledged_spot, changes, monkeypatch):
    context, exchange, core, order, _ = acknowledged_spot
    publish = Mock()
    monkeypatch.setattr(core.markets_recorder, 'publish_recorded_order_event', publish)
    bill = spot_bill(1, '.02')
    exchange._request_order_fills.return_value = dict(code='0', data=[spot_bill(2), bill, dict(bill, **changes)])
    context.loop.run_until_complete(exchange._update_orders_fills([order]))
    assert context.store.read()['recovery_state']['halt_diagnostic']['reason_code'] == 'recovery_fill_conflict'
    assert not order.order_fills and order.executed_amount_base == 0
    publish.assert_not_called()
    with context.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == 0
        assert db.query(RuntimeJournal).filter_by(kind='fill').count() == 0


@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
def test_swap_pair_history_batches_per_order_and_retains_cursor_on_invalid_price(owned, side):
    with contextmanager(managed_native.__wrapped__)(owned, perpetual=True, side=side) as native:
        context, exchange, recorder, _ = native
        order = exchange.in_flight_orders['auto-order']
        buy = side == TradeType.BUY
        raw = dict(clOrdId=order.client_order_id, ordId='123', instId='BTC-USDT-SWAP', side=side.name.lower(),
                   posSide='long' if buy else 'short', ordType='post_only', px='100', sz='10', accFillSz='0',
                   cTime='1700000000000', uTime='1700000001000', state='live', tdMode='cross')
        core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
        with patch.object(exchange, '_request_order_update', AsyncMock(return_value=dict(code='0', data=[raw]))), \
                patch.object(exchange, '_request_order_fills', AsyncMock(return_value=dict(code='0', data=[]))):
            context.loop.run_until_complete(context.owner.automatic_recovery.step(core, force=True))
        bills = [dict(spot_bill(i, '.1'), ordId='123', instId=raw['instId'], side=raw['side'], posSide=raw['posSide'])
                 for i in range(1, 33)]
        exchange._api_get = AsyncMock(return_value=dict(code='0', data=bills))
        with queries(context.engine) as sql:
            context.loop.run_until_complete(exchange._update_pair_trade_history('BTC-USDT'))
        assert len(order.order_fills) == 32 and order.executed_amount_base == Decimal('.032')
        assert len(sql) <= 14
        cursor = exchange._last_trade_history_ms['BTC-USDT']
        bills.append(dict(bills[-1], tradeId='33', ts=str(cursor + 5000), fillPx='101' if buy else '99'))
        context.loop.run_until_complete(exchange._update_pair_trade_history('BTC-USDT'))
        assert len(order.order_fills) == 32 and exchange._last_trade_history_ms['BTC-USDT'] == cursor
        bills[-1]['fillPx'] = '99' if buy else '101'
        context.loop.run_until_complete(exchange._update_pair_trade_history('BTC-USDT'))
        assert len(order.order_fills) == 33 and exchange._last_trade_history_ms['BTC-USDT'] == cursor + 5000


def test_terminal_fast_path_cannot_certify_legacy_fill_above_limit(acknowledged_spot):
    context, exchange, _, order, live = acknowledged_spot
    exchange._request_order_fills.return_value = dict(code='0', data=[spot_bill(1, '.02')])
    run = context.loop.run_until_complete
    run(exchange._update_orders_fills([order]))
    # Simulate a checkpoint and ledger that agree on a legacy out-of-limit execution.
    order.order_fills['1'] = order.order_fills['1']._replace(fill_price=Decimal('101'), fill_quote_amount=Decimal('2.02'))
    order.executed_amount_quote = Decimal('2.02')
    with context.engine.begin() as db:
        db.execute(TradeFill.__table__.update().where(TradeFill.order_id == order.client_order_id).values(price=101))
    live.update(state='canceled', accFillSz='.02', uTime='1700000012000')
    run(exchange._order_tracker.process_order_update(run(exchange._request_order_status(order))))
    assert order.is_open and not getattr(order, '_managed_terminal_proved', False)
    assert context.store.read()['recovery_state']['halt_diagnostic']['reason_code'] == 'recovery_fill_values_invalid'


@pytest.mark.parametrize('fee', ['', None, 'NaN', 'bad'])
def test_terminal_invalid_fee_reports_specific_halt_without_recording_fill(acknowledged_spot, fee):
    context, exchange, _, order, live = acknowledged_spot
    live.update(state='canceled', accFillSz='.02', uTime='1700000011000')
    exchange._request_order_fills.return_value = dict(code='0', data=[dict(spot_bill(1, '.02'), fee=fee)])
    run = context.loop.run_until_complete
    run(exchange._order_tracker.process_order_update(run(exchange._request_order_status(order))))
    assert context.store.read()['recovery_state']['halt_diagnostic']['reason_code'] == 'recovery_fill_fee_invalid'
    assert order.is_open and not order.order_fills
    with context.engine.connect() as db:
        assert not db.execute(select(TradeFill.exchange_trade_id)).all()


@pytest.mark.parametrize('count', [1, 2])
def test_proved_fills_cannot_be_written_to_a_reused_client_id(acknowledged_spot, count):
    context, exchange, core, order, _ = acknowledged_spot
    tracker, recorder = exchange._order_tracker, core.markets_recorder
    updates = [exchange._trade_update_from_fill(order, spot_bill(i)) for i in range(count)]
    replacement = InFlightOrder(order.client_order_id, order.trading_pair, order.order_type, order.trade_type,
                                order.amount, order.creation_timestamp + 60, order.price)
    tracker.start_tracking_order(replacement)

    async def write():
        async with recorder.native_order_write(exchange, operation='fill'):
            await tracker.persist_proved_trades(recorder, order, updates)

    with pytest.raises(IOError, match='replaced'):
        context.loop.run_until_complete(write())
    assert not replacement.order_fills
    with context.engine.connect() as db:
        assert not db.execute(select(TradeFill.exchange_trade_id)).all()


@pytest.mark.parametrize('case', ['exact', 'overflow', 'missing-fee', 'invalid-price'])
def test_automatic_recovery_handles_full_pages_and_invalid_fees_without_rescanning(managed_native, monkeypatch, case):
    context, exchange, recorder, _ = managed_native
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    status = dict(clOrdId='auto-order', ordId='venue-auto', instId='BTC-USDT', side='buy', ordType='post_only',
                  tdMode='cash', px='100', sz='.1', accFillSz='.1', cTime='1700000000000',
                  uTime='1700000099000', state='filled')
    monkeypatch.setattr('hummingbot.core.automatic_recovery.MAX_ORDER_PROOF_PAGES', 1)
    page = [spot_bill(i, '.001') for i in range(200, 100, -1)]
    tail = []
    if case == 'overflow':
        page[0]['fillSz'] = '.0005'
        tail = [spot_bill(100, '.0005')]
    elif case == 'missing-fee':
        page = [dict(spot_bill(200, '.1'), fee=None)]
    elif case == 'invalid-price':
        page = [dict(spot_bill(200, '.1'), fillPx='101')]
    reads = AsyncMock(side_effect=[dict(code='0', data=page), dict(code='0', data=tail)])
    monkeypatch.setattr(exchange, '_request_order_update', AsyncMock(return_value=dict(code='0', data=[status])))
    monkeypatch.setattr(exchange, '_request_order_fills', reads)
    recovery = context.owner.automatic_recovery
    for _ in range(2):
        context.loop.run_until_complete(recovery.step(core, force=True))
    assert reads.await_count == (1 if case in ('missing-fee', 'invalid-price') else 2)
    if case == 'exact':
        assert recovery.status['phase'] == 'idle'
    else:
        reason = {'missing-fee': 'recovery_fill_fee_invalid', 'invalid-price': 'recovery_fill_values_invalid',
                  'overflow': 'recovery_fill_scope_limit'}[case]
        assert recovery.status['phase'] == 'manual_required' and recovery.status['reason_code'] == reason
        assert not context.owner.allow_new_orders
        assert context.store.read()['recovery_state']['halt_diagnostic']['reason_code'] == reason
    with context.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == (len(page) if case == 'exact' else 0)


@pytest.mark.parametrize('change', ['id', 'price', 'fee', 'same'])
def test_recovery_retry_does_not_commit_substituted_fill(managed_native, monkeypatch, change):
    context, exchange, recorder, _ = managed_native
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    status = dict(clOrdId='auto-order', ordId='venue-auto', instId='BTC-USDT', side='buy', ordType='post_only',
                  tdMode='cash', px='100', sz='.1', accFillSz='.03', cTime='1700000000000',
                  uTime='1700000099000', state='canceled')
    ok = dict(code='0', data=[status])
    bill = spot_bill(1, '.03')
    changed = dict(bill, **{'id': dict(tradeId='2', billId='20002'), 'fee': dict(fee='-.002'),
                            'price': dict(fillPx='95'), 'same': {}}[change])
    monkeypatch.setattr(exchange, '_request_order_update', AsyncMock(side_effect=[ok, TimeoutError(), ok, ok]))
    monkeypatch.setattr(exchange, '_request_order_fills', AsyncMock(side_effect=[
        dict(code='0', data=[bill]), dict(code='0', data=[changed])]))
    recovery = context.owner.automatic_recovery
    for attempt in range(2):
        context.loop.run_until_complete(recovery.step(core, force=True))
        with context.manager.get_new_session() as db:
            assert db.query(TradeFill).count() == int(change == 'same' and attempt == 1)
    if change in ('price', 'fee'):
        assert recovery.status['phase'] == 'manual_required'
        assert recovery.status['reason_code'] == 'recovery_fill_conflict'
    elif change == 'id':
        assert recovery.status['phase'] == 'reconciling'
    else:
        assert recovery.status['phase'] == 'idle'


@pytest.mark.parametrize('source', ['websocket', 'poll', 'batch'])
@pytest.mark.parametrize('conflict', [None, 'fee', 'different_id'])
def test_interrupted_proof_guards_every_live_fill_writer(acknowledged_spot, source, conflict):
    from hummingbot.connector.okx_order_status import apply_order_event
    from hummingbot.core.automatic_recovery import read_order_proof

    context, exchange, _, order, live = acknowledged_spot
    run = context.loop.run_until_complete
    partial = dict(live, state='partially_filled', accFillSz='.03', uTime='1700000012000')
    bill = spot_bill(701, '.03')
    exchange._request_order_update.side_effect = [dict(code='0', data=[partial]), TimeoutError()]
    exchange._request_order_fills.return_value = dict(code='0', data=[bill])
    with pytest.raises(TimeoutError):
        run(read_order_proof(exchange, order))
    incoming = dict(bill, fee='-.002') if conflict == 'fee' else bill
    if conflict == 'different_id':
        incoming = spot_bill(703, '.07' if source == 'batch' else '.08')
        partial['accFillSz'] = incoming['fillSz']
    if source == 'websocket':
        row = {**partial, **incoming, 'fillFee': incoming['fee'], 'fillFeeCcy': 'USDT'}
        run(apply_order_event(exchange, row, {'partially_filled': OrderState.PARTIALLY_FILLED},
                              exchange._trade_update_from_fill))
        run(asyncio.sleep(0))
    else:
        page = [spot_bill(702), incoming] if source == 'batch' else [incoming]
        exchange._request_order_fills.return_value = dict(code='0', data=page)
        run(exchange._update_orders_fills([order]))
    expected = set() if conflict else {'701', '702'} if source == 'batch' else {'701'}
    with context.manager.get_new_session() as db:
        assert set(db.scalars(select(TradeFill.exchange_trade_id).where(TradeFill.order_id == order.client_order_id))) == expected
    assert set(order.order_fills) == expected
    if conflict:
        assert context.store.read()['recovery_state']['halt_diagnostic']['reason_code'] == 'recovery_fill_conflict'


def test_impossible_fill_union_requires_review_instead_of_endless_retry(managed_native, monkeypatch):
    context, exchange, recorder, _ = managed_native
    core = SimpleNamespace(markets_recorder=recorder, trade_fill_db=context.manager)
    status = dict(clOrdId='auto-order', ordId='venue-auto', instId='BTC-USDT', side='buy', ordType='post_only',
                  tdMode='cash', px='100', sz='.1', accFillSz='.1', uTime='1700000012000', state='filled')
    ok = dict(code='0', data=[status])
    monkeypatch.setattr(exchange, '_request_order_update', AsyncMock(side_effect=[ok, TimeoutError(), ok, ok]))
    monkeypatch.setattr(exchange, '_request_order_fills', AsyncMock(side_effect=[
        dict(code='0', data=[spot_bill(i, '.1')]) for i in (701, 702)]))
    recovery = context.owner.automatic_recovery
    for _ in range(2):
        context.loop.run_until_complete(recovery.step(core, force=True))
    assert recovery.status['phase'] == 'manual_required'
    assert recovery.status['reason_code'] == 'recovery_fill_conflict'
    with context.manager.get_new_session() as db:
        assert not db.query(TradeFill).count()
