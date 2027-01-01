import asyncio
import random
import threading
import time
from contextlib import asynccontextmanager, nullcontext
from copy import deepcopy
from decimal import Decimal
from test.hummingbot.client.config.test_mm_profiles import CATALOGUE
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest

from controllers.market_making.life_mm import LifeMMConfig, LifeMMController, ProfileGuardSample
from hummingbot.cli import profile_switch
from hummingbot.cli.service import ServiceHost
from hummingbot.client.config.mm_profiles import MMProfilesConfig
from hummingbot.client.config.runtime_config import RuntimeSettings
from hummingbot.core.data_type.common import PositionAction, PositionMode, PositionSide
from hummingbot.core.data_type.order_book import OrderBook
from hummingbot.core.data_type.order_book_row import OrderBookRow
from hummingbot.core.mm_session import MMSession, MMSessionRequest
from hummingbot.core.spot_outflow_guard import SpotOutflowGuard
from hummingbot.data_feed.candles_feed.data_types import CandlesConfig
from hummingbot.data_feed.candles_feed.okx_spot_candles.okx_spot_candles import OKXSpotCandles
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.strategy_v2.utils.mm_spread import SpreadPolicy, SpreadPolicyConfig, VolatilitySpreadConfig
from hummingbot.strategy_v2.utils.quote_guard import QuoteGuard


async def setup_host():
    catalogue = await MMProfilesConfig.load(CATALOGUE)
    session = MMSession.create(catalogue, MMSessionRequest(
        market_mode="both", profile_id="follow_market", duration_seconds=3600), rng=random.Random(1))
    host = ServiceHost(RuntimeSettings.from_environment({"DATABASE_URL": "postgresql://unused/test"}),
                       asyncio.Event(), MagicMock())
    host.mm_session = session
    host.applied_version = 1
    host.owner = MagicMock(generation=1, owner_uuid="owner")
    host.owner.order_write_scope.side_effect = nullcontext
    host.owner.listing_bootstrap = None
    host.owner.observe_state = AsyncMock(side_effect=host.owner.check_owner)
    host.owner.observe_halt = AsyncMock(return_value=False)
    host.store = MagicMock()
    provider = MagicMock()
    provider._generate_candle_feed_key.side_effect = MarketDataProvider._generate_candle_feed_key
    provider.time.return_value = 1000
    provider.ready = True
    provider.get_order_book.side_effect = lambda name, pair: SimpleNamespace(
        snapshot_uid=1000000 if name == "okx_perpetual" else 1000, last_diff_uid=0)
    prices = {"LIFE-USDT": Decimal("0.1"), "BTC-USDT": Decimal("100"), "ETH-USDT": Decimal("10")}
    provider.get_price_by_type.side_effect = lambda name, pair, *args: prices[pair]
    connectors = {name: MagicMock() for name in ("okx", "okx_perpetual")}
    for connector in connectors.values():
        connector.trading_rules = dict.fromkeys(prices, object())
        connector.account_positions = {}
        connector.get_balance.return_value = Decimal("1000")
        connector.get_available_balance.return_value = Decimal("1000")
    swap = connectors['okx_perpetual']
    swap.position_mode = PositionMode.HEDGE
    swap.position_absence_times = {(pair, side): 1000 for pair in prices for side in (PositionSide.LONG, PositionSide.SHORT)}
    swap.position_observations = {}
    provider.get_connector_with_fallback.side_effect = connectors.__getitem__
    configs = catalogue.controller_configs("follow_market", "both", None)
    controllers = {}
    for config in configs:
        config = LifeMMConfig.model_validate({**config.model_dump(), "mm_session_id": session.id, "mm_generation": 0})
        controller = LifeMMController(config, provider, asyncio.Queue())
        controller._account_ready = True
        controller.update_reference()
        controllers[config.id] = controller
    host.hb = SimpleNamespace(trading_core=SimpleNamespace(connector_manager=SimpleNamespace(connectors=connectors), strategy=SimpleNamespace(
        controllers=controllers, market_data_provider=provider)))
    return host, controllers, provider


@pytest.mark.asyncio
@pytest.mark.parametrize('drawdown', [False, True])
async def test_profile_switch_prepares_active_history_or_full_drawdown_scope(monkeypatch, drawdown):
    host, _, provider = await setup_host()
    session = host.mm_session
    config = host.mm_effective_config(session)
    active, other = config['controller_config_overrides']
    config['controller_config_overrides'] = [active]
    config.pop('mm_drawdown_scope', None)
    if drawdown:
        config['mm_drawdown_scope'] = {entry['id']: {} for entry in (active, other)}
    monkeypatch.setattr(host, 'mm_effective_config', lambda _: config)
    read = MagicMock()
    monkeypatch.setattr(profile_switch, 'StartupHistoryRead', read)
    host.prepare_profile_switch(session)
    preparation = host.profile_switch
    try:
        recorder = object()
        preparation.start_history(recorder)
        expected = (active['id'], other['id']) if drawdown else (active['id'],)
        read.assert_called_once_with(recorder, expected)
        preparation.promoted = True
        assert preparation.claim_history(session, provider) is read.return_value
        assert preparation.claim_history(session, provider) is None
    finally:
        preparation.history = None
        await preparation.close()


@pytest.mark.asyncio
async def test_effective_service_config_reuses_runner_and_binds_session_scope():
    host, _, _ = await setup_host()
    config = host.mm_effective_config(host.mm_session)
    assert config["script_file_name"] == "v2_with_controllers.py"
    assert len(config["controller_config_overrides"]) == 2
    for controller in config["controller_config_overrides"]:
        assert controller["mm_session_id"] == host.mm_session.id
        assert controller["mm_generation"] == 0


@pytest.mark.asyncio
async def test_replacement_diagnostic_records_the_admission_blocker(monkeypatch):
    host, _, _ = await setup_host()
    controller = host._mm_controllers()[0]
    trace = MagicMock()
    monkeypatch.setattr('controllers.market_making.life_mm.observe_spot_quote_controller', trace)
    controller.revoke_session('session_update_pending')

    assert controller._create_actions_proposal() == []
    trace.assert_called_with(controller.config, 'wait', level_id=None, reason='session_update_pending')
    assert controller.quote_diagnostics['reasons']['SELL'] == ['session_not_admitted']

    controller.admit_session(host.mm_session.id, host.mm_session.generation)
    controller.revoke_session()
    assert controller._create_actions_proposal() == []
    trace.assert_called_with(controller.config, 'wait', level_id=None, reason='session_not_admitted')


@pytest.mark.asyncio
async def test_observer_wakes_when_strategy_start_finishes_without_waiting_for_the_next_poll(monkeypatch):
    host, _, _ = await setup_host()
    host.bootstrap = AsyncMock()
    startup = asyncio.get_running_loop().create_future()
    wait = asyncio.wait
    observed = asyncio.Event()

    async def capture(triggers, **kwargs):
        if not observed.is_set():
            assert startup in triggers
            observed.set()
        else:
            assert startup not in triggers
        return await wait(triggers, **kwargs)

    def observe():
        if host.start_task is None:
            host.start_task = startup
        else:
            assert startup.done()
            host.stop.set()

    host.observe_once = AsyncMock(side_effect=observe)
    monkeypatch.setattr(asyncio, 'wait', capture)
    task = asyncio.create_task(host.run())
    try:
        await asyncio.wait_for(observed.wait(), 2)
        startup.set_result(True)
        await asyncio.wait_for(task, 2)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert host.observe_once.await_count == 2


@pytest.mark.asyncio
async def test_observer_rechecks_admission_when_the_controller_guard_recovers(monkeypatch):
    from test.hummingbot.strategy_v2.controllers.test_quote_guard import observation

    from controllers.market_making import life_mm

    host, _, provider = await setup_host()
    cfg = host._mm_controllers()[0].config.model_dump()
    cfg['quote_guards'] = dict(enabled=True, max_deviation_bps='200', resume_deviation_bps='100', recovery_delay_seconds='5')
    controller = LifeMMController(LifeMMConfig.model_validate(cfg), provider, asyncio.Queue())
    controller.prefetch_reference_books = AsyncMock()

    async def reconcile(core, *, before_admission):
        await before_admission()

    host.owner.reconcile = AsyncMock(side_effect=reconcile)
    host._mm_controllers = lambda: [controller]
    await host._reconcile_mm_startup(host.hb.trading_core)
    assert not controller.session_admitted

    now = 0
    monkeypatch.setattr(life_mm, 'time', SimpleNamespace(monotonic=lambda: now))
    first = observation()
    assert not controller._evaluate_guard(first, first.market_mid, True)['ready']
    now = 1
    second = observation(timestamp=1001, now=1001)
    assert not controller._evaluate_guard(second, second.market_mid, True)['ready']

    host.bootstrap = AsyncMock()
    waiting = asyncio.Event()
    wait = asyncio.wait

    async def block_until_signalled(triggers, **kwargs):
        waiting.set()
        return await wait(triggers, timeout=None, return_when=kwargs['return_when'])

    def observe():
        if waiting.is_set():
            assert not controller._quote_guard.blocked
            assert not controller.session_admitted
            host.stop.set()

    host.observe_once = AsyncMock(side_effect=observe)
    monkeypatch.setattr(asyncio, 'wait', block_until_signalled)
    task = asyncio.create_task(host.run())
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        now = 5
        assert not controller._evaluate_guard(second, second.market_mid, False)['ready']
        assert controller._evaluate_guard(second, second.market_mid, True)['ready']
        await asyncio.wait_for(task, 1)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert host.observe_once.await_count == 2


@pytest.mark.asyncio
async def test_profile_cleanup_continues_releasing_other_public_feeds():
    host, _, _ = await setup_host()
    preparation = profile_switch.ProfileSwitchPreparation.__new__(profile_switch.ProfileSwitchPreparation)
    preparation.cancel_preparation = lambda: []
    preparation.candles = ['broken-candle', 'other-candle']
    preparation.references = {'okx': {'BTC-USDT'}, 'okx_perpetual': {'ETH-USDT'}}
    provider = SimpleNamespace(release_candle_feed=MagicMock(side_effect=[OSError('candle stop failed'), None]),
                               release_order_books=AsyncMock(side_effect=[OSError('book stop failed'), None]))
    preparation.provider = provider

    host.profile_switch = preparation
    host._retire_profile_switch()
    assert await host._wait_profile_cleanup()

    assert [call.args[0] for call in provider.release_candle_feed.call_args_list] == preparation.candles
    assert [call.args[0] for call in provider.release_order_books.await_args_list] == list(preparation.references)
    assert host._profile_cleanup_task is None and host._profile_cleanup_finished()


@pytest.mark.asyncio
@pytest.mark.parametrize('retire', [False, True], ids=['close-directly', 'retire-in-service'])
async def test_profile_feeds_are_released_while_cancelled_history_drains(retire):
    host, _, _ = await setup_host()
    provider = SimpleNamespace(release_order_books=AsyncMock(), release_candle_feed=MagicMock())
    preparation = profile_switch.ProfileSwitchPreparation(host.mm_session, provider, [], history_scope=['life_spot'])
    preparation.references = {'okx': {'BTC-USDT'}}
    preparation.candles = ['candle']
    entered, history_cancelled, release_history, books_released = (asyncio.Event() for _ in range(4))

    async def history_read():
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            history_cancelled.set()
            await release_history.wait()
            raise

    async def release_books(*args):
        books_released.set()

    provider.release_order_books.side_effect = release_books
    history = asyncio.create_task(history_read())
    preparation.history = SimpleNamespace(task=history)
    await asyncio.wait_for(entered.wait(), 2)
    if retire:
        host.profile_switch = preparation
        host._retire_profile_switch()
        closing = host._profile_cleanup_task
    else:
        closing = asyncio.create_task(preparation.close())
    try:
        await asyncio.wait_for(history_cancelled.wait(), 2)
        await asyncio.wait_for(books_released.wait(), 2)
        provider.release_candle_feed.assert_called_once_with('candle', preparation)
        provider.release_order_books.assert_awaited_once_with('okx', ['BTC-USDT'], preparation)
        assert not history.done()
        if retire:
            assert await asyncio.wait_for(host._wait_profile_cleanup(include_history=False), 2)
            assert host._profile_cleanup_finished()
            assert not await host._wait_profile_cleanup(deadline=asyncio.get_running_loop().time())
        else:
            assert not closing.done()
    finally:
        release_history.set()
        await asyncio.wait_for(closing, 2)
        if retire:
            assert await asyncio.wait_for(host._wait_profile_cleanup(), 2)
    assert history.cancelled()


@pytest.mark.asyncio
async def test_profile_cleanup_drains_all_reference_releases_after_a_network_cancellation():
    host, _, _ = await setup_host()
    provider = MarketDataProvider({'okx': SimpleNamespace(trading_pairs=[]),
                                   'okx_perpetual': SimpleNamespace(trading_pairs=[])})
    preparation = profile_switch.ProfileSwitchPreparation.__new__(profile_switch.ProfileSwitchPreparation)
    preparation.provider, preparation.candles = provider, []
    preparation.references = {'okx': {'BTC-USDT', 'ETH-USDT'}, 'okx_perpetual': {'LIFE-USDT'}}
    preparation.cancel_preparation = lambda: ()
    slow_entered, other_cancelled, finish, retried, other_released = (asyncio.Event() for _ in range(5))
    attempts = 0
    slow_release = None

    async def unsubscribe(_connector, pair, **_):
        nonlocal attempts, slow_release
        if pair == 'BTC-USDT':
            slow_release = asyncio.current_task()
            slow_entered.set()
            await finish.wait()
        elif pair == 'ETH-USDT':
            attempts += 1
            if attempts <= 2:
                await slow_entered.wait()
                other_cancelled.set()
                # A tracker can cancel a removal when its connection changes.
                raise asyncio.CancelledError
            retried.set()
        elif pair == 'LIFE-USDT':
            other_released.set()
        return True

    provider.initialize_order_book = AsyncMock(return_value=True)
    provider.remove_order_book = AsyncMock(side_effect=unsubscribe)
    for connector, pairs in preparation.references.items():
        await provider.acquire_order_books(connector, sorted(pairs), preparation)
    host.profile_switch = preparation
    host._retire_profile_switch()
    try:
        await asyncio.wait_for(other_cancelled.wait(), 2)
        done, _ = await asyncio.wait({host._profile_cleanup_task}, timeout=.02)
        assert not done
        assert not host._profile_cleanup_finished()
        assert provider._reference_book_lock('okx', 'BTC-USDT').locked()
        await asyncio.wait_for(other_released.wait(), 2)
        assert ('okx_perpetual', 'LIFE-USDT') not in provider._reference_book_owned
        finish.set()
        assert await asyncio.wait_for(host._wait_profile_cleanup(), 2)
        assert not provider._reference_book_lock('okx', 'BTC-USDT').locked()
        await asyncio.wait_for(retried.wait(), 5)
        assert not provider._reference_book_owned
    finally:
        finish.set()
        if slow_release is not None:
            await asyncio.gather(slow_release, return_exceptions=True)
        await host._wait_profile_cleanup()
        provider.stop()
        await provider.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize('close_profile', [True, False], ids=['retired-profile', 'provider-stop'])
@pytest.mark.parametrize('already_disconnecting', [False, True], ids=['listening', 'disconnecting'])
@pytest.mark.parametrize('close_fails', [False, True], ids=['close-ok', 'close-error'])
async def test_candle_shutdown_waits_for_websocket_disconnect(monkeypatch, close_profile, already_disconnecting, close_fails):
    provider = MarketDataProvider({})
    config = CandlesConfig(connector='okx', trading_pair='BTC-USDT', interval='1m', max_records=10)
    feed = OKXSpotCandles(trading_pair=config.trading_pair)
    preparation = profile_switch.ProfileSwitchPreparation.__new__(profile_switch.ProfileSwitchPreparation)
    preparation.provider, preparation.candles, preparation.references = provider, [config], {}
    preparation.cancel_preparation = lambda: ()
    listening, disconnecting, allow_close, disconnected = (asyncio.Event() for _ in range(4))

    async def read(**_):
        listening.set()
        if not already_disconnecting:
            await asyncio.Future()

    async def disconnect():
        disconnecting.set()
        await allow_close.wait()
        disconnected.set()
        if close_fails:
            raise OSError('candle WebSocket close failed')

    monkeypatch.setattr(feed, '_connected_websocket_assistant', AsyncMock(
        return_value=SimpleNamespace(disconnect=disconnect)))
    monkeypatch.setattr(feed, '_subscribe_channels', AsyncMock())
    monkeypatch.setattr(feed, '_process_websocket_messages', read)
    monkeypatch.setattr(provider, '_start_candle_feed', lambda _: feed)
    provider.acquire_candle_feed(config, preparation, prepare=True)
    await feed.start_network()
    listener = feed._listen_candles_task
    close = None
    try:
        await asyncio.wait_for(listening.wait(), 2)
        if already_disconnecting:
            await asyncio.wait_for(disconnecting.wait(), 2)
        if close_profile:
            close = asyncio.create_task(preparation.close())
        else:
            provider.stop()
            close = asyncio.create_task(provider.wait_closed())
        await asyncio.wait_for(disconnecting.wait(), 2)
        assert not close.done()
        # A second shutdown waiter can time out without interrupting the socket close.
        other_waiter = asyncio.create_task(provider.wait_closed())
        await asyncio.sleep(0)
        assert not other_waiter.done()
        other_waiter.cancel()
        await asyncio.gather(other_waiter, return_exceptions=True)
        assert not listener.done()
    finally:
        allow_close.set()
        if close is not None:
            await asyncio.wait_for(close, 2)
        await asyncio.wait_for(asyncio.gather(listener, return_exceptions=True), 2)
    assert listener.cancelled() and disconnected.is_set()


@pytest.mark.asyncio
async def test_failed_profile_cleanup_task_is_reaped_without_stopping_observer():
    host, _, _ = await setup_host()

    async def fail_cleanup():
        raise OSError('public feed cleanup failed')

    host._profile_cleanup_task = asyncio.create_task(fail_cleanup())
    assert await host._wait_profile_cleanup()
    assert host._profile_cleanup_task is None and host._profile_cleanup_finished()


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['trading_rules', 'books'])
@pytest.mark.parametrize('status', [504, 400])
async def test_profile_reference_preparation_retries_only_transient_reads(monkeypatch, stage, status):
    error = OSError(f'HTTP status is {status}.')
    pair = 'BTC-USDT'
    refresh_rules = AsyncMock(side_effect=[error, None] if stage == 'trading_rules' else None)
    connector = SimpleNamespace(is_trading_required=False, trading_rules={}, _update_trading_rules=refresh_rules)
    acquire = AsyncMock(side_effect=[error, {pair: True}] if stage == 'books' else None,
                        return_value={pair: True})
    preparation = profile_switch.ProfileSwitchPreparation.__new__(profile_switch.ProfileSwitchPreparation)
    preparation.provider = SimpleNamespace(get_connector_with_fallback=lambda _: connector,
                                           acquire_order_books=acquire)
    monkeypatch.setattr('hummingbot.core.utils.read_retry.random.uniform', lambda *_: 0)

    operation = preparation._prepare_reference_books('okx', {pair})
    if status == 504:
        await asyncio.wait_for(operation, 1)
        assert refresh_rules.await_count == (2 if stage == 'trading_rules' else 1)
        assert acquire.await_count == (2 if stage == 'books' else 1)
    else:
        with pytest.raises(OSError) as failure:
            await asyncio.wait_for(operation, 1)
        assert failure.value is error
        assert refresh_rules.await_count == 1
        assert acquire.await_count == int(stage == 'books')


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['guard', 'candles'])
async def test_manual_switch_keeps_current_orders_if_data_expires_waiting_for_write_scope(source):
    host, controllers, _ = await setup_host()
    row = running_row(host, controllers, now=1001)
    host.running = host.owner.allow_new_orders = True
    previous = host.mm_session
    row['recovery_state']['mm_profile_switch'] = dict(version=1, session_id=previous.id, generation=previous.generation,
                                                      queued_at=1001, target={'id': 'replacement', 'generation': 0})
    task = asyncio.get_running_loop().create_future()
    task.set_result(None)
    preparation = SimpleNamespace(identity=('replacement', 0), task=task, ready=True, guards_ready=True,
                                  candles_ready=MagicMock(return_value=True), candle_deadline=None)
    host.profile_switch = preparation

    @asynccontextmanager
    async def order_write_scope():
        if source == 'guard':
            preparation.guards_ready = False
        else:
            preparation.candles_ready.return_value = False
        yield

    host.owner.order_write_scope.side_effect = order_write_scope
    host.owner.has_pending_risk = False
    host.store.finish_profile_switch.return_value = None
    assert await host.observe_profile_switch(row) is row
    host.store.finish_profile_switch.assert_not_called()
    assert host.running and host.owner.allow_new_orders


@pytest.mark.asyncio
@pytest.mark.parametrize('expires', [True, False], ids=['held-until-expiry', 'queued-writers-drain'])
async def test_busy_recorder_defers_promotion_but_can_reject_expired_switch(expires):
    from hummingbot.core.mm_session import PROFILE_SWITCH_PREPARE_SECONDS
    from hummingbot.core.submission_admission import SubmissionAdmission

    host, controllers, _ = await setup_host()
    row = running_row(host, controllers, now=1001)
    original = host.mm_session
    receipt = dict(version=1, session_id=original.id, generation=original.generation,
                   queued_at=1001, target={'id': 'replacement', 'generation': 0})
    row['recovery_state']['mm_profile_switch'] = receipt
    gate = SubmissionAdmission()
    host.owner.order_write_scope.side_effect = lambda: gate
    host.owner.has_pending_risk = False
    host.profile_switch = SimpleNamespace(identity=('replacement', 0), task=asyncio.get_running_loop().create_future(),
                                          ready=True, guards_ready=True, candles_ready=MagicMock(return_value=True),
                                          candle_deadline=1004, automatic=False, promoted=False, close=AsyncMock())
    host.profile_switch.task.set_result(None)
    if not expires:
        async def next_writer():
            async with gate:
                await asyncio.sleep(0)

        async with gate:
            peer = asyncio.create_task(next_writer())
            promotion = asyncio.create_task(host.observe_profile_switch(row))
            await asyncio.sleep(0)
            assert not promotion.done()
            host.store.finish_profile_switch.assert_not_called()

        def promote(**fields):
            assert peer.done() and gate.locked() and fields['error'] is None
            assert fields['candle_deadline'] == 1004
            return {**row, 'control_version': 2}

        host.store.finish_profile_switch.side_effect = promote
        await asyncio.wait_for(asyncio.gather(peer, promotion), 2)
        assert host.profile_switch.promoted and not gate.locked()
        return
    host.store.finish_profile_switch.return_value = False
    async with gate:
        assert await asyncio.wait_for(host.observe_profile_switch(row), 1) is row
        host.store.finish_profile_switch.assert_not_called()
        row['database_now'] += PROFILE_SWITCH_PREPARE_SECONDS
        await asyncio.wait_for(host.observe_profile_switch(row), 1)
        assert gate.locked()
        assert host.store.finish_profile_switch.call_args.kwargs['error'] == 'profile_preparation_unavailable'
        assert host.profile_switch is None
    assert await host._wait_profile_cleanup()
    assert host.mm_session is original


@pytest.mark.asyncio
@pytest.mark.parametrize('admission', [False, True], ids=['rollover', 'opening'])
async def test_session_observer_retries_a_busy_recorder_before_dispatch(monkeypatch, admission):
    from hummingbot.connector.markets_recorder import MarketsRecorder
    from hummingbot.core.control_errors import ControlConflict
    from hummingbot.core.submission_admission import SubmissionAdmission

    host, controllers, _ = await setup_host()
    gate = SubmissionAdmission()
    recorder = SimpleNamespace(sql_manager=SimpleNamespace(engine=host.engine), order_writes=gate)
    monkeypatch.setattr(MarketsRecorder, '_shared_instance', recorder)
    monkeypatch.setattr('hummingbot.cli.service.OBSERVER_INTERVAL_SECONDS', .05)

    async def observe():
        if admission:
            return await host.admit_mm_session()
        return await host._update_mm_session(rollover_pending=lambda: False)

    async with gate:
        with pytest.raises(ControlConflict):
            await asyncio.wait_for(observe(), 2)
        host.store.update_mm_session.assert_not_called()
        assert not any(controller._session_admitted for controller in controllers.values())
        assert gate.locked()

    def commit(**fields):
        assert gate.locked()
        if admission:
            fields['change'](host.mm_session, 1000)
        return host.mm_session

    host.store.update_mm_session.side_effect = commit
    result = await asyncio.wait_for(observe(), 2)
    if admission:
        assert result is True and all(controller._session_admitted for controller in controllers.values())
    else:
        assert result is host.mm_session
    host.store.update_mm_session.assert_called_once()
    assert not gate.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize('operator_required', [False, True])
async def test_startup_stops_for_an_expired_sell_only_after_operator_review_is_required(operator_required):
    host, _, _ = await setup_host()
    session = host.mm_session
    session.status = 'preparing'
    host.applied_mm_identity = (session.id, session.generation)
    host.start_task = asyncio.get_running_loop().create_future()
    row = dict(config_type='mm-session', desired_state='running', control_version=1, database_now=1000,
               mm_session=session.model_dump(mode='json'), recovery_state={'automatic_recovery': dict(
                   phase='bootstrapping_recovery', reason_code='order_not_found_inconclusive',
                   operator_required=operator_required, cold_recovery_supported=True, order_id='pending-sell')})

    async def apply(**fields):
        updated = session.model_copy(deep=True)
        fields['change'](updated, 1000)
        return updated

    host._update_mm_session = AsyncMock(side_effect=apply)
    try:
        if operator_required:
            host.owner.observe_state = AsyncMock(return_value=row)
            host.prepare_next_random_profile = MagicMock()
            await host.observe_once()
            host.prepare_next_random_profile.assert_not_called()
            assert host._observer_wakeup.is_set()
            host._update_mm_session.assert_awaited_once()
            request = host._update_mm_session.await_args.kwargs
            assert request['review_order_id'] == 'pending-sell'
            assert (request['version'], request['session_id'], request['generation']) == (1, session.id, session.generation)
            assert (host.mm_session.id, host.mm_session.status, host.mm_session.generation) == (
                session.id, 'stopping', session.generation + 1)
        else:
            assert not await host._stop_startup_for_order_review(row)
            host._update_mm_session.assert_not_awaited()
        assert not host.start_task.done()
    finally:
        host.start_task.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize('market,setting,enabled', [
    ('spot', None, True), ('spot', 'demo', True), ('spot', 'off', False),
    ('perpetual', None, False), ('both', None, False),
])
async def test_spot_early_stop_registration(monkeypatch, market, setting, enabled):
    if setting is None:
        monkeypatch.delenv('MM_SPOT_EARLY_STOP_CHECK', raising=False)
    else:
        monkeypatch.setenv('MM_SPOT_EARLY_STOP_CHECK', setting)
    host, _, _ = await setup_host()
    session = MMSession.create(host.mm_session.catalogue, MMSessionRequest(
        market_mode=market, profile_id='follow_market', duration_seconds=600), rng=random.Random(1))
    row = dict(config_type='mm-session', desired_state='running', control_version=2, database_now=1000,
               recovery_state={}, mm_session=session.model_dump(mode='json'))
    # Stop at the generation recheck before starting any connectors.
    host.owner.observe_state = AsyncMock(side_effect=[row, {**row, 'control_version': 3}])
    host.stop_core = AsyncMock(return_value=True)
    await host.observe_once()
    assert host.owner.mm_spot_entry_denial == (host.mm_spot_entry_denial if enabled else None)


@pytest.mark.asyncio
async def test_cold_random_rollover_preserves_saved_step_before_controller_startup():
    host, _, _ = await setup_host()
    session = MMSession.create(host.mm_session.catalogue, MMSessionRequest(
        market_mode='spot', selection='random', step_duration_seconds=15, duration_seconds=600),
        rng=SimpleNamespace(choice=lambda pool: 'sideways'))
    config, = session.catalogue.controller_configs('sideways', 'spot', None)
    session.ready(now=1000, anchors={config.id: {'life': '.1', 'sources': {}}})
    key = f'{config.connector_name}|{config.trading_pair}'
    row = dict(config_type='mm-session', desired_state='running', control_version=1, database_now=1016,
               recovery_state={'volatility_defense': {'pauses': {key: {}}}}, mm_session=session.model_dump(mode='json'))
    host.owner.observe_state = AsyncMock(return_value=row)
    host.hb.trading_core.strategy = None
    host.applied_version = None
    host._update_mm_session = AsyncMock(side_effect=AssertionError('drew a new step before restoring the pause'))
    host.stop_core = AsyncMock(return_value=False)
    with pytest.raises(RuntimeError, match='Service cleanup did not complete'):
        await host.observe_once()
    host.stop_core.assert_awaited_once_with()
    host._update_mm_session.assert_not_awaited()
    assert host.mm_session == session


@pytest.mark.asyncio
@pytest.mark.parametrize('stop_while_preparing', [False, True])
async def test_profile_preparation_leaves_current_controller_admitted_until_promotion(stop_while_preparing):
    host, controllers, provider = await setup_host()
    old = host.mm_session
    old.status = 'running'
    host.running = True
    host.applied_mm_identity = (old.id, old.generation)
    host.owner.allow_new_orders = True
    for controller in controllers.values():
        controller.admit_session(old.id, old.generation)
    next_session = MMSession.create(old.catalogue, MMSessionRequest(
        market_mode='both', profile_id='follow_market', duration_seconds=3600), rng=random.Random(2))
    preparing = dict(control_version=1, desired_state='running', database_now=1010,
                     mm_session=old.model_dump(mode='json'), recovery_state={'mm_profile_switch': dict(
                         version=1, session_id=old.id, generation=old.generation, queued_at=1010,
                         target=next_session.model_dump(mode='json', exclude={'catalogue'}))})
    acquired, release = asyncio.Event(), asyncio.Event()

    async def acquire(name, pairs, consumer):
        acquired.set()
        await release.wait()
        return dict.fromkeys(pairs, True)

    provider.acquire_order_books = AsyncMock(side_effect=acquire)
    provider.release_order_books = AsyncMock()
    promoted = {**preparing, 'control_version': 2, 'mm_session': next_session.model_dump(mode='json'), 'recovery_state': {}}
    host.owner.check_owner.return_value = promoted
    host.store.finish_profile_switch.return_value = promoted
    try:
        assert await host.observe_profile_switch(preparing) is preparing
        await asyncio.wait_for(acquired.wait(), 1)
        assert await host.observe_profile_switch(preparing) is preparing
        assert host.running and host.owner.allow_new_orders
        assert all(controller.session_admitted for controller in controllers.values())
        assert all(not controller.session_admitted for controller in host.profile_switch.controllers)
        host.store.finish_profile_switch.assert_not_called()
        if stop_while_preparing:
            stopped = {**preparing, 'desired_state': 'stopped', 'recovery_state': {}}
            assert await host.observe_profile_switch(stopped) is stopped
            assert host.profile_switch is None
            assert await host._wait_profile_cleanup()
            provider.release_order_books.assert_awaited_once()
            host.store.finish_profile_switch.assert_not_called()
        else:
            release.set()
            await asyncio.wait_for(host._observer_wakeup.wait(), 1)
            assert host.profile_switch.task.done()
            with patch.object(type(host.profile_switch), 'guards_ready', new_callable=PropertyMock, return_value=False, create=True):
                assert await host.observe_profile_switch(preparing) is preparing
                assert host.running and all(controller.session_admitted for controller in controllers.values())
                host.store.finish_profile_switch.assert_not_called()
            host.owner.has_pending_risk, host.owner.has_pending_halt = True, False
            assert await host.observe_profile_switch(preparing) is preparing
            assert host.running and host.profile_switch.task.done()
            host.store.finish_profile_switch.assert_not_called()
            host.owner.has_pending_risk = False
            entered, finish = threading.Event(), threading.Event()
            loop_thread = threading.get_ident()
            calls = []

            def switch(**kwargs):
                calls.append(threading.get_ident())
                entered.set()
                if calls[0] != loop_thread:
                    assert finish.wait(2)
                return promoted

            host.store.finish_profile_switch.side_effect = switch
            switching = asyncio.create_task(host.observe_profile_switch(preparing))
            try:
                assert await asyncio.to_thread(entered.wait, 1)
                assert calls[0] != loop_thread and not switching.done()
            finally:
                finish.set()
                assert await switching == promoted
            assert host.profile_switch.promoted
            provider.release_order_books.assert_not_awaited()
    finally:
        if host.profile_switch is not None:
            await host.profile_switch.close()


@pytest.mark.asyncio
async def test_stop_during_manual_profile_cutover_supersedes_the_promoted_state(monkeypatch):
    host, controllers, _ = await setup_host()
    row = running_row(host, controllers, now=1001)
    host.running = True
    target = MMSession.create(host.mm_session.catalogue, MMSessionRequest(
        market_mode='both', profile_id='sideways', duration_seconds=3600), rng=random.Random(2))
    row['recovery_state']['mm_profile_switch'] = dict(
        version=1, session_id=host.mm_session.id, generation=0, queued_at=1001,
        target=target.model_dump(mode='json', exclude={'catalogue'}))
    ready = asyncio.get_running_loop().create_future()
    ready.set_result(None)
    preparation = SimpleNamespace(identity=(target.id, 0), task=ready, ready=True, guards_ready=True,
                                  candles_ready=lambda **_: True, candle_deadline=None,
                                  promoted=False, automatic=False)
    host.profile_switch = preparation
    host.owner.has_pending_risk = False
    committed = {**row, 'control_version': 2, 'recovery_state': {}, 'mm_session': target.model_dump(mode='json')}
    stopped = {**committed, 'control_version': 3, 'desired_state': 'stopped'}
    host.owner.observe_state = AsyncMock(side_effect=[row, stopped])
    host.owner.prepare = AsyncMock()
    host.store.finish_profile_switch.return_value = committed

    async def stop_old_runtime(*, keep_market_data):
        assert keep_market_data and preparation.promoted
        host.owner.observe_state.assert_awaited_once()
        host.running = False
        return True

    host.stop_core = AsyncMock(side_effect=stop_old_runtime)
    monkeypatch.setattr('hummingbot.core.order_submission_guard.install_guard', MagicMock())

    await host.observe_once()

    host.stop_core.assert_awaited_once_with(keep_market_data=True)
    assert host.owner.observe_state.await_count == 2
    assert host.applied_version == 1 and host.start_task is None
    host.owner.prepare.assert_not_awaited()


@pytest.mark.asyncio
async def test_profile_preparation_waits_for_fresh_completed_candles(monkeypatch):
    _, _, provider = await setup_host()
    provider.time.return_value = 10_000
    volatility = VolatilitySpreadConfig(enabled=True, length=2, max_age_seconds=120)
    policy = SpreadPolicy(SpreadPolicyConfig(volatility=volatility))
    config = CandlesConfig(connector='okx', trading_pair='LIFE-USDT', interval='1m', max_records=104)
    feed = SimpleNamespace(ready=True, interval_in_seconds=60,
                           _candles=[[stamp, 100, 101, 99, 100] for stamp in range(0, 6240, 60)])
    provider.acquire_candle_feed.return_value = feed
    warm = asyncio.Event()

    async def warm_indicator():
        warm.set()
        return True

    monkeypatch.setattr(profile_switch, 'prepare_natr', warm_indicator)
    monkeypatch.setattr('hummingbot.strategy_v2.utils.mm_spread.natr_value', lambda frame, length: Decimal('.01'))
    preparation = profile_switch.ProfileSwitchPreparation.__new__(profile_switch.ProfileSwitchPreparation)
    preparation.candles_activated, preparation.candles, preparation.required_candles = False, [], []
    preparation.provider = provider
    preparation.controllers = [SimpleNamespace(config=SimpleNamespace(spread_policy=policy.config),
                                               _spread_policy=policy, _spread_candle_config=lambda: config)]
    task = asyncio.create_task(preparation._prepare_candles())
    try:
        await asyncio.wait_for(warm.wait(), 2)
        assert not task.done()
        feed._candles = [[stamp, 100, 101, 99, 100] for stamp in range(3760, 10_000, 60)]
        await asyncio.wait_for(task, 2)
        assert policy.multiplier(provider.time()) is not None
        provider.time.return_value += 180
        assert not preparation.candles_ready(refresh=False)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('promote', [False, True])
async def test_profile_candle_upgrade_waits_for_cutover_and_reuses_the_prepared_feed(monkeypatch, promote):
    host, _, _ = await setup_host()
    provider = MarketDataProvider({})
    monkeypatch.setattr(provider, 'time', lambda: 10_000)
    config = CandlesConfig(connector='okx', trading_pair='LIFE-USDT', interval='1m', max_records=116)
    larger = config.model_copy(update={'max_records': 132})
    current = MagicMock(max_records=116, ready=True)
    started = asyncio.Event()
    candidate = MagicMock(max_records=132, ready=False, interval_in_seconds=60,
                          _candles=[[stamp, 100, 101, 99, 100] for stamp in range(2080, 10_000, 60)])
    candidate.start.side_effect = started.set
    monkeypatch.setattr('hummingbot.data_feed.market_data_provider.CandlesFactory.get_candle',
                        MagicMock(side_effect=[current, candidate]))
    monkeypatch.setattr(profile_switch, 'prepare_natr', AsyncMock(return_value=True))
    previous, replacement = object(), object()
    assert provider.acquire_candle_feed(config, previous) is current

    session = host.mm_session
    preparation = profile_switch.ProfileSwitchPreparation.__new__(profile_switch.ProfileSwitchPreparation)
    preparation.identity, preparation.promoted = (session.id, session.generation), False
    preparation.provider, preparation.candles, preparation.references = provider, [], {}
    preparation.required_candles = []
    preparation.candles_activated = False
    preparation.guard_task, preparation.history, preparation.history_scope = None, None, ()
    policy = SpreadPolicy(SpreadPolicyConfig(volatility=VolatilitySpreadConfig(enabled=True, length=30)))
    preparation.controllers = [SimpleNamespace(config=SimpleNamespace(spread_policy=policy.config), _spread_policy=policy,
                                               _spread_candle_config=lambda: larger)]
    preparation.task = asyncio.create_task(preparation._prepare_candles())
    host.profile_switch = preparation
    key = provider._generate_candle_feed_key(config)
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert not preparation.task.done() and provider.candles_feeds[key] is current
        current.stop.assert_not_called()
        if promote:
            candidate.ready = True
            await asyncio.wait_for(preparation.task, 2)
            assert provider.candles_feeds[key] is current
            provider.release_candle_feed(config, previous)
            core = host.hb.trading_core
            core.retained_market_data_provider = provider
            preparation.promoted = True

            async def start_strategy(*args, **kwargs):
                assert provider.acquire_candle_feed(larger, replacement) is candidate
                return True

            core.start_strategy = start_strategy
            row = dict(config_type='mm-session', config_file_path='life_mm_profiles.yaml', mm_session=session.model_dump())
            assert await host.start_strategy(row)
    finally:
        await preparation.close()

    assert provider.candles_feeds[key] is (candidate if promote else current)
    assert candidate.stop.call_count == int(not promote)
    assert current.stop.call_count == int(promote)
    provider.release_candle_feed(larger if promote else config, replacement if promote else previous)
    assert key not in provider.candles_feeds


@pytest.mark.asyncio
@pytest.mark.parametrize('delayed', [False, True])
async def test_reference_book_completion_starts_missing_guard_without_waiting_for_poll(monkeypatch, delayed):
    host, _, provider = await setup_host()
    configs = host.mm_effective_config(host.mm_session)['controller_config_overrides']
    for config in configs:
        config['quote_guards'] = dict(enabled=True, mode='strict', max_deviation_bps='200', resume_deviation_bps='100')
    ready, first_sample = asyncio.Event(), asyncio.Event()
    samples, notifications = [], []

    async def load(name, pairs, consumer):
        await ready.wait()
        return dict.fromkeys(pairs, True)

    def observe(controller):
        samples.append((controller.config.id, ready.is_set()))
        first_sample.set()
        if ready.is_set():
            return ProfileGuardSample(time.monotonic(), object(), object(), True)

    async def hold_periodic_tick(delay):
        assert delay == .25
        await asyncio.Event().wait()

    provider.acquire_order_books = AsyncMock(side_effect=load)
    provider.release_order_books = AsyncMock()
    monkeypatch.setattr(LifeMMController, 'sample_profile_guard', observe)
    monkeypatch.setattr(profile_switch, 'asyncio', SimpleNamespace(**{**vars(asyncio), 'sleep': hold_periodic_tick}))
    if not delayed:
        ready.set()
    preparation = profile_switch.ProfileSwitchPreparation(
        host.mm_session, provider, configs, automatic=True,
        wake_observer=lambda: notifications.append((preparation.ready, preparation.guards_ready)))
    try:
        await asyncio.wait_for(first_sample.wait(), 1)
        ready.set()
        await asyncio.wait_for(preparation.task, 2)
        await asyncio.sleep(0)
        assert preparation.guards_ready
        assert notifications == [(True, True)]
        assert len(samples) == len(configs) * (2 if delayed else 1)
        provider.acquire_order_books.assert_awaited_once()
    finally:
        await preparation.close()
    provider.release_order_books.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('stop_while_preparing', [False, True])
async def test_profile_preparation_overlaps_reference_books_volatility_and_guard_sampling(monkeypatch, stop_while_preparing):
    host, _, provider = await setup_host()
    configs = host.mm_effective_config(host.mm_session)['controller_config_overrides']
    for config in configs:
        config['quote_guards'] = dict(enabled=True, mode='strict', max_deviation_bps='200', resume_deviation_bps='100')
        config['spread_policy'] = {'volatility': {'enabled': True, 'interval': '1s'}}
    books_started, release_books, books_finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    indicator_started = asyncio.Event()
    feed = SimpleNamespace(ready=False, interval_in_seconds=1,
                           _candles=[[stamp, 100, 101, 99, 100] for stamp in range(884, 1000)])

    async def acquire_books(name, pairs, consumer):
        books_started.set()
        try:
            await release_books.wait()
            return dict.fromkeys(pairs, True)
        finally:
            books_finished.set()

    async def warm_indicator():
        indicator_started.set()
        return True

    provider.acquire_order_books = AsyncMock(side_effect=acquire_books)
    provider.release_order_books = AsyncMock()
    provider.acquire_candle_feed.return_value = feed
    monkeypatch.setattr(profile_switch, 'prepare_natr', warm_indicator)
    guard_sampled = asyncio.Event()
    wakeup = asyncio.Event()
    guard_ready = False

    def sample_guard(controller):
        guard_sampled.set()
        return ProfileGuardSample(time.monotonic(), object(), object(), True) if guard_ready else None

    monkeypatch.setattr(LifeMMController, 'sample_profile_guard', sample_guard)
    preparation = profile_switch.ProfileSwitchPreparation(host.mm_session, provider, configs, wake_observer=wakeup.set)
    try:
        await asyncio.wait_for(books_started.wait(), 2)
        await asyncio.wait_for(indicator_started.wait(), 2)
        await asyncio.wait_for(guard_sampled.wait(), 2)
        assert provider.acquire_candle_feed.call_count == len(configs)
        assert not books_finished.is_set() and not preparation.ready
        if not stop_while_preparing:
            release_books.set()
            await asyncio.wait_for(books_finished.wait(), 2)
            assert not preparation.task.done()
            feed.ready = True
            await asyncio.wait_for(wakeup.wait(), 2)
            assert preparation.ready and not preparation.guards_ready
            wakeup.clear()
            guard_ready = True
            await asyncio.wait_for(wakeup.wait(), 2)
            assert preparation.guards_ready
    finally:
        await preparation.close()
    assert books_finished.is_set()
    assert preparation.task.cancelled() is stop_while_preparing
    assert not stop_while_preparing or not wakeup.is_set()
    provider.release_order_books.assert_awaited_once()
    assert [call.args for call in provider.release_candle_feed.call_args_list] == [
        call.args for call in provider.acquire_candle_feed.call_args_list]


@pytest.mark.asyncio
async def test_random_preparation_is_local_until_the_db_step_deadline():
    host, _, _ = await setup_host()
    session = MMSession.create(host.mm_session.catalogue, MMSessionRequest(
        market_mode='both', selection='random', profile_ids=['follow_market', 'sideways'],
        step_duration_seconds=15, duration_seconds=600), rng=SimpleNamespace(choice=lambda pool: 'follow_market'))
    session.ready(now=1000, anchors={name: {'life': '.1', 'sources': {'BTC-USDT': '100', 'ETH-USDT': '10'}}
                                     for name in ('life_spot', 'life_perpetual')})
    host.running = True
    host.applied_mm_identity = (session.id, 0)
    host.prepare_profile_switch = MagicMock()
    chooser = SimpleNamespace(choice=lambda pool: 'sideways')
    row = dict(desired_state='running', control_version=1, recovery_state={}, database_now=1001)
    host.prepare_next_random_profile(row, session, chooser)
    host.prepare_profile_switch.assert_not_called()
    host.prepare_next_random_profile({**row, 'database_now': 1010}, session, chooser)
    target = host.prepare_profile_switch.call_args.args[0]
    assert host.prepare_profile_switch.call_args.kwargs == {'automatic': True}
    assert session.profile_id == 'follow_market' and session.generation == 0 and session.step_expires_at == 1015
    assert target.profile_id == 'sideways' and target.generation == 1 and target.step_expires_at == 1030
    assert not target.permits(session_id=target.id, generation=target.generation, now=1015)
    prepared = (target.id, target.generation, target.step_index, target.profile_id)
    reroll = SimpleNamespace(choice=lambda pool: 'follow_market')
    at_cutover = session.model_copy(deep=True)
    host.advance_profile(at_cutover, 1015, reroll, prepared)
    assert at_cutover.profile_id == 'sideways' and at_cutover.generation == 1
    missed = session.model_copy(deep=True)
    host.advance_profile(missed, 1031, reroll, prepared)
    assert missed.profile_id == 'follow_market' and missed.step_index == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('concurrent_control', [None, 'stop', 'new-version', 'pending-mutation'])
async def test_random_cutover_keeps_the_feed_when_next_profile_preparation_is_still_running(monkeypatch, concurrent_control):
    host, _, provider = await setup_host()
    session = MMSession.create(host.mm_session.catalogue, MMSessionRequest(
        market_mode='both', selection='random', profile_ids=['follow_market', 'sideways'],
        step_duration_seconds=15, duration_seconds=600), rng=SimpleNamespace(choice=lambda pool: 'follow_market'))
    session.ready(now=1000, anchors={name: {'life': '.1', 'sources': {'BTC-USDT': '100', 'ETH-USDT': '10'}}
                                     for name in ('life_spot', 'life_perpetual')})
    host.mm_session = session
    host.applied_mm_identity = session.id, session.generation
    host.running = host.owner.allow_new_orders = True
    host.phase = 'running'
    host.mm_startup_pending = MagicMock(return_value=False)
    monkeypatch.setattr('hummingbot.core.order_submission_guard.install_guard', MagicMock())

    async def acquire(*args):
        await asyncio.Event().wait()

    provider.acquire_order_books = AsyncMock(side_effect=acquire)
    provider.release_order_books = AsyncMock()
    row = dict(config_type='mm-session', desired_state='running', control_version=1, recovery_state={},
               database_now=1010, mm_session=session.model_dump(mode='json'))
    host.prepare_next_random_profile(row, session, SimpleNamespace(choice=lambda pool: 'sideways'))
    preparation = host.profile_switch
    assert not preparation.ready
    next_session = session.model_copy(deep=True)
    expired = {**row, 'database_now': 1015}

    async def advance(**kwargs):
        kwargs['change'](next_session, 1015)
        result = {**expired, 'mm_session': next_session.model_dump(mode='json')}
        if concurrent_control == 'stop':
            result['desired_state'] = 'stopped'
        elif concurrent_control == 'new-version':
            result['control_version'] += 1
        elif concurrent_control == 'pending-mutation':
            result['recovery_state'] = {'pending_mutations': {'operation': {}}}
        assert kwargs['return_observation']
        return next_session, result

    host.owner.observe_state = AsyncMock(return_value=expired)
    host._update_mm_session = AsyncMock(side_effect=advance)
    host.stop_core = AsyncMock(return_value=False)
    try:
        with patch('random.SystemRandom', return_value=SimpleNamespace(choice=lambda pool: 'follow_market')):
            with pytest.raises(RuntimeError, match='Service cleanup did not complete'):
                await host.observe_once()
        host.owner.observe_state.assert_awaited_once()
        assert next_session.profile_id == 'sideways'
        assert not session.permits(session_id=session.id, generation=session.generation, now=1015)
        assert not next_session.permits(session_id=next_session.id, generation=next_session.generation, now=1015)
        if concurrent_control is None:
            host.stop_core.assert_awaited_once_with(keep_market_data=True)
        else:
            host.stop_core.assert_awaited_once_with()
    finally:
        await preparation.close()


@pytest.mark.asyncio
async def test_hot_random_repeat_extends_the_window_without_replacing_quote_authority():
    host, _, _ = await setup_host()
    draw = MagicMock(return_value='follow_market')
    chooser = SimpleNamespace(choice=draw)
    session = MMSession.create(host.mm_session.catalogue, MMSessionRequest(
        market_mode='both', selection='random', profile_ids=['follow_market', 'sideways'],
        step_duration_seconds=15, duration_seconds=600), rng=chooser)
    anchors = {key: {'life': '.1', 'sources': {'BTC-USDT': '100', 'ETH-USDT': '10'}}
               for key in ('life_spot', 'life_perpetual')}
    session.ready(now=1000, anchors=anchors)
    host.running = host.owner.allow_new_orders = True
    host.phase = 'running'
    host.applied_mm_identity = (session.id, 0)
    host.prepare_profile_switch = MagicMock()
    row = dict(desired_state='running', control_version=1, recovery_state={}, database_now=1010)
    draw.reset_mock()
    host.prepare_next_random_profile(row, session, chooser)
    host.prepare_next_random_profile({**row, 'database_now': 1011}, session, chooser)
    host.prepare_profile_switch.assert_not_called()
    draw.assert_called_once()

    # The selected repeat survives until cutover without another draw.
    at_cutover = session.model_copy(deep=True)
    host.advance_profile(at_cutover, 1015, None, None, repeat=host.random_repeat)
    assert (at_cutover.step_index, at_cutover.generation, at_cutover.status) == (1, 0, 'running')
    assert at_cutover.anchors == anchors
    assert at_cutover.step_expires_at == 1030
    assert at_cutover.permits(session_id=session.id, generation=0, now=1015)
    assert not at_cutover.permits(session_id=session.id, generation=0, now=1030)

    # A missed window still requires a fresh generation even if the draw repeats.
    missed = session.model_copy(deep=True)
    host.advance_profile(missed, 1031, chooser, None, repeat=host.random_repeat)
    assert (missed.step_index, missed.generation, missed.status) == (2, 1, 'preparing')
    assert missed.anchors == {}


@pytest.mark.asyncio
@pytest.mark.parametrize('case, reason', [
    ('ready', 'guard_ready'), ('partial', 'guard_recovering'), ('one-sample', 'guard_recovering'),
    ('stale-reference', 'guard_recheck_failed'), ('missing-reference', 'guard_recheck_failed'),
    ('stale-sample', 'guard_sample_stale'), ('replaced-book', 'guard_feed_changed'),
    ('replaced-preview-book', 'guard_recovering'), ('replaced-after-handoff', 'guard_recovering'),
])
async def test_hot_switch_can_reuse_strict_guard_samples_from_the_target_profile(monkeypatch, caplog, case, reason):
    _, controllers, provider = await setup_host()
    old = controllers["life_spot"]
    cfg = LifeMMConfig.model_validate({**old.config.model_dump(), 'mm_generation': 1,
                                       'quote_guards': dict(enabled=True, max_deviation_bps="200",
                                                            resume_deviation_bps="100", recovery_delay_seconds="5")})
    preview, target = (LifeMMController(cfg, provider, asyncio.Queue()) for _ in range(2))
    connector = provider.get_connector_with_fallback('okx')
    connector.name = 'okx'
    connector.in_flight_orders = {}
    connector._order_tracker = SimpleNamespace(cached_orders={}, lost_orders={})
    connector.trading_rules['LIFE-USDT'] = SimpleNamespace(min_order_size=Decimal('.01'), min_base_amount_increment=Decimal('.01'))
    now = [1000, 50]
    monkeypatch.setattr('controllers.market_making.life_mm.time', SimpleNamespace(monotonic=lambda: now[1]))
    provider.time.side_effect = lambda: now[0]
    book = OrderBook()
    reference_age = [0]
    reference_available = [True]

    def get_book(name, pair):
        if pair == 'LIFE-USDT':
            return book
        if not reference_available[0]:
            raise KeyError(pair)
        return SimpleNamespace(snapshot_uid=now[0] - reference_age[0], last_diff_uid=0)

    provider.get_order_book.side_effect = get_book

    def publish(book):
        book.apply_snapshot([OrderBookRow(.099, 1000, now[0])], [OrderBookRow(.101, 1000, now[0])], now[0])

    publish(book)
    preview.sample_profile_guard()
    assert preview._quote_guard.blocked
    recovering = reason == 'guard_recovering'
    now[:] = [1004, 54] if recovering else [1005, 55]
    preview.sample_profile_guard()  # Re-reading the same book does not count.
    assert preview._quote_guard.blocked
    if case == 'replaced-preview-book':
        book = OrderBook()
    if case != 'one-sample':
        publish(book)
    witness = preview.sample_profile_guard()
    assert preview._quote_guard.blocked is recovering
    preparation = profile_switch.ProfileSwitchPreparation.__new__(profile_switch.ProfileSwitchPreparation)
    preparation.strict_guards = [preview]
    preparation.guard_samples = {cfg.id: witness}
    preparation.guard_task = None
    assert preparation.guards_ready is not recovering
    assert not preview.session_admitted
    if case == 'stale-reference':
        reference_age[0] = 60
    elif case == 'missing-reference':
        reference_available[0] = False
    elif case == 'stale-sample':
        now[1] += 2
        assert not preparation.guards_ready
    elif case == 'replaced-book':
        book = OrderBook()
        publish(book)
    with caplog.at_level('INFO', logger=profile_switch.__name__):
        preparation.apply_guards([target])
    handoff = [record for record in caplog.records if getattr(record, 'event', None) == 'mm_profile_guard_handoff']
    assert [(record.scope, record.reason_code) for record in handoff] == [(cfg.id, reason)]
    target.update_reference(sample_guard=True)
    assert target.processed_data['ready'] is (case == 'ready')
    assert not target.session_admitted
    if recovering:
        cold = LifeMMController(cfg, provider, asyncio.Queue())
        cold.update_reference(sample_guard=True)
        now[:] = [1005, 55]
        if case == 'replaced-after-handoff':
            book = OrderBook()
        if case == 'one-sample':
            target.update_reference(sample_guard=True)
            assert not target.processed_data['ready']
        publish(book)
        target.update_reference(sample_guard=True)
        cold.update_reference(sample_guard=True)
        # Four seconds of qualified recovery count only for the uninterrupted feed.
        assert target.processed_data['ready'] is (case in ('partial', 'one-sample'))
        assert not cold.processed_data['ready']
        assert not target.session_admitted
        now[:] = [1009, 59]
        publish(book)
        cold.update_reference(sample_guard=True)
        assert cold.processed_data['ready']


@pytest.mark.asyncio
async def test_mm_startup_prefetches_public_spot_references_during_reconciliation():
    host, controllers, _ = await setup_host()
    core = host.hb.trading_core
    controller = controllers['life_spot']
    assert controller.config.reference_connector == controller.config.connector_name == 'okx'
    provider = MarketDataProvider(core.connector_manager.connectors)
    controller.market_data_provider = provider
    reference_started = asyncio.Event()
    financial_proof_finished = asyncio.Event()

    async def initialize(name, pair):
        assert name == 'okx'
        reference_started.set()
        await financial_proof_finished.wait()
        return True

    async def reconcile(engine, *, before_admission):
        assert engine is core
        assert not controller.session_admitted
        await asyncio.wait_for(reference_started.wait(), 1)
        financial_proof_finished.set()
        await before_admission()

    provider.initialize_order_book = AsyncMock(side_effect=initialize)
    provider.remove_order_book = AsyncMock(return_value=True)
    provider.acquire_book_recovery = MagicMock()
    provider.release_book_recovery = MagicMock()
    host.owner.reconcile = AsyncMock(side_effect=reconcile)

    await host._reconcile_mm_startup(core)
    try:
        assert financial_proof_finished.is_set()
        assert not controller.session_admitted
        expected = [(controller.config.reference_connector, ref.pair) for ref in controller.config.references]
        assert [call.args for call in provider.initialize_order_book.await_args_list] == expected
        await controller.on_start()
        assert [call.args for call in provider.initialize_order_book.await_args_list] == expected
        assert controller._quote_guard.blocked and not controller.session_admitted
    finally:
        await controller.on_stop()


@pytest.mark.asyncio
async def test_cancelled_mm_reconciliation_drains_public_reference_prefetch():
    host, controllers, provider = await setup_host()
    provider.connectors = host.hb.trading_core.connector_manager.connectors
    entered, drained = asyncio.Event(), asyncio.Event()

    async def acquire(*args):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            drained.set()

    async def reconcile(core, *, before_admission):
        await entered.wait()
        await asyncio.Event().wait()

    provider.acquire_order_books = AsyncMock(side_effect=acquire)
    provider.release_order_books = AsyncMock()
    host.owner.reconcile = AsyncMock(side_effect=reconcile)
    task = asyncio.create_task(host._reconcile_mm_startup(host.hb.trading_core))
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert drained.is_set()
    controller = controllers['life_spot']
    provider.release_order_books.assert_awaited_once_with(
        'okx', [ref.pair for ref in controller.config.references], controller)


@pytest.mark.asyncio
async def test_failed_mm_reconciliation_releases_completed_public_reference_prefetch(monkeypatch):
    host, controllers, provider = await setup_host()
    core = host.hb.trading_core
    provider.connectors = core.connector_manager.connectors
    controller = controllers['life_spot']
    references = [ref.pair for ref in controller.config.references]
    provider.acquire_order_books = AsyncMock(return_value=dict.fromkeys(references, True))
    provider.release_order_books = AsyncMock()
    acquired = asyncio.Event()
    prefetch = controller.prefetch_reference_books

    async def warm():
        result = await prefetch()
        acquired.set()
        return result

    async def reject(core, *, before_admission):
        await asyncio.wait_for(acquired.wait(), 1)
        raise OSError('test reconciliation failed')

    monkeypatch.setattr(controller, 'prefetch_reference_books', warm)
    host.owner.reconcile = AsyncMock(side_effect=reject)
    with pytest.raises(OSError, match='test reconciliation failed'):
        await host._reconcile_mm_startup(core)
    assert not controller.session_admitted
    provider.release_order_books.assert_awaited_once_with('okx', references, controller)


@pytest.mark.asyncio
async def test_drawdown_thresholds_are_wired_to_existing_runner_without_an_inactive_controller():
    host, _, _ = await setup_host()
    data = host.mm_session.catalogue.model_dump(mode="json")
    data.update(max_global_drawdown_quote="10", max_controller_drawdown_quote="5")
    host.mm_session.catalogue = MMProfilesConfig.model_validate(data)
    host.mm_session.request.market_mode = "spot"
    effective = host.mm_effective_config(host.mm_session)
    assert effective["max_global_drawdown_quote"] == "10"
    assert effective["max_controller_drawdown_quote"] == "5"
    assert len(effective["controller_config_overrides"]) == 1
    assert set(effective["mm_drawdown_scope"]) == {"life_spot", "life_perpetual"}


@pytest.mark.asyncio
async def test_outflow_policy_survives_perpetual_selection_without_a_global_buy_cap_gate():
    host, _, _ = await setup_host()
    data = host.mm_session.catalogue.model_dump(mode="json")
    data["spot_outflow"] = dict(window_seconds=60, max_net_outflow_quote="20", fee_allowance_rate=".001")
    host.mm_session.catalogue = MMProfilesConfig.model_validate(data)
    host.mm_session.request.market_mode = "perpetual"
    effective = host.mm_effective_config(host.mm_session)
    assert effective["mm_spot_outflow_policy"]["trading_pair"] == "LIFE-USDT"
    assert len(effective["controller_config_overrides"]) == 1
    # Scope of this limit is BUY authorization, not shared MM readiness.
    host.mm_session.request.market_mode = "both"
    host.owner.spot_outflow = SimpleNamespace(status=lambda: dict(ready=False, remaining_quote=0))
    assert host.mm_runtime_ready()


@pytest.mark.asyncio
async def test_spot_session_waits_for_verified_outflow_binding_before_creating_quotes():
    host, controllers, _ = await setup_host()
    owner = host.owner
    owner.connectors = host.hb.trading_core.connector_manager.connectors
    for connector in owner.connectors.values():
        connector.account_uid = "fixture"
        connector.trading_environment = "demo"
    spot = owner.connectors["okx"]
    spot.account_uid = None
    guard = owner.spot_outflow = SpotOutflowGuard(owner, dict(
        trading_pair="LIFE-USDT", window_seconds=60, max_net_outflow_quote="20", fee_allowance_rate=".001"))

    def persist(**kwargs):
        kwargs["change"](host.mm_session, 1000)
        return host.mm_session

    host.store.update_mm_session.side_effect = persist
    assert not await host.admit_mm_session()
    assert host.mm_readiness_reason == "spot_outflow_identity_unavailable"
    spot.account_uid = "fixture"
    assert not await host.admit_mm_session()
    assert host.mm_readiness_reason == "spot_outflow_initializing"
    host.store.update_mm_session.assert_not_called()
    assert all(not controller.session_admitted for controller in controllers.values())

    # Once bound, a missing BUY projection still permits admission for SELLs.
    guard.binding = guard.identity()
    assert not guard.status()["buy_allowed"]
    assert await host.admit_mm_session()
    assert all(controller.session_admitted for controller in controllers.values())


@pytest.mark.asyncio
async def test_both_runtime_gate_rejects_one_stale_market():
    host, controllers, provider = await setup_host()
    assert host.mm_runtime_ready()
    provider.get_order_book.side_effect = lambda name, pair: SimpleNamespace(
        snapshot_uid=980000 if name == "okx_perpetual" else 1000, last_diff_uid=0)
    assert not host.mm_runtime_ready()
    assert not controllers["life_perpetual"].processed_data["ready"]


@pytest.mark.asyncio
async def test_one_market_guard_failure_blocks_both_and_readiness_does_not_advance_recovery(monkeypatch):
    host, controllers, provider = await setup_host()
    controller = controllers["life_perpetual"]
    config = controller.config.model_dump()
    config["quote_guards"] = dict(enabled=True, max_deviation_bps="200", resume_deviation_bps="100", recovery_delay_seconds="2")
    controller.config = LifeMMConfig.model_validate(config)
    controller._quote_guard = QuoteGuard(controller.config.quote_guards)
    connector = provider.get_connector_with_fallback("okx_perpetual")
    connector.name = "okx_perpetual"
    connector.in_flight_orders = {}
    connector._order_tracker = SimpleNamespace(cached_orders={}, lost_orders={})
    connector.trading_rules["LIFE-USDT"] = SimpleNamespace(min_order_size=Decimal(".01"), min_base_amount_increment=Decimal(".01"))
    guarded_book = OrderBook()
    original = provider.get_order_book.side_effect
    provider.get_order_book.side_effect = lambda name, pair: guarded_book if name == "okx_perpetual" else original(name, pair)
    tick = [0]
    monkeypatch.setattr("controllers.market_making.life_mm.time.monotonic", lambda: tick[0])

    def update(price, timestamp):
        provider.time.return_value = timestamp
        guarded_book.apply_snapshot([OrderBookRow(float(price - Decimal(".001")), 1000, timestamp * 1000)],
                                    [OrderBookRow(float(price + Decimal(".001")), 1000, timestamp * 1000)], timestamp * 1000)
    update(Decimal(".1"), 1000)
    await controller.update_processed_data()
    tick[0] = 2
    update(Decimal(".1"), 1002)
    await controller.update_processed_data()
    assert controller.processed_data["ready"]
    # Restore fresh spot/reference fixture timestamps while testing the guarded market.
    provider.get_order_book.side_effect = lambda name, pair: guarded_book if name == "okx_perpetual" else SimpleNamespace(snapshot_uid=provider.time(), last_diff_uid=0)
    assert host.mm_runtime_ready()
    anchors = controller.reference_state()
    update(Decimal(".12"), 1003)
    assert not host.mm_runtime_ready()
    assert host.mm_readiness_reason == "reference_deviation"
    assert controllers["life_spot"].processed_data["ready"]
    update(Decimal(".1"), 1004)
    for _ in range(50):
        tick[0] = 100
        assert not host.mm_runtime_ready()
    assert controller.reference_state() == anchors


@pytest.mark.asyncio
async def test_wallet_resync_wait_reports_balance_reason_and_resumes_without_halt():
    host, _, provider = await setup_host()
    host.phase = 'waiting_for_mm_readiness'
    connector = provider.get_connector_with_fallback('okx')
    connector.balance_faults = {'USDT': object()}
    assert not host.mm_runtime_ready()
    assert host.service_status()['reason_code'] == 'account_balance_unavailable'
    connector.balance_faults.clear()
    assert host.mm_runtime_ready()
    host.owner.require_recovery.assert_not_called()


@pytest.mark.asyncio
async def test_collateral_readiness_wait_reports_its_actual_reason():
    host, controllers, _ = await setup_host()
    host.phase = "waiting_for_mm_readiness"
    config = next(iter(controllers.values())).config
    controllers[config.id].executors_info = [SimpleNamespace(is_active=True, is_trading=False,
                                                             config=SimpleNamespace(amount=Decimal("1"), entry_price=Decimal("1"),
                                                                                    leverage=1, connector_name="okx", side=SimpleNamespace(name="BUY")))]
    host._mm_available_quote = lambda items: Decimal("0")
    assert not host.mm_runtime_ready()
    assert host.service_status()["reason_code"] == "insufficient_collateral"
    host.owner.require_recovery.assert_not_called()


@pytest.mark.asyncio
async def test_spot_and_perpetual_cannot_both_spend_the_same_frozen_usdt(monkeypatch):
    from hummingbot.core.data_type.common import TradeType

    host, controllers, _ = await setup_host()
    for controller in controllers.values():
        config = SimpleNamespace(connector_name=controller.config.connector_name, side=TradeType.BUY,
                                 amount=Decimal(1), entry_price=Decimal(60), leverage=1)
        controller.executors_info = [SimpleNamespace(config=config, is_active=True, is_trading=False,
                                                     status=None)]
        monkeypatch.setattr(controller, 'exposure_within_caps', lambda: True)
        monkeypatch.setattr(controller, 'frozen_opening_collateral', lambda state: (Decimal(50), Decimal(50)))
    monkeypatch.setattr(host, '_mm_available_quote', lambda items: Decimal(60))
    assert not host.mm_runtime_ready(opening=True)
    assert host.mm_readiness_reason == 'insufficient_collateral'
    monkeypatch.setattr(host, '_mm_available_quote', lambda items: Decimal(70))
    assert host.mm_runtime_ready(opening=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["position_checkpoint_pending", "position_checkpoint_waiting"])
async def test_position_checkpoint_pauses_order_admission_without_drawdown_policy(reason):
    host, controllers, _ = await setup_host()
    assert host.mm_session.catalogue.drawdown_policy() is None
    config = next(iter(controllers.values())).config
    connector = SimpleNamespace(name=config.connector_name)
    order = SimpleNamespace(trading_pair=config.trading_pair, position=PositionAction.OPEN)
    strategy = host.hb.trading_core.strategy

    assert host.mm_runtime_order_ready(connector, order)
    strategy.controller_reports_error = reason
    assert not host.mm_runtime_order_ready(connector, order)
    assert host.owner.mm_order_readiness_reason == reason
    host.owner.mm_order_readiness_reason = None
    assert not host.mm_runtime_ready()
    assert host.owner.mm_order_readiness_reason == reason
    host.owner.require_recovery.assert_not_called()

    strategy.controller_reports_error = None
    assert host.mm_runtime_order_ready(connector, order)
    assert host.owner.mm_order_readiness_reason is None


@pytest.mark.asyncio
async def test_pending_drawdown_fences_new_orders_without_revoking_resting_quotes():
    host, controllers, _ = await setup_host()
    config = next(iter(controllers.values())).config
    connector = SimpleNamespace(name=config.connector_name)
    order = SimpleNamespace(trading_pair=config.trading_pair, position=PositionAction.OPEN)
    strategy = host.hb.trading_core.strategy

    strategy.mm_drawdown_checkpoint_pending = True
    assert host.mm_runtime_ready()
    assert not host.mm_runtime_order_ready(connector, order)
    assert host.owner.mm_order_readiness_reason == 'drawdown_checkpoint_pending'
    strategy.mm_drawdown_checkpoint_pending = False
    assert host.mm_runtime_order_ready(connector, order)


@pytest.mark.asyncio
@pytest.mark.parametrize('condition,retained', [
    ('fresh', True), ('stale', False), ('market_data', False), ('drawdown_breach', False), ('drawdown_scope', False),
])
async def test_checkpoint_wait_preserves_only_previously_admitted_safe_quotes(monkeypatch, condition, retained):
    host, controllers, provider = await setup_host()
    running_row(host, controllers, now=1001)
    host.running = True
    host.publish_status = AsyncMock()
    strategy = host.hb.trading_core.strategy
    strategy.controller_reports_timestamp = 996 if condition == 'stale' else 999
    strategy.controller_reports_error = 'position_checkpoint_pending'
    monkeypatch.setattr(type(host.mm_session.catalogue), 'drawdown_policy', lambda catalogue: {'enabled': True})
    strategy.mm_drawdown_status = MagicMock(return_value=dict(reason_code='drawdown_report_unavailable'))
    strategy.mm_drawdown_ready = lambda: strategy.controller_reports_error is None
    for controller in controllers.values():
        controller.admit_session(host.mm_session.id, host.mm_session.generation)
        controller.executors_update_event.clear()
        controller.send_actions = AsyncMock()
        controller.stop_quote_actions = MagicMock(return_value=['withdraw'])
    if condition == 'market_data':
        provider.ready = False
    if condition == 'drawdown_breach':
        strategy._is_stop_triggered = True
    if condition == 'drawdown_scope':
        strategy.mm_drawdown_status.return_value = dict(reason_code='drawdown_position_scope_unavailable',
                                                        operator_action_required=True)

    await host.observe_once()

    assert host.phase == 'waiting_for_mm_readiness'
    for controller in controllers.values():
        assert controller.session_admitted is retained
        if retained:
            controller.send_actions.assert_not_awaited()
            order = SimpleNamespace(trading_pair=controller.config.trading_pair, position=PositionAction.OPEN)
            assert not host.mm_runtime_order_ready(SimpleNamespace(name=controller.config.connector_name), order)
        else:
            controller.send_actions.assert_awaited_once_with(['withdraw'])

    if retained:
        strategy.controller_reports_error = None
        await host.observe_once()
        assert host.phase == 'running'
        assert all(controller.session_admitted for controller in controllers.values())


@pytest.mark.asyncio
async def test_admission_persists_joint_anchors_before_allowing_quotes():
    host, controllers, _ = await setup_host()

    def persist(**kwargs):
        assert all(not controller._session_admitted for controller in controllers.values())
        kwargs["change"](host.mm_session, 1000)
        return host.mm_session

    host.store.update_mm_session.side_effect = persist
    assert await host.admit_mm_session()
    assert host.mm_session.started_at == 1000
    assert host.mm_session.expires_at == 4600
    assert host.mm_session.anchors["life_spot"]["sources"] == host.mm_session.anchors["life_perpetual"]["sources"]
    assert all(controller._session_admitted for controller in controllers.values())


@pytest.mark.asyncio
async def test_failed_db_admission_keeps_all_quotes_blocked():
    host, controllers, _ = await setup_host()
    host.store.update_mm_session.side_effect = RuntimeError("database unavailable")
    with pytest.raises(RuntimeError):
        await host.admit_mm_session()
    assert all(not controller._session_admitted for controller in controllers.values())


@pytest.mark.asyncio
@pytest.mark.parametrize('pgcode,invalidated', [('55P03', True), ('57014', False)])
async def test_admission_propagates_db_errors_with_unverified_retry_outcome(pgcode, invalidated):
    from sqlalchemy.exc import OperationalError

    host, controllers, _ = await setup_host()
    cause = Exception('database operation failed')
    cause.pgcode = pgcode
    error = OperationalError(None, None, cause, connection_invalidated=invalidated)
    host.store.update_mm_session.side_effect = error
    with pytest.raises(OperationalError) as raised:
        await host.admit_mm_session()
    assert raised.value is error
    assert all(not controller._session_admitted for controller in controllers.values())


def running_row(host, controllers, now):
    host.mm_session.ready(now=1000, anchors={key: controller.reference_state() for key, controller in controllers.items()})
    host.applied_mm_identity = (host.mm_session.id, host.mm_session.generation)
    host.owner.try_acquire.return_value = True
    host.owner.allow_new_orders = True
    host.snapshot = lambda: {}
    host.validate_selection = AsyncMock()
    host.poll_reconciliation = AsyncMock()
    host.poll_funding = MagicMock()
    row = dict(config_type="mm-session", config_file_path="life_mm_profiles.yaml", control_version=1,
               desired_state="running", recovery_state={}, database_now=now,
               mm_session=host.mm_session.model_dump(mode="json"))
    host.owner.check_owner.side_effect = lambda: row
    host.hb.trading_core.trade_fill_db = SimpleNamespace(persistence_healthy=True)
    host.hb.trading_core._strategy_running = True
    return row


@pytest.mark.asyncio
@pytest.mark.parametrize('new_version', [1, 2], ids=['same-credentials', 'changed-credentials'])
async def test_profile_handoff_only_waits_for_read_only_check_before_replacing_credentials(monkeypatch, new_version):
    from hummingbot.cli.credential_runtime import ManagedCredentialRuntime

    host, controllers, provider = await setup_host()
    row = running_row(host, controllers, now=1001)
    row['mm_session']['generation'] = 1
    host.profile_switch = SimpleNamespace(
        promoted=True, identity=(row['mm_session']['id'], 1), automatic=False)
    host.running = True
    host.publish_status = AsyncMock()
    host.start_strategy = AsyncMock(return_value=True)
    host.owner.prepare = AsyncMock()
    host.funding.credentials_changed = AsyncMock()
    monkeypatch.setattr('hummingbot.core.order_submission_guard.install_guard', MagicMock())
    entered, draining, release, metadata_read = (asyncio.Event() for _ in range(4))
    loop = asyncio.get_running_loop()

    def metadata():
        loop.call_soon_threadsafe(metadata_read.set)
        return [dict(connector='okx', state='active', version=new_version)]

    source = SimpleNamespace(store=SimpleNamespace(metadata=metadata),
                             load_configs=MagicMock(return_value=({'okx': 'replacement'}, {'okx': new_version})),
                             verify_configs=AsyncMock(), close=MagicMock())
    credentials = host.managed_credentials = ManagedCredentialRuntime(host.store)
    credentials.source, credentials.loaded, credentials.versions = source, True, {'okx': 1}
    credentials.install = MagicMock()

    async def market(*_args):
        entered.set()
        try:
            await asyncio.Future()
        finally:
            draining.set()
            await release.wait()

    monkeypatch.setattr('hummingbot.core.admin_reconciliation.check_market', market)
    reports = SimpleNamespace(reconciliation_scope=lambda *_: {'fingerprint': 'same'}, finish_check=MagicMock())
    host.reconciliation_task = reader = asyncio.create_task(host.run_reconciliation(
        reports, {'id': 'check', 'payload': {'market': 'spot'}}))

    async def stop_core(*, keep_market_data=False):
        host.running = False
        core = host.hb.trading_core
        core.strategy = None
        core.retained_market_data_provider = provider if keep_market_data else None
        if not keep_market_data:
            host.profile_switch = None
        return True

    host.stop_core = AsyncMock(side_effect=stop_core)
    cutover = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        cutover = asyncio.create_task(host.observe_once())
        await asyncio.wait_for(draining.wait(), 2)
        await asyncio.wait_for(metadata_read.wait(), 2)
        if new_version == 2:
            assert not cutover.done()
            credentials.install.assert_not_called()
            source.load_configs.assert_not_called()
            host.start_strategy.assert_not_awaited()
            release.set()
        await asyncio.wait_for(cutover, 2)
        assert await host.start_task
        if new_version == 1:
            assert not reader.done()
            assert host.hb.trading_core.retained_market_data_provider is provider
            host.stop_core.assert_awaited_once_with(keep_market_data=True)
            credentials.install.assert_not_called()
            host.funding.credentials_changed.assert_not_awaited()
        else:
            assert reader.cancelled()
            assert credentials.versions == {'okx': 2}
            assert host.hb.trading_core.retained_market_data_provider is None
            assert [entry.kwargs for entry in host.stop_core.await_args_list] == [{'keep_market_data': True}, {}]
            host.funding.credentials_changed.assert_awaited_once()
    finally:
        release.set()
        if cutover is not None:
            await asyncio.gather(cutover, return_exceptions=True)
        await asyncio.gather(reader, return_exceptions=True)
        await credentials.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('next_intent', ['retry', 'stop', 'stop_cold', 'halt'])
async def test_profile_handoff_retries_transient_credential_load_only_while_requested(next_intent):
    host, controllers, _ = await setup_host()
    row = running_row(host, controllers, now=1001)
    row['mm_session']['generation'] = 1
    target = (row['mm_session']['id'], 1)
    host.profile_switch = SimpleNamespace(promoted=True, identity=target, automatic=False)
    host.running = True
    host.managed_credentials = SimpleNamespace(
        loaded=next_intent != 'stop_cold', versions={'okx': 1},
        reload=AsyncMock(side_effect=[TimeoutError(), {'okx': 1} if next_intent == 'retry' else TimeoutError()]))
    host.detach_credential_readers = AsyncMock()
    host.publish_status = AsyncMock()
    host.start_strategy = AsyncMock(return_value=True)
    host.owner.prepare = AsyncMock()

    async def finish_stop(**fields):
        fields['change'](host.mm_session, row['database_now'])
        row['mm_session'] = host.mm_session.model_dump(mode='json')
        return host.mm_session

    host._update_mm_session = AsyncMock(side_effect=finish_stop)

    async def stop_core(*, keep_market_data=False):
        host.running = host.owner.allow_new_orders = False
        host.hb.trading_core.strategy = None
        if not keep_market_data:
            host.profile_switch = None
        return True

    host.stop_core = AsyncMock(side_effect=stop_core)
    await host.observe_once()
    assert host.phase == 'credential_waiting'
    assert not host.owner.allow_new_orders
    host.publish_status.assert_awaited_once()
    assert host.stop_core.await_args_list[0].kwargs == {'keep_market_data': True}
    assert host.profile_switch is None
    assert host.availability.incidents['configuration']['next_retry_at'] is not None

    await host.observe_once()
    host.managed_credentials.reload.assert_awaited_once()
    host.start_strategy.assert_not_called()

    host._credential_retry_at = time.monotonic() - 1
    if next_intent in ('stop', 'stop_cold'):
        row.update(desired_state='stopped', control_version=2)
        row['mm_session']['status'] = 'stopping'
    elif next_intent == 'halt':
        row['recovery_state']['halt'] = True
        host.owner.observe_halt.return_value = True

    await host.observe_once()
    assert (host._credential_retry_at is not None) is (next_intent == 'stop_cold')
    if next_intent == 'retry':
        assert host.phase == 'starting'
        assert await host.start_task
        host.owner.prepare.assert_awaited_once_with(1, 'life_mm_profiles.yaml')
        assert host.managed_credentials.reload.await_count == 2
        assert 'configuration' not in host.availability.incidents
    else:
        host.owner.prepare.assert_not_awaited()
        host.start_strategy.assert_not_called()
        assert host.phase == ('halted' if next_intent == 'halt' else 'stopped')
        if next_intent in ('stop', 'stop_cold'):
            host._update_mm_session.assert_awaited_once()
            assert row['mm_session']['status'] == 'stopped'
            host.managed_credentials.reload.assert_awaited_once()
            assert host.publish_status.await_args.args == (2,)
        if next_intent == 'stop_cold':
            await host.observe_once()
            assert host.managed_credentials.reload.await_count == 2
            assert host.phase == 'stopped' and host._credential_retry_at > time.monotonic()
            host._update_mm_session.assert_awaited_once()
            host.owner.prepare.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('halt_during_retry', [False, True])
async def test_stop_retries_only_its_terminal_write_before_acknowledging(halt_during_retry):
    from hummingbot.core.control_errors import ControlConflict

    host, controllers, _ = await setup_host()
    row = running_row(host, controllers, now=1001)
    row.update(desired_state='stopped', control_version=2)
    row['mm_session'].update(status='stopping', generation=1)
    host.publish_status = AsyncMock()
    stopped = MMSession.model_validate({**row['mm_session'], 'status': 'stopped'})
    host._update_mm_session = AsyncMock(side_effect=[ControlConflict('recorder busy'), stopped])

    async def stop_core():
        host.running = host.owner.allow_new_orders = False
        host.hb.trading_core.strategy = None
        host.hb.trading_core.connector_manager.connectors.clear()
        host.hb.trading_core._is_running = False
        return True

    async def flush_halt():
        host.owner.has_pending_halt = False
        host.owner.observe_halt.return_value = True
        row['recovery_state']['halt'] = True

    host.stop_core = AsyncMock(side_effect=stop_core)
    host.owner.flush_pending_halt = AsyncMock(side_effect=flush_halt)

    await host.observe_once()
    host.stop_core.assert_awaited_once()
    host.publish_status.assert_not_awaited()
    assert host.mm_session.status == 'stopping'
    if halt_during_retry:
        host.owner.has_pending_halt = True
        await host.observe_once()
        host.owner.flush_pending_halt.assert_awaited_once()
        assert host.phase == 'halted' and row['recovery_state']['halt']
        host.publish_status.assert_not_awaited()
    await host.observe_once()
    host.stop_core.assert_awaited_once()
    host.validate_selection.assert_awaited_once()
    assert host.mm_session is stopped and host._update_mm_session.await_count == 2
    assert host.phase == ('halted' if halt_during_retry else 'stopped')
    assert not host.owner.allow_new_orders
    host.publish_status.assert_awaited_once_with(2)


@pytest.mark.asyncio
async def test_managed_stop_finishes_while_observational_reader_drains():
    host, controllers, _ = await setup_host()
    row = running_row(host, controllers, now=1001)
    row.update(desired_state='stopped', control_version=2)
    row['mm_session'].update(status='stopping', generation=1)
    host.managed_credentials = SimpleNamespace(loaded=True, reload=AsyncMock(return_value={'okx': 1}))
    host.stop_core = AsyncMock(return_value=True)
    host.publish_status = AsyncMock()
    host.owner.prepare = AsyncMock()
    host.start_strategy = AsyncMock(return_value=True)
    stopped = MMSession.model_validate({**row['mm_session'], 'status': 'stopped'})
    host._update_mm_session = AsyncMock(return_value=stopped)
    reader_started, draining, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def read():
        reader_started.set()
        try:
            await asyncio.Future()
        finally:
            draining.set()
            await release.wait()

    reader = host.reconciliation_task = asyncio.create_task(read())
    try:
        await reader_started.wait()
        await host.observe_once()
        await asyncio.wait_for(draining.wait(), timeout=1)
        assert host.phase == 'stopped' and host.mm_session is stopped
        host.publish_status.assert_awaited_once_with(2)
        assert host.reconciliation_task is reader and not reader.done()
        host.managed_credentials.reload.assert_not_awaited()

        next_session = MMSession.create(stopped.catalogue, stopped.request, rng=random.Random(2))
        row.update(desired_state='running', control_version=3, mm_session=next_session.model_dump(mode='json'))
        await host.observe_once()
        assert host.phase == 'credential_waiting' and host._credential_retry_at is not None
        host.managed_credentials.reload.assert_not_awaited()
        host.owner.prepare.assert_not_awaited()
        assert reader.cancelling() == 1

        release.set()
        await asyncio.gather(reader, return_exceptions=True)
        host._credential_retry_at = time.monotonic() - 1
        await host.observe_once()
        assert host.phase == 'starting' and await host.start_task
        host.managed_credentials.reload.assert_awaited_once()
        host.owner.prepare.assert_awaited_once_with(3, 'life_mm_profiles.yaml')
    finally:
        release.set()
        await asyncio.gather(reader, return_exceptions=True)


@pytest.mark.asyncio
async def test_start_retries_after_funding_commit_outlasts_drain_deadline():
    from hummingbot.core.funding_sync import commit_funding_checkpoint

    host, controllers, _ = await setup_host()
    row = running_row(host, controllers, now=1001)
    session = MMSession.create(host.mm_session.catalogue, host.mm_session.request, rng=random.Random(2))
    row.update(control_version=2, mm_session=session.model_dump(mode='json'))
    host.managed_credentials = SimpleNamespace(loaded=True, reload=AsyncMock(return_value={'okx': 1}))
    host.stop_core = AsyncMock(return_value=True)
    host.publish_status = AsyncMock()
    host.owner.prepare = AsyncMock()
    host.start_strategy = AsyncMock(return_value=True)
    writing, release = threading.Event(), threading.Event()

    def commit(*_):
        writing.set()
        assert release.wait(15)

    writer = host.funding.task = asyncio.create_task(
        commit_funding_checkpoint(SimpleNamespace(commit=commit), 'owner', 1, [], {}))
    try:
        assert await asyncio.to_thread(writing.wait, 2)
        await host.observe_once()
        assert host.phase == 'credential_waiting' and host._credential_retry_at is not None
        assert not writer.done()
        host.owner.prepare.assert_not_awaited()
        host.managed_credentials.reload.assert_not_awaited()

        release.set()
        await asyncio.gather(writer, return_exceptions=True)
        host._credential_retry_at = time.monotonic() - 1
        await host.observe_once()
        assert host.phase == 'starting' and await host.start_task
        host.managed_credentials.reload.assert_awaited_once()
        host.owner.prepare.assert_awaited_once_with(2, 'life_mm_profiles.yaml')
    finally:
        release.set()
        await asyncio.gather(writer, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['recovery_check', 'recovery_reset'])
async def test_recovery_observer_leaves_completed_operation_phase_on_same_control_version(action):
    host, controllers, _ = await setup_host()
    row = running_row(host, controllers, now=1001)
    row['desired_state'] = 'stopped'
    row['mm_session']['status'] = 'stopped'
    host.hb.trading_core.strategy = None
    host.phase = 'stopped'
    host.publish_status = AsyncMock()

    async def complete(_operation_id):
        row['recovery_state'].pop('recovery_operation')

    host.recovery_coordinator = SimpleNamespace(run=AsyncMock(side_effect=complete))
    row['recovery_state']['recovery_operation'] = {'action': action, 'id': 'review'}
    await host.observe_once()
    assert host.phase == ('recovery_checking' if action == 'recovery_check' else 'recovering')
    await host.recovery_task
    await host.observe_once()
    await host.observe_once()

    assert host.recovery_task is None and host.phase == 'stopped'
    assert host.applied_version == row['control_version'] == 1
    assert host.service_status()['reason_code'] == 'operator_stopped'


@pytest.mark.asyncio
async def test_stopped_observer_discards_profile_request_left_by_credential_cleanup():
    host, controllers, _ = await setup_host()
    row = running_row(host, controllers, now=1001)
    row['desired_state'] = 'stopped'
    row['mm_session']['status'] = 'stopped'
    row['recovery_state']['mm_profile_switch'] = {'target': {'id': 'superseded', 'generation': 0},
                                                  'version': 0, 'session_id': host.mm_session.id, 'generation': 0}

    def discard(**kwargs):
        row['recovery_state'].pop('mm_profile_switch')
        return False

    host.store.finish_profile_switch.side_effect = discard
    await host.observe_once()
    assert host.store.finish_profile_switch.call_args.kwargs['error'] == 'session_changed'
    assert not row['recovery_state']


@pytest.mark.asyncio
async def test_observer_reuses_validation_only_for_the_same_persisted_session(monkeypatch):
    host, controllers, _ = await setup_host()
    row = running_row(host, controllers, now=1001)
    host.running = True
    host.owner.listing_bootstrap = None
    monkeypatch.setattr(MMSession, 'model_validate', MagicMock(wraps=MMSession.model_validate))

    await host.observe_once()
    assert MMSession.model_validate.call_count == 1
    host.mm_session.anchors['life_spot']['sources']['BTC-USDT'] = '1'
    row['mm_session'] = deepcopy(row['mm_session'])  # Each PostgreSQL read decodes a new dict.
    await host.observe_once()
    assert host.mm_session.anchors['life_spot']['sources']['BTC-USDT'] == '100'
    assert MMSession.model_validate.call_count == 1

    row['mm_session']['step_index'] += 1
    await host.observe_once()
    assert host.mm_session.step_index == 1
    assert MMSession.model_validate.call_count == 2

    row['mm_session']['step_index'] = 1.0
    with pytest.raises(ValueError, match='step_index'):
        await host.observe_once()
    row['mm_session']['step_index'] = 1

    # A changed catalogue must be checked even when the stored hash is identical.
    row['mm_session']['catalogue']['max_total_amount_quote'] = '-1'
    with pytest.raises(ValueError, match='max_total_amount_quote'):
        await host.observe_once()
    assert MMSession.model_validate.call_count == 4


@pytest.mark.asyncio
async def test_observer_expires_session_even_when_feed_unready_without_restarting_core():
    host, controllers, provider = await setup_host()
    row = running_row(host, controllers, now=4600)
    host.running = True
    provider.ready = False

    def persist(**kwargs):
        session = MMSession.model_validate(row["mm_session"])
        kwargs["change"](session, row["database_now"])
        row["mm_session"] = session.model_dump(mode="json")
        if session.status == "expired":
            row["desired_state"] = "stopped"
        assert kwargs['return_observation']
        return session, row.copy()

    async def stop():
        host.running = False
        return True

    host.store.update_mm_session.side_effect = persist
    host.stop_core = AsyncMock(side_effect=stop)
    host.start_strategy = AsyncMock()
    await host.observe_once()
    assert row["mm_session"]["status"] == "expired"
    assert row["control_version"] == 1
    host.stop_core.assert_awaited_once()
    host.start_strategy.assert_not_awaited()


@pytest.mark.asyncio
async def test_observer_cancels_both_on_one_stale_feed_and_preserves_session_deadline():
    host, controllers, provider = await setup_host()
    row = running_row(host, controllers, now=1001)
    host.running = True
    for key, controller in controllers.items():
        controller._session_admitted = True
        controller.executors_info = [SimpleNamespace(id=key + "-open", is_active=True, is_trading=True)]
    provider.get_order_book.side_effect = lambda name, pair: SimpleNamespace(
        snapshot_uid=980000 if name == "okx_perpetual" else 1000, last_diff_uid=0)
    await host.observe_once()
    assert host.phase == "waiting_for_mm_readiness"
    for controller in controllers.values():
        assert not controller._session_admitted
        assert controller.actions_queue.get_nowait()[0].keep_position
    assert row["mm_session"]["expires_at"] == 4600
    host.store.update_mm_session.assert_not_called()


@pytest.mark.asyncio
async def test_mm_start_uses_the_existing_trading_core_and_runner():
    host, _, _ = await setup_host()
    host.hb.trading_core.start_strategy = AsyncMock(return_value=True)
    row = {"config_type": "mm-session", "config_file_path": "life_mm_profiles.yaml",
           "mm_session": host.mm_session.model_dump(mode="json")}
    assert await host.start_strategy(row)
    args = host.hb.trading_core.start_strategy.call_args.args
    assert args[0] == "v2_with_controllers"
    assert args[2] == "life_mm_profiles.yaml"
    assert len(args[1]["controller_config_overrides"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('changed', [None, 'generation', 'provider', 'unpromoted'])
async def test_only_matching_profile_startup_claims_final_history_once(changed):
    host, _, provider = await setup_host()
    session = host.mm_session
    preparation = profile_switch.ProfileSwitchPreparation(session, provider, [], history_scope=['life_spot'])
    host.profile_switch = preparation
    preparation.promoted = changed != 'unpromoted'
    if changed == 'generation':
        preparation.identity = session.id, session.generation + 1
    core = host.hb.trading_core
    core.retained_market_data_provider = object() if changed == 'provider' else provider
    core.start_strategy = AsyncMock(return_value=True)
    history = SimpleNamespace(task=asyncio.create_task(asyncio.sleep(0)))
    preparation.history = history
    row = dict(config_type='mm-session', config_file_path='life_mm_profiles.yaml', mm_session=session.model_dump())
    try:
        assert await host.start_strategy(row)
        assert core.start_strategy.await_args.kwargs.get('prepared_history') is (None if changed else history)
        assert await host.start_strategy(row)
        assert core.start_strategy.await_args.kwargs.get('prepared_history') is None
    finally:
        await preparation.close()


@pytest.mark.asyncio
async def test_close_discards_handoff_after_ownership_connection_loss():
    host, _, _ = await setup_host()
    pending = SimpleNamespace(close=AsyncMock())
    host.profile_switch = pending
    host.owner.connection = None
    assert await host.close()
    pending.close.assert_awaited_once_with()
    assert host.profile_switch is None


@pytest.mark.asyncio
async def test_acknowledged_spot_buy_does_not_charge_frozen_quote_twice(monkeypatch):
    from test.hummingbot.strategy_v2.controllers.test_inventory_cap_lifecycle import seed_lifecycle, setup_lifecycle

    from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
    from hummingbot.core.data_type.common import TradeType
    from hummingbot.core.data_type.in_flight_order import OrderState

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    host, _, _ = await setup_host()
    host.mm_session.request.market_mode = 'spot'
    cid, = host.mm_session.catalogue.controller_ids(host.mm_session.profile_id, 'spot')
    setup = await setup_lifecycle(monkeypatch, 'okx', TradeType.BUY, id=cid, runtime_config_managed=True,
                                  mm_session_id=host.mm_session.id, mm_generation=host.mm_session.generation, total_amount_quote='120')
    controller = setup.controller
    config = setup.executor.config.model_copy(update={'controller_id': cid, 'entry_price': Decimal('.1'), 'amount': Decimal(600)})
    resident = seed_lifecycle(monkeypatch, controller, config)
    resident.connector.name = 'okx'
    resident.connector.in_flight_orders = {resident.order.client_order_id: resident.order}
    assert resident.order.current_state == OrderState.OPEN and resident.order.exchange_order_id
    controller.executors_info = [resident.executor.executor_info]
    assert not controller.executors_info[0].is_trading
    host.hb.trading_core.strategy.controllers = {cid: controller}
    venue = OkxExchange('', '', '', trading_pairs=['LIFE-USDT'], trading_required=False)
    try:
        # Only an authenticated native observation dates the collateral of a restored quote.
        update = venue._order_update_from_data(resident.order, dict(
            clOrdId=resident.order.client_order_id, ordId=resident.order.exchange_order_id, state='live', uTime='1000000'))
        resident.order.update_with_order_update(update)
        for asset, available, frozen in [('USDT', '40', '60'), ('LIFE', '1000', '0')]:
            venue._update_balance_from_details(dict(ccy=asset, eq='', availEq='', availBal=available, frozenBal=frozen, uTime='1001000'))
        resident.connector.get_balance.side_effect = venue.get_balance
        resident.connector.get_available_balance.side_effect = venue.get_available_balance
        monkeypatch.setattr(type(resident.connector), 'frozen_quote_observation',
                            PropertyMock(side_effect=lambda: venue.frozen_quote_observation), raising=False)
        assert venue.get_available_balance('USDT') == 40 and venue.get_balance('USDT') == 100
        assert resident.order.amount * resident.order.price == 60
        proposed = [a.executor_config for a in controller.create_actions_proposal()]
        sell, = [config for config in proposed if config.side == TradeType.SELL]
        assert sell.amount <= venue.get_available_balance('LIFE')
        sell_order = SimpleNamespace(trading_pair=controller.config.trading_pair, position=PositionAction.OPEN,
                                     trade_type=TradeType.SELL, amount=sell.amount, price=sell.entry_price)
        assert host.mm_runtime_order_ready(resident.connector, sell_order)
        controller.executors_info *= 2
        assert not host.mm_runtime_order_ready(resident.connector, sell_order)
        controller.executors_info = controller.executors_info[:1]
        cash = dict(ccy='USDT', eq='', availEq='', availBal='40', frozenBal='60')
        venue._update_balance_from_details(cash)
        assert not host.mm_runtime_order_ready(resident.connector, sell_order)
        venue._api_request = AsyncMock(return_value={'code': '0', 'data': [{'details': [
            {**cash, 'uTime': '1001000'}, dict(ccy='LIFE', eq='', availEq='', availBal='1000', frozenBal='0')]}]})
        await venue._update_balances()
        assert host.mm_runtime_order_ready(resident.connector, sell_order)
        venue._update_balance_from_details(dict(ccy='USDT', eq='', availEq='', availBal='40', frozenBal='10', uTime='1001000'))
        assert not host.mm_runtime_order_ready(resident.connector, sell_order)
        # An older balance or an unacknowledged entry cannot prove the reservation is reflected.
        venue._update_balance_from_details(dict(ccy='USDT', eq='', availEq='', availBal='40', frozenBal='60', uTime='999000'))
        assert not host.mm_runtime_order_ready(resident.connector, sell_order)
        venue._update_balance_from_details(dict(ccy='USDT', eq='', availEq='', availBal='40', frozenBal='60', uTime='1001000'))
        # Use the native decoder on a millisecond that does not round-trip via str(float).
        timestamp = 1796342400008
        resident.order.current_state = OrderState.PENDING_CREATE
        update = venue._order_update_from_data(resident.order, dict(
            clOrdId=resident.order.client_order_id, ordId=resident.order.exchange_order_id, state='live', uTime=str(timestamp)))
        assert resident.order.update_with_order_update(update)
        venue._update_balance_from_details({**cash, 'uTime': str(timestamp - 1)})
        assert not host.mm_runtime_order_ready(resident.connector, sell_order)
        venue._update_balance_from_details({**cash, 'uTime': str(timestamp)})
        assert host.mm_runtime_order_ready(resident.connector, sell_order)
        resident.order.exchange_order_id = None
        assert not host.mm_runtime_order_ready(resident.connector, sell_order)
        assert host.mm_readiness_reason == 'insufficient_collateral'
    finally:
        await venue._web_assistants_factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('ack_ms,fill_first', [('1000300', False), (None, False), ('invalid', False),
                                               pytest.param('1000300', True, id='fill-before-ack')])
async def test_perpetual_send_credits_only_confirmed_native_order_margin(monkeypatch, ack_ms, fill_first):
    from dataclasses import replace
    from test.hummingbot.strategy_v2.controllers.test_reduction_controller import maker

    from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative
    from hummingbot.core.data_type.common import OrderType
    from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, OrderUpdate
    from hummingbot.core.order_submission_guard import session_order_scope
    from hummingbot.strategy_v2.models.base import RunnableStatus
    from hummingbot.strategy_v2.utils.perpetual_reduction_runtime import ExecutorQuoteState

    host, _, _ = await setup_host()
    host.mm_session.request.market_mode = 'perpetual'
    cid, = host.mm_session.catalogue.controller_ids(host.mm_session.profile_id, 'perpetual')
    controller, connector, state = maker('0', '0', levels=2, total_amount_quote='200', id=cid,
                                         mm_session_id=host.mm_session.id, mm_generation=host.mm_session.generation, leverage=1)
    controller.update_reference = lambda: None
    host.hb.trading_core.strategy.controllers = {cid: controller}
    venue = OkxPerpetualDerivative(trading_pairs=['BTC-USDT'], trading_required=False)
    connector.get_available_balance.side_effect = venue.get_available_balance
    monkeypatch.setattr(type(connector), 'frozen_quote_observation',
                        PropertyMock(side_effect=lambda: getattr(venue, 'frozen_quote_observation', None)), raising=False)
    orders, rows = [], []
    for level, price, size, status, native_id in [('buy_0', '99', '.6', OrderState.OPEN, 'venue-1'),
                                                  ('buy_1', '98', '.1', OrderState.PENDING_CREATE, None)]:
        config = controller.get_executor_config(level, Decimal(price), Decimal(size))
        config.controller_id = cid
        order = InFlightOrder(client_order_id=level, trading_pair=config.trading_pair, trade_type=config.side,
                              order_type=OrderType.LIMIT_MAKER, creation_timestamp=1000, exchange_order_id=native_id,
                              initial_state=status, price=config.entry_price, amount=config.amount, position=PositionAction.OPEN)
        orders.append(order)
        rows.append(ExecutorQuoteState(config, RunnableStatus.RUNNING, False, (level,), (order,)))
    connector.in_flight_orders = {order.client_order_id: order for order in orders}
    state[0] = replace(state[0], executors=tuple(rows))
    fields = dict(ccy='USDT', eq='100', availEq='40.6', frozenBal='59.4', uTime='1001000')
    try:
        venue._set_current_timestamp(1000)
        venue._contract_sizes['BTC-USDT'] = Decimal('.001')
        acknowledged = orders[0]
        acknowledged.current_state = OrderState.PENDING_CREATE
        venue._order_tracker.start_tracking_order(acknowledged)
        row = dict(clOrdId='buy_0', ordId='venue-1', sCode='0')
        if ack_ms is not None:
            row['ts'] = ack_ms
        venue._api_post = AsyncMock(return_value={'code': '0', 'data': [row]})
        # Drive the native POST and await the same tracker task as managed sends.
        tasks = []
        submit = venue._order_tracker.process_order_update

        def capture(update):
            tasks.append(submit(update))
            return tasks[-1]

        monkeypatch.setattr(venue._order_tracker, 'process_order_update', capture)
        if fill_first:
            await venue._process_trade_event_message(dict(clOrdId='buy_0', ordId='venue-1', tradeId='3',
                                                          instId='BTC-USDT-SWAP', side='buy',
                                                          posSide='long', fillSz='1', fillPx='99',
                                                          fee='0', feeCcy='USDT', ts='1001500'))
            assert acknowledged.last_venue_update_ms == 0  # A fill alone does not prove the ACK.
        await venue._place_order_and_process_update(acknowledged, position_action=PositionAction.OPEN)
        await asyncio.gather(*tasks)
        with session_order_scope(host.mm_session.id, host.mm_session.generation, level_id='buy_1'):
            venue._update_balance_from_details({**fields, 'ordFrozen': '59.4', 'uTime': '1000100'})
            assert not host.mm_runtime_order_ready(connector, orders[1])
            venue._update_balance_from_details({**fields, 'ordFrozen': '59.4'})
            assert host.mm_runtime_order_ready(connector, orders[1]) == (ack_ms == '1000300' and not fill_first)
            if fill_first:
                restored = InFlightOrder.from_json(acknowledged.to_json())
                assert acknowledged.last_venue_update_ms == restored.last_venue_update_ms == 1001500
                fields['uTime'] = '1001500'
                venue._update_balance_from_details({**fields, 'ordFrozen': '59.4'})
            await venue._process_order_event_message(dict(state='live', clOrdId='buy_0', ordId='venue-1', side='buy',
                                                          instId='BTC-USDT-SWAP', posSide='long', uTime='1000300'))
            await asyncio.gather(*tasks)
            assert host.mm_runtime_order_ready(connector, orders[1])
            venue._update_balance_from_details(fields)
            assert not host.mm_runtime_order_ready(connector, orders[1])
            venue._update_balance_from_details({**fields, 'ordFrozen': '59.4'})
            bills = [dict(tradeId=str(i), billId=str(i), ordId='venue-1', posSide='long', fillSz='1',
                          instId='BTC-USDT-SWAP', side='buy',
                          fillPx='99', fee='-.001', feeCcy='USDT', ts=str(stamp))
                     for i, stamp in [(2, 1003000), (1, 1001000)]]
            venue._request_order_fills = AsyncMock(return_value={'code': '0', 'data': bills})
            await venue._update_orders_fills([orders[0]])
            orders[0].update_with_order_update(OrderUpdate('BTC-USDT', 1001, OrderState.PARTIALLY_FILLED, 'buy_0'))
            assert orders[0].last_update_timestamp == 1003
            legacy = {**orders[0].to_json(), 'last_update_timestamp': 1001}
            assert InFlightOrder.from_json(legacy).last_venue_update_ms == 1003000
            del legacy['last_venue_update_ms']
            restored = InFlightOrder.from_json(legacy)
            assert restored.last_update_timestamp == 1003 and restored.last_venue_update_ms == 0
            assert not host.mm_runtime_order_ready(connector, orders[1])
            venue._update_balance_from_details({**fields, 'ordFrozen': '59.4', 'uTime': '1003000'})
            assert host.mm_runtime_order_ready(connector, orders[1])
            orders[0].exchange_order_id = None
            assert not host.mm_runtime_order_ready(connector, orders[1])
            assert host.mm_readiness_reason == 'insufficient_collateral'
    finally:
        await venue._web_assistants_factory.close()
