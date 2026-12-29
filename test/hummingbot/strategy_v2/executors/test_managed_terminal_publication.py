"""Native terminal financial application cannot wait for an unrelated clock tick."""
import asyncio
from copy import copy
from decimal import Decimal
from test.hummingbot.strategy_v2.executors.test_terminal_order_checkpoint import closing_quote
from test.hummingbot.strategy_v2.executors.test_terminal_position_checkpoint import fill, setup_checkpoint
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.test_support.mock_paper_exchange import MockPaperExchange
from hummingbot.core import order_submission_guard
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.event.events import MarketOrderFailureEvent
from hummingbot.core.order_submission_guard import current_executor_scope, current_session_scope, session_order_scope
from hummingbot.strategy.strategy_v2_base import StrategyV2Base
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import CloseType, TrackedOrder
from hummingbot.strategy_v2.utils.perpetual_reduction import HedgeCostBasis


@pytest_asyncio.fixture
async def report_timer(monkeypatch):
    """Drive only the strategy's coalescing timer, preserving cancellation and callback context."""
    loop = asyncio.get_running_loop()
    call_later = loop.call_later
    timers = []

    def schedule(delay, callback, *args, **kwargs):
        if getattr(callback, '__func__', None) is not StrategyV2Base._publish_managed_terminal_reports:
            return call_later(delay, callback, *args, **kwargs)
        handle = asyncio.Handle(callback, args, loop, **kwargs)
        timers.append((delay, handle, callback, args, kwargs['context']))
        return handle

    def fire(strategy, *, cancelled=False):
        # A busy loop can run the report and a wait_for timeout in the same turn.
        # Check the requested delay and the actual publication independently.
        (delay, handle, callback, args, context), = timers
        assert callback == strategy._publish_managed_terminal_reports
        assert delay == strategy.MANAGED_REPORT_COALESCE_SECONDS
        assert handle.cancelled() is cancelled
        if not cancelled:
            assert strategy._managed_report_handle is handle
            context.run(callback, *args)
        assert strategy._managed_report_handle is None

    monkeypatch.setattr(loop, 'call_later', schedule)
    return fire


@pytest_asyncio.fixture
async def native_publication(monkeypatch):
    made = []

    def create(side=TradeType.BUY, *, entry=False):
        if entry:
            orchestrator, executor, order, recorder = setup_checkpoint(monkeypatch)
            executor.config = executor.config.model_copy(update={
                'mm_session_id': 'entry-session', 'mm_generation': 1, 'side': side})
            order.trade_type = side
        else:
            orchestrator, executor, order, recorder = closing_quote(monkeypatch, side)
        with patch('hummingbot.strategy.strategy_v2_base._get_executor_orchestrator_class', return_value=MagicMock()):
            strategy = StrategyV2Base({'okx_perpetual': MockPaperExchange()})
        strategy.market_data_provider = executor._strategy.market_data_provider
        strategy.connectors = executor._strategy.connectors
        strategy.config = executor._strategy.config
        strategy.executor_orchestrator = orchestrator
        orchestrator.strategy = strategy
        executor._strategy = strategy
        executor.get_in_flight_order = lambda *args: order
        controller = SimpleNamespace(config=executor.config, executors_update_event=asyncio.Event(),
                                     stop=MagicMock(), wait_closed=AsyncMock())
        strategy.controllers = {'maker': controller}
        recorder.durable_position_checkpoints = True
        recorder.applied_position_executors.return_value = set()
        if not entry:
            held = orchestrator.positions_held['maker'][0]
            held._reduction_basis = HedgeCostBasis(held.side, Decimal('1'), Decimal('.1'), Decimal('.001'))
        monkeypatch.setattr(MarketsRecorder, '_shared_instance', recorder)
        made.append(strategy)
        return strategy, orchestrator, executor, order, recorder, controller

    yield create
    for strategy in made:
        handle = getattr(strategy, '_managed_report_handle', None)
        if handle is not None:
            handle.cancel()
        strategy.listen_to_executor_actions_task.cancel()
        await asyncio.gather(strategy.listen_to_executor_actions_task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('proof', ['unsent', 'venue_rejected', 'unproven', 'pending_intent', 'sent_intent', 'partial_fill'])
@pytest.mark.parametrize('reason,kind', [('spread_policy_quote_rejected', 'QuoteRefreshRequired'),
                                         ('account_balance_unavailable', 'MarketDataOrderWait'),
                                         ('guard_recovering', 'MarketDataOrderWait')])
async def test_managed_reprice_without_exposure_publishes_on_next_loop_turn(native_publication, monkeypatch, proof, reason, kind):
    strategy, orchestrator, executor, order, recorder, controller = native_publication(TradeType.SELL, entry=True)
    if kind == 'MarketDataOrderWait':
        executor.config = executor.config.model_copy(update={'connector_name': 'okx'})
        strategy.connectors['okx'] = strategy.connectors['okx_perpetual']
    order.current_state = OrderState.FAILED
    order.exchange_order_id = None
    if proof == 'partial_fill':
        fill(order, 'partial', '.2')
    # Executors share connector events. A fill on a peer does not belong to
    # this executor and must not defer the proven rejection's report.
    executor.process_order_completed_event(None, None, SimpleNamespace(order_id='peer', base_asset_amount=Decimal('1')))
    owner = SimpleNamespace(
        unsent_rejections={} if proof in ('unproven', 'venue_rejected') else {order.client_order_id: order},
        exchange_rejections={order.client_order_id: order} if proof == 'venue_rejected' else {},
        active_intents={order.client_order_id} if proof == 'pending_intent' else set(),
        sent_intents={order.client_order_id} if proof == 'sent_intent' else set(), lost=False)
    monkeypatch.setattr(order_submission_guard, '_guard', owner)
    monkeypatch.setattr(order_submission_guard, 'postgres_requested', lambda: True)
    strategy.MANAGED_REPORT_COALESCE_SECONDS = 60  # A pending periodic publication cannot hide the fast path.
    with session_order_scope('obsolete-order-scope', 1, executor=executor):
        strategy._queue_managed_executor_report(executor)
        executor.process_order_failed_event(None, None, MarketOrderFailureEvent(
            100, order.client_order_id, OrderType.LIMIT_MAKER, reason, kind))
    assert not controller.executors_update_event.is_set()
    await asyncio.sleep(0)
    if proof in ('unsent', 'venue_rejected') and reason != 'guard_recovering':
        assert controller.executors_update_event.is_set()
        assert executor.is_closed and executor.close_type == CloseType.EARLY_STOP
        assert controller.executors_info[0].is_done and not orchestrator.positions_held['maker']
        recorder.checkpoint_held_positions.assert_not_called()
    else:
        assert not controller.executors_update_event.is_set()
        assert executor.status == RunnableStatus.SHUTTING_DOWN and executor.close_type == CloseType.POSITION_HOLD


@pytest.mark.asyncio
@pytest.mark.parametrize('prior_proven', [True, False])
async def test_reprice_after_an_earlier_rejection_only_uses_fast_path_with_both_proofs(native_publication, monkeypatch, prior_proven):
    strategy, orchestrator, executor, first, recorder, controller = native_publication(entry=True)
    first.exchange_order_id, first.current_state = None, OrderState.FAILED
    rejected = copy(first)
    rejected.client_order_id = 'second-entry'
    proofs = {rejected.client_order_id: rejected}
    if prior_proven:
        proofs[first.client_order_id] = first
    owner = SimpleNamespace(unsent_rejections=proofs, exchange_rejections={}, active_intents=set(), sent_intents=set(), lost=False)
    monkeypatch.setattr(order_submission_guard, '_guard', owner)
    monkeypatch.setattr(order_submission_guard, 'postgres_requested', lambda: True)
    strategy.MANAGED_REPORT_COALESCE_SECONDS = 60

    executor.process_order_failed_event(None, None, MarketOrderFailureEvent(
        100, first.client_order_id, OrderType.LIMIT_MAKER, 'position_checkpoint_pending', 'MarketReadinessBlocked'))
    assert executor.status == RunnableStatus.RUNNING and len(executor._failed_orders) == 1
    executor._open_order = TrackedOrder(rejected.client_order_id)
    executor._open_order.order = rejected
    executor.process_order_failed_event(None, None, MarketOrderFailureEvent(
        101, rejected.client_order_id, OrderType.LIMIT_MAKER, 'spread_policy_quote_rejected', 'QuoteRefreshRequired'))
    await asyncio.sleep(0)
    if prior_proven:
        assert controller.executors_update_event.is_set() and executor.is_closed
        assert not orchestrator.positions_held['maker']
        recorder.checkpoint_held_positions.assert_not_called()
    else:
        assert executor.status == RunnableStatus.SHUTTING_DOWN and executor.close_type == CloseType.POSITION_HOLD
        assert not controller.executors_update_event.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
async def test_native_cancel_applies_partial_then_publishes_without_clock_tick(native_publication, report_timer, side):
    strategy, orchestrator, executor, order, recorder, controller = native_publication(side)
    fill(order, 'partial', '.2')
    order.current_state = OrderState.CANCELED

    def commit(*args, **kwargs):
        assert not controller.executors_update_event.is_set()
        assert executor.config.id not in orchestrator.executors_ids_position_held

    recorder.checkpoint_held_positions.side_effect = commit
    executor.process_order_canceled_event(None, None, SimpleNamespace(order_id=order.client_order_id))
    await executor.control_shutdown_process()
    assert not controller.executors_update_event.is_set()  # Never publish inside a native callback.
    report_timer(strategy)
    assert controller.executors_update_event.is_set()
    recorder.checkpoint_held_positions.assert_called_once()
    assert executor.config.id in orchestrator.executors_ids_position_held
    assert abs(orchestrator.positions_held['maker'][0].net_amount_base) == Decimal('.8')
    assert orchestrator.positions_held['maker'][0].reduction_basis.amount == Decimal('.8')
    assert controller.executors_info[0].is_done
    assert not strategy.controller_reports_error


@pytest.mark.asyncio
async def test_failed_commit_does_not_publish_or_release_and_periodic_retry_remains(native_publication, report_timer):
    strategy, orchestrator, executor, order, recorder, controller = native_publication()
    fill(order, 'partial', '.2')
    order.current_state = OrderState.CANCELED
    recorder.checkpoint_held_positions.side_effect = RuntimeError('commit unavailable')
    executor.process_order_canceled_event(None, None, SimpleNamespace(order_id=order.client_order_id))
    await executor.control_shutdown_process()
    report_timer(strategy)
    assert strategy.controller_reports_error == 'RuntimeError'
    assert not controller.executors_update_event.is_set()
    assert abs(orchestrator.positions_held['maker'][0].net_amount_base) == 1
    assert executor.config.id not in orchestrator.executors_ids_position_held
    recorder.checkpoint_held_positions.side_effect = None
    strategy.update_executors_info()  # The unchanged periodic report is still a retry path.
    assert controller.executors_update_event.is_set()
    assert abs(orchestrator.positions_held['maker'][0].net_amount_base) == Decimal('.8')
    assert recorder.checkpoint_held_positions.call_count == 2


@pytest.mark.asyncio
async def test_immediate_burst_promotes_one_timer_without_requeueing_or_delaying_it(native_publication):
    strategy, _, executor, _, _, controller = native_publication()
    strategy.update_executors_info = MagicMock()
    strategy._queue_managed_executor_report(executor)
    delayed = strategy._managed_report_handle
    strategy._queue_managed_executor_report(executor, immediate=True)
    first = strategy._managed_report_handle
    assert delayed.cancelled()
    for _ in range(100):
        strategy._queue_managed_executor_report(executor, immediate=True)
    assert strategy._managed_report_handle is first and not first.cancelled()
    await asyncio.sleep(0)
    strategy.update_executors_info.assert_called_once()
    strategy._queue_managed_executor_report(executor, immediate=True)
    controller.config = controller.config.model_copy(update={'mm_generation': 2})
    await asyncio.sleep(0)
    strategy.update_executors_info.assert_called_once()


@pytest.mark.asyncio
async def test_burst_coalesces_and_foreign_generation_does_not_publish(native_publication, report_timer):
    strategy, _, executor, _, _, controller = native_publication()
    strategy.update_executors_info = MagicMock()
    executor.stop()
    for _ in range(100):
        strategy.notify_executor_terminated(executor)
        await asyncio.sleep(0)
    strategy.update_executors_info.assert_not_called()
    report_timer(strategy)
    strategy.update_executors_info.assert_called_once()

    controller.config = controller.config.model_copy(update={'mm_generation': 2})
    strategy.notify_executor_terminated(executor)
    assert strategy._managed_report_handle is None
    strategy.update_executors_info.assert_called_once()


@pytest.mark.asyncio
async def test_shutdown_discards_a_queued_publication(native_publication):
    strategy, orchestrator, executor, _, _, _ = native_publication()
    strategy.update_executors_info = MagicMock()
    strategy.market_data_provider.wait_closed = AsyncMock()
    orchestrator.stop = AsyncMock()
    strategy.connectors = {}
    executor.stop()
    await strategy.on_stop()
    await asyncio.sleep(0)
    strategy.update_executors_info.assert_not_called()
    assert strategy._managed_report_handle is None


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['live', 'unmanaged', 'removed', 'superseded'])
async def test_only_resident_terminal_current_managed_scope_can_wake(native_publication, report_timer, change):
    strategy, orchestrator, executor, _, _, controller = native_publication()
    strategy.update_executors_info = MagicMock()
    if change == 'unmanaged':
        executor.config = executor.config.model_copy(update={'mm_session_id': None, 'mm_generation': None})
    if change == 'removed':
        orchestrator.active_executors['maker'] = []
    if change != 'live':
        executor.stop()
    if change == 'superseded':
        controller.config = controller.config.model_copy(update={'mm_generation': 2})
    strategy.notify_executor_terminated(executor)
    if change == 'superseded':
        report_timer(strategy)
    else:
        assert strategy._managed_report_handle is None
    strategy.update_executors_info.assert_not_called()


@pytest.mark.asyncio
async def test_regular_report_consumes_pending_terminal_notification(native_publication, report_timer):
    strategy, orchestrator, executor, order, recorder, controller = native_publication()
    original = orchestrator.get_all_reports
    orchestrator.get_all_reports = MagicMock(wraps=original)
    fill(order, 'partial', '.2')
    order.current_state = OrderState.CANCELED
    executor.process_order_canceled_event(None, None, SimpleNamespace(order_id=order.client_order_id))
    await executor.control_shutdown_process()
    strategy.update_executors_info()
    report_timer(strategy, cancelled=True)
    orchestrator.get_all_reports.assert_called_once()
    recorder.checkpoint_held_positions.assert_called_once()
    assert controller.executors_update_event.is_set()


@pytest.mark.asyncio
async def test_deferred_publication_cannot_inherit_a_retired_order_authority(native_publication, report_timer):
    strategy, _, executor, _, _, _ = native_publication()
    seen = []
    strategy.update_executors_info = lambda: seen.append((current_session_scope(), current_executor_scope()))
    with session_order_scope('retiring-session', 1, executor=executor):
        executor.stop()
    report_timer(strategy)
    assert seen == [(None, None)]


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
async def test_completed_entry_publishes_fill_without_clock_or_releasing_its_level(native_publication, report_timer, side):
    strategy, orchestrator, executor, order, recorder, controller = native_publication(side, entry=True)
    fill(order, 'full', '1')
    order.current_state = OrderState.FILLED
    executor.process_order_completed_event(None, None, SimpleNamespace(
        order_id=order.client_order_id, base_asset_amount=order.amount))
    assert strategy._managed_report_handle is not None
    assert not controller.executors_update_event.is_set()
    report_timer(strategy)
    assert controller.executors_update_event.is_set()
    assert controller.executors_info[0].custom_info['entry_order_filled'] is True
    # Reporting is not a handoff: fresh-account and financial gates still own it.
    assert executor.is_active and not executor.is_closed
    assert not orchestrator.positions_held['maker']
    recorder.checkpoint_held_positions.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['partial', 'flag_without_fills', 'foreign', 'unmanaged', 'removed', 'superseded', 'stopping'])
async def test_entry_notification_cannot_publish_unproven_or_retired_scope(native_publication, case):
    strategy, orchestrator, executor, order, _, controller = native_publication(entry=True)
    if case != 'flag_without_fills':
        fill(order, 'fill', '.2' if case == 'partial' else '1')
    order.current_state = OrderState.FILLED
    if case == 'unmanaged':
        executor.config = executor.config.model_copy(update={'mm_session_id': None})
    elif case == 'removed':
        orchestrator.active_executors['maker'] = []
    elif case == 'superseded':
        controller.config = controller.config.model_copy(update={'mm_generation': 2})
    elif case == 'stopping':
        strategy._is_stop_triggered = True
    executor.process_order_completed_event(None, None, SimpleNamespace(
        order_id='foreign' if case == 'foreign' else order.client_order_id, base_asset_amount=order.amount))
    assert strategy._managed_report_handle is None
    assert not controller.executors_update_event.is_set()
    assert executor.is_active


@pytest.mark.asyncio
async def test_entry_notifications_coalesce_and_do_not_inherit_order_authority(native_publication, report_timer):
    strategy, _, executor, order, _, _ = native_publication(entry=True)
    fill(order, 'full', '1')
    order.current_state = OrderState.FILLED
    seen = []
    strategy.update_executors_info = lambda: seen.append((current_session_scope(), current_executor_scope()))
    with session_order_scope('entry-session', 1, executor=executor):
        for _ in range(20):
            executor.process_order_completed_event(None, None, SimpleNamespace(
                order_id=order.client_order_id, base_asset_amount=order.amount))
    assert strategy._managed_report_handle is not None
    report_timer(strategy)
    assert seen == [(None, None)]


@pytest.mark.asyncio
@pytest.mark.parametrize('intervention', ['periodic', 'stopping', 'superseded'])
async def test_queued_entry_publication_respects_periodic_report_and_scope_change(native_publication, report_timer, intervention):
    strategy, orchestrator, executor, order, _, controller = native_publication(entry=True)
    original = orchestrator.get_all_reports
    orchestrator.get_all_reports = MagicMock(wraps=original)
    fill(order, 'full', '1')
    order.current_state = OrderState.FILLED
    executor.process_order_completed_event(None, None, SimpleNamespace(
        order_id=order.client_order_id, base_asset_amount=order.amount))
    assert strategy._managed_report_handle is not None
    if intervention == 'periodic':
        strategy.update_executors_info()
    elif intervention == 'stopping':
        strategy._is_stop_triggered = True
    else:
        controller.config = controller.config.model_copy(update={'mm_generation': 2})
    report_timer(strategy, cancelled=intervention == 'periodic')
    assert orchestrator.get_all_reports.call_count == (1 if intervention == 'periodic' else 0)
    assert controller.executors_update_event.is_set() == (intervention == 'periodic')
    assert executor.is_active and not orchestrator.positions_held['maker']


@pytest.mark.asyncio
async def test_entry_report_failure_reserves_level_and_recovers_on_regular_clock(native_publication, report_timer):
    strategy, orchestrator, executor, order, _, controller = native_publication(entry=True)
    original = orchestrator.get_all_reports
    orchestrator.get_all_reports = MagicMock(side_effect=RuntimeError('report unavailable'))
    fill(order, 'full', '1')
    order.current_state = OrderState.FILLED
    executor.process_order_completed_event(None, None, SimpleNamespace(
        order_id=order.client_order_id, base_asset_amount=order.amount))
    report_timer(strategy)
    orchestrator.get_all_reports.assert_called_once()
    assert strategy.controller_reports_error == 'RuntimeError'
    assert not controller.executors_update_event.is_set()
    assert executor.is_active and not orchestrator.positions_held['maker']
    orchestrator.get_all_reports = original
    strategy.update_executors_info()
    assert strategy.controller_reports_error is None
    assert controller.executors_update_event.is_set() and executor.is_active
