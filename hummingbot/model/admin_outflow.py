"""Review and confirm one change to Spot BUY spending while stopped."""
import os
import uuid
from decimal import Decimal

from sqlalchemy import func, select, update

from hummingbot.client.config.credential_config import credential_source_mode
from hummingbot.connector.okx_environment import OKXEnvironment
from hummingbot.core.spot_outflow_guard import checkpoint_outflow_status
from hummingbot.model.admin_access import AdminAccessStore
from hummingbot.model.admin_command import AdminCommand
from hummingbot.model.admin_store import IdempotencyConflict, closed_order_predicate
from hummingbot.model.bot_state import BotState
from hummingbot.model.bot_state_store import ControlConflict
from hummingbot.model.observed_state import control_heartbeat
from hummingbot.model.order import Order
from hummingbot.model.runtime_journal import RuntimeJournal, bindings, digest, unsettled_attempt_state

ACTION = 'spot_outflow_limit_changed'
SWITCH_ACTIONS = {'disable': 'spot_outflow_buy_limit_disabled', 'enable': 'spot_outflow_buy_limit_enabled'}
LIMIT = 'max_net_outflow_quote'


def _action(buy_limit):
    if buy_limit is None:
        return ACTION
    if buy_limit not in SWITCH_ACTIONS:
        raise ValueError('Invalid Spot BUY limit action')
    return SWITCH_ACTIONS[buy_limit]


def _state(db, bot_id, *, lock=False):
    query = select(BotState, func.clock_timestamp().label('database_now')).where(BotState.bot_id == bot_id)
    row = db.execute(query.with_for_update() if lock else query).mappings().first()
    if row is None:
        raise ControlConflict('Bot state unavailable', code='owner_unavailable')
    return control_heartbeat(db, row)


def _review(db, row, catalogue, actor, buy_limit):
    action = _action(buy_limit)
    recovery = row['recovery_state']
    session = row['mm_session'] or {}
    status = row['status'] or {}
    revision = os.environ.get('K_REVISION')
    if ((revision and row['revision'] != revision) or not row['owner_uuid'] or row['heartbeat'] is None
            or not 0 <= (row['database_now'] - row['heartbeat']).total_seconds() <= 5):
        raise ControlConflict('Owner unavailable', code='owner_unavailable')
    if (row['desired_state'] != 'stopped' or row['control_version'] != row['acknowledged_version']
            or row['config_type'] != 'mm-session' or row['config_file_path'] != 'life_mm_profiles.yaml'
            or not session.get('id') or session.get('status') not in ('stopped', 'expired')
            or status.get('running') is not False or status.get('phase') != 'stopped'
            or any(recovery.get(key) for key in ('runtime_active', 'shutdown_incomplete', 'halt', 'pending_mutations',
                                                 'mm_profile_switch', 'credential_operation', 'recovery_operation'))
            or (recovery.get('automatic_recovery') or {}).get('phase') not in (None, 'idle')):
        raise ControlConflict('Stop and reconcile before changing limits', code='recovery_stop_incomplete')

    checkpoint = recovery.get('spot_outflow')
    policy = catalogue.outflow_policy()
    try:
        view = checkpoint_outflow_status(checkpoint)
        if not view or not policy or {**checkpoint['policy'], LIMIT: policy[LIMIT]} != policy:
            raise ValueError('Only a limit change is allowed')
        if buy_limit is not None:
            if checkpoint['policy'] != policy:
                raise ValueError('Review a deployed amount change separately')
            if buy_limit == 'disable' and (catalogue.bootstrap_policies() or recovery.get('listing_bootstrap') is not None):
                raise ControlConflict('Listing bootstrap requires a Spot BUY limit', code='outflow_limit_required')
            if view['buy_limit_enabled'] == (buy_limit == 'enable'):
                raise ControlConflict('Requested switch already applied', code='outflow_limit_unchanged')
        elif Decimal(view['policy'][LIMIT]) == Decimal(policy[LIMIT]):
            raise ControlConflict('Limit already applied', code='outflow_limit_unchanged')
        observed = status.get('spot_outflow') or {}
        if observed.get('pending_terminal_orders') or Decimal(str(observed.get('reserved_quote') or 0)) != 0:
            raise ControlConflict('Outstanding reservations', code='recovery_required')
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
        raise ControlConflict('Missing or incompatible outflow policy', code='outflow_policy_bound') from None

    binding = view['binding']
    credentials = bindings(db, row['bot_id'])
    deployment = OKXEnvironment.load()
    accounts = {item['account_id'] for item in credentials
                if item['environment'] == deployment.mode and item['connector'] in ('okx', 'okx_perpetual')}
    # The outflow checkpoint keeps the native UID. Compare in the same namespace
    # as credential preflight without changing the checkpoint or stripping sites.
    try:
        expected_account = deployment.credential_account_id(binding['account_id'])
    except ValueError:
        raise ControlConflict('Account binding changed', code='environment_mismatch') from None
    if (binding['environment'] != deployment.mode
            or (credential_source_mode() == 'postgres_kms' and not accounts)
            or any(account != expected_account for account in accounts)):
        raise ControlConflict('Account binding changed', code='environment_mismatch')
    # Separate EXISTS predicates preserve the partial open-order and pending indexes.
    pending = (select(Order.id).where(Order.creation_pending.is_(True)).exists()
               | select(Order.id).where(~closed_order_predicate()).exists()
               | select(RuntimeJournal.id).where(RuntimeJournal.kind == 'fill', RuntimeJournal.applied.is_(False)).exists()
               | select(1).where(unsettled_attempt_state()).exists())
    if db.scalar(select(pending)):
        raise ControlConflict('Outstanding exchange or ledger work', code='recovery_required')

    facts = dict(expected_version=row['control_version'], expected_catalogue_hash=catalogue.catalogue_hash(),
                 environment=binding['environment'], trading_pair=binding['trading_pair'],
                 window_seconds=policy['window_seconds'], previous_limit_quote=checkpoint['policy'][LIMIT],
                 limit_quote=policy[LIMIT])
    if buy_limit is not None:
        facts['buy_limit'] = buy_limit
    # Optimistic concurrency fingerprint. Do not expose account identifiers in the receipt.
    identity = digest([action, actor.kind, actor.id, row['bot_id'], row['owner_uuid'], row['owner_generation'],
                       row['revision'], session['id'], checkpoint, sorted(credentials, key=digest), facts])
    return dict(facts, review_id=identity)


def review(store, catalogue, principal, buy_limit=None):
    with store.engine.begin() as db:
        actor = AdminAccessStore(store.engine, store.bot_id).authorize(db, principal, 'admin')
        return _review(db, _state(db, store.bot_id), catalogue, actor, buy_limit)


def confirm(store, key, payload, catalogue, principal, request_id):
    if not isinstance(key, str) or not 1 <= len(key) <= 128 or any(not 33 <= ord(c) <= 126 for c in key):
        raise ValueError('Idempotency-Key is required')
    access = AdminAccessStore(store.engine, store.bot_id)
    with store.engine.begin() as db:
        actor = access.authorize(db, principal, 'admin')
        buy_limit = payload.get('buy_limit')
        action = _action(buy_limit)
        request_hash = digest([action, actor.kind, actor.id, payload])
        # A cold API worker probes for a committed receipt before loading YAML.
        row = _state(db, store.bot_id, lock=True) if catalogue is not None else None
        previous = db.execute(select(AdminCommand).where(
            AdminCommand.bot_id == store.bot_id, AdminCommand.idempotency_key == key)).mappings().first()
        if previous:
            if previous['action'] != action or previous['request_hash'] != request_hash:
                raise IdempotencyConflict('Idempotency-Key already used')
            return previous['result']
        if row is None:
            return None

        review = _review(db, row, catalogue, actor, buy_limit)
        if payload.get('confirm') is not True or payload != dict(review, confirm=True):
            raise ControlConflict('Refresh the outflow review', code='outflow_review_changed')
        version = row['control_version'] + 1
        result = dict(review, id=str(uuid.uuid4()), effective_version=version)
        recovery = row['recovery_state']
        checkpoint = {**recovery['spot_outflow'], 'policy': catalogue.outflow_policy()}
        if buy_limit is not None:
            checkpoint['buy_limit_enabled'] = buy_limit == 'enable'
        db.execute(update(BotState).where(BotState.bot_id == store.bot_id).values(
            recovery_state={**recovery, 'spot_outflow': checkpoint}, control_version=version))
        store._insert_command(db, dict(
            id=result['id'], action=action, bot_id=store.bot_id, session_id=row['mm_session']['id'],
            idempotency_key=key, request_hash=request_hash, expected_version=row['control_version'],
            effective_version=version, status='succeeded', payload=payload, result=result,
            created_at=func.clock_timestamp(), updated_at=func.clock_timestamp()))
        access.audit(db, actor=actor, action=action, outcome='succeeded', request_id=request_id,
                     operation_id=result['id'], environment=review['environment'], exchange='okx',
                     details=dict(previous_version=row['control_version'], version=version, pair=review['trading_pair'],
                                  previous_amount=review['previous_limit_quote'], amount=review['limit_quote']))
        return result
