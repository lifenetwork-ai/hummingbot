"""Durable paged evidence is never authority until both scans commit fully."""
import asyncio
import logging
import time
from contextlib import ExitStack
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from test.hummingbot.core.test_segmented_recovery import Venue
from test.integration.postgres.test_checkpoint_recovery import publish_heartbeat, seed_checkpoint
from test.integration.postgres.test_recovery_store import ADMIN, ready_check, recovering as _recovering
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeout

from hummingbot.cli import recovery_runtime
from hummingbot.cli.funding_observer import FundingDrainTimeout
from hummingbot.cli.recovery_owner import RecoveryOwnerTimeout
from hummingbot.cli.service import ServiceHost
from hummingbot.connector.credential_adapters import CredentialAdapterError
from hummingbot.core.bot_ownership import OwnershipLost
from hummingbot.core.credential_encryption import CredentialCryptoError
from hummingbot.core.recovery import RecoveryBlocked
from hummingbot.core.segmented_recovery import verify_segment
from hummingbot.model.admin_access import AdminAuditEvent
from hummingbot.model.admin_command import AdminCommand
from hummingbot.model.bot_state import BotState
from hummingbot.model.bot_state_store import ControlConflict
from hummingbot.model.db_migration.postgres.connection import without_pool_wait
from hummingbot.model.db_migration.postgres.io_deadline import DatabaseIOTimeout
from hummingbot.model.recovery_proof import RecoveryProofFill
from hummingbot.model.recovery_store import RecoveryFinalReadFailed

recovering = _recovering


def begin(store, owner, size=101, *, principal=ADMIN):
    anchor = seed_checkpoint(store, orders=size + 1, fills=size + 1)
    publish_heartbeat(store, owner)
    store.request('recovery_check', 'check', dict(expected_version=0), principal, 'req')
    row, data = store.claim(owner), store.snapshot()
    venue = Venue(size)
    original = venue.fill

    def fill(identity):
        stamp = str(int(anchor.timestamp() * 1000) + 600000)
        return {**original(identity), 'clOrdId': f'o{identity:05}', 'ts': stamp, 'fillTime': stamp}

    venue.fill = fill
    return row, data, venue


async def segment(store, owner, row, data, venue, *, budget=100, interrupt=None, write_pages=1):
    progress = store.get(row['id'])['result']['_private'].get('proof')

    async def lookup(keys, watermark):
        return store.checkpoint_fill_rows(keys, watermark)

    async def save(before, after, entries):
        store.save_proof_progress(owner, row, data, before, after, entries)
        if interrupt:
            interrupt(before, after, entries)

    return await verify_segment(data, {'okx': venue}, lookup, progress, save, page_budget=budget, write_pages=write_pages)


async def complete_proof(store, owner, row, data, venue):
    try:
        proof = await segment(store, owner, row, data, venue)
    except OperationalError as error:
        if not isinstance(error.orig, DatabaseIOTimeout):
            raise
        # This fixture drives the store directly. Resume from the durable
        # cursor as the service would after an ambiguous page COMMIT.
        proof = await segment(store, owner, row, data, venue)
    assert proof and proof['verified']
    return proof


def evidence_count(store):
    with store.engine.connect() as db:
        return db.scalar(select(func.count()).select_from(RecoveryProofFill))


def recovery_host(store, owner):
    core = SimpleNamespace(strategy=None, _is_running=False, connector_manager=SimpleNamespace(connectors={}))
    host = SimpleNamespace(store=store.state, owner=owner, running=False, start_task=None, recovery_task=None,
                           hb=SimpleNamespace(trading_core=core), funding=SimpleNamespace(credentials_changed=AsyncMock()),
                           managed_credentials=SimpleNamespace(configs={}, reload=AsyncMock()), log=MagicMock())
    host.recovery_coordinator = recovery_runtime.RecoveryCoordinator(host)
    return host


@pytest.mark.asyncio
@pytest.mark.parametrize('reset', [False, True])
async def test_finalization_reads_current_receipt_once(recovering, monkeypatch, reset):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    store, owner = recovering
    row, data, venue = begin(store, owner, size=1)
    proof = await complete_proof(store, owner, row, data, venue)
    if reset:
        store.finish_check(owner, row, data, [], proof, blockers=[])
        check = store.get(row['id'])
        publish_heartbeat(store, owner)
        store.request('recovery_reset', 'reset', dict(expected_version=0, check_id=check['id'],
                      confirmation_token=check['result']['confirmation_token']), ADMIN, 'reset')
        row, data = store.claim(owner), store.snapshot()
        proof = await complete_proof(store, owner, row, data, venue)
    reads = MagicMock(wraps=store.get)
    monkeypatch.setattr(store, 'get', reads)
    if reset:
        store.finish_reset(owner, row, data, [], proof)
    else:
        store.finish_check(owner, row, data, [], proof, blockers=[])
    assert [call.args[0] for call in reads.call_args_list].count(row['id']) == 1
    assert store.get(row['id'])['status'] == 'succeeded'


@pytest.mark.asyncio
async def test_each_proof_write_reads_the_locked_command_once(recovering, monkeypatch):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    store, owner = recovering
    row, data, venue = begin(store, owner, size=1)
    reads = MagicMock(wraps=store.get)
    monkeypatch.setattr(store, 'get', reads)

    async def save(before, after, entries):
        reads.reset_mock()
        store.save_proof_progress(owner, row, data, before, after, entries)
        assert reads.call_count == 1

    async def lookup(keys, watermark):
        return store.checkpoint_fill_rows(keys, watermark)

    proof = await verify_segment(data, {'okx': venue}, lookup, None, save)
    assert proof['verified'] and evidence_count(store) == 2
    reads.reset_mock()
    store.defer_proof(owner, row, 'recovery_timeout')
    assert reads.call_count == 1
    saved = store.get(row['id'])['result']['_private']
    assert saved['proof']['scan'] == 2 and saved['read_retries'] == 1


@pytest.mark.asyncio
async def test_10001_native_fills_review_and_fresh_reset_across_jobs(recovering, monkeypatch):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    store, owner = recovering
    row, data, venue = begin(store, owner, 10001)
    before = data['ledger_hash'], data['positions']
    for action in ('recovery_check', 'recovery_reset'):
        jobs, proof = 0, None
        writes = []
        while proof is None:
            proof = await segment(store, owner, row, store.snapshot(), venue, write_pages=4,
                                  interrupt=lambda before, after, entries: writes.append(len(entries)))
            jobs += 1
            if proof is None:
                receipt = store.get(row['id'])
                assert not receipt['result']['can_recover']
                assert receipt['result']['confirmation_token'] is None
                assert owner.check_owner()['recovery_state']['halt']
                row = store.claim(owner)  # Recreated coordinator, same durable operation.
                assert jobs < 5
        assert jobs >= 3 and evidence_count(store) == 20002
        assert max(writes) == 400 and len(writes) <= 57  # 202 pages, two pass transitions, one initialization.
        if action == 'recovery_check':
            store.finish_check(owner, row, store.snapshot(), [], proof, blockers=[])
            check = store.get(row['id'])
            assert check['result']['can_recover'] and evidence_count(store) == 0
            publish_heartbeat(store, owner)
            store.request('recovery_reset', 'reset', dict(expected_version=0, check_id=row['id'],
                          confirmation_token=check['result']['confirmation_token']), ADMIN, 'reset')
            row = store.claim(owner)
        else:
            # The preview was confirmed on time. A long segmented reset may
            # finish after that approval window, using its own current evidence.
            report = deepcopy(check['result'])
            report['expires_at'] = (row['created_at'] + timedelta(microseconds=1)).isoformat()
            with store.engine.begin() as db:
                db.execute(update(AdminCommand).where(AdminCommand.id == check['id']).values(result=report))
            store.finish_reset(owner, row, store.snapshot(), [], proof)
    after = store.snapshot()
    assert (after['ledger_hash'], after['positions']) == before
    assert evidence_count(store) == 0 and after['checkpoint']['expected_fills'] == 0
    state = owner.check_owner()
    assert state['desired_state'] == 'stopped' and not state['recovery_state'].get('halt')


@pytest.mark.asyncio
@pytest.mark.parametrize('last_read', ['/orders-pending', '/positions'])
async def test_reset_rechecks_fill_head_after_final_account_reads(recovering, monkeypatch, last_read):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    store, owner = recovering
    row, data, venue = begin(store, owner, size=0)
    proof = await complete_proof(store, owner, row, data, venue)
    store.finish_check(owner, row, data, [], proof, blockers=[])
    check = store.get(row['id'])
    publish_heartbeat(store, owner)
    store.request('recovery_reset', 'reset', dict(expected_version=0, check_id=row['id'],
                  confirmation_token=check['result']['confirmation_token']), ADMIN, 'reset')
    row, data = store.claim(owner), store.snapshot()
    original = venue._api_get
    scans_complete = False

    def after_save(before, after, entries):
        nonlocal scans_complete
        scans_complete = after['scan'] == 2

    async def get(**kwargs):
        if scans_complete and kwargs['path_url'].endswith(last_read):
            stamp = int(data['state']['database_now'].timestamp() * 1000) + 1000
            venue.extra = dict(venue.fill(1), ts=str(stamp))
        return await original(**kwargs)

    monkeypatch.setattr(venue, '_api_get', get)
    with pytest.raises(RecoveryBlocked, match='recovery_exchange_changed'):
        await segment(store, owner, row, data, venue, interrupt=after_save)
    assert venue.extra is not None and owner.check_owner()['recovery_state']['halt']


@pytest.mark.asyncio
async def test_partial_proof_cannot_be_promoted_by_forged_verified_result(recovering, monkeypatch):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    store, owner = recovering
    row, data, venue = begin(store, owner)
    await segment(store, owner, row, data, venue, budget=1)
    with pytest.raises(ControlConflict):
        store.finish_check(owner, row, data, [], dict(verified=True, scope='verified_checkpoint'), blockers=[])
    assert owner.check_owner()['recovery_state']['halt'] and evidence_count(store) == 100


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['venue', 'before_commit', 'after_commit'])
async def test_retry_work_per_order_after_last_page_timeout(recovering, monkeypatch, fault):
    """Measure work at the production batch size. Only a committed prefix survives."""
    from hummingbot.core.segmented_recovery import PROOF_WRITE_PAGES

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    store, owner = recovering
    size = 301
    row, data, venue = begin(store, owner, size)
    before = data['ledger_hash'], data['positions']
    read, lookup, save = venue._api_get, store.checkpoint_fill_rows, store.save_proof_progress
    pages, rows = [], []
    elapsed = dict(venue=0., lookup=0., commit=0.)
    interrupted = False

    async def measured_read(**kwargs):
        nonlocal interrupted
        started = time.perf_counter()
        try:
            params = kwargs['params']
            if params.get('limit') == '100' and 'end' in params:
                pages.append(params.get('after'))
                if fault == 'venue' and len(pages) == 4:
                    interrupted = True
                    raise TimeoutError('last page unavailable')
            return await read(**kwargs)
        finally:
            elapsed['venue'] += time.perf_counter() - started

    def measured_lookup(keys, watermark):
        started = time.perf_counter()
        result = lookup(keys, watermark)
        elapsed['lookup'] += time.perf_counter() - started
        rows.append(len(result))
        return result

    def measured_save(owner, row, data, previous, current, entries):
        nonlocal interrupted
        started = time.perf_counter()
        try:
            if entries and not interrupted and fault != 'venue':
                interrupted = True
                if fault == 'after_commit':
                    save(owner, row, data, previous, current, entries)
                raise PoolTimeout('storage interrupted')
            return save(owner, row, data, previous, current, entries)
        finally:
            elapsed['commit'] += time.perf_counter() - started

    monkeypatch.setattr(venue, '_api_get', measured_read)
    monkeypatch.setattr(store, 'checkpoint_fill_rows', measured_lookup)
    monkeypatch.setattr(store, 'save_proof_progress', measured_save)
    with pytest.raises(TimeoutError if fault == 'venue' else PoolTimeout):
        await segment(store, owner, row, data, venue, write_pages=PROOF_WRITE_PAGES)
    assert interrupted and owner.check_owner()['recovery_state']['halt']
    checkpoint = store.get(row['id'])
    assert not checkpoint['result']['can_recover']
    retained = evidence_count(store)
    store.defer_proof(owner, row, 'recovery_check_unavailable',
                      stage='waiting_for_exchange' if fault == 'venue' else 'waiting_for_storage')
    waiting = store.get(row['id'])
    elapsed['backoff'] = (datetime.fromisoformat(waiting['result']['verification']['next_retry_at'])
                          - waiting['updated_at']).total_seconds()
    assert elapsed['backoff'] == 2
    # Advance only the disposable receipt's retry time, as in the contention tests.
    report = waiting['result']
    report['_private']['retry_at'] = datetime.fromtimestamp(0, timezone.utc).isoformat()
    with store.engine.begin() as db:
        db.execute(update(AdminCommand).where(AdminCommand.id == row['id']).values(result=report))
    retry = store.claim(owner)
    assert retry['id'] == row['id']
    proof = await segment(store, owner, retry, store.snapshot(), venue, write_pages=PROOF_WRITE_PAGES)
    assert proof['verified'] and evidence_count(store) == 2 * size
    started = time.perf_counter()
    store.finish_check(owner, retry, data, [], proof, blockers=[])
    elapsed['publish'] = time.perf_counter() - started
    after = store.snapshot()
    assert (after['ledger_hash'], after['positions']) == before
    assert store.get(row['id'])['status'] == 'succeeded' and evidence_count(store) == 0
    logging.info('Recovery retry %s orders=%s pages=%s rows=%s seconds=%s', fault, size, len(pages), sum(rows), elapsed)
    assert retained == {'venue': 300, 'before_commit': 0, 'after_commit': size}[fault]
    assert len(pages) == {'venue': 9, 'before_commit': 12, 'after_commit': 8}[fault]
    assert sum(rows) == size * (3 if fault == 'before_commit' else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['after_commit', 'before_commit'])
async def test_page_cursor_and_identity_commit_are_atomic_and_retry_idempotent(recovering, monkeypatch, fault):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    store, owner = recovering
    row, data, venue = begin(store, owner)
    original = store.save_proof_progress
    calls = []

    def interrupted(owner, row, data, before, after, entries):
        if entries and not calls:
            calls.append((deepcopy(before), deepcopy(after), entries))
            if fault == 'after_commit':
                original(owner, row, data, before, after, entries)
            raise OSError('lost worker or commit acknowledgement')
        return original(owner, row, data, before, after, entries)

    monkeypatch.setattr(store, 'save_proof_progress', interrupted)
    with pytest.raises(OSError):
        await segment(store, owner, row, data, venue)
    assert evidence_count(store) == (100 if fault == 'after_commit' else 0)
    before, after, entries = calls[0]
    # Repeating the exact committed page is a no-op; no partial insert survives.
    original(owner, row, data, before, after, entries)
    original(owner, row, data, before, after, entries)
    assert evidence_count(store) == 100
    monkeypatch.setattr(store, 'save_proof_progress', original)
    proof = await segment(store, owner, store.claim(owner), store.snapshot(), venue)
    assert proof['verified'] and evidence_count(store) == 202


@pytest.mark.asyncio
async def test_owner_loss_after_identity_insert_rolls_back_page_and_cursor(recovering, monkeypatch):
    from unittest.mock import MagicMock
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    store, owner = recovering
    row, data, venue = begin(store, owner)
    await segment(store, owner, row, data, venue, budget=1)
    before = store.get(row['id'])['result']['_private']['proof']
    state = owner.check_owner()
    with monkeypatch.context() as local:
        local.setattr(owner, 'check_owner', MagicMock(side_effect=[state, OwnershipLost('injected before commit')]))
        with pytest.raises(OwnershipLost):
            await segment(store, owner, row, data, venue)
    assert evidence_count(store) == 100
    assert store.get(row['id'])['result']['_private']['proof'] == before
    assert owner.check_owner()['recovery_state']['halt']


@pytest.mark.asyncio
async def test_duplicate_bill_in_later_page_rolls_back_its_cursor(recovering, monkeypatch):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    store, owner = recovering
    row, data, venue = begin(store, owner)
    await segment(store, owner, row, data, venue, budget=1)
    before = store.get(row['id'])['result']['_private']['proof']
    original = venue.fill
    venue.fill = lambda identity: {**original(identity), 'billId': '101' if identity == 1 else str(identity)}
    with pytest.raises((ControlConflict, RecoveryBlocked)):
        await segment(store, owner, row, data, venue)
    assert store.get(row['id'])['result']['_private']['proof'] == before
    assert evidence_count(store) == 100
    store.fail(owner, row['id'], 'recovery_unrecorded_or_duplicate_venue_fill')
    assert evidence_count(store) == 0 and owner.check_owner()['recovery_state']['halt']


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['control', 'owner', 'risk', 'actor'])
async def test_inflight_page_cannot_cross_authority_change(recovering, monkeypatch, change):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    store, owner = recovering
    actor = ADMIN
    if change == 'actor':
        from test.integration.postgres.test_admin_access import seed_account

        from hummingbot.model.admin_access import AdminAccount
        seed_account(store.access, role='admin')
        actor = store.access.resolve_google(dict(iss='https://accounts.google.com', sub='boss-sub', email='boss@gmail.com'))
    row, data, venue = begin(store, owner, principal=actor)
    await segment(store, owner, row, data, venue, budget=1)
    if change == 'owner':
        owner.release()
        assert owner.try_acquire()
    elif change == 'risk':
        owner._mutate_recovery(lambda state: state.update(policy_changed=True))
    elif change == 'actor':
        with store.engine.begin() as db:
            db.execute(update(AdminAccount).values(version=2))
    else:
        with store.engine.begin() as db:
            db.execute(update(BotState).values(control_version=1))
    with pytest.raises((ControlConflict, RecoveryBlocked)):
        await segment(store, owner, row, data, venue)
    assert evidence_count(store) == 100 and owner.check_owner()['recovery_state']['halt']


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['confirmation_expired', 'proof_expired', 'digest_changed'])
async def test_final_reset_rechecks_review_expiry_and_completed_proof(recovering, monkeypatch, fault):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    store, owner = recovering
    row, data, venue = begin(store, owner)
    proof = await complete_proof(store, owner, row, data, venue)
    store.finish_check(owner, row, data, [], proof, blockers=[])
    check = store.get(row['id'])
    store.request('recovery_reset', 'reset', dict(expected_version=0, check_id=row['id'],
                  confirmation_token=check['result']['confirmation_token']), ADMIN, 'reset')
    row = store.claim(owner)
    data = store.snapshot()
    timed_out = False
    if fault == 'confirmation_expired':
        persist = store.save_proof_progress

        def lose_page_reply(owner, row, data, before, after, entries):
            nonlocal timed_out
            saved = persist(owner, row, data, before, after, entries)
            if entries and not timed_out:
                timed_out = True
                raise OperationalError(None, None, DatabaseIOTimeout('Test page COMMIT reply lost.'),
                                       connection_invalidated=True)
            return saved

        monkeypatch.setattr(store, 'save_proof_progress', lose_page_reply)
    proof = await complete_proof(store, owner, row, data, venue)
    assert timed_out is (fault == 'confirmation_expired')
    target = check if fault == 'confirmation_expired' else store.get(row['id'])
    report = deepcopy(target['result'])
    if fault == 'confirmation_expired':
        report['expires_at'] = '2000-01-01T00:00:00+00:00'
    elif fault == 'proof_expired':
        report['_private']['proof']['now_ms'] -= 31 * 60000
    else:
        report['_private']['proof']['first']['digest'] = 'a' * 64
    with store.engine.begin() as db:
        db.execute(update(AdminCommand).where(AdminCommand.id == target['id']).values(result=report))
    with pytest.raises((ControlConflict, RecoveryBlocked)):
        store.finish_reset(owner, row, data, [], proof)
    assert owner.check_owner()['recovery_state']['halt']
    assert store.get(row['id'])['status'] == 'applying' and evidence_count(store) == 202
    store.fail(owner, row['id'], 'recovery_check_unavailable')
    assert evidence_count(store) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('action,fault', [('reset', 'ledger'), ('reset', 'control'), ('reset', 'pool'), ('check', 'ledger')])
async def test_recovery_preserves_completed_proof_after_postgres_contention(recovering, monkeypatch, action, fault):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    store, owner = recovering
    row, data, venue = begin(store, owner)
    proof = await complete_proof(store, owner, row, data, venue)

    def finish(row, proof):
        if action == 'check':
            store.finish_check(owner, row, data, [], proof, blockers=[])
        else:
            store.finish_reset(owner, row, data, [], proof)

    if action == 'reset':
        store.finish_check(owner, row, data, [], proof, blockers=[])
        token = store.get(row['id'])['result']['confirmation_token']
        store.request('recovery_reset', 'reset', dict(expected_version=0, check_id=row['id'], confirmation_token=token), ADMIN, 'reset')
        row, data = store.claim(owner), store.snapshot()
        proof = await complete_proof(store, owner, row, data, venue)
    progress = store.get(row['id'])['result']['_private']['proof']
    lock_checkpoint = store._lock_checkpoint_proof

    def lock_with_deadline(connection, snapshot):
        connection.execute(text("SET LOCAL lock_timeout = '50ms'"))
        lock_checkpoint(connection, snapshot)

    if fault == 'pool':
        pool = store.engine.pool
        with ExitStack() as held:
            for _ in range(pool.size() - pool.checkedout()):
                held.enter_context(store.engine.connect())
            assert pool.checkedout() == pool.size()
            with without_pool_wait(store.engine), pytest.raises(RecoveryFinalReadFailed) as failed:
                finish(row, proof)
        assert isinstance(failed.value.__cause__, PoolTimeout)
    else:
        with monkeypatch.context() as local, store.engine.begin() as blocker:
            local.setattr(store, '_lock_checkpoint_proof', lock_with_deadline)
            if fault == 'ledger':
                blocker.execute(text('LOCK TABLE orders IN ROW EXCLUSIVE MODE'))
            else:
                blocker.execute(text('SELECT bot_id FROM bot_state FOR UPDATE'))
            with pytest.raises(RecoveryFinalReadFailed) as failed:
                finish(row, proof)
        assert failed.value.__cause__.orig.pgcode == '55P03'
    assert owner.check_owner()['recovery_state']['halt']
    store.defer_proof(owner, row, 'recovery_check_unavailable', stage='waiting_for_storage')
    receipt = store.get(row['id'])
    assert receipt['status'] == 'applying' and receipt['result']['stage'] == 'waiting_for_storage'
    assert receipt['result']['_private']['proof'] == progress and evidence_count(store) == 202
    assert store.claim(owner) is None
    report = receipt['result']
    report['_private']['retry_at'] = datetime.fromtimestamp(0, timezone.utc).isoformat()
    with store.engine.begin() as db:
        db.execute(update(AdminCommand).where(AdminCommand.id == row['id']).values(result=report))
    retry = store.claim(owner)
    assert retry['id'] == row['id']
    proof = await complete_proof(store, owner, retry, data, venue)
    finish(retry, proof)
    assert store.get(row['id'])['status'] == 'succeeded' and evidence_count(store) == 0
    assert bool(owner.check_owner()['recovery_state'].get('halt')) is (action == 'check')


@pytest.mark.asyncio
async def test_transient_get_backoff_is_bounded_and_preserves_last_durable_cursor(recovering, monkeypatch):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    store, owner = recovering
    row, data, venue = begin(store, owner)
    await segment(store, owner, row, data, venue, budget=1)
    progress = store.get(row['id'])['result']['_private']['proof']
    for attempt in range(1, 7):
        store.defer_proof(owner, row, 'recovery_exchange_unavailable')
        current = store.get(row['id'])
        if attempt <= 5:
            assert current['result']['stage'] == 'waiting_for_exchange'
            assert current['result']['_private']['proof'] == progress
            assert not current['result']['can_recover']
            with store.engine.begin() as blocker:
                blocker.execute(select(BotState.bot_id).with_for_update())
                assert store.claim(owner) is None
            result = deepcopy(current['result'])
            result['_private']['retry_at'] = datetime.fromtimestamp(0, timezone.utc).isoformat()
            with store.engine.begin() as db:
                db.execute(update(AdminCommand).where(AdminCommand.id == row['id']).values(result=result))
            row = store.claim(owner)
        else:
            assert current['status'] == 'failed' and evidence_count(store) == 0
    assert owner.check_owner()['recovery_state']['halt']


def test_new_owner_resolves_recovery_receipt_during_backoff(recovering, monkeypatch):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    store, owner = recovering
    publish_heartbeat(store, owner)
    store.request('recovery_check', 'check', {'expected_version': 0}, ADMIN, 'req')
    row = store.claim(owner)
    store.defer_proof(owner, row, 'recovery_exchange_unavailable')
    owner.release()
    assert owner.try_acquire()

    result = store.get(row['id'])['result']
    result['_private']['retry_at'] = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
    with store.engine.begin() as connection:
        connection.execute(update(AdminCommand).where(AdminCommand.id == row['id']).values(result=result))

    assert store.claim(owner) is None
    receipt = store.get(row['id'])
    assert receipt['status'] == 'failed' and receipt['error'] == 'recovery_owner_changed'
    assert owner.check_owner()['recovery_state']['halt']


@pytest.mark.asyncio
@pytest.mark.parametrize('dependency', ['funding', 'kms', 'invalid-key'])
async def test_recovery_keeps_proof_while_waiting_for_transient_credential_dependency(recovering, monkeypatch, dependency):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    store, owner = recovering
    row, data, venue = begin(store, owner)
    await segment(store, owner, row, data, venue, budget=1)
    progress = store.get(row['id'])['result']['_private']['proof']
    host = recovery_host(store, owner)
    instance = host.recovery_coordinator
    instance.checkpoint_resume = row['id'], data
    if dependency == 'funding':
        host.funding.credentials_changed.side_effect = [FundingDrainTimeout('funding still draining'), None]
    else:
        code = 'kms_unavailable' if dependency == 'kms' else 'credential_decryption_failed'
        host.managed_credentials.reload.side_effect = [CredentialCryptoError(code), None]

    reads = []

    async def read_exchange(snapshot, readers, lookup, saved, persist, **kwargs):
        if not reads:
            assert saved == progress
        else:
            assert saved['scan'] == 2 and saved['count'] == venue.size
            assert lookup is None and persist is None
        reads.append(saved['scan'])
        return await verify_segment(snapshot, {'okx': venue}, lookup, saved, persist, **kwargs)

    monkeypatch.setattr(recovery_runtime, 'verify_segment', read_exchange)
    try:
        await instance.run(row['id'])
        receipt = store.get(row['id'])
        if dependency == 'invalid-key':
            assert receipt['status'] == 'failed' and evidence_count(store) == 0
        else:
            assert receipt['status'] == 'applying' and receipt['result']['stage'] == 'waiting_for_credentials'
            assert evidence_count(store) == 100 and receipt['result']['_private']['proof'] == progress
            result = receipt['result']
            result['_private']['retry_at'] = datetime.fromtimestamp(0, timezone.utc).isoformat()
            with store.engine.begin() as connection:
                connection.execute(update(AdminCommand).where(AdminCommand.id == row['id']).values(result=result))
            await instance.run(row['id'])
            receipt = store.get(row['id'])
            assert receipt['status'] == 'succeeded' and receipt['result']['stage'] == 'review_required'
            assert reads == [progress['scan'], 2]
            assert evidence_count(store) == 0
        assert owner.check_owner()['recovery_state']['halt'] and not owner.allow_new_orders
    finally:
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('committed', [False, True], ids=['before-commit', 'reply-lost'])
async def test_exchange_backoff_disconnect_keeps_the_recovery_owner_and_cursor(recovering, monkeypatch, committed):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    store, owner = recovering
    row, data, venue = begin(store, owner)
    await segment(store, owner, row, data, venue, budget=1)
    progress = store.get(row['id'])['result']['_private']['proof']
    host = recovery_host(store, owner)
    instance = host.recovery_coordinator
    instance.checkpoint_resume = row['id'], data

    def disconnected(*args, **kwargs):
        if committed:
            store.defer_proof(*args, **kwargs)
        raise OperationalError(None, None, OSError(), connection_invalidated=True)

    reads = []

    async def read_exchange(snapshot, readers, lookup, saved, persist, **kwargs):
        if not reads:
            assert saved == progress
        else:
            assert saved['scan'] == 2 and saved['count'] == venue.size
            assert lookup is None and persist is None
        reads.append(saved['scan'])
        return await verify_segment(snapshot, {'okx': venue}, lookup, saved, persist, **kwargs)

    try:
        with monkeypatch.context() as faults:
            faults.setattr(instance.store, 'defer_proof', disconnected)
            throttled = CredentialAdapterError('exchange_unavailable', status=503, retry_after_seconds=45)
            faults.setattr(recovery_runtime, 'verify_segment', AsyncMock(side_effect=throttled))
            assert await ServiceHost.observe_recovery_operation(host, store.state.read())
            await host.recovery_task
            assert await ServiceHost.observe_recovery_operation(host, store.state.read())
        receipt = store.get(row['id'])
        assert receipt['status'] == 'applying' and evidence_count(store) == 100
        assert receipt['result']['_private']['proof'] == progress
        assert (receipt['result']['stage'] == 'waiting_for_exchange') is committed
        verify = AsyncMock(side_effect=AssertionError('Retry scheduling must finish before querying the exchange again'))
        monkeypatch.setattr(recovery_runtime, 'verify_segment', verify)
        await instance.run(row['id'])
        verify.assert_not_awaited()
        receipt = store.get(row['id'])
        assert receipt['status'] == 'applying' and receipt['result']['stage'] == 'waiting_for_exchange'
        result = receipt['result']
        assert result['_private']['proof'] == progress and result['_private']['read_retries'] == 1
        assert datetime.fromisoformat(result['verification']['next_retry_at']) - receipt['updated_at'] == timedelta(seconds=45)
        result['_private']['retry_at'] = datetime.fromtimestamp(0, timezone.utc).isoformat()
        with store.engine.begin() as connection:
            connection.execute(update(AdminCommand).where(AdminCommand.id == row['id']).values(result=result))
        monkeypatch.setattr(recovery_runtime, 'verify_segment', read_exchange)
        await instance.run(row['id'])
        assert store.get(row['id'])['status'] == 'succeeded' and evidence_count(store) == 0
        assert reads == [progress['scan'], 2]
        assert owner.check_owner()['recovery_state']['halt'] and not owner.lost
    finally:
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['recovery_check', 'recovery_reset'])
async def test_recovery_resumes_same_receipt_after_transient_postgres_failures(recovering, monkeypatch, action):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    store, owner = recovering
    row, data, venue = begin(store, owner, size=3)
    proof = await complete_proof(store, owner, row, data, venue)
    checking = action == 'recovery_check'
    if not checking:
        store.finish_check(owner, row, data, [], proof, blockers=[])
        token = store.get(row['id'])['result']['confirmation_token']
        row = store.request(action, 'reset', dict(expected_version=0, check_id=row['id'],
                                                  confirmation_token=token), ADMIN, 'reset')
    operation_id = row['id']
    progress = store.get(operation_id)['result']['_private'].get('proof')
    evidence = evidence_count(store)
    instance = recovery_host(store, owner).recovery_coordinator

    async def read_exchange(snapshot, readers, lookup, saved, persist, **kwargs):
        return await verify_segment(snapshot, {'okx': venue}, lookup, saved, persist, **kwargs)

    def abort_receipt(connection, *args, **kwargs):
        store._finish(connection, *args, **kwargs)
        connection.execute(text('DO $$ BEGIN RAISE serialization_failure; END $$'))

    monkeypatch.setattr(recovery_runtime, 'verify_segment', read_exchange)
    try:
        with monkeypatch.context() as faults:
            if checking:
                faults.setattr(instance.store, '_finish', abort_receipt)
            else:
                reader = MagicMock(side_effect=PoolTimeout('pool temporarily busy'))
                faults.setattr(instance.store, 'operation_snapshot', reader)
            await instance.run(operation_id)
            if not checking:
                assert reader.call_count == 2
        waiting = store.get(operation_id)
        assert waiting['status'] == 'applying' and waiting['result']['stage'] == 'waiting_for_storage'
        assert waiting['result']['_private'].get('proof') == progress and evidence_count(store) == evidence
        state = store.state.read()
        assert state['recovery_state']['halt'] and state['control_version'] == 0 and not owner.allow_new_orders

        await asyncio.sleep(2.05)  # Let the first persisted retry become eligible.
        await instance.run(operation_id)
        completed = store.get(operation_id)
        assert completed['status'] == 'succeeded' and evidence_count(store) == 0
        assert completed['result']['stage'] == ('review_required' if checking else 'recovered')
        assert bool(store.state.read()['recovery_state'].get('halt')) is checking and not owner.allow_new_orders
        with store.engine.connect() as connection:
            audits = connection.execute(select(AdminAuditEvent.action).where(AdminAuditEvent.operation_id == operation_id)).scalars()
            assert sorted(audits) == [action + '_completed', action + '_requested']
    finally:
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['preview_statement', 'owner_before_write', 'owner_before_commit'])
async def test_complete_history_reset_retries_when_postgres_could_not_commit(recovering, monkeypatch, fault):
    store, owner = recovering
    check = ready_check(store, owner)
    payload = dict(expected_version=0, check_id=check['id'], confirmation_token=check['result']['confirmation_token'])
    row = store.request('recovery_reset', 'reset', payload, ADMIN, 'reset')
    assert store.operation_snapshot(payload).get('mode') != 'verified_checkpoint'
    instance = recovery_host(store, owner).recovery_coordinator
    verify = AsyncMock(return_value={'verified': True})
    monkeypatch.setattr(recovery_runtime, 'verify_exchange', verify)

    def time_out_preview(connection, *args, **kwargs):
        connection.exec_driver_sql("SET LOCAL statement_timeout = '35ms'")
        connection.execute(text('SELECT pg_sleep(0.2)'))

    finish_reset = instance.store.finish_reset

    def reset_with_owner_timeout(worker, *args):
        check_owner = worker.check_owner
        skip_first_check = fault == 'owner_before_commit'

        def fail_on_check():
            nonlocal skip_first_check
            if skip_first_check:
                skip_first_check = False
                return check_owner()
            raise RecoveryOwnerTimeout('test timeout before COMMIT')

        worker.check_owner = fail_on_check
        return finish_reset(worker, *args)

    try:
        with monkeypatch.context() as faults:
            if fault == 'preview_statement':
                faults.setattr(instance.store, '_checked_preview', time_out_preview)
            else:
                faults.setattr(instance.store, 'finish_reset', reset_with_owner_timeout)
            await instance.run(row['id'])
        waiting = store.get(row['id'])
        assert waiting['status'] == 'applying' and waiting['result']['stage'] == 'waiting_for_storage'
        state = store.state.read()
        assert state['control_version'] == 0 and state['recovery_state']['halt'] and not owner.allow_new_orders
        with store.engine.connect() as connection:
            audits = connection.execute(select(AdminAuditEvent.action).where(AdminAuditEvent.operation_id == row['id'])).scalars()
            assert list(audits) == ['recovery_reset_requested']

        await asyncio.sleep(2.05)  # Let the persisted retry become eligible.
        await instance.run(row['id'])
        completed = store.get(row['id'])
        assert completed['status'] == 'succeeded' and completed['result']['stage'] == 'recovered'
        assert verify.await_count == 2
        state = store.state.read()
        assert state['control_version'] == 1 and state['desired_state'] == 'stopped' and not owner.allow_new_orders
        with store.engine.connect() as connection:
            audits = connection.execute(select(AdminAuditEvent.action).where(AdminAuditEvent.operation_id == row['id'])).scalars()
            assert sorted(audits) == ['recovery_reset_completed', 'recovery_reset_requested']
    finally:
        await instance.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('readback_fault', ['disconnect', 'owner_timeout'])
async def test_committed_reset_is_settled_after_losing_commit_and_first_readback(recovering, monkeypatch, readback_fault):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    store, owner = recovering
    check, data, venue = begin(store, owner)
    proof = await complete_proof(store, owner, check, data, venue)
    store.finish_check(owner, check, data, [], proof, blockers=[])
    token = store.get(check['id'])['result']['confirmation_token']
    reset = store.request('recovery_reset', 'reset', {'expected_version': 0, 'check_id': check['id'],
                          'confirmation_token': token}, ADMIN, 'reset')
    host = recovery_host(store, owner)
    host.halt_requested, host.applied_version, host.error = True, 0, 'RecoveryRequired'
    instance = host.recovery_coordinator
    old_recovery = owner.automatic_recovery

    async def read_exchange(snapshot, readers, lookup, progress, persist, **kwargs):
        return await verify_segment(snapshot, {'okx': venue}, lookup, progress, persist, **kwargs)

    def commit_and_disconnect(*args, **kwargs):
        store.finish_reset(*args, **kwargs)
        raise OperationalError(None, None, OSError(), connection_invalidated=True)

    def fail_readback(*args):
        if readback_fault == 'owner_timeout':
            raise RecoveryOwnerTimeout('test ownership timeout before reading receipt')
        raise OperationalError(None, None, OSError(), connection_invalidated=True)

    monkeypatch.setattr(recovery_runtime, 'verify_segment', read_exchange)
    reset_writer = MagicMock(side_effect=commit_and_disconnect)
    monkeypatch.setattr(instance.store, 'finish_reset', reset_writer)
    try:
        original = instance.store.fail
        monkeypatch.setattr(instance.store, 'fail', fail_readback)
        for _ in range(6):
            assert await ServiceHost.observe_recovery_operation(host, store.state.read())
            await host.recovery_task
            assert await ServiceHost.observe_recovery_operation(host, store.state.read())
            status = store.get(reset['id'])['status']
            if status == 'succeeded':
                break
            assert status == 'applying'
        committed = store.state.read()
        assert store.get(reset['id'])['status'] == 'succeeded'
        assert not committed['recovery_state'].get('halt') and not committed['recovery_state'].get('recovery_operation')
        assert instance.pending_failure and host.halt_requested
        monkeypatch.setattr(instance.store, 'fail', original)
        with store.engine.begin() as blocker:
            blocker.execute(select(BotState.bot_id).with_for_update())
            assert await ServiceHost.observe_recovery_operation(host, committed)
            await host.recovery_task
            assert instance.pending_failure is None
        assert await ServiceHost.observe_recovery_operation(host, committed)
        assert not await ServiceHost.observe_recovery_operation(host, committed)
        assert owner.automatic_recovery is not old_recovery and not host.halt_requested
        assert not owner.allow_new_orders and host.applied_version is None and host.phase == 'stopped'
        reset_writer.assert_called_once()
        with store.engine.connect() as connection:
            actions = connection.execute(select(AdminAuditEvent.action).where(AdminAuditEvent.operation_id == reset['id'])).scalars()
            assert sorted(actions) == ['recovery_reset_completed', 'recovery_reset_requested']
    finally:
        await instance.close()


def test_migration_023_upgrades_v22_and_replays_without_changing_financial_rows(pg_engine):
    from hummingbot.model.db_migration.postgres.runner import PostgreSQLBootstrapError, bootstrap_postgres
    bootstrap_postgres(pg_engine, auto_migrate=True)
    with pg_engine.begin() as db:
        db.execute(text('DROP TABLE recovery_proof_fills'))
        db.execute(text("DELETE FROM hbot_schema_migrations WHERE name='023_create_recovery_proof_fills.sql'"))
    with pytest.raises(PostgreSQLBootstrapError):
        bootstrap_postgres(pg_engine, auto_migrate=False)
    bootstrap_postgres(pg_engine, auto_migrate=True)
    bootstrap_postgres(pg_engine, auto_migrate=True)
    bootstrap_postgres(pg_engine, auto_migrate=False)
    with pg_engine.connect() as db:
        assert db.scalar(text("SELECT count(*) FROM hbot_schema_migrations WHERE name='023_create_recovery_proof_fills.sql'")) == 1
        assert db.scalar(select(func.count()).select_from(RecoveryProofFill)) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('late', ['check', 'reset', None])
async def test_final_venue_read_after_locked_ledger_validation(recovering, monkeypatch, late):
    from hummingbot.model import checkpoint_recovery

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, owner = recovering
    row, _, venue = begin(store, owner, size=1)
    instance = recovery_host(store, owner).recovery_coordinator
    hashes = MagicMock(wraps=checkpoint_recovery._stream_ledger_hash)
    monkeypatch.setattr(checkpoint_recovery, '_stream_ledger_hash', hashes)
    ranges = MagicMock(wraps=checkpoint_recovery._range_hash)
    monkeypatch.setattr(checkpoint_recovery, '_range_hash', ranges)
    original = instance.store.operation_snapshot

    def after_read(payload, connection=None, **kwargs):
        data = original(payload, connection, **kwargs)
        if connection is not None and kwargs.get('checked_snapshot') and late == phase:
            venue.extra = dict(venue.fill(2), ts=str(int(data['state']['database_now'].timestamp() * 1000) + 1))
        return data

    async def read_exchange(snapshot, readers, *args, **kwargs):
        return await verify_segment(snapshot, {'okx': venue}, *args, **kwargs)

    monkeypatch.setattr(instance.store, 'operation_snapshot', after_read)
    monkeypatch.setattr(recovery_runtime, 'verify_segment', read_exchange)
    try:
        for phase in ('check', 'reset'):
            await instance.run(row['id'])
            receipt = store.get(row['id'])
            if phase == late:
                assert venue.extra is not None
                assert receipt['error'] == 'recovery_exchange_changed'
                assert owner.check_owner()['recovery_state']['halt']
                return
            assert receipt['status'] == 'succeeded', receipt['error']
            if phase == 'check':
                assert ranges.called
                ranges.reset_mock()
                publish_heartbeat(store, owner)
                row = store.request('recovery_reset', 'reset', dict(expected_version=0, check_id=row['id'],
                                    confirmation_token=receipt['result']['confirmation_token']), ADMIN, 'reset')
        assert receipt['result']['stage'] == 'recovered'
        assert hashes.call_count == 2  # Independent snapshots, fresh version probes.
        ranges.assert_not_called()  # Reset did not rehash unchanged ledger rows.
    finally:
        await instance.close()
