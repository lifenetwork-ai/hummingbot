"""Conservative recovery proofs over immutable fills; no exchange or DB writes."""
import asyncio
import hashlib
import json
import re
from collections import defaultdict
from copy import deepcopy
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace

from hummingbot.core.halt_diagnostics import UNSENT_INTENT_HALT, halt_cause, is_risk_halt
from hummingbot.core.position_scope import managed_position_key, position_key
from hummingbot.core.utils.read_retry import retry_after, transient_read

MAX_FILLS = 2000
MAX_ORDERS = 5000
PROOF_TTL_SECONDS = 300
RECOVERY_TIMEOUT_SECONDS = 120
MAX_UNCERTAIN_REVIEW_ORDERS = 8
CLIENT_ORDER_ID_PATTERN = r'^[a-zA-Z0-9]{1,32}$'
TECHNICAL_HALTS = frozenset({
    'A required runtime task failed; inspect service availability status.',
    'Trading/recorder health requires reconciliation.',
    'Strategy initialization/reconciliation failed; inspect sanitized logs.',
    'A previous process has unresolved exchange effects; reconcile and verify it is stopped.',
    'Exchange reconciliation did not complete; new risk remains blocked.',
    'An order submission has an unresolved outcome; no automatic resubmission is allowed.',
    'An order submission did not finish with a durable acknowledgment.',
    'Automatic recovery evidence conflicts with its durable account/financial scope.',
    UNSENT_INTENT_HALT,
})
FINANCIAL_FIELDS = ('amount', 'volume_traded_quote', 'breakeven_price', 'realized_pnl_quote', 'cum_fees_quote')


class RecoveryBlocked(RuntimeError):
    """Only fixed codes cross the operation boundary; driver details stay private."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def retryable_venue_read(error):
    """Only temporary failures of a read-only venue request allow a retry."""
    from hummingbot.connector.credential_adapters import CredentialAdapterError

    return (transient_read(error)
            or isinstance(error, CredentialAdapterError) and error.status == 503
            or isinstance(error, RecoveryBlocked) and error.code == 'recovery_exchange_unavailable')


async def gather_venue_proof_reads(*reads):
    """Let temporary GET failures wait for definitive proof from the same batch."""

    async def read_or_retryable_error(read):
        try:
            return await read
        except Exception as error:
            if not retryable_venue_read(error):
                raise
            return error

    tasks = [asyncio.create_task(read_or_retryable_error(read)) for read in reads]
    try:
        results = await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    errors = [result for result in results if isinstance(result, Exception)]
    if errors:
        raise max(errors, key=retry_after)
    return results


async def gather_venue_proof_batches(items, verify, *, concurrency):
    results = []
    for offset in range(0, len(items), concurrency):
        results.extend(await gather_venue_proof_reads(*(verify(item) for item in items[offset:offset + concurrency])))
    return results


def uncertain_order_ids(payload):
    single = payload.get('uncertain_order_id')
    batch = payload.get('uncertain_order_ids')
    if batch is None:
        return (single,) if single is not None else ()
    if (single is not None or not isinstance(batch, (list, tuple)) or not 2 <= len(batch) <= MAX_UNCERTAIN_REVIEW_ORDERS
            or any(not isinstance(identity, str) or not re.fullmatch(CLIENT_ORDER_ID_PATTERN, identity) for identity in batch)
            or len(set(batch)) != len(batch)):
        raise ValueError('Review either one client order ID or a complete batch of distinct client order IDs.')
    return tuple(sorted(batch))


def decimal(value):
    try:
        result = Decimal(str(value))
        if result.is_finite():
            return result
    except (InvalidOperation, ValueError, TypeError):
        pass
    raise RecoveryBlocked('recovery_financial_data_invalid')


def is_unacknowledged_order(raw, *, allow_pending_cancel=False, identity=None):
    """Only the tracker may contain a local cancel after the original intent.

    Check the serialized fields before restoring or binding an exchange ID.
    Even a zero-fill venue observation can contradict the proposed history.
    """
    from hummingbot.core.data_type.in_flight_order import OrderState

    if not isinstance(raw, dict) or (identity is not None and raw.get('client_order_id') != identity):
        return False
    state = str(raw['last_state'])
    return ((state == str(OrderState.PENDING_CREATE.value)
             or allow_pending_cancel and state == str(OrderState.PENDING_CANCEL.value))
            and raw['exchange_order_id'] is None and raw['order_fills'] == {}
            and decimal(raw['executed_amount_base']) == 0 and decimal(raw['executed_amount_quote']) == 0
            and 'okx_order_evidence' not in raw and not raw.get('managed_terminal_proved')
            and not raw.get('last_venue_update_ms'))


def supports_halted_order_review(state, identities):
    """Permit review for a stopped rollover's retained Spot order or complete isolated batch."""
    recovery = state.get('recovery_state') or {}
    session = state.get('mm_session') or {}
    status = state.get('status') or {}
    if (not identities or state.get('config_type') != 'mm-session'
            or state.get('desired_state') != 'stopped' or not isinstance(session, dict)
            or session.get('status') not in ('stopped', 'expired')
            or not isinstance(recovery, dict)
            or not isinstance(status, dict) or status.get('running') is not False
            or status.get('phase') not in ('halted', 'recovery_checking', 'recovering')
            or recovery.get('halt') is not True or recovery.get('halt_kind') != 'manual'
            or recovery.get('shutdown_incomplete') is not True):
        return False
    automatic = recovery.get('automatic_recovery')
    if (not isinstance(automatic, dict) or automatic.get('order_id') not in identities
            or automatic.get('reason_code') != 'uncertain_effects_retained'
            or automatic.get('cold_recovery_supported') is not True):
        return False
    phase = automatic.get('phase')
    isolated = automatic.get('isolated') is True
    if isolated:
        if phase not in ('settled_stopped', 'bootstrapping_recovery') or automatic.get('quarantined_orders') != len(identities):
            return False
    elif len(identities) != 1 or phase != 'settled_stopped':
        return False
    cause = halt_cause(recovery)
    return (cause['evidence_source'] == 'persisted' and cause['reason_code'] == 'exchange_reconciliation_incomplete'
            and cause['current_reason_code'] in ('exchange_reconciliation_incomplete', 'strategy_reconciliation_failed'))


def supports_failed_start_order_review(state, identities):
    """Permit a proof attempt after an unstarted replacement hit a technical HALT."""
    recovery = state.get('recovery_state') or {}
    session = state.get('mm_session') or {}
    status = state.get('status') or {}
    if not all(isinstance(value, dict) for value in (recovery, session, status)):
        return False
    automatic = recovery.get('automatic_recovery') or {}
    if (not isinstance(automatic, dict) or len(identities) != 1 or state.get('config_type') != 'mm-session'
            or state.get('desired_state') != 'stopped' or session.get('status') != 'stopped'
            or session.get('started_at') is not None or session.get('step_index') != 0
            or status.get('running') is not False or status.get('phase') not in ('halted', 'recovery_checking', 'recovering')
            or recovery.get('halt') is not True or recovery.get('halt_kind') != 'manual'
            or automatic.get('phase') != 'bootstrapping_recovery' or automatic.get('reason_code') != 'owner_handover'
            or automatic.get('cold_recovery_supported') is not True or automatic.get('order_id') is not None):
        return False
    cause = halt_cause(recovery)
    return (cause['evidence_source'] == 'persisted'
            and cause['reason_code'] == cause['current_reason_code'] == 'strategy_reconciliation_failed')


def bootstrap_order_review(recovery):
    automatic = recovery.get('automatic_recovery') or {}
    if not isinstance(automatic, dict):
        return None
    order_id = automatic.get('order_id')
    if (automatic.get('phase') == 'bootstrapping_recovery'
            and automatic.get('reason_code') == 'order_not_found_inconclusive'
            and automatic.get('operator_required') is True and automatic.get('cold_recovery_supported') is True
            and isinstance(order_id, str) and order_id
            and not any(recovery.get(key) for key in ('halt', 'pending_mutations', 'mm_profile_switch',
                                                      'recovery_operation', 'credential_operation'))):
        return order_id
    return None


def recovery_blockers(state, *, uncertain_order=False, uncertain_ids=()):
    reasons = []
    if state.get('desired_state') != 'stopped':
        reasons.append('recovery_stop_required')
    if state.get('acknowledged_version') != state.get('control_version'):
        reasons.append('recovery_stop_incomplete')
    recovery = state.get('recovery_state')
    if not isinstance(recovery, dict):
        return reasons + ['recovery_checkpoint_invalid']
    uncertain_order = uncertain_order or bool(uncertain_ids)
    if uncertain_order:
        technical_review = (supports_halted_order_review(state, uncertain_ids)
                            or supports_failed_start_order_review(state, uncertain_ids))
        if not technical_review and (recovery.get('halt') or recovery.get('reason') or recovery.get('shutdown_incomplete')):
            reasons.append('recovery_uncertain_order_scope')
        if not technical_review and recovery.get('runtime_active'):
            reasons.append('recovery_stop_incomplete')
    elif recovery.get('halt') is not True:
        reasons.append('recovery_not_halted')
    if recovery.get('pending_mutations'):
        reasons.append('recovery_pending_mutations')
    if recovery.get('credential_operation'):
        reasons.append('credential_operation_in_progress')
    if recovery.get('spot_outflow') is not None:
        try:
            from hummingbot.core.spot_outflow_guard import checkpoint_outflow_status
            checkpoint_outflow_status(recovery['spot_outflow'])
        except (ValueError, TypeError, KeyError, ArithmeticError):
            reasons.append('recovery_checkpoint_invalid')
    checkpoints = recovery.get('strategy_checkpoints', {})
    if not isinstance(checkpoints, dict):
        reasons.append('recovery_checkpoint_invalid')
    else:
        for checkpoint in checkpoints.values():
            if not isinstance(checkpoint, dict):
                reasons.append('recovery_checkpoint_invalid')
                continue
            if '_is_stop_triggered' in checkpoint and type(checkpoint['_is_stop_triggered']) is not bool:
                reasons.append('recovery_checkpoint_invalid')
            if checkpoint.get('_is_stop_triggered') is True or checkpoint.get('mm_drawdown_breach') or checkpoint.get('drawdown_exited_controllers'):
                reasons.append('recovery_risk_stop')
            try:
                if 'mm_drawdown_policy' in checkpoint:
                    from hummingbot.core.mm_drawdown import checkpoint_drawdown_status
                    view = checkpoint_drawdown_status(checkpoint)
                    # A valid retained breach requires operator review, not checkpoint repair.
                    # Its risk-stop blocker above still prevents technical recovery from resetting it.
                    if view is None or view['reason_code'] == 'drawdown_checkpoint_invalid':
                        reasons.append('recovery_checkpoint_invalid')
                if 'max_global_pnl' in checkpoint:
                    if decimal(checkpoint['max_global_pnl']) < 0:
                        raise RecoveryBlocked('recovery_checkpoint_invalid')
                peaks = checkpoint.get('max_pnl_by_controller', {})
                if not isinstance(peaks, dict):
                    raise RecoveryBlocked('recovery_checkpoint_invalid')
                for peak in peaks.values():
                    if decimal(peak) < 0:
                        raise RecoveryBlocked('recovery_checkpoint_invalid')
            except RecoveryBlocked:
                reasons.append('recovery_checkpoint_invalid')
    defense = recovery.get('volatility_defense', {})
    if not isinstance(defense, dict):
        reasons.append('recovery_checkpoint_invalid')
    elif defense.get('pauses'):
        reasons.append('recovery_risk_stop')
    reason = recovery.get('reason')
    if is_risk_halt(reason) or (halt_cause(recovery) or {}).get('category') == 'risk':
        reasons.append('recovery_risk_stop')
    elif (not uncertain_order or reason) and (not isinstance(reason, str) or reason not in TECHNICAL_HALTS):
        reasons.append('recovery_reason_unsupported')
    return sorted(set(reasons))


def fingerprint(snapshot):
    data = {key: snapshot.get(key, []) for key in ('orders', 'fills', 'positions', 'bindings')}
    state = snapshot['state']
    for key in ('mode', 'checkpoint', 'ledger_hash', 'pending_intents', 'terminal_orders', 'uncertain_order', 'uncertain_orders',
                'pending_fill_transfers', 'pending_fill_plan', 'drawdown_basis', 'drawdown_policy_change'):
        if key in snapshot:
            data[key] = snapshot[key]
    data['state'] = {key: state.get(key) for key in (
        'desired_state', 'control_version', 'acknowledged_version', 'owner_uuid', 'owner_generation',
        'config_file_path', 'config_type', 'mm_session')}
    data['state']['recovery_state'] = {key: value for key, value in (state.get('recovery_state') or {}).items()
                                       if key not in ('funding_sync', 'recovery_operation')}
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str, separators=(',', ':')).encode()).hexdigest()


def recovery_positions(snapshot, *, active=None):
    """One durable owner per native leg across the whole account."""
    scopes = [checkpoint['mm_drawdown_policy']['scope']
              for checkpoint in (snapshot['state'].get('recovery_state', {}).get('strategy_checkpoints') or {}).values()
              if isinstance(checkpoint, dict) and isinstance(checkpoint.get('mm_drawdown_policy'), dict)]
    positions = {}
    for row in snapshot['positions']:
        try:
            key = managed_position_key(row['connector_name'], row['trading_pair'], row['side'], decimal(row['amount']))
        except ValueError:
            raise RecoveryBlocked('recovery_position_scope_ambiguous') from None
        if not row['controller_id'] or key in positions or (active is not None and key[0] not in active):
            raise RecoveryBlocked('recovery_position_scope_ambiguous')
        if scopes and any(scope.get(row['controller_id']) != dict(connector_name=key[0], trading_pair=key[1]) for scope in scopes):
            raise RecoveryBlocked('recovery_position_scope_ambiguous')
        positions[key] = row
    return positions


def replay_positions(snapshot):
    """Only extend a checkpoint already proved to be a prefix of its own fills."""
    from hummingbot.core.data_type.common import TradeType
    from hummingbot.strategy_v2.executors.executor_orchestrator import PositionHold
    if snapshot.get('truncated') or len(snapshot['fills']) > MAX_FILLS or len(snapshot.get('orders', [])) > MAX_ORDERS:
        raise RecoveryBlocked('recovery_scope_limit')
    positions = recovery_positions(snapshot)
    grouped = defaultdict(list)
    identities = set()
    for fill in snapshot['fills']:
        identity = fill['market'], fill['order_id'], fill['exchange_trade_id']
        if identity in identities:
            raise RecoveryBlocked('recovery_duplicate_fill')
        identities.add(identity)
        side = fill['trade_type']
        if side not in ('BUY', 'SELL') or decimal(fill['amount']) <= 0 or decimal(fill['price']) <= 0:
            raise RecoveryBlocked('recovery_financial_data_invalid')
        leg = side
        if fill['market'] == 'okx_perpetual':
            if fill.get('position') not in ('OPEN', 'CLOSE'):
                raise RecoveryBlocked('recovery_position_scope_ambiguous')
            if fill['position'] == 'CLOSE':
                leg = 'SELL' if side == 'BUY' else 'BUY'
        key = position_key(fill['market'], fill['symbol'], leg)
        if key not in positions:
            raise RecoveryBlocked('recovery_position_scope_ambiguous')
        grouped[key].append(fill)
    plan = []
    for key, stored in positions.items():
        hold = PositionHold(key[0], key[1], TradeType[stored['side']])

        def summary():
            view = hold.get_position_summary(hold.avg_entry_price)
            values = {field: str(getattr(view, field)) for field in FINANCIAL_FIELDS}
            values.update(side=view.side.name if hold.net_amount_base else stored['side'], unrealized_pnl_quote='0')
            return values

        def matches(values):
            return all(decimal(stored[field]) == decimal(values[field]) for field in FINANCIAL_FIELDS) and (
                not decimal(values['amount']) or stored['side'] == values['side'])

        prefix_proven = matches(summary())
        fills = sorted(grouped[key], key=lambda row: (row['timestamp'], row['exchange_trade_id'], row['order_id']))
        for fill in fills:
            if key[0] == 'okx_perpetual' and fill['position'] == 'CLOSE' and decimal(fill['amount']) > abs(hold.net_amount_base):
                raise RecoveryBlocked('recovery_position_scope_ambiguous')
            fee = fill['trade_fee']
            if not isinstance(fee, dict) or not isinstance(fee.get('flat_fees', []), list):
                raise RecoveryBlocked('recovery_fee_basis_unsupported')
            if decimal(fee.get('percent', '0')):
                raise RecoveryBlocked('recovery_fee_basis_unsupported')
            actual_fee = Decimal(0)
            for item in fee.get('flat_fees', []):
                if not isinstance(item, dict) or 'amount' not in item:
                    raise RecoveryBlocked('recovery_fee_basis_unsupported')
                if item.get('token') == 'USDT':
                    actual_fee += decimal(item['amount'])
                elif key[0] == 'okx' and item.get('token') == key[1].removesuffix('-USDT'):
                    # A spot base-asset fee has an exact quote equivalent at
                    # this fill's verified price. No live price or other asset
                    # conversion is introduced; quantity remains gross filled.
                    actual_fee += decimal(item['amount']) * decimal(fill['price'])
                else:
                    raise RecoveryBlocked('recovery_fee_basis_unsupported')
            if fill.get('trade_fee_in_quote') is None or actual_fee != decimal(fill['trade_fee_in_quote']):
                raise RecoveryBlocked('recovery_fee_basis_unsupported')
            identity = str(fill['order_id']) + ':' + str(fill['exchange_trade_id'])
            order = dict(client_order_id=identity, trade_type=fill['trade_type'], executed_amount_base=fill['amount'],
                         executed_amount_quote=decimal(fill['amount']) * decimal(fill['price']), cumulative_fee_paid_quote=actual_fee)
            hold.add_orders_from_executor(SimpleNamespace(id=identity, custom_info={'held_position_orders': [order]},
                                                          config=SimpleNamespace(side=TradeType[fill['trade_type']])))
            prefix_proven = prefix_proven or matches(summary())
        if not prefix_proven:
            raise RecoveryBlocked('position_baseline_unproven')
        after = summary()
        if not matches(after):
            plan.append(dict(id=stored['id'], controller_id=stored['controller_id'], connector=key[0], pair=key[1],
                             before={field: str(stored[field]) for field in (*FINANCIAL_FIELDS, 'side', 'unrealized_pnl_quote')},
                             after=after, valuation_basis='reconstructed_average_entry_not_live_pnl'))
    return deepcopy(plan)
