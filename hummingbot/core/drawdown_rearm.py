"""Explicitly reviewed re-arm of a stopped Demo drawdown breach."""
from copy import deepcopy
from decimal import Decimal

from hummingbot.connector.okx_environment import OKXEnvironment
from hummingbot.core.halt_diagnostics import halt_cause
from hummingbot.core.mm_drawdown import checkpoint_drawdown_status
from hummingbot.core.recovery import RecoveryBlocked, decimal, recovery_blockers

CHECK = 'drawdown_rearm_check'
REARM = 'drawdown_rearm'
ACTIONS = (CHECK, REARM)
CONFIG = 'life_mm_profiles.yaml'
BOOK_PATH = '/api/v5/market/books'
FINAL_MARKS_TIMEOUT_SECONDS = 9
FINAL_MARKS_WORKER_TIMEOUT_SECONDS = FINAL_MARKS_TIMEOUT_SECONDS + 1
BREACH_REASONS = frozenset({'drawdown_controller_limit', 'drawdown_global_limit'})
CONTROLLER_LIMIT = 'max_controller_drawdown_quote'


def blockers(state):
    from hummingbot.core.mm_session import MMSession

    if OKXEnvironment.load().mode != 'demo':
        return ['drawdown_rearm_demo_only']
    recovery = state.get('recovery_state') or {}
    if state.get('desired_state') != 'stopped':
        return ['recovery_stop_required']
    session = state.get('mm_session') or {}
    status = state.get('status') or {}
    if (session.get('status') not in ('stopped', 'expired') or status.get('running') is not False
            or status.get('phase') not in ('halted', 'recovery_checking', 'recovering')
            or recovery.get('runtime_active') or recovery.get('shutdown_incomplete')
            or (recovery.get('automatic_recovery') or {}).get('phase') not in (None, 'idle')):
        return ['recovery_stop_incomplete']
    cause = halt_cause(recovery) or {}
    if (state.get('config_type') != 'mm-session' or state.get('config_file_path') != CONFIG
            or recovery.get('halt') is not True or recovery.get('halt_kind') != 'manual'
            or cause.get('current_reason_code') not in BREACH_REASONS
            or cause.get('reason_code') != cause.get('current_reason_code')
            or cause.get('evidence_source') != 'persisted'):
        return ['drawdown_rearm_scope']
    try:
        checkpoint = recovery['strategy_checkpoints'][CONFIG]
        policy = checkpoint['mm_drawdown_policy']
        breach = checkpoint['mm_drawdown_breach']
        view = checkpoint_drawdown_status(checkpoint)
        catalogue = MMSession.model_validate(session).catalogue
        if (policy != catalogue.drawdown_policy() or not view or view['reason_code'] == 'drawdown_checkpoint_invalid'
                or checkpoint['_is_stop_triggered'] is not True
                or set(checkpoint['drawdown_exited_controllers']) != set(policy['scope'])
                or breach['reason_code'] != cause['reason_code']
                or (breach['reason_code'] == 'drawdown_controller_limit'
                    and (breach.get('controller_id') not in policy['scope'] or policy['max_controller_drawdown_quote'] is None))
                or (breach['reason_code'] == 'drawdown_global_limit' and policy['max_global_drawdown_quote'] is None)):
            return ['recovery_checkpoint_invalid']
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
        return ['recovery_checkpoint_invalid']
    # Evaluate every other recovery fence after isolating the one reviewed latch.
    projected = clear_breach(recovery)
    projected.update(halt=True, reason='Trading/recorder health requires reconciliation.')
    return recovery_blockers({**state, 'recovery_state': projected})


def policy_change(state, payload):
    if 'expected_catalogue_hash' not in payload:
        return None
    current = state['recovery_state']['strategy_checkpoints'][CONFIG]['mm_drawdown_policy']
    deployed = payload.get('deployed_drawdown_policy') or {}
    limit = deployed.get(CONTROLLER_LIMIT)
    if (current.get(CONTROLLER_LIMIT) is None or limit is None
            or {**current, CONTROLLER_LIMIT: limit} != deployed
            or decimal(limit) <= 0):
        raise RecoveryBlocked('drawdown_rearm_policy_scope')
    return dict(previous_controller_limit_quote=current[CONTROLLER_LIMIT],
                controller_limit_quote=limit, catalogue_hash=payload['expected_catalogue_hash'])


def clear_breach(recovery, *, change=None):
    recovery = deepcopy(recovery)
    checkpoint = recovery['strategy_checkpoints'][CONFIG]
    checkpoint.update(_is_stop_triggered=False, drawdown_exited_controllers=[], mm_drawdown_breach=None)
    if change is not None:
        checkpoint['mm_drawdown_policy'][CONTROLLER_LIMIT] = change['controller_limit_quote']
    for key in ('halt', 'halt_kind', 'halt_diagnostic', 'reason'):
        recovery.pop(key, None)
    return recovery


def markets_for_marks(snapshot):
    return {row['controller_id']: (row['connector_name'], row['trading_pair'])
            for row in snapshot['positions'] if decimal(row['amount'])}


def book_mark(response):
    try:
        if str(response['code']) != '0' or len(response['data']) != 1:
            raise ValueError('Missing book')
        book = response['data'][0]
        bid, ask = book['bids'][0], book['asks'][0]
        bid_price, ask_price = decimal(bid[0]), decimal(ask[0])
        if not 0 < bid_price < ask_price or min(decimal(bid[1]), decimal(ask[1])) <= 0:
            raise ValueError('Invalid book')
        stamp = int(book['ts'])
        return (bid_price + ask_price) / 2, stamp
    except (ArithmeticError, IndexError, KeyError, TypeError, ValueError, RecoveryBlocked):
        raise RecoveryBlocked('drawdown_rearm_valuation_unavailable') from None


def valuation(snapshot, marks, database_now):
    from hummingbot.core.mm_session import MMSession

    state = snapshot['state']
    checkpoint = state['recovery_state']['strategy_checkpoints'][CONFIG]
    policy = checkpoint['mm_drawdown_policy']
    catalogue = MMSession.model_validate(state['mm_session']).catalogue
    age_ms = min(market.max_data_age_seconds for market in catalogue.markets.values()) * 1000
    now_ms = int(database_now.timestamp() * 1000)
    if (set(marks) != set(markets_for_marks(snapshot))
            or any(not -1000 <= now_ms - stamp <= age_ms for _, stamp in marks.values())):
        raise RecoveryBlocked('drawdown_rearm_valuation_unavailable')
    realized = {identity: decimal(snapshot['drawdown_basis'][identity]) for identity in policy['scope']}
    unrealized = dict.fromkeys(realized, Decimal(0))
    for row in snapshot['positions']:
        identity, amount = row['controller_id'], decimal(row['amount'])
        realized[identity] += decimal(row['realized_pnl_quote'])
        realized[identity] -= decimal(row['cum_fees_quote'])
        if amount:
            mark, _ = marks[identity]
            direction = 1 if row['side'] == 'BUY' else -1
            unrealized[identity] += direction * amount * (mark - decimal(row['breakeven_price']))
    pnl = {identity: unrealized[identity] + value for identity, value in realized.items()}

    def metric(value, peak, limit):
        peak, limit = decimal(peak), decimal(limit) if limit is not None else None
        return dict(pnl_quote=str(value), peak_quote=str(peak), drawdown_quote=str(max(Decimal(0), peak - value)),
                    limit_quote=str(limit) if limit is not None else None,
                    within_limit=limit is None or peak - value < limit)

    change = snapshot.get('drawdown_policy_change')
    controller_limit = change['controller_limit_quote'] if change is not None else policy[CONTROLLER_LIMIT]
    controllers = {identity: metric(value, checkpoint['max_pnl_by_controller'][identity], controller_limit)
                   for identity, value in pnl.items()}
    global_value = metric(sum(pnl.values(), Decimal(0)), checkpoint['max_global_pnl'], policy['max_global_drawdown_quote'])
    return dict(controllers=controllers, global_drawdown=global_value,
                marks={identity: dict(mid_price=str(price), timestamp_ms=stamp) for identity, (price, stamp) in marks.items()},
                within_limits=global_value['within_limit'] and all(value['within_limit'] for value in controllers.values()))
