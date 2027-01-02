"""Operator presentation of sampled quotes and the last actual proposal evaluation."""
import math
import re
from decimal import Decimal

from hummingbot.core.mm_readiness import MM_READINESS_REASONS, PENDING_QUOTE_REASONS

REASONS = {
    'insufficient_quote_balance': 'Available USDT does not cover the proposed order. Check balances and open-order reservations.',
    'insufficient_base_balance': 'Available token balance does not cover the proposed sell. Check balances and open-order reservations.',
    'inventory_limit': 'The configured exposure or inventory limit blocks new orders. Review exposure and managed limits.',
    'perpetual_mark_price_unavailable': 'A fresh OKX mark price is required to size new perpetual exposure.',
    'spot_outflow_blocked': 'The spending guard did not approve this BUY. Check the spending-policy status.',
    'spot_outflow_limit': 'The remaining spending allowance is too small for the proposed BUY.',
    'spot_outflow_reconciling': 'BUY is waiting for existing order and fill evidence to be reconciled.',
    'spot_outflow_projection_catching_up': 'BUY is waiting for the spending-window calculation to catch up.',
    'spot_outflow_unavailable': 'BUY spending allowance cannot currently be verified.',
    'uncertain_reservation_limit': 'Spot SELL is waiting for order reservations to fall within the recovery limits.',
    'uncertain_fee_unavailable': 'Spot SELL is waiting for verified fees on the proposed or outstanding orders.',
    'uncertain_balance_unavailable': 'Spot SELL is waiting for a fresh cash balance from OKX.',
    'uncertain_base_reserved': 'Available tokens after reservations do not cover the proposed Spot SELL and fees.',
    'uncertain_order_risk_paused': 'This side is paused while the bot verifies an unresolved exchange order.',
    'allocation_limit': 'The configured quote allocation is already reserved.',
    'inventory_skew_buy_suppressed': 'Spot BUY is paused at the upper inventory skew boundary.',
    'inventory_skew_buy_below_minimum': 'The Spot BUY size after inventory skew is below the exchange minimum.',
    'inventory_skew_sell_suppressed': 'Spot SELL is paused at the lower inventory skew boundary.',
    'inventory_skew_sell_below_minimum': 'The Spot SELL size after inventory skew is below the exchange minimum.',
    'order_size_rejected': 'The rounded order did not pass size or allocation checks.',
    'quote_price_rejected': 'The proposed price does not pass the configured price checks.',
    'exchange_price_limit': 'OKX rejected this price. Quoting resumes on a new tick or when the retry interval expires.',
    'level_price_occupied': 'Another order on this side already uses this price. The level waits for a free tick.',
    'spread_policy_rejected': 'The proposed order does not pass the configured spread checks.',
    'spread_policy_unavailable': 'Required spread information is unavailable.',
    'volatility_paused': 'Volatility exceeded the configured limit. Wait for fresh data and automatic recovery; do not restart to bypass it.',
    'volatility_checkpoint_pending': 'Recovery state is awaiting durable confirmation. Wait; contact support if this persists.',
    'candles_unavailable': 'Recent completed candles are unavailable. The configured fallback or wait policy applies.',
    'active_executor': 'An existing order task is handling this price level.',
    'cooldown': 'The configured cooldown is still active.',
    'cancel_capacity_wait': 'Additional price levels are waiting for OKX cancellation capacity to recover.',
    'wallet_requote_wait': 'The controller is restoring price levels gradually after a balance recheck.',
    'entry_fill_pending': 'Waiting for the account balance or position to reflect a recent fill.',
    'account_balance_unavailable': 'Available account balances cannot be confirmed.',
    'proposal_evaluation_unavailable': 'The latest proposal could not be evaluated.',
    'session_not_admitted': 'The session is waiting for trading admission.',
    'market_data_unavailable': 'Required market data is unavailable.',
    'controller_unavailable': 'The controller needs technical review.',
    'readiness_unavailable': 'Required trading conditions are not ready.',
    'quote_reason_unavailable': 'No recent proposal reason is available. Check order and service details.',
    'proposal_pending_confirmation': 'A proposed order is awaiting runtime or exchange confirmation.',
    'reduction_basis_unavailable': 'Verified remaining position cost is unavailable; this side cannot fall back to opening.',
    'reduction_position_unavailable': 'Fresh cross-margin hedge positions cannot be confirmed.',
    'reduction_fee_unavailable': 'The authenticated closing-fee observation is unavailable or expired.',
    'reduction_ownership_unavailable': 'No overlapping venue and bot-owned quantity is available to close.',
    'reduction_reserved': 'Existing closing orders still reserve this position; wait for terminal financial confirmation.',
    'reduction_reservation_limit': 'The bounded closing-reservation scope is full.',
    'reduction_runtime_conflict': 'Closing authority conflicts with the current session or resident order state.',
    'reduction_dust': 'The reducible quantity is below the instrument minimum; no market fallback is enabled.',
    'reduction_price_not_profitable': 'No permitted maker price currently covers allocated opening fees and closing fees.',
    'reduction_price_rejected': 'The closing maker price does not pass the current price/spread guards.',
    'reduction_authority_unavailable': 'The native closing-order authority cannot be confirmed.',
    'reduction_market_not_ready': 'The closing quote is waiting for current session and market readiness.',
    'reduction_identity_mismatch': 'The proposed closing order differs from its reviewed immutable identity.',
    'reduction_effect_changed': 'The current position requires a different order effect; wait for a new proposal.',
    'reduction_quantity_unavailable': 'The original closing quantity is no longer available; cancel and re-evaluate.',
    'reduction_fee_balance_unavailable': 'Available USDT does not cover reserved and proposed closing fees.',
}


# A fill awaiting account proof is operationally pending. Coverage remains unverified.
_PENDING_ACTIVITY = PENDING_QUOTE_REASONS | {'entry_fill_pending'}


def skew_sizing(proposal, side):
    """Validate the bounded decimal evidence before displaying or crediting a policy wait."""
    by_side = proposal.get('skew_sizing')
    raw = by_side.get(side) if isinstance(by_side, dict) else None
    if not isinstance(raw, dict):
        return None
    keys = ('budget_quote', 'minimum_quote', 'minimum_base', 'price')
    if any(not isinstance(raw.get(k), str) or len(raw[k]) > 80 for k in keys):
        return None
    try:
        budget, cost, minimum, price = values = tuple(Decimal(raw[k]) for k in keys)
        if (all(value.is_finite() for value in values) and budget >= 0 and min(cost, minimum, price) > 0
                and cost == minimum * price):
            return dict(zip(keys, values))
    except ArithmeticError:
        pass
    return None


def wait_diagnosis(observation, side, codes, *, proposal, fresh, previous, delta, continuous, warning_seconds):
    """Describe local evidence, never transport admission or a guessed root cause."""
    pending = (observation.get('pending_orders') or {}).get(side, {})
    guidance = {
        'cancel_confirmation': 'Wait for cancellation confirmation; contact support if it persists.',
        'submission_pending': 'Wait for order confirmation. A pending order may still be waiting to be sent.',
        'executor_report': 'Wait for order processing to report progress; check service status if it persists.',
        'executor_activity': 'Check the existing order task; contact support if progress does not resume.',
        'cooldown': 'Wait for the configured cooldown to finish.',
        'proposal_confirmation': 'Check orders and service status; a suggested order may not yet be accepted.',
        'unknown': 'Check service status and order details; contact support if the reason is still unavailable.',
    }
    if pending.get('cancel_confirmation', 0) > 0:
        stage, source = 'cancel_confirmation', 'order_tracker'
    elif pending.get('submission_pending', 0) > 0:
        stage, source = 'submission_pending', 'order_tracker'
    elif set(codes) - PENDING_QUOTE_REASONS - {'quote_reason_unavailable'}:
        stage, source = 'trading_conditions', 'controller_observation'
    elif observation.get('awaiting_executor_report') is True:
        stage, source = 'executor_report', 'executor_event'
    elif {'cooldown', 'wallet_requote_wait', 'cancel_capacity_wait'}.intersection(codes):
        stage, source = 'cooldown', 'controller_observation'
    elif 'active_executor' in codes:
        stage, source = 'executor_activity', 'controller_observation'
    elif 'proposal_pending_confirmation' in codes:
        stage, source = 'proposal_confirmation', 'controller_observation'
    else:
        stage, source = 'unknown', 'unavailable'
    prior = (previous or {}).get('diagnosis') or {}
    seconds = prior.get('observed_seconds', 0)
    same = prior.get('stage') == stage and (previous or {}).get('reason_codes') == codes
    seconds = (seconds + delta if continuous and 0 < delta <= 5 and same
               and isinstance(seconds, (int, float)) and not isinstance(seconds, bool)
               and math.isfinite(seconds) and seconds >= 0 else 0)
    if not math.isfinite(seconds):
        seconds = 0
    if stage == 'trading_conditions':
        if 'entry_fill_pending' in codes:
            action = REASONS['entry_fill_pending']
        elif set(codes) & {'insufficient_quote_balance', 'insufficient_base_balance', 'account_balance_unavailable'}:
            action = 'Check available balances and open-order reservations.'
        elif skew := next((code for code in codes if code.startswith('inventory_skew_') and code in REASONS), None):
            action = REASONS[skew]
        elif set(codes) & {'inventory_limit', 'allocation_limit', 'spot_outflow_limit', 'spot_outflow_blocked'}:
            action = 'Review exposure and configured limits; do not reset protective state to bypass them.'
        else:
            action = 'Check the reported trading condition and service incidents; contact support if unresolved.'
    else:
        action = guidance[stage]
        if stage == 'cooldown':
            action = next((REASONS[code] for code in ('cancel_capacity_wait', 'wallet_requote_wait') if code in codes), action)
    if stage not in ('trading_conditions', 'cooldown') and warning_seconds > 0 and seconds >= warning_seconds:
        action = 'Contact support with service incidents and order details; this observed wait exceeded the warning interval.'
    error = proposal.get('error_type') if fresh and 'proposal_evaluation_unavailable' in codes else None
    error = error if isinstance(error, str) and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,79}', error) else None
    result = dict(stage=stage, source=source, observed_seconds=seconds, next_action=action, error_type=error)
    if fresh and stage == 'trading_conditions' and any(code.startswith(f'inventory_skew_{side.lower()}_') for code in codes):
        if sizing := skew_sizing(proposal, side):
            result['skew_sizing'] = {key: str(value) for key, value in sizing.items()}
    return result


def unavailable_activity(warning_seconds, *, observed_at=None):
    return dict(state='unavailable', label='Order status unavailable', detail='Current working orders cannot be confirmed.',
                fill_observation='unavailable', fill_observation_basis='current_working_orders',
                no_quote_seconds=None, warning_after_seconds=warning_seconds, warning_active=False,
                proposal_observed_at=observed_at,
                sides={side: dict(state='unavailable', order_count=None, proposed_count=None,
                                  pending_create_count=None, pending_cancel_count=None,
                                  reason_codes=['quote_observation_unavailable'], detail='Current working orders cannot be confirmed.',
                                  diagnosis=None)
                       for side in ('BUY', 'SELL')})


def quote_activity(observation, *, now, previous, delta, continuous, monitoring, warning_seconds):
    proposal = observation.get('proposal')
    proposal = proposal if isinstance(proposal, dict) else {}
    stamp = proposal.get('observed_at')
    fresh = isinstance(stamp, (float, int)) and math.isfinite(stamp) and 0 <= now - stamp <= 5
    if not observation.get('valid'):
        return unavailable_activity(warning_seconds, observed_at=stamp if fresh else None)
    counts = {'BUY': observation.get('buy_order_count', len(observation.get('bid_ids', []))),
              'SELL': observation.get('sell_order_count', len(observation.get('ask_ids', [])))}
    pending_orders = observation.get('pending_orders')
    sides = {}
    for side, count in counts.items():
        codes = (proposal.get('reasons', {}).get(side) or []) if fresh else []
        readiness = str(observation.get('reason_code') or '').split(':', 1)[0]
        if not observation.get('eligible') and readiness in MM_READINESS_REASONS:
            codes = [readiness]
        codes = list(dict.fromkeys(code for code in codes if code in REASONS or code in MM_READINESS_REASONS))
        proposed = proposal.get('proposed', {}).get(side, 0) if fresh else None
        if count:
            state, detail = 'working', 'Acknowledged working orders are present.'
        elif not monitoring:
            state, detail = 'idle', 'The session is not actively quoting.'
        else:
            if not codes:
                codes = ['proposal_pending_confirmation' if proposed else 'quote_reason_unavailable']
            state = 'pending' if set(codes) <= _PENDING_ACTIVITY else 'blocked'
            detail = ' '.join(REASONS.get(code, 'Waiting for required market data or guard conditions.') for code in codes)
        diagnosis = None
        if monitoring and not count:
            previous_side = ((previous or {}).get('quote_activity') or {}).get('sides', {}).get(side)
            diagnosis = wait_diagnosis(observation, side, codes, proposal=proposal, fresh=fresh,
                                       previous=previous_side, delta=delta, continuous=continuous,
                                       warning_seconds=warning_seconds)
        pending = pending_orders.get(side) if isinstance(pending_orders, dict) else None
        sides[side] = dict(state=state, order_count=count, proposed_count=proposed,
                           pending_create_count=pending.get('submission_pending') if isinstance(pending, dict) else None,
                           pending_cancel_count=pending.get('cancel_confirmation') if isinstance(pending, dict) else None,
                           reason_codes=codes, detail=detail,
                           diagnosis=diagnosis)
    working = sum(counts.values())
    prior = (previous or {}).get('quote_activity') or {}
    duration = (prior.get('no_quote_seconds') or 0) + delta if continuous and prior.get('state') == 'no_quotes' else 0
    duration = duration if monitoring and not working else 0
    warning = monitoring and not working and warning_seconds > 0 and duration >= warning_seconds
    fills = observation.get('working_orders_with_fills')
    fill_state = ('unavailable' if fills is None else 'fills_on_working_orders' if fills else
                  'no_fills_on_working_orders') if working else 'not_applicable'
    if not monitoring:
        state, label, detail = 'idle', 'Session is not placing orders', 'Check outstanding orders and positions separately.'
    elif not working:
        state, label, detail = 'no_quotes', 'No working orders observed', 'Check the BUY and SELL reasons for this market.'
    elif all(counts.values()):
        state, label, detail = 'orders_working', 'Orders working', 'Working buy and sell orders are present.'
    else:
        state, label, detail = 'one_sided', 'Orders working on one side', 'Check the side without working orders.'
    if working and fill_state == 'no_fills_on_working_orders':
        detail += ' Current working orders have no observed fills.'
    return dict(state=state, label=label, detail=detail, sides=sides,
                fill_observation=fill_state, fill_observation_basis='current_working_orders',
                no_quote_seconds=duration, warning_after_seconds=warning_seconds, warning_active=bool(warning),
                proposal_observed_at=stamp if isinstance(stamp, (float, int)) and math.isfinite(stamp) else None)
