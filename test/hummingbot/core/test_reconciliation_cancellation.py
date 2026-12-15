import asyncio
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock

import pytest

from hummingbot.core.bot_ownership import SHUTDOWN_TIMEOUT_SECONDS, BotOwnership
from hummingbot.core.order_submission_guard import SubmissionBlocked
from hummingbot.core.startup_order_reconciliation import UntrackedOpenOrders


@pytest.fixture
def readiness_startup():
    connector = SimpleNamespace(name='okx', ready=False, in_flight_orders={}, cancel_all=AsyncMock())
    owner = BotOwnership(MagicMock(), 'test')
    owner.config_file_path = 'test.yml'
    owner.allow_new_orders, owner.reconciling = True, True
    state = {}
    owner._read_owner_async = AsyncMock(return_value={'recovery_state': state, 'pending_intents': []})

    async def halt(reason, *, startup_evidence=None, retry=True, **details):
        if startup_evidence is not None:
            state['startup_untracked_orders'] = startup_evidence

    owner._require_recovery_async = AsyncMock(side_effect=halt)
    owner._open_orders = AsyncMock(return_value=[])
    owner._refresh_orders = AsyncMock()
    owner._check_intents = MagicMock()
    core = SimpleNamespace(strategy=SimpleNamespace(config=None),
                           trade_fill_db=SimpleNamespace(assert_persistence_healthy=MagicMock(), get_new_session=MagicMock()),
                           markets_recorder=SimpleNamespace(),
                           connector_manager=SimpleNamespace(connectors={'okx': connector}))
    return SimpleNamespace(owner=owner, connector=connector, core=core, state=state)


@pytest.mark.asyncio
async def test_connector_readiness_joins_owner_read_without_requiring_recovery(readiness_startup, monkeypatch):
    item = readiness_startup
    reading, release = asyncio.Event(), asyncio.Event()
    row = {'recovery_state': item.state, 'pending_intents': []}

    monkeypatch.setattr(item.owner, 'check_owner', MagicMock(side_effect=AssertionError('Startup ownership read must be async')))

    async def read_owner(*, identity_only=False, include_pending=False):
        if identity_only:
            reading.set()
            await release.wait()
        return row

    item.owner._read_owner_async = AsyncMock(side_effect=read_owner)

    async def check_ready():
        try:
            await asyncio.wait_for(reading.wait(), 2)
            assert not item.owner.allow_new_orders
            item.owner._open_orders.assert_not_awaited()
            item.connector.ready = True
        finally:
            release.set()

    ready = asyncio.create_task(check_ready())
    try:
        await item.owner.reconcile(item.core)
        await ready
    finally:
        ready.cancel()
        await asyncio.gather(ready, return_exceptions=True)
    assert item.owner.allow_new_orders
    item.owner._require_recovery_async.assert_not_awaited()


@pytest.mark.asyncio
async def test_stop_can_cancel_initial_ownership_proof_without_latching_halt(readiness_startup):
    entered = asyncio.Event()

    async def read():
        entered.set()
        await asyncio.Future()

    item = readiness_startup
    item.owner._read_owner_async.side_effect = read
    task = asyncio.create_task(item.owner.reconcile(item.core))
    try:
        await asyncio.wait_for(entered.wait(), 2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not item.owner.allow_new_orders and not item.owner.reconciling
    item.owner._open_orders.assert_not_awaited()
    item.owner._require_recovery_async.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['ready', 'stop', 'untracked', 'read_failed'])
async def test_startup_reads_both_open_order_lists_before_touching_orders(readiness_startup, outcome):
    item = readiness_startup
    item.connector.ready = True
    perpetual = SimpleNamespace(name='okx_perpetual', ready=True, in_flight_orders={}, cancel_all=AsyncMock())
    item.core.connector_manager.connectors['okx_perpetual'] = perpetual
    active = set()
    started = asyncio.Event()
    first, second = asyncio.Event(), asyncio.Event()
    first_finished = asyncio.Event()
    read_failure = OSError('order list read failed')

    async def open_orders(connector):
        active.add(connector.name)
        if len(active) == 2:
            started.set()
        try:
            await (first if connector is item.connector else second).wait()
            if connector is item.connector:
                if outcome == 'untracked':
                    return [{'clOrdId': 'unknown'}]
                if outcome == 'read_failed':
                    raise read_failure
            return []
        finally:
            active.remove(connector.name)
            if connector is item.connector:
                first_finished.set()

    item.owner._open_orders.side_effect = open_orders
    task = asyncio.create_task(item.owner.reconcile(item.core))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        assert not item.owner.allow_new_orders
        item.owner._refresh_orders.assert_not_awaited()
        if outcome == 'stop':
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            first.set()
            await asyncio.wait_for(first_finished.wait(), timeout=5)
            item.owner._refresh_orders.assert_not_awaited()
            assert perpetual.name in active and not task.done()
            second.set()
            if outcome == 'ready':
                await task
            else:
                error = UntrackedOpenOrders if outcome == 'untracked' else OSError
                with pytest.raises(error) as caught:
                    await task
                if outcome == 'read_failed':
                    assert caught.value is read_failure
        assert not active
        assert item.owner.allow_new_orders is (outcome == 'ready')
        assert item.owner._refresh_orders.await_count == (2 if outcome == 'ready' else 0)
        assert item.owner._require_recovery_async.await_count == int(outcome in ('untracked', 'read_failed'))
        assert ('startup_untracked_orders' in item.state) is (outcome == 'untracked')
        item.connector.cancel_all.assert_not_awaited()
        perpetual.cancel_all.assert_not_awaited()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_startup_retries_only_the_open_order_list_that_failed(readiness_startup):
    item = readiness_startup
    item.connector.ready = True
    perpetual = SimpleNamespace(ready=True, in_flight_orders={})
    item.core.connector_manager.connectors['okx_perpetual'] = perpetual
    spot_reads = perpetual_reads = 0

    async def open_orders(connector):
        nonlocal spot_reads, perpetual_reads
        if connector is item.connector:
            spot_reads += 1
        else:
            perpetual_reads += 1
            if perpetual_reads < 3:
                raise OSError('GET returned HTTP status is 429.')
        return []

    item.owner._open_orders.side_effect = open_orders
    await item.owner.reconcile(item.core)
    assert (spot_reads, perpetual_reads) == (1, 3)
    assert item.owner.allow_new_orders


@pytest.mark.asyncio
async def test_startup_refreshes_a_stale_successful_open_order_list(readiness_startup, monkeypatch):
    item = readiness_startup
    item.connector.ready = True
    perpetual = SimpleNamespace(ready=True, in_flight_orders={})
    item.core.connector_manager.connectors['okx_perpetual'] = perpetual
    monkeypatch.setattr('hummingbot.core.bot_ownership.OPEN_ORDER_PAGE_TIMEOUT_SECONDS', 0)
    spot_reads = 0

    async def open_orders(connector):
        nonlocal spot_reads
        if connector is item.connector:
            spot_reads += 1
            if spot_reads == 2:
                return [{'clOrdId': 'untracked-on-fresh-read'}]
        return []

    item.owner._open_orders.side_effect = open_orders
    with pytest.raises(UntrackedOpenOrders):
        await item.owner.reconcile(item.core)
    assert spot_reads == 2
    assert not item.owner.allow_new_orders
    item.owner._refresh_orders.assert_not_awaited()


@pytest.mark.asyncio
async def test_startup_refreshes_later_order_list_after_waiting_for_cancel_visibility(readiness_startup, monkeypatch):
    item = readiness_startup
    item.connector.ready = True
    perpetual = SimpleNamespace(ready=True, in_flight_orders={})
    item.core.connector_manager.connectors['okx_perpetual'] = perpetual
    early_read = asyncio.Event()
    late_order = {'clOrdId': 'untracked-after-spot-proof'}

    async def open_orders(connector):
        if connector is item.connector:
            return [{'clOrdId': 'old-spot-cancel'}]
        if early_read.is_set():
            return [late_order]
        early_read.set()
        return []

    async def visibility(owner, manager, connector, orders, known, *, read, read_storage, managed):
        if connector is item.connector:
            await asyncio.wait_for(early_read.wait(), timeout=5)
            return True
        assert orders == [late_order]
        raise UntrackedOpenOrders({'reason_code': 'untracked_order_identity_unproven'})

    item.owner._open_orders.side_effect = open_orders
    monkeypatch.setattr('hummingbot.core.bot_ownership.reconcile_open_order_visibility', visibility)
    with pytest.raises(UntrackedOpenOrders):
        await item.owner.reconcile(item.core)
    assert item.owner._open_orders.await_count == 3
    item.owner._refresh_orders.assert_not_awaited()
    assert not item.owner.allow_new_orders
    assert item.state['startup_untracked_orders']['reason_code'] == 'untracked_order_identity_unproven'


@pytest.fixture
def reconciliation_deadlines(monkeypatch):
    # Observe when the budget starts without imposing a 20 ms deadline on
    # successful work after the connector or the read-only phase recovers.
    started = []
    wait_for = asyncio.wait_for

    async def observe(awaitable, timeout):
        if timeout == 30:
            started.append(asyncio.current_task())
        return await wait_for(awaitable, timeout)

    monkeypatch.setattr('hummingbot.core.bot_ownership.asyncio.wait_for', observe)
    return started


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['recover', 'stop', 'prior_halt'])
async def test_connector_outage_outlasts_reconciliation_deadline_without_inventing_halt(
        readiness_startup, reconciliation_deadlines, outcome):
    item = readiness_startup
    if outcome == 'prior_halt':
        item.state.update(halt=True, reason='existing unresolved send')
    waiting = asyncio.Event()

    async def read_owner(*, identity_only=False, include_pending=False):
        if identity_only:
            waiting.set()
        return item.owner._read_owner_async.return_value

    item.owner._read_owner_async.side_effect = read_owner
    task = asyncio.create_task(item.owner.reconcile(item.core))
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        assert not reconciliation_deadlines
        assert not task.done(), 'Connector readiness consumed the reconciliation deadline'
        assert not item.owner.allow_new_orders and item.owner.reconciling
        item.owner._open_orders.assert_not_awaited()
        item.connector.cancel_all.assert_not_awaited()
        item.owner._check_intents.assert_not_called()
        item.owner._require_recovery_async.assert_not_awaited()
        if outcome == 'stop':
            from hummingbot.cli.service import ServiceHost
            from hummingbot.client.config.runtime_config import RuntimeSettings

            host = ServiceHost(RuntimeSettings.from_environment({'DATABASE_URL': 'postgresql://unused/test'}),
                               asyncio.Event(), MagicMock())
            host.owner, host.hb = item.owner, SimpleNamespace(trading_core=item.core)
            host.start_task, host.phase, host.bootstrapped = task, 'starting', True
            item.core._is_running = True
            item.owner.shutdown_core = AsyncMock(return_value=True)
            for path, status in (('/startup', 200), ('/live', 200), ('/ready', 503)):
                assert (await host.health(SimpleNamespace(path=path))).status == status
            loop = asyncio.get_running_loop()
            before_stop = loop.time()
            assert await asyncio.wait_for(host.stop_core(), 1)
            after_stop = loop.time()
            assert task.cancelled() and host.start_task is None
            item.owner.shutdown_core.assert_awaited_once_with(item.core, deadline=ANY)
            deadline = item.owner.shutdown_core.await_args.kwargs['deadline']
            assert before_stop + SHUTDOWN_TIMEOUT_SECONDS <= deadline <= after_stop + SHUTDOWN_TIMEOUT_SECONDS
        else:
            item.connector.ready = True
            if outcome == 'prior_halt':
                with pytest.raises(SubmissionBlocked, match='prior unresolved'):
                    await asyncio.wait_for(task, 1)
                assert item.state == {'halt': True, 'reason': 'existing unresolved send'}
            else:
                await asyncio.wait_for(task, 1)
                assert item.owner.allow_new_orders
            item.owner._open_orders.assert_awaited_once()
            item.owner._check_intents.assert_called_once()
            item.core.trade_fill_db.assert_persistence_healthy.assert_called_once()
        assert reconciliation_deadlines == ([] if outcome == 'stop' else [task])
        assert item.owner.allow_new_orders is (outcome == 'recover')
        assert not item.owner.reconciling
        item.owner._require_recovery_async.assert_not_awaited()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['recover', 'stop', 'read_deadline'])
async def test_managed_read_only_recovery_does_not_spend_the_cancellation_deadline(
        readiness_startup, monkeypatch, reconciliation_deadlines, outcome):
    item = readiness_startup
    item.connector.ready = True
    row = {'config_type': 'mm-session', 'recovery_state': item.state, 'pending_intents': []}
    item.owner._read_owner_async.return_value = row
    item.owner._publish_startup_checkpoint = AsyncMock(return_value={'cold_recovery_supported': True})
    reading, release = asyncio.Event(), asyncio.Event()

    async def delayed_read(_):
        reading.set()
        await release.wait()
        return []

    if outcome == 'read_deadline':
        monkeypatch.setattr('hummingbot.core.bot_ownership.STARTUP_OPEN_ORDER_PROOF_SECONDS', .02)
    item.owner._open_orders.side_effect = delayed_read
    task = asyncio.create_task(item.owner.reconcile(item.core))
    try:
        if outcome == 'read_deadline':
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(task, 1)
            item.owner._require_recovery_async.assert_awaited_once()
            assert item.owner._require_recovery_async.await_args.kwargs['runtime_reason'] == 'startup_open_orders_failed'
            assert not reconciliation_deadlines
            assert not item.owner.allow_new_orders
            item.connector.cancel_all.assert_not_awaited()
            return
        await asyncio.wait_for(reading.wait(), 1)
        assert not reconciliation_deadlines
        assert not task.done()
        assert not item.owner.allow_new_orders
        item.owner._refresh_orders.assert_not_awaited()
        item.connector.cancel_all.assert_not_awaited()
        if outcome == 'stop':
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            release.set()
            await asyncio.wait_for(task, 1)
        assert reconciliation_deadlines == ([task] if outcome == 'recover' else [])
        assert item.owner.allow_new_orders is (outcome == 'recover')
        item.owner._require_recovery_async.assert_not_awaited()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('phase,managed', [('open_orders_read', False), ('cancel_orders', False), ('cancel_orders', True)])
async def test_readiness_fix_preserves_bounded_exchange_reconciliation(readiness_startup, monkeypatch, phase, managed):
    item = readiness_startup
    item.connector.ready = True
    if managed:
        item.owner._read_owner_async.return_value['config_type'] = 'mm-session'
    wait_for = asyncio.wait_for

    async def short_deadline(awaitable, timeout):
        return await wait_for(awaitable, .02 if timeout == 30 else timeout)

    async def blocked(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr('hummingbot.core.bot_ownership.asyncio.wait_for', short_deadline)
    if phase == 'open_orders_read':
        item.owner._open_orders.side_effect = blocked
    else:
        item.connector.in_flight_orders['order'] = SimpleNamespace(is_open=True)
        item.connector.cancel_all.side_effect = blocked
    with pytest.raises(asyncio.TimeoutError):
        await wait_for(item.owner.reconcile(item.core), 1)
    assert not item.owner.allow_new_orders and not item.owner.reconciling
    item.owner._require_recovery_async.assert_awaited_once()
    if phase == 'cancel_orders':
        assert item.owner._require_recovery_async.await_args.kwargs['runtime_reason'] == 'startup_cancel_failed'
    item.owner._check_intents.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('phase,halt', [('readiness', False), ('open_orders_read', False), ('cancel_orders', True)])
async def test_reconciliation_cancel_distinguishes_readonly_startup_from_uncertain_exchange_effects(phase, halt):
    entered = asyncio.Event()

    async def blocked(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()
    order = SimpleNamespace(is_open=True)
    connector = SimpleNamespace(ready=phase != 'readiness', in_flight_orders={'order': order} if halt else {},
                                cancel_all=blocked)
    owner = BotOwnership(MagicMock(), 'test')
    owner.config_file_path = 'test.yml'
    owner.allow_new_orders = True
    owner.reconciling = True
    owner._read_owner_async = AsyncMock(return_value={'recovery_state': {}, 'pending_intents': []})
    owner._require_recovery_async = AsyncMock()
    owner._open_orders = blocked if phase == 'open_orders_read' else AsyncMock(return_value=[])
    owner._refresh_orders = AsyncMock()
    core = SimpleNamespace(strategy=SimpleNamespace(config=None), trade_fill_db=MagicMock(),
                           connector_manager=SimpleNamespace(connectors={'okx': connector}))
    task = asyncio.create_task(owner.reconcile(core))
    if phase == 'readiness':
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    else:
        await asyncio.wait_for(entered.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not owner.allow_new_orders and not owner.reconciling
    assert owner._require_recovery_async.await_count == int(halt)


@pytest.mark.asyncio
@pytest.mark.parametrize('config_type,expected', [('mm-session', True), ('script', False)])
async def test_managed_runtime_baseline_does_not_require_an_enabled_drawdown_policy(config_type, expected):
    owner = BotOwnership(MagicMock(), 'test')
    owner.config_file_path = 'life_mm_profiles.yaml'
    owner._read_owner_async = AsyncMock(return_value={'config_type': config_type, 'recovery_state': {}, 'pending_intents': []})
    row = {'control_version': owner.version, 'config_file_path': owner.config_file_path, 'desired_state': 'running'}
    owner._retry_recovery_write = AsyncMock(side_effect=lambda change: change(None, row, {})[1])
    owner._check_intents = MagicMock()
    recorder = SimpleNamespace(checkpoint_for_startup=MagicMock(return_value=True))
    core = SimpleNamespace(strategy=SimpleNamespace(config=None, controllers={}),
                           trade_fill_db=SimpleNamespace(assert_persistence_healthy=MagicMock()),
                           markets_recorder=recorder, connector_manager=SimpleNamespace(connectors={}))
    await owner.reconcile(core)
    assert recorder.checkpoint_for_startup.call_count == int(expected)
    assert owner.automatic_recovery.status['cold_recovery_supported'] is expected
    assert owner.allow_new_orders


@pytest.mark.asyncio
async def test_verified_managed_startup_clears_legacy_idle_reservation(readiness_startup):
    item = readiness_startup
    item.connector.ready = True
    legacy = dict(phase='idle', isolated=True, quarantined_orders=5, admission_mode='funded_spot_sell',
                  reserved_base={'BTC': '0.1'}, reserved_quote_worst_case='49.58', order_id='resolved')
    item.owner.automatic_recovery.status.update(legacy)
    item.state['automatic_recovery'] = dict(legacy)
    row = dict(config_type='mm-session', control_version=item.owner.version, config_file_path=item.owner.config_file_path,
               desired_state='running', pending_intents=[], recovery_state=item.state)
    item.owner._read_owner_async.return_value = row
    item.owner._retry_recovery_write = AsyncMock(side_effect=lambda change: change(None, row, item.state)[1])
    item.core.markets_recorder.checkpoint_for_startup = MagicMock(return_value=True)
    await item.owner.reconcile(item.core)
    saved = item.state['automatic_recovery']
    assert item.owner.allow_new_orders and saved == item.owner.automatic_recovery.status
    assert saved['phase'] == 'idle' and saved['cold_recovery_supported'] is True
    assert not saved.get('isolated') and not saved.get('quarantined_orders') and saved.get('order_id') is None


@pytest.mark.asyncio
@pytest.mark.parametrize('unresolved', [False, True])
async def test_explicit_start_retires_only_a_fully_settled_previous_recovery_scope(unresolved):
    owner = BotOwnership(MagicMock(), 'test')
    old = owner.automatic_recovery
    old.status.update(phase='settled_stopped', reason_code='current_control_blocks_resume')
    old.resume_scope = ('previous-session', 1)
    owner.config_file_path = 'life_mm_profiles.yaml'
    owner._read_owner_async = AsyncMock(return_value={'config_type': 'mm-session', 'recovery_state': {}, 'pending_intents': []})
    owner._retry_recovery_write = AsyncMock(return_value={'cold_recovery_supported': True})
    owner._require_recovery_async = AsyncMock()
    owner._check_intents = MagicMock(side_effect=SubmissionBlocked('Unresolved order') if unresolved else None)
    core = SimpleNamespace(strategy=SimpleNamespace(config=None, controllers={}),
                           trade_fill_db=SimpleNamespace(assert_persistence_healthy=MagicMock()),
                           markets_recorder=SimpleNamespace(checkpoint_for_startup=MagicMock(return_value=True)),
                           connector_manager=SimpleNamespace(connectors={}))
    if unresolved:
        with pytest.raises(SubmissionBlocked):
            await owner.reconcile(core)
        assert owner.automatic_recovery is old and old.active
        assert not owner.allow_new_orders
    else:
        await owner.reconcile(core)
        assert not owner.automatic_recovery.active, 'The old session still revokes the new controller admission'
        assert owner.automatic_recovery.resume_scope is None
        assert owner.allow_new_orders
