import asyncio
import json
import random
import threading
import time
from contextlib import ExitStack
from decimal import Decimal
from test.hummingbot.client.config.test_mm_profiles import CATALOGUE
from test.integration.postgres.test_ownership import owned as _owned
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientPayloadError
from sqlalchemy import event, text

from hummingbot.client.config.mm_profiles import MMProfilesConfig
from hummingbot.connector.client_order_tracker import ClientOrderTracker
from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
from hummingbot.connector.okx_order_terms import order_payload
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, OrderUpdate
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount, TradeFeeSchema
from hummingbot.core.event.events import BuyOrderCreatedEvent, MarketEvent, OrderCancelledEvent, OrderFilledEvent
from hummingbot.core.mm_session import MMSession, MMSessionRequest
from hummingbot.core.order_submission_guard import (
    SessionSubmissionBlocked,
    SpotOutflowPending,
    SubmissionBlocked,
    session_order_scope,
)
from hummingbot.core.spot_outflow import SpotOutflowPolicy
from hummingbot.core.spot_outflow_guard import SpotOutflowGuard
from hummingbot.core.web_assistant.connections.data_types import RESTMethod, RESTRequest
from hummingbot.model.db_migration.postgres.io_deadline import bootstrap_io_budget
from hummingbot.model.market_state import MarketState
from hummingbot.model.order import Order
from hummingbot.model.order_status import OrderStatus
from hummingbot.model.runtime_journal import SubmissionAttempt
from hummingbot.model.trade_fill import TradeFill

owned = _owned


def setup(context, *, initialize=True, pacing_slices=1, **changes):
    data = asyncio.run(MMProfilesConfig.load(CATALOGUE)).model_dump(mode="json")
    data["spot_outflow"] = dict(window_seconds=10, max_net_outflow_quote="100", fee_allowance_rate=".01")
    data["spot_outflow"].update(changes)
    catalogue = MMProfilesConfig.model_validate(data)
    session = MMSession.create(catalogue, MMSessionRequest(market_mode="spot", profile_id="sideways", duration_seconds=60), rng=random.Random(1))
    with context.engine.begin() as connection:
        now = float(connection.scalar(text("SELECT EXTRACT(EPOCH FROM clock_timestamp())")))
        session.ready(now=now, anchors={"life_spot": dict(life=".1", sources={})})
        connection.execute(text("UPDATE bot_state SET config_type='mm-session', config_file_path='life_mm_profiles.yaml', mm_session=CAST(:value AS jsonb)"),
                           {"value": json.dumps(session.model_dump(mode="json"))})
    context.owner.config_file_path = context.recorder._config_file_path = "life_mm_profiles.yaml"
    context.owner.mm_ready_check = lambda: True
    context.market.account_uid, context.market.trading_environment = "account-A", "demo"
    if isinstance(context.market, MagicMock):
        context.market._order_tracker = ClientOrderTracker(context.market)
        context.market.current_timestamp = float('nan')
    context.market.get_fee.return_value = AddedToCostTradeFee(percent=Decimal(".001"))
    context.owner.spot_outflow = SpotOutflowGuard(context.owner, catalogue.outflow_policy(), pacing_slices=pacing_slices)
    if initialize:
        asyncio.run(context.owner.spot_outflow.initialize())
    return session, catalogue


def buy(context, session, identity="a", side=TradeType.BUY, amount="5", price="10"):
    item = InFlightOrder(client_order_id=identity, trading_pair="LIFE-USDT", order_type=OrderType.LIMIT_MAKER,
                         trade_type=side, amount=Decimal(amount), price=Decimal(price), creation_timestamp=time.time())
    context.market.in_flight_orders[identity] = item
    context.market.tracking_states[identity] = item.to_json()
    with session_order_scope(session.id, session.generation):
        context.owner.before_order(context.market, item)
    return item


def spot_order_request(order):
    data = order_payload(order.client_order_id, order.trading_pair, order.trade_type, order.order_type,
                         order.price, order.amount, perpetual=False)
    return RESTRequest(method=RESTMethod.POST, url="https://www.okx.com/api/v5/trade/order",
                       is_auth_required=True, data=json.dumps(data))


def test_binding_and_parallel_pre_intent_final_gate_count_one_reservation(owned):
    session, _ = setup(owned)
    first = buy(owned, session)
    with pytest.raises(SubmissionBlocked, match="outflow"):
        buy(owned, session, "b")
    assert owned.owner.spot_outflow.status()["reserved_quote"] == Decimal("50.5")
    with patch.object(owned.owner.spot_outflow.projection, 'reserve', side_effect=AssertionError("Already reserved")):
        asyncio.run(owned.owner.authorize_rest(spot_order_request(first)))
    assert owned.owner.spot_outflow.status()["reserved_quote"] == Decimal("50.5")
    assert first.client_order_id in owned.owner.sent_intents
    assert owned.store.read()["recovery_state"]["spot_outflow"]["binding"] == dict(account_id="account-A", environment="demo", trading_pair="LIFE-USDT")


@pytest.mark.parametrize('outcome', ['fresh', 'overtaken_twice', 'rollback', 'stop'])
def test_final_authority_distinguishes_concurrent_projection_advance_from_clock_rollback(owned, monkeypatch, outcome):
    from hummingbot.connector.markets_recorder import MarketsRecorder

    session, _ = setup(owned)
    order = buy(owned, session)
    projection = owned.owner.spot_outflow.projection
    initial = projection.now_ms
    reads = []
    drain = MarketsRecorder._drain_order_write

    async def deliver(write):
        result, cancelled = await drain(write)
        if isinstance(result, dict) and result.get('prepared_send_context') is not None:
            reads.append(result)
            # Control delivery order on the owner loop, after the SQL worker has returned.
            stamp = initial + len(reads) * 2
            if outcome == 'rollback':
                stamp = initial - 1
            elif len(reads) == 1 or outcome == 'overtaken_twice':
                projection.advance(stamp + 1)
            elif outcome == 'stop':
                result['desired_state'] = 'stopped'
            result['database_now'] = Decimal(stamp) / 1000
        return result, cancelled

    monkeypatch.setattr(MarketsRecorder, '_drain_order_write', staticmethod(deliver))
    request = spot_order_request(order)
    if outcome == 'fresh':
        asyncio.run(owned.owner.authorize_rest(request))
        assert order.client_order_id in owned.owner.sent_intents
        assert projection.now_ms == initial + 4
    else:
        with pytest.raises(SpotOutflowPending if outcome == 'overtaken_twice' else SubmissionBlocked):
            asyncio.run(owned.owner.authorize_rest(request))
        assert order.client_order_id not in owned.owner.sent_intents
    assert len(reads) == (1 if outcome == 'rollback' else 2)
    assert len({row['backend_pid'] for row in reads}) == 1
    assert projection.clock_failure is (outcome == 'rollback')
    assert len(projection.reservations) == 1


def test_overtaken_intent_batch_waits_only_for_buy_and_persists_sell_once(owned, monkeypatch):
    session, _ = setup(owned)
    projection = owned.owner.spot_outflow.projection
    read = owned.owner._select_pooled_owner
    reads = []

    def deliver(*args, **kwargs):
        row = read(*args, **kwargs)
        reads.append(row)
        stamp = projection.now_ms + 1
        row['database_now'] = Decimal(stamp) / 1000
        owned.loop.call_soon_threadsafe(projection.advance, stamp + 1)
        return row

    async def submit(side):
        order = InFlightOrder(side.name, 'LIFE-USDT', OrderType.LIMIT_MAKER, side, Decimal('5'), time.time(), Decimal('10'))
        owned.market.in_flight_orders[side.name] = order
        owned.market.tracking_states[side.name] = order.to_json()
        with session_order_scope(session.id, session.generation):
            await owned.owner.admit_order(owned.market, order)

    async def batch():
        return await asyncio.gather(submit(TradeType.BUY), submit(TradeType.SELL), return_exceptions=True)

    monkeypatch.setattr(owned.owner, '_select_pooled_owner', deliver)
    buy_result, sell_result = owned.loop.run_until_complete(batch())
    assert isinstance(buy_result, SpotOutflowPending), buy_result
    assert sell_result is None, sell_result
    assert len(reads) == 2
    assert not projection.reservations and not projection.clock_failure
    with owned.engine.connect() as db:
        assert db.execute(text('SELECT id FROM orders')).scalars().all() == ['SELL']


def test_outflow_initialization_waits_for_owner_proof_with_no_free_pool_connections(owned):
    setup(owned, initialize=False)
    guard, owner = owned.owner.spot_outflow, owned.owner
    entered, release = asyncio.Event(), threading.Event()
    read = owner._execute_owner_read

    def delayed_read(*args):
        owned.loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return read(*args)

    async def exercise():
        with patch.object(owner, '_execute_owner_read', delayed_read):
            physical = asyncio.create_task(owner._read_owner_async(identity_only=True))
            initializing = None
            try:
                await asyncio.wait_for(entered.wait(), 2)
                with ExitStack() as stack:
                    pool = owned.engine.pool
                    for _ in range(pool.size() - pool.checkedout()):
                        stack.enter_context(owned.engine.connect())
                    initializing = asyncio.create_task(guard.initialize())
                    await asyncio.sleep(0)
                    assert not initializing.done() and guard.binding is None
            finally:
                release.set()
                await physical
                if initializing is not None:
                    await asyncio.gather(initializing, return_exceptions=True)
        assert initializing.result()

    owned.loop.run_until_complete(asyncio.wait_for(exercise(), 8))
    assert guard.projection is not None and not owner.lost
    assert not owned.store.read()['recovery_state'].get('halt')


def test_cold_start_cannot_create_spot_history_before_pinning_outflow_coverage(owned):
    session, _ = setup(owned, initialize=False)
    guard = owned.owner.spot_outflow
    owned.market.account_uid = None
    assert not asyncio.run(guard.initialize())
    owned.market.account_uid = 'account-A'

    # Account identity can arrive after startup reconciliation, before the
    # observer has bound the policy. A first SELL must not create legacy history.
    with pytest.raises(SpotOutflowPending, match='spot_outflow_initializing'):
        buy(owned, session, 'early-sell', side=TradeType.SELL)
    with pytest.raises(SpotOutflowPending, match='spot_outflow_initializing'):
        guard.authorize({'clOrdId': 'early-sell', 'instId': 'LIFE-USDT', 'side': 'sell'}, owned.owner.check_owner())
    with owned.manager.get_new_session() as db:
        assert db.get(Order, 'early-sell') is None

    assert asyncio.run(guard.initialize())
    assert guard.status()['buy_allowed']
    buy(owned, session, 'first-sell', side=TradeType.SELL)
    buy(owned, session, 'first-buy')
    assert guard.status()['reserved_quote'] == Decimal('50.5')


def test_delayed_commit_partial_fill_and_duplicates_do_not_return_capacity_early(owned):
    session, _ = setup(owned)
    item = buy(owned, session)
    item.executed_amount_base = Decimal("2")
    assert owned.owner.spot_outflow.status()["reserved_quote"] == Decimal("50.5")
    evt = OrderFilledEvent(timestamp=time.time() - 1, order_id="a", trading_pair="LIFE-USDT", trade_type=TradeType.BUY,
                           order_type=OrderType.LIMIT_MAKER, price=Decimal("10"), amount=Decimal("2"),
                           trade_fee=AddedToCostTradeFee(flat_fees=[TokenAmount("USDT", Decimal(".2"))]), exchange_trade_id="1")
    for _ in range(2):
        owned.recorder._did_fill_order(MarketEvent.OrderFilled.value, owned.market, evt)
    status = owned.owner.spot_outflow.status()
    assert status["recorded_net_outflow_quote"] == Decimal("20.2")
    assert status["reserved_quote"] == Decimal("30.3")
    buy(owned, session, "sell", TradeType.SELL)


@pytest.mark.parametrize('slices', [1, 4])
def test_final_send_rechecks_cashflow_after_a_late_commit_and_unsent_denial_preserves_sells(owned, slices):
    # With four slices only the pacing window is exhausted at the send boundary.
    session, _ = setup(owned, window_seconds=3600, max_net_outflow_quote=str(slices * 100), pacing_slices=slices)
    buy(owned, session, "other", amount="4")
    queued = buy(owned, session)
    # Actual charges can exceed an earlier fee allowance. A queued proposal is
    # not authorized by its pre-intent decision after the committed cashflow changes.
    evt = OrderFilledEvent(timestamp=time.time() - .001, order_id="other", trading_pair="LIFE-USDT", trade_type=TradeType.BUY,
                           order_type=OrderType.LIMIT_MAKER, price=Decimal("10"), amount=Decimal("4"),
                           trade_fee=AddedToCostTradeFee(flat_fees=[TokenAmount("USDT", Decimal("21"))]), exchange_trade_id="1")
    owned.recorder._did_fill_order(MarketEvent.OrderFilled.value, owned.market, evt)
    request = spot_order_request(queued)
    with pytest.raises(SubmissionBlocked, match="spot_outflow_limit") as denied:
        asyncio.run(owned.owner.authorize_rest(request))
    assert type(denied.value).__name__ == 'SpotOutflowBlocked'
    owned.owner.order_failed(owned.market, queued)
    assert "a" not in owned.owner.sent_intents
    buy(owned, session, "sell", TradeType.SELL)
    assert not owned.store.read()["recovery_state"].get("halt")


def test_rebuild_retains_setup_authority_and_binding_halt_cannot_reopen_new_orders(owned):
    from types import SimpleNamespace
    _, catalogue = setup(owned)
    owned.market.ready = True
    owned.market._update_positions = AsyncMock()
    owned.market.account_positions = {}
    owned.owner._open_orders = AsyncMock(return_value=[])
    core = SimpleNamespace(connector_manager=SimpleNamespace(connectors={"okx": owned.market}),
                           trade_fill_db=owned.manager, markets_recorder=owned.recorder,
                           strategy=SimpleNamespace(config=SimpleNamespace(
                               mm_drawdown_scope=None, mm_spot_outflow_policy=SpotOutflowPolicy.model_validate(catalogue.outflow_policy()))))

    async def during_rebuild(guard):
        assert guard.owner.reconciling  # Account setup can finish during async reconstruction.
        guard.owner.require_recovery("spot_outflow_binding_mismatch")
        return False

    with patch.object(SpotOutflowGuard, "initialize", during_rebuild):
        with pytest.raises(SubmissionBlocked, match="outflow"):
            asyncio.run(owned.owner.reconcile(core))
    assert not owned.owner.allow_new_orders and not owned.owner.reconciling
    assert owned.store.read()["recovery_state"]["halt"]


@pytest.mark.parametrize('boundary', ['clean-handoff', 'cold', 'pending-proof'])
def test_only_a_clean_prepared_handoff_can_keep_the_live_outflow_window(owned, boundary):
    _, catalogue = setup(owned, window_seconds=3600)
    previous = owned.owner.spot_outflow
    assert owned.recorder.ensure_runtime_checkpoint()
    historical_fill(owned)
    assert owned.loop.run_until_complete(previous.initialize())
    assert previous.preview(owned.market, Decimal('9'), Decimal('10')) is None
    assert previous.status()['next_buy_at_ms'] is not None
    owned.market.ready = True
    owned.market._update_positions = AsyncMock()
    owned.market.account_positions = {}
    owned.owner._open_orders = AsyncMock(return_value=[])
    core = SimpleNamespace(
        connector_manager=SimpleNamespace(connectors={'okx': owned.market}), KILL_TIMEOUT=1,
        trade_fill_db=owned.manager, markets_recorder=owned.recorder,
        retained_market_data_provider=None if boundary == 'cold' else object(),
        strategy=SimpleNamespace(config=SimpleNamespace(
            mm_drawdown_scope=None, mm_spot_outflow_policy=SpotOutflowPolicy.model_validate(catalogue.outflow_policy()))))

    async def shutdown(**kwargs):
        await core.after_order_cancellation()
        return True

    core.shutdown = shutdown
    assert owned.loop.run_until_complete(owned.owner.shutdown_core(
        core, keep_market_data=boundary != 'cold'))
    if boundary == 'pending-proof':
        previous.mark_terminal_pending('proof-not-settled')
    asyncio.run(owned.owner.prepare(owned.owner.version, 'life_mm_profiles.yaml'))

    with patch.object(SpotOutflowGuard, '_load', autospec=True, side_effect=SpotOutflowGuard._load) as read:
        owned.loop.run_until_complete(owned.owner.reconcile(core))
    assert owned.owner.allow_new_orders
    assert (owned.owner.spot_outflow is previous) is (boundary == 'clean-handoff')
    assert read.call_count == (0 if boundary == 'clean-handoff' else 1)
    assert owned.owner.spot_outflow.binding == previous.binding
    assert owned.owner.spot_outflow.status()['next_buy_at_ms'] is None
    assert owned.owner.spot_outflow.status()['recorded_net_outflow_quote'] == Decimal('10.1')


@pytest.mark.parametrize("attribute,value", [("account_uid", "account-B"), ("trading_environment", "live")])
def test_verified_binding_cannot_mix_another_account_or_environment(owned, attribute, value):
    _, catalogue = setup(owned)
    binding = owned.store.read()["recovery_state"]["spot_outflow"]
    setattr(owned.market, attribute, value)
    replacement = SpotOutflowGuard(owned.owner, catalogue.outflow_policy())
    asyncio.run(replacement.initialize())
    assert not replacement.status()["ready"]
    assert replacement.status()["reason_code"] == "spot_outflow_binding_mismatch"
    assert owned.store.read()["recovery_state"]["spot_outflow"] == binding
    assert owned.store.read()["recovery_state"]["halt"]


def test_armed_policy_cannot_be_disabled_and_proven_unsent_denial_does_not_halt(owned):
    session, catalogue = setup(owned)
    item = buy(owned, session)
    owned.owner.order_failed(owned.market, item)
    assert owned.owner.spot_outflow.status()["reserved_quote"] == 0
    assert not owned.store.read()["recovery_state"].get("halt")
    data = catalogue.model_dump(mode="json")
    data["spot_outflow"] = None
    with pytest.raises(Exception, match="outflow"):
        owned.store.request_mm_session(action="switch", expected_version=1, current_session_id=session.id,
                                       catalogue=MMProfilesConfig.model_validate(data),
                                       request=MMSessionRequest(market_mode="spot", profile_id="sideways", duration_seconds=60))


def test_terminal_read_timeout_keeps_reservation_and_only_blocks_buys(owned):
    session, _ = setup(owned)
    item = buy(owned, session)
    item.update_exchange_order_id("remote-a")
    owned.market._request_order_update = AsyncMock(side_effect=asyncio.TimeoutError())
    owned.owner.spot_outflow.mark_terminal_pending("a")
    asyncio.run(owned.owner.spot_outflow.reconcile_terminal())
    assert owned.owner.spot_outflow.status()["reserved_quote"] == Decimal("50.5")
    with pytest.raises(SubmissionBlocked, match="outflow"):
        buy(owned, session, "b")
    buy(owned, session, "sell", TradeType.SELL)
    assert not owned.store.read()["recovery_state"].get("halt")


@pytest.fixture
def terminal_buys(owned):
    session, _ = setup(owned)
    guard = owned.owner.spot_outflow
    orders = [buy(owned, session, identity, amount='2') for identity in ('a', 'b')]
    for order in orders:
        order.update_exchange_order_id(f'venue-{order.client_order_id}')
        order.current_state = OrderState.CANCELED
        guard.mark_terminal_pending(order.client_order_id)
    owned.market._request_order_fills = AsyncMock(return_value={'code': '0', 'data': []})
    return guard


def canceled_without_fills(order):
    venue = dict(ordId=order.exchange_order_id, clOrdId=order.client_order_id, instId=order.trading_pair,
                 side='buy', sz='2', px='10', state='canceled', accFillSz='0', tdMode='cash', ordType='post_only',
                 uTime=str(int(order.creation_timestamp * 1000) + 1000))
    return {'code': '0', 'data': [venue]}


@pytest.mark.parametrize('outcome', ['drain', 'failure'])
def test_terminal_proof_wakeup_requires_a_fresh_gate_for_each_waiter(owned, terminal_buys, outcome):
    guard = terminal_buys

    def blocked(identity):
        order = InFlightOrder(identity, 'LIFE-USDT', OrderType.LIMIT_MAKER, TradeType.BUY,
                              Decimal('1'), time.time(), Decimal('10'))
        order._managed_before_transport = True
        with pytest.raises(SpotOutflowPending, match='spot_outflow_reconciling') as error:
            guard.before_order(owned.market, order, {'database_now': guard.projection.now_ms / 1000})
        return error.value.terminal_recheck

    async def exercise():
        signal = blocked('first')
        assert signal is not None and blocked('second') is signal
        cancelled = asyncio.create_task(signal.wait())
        survivor = asyncio.create_task(signal.wait())
        await asyncio.sleep(0)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        guard._forget_terminal_order('a')
        assert not signal.is_set()
        if outcome == 'failure':
            guard._terminal_failure('b', 'not_terminal')
            assert blocked('third') is None
        else:
            guard._forget_terminal_order('b')
            guard.mark_terminal_pending('next')
            fresh = blocked('third')
            assert fresh is not None and not fresh.is_set()
        assert await asyncio.wait_for(survivor, 1)
        assert guard.projection.reserved() == Decimal('40.40')

    owned.loop.run_until_complete(exercise())


def test_truncated_terminal_proof_only_defers_the_affected_buy(owned, terminal_buys):
    guard = terminal_buys

    async def status(order):
        if order.client_order_id == 'a':
            raise ClientPayloadError('truncated order status')
        return canceled_without_fills(order)

    owned.market._request_order_update = AsyncMock(side_effect=status)
    assert not owned.loop.run_until_complete(guard.reconcile_terminal())
    assert set(guard.terminal_pending) == {'a'}
    assert guard.status()['reserved_quote'] == Decimal('20.20')
    assert guard.terminal_reason_code() == 'spot_outflow_terminal_order_read'
    assert guard.reason_code is None and not owned.store.read()['recovery_state'].get('halt')
    with owned.manager.get_new_session() as db:
        assert db.get(Order, 'a').creation_pending
        assert not db.get(Order, 'b').creation_pending


def committed_empty_cancel(owned, enabled, *, check_waiter=False):
    from hummingbot.connector.okx_account_poll import OKXAccountPolling

    session, _ = setup(owned, buy_limit_enabled=enabled)
    owned.owner.mm_wallet_scope = (session.id, session.generation)
    market = owned.market
    guard = owned.owner.spot_outflow
    tracker = market._order_tracker
    order = buy(owned, session, amount='2')
    tracker.start_tracking_order(order)
    order.update_exchange_order_id('42')
    market._order_update_from_data = MethodType(OkxExchange._order_update_from_data, market)
    market._settled_cache_entry = MethodType(OKXAccountPolling._settled_cache_entry, market)
    detail = canceled_without_fills(order)
    market._request_order_update = AsyncMock(return_value=detail)
    market._request_order_fills = AsyncMock(return_value={'code': '0', 'data': []})

    async def exercise():
        await tracker.process_order_update(OrderUpdate(
            order.trading_pair, order.creation_timestamp, OrderState.OPEN, order.client_order_id, order.exchange_order_id))
        order._managed_recovery_order = True
        if check_waiter:
            guard.mark_terminal_pending(order.client_order_id)
            peer = InFlightOrder('waiter', order.trading_pair, order.order_type, TradeType.BUY,
                                 Decimal('1'), time.time(), Decimal('10'))
            peer._managed_before_transport = True
            signal = guard.terminal_recheck_for(peer)
            assert signal is not None and not signal.is_set()
        await tracker.process_order_update(market._order_update_from_data(order, detail['data'][0]))
        assert market._settled_cache_entry(order) and guard._creation_matches(order)
        assert order.client_order_id in guard.terminal_pending
        if check_waiter:
            await asyncio.wait_for(signal.wait(), 1)
            assert guard.terminal_recheck_for(peer) is None

    owned.loop.run_until_complete(exercise())
    return session, order


@pytest.mark.parametrize('case', [
    'clean', 'enabled', 'pending_proof', 'late_fill', 'cache_evicted', 'unresolved', 'peer', 'scope',
    'hold_changed', 'failed', 'late_at_dispatch', 'no_scope', 'late_writer', 'quarantined',
])
def test_only_proven_empty_cancel_can_overlap_disabled_limit_buy(owned, case, monkeypatch):
    from hummingbot.core.okx_fill_proof import order_evidence

    session, order = committed_empty_cancel(owned, enabled=case == 'enabled', check_waiter=case == 'clean')
    guard, market = owned.owner.spot_outflow, owned.market
    if case == 'pending_proof':
        order._terminal_proof_pending = True
    elif case == 'late_fill':
        order_evidence(order).minimum = Decimal('1')
    elif case == 'cache_evicted':
        market._order_tracker._cached_orders.pop(order.client_order_id)
    elif case == 'unresolved':
        order_evidence(order).unresolved_ids.add('2')
    elif case == 'peer':
        guard.terminal_pending['unknown'] = None
    elif case == 'scope':
        owned.owner.mm_wallet_scope = (session.id, session.generation + 1)
    elif case == 'no_scope':
        owned.owner.mm_wallet_scope = None
    elif case == 'late_writer':
        lock = market._order_tracker.order_event_lock('a')
        owned.loop.run_until_complete(lock.acquire())
    elif case == 'quarantined':
        owned.owner.automatic_recovery.quarantined['pending'] = {}
    elif case == 'hold_changed':
        guard.projection.reservations['a'].price += 1
    elif case == 'failed':
        guard.terminal_failures['a'] = 'proof_failed'

    status = guard.status()
    allowed = case in ('clean', 'late_at_dispatch')
    assert status['buy_allowed'] is allowed
    assert status['pending_terminal_orders'] == len(guard.terminal_pending)
    assert status['reserved_quote'] > 0
    _, reason = guard.preview_with_reason(market, Decimal('1'), Decimal('10'))
    if not allowed:
        assert reason == 'spot_outflow_reconciling'
        if case == 'late_writer':
            lock.release()
            assert guard.status()['buy_allowed']
            return
        with pytest.raises(SubmissionBlocked, match='outflow'):
            buy(owned, session, 'b')
        return
    assert reason is None
    peer = buy(owned, session, 'b')
    peer._managed_before_transport = True
    assert guard.terminal_recheck_for(peer) is None
    if case == 'late_at_dispatch':
        commit = owned.owner._record_send_attempt

        async def late_fill(*args, **kwargs):
            await commit(*args, **kwargs)
            order_evidence(order).minimum = Decimal('1')

        monkeypatch.setattr(owned.owner, '_record_send_attempt', late_fill)
        with pytest.raises(SessionSubmissionBlocked, match='spot_outflow_reconciling') as blocked:
            owned.loop.run_until_complete(owned.owner.authorize_rest(spot_order_request(peer)))
        assert blocked.value.blocked_gate == 'dispatch'
        assert not guard.status()['buy_allowed']
    else:
        owned.loop.run_until_complete(owned.owner.authorize_rest(spot_order_request(peer)))
    assert set(guard.terminal_pending) == {'a'}
    assert guard.status()['reserved_quote'] == Decimal('70.7')


@pytest.mark.parametrize('race', [None, 'late_fill', 'unresolved', 'stop', 'wrong_guard', 'cache_evicted', 'pending_proof'])
def test_committed_empty_cancel_does_not_queue_behind_an_unrelated_recorder_write(owned, race):
    from hummingbot.core.okx_fill_proof import order_evidence

    _, order = committed_empty_cancel(owned, enabled=True)
    market, guard = owned.market, owned.owner.spot_outflow
    tracker = market._order_tracker

    async def exercise():
        market._request_order_update.reset_mock()
        market._request_order_fills.reset_mock()
        check = guard._check_terminal_identity

        async def change_during_check(connector, item):
            assert tracker.order_event_lock(item.client_order_id).locked()
            await check(connector, item)
            if race == 'late_fill':
                order_evidence(item).minimum = Decimal('1')
            elif race == 'unresolved':
                order_evidence(item).unresolved_ids.add('2')
            elif race == 'stop':
                owned.owner.allow_new_orders = False
            elif race == 'wrong_guard':
                owned.owner.spot_outflow = None
            elif race == 'cache_evicted':
                tracker._cached_orders.pop(item.client_order_id)
            elif race == 'pending_proof':
                item._terminal_proof_pending = True

        with patch.object(guard, '_check_terminal_identity', side_effect=change_during_check) as checked:
            async with owned.recorder.native_order_write(market, operation='tracker_update'):
                assert await asyncio.wait_for(guard.reconcile_terminal(), 3) is (race is None)
            checked.assert_awaited_once()
        assert market._request_order_update.await_count == 2
        assert market._request_order_fills.await_count == 1
        assert (order.client_order_id in guard.terminal_pending) is bool(race)
        assert (order.client_order_id in guard.projection.reservations) is bool(race)
        with owned.manager.get_new_session() as db:
            assert db.get(Order, order.client_order_id).last_status == 'OrderCancelled'
            assert db.query(TradeFill).count() == 0

    owned.loop.run_until_complete(exercise())


def test_slow_terminal_proof_does_not_delay_sibling_commit(owned, terminal_buys):
    guard = terminal_buys
    first_read, release_first, sibling_committed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    forget = guard._forget_terminal_order

    async def status(order):
        if order.client_order_id == 'a':
            first_read.set()
            await release_first.wait()
            raise OSError('GET returned HTTP status is 503.')
        return canceled_without_fills(order)

    def forget_terminal(identity):
        forget(identity)
        if identity == 'b':
            sibling_committed.set()

    async def exercise():
        batch = asyncio.create_task(guard.reconcile_terminal())
        try:
            await asyncio.wait_for(first_read.wait(), 3)
            await asyncio.wait_for(sibling_committed.wait(), 3)
            assert not batch.done() and set(guard.terminal_pending) == {'a'}
            assert guard.status()['reserved_quote'] == Decimal('20.20')
        finally:
            release_first.set()
            await batch

    owned.market._request_order_update = AsyncMock(side_effect=status)
    with patch.object(guard, '_forget_terminal_order', side_effect=forget_terminal):
        owned.loop.run_until_complete(exercise())
    assert guard.preview_with_reason(owned.market, Decimal('2'), Decimal('10')) == (None, 'spot_outflow_reconciling')


def historical_fill(context, identity="old", timestamp=None, fee=".1"):
    with context.manager.get_new_session() as session, session.begin():
        # Reconstruction uses the database clock. Host clock skew can
        # otherwise put this historical fill in the future-risk bucket.
        stamp = timestamp
        if stamp is None:
            stamp = int(session.scalar(text("SELECT EXTRACT(EPOCH FROM clock_timestamp()) * 1000"))) - 1
        session.add(Order(id=identity, config_file_path="life_mm_profiles.yaml", strategy="v2", market="okx", symbol="LIFE-USDT",
                          base_asset="LIFE", quote_asset="USDT", creation_timestamp=stamp, order_type="LIMIT_MAKER",
                          amount=Decimal("1"), price=Decimal("10"), last_status="BuyOrderCompleted", last_update_timestamp=stamp,
                          creation_pending=False))
        session.flush()
        session.add(TradeFill(config_file_path="life_mm_profiles.yaml", strategy="v2", market="okx", symbol="LIFE-USDT",
                              base_asset="LIFE", quote_asset="USDT", timestamp=stamp, order_id=identity,
                              exchange_trade_id="1", trade_type="BUY", order_type="LIMIT_MAKER", price=Decimal("10"), amount=Decimal("1"),
                              trade_fee=dict(percent="0", percent_token=None, fee_type="AddedToCost", flat_fees=[dict(token="USDT", amount=fee)])))


def test_unbound_history_waits_a_full_observed_window_without_relabelling_cashflow(owned):
    historical_fill(owned)
    session, _ = setup(owned)
    status = owned.owner.spot_outflow.status()
    assert not status["ready"] and status["reason_code"] == "spot_outflow_legacy_window_uncovered"
    assert status["recorded_net_outflow_quote"] is None
    with pytest.raises(SubmissionBlocked, match="outflow"):
        buy(owned, session, "new")
    buy(owned, session, "sell", TradeType.SELL)
    owned.owner.spot_outflow.projection.advance(status["coverage_start_ms"] + 10000)
    assert owned.owner.spot_outflow.status()["ready"]


def test_reconstruction_after_switch_preserves_committed_spending_and_policy(owned):
    session, catalogue = setup(owned)
    historical_fill(owned)
    changed = owned.store.request_mm_session(action="switch", expected_version=1, current_session_id=session.id,
                                             catalogue=catalogue, request=MMSessionRequest(market_mode="perpetual", profile_id="sideways", duration_seconds=60))
    asyncio.run(owned.owner.prepare(changed["control_version"], "life_mm_profiles.yaml"))
    replacement = SpotOutflowGuard(owned.owner, catalogue.outflow_policy())
    asyncio.run(replacement.initialize())
    assert replacement.status()["recorded_net_outflow_quote"] == Decimal("10.1")
    assert replacement.status()["remaining_quote"] == Decimal("89.9")


def test_optional_buy_pacing_rebuilds_from_postgres_without_rebinding_or_blocking_sells(owned):
    session, catalogue = setup(owned, window_seconds=3600)
    historical_fill(owned)
    guard = SpotOutflowGuard(owned.owner, catalogue.outflow_policy(), pacing_slices=4)
    owned.owner.spot_outflow = guard
    asyncio.run(guard.initialize())
    assert guard.status()['remaining_quote'] == Decimal('14.9')
    assert guard.preview(owned.market, Decimal('2'), Decimal('10')) is None
    assert guard.status()['next_buy_at_ms'] == next(iter(guard.projection.entries.values()))[0] + 900001
    with pytest.raises(SubmissionBlocked, match='spot_outflow_limit'):
        buy(owned, session, 'blocked', amount='2')
    buy(owned, session, 'sell', side=TradeType.SELL)
    buy(owned, session, 'fits', amount='1')
    assert guard.status()['remaining_quote'] == Decimal('4.8')
    assert guard.policy == catalogue.outflow_policy()


def test_original_committed_fill_timestamp_wins_over_a_duplicate_event_timestamp(owned):
    session, _ = setup(owned)
    buy(owned, session)
    evt = OrderFilledEvent(timestamp=time.time() - 1, order_id="a", trading_pair="LIFE-USDT", trade_type=TradeType.BUY,
                           order_type=OrderType.LIMIT_MAKER, price=Decimal("10"), amount=Decimal("1"),
                           trade_fee=AddedToCostTradeFee(), exchange_trade_id="1")
    owned.recorder._did_fill_order(MarketEvent.OrderFilled.value, owned.market, evt)
    owned.recorder._did_fill_order(MarketEvent.OrderFilled.value, owned.market, evt._replace(timestamp=evt.timestamp + .5))
    assert owned.owner.spot_outflow.status()["ready"]
    assert owned.owner.spot_outflow.status()["recorded_net_outflow_quote"] == 10


@pytest.mark.parametrize('execution_price', ['10', '9.5'])
def test_terminal_proof_backfills_actual_fills_then_releases_only_unfilled_remainder(owned, execution_price):
    session, _ = setup(owned)
    item = buy(owned, session)
    item.update_exchange_order_id("1")
    stamp = str(int(time.time() * 1000))
    detail = dict(ordId="1", clOrdId="a", instId="LIFE-USDT", side="buy", sz="5", px="10", state="canceled",
                  accFillSz="2", uTime=stamp, tdMode="cash", ordType="post_only")
    owned.market._request_order_update = AsyncMock(return_value=dict(code="0", data=[detail]))
    owned.market._request_order_fills = AsyncMock(return_value=dict(code="0", data=[dict(
        tradeId="1", billId="2", ordId="1", instId="LIFE-USDT", side="buy",
        fillSz="2", fillPx=execution_price, fee="-.2", feeCcy="USDT", ts=str(int(stamp) - 1000))]))
    owned.market._trade_update_from_fill = MethodType(OkxExchange._trade_update_from_fill, owned.market)
    owned.market.trade_fee_schema.return_value = TradeFeeSchema()
    write_threads = {}

    def record_write(connection, cursor, statement, *args):
        for prefix in ('UPDATE orders', 'INSERT INTO trade_fills'):
            if statement.startswith(prefix):
                write_threads.setdefault(prefix, set()).add(threading.get_ident())

    event.listen(owned.engine, 'before_cursor_execute', record_write)
    try:
        asyncio.run(owned.owner.spot_outflow.reconcile_terminal(all_orders=True))
    finally:
        event.remove(owned.engine, 'before_cursor_execute', record_write)
    assert write_threads.keys() == {'UPDATE orders', 'INSERT INTO trade_fills'}
    assert all(threading.get_ident() not in threads for threads in write_threads.values())
    status = owned.owner.spot_outflow.status()
    assert status["reserved_quote"] == 0
    assert status["recorded_net_outflow_quote"] == 2 * Decimal(execution_price) + Decimal(".2")
    assert not owned.owner.spot_outflow.terminal_pending
    with owned.manager.get_new_session() as session:
        assert session.query(TradeFill).count() == 1
        assert not session.get(Order, "a").creation_pending


@pytest.mark.parametrize('expires', [False, True], ids=['drains', 'deadline'])
@pytest.mark.usefixtures('concurrent_sql_workers')
def test_drawdown_stop_preserves_halt_while_outflow_commit_drains(owned, monkeypatch, expires):
    from test.integration.postgres.test_ownership import reconciliation_core

    from hummingbot.cli.service import ServiceHost
    from hummingbot.client.config.runtime_config import RuntimeSettings

    session, _ = setup(owned)
    order = buy(owned, session)
    order.update_exchange_order_id('1')
    order.current_state = OrderState.CANCELED
    stamp = str(int(time.time() * 1000))
    detail = dict(ordId='1', clOrdId='a', instId='LIFE-USDT', side='buy', sz='5', px='10', state='canceled',
                  accFillSz='2', uTime=stamp, tdMode='cash', ordType='post_only')
    owned.market._request_order_update = AsyncMock(return_value=dict(code='0', data=[detail]))
    owned.market._request_order_fills = AsyncMock(return_value=dict(code='0', data=[dict(
        tradeId='1', billId='2', ordId='1', instId='LIFE-USDT', side='buy',
        fillSz='2', fillPx='10', fee='-.2', feeCcy='USDT', ts=str(int(stamp) - 1000))]))
    owned.market._trade_update_from_fill = MethodType(OkxExchange._trade_update_from_fill, owned.market)
    owned.market.trade_fee_schema.return_value = TradeFeeSchema()

    owner = owned.owner
    core = reconciliation_core(owned)
    host = ServiceHost(RuntimeSettings.from_environment({'DATABASE_URL': 'postgresql://unused/test'}),
                       asyncio.Event(), MagicMock())
    host.owner, host.hb, host.running = owner, SimpleNamespace(trading_core=core), True
    owner._on_halt_pending = host._observer_wakeup.set
    checkpoint_contended = asyncio.Event()
    committing_fill = owned.loop.create_future()
    release_fill = threading.Event()
    fill_connection = None
    original_write = owner._drain_recovery_write
    clock = owned.loop.time
    advance = 0.0
    monkeypatch.setattr(owned.loop, 'time', lambda: clock() + advance)

    async def write(change, **kwargs):
        result = await original_write(change, **kwargs)
        if result == (None, None):
            checkpoint_contended.set()
        return result

    def identify_fill(connection, cursor, statement, parameters, context, executemany):
        nonlocal fill_connection
        if context.isinsert and context.compiled.statement.table.name == TradeFill.__tablename__:
            fill_connection = connection

    def hold_fill_commit(connection):
        nonlocal fill_connection
        if connection is fill_connection:
            fill_connection = None
            owned.loop.call_soon_threadsafe(committing_fill.set_result, None)
            assert release_fill.wait(5), 'Test did not release the fill transaction'

    async def shutdown(**kwargs):
        with owned.manager.get_new_session() as db:
            assert db.query(TradeFill).count() == 1
        recovery = owned.store.read()['recovery_state']
        assert recovery['halt_kind'] == 'manual' and recovery['reason'] == 'drawdown_global_limit'
        assert recovery['runtime_active'] and recovery['shutdown_incomplete']
        return False  # Leave terminal-order cleanup unproven in this test.

    monkeypatch.setattr(owner, '_drain_recovery_write', write)
    core.shutdown = AsyncMock(side_effect=shutdown)

    async def exercise():
        nonlocal advance
        host.poll_outflow()
        outflow = host.outflow_task
        assert outflow is not None
        stop = None
        try:
            # Reconciliation has its own bounded proof timeout. Stop's deadline
            # starts only once the recorder actually holds the transaction.
            done, _ = await asyncio.wait({committing_fill, outflow}, return_when=asyncio.FIRST_COMPLETED)
            if outflow in done:
                await outflow  # Surface an unexpected exception before inspecting handled failures.
                guard = owner.spot_outflow
                pytest.fail(f'Outflow ended before fill commit: reason={guard.reason_code}, '
                            f'stage={guard.terminal_stages}, failures={guard.terminal_failures}')
            host.strategy_stop(mm_drawdown_reason='drawdown_global_limit')
            stop = asyncio.create_task(host.stop_core())
            await asyncio.wait_for(checkpoint_contended.wait(), 3)
            recovery = owned.store.read()['recovery_state']
            assert recovery['runtime_active'] and not recovery.get('halt')
            assert owner.has_pending_halt
            assert not outflow.done() and not owner.allow_new_orders
            core.shutdown.assert_not_awaited()
            if expires:
                advance = 8.25
                done, _ = await asyncio.wait({stop}, timeout=1)
                assert stop in done and stop.result() is False
                assert host.outflow_task is outflow and not outflow.done() and owner.terminal_tasks
                with pytest.raises(SubmissionBlocked, match='Stop all order-producing/transport tasks'):
                    owner.release()
            release_fill.set()
            assert not await asyncio.wait_for(stop, 3)
            await asyncio.gather(outflow, return_exceptions=True)
            assert not owner.has_pending_halt
        finally:
            release_fill.set()
            await asyncio.gather(outflow, *([stop] if stop is not None else []), return_exceptions=True)

    event.listen(owned.engine, 'after_cursor_execute', identify_fill)
    event.listen(owned.engine, 'commit', hold_fill_commit)
    try:
        owned.loop.run_until_complete(exercise())
    finally:
        event.remove(owned.engine, 'commit', hold_fill_commit)
        event.remove(owned.engine, 'after_cursor_execute', identify_fill)

    assert core.shutdown.await_count == int(not expires)
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == 1
    assert owned.store.read()['recovery_state']['halt_kind'] == 'manual'


@pytest.mark.parametrize('arrival', ['before_checkpoint', 'while_waiting', 'while_postgres_locked'])
def test_drawdown_stop_persists_halt_while_waiting_for_outflow_read(owned, monkeypatch, arrival):
    from test.integration.postgres.test_ownership import (
        defer_owner_close,
        disconnect_owner_session,
        reconciliation_core,
    )

    from hummingbot.cli.service import ServiceHost
    from hummingbot.client.config.runtime_config import RuntimeSettings
    from hummingbot.core.bot_ownership import BotOwnership

    session, _ = setup(owned)
    order = buy(owned, session)
    order.current_state = OrderState.CANCELED
    order.update_exchange_order_id('1')
    owned.market._request_order_fills = AsyncMock(return_value={'code': '0', 'data': []})
    owned.recorder._did_create_order(MarketEvent.BuyOrderCreated.value, owned.market, BuyOrderCreatedEvent(
        timestamp=order.creation_timestamp, type=order.order_type, trading_pair=order.trading_pair,
        amount=order.amount, price=order.price, order_id=order.client_order_id,
        creation_timestamp=order.creation_timestamp, exchange_order_id='1'))
    owned.recorder._did_cancel_order(MarketEvent.OrderCancelled.value, owned.market, OrderCancelledEvent(
        timestamp=time.time(), order_id=order.client_order_id, exchange_order_id='1'))
    assert owned.recorder.ensure_runtime_checkpoint()

    read_started, release_read, draining = asyncio.Event(), asyncio.Event(), asyncio.Event()
    blocked = asyncio.Event()
    core = reconciliation_core(owned)
    core.shutdown = AsyncMock()
    host = ServiceHost(RuntimeSettings.from_environment({'DATABASE_URL': 'postgresql://unused/test'}),
                       asyncio.Event(), MagicMock())
    host.owner, host.hb = owned.owner, SimpleNamespace(trading_core=core)
    owned.owner._on_halt_pending = host._observer_wakeup.set
    original_wait = host._wait_outflow_stop
    original_write = owned.owner._drain_recovery_write
    clock = owned.loop.time
    advance = 0.0
    monkeypatch.setattr(owned.loop, 'time', lambda: clock() + advance)

    async def status(requested):
        read_started.set()
        try:
            await release_read.wait()
        except asyncio.CancelledError:
            await release_read.wait()
            raise

    async def wait(task, deadline):
        recovery = owned.store.read()['recovery_state']
        assert recovery['halt_kind'] == ('manual' if arrival == 'before_checkpoint' else 'shutdown_pending')
        assert recovery['shutdown_incomplete']
        draining.set()
        return await original_wait(task, deadline)

    async def write(change, **kwargs):
        result = await original_write(change, **kwargs)
        if result == (None, None):
            blocked.set()
        return result

    async def wait_for_saved_halt():
        while owned.owner.has_pending_halt:
            await asyncio.sleep(.01)

    owned.market._request_order_update = status
    monkeypatch.setattr(host, '_wait_outflow_stop', wait)
    monkeypatch.setattr(owned.owner, '_drain_recovery_write', write)

    async def exercise():
        nonlocal advance
        host.poll_outflow()
        outflow = host.outflow_task
        stop = None
        try:
            await asyncio.wait_for(read_started.wait(), 3)
            if arrival == 'before_checkpoint':
                host.strategy_stop(mm_drawdown_reason='drawdown_global_limit')
            stop = asyncio.create_task(host.stop_core())
            await asyncio.wait_for(draining.wait(), 3)
            assert not outflow.done() and not owned.owner.allow_new_orders
            if arrival == 'while_postgres_locked':
                with owned.engine.begin() as lock:
                    lock.execute(text('SELECT bot_id FROM bot_state FOR UPDATE'))
                    host.strategy_stop(mm_drawdown_reason='drawdown_global_limit')
                    await asyncio.wait_for(blocked.wait(), 3)
                    assert not outflow.done() and not stop.done()
            elif arrival == 'while_waiting':
                host.strategy_stop(mm_drawdown_reason='drawdown_global_limit')
            await asyncio.wait_for(wait_for_saved_halt(), 3)
            assert owned.store.read()['recovery_state']['reason'] == 'drawdown_global_limit'
            assert not outflow.done() and not stop.done()
            advance = 8.25
            done, _ = await asyncio.wait({stop}, timeout=1)
            assert stop in done and stop.result() is False
            assert not outflow.done()
            # Drop the old physical owner session as on process loss, before
            # the outstanding Spot Outflow read gets a chance to finish.
            if arrival == 'while_postgres_locked':
                defer_owner_close(owned, monkeypatch)
            await disconnect_owner_session(owned)
            assert not outflow.done()
            successor = BotOwnership(owned.engine, owned.store.bot_id)
            try:
                assert successor.try_acquire()
                recovery = owned.store.read()['recovery_state']
                assert recovery['halt_kind'] == 'manual' and recovery['reason'] == 'drawdown_global_limit'
                assert recovery['shutdown_incomplete'] and not successor.allow_new_orders
            finally:
                successor.release()
        finally:
            release_read.set()
            await asyncio.gather(outflow, *([stop] if stop is not None else []), return_exceptions=True)

    owned.loop.run_until_complete(exercise())
    core.shutdown.assert_not_awaited()


def test_large_window_rebuild_has_bounded_queries_and_no_sql_on_projection_or_reservation(owned):
    _, catalogue = setup(owned, window_seconds=60)
    historical_fill(owned)
    stamp = int(time.time() * 1000) - 1
    with owned.engine.begin() as connection, bootstrap_io_budget(connection, time.monotonic() + 60):
        connection.execute(text("SET LOCAL statement_timeout = '60s'"))
        connection.execute(text("""INSERT INTO trade_fills
            (market, order_id, exchange_trade_id, config_file_path, strategy, symbol, base_asset, quote_asset,
             timestamp, trade_type, order_type, price, amount, trade_fee, leverage, position)
            SELECT 'okx', 'old', 'load-' || value, 'life_mm_profiles.yaml', 'v2', 'LIFE-USDT', 'LIFE', 'USDT',
                   :stamp, 'BUY', 'LIMIT_MAKER', 0.1, 0.000001, CAST(:fee AS jsonb), 1, 'NIL'
            FROM generate_series(1,100000) AS value"""), dict(stamp=stamp, fee=json.dumps(dict(percent="0", flat_fees=[]))))
    statements = []

    def observe(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)
    event.listen(owned.engine, "before_cursor_execute", observe)
    try:
        replacement = SpotOutflowGuard(owned.owner, catalogue.outflow_policy())
        started = time.monotonic()
        asyncio.run(replacement.initialize())
        assert len(statements) <= 4
        assert replacement.status()["fill_count"] == 100001
        assert replacement.status()["recorded_net_outflow_quote"] == Decimal("10.11")
        row = owned.owner.check_owner()
        statements.clear()
        candidate = InFlightOrder(
            client_order_id="load-buy", trading_pair="LIFE-USDT", order_type=OrderType.LIMIT_MAKER,
            trade_type=TradeType.BUY, amount=Decimal("1"), price=Decimal("10"), creation_timestamp=time.time())
        hot_start = time.monotonic()
        for _ in range(1000):
            replacement.before_order(owned.market, candidate, row)
            replacement.status()
        assert not statements
        print(dict(rows=100001, rebuild_seconds=time.monotonic() - started, hot_1000_seconds=time.monotonic() - hot_start,
                   additional_hot_path_queries=len(statements)))
    finally:
        event.remove(owned.engine, "before_cursor_execute", observe)


@pytest.mark.parametrize("recorded", [False, True])
def test_terminal_replay_of_filled_base_fee_buy_keeps_committed_cash_and_clears_pending(owned, recorded):
    session, _ = setup(owned, window_seconds=3600)
    item = buy(owned, session, amount=".00071681", price="69266")
    item.update_exchange_order_id("42")
    item.current_state = OrderState.FILLED
    item.executed_amount_base = item.amount
    stamp = int(time.time() * 1000)
    detail = dict(ordId=item.exchange_order_id, clOrdId="a", instId="LIFE-USDT", side="buy", sz=str(item.amount),
                  px=str(item.price), state="filled", accFillSz=str(item.amount), uTime=str(stamp),
                  tdMode="cash", ordType="post_only")
    fill = dict(tradeId="1", billId="123", ordId=item.exchange_order_id, instId=item.trading_pair, side="buy", fillSz=str(item.amount),
                fillPx=str(item.price), fee="-.000000573448", feeCcy="LIFE", ts=str(stamp - 500))
    owned.market._request_order_update = AsyncMock(return_value=dict(code="0", data=[detail]))
    owned.market._request_order_fills = AsyncMock(return_value=dict(code="0", data=[fill]))
    owned.market._trade_update_from_fill = MethodType(OkxExchange._trade_update_from_fill, owned.market)
    owned.market.trade_fee_schema.return_value = TradeFeeSchema()
    if recorded:
        evt = OrderFilledEvent(timestamp=(stamp - 1000) // 1000, order_id="a", trading_pair="LIFE-USDT",
                               trade_type=TradeType.BUY, order_type=OrderType.LIMIT_MAKER, price=item.price,
                               amount=item.amount, trade_fee=owned.market._trade_update_from_fill(item, fill).fee,
                               exchange_trade_id=fill["tradeId"])
        owned.recorder._did_fill_order(MarketEvent.OrderFilled.value, owned.market, evt)
    asyncio.run(owned.owner.spot_outflow.reconcile_terminal(all_orders=True))
    assert not owned.owner.spot_outflow.terminal_pending
    assert owned.owner.spot_outflow.status()["reserved_quote"] == 0
    assert owned.owner.spot_outflow.status()["recorded_net_outflow_quote"] == item.amount * item.price
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == 1


def fully_executed_buy(owned, *, commit=True, projection_clock_behind=False):
    session, _ = setup(owned, window_seconds=3600)
    item = buy(owned, session, amount=".00071681", price="69266")
    item.update_exchange_order_id("42")
    owned.recorder._did_create_order(MarketEvent.BuyOrderCreated.value, owned.market, BuyOrderCreatedEvent(
        timestamp=item.creation_timestamp, type=item.order_type, trading_pair=item.trading_pair,
        amount=item.amount, price=item.price, order_id=item.client_order_id,
        creation_timestamp=item.creation_timestamp, exchange_order_id=item.exchange_order_id))
    projection = owned.owner.spot_outflow.projection
    stamp = projection.now_ms if projection_clock_behind else int(time.time() * 1000) - 1000
    raw = dict(tradeId="1", ordId=item.exchange_order_id, instId=item.trading_pair, side="buy",
               fillSz=str(item.amount), fillPx=str(item.price), fee="-.000000573448", feeCcy="LIFE", ts=str(stamp))
    owned.market._trade_update_from_fill = MethodType(OkxExchange._trade_update_from_fill, owned.market)
    owned.market.trade_fee_schema.return_value = TradeFeeSchema()
    update = owned.market._trade_update_from_fill(item, raw)
    assert item.update_with_trade_update(update)
    item.current_state = OrderState.FILLED
    evt = OrderFilledEvent(
        timestamp=update.fill_timestamp, order_id="a", trading_pair=item.trading_pair,
        trade_type=item.trade_type, order_type=item.order_type, price=update.fill_price,
        amount=update.fill_base_amount, trade_fee=update.fee, exchange_trade_id=update.trade_id)
    if commit:
        owned.recorder._did_fill_order(MarketEvent.OrderFilled.value, owned.market, evt)
    if not projection_clock_behind:
        projection.advance(stamp + 2000)
    return item, evt


@pytest.mark.parametrize('visible', [True, False])
def test_recent_filled_buy_with_no_native_execution_has_one_bounded_visibility_retry(owned, visible):
    session, _ = setup(owned, window_seconds=3600)
    item = buy(owned, session)
    item.update_exchange_order_id('42')
    item.current_state = OrderState.FILLED
    guard = owned.owner.spot_outflow
    stamp = int(time.time() * 1000)
    detail = dict(ordId='42', clOrdId='a', instId=item.trading_pair, side='buy', sz=str(item.amount),
                  px=str(item.price), state='filled', accFillSz=str(item.amount), tdMode='cash',
                  ordType='post_only', uTime=str(stamp))
    fill = dict(tradeId='1', billId='2', ordId='42', instId=item.trading_pair, side='buy',
                fillSz=str(item.amount), fillPx=str(item.price), fee='-.2', feeCcy='USDT', ts=str(stamp - 1000))
    owned.market._request_order_update = AsyncMock(return_value=dict(code='0', data=[detail]))
    owned.market._trade_update_from_fill = MethodType(OkxExchange._trade_update_from_fill, owned.market)
    owned.market.trade_fee_schema.return_value = TradeFeeSchema()

    async def lagging_page(*args, **kwargs):
        assert 'a' in guard.terminal_pending and 'a' in guard.projection.reservations
        return dict(code='0', data=[fill] if visible and owned.market._request_order_fills.await_count == 4 else [])

    owned.market._request_order_fills = AsyncMock(side_effect=lagging_page)
    assert owned.loop.run_until_complete(guard.reconcile_terminal()) is visible
    assert owned.market._request_order_fills.await_count == 4
    assert owned.market._request_order_update.await_count == 1 + int(visible)
    if not visible:
        assert guard.terminal_reason_code() == 'spot_outflow_terminal_fill_coverage'
        assert not owned.loop.run_until_complete(guard.reconcile_terminal())
        assert owned.market._request_order_fills.await_count == 7  # Normal backoff path after the first failure.
    assert ('a' in guard.projection.reservations) is not visible
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == int(visible)


@pytest.mark.parametrize('arrival', ['first', 'ordered', 'paused', 'late', 'missing', 'conflict'])
def test_terminal_fill_history_lag_rechecks_concurrent_recorder_commit(owned, arrival):
    from hummingbot.core.okx_fill_proof import order_evidence

    item, evt = fully_executed_buy(owned, commit=False)
    guard = owned.owner.spot_outflow
    detail = dict(ordId=item.exchange_order_id, clOrdId='a', instId=item.trading_pair, side='buy',
                  sz=str(item.amount), px=str(item.price), state='filled', accFillSz=str(item.amount),
                  tdMode='cash', ordType='post_only', uTime=str(int(evt.timestamp * 1000)))
    owned.market._request_order_update = AsyncMock(return_value=dict(code='0', data=[detail]))
    reads = []

    def commit():
        owned.recorder._did_fill_order(MarketEvent.OrderFilled.value, owned.market, evt)

    async def lagging_page(*args, **kwargs):
        reads.append('a')
        assert 'a' in guard.projection.reservations
        if len(reads) == {'first': 1, 'ordered': 2, 'late': 3, 'conflict': 1}.get(arrival):
            commit()
            if arrival == 'conflict':
                order_evidence(item).unresolved_ids.add('other')
        if arrival == 'paused' and len(reads) == 2:
            asyncio.get_running_loop().call_soon(commit)
        return dict(code='0', data=[])

    owned.market._request_order_fills = AsyncMock(side_effect=lagging_page)
    complete = arrival not in ('missing', 'conflict')
    assert owned.loop.run_until_complete(guard.reconcile_terminal()) is complete
    assert len(reads) == {'first': 1, 'ordered': 2, 'paused': 2}.get(arrival, 3)
    assert ('a' in guard.terminal_pending) is not complete
    assert ('a' in guard.projection.reservations) is not complete
    if complete:
        assert guard.projection.net == item.amount * item.price
    else:
        assert guard.terminal_reason_code() == 'spot_outflow_terminal_fill_coverage'
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == int(arrival != 'missing')


@pytest.mark.parametrize('case', ['matching', 'missing_commit', 'conflict', 'changed_owner'])
def test_complete_rest_page_reuses_only_matching_concurrent_buy_commit(owned, case):
    from hummingbot.core.okx_fill_proof import order_evidence

    item, evt = fully_executed_buy(owned, commit=False)
    guard = owned.owner.spot_outflow
    stamp = str(int(evt.timestamp * 1000))
    detail = dict(ordId=item.exchange_order_id, clOrdId='a', instId=item.trading_pair, side='buy',
                  sz=str(item.amount), px=str(item.price), state='filled', accFillSz=str(item.amount),
                  tdMode='cash', ordType='post_only', uTime=stamp)
    fill = dict(tradeId='1', ordId=item.exchange_order_id, instId=item.trading_pair, side='buy',
                fillSz=str(item.amount), fillPx=str(item.price), fee='-.000000573448', feeCcy='LIFE', ts=stamp)

    async def page(*args, **kwargs):
        if case != 'missing_commit':
            owned.recorder._did_fill_order(MarketEvent.OrderFilled.value, owned.market, evt)
        if case == 'conflict':
            order_evidence(item).conflicts += 1
        if case == 'changed_owner':
            owned.owner.spot_outflow = None
        return dict(code='0', data=[fill])

    owned.market._request_order_update = AsyncMock(side_effect=[dict(code='0', data=[detail]), OSError('unavailable')])
    owned.market._request_order_fills = AsyncMock(side_effect=page)
    accepted = case == 'matching'
    assert owned.loop.run_until_complete(guard.reconcile_terminal()) is accepted
    assert owned.market._request_order_update.await_count == (1 if accepted else 2)
    assert owned.market._request_order_fills.await_count == 1
    assert ('a' in guard.terminal_pending) is not accepted
    assert ('a' in guard.projection.reservations) is not accepted
    if accepted:
        assert guard.projection.net == item.amount * item.price
        with owned.manager.get_new_session() as db:
            assert db.query(TradeFill).count() == 1


def test_committed_full_buy_avoids_rest_while_projection_clock_catches_up(owned):
    item, evt = fully_executed_buy(owned, projection_clock_behind=True)
    guard = owned.owner.spot_outflow
    initial_risk = guard.projection.reserved()
    assert initial_risk > 0 and guard.projection.net == 0
    assert guard.projection.reservations['a'].committed == 0
    detail = dict(ordId=item.exchange_order_id, clOrdId='a', instId=item.trading_pair, side='buy',
                  sz=str(item.amount), px=str(item.price), state='filled', accFillSz=str(item.amount),
                  tdMode='cash', ordType='post_only',
                  uTime=str(int(evt.timestamp * 1000)))
    owned.market._request_order_update = AsyncMock(return_value=dict(code='0', data=[detail]))
    owned.market._request_order_fills = AsyncMock(return_value=dict(code='0', data=[]))  # Lagging OKX fill history.

    assert asyncio.run(guard.reconcile_terminal())
    owned.market._request_order_update.assert_not_awaited()
    owned.market._request_order_fills.assert_not_awaited()
    assert not guard.terminal_pending and not guard.orders
    assert guard.projection.reserved() == initial_risk
    assert guard.projection.reservations['a'].terminal_amount == item.amount
    assert guard.preview(owned.market, Decimal(1), Decimal(49)) == Decimal('49.49')
    assert guard.preview(owned.market, Decimal(1), Decimal(51)) is None

    guard.projection.advance(guard.projection.now_ms + 1)
    assert not guard.projection.reservations
    assert guard.projection.net == item.amount * item.price
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == 1


@pytest.mark.parametrize('uncertain', [False, True])
def test_acked_fill_completion_batches_history_and_tracking_under_owner_fence(owned, uncertain):
    item, _ = fully_executed_buy(owned)
    item.current_state = OrderState.OPEN
    if uncertain:
        with owned.manager.get_new_session() as db, db.begin():
            db.get(SubmissionAttempt, item.client_order_id).state = 'uncertain'
    update = OrderUpdate(item.trading_pair, time.time(), OrderState.FILLED,
                         client_order_id=item.client_order_id, exchange_order_id=item.exchange_order_id)
    statements = []

    def collect(conn, cursor, statement, parameters, context, executemany):
        statements.append(' '.join(statement.split()))

    event.listen(owned.engine, 'before_cursor_execute', collect)
    try:
        owned.loop.run_until_complete(owned.market._order_tracker._persist_order_update(owned.recorder, item, update))
    finally:
        event.remove(owned.engine, 'before_cursor_execute', collect)
    with owned.manager.get_new_session() as db:
        assert db.get(Order, item.client_order_id).last_status == 'BuyOrderCompleted'
        assert db.query(OrderStatus).filter_by(order_id=item.client_order_id, status='BuyOrderCompleted').count() == 1
        assert db.get(SubmissionAttempt, item.client_order_id).state == ('uncertain' if uncertain else 'terminal')
        assert db.query(MarketState).one().saved_state[item.client_order_id] == item.to_json()
    # Locked owner/order read, order update, batched observations and final fence.
    assert len(statements) <= 4, [sql[:90] for sql in statements]
    assert all('SELECT 1 FROM pg_locks' in sql for sql in (statements[0], statements[-1]))


def test_completion_batch_rollback_keeps_ack_and_tracker(owned, monkeypatch):
    item, _ = fully_executed_buy(owned)
    item.current_state = OrderState.OPEN
    update = OrderUpdate(item.trading_pair, time.time(), OrderState.FILLED,
                         client_order_id=item.client_order_id, exchange_order_id=item.exchange_order_id)

    def durable_state():
        with owned.manager.get_new_session() as db:
            return (db.get(Order, item.client_order_id).last_status, db.get(SubmissionAttempt, item.client_order_id).state,
                    db.query(OrderStatus).count(), db.query(MarketState).one().saved_state)

    before = durable_state()
    write = owned.recorder._write_acknowledgement_observations

    def fail_after_write(*args, **kwargs):
        write(*args, **kwargs)
        raise RuntimeError('rollback after terminal checkpoint')

    monkeypatch.setattr(owned.recorder, '_write_acknowledgement_observations', fail_after_write)
    with pytest.raises(RuntimeError, match='rollback after terminal checkpoint'):
        owned.loop.run_until_complete(owned.market._order_tracker._persist_order_update(owned.recorder, item, update))
    assert item.current_state == OrderState.OPEN
    assert durable_state() == before


def test_native_terminal_wakes_outflow_after_terminal_commit(owned):
    item, _ = fully_executed_buy(owned)
    item.current_state = OrderState.OPEN
    guard = owned.owner.spot_outflow
    observations = []

    def notify(*, terminal_guard):
        assert terminal_guard is guard and item.current_state is OrderState.FILLED
        with owned.manager.get_new_session() as db:
            observations.append(db.get(Order, item.client_order_id).last_status)

    guard._on_terminal_pending = notify
    update = OrderUpdate(item.trading_pair, time.time(), OrderState.FILLED,
                         client_order_id=item.client_order_id, exchange_order_id=item.exchange_order_id)
    tracker = owned.market._order_tracker
    owned.loop.run_until_complete(tracker._persist_order_update(owned.recorder, item, update))
    assert observations == ['BuyOrderCompleted']
    assert set(guard.terminal_pending) == {item.client_order_id}


@pytest.mark.parametrize('handoff', [False, True])
def test_fully_committed_native_fill_can_finish_profile_handoff_when_redundant_rest_is_unavailable(owned, handoff):
    """A complete native execution plus its committed recorder receipt is positive proof."""
    item, _ = fully_executed_buy(owned)
    owned.market._request_order_update = AsyncMock(side_effect=OSError("Read-only exchange lookup temporarily unavailable"))
    if handoff:
        # A completed native order has left the live tracker. Its guard still
        # retains the execution and committed receipt across profile cleanup.
        owned.market.in_flight_orders.pop(item.client_order_id)
        core = SimpleNamespace(strategy=None, trade_fill_db=owned.manager, KILL_TIMEOUT=1)

        async def shutdown(**kwargs):
            await core.after_order_cancellation()
            return True

        core.shutdown = shutdown
        generation = owned.owner.generation
        assert owned.loop.run_until_complete(owned.owner.shutdown_core(core, timeout=1))
        assert owned.owner.generation == generation
        assert not owned.store.read()['recovery_state'].get('shutdown_incomplete')
    else:
        asyncio.run(owned.owner.spot_outflow.reconcile_terminal(all_orders=True))
    assert not owned.owner.spot_outflow.terminal_pending and not owned.owner.spot_outflow.orders
    assert owned.owner.spot_outflow.status()["reserved_quote"] == 0
    assert owned.owner.spot_outflow.status()["recorded_net_outflow_quote"] == item.amount * item.price
    owned.market._request_order_update.assert_not_awaited()
    with owned.manager.get_new_session() as db:
        assert db.query(TradeFill).count() == 1
    assert not owned.store.read()["recovery_state"].get("halt")


def test_native_execution_without_commit_receipt_keeps_terminal_and_buy_fence(owned):
    item, evt = fully_executed_buy(owned, commit=False)

    def fail_commit(connection):
        if connection is not owned.owner.connection:
            raise OSError("Injected COMMIT failure")
    event.listen(owned.engine, 'commit', fail_commit)
    try:
        with pytest.raises(OSError, match='COMMIT failure'):
            owned.recorder._did_fill_order(MarketEvent.OrderFilled.value, owned.market, evt)
    finally:
        event.remove(owned.engine, 'commit', fail_commit)
    owned.market._request_order_update = AsyncMock(side_effect=OSError('SECRET-CANARY'))
    owned.market._request_order_fills = AsyncMock(return_value={'code': '0', 'data': []})
    with pytest.raises(SubmissionBlocked, match='terminal fill reconciliation is incomplete'):
        asyncio.run(owned.owner.spot_outflow.reconcile_terminal(all_orders=True))
    assert set(owned.owner.spot_outflow.terminal_pending) == {'a'}
    assert owned.owner.spot_outflow.projection.reservations['a'].committed == 0
    with owned.engine.connect() as db:
        assert db.scalar(text('SELECT count(*) FROM trade_fills')) == 0


def test_lost_owner_cannot_accept_a_committed_full_fill_proof(owned):
    from hummingbot.core.bot_ownership import OwnershipLost
    item, _ = fully_executed_buy(owned)
    owned.owner.release()
    with pytest.raises(OwnershipLost):
        asyncio.run(owned.owner.spot_outflow.reconcile_terminal(all_orders=True))
    assert set(owned.owner.spot_outflow.terminal_pending) == {'a'}
    assert 'a' in owned.owner.spot_outflow.projection.reservations


@pytest.mark.parametrize('conflict', [False, True])
def test_late_commit_can_replace_unavailable_rest_only_if_observations_agree(owned, conflict):
    item, evt = fully_executed_buy(owned, commit=False)
    guard = owned.owner.spot_outflow
    ready = asyncio.Event()

    async def status(order):
        await ready.wait()
        raise OSError('status unavailable')

    async def fills(order, **kwargs):
        ready.set()
        return dict(code='0', data=[dict(
            tradeId='other' if conflict else '1', ordId=item.exchange_order_id, instId=item.trading_pair, side='buy',
            fillSz=str(item.amount), fillPx=str(item.price), fee='-.000000573448', feeCcy='LIFE',
            ts=str(int(evt.timestamp * 1000)))])

    owned.market._request_order_update = AsyncMock(side_effect=status)
    owned.market._request_order_fills = AsyncMock(side_effect=fills)
    assert not owned.loop.run_until_complete(guard.reconcile_terminal())
    owned.recorder._did_fill_order(MarketEvent.OrderFilled.value, owned.market, evt)
    assert owned.loop.run_until_complete(guard.reconcile_terminal()) is not conflict
    assert (item.client_order_id in guard.terminal_pending) is conflict
    assert owned.market._request_order_update.await_count == (2 if conflict else 1)


def test_outflow_reservation_requires_exact_maker_payload(owned):
    session, _ = setup(owned)
    buy(owned, session)
    row = owned.owner.check_owner()
    data = dict(clOrdId="a", instId="LIFE-USDT", side="buy", sz="5", px="10", tdMode="cash")
    for changed in ({}, {'ordType': 'market'}, {'ordType': 'post_only', 'attachAlgoOrds': []}):
        with pytest.raises(SubmissionBlocked, match="terms changed"):
            owned.owner.spot_outflow.authorize({**data, **changed}, row)
    assert 'a' not in owned.owner.sent_intents


@pytest.mark.parametrize('change,reason', [
    ('lost', 'spot_outflow reservation is missing'),
    ('guard', 'admission policy changed'),
    ('fee', 'spot_outflow_fee_allowance_insufficient'),
    ('late_cost', 'spot_outflow_limit'),
])
def test_spot_outflow_dispatch_only_verifies_existing_reservation(owned, monkeypatch, change, reason):
    session, _ = setup(owned)
    order = buy(owned, session)
    guard = owned.owner.spot_outflow
    projection = guard.projection
    commit = owned.owner._record_send_attempt

    async def interrupt(*args, **kwargs):
        await commit(*args, **kwargs)
        if change == 'lost':
            projection.release_unsent(order.client_order_id)
        elif change == 'guard':
            owned.owner.spot_outflow = None
        elif change == 'fee':
            owned.market.get_fee.return_value = AddedToCostTradeFee(percent=Decimal('.2'))
        else:
            projection.net = projection.config.max_net_outflow_quote

    monkeypatch.setattr(owned.owner, '_record_send_attempt', interrupt)
    with pytest.raises(SubmissionBlocked, match=reason):
        asyncio.run(owned.owner.authorize_rest(spot_order_request(order)))
    assert order.client_order_id in owned.owner.sent_intents
    assert (order.client_order_id in projection.reservations) is (change != 'lost')


@pytest.mark.parametrize('case', [
    'rest_first', 'late_page', 'pending', 'pending_during_read', 'busy', 'replaced', 'stopping', 'changed', 'missing_fill',
    'unconfirmed', 'prior_conflict', 'tracker_deferred',
])
def test_outflow_full_proof_finishes_pending_native_buy_without_waiting_for_next_poll(owned, case, caplog):
    """A complete signed proof may race or follow the native terminal update."""
    from test.hummingbot.cli.test_service_availability import host

    from hummingbot.core.okx_fill_proof import order_evidence

    caplog.set_level('INFO', logger='hummingbot.core.spot_outflow_guard')
    order, event = fully_executed_buy(owned)
    order.current_state = OrderState.OPEN
    order._managed_recovery_order = True
    if case not in ('rest_first', 'late_page'):
        order._terminal_proof_pending = case not in ('pending', 'pending_during_read')
    order._terminal_proof_active = case == 'busy'
    tracker = owned.market._order_tracker
    tracker.start_tracking_order(order)
    if case == 'tracker_deferred':
        tracker.process_order_update = AsyncMock()
    if case == 'prior_conflict':
        order_evidence(order).conflicts += 1
    guard = owned.owner.spot_outflow
    service = host()
    service.owner, service.running = owned.owner, True
    guard._on_terminal_pending = service.poll_outflow
    controller = MagicMock()
    service._mm_controllers = lambda: [controller]
    detail = dict(ordId=order.exchange_order_id, clOrdId='a', instId=order.trading_pair, side='buy',
                  sz=str(order.amount), px=str(order.price), state='filled', accFillSz=str(order.amount),
                  tdMode='cash', ordType='post_only', uTime=str(int(time.time() * 1000)))
    fill = dict(tradeId='1', billId='2', ordId='42', instId=order.trading_pair, side='buy',
                fillSz=str(order.amount), fillPx=str(order.price), fee='-.000000573448', feeCcy='LIFE',
                ts=str(int(event.timestamp * 1000)))
    owned.market._order_update_from_data = MethodType(OkxExchange._order_update_from_data, owned.market)
    statuses = []

    async def status(tracked):
        statuses.append(tracked)
        if len(statuses) == 2:
            if case == 'pending_during_read':
                order._terminal_proof_pending = True
            if case == 'unconfirmed':
                owned.owner.sent_intents.add(order.client_order_id)
            if case == 'replaced':
                tracker.start_tracking_order(InFlightOrder.from_json(order.to_json()))
            if case == 'stopping':
                owned.owner.allow_new_orders = False
            if case == 'changed':
                return dict(code='0', data=[dict(detail, uTime=str(int(detail['uTime']) + 1))])
        return dict(code='0', data=[detail])

    owned.market._request_order_update = status
    owned.market._request_order_fills = AsyncMock(return_value=dict(code='0', data=[] if case == 'missing_fill' else [fill]))

    if case == 'late_page':
        owned.market._request_order_fills.side_effect = [dict(code='0', data=[])] * 3 + [dict(code='0', data=[fill])]

    async def run():
        if case == 'pending':
            # The native FILLED update arrived before its durable read could succeed.
            update = owned.market._order_update_from_data(order, detail)
            with patch.object(owned.owner.automatic_recovery, '_read_durable_fills', side_effect=IOError('read interrupted')):
                await tracker.process_order_update(update)
            assert order._terminal_proof_pending and order.current_state == OrderState.OPEN
        service.poll_outflow()
        await service.outflow_task
        if case == 'missing_fill':
            assert owned.market._request_order_fills.await_count == 4
            assert service._outflow_retry_at > time.monotonic()
            assert not await guard.reconcile_terminal()
            assert owned.market._request_order_fills.await_count == 7
        if case in ('pending', 'rest_first', 'late_page'):
            update = owned.market._order_update_from_data(order, detail)
            assert order.current_state == OrderState.FILLED
            await tracker.process_order_update(update)  # A late poll must not settle the order twice.

    owned.loop.run_until_complete(run())
    if case in ('pending', 'pending_during_read', 'rest_first', 'late_page'):
        assert order.current_state == OrderState.FILLED and not getattr(order, '_terminal_proof_pending', False)
        assert len([r for r in caplog.records if hasattr(r, 'proof_apply_us') and r.reason_code == 'verified']) == 1
        assert not guard.terminal_pending and not guard.projection.reservations
        assert guard.projection.net == order.amount * order.price
        assert service._outflow_retry_at == 0
        assert statuses == [order, order] and owned.market._request_order_fills.await_count == (4 if case == 'late_page' else 1)
        controller.notify_spot_outflow_ready.assert_called_once_with(order.trading_pair)
        with owned.manager.get_new_session() as db:
            assert db.get(Order, 'a').last_status == 'BuyOrderCompleted'
            assert db.query(OrderStatus).filter_by(order_id='a', status='BuyOrderCompleted').count() == 1
            assert db.query(TradeFill).count() == 1
    else:
        assert order.current_state == OrderState.OPEN
        assert 'a' in guard.terminal_pending and 'a' in guard.projection.reservations
        controller.notify_spot_outflow_ready.assert_not_called()
        if case == 'tracker_deferred':
            tracker.process_order_update.assert_awaited_once()


@pytest.mark.parametrize('case', ['late', 'during', 'recording', 'conflict', 'uncommitted', 'stopping', 'offline'])
def test_committed_buy_wakes_only_local_proof_after_history_lag(owned, case):
    from test.hummingbot.cli.test_service_availability import host

    from hummingbot.core.okx_fill_proof import order_evidence

    order, event = fully_executed_buy(owned, commit=case != 'uncommitted')
    order.current_state = OrderState.OPEN
    assert order.is_done and order.is_open
    guard = owned.owner.spot_outflow
    service = host()
    service.owner = owned.owner
    service.running = True
    controller = MagicMock()
    service._mm_controllers = lambda: [controller]
    guard._on_terminal_pending = service.poll_outflow
    native = OrderUpdate(order.trading_pair, time.time(), OrderState.FILLED,
                         client_order_id=order.client_order_id, exchange_order_id=order.exchange_order_id)
    detail = dict(ordId=order.exchange_order_id, clOrdId='a', instId=order.trading_pair, side='buy',
                  sz=str(order.amount), px=str(order.price), state='filled', accFillSz=str(order.amount),
                  tdMode='cash', ordType='post_only', uTime=str(int(event.timestamp * 1000)))
    fill = dict(tradeId='1', billId='2', ordId='42', instId=order.trading_pair, side='buy',
                fillSz=str(order.amount), fillPx=str(order.price), fee='-.000000573448', feeCcy='LIFE',
                ts=detail['uTime'])
    owned.market._request_order_update = AsyncMock(return_value=dict(code='0', data=[detail]))
    owned.market._request_order_fills = AsyncMock(return_value=dict(code='0', data=[]))
    if case == 'recording':
        order._managed_recovery_order = True
        owned.market._request_order_fills.return_value['data'].append(fill)
        owned.market._order_update_from_data.return_value = native
    if case == 'offline':
        owned.market._request_order_update.side_effect = OSError('offline')

    async def commit():
        await owned.market._order_tracker._persist_order_update(owned.recorder, order, native)

    original = guard._confirm

    async def lagging(identity):
        try:
            return await original(identity)
        finally:
            if case == 'during':
                await commit()

    async def run():
        guard._confirm = AsyncMock(side_effect=lagging)
        service.poll_outflow()
        await service.outflow_task
        if case != 'during':
            assert service._outflow_retry_at > time.monotonic()
            stage = {'recording': 'recording', 'offline': 'order_read'}.get(case, 'fill_coverage')
            assert guard.terminal_stages['a'] == stage
            assert 'a' in guard.projection.reservations
            if case == 'conflict':
                order_evidence(order).unresolved_ids.add('other')
            if case == 'stopping':
                service.stop.set()
            await commit()
            await service.outflow_task
        guard._confirm.assert_awaited_once_with('a')
        if case in ('during', 'late', 'recording'):
            assert not guard.terminal_pending and not guard.projection.reservations
            assert guard.projection.net == order.amount * order.price
            assert service._outflow_retry_at == 0
            controller.notify_spot_outflow_ready.assert_called_once_with(order.trading_pair)
        else:
            assert 'a' in guard.terminal_pending and 'a' in guard.projection.reservations
            controller.notify_spot_outflow_ready.assert_not_called()

    owned.loop.run_until_complete(run())
