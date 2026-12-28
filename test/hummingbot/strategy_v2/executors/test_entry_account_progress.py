"""A later native cash observation must re-evaluate a covered filled entry."""
import asyncio
from decimal import Decimal
from test.hummingbot.strategy_v2.executors.test_terminal_position_checkpoint import fill, setup_checkpoint
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from controllers.market_making.life_mm import LifeMMController
from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
from hummingbot.connector.okx_account_observations import apply_private_account_update
from hummingbot.core import engine_diagnostics
from hummingbot.core.balance_verifier import BalanceVerifier
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.strategy.strategy_v2_base import StrategyV2Base, StrategyV2ConfigBase


@pytest_asyncio.fixture
async def entry_account(monkeypatch):
    orchestrator, executor, order, recorder = setup_checkpoint(monkeypatch)
    old_strategy = executor._strategy
    executor.config = executor.config.model_copy(update={
        'connector_name': 'okx', 'mm_session_id': 'cash-session', 'mm_generation': 1})
    executor.connectors = {'okx': next(iter(executor.connectors.values()))}
    executor.get_in_flight_order = lambda *args: order
    exchange = OkxExchange('offline-key', 'offline-secret', 'offline-pass',
                           trading_pairs=['LIFE-USDT'], trading_required=False)
    exchange.account_balance_observations = {
        asset: dict(cash_balance=Decimal('100'), observed_at=1) for asset in ('LIFE', 'USDT')}
    provider = SimpleNamespace(time=lambda: 4, get_connector_with_fallback=lambda name: exchange)
    controller = SimpleNamespace(
        config=SimpleNamespace(mm_session_id='cash-session', mm_generation=1, connector_name='okx',
                               trading_pair='LIFE-USDT', max_data_age_seconds=Decimal('10')),
        market_data_provider=provider, executors_update_event=asyncio.Event(),
        stop=MagicMock(), wait_closed=AsyncMock(), _session_admitted=True, _control_error=None)
    controller._entry_account_covers_fill = MethodType(LifeMMController._entry_account_covers_fill, controller)
    controller._spot_fill_priority = {}
    controller._remember_spot_fill = MethodType(LifeMMController._remember_spot_fill, controller)
    controller._prune_quote_stops = MethodType(LifeMMController._prune_quote_stops, controller)

    def initialize(strategy):
        strategy.controllers = {'maker': controller}

    with patch.object(StrategyV2Base, 'initialize_controllers', initialize), \
            patch.object(StrategyV2Base, 'initialize_candles'), \
            patch('hummingbot.strategy.strategy_v2_base._get_executor_orchestrator_class',
                  return_value=lambda **kw: orchestrator):
        strategy = StrategyV2Base({'okx': exchange}, StrategyV2ConfigBase())
    strategy.config = old_strategy.config
    strategy.market_data_provider = old_strategy.market_data_provider
    executor._strategy = orchestrator.strategy = strategy
    strategy.update_executors_info = MagicMock(wraps=strategy.update_executors_info)
    monkeypatch.setattr('hummingbot.connector.okx_account_observations.time.time', lambda: 3)

    def observe(asset, value='100', *, updated_ms='3000'):
        # Use the same row validation and resync path as the OKX private account stream.
        row = dict(ccy=asset, cashBal=value, availBal='100', frozenBal='0', eq='100', availEq='100', uTime=updated_ms)
        apply_private_account_update(exchange, dict(uTime=updated_ms, details=[row]))

    try:
        yield SimpleNamespace(strategy=strategy, controller=controller, executor=executor, order=order,
                              recorder=recorder, exchange=exchange, observe=observe)
    finally:
        if strategy._managed_report_handle is not None:
            strategy._managed_report_handle.cancel()
        tasks = [strategy.listen_to_executor_actions_task, *strategy._entry_account_progress_tasks]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def completed_report(state):
    fill(state.order, 'full-fill', '1')
    state.order.current_state = OrderState.FILLED
    state.strategy.notify_executor_entry_filled(state.executor)
    await asyncio.wait_for(state.controller.executors_update_event.wait(), .3)
    state.controller.executors_update_event.clear()
    state.strategy.update_executors_info.reset_mock()


@pytest.mark.asyncio
async def test_account_after_completion_republishes_only_after_both_cash_assets_cover_fill(entry_account):
    state = entry_account
    await completed_report(state)
    state.observe('LIFE')
    await asyncio.sleep(.07)
    assert not state.controller.executors_update_event.is_set()
    state.strategy.update_executors_info.assert_not_called()
    # Recently delivered cash from before the fill still cannot release this level.
    state.observe('USDT', updated_ms='1999')
    assert not state.controller._entry_account_covers_fill(state.executor, 2)
    state.observe('USDT')
    await asyncio.wait_for(state.controller.executors_update_event.wait(), .3)
    state.strategy.update_executors_info.assert_called_once()
    assert state.executor.is_active  # A report is not a financial hold/level release.
    assert not state.strategy.executor_orchestrator.positions_held['maker']
    assert not state.executor._held_position_orders
    state.recorder.checkpoint_held_positions.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('regressed', [False, True])
async def test_signed_wallet_catches_up_to_sell_before_the_next_clock_tick(entry_account, regressed):
    state = entry_account
    state.executor.config = state.executor.config.model_copy(update={'level_id': 'sell_0', 'side': TradeType.SELL})
    state.order.trade_type = TradeType.SELL
    state.controller.config.id = 'maker'
    state.controller._stops_requested = set()
    state.controller.logger = MagicMock()
    if regressed:
        state.exchange._api_get = AsyncMock(return_value=dict(code='0', data=[dict(uTime='1999', details=[])]))
        await state.exchange._update_balances()
        await asyncio.sleep(0)
    await completed_report(state)
    assert LifeMMController._completed_entry_actions(state.controller) == []

    async def balances(**kwargs):
        assert not state.controller.executors_update_event.is_set()
        stamp = ('1998' if regressed else '1999') if state.exchange._api_get.await_count == 1 else '2001'
        rows = [dict(ccy=asset, cashBal='100', availBal='100', frozenBal='0', eq='100', availEq='100', uTime=stamp)
                for asset in ('LIFE', 'USDT')]
        return dict(code='0', data=[dict(uTime=stamp, details=rows)])

    state.exchange._api_get = AsyncMock(side_effect=balances)
    poll = asyncio.create_task(state.exchange._status_polling_loop())
    try:
        await asyncio.wait_for(state.controller.executors_update_event.wait(), 2)
        assert state.exchange._api_get.await_count == 2
        assert len(LifeMMController._completed_entry_actions(state.controller)) == 1
        state.strategy.update_executors_info.assert_called_once()
    finally:
        poll.cancel()
        await asyncio.gather(poll, return_exceptions=True)


@pytest.mark.asyncio
async def test_private_fill_proof_cancels_only_the_last_waiters_retry(entry_account, monkeypatch):
    state = entry_account
    exchange = state.exchange
    monkeypatch.setattr(exchange, '_fill_retry_delays', (60,))
    covers = state.controller._entry_account_covers_fill
    notifier = exchange._poll_notifier
    assert not covers(state.executor, 2, 1)
    assert not covers(state.executor, 2.5, 2)
    exchange._api_get = AsyncMock(return_value=dict(code='0', data=[dict(uTime='1900', details=[])]))
    await exchange._run_status_poll(notifier)
    assert not covers(state.executor, 2, 1)
    assert not covers(state.executor, 2.5, 2)
    retry = exchange._fill_retry
    state.observe('LIFE', updated_ms='2100')
    state.observe('USDT', updated_ms='2100')
    assert covers(state.executor, 2, 1)
    assert not retry.cancelled()
    assert not covers(state.executor, 2.5, 2)
    state.observe('LIFE')
    assert not covers(state.executor, 2.5, 2)
    notifier.set()  # A separate order-status poll must survive.
    state.observe('USDT')
    assert covers(state.executor, 2.5, 2)
    assert retry.cancelled() and not exchange._fill_confirmation_pending
    assert notifier.full_poll and not notifier.refresh.is_set()


@pytest.mark.asyncio
async def test_spot_sell_trace_distinguishes_late_cash_from_report_publication(entry_account, monkeypatch):
    state = entry_account
    state.executor.config = state.executor.config.model_copy(update={'level_id': 'sell_0', 'side': TradeType.SELL})
    state.order.trade_type = TradeType.SELL
    state.controller.config.id = 'maker'
    state.controller._stops_requested = set()
    state.controller.logger = MagicMock()
    now = [1_000_000_000]
    tracer = engine_diagnostics.EngineDiagnostics(clock=lambda: now[0])
    monkeypatch.setattr(engine_diagnostics, '_ACTIVE', tracer)

    fill(state.order, 'full-fill', '1')
    state.order.current_state = OrderState.FILLED
    engine_diagnostics.observe_spot_quote_fill(state.executor, state.order.client_order_id)
    state.strategy.notify_executor_entry_filled(state.executor)
    await asyncio.wait_for(state.controller.executors_update_event.wait(), .3)
    state.controller.executors_update_event.clear()
    assert LifeMMController._completed_entry_actions(state.controller) == []

    state.observe('LIFE')
    await asyncio.sleep(.07)
    assert not state.controller.executors_update_event.is_set()
    now[0] += 39_000_000_000
    state.observe('USDT')
    await asyncio.wait_for(state.controller.executors_update_event.wait(), .3)
    assert len(LifeMMController._completed_entry_actions(state.controller)) == 1
    now[0] += 50_000_000
    lane, _ = engine_diagnostics._spot_quote_lane(state.executor.config)
    tracer.record_quote_marker('quote.sell_send', 'replacement', lane=lane)
    replacement = tracer.record_quote_marker('quote.sell_open', 'replacement')
    assert replacement['fill_at_ns'] == replacement['fill_report_at_ns'] == replacement['account_wait_at_ns']
    assert replacement['account_ready_at_ns'] - replacement['fill_at_ns'] == 39_000_000_000
    assert replacement['handoff_requested_at_ns'] == replacement['account_ready_at_ns']
    assert replacement['base_wait_at_ns'] == replacement['account_wait_at_ns']
    assert replacement['quote_wait_at_ns'] < replacement['account_ready_at_ns']


@pytest.mark.asyncio
@pytest.mark.parametrize('depth', [1, 10])
async def test_one_wallet_observation_wakes_all_funded_levels_on_next_turn(entry_account, depth):
    state = entry_account
    strategy = state.strategy
    # Keep the ordinary completion timer pending until both assets catch up.
    strategy.MANAGED_REPORT_COALESCE_SECONDS = 60
    strategy.update_executors_info = MagicMock()
    entries = []
    for side in (TradeType.BUY, TradeType.SELL):
        for i in range(depth):
            config = state.executor.config.model_copy(update={'id': f'{side.name}-{i}', 'side': side})
            entry = MagicMock(config=config, is_active=True, _is_managed_maker_entry=True, _open_order=None)
            entry._completed_entry_fill.return_value = (2, 0, None)
            entries.append(entry)
    strategy.executor_orchestrator.active_executors['maker'] = entries
    strategy._queue_managed_executor_report(entries[0])
    initial = strategy._managed_report_handle
    with patch.object(BalanceVerifier, '_read', wraps=BalanceVerifier._read) as read:
        for _ in range(100):
            state.observe('LIFE')
            state.observe('USDT')
        await asyncio.sleep(0)  # Observe the coalesced wallet event.
        assert read.call_count == 2
        assert all(entry._completed_entry_fill.call_count == 1 for entry in entries)
        assert initial.cancelled()
        strategy.update_executors_info.assert_not_called()
        await asyncio.sleep(0)  # Publish outside the account callback.
        strategy.update_executors_info.assert_called_once()
        state.observe('LIFE', updated_ms='3100')
        await asyncio.sleep(0)
        assert read.call_count == 4
        assert strategy._managed_report_handle is None
        strategy.update_executors_info.assert_called_once()
    state.recorder.checkpoint_held_positions.assert_not_called()


@pytest.mark.asyncio
async def test_account_burst_coalesces_and_does_not_publish_before_full_fill(entry_account):
    state = entry_account
    state.observe('LIFE')
    state.observe('USDT')
    await asyncio.sleep(.07)
    state.strategy.update_executors_info.assert_not_called()
    await completed_report(state)
    for _ in range(100):
        state.observe('LIFE')
        state.observe('USDT')
    await asyncio.wait_for(state.controller.executors_update_event.wait(), .3)
    state.strategy.update_executors_info.assert_called_once()


@pytest.mark.asyncio
async def test_repeated_cash_updates_do_not_republish_an_already_covered_fill(entry_account):
    state = entry_account
    await completed_report(state)
    state.observe('LIFE')
    state.observe('USDT')
    await asyncio.wait_for(state.controller.executors_update_event.wait(), .3)
    state.strategy.update_executors_info.reset_mock()
    state.controller.executors_update_event.clear()
    # Separate turns beyond the coalescing window: a steady account stream is
    # not permission to add a periodic report while the same entry is held.
    for _ in range(3):
        state.observe('LIFE')
        state.observe('USDT')
        await asyncio.sleep(.07)
    state.strategy.update_executors_info.assert_not_called()


@pytest.mark.asyncio
async def test_later_account_update_does_not_report_again_after_native_handoff_is_queued(entry_account):
    state = entry_account
    state.controller.config.id = 'maker'
    state.controller._stops_requested = set()
    state.controller.logger = MagicMock()
    state.observe('LIFE')
    state.observe('USDT')
    await asyncio.sleep(.07)
    await completed_report(state)
    actions = LifeMMController._completed_entry_actions(state.controller)
    assert len(actions) == 1 and actions[0].keep_position
    state.strategy.update_executors_info.reset_mock()
    state.observe('LIFE')
    state.observe('USDT')
    await asyncio.sleep(.07)
    state.strategy.update_executors_info.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid', ['-1', 'NaN', '', 'old'])
async def test_bad_cash_cannot_release_handoff_from_an_observation_signal(entry_account, monkeypatch, invalid):
    state = entry_account
    await completed_report(state)
    previous = state.exchange.account_balance_observations['LIFE'].copy()
    with monkeypatch.context() as clock:
        if invalid == 'old':
            clock.setattr('hummingbot.connector.okx_account_observations.time.time', lambda: 1)
            state.observe('LIFE', updated_ms='1000')
        else:
            state.observe('LIFE', invalid)
    if invalid == 'NaN':
        assert state.exchange.account_balance_observations['LIFE'] == previous
        assert state.exchange._poll_notifier.full_poll
    state.observe('USDT')
    await asyncio.sleep(.07)
    assert not state.controller.executors_update_event.is_set()
    state.strategy.update_executors_info.assert_not_called()
    assert state.executor.is_active and not state.executor._held_position_orders

    state.observe('LIFE', updated_ms='3001')
    await asyncio.wait_for(state.controller.executors_update_event.wait(), .3)
    state.strategy.update_executors_info.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['superseded', 'removed', 'unmanaged', 'stopped', 'connector', 'revoked', 'control_error'])
async def test_observation_cannot_wake_retired_or_foreign_entry_scope(entry_account, change):
    state = entry_account
    await completed_report(state)
    if change == 'superseded':
        state.controller.config.mm_generation = 2
    elif change == 'removed':
        state.strategy.executor_orchestrator.active_executors['maker'] = []
    elif change == 'unmanaged':
        state.executor.config = state.executor.config.model_copy(update={'mm_session_id': None})
    elif change == 'connector':
        state.strategy.connectors = {}
    elif change == 'revoked':
        state.controller._session_admitted = False
    elif change == 'control_error':
        state.controller._control_error = 'OSError'
    else:
        state.strategy._is_stop_triggered = True
    state.observe('LIFE')
    state.observe('USDT')
    await asyncio.sleep(.07)
    state.strategy.update_executors_info.assert_not_called()


@pytest.mark.asyncio
async def test_stop_drains_progress_listener_and_ignores_late_account_update(entry_account):
    state = entry_account
    await completed_report(state)
    state.strategy.executor_orchestrator.stop = AsyncMock()
    state.strategy.executor_orchestrator.store_all_executors = MagicMock()
    state.strategy.market_data_provider.wait_closed = AsyncMock()
    await state.strategy.on_stop()
    state.observe('LIFE')
    state.observe('USDT')
    await asyncio.sleep(.07)
    state.strategy.update_executors_info.assert_not_called()
    assert not state.strategy._entry_account_progress_tasks


@pytest.mark.asyncio
async def test_failed_report_keeps_normal_clock_retry_despite_account_burst(entry_account):
    state = entry_account
    await completed_report(state)
    state.strategy.executor_orchestrator.get_all_reports = MagicMock(side_effect=OSError('synthetic report failure'))
    state.observe('LIFE')
    state.observe('USDT')
    await asyncio.sleep(.07)
    assert state.strategy.controller_reports_error == 'OSError'
    assert not state.controller.executors_update_event.is_set()
    state.strategy.update_executors_info.reset_mock()
    for _ in range(10):
        state.observe('LIFE')
        state.observe('USDT')
        await asyncio.sleep(.01)
    state.strategy.update_executors_info.assert_not_called()
    assert state.executor.is_active and not state.executor._held_position_orders


@pytest.mark.asyncio
async def test_prefetch_coalesces_same_wallet_read_but_newer_fill_needs_fresh_evidence(monkeypatch):
    from hummingbot.core.entry_fill_guard import EntryFillEvidence, entry_fill_wait, retain_entry_fill

    connector = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    monkeypatch.setattr(BalanceVerifier, 'spot_fill_wait', lambda *args, **kwargs: 'account')
    args = connector, 'BTC-USDT', TradeType.BUY
    first = EntryFillEvidence(1001, 101, 1)
    later = EntryFillEvidence(1001, 102, 2)
    retain_entry_fill(*args, first)
    assert entry_fill_wait(connector, 'okx', *args[1:], 1002, 10, {})
    connector._reading_fill_checks = frozenset(connector._pending_fill_checks)
    connector._pending_fill_checks.clear()
    connector._fill_confirmation_pending = False
    first.prefetch_spot(*args, 1002, 10, {})
    assert not connector._pending_fill_checks
    retain_entry_fill(*args, later)
    later.prefetch_spot(*args, 1002, 10, {})
    assert connector._pending_fill_checks == {later.confirmation_key(*args[1:])}
    assert connector._mm_entry_fills[args[1:]].evidence == later
