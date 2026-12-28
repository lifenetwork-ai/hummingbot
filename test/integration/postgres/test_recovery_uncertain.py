"""Expired unknown sends need an explicit, account-bound recovery review."""
import asyncio
from datetime import timedelta
from random import Random
from test.hummingbot.client.config.test_mm_profiles import CATALOGUE
from test.integration.postgres.test_performance import queries
from test.integration.postgres.test_recovery_store import ADMIN, recovering as _recovering
from test.integration.postgres.test_recovery_terminal_metadata import seed_terminal_work

import pytest
from sqlalchemy import null, select, text, update

from hummingbot.client.config.mm_profiles import MMProfilesConfig
from hummingbot.core.admin_identity import AccessDenied, Principal
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.mm_session import MMSession, MMSessionRequest
from hummingbot.core.recovery import RecoveryBlocked, fingerprint
from hummingbot.model import recovery_uncertain
from hummingbot.model.admin_access import AdminAuditEvent
from hummingbot.model.bot_state import BotState
from hummingbot.model.bot_state_store import ControlConflict
from hummingbot.model.market_state import MarketState
from hummingbot.model.mm_event import MMEvent, record_transition
from hummingbot.model.order import Order
from hummingbot.model.order_status import OrderStatus
from hummingbot.model.runtime_journal import RuntimeCheckpoint, RuntimeJournal, SubmissionAttempt, digest

recovering = _recovering


def test_scoped_recovery_overview_keeps_each_admins_review(recovering, monkeypatch):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, owner = recovering
    identity = seed_uncertain(store, sell_last=True, lost_receipt=True)
    other_admin = Principal('basic:other', 'basic', 'admin')
    reviews = {}
    for actor in (ADMIN, other_admin):
        store.request('recovery_check', actor.id, dict(expected_version=0, uncertain_order_id=identity), actor, 'review')
        claimed = store.claim(owner)
        snapshot = store.operation_snapshot(claimed['payload'])
        review = dict(stage='review_required', can_recover=True, confirmation_token='a' * 32,
                      expires_at=(snapshot['state']['database_now'] + timedelta(seconds=120)).isoformat(),
                      _private={**claimed['result']['_private'], 'fingerprint': fingerprint(snapshot)})
        with store.engine.begin() as db:
            store._finish(db, store._state(db, lock=True), claimed, review, actor)
        reviews[actor] = claimed['id']

    assert store.latest(uncertain_ids=(identity,))['id'] == reviews[other_admin]
    for actor, review_id in reviews.items():
        assert store.latest(uncertain_ids=(identity,), actor=actor)['id'] == review_id
    assert store.latest(uncertain_ids=(identity,), actor=Principal('basic:third', 'basic', 'admin')) is None

    payload = dict(expected_version=0, uncertain_order_id=identity, check_id=reviews[ADMIN],
                   confirmation_token='a' * 32, confirm_order_changes=True)
    receipt = store.request('recovery_reset', 'confirm-first', payload, ADMIN, 'confirm')
    with pytest.raises(ControlConflict, match='recovery_actor_changed'):
        store.request('recovery_reset', 'confirm-first', payload, other_admin, 'cross-admin-replay')
    assert store.request('recovery_reset', 'confirm-first', payload, ADMIN, 'retry')['id'] == receipt['id']


def seed_uncertain(store, *, existing_binding=False, api_key='offline', count=1, sell_last=False, lost_receipt=False,
                   pending_fills=False, all_sells=False):
    if pending_fills:
        from test.integration.postgres.test_recovery_pending_fills import seed_pending
        identity, *filled = seed_pending(store, existing_binding=existing_binding, api_key=api_key)
        assert count == 1
        identities = [identity]
        with store.engine.begin() as db:
            db.execute(update(SubmissionAttempt).where(SubmissionAttempt.order_id == filled[0]).values(
                receipt=dict(exchange_order_id='5003', state='FILLED', fill_ids=['5003'])))
            db.execute(RuntimeJournal.__table__.insert().values(event_key='applied-order:o00000',
                       kind='applied_order', order_id='o00000', applied=True, payload={}))
    else:
        identities = seed_terminal_work(store, count=count, existing_binding=existing_binding, api_key=api_key)
    catalogue = asyncio.run(MMProfilesConfig.load(CATALOGUE))
    session = MMSession.create(catalogue, MMSessionRequest(market_mode='spot', profile_id='follow_market',
                                                           duration_seconds=600), rng=Random(1), session_id='old-session')
    session.status = 'stopped'
    with store.engine.begin() as db:
        state = dict(db.scalar(select(BotState.recovery_state)))
        for key in ('halt', 'reason', 'halt_diagnostic'):
            state.pop(key, None)
        state['automatic_recovery'] = dict(phase='settled_stopped', order_id=identities[0], quarantined_orders=count)
        db.execute(update(BotState).values(recovery_state=state, mm_session=session.model_dump(mode='json')))
        tracker = db.scalar(select(MarketState.saved_state))
        for identity in identities:
            created = db.scalar(select(Order.creation_timestamp).where(Order.id == identity))
            sell = all_sells or sell_last and identity == identities[-1]
            side, status = ('SELL', 'PendingSell') if sell else ('BUY', 'PendingBuy')
            context = db.scalar(select(SubmissionAttempt.context).where(SubmissionAttempt.order_id == identity))
            context['executor']['side'] = 2 if sell else 1
            context['order']['trade_type'] = side
            db.execute(update(Order).where(Order.id == identity).values(
                last_status=status, creation_pending=True, exchange_order_id=None, position_applied=False))
            db.execute(OrderStatus.__table__.insert().values(order_id=identity, timestamp=created, status=status))
            db.execute(update(SubmissionAttempt).where(SubmissionAttempt.order_id == identity).values(
                state='uncertain', context=context, deadline_ms=created + 5000,
                receipt=null() if lost_receipt and (all_sells or identity == identities[-1]) else dict(code='50013', http_status=429),
                payload_hash=digest(dict(clOrdId=identity, instId='BTC-USDT', tdMode='cash', ordType='post_only',
                                         side=side.lower(), sz='1', px='100'))))
            tracker[identity].update(trade_type=side, last_state=str(OrderState.PENDING_CANCEL.value), exchange_order_id=None)
        db.execute(update(MarketState).values(saved_state=tracker))
    if pending_fills:
        return identities[0], filled
    return identities[0] if count == 1 else identities


def seed_failed_replacement(store, identity, *, fault=None):
    with store.engine.begin() as db:
        row = db.execute(select(BotState.mm_session, BotState.recovery_state, BotState.control_version)).one()
        created = db.scalar(select(Order.creation_timestamp).where(Order.id == identity)) / 1000
        original = {**row.mm_session, 'started_at': created - 2, 'step_expires_at': created + 25}
        running = {**original, 'status': 'running'}
        record_transition(db, store.bot_id, None, original, 0, source='admin_api')
        record_transition(db, store.bot_id, {**running, 'status': 'preparing'}, running, 0)
        stopped = {**original, 'status': 'stopped', 'generation': 1}
        if fault != 'missing_stop':
            record_transition(db, store.bot_id, running, stopped, row.control_version)
        replacement = {**original, 'id': 'failed-replacement', 'status': 'preparing',
                       'started_at': None, 'step_expires_at': None, 'anchors': {}}
        previous = stopped if fault != 'different_predecessor' else {**stopped, 'id': 'another-session'}
        record_transition(db, store.bot_id, previous, replacement, row.control_version, source='admin_api')
        if fault == 'replacement_activated':
            record_transition(db, store.bot_id, replacement, {**replacement, 'status': 'running', 'started_at': created + 30},
                              row.control_version)
        current = {**replacement, 'status': 'stopped', 'generation': 1}
        record_transition(db, store.bot_id, replacement, current, row.control_version)
        incident = {**row.recovery_state, 'halt': True, 'halt_kind': 'manual', 'shutdown_incomplete': True,
                    'runtime_active': True, 'reason': 'Strategy initialization/reconciliation failed; inspect sanitized logs.',
                    'halt_diagnostic': {'reason_code': 'strategy_reconciliation_failed'},
                    'automatic_recovery': dict(phase='bootstrapping_recovery', reason_code='owner_handover',
                                               cold_recovery_supported=True, order_id=None)}
        receipt = dict(http_status=200, code='1', order=dict(clOrdId=identity, ordId='', sCode='51138'))
        if fault == 'ambiguous_receipt':
            receipt['order']['sCode'] = '50013'
        db.execute(update(SubmissionAttempt).where(SubmissionAttempt.order_id == identity).values(receipt=receipt))
        db.execute(update(BotState).values(mm_session=current, recovery_state=incident))


@pytest.mark.parametrize('desired_state', [None, 'running'])
def test_legacy_config_cannot_replace_session_with_unreviewed_sell(recovering, monkeypatch, desired_state):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, _ = recovering
    identity = seed_uncertain(store, sell_last=True, lost_receipt=True)
    before = store.state.read()
    assert not before['recovery_state'].get('halt')
    with pytest.raises(ControlConflict) as blocked:
        store.state.control(expected_version=before['control_version'], config_file_path='other.yml',
                            config_type='v2-script', desired_state=desired_state)
    assert blocked.value.code == 'recovery_required'
    assert store.state.read()['mm_session'] == before['mm_session']
    assert store.operation_snapshot({'uncertain_order_id': identity})['uncertain_order']['side'] == 'SELL'


@pytest.mark.parametrize('sell, phase, cold_supported, can_start', [
    (True, 'bootstrapping_recovery', True, False), (False, 'settled_stopped', False, False),
    (False, 'idle', True, False), (False, 'settled_stopped', True, True), (False, 'bootstrapping_recovery', True, True),
])
def test_mm_start_preserves_review_or_initializes_supported_buy_recovery(recovering, sell, phase, cold_supported, can_start):
    store, _ = recovering
    identity = seed_uncertain(store, sell_last=sell)
    with store.engine.begin() as db:
        recovery = db.scalar(select(BotState.recovery_state))
        recovery['automatic_recovery'] = dict(phase=phase, cold_recovery_supported=cold_supported)
        db.execute(update(BotState).values(recovery_state=recovery))
    before = store.state.read()
    session = MMSession.model_validate(before['mm_session'])
    fields = dict(action='start', expected_version=before['control_version'], catalogue=session.catalogue, request=session.request)
    if not can_start:
        with pytest.raises(ControlConflict) as rejected:
            store.state.request_mm_session(**fields)
        assert rejected.value.code == 'recovery_required'
        assert store.state.read()['mm_session'] == before['mm_session']
    else:
        receipt = store.state.request_mm_session(**fields)
        assert receipt['session_id'] != session.id
        assert store.state.read()['recovery_state']['automatic_recovery'] == recovery['automatic_recovery']
    with store.engine.connect() as db:
        assert db.scalar(select(Order.creation_pending).where(Order.id == identity))


@pytest.mark.parametrize('history', ['closed_scope', 'legacy_events', 'legacy_missing_stop', 'unlinked', 'outside_window',
                                     'legacy_session_without_events', 'expired'])
@pytest.mark.parametrize('successor_expires', [False, True], ids=['operator-stop', 'natural-expiry'])
def test_cold_buy_review_follows_only_the_original_closed_session(recovering, monkeypatch, history, successor_expires):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, owner = recovering
    identity = seed_uncertain(store)
    payload = {'uncertain_order_id': identity}
    with store.engine.begin() as db:
        original = db.scalar(select(BotState.mm_session))
        send_time = db.scalar(select(Order.creation_timestamp).where(Order.id == identity)) / 1000
        running = {**original, 'status': 'running', 'started_at': send_time - 1,
                   'step_expires_at': send_time + (2 if history == 'outside_window' else 60)}
        closed = {**running, 'status': 'stopped', 'generation': 1}
        if history == 'expired':
            closed.update(status='expired', expires_at=running['step_expires_at'])
        if history == 'legacy_session_without_events':
            closed = original  # The legacy row itself is the only evidence of the terminal generation.
        else:
            record_transition(db, store.bot_id, None, original, 0)
            record_transition(db, store.bot_id, {**running, 'status': 'preparing'}, running, 0)
            record_transition(db, store.bot_id, running, closed, 0)
        recovery = db.scalar(select(BotState.recovery_state))
        recovery['automatic_recovery']['cold_recovery_supported'] = True
        db.execute(update(BotState).values(recovery_state=recovery, mm_session=closed))

    catalogue = MMProfilesConfig.model_validate(original['catalogue'])
    request = MMSessionRequest(market_mode='spot', profile_id='sideways', duration_seconds=600)
    for version in (0, 2):
        started = store.state.request_mm_session(action='start', expected_version=version, catalogue=catalogue, request=request)
        scope = dict(owner_uuid=owner.owner_uuid, owner_generation=owner.generation, session_id=started['session_id'])
        expires = successor_expires and version == 2
        store.state.update_mm_session(**scope, version=version + 1, generation=0, change=lambda s, now: s.ready(
            now=now - request.duration_seconds if expires else now, anchors={'life_spot': {'life': '0.1', 'sources': {}}}))
        with pytest.raises(RecoveryBlocked, match='recovery_uncertain_order_scope'):
            store.operation_snapshot(payload)
        if expires:
            store.state.update_mm_session(**scope, version=version + 1, generation=0,
                                          change=lambda s, now: s.advance(now=now, rng=Random(0)))
            row = store.state.read()
            assert (row['mm_session']['status'], row['desired_state'], row['control_version']) == ('expired', 'stopped', version + 1)
        else:
            stopped = store.state.request_mm_session(action='stop', expected_version=version + 1, current_session_id=scope['session_id'])
            store.state.update_mm_session(**scope, version=version + 2, generation=stopped['generation'],
                                          change=lambda s, _: setattr(s, 'status', 'stopped'))
    with store.engine.begin() as db:
        if history in ('legacy_events', 'legacy_missing_stop'):
            db.execute(text("UPDATE mm_events SET payload = payload - 'previous_closed_session' WHERE event_type='session_created'"))
        if history == 'legacy_missing_stop':
            db.execute(MMEvent.__table__.delete().where(MMEvent.session_id == original['id'], MMEvent.event_type == 'session_stopped'))
        if history == 'unlinked':
            db.execute(update(MMEvent).where(MMEvent.session_id == scope['session_id'], MMEvent.event_type == 'session_created')
                       .values(payload=MMEvent.payload.concat({'previous_session_id': 'another-session'})))
    if history in ('legacy_missing_stop', 'unlinked', 'outside_window'):
        with pytest.raises(RecoveryBlocked, match='recovery_uncertain_order_scope'):
            store.operation_snapshot(payload)
    else:
        assert store.operation_snapshot(payload)['uncertain_order']['id'] == identity
    if history == 'closed_scope':
        from hummingbot.model import recovery_uncertain

        monkeypatch.setattr(recovery_uncertain, 'ORDER_HISTORY_AGE_MS', 0)
        monkeypatch.setattr(recovery_uncertain, '_buy_session_successor', lambda *args: pytest.fail('Expired history was scanned'))
        with pytest.raises(RecoveryBlocked, match='recovery_history_window_exceeded'):
            store.operation_snapshot(payload)


def expire_uncertain_session(store, identity, remaining):
    """Seed the same activation and expiration history an owner would write, atomically."""
    with store.engine.begin() as db:
        row = db.execute(select(BotState.mm_session, BotState.control_version)).one()
        session = MMSession.model_validate({**row.mm_session, 'status': 'preparing'})
        created = db.scalar(select(Order.creation_timestamp).where(Order.id == identity)) / 1000
        expiry = created + remaining
        configs = session.catalogue.controller_configs(session.profile_id, 'spot', None, references=session.request.references)
        anchors = {cfg.id: {'life': '0.1', 'sources': {ref.pair: '100' for ref in cfg.references}} for cfg in configs}
        preparing = session.model_dump(mode='json')
        session.ready(now=expiry - session.request.duration_seconds, anchors=anchors)
        running = session.model_dump(mode='json')
        session.advance(now=expiry, rng=Random(1))
        expired = session.model_dump(mode='json')
        assert expired['status'] == 'expired'
        record_transition(db, store.state.bot_id, preparing, running, row.control_version)
        record_transition(db, store.state.bot_id, running, expired, row.control_version)
        db.execute(update(BotState).values(mm_session=expired, desired_state='stopped'))


@pytest.mark.parametrize('fault', [None, 'resolved', 'unexpired', 'foreign_session', 'halt_pending'])
@pytest.mark.parametrize('sell', [False, True], ids=['buy', 'sell'])
def test_startup_stop_requires_the_same_expired_pending_spot_order_under_the_owner_fence(recovering, monkeypatch, fault, sell):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, owner = recovering
    identity = seed_uncertain(store, sell_last=sell, lost_receipt=True)
    row = store.state.read()
    session = MMSession.create(MMSession.model_validate(row['mm_session']).catalogue, MMSessionRequest(
        market_mode='spot', selection='random', duration_seconds=600, step_duration_seconds=15),
        rng=Random(1), session_id=row['mm_session']['id'])
    recovery = {**row['recovery_state'], 'automatic_recovery': dict(
        phase='bootstrapping_recovery', reason_code='order_not_found_inconclusive',
        operator_required=True, cold_recovery_supported=True, order_id=identity)}
    with store.engine.begin() as db:
        preparing = session.model_dump(mode='json')
        created = db.scalar(select(Order.creation_timestamp).where(Order.id == identity)) / 1000
        configs = session.catalogue.controller_configs(session.profile_id, 'spot', None, references=session.request.references)
        anchors = {cfg.id: {'life': '0.1', 'sources': {ref.pair: '100' for ref in cfg.references}} for cfg in configs}
        session.ready(now=created - 2, anchors=anchors)
        running = session.model_dump(mode='json')
        assert session.advance(now=created + 14, rng=Random(2))
        record_transition(db, store.bot_id, preparing, running, row['control_version'])
        record_transition(db, store.bot_id, running, session.model_dump(mode='json'), row['control_version'])
        db.execute(update(BotState).values(
            mm_session=session.model_dump(mode='json'), recovery_state=recovery,
            desired_state='running'))
        if fault == 'resolved':
            db.execute(update(Order).where(Order.id == identity).values(creation_pending=False, exchange_order_id='123'))
        elif fault == 'unexpired':
            db.execute(update(SubmissionAttempt).where(SubmissionAttempt.order_id == identity).values(deadline_ms=2**48))
        elif fault == 'foreign_session':
            context = db.scalar(select(SubmissionAttempt.context).where(SubmissionAttempt.order_id == identity))
            db.execute(update(SubmissionAttempt).where(SubmissionAttempt.order_id == identity).values(
                context={**context, 'session': ['foreign-session', 0]}))

    def stop(current, now):
        current.status = 'stopping'
        current.generation += 1

    fields = dict(owner_uuid=owner.owner_uuid, owner_generation=owner.generation, version=row['control_version'],
                  session_id=session.id, generation=session.generation, change=stop, review_order_id=identity,
                  advisory_lock=owner._advisory_lock_exists(), halt_pending=lambda: fault == 'halt_pending')
    if fault:
        with pytest.raises(ControlConflict):
            store.state.update_mm_session(**fields)
        current = store.state.read()
        assert current['desired_state'] == 'running' and current['mm_session']['status'] == 'preparing'
    else:
        stopped = store.state.update_mm_session(**fields)
        assert (stopped.id, stopped.generation, stopped.status) == (session.id, session.generation + 1, 'stopping')
        current = store.state.read()
        assert current['desired_state'] == 'stopped' and current['recovery_state'] == recovery
        store.state.update_mm_session(**{**fields, 'generation': stopped.generation, 'review_order_id': None,
                                         'change': lambda current, now: setattr(current, 'status', 'stopped')})
        candidate = store.operation_snapshot({'uncertain_order_id': identity})['uncertain_order']
        assert (candidate['id'], candidate['side']) == (identity, 'SELL' if sell else 'BUY')
        with store.engine.connect() as db:
            assert db.scalar(select(Order.creation_pending).where(Order.id == identity))
            assert db.scalar(select(SubmissionAttempt.state).where(SubmissionAttempt.order_id == identity)) == 'uncertain'


@pytest.mark.parametrize('window', ['valid', 'deadline_after_expiry', 'missing_activation', 'terminal_generation',
                                    'foreign_session', 'future_expiry'])
def test_current_expired_session_reviews_only_a_proven_original_sell(recovering, monkeypatch, window):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, _ = recovering
    identity = seed_uncertain(store, sell_last=True)
    row = store.state.read()
    session = MMSession.model_validate(row['mm_session'])
    # The stored transport deadline is five seconds after creation.
    expire_uncertain_session(store, identity, remaining=2 if window == 'deadline_after_expiry' else 10)
    expired = store.state.read()
    assert expired['desired_state'] == 'stopped' and expired['mm_session']['status'] == 'expired'
    with pytest.raises(ControlConflict, match='original session'):
        store.state.request_mm_session(action='start', expected_version=row['control_version'],
                                       catalogue=session.catalogue, request=session.request)
    with store.engine.begin() as db:
        if window == 'missing_activation':
            db.execute(MMEvent.__table__.delete().where(MMEvent.event_type == 'step_started'))
        elif window in ('terminal_generation', 'foreign_session', 'future_expiry'):
            fields = {'terminal_generation': {'generation': session.generation}, 'foreign_session': {'id': 'other-session'},
                      'future_expiry': {'expires_at': expired['mm_session']['expires_at'] + 86400}}
            db.execute(update(BotState).values(mm_session={**expired['mm_session'], **fields[window]}))
    if window == 'valid':
        candidate = store.operation_snapshot({'uncertain_order_id': identity})['uncertain_order']
        assert (candidate['id'], candidate['side']) == (identity, 'SELL')
    else:
        with pytest.raises(RecoveryBlocked, match='recovery_uncertain_order_scope'):
            store.operation_snapshot({'uncertain_order_id': identity})


@pytest.mark.parametrize('fault', [None, 'missing_stop', 'different_predecessor', 'replacement_activated', 'ambiguous_receipt'])
def test_failed_replacement_only_reviews_the_previous_stopped_sessions_rejected_sell(recovering, monkeypatch, fault):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, _ = recovering
    identity = seed_uncertain(store, sell_last=True)
    seed_failed_replacement(store, identity, fault=fault)
    # This store-only test has no service observer to publish HALT.
    with store.engine.begin() as db:
        db.execute(update(BotState).values(status={'phase': 'halted', 'running': False}))
    payload = {'uncertain_order_id': identity}
    if fault:
        with pytest.raises(RecoveryBlocked, match='recovery_uncertain_order_scope'):
            store.operation_snapshot(payload)
    else:
        snapshot = store.operation_snapshot(payload)
        assert snapshot['uncertain_order']['id'] == identity
        assert snapshot['state']['mm_session']['id'] == 'failed-replacement'
        assert snapshot['state']['recovery_state']['halt']


@pytest.mark.parametrize('phase', ['read', 'write', 'conflict', 'mismatched_timeline'])
def test_bounded_uncertain_batch_preserves_each_order(recovering, monkeypatch, phase):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, _ = recovering
    ids = seed_uncertain(store, count=8, sell_last=True)
    payload = {'uncertain_order_ids': ids}
    snapshot = store.operation_snapshot(payload)
    candidates = snapshot['uncertain_orders']
    assert [item['id'] for item in candidates] == ids
    if phase == 'mismatched_timeline':
        with store.engine.begin() as db:
            db.execute(update(OrderStatus).where(OrderStatus.order_id == ids[1]).values(order_id=ids[0]))
        with pytest.raises(RecoveryBlocked, match='recovery_uncertain_order_scope'):
            store.operation_snapshot(payload)
        return
    if phase == 'read':
        with store.engine.connect() as db, queries(db) as statements:
            checkpoint = snapshot['checkpoint']
            assert recovery_uncertain.candidates(
                db, snapshot['state'], snapshot['bindings'], checkpoint['payload'], checkpoint['anchor'], ids) == candidates
        assert len(statements) <= 6
        return

    changes = [recovery_uncertain.change_for(item) for item in candidates]
    row = dict(payload=payload, id='batch', result={'_private': {'request_id': 'batch'}})
    check = dict(result={'proposed_uncertain_orders': changes})
    verification = dict(segmented=True, uncertain_order_changes=changes)
    monkeypatch.setattr(store, '_finish', lambda *args, **kwargs: None)

    def reset():
        with store.engine.begin() as db:
            store._lock_checkpoint_proof(db, snapshot)
            state = store._state(db, lock=True)
            if phase == 'conflict':
                db.execute(update(SubmissionAttempt).where(SubmissionAttempt.order_id == ids[-1]).values(state='terminal'))
            with queries(db) as statements:
                store._finish_uncertain_reset(db, state, row, snapshot, verification, check, ADMIN)
            assert len(statements) <= 6
            assert sum(sql.startswith('UPDATE market_states ') for sql in statements) == 1
            assert db.scalar(select(MarketState.saved_state)) == {}
            assert sorted(db.scalars(select(AdminAuditEvent.target_id).where(AdminAuditEvent.operation_id == 'batch'))) == ids
            failures = select(OrderStatus.order_id).where(OrderStatus.status == 'OrderFailure', OrderStatus.order_id.in_(ids))
            assert sorted(db.scalars(failures)) == ids

    if phase == 'conflict':
        with pytest.raises(RecoveryBlocked, match='recovery_state_changed'):
            reset()
        assert store.operation_snapshot(payload)['uncertain_orders'] == candidates
    else:
        reset()


def test_uncertain_batch_requires_complete_exact_set(recovering, monkeypatch):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, _ = recovering
    identities = seed_uncertain(store, count=2)
    with pytest.raises(RecoveryBlocked, match='recovery_uncertain_order_scope'):
        store.operation_snapshot({'uncertain_order_id': identities[0]})
    with pytest.raises(RecoveryBlocked, match='recovery_uncertain_order_scope'):
        store.operation_snapshot({'uncertain_order_ids': [identities[0], 'unexpected']})
    snapshot = store.operation_snapshot({'uncertain_order_ids': list(reversed(identities))})
    assert [item['id'] for item in snapshot['uncertain_orders']] == identities
    with store.engine.begin() as db:
        db.execute(update(SubmissionAttempt).where(SubmissionAttempt.order_id == identities[-1]).values(
            receipt=dict(code='50011', http_status=429)))
    with pytest.raises(RecoveryBlocked, match='recovery_uncertain_order_scope'):
        store.operation_snapshot({'uncertain_order_ids': identities})


@pytest.mark.parametrize('source', ['intent', 'tracker'])
def test_uncertain_review_rejects_venue_evidence_without_exchange_id(recovering, monkeypatch, source):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, _ = recovering
    identity = seed_uncertain(store)
    with store.engine.begin() as db:
        if source == 'intent':
            context = db.scalar(select(SubmissionAttempt.context).where(SubmissionAttempt.order_id == identity))
            context['order']['okx_order_evidence'] = dict(minimum='0', trades={}, latest=None, conflicts=1, unresolved_ids=['missing'])
            db.execute(update(SubmissionAttempt).where(SubmissionAttempt.order_id == identity).values(context=context))
        else:
            tracker = db.scalar(select(MarketState.saved_state))
            tracker[identity]['last_venue_update_ms'] = 1700000000000
            db.execute(update(MarketState).values(saved_state=tracker))
    with pytest.raises(RecoveryBlocked, match='recovery_uncertain_order_scope'):
        store.operation_snapshot({'uncertain_order_id': identity})


@pytest.mark.parametrize('fault', [None, 'venue_response', 'venue_order', 'other_gateway', 'buy'])
def test_stopped_spot_review_accepts_only_an_empty_gateway_timeout_receipt(recovering, monkeypatch, fault):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, _ = recovering
    identity = seed_uncertain(store, sell_last=fault != 'buy')
    receipt = dict(http_status=504, code='')
    if fault == 'venue_response':
        receipt['code'] = '0'
    elif fault == 'venue_order':
        receipt['order'] = {'clOrdId': identity, 'ordId': '42'}
    elif fault == 'other_gateway':
        receipt['http_status'] = 502
    with store.engine.begin() as db:
        db.execute(update(SubmissionAttempt).where(SubmissionAttempt.order_id == identity).values(receipt=receipt))
    if fault not in (None, 'buy'):
        with pytest.raises(RecoveryBlocked, match='recovery_uncertain_order_scope'):
            store.operation_snapshot({'uncertain_order_id': identity})
    else:
        candidate = store.operation_snapshot({'uncertain_order_id': identity})['uncertain_order']
        assert candidate['id'] == identity and candidate['side'] == ('BUY' if fault == 'buy' else 'SELL')


@pytest.mark.parametrize('fault', [None, 'wrong_client_id', 'venue_id', 'http_error', 'missing_venue_id', 'unknown_code'])
def test_scoped_sell_review_requires_exact_price_rejection_receipt(recovering, monkeypatch, fault):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, _ = recovering
    identity = seed_uncertain(store, sell_last=True)
    receipt = dict(http_status=200, code='1', order=dict(clOrdId=identity, ordId='', sCode='51138'))
    if fault == 'wrong_client_id':
        receipt['order']['clOrdId'] = 'different'
    elif fault == 'venue_id':
        receipt['order']['ordId'] = 'existing-venue-order'
    elif fault == 'http_error':
        receipt['http_status'] = 503
    elif fault == 'missing_venue_id':
        del receipt['order']['ordId']
    elif fault == 'unknown_code':
        receipt['order']['sCode'] = '50004'
    with store.engine.begin() as db:
        db.execute(update(SubmissionAttempt).values(receipt=receipt))
    if fault:
        with pytest.raises(RecoveryBlocked, match='recovery_uncertain_order_scope'):
            store.operation_snapshot({'uncertain_order_id': identity})
    else:
        snapshot = store.operation_snapshot({'uncertain_order_id': identity})
        assert snapshot['uncertain_order']['id'] == identity
        assert snapshot['uncertain_order']['side'] == 'SELL'
    with store.engine.connect() as db:
        assert db.scalar(select(Order.creation_pending).where(Order.id == identity))


@pytest.mark.parametrize('fault', [None, 'current_step', 'different_session', 'future_generation', 'expired_step', 'late_second',
                                   'missing_step', 'fixed_sell', 'buy_transport_loss'])
def test_uncertain_batch_from_earlier_random_step_requires_its_original_send_window(recovering, monkeypatch, fault):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, owner = recovering
    identities = seed_uncertain(store, count=2, sell_last=fault == 'fixed_sell', lost_receipt=fault == 'buy_transport_loss')
    with store.engine.begin() as db:
        scope = db.scalar(select(BotState.mm_session))
        created = db.scalar(select(Order.creation_timestamp).where(Order.id == identities[0]))
        scope.update(started_at=created / 1000 - 1, status='running', anchors={})
        if fault != 'fixed_sell':
            scope['request'].update(selection='random', profile_id=None, step_duration_seconds=30,
                                    profile_ids=['follow_market', 'sideways'])
        original = {**scope, 'step_expires_at': scope['started_at'] + (4 if fault == 'expired_step' else 30)}
        if fault != 'missing_step':
            record_transition(db, store.bot_id, {**original, 'status': 'preparing'}, original, 0)
        if fault == 'late_second':
            db.execute(update(SubmissionAttempt).where(SubmissionAttempt.order_id == identities[1]).values(
                deadline_ms=created + 31000))
        step = 0 if fault in ('current_step', 'fixed_sell') else 2
        scope.update(generation=step, step_index=step, step_expires_at=scope['started_at'] + (step + 1) * 30)
        if fault == 'different_session':
            scope['id'] = 'unrelated-session'
        if fault == 'future_generation':
            for identity, context in db.execute(select(SubmissionAttempt.order_id, SubmissionAttempt.context)):
                context['session'][1] = context['executor']['mm_generation'] = 4
                db.execute(update(SubmissionAttempt).where(SubmissionAttempt.order_id == identity).values(context=context))
        db.execute(update(BotState).values(mm_session=scope, desired_state='running'))
    stopped = store.state.request_mm_session(action='stop', expected_version=0, current_session_id=scope['id'])
    assert stopped['generation'] == step + 1
    store.state.update_mm_session(owner_uuid=owner.owner_uuid, owner_generation=owner.generation, version=1,
                                  session_id=scope['id'], generation=stopped['generation'],
                                  change=lambda session, _: setattr(session, 'status', 'stopped'))
    if fault not in (None, 'current_step', 'fixed_sell', 'buy_transport_loss'):
        with pytest.raises(RecoveryBlocked, match='recovery_uncertain_order_scope'):
            store.operation_snapshot({'uncertain_order_ids': identities})
    else:
        with store.engine.connect() as db, queries(db) as statements:
            snapshot = store.operation_snapshot({'uncertain_order_ids': identities}, db)
        assert [item['id'] for item in snapshot['uncertain_orders']] == identities
        assert sum('FROM mm_events ' in sql for sql in statements) == 1


@pytest.mark.parametrize('fault', [None, 'missing_start', 'missing_repeat', 'preparing', 'changed_profile', 'crosses_boundary'])
def test_uncertain_order_in_a_continued_random_step_needs_its_own_send_window(recovering, monkeypatch, fault):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, _ = recovering
    identity = seed_uncertain(store, sell_last=True, lost_receipt=True)
    with store.engine.begin() as db:
        previous = db.scalar(select(BotState.mm_session))
        created = db.scalar(select(Order.creation_timestamp).where(Order.id == identity)) / 1000
        request = MMSessionRequest(market_mode='spot', selection='random', profile_ids=['follow_market', 'sideways'],
                                   duration_seconds=600, step_duration_seconds=30)
        session = MMSession.create(MMProfilesConfig.model_validate(previous['catalogue']), request,
                                   session_id=previous['id'], rng=Random(1))
        start = created - (59 if fault == 'crosses_boundary' else 32)
        configs = session.catalogue.controller_configs(session.profile_id, 'spot', None)
        anchors = {c.id: {'life': '0.1', 'sources': {r.pair: '1' for r in c.references}} for c in configs}
        initial = session.model_dump(mode='json')
        session.ready(now=start, anchors=anchors)
        active = session.model_dump(mode='json')
        if fault != 'missing_start':
            record_transition(db, store.bot_id, initial, active, 0)
        for index in (1, 2):
            assert session.advance(now=start + 30 * index + .01, rng=None, repeat=True)
            repeated = session.model_dump(mode='json')
            recorded = repeated
            if index == 1 and fault == 'preparing':
                recorded = {**repeated, 'status': 'preparing'}
            if index == 1 and fault == 'changed_profile':
                recorded = {**repeated, 'profile_id': 'different'}
            if index != 1 or fault != 'missing_repeat':
                record_transition(db, store.bot_id, active, recorded, 0)
            active = repeated
        stopped = {**active, 'status': 'stopped', 'generation': session.generation + 1}
        record_transition(db, store.bot_id, active, stopped, 0)
        db.execute(update(BotState).values(mm_session=stopped))
    if fault:
        with pytest.raises(RecoveryBlocked, match='recovery_uncertain_order_scope'):
            store.operation_snapshot({'uncertain_order_id': identity})
    else:
        assert store.operation_snapshot({'uncertain_order_id': identity})['uncertain_order']['id'] == identity


@pytest.mark.parametrize('fault', ['wrong_id', 'changed_ack', 'changed_payload', 'missing_checkpoint', 'active_runtime',
                                   'risk_stop', 'buy_missing_send_deadline'])
def test_unproven_uncertain_order_stays_blocked(recovering, monkeypatch, fault):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, owner = recovering
    identity = seed_uncertain(store, lost_receipt=fault == 'buy_missing_send_deadline')
    with store.engine.begin() as db:
        if fault == 'changed_ack':
            db.execute(update(Order).where(Order.id == identity).values(exchange_order_id='42'))
        if fault == 'changed_payload':
            db.execute(update(SubmissionAttempt).values(payload_hash='0' * 64))
        if fault == 'missing_checkpoint':
            db.execute(RuntimeCheckpoint.__table__.delete())
        if fault == 'buy_missing_send_deadline':
            db.execute(update(SubmissionAttempt).values(deadline_ms=None))
    if fault == 'active_runtime':
        owner._mutate_recovery(lambda state: state.update(runtime_active=True))
    elif fault == 'risk_stop':
        owner.require_recovery('drawdown_global_limit')
    payload = dict(expected_version=0, uncertain_order_id='another' if fault == 'wrong_id' else identity)
    with pytest.raises(AccessDenied):
        store.request('recovery_check', 'nonadmin', payload, Principal('basic:reader', 'basic', 'read'), 'req')
    if fault in ('active_runtime', 'risk_stop'):
        with pytest.raises(ControlConflict):
            store.request('recovery_check', 'blocked', payload, ADMIN, 'req')
    else:
        with pytest.raises(RecoveryBlocked, match='recovery_uncertain_order_scope'):
            store.operation_snapshot(payload)


def test_revalidate_uncertain_hash_with_the_native_spot_payload_builder(recovering, monkeypatch):
    from unittest.mock import Mock

    from hummingbot.connector import okx_order_terms

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, _ = recovering
    ids = seed_uncertain(store, count=2, sell_last=True)
    build = Mock(wraps=okx_order_terms.order_payload)
    monkeypatch.setattr(okx_order_terms, 'order_payload', build)
    snapshot = store.operation_snapshot({'uncertain_order_ids': ids})
    assert [item['id'] for item in snapshot['uncertain_orders']] == ids
    assert {call.args[0] for call in build.call_args_list} == set(ids)


def test_demo_preflight_requires_reviewed_anchor_and_current_unresolved_order(recovering, monkeypatch):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, _ = recovering
    identity = seed_uncertain(store)
    assert store.has_reviewed_order_anchor(identity)
    assert not store.has_reviewed_order_anchor('missing')
    with store.engine.begin() as db:
        db.execute(update(SubmissionAttempt).values(state='terminal'))
    assert not store.has_reviewed_order_anchor(identity)
    with store.engine.begin() as db:
        db.execute(update(SubmissionAttempt).values(state='uncertain'))
        db.execute(update(RuntimeCheckpoint).values(payload={}))
    assert not store.has_reviewed_order_anchor(identity)


@pytest.mark.parametrize('selection', ['fixed', 'random'])
@pytest.mark.parametrize('offset, accepted', [(262, True), (180, False), (1000, False)])
def test_first_tick_needs_signed_send_bound_in_same_second(recovering, monkeypatch, selection, offset, accepted):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, _ = recovering
    identity = seed_uncertain(store)
    with store.engine.begin() as db:
        created = db.scalar(select(Order.creation_timestamp).where(Order.id == identity)) // 1000 * 1000
        session = db.scalar(select(BotState.mm_session))
        started = created / 1000 + .180509
        session.update(started_at=started, status='running', step_expires_at=None)
        if selection == 'random':
            session['request'].update(selection='random', profile_id=None, step_duration_seconds=30,
                                      profile_ids=['follow_market', 'sideways'])
            session['step_expires_at'] = started + 30
        record_transition(db, store.bot_id, {**session, 'status': 'preparing'}, session, 0)
        db.execute(update(BotState).values(mm_session={**session, 'status': 'stopped', 'generation': 1}))
        db.execute(update(Order).where(Order.id == identity).values(creation_timestamp=created, last_update_timestamp=created))
        db.execute(update(SubmissionAttempt).where(SubmissionAttempt.order_id == identity).values(deadline_ms=created + 5000 + offset))
    if accepted:
        proof = store.operation_snapshot({'uncertain_order_id': identity})
        assert proof['uncertain_order']['created_ms'] == created
    else:
        with pytest.raises(RecoveryBlocked, match='recovery_uncertain_order_scope'):
            store.operation_snapshot({'uncertain_order_id': identity})


@pytest.mark.parametrize('all_sells', [False, True])
def test_preflight_requires_exact_batch_after_anchor(recovering, monkeypatch, all_sells):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, _ = recovering
    identities = seed_uncertain(store, count=2, sell_last=True, all_sells=all_sells)
    with store.engine.begin() as db:
        db.execute(update(SubmissionAttempt).where(SubmissionAttempt.order_id.in_(identities)).values(
            receipt=dict(code='50013', http_status=500)))
    assert store.has_reviewed_order_anchor(tuple(identities))
    snapshot = store.operation_snapshot({'uncertain_order_ids': identities})
    assert [item['id'] for item in snapshot['uncertain_orders']] == identities
    assert not store.has_reviewed_order_anchor(identities[0])
    assert not store.has_reviewed_order_anchor((identities[0], identities[0]))
    with store.engine.begin() as db:
        db.execute(update(SubmissionAttempt).where(SubmissionAttempt.order_id == identities[-1]).values(state='terminal'))
    assert not store.has_reviewed_order_anchor(tuple(identities))


@pytest.mark.parametrize('receipt, allowed', [
    ({'http_status': 403}, True),
    ({'http_status': 403, 'code': ''}, True),
    ({'http_status': 403, 'code': '0'}, False),
    ({'http_status': 403, 'code': '50013'}, False),
    ({'http_status': 403, 'order': {}}, False),
    ({'http_status': 403, 'ordId': '123'}, False),
    ({'http_status': 403.0}, False),
    ({'http_status': 502}, False),
    ({'http_status': 504, 'order': {'ordId': '123'}}, False),
    ({'http_status': 429, 'code': '50011'}, False),
])
def test_one_unsupported_receipt_blocks_entire_batch_before_stop_and_during_check(recovering, monkeypatch, receipt, allowed):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, _ = recovering
    ids = seed_uncertain(store, count=3, all_sells=True)
    with store.engine.begin() as db:
        db.execute(update(SubmissionAttempt).where(SubmissionAttempt.order_id == ids[1]).values(receipt=receipt))
    assert store.has_reviewed_order_anchor(ids) is allowed
    assert store.uncertain_orders_pending(ids) is allowed
    if allowed:
        snapshot = store.operation_snapshot({'uncertain_order_ids': ids})
        assert snapshot['uncertain_orders'][1]['receipt_http_status'] == 403
    else:
        with pytest.raises(RecoveryBlocked, match='recovery_uncertain_order_scope'):
            store.operation_snapshot({'uncertain_order_ids': ids})


def test_preflight_waits_for_the_youngest_send_in_the_batch(recovering, monkeypatch):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, _ = recovering
    ids = seed_uncertain(store, count=3, all_sells=True)
    with store.engine.begin() as db:
        recent = int(store._state(db)['database_now'].timestamp() * 1000) - 10000
        db.execute(update(Order).where(Order.id == ids[-1]).values(creation_timestamp=recent, last_update_timestamp=recent))
        db.execute(update(SubmissionAttempt).where(SubmissionAttempt.order_id == ids[-1]).values(deadline_ms=recent + 5000))
    assert not store.has_reviewed_order_anchor(ids)
    with pytest.raises(RecoveryBlocked, match='recovery_uncertain_order_wait'):
        store.operation_snapshot({'uncertain_order_ids': ids})
