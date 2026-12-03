"""Real owner-fenced pause persistence, independent of profile/session identity."""
import asyncio
import threading
from contextlib import ExitStack
from test.hummingbot.strategy_v2.controllers.test_life_mm import configuration, make_controller
from test.hummingbot.strategy_v2.controllers.test_volatility_defense import defense_policy
from test.integration.postgres.test_ownership import owned as _owned, reconciliation_core
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import event, text

owned = _owned


def controller():
    return make_controller(configuration(
        runtime_config_managed=True, mm_session_id='session', mm_generation=0,
        quote_guards=dict(enabled=True, max_deviation_bps='200', resume_deviation_bps='100'),
        spread_policy=defense_policy()))[0]


def checkpoints(context, item):
    from hummingbot.core.volatility_defense import VolatilityCheckpoints
    context.market.account_uid, context.market.trading_environment = 'account-A', 'demo'
    result = VolatilityCheckpoints(context.owner, {item.config.id: item})
    assert context.loop.run_until_complete(result.attach())
    return result


def test_pause_restores_across_profile_identity_and_clears_only_after_checkpoint(owned):
    first = controller()
    checkpoints(owned, first)
    first._spread_policy.defense.state = 'paused'
    assert owned.loop.run_until_complete(first.sync_volatility_checkpoint())
    saved = owned.store.read()['recovery_state']['volatility_defense']
    assert len(saved['pauses']) == 1
    other = controller()
    other.config = other.config.model_copy(update={'id': 'different-profile-controller', 'mm_session_id': 'other-session'})
    checkpoints(owned, other)
    assert other._spread_policy.defense.state == 'paused'
    assert other._spread_policy.size_factor(1000) == 0
    other._spread_policy.defense.state = 'reduced'
    assert owned.loop.run_until_complete(other.sync_volatility_checkpoint())
    assert owned.store.read()['recovery_state']['volatility_defense']['pauses'] == {}


def test_stale_control_version_cannot_clear_pause(owned):
    item = controller()
    checkpoints(owned, item)
    item._spread_policy.defense.state = 'paused'
    assert owned.loop.run_until_complete(item.sync_volatility_checkpoint())
    owned.store.control(expected_version=1, desired_state='stopped')
    item._spread_policy.defense.state = 'reduced'
    assert not owned.loop.run_until_complete(item.sync_volatility_checkpoint())
    assert item._volatility_saved_pause
    assert owned.store.read()['recovery_state']['volatility_defense']['pauses']


@pytest.mark.parametrize('account_uid', [None, 'account-B'], ids=['missing', 'changed'])
@pytest.mark.parametrize('wait', ['row', 'after_update'])
def test_pause_clear_rechecks_account_before_commit(owned, account_uid, wait):
    from hummingbot.core.order_submission_guard import SubmissionBlocked

    item = controller()
    checkpoints(owned, item)
    item._spread_policy.defense.state = 'paused'
    assert owned.loop.run_until_complete(item.sync_volatility_checkpoint())
    before = owned.store.read()['recovery_state']['volatility_defense']
    item._spread_policy.defense.state = 'reduced'
    entered, resume = asyncio.Event(), threading.Event()

    def observe(connection, cursor, statement, parameters, context, many):
        if wait == 'row' and context.execution_options.get('ownership_row_writer') == 'owner_recovery':
            owned.loop.call_soon_threadsafe(entered.set)
        if wait == 'after_update' and statement.startswith('UPDATE bot_state SET recovery_state='):
            owned.loop.call_soon_threadsafe(entered.set)
            assert resume.wait(5)

    async def exercise():
        signal = 'before_cursor_execute' if wait == 'row' else 'after_cursor_execute'
        event.listen(owned.engine, signal, observe)
        try:
            with ExitStack() as locks:
                if wait == 'row':
                    locks.enter_context(owned.engine.begin()).execute(text('SELECT bot_id FROM bot_state FOR UPDATE'))
                clearing = asyncio.create_task(item.sync_volatility_checkpoint())
                try:
                    await asyncio.wait_for(entered.wait(), 3)
                    owned.market.account_uid = account_uid
                finally:
                    resume.set()
            with pytest.raises((ValueError, SubmissionBlocked)):
                await asyncio.wait_for(clearing, 3)
        finally:
            event.remove(owned.engine, signal, observe)

    owned.loop.run_until_complete(exercise())
    assert item._volatility_saved_pause
    assert owned.store.read()['recovery_state']['volatility_defense'] == before
    restored = controller()
    checkpoints(owned, restored)
    assert restored._spread_policy.defense.state == 'paused'
    restored._spread_policy.defense.state = 'reduced'
    assert owned.loop.run_until_complete(restored.sync_volatility_checkpoint())
    assert not owned.store.read()['recovery_state']['volatility_defense']['pauses']


def test_stop_racing_first_pause_write_cannot_discard_known_breach(owned):
    item = controller()
    checkpoints(owned, item)
    item._spread_policy.defense.state = 'paused'
    owned.store.control(expected_version=1, desired_state='stopped')
    assert owned.loop.run_until_complete(item.sync_volatility_checkpoint())
    assert owned.store.read()['recovery_state']['volatility_defense']['pauses']


@pytest.mark.parametrize('account_uid', ['account-A', None])
def test_cancelling_controller_while_volatility_pause_waits_still_records_breach(owned, account_uid):
    item = controller()
    checkpoints(owned, item)
    owned.market.account_uid = account_uid
    item._spread_policy.defense.state = 'paused'
    attempted, loop_thread = asyncio.Event(), threading.get_ident()

    def observe(connection, cursor, statement, parameters, context, many):
        if 'FOR UPDATE' in statement.upper() and 'bot_state' in statement:
            assert threading.get_ident() != loop_thread
            owned.loop.call_soon_threadsafe(attempted.set)

    async def exercise():
        with owned.engine.begin() as blocker:
            blocker.execute(text('SELECT bot_id FROM bot_state FOR UPDATE'))
            event.listen(owned.engine, 'before_cursor_execute', observe)
            try:
                saving = asyncio.create_task(item.sync_volatility_checkpoint())
                await asyncio.wait_for(attempted.wait(), 2)
                saving.cancel()
                await asyncio.sleep(0)
                assert not saving.done() and not item._volatility_saved_pause
            finally:
                event.remove(owned.engine, 'before_cursor_execute', observe)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(saving, 3)

    owned.loop.run_until_complete(exercise())
    assert owned.store.read()['recovery_state']['volatility_defense']['pauses']


def test_halt_allows_recording_breach_but_never_automatic_clearing(owned):
    item = controller()
    checkpoints(owned, item)
    owned.owner.require_recovery('test_review_required')
    item._spread_policy.defense.state = 'paused'
    assert owned.loop.run_until_complete(item.sync_volatility_checkpoint())
    item._spread_policy.defense.state = 'reduced'
    assert not owned.loop.run_until_complete(item.sync_volatility_checkpoint())
    state = owned.store.read()['recovery_state']
    assert state['halt'] and state['volatility_defense']['pauses']


@pytest.mark.parametrize('current_uid', [None, 'account-B'], ids=['missing', 'replaced'])
def test_runtime_pause_survives_abrupt_takeover_without_current_account_identity(owned, current_uid):
    from hummingbot.core.bot_ownership import BotOwnership
    from hummingbot.core.volatility_defense import VolatilityCheckpoints

    item = controller()
    risk = owned.owner.volatility_checkpoints = checkpoints(owned, item)
    owned.market.account_uid = current_uid
    item._spread_policy.defense.state = 'paused'

    async def exercise():
        async with owned.recorder.order_writes:
            try:
                assert not risk.ready()
                assert await item.sync_volatility_checkpoint()
            finally:
                # Abrupt owner loss cannot run stop_core or flush shutdown checkpoints.
                physical, owned.owner.connection = owned.owner.connection, None
                physical.invalidate()
                physical.close()
        successor = BotOwnership(owned.engine, owned.store.bot_id)
        assert successor.try_acquire()
        try:
            owned.market.account_uid = 'account-A'
            successor.connectors = {'okx': owned.market}
            replacement = controller()
            assert await VolatilityCheckpoints(successor, {replacement.config.id: replacement}).attach()
            assert replacement._volatility_saved_pause
            assert replacement._spread_policy.size_factor(1000) == 0
        finally:
            successor.release()

    owned.loop.run_until_complete(exercise())


@pytest.mark.parametrize('idle_runtime', [False, True])
def test_shutdown_preserves_pause_if_account_identity_is_temporarily_unavailable(owned, idle_runtime):
    from hummingbot.cli.service import ServiceHost
    from hummingbot.client.config.runtime_config import RuntimeSettings

    item = controller()
    owned.owner.volatility_checkpoints = checkpoints(owned, item)
    item._spread_policy.defense.state = 'paused'
    owned.market.account_uid = None
    core = reconciliation_core(owned)

    async def shutdown(**kwargs):
        await core.after_order_cancellation()
        return True

    core.shutdown = AsyncMock(side_effect=shutdown)
    host = ServiceHost(RuntimeSettings.from_environment({'DATABASE_URL': 'postgresql://unused/test'}), asyncio.Event(), MagicMock())
    host.owner = owned.owner
    host.hb = SimpleNamespace(trading_core=core)
    if idle_runtime:
        core.strategy = None
        core.connector_manager.connectors = {}
        core._is_running = False

    async def exercise():
        assert await item.sync_volatility_checkpoint()
        assert not owned.owner.volatility_checkpoints.ready()
        assert await host.stop_core()

    owned.loop.run_until_complete(exercise())
    saved = owned.store.read()['recovery_state']['volatility_defense']
    assert saved['binding']['account_id'] == 'account-A' and saved['pauses']


@pytest.mark.parametrize('desired', ['stopped', 'running'])
def test_shutdown_persists_pause_even_if_the_controller_write_exhausts_its_retry_window(owned, monkeypatch, desired):
    from hummingbot.core.order_submission_guard import SubmissionBlocked
    from hummingbot.core.volatility_defense import VolatilityCheckpoints

    item = controller()
    owned.owner.volatility_checkpoints = checkpoints(owned, item)
    item._spread_policy.defense.state = 'paused'
    owned.store.control(expected_version=1, desired_state=desired, config_file_path='test.yml', config_type='v1-strategy')
    core = reconciliation_core(owned)
    entered, miss, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    retry = owned.owner._retry_recovery_write

    async def expire_pause(change):
        result, _ = await owned.owner._drain_recovery_write(change, nowait=True)
        assert result is None
        miss.set()
        await cancelled.wait()
        return None

    async def shutdown(**kwargs):
        entered.set()
        await miss.wait()
        saving.cancel()
        cancelled.set()
        with pytest.raises(SubmissionBlocked, match='pause could not acquire storage'):
            await saving
        await core.after_order_cancellation()
        return True

    core.shutdown = AsyncMock(side_effect=shutdown)

    async def exercise():
        nonlocal saving
        stopping = asyncio.create_task(owned.owner.shutdown_core(core))
        await asyncio.wait_for(entered.wait(), 2)
        with owned.engine.begin() as blocker:
            blocker.execute(text('SELECT bot_id FROM bot_state FOR UPDATE'))
            monkeypatch.setattr(owned.owner, '_retry_recovery_write', expire_pause)
            saving = asyncio.create_task(item.sync_volatility_checkpoint())
            await asyncio.wait_for(cancelled.wait(), 2)
        monkeypatch.setattr(owned.owner, '_retry_recovery_write', retry)
        assert await asyncio.wait_for(stopping, 3)
        replacement = controller()
        assert await VolatilityCheckpoints(owned.owner, {replacement.config.id: replacement}).attach()
        assert replacement._volatility_saved_pause

    saving = None
    owned.loop.run_until_complete(exercise())
    assert not owned.store.read()['recovery_state'].get('halt')


@pytest.mark.parametrize('pause_first', [True, False])
def test_successor_restores_pause_when_identity_disappears_and_stop_times_out(owned, monkeypatch, pause_first):
    from test.integration.postgres.test_shutdown_recorder_contention import shutdown_host

    from hummingbot.core.bot_ownership import SHUTDOWN_TIMEOUT_SECONDS, BotOwnership
    from hummingbot.core.volatility_defense import VolatilityCheckpoints

    with owned.engine.begin() as db:
        db.execute(text("UPDATE bot_state SET config_type='mm-session'"))
    assert owned.recorder.ensure_runtime_checkpoint()
    item = controller()
    owned.owner.volatility_checkpoints = checkpoints(owned, item)
    host = shutdown_host(owned, reconciliation_core(owned))
    entered, resume = asyncio.Event(), asyncio.Event()
    clock, elapsed = owned.loop.time, 0.
    monkeypatch.setattr(owned.loop, 'time', lambda: clock() + elapsed)

    async def blocked(**kwargs):
        entered.set()
        await resume.wait()

    host.hb.trading_core.shutdown = blocked

    async def pause():
        owned.market.account_uid = None
        item._spread_policy.defense.state = 'paused'
        assert await item.sync_volatility_checkpoint()

    async def exercise():
        nonlocal elapsed
        if pause_first:
            await pause()
        stopping = asyncio.create_task(host.stop_core())
        try:
            await asyncio.wait_for(entered.wait(), 3)
            if not pause_first:
                await pause()
            async with asyncio.timeout(2):
                while not (owned.store.read()['recovery_state'].get('volatility_defense') or {}).get('pauses'):
                    await asyncio.sleep(.01)
            assert not stopping.done()
            elapsed = SHUTDOWN_TIMEOUT_SECONDS + 1
            assert await asyncio.wait_for(stopping, 2) is False
            physical, owned.owner.connection = owned.owner.connection, None
            physical.invalidate()
            physical.close()
            successor = BotOwnership(owned.engine, owned.store.bot_id)
            try:
                assert successor.try_acquire()
                owned.market.account_uid = 'account-A'
                successor.connectors = {'okx': owned.market}
                replacement = controller()
                assert await VolatilityCheckpoints(successor, {replacement.config.id: replacement}).attach()
                assert replacement._spread_policy.defense.state == 'paused'
                assert replacement._spread_policy.size_factor(1000) == 0
            finally:
                successor.release()
        finally:
            resume.set()
            await asyncio.gather(stopping, return_exceptions=True)

    owned.loop.run_until_complete(exercise())


def test_failed_checkpoint_cannot_reopen_admission(owned, monkeypatch):
    item = controller()
    checkpoints(owned, item)
    item._spread_policy.defense.state = 'paused'
    assert owned.loop.run_until_complete(item.sync_volatility_checkpoint())
    original = owned.owner._write_recovery_transaction

    def fail(change, **kwargs):
        def rollback(connection, row, state):
            change(connection, row, state)
            raise RuntimeError('simulated transaction rollback')
        return original(rollback, **kwargs)
    monkeypatch.setattr(owned.owner, '_write_recovery_transaction', fail)
    item._spread_policy.defense.state = 'reduced'
    with pytest.raises(RuntimeError):
        owned.loop.run_until_complete(item.sync_volatility_checkpoint())
    assert item._volatility_saved_pause
    assert owned.store.read()['recovery_state']['volatility_defense']['pauses']


def test_shutdown_joins_pause_writer_if_controller_already_acknowledged_it(owned, monkeypatch):
    from hummingbot.core.order_submission_guard import SubmissionBlocked

    item = controller()
    owner = owned.owner
    risk = owner.volatility_checkpoints = checkpoints(owned, item)
    item._spread_policy.defense.state = 'paused'
    owned.market.account_uid = None
    returned, resume = asyncio.Event(), threading.Event()
    write = owner._write_recovery_transaction
    retry = owner._retry_recovery_write

    def finish_write(change, **kwargs):
        result = write(change, **kwargs)
        if result and kwargs.get('commit_if') is not None and not returned.is_set():
            owned.loop.call_soon_threadsafe(returned.set)
            assert resume.wait(5)
        return result

    async def after_shutdown_write(change):
        await asyncio.wait_for(returned.wait(), 3)
        return await retry(change)

    monkeypatch.setattr(owner, '_write_recovery_transaction', finish_write)
    monkeypatch.setattr(owner, '_retry_recovery_write', after_shutdown_write)

    async def exercise():
        deadline = owned.loop.time() + 5
        async with owner.persist_shutdown_risk(deadline):
            try:
                assert await item.sync_volatility_checkpoint()
                assert not risk.pending_pauses()
                with pytest.raises(SubmissionBlocked):
                    owner.release()
                flushing = asyncio.create_task(owner.flush_shutdown_risk(deadline))
                await asyncio.sleep(0)
                assert not flushing.done()
            finally:
                resume.set()
            assert await flushing
        owner.release()
        assert not owner.lost

    owned.loop.run_until_complete(exercise())


def test_clean_owner_restart_restores_pause_without_offline_recovery_credit(owned):
    from hummingbot.core.bot_ownership import BotOwnership
    from hummingbot.core.volatility_defense import VolatilityCheckpoints
    item = controller()
    checkpoints(owned, item)
    item._spread_policy.defense.state = 'paused'
    assert owned.loop.run_until_complete(item.sync_volatility_checkpoint())
    owned.owner._mutate_recovery(lambda state: state.update(runtime_active=False))
    owned.owner.release()
    replacement = BotOwnership(owned.engine, owned.store.bot_id)
    try:
        assert replacement.try_acquire()
        asyncio.run(replacement.prepare(1, 'test.yml'))
        replacement.connectors = {'okx': owned.market}
        new = controller()
        assert owned.loop.run_until_complete(VolatilityCheckpoints(replacement, {new.config.id: new}).attach())
        assert new._spread_policy.defense.state == 'paused'
        assert new._spread_policy.defense.good_since is None
        assert new._spread_policy.defense.good_samples == 0
    finally:
        replacement.release()


def test_control_api_cannot_remove_paused_policy(owned):
    import asyncio
    from test.hummingbot.client.config.test_mm_profiles import CATALOGUE

    from hummingbot.client.config.mm_profiles import MMProfilesConfig
    from hummingbot.core.control_errors import ControlConflict
    item = controller()
    checkpoints(owned, item)
    item._spread_policy.defense.state = 'paused'
    assert owned.loop.run_until_complete(item.sync_volatility_checkpoint())
    owned.store.control(expected_version=1, desired_state='stopped')
    catalogue = asyncio.run(MMProfilesConfig.load(CATALOGUE))
    with pytest.raises(ControlConflict) as caught:
        owned.store.request_mm_session(action='start', expected_version=2, catalogue=catalogue,
                                       request=dict(market_mode='spot', profile_id='sideways', duration_seconds=60))
    assert caught.value.code == 'volatility_pause_policy_bound'
    assert owned.store.read()['control_version'] == 2


def demo_defense_catalogue(owned):
    from test.hummingbot.client.config.test_mm_profiles import DEMO_CATALOGUE

    from hummingbot.client.config.mm_profiles import MMProfilesConfig
    raw = owned.loop.run_until_complete(MMProfilesConfig.load(DEMO_CATALOGUE)).model_dump(mode='json')
    raw['markets']['spot']['spread_policy']['volatility'].update(min_multiplier='1', defense=defense_policy()['volatility']['defense'])
    return raw


@pytest.mark.parametrize('market_mode, repeat', [('both', False), ('spot', True), ('perpetual', False)])
def test_random_draw_rechecks_committed_pause_and_allows_overall_expiry(owned, market_mode, repeat):
    from hummingbot.client.config.mm_profiles import MMProfilesConfig
    from hummingbot.core.control_errors import ControlConflict
    from hummingbot.core.mm_session import MMSessionRequest

    catalogue = MMProfilesConfig.model_validate(demo_defense_catalogue(owned))
    version = owned.store.control(expected_version=1, desired_state='stopped')
    request = MMSessionRequest(market_mode=market_mode, selection='random', profile_ids=['sideways', 'follow_market'],
                               duration_seconds=600, step_duration_seconds=60)
    started = owned.store.request_mm_session(action='start', expected_version=version, catalogue=catalogue, request=request,
                                             rng=SimpleNamespace(choice=lambda pool: 'sideways'))
    version, session_id = started['control_version'], started['session_id']
    update = dict(owner_uuid=owned.owner.owner_uuid, owner_generation=owned.owner.generation, version=version,
                  session_id=session_id, generation=0, advisory_lock=owned.owner._advisory_lock_exists())
    anchors = {c.id: {'life': '100', 'sources': {ref.pair: '100' for ref in c.references}}
               for c in catalogue.controller_configs('sideways', market_mode, None)}
    original = owned.store.update_mm_session(**update, change=lambda session, now: session.ready(now=now - 65, anchors=anchors))
    owned.loop.run_until_complete(owned.owner.prepare(version, 'life_mm_profiles.yaml'))
    config, = catalogue.controller_configs('sideways', 'spot', None)
    item, _ = make_controller(config.model_copy(update={'mm_session_id': session_id, 'mm_generation': 0}))
    checkpoints(owned, item)
    item._spread_policy.defense.state = 'paused'
    assert owned.loop.run_until_complete(item.sync_volatility_checkpoint())

    def draw(session, now):
        session.advance(now=now, rng=SimpleNamespace(choice=lambda pool: 'follow_market'), repeat=repeat)

    if market_mode == 'perpetual':
        drawn = owned.store.update_mm_session(**update, change=draw)
        assert (drawn.step_index, drawn.profile_id) == (1, 'follow_market')
        return
    with pytest.raises(ControlConflict) as blocked:
        owned.store.update_mm_session(**update, change=draw)
    assert blocked.value.code == 'volatility_pause_active'
    saved = owned.store.read()
    assert saved['mm_session'] == original.model_dump(mode='json')
    assert not saved['recovery_state'].get('halt')
    assert not original.permits(session_id=session_id, generation=0, now=saved['database_now'])
    if repeat:
        item._spread_policy.defense.state = 'reduced'
        assert owned.loop.run_until_complete(item.sync_volatility_checkpoint())
        resumed = owned.store.update_mm_session(**update, change=draw)
        assert (resumed.step_index, resumed.generation, resumed.profile_id) == (1, 0, 'sideways')
    else:
        expired = owned.store.update_mm_session(**update, change=lambda session, now: session.advance(now=session.expires_at, rng=None))
        assert expired.status == 'expired' and owned.store.read()['desired_state'] == 'stopped'


@pytest.mark.parametrize('profile, market_mode, selection', [
    ('follow_market', 'spot', 'fixed'), ('sideways', 'both', 'random'), ('sideways', 'perpetual', 'fixed')])
def test_start_restores_paused_profile_ladder_after_stop(owned, monkeypatch, profile, market_mode, selection):
    from hummingbot.client.config.mm_profiles import MMProfilesConfig
    from hummingbot.core.control_errors import ControlConflict
    from hummingbot.core.mm_session import MMSessionRequest
    from hummingbot.model.admin_store import AdminStore

    raw = demo_defense_catalogue(owned)
    volatility = raw['markets']['spot']['spread_policy']['volatility']
    catalogue = MMProfilesConfig.model_validate(raw)
    admin = AdminStore(owned.store)
    version = owned.store.control(expected_version=1, desired_state='stopped')
    request = MMSessionRequest(market_mode='spot', profile_id=profile, duration_mode='until_stopped')

    def start(key, requested, profiles):
        return admin.command(key, dict(action='start', expected_version=version, **requested.model_dump(exclude_none=True)),
                             catalogue=profiles, request=requested)

    first = start('first', request, catalogue)
    session_id, version = first['session_id'], first['effective_version']
    owned.loop.run_until_complete(owned.owner.prepare(version, 'life_mm_profiles.yaml'))
    config, = catalogue.controller_configs(profile, 'spot', None)
    anchors = {config.id: {'life': '100', 'sources': {ref.pair: '100' for ref in config.references}}}
    owned.store.update_mm_session(owner_uuid=owned.owner.owner_uuid, owner_generation=owned.owner.generation,
                                  version=version, session_id=session_id, generation=0,
                                  change=lambda session, now: session.ready(now=now, anchors=anchors))
    other = request.model_copy(update={'profile_id': 'follow_market' if profile == 'sideways' else 'sideways'})
    pending = admin.command('warm-switch', dict(action='switch', expected_version=version, session_id=session_id,
                                                profile_id=other.profile_id), catalogue=catalogue, request=other)
    item, _ = make_controller(config.model_copy(update={'mm_session_id': session_id, 'mm_generation': 0}))
    checkpoints(owned, item)
    item._spread_policy.defense.state = 'paused'
    assert owned.loop.run_until_complete(item.sync_volatility_checkpoint())
    saved = owned.store.read()['recovery_state']['volatility_defense']
    assert not owned.store.finish_profile_switch(owner_uuid=owned.owner.owner_uuid, owner_generation=owned.owner.generation,
                                                 advisory_lock=owned.owner._advisory_lock_exists(), target_id=pending['session_id'])
    assert admin.command_by_id(pending['id'])['error'] == 'volatility_pause_policy_bound'
    assert owned.store.read()['mm_session']['id'] == session_id
    stopped = admin.command('stop', dict(action='stop', session_id=session_id, expected_version=version), catalogue=catalogue)
    version = stopped['effective_version']
    owned.store.update_mm_session(owner_uuid=owned.owner.owner_uuid, owner_generation=owned.owner.generation,
                                  version=version, session_id=session_id, generation=1,
                                  change=lambda session, now: setattr(session, 'status', 'stopped'))
    restart = MMSessionRequest(market_mode=market_mode, duration_mode='until_stopped', selection=selection,
                               **({} if selection == 'random' else {'profile_id': profile}))
    monkeypatch.setattr('random.SystemRandom.choice', lambda self, choices: choices[0])
    volatility['defense']['stop_at_natr'] = '.06'
    with pytest.raises(ControlConflict) as changed:
        start('changed-threshold', restart, MMProfilesConfig.model_validate(raw))
    assert changed.value.code == 'volatility_pause_policy_bound'
    if market_mode != 'perpetual':
        with pytest.raises(ControlConflict) as different_ladder:
            start('different-ladder', other, catalogue)
        assert different_ladder.value.code == 'volatility_pause_policy_bound'

    restarted = start('restart', restart, catalogue)
    assert restarted['effective_version'] == version + 1
    row = owned.store.read()
    assert row['recovery_state']['volatility_defense'] == saved
    assert row['mm_session']['profile_id'] == profile
    if selection == 'random':
        assert row['mm_session']['request']['profile_ids'] == catalogue.random.profile_ids
    if market_mode != 'perpetual':
        restored, _ = make_controller(config.model_copy(update={'mm_session_id': restarted['session_id'], 'mm_generation': 0}))
        checkpoints(owned, restored)
        assert restored._volatility_saved_pause
        assert restored._spread_policy.size_factor(1000) == 0


@pytest.mark.parametrize('market_mode', ['spot', 'perpetual', 'both'])
@pytest.mark.parametrize('duration_mode,selection', [('timed', 'fixed'), ('until_stopped', 'random')])
def test_stop_start_and_market_selection_keep_pause(owned, market_mode, duration_mode, selection):
    import asyncio
    from test.hummingbot.client.config.test_mm_profiles import CATALOGUE

    from hummingbot.client.config.mm_profiles import MMProfilesConfig
    item = controller()
    checkpoints(owned, item)
    item._spread_policy.defense.state = 'paused'
    assert owned.loop.run_until_complete(item.sync_volatility_checkpoint())
    paused = owned.store.read()['recovery_state']['volatility_defense']
    owned.store.control(expected_version=1, desired_state='stopped')
    values = asyncio.run(MMProfilesConfig.load(CATALOGUE)).model_dump(mode='json')
    values['allow_until_stopped'] = True
    values['markets']['spot'].update(quote_guards=item.config.quote_guards.model_dump(mode='json'),
                                     spread_policy=item.config.spread_policy.model_dump(mode='json'),
                                     buy_spreads=[.01], sell_spreads=[.01], buy_amounts_pct=[1], sell_amounts_pct=[1])
    catalogue = MMProfilesConfig.model_validate(values)
    request = dict(market_mode=market_mode, duration_mode=duration_mode, selection=selection,
                   **({'profile_id': 'sideways'} if selection == 'fixed' else {}),
                   **({'duration_seconds': 600} if duration_mode == 'timed' else {}))
    started = owned.store.request_mm_session(action='start', expected_version=2, catalogue=catalogue, request=request)
    switched = owned.store.request_mm_session(action='switch', expected_version=3, current_session_id=started['session_id'],
                                              catalogue=catalogue, request=request)
    owned.store.request_mm_session(action='stop', expected_version=4, current_session_id=switched['session_id'])
    assert owned.store.read()['recovery_state']['volatility_defense'] == paused


def test_corrupt_checkpoint_is_not_treated_as_no_pause(owned):
    from hummingbot.core.order_submission_guard import SubmissionBlocked
    from hummingbot.core.volatility_defense import VolatilityCheckpoints
    item = controller()
    checkpoints(owned, item)
    owned.owner._mutate_recovery(lambda state: state.update(volatility_defense={'invalid': True}))
    with pytest.raises(SubmissionBlocked):
        owned.loop.run_until_complete(VolatilityCheckpoints(owned.owner, {item.config.id: item}).attach())
    assert owned.store.read()['recovery_state']['halt']


def test_checkpoint_adapter_does_not_retain_retired_controller(owned):
    import gc
    import weakref
    item = controller()
    adapter = checkpoints(owned, item)
    observed = weakref.ref(item)
    del item
    gc.collect()
    assert observed() is None
    assert not adapter.controllers


def test_first_attach_joins_physical_read_even_when_postgres_pool_is_full(owned, monkeypatch):
    from hummingbot.core.volatility_defense import VolatilityCheckpoints

    item = controller()
    owned.market.account_uid, owned.market.trading_environment = 'account-A', 'demo'
    adapter = VolatilityCheckpoints(owned.owner, {item.config.id: item})
    entered, release = asyncio.Event(), threading.Event()
    execute = owned.owner._execute_owner_read

    def read(*args):
        owned.loop.call_soon_threadsafe(entered.set)
        assert release.wait(2)
        return execute(*args)

    monkeypatch.setattr(owned.owner, '_execute_owner_read', read)

    async def exercise():
        with ExitStack() as stack:
            pool = owned.engine.pool
            for _ in range(pool.size() - pool.checkedout()):
                stack.enter_context(owned.engine.connect())
            owner_read = asyncio.create_task(owned.owner._read_owner_async())
            await asyncio.wait_for(entered.wait(), 1)
            try:
                assert not adapter.ready()
                attaching = asyncio.create_task(adapter.attach())
                await asyncio.sleep(0)
                assert not attaching.done() and not adapter.ready()
            finally:
                release.set()
                await owner_read
            assert await asyncio.wait_for(attaching, 1)
            assert adapter.ready() and not owned.owner.lost

    owned.loop.run_until_complete(exercise())


def test_attached_readiness_does_not_query_or_write_database(owned):
    from sqlalchemy import event
    item = controller()
    adapter = checkpoints(owned, item)
    queries = []

    def count(*args):
        queries.append(1)
    event.listen(owned.engine, 'before_cursor_execute', count)
    try:
        for _ in range(20):
            assert adapter.ready()
    finally:
        event.remove(owned.engine, 'before_cursor_execute', count)
    assert not queries


def test_pause_rejects_changed_policy_and_account(owned):
    from hummingbot.core.order_submission_guard import SubmissionBlocked
    from hummingbot.core.volatility_defense import VolatilityCheckpoints
    item = controller()
    checkpoints(owned, item)
    item._spread_policy.defense.state = 'paused'
    assert owned.loop.run_until_complete(item.sync_volatility_checkpoint())
    changed = controller()
    changed.config = changed.config.model_copy(update={'spread_policy': changed.config.spread_policy.model_copy(
        update={'volatility': changed.config.spread_policy.volatility.model_copy(update={'defense': None})})})
    with pytest.raises((SubmissionBlocked, ValueError)):
        owned.loop.run_until_complete(VolatilityCheckpoints(owned.owner, {changed.config.id: changed}).attach())
    owned.market.account_uid = 'other-account'
    with pytest.raises(SubmissionBlocked):
        owned.loop.run_until_complete(VolatilityCheckpoints(owned.owner, {item.config.id: item}).attach())


def test_final_transport_rejects_quote_queued_before_spread_restriction(owned, monkeypatch):
    import asyncio
    import json
    import time
    from decimal import Decimal
    from test.hummingbot.strategy_v2.controllers.test_life_mm_spread import feed
    from test.integration.postgres.test_listing_bootstrap import admit, setup

    from hummingbot.cli.service import ServiceHost
    from hummingbot.core.data_type.common import OrderType, TradeType
    from hummingbot.core.data_type.in_flight_order import InFlightOrder
    from hummingbot.core.order_submission_guard import SubmissionBlocked, session_order_scope
    from hummingbot.core.web_assistant.connections.data_types import RESTMethod, RESTRequest
    from hummingbot.strategy_v2.utils.mm_spread import SpreadPolicy, SpreadPolicyConfig
    _, session, item, bootstrap, _ = setup(owned)
    admit(owned, session, item, bootstrap)
    policy = SpreadPolicyConfig(**defense_policy(fallback_buy_spreads=[str(x) for x in item.config.buy_spreads],
                                                 fallback_sell_spreads=[str(x) for x in item.config.sell_spreads]))
    item.config = item.config.model_copy(update={'spread_policy': policy})
    item._spread_policy = SpreadPolicy(policy)
    checkpoints(owned, item)
    item.update_reference()
    assert item.processed_data['ready'], item.processed_data
    host = ServiceHost.__new__(ServiceHost)
    host._mm_controllers = lambda: [item]
    owned.owner.mm_quote_check = host.mm_quote_valid
    price, amount = item.get_price_and_amount('buy_0')
    order = InFlightOrder('queued', 'LIFE-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, amount, time.time(), price)
    owned.market.in_flight_orders['queued'] = order
    with session_order_scope(session.id, session.generation, level_id='buy_0'):
        owned.owner.before_order(owned.market, order)
        item.market_data_provider._generate_candle_feed_key.return_value = 'feed'
        item.market_data_provider.candles_feeds = {'feed': feed(now=int(time.time()))}
        monkeypatch.setattr('hummingbot.strategy_v2.utils.mm_spread.natr_value', lambda *args: Decimal('.02'))
        item.update_reference(sample_guard=True)
        assert item.processed_data['ready'], item.processed_data
        request = RESTRequest(method=RESTMethod.POST, url='https://www.okx.com/api/v5/trade/order', is_auth_required=True,
                              data=json.dumps(dict(clOrdId='queued', instId='LIFE-USDT', side='buy', ordType='post_only',
                                                   sz=str(amount), px=str(price), tdMode='cash')))
        with pytest.raises(SubmissionBlocked, match='spread_policy_quote_rejected'):
            asyncio.run(owned.owner.authorize_rest(request))
    assert 'queued' not in owned.owner.sent_intents
