"""Reviewed clean checkpoints must not replay a lifetime of financial history."""
import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from test.integration.postgres.test_recovery_store import ADMIN, recovering as _recovering
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import event, func, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from hummingbot.model.admin_access import AdminAuditEvent
from hummingbot.model.bot_state import BotState
from hummingbot.model.bot_state_store import ControlConflict
from hummingbot.model.exchange_credential import ExchangeCredential
from hummingbot.model.order import Order
from hummingbot.model.position import Position
from hummingbot.model.runtime_journal import RuntimeCheckpoint, RuntimeJournal, binding_hash, bindings, financial_hash
from hummingbot.model.trade_fill import TradeFill

recovering = _recovering


def publish_heartbeat(store, owner):
    # These tests hold ownership without running the service publication loop.
    assert store.state.publish(owner_uuid=owner.owner_uuid, owner_generation=owner.generation,
                               version=0, status={}, save_balances=False)


def seed_checkpoint(store, *, orders=5001, fills=2001, existing_binding=False):
    now = datetime.now(timezone.utc)
    anchor = now - timedelta(hours=2)
    old_stamp, stamp = int((anchor - timedelta(minutes=10)).timestamp() * 1000), int((anchor + timedelta(minutes=10)).timestamp() * 1000)
    fee = dict(fee_type='AddedToCost', percent='0', percent_token='USDT', flat_fees=[dict(token='USDT', amount='.1')])
    with store.engine.begin() as db:
        db.execute(update(BotState).where(BotState.bot_id == store.bot_id).values(config_type='mm-session', config_file_path='life_mm_profiles.yaml'))
        if not existing_binding:
            db.execute(ExchangeCredential.__table__.insert().values(bot_id=store.bot_id, exchange='okx', connector='okx',
                       environment='demo', version=1, account_id='www:42', state='active', envelope={'test': True}, changed_by='test', changed_at=now))
        db.execute(Order.__table__.insert(), [dict(id=f'o{i:05}', config_file_path='life_mm_profiles.yaml', strategy='life_mm',
                   market='okx', symbol='BTC-USDT', base_asset='BTC', quote_asset='USDT', creation_timestamp=old_stamp if i == 0 else stamp,
                   order_type='LIMIT_MAKER', amount=1, price=100, last_status='OrderFilled' if i < fills else 'OrderFailure',
                   last_update_timestamp=stamp, exchange_order_id=str(i), position='NIL', creation_pending=False, position_applied=True) for i in range(orders)])
        if fills:
            db.execute(TradeFill.__table__.insert(), [dict(config_file_path='life_mm_profiles.yaml', strategy='life_mm',
                       market='okx', symbol='BTC-USDT', base_asset='BTC', quote_asset='USDT', timestamp=old_stamp if i == 0 else stamp,
                       order_id=f'o{i:05}', trade_type='BUY', order_type='LIMIT_MAKER', price=100, amount=1,
                       trade_fee=fee, trade_fee_in_quote=Decimal('.1'), exchange_trade_id=str(i), position='NIL') for i in range(fills)])
        if fills > 1:
            db.execute(RuntimeJournal.__table__.insert(), [dict(event_key=f'fill:{i}', kind='fill', order_id=f'o{i:05}', applied=True,
                       payload=dict(market='okx', symbol='BTC-USDT', exchange_trade_id=str(i), price='100', amount='1',
                                    timestamp=stamp, trade_type='BUY', trade_fee=fee, trade_fee_in_quote='.1')) for i in range(1, fills)])
        if fills:
            db.execute(Position.__table__.insert().values(id='spot', controller_id='spot', connector_name='okx', side='BUY',
                       trading_pair='BTC-USDT', timestamp=stamp, volume_traded_quote=100 * fills, amount=fills,
                       breakeven_price=100, realized_pnl_quote=0, unrealized_pnl_quote=0, cum_fees_quote=Decimal('.1') * fills))
        db.execute(AdminAuditEvent.__table__.insert().values(bot_id=store.bot_id, event_key='legacy-baseline:' + 'a' * 64,
                   request_id='baseline', actor_kind='maintenance', actor_id='operator', actor_role='admin', action='runtime_baseline_bound',
                   target_id='life_mm_profiles.yaml', outcome='succeeded', details=dict(proof_sha256='a' * 64, verified_fills=min(fills, 1), rehearsal=False), created_at=anchor))
        with Session(bind=db) as session:
            session.add(RuntimeCheckpoint(config_file_path='life_mm_profiles.yaml', financial_hash=financial_hash(session),
                        bindings_hash=binding_hash(session, store.bot_id), watermark=db.scalar(select(func.max(RuntimeJournal.id))) or 0,
                        payload=dict(baseline='reviewed_legacy_maintenance', proof_sha256='a' * 64,
                                     environment={'mode': 'demo', 'site': 'www'}, bindings=bindings(session, store.bot_id),
                                     reduction_basis={'preserve': True})))
            session.flush()
    return anchor


def test_verified_checkpoint_avoids_lifetime_order_and_fill_caps(recovering, monkeypatch):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo'); monkeypatch.setenv('OKX_SITE', 'www')
    store, owner = recovering
    seed_checkpoint(store)
    data = store.snapshot()
    assert data.get('mode') == 'verified_checkpoint'
    assert not data['truncated'] and data['orders'] == data['fills'] == []
    assert data['checkpoint']['expected_fills'] == 2000
    assert data['positions'][0]['amount'] == Decimal(2001)
    assert owner.check_owner()['recovery_state']['halt']


def test_checkpoint_counts_unjournaled_history_in_one_set_pass(recovering, monkeypatch):
    from test.integration.postgres.test_admin_load_plans import nodes

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, _ = recovering
    seed_checkpoint(store, orders=10001, fills=10001)
    statements = []

    def capture(_connection, _cursor, statement, parameters, _context, _executemany):
        if statement.startswith('SELECT count(') and 'trade_fills' in statement and 'runtime_journal' in statement:
            statements.append((statement, parameters))

    event.listen(store.engine, 'before_cursor_execute', capture)
    try:
        snapshot = store.snapshot()
    finally:
        event.remove(store.engine, 'before_cursor_execute', capture)
    assert snapshot['checkpoint']['prefix_unjournaled_fills'] == 1
    assert snapshot['checkpoint']['expected_fills'] == 10000

    # PostgreSQL should compare both ledgers in a hash anti-join instead of
    # sorting both identity sets or probing the journal for every native fill.
    statement, parameters = statements[0]
    with store.engine.connect() as db:
        plan = db.exec_driver_sql('EXPLAIN (ANALYZE, FORMAT JSON) ' + statement, parameters).scalar_one()[0]['Plan']
    assert any(node.get('Node Type') == 'Hash Join' and node.get('Join Type') == 'Anti' for node in nodes(plan)), plan
    assert all(node['Actual Loops'] <= 1 for node in nodes(plan)), plan


def test_recovery_ledger_stream_projects_fixed_size_hashes_and_detects_edits(recovering):
    from hummingbot.model.checkpoint_recovery import LEDGER_MODELS, ledger_hash

    store, _ = recovering
    seed_checkpoint(store, orders=12, fills=3)
    statements = []

    def capture(_connection, _cursor, statement, _parameters, _context, _executemany):
        if 'SELECT sha256(' in statement:
            statements.append(statement)

    with store.engine.begin() as db:
        event.listen(db, 'before_cursor_execute', capture)
        try:
            before = ledger_hash(db)
        finally:
            event.remove(db, 'before_cursor_execute', capture)
        assert len(statements) == len(LEDGER_MODELS)
        assert all('SELECT sha256(' in statement for statement in statements)
        assert ledger_hash(db) == before
        db.execute(update(Order).where(Order.id == 'o00000').values(price=101))
        assert ledger_hash(db) != before


@pytest.mark.parametrize('oversized', [False, True], ids=['bounded', 'old_fetch_size'])
def test_recovery_hash_reads_slow_ledger_in_bounded_cursor_batches(recovering, monkeypatch, caplog, oversized):
    from hummingbot.model import checkpoint_recovery

    store, _ = recovering
    seed_checkpoint(store, orders=16001, fills=3)
    with store.engine.connect() as db:
        expected = checkpoint_recovery.ledger_hash(db)
    if oversized:
        monkeypatch.setattr(checkpoint_recovery, 'BATCH_SIZE', 16000)

    def slow_order_chunks(connection, _cursor, statement, parameters, _context, _executemany):
        if 'SELECT sha256(' in statement and 'FROM orders ' in statement:
            with connection.connection.driver_connection.cursor() as settings:
                settings.execute("SET LOCAL statement_timeout = '1050ms'")
                settings.execute('SET LOCAL enable_sort = off')
            statement = statement.replace('FROM orders ', """FROM orders
                CROSS JOIN LATERAL (SELECT pg_sleep(CASE WHEN mod(substring(orders.id from 2)::int, 1000) = 0
                                                        THEN .1 ELSE 0 END)) AS delay """, 1)
        return statement, parameters

    event.listen(store.engine, 'before_cursor_execute', slow_order_chunks, retval=True)
    try:
        with store.engine.connect() as db:
            if oversized:
                with pytest.raises(OperationalError) as error:
                    checkpoint_recovery.ledger_hash(db)
                assert error.value.orig.pgcode == '57014'
                failure, = [record for record in caplog.records if getattr(record, 'event', None) == 'recovery_ledger_read_interrupted']
                assert (failure.ledger_table, failure.fetch_size, failure.reason_code) == ('orders', 16000, 'statement_timeout')
            else:
                assert checkpoint_recovery.ledger_hash(db) == expected
            assert db.exec_driver_sql('SHOW statement_timeout').scalar_one() == '2s'
    finally:
        event.remove(store.engine, 'before_cursor_execute', slow_order_chunks)


@pytest.mark.parametrize('changed', [False, True])
@pytest.mark.parametrize('from_receipt', [False, True])
def test_checkpoint_reuses_fill_coverage_only_for_identical_ledger(recovering, monkeypatch, changed, from_receipt):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, owner = recovering
    seed_checkpoint(store, orders=12, fills=3)
    original = store.operation_snapshot({})
    if from_receipt:
        publish_heartbeat(store, owner)
        receipt = store.request('recovery_check', 'coverage-check', {'expected_version': 0}, ADMIN, 'test')
        row = store.claim(owner)
        store.finish_check(owner, row, original, [],
                           dict(verified=True, scope='verified_checkpoint', venue_heads={'okx': '2'}), blockers=[])
        assert store.get(receipt['id'])['status'] == 'succeeded'
    coverage = []
    hashes = []

    def capture(_db, _cursor, statement, _parameters, _context, _many):
        if 'SELECT sha256(' in statement:
            hashes.append(statement)
        if statement.startswith('SELECT count(') and 'trade_fills' in statement and 'runtime_journal' in statement:
            coverage.append(statement)

    if changed:
        with store.engine.begin() as db:
            db.execute(update(Order).where(Order.id == 'o00000').values(price=101))
    event.listen(store.engine, 'before_cursor_execute', capture)
    try:
        if from_receipt:
            final = store.operation_snapshot({'check_id': receipt['id']})
        else:
            with store.engine.begin() as db:
                store._lock_checkpoint_proof(db, original)
                final = store.operation_snapshot({}, db, checked_snapshot=original)
    finally:
        event.remove(store.engine, 'before_cursor_execute', capture)

    assert len(coverage) == (2 if changed else 0)
    if not changed:
        assert not hashes
    elif from_receipt:
        assert hashes and all('FROM orders ' in sql for sql in hashes)
    assert final['checkpoint'] == original['checkpoint']
    assert (final['ledger_hash'] != original['ledger_hash']) is changed


@pytest.mark.parametrize('change', ['append', 'edit', 'delete', 'replace', 'concurrent', 'rollback', 'truncate'])
def test_incremental_checkpoint_matches_independent_cold_read(recovering, monkeypatch, change):
    from hummingbot.model.recovery_store import RecoveryStore

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, _ = recovering
    seed_checkpoint(store, orders=24, fills=3)
    with store.engine.connect() as writer:
        edit = update(Order).where(Order.id == 'o00000').values(price=101)
        if change == 'concurrent':
            writer.execute(edit)
        original = store.snapshot()
        if change in ('edit', 'rollback'):
            writer.execute(edit)
        if change in ('delete', 'replace'):
            old = writer.execute(Order.__table__.delete().where(Order.id == 'o00023').returning(
                *Order.__table__.c)).mappings().one()
            if change == 'replace':
                writer.execute(Order.__table__.insert().values(**{**old, 'price': 105}))
        if change == 'append':
            old = writer.execute(select(Order).where(Order.id == 'o00023')).mappings().one()
            writer.execute(Order.__table__.insert().values(**{**old, 'id': 'new'}))
        if change == 'truncate':
            writer.execute(text('TRUNCATE order_statuses'))
            writer.execute(text("INSERT INTO order_statuses (order_id, timestamp, status) VALUES ('o00000', 1, 'filled')"))
        if change == 'rollback':
            writer.rollback()
        else:
            writer.commit()
    hashes = []

    def capture(_db, _cursor, statement, _parameters, _context, _many):
        if 'SELECT sha256(' in statement:
            hashes.append(statement)

    event.listen(store.engine, 'before_cursor_execute', capture)
    try:
        current = store.snapshot()
    finally:
        event.remove(store.engine, 'before_cursor_execute', capture)
    assert current['ledger_hash'] == RecoveryStore(store.state).snapshot()['ledger_hash']
    assert (current['ledger_hash'] == original['ledger_hash']) is (change == 'rollback')
    if change == 'rollback':
        assert not hashes
    elif change != 'truncate':
        assert all('FROM orders ' in sql for sql in hashes)


@pytest.mark.parametrize('private', [False, True], ids=['external', 'concurrent'])
def test_older_snapshot_never_borrows_a_newer_ledger_proof(recovering, monkeypatch, private):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, _ = recovering
    seed_checkpoint(store, orders=24, fills=3)
    external = store.engine.connect().execution_options(isolation_level='REPEATABLE READ') if not private else None
    with (store._snapshot_connection() if private else external) as db:
        # Pin xmin across both snapshots. The older view cannot reuse a digest
        # from after the edit, even though its row count and xmin still match.
        db.execute(text("SELECT pg_current_xact_id()"))
        before = store.snapshot(db)
        with store.engine.begin() as writer:
            writer.execute(update(Order).where(Order.id == 'o00000').values(price=101))
        after = store.snapshot()
        assert before['ledger_hash'] != after['ledger_hash']
        assert store.snapshot(db)['ledger_hash'] == before['ledger_hash']
    assert store.snapshot()['ledger_hash'] == after['ledger_hash']


@pytest.mark.parametrize('fault', ['epoch', 'schema', 'missing'])
def test_warm_checkpoint_requires_compatible_version_evidence(recovering, monkeypatch, fault):
    from hummingbot.model import checkpoint_recovery
    from hummingbot.model.recovery_store import RecoveryStore

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, _ = recovering
    seed_checkpoint(store, orders=12, fills=3)
    before = store.snapshot()
    if fault == 'schema':
        with store.engine.begin() as db:
            db.execute(text('ALTER TABLE orders ADD COLUMN reviewed boolean DEFAULT false'))
    with monkeypatch.context() as capture:
        if fault == 'epoch':
            stamp = checkpoint_recovery._ledger_snapshot

            def wrapped(connection):
                low, high, relations = stamp(connection)
                return low + 2 ** 32, high + 2 ** 32, relations

            capture.setattr(checkpoint_recovery, '_ledger_snapshot', wrapped)
        elif fault == 'missing':
            capture.setattr(checkpoint_recovery, '_ledger_snapshot', lambda connection: None)
        hashes = MagicMock(wraps=checkpoint_recovery._range_hash)
        capture.setattr(checkpoint_recovery, '_range_hash', hashes)
        after = store.snapshot()
    assert any(call.args[1] is Order.__table__ for call in hashes.call_args_list)
    assert after['ledger_hash'] == RecoveryStore(store.state).snapshot()['ledger_hash']
    assert (before['ledger_hash'] != after['ledger_hash']) is (fault == 'schema')


def test_interrupted_ledger_resumes_complete_ranges_and_rereads_edits(recovering, monkeypatch, caplog):
    import json
    import logging

    from hummingbot.logger.service_logging import ServiceFormatter
    from hummingbot.model import checkpoint_recovery
    from hummingbot.model.recovery_store import RecoveryStore

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    monkeypatch.setattr(checkpoint_recovery, '_RANGE_PAGES', 2)
    store, _ = recovering
    seed_checkpoint(store, orders=500, fills=3)
    original = checkpoint_recovery._range_hash
    calls = []

    def interrupt(connection, table, number, count):
        if table.name == 'orders':
            calls.append(number)
            if calls == [0, 1, 2]:
                raise RuntimeError('interrupt third range')
        return original(connection, table, number, count)

    with monkeypatch.context() as capture:
        capture.setattr(checkpoint_recovery, '_range_hash', interrupt)
        with pytest.raises(RuntimeError, match='interrupt third range'):
            store.snapshot()
        with store.engine.begin() as writer:
            writer.execute(update(Order).where(Order.id == 'o00000').values(price=101))
        calls.clear()
        resumed = store.snapshot()
        assert 0 in calls and 1 not in calls and 2 in calls
        calls.clear()
        with caplog.at_level(logging.INFO, logger=checkpoint_recovery.__name__):
            assert store.snapshot()['ledger_hash'] == resumed['ledger_hash']
        assert not calls
        completed = [r for r in caplog.records if getattr(r, 'event', '') == 'recovery_ledger_read_completed']
        metrics = json.loads(ServiceFormatter('json', {}).format(completed[-1]))
        assert metrics['rows_hashed'] == 0 and metrics['rows_reused'] >= 500
        assert metrics['elapsed_ms'] >= 0

        # A second interruption on a changed range must retain the untouched suffix.
        with store.engine.begin() as writer:
            writer.execute(update(Order).where(Order.id == 'o00001').values(price=102))

        def fail_first(connection, table, number, count):
            if table.name == 'orders' and number == 0:
                raise RuntimeError('interrupt first range')
            return original(connection, table, number, count)

        capture.setattr(checkpoint_recovery, '_range_hash', fail_first)
        with pytest.raises(RuntimeError, match='interrupt first range'):
            store.snapshot()
        capture.setattr(checkpoint_recovery, '_range_hash', interrupt)
        resumed = store.snapshot()
        assert 0 in calls and 1 not in calls
    assert resumed['ledger_hash'] == RecoveryStore(store.state).snapshot()['ledger_hash']


def test_recovery_ledger_fetch_uses_a_bounded_budget_and_restores_the_runtime_timeout(recovering):
    from hummingbot.model.checkpoint_recovery import ledger_hash

    store, _ = recovering
    seed_checkpoint(store, orders=12, fills=3)

    def slow_fetch(_connection, _cursor, statement, parameters, _context, _executemany):
        if 'SELECT sha256(' in statement and 'FROM trade_fills' in statement:
            statement = 'SELECT proof.* FROM (SELECT pg_sleep(2.1)) AS delay CROSS JOIN (' + statement + ') AS proof'
        return statement, parameters

    with store.engine.begin() as db:
        event.listen(db, 'before_cursor_execute', slow_fetch, retval=True)
        try:
            assert len(ledger_hash(db)) == 64
        finally:
            event.remove(db, 'before_cursor_execute', slow_fetch)
        assert db.exec_driver_sql('SHOW statement_timeout').scalar_one() == '2s'


@pytest.mark.parametrize('query_delay', [2.1, 12])
def test_checkpoint_fill_coverage_has_a_bounded_recovery_budget(recovering, monkeypatch, query_delay):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, owner = recovering
    seed_checkpoint(store, orders=12, fills=3)

    def slow_coverage(_connection, _cursor, statement, parameters, _context, _executemany):
        if statement.startswith('SELECT count(') and 'trade_fills' in statement and 'runtime_journal' in statement:
            statement = f'SELECT proof.* FROM (SELECT pg_sleep({query_delay})) AS delay CROSS JOIN (' + statement + ') AS proof'
        return statement, parameters

    with store.engine.begin() as db:
        event.listen(db, 'before_cursor_execute', slow_coverage, retval=True)
        try:
            if query_delay < 10:
                snapshot = store.operation_snapshot({}, db)
                assert snapshot['checkpoint']['expected_fills'] == 2
            else:
                with pytest.raises(OperationalError) as error:
                    store.operation_snapshot({}, db)
                assert error.value.orig.pgcode == '57014'
        finally:
            event.remove(db, 'before_cursor_execute', slow_coverage)
        assert db.exec_driver_sql('SHOW statement_timeout').scalar_one() == '2s'
    assert owner.check_owner()['recovery_state']['halt']


@pytest.mark.parametrize('mutation', ['missing_audit', 'unauthorized_audit', 'financial', 'unjournaled', 'unapplied', 'binding'])
def test_unproven_or_changed_checkpoint_cannot_skip_complete_history(recovering, monkeypatch, mutation):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo'); monkeypatch.setenv('OKX_SITE', 'www')
    store, owner = recovering
    seed_checkpoint(store, orders=12, fills=3)
    with store.engine.begin() as db:
        if mutation == 'missing_audit':
            db.execute(AdminAuditEvent.__table__.delete())
        elif mutation == 'unauthorized_audit':
            db.execute(update(AdminAuditEvent).values(actor_role='read'))
        elif mutation == 'financial':
            db.execute(update(Position).values(amount=99))
        elif mutation == 'unapplied':
            db.execute(update(RuntimeJournal).values(applied=False))
        elif mutation == 'binding':
            db.execute(update(ExchangeCredential).values(account_id='www:other'))
        else:
            db.execute(RuntimeJournal.__table__.delete().where(RuntimeJournal.order_id == 'o00001'))
    assert store.snapshot().get('mode') != 'verified_checkpoint'
    assert owner.check_owner()['recovery_state']['halt']


def test_checkpoint_review_confirm_preserves_all_ledger_rows_and_remaining_costs(recovering, monkeypatch):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo'); monkeypatch.setenv('OKX_SITE', 'www')
    store, owner = recovering
    seed_checkpoint(store)
    publish_heartbeat(store, owner)
    request = store.request('recovery_check', 'checkpoint-check', {'expected_version': 0}, ADMIN, 'req')
    claimed = store.claim(owner); snapshot = store.snapshot()
    proof = dict(verified=True, scope='verified_checkpoint', venue_heads={'okx': '2001'})
    store.finish_check(owner, claimed, snapshot, [], proof, blockers=[])
    check = store.get(request['id'])
    payload = dict(expected_version=0, check_id=check['id'], confirmation_token=check['result']['confirmation_token'])
    publish_heartbeat(store, owner)
    reset = store.request('recovery_reset', 'checkpoint-reset', payload, ADMIN, 'reset')
    claimed = store.claim(owner)
    assert store.finish_reset(owner, claimed, store.snapshot(), [], proof)
    state = owner.check_owner()
    assert state['desired_state'] == 'stopped' and not state['recovery_state'].get('halt')
    assert store.get(reset['id'])['result']['stage'] == 'recovered'
    after = store.snapshot()
    assert after['mode'] == 'verified_checkpoint' and after['ledger_hash'] == snapshot['ledger_hash']
    assert after['positions'] == snapshot['positions']
    assert after['checkpoint']['expected_fills'] == 0
    assert after['checkpoint']['payload']['reduction_basis'] == {'preserve': True}
    assert after['checkpoint']['anchor']['operation_id'] == reset['id']
    assert after['checkpoint']['anchor']['venue_heads'] == {'okx': '2001'}
    payload = after['checkpoint']['payload']
    with store.engine.begin() as db:
        db.execute(update(RuntimeCheckpoint).values(payload={**payload, 'recovery_anchor': {
            **payload['recovery_anchor'], 'verified_at_ms': payload['recovery_anchor']['verified_at_ms'] + 1}}))
    assert store.snapshot().get('mode') != 'verified_checkpoint'


def test_checkpoint_reset_replay_returns_receipt_before_reading_history(recovering, monkeypatch):
    from hummingbot.core.admin_identity import AccessDenied, Principal

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, owner = recovering
    seed_checkpoint(store, orders=12, fills=3)
    store.request('recovery_check', 'check', {'expected_version': 0}, ADMIN, 'check')
    row = store.claim(owner)
    store.finish_check(owner, row, store.snapshot(), [], dict(verified=True, scope='verified_checkpoint'), blockers=[])
    token = store.get(row['id'])['result']['confirmation_token']
    payload = dict(expected_version=0, check_id=row['id'], confirmation_token=token)
    # Both callers miss the key before either takes the authority row lock.
    original_state = store._state
    lock_barrier = threading.Barrier(2, timeout=5)

    def concurrent_state(connection, *, lock=False):
        if lock:
            lock_barrier.wait()
        return original_state(connection, lock=lock)

    monkeypatch.setattr(store, '_state', concurrent_state)
    monkeypatch.setattr(store, 'operation_snapshot', lambda *args: pytest.fail('reset acceptance scanned the ledger'))
    with ThreadPoolExecutor(max_workers=2) as pool:
        receipts = list(pool.map(lambda req: store.request('recovery_reset', 'reset', payload, ADMIN, req), ['first', 'second']))
    receipt, second = receipts
    assert second['id'] == receipt['id']
    assert store.request('recovery_reset', 'reset', payload, ADMIN, 'retry')['id'] == receipt['id']
    with pytest.raises(ControlConflict) as conflict:
        store.request('recovery_reset', 'reset', {**payload, 'expected_version': 1}, ADMIN, 'different')
    assert conflict.value.code == 'idempotency_key_reused'
    with pytest.raises(AccessDenied):
        store.request('recovery_reset', 'reset', payload, Principal('reader', 'basic', 'read'), 'read-only')


@pytest.mark.asyncio
async def test_checkpoint_snapshot_rechecks_owner_and_reopens_discarded_postgres_connection(recovering, monkeypatch):
    from hummingbot.cli.recovery_runtime import RecoveryCoordinator
    from hummingbot.model import checkpoint_recovery
    from hummingbot.model.db_migration.postgres.io_deadline import bootstrap_io_budget

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, owner = recovering
    seed_checkpoint(store, orders=12, fills=3)
    receipt = store.request('recovery_check', 'check', {'expected_version': 0}, ADMIN, 'req')
    host = SimpleNamespace(store=store.state, owner=owner, running=False, start_task=None, managed_credentials=None,
                           hb=SimpleNamespace(trading_core=SimpleNamespace(strategy=None, _is_running=False,
                                              connector_manager=SimpleNamespace(connectors={}))), log=MagicMock())
    coordinator = RecoveryCoordinator(host)
    owner_check = AsyncMock(wraps=owner._read_owner_async)
    monkeypatch.setattr(owner, '_read_owner_async', owner_check)
    original = checkpoint_recovery._stream_ledger_hash
    sessions = []

    def delay_first_read(connection, **kwargs):
        sessions.append(connection.connection.driver_connection.get_backend_pid())
        if len(sessions) == 1:
            with bootstrap_io_budget(connection, time.monotonic() + .15):
                connection.exec_driver_sql('SELECT pg_sleep(1)')
        owner_check.assert_any_await(identity_only=True)
        return original(connection, **kwargs)

    monkeypatch.setattr(checkpoint_recovery, '_stream_ledger_hash', delay_first_read)
    try:
        await coordinator.run(receipt['id'])
    finally:
        await coordinator.close()
    assert len(sessions) == len(set(sessions)) == 2
    assert store.get(receipt['id'])['error'] == 'recovery_credentials_unavailable'
    assert owner.check_owner()['recovery_state']['halt']


@pytest.mark.parametrize('mutation', ['old_order', 'binding', 'risk', 'checkpoint'])
@pytest.mark.asyncio
async def test_changed_proof_blocks_the_queued_reset_before_exchange_reads(recovering, monkeypatch, mutation):
    from hummingbot.cli.recovery_runtime import RecoveryCoordinator

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo'); monkeypatch.setenv('OKX_SITE', 'www')
    store, owner = recovering
    seed_checkpoint(store)
    publish_heartbeat(store, owner)
    row = store.request('recovery_check', 'check', {'expected_version': 0}, ADMIN, 'req')
    claimed = store.claim(owner); snapshot = store.snapshot()
    store.finish_check(owner, claimed, snapshot, [], dict(verified=True, scope='verified_checkpoint', venue_heads={'okx': '2'}), blockers=[])
    check = store.get(row['id'])
    with store.engine.begin() as db:
        if mutation == 'old_order':
            db.execute(update(Order).where(Order.id == 'o00000').values(price=101))
        elif mutation == 'binding':
            db.execute(update(ExchangeCredential).values(version=2))
        elif mutation == 'checkpoint':
            db.execute(update(RuntimeCheckpoint).values(watermark=0))
        else:
            state = owner.check_owner()
            db.execute(update(BotState).values(recovery_state={**state['recovery_state'], 'policy_changed': True}))
    publish_heartbeat(store, owner)
    payload = dict(expected_version=0, check_id=check['id'], confirmation_token=check['result']['confirmation_token'])
    receipt = store.request('recovery_reset', 'reset', payload, ADMIN, 'reset')
    credentials = SimpleNamespace(reload=AsyncMock())
    host = SimpleNamespace(store=store.state, owner=owner, running=False, start_task=None, managed_credentials=credentials,
                           hb=SimpleNamespace(trading_core=SimpleNamespace(strategy=None, _is_running=False,
                                              connector_manager=SimpleNamespace(connectors={}))), log=MagicMock())
    coordinator = RecoveryCoordinator(host)
    try:
        await coordinator.run(receipt['id'])
    finally:
        await coordinator.close()
    completed = store.get(receipt['id'])
    assert completed['status'] == 'failed' and completed['error'] == 'recovery_state_changed'
    credentials.reload.assert_not_awaited()
    assert owner.check_owner()['recovery_state']['halt']


def test_bounded_native_lookup_joins_exact_order_trade_and_applied_journal(recovering, monkeypatch):
    from test.integration.postgres.test_admin_load_plans import nodes

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, _ = recovering
    seed_checkpoint(store, orders=1001, fills=1001)
    # Old unrelated venue orders should not make each recovery page scan
    # the entire order table.
    with store.engine.begin() as db:
        db.execute(update(Order).where(Order.id == 'o00001').values(price=101))
        db.execute(text("""
            INSERT INTO orders (id, config_file_path, strategy, market, symbol, base_asset, quote_asset,
                                creation_timestamp, order_type, amount, price, last_status,
                                last_update_timestamp, exchange_order_id, leverage)
            SELECT 'old-' || n, 'legacy', 'legacy', 'okx', 'BTC-USDT', 'BTC', 'USDT',
                   n, 'LIMIT_MAKER', 1, 100, 'BuyOrderCompleted', n, n::text, 1
            FROM generate_series(100000, 120000) n
        """))
        for table in ('orders', 'trade_fills', 'runtime_journal'):
            db.exec_driver_sql('ANALYZE ' + table)
    statements = []

    def capture(_connection, _cursor, statement, parameters, _context, _executemany):
        statements.append((statement, parameters))

    event.listen(store.engine, 'before_cursor_execute', capture)
    try:
        keys = [('okx', '0', '0'), ('okx', '1', '1'), ('okx', '2', '2'), ('okx', '1', '1')]
        rows = store.checkpoint_fill_rows(keys, 0)
    finally:
        event.remove(store.engine, 'before_cursor_execute', capture)
    assert sorted(row['fill']['exchange_trade_id'] for row in rows) == ['1', '2']
    assert all(row['journal']['exchange_trade_id'] == row['fill']['exchange_trade_id'] for row in rows)
    assert all(set(row['order']) == {'id', 'exchange_order_id', 'creation_pending', 'order_type', 'price'} for row in rows)
    assert all(row['order']['order_type'] == 'LIMIT_MAKER' for row in rows)
    assert {row['order']['id']: row['order']['price'] for row in rows} == {'o00001': 101, 'o00002': 100}
    assert store.checkpoint_fill_rows([('okx', 'wrong-order', '1')], 0) == []
    assert store.checkpoint_fill_rows([('okx', '1', '1')], max(row['journal_id'] for row in rows)) == []
    [statement] = statements
    with store.engine.begin() as db:
        plan = db.exec_driver_sql('EXPLAIN (FORMAT JSON) ' + statement[0], statement[1]).scalar_one()[0]['Plan']
        pending_id = db.scalar(update(RuntimeJournal).where(RuntimeJournal.event_key == 'fill:1')
                               .values(applied=False).returning(RuntimeJournal.id))
    assert 'Values Scan' in {node['Node Type'] for node in nodes(plan)}, plan
    assert all(node['Node Type'] != 'Seq Scan' or node.get('Relation Name') != 'orders'
               for node in nodes(plan)), plan
    assert store.checkpoint_fill_rows([('okx', '1', '1')], 0) == []
    assert [row['journal_id'] for row in store.checkpoint_fill_rows([('okx', '1', '1')], 0, pending_ids=[pending_id])] == [pending_id]


def test_pending_intent_beyond_legacy_page_is_still_visible(recovering, monkeypatch):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, owner = recovering
    seed_checkpoint(store, orders=5002, fills=0)
    with store.engine.begin() as db:
        db.execute(update(Order).where(Order.id == 'o05001').values(creation_pending=True))
    snapshot = store.snapshot()
    assert snapshot.get('mode') != 'verified_checkpoint'
    assert snapshot['truncated'] and snapshot['pending_intents']
    assert not any(row['creation_pending'] for row in snapshot['orders'])
    assert owner.check_owner()['recovery_state']['halt']


@pytest.mark.asyncio
async def test_large_postgres_ledger_verifies_complete_paged_native_venue_suffix(recovering, monkeypatch):
    from hummingbot.cli.recovery_runtime import RecoveryReader
    from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
    from hummingbot.core.checkpoint_recovery import verify_checkpoint_exchange
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, owner = recovering
    anchor = seed_checkpoint(store)
    publish_heartbeat(store, owner)
    request = store.request('recovery_check', 'paged-check', dict(expected_version=0), ADMIN, 'check')
    claimed = store.claim(owner)
    snapshot = store.snapshot()
    calls = []
    stamp = str(int((anchor + timedelta(minutes=10)).timestamp() * 1000))
    connector = OkxExchange(okx_api_key='test', okx_secret_key='test', okx_passphrase='test', trading_required=False)

    async def venue(*, path_url, params=None, **kwargs):
        params = params or {}
        calls.append((path_url, params.get('limit')))
        if path_url.endswith('/config'):
            data = [dict(uid='42')]
        elif path_url.endswith(('/orders-pending', '/positions')):
            data = []
        elif path_url.endswith('/fills'):
            last = int(params.get('after', '2002')) - 2
            data = [dict(ordId=str(i), clOrdId=f'o{i:05}', tradeId=str(i), billId=str(i + 1),
                         ts=stamp, fillTime=stamp, fillSz='1', fillPx='100', feeCcy='USDT', fee='-.1',
                         instId='BTC-USDT', side='buy') for i in range(last, max(0, last - int(params['limit'])), -1)]
        else:
            pytest.fail('Historical per-order REST is forbidden for the checkpoint route')
        return dict(code='0', data=data)

    connector._api_get = AsyncMock(side_effect=venue)
    reader = RecoveryReader(connector)

    async def lookup(keys, watermark):
        return await asyncio.to_thread(store.checkpoint_fill_rows, keys, watermark)

    try:
        proof = await verify_checkpoint_exchange(snapshot, {'okx': reader}, lookup)
        assert proof['verified'] and proof['fills_checked'] == 2000 and proof['orders_checked'] == 0
        # Two complete scans including empty final pages and a fresh head after exposure.
        assert [limit for path, limit in calls if path.endswith('/fills')] == ['100'] * 42 + ['1']
        assert owner.check_owner()['recovery_state']['halt']
        store.finish_check(owner, claimed, snapshot, [], proof, blockers=[])
        check = store.get(request['id'])
        publish_heartbeat(store, owner)
        reset = store.request('recovery_reset', 'paged-reset', dict(expected_version=0, check_id=check['id'],
                              confirmation_token=check['result']['confirmation_token']), ADMIN, 'reset')
        claimed = store.claim(owner)
        current = store.snapshot()
        fresh_proof = await verify_checkpoint_exchange(current, {'okx': reader}, lookup)
        assert store.finish_reset(owner, claimed, current, [], fresh_proof)
        after = store.snapshot()
        assert after['positions'] == snapshot['positions'] and after['ledger_hash'] == snapshot['ledger_hash']
        assert after['checkpoint']['anchor']['operation_id'] == reset['id']
        assert after['checkpoint']['expected_fills'] == 0
        assert owner.check_owner()['desired_state'] == 'stopped'
        assert not owner.check_owner()['recovery_state'].get('halt')
    finally:
        await reader.close()


def test_ineligible_reset_rejected_before_hashing_checkpoint(recovering, monkeypatch):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, owner = recovering
    seed_checkpoint(store, orders=12, fills=3)
    store.request('recovery_check', 'check', {'expected_version': 0}, ADMIN, 'check')
    row = store.claim(owner)
    monkeypatch.setattr('hummingbot.model.recovery_store.PROOF_TTL_SECONDS', -1)
    store.finish_check(owner, row, store.snapshot(), [], dict(verified=True, scope='verified_checkpoint'), blockers=[])
    payload = dict(check_id=row['id'], expected_version=0, confirmation_token=store.get(row['id'])['result']['confirmation_token'])
    monkeypatch.setattr(store, 'operation_snapshot', lambda *args: pytest.fail('ineligible reset scanned history'))
    for changes, code in [({}, 'recovery_proof_expired'), ({'expected_version': 1}, 'control_version_changed'),
                          ({'confirmation_token': 'invalid'}, 'recovery_confirmation_invalid')]:
        with pytest.raises(ControlConflict) as conflict:
            store.request('recovery_reset', 'reset', {**payload, **changes}, ADMIN, 'reset')
        assert conflict.value.code == code


@pytest.mark.parametrize('change', ['expiry', 'control_version'])
def test_reset_rechecks_proof_and_control_version_after_waiting_for_state_lock(recovering, monkeypatch, change):
    from hummingbot.model.admin_command import AdminCommand

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, owner = recovering
    seed_checkpoint(store, orders=3, fills=1)
    store.request('recovery_check', 'check', {'expected_version': 0}, ADMIN, 'check')
    row = store.claim(owner)
    store.finish_check(owner, row, store.snapshot(), [], dict(verified=True, scope='verified_checkpoint'), blockers=[])
    report = store.get(row['id'])['result']
    payload = dict(check_id=row['id'], expected_version=0, confirmation_token=report['confirmation_token'])
    with ThreadPoolExecutor(1) as pool:
        with store.engine.begin() as blocker:
            blocker.execute(select(BotState.bot_id).with_for_update())
            reset = pool.submit(store.request, 'recovery_reset', 'reset', payload, ADMIN, 'reset')
            deadline = time.monotonic() + 10
            while not blocker.exec_driver_sql(
                    'SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))').scalar():
                assert not reset.done() and time.monotonic() < deadline, 'reset did not reach the state row lock'
                time.sleep(.005)
            if change == 'expiry':
                expiry = blocker.scalar(select(func.clock_timestamp()))
                blocker.execute(update(AdminCommand).where(AdminCommand.id == row['id']).values(
                    result={**report, 'expires_at': expiry.isoformat()}))
            else:
                blocker.execute(update(BotState).where(BotState.bot_id == store.bot_id).values(control_version=1))
        with pytest.raises(ControlConflict) as conflict:
            reset.result()
        assert conflict.value.code == ('recovery_proof_expired' if change == 'expiry' else 'control_version_changed')
    assert owner.check_owner()['recovery_state']['halt']
    assert not owner.check_owner()['recovery_state'].get('recovery_operation')


@pytest.mark.parametrize('change', ['update', 'delete', 'replace', 'uncommitted', 'rollback', 'schema'])
def test_locked_ledger_validation_catches_intervening_writes(recovering, monkeypatch, change):
    from hummingbot.model import checkpoint_recovery

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, _ = recovering
    seed_checkpoint(store, orders=12, fills=3)
    with store.engine.connect() as writer:
        edit = update(Order).where(Order.id == 'o00000').values(price=101)
        if change == 'uncommitted':
            writer.execute(edit)
        original = store.snapshot()
        if change in ('update', 'rollback'):
            writer.execute(edit)
        if change in ('delete', 'replace'):
            old = writer.execute(Order.__table__.delete().where(Order.id == 'o00011').returning(
                *Order.__table__.c)).mappings().one()
            if change == 'replace':
                writer.execute(Order.__table__.insert().values(**{**old, 'price': 105}))
        if change == 'schema':
            writer.execute(text('ALTER TABLE orders ADD COLUMN extra TEXT'))
        if change == 'rollback':
            writer.rollback()
        else:
            writer.commit()
    hashes = MagicMock(wraps=checkpoint_recovery._stream_ledger_hash)
    monkeypatch.setattr(checkpoint_recovery, '_stream_ledger_hash', hashes)
    with store.engine.begin() as db:
        store._lock_checkpoint_proof(db, original)
        final = store.operation_snapshot({}, db, checked_snapshot=original)
    assert (final['ledger_hash'] == original['ledger_hash']) is (change == 'rollback')
    assert hashes.call_count == int(change != 'rollback')


@pytest.mark.parametrize('fault', ['unlocked', 'epoch', 'statement_timeout'])
def test_ledger_reuse_falls_back_when_version_proof_is_unavailable(recovering, monkeypatch, fault):
    from hummingbot.model import checkpoint_recovery

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, _ = recovering
    seed_checkpoint(store, orders=12, fills=3)
    original = store.snapshot()
    hashes = MagicMock(wraps=checkpoint_recovery._stream_ledger_hash)
    monkeypatch.setattr(checkpoint_recovery, '_stream_ledger_hash', hashes)
    if fault == 'epoch':
        snapshot = checkpoint_recovery._ledger_snapshot

        def wrapped(*args, **kwargs):
            xmin, xmax, relations = snapshot(*args, **kwargs)
            return xmin, xmax + 2 ** 32, relations

        monkeypatch.setattr(checkpoint_recovery, '_ledger_snapshot', wrapped)

    def cancel_read(connection, _cursor, statement, parameters, _context, _many):
        if 'bool_or(xmin' in statement:
            with connection.connection.driver_connection.cursor() as settings:
                settings.execute("SET LOCAL statement_timeout = '30ms'")
            statement = 'SELECT pg_sleep(.2)'
        return statement, parameters

    with store.engine.begin() as db:
        if fault != 'unlocked':
            store._lock_checkpoint_proof(db, original)
        if fault == 'statement_timeout':
            event.listen(db, 'before_cursor_execute', cancel_read, retval=True)
        final = store.operation_snapshot({}, db, checked_snapshot=original)
        assert db.exec_driver_sql('SHOW statement_timeout').scalar_one() == '2s'
    assert final['ledger_hash'] == original['ledger_hash']
    hashes.assert_called_once()


def test_small_ledger_ranges_use_one_bounded_result_instead_of_server_cursor(recovering):
    from hummingbot.model.checkpoint_recovery import ledger_hash
    store, _ = recovering
    seed_checkpoint(store, orders=12, fills=3)
    cursors = []

    def capture(_connection, cursor, statement, _parameters, _context, _many):
        if 'SELECT sha256(' in statement:
            cursors.append(cursor.name)

    with store.engine.begin() as db:
        event.listen(db, 'after_cursor_execute', capture)
        ledger_hash(db)
    assert cursors and not any(cursors)
