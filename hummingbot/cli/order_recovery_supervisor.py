"""Scoped order recovery supervisor. All writes use the same fenced API as manual recovery."""
import asyncio
import logging
from contextlib import contextmanager, nullcontext
from decimal import Decimal
from urllib.parse import quote
from uuid import uuid4

import aiohttp

from hummingbot.cli.admin_operations import process_identity
from hummingbot.client.config.credential_config import credential_source_mode

logger = logging.getLogger(__name__)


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


def _verified(operation, change):
    proof = operation.get('verification') or {}
    return (operation['status'] == 'succeeded' and not operation['blockers']
            and proof.get('verified') is True and proof.get('scope') == 'verified_checkpoint'
            and proof.get('pending_orders') == 0 and proof.get('orders_checked') == 1
            and not proof.get('pending_fill_ids') and proof.get('uncertain_order_change') == change)


async def _completed(api, path, body):
    receipt = await api(path, body)
    prefix = 'commands/' if path == 'commands' else 'recovery/operations/'
    async with asyncio.timeout(600):
        while True:
            result = await api(prefix + receipt['id'])
            if result['id'] != receipt['id']:
                raise ValueError('Unexpected operation')
            if result['status'] not in ('accepted', 'applying'):
                return result
            await asyncio.sleep(2)


async def recover_once(api, bot_id, revision, preflight, environment, *, track=nullcontext):
    state = await api('status')
    auto = state.get('automatic_recovery') or {}
    if not (auto.get('operator_required') is True and auto.get('isolated') is True
            and auto.get('cold_recovery_supported') is True and auto.get('stale') is False
            and auto.get('phase') == 'reconciling' and auto.get('reason_code') == 'order_not_found_inconclusive'
            and auto.get('quarantined_orders') == 1 and auto.get('order_id')):
        return
    version = state['control_version']
    if not (_current(state, bot_id, revision, version, environment) and state['running']
            and state['observation']['stale'] is False and state['observation']['session_matches'] is True
            and state['session']['status'] == 'running' and state['desired_state'] == 'running'
            and state['actions']['stop']['allowed']):
        return
    session = state['session']
    request = session['request']
    if request['market_mode'] != 'spot' or request['duration_mode'] != 'until_stopped':
        return
    profiles = await api('profiles')
    pinned = await api('sessions/' + quote(session['id'], safe='') + '/configuration')
    if not (pinned['source'] == 'current_session' and pinned['session_id'] == session['id']
            and pinned['config_hash'] == session['config_hash'] and not pinned['legacy_overrides']
            and profiles['catalogue_hash'] and pinned['catalogue_hash'] == profiles['catalogue_hash']):
        return
    start = dict(action='start', market_mode='spot', selection=request['selection'], duration_mode='until_stopped',
                 expected_catalogue_hash=profiles['catalogue_hash'])
    if request['selection'] == 'random':
        pool = profiles['catalogue']['random']
        if any(request[k] != pool[k] for k in ('profile_ids', 'step_duration_seconds')):
            return
    elif request['selection'] == 'fixed' and request.get('profile_id'):
        start['profile_id'] = request['profile_id']
    else:
        return
    identity = auto['order_id']
    path = 'orders/' + quote(identity, safe='')
    order = (await api(path))['order']
    change = {k: order[k] for k in ('id', 'connector', 'side', 'pair', 'amount', 'price')}
    change.update(before='Pending' + order['side'].title(), after='OrderFailure',
                  evidence='expired_submission_and_reconciled_exchange')
    if order['id'] != identity or not _matches(order, change) or not await preflight(identity):
        return

    async def stopped(expected, *, restarting=False):
        async with asyncio.timeout(30):
            current = await api('status')
            while current['control_version'] == expected and current['acknowledged_version'] < expected:
                await asyncio.sleep(1)
                current = await api('status')
        return (_current(current, bot_id, revision, expected, environment) and not current['running']
                and current['desired_state'] == 'stopped' and current['session']['id'] == session['id']
                and current['session']['status'] == 'stopped' and current['session']['config_hash'] == session['config_hash']
                and (not restarting or current['actions']['start']['allowed'])
                and (await api('profiles'))['catalogue_hash'] == profiles['catalogue_hash'])

    def blocked(stage):
        logger.warning('Order recovery needs review after %s.', stage,
                       extra=dict(event='order_recovery_blocked', scope=stage, session_id=session['id']))

    with track((identity, session['id'])):
        logger.info('Starting scoped order recovery in %s.', environment, extra=dict(event='order_recovery_stop', session_id=session['id']))
        stop = await _completed(api, 'commands', dict(action='stop', expected_version=version, session_id=session['id']))
        version += 1
        if stop['status'] != 'succeeded' or not await stopped(version):
            return blocked('stop')
        scope = 'recovery?uncertain_order_id=' + quote(identity, safe='')
        overview = await api(scope)
        if not overview['check_available'] or overview['blockers'] or overview['control_version'] != version:
            return blocked('scope')
        payload = dict(expected_version=version, uncertain_order_id=identity)
        check = await _completed(api, 'recovery/check', payload)
        preview = check.get('proposed_uncertain_order')
        if not (check['action'] == 'recovery_check' and check['stage'] == 'review_required' and check['can_recover'] and check['confirmation_token']
                and not check['proposed_changes'] and not check['proposed_order_changes'] and not check['proposed_uncertain_orders']
                and preview and _matches(order, preview) and preview['after'] == change['after']
                and preview['evidence'] == change['evidence'] and _verified(check, preview)):
            return blocked('check')
        overview = await api(scope)
        if not (overview['reset_available'] and not overview['blockers'] and overview['control_version'] == version
                and overview['operation']['id'] == check['id'] and await stopped(version)
                and _matches((await api(path))['order'], change)):
            return blocked('review')
        reset = await _completed(api, 'recovery/reset', dict(**payload, check_id=check['id'], confirm_order_changes=True,
                                                             confirmation_token=check['confirmation_token']))
        version += 1
        if not (reset['action'] == 'recovery_reset' and reset['stage'] == 'recovered'
                and _verified(reset, preview) and reset['repaired_uncertain_order'] == preview
                and not reset['repaired_orders'] and not reset['repaired_positions'] and not reset['repaired_uncertain_orders']
                and _matches((await api(path))['order'], change, repaired=True) and await stopped(version, restarting=True)):
            return blocked('reset')
        result = await _completed(api, 'commands', dict(**start, expected_version=version))
        logger.info('Order recovery Start result: %s', result['status'], extra=dict(event='order_recovery_start', command_id=result['id']))


async def supervise(host, environment):
    @contextmanager
    def track(scope):
        order_id, session_id = scope
        host.active_order_recovery = (environment, dict(order_id=order_id, session_id=session_id))
        try:
            yield
        finally:
            host.active_order_recovery = None

    async def preflight(identity):
        from hummingbot.model.recovery_store import RecoveryStore
        return await asyncio.to_thread(RecoveryStore(host.store).has_reviewed_order_anchor, identity)

    auth = aiohttp.BasicAuth(host.admin_settings.username, host.admin_settings.password)
    base = f'http://127.0.0.1:{host.settings.port}/api/v1/admin/'
    async with aiohttp.ClientSession(auth=auth, timeout=aiohttp.ClientTimeout(total=15)) as client:
        async def api(path, body=None):
            headers = {'Idempotency-Key': str(uuid4())} if body is not None else {}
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
                await recover_once(api, host.settings.bot_id, host.revision, preflight, environment, track=track)
            except Exception as exc:
                # No tokens, response bodies, credentials or request URLs in logs.
                logger.warning('Order recovery interrupted in %s.', environment,
                               extra=dict(event='order_recovery_interrupted', error_type=type(exc).__name__))
            await asyncio.sleep(30)
