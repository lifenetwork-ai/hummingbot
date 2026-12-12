"""Bounded local prerequisites for reviewing terminal maker-order metadata."""
from sqlalchemy import exists, select, update

from hummingbot.core.automatic_recovery import eligible
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
from hummingbot.core.halt_diagnostics import UNSENT_INTENT_HALT
from hummingbot.core.recovery import RecoveryBlocked, decimal
from hummingbot.model.market_state import MarketState
from hummingbot.model.order import Order
from hummingbot.model.order_status import OrderStatus
from hummingbot.model.runtime_journal import SubmissionAttempt, digest, unsettled_attempt_state
from hummingbot.model.trade_fill import TradeFill

MAX_TERMINAL_ORDERS = 64


def _prepared_candidate(connection, state, order, attempt, tracker, credential):
    identity = attempt['order_id']
    original = InFlightOrder.from_json(attempt['context']['order'])
    tracker_row, tracked, raw = tracker
    side = original.trade_type.name
    status = 'Pending' + side.title()
    if (any(attempt[field] is not None for field in ('payload_hash', 'deadline_ms', 'receipt'))
            or not order['creation_pending'] or order['exchange_order_id'] is not None or order['position_applied']
            or order['last_status'] != status
            or tracker_row['config_file_path'] != state['config_file_path'] or tracker_row['market'] != order['market']):
        return None
    for native in (original, tracked):
        if (native.client_order_id != identity or native.exchange_order_id is not None
                or native.current_state != OrderState.PENDING_CREATE or native.trading_pair != order['symbol']
                or native.trade_type.name != side or native.position.name != order['position']
                or native.order_type.name != order['order_type'] or native.amount != decimal(order['amount'])
                or native.price != decimal(order['price']) or native.amount <= 0 or native.price <= 0
                or native.executed_amount_base or native.executed_amount_quote or native.order_fills):
            return None
    history = connection.execute(select(OrderStatus.status).where(OrderStatus.order_id == identity).limit(2)).scalars().all()
    if (history != [status] or connection.scalar(select(exists().where(TradeFill.order_id == identity)))
            or not order['creation_timestamp'] <= order['last_update_timestamp'] <= int(state['database_now'].timestamp() * 1000)):
        return None
    return dict(id=identity, connector=order['market'], pair=order['symbol'], side=side, position=order['position'],
                amount=str(order['amount']), price=str(order['price']), exchange_order_id=None, attempt_state='prepared',
                creation_timestamp=order['creation_timestamp'], last_update_timestamp=order['last_update_timestamp'],
                last_status=status, market_state_id=tracker_row['id'], tracker_digest=digest(raw), credential_fingerprint=credential)


def candidates(connection, state, bindings, checkpoint):
    """None means unsupported work; an empty list means no terminal repair."""
    work = select(SubmissionAttempt).where(unsettled_attempt_state()).order_by(SubmissionAttempt.order_id)
    attempts = connection.execute(work.limit(MAX_TERMINAL_ORDERS + 1)).mappings().all()
    trackers = connection.execute(select(MarketState).limit(101)).mappings().all()
    if len(attempts) > MAX_TERMINAL_ORDERS or len(trackers) > 100:
        return None
    uncertain_ids = {row['order_id'] for row in attempts if row['state'] == 'uncertain'}
    recovery = state.get('recovery_state')
    allow_prepared = (state['desired_state'] == 'stopped' and isinstance(recovery, dict) and recovery.get('halt') is True
                      and recovery.get('reason') == UNSENT_INTENT_HALT)
    live, canceled, result = {}, {}, []
    try:
        for row in trackers:
            if not isinstance(row['saved_state'], dict) or len(row['saved_state']) > 1000:
                return None
            for identity, raw in row['saved_state'].items():
                tracked = InFlightOrder.from_json(raw)
                if identity in uncertain_ids:
                    if (identity != tracked.client_order_id or identity in canceled
                            or tracked.current_state != OrderState.CANCELED):
                        return None
                    canceled[identity] = row, tracked, raw
                if tracked.is_done:
                    continue
                if identity != tracked.client_order_id or identity in live:
                    return None
                live[identity] = row, tracked, raw
        expected_bindings = sorted((r['connector'], r['environment'], r['account_id'], r['version'])
                                   for r in bindings if r['state'] == 'active')
        for attempt in attempts:
            identity, context = attempt['order_id'], attempt['context']
            prepared = allow_prepared and attempt['state'] == 'prepared'
            already_canceled = identity in uncertain_ids
            tracked_work = identity in live and (prepared or attempt['state'] == 'acknowledged')
            if not eligible(context) or not (already_canceled or tracked_work):
                return None
            order = connection.execute(select(Order).where(Order.id == identity)).mappings().one_or_none()
            credential = (checkpoint.get('credential_fingerprints') or {}).get(order['market']) if order else None
            if (not order or order['order_type'] != 'LIMIT_MAKER' or order['cleanup_operation_id'] is not None
                    or context['bot_id'] != state['bot_id'] or context['config_file_path'] != state['config_file_path']
                    or context['environment'] != checkpoint['environment']
                    or sorted((r['connector'], r['environment'], r['account_id'], r['version'])
                              for r in context['bindings']) != expected_bindings
                    or not credential or context['credential_fingerprint'] != credential
                    or order['config_file_path'] != state['config_file_path'] or context['executor']['connector_name'] != order['market']):
                return None
            if prepared:
                candidate = _prepared_candidate(connection, state, order, attempt, live[identity], credential)
                if candidate is None:
                    return None
                result.append(candidate)
                continue
            tracker_row, tracked, raw = (canceled.get(identity, (None, None, None)) if already_canceled else live[identity])
            original, receipt = context['order'], attempt['receipt'] or {}
            side = original['trade_type']
            created = 'BuyOrderCreated' if side == 'BUY' else 'SellOrderCreated'
            expected_status = 'OrderCancelled' if already_canceled else created
            if (order['creation_pending'] or not order['exchange_order_id'] or order['last_status'] != expected_status
                    or original['client_order_id'] != identity or original['trading_pair'] != order['symbol']
                    or original['position'] != order['position']
                    or decimal(original['amount']) != decimal(order['amount']) or decimal(original['price']) != decimal(order['price'])
                    or decimal(order['amount']) <= 0 or decimal(order['price']) <= 0
                    or decimal(original['executed_amount_base']) != 0 or decimal(original['executed_amount_quote']) != 0
                    or original['order_fills']
                    or receipt.get('code') != '0' or receipt.get('http_status') != 200
                    or (receipt.get('order') or {}).get('sCode') != '0'
                    or receipt['order'].get('ordId') != order['exchange_order_id']
                    or receipt['order'].get('clOrdId') != identity):
                return None
            if tracked is not None and (
                    tracker_row['config_file_path'] != state['config_file_path'] or tracker_row['market'] != order['market']
                    or tracked.exchange_order_id != order['exchange_order_id']
                    or tracked.trade_type.name != side or tracked.position.name != original['position']
                    or tracked.trading_pair != order['symbol'] or tracked.order_type.name != order['order_type']
                    or tracked.amount != decimal(order['amount']) or tracked.price != decimal(order['price'])
                    or tracked.executed_amount_base != 0 or tracked.executed_amount_quote != 0 or tracked.order_fills):
                return None
            if connection.scalar(select(exists().where(TradeFill.order_id == identity))):
                return None
            allowed = ('Pending' + side.title(), created)
            if already_canceled:
                allowed += ('OrderCancelled',)
                cancellation = exists().where(OrderStatus.order_id == identity, OrderStatus.status == 'OrderCancelled')
                if not connection.scalar(select(cancellation)):
                    return None
            if connection.scalar(select(exists().where(OrderStatus.order_id == identity, OrderStatus.status.notin_(allowed)))):
                return None
            candidate = dict(id=identity, connector=order['market'], pair=order['symbol'], side=side,
                             position=order['position'], amount=str(order['amount']), price=str(order['price']),
                             exchange_order_id=order['exchange_order_id'], creation_timestamp=order['creation_timestamp'],
                             last_update_timestamp=order['last_update_timestamp'], last_status=order['last_status'],
                             market_state_id=tracker_row['id'] if tracker_row is not None else None,
                             tracker_digest=digest(raw) if tracker_row is not None else None, credential_fingerprint=credential)
            if already_canceled:
                candidate['attempt_state'] = 'uncertain'
            result.append(candidate)
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError, RecoveryBlocked):
        return None
    return result if set(live) == {r['id'] for r in result if r['id'] not in uncertain_ids} else None


def apply_changes(connection, snapshot, changes):
    """Caller holds the stopped proof/authority locks and owns the transaction."""
    from hummingbot.core.recovery_terminal import validate_changes
    validate_changes(snapshot, changes)
    by_id = {row['id']: row for row in snapshot.get('terminal_orders', [])}
    trackers = {}
    for change in changes:
        candidate = by_id[change['id']]
        identity, key = candidate['id'], candidate['market_state_id']
        if key is not None:
            if key not in trackers:
                row = connection.execute(select(MarketState).where(MarketState.id == key)).mappings().one()
                trackers[key] = dict(row['saved_state'])
            if digest(trackers[key].get(identity)) != candidate['tracker_digest']:
                raise RecoveryBlocked('recovery_state_changed')
            trackers[key].pop(identity)
        predicates = (
            Order.id == identity, Order.creation_pending.is_(candidate.get('attempt_state') == 'prepared'),
            Order.exchange_order_id == candidate['exchange_order_id'], Order.last_status == candidate['last_status'],
            Order.last_update_timestamp == candidate['last_update_timestamp'])
        if candidate['last_status'] == 'OrderCancelled':
            # Keep the original local cancellation time and its existing history.
            order_matches = connection.scalar(select(Order.id).where(*predicates).with_for_update()) is not None
        else:
            status = change['after']['status']
            order_matches = connection.execute(update(Order).where(*predicates).values(
                creation_pending=False, last_status=status, last_update_timestamp=change['terminal_timestamp'])).rowcount == 1
        attempt = connection.execute(update(SubmissionAttempt).where(
            SubmissionAttempt.order_id == identity,
            SubmissionAttempt.state == change['before']['attempt_state']).values(state=change['after']['attempt_state']))
        if not order_matches or attempt.rowcount != 1:
            raise RecoveryBlocked('recovery_state_changed')
        if candidate['last_status'] != 'OrderCancelled':
            connection.execute(OrderStatus.__table__.insert().values(order_id=identity, status=change['after']['status'],
                                                                     timestamp=change['terminal_timestamp']))
    for key, saved in trackers.items():
        connection.execute(update(MarketState).where(MarketState.id == key).values(saved_state=saved))
