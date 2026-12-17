"""The order recovery supervisor must follow the ordinary operator API and fail closed."""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace

import pytest


class RecoveryAPI:
    def __init__(self, side='SELL', environment='demo'):
        self.actions = []
        self.order = dict(id='lost', connector='okx', pair='BTC-USDT', side=side, amount='0.2', price='100',
                          creation_pending=True, status='Pending' + side.title(), exchange_order_id=None,
                          recorded_filled_amount='0', order_type='LIMIT_MAKER', market='spot')
        self.change = {k: self.order[k] for k in ('id', 'connector', 'pair', 'side', 'amount', 'price')}
        self.change.update(before=self.order['status'], after='OrderFailure', evidence='expired_submission_and_reconciled_exchange')
        identity = dict(trading_environment=environment, revision='rev')
        request = dict(market_mode='spot', selection='random', duration_mode='until_stopped',
                       profile_ids=['a', 'b'], step_duration_seconds=600)
        self.state = dict(bot_id='bot', owner_identity=identity.copy(), process_identity=identity, owner_available=True,
                          recovery=dict(halted=False, pending_mutations=False), observation=dict(stale=False, session_matches=True),
                          running=True, desired_state='running', control_version=7, acknowledged_version=7,
                          actions=dict(stop=dict(allowed=True), start=dict(allowed=False)),
                          session=dict(id='old', status='running', config_hash='pinned', request=request),
                          automatic_recovery=dict(cold_recovery_supported=True, stale=False, isolated=True, operator_required=True, phase='reconciling',
                                                  reason_code='order_not_found_inconclusive', quarantined_orders=1, order_id='lost'))
        self.check = dict(id='check', action='recovery_check', status='succeeded', stage='review_required', can_recover=True,
                          confirmation_token='proof', proposed_uncertain_order=deepcopy(self.change), blockers=[], proposed_changes=[],
                          proposed_order_changes=[], proposed_uncertain_orders=[],
                          verification=dict(verified=True, scope='verified_checkpoint', orders_checked=1,
                                            pending_orders=0, uncertain_order_change=deepcopy(self.change)))
        self.reset = dict(id='reset', action='recovery_reset', status='succeeded', stage='recovered', repaired_uncertain_order=self.change,
                          blockers=[], repaired_orders=[], repaired_positions=[], repaired_uncertain_orders=[],
                          verification=deepcopy(self.check['verification']))
        self.fault = ''

    async def preflight(self, identity):
        return identity == 'lost' and self.fault != 'anchor'

    async def __call__(self, path, body=None):
        if path == 'status':
            return deepcopy(self.state)
        if path == 'sessions/old/configuration':
            return dict(session_id='old', config_hash='pinned', source='current_session', legacy_overrides=[],
                        catalogue_hash='outdated' if self.fault == 'pinned' else 'original')
        if path == 'profiles':
            changed = self.fault == 'catalogue' and self.actions
            return dict(catalogue_hash='changed' if changed else 'original',
                        catalogue=dict(random=dict(profile_ids=['a', 'b'], step_duration_seconds=600)))
        if path == 'orders/lost':
            if self.fault == 'late_fill' and 'check' in self.actions:
                self.order['recorded_filled_amount'] = '0.1'
            return dict(order=deepcopy(self.order))
        if path == 'recovery?uncertain_order_id=lost':
            return dict(control_version=8, halted=False, check_available=True, reset_available='check' in self.actions,
                        blockers=[], operation=self.check)
        if path == 'commands':
            self.actions.append(body['action'])
            if body['action'] == 'stop':
                assert body == dict(action='stop', expected_version=7, session_id='old')
                self.state['session']['status'] = 'stopped'
                self.state.update(desired_state='stopped', running=False, control_version=8, acknowledged_version=8)
                return dict(id='stop')
            assert body == dict(action='start', expected_version=9, expected_catalogue_hash='original', market_mode='spot',
                                selection='random', duration_mode='until_stopped')
            return dict(id='start')
        if path in ('commands/stop', 'commands/start'):
            return dict(id=path.split('/')[1], status='succeeded')
        if path == 'recovery/check':
            assert body == dict(expected_version=8, uncertain_order_id='lost')
            self.actions.append('check')
            return dict(id='check')
        if path == 'recovery/operations/check':
            if self.fault == 'version':
                self.state.update(control_version=9, acknowledged_version=9)
            return self.check
        if path == 'recovery/reset':
            assert body == dict(expected_version=8, uncertain_order_id='lost', confirmation_token='proof',
                                check_id='check', confirm_order_changes=True)
            self.actions.append('reset')
            self.order.update(creation_pending=False, status='OrderFailure')
            self.state.update(control_version=9, acknowledged_version=9)
            self.state['actions']['start']['allowed'] = True
            return dict(id='reset')
        assert path == 'recovery/operations/reset'
        return self.reset


@pytest.mark.asyncio
@pytest.mark.parametrize('side', ['BUY', 'SELL'])
@pytest.mark.parametrize('environment', ['demo', 'live'])
async def test_recovery_uses_both_complete_proofs_and_restarts_same_policy(side, environment):
    from hummingbot.cli.order_recovery_supervisor import recover_once
    api = RecoveryAPI(side, environment)
    await recover_once(api, 'bot', 'rev', api.preflight, environment)
    assert api.actions == ['stop', 'check', 'reset', 'start']


@pytest.mark.asyncio
@pytest.mark.parametrize('environment', ['demo', 'live'])
@pytest.mark.parametrize('fault', ['mismatch', 'stale', 'multiple', 'timed', 'halt', 'known', 'pinned', 'unsupported', 'anchor', 'drift', 'mutations', 'unverified', 'repair',
                                   'wrong_order', 'pending', 'late_fill', 'version', 'catalogue', 'reset_blocked'])
async def test_recovery_refuses_ambiguous_scope_or_other_repairs(fault, environment):
    from hummingbot.cli.order_recovery_supervisor import recover_once
    api = RecoveryAPI(environment=environment)
    api.fault = fault
    if fault == 'drift':
        api.state['observation']['session_matches'] = False
    if fault == 'mutations':
        api.state['recovery']['pending_mutations'] = True
    if fault == 'unsupported':
        api.state['automatic_recovery']['cold_recovery_supported'] = False
    if fault == 'mismatch':
        api.state['owner_identity']['trading_environment'] = 'live' if environment == 'demo' else 'demo'
    if fault == 'stale':
        api.state['automatic_recovery']['stale'] = True
    if fault == 'multiple':
        api.state['automatic_recovery']['quarantined_orders'] = 2
    if fault == 'timed':
        api.state['session']['request']['duration_mode'] = 'timed'
    if fault == 'halt':
        api.state['recovery']['halted'] = True
    if fault == 'known':
        api.order['exchange_order_id'] = '1'
    if fault == 'unverified':
        api.check['verification']['verified'] = False
    if fault == 'repair':
        api.check['proposed_changes'].append({'id': 'position'})
    if fault == 'wrong_order':
        api.check['proposed_uncertain_order']['id'] = 'other'
    if fault == 'pending':
        api.check['verification']['pending_orders'] = 1
    if fault == 'reset_blocked':
        api.reset['status'] = 'failed'
    await recover_once(api, 'bot', 'rev', api.preflight, environment)
    if fault in ('mismatch', 'stale', 'multiple', 'timed', 'halt', 'known', 'pinned', 'unsupported', 'anchor', 'drift', 'mutations'):
        assert not api.actions
    elif fault == 'reset_blocked':
        assert api.actions == ['stop', 'check', 'reset']
    else:
        assert 'reset' not in api.actions and 'start' not in api.actions


@pytest.mark.asyncio
@pytest.mark.parametrize('after, expected', [
    (None, []), ('stop', ['stop']), ('check', ['stop', 'check']), ('reset', ['stop', 'check', 'reset'])])
async def test_recovery_cannot_follow_environment_change(after, expected):
    from hummingbot.cli.order_recovery_supervisor import recover_once
    api = RecoveryAPI(environment='live')

    async def switched(path, body=None):
        if path == 'status' and (after is None or after in api.actions):
            for key in ('owner_identity', 'process_identity'):
                api.state[key]['trading_environment'] = 'demo'
        return await api(path, body)

    await recover_once(switched, 'bot', 'rev', api.preflight, 'live')
    assert api.actions == expected


@pytest.mark.parametrize('environment', ['demo', 'live'])
@pytest.mark.parametrize('flag, basic, allowed', [
    (None, True, True), ('true', True, True), ('false', True, False), (None, False, False)])
def test_delegation_defaults_on_only_for_eligible_hosts(monkeypatch, environment, flag, basic, allowed):
    from hummingbot.cli.order_recovery_supervisor import supervisor_environment
    from hummingbot.client.config.runtime_config import RuntimeSettings
    monkeypatch.setenv('EXCHANGE_CREDENTIALS_SOURCE', 'postgres_kms')
    monkeypatch.setenv('OKX_TRADING_ENV', environment)
    monkeypatch.setenv('OKX_SITE', 'www')
    config = dict(DATABASE_URL='postgresql://host/db', MM_SCOPED_RECOVERY_ENABLED='true')
    if flag is not None:
        config['MM_AUTO_RECOVERY_ENABLED'] = flag
    host = SimpleNamespace(settings=RuntimeSettings.from_environment(config),
                           admin_settings=SimpleNamespace(enabled=True, basic_auth_enabled=basic))
    assert supervisor_environment(host) == (environment if allowed else None)
    monkeypatch.setenv('EXCHANGE_CREDENTIALS_SOURCE', 'environment')
    assert supervisor_environment(host) is None
    monkeypatch.setenv('EXCHANGE_CREDENTIALS_SOURCE', 'postgres_kms')
    monkeypatch.setenv('OKX_TRADING_ENV', 'unknown')
    assert supervisor_environment(host) is None
    monkeypatch.setenv('OKX_TRADING_ENV', environment)
    config.pop('MM_SCOPED_RECOVERY_ENABLED')
    host.settings = RuntimeSettings.from_environment(config)
    assert supervisor_environment(host) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome, expected', [
    ('preflight_failed', []),
    ('blocked', ['stop', 'check']),
    ('error', ['stop', 'check']),
    ('cancelled', ['stop', 'check']),
    ('success', ['stop', 'check', 'reset', 'start']),
])
async def test_supervisor_tracks_only_the_stop_to_start_attempt(monkeypatch, caplog, outcome, expected):
    from hummingbot.cli import order_recovery_supervisor
    from hummingbot.model.recovery_store import RecoveryStore

    api = RecoveryAPI()
    host = SimpleNamespace(settings=SimpleNamespace(bot_id='bot', port=1234), revision='rev',
                           order_recovery_command_token='test-token',
                           admin_settings=SimpleNamespace(username='test', password='test'),
                           store=SimpleNamespace(engine=None, bot_id='bot'), stop=asyncio.Event(), active_order_recovery=None)
    observations = []

    def preflight(store, identity):
        observations.append(('preflight', host.active_order_recovery))
        return identity == 'lost' and outcome != 'preflight_failed'

    @asynccontextmanager
    async def request(method, url, *, json, headers, **kwargs):
        path = url.split('/api/v1/admin/')[1]
        assert headers.get('X-Order-Recovery-Command') == ('test-token' if path == 'commands' else None)
        observations.append((path, host.active_order_recovery))
        if path == 'recovery/operations/check':
            if outcome == 'blocked':
                api.check['can_recover'] = False
            elif outcome == 'error':
                raise ValueError('Invalid response')
            elif outcome == 'cancelled':
                raise asyncio.CancelledError

        async def read():
            return await api(path, json)

        yield SimpleNamespace(status=202 if method == 'POST' else 200, json=read)

    @asynccontextmanager
    async def client(**kwargs):
        yield SimpleNamespace(request=request)

    async def finish_cycle(delay):
        # End the loop at its first idle wait, after the attempt has unwound.
        assert host.active_order_recovery is None
        host.stop.set()

    monkeypatch.setattr(order_recovery_supervisor.aiohttp, 'ClientSession', client)
    monkeypatch.setattr(RecoveryStore, 'has_reviewed_order_anchor', preflight)
    monkeypatch.setattr(asyncio, 'sleep', finish_cycle)
    if outcome == 'cancelled':
        with pytest.raises(asyncio.CancelledError):
            await order_recovery_supervisor.supervise(host, 'demo')
    else:
        await order_recovery_supervisor.supervise(host, 'demo')

    assert api.actions == expected
    assert host.active_order_recovery is None
    events = [getattr(record, 'event', None) for record in caplog.records]
    assert ('order_recovery_interrupted' in events) == (outcome == 'error')
    assert ('order_recovery_blocked' in events) == (outcome == 'blocked')
    boundary = observations.index(('preflight', None)) + 1
    assert all(scope is None for _, scope in observations[:boundary])
    if expected:
        assert observations[boundary][0] == 'commands'
        assert all(scope == ('demo', dict(order_id='lost', session_id='old')) for _, scope in observations[boundary:])
        assert observations[-1][0] == ('commands/start' if outcome == 'success' else 'recovery/operations/check')
    else:
        assert len(observations) == boundary


@pytest.mark.asyncio
async def test_lost_recovery_response_retries_same_identity(monkeypatch):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from hummingbot.cli import order_recovery_supervisor

    requests = []

    async def handle(request):
        requests.append((request.headers['Idempotency-Key'], request.headers['X-Order-Recovery-Command'], await request.json()))
        if len(requests) == 1:
            request.transport.abort()
        return web.json_response(dict(id='original'), status=202)

    async def exercise(api, bot_id, revision, preflight, environment, *, track):
        assert environment == 'live'
        with track(('lost', 'old')):
            assert host.active_order_recovery == ('live', dict(order_id='lost', session_id='old'))
            receipt = await api('commands', dict(action='stop', expected_version=10))
            assert receipt['id'] == 'original'
            raise asyncio.CancelledError

    monkeypatch.setattr(order_recovery_supervisor, 'recover_once', exercise)
    app = web.Application()
    app.router.add_post('/api/v1/admin/commands', handle)
    async with TestServer(app) as server:
        host = SimpleNamespace(settings=SimpleNamespace(bot_id='bot', port=server.port), stop=asyncio.Event(),
                               revision='revision', order_recovery_command_token='test-token',
                               admin_settings=SimpleNamespace(username='test', password='test'))
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(order_recovery_supervisor.supervise(host, 'live'), 5)
    assert host.active_order_recovery is None
    assert len(requests) == 2 and requests[0] == requests[1]
