"""Real recorder/restore lifecycle across a delayed venue pending-order view."""
import asyncio
from copy import deepcopy
from decimal import Decimal
from test.integration.postgres.test_ownership import intent, owned as _owned, reconciliation_core
from test.integration.postgres.test_performance import queries
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import TimeoutError as PoolTimeout

from hummingbot.connector.client_order_tracker import ClientOrderTracker
from hummingbot.core import startup_order_reconciliation as visibility
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.event.events import MarketEvent, OrderCancelledEvent
from hummingbot.core.order_submission_guard import SubmissionBlocked
from hummingbot.model.market_state import MarketState
from hummingbot.model.order import Order

owned = _owned


def financial_rows(context):
    with context.manager.get_new_session() as session:
        return {table: session.execute(text(f'SELECT row_to_json(t)::text FROM {table} t ORDER BY row_to_json(t)::text')).scalars().all()
                for table in ('orders', 'trade_fills', 'positions', 'order_statuses', 'market_states')}


def cancelled_restart(context):
    order = intent(context)
    order.update_exchange_order_id('12345')
    order.current_state = OrderState.CANCELED
    context.market.tracking_states = {order.client_order_id: order.to_json()}
    context.recorder._did_cancel_order(
        MarketEvent.OrderCancelled.value, context.market,
        OrderCancelledEvent(timestamp=1700000001, order_id=order.client_order_id, exchange_order_id='12345'))
    with context.manager.get_new_session() as session:
        row = session.get(Order, order.client_order_id)
        assert row.last_status == 'OrderCancelled' and not row.creation_pending
        saved = session.execute(select(MarketState.saved_state).where(MarketState.market == context.market.name)).scalar_one()
        assert saved[order.client_order_id]['last_state'] == str(OrderState.CANCELED.value)
    tracker = ClientOrderTracker(context.market)
    context.market.restore_tracking_states.side_effect = tracker.restore_tracking_states
    context.recorder.restore_market_states('test.yml', context.market)
    context.market.in_flight_orders = tracker.active_orders
    assert not context.market.in_flight_orders  # Native restoration excludes terminal orders.
    symbol = 'BTC-USDT-SWAP' if context.market.name == 'okx_perpetual' else 'BTC-USDT'
    pending = dict(clOrdId=order.client_order_id, ordId='12345', instId=symbol, state='live')
    terminal = dict(clOrdId=order.client_order_id, ordId='12345', instId=symbol, state='canceled',
                    accFillSz='0', sz='0.1', px='100', side='buy', ordType='limit')

    async def api_get(**kwargs):
        return dict(code='0', data=[] if kwargs['path_url'].endswith('/fills') else [terminal])

    context.market._api_get = AsyncMock(side_effect=api_get)
    context.owner._refresh_orders = AsyncMock()
    context.market.cancel_all = AsyncMock()
    return pending, terminal


def test_cancel_ack_then_cold_restore_waits_for_pending_view_to_catch_up(owned, monkeypatch):
    monkeypatch.setattr(visibility, 'CANCEL_VISIBILITY_INTERVAL', 0)
    core = reconciliation_core(owned)
    pending, terminal = cancelled_restart(owned)
    owned.owner._open_orders = AsyncMock(side_effect=[[pending], []])
    before = deepcopy(owned.market.tracking_states)
    persisted = financial_rows(owned)
    owned.loop.run_until_complete(owned.owner.reconcile(core))
    assert owned.owner.allow_new_orders
    assert not owned.store.read()['recovery_state'].get('halt')
    assert owned.owner._open_orders.await_count == 2
    assert owned.market._api_get.await_count == 4
    status_reads = [request.kwargs['params'] for request in owned.market._api_get.await_args_list
                    if request.kwargs['path_url'] == '/api/v5/trade/order']
    assert status_reads == [dict(instId=terminal['instId'], clOrdId=terminal['clOrdId'], ordId=terminal['ordId'])] * 2
    owned.market.cancel_all.assert_not_awaited()
    assert owned.market.tracking_states == before
    assert financial_rows(owned) == persisted


@pytest.mark.parametrize('busy_at', [1, 2, 3])
def test_cancel_visibility_retries_local_pool_contention(owned, monkeypatch, busy_at):
    monkeypatch.setattr(visibility, 'CANCEL_VISIBILITY_INTERVAL', 0)
    core = reconciliation_core(owned)
    pending, _ = cancelled_restart(owned)
    with owned.engine.begin() as connection:
        connection.execute(text("UPDATE bot_state SET config_type='mm-session'"))
    owned.owner._open_orders = AsyncMock(side_effect=[[pending], [pending], []])
    lookup = visibility._canceled_without_local_fills
    reads = 0

    def lookup_once_busy(*args):
        nonlocal reads
        reads += 1
        if reads == busy_at:
            raise PoolTimeout('temporary visibility proof checkout failure')
        return lookup(*args)

    monkeypatch.setattr(visibility, '_canceled_without_local_fills', lookup_once_busy)

    owned.loop.run_until_complete(owned.owner.reconcile(core))

    assert reads == 4 and owned.owner._open_orders.await_count == 3
    assert owned.market._api_get.await_count == 4
    assert owned.owner.allow_new_orders and not owned.store.read()['recovery_state'].get('halt')
    owned.market.cancel_all.assert_not_awaited()


@pytest.mark.parametrize('buy_count,sell_count,mismatch', [(10, 5, None), (20, 20, None), (10, 5, 'foreign'), (10, 5, 'duplicate')])
def test_visibility_proof_batches_postgres_and_bounds_venue_concurrency(owned, monkeypatch, buy_count, sell_count, mismatch):
    monkeypatch.setattr(visibility, 'CANCEL_VISIBILITY_INTERVAL', 0)
    pending, terminals = [], {}
    for index in range(buy_count + sell_count):
        side = TradeType.BUY if index < buy_count else TradeType.SELL
        order = intent(owned, f'canceled-{index}', side=side, order_type=OrderType.LIMIT_MAKER)
        venue_id = str(100 + index)
        order.update_exchange_order_id(venue_id)
        order.current_state = OrderState.CANCELED
        owned.market.tracking_states[order.client_order_id] = order.to_json()
        row = dict(clOrdId=order.client_order_id, ordId=venue_id, instId='BTC-USDT', side=side.name.lower())
        pending.append(row)
        terminals[venue_id] = dict(row, state='canceled', accFillSz='0', sz='.1', px='100', ordType='post_only')
        owned.recorder._did_cancel_order(MarketEvent.OrderCancelled.value, owned.market, OrderCancelledEvent(
            timestamp=1700000001, order_id=order.client_order_id, exchange_order_id=venue_id))

    tracker = ClientOrderTracker(owned.market)
    owned.market.restore_tracking_states.side_effect = tracker.restore_tracking_states
    owned.recorder.restore_market_states('test.yml', owned.market)
    owned.market.in_flight_orders = tracker.active_orders
    assert not owned.market.in_flight_orders

    active = peak = calls = 0

    async def get(*, path_url, params, limit_id=None, **kwargs):
        nonlocal active, peak, calls
        calls += 1
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0)
            assert not owned.owner.allow_new_orders
            if path_url.endswith('/order'):
                assert limit_id == 'GET /api/v5/trade/order'
            return {'code': '0', 'data': [] if path_url.endswith('/fills') else [terminals[params['ordId']]]}
        finally:
            active -= 1

    if mismatch == 'foreign':
        pending[-1] = dict(pending[-1], clOrdId='foreign-order')
    elif mismatch == 'duplicate':
        pending[-1] = pending[0]
    core = reconciliation_core(owned)
    owned.market.cancel_all = AsyncMock()
    owned.market._api_get = get
    owned.owner._open_orders = AsyncMock(side_effect=[pending, []])
    persisted = financial_rows(owned)
    with queries(owned.engine) as statements:
        if mismatch:
            with pytest.raises(visibility.UntrackedOpenOrders) as blocked:
                owned.loop.run_until_complete(owned.owner.reconcile(core))
            assert blocked.value.evidence['reason_code'] == 'untracked_order_identity_unproven'
        else:
            owned.loop.run_until_complete(owned.owner.reconcile(core))
    proofs = [sql for sql in statements if 'order_status' in sql and 'trade_fill' in sql]
    expected_proofs = {'duplicate': 0, 'foreign': 1, None: 2}
    assert len(proofs) == expected_proofs[mismatch]
    assert calls == (0 if mismatch else 4 * len(pending))  # Status and fills before and after disappearance.
    assert peak == (0 if mismatch else 3)
    assert owned.owner.allow_new_orders is (mismatch is None)
    assert bool(owned.store.read()['recovery_state'].get('halt')) is (mismatch is not None)
    assert financial_rows(owned) == persisted
    owned.market.cancel_all.assert_not_awaited()


@pytest.mark.parametrize('failed_read', ['pending', 'details', 'fills'])
def test_cancel_visibility_retries_temporary_read_in_place(owned, monkeypatch, failed_read):
    monkeypatch.setattr(visibility, 'CANCEL_VISIBILITY_INTERVAL', 0)
    core = reconciliation_core(owned)
    pending, _ = cancelled_restart(owned)
    outage = OSError('GET returned HTTP status is 503.')
    reads = [[pending], outage, []] if failed_read == 'pending' else [[pending], []]
    owned.owner._open_orders = AsyncMock(side_effect=reads)
    read = owned.market._api_get
    original = read.side_effect
    failed = False

    async def get(**kwargs):
        nonlocal failed
        suffix = '/order' if failed_read == 'details' else '/fills'
        if failed_read != 'pending' and not failed and kwargs['path_url'].endswith(suffix):
            failed = True
            raise outage
        return await original(**kwargs)

    read.side_effect = get
    owned.loop.run_until_complete(asyncio.wait_for(owned.owner.reconcile(core), 5))

    assert owned.owner.allow_new_orders and not owned.store.read()['recovery_state'].get('halt')
    assert owned.owner._open_orders.await_count == len(reads)
    assert read.await_count == 4 + int(failed_read != 'pending')
    owned.market.cancel_all.assert_not_awaited()


@pytest.mark.parametrize('field,value', [
    ('state', 'live'), ('state', 'filled'), ('accFillSz', '0.01'), ('accFillSz', 'NaN'),
    ('ordId', 'different'), ('clOrdId', 'different'), ('instId', 'ETH-USDT'),
    ('sz', '0.2'), ('px', '101'), ('side', 'sell'), ('ordType', 'market'),
])
def test_untracked_terminal_proof_conflict_keeps_halt_and_identifiers(owned, monkeypatch, field, value, caplog):
    monkeypatch.setattr(visibility, 'CANCEL_VISIBILITY_INTERVAL', 0)
    core = reconciliation_core(owned)
    pending, terminal = cancelled_restart(owned)
    terminal[field] = value
    owned.owner._open_orders = AsyncMock(return_value=[pending])
    with pytest.raises(SubmissionBlocked, match='untracked'):
        owned.loop.run_until_complete(owned.owner.reconcile(core))
    state = owned.store.read()['recovery_state']
    assert state['halt'] and not owned.owner.allow_new_orders
    assert state['startup_untracked_orders']['orders'][0]['client_order_id'] == pending['clOrdId']
    assert pending['ordId'] in caplog.text
    owned.market.cancel_all.assert_not_awaited()


@pytest.mark.parametrize('change', ['config', 'exchange_id', 'pending', 'completed', 'side_ambiguous', 'local_fill'])
def test_untracked_local_history_does_not_grant_send_or_cancel_authority(owned, monkeypatch, change):
    monkeypatch.setattr(visibility, 'CANCEL_VISIBILITY_INTERVAL', 0)
    core = reconciliation_core(owned)
    pending, _ = cancelled_restart(owned)
    with owned.manager.get_new_session() as session, session.begin():
        row = session.get(Order, pending['clOrdId'])
        if change == 'config':
            row.config_file_path = 'another.yml'
        elif change == 'exchange_id':
            row.exchange_order_id = 'different'
        elif change == 'pending':
            row.creation_pending = True
        elif change == 'completed':
            row.last_status = 'BuyOrderCompleted'
        elif change == 'side_ambiguous':
            from hummingbot.model.order_status import OrderStatus
            session.add(OrderStatus(order_id=row.id, timestamp=1700000001000, status='PendingSell'))
        else:
            from hummingbot.model.trade_fill import TradeFill
            session.add(TradeFill(config_file_path='test.yml', strategy='test', market='okx', symbol='BTC-USDT',
                                  base_asset='BTC', quote_asset='USDT', timestamp=1700000001000,
                                  order_id=row.id, trade_type='BUY', order_type='LIMIT', price=100, amount='0.01',
                                  trade_fee={}, trade_fee_in_quote=0, exchange_trade_id='trade-1',
                                  leverage=1, position='NIL'))
    owned.owner._open_orders = AsyncMock(return_value=[pending])
    with pytest.raises(SubmissionBlocked, match='untracked'):
        owned.loop.run_until_complete(owned.owner.reconcile(core))
    assert owned.store.read()['recovery_state']['halt']
    owned.market._api_get.assert_not_awaited()
    owned.market.cancel_all.assert_not_awaited()


def test_terminal_order_still_pending_after_bounded_reads_halts(owned, monkeypatch):
    monkeypatch.setattr(visibility, 'CANCEL_VISIBILITY_INTERVAL', 0)
    core = reconciliation_core(owned)
    pending, _ = cancelled_restart(owned)
    owned.owner._open_orders = AsyncMock(return_value=[pending])
    with pytest.raises(SubmissionBlocked, match='untracked'):
        owned.loop.run_until_complete(owned.owner.reconcile(core))
    assert owned.owner._open_orders.await_count == 1 + visibility.CANCEL_VISIBILITY_READS
    assert owned.store.read()['recovery_state']['startup_untracked_orders']['reason_code'] == 'untracked_order_visibility_unconfirmed'
    owned.market.cancel_all.assert_not_awaited()


def test_managed_start_recovers_when_proven_cancels_are_visible_longer_than_the_short_window(owned, monkeypatch):
    monkeypatch.setattr(visibility, 'CANCEL_VISIBILITY_INTERVAL', 0)
    core = reconciliation_core(owned)
    pending, _ = cancelled_restart(owned)
    with owned.engine.begin() as connection:
        connection.execute(text("UPDATE bot_state SET config_type = 'mm-session'"))
    reads = 0

    async def pending_view(_):
        nonlocal reads
        assert not owned.owner.allow_new_orders
        reads += 1
        return [pending] if reads <= visibility.CANCEL_VISIBILITY_READS + 1 else []

    owned.owner._open_orders = AsyncMock(side_effect=pending_view)
    persisted = financial_rows(owned)
    owned.loop.run_until_complete(owned.owner.reconcile(core))
    assert reads == visibility.CANCEL_VISIBILITY_READS + 2
    assert owned.owner.allow_new_orders
    assert not owned.store.read()['recovery_state'].get('halt')
    assert owned.market._api_get.await_count == 4  # Terminal and fill proofs bracket the wait.
    assert financial_rows(owned) == persisted
    owned.market.cancel_all.assert_not_awaited()


@pytest.mark.parametrize('response', [dict(code='0', data=[{'tradeId': 'new-fill'}]),
                                      dict(code='50000', data=[], msg='PRIVATE_DO_NOT_LOG'),
                                      dict(code='0', data=None)])
def test_zero_status_but_unproved_fill_view_halts(owned, monkeypatch, response, caplog):
    monkeypatch.setattr(visibility, 'CANCEL_VISIBILITY_INTERVAL', 0)
    core = reconciliation_core(owned)
    pending, terminal = cancelled_restart(owned)
    owned.market._api_get.side_effect = lambda **kwargs: response if kwargs['path_url'].endswith('/fills') else dict(code='0', data=[terminal])
    owned.owner._open_orders = AsyncMock(return_value=[pending])
    with pytest.raises(SubmissionBlocked, match='untracked'):
        owned.loop.run_until_complete(owned.owner.reconcile(core))
    assert owned.store.read()['recovery_state']['halt']
    assert 'PRIVATE_DO_NOT_LOG' not in caplog.text
    owned.market.cancel_all.assert_not_awaited()


@pytest.mark.parametrize('change', ['new_identity', 'database', 'late_fill'])
def test_visibility_proof_cannot_survive_changed_observations(owned, monkeypatch, change):
    monkeypatch.setattr(visibility, 'CANCEL_VISIBILITY_INTERVAL', 0)
    core = reconciliation_core(owned)
    pending, terminal = cancelled_restart(owned)
    reads = 0

    async def pending_view(connector):
        nonlocal reads
        reads += 1
        if reads == 1:
            return [pending]
        if change == 'new_identity':
            return [dict(pending, clOrdId='another-order')]
        if change == 'database':
            with owned.manager.get_new_session() as session, session.begin():
                session.get(Order, pending['clOrdId']).price = 101
        else:
            terminal['accFillSz'] = '0.01'
        return []

    owned.owner._open_orders = AsyncMock(side_effect=pending_view)
    with pytest.raises(SubmissionBlocked, match='untracked'):
        owned.loop.run_until_complete(owned.owner.reconcile(core))
    assert owned.store.read()['recovery_state']['halt']
    owned.market.cancel_all.assert_not_awaited()


def test_visibility_catchup_never_clears_a_prior_halt(owned, monkeypatch):
    monkeypatch.setattr(visibility, 'CANCEL_VISIBILITY_INTERVAL', 0)
    core = reconciliation_core(owned)
    pending, _ = cancelled_restart(owned)
    owned.owner.require_recovery('existing-incident')
    owned.owner._open_orders = AsyncMock(side_effect=[[pending], []])
    with pytest.raises(SubmissionBlocked, match='prior unresolved'):
        owned.loop.run_until_complete(owned.owner.reconcile(core))
    assert owned.store.read()['recovery_state']['halt']
    assert not owned.owner.allow_new_orders


def test_stop_during_read_only_visibility_wait_does_not_invent_halt(owned):
    core = reconciliation_core(owned)
    pending, _ = cancelled_restart(owned)
    owned.owner._open_orders = AsyncMock(return_value=[pending])

    async def run():
        task = asyncio.create_task(owned.owner.reconcile(core))
        while owned.market._api_get.await_count < 2:
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    owned.loop.run_until_complete(run())
    assert not owned.store.read()['recovery_state'].get('halt')
    assert not owned.owner.allow_new_orders
    owned.market.cancel_all.assert_not_awaited()


def test_perpetual_canceled_visibility_compares_base_amount_not_contract_count(owned, monkeypatch):
    monkeypatch.setattr(visibility, 'CANCEL_VISIBILITY_INTERVAL', 0)
    owned.market.name = owned.market.display_name = 'okx_perpetual'
    core = reconciliation_core(owned)
    core.connector_manager.connectors = {'okx_perpetual': owned.market}
    owned.owner.connectors = core.connector_manager.connectors
    pending, terminal = cancelled_restart(owned)
    terminal['sz'] = '10'
    owned.market._format_size_to_amount = MagicMock(side_effect=lambda symbol, size: size * Decimal('0.01'))
    owned.owner._open_orders = AsyncMock(side_effect=[[pending], []])
    owned.loop.run_until_complete(owned.owner.reconcile(core))
    assert owned.owner.allow_new_orders
    assert owned.market._api_get.call_args_list[0].kwargs['limit_id'] == 'GET-/api/v5/trade/order'
    assert owned.market._format_size_to_amount.call_count == 2
    owned.market.cancel_all.assert_not_awaited()


@pytest.mark.parametrize('previous', ['okx', 'okx_perpetual'])
@pytest.mark.parametrize('venue_filled', [False, True])
def test_changed_market_mode_waits_for_verified_previous_market_cancellation(owned, monkeypatch, previous, venue_filled):
    monkeypatch.setattr(visibility, 'CANCEL_VISIBILITY_INTERVAL', 0)
    owned.market.name = owned.market.display_name = previous
    owned.owner.connectors = {previous: owned.market}
    core = reconciliation_core(owned)
    pending, terminal = cancelled_restart(owned)
    current = 'okx_perpetual' if previous == 'okx' else 'okx'
    connector = MagicMock()
    connector.name = connector.display_name = current
    connector.ready = True
    connector.in_flight_orders = {}
    del connector._update_positions
    connector._api_get = owned.market._api_get
    connector.cancel_all = AsyncMock()
    connector._swap_contract_sizes = AsyncMock(return_value={'BTC-USDT-SWAP': Decimal('.01')})
    if previous == 'okx_perpetual':
        terminal['sz'] = '10'
    if venue_filled:
        terminal['accFillSz'] = '1'
    core.connector_manager.connectors = {current: connector}
    owned.owner._open_orders = AsyncMock(side_effect=[[pending], []])
    before = financial_rows(owned)

    if venue_filled:
        with pytest.raises(visibility.UntrackedOpenOrders) as failure:
            owned.loop.run_until_complete(owned.owner.reconcile(core))
        assert failure.value.evidence['reason_code'] == 'untracked_order_terminal_proof_mismatch'
    else:
        owned.loop.run_until_complete(owned.owner.reconcile(core))

    assert owned.owner.allow_new_orders is not venue_filled
    assert bool(owned.store.read()['recovery_state'].get('halt')) is venue_filled
    assert connector._api_get.await_count == (1 if venue_filled else 4)
    assert all(call.kwargs['is_auth_required'] is True for call in connector._api_get.await_args_list)
    if previous == 'okx_perpetual':
        assert [call.args for call in connector._swap_contract_sizes.await_args_list] == [({'BTC-USDT-SWAP'},)] * (1 if venue_filled else 2)
    else:
        connector._swap_contract_sizes.assert_not_awaited()
    connector.cancel_all.assert_not_awaited()
    assert financial_rows(owned) == before


def test_too_many_untracked_orders_stay_bounded_and_halted(owned):
    core = reconciliation_core(owned)
    owned.market.cancel_all = AsyncMock()
    count = visibility.MAX_CANCEL_VISIBILITY_ORDERS + 1
    owned.owner._open_orders = AsyncMock(return_value=[
        dict(clOrdId=f'foreign-{i}', ordId=str(i), instId='BTC-USDT') for i in range(count)])
    owned.market._api_get = AsyncMock()
    with pytest.raises(SubmissionBlocked, match='untracked'):
        owned.loop.run_until_complete(owned.owner.reconcile(core))
    evidence = owned.store.read()['recovery_state']['startup_untracked_orders']
    assert evidence['untracked_count'] == count
    assert evidence['reason_code'] == 'untracked_order_scope_limit'
    assert len(evidence['orders']) == visibility.MAX_CANCEL_VISIBILITY_EVIDENCE_ORDERS
    owned.market._api_get.assert_not_awaited()
    owned.market.cancel_all.assert_not_awaited()


@pytest.mark.parametrize('failure', ['transport', 'not_found', 'malformed'])
def test_order_status_transport_or_not_found_never_counts_as_cancel_proof(owned, caplog, failure):
    core = reconciliation_core(owned)
    pending, _ = cancelled_restart(owned)
    if failure == 'transport':
        owned.market._api_get.side_effect = IOError('PRIVATE_DO_NOT_LOG')
    else:
        owned.market._api_get.side_effect = None
        owned.market._api_get.return_value = (dict(code='51603', data=[], msg='PRIVATE_DO_NOT_LOG')
                                              if failure == 'not_found' else dict(code='0', data=[]))
    owned.owner._open_orders = AsyncMock(return_value=[pending])
    with pytest.raises(SubmissionBlocked, match='untracked'):
        owned.loop.run_until_complete(owned.owner.reconcile(core))
    evidence = owned.store.read()['recovery_state']['startup_untracked_orders']
    assert evidence['reason_code'] == 'untracked_order_read_unavailable'
    assert 'PRIVATE_DO_NOT_LOG' not in caplog.text


@pytest.mark.parametrize('position,leg,allowed', [
    ('OPEN', 'long', True), ('CLOSE', 'short', True), ('OPEN', 'short', False), ('CLOSE', 'long', False),
    ('OPEN', None, False), ('CLOSE', 'net', False), ('invalid', 'long', False),
    ('OPEN', 'conflicting_pending', False),
])
def test_revalidate_canceled_swap_leg_on_restart(owned, monkeypatch, position, leg, allowed):
    monkeypatch.setattr(visibility, 'CANCEL_VISIBILITY_INTERVAL', 0)
    owned.market.name = owned.market.display_name = 'okx_perpetual'
    core = reconciliation_core(owned)
    core.connector_manager.connectors = {'okx_perpetual': owned.market}
    owned.owner.connectors = core.connector_manager.connectors
    pending, terminal = cancelled_restart(owned)
    with owned.manager.get_new_session() as session:
        session.get(Order, pending['clOrdId']).position = position
        session.commit()
    terminal.update(sz='10', tdMode='cross')
    if leg == 'conflicting_pending':
        pending['posSide'] = 'short'
        terminal['posSide'] = 'long'
    elif leg is not None:
        terminal['posSide'] = leg
    owned.market._format_size_to_amount = MagicMock(side_effect=lambda symbol, size: size * Decimal('0.01'))
    owned.owner._open_orders = AsyncMock(side_effect=[[pending], []])
    if allowed:
        owned.loop.run_until_complete(owned.owner.reconcile(core))
        assert owned.owner.allow_new_orders
    else:
        with pytest.raises(SubmissionBlocked, match='untracked'):
            owned.loop.run_until_complete(owned.owner.reconcile(core))
        assert owned.store.read()['recovery_state']['halt'] and not owned.owner.allow_new_orders
