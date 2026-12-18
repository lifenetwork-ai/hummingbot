"""Scoped order recovery supervisor. All writes use the same fenced API as manual recovery."""
import asyncio
import logging
import re
from contextlib import contextmanager, nullcontext
from decimal import Decimal
from urllib.parse import quote
from uuid import uuid4

import aiohttp

from hummingbot.cli.admin_operations import process_identity
from hummingbot.client.config.credential_config import credential_source_mode
from hummingbot.core.recovery import CLIENT_ORDER_ID_PATTERN, uncertain_order_ids

logger = logging.getLogger(__name__)

SKIP_REASONS = {
    'incomplete_scope': 'The held order list is incomplete or exceeds the review limit.',
    'authority_unverified': 'The session, owner or control version could not be verified.',
    'unsupported_session': 'Automatic review requires a continuous Spot session.',
    'catalogue_changed': 'The active configuration differs from the deployed profile catalogue.',
    'order_changed': 'An order has changed or already has exchange evidence.',
    'anchor_unverified': 'The full pending order list and its reviewed checkpoint could not be confirmed.',
}


def _report_skip(state, reason):
    auto = state['automatic_recovery']
    logger.warning('Automatic order recovery deferred. %s', SKIP_REASONS[reason],
                   extra=dict(event='order_recovery_skipped', reason_code=reason,
                              session_id=(state.get('session') or {}).get('id'),
                              order_count=auto.get('quarantined_orders'), retry_count=auto.get('retry_count')))


def incident_key(state):
    auto = state.get('automatic_recovery') or {}
    return (state['control_version'], (state.get('session') or {}).get('id'), auto.get('started_at'),
            auto.get('order_id'), auto.get('quarantined_orders'), tuple(auto.get('order_ids') or []))


def supervisor_environment(host) -> str | None:
    if not (host.settings.auto_recovery_enabled and host.settings.scoped_recovery_enabled
            and host.admin_settings.enabled and host.admin_settings.basic_auth_enabled
            and credential_source_mode() == 'postgres_kms'):
        return None
    environment = process_identity(host)['trading_environment']
    return environment if environment in ('demo', 'live') else None


def _current(state, bot_id, revision, version, environment):
    return (state['bot_id'] == bot_id and state['owner_available'] and not state['recovery']['halted']
            and state['recovery']['pending_mutations'] is False
            and state['control_version'] == state['acknowledged_version'] == version
            and all(state[k]['trading_environment'] == environment and state[k]['revision'] == revision
                    for k in ('process_identity', 'owner_identity')))


def _matches(order, change, *, repaired=False):
    return (order['market'] == 'spot' and order['connector'] == 'okx' and order['order_type'] == 'LIMIT_MAKER'
            and order['side'] in ('BUY', 'SELL') and order['pair'].endswith('-USDT')
            and not order['exchange_order_id'] and Decimal(order['recorded_filled_amount']) == 0
            and order['creation_pending'] is (not repaired)
            and order['status'] == change['after' if repaired else 'before']
            and all(order[k] == change[k] for k in ('id', 'connector', 'side', 'pair'))
            and all(Decimal(order[k]) == Decimal(change[k]) > 0 for k in ('amount', 'price')))


def _scope(auto):
    count, primary = auto.get('quarantined_orders'), auto.get('order_id')
    if type(count) is not int or not isinstance(primary, str) or not re.fullmatch(CLIENT_ORDER_ID_PATTERN, primary):
        return ()
    ids = auto.get('order_ids')
    if count == 1 and (ids is None or ids == [] or ids == [primary]):
        return (primary,)
    try:
        group = uncertain_order_ids(dict(uncertain_order_ids=ids))
    except ValueError:
        return ()
    return group if len(group) == count and primary in group else ()


def _changes(record, key, count):
    single, batch = record.get(key), record.get(key + 's') or []
    if count == 1:
        return [single] if single and not batch else []
    return batch if single is None and isinstance(batch, list) and len(batch) == count else []


def _verified(operation, changes):
    proof = operation.get('verification') or {}
    return (changes and operation['status'] == 'succeeded' and not operation['blockers']
            and proof.get('verified') is True and proof.get('scope') == 'verified_checkpoint'
            and proof.get('pending_orders') == 0 and proof.get('orders_checked') == len(changes)
            and not proof.get('pending_fill_ids') and not proof.get('terminal_order_changes')
            and _changes(proof, 'uncertain_order_change', len(changes)) == changes)


async def _matches_all(api, changes, *, repaired=False):
    for change in changes:
        order = (await api('orders/' + change['id']))['order']
        if not _matches(order, change, repaired=repaired):
            return False
    return True


async def _completed(api, path, body):
    receipt = await api(path, body)
    prefix = 'commands/' if path == 'commands' else 'recovery/operations/'
    return await _result(api, prefix, receipt['id'])


async def _result(api, prefix, identity):
    async with asyncio.timeout(600):
        while True:
            result = await api(prefix + identity)
            if result['id'] != identity:
                raise ValueError('Unexpected operation')
            if result['status'] not in ('accepted', 'applying'):
                return result
            await asyncio.sleep(2)


async def recover_once(api, bot_id, revision, preflight, environment, *, track=nullcontext, resume=None, report_skip=_report_skip):
    state = await api('status')
    if resume and state.get('desired_state') == 'stopped' and not state['running']:
        session = state.get('session') or {}
        if session.get('status') != 'stopped' or not _current(state, bot_id, revision, state['control_version'], environment):
            return
        saved = await resume(state)
        if not saved:
            return
        plan, receipts = saved
        if (plan['revision'] != revision or plan['environment'] != environment or plan['session_id'] != session['id']
                or plan['config_hash'] != session['config_hash']
                or (await api('profiles'))['catalogue_hash'] != plan['start']['expected_catalogue_hash']):
            return
        return await _execute(api, bot_id, plan, track, resume=receipts)
    auto = state.get('automatic_recovery') or {}
    if not (auto.get('operator_required') is True and auto.get('isolated') is True
            and auto.get('cold_recovery_supported') is True and auto.get('stale') is False
            and auto.get('phase') == 'reconciling' and auto.get('reason_code') == 'order_not_found_inconclusive'):
        return
    identities = _scope(auto)
    if not identities:
        return report_skip(state, 'incomplete_scope')
    version = state['control_version']
    if not (_current(state, bot_id, revision, version, environment) and state['running']
            and state['observation']['stale'] is False and state['observation']['session_matches'] is True
            and state['session']['status'] == 'running' and state['desired_state'] == 'running'
            and state['actions']['stop']['allowed']):
        return report_skip(state, 'authority_unverified')
    session = state['session']
    request = session['request']
    if request['market_mode'] != 'spot' or request['duration_mode'] != 'until_stopped':
        return report_skip(state, 'unsupported_session')
    profiles = await api('profiles')
    pinned = await api('sessions/' + quote(session['id'], safe='') + '/configuration')
    if not (pinned['source'] == 'current_session' and pinned['session_id'] == session['id']
            and pinned['config_hash'] == session['config_hash'] and not pinned['legacy_overrides']
            and profiles['catalogue_hash'] and pinned['catalogue_hash'] == profiles['catalogue_hash']):
        return report_skip(state, 'catalogue_changed')
    start = dict(action='start', market_mode='spot', selection=request['selection'], duration_mode='until_stopped',
                 expected_catalogue_hash=profiles['catalogue_hash'])
    if request['selection'] == 'random':
        pool = profiles['catalogue']['random']
        if any(request[k] != pool[k] for k in ('profile_ids', 'step_duration_seconds')):
            return report_skip(state, 'catalogue_changed')
    elif request['selection'] == 'fixed' and request.get('profile_id'):
        start['profile_id'] = request['profile_id']
    else:
        return report_skip(state, 'unsupported_session')
    expected = []
    for identity in identities:
        order = (await api('orders/' + identity))['order']
        change = {k: order[k] for k in ('id', 'connector', 'side', 'pair', 'amount', 'price')}
        change.update(before='Pending' + order['side'].title(), after='OrderFailure',
                      evidence='expired_submission_and_reconciled_exchange')
        if order['id'] != identity or not _matches(order, change):
            return report_skip(state, 'order_changed')
        expected.append(change)
    if not await preflight(identities[0] if len(identities) == 1 else identities):
        return report_skip(state, 'anchor_unverified')
    plan = dict(session_id=session['id'], config_hash=session['config_hash'], revision=revision, environment=environment,
                expected=expected, start=start, version=version + 1, attempt=uuid4().hex)
    await _execute(api, bot_id, plan, track)


async def _execute(api, bot_id, plan, track, *, resume=None):
    expected, start, version = plan['expected'], plan['start'], plan['version']
    environment, revision = plan['environment'], plan['revision']
    identities = [change['id'] for change in expected]
    count = len(identities)
    field = 'uncertain_order_id' if count == 1 else 'uncertain_order_ids'
    scope = 'recovery?' + field + '=' + ','.join(identities)
    payload = {'expected_version': version, field: identities[0] if count == 1 else identities}

    async def stopped(expected, *, restarting=False):
        async with asyncio.timeout(30):
            current = await api('status')
            while current['control_version'] == expected and current['acknowledged_version'] < expected:
                await asyncio.sleep(1)
                current = await api('status')
        return (_current(current, bot_id, revision, expected, environment) and not current['running']
                and current['desired_state'] == 'stopped' and current['session']['id'] == plan['session_id']
                and current['session']['status'] == 'stopped' and current['session']['config_hash'] == plan['config_hash']
                and (not restarting or current['actions']['start']['allowed'])
                and (await api('profiles'))['catalogue_hash'] == start['expected_catalogue_hash'])

    def blocked(stage):
        logger.warning('Order recovery needs review after %s.', stage,
                       extra=dict(event='order_recovery_blocked', scope=stage, session_id=plan['session_id']))

    with track((identities[0], plan['session_id'], plan)):
        if resume is None:
            logger.info('Starting scoped order recovery in %s.', environment,
                        extra=dict(event='order_recovery_stop', session_id=plan['session_id'], order_count=count))
            stop = await _completed(api, 'commands', dict(action='stop', expected_version=version - 1, session_id=plan['session_id']))
            if stop['status'] != 'succeeded':
                return blocked('stop')
        completed = (resume or {}).get('reset')
        if not completed and not await stopped(version):
            return blocked('stop')
        if (resume or {}).get('check'):
            check = await _result(api, 'recovery/operations/', resume['check'])
        else:
            overview = await api(scope)
            if not overview['check_available'] or overview['blockers'] or overview['control_version'] != version:
                return blocked('scope')
            check = await _completed(api, 'recovery/check', payload)
        preview = _changes(check, 'proposed_uncertain_order', count)
        if not (check['action'] == 'recovery_check' and check['stage'] == 'review_required' and check['can_recover']
                and check['confirmation_token'] and not check['proposed_changes'] and not check['proposed_order_changes']
                and _verified(check, preview)
                and all(all(item.get(k) == v for k, v in change.items() if k not in ('amount', 'price'))
                        and all(Decimal(item[k]) == Decimal(change[k]) for k in ('amount', 'price'))
                        for item, change in zip(preview, expected, strict=True))):
            return blocked('check')
        if completed:
            reset = await _result(api, 'recovery/operations/', completed)
        else:
            overview = await api(scope)
            if not (overview['reset_available'] and not overview['blockers'] and overview['control_version'] == version
                    and overview['operation']['id'] == check['id'] and await stopped(version)
                    and await _matches_all(api, preview)):
                return blocked('review')
            reset = await _completed(api, 'recovery/reset', dict(**payload, check_id=check['id'], confirm_order_changes=True,
                                                                 confirmation_token=check['confirmation_token']))
        version += 1
        if not (reset['action'] == 'recovery_reset' and reset['stage'] == 'recovered'
                and _verified(reset, preview) and _changes(reset, 'repaired_uncertain_order', count) == preview
                and not reset['repaired_orders'] and not reset['repaired_positions']
                and await _matches_all(api, preview, repaired=True) and await stopped(version, restarting=True)):
            return blocked('reset')
        result = await _completed(api, 'commands', dict(**start, expected_version=version))
        if result['status'] != 'succeeded':
            return blocked('start')
        logger.info('Order recovery Start succeeded.', extra=dict(event='order_recovery_start', command_id=result['id']))


async def supervise(host, environment):
    @contextmanager
    def track(scope):
        order_id, session_id, *plans = scope
        host.order_recovery_skip = None
        host.order_recovery_plan = plans[0] if plans else None
        host.active_order_recovery = (environment, dict(order_id=order_id, session_id=session_id))
        try:
            yield
        finally:
            host.active_order_recovery = None
            host.order_recovery_plan = None

    def report_skip(state, reason):
        incident = (incident_key(state), reason)
        if incident != getattr(host, 'order_recovery_skip', None):
            _report_skip(state, reason)
            host.order_recovery_skip = incident

    async def preflight(identity):
        from hummingbot.model.recovery_store import RecoveryStore
        return await asyncio.to_thread(RecoveryStore(host.store).has_reviewed_order_anchor, identity)

    async def resume(state):
        from hummingbot.model.recovery_store import RecoveryStore
        return await asyncio.to_thread(RecoveryStore(host.store).supervised_continuation,
                                       state['session']['id'], state['control_version'])

    auth = aiohttp.BasicAuth(host.admin_settings.username, host.admin_settings.password)
    base = f'http://127.0.0.1:{host.settings.port}/api/v1/admin/'
    async with aiohttp.ClientSession(auth=auth, timeout=aiohttp.ClientTimeout(total=15)) as client:
        async def api(path, body=None):
            headers = {}
            if body is not None:
                plan = getattr(host, 'order_recovery_plan', None)
                stage = body['action'] if path == 'commands' else path.split('/')[-1]
                headers['Idempotency-Key'] = plan['attempt'] + '-' + stage if plan else str(uuid4())
            if path == 'commands' and body is not None:
                headers['X-Order-Recovery-Command'] = host.order_recovery_command_token
            for attempt in range(3):
                if host.stop.is_set():
                    raise asyncio.CancelledError
                try:
                    async with client.request('POST' if body is not None else 'GET', base + path, json=body,
                                              headers=headers, allow_redirects=False) as response:
                        if response.status == (202 if body is not None else 200):
                            return await response.json()
                        if response.status != 503 or (await response.json()).get('retry') != 'same_request':
                            raise ValueError('Admin API rejected recovery request')
                except (aiohttp.ClientError, TimeoutError):
                    if attempt == 2:
                        raise
                await asyncio.sleep(1)
            raise TimeoutError

        while not host.stop.is_set():
            try:
                await recover_once(api, host.settings.bot_id, host.revision, preflight, environment,
                                   track=track, resume=resume, report_skip=report_skip)
            except Exception as exc:
                # No tokens, response bodies, credentials or request URLs in logs.
                logger.warning('Order recovery interrupted in %s.', environment,
                               extra=dict(event='order_recovery_interrupted', error_type=type(exc).__name__))
            await asyncio.sleep(30)
