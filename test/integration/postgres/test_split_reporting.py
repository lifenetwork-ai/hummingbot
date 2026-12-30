"""Publication can lose display samples, never ownership or accounting proofs."""
import time
from test.integration.postgres.test_ownership import owned as owned_fixture

import pytest
from sqlalchemy import text

from hummingbot.model.bot_state_store import BotStateStore

owned = owned_fixture


def publish(ctx, **changes):
    ctx.store.reporting_mode = 'split'
    fields = dict(owner_uuid=ctx.owner.owner_uuid, owner_generation=ctx.owner.generation,
                  version=ctx.owner.version, revision='test', save_balances=False,
                  status=dict(phase='running', running=True, engine=dict(strategy_running=True)))
    return ctx.store.publish(**{**fields, **changes})


def frame(ctx, sequence=1, **changes):
    return dict(owner_uuid=ctx.owner.owner_uuid, owner_generation=ctx.owner.generation, version=ctx.owner.version,
                revision='test', session=None, sequence=sequence, captured_at=time.time() - .05,
                lifecycle=dict(running=True, phase='running'),
                display=dict(mm_overview={'value': sequence}, running=False, phase='stopped',
                             mm_liquidity=dict(session_id='x', _coverage_history={'spot': [sequence]}))) | changes


def test_display_replacement_and_stale_owner(owned):
    assert publish(owned)
    store = owned.store
    assert store.publish_display(frame(owned, 2))
    assert not store.publish_display(frame(owned, 1))
    public = store.read(publication=True)['status']
    assert public['running'] and public['phase'] == 'running'
    assert public['mm_overview'] == {'value': 2}
    assert '_coverage_history' not in public['mm_liquidity']
    private = BotStateStore(owned.engine, store.bot_id)
    assert private.read()['status']['mm_liquidity']['_coverage_history'] == {'spot': [2]}
    assert private.read_liquidity_checkpoint()['_coverage_history'] == {'spot': [2]}
    with owned.engine.begin() as db:
        db.execute(text("UPDATE bot_display_snapshots SET captured_at=now()-interval '6 seconds'"))
    assert publish(owned)
    assert not store.read(publication=True)['status'].get('mm_overview')
    store.control(expected_version=1, desired_state='stopped')
    assert not store.publish_display(frame(owned, 3))


def test_outbox_handoff_restores_only_historical_observations(owned):
    from hummingbot.core.reporting import opening_cash_identity, reporting_view

    store = owned.owner.store
    store.reporting_mode = 'outbox'
    status = dict(phase='stopping', running=False, identity={'trading_environment': 'demo'})
    assert store.publish(owner_uuid=owned.owner.owner_uuid, owner_generation=owned.owner.generation,
                         version=1, revision='test', status=status, save_balances=False)
    observation = dict(items=[dict(amount='0.01', observed_at=42)], observed_at=42)
    binding = dict(environment='demo', account_id='old')
    balance = dict(currency='LIFE', connector='okx_perpetual', cash_balance='9', observed_at=42)
    report = dict(accounts=[dict(binding, identity_verified=True, balances=[balance]),
                            dict(account_id='different', environment='live', balances=[])],
                  positions={'okx_perpetual': observation}, active_connectors=['okx_perpetual'],
                  current_position_connectors=['okx_perpetual'], ready_controller_ids=['old'],
                  active_account_bindings={'okx_perpetual': binding})
    assert store.publish_display(frame(owned, lifecycle=dict(phase='stopping', running=False),
                                       display=dict(reporting=report)))
    owned.owner.release()
    with owned.engine.begin() as db:
        db.execute(text("UPDATE bot_display_snapshots SET captured_at=now()-interval '1 minute'"))
    cold = BotStateStore(owned.engine, store.bot_id)
    assert 'reporting' not in cold.read(publication=True)['status']
    assert not cold.read_reporting_history('live')
    history = cold.read_reporting_history('demo')
    assert not history.get('active_connectors') and not history.get('active_account_bindings')
    assert not history.get('current_position_connectors') and not history.get('ready_controller_ids')
    assert opening_cash_identity(history, now=43) is None
    view = reporting_view(dict(database_now=43, owner_uuid='next', heartbeat_age_s=0,
                               status=dict(running=True, reporting=history)))
    account, = view['accounts']
    assert account['environment'] == 'demo' and account['balances'][0]['stale']
    position, = view['positions']
    assert position['stale'] and position['items'] == [dict(amount='0.01', observed_at=42, stale=True)]
    with owned.engine.begin() as db:
        db.execute(text("UPDATE bot_display_snapshots SET owner_generation=owner_generation+1"))
    assert not cold.read_reporting_history('demo')


def test_missing_liquidity_during_restore_keeps_checkpoint_private_for_same_session(owned):
    from sqlalchemy import update

    from hummingbot.model.bot_state import BotState

    session = dict(id='session', generation=4)
    with owned.engine.begin() as db:
        db.execute(update(BotState).values(mm_session=session))
    original = dict(session_id='session', generation=4, markets={}, _coverage_history={'spot': [1]})
    assert publish(owned)
    assert owned.store.publish_display(frame(owned, session=session, display=dict(mm_liquidity=original)))
    for sequence in (2, 3):
        assert owned.store.publish_display(frame(owned, sequence, session=session,
                                                 display=dict(mm_liquidity=None, mm_overview={'value': sequence})))
        assert owned.store.read_liquidity_checkpoint() == original
        for public in (True, False):
            row = owned.store.read(publication=public)
            assert row['status']['mm_overview'] == {'value': sequence}
            assert row['status'].get('mm_liquidity') is None
    session['generation'] += 1
    with owned.engine.begin() as db:
        db.execute(update(BotState).values(mm_session=session))
    assert owned.store.publish_display(frame(owned, 4, session=session, display=dict(mm_liquidity=None)))
    assert owned.store.read_liquidity_checkpoint() is None


def test_missing_pulse_never_uses_legacy_heartbeat(owned):
    assert publish(owned)
    assert owned.store.read()['heartbeat_age_s'] < 5
    with owned.engine.begin() as db:
        db.execute(text("DELETE FROM bot_owner_pulses"))
    assert owned.store.read()['heartbeat'] is None
    assert owned.store.read(publication=True)['heartbeat_age_s'] is None


def test_split_publication_migration_rejects_partial_schema(owned):
    from hummingbot.model.db_migration.postgres.runner import PostgreSQLBootstrapError, bootstrap_postgres
    with owned.engine.begin() as db:
        db.execute(text('ALTER TABLE bot_display_snapshots DROP COLUMN sequence'))
    with pytest.raises(PostgreSQLBootstrapError, match='reporting'):
        bootstrap_postgres(owned.engine, auto_migrate=False)


def test_fenced_pulse_reads_and_rollback(owned):
    from hummingbot.model.admin_outflow import _state as outflow_state
    from hummingbot.model.admin_reconciliation import _state as reconciliation_state
    from hummingbot.model.recovery_store import RecoveryStore

    store = owned.store
    for mode in ('shadow', 'display', 'split', 'outbox', 'drain', 'legacy'):
        store.reporting_mode = mode
        assert store.publish(owner_uuid=owned.owner.owner_uuid, owner_generation=owned.owner.generation,
                             version=1, revision='test', save_balances=False,
                             status={'running': True, 'phase': 'running', 'balances': {'legacy': {}}})
        if mode in ('shadow', 'display', 'split', 'outbox'):
            assert store.publish_display(frame(owned, time.monotonic_ns()))
        with owned.engine.begin() as db:
            assert outflow_state(db, store.bot_id, lock=True)['heartbeat']
            assert reconciliation_state(db, store.bot_id)['heartbeat']
            assert RecoveryStore(store)._state(db, lock=True)['heartbeat']
        public = store.read(publication=True)
        assert public['heartbeat_age_s'] < 5
        if mode in ('legacy', 'drain', 'shadow'):
            assert 'legacy' in public['status']['balances']
            assert 'mm_overview' not in public['status']
        else:
            assert 'mm_overview' in public['status']
    assert not store.read()['status'].get('_reporting_mode')


def test_busy_display_does_not_prevent_pulse_or_stop(owned):
    assert publish(owned)
    assert owned.store.publish_display(frame(owned))
    with owned.engine.begin() as db:
        db.execute(text("SELECT FROM bot_display_snapshots FOR UPDATE"))
        assert not owned.store.publish_display(frame(owned, 2))
        assert publish(owned)
        assert owned.store.control(expected_version=1, desired_state='stopped') == 2
    assert not owned.store.read(publication=True)['status'].get('mm_overview')


def test_pulse_lock_or_expired_capture_cannot_acknowledge_progress(owned):
    assert publish(owned)
    previous = owned.store.read()['heartbeat']
    with owned.engine.begin() as db:
        db.execute(text("SELECT FROM bot_owner_pulses FOR UPDATE"))
        assert not publish(owned)
    assert not publish(owned, observed_at=time.time() - 10)
    assert owned.store.read()['heartbeat'] == previous


def test_fast_producer_clock_preserves_sample_age_and_rejects_invalid_times(owned, monkeypatch):
    producer_now = time.time() + 2
    monkeypatch.setattr(time, 'time', lambda: producer_now)
    sample = time.time() - 1
    assert publish(owned, observed_at=sample)
    assert owned.store.publish_display(frame(owned, captured_at=sample))
    row = owned.store.read(publication=True)
    assert 1 <= row['heartbeat_age_s'] < 5
    assert row['status']['mm_overview'] == {'value': 1}
    with owned.engine.connect() as db:
        age = db.scalar(text("SELECT EXTRACT(EPOCH FROM clock_timestamp()-captured_at) FROM bot_display_snapshots"))
        assert 1 <= age < 5
    # A delayed replay cannot advance the heartbeat even if the producer clock stalls.
    for invalid in (time.time() + 5, time.time() - 6, sample - 1, sample):
        assert not publish(owned, observed_at=invalid)
    for invalid in (time.time() + 5, time.time() - 6):
        assert not owned.store.publish_display(frame(owned, 2, captured_at=invalid))
    producer_now += 20
    assert not publish(owned, observed_at=producer_now)
    assert not owned.store.publish_display(frame(owned, 2, captured_at=producer_now))
    assert owned.store.read()['heartbeat'] == row['heartbeat']
    assert owned.store.read(publication=True)['status']['mm_overview'] == {'value': 1}


def test_guard_a_b_a_survives_display_coalescing_and_stable_status_does_not_touch_authority(owned):
    from sqlalchemy import update

    from hummingbot.model.bot_state import BotState

    session = dict(id='spot', generation=1, status='running', profile_id='sideways')
    with owned.engine.begin() as db:
        db.execute(update(BotState).values(mm_session=session))
    for ready in (True, False, True):
        status = dict(phase='running', running=True, mm_session=session,
                      mm_markets=[dict(market='spot', ready=ready)])
        assert publish(owned, status=dict(status))
    with owned.engine.connect() as db:
        assert db.execute(text("""SELECT payload->'current'->>'ready' FROM mm_events
            WHERE event_type='guard_changed' AND payload->>'market'='spot' ORDER BY id""")).scalars().all() == [
            'true', 'false', 'true']
        xid = db.scalar(text('SELECT xmin::text FROM bot_state'))
    for step in range(3):
        assert publish(owned, status=dict(status, engine=dict(uptime=step, connectors={'okx': {'orders_count': step}})))
        with owned.engine.connect() as db:
            updated = db.scalar(text('SELECT xmin::text FROM bot_state'))
        if step:
            assert updated == xid
        xid = updated
        assert owned.store.read(publication=True)['status']['engine']['uptime'] == step


def test_shadow_parity_and_generation_change(owned):
    from sqlalchemy import update

    from hummingbot.model.bot_state import BotState

    session = dict(id='series', generation=2, step_index=0, status='running')
    with owned.engine.begin() as db:
        db.execute(update(BotState).values(mm_session=session))
    candidate = frame(owned)
    candidate['session'] = session
    candidate['display']['mm_liquidity'].update(session_id='series', generation=2)
    status = {**candidate['display'], 'running': True, 'phase': 'running', 'mm_session': session}
    options = dict(owner_uuid=owned.owner.owner_uuid, owner_generation=owned.owner.generation, version=1,
                   revision='test', save_balances=False)
    owned.store.reporting_mode = 'shadow'
    assert owned.store.publish(**options, status=dict(status))
    assert owned.store.publish_display(candidate)
    expected = owned.store.read(publication=True)['status']
    assert publish(owned, status=dict(status))
    assert owned.store.read(publication=True)['status'] == expected
    with owned.engine.begin() as db:
        original = db.scalar(text('SELECT xmin::text FROM bot_state'))
        assert owned.store.publish_display(dict(candidate, sequence=2))
        assert db.scalar(text('SELECT xmin::text FROM bot_state')) == original
        db.execute(update(BotState).values(mm_session=dict(session, step_index=1)))
    assert not owned.store.publish_display(dict(candidate, sequence=3))
    assert not owned.store.read(publication=True)['status'].get('mm_liquidity')
    with owned.engine.begin() as db:
        db.execute(update(BotState).values(mm_session=dict(session, generation=3)))
    assert not owned.store.publish_display(dict(candidate, sequence=4))
    assert owned.store.read_liquidity_checkpoint() is None


@pytest.mark.parametrize('stage', ['encode', 'backlog', 'table'])
def test_slow_reporting_leaves_create_fill_and_stop_available(owned, monkeypatch, stage):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from test.integration.postgres.test_ownership import intent
    from test.integration.postgres.test_recorder import fill
    from test.integration.postgres.test_reporting_outbox import fields

    from hummingbot.core.event.events import BuyOrderCreatedEvent, MarketEvent
    from hummingbot.model import bot_state_store, reporting_outbox

    order = intent(owned)
    assert publish(owned)
    started, resume = threading.Event(), threading.Event()
    if stage == 'backlog':
        for i in range(reporting_outbox.BATCH_SIZE + 1):
            assert reporting_outbox.accept(owned.store, **fields(owned, time.time() - 1, str(i)))
    module, name = ((reporting_outbox, '_deliver') if stage == 'backlog' else (bot_state_store, '_serialize_checkpoint'))
    original = getattr(module, name)

    def blocked(*args, **kwargs):
        started.set()
        assert resume.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(module, name, blocked)
    with ThreadPoolExecutor(1) as pool, owned.engine.begin() as db:
        if stage == 'table':
            db.execute(text('LOCK bot_display_snapshots IN ACCESS EXCLUSIVE MODE'))
        job = (pool.submit(reporting_outbox.drain, owned.store) if stage == 'backlog'
               else pool.submit(owned.store.publish_display, frame(owned)))
        try:
            assert started.wait(4)
            if stage == 'table':
                resume.set()
                assert not job.result(timeout=3)
            ack = BuyOrderCreatedEvent(timestamp=1700000001, creation_timestamp=order.creation_timestamp,
                                       type=order.order_type, trading_pair=order.trading_pair, amount=order.amount,
                                       price=order.price, order_id=order.client_order_id, exchange_order_id='venue-ack')
            owned.recorder._did_create_order(MarketEvent.BuyOrderCreated.value, owned.market, ack)
            owned.recorder._did_fill_order(MarketEvent.OrderFilled.value, owned.market,
                                           fill(timestamp=1700000002, exchange_order_id='venue-ack', price=order.price))
            assert db.scalar(text('SELECT count(*) FROM trade_fills')) == 1
            assert not db.scalar(text('SELECT creation_pending FROM orders'))
            assert owned.manager.persistence_healthy
            assert owned.store.control(expected_version=1, desired_state='stopped') == 2
        finally:
            resume.set()
            job.result(timeout=8)


def test_opening_is_not_replaced_by_post_fill_sample_after_rollback(owned):
    from test.integration.postgres.test_reporting_outbox import fields
    from test.integration.postgres.test_spot_outflow import setup

    from sqlalchemy import update

    from hummingbot.model import reporting_outbox
    from hummingbot.model.admin_store import AdminStore
    from hummingbot.model.bot_state import BotState

    current, _ = setup(owned)
    session = current.model_dump(mode='json', exclude={'catalogue'})
    store = owned.store
    store.reporting_mode = 'outbox'
    opening = fields(owned, time.time() - 2, '100')
    opening['status'].update(running=True, mm_session=session)
    assert store.publish(**opening)
    post_fill = fields(owned, time.time() - 1, '83')
    post_fill['status'].update(running=True, mm_session=session)
    assert store.publish(**post_fill, save_balances=False)
    sample = frame(owned)
    sample.update(revision=None, session=session, lifecycle=dict(running=True, phase=None),
                  display=dict(reporting=post_fill['status']['reporting']))
    assert store.publish_display(sample)
    result = AdminStore(store).balance_changes(period='session', reporting_timezone='UTC', start_day=None, end_day=None)
    assert result['rows'][0]['opening_cash'] == '100'
    assert result['rows'][0]['delta_cash'] == '-17'
    store.reporting_mode = 'drain'
    assert store.publish(**post_fill, save_balances=False)
    assert store.control(expected_version=1, desired_state='stopped') == 2
    assert not store.publish_display(dict(sample, sequence=2))
    with owned.engine.begin() as db:
        db.execute(update(BotState).values(owner_generation=2, owner_uuid='replacement'))
    assert reporting_outbox.drain(store)['delivered'] == 1
    with owned.engine.connect() as db:
        assert db.scalar(text('SELECT cash_balance FROM daily_balance_snapshots')) == 100
        assert db.scalar(text('SELECT desired_state FROM bot_state')) == 'stopped'


def test_control_transition_drops_earlier_running_display_and_late_worker(owned):
    assert publish(owned)
    first = frame(owned)
    assert owned.store.publish_display(first)
    assert publish(owned, status=dict(running=False, phase='halted'))
    assert not owned.store.read(publication=True)['status'].get('mm_overview')
    assert not owned.store.publish_display(dict(first, sequence=2))
