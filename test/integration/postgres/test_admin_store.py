import asyncio
from concurrent.futures import ThreadPoolExecutor
from test.hummingbot.client.config.test_mm_profiles import CATALOGUE
from threading import Barrier
from unittest.mock import patch

import pytest
from sqlalchemy import event

from hummingbot.client.config.mm_profiles import MMProfilesConfig
from hummingbot.core.bot_ownership import BotOwnership
from hummingbot.core.mm_session import MMSessionRequest
from hummingbot.model.admin_store import AdminStore, IdempotencyConflict
from hummingbot.model.bot_state_store import BotStateStore
from hummingbot.model.db_migration.postgres.runner import bootstrap_postgres


@pytest.fixture
def admin(pg_engine):
    bootstrap_postgres(pg_engine, auto_migrate=True)
    store = BotStateStore(pg_engine, "hummingbot")
    store.ensure()
    return AdminStore(store), asyncio.run(MMProfilesConfig.load(CATALOGUE))


def test_matching_retry_returns_original_receipt_before_stale_control_cas(admin):
    store, catalogue = admin
    payload = dict(action="start", expected_version=0, market_mode="spot", profile_id="sideways", duration_seconds=60)
    request = MMSessionRequest(market_mode="spot", profile_id="sideways", duration_seconds=60)
    first = store.command("retry-1", payload, catalogue=catalogue, request=request)
    retry = store.command("retry-1", payload, catalogue=catalogue, request=request)
    assert retry["id"] == first["id"]
    assert retry["session_id"] == first["session_id"]
    assert store.store.read()["control_version"] == 1
    with pytest.raises(IdempotencyConflict):
        store.command("retry-1", {**payload, "duration_seconds": 600}, catalogue=catalogue,
                      request=request.model_copy(update={"duration_seconds": 600}))


def test_concurrent_first_use_of_key_commits_one_control_change(admin):
    store, catalogue = admin
    request = MMSessionRequest(market_mode='spot', profile_id='sideways', duration_seconds=60)
    ready = Barrier(2, timeout=5)

    def before_control_lock(connection, cursor, statement, *args):
        if statement.partition('\n')[0].strip() == 'SELECT bot_state.bot_id' and 'FOR UPDATE' in statement:
            ready.wait()

    def start():
        return store.command('concurrent', dict(action='start', expected_version=0), catalogue=catalogue, request=request)

    event.listen(store.engine, 'before_cursor_execute', before_control_lock)
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            first, second = executor.submit(start), executor.submit(start)
            assert first.result()['id'] == second.result()['id']
    finally:
        event.remove(store.engine, 'before_cursor_execute', before_control_lock)
    assert store.store.read()['control_version'] == 1


def test_receipt_and_control_rollback_together(admin):
    store, catalogue = admin
    payload = dict(action="start", expected_version=0, market_mode="spot", profile_id="sideways", duration_seconds=60)
    request = MMSessionRequest(market_mode="spot", profile_id="sideways", duration_seconds=60)
    with patch.object(store, "_insert_command", side_effect=RuntimeError("injected receipt persistence failure"), create=True) as insert:
        with pytest.raises(RuntimeError, match="injected"):
            store.command("atomic-1", payload, catalogue=catalogue, request=request)
        insert.assert_called_once()
    assert store.store.read()["control_version"] == 0
    assert store.store.read()["mm_session"] is None


def test_command_completion_requires_actual_state_and_is_preserved_after_later_commands(admin):
    store, catalogue = admin
    payload = dict(action="start", expected_version=0, market_mode="spot", profile_id="sideways", duration_seconds=60)
    request = MMSessionRequest(market_mode="spot", profile_id="sideways", duration_seconds=60)
    receipt = store.command("complete-1", payload, catalogue=catalogue, request=request)
    owner = BotOwnership(store.engine, "hummingbot")
    assert owner.try_acquire()
    try:
        identity = dict(owner_uuid=owner.owner_uuid, owner_generation=owner.generation, version=1)
        store.store.publish(**identity, status={"running": False, "phase": "starting", "engine": {"strategy_running": False}})
        assert store.command_by_id(receipt["id"])["status"] == "applying"
        active = store.store.update_mm_session(**identity, session_id=receipt["session_id"], generation=0,
                                               change=lambda session, now: session.ready(now=now, anchors={
                                                   "life_spot": {"life": "0.1", "sources": {}}}))
        store.store.publish(**identity, status={"running": True, "phase": "running", "engine": {"strategy_running": True},
                                                "mm_session": active.model_dump(mode="json", exclude={"catalogue"})})
        assert store.command_by_id(receipt["id"])["status"] == "succeeded"
        store.command("stop-1", dict(action="stop", expected_version=1, session_id=receipt["session_id"]), catalogue=catalogue)
        store.store.publish(**{**identity, "version": 2}, status={"running": False, "phase": "stopping"})
        assert store.command_by_id(receipt["id"])["status"] == "succeeded"
    finally:
        owner.release()


def test_committed_stop_is_succeeded_if_new_start_preempts_status_publication(admin):
    store, catalogue = admin
    request = MMSessionRequest(market_mode='spot', profile_id='sideways', duration_seconds=60)
    first = store.command('first', dict(action='start', expected_version=0), catalogue=catalogue, request=request)
    older_stop = store.command('older-stop', dict(action='stop', expected_version=1, session_id=first['session_id']),
                               catalogue=catalogue)
    stop = store.command('stop', dict(action='stop', expected_version=2, session_id=first['session_id']), catalogue=catalogue)
    owner = BotOwnership(store.engine, store.bot_id)
    assert owner.try_acquire()
    try:
        fence = dict(owner_uuid=owner.owner_uuid, owner_generation=owner.generation)
        stopped = store.store.update_mm_session(**fence, version=3, session_id=first['session_id'], generation=2,
                                                change=lambda session, now: setattr(session, 'status', 'stopped'))
        assert stopped.status == 'stopped'
        restart = store.command('restart', dict(action='start', expected_version=3), catalogue=catalogue, request=request)
        idle_engine = dict(strategy_running=False, clock_running=False)
        assert not store.store.publish(**fence, version=3, status=dict(phase='stopped', running=False, engine=idle_engine))
        assert store.store.publish(**fence, version=4, status=dict(phase='starting', running=False, engine=idle_engine))

        assert store.command_by_id(restart['id'])['status'] == 'applying'
        assert store.command_by_id(older_stop['id'])['status'] == 'superseded'
        receipt = store.command_by_id(stop['id'])
        assert receipt['status'] == 'succeeded' and receipt['error'] is None
    finally:
        owner.release()
