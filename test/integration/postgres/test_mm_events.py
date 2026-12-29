"""Events share existing control/session transactions; no second session engine."""
import asyncio
import random
from test.hummingbot.client.config.test_mm_profiles import CATALOGUE
from unittest.mock import patch

import pytest
from sqlalchemy import event, select

from hummingbot.client.config.mm_profiles import MMProfilesConfig
from hummingbot.core.bot_ownership import BotOwnership
from hummingbot.core.mm_session import MMSessionRequest
from hummingbot.model.admin_store import AdminStore
from hummingbot.model.bot_state_store import BotStateStore
from hummingbot.model.db_migration.postgres.runner import bootstrap_postgres
from hummingbot.model.mm_event import MMEvent, session_events


@pytest.fixture
def history(pg_engine):
    bootstrap_postgres(pg_engine, auto_migrate=True)
    store = BotStateStore(pg_engine, 'hummingbot')
    store.ensure()
    return store, AdminStore(store), asyncio.run(MMProfilesConfig.load(CATALOGUE))


def start(history, *, selection='fixed'):
    store, admin, catalogue = history
    request = MMSessionRequest(market_mode='spot', profile_id='sideways', duration_seconds=600) if selection == 'fixed' else MMSessionRequest(
        market_mode='spot', selection='random', profile_ids=['sideways'], step_duration_seconds=60, duration_seconds=600)
    payload = dict(action='start', expected_version=0, **request.model_dump(exclude_none=True))
    receipt = admin.command('start', payload, catalogue=catalogue, request=request, principal='operator')
    return receipt, payload, request


def test_atomic_receipt_rollback_retry_and_snapshot_survives_catalogue_edits(history):
    store, admin, catalogue = history
    with patch.object(admin, '_insert_command', side_effect=ValueError('receipt fails')):
        with pytest.raises(ValueError):
            start(history)
    assert store.read()['control_version'] == 0
    with store.engine.connect() as connection:
        assert not connection.execute(select(MMEvent.id)).first()
    receipt, payload, request = start(history)
    assert admin.command('start', payload, catalogue=catalogue, request=request, principal='another')['id'] == receipt['id']
    catalogue.markets['spot'].total_amount_quote = 999
    result = session_events(store, receipt['session_id'])
    assert result['history_complete'] and len(result['items']) == 1
    created = result['items'][0]
    assert created['principal'] == 'operator' and created['source'] == 'admin_api'
    assert created['payload']['configuration']['catalogue']['markets']['spot']['total_amount_quote'] == '100'


def test_random_repeated_draw_activation_expiry_and_takeover_are_not_duplicated(history):
    store, _, _ = history
    receipt, _, _ = start(history, selection='random')
    owner = BotOwnership(store.engine, store.bot_id)
    assert owner.try_acquire()
    identity = receipt['session_id']
    anchors = {'life_spot': dict(life='.1', sources={})}

    def change(fn, generation=0):
        return store.update_mm_session(owner_uuid=owner.owner_uuid, owner_generation=owner.generation, version=1,
                                       session_id=identity, generation=generation, change=fn)
    try:
        current = change(lambda session, now: session.ready(now=now, anchors=anchors))
        change(lambda session, now: session.ready(now=now, anchors=anchors))

        def rotate(session, now):
            session.advance(now=session.started_at + 61, rng=random.Random(1))
        current = change(rotate)
        assert current.profile_id == 'sideways' and current.generation == 1
        result = session_events(store, identity)
        assert [row['event_type'] for row in reversed(result['items'])] == ['session_created', 'step_started', 'step_changed']
        assert result['items'][0]['old_profile'] == 'sideways' == result['items'][0]['new_profile']
        owner.release()
        replacement = BotOwnership(store.engine, store.bot_id)
        assert replacement.try_acquire()
        replacement.release()
        assert len(session_events(store, identity)['items']) == 3
    finally:
        owner.release()


def test_cursor_filter_binding_bounded_reads_and_missing_legacy_coverage(history):
    store, _, _ = history
    receipt, _, _ = start(history)
    result = session_events(store, receipt['session_id'], limit=1)
    assert result['next_cursor'] is None
    assert not session_events(store, 'legacy-session')['history_complete']
    with pytest.raises(ValueError):
        session_events(store, receipt['session_id'], limit=501)
    with pytest.raises(ValueError):
        session_events(store, receipt['session_id'], cursor='invalid')
    queries = []

    def count(*args):
        queries.append(1)
    event.listen(store.engine, 'before_cursor_execute', count)
    try:
        session_events(store, receipt['session_id'])
    finally:
        event.remove(store.engine, 'before_cursor_execute', count)
    assert len(queries) == 2


def test_guard_transitions_publish_atomically_and_do_not_generate_tick_events(history):
    store, _, _ = history
    receipt, _, _ = start(history)
    owner = BotOwnership(store.engine, store.bot_id)
    assert owner.try_acquire()
    try:
        session = store.read()['mm_session']
        status = dict(mm_session={key: value for key, value in session.items() if key != 'catalogue'},
                      mm_markets=[dict(market='spot', ready=False, reason='market_price_unavailable', quote_guard=None)])
        for _ in range(4):
            assert store.publish(owner_uuid=owner.owner_uuid, owner_generation=owner.generation, version=1, status=dict(status), save_balances=False)
        result = session_events(store, session['id'], event_type='guard_changed')
        assert len(result['items']) == 1
        status['mm_markets'][0].update(ready=True, reason=None)
        assert store.publish(owner_uuid=owner.owner_uuid, owner_generation=owner.generation, version=1, status=status, save_balances=False)
        page = session_events(store, session['id'], limit=1, event_type='guard_changed')
        assert page['next_cursor']
        second = session_events(store, session['id'], limit=1, event_type='guard_changed', cursor=page['next_cursor'])
        assert len(second['items']) == 1 and second['items'][0]['id'] != page['items'][0]['id']
        with pytest.raises(ValueError):
            session_events(store, 'other', cursor=page['next_cursor'], event_type='guard_changed')
        with pytest.raises(ValueError):
            session_events(store, session['id'], cursor=page['next_cursor'], event_type='step_started')
        assert not store.publish(owner_uuid='stale', owner_generation=owner.generation, version=1, status=status, save_balances=False)
        assert len(session_events(store, session['id'], event_type='guard_changed')['items']) == 2
    finally:
        owner.release()


def test_guard_transition_keeps_book_and_recovery_evidence_without_tick_events(history):
    import json
    from decimal import Decimal

    from hummingbot.strategy_v2.utils.quote_guard import MarketObservation, QuoteGuard, QuoteGuardConfig

    store, _, _ = history
    receipt, _, _ = start(history)
    owner = BotOwnership(store.engine, store.bot_id)
    assert owner.try_acquire()
    guard = QuoteGuard(QuoteGuardConfig(enabled=True, max_deviation_bps='200', resume_deviation_bps='100',
                                        recovery_delay_seconds='5'))
    session_scope = dict(id=receipt['session_id'], generation=0)
    args = dict(owner_uuid=owner.owner_uuid, owner_generation=owner.generation, version=1, save_balances=False)

    def publish(now, book_at, *, valid=True):
        observation = MarketObservation(Decimal('100') if valid else None, book_at, now, (book_at,),
                                        detail=None if valid else 'stale_book')
        state = guard.evaluate(observation, Decimal('100'), now, sample=True)
        snapshot = dict(mm_session=session_scope, mm_markets=[dict(market='spot', ready=state['ready'],
                                                                   reason=state['reason_code'], quote_guard=state)])
        assert store.publish(**args, status=json.loads(json.dumps(snapshot, default=str)))

    try:
        publish(1002.25, 990, valid=False)
        publish(1003, 991, valid=False)
        publish(1004, 1003.5)
        publish(1006.5, 1006)
        publish(1009, 1008.75)
        publish(1010, 1009.75)
        rows = session_events(store, receipt['session_id'], event_type='guard_changed')['items']
        lost, recovering, ready = [row['payload'] for row in reversed(rows)]
        assert lost['diagnostics'] == dict(detail='stale_book', book_observed_at=990, evaluated_at=1002.25,
                                           book_age_seconds=12.25, recovery_valid_samples=0)
        assert recovering['current']['guard_reason'] == 'guard_recovering'
        assert recovering['diagnostics'] == dict(book_observed_at=1003.5, evaluated_at=1004, book_age_seconds=.5,
                                                 recovery_started_at=1004, recovery_valid_samples=1)
        assert ready['current']['ready'] and ready['diagnostics'] == dict(
            book_observed_at=1008.75, evaluated_at=1009, book_age_seconds=.25, recovery_valid_samples=2)
        assert 'diagnostics' not in store.read()['status']['mm_guard_observation']['markets']['spot']
    finally:
        owner.release()


def test_guard_transitions_record_spot_buy_block_reasons_without_balance_tick_events(history):
    store, _, _ = history
    receipt, _, _ = start(history)
    owner = BotOwnership(store.engine, store.bot_id)
    assert owner.try_acquire()
    args = dict(owner_uuid=owner.owner_uuid, owner_generation=owner.generation, version=1, save_balances=False)
    scope = dict(id=receipt['session_id'], generation=0)
    markets = [dict(market=name, ready=True) for name in ('spot', 'perpetual')]

    def publish(**outflow):
        assert store.publish(**args, status=dict(mm_session=scope, mm_markets=markets, spot_outflow=outflow))

    try:
        publish(buy_allowed=False, ready=False, remaining_quote=None)
        publish(buy_allowed=False, ready=True, remaining_quote='0')
        publish(buy_allowed=False, ready=True, remaining_quote='0', reserved_quote='100')
        publish(buy_allowed=False, ready=False, remaining_quote='0', reason_code='spot_outflow_reconciling',
                last_buy_denial='spot_outflow_limit')
        publish(buy_allowed=False, ready=False, remaining_quote='0', reason_code='spot_outflow_reconciling')
        publish(buy_allowed=True, ready=True, remaining_quote='10', last_buy_denial='spot_outflow_limit')
        publish(buy_allowed=True, ready=True, remaining_quote='20', last_buy_denial='spot_outflow_limit')
        publish(buy_allowed=True, ready=True, remaining_quote='20')
        publish(buy_allowed=False, ready=True, remaining_quote='0', last_buy_denial='arbitrary connector error')
        rows = session_events(store, receipt['session_id'], event_type='guard_changed')['items']
        spot = [row['payload'] for row in reversed(rows) if row['payload']['market'] == 'spot']
        assert [(row['current']['outflow_buy_allowed'], row['current'].get('outflow_buy_block_reason'),
                 row.get('diagnostics', {}).get('outflow_last_buy_denial')) for row in spot] == [
            (False, None, None),
            (False, 'spot_outflow_limit', None),
            (False, 'spot_outflow_reconciling', 'spot_outflow_limit'),
            (True, None, 'spot_outflow_limit'),
            (False, 'spot_outflow_limit', None),
        ]
        perpetual, = [row['payload'] for row in rows if row['payload']['market'] == 'perpetual']
        assert 'outflow_buy_block_reason' not in perpetual['current']
        assert 'diagnostics' not in perpetual
    finally:
        owner.release()


def test_event_insert_failure_rolls_back_owner_transition_and_migration_replay_keeps_history(history):
    store, _, _ = history
    receipt, _, _ = start(history)
    owner = BotOwnership(store.engine, store.bot_id)
    assert owner.try_acquire()
    try:
        before = store.read()['mm_session']
        with patch('hummingbot.model.mm_event.append_event', side_effect=ValueError('event unavailable')):
            with pytest.raises(ValueError):
                store.update_mm_session(owner_uuid=owner.owner_uuid, owner_generation=owner.generation, version=1,
                                        session_id=receipt['session_id'], generation=0,
                                        change=lambda session, now: session.ready(now=now, anchors={'life_spot': dict(life='.1', sources={})}))
        assert store.read()['mm_session'] == before
        bootstrap_postgres(store.engine, auto_migrate=True)
        assert len(session_events(store, receipt['session_id'])['items']) == 1
    finally:
        owner.release()


@pytest.mark.asyncio
async def test_history_and_liquidity_http_are_authenticated_bounded_and_use_only_db(history):
    from types import SimpleNamespace

    from aiohttp import BasicAuth, web
    from aiohttp.test_utils import TestClient, TestServer

    from hummingbot.cli.admin_api import ADMIN_PREFIX, AdminAPI, admin_middleware
    from hummingbot.client.config.admin_config import AdminSettings
    store, admin, catalogue = history
    receipt, _, _ = start(history)
    settings = AdminSettings(True, 'operator', 'offline-admin', basic_auth_enabled=True)
    app = web.Application(middlewares=[admin_middleware(settings)])
    AdminAPI(SimpleNamespace(store=store), settings, catalogue=catalogue).register(app)
    async with TestClient(TestServer(app)) as client:
        path = ADMIN_PREFIX + '/sessions/' + receipt['session_id'] + '/events'
        assert (await client.get(path)).status == 401
        auth = {'Authorization': BasicAuth('operator', 'offline-admin').encode()}
        response = await client.get(path, headers=auth)
        body = await response.json()
        assert response.status == 200 and body['items'][0]['created_at'].endswith('Z')
        owner = BotOwnership(store.engine, store.bot_id)
        assert owner.try_acquire()
        try:
            market = dict(market='spot', ready=False, reason='market_price_unavailable', quote_guard=dict(
                reason_code='market_price_unavailable', detail='inconsistent_own_depth', book_observed_at=1000,
                evaluated_at=1000.25))
            status = dict(mm_session=dict(id=receipt['session_id'], generation=0), mm_markets=[market])
            assert store.publish(owner_uuid=owner.owner_uuid, owner_generation=owner.generation, version=1,
                                 status=status, save_balances=False)
            response = await client.get(path + '?event_type=guard_changed', headers=auth)
            event_payload, = [row['payload'] for row in (await response.json())['items']]
            assert response.status == 200 and event_payload['diagnostics'] == dict(
                detail='inconsistent_own_depth', book_observed_at=1000, evaluated_at=1000.25, book_age_seconds=.25)
        finally:
            owner.release()
        assert (await client.get(path + '?limit=501', headers=auth)).status == 422
        response = await client.get(ADMIN_PREFIX + '/statistics/liquidity', headers=auth)
        assert response.status == 200 and (await response.json())['state'] == 'unavailable'


def test_stale_observer_snapshot_preserves_durable_signature_without_a_false_event(history):
    from hummingbot.model.mm_event import record_guards
    store, _, _ = history
    receipt, _, _ = start(history)
    session = store.read()['mm_session']
    previous = {'mm_guard_observation': dict(sequence=4, identity=[session['id'], session['generation']], markets={})}
    stale = dict(mm_session={**session, 'generation': 99}, mm_markets=[dict(market='spot', ready=True)])
    with store.engine.begin() as connection:
        record_guards(connection, store.bot_id, session, previous, stale, 1)
    assert stale['mm_guard_observation'] == previous['mm_guard_observation']
    assert not session_events(store, receipt['session_id'], event_type='guard_changed')['items']


def test_malformed_optional_guard_observation_does_not_rollback_heartbeat_and_recovers(history):
    store, _, _ = history
    receipt, _, _ = start(history)
    owner = BotOwnership(store.engine, store.bot_id)
    assert owner.try_acquire()
    try:
        session = store.read()['mm_session']
        status = dict(mm_session=session, mm_markets=[None])
        assert store.publish(owner_uuid=owner.owner_uuid, owner_generation=owner.generation, version=1, status=status, save_balances=False)
        assert store.read()['status']['mm_history_error'] == 'guard_history_unavailable'
        status['mm_markets'] = [dict(market='spot', ready=True)]
        assert store.publish(owner_uuid=owner.owner_uuid, owner_generation=owner.generation, version=1, status=status, save_balances=False)
        assert not store.read()['status'].get('mm_history_error')
        assert len(session_events(store, receipt['session_id'], event_type='guard_changed')['items']) == 1
    finally:
        owner.release()


def test_large_page_has_constant_query_count(history):
    from sqlalchemy import text
    store, _, _ = history
    receipt, _, _ = start(history)
    with store.engine.begin() as connection:
        # Include non-guard transitions so session_created is selective even
        # within the partial index. An all-guard fixture leaves just one row.
        connection.execute(text("""INSERT INTO mm_events
            (bot_id,session_id,event_key,event_type,source,generation,control_version,payload,created_at)
            SELECT :bot,:session,'bulk-'||n,CASE WHEN n%2=0 THEN 'guard_changed' ELSE 'step_changed' END,
                   'observer',0,1,'{}'::jsonb,clock_timestamp()
            FROM generate_series(1,1000) n"""), {'bot': store.bot_id, 'session': receipt['session_id']})
    counts = []

    def count(*args):
        counts.append(1)
    event.listen(store.engine, 'before_cursor_execute', count)
    try:
        page = session_events(store, receipt['session_id'], limit=500)
    finally:
        event.remove(store.engine, 'before_cursor_execute', count)
    assert len(page['items']) == 500 and len(counts) == 2 and page['next_cursor']
    with store.engine.begin() as connection:
        connection.execute(text("ANALYZE mm_events"))
        plan = connection.execute(text("""EXPLAIN (FORMAT JSON) SELECT id FROM mm_events
            WHERE bot_id=:bot AND session_id=:session AND event_type='session_created' ORDER BY id DESC LIMIT 1"""),
                                  {'bot': store.bot_id, 'session': receipt['session_id']}).scalar()[0]['Plan']

    def indexed(node):
        return 'event_type' in node.get('Index Cond', '') or any(indexed(child) for child in node.get('Plans', []))
    assert indexed(plan)


def test_excluded_guard_history_uses_partial_index_under_generic_plan(history):
    import re
    import time
    from test.integration.postgres.test_admin_load_plans import nodes

    from sqlalchemy import text

    from hummingbot.model.db_migration.postgres.io_deadline import bootstrap_io_budget

    store, _, _ = history
    receipt, _, _ = start(history)
    session_id = receipt['session_id']
    with store.engine.begin() as connection:
        with bootstrap_io_budget(connection, time.monotonic() + 60):
            connection.execute(text("SELECT set_config('statement_timeout','60s',true)"))
            connection.execute(text("""INSERT INTO mm_events
                (bot_id,session_id,event_key,event_type,source,generation,control_version,payload,created_at)
                SELECT :bot,:session,'guard-plan-'||n,
                    CASE WHEN n<=11 THEN 'step_changed' ELSE 'guard_changed' END,
                    'observer',0,1,'{}'::jsonb,clock_timestamp()
                FROM generate_series(1,100011) n"""), {'bot': store.bot_id, 'session': session_id})
            connection.execute(text("ANALYZE mm_events"))

    statements = []

    def capture(_db, _cursor, statement, parameters, _context, _many):
        if 'ORDER BY mm_events.id DESC' in statement:
            statements.append((statement, parameters))

    event.listen(store.engine, 'before_cursor_execute', capture)
    try:
        first = session_events(store, session_id, limit=10, exclude_event_type='guard_changed')
        second = session_events(store, session_id, limit=10, exclude_event_type='guard_changed',
                                cursor=first['next_cursor'])
    finally:
        event.remove(store.engine, 'before_cursor_execute', capture)
    assert len(first['items']) == 10 and len(second['items']) == 2 and second['next_cursor'] is None
    assert all(item['event_type'] != 'guard_changed' for page in (first, second) for item in page['items'])

    # Explain the real page SQL, including its bound predicates and limit.
    # Convert psycopg2 named placeholders into PostgreSQL PREPARE parameters
    # so we exercise the generic plan rather than only a literalized query.
    assert len(statements) == 2
    for statement, parameters in statements:
        names = list(dict.fromkeys(re.findall(r'%\(([^)]+)\)s', statement)))
        prepared = re.sub(r'%\(([^)]+)\)s', lambda match: '$' + str(names.index(match[1]) + 1), statement)
        arguments = ','.join('%(' + name + ')s' for name in names)
        with store.engine.begin() as connection:
            connection.execute(text("SET LOCAL plan_cache_mode = force_generic_plan"))
            connection.exec_driver_sql("PREPARE guard_history_page AS " + prepared)
            try:
                plan = connection.exec_driver_sql(
                    "EXPLAIN (ANALYZE, FORMAT JSON) EXECUTE guard_history_page(" + arguments + ")",
                    parameters,
                ).scalar_one()[0]['Plan']
            finally:
                connection.exec_driver_sql("DEALLOCATE guard_history_page")
        assert any(node.get('Index Name') == 'idx_mm_events_session_without_guards' for node in nodes(plan)), plan
        assert not {'Sort', 'Seq Scan'} & {node['Node Type'] for node in nodes(plan)}, plan
        assert sum(node.get('Rows Removed by Filter', 0) for node in nodes(plan)) <= 2, plan


@pytest.mark.parametrize('aged_during_startup', [False, True])
@pytest.mark.asyncio
async def test_live_liquidity_http_uses_published_snapshot_and_marks_owner_gap_unknown(history, monkeypatch, aged_during_startup):
    import json
    import time
    from test.hummingbot.strategy_v2.controllers.test_quote_guard import order
    from types import SimpleNamespace

    from aiohttp import BasicAuth, web
    from aiohttp.test_utils import TestClient, TestServer
    from sqlalchemy import text

    from hummingbot.cli.admin_api import ADMIN_PREFIX, AdminAPI, admin_middleware
    from hummingbot.client.config.admin_config import AdminSettings
    from hummingbot.core.data_type.common import TradeType
    from hummingbot.core.mm_liquidity import LiquidityObserver, own_quotes
    store, _, catalogue = history
    receipt, _, _ = start(history)
    owner = BotOwnership(store.engine, store.bot_id)
    assert owner.try_acquire()
    session = store.update_mm_session(owner_uuid=owner.owner_uuid, owner_generation=owner.generation, version=1,
                                      session_id=receipt['session_id'], generation=0,
                                      change=lambda session, now: session.ready(now=now, anchors={'life_spot': dict(life='.1', sources={})}))
    clock_start = time.monotonic()
    market = SimpleNamespace(in_flight_orders={
        'bid': order(identity='bid', price='.099', amount='10'),
        'ask': order(identity='ask', side=TradeType.SELL, price='.101', amount='10')})
    quotes = dict(own_quotes(market, 'LIFE-USDT', max_orders=20), valid=True, eligible=True, reason_code=None, connector='okx', pair='LIFE-USDT')
    observer = LiquidityObserver()

    def publish_live():
        # The integration job runs Python on the host and PostgreSQL in Docker.
        # Use one wall clock for fixture freshness; clock-skew rejection has its
        # own boundary tests. Publish after server setup and before each read,
        # just as a live owner keeps updating its observable state.
        now = float(store.read()['database_now'])
        frame = observer.observe(dict(session_id=session.id, generation=0, profile_id='sideways', started_at=session.started_at),
                                 {'spot': quotes}, now=now, monotonic_now=time.monotonic() - clock_start,
                                 owner_generation=owner.generation)
        status = json.loads(json.dumps(dict(mm_session=session.model_dump(mode='json'), mm_liquidity=frame), default=str))
        assert store.publish(owner_uuid=owner.owner_uuid, owner_generation=owner.generation, version=1, status=status, save_balances=False)

    publish_live()
    settings = AdminSettings(True, 'operator', 'offline-admin', basic_auth_enabled=True)
    app = web.Application(middlewares=[admin_middleware(settings)])
    AdminAPI(SimpleNamespace(store=store), settings, catalogue=catalogue).register(app)
    freshness = []
    from hummingbot.core.mm_liquidity import _liquidity_view

    def inspect_freshness(row, **kwargs):
        snapshot = (row.get('status') or {}).get('mm_liquidity') or {}
        current = row.get('mm_session') or {}
        freshness.append(dict(database_now=float(row['database_now']), host_now=time.time(),
                              heartbeat_age_s=float(row['heartbeat_age_s']) if row.get('heartbeat_age_s') is not None else None,
                              snapshot_age_s=float(row['database_now']) - snapshot.get('observed_at', 0),
                              owner_present=bool(row.get('owner_uuid')),
                              snapshot_session=snapshot.get('session_id'), current_session=current.get('id'),
                              snapshot_generation=snapshot.get('generation'), current_generation=current.get('generation')))
        return _liquidity_view(row, **kwargs)

    if aged_during_startup:
        start_server = TestServer.start_server

        async def delayed_start(server, *args, **kwargs):
            await start_server(server, *args, **kwargs)
            # Simulate six seconds of setup without sleeping or weakening the
            # actual freshness check. The API should still receive a new owner
            # publication before the test asks it to prove live quote visibility.
            with store.engine.begin() as connection:
                connection.execute(text("UPDATE bot_state SET heartbeat=clock_timestamp()-interval '6 seconds', "
                                        "status=jsonb_set(status,'{mm_liquidity,observed_at}', "
                                        "to_jsonb(EXTRACT(EPOCH FROM clock_timestamp())-6))"))

        monkeypatch.setattr(TestServer, 'start_server', delayed_start)

    try:
        with patch('hummingbot.core.mm_liquidity._liquidity_view', side_effect=inspect_freshness):
            async with TestClient(TestServer(app), headers={'Authorization': BasicAuth('operator', 'offline-admin').encode()}) as client:
                for _ in range(10):
                    publish_live()
                    response = await client.get(ADMIN_PREFIX + '/statistics/liquidity?market=spot')
                    body = await response.json()
                    if body['state'] != 'observed':
                        print('LIQUIDITY_FRESHNESS_FAILURE', json.dumps(freshness, default=str))
                    assert response.status == 200 and body['state'] == 'observed' and body['markets']['spot']['bid_notional'] == '0.990', (body, freshness)
                with store.engine.begin() as connection:
                    connection.execute(text("UPDATE bot_state SET heartbeat=clock_timestamp()-interval '10 seconds'"))
                response = await client.get(ADMIN_PREFIX + '/statistics/liquidity')
                body = await response.json()
                assert body['state'] == 'unavailable' and body['markets']['spot']['bid_notional'] is None, (body, freshness)
    finally:
        owner.release()


def test_quiet_publication_does_not_open_an_optional_event_savepoint(history):
    store, _, _ = history
    start(history)
    owner = BotOwnership(store.engine, store.bot_id)
    assert owner.try_acquire()
    status = dict(mm_session=store.read()['mm_session'], mm_markets=[dict(market='spot', ready=True)])
    assert store.publish(owner_uuid=owner.owner_uuid, owner_generation=owner.generation,
                         version=1, status=status, save_balances=False)
    statements = []

    def capture(connection, cursor, statement, *args):
        statements.append(statement)

    event.listen(store.engine, 'before_cursor_execute', capture)
    try:
        assert store.publish(owner_uuid=owner.owner_uuid, owner_generation=owner.generation,
                             version=1, status=dict(status), save_balances=False)
    finally:
        event.remove(store.engine, 'before_cursor_execute', capture)
        owner.release()
    assert not any(statement.startswith('SAVEPOINT') for statement in statements)


def test_guard_reason_is_recorded_after_controllers_have_stopped(history):
    store, _, _ = history
    receipt, _, _ = start(history)
    owner = BotOwnership(store.engine, store.bot_id)
    assert owner.try_acquire()
    try:
        status = dict(mm_session=store.read()['mm_session'], phase='halted',
                      availability=dict(reason_code='recovery_required'), mm_markets=[])
        for _ in range(3):
            assert store.publish(owner_uuid=owner.owner_uuid, owner_generation=owner.generation,
                                 version=1, status=dict(status), save_balances=False)
        events = session_events(store, receipt['session_id'], event_type='guard_changed')['items']
        assert len(events) == 1 and events[0]['payload']['market'] == 'all'
        assert events[0]['payload']['current']['runtime_reason'] == 'recovery_required'
    finally:
        owner.release()


def test_guard_group_is_one_insert_and_replay_keeps_event_identity(history):
    from hummingbot.model.mm_event import record_guards

    store, _, _ = history
    start(history)
    session = store.read()['mm_session']
    status = dict(mm_session=session, phase="running", mm_markets=[
        dict(market="spot", ready=True), dict(market="perpetual", ready=False)])
    writes = []

    def capture(connection, cursor, statement, *args):
        if statement.startswith("INSERT INTO mm_events"):
            writes.append(statement)

    with store.engine.begin() as connection:
        event.listen(connection, 'before_cursor_execute', capture)
        record_guards(connection, store.bot_id, session, {}, status, 1)
        assert len(writes) == 1
        record_guards(connection, store.bot_id, session, {}, status, 1)
        record_guards(connection, store.bot_id, session, status, dict(status), 1)
        assert len(writes) == 2
    events = session_events(store, session['id'], event_type='guard_changed')['items']
    assert [item["payload"]["market"] for item in events] == ["perpetual", "spot", "all"]
