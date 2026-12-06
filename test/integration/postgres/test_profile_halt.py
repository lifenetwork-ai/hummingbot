"""A profile transaction queued before a risk stop must respect it after each wait."""
import asyncio
import threading
import time
from test.hummingbot.client.config.test_mm_profiles import CATALOGUE
from test.integration.postgres.test_ownership import owned as owned_fixture, reconciliation_core
from test.integration.postgres.test_shutdown_recorder_contention import shutdown_host
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, text

from controllers.market_making.life_mm import ProfileGuardSample
from hummingbot.cli.profile_switch import ProfileSwitchPreparation
from hummingbot.client.config.mm_profiles import MMProfilesConfig
from hummingbot.core.control_errors import ControlConflict
from hummingbot.core.mm_session import MMSessionRequest
from hummingbot.model.admin_store import AdminStore
from hummingbot.model.mm_event import session_events

owned = owned_fixture


@pytest.mark.parametrize('wait', ['row', 'history'])
@pytest.mark.parametrize('source', ['candles', 'expired_guard', 'unready_guard'])
def test_profile_switch_rechecks_market_data_after_postgres_waits(owned, wait, source):
    host = shutdown_host(owned, reconciliation_core(owned))
    host.engine, host.store = owned.engine, owned.store
    catalogue = owned.loop.run_until_complete(MMProfilesConfig.load(CATALOGUE))
    stopped = host.store.control(expected_version=1, desired_state='stopped')
    request = MMSessionRequest(market_mode='spot', duration_seconds=3600, profile_id='sideways')
    receipt = host.store.request_mm_session(action='start', expected_version=stopped, catalogue=catalogue, request=request)
    old_id, version = receipt['session_id'], receipt['control_version']
    host.store.update_mm_session(
        owner_uuid=owned.owner.owner_uuid, owner_generation=owned.owner.generation, version=version,
        session_id=old_id, generation=0,
        change=lambda session, now: session.ready(now=now, anchors={'life_spot': {'life': '0.1', 'sources': {}}}))
    owned.loop.run_until_complete(owned.owner.prepare(version, 'life_mm_profiles.yaml'))
    host.applied_version, host.applied_mm_identity = version, (old_id, 0)
    host.running = owned.owner.allow_new_orders = True
    admin = AdminStore(host.store)
    command = admin.command('switch', dict(action='switch', expected_version=version, session_id=old_id, profile_id='follow_token'),
                            catalogue=catalogue, request=request.model_copy(update={'profile_id': 'follow_token'}))
    target = command['session_id']
    ready = owned.loop.create_future()
    ready.set_result(None)
    if source == 'candles':
        preparation = SimpleNamespace(identity=(target, 0), task=ready, ready=True, guards_ready=True,
                                      promoted=False, automatic=False, close=AsyncMock())
        preparation.candles_ready = lambda **_: time.time() < preparation.candle_deadline
    else:
        preparation = ProfileSwitchPreparation.__new__(ProfileSwitchPreparation)
        preparation.identity, preparation.task = (target, 0), ready
        preparation.promoted = preparation.automatic = False
        preparation.close = AsyncMock()
        preparation.strict_guards = [SimpleNamespace(config=SimpleNamespace(id='spot', max_data_age_seconds=5))]
        preparation.required_candles = []
        book, connector = object(), object()
    host.profile_switch = preparation
    row = host.store.read()
    entered, resume = asyncio.Event(), threading.Event()

    def on_query(connection, cursor, statement, parameters, context, many):
        if wait == 'row' and context.execution_options.get('ownership_row_writer') == 'profile_switch':
            connection.exec_driver_sql("SET LOCAL lock_timeout = '4s'")
            connection.exec_driver_sql("SET LOCAL statement_timeout = '5s'")
            owned.loop.call_soon_threadsafe(entered.set)
        if wait == 'history' and statement.startswith('UPDATE bot_state SET') and 'mm_session=' in statement:
            owned.loop.call_soon_threadsafe(entered.set)
            assert resume.wait(5)

    async def exercise():
        locker = owned.engine.connect() if wait == 'row' else None
        if locker is not None:
            locker.execute(text('SELECT bot_id FROM bot_state FOR UPDATE'))
        if source == 'candles':
            preparation.candle_deadline = time.time() + 2
        else:
            preparation.guard_samples = {'spot': ProfileGuardSample(time.monotonic(), connector, book, True)}
        task = asyncio.create_task(host.observe_profile_switch(row))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            if source == 'candles':
                await asyncio.sleep(max(0, preparation.candle_deadline - time.time()) + .05)
            elif source == 'expired_guard':
                sample = preparation.guard_samples['spot']
                await asyncio.sleep(max(0, sample.sampled_at + 1.05 - time.monotonic()))
                assert not preparation.guards_ready
            else:
                preparation.guard_samples = {'spot': ProfileGuardSample(time.monotonic(), connector, book, False)}
                assert not preparation.guards_ready
        finally:
            if locker is not None:
                locker.close()
            resume.set()
            await asyncio.wait_for(task, 3)
        assert not preparation.promoted and host.profile_switch is preparation
        pending = host.store.read()
        assert (pending['mm_session']['id'], pending['control_version']) == (old_id, version)
        assert pending['recovery_state']['mm_profile_switch']['target']['id'] == target
        assert admin.command_by_id(command['id'])['status'] == command['status']
        assert not session_events(host.store, old_id, event_type='session_switched')['items']
        if source == 'candles':
            preparation.candle_deadline = time.time() + 10
        else:
            preparation.guard_samples = {'spot': ProfileGuardSample(time.monotonic(), connector, book, True)}
        await host.observe_profile_switch(await host.owner.observe_state())
        assert preparation.promoted and host.store.read()['mm_session']['id'] == target

    event.listen(owned.engine, 'before_cursor_execute', on_query)
    try:
        owned.loop.run_until_complete(exercise())
    finally:
        event.remove(owned.engine, 'before_cursor_execute', on_query)


@pytest.mark.parametrize('manual', [True, False], ids=['switch', 'random'])
@pytest.mark.parametrize('wait', ['recorder', 'row', 'update', 'no_halt'])
def test_profile_activation_respects_halt_received_while_waiting(owned, manual, wait):
    host = shutdown_host(owned, reconciliation_core(owned))
    host.engine, host.store = owned.engine, owned.store
    catalogue = owned.loop.run_until_complete(MMProfilesConfig.load(CATALOGUE))
    stopped = host.store.control(expected_version=1, desired_state='stopped')
    options = (dict(profile_id='sideways') if manual else
               dict(selection='random', profile_ids=['sideways', 'follow_token'], step_duration_seconds=60))
    request = MMSessionRequest(market_mode='spot', duration_seconds=3600, **options)
    receipt = host.store.request_mm_session(action='start', expected_version=stopped, catalogue=catalogue,
                                            request=request, rng=SimpleNamespace(choice=lambda _: 'sideways'))
    session_id, version = receipt['session_id'], receipt['control_version']
    scope = dict(owner_uuid=owned.owner.owner_uuid, owner_generation=owned.owner.generation,
                 version=version, session_id=session_id, generation=0)
    host.store.update_mm_session(**scope, change=lambda session, now: session.ready(
        now=now - 61, anchors={'life_spot': {'life': '0.1', 'sources': {}}}))
    owned.loop.run_until_complete(owned.owner.prepare(version, 'life_mm_profiles.yaml'))
    host.applied_version, host.applied_mm_identity = version, (session_id, 0)
    host.running = owned.owner.allow_new_orders = True
    target = session_id
    if manual:
        command = AdminStore(host.store).command(
            'switch', dict(action='switch', expected_version=version, session_id=session_id, profile_id='follow_token'),
            catalogue=catalogue,
            request=request.model_copy(update={'profile_id': 'follow_token'}))
        target = command['session_id']
        ready = owned.loop.create_future()
        ready.set_result(None)
        host.profile_switch = SimpleNamespace(identity=(target, 0), task=ready, ready=True, guards_ready=True,
                                              candles_ready=lambda **_: True, candle_deadline=None,
                                              promoted=False, automatic=False, close=AsyncMock())
    row = host.store.read()
    entered, resume = asyncio.Event(), threading.Event()

    def on_query(connection, cursor, statement, params, context, many):
        if wait == 'row' and context.execution_options.get('ownership_row_writer') in ('profile_switch', 'session_update'):
            owned.loop.call_soon_threadsafe(entered.set)
        if wait == 'update' and statement.startswith('UPDATE bot_state SET') and 'mm_session=' in statement:
            owned.loop.call_soon_threadsafe(entered.set)
            assert resume.wait(5)

    async def transition():
        if manual:
            await host.observe_profile_switch(row)
        else:
            try:
                await host._update_mm_session(**scope, change=lambda session, now: host.advance_profile(
                    session, now, SimpleNamespace(choice=lambda _: 'follow_token'), None))
            except ControlConflict:
                assert wait != 'no_halt'

    async def exercise():
        lock = owned.engine.connect() if wait == 'row' else None
        gate = owned.recorder.order_writes
        if lock is not None:
            lock.execute(text('SELECT bot_id FROM bot_state FOR UPDATE'))
        if wait == 'recorder':
            await gate.acquire()
        task = asyncio.create_task(transition())
        try:
            if wait != 'no_halt':
                async with asyncio.timeout(3):
                    if wait == 'recorder':
                        while not gate._admissions:
                            await asyncio.sleep(.001)
                    else:
                        await entered.wait()
                host.strategy_stop(mm_drawdown_reason='drawdown_global_limit')
                assert not owned.owner.allow_new_orders
        finally:
            resume.set()
            if lock is not None:
                lock.close()
            if wait == 'recorder':
                gate.release()
            await asyncio.wait_for(task, 3)
        saved = host.store.read()
        latest = saved['mm_session']
        if wait != 'no_halt':
            assert latest == row['mm_session']
            assert saved['control_version'] == version
            event_type = 'session_switched' if manual else 'step_changed'
            assert not session_events(host.store, session_id, event_type=event_type)['items']
            if manual:
                await owned.owner.flush_pending_halt()
                await host.observe_profile_switch(host.store.read())
                rejected = AdminStore(host.store).command_by_id(command['id'])
                assert (rejected['status'], rejected['error']) == ('failed', 'recovery_required')
            elif wait == 'row':
                # A HALT still allows the same timed session to record its expiry.
                expired = await host._update_mm_session(**scope, change=lambda session, _: session.advance(
                    now=session.expires_at, rng=None))
                assert expired.status == 'expired' and host.store.read()['desired_state'] == 'stopped'
        elif manual:
            assert latest['id'] == target and saved['control_version'] == version + 1
        else:
            assert (latest['step_index'], latest['generation'], latest['profile_id']) == (1, 1, 'follow_token')

    event.listen(owned.engine, 'before_cursor_execute', on_query)
    try:
        owned.loop.run_until_complete(exercise())
    finally:
        event.remove(owned.engine, 'before_cursor_execute', on_query)
        owned.loop.run_until_complete(owned.owner.flush_pending_halt())
