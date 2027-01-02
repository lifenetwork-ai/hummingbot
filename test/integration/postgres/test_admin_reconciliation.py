import pytest

from hummingbot.core.bot_ownership import BotOwnership
from hummingbot.model.admin_store import AdminStore
from hummingbot.model.bot_state_store import BotStateStore, ControlConflict
from hummingbot.model.db_migration.postgres.runner import bootstrap_postgres


@pytest.fixture
def checks(pg_engine):
    bootstrap_postgres(pg_engine, auto_migrate=True)
    state = BotStateStore(pg_engine, "hummingbot")
    state.ensure()
    owner = BotOwnership(pg_engine, "hummingbot")
    assert owner.try_acquire()
    try:
        yield AdminStore(state), owner
    finally:
        owner.release()


def test_check_retry_and_owner_fencing_never_change_trading_authority(checks):
    store, owner = checks
    from sqlalchemy import update

    from hummingbot.model.bot_state import BotState
    with store.engine.begin() as connection:
        connection.execute(update(BotState).where(BotState.bot_id == store.bot_id).values(recovery_state={"halt": True}))
    before = store.store.read()
    payload = {"market": "all"}
    first = store.request_check("check-1", payload)
    assert first["status"] == "accepted"
    assert store.request_check("check-1", payload)["id"] == first["id"]
    with pytest.raises(ControlConflict):
        store.request_check("check-1", {"market": "spot"})
    with pytest.raises(ControlConflict):
        store.request_check("check-2", payload)
    claim = store.claim_check(owner.owner_uuid, owner.generation)
    assert claim["id"] == first["id"]
    report = {"state": "incomplete", "markets": [], "started_at": None, "finished_at": None}
    assert not store.finish_check(first["id"], "old-owner", owner.generation, report)
    assert store.finish_check(first["id"], owner.owner_uuid, owner.generation, report)
    latest = store.latest_check()
    assert latest["status"] == "succeeded" and latest["result"]["state"] == "incomplete"
    after = store.store.read()
    for key in ("control_version", "desired_state", "mm_session", "recovery_state"):
        assert after[key] == before[key]


def test_owner_unavailable_check_is_terminal_without_starting_a_strategy(pg_engine):
    bootstrap_postgres(pg_engine, auto_migrate=True)
    state = BotStateStore(pg_engine, "hummingbot")
    state.ensure()
    store = AdminStore(state)
    receipt = store.request_check("offline-check", {"market": "spot"})
    assert receipt["result"]["state"] == "unavailable"
    assert receipt["status"] == "failed"
    assert store.store.read()["control_version"] == 0


def test_funding_checkpoint_does_not_invalidate_trading_reconciliation(checks):
    from sqlalchemy import update

    from hummingbot.core.admin_reconciliation import ReconciliationRequest
    from hummingbot.model.bot_state import BotState
    store, _ = checks
    request = ReconciliationRequest(market="all")
    before = store.reconciliation_scope(request, 0)
    with store.engine.begin() as connection:
        connection.execute(update(BotState).where(BotState.bot_id == store.bot_id).values(
            # Funding updates preserve the owner's journal/fencing metadata.
            recovery_state=BotState.recovery_state.op('||')({"funding_sync": {"covered_until_ms": 1800000000000}})))
    assert store.reconciliation_scope(request, 0)["fingerprint"] == before["fingerprint"]
    with store.engine.begin() as connection:
        connection.execute(update(BotState).where(BotState.bot_id == store.bot_id).values(
            recovery_state=BotState.recovery_state.op('||')({"funding_sync": {"covered_until_ms": 1800000120000}, "halt": True})))
    assert store.reconciliation_scope(request, 0)["fingerprint"] != before["fingerprint"]


def test_empty_check_queue_does_not_lock_control_row(checks):
    from sqlalchemy import event, select

    from hummingbot.model.bot_state import BotState
    store, owner = checks
    statements = []

    def observe(connection, cursor, statement, parameters, context, many):
        statements.append(statement)

    event.listen(store.engine, 'before_cursor_execute', observe)
    try:
        assert store.claim_check(owner.owner_uuid, owner.generation) is None
    finally:
        event.remove(store.engine, 'before_cursor_execute', observe)
    assert len(statements) == 1
    assert 'admin_commands' in statements[0] and 'FOR UPDATE' not in statements[0]
    # The idle path must also remain usable while a control transaction owns
    # the bot row. A tight SQL deadline turns accidental lock waits into failure.
    with store.engine.begin() as blocker:
        blocker.execute(select(BotState.bot_id).where(BotState.bot_id == store.bot_id).with_for_update())

        def deadline(connection):
            connection.exec_driver_sql("SET LOCAL lock_timeout = '150ms'")

        event.listen(store.engine, 'begin', deadline)
        try:
            assert store.claim_check(owner.owner_uuid, owner.generation) is None
        finally:
            event.remove(store.engine, 'begin', deadline)


@pytest.mark.parametrize('change', ['completed', 'owner_changed'])
def test_check_candidate_is_revalidated_after_unlocked_probe(checks, change):
    from sqlalchemy import event, update

    from hummingbot.model.admin_command import AdminCommand
    from hummingbot.model.bot_state import BotState
    store, owner = checks
    receipt = store.request_check('race-check', {'market': 'spot'})
    changed = []

    def between_probe_and_claim(connection, cursor, statement, parameters, context, many):
        if changed or not statement.startswith('SELECT admin_commands.id ') or 'FOR UPDATE' in statement:
            return
        changed.append(True)
        with store.engine.begin() as concurrent:
            if change == 'completed':
                concurrent.execute(update(AdminCommand).where(AdminCommand.id == receipt['id']).values(status='succeeded'))
            else:
                concurrent.execute(update(BotState).where(BotState.bot_id == store.bot_id).values(owner_generation=owner.generation + 1))

    event.listen(store.engine, 'after_cursor_execute', between_probe_and_claim)
    try:
        assert store.claim_check(owner.owner_uuid, owner.generation) is None
    finally:
        event.remove(store.engine, 'after_cursor_execute', between_probe_and_claim)
    assert changed == [True]
    assert store.command_by_id(receipt['id'])['status'] == ('succeeded' if change == 'completed' else 'accepted')


def test_stale_check_worker_cannot_claim_but_current_owner_can_reclaim(checks):
    store, owner = checks
    receipt = store.request_check('reclaim-check', {'market': 'spot'})
    assert store.claim_check('stale-owner', owner.generation) is None
    first = store.claim_check(owner.owner_uuid, owner.generation)
    assert first['id'] == receipt['id'] and first['status'] == 'applying'
    assert store.claim_check(owner.owner_uuid, owner.generation - 1) is None
    second = store.claim_check(owner.owner_uuid, owner.generation)
    assert second['id'] == receipt['id']
    assert second['result']['lease'] == {'owner_uuid': owner.owner_uuid, 'generation': owner.generation}


def test_empty_check_queue_uses_probe_as_liveness_check(checks, monkeypatch):
    import hummingbot.core.engine_diagnostics as diagnostic

    store, owner = checks
    store.engine.pool.dispose()
    with store.engine.connect():
        pass
    tracer = diagnostic.EngineDiagnostics(emit=lambda _: None)
    tracer.attach_engine(store.engine)
    monkeypatch.setattr(diagnostic, '_ACTIVE', tracer)
    try:
        assert store.claim_check(owner.owner_uuid, owner.generation) is None
        operations = tracer.snapshot()['operations']
        assert operations['db.sql']['completed'] == 1
        assert 'db.ping' not in operations
        with store.engine.connect():
            pass
        assert tracer.snapshot()['operations']['db.ping']['completed'] == 1
    finally:
        tracer.detach_engine()


def test_check_probe_reconnects_before_claiming_on_stale_pool(checks):
    from sqlalchemy import text

    store, owner = checks
    receipt = store.request_check('reconnect-check', {'market': 'spot'})
    store.engine.pool.dispose()
    with store.engine.connect() as connection:
        pid = connection.scalar(text('SELECT pg_backend_pid()'))
    assert owner.connection.scalar(text('SELECT pg_terminate_backend(:pid, 2000)'), {'pid': pid})
    owner.connection.commit()
    claim = store.claim_check(owner.owner_uuid, owner.generation)
    assert claim['id'] == receipt['id'] and claim['status'] == 'applying'


def test_local_scope_bounds_history_before_loading_order_evidence(checks):
    from test.integration.postgres.test_admin_load_plans import nodes

    from sqlalchemy import event, text

    from hummingbot.core.admin_reconciliation import ReconciliationRequest

    store, _ = checks
    with store.engine.begin() as db:
        db.execute(text("SET LOCAL statement_timeout='30s'"))
        db.execute(text("""
            INSERT INTO orders (id, config_file_path, strategy, market, symbol, base_asset, quote_asset,
                creation_timestamp, order_type, amount, leverage, price, last_status, last_update_timestamp)
            SELECT 'hist-' || n, 'test', 'mm', CASE WHEN n%2=0 THEN 'okx' ELSE 'okx_perpetual' END,
                CASE WHEN n=4 THEN 'BTC-USDT' ELSE 'LIFE-USDT' END, CASE WHEN n=4 THEN 'BTC' ELSE 'LIFE' END,
                'USDT', 1000, 'LIMIT_MAKER', 1, 1, 10,
                CASE WHEN n IN (1,2,3) THEN 'BuyOrderCreated' ELSE 'OrderCancelled' END,
                CASE WHEN n=1 THEN 3000 WHEN n IN (4,5,6) THEN 2000 ELSE 1000 END
            FROM generate_series(1, 100000) n
        """))
        db.execute(text('ANALYZE orders'))
    statements = []

    def capture(conn, cursor, statement, parameters, context, many):
        if 'FROM orders' in statement:
            statements.append((statement, parameters))

    event.listen(store.engine, 'before_cursor_execute', capture)
    try:
        page = store.reconciliation_scope(ReconciliationRequest(), 2000)
    finally:
        event.remove(store.engine, 'before_cursor_execute', capture)
    assert [row['id'] for row in page['orders']] == ['hist-1', 'hist-4', 'hist-5', 'hist-6', 'hist-2', 'hist-3']
    assert not page['truncated']
    limited = store.reconciliation_scope(ReconciliationRequest(max_orders=3), 2000)
    assert [row['id'] for row in limited['orders']] == ['hist-1', 'hist-4', 'hist-5']
    assert limited['truncated']
    spot = store.reconciliation_scope(ReconciliationRequest(market='spot', pair='LIFE-USDT', max_orders=2), 2000)
    assert [row['id'] for row in spot['orders']] == ['hist-6', 'hist-2']
    assert not spot['truncated']
    with store.engine.connect() as db:
        assert statements
        for statement, parameters in statements:
            result = db.exec_driver_sql('EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) ' + statement, parameters).scalar_one()[0]
            scans = [node for node in nodes(result['Plan']) if node.get('Relation Name') == 'orders']
            assert scans
            assert all(s['Node Type'] != 'Seq Scan' and s.get('Rows Removed by Filter', 0) < 1000 for s in scans)
