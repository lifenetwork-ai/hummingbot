"""Local proof and atomic retirement of reviewed, expired OKX Spot orders."""
from functools import cache, partial

from sqlalchemy import exists, func, select, tuple_, update

from hummingbot.connector import okx_order_terms
from hummingbot.connector.okx_order_status import (
    REVIEWABLE_TRANSPORT_STATUSES,
    OKXPriceLimitOrderRejection,
    order_rejection_reason,
)
from hummingbot.core.automatic_recovery import eligible
from hummingbot.core.data_type.in_flight_order import InFlightOrder
from hummingbot.core.recovery import (
    RecoveryBlocked,
    decimal,
    is_unacknowledged_order,
    supports_failed_start_order_review,
    supports_halted_order_review,
)
from hummingbot.model.market_state import MarketState
from hummingbot.model.mm_event import MMEvent
from hummingbot.model.order import Order
from hummingbot.model.order_status import OrderStatus
from hummingbot.model.runtime_journal import SubmissionAttempt, digest
from hummingbot.model.trade_fill import TradeFill

ORDER_HISTORY_AGE_MS = 6 * 86_400_000
SETTLEMENT_GRACE_MS = 60_000
PENDING_STATUS = {'BUY': 'PendingBuy', 'SELL': 'PendingSell'}


def _require(condition):
    if not condition:
        raise RecoveryBlocked('recovery_uncertain_order_scope')


def receipt_kind(identity, pending_status, receipt):
    """Classify eligibility for independent review, never the outcome of a POST."""
    if pending_status not in PENDING_STATUS.values():
        return None
    if receipt is None:
        return 'missing'
    if not isinstance(receipt, dict) or type(receipt.get('http_status')) is not int:
        return None
    status = receipt['http_status']
    bare = receipt.keys() <= {'http_status', 'code'}
    if status in REVIEWABLE_TRANSPORT_STATUSES:
        # A bare transport response has no venue outcome. Even an empty order
        # object or an unrecognized field must not pass as a bare response.
        if bare and receipt.get('code', '') == '':
            return 'transport'
        return None
    if order_rejection_reason(receipt, identity) == OKXPriceLimitOrderRejection.reason_code:
        return 'price_rejected'
    statuses = (200, 429, 500, 503) if pending_status == PENDING_STATUS['SELL'] else (429, 500, 503)
    if bare and status in statuses and receipt.get('code') == '50013':
        return 'busy'
    return None


def require_send_window(order, deadline, anchor, now):
    """The youngest send must settle before the supervisor can stop a session."""
    created = order['creation_timestamp']
    _require(type(deadline) is int and anchor['verified_at_ms'] < created <= deadline
             and created <= order['last_update_timestamp'] <= now
             and deadline - created <= 60_000)
    if now - created >= ORDER_HISTORY_AGE_MS:
        raise RecoveryBlocked('recovery_history_window_exceeded')
    if now - deadline < SETTLEMENT_GRACE_MS:
        raise RecoveryBlocked('recovery_uncertain_order_wait')


def _step_event(db, bot_id, session_id, generation, *, step=None, after=None, profile=None):
    events = select(MMEvent.id, MMEvent.new_profile, MMEvent.payload).where(
        MMEvent.bot_id == bot_id, MMEvent.session_id == session_id, MMEvent.generation == generation)
    if step is None:
        events = events.where(MMEvent.event_type == 'step_started')
    else:
        events = events.where(
            MMEvent.event_type == 'step_changed', MMEvent.id > after,
            MMEvent.old_profile == profile, MMEvent.new_profile == profile,
            MMEvent.payload.contains(dict(step_index=step, status='running')))
    return db.execute(events.order_by(MMEvent.id.desc()).limit(1)).first()


def _matches_session_window(step_event, scope, original, created, deadline):
    session_id, generation = original
    current = scope.get('generation')
    if (scope.get('id') != session_id or not session_id or type(generation) is not int
            or type(current) is not int or not 0 <= generation <= current):
        return False
    if scope.get('status') == 'expired':
        expires = scope.get('expires_at')
        # Expiration advances the generation. The earlier activation must
        # independently cover the send, including its transport deadline.
        if generation == current or type(expires) not in (int, float) or deadline > decimal(expires) * 1000:
            return False
    elif scope.get('status') != 'stopped':
        return False
    if generation == current:
        return True
    request = scope.get('request') or {}
    seconds, last_step = request.get('step_duration_seconds'), scope.get('step_index')
    started = scope.get('started_at')
    if type(last_step) is not int or type(started) not in (int, float):
        return False
    # Stop advances the generation without changing the step. A restart can
    # also skip elapsed steps, so look up the original activated generation.
    activation = step_event(session_id, generation)
    if activation is None or activation.payload.get('status') != 'running' or activation.payload.get('started_at') != started:
        return False
    index, ended_at = activation.payload.get('step_index'), activation.payload.get('step_expires_at')
    start_ms = decimal(started) * 1000
    # The engine clock can stamp the first order at the whole-second tick
    # preceding activation. expTime is capped at signing time + lifetime, so
    # it proves a lower bound even when another fence shortens the deadline.
    # Use that bound only within the recorded tick for session membership.
    # History and fill verification retain the original, wider window.
    signed_floor = deadline - okx_order_terms.MAX_SIGNED_ORDER_LIFETIME_MS
    if created % 1000 == 0 and created < signed_floor < created + 1000:
        created = signed_floor
    if request.get('selection') == 'fixed':
        return (generation == 0 and last_step == index == 0 and created >= start_ms
                and (ended_at is None or type(ended_at) in (int, float) and deadline <= decimal(ended_at) * 1000))
    if request.get('selection') != 'random' or type(seconds) is not int or seconds <= 0:
        return False
    if type(index) is not int or type(ended_at) not in (int, float) or created < start_ms:
        return False
    step_ms = seconds * 1000
    send_step = int((created - start_ms) // step_ms)
    if not 0 <= index <= send_step <= last_step:
        return False
    if send_step != index:
        # A repeated profile keeps its generation. Only the recorded running
        # transition for the actual send step can extend the activation window.
        if not activation.new_profile:
            return False
        repeat = step_event(session_id, generation, step=send_step, after=activation.id, profile=activation.new_profile)
        if repeat is None or type(repeat.payload.get('step_index')) is not int or repeat.payload.get('started_at') != started:
            return False
        ended_at = repeat.payload.get('step_expires_at')
    return (type(ended_at) in (int, float)
            and deadline <= min(decimal(ended_at) * 1000, start_ms + (send_step + 1) * step_ms))


def _buy_session_successor(db, bot_id, current_id, original_id, created):
    # Follow only this bot's recorded parent links after the send. Decreasing event IDs also bound broken cycles.
    creations = select(MMEvent.id, MMEvent.payload['previous_session_id'].as_string().label('previous_id')).where(
        MMEvent.bot_id == bot_id, MMEvent.event_type == 'session_created', MMEvent.created_at >= func.to_timestamp(created / 1000))
    lineage = creations.where(MMEvent.session_id == current_id).cte('session_lineage', recursive=True)
    lineage = lineage.union_all(creations.join(lineage, MMEvent.session_id == lineage.c.previous_id).where(
        MMEvent.id < lineage.c.id, lineage.c.previous_id != original_id))
    return db.execute(select(MMEvent.id, MMEvent.payload['previous_closed_session'].label('scope')).join(
        lineage, lineage.c.id == MMEvent.id).where(lineage.c.previous_id == original_id)).one_or_none()


def _previous_stopped_session(db, state, original, created_ms, deadline, *, failed_start):
    session_id, generation = original
    current = state['mm_session']
    _require(state['desired_state'] == 'stopped' and isinstance(session_id, str) and session_id
             and session_id != current['id'] and type(generation) is int)

    def event(session, *kinds):
        return db.execute(select(MMEvent.id, MMEvent.generation, MMEvent.payload, MMEvent.created_at).where(
            MMEvent.bot_id == state['bot_id'], MMEvent.session_id == session, MMEvent.event_type.in_(kinds)
        ).order_by(MMEvent.id.desc()).limit(1)).one_or_none()

    if failed_start:
        replacement = event(current['id'], 'session_created')
        _require(replacement is not None and replacement.payload.get('previous_session_id') == session_id
                 and event(current['id'], 'step_started') is None)
        stopped = event(session_id, 'session_stopped')
        latest_send = deadline
    else:
        replacement = _buy_session_successor(db, state['bot_id'], current['id'], session_id, created_ms)
        _require(replacement is not None)
        if replacement.scope is not None:
            return replacement.scope
        # Older Starts only recorded the parent ID. Prove its closure from the original events.
        stopped = event(session_id, 'session_stopped', 'session_expired')
        latest_send = created_ms
    created = event(session_id, 'session_created')
    _require(created is not None and stopped is not None and created.id < stopped.id < replacement.id
             and 0 <= generation < stopped.generation and latest_send <= int(stopped.created_at.timestamp() * 1000))
    return {**stopped.payload, 'id': session_id, 'generation': stopped.generation,
            'request': created.payload['configuration']['request']}


def candidates(db, state, bindings, checkpoint, anchor, identities):
    try:
        orders = {row['id']: row for row in db.execute(select(Order).where(
            Order.creation_pending.is_(True)).limit(len(identities) + 1)).mappings()}
        _require(len(orders) == len(identities) and orders.keys() == set(identities))
        attempts = {row['order_id']: row for row in db.execute(select(SubmissionAttempt).where(
            SubmissionAttempt.order_id.in_(identities))).mappings()}
        _require(attempts.keys() == orders.keys())
        _require(not db.scalar(select(exists().where(TradeFill.order_id.in_(identities)))))
        # Each identity must have exactly one pending event. A missing event
        # cannot be offset by a duplicate for another member of the batch.
        timeline = db.execute(select(OrderStatus.order_id, OrderStatus.status).where(
            OrderStatus.order_id.in_(identities)).limit(len(orders) + 1)).all()
        _require(len(timeline) == len(orders) and dict(timeline) == {key: row['last_status'] for key, row in orders.items()})
        tracker_rows = db.execute(select(MarketState).limit(101)).mappings().all()
        _require(len(tracker_rows) <= 100)
        live = [(row, key, value) for row in tracker_rows for key, value in row['saved_state'].items()
                if not InFlightOrder.from_json(value).is_done]
        _require(len(live) == len(identities) and {key for _, key, _ in live} == set(identities))
        trackers = {key: (row, raw) for row, key, raw in live}
        for identity in identities:
            _require(sum(identity in row['saved_state'] for row in tracker_rows) == 1)
        failed_start = supports_failed_start_order_review(state, identities)
        halted_rollover = supports_halted_order_review(state, identities)
        # Share only raw events within this snapshot. Check each send window independently.
        step_event = cache(partial(_step_event, db, state['bot_id']))
        return [_candidate(db, state, bindings, checkpoint, anchor, orders[identity], attempts[identity], *trackers[identity],
                           step_event=step_event, failed_start=failed_start, halted_rollover=halted_rollover)
                for identity in identities]
    except (KeyError, ValueError, TypeError, ArithmeticError, AttributeError):
        raise RecoveryBlocked('recovery_uncertain_order_scope') from None


def _candidate(db, state, bindings, checkpoint, anchor, order, attempt, tracker_row, raw, *, step_event, failed_start, halted_rollover):
    identity = order['id']
    _require(attempt['state'] == 'uncertain')
    context, receipt = attempt['context'], attempt['receipt']
    _require(eligible(context) and context.get('bot_id') == state['bot_id']
             and context.get('config_file_path') == order['config_file_path'] == state['config_file_path']
             and context['environment'] == checkpoint['environment']
             and context['executor']['connector_name'] == order['market'] == 'okx')
    active = [{k: row[k] for k in ('connector', 'environment', 'account_id', 'version')}
              for row in bindings if row['state'] == 'active']
    _require(sorted(context['bindings'], key=digest) == sorted(active, key=digest)
             and context['credential_fingerprint'] == checkpoint['credential_fingerprints']['okx'])
    _require(is_unacknowledged_order(context['order']) and is_unacknowledged_order(raw, allow_pending_cancel=True))
    original = InFlightOrder.from_json(context['order'])
    side = original.trade_type.name
    _require(side in PENDING_STATUS and order['last_status'] == PENDING_STATUS[side] and order['exchange_order_id'] is None
             and order['order_type'] == 'LIMIT_MAKER' and order['position'] == 'NIL'
             and not order['position_applied'] and not order['cleanup_operation_id'])
    kind = receipt_kind(identity, order['last_status'], receipt)
    _require(kind is not None)
    if halted_rollover:
        _require(side == 'SELL' and receipt is None)
    created, deadline = order['creation_timestamp'], attempt['deadline_ms']
    now = int(state['database_now'].timestamp() * 1000)
    require_send_window(order, deadline, anchor, now)
    session = state['mm_session'] or {}
    if session.get('status') == 'expired':
        # Expiry stops the current session. A retained BUY still needs its original session's send window below.
        expires = session.get('expires_at')
        _require(state['desired_state'] == 'stopped' and isinstance(session.get('id'), str) and session['id']
                 and type(expires) in (int, float) and decimal(expires) * 1000 <= now)
    else:
        _require(session.get('status') == 'stopped')
    if failed_start or context['session'][0] != session.get('id'):
        if failed_start:
            _require(side == 'SELL' and kind == 'price_rejected')
        else:
            _require(side == 'BUY' and not state['recovery_state'].get('halt'))
        session = _previous_stopped_session(db, state, context['session'], created, deadline, failed_start=failed_start)
    _require(_matches_session_window(step_event, session, context['session'], created, deadline))
    amount, price = decimal(order['amount']), decimal(order['price'])
    pair = order['symbol']
    _require(amount > 0 and price > 0 and pair == f"{order['base_asset']}-{order['quote_asset']}")
    _require(tracker_row['config_file_path'] == state['config_file_path']
             and tracker_row['market'] == 'okx')
    for native in (original, InFlightOrder.from_json(raw)):
        _require(native.client_order_id == identity
                 and native.trading_pair == pair and native.trade_type.name == side and native.position.name == 'NIL'
                 and native.order_type.name == 'LIMIT_MAKER' and native.amount == amount and native.price == price)
    payload = okx_order_terms.order_payload(identity, pair, original.trade_type, original.order_type,
                                            original.price, original.amount, perpetual=False)
    _require(attempt['payload_hash'] == digest(payload))
    candidate = dict(id=identity, pair=pair, side=side, amount=str(amount), price=str(price), created_ms=created,
                     deadline_ms=deadline, market_state_id=tracker_row['id'], tracker_digest=digest(raw),
                     credential_fingerprint=context['credential_fingerprint'])
    if side == 'BUY' and receipt is None:
        candidate['transport_receipt_missing'] = True
    if kind == 'transport':
        candidate['receipt_http_status'] = receipt['http_status']
    return candidate


def change_for(candidate):
    return {**{key: candidate[key] for key in ('id', 'pair', 'side', 'amount', 'price', 'deadline_ms')},
            'connector': 'okx', 'before': PENDING_STATUS[candidate['side']], 'after': 'OrderFailure',
            'evidence': 'expired_submission_and_reconciled_exchange'}


def apply_changes(db, candidates, timestamp):
    """The caller holds the ledger locks until repairs and audits commit together."""
    from hummingbot.model.recovery_terminal import retire_tracked_orders

    expected = [(item['id'], PENDING_STATUS[item['side']]) for item in candidates]
    ids = {identity for identity, _ in expected}
    if not ids or len(ids) != len(expected) or any(item['market_state_id'] is None for item in candidates):
        raise RecoveryBlocked('recovery_state_changed')
    orders = db.execute(update(Order).where(
        tuple_(Order.id, Order.last_status).in_(expected), Order.creation_pending.is_(True),
        Order.exchange_order_id.is_(None), Order.position_applied.is_(False)
    ).values(creation_pending=False, last_status='OrderFailure', last_update_timestamp=timestamp).returning(Order.id))
    if set(orders.scalars()) != ids:
        raise RecoveryBlocked('recovery_state_changed')
    attempts = db.execute(update(SubmissionAttempt).where(
        SubmissionAttempt.order_id.in_(ids), SubmissionAttempt.state == 'uncertain'
    ).values(state='rejected').returning(SubmissionAttempt.order_id))
    if set(attempts.scalars()) != ids:
        raise RecoveryBlocked('recovery_state_changed')
    db.execute(OrderStatus.__table__.insert().values([
        dict(order_id=identity, status='OrderFailure', timestamp=timestamp) for identity, _ in expected]))
    retire_tracked_orders(db, candidates)
