import json
from test.e2e.offline.scenarios import mm_scoped_fault_checks as scoped
from test.hummingbot.cli.test_managed_lifecycle_fixture import exchange, signed
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.mark.parametrize('outcome', ['ack', 'stuck', 'reposted'])
def test_scoped_retention_rechecks_quarantine_while_sell_ack_commits(monkeypatch, outcome):
    buy = dict(id='buy', last_status='PendingBuy', exchange_order_id=None)
    sell = dict(buy, id='sell', last_status='PendingSell')
    request = dict(injected_submission_busy=True, order=dict(clOrdId='buy', side='buy'))
    ledger = dict(requests=[request], unknown=[])
    first = [buy, sell]
    second = first if outcome == 'stuck' else [buy]
    later = dict(ledger, requests=[request, request]) if outcome == 'reposted' else ledger
    harness = SimpleNamespace(sql=Mock(side_effect=[json.dumps(first), json.dumps(second)]),
                              ledger=Mock(side_effect=[ledger, later]))

    def two_observations(check, *, timeout, description):
        assert 0 < timeout <= 15
        if not (check() or check()):
            raise AssertionError('unsettled SELL')

    monkeypatch.setattr(scoped, 'poll', two_observations)
    if outcome == 'ack':
        scoped.retained(harness, {'buy'})
        assert harness.sql.call_count == 2
    else:
        reason = 'unsettled SELL' if outcome == 'stuck' else 'Unknown POST was repeated'
        with pytest.raises(AssertionError, match=reason):
            scoped.retained(harness, {'buy'})
    assert harness.ledger.call_count == 2


@pytest.mark.parametrize('damage', ['missing_buy', 'extra_buy', 'unexpected_ack', 'wrong_status'])
def test_scoped_retention_rejects_damaged_quarantine_without_waiting(damage):
    buy = dict(id='buy', last_status='PendingBuy', exchange_order_id=None)
    sell = dict(buy, id='sell', last_status='PendingSell')
    rows = {
        'missing_buy': [sell],
        'extra_buy': [buy, dict(buy, id='other')],
        'unexpected_ack': [dict(buy, exchange_order_id='123'), sell],
        'wrong_status': [buy, dict(sell, last_status='OrderFailure')],
    }[damage]
    request = dict(injected_submission_busy=True, order=dict(clOrdId='buy', side='buy'))
    harness = SimpleNamespace(sql=Mock(side_effect=[json.dumps(rows)]),
                              ledger=lambda: dict(requests=[request], unknown=[]))
    with pytest.raises(AssertionError):
        scoped.retained(harness, {'buy'})
    assert harness.sql.call_count == 1


@pytest.mark.asyncio
async def test_busy_fault_is_http429_without_venue_acceptance_and_can_be_disabled():
    venue = exchange()
    assert (await venue.control({'submission_busy': 'true'})).status == 400
    assert not venue.submission_busy
    await venue.control({'submission_busy': True})
    terms = dict(instId='LIFE-USDT', clOrdId='busy', side='sell', tdMode='cash', ordType='post_only', sz='1', px='.101')
    response = await venue.handle(signed('/api/v5/trade/order', method='POST', data=terms))
    assert response.status == 429 and json.loads(response.text)['code'] == '50013'
    assert not venue.orders and not venue.accepted and not venue.fills
    request = signed('/api/v5/trade/order')
    request.query = {'instId': 'LIFE-USDT', 'clOrdId': 'busy'}
    absent = await venue.handle(request)
    assert json.loads(absent.text)['code'] == '51603'
    assert venue.requests[-2]['injected_submission_busy']
    await venue.control({'submission_busy': False})
    assert (await venue.handle(signed('/api/v5/trade/order', method='POST', data=terms))).status == 200
    assert len(venue.accepted) == 1


@pytest.mark.parametrize('get_arrives,owner_changes', [(True, False), (False, False), (True, True)])
def test_busy_scenario_waits_for_worker_get_after_reconciling_publication(monkeypatch, get_arrives, owner_changes):
    from test.e2e.offline.scenarios import mm_submission_uncertainty_checks as checks

    from scripts import test_e2e_offline as runner

    state = dict(owner_uuid='same-owner', owner_generation=1, desired_state='running',
                 recovery_state=dict(automatic_recovery=dict(phase='reconciling')))
    reads = []

    def current_state():
        if reads and owner_changes:
            state['owner_generation'] = 2
        return state

    def ledger():
        reads.append(None)
        requests = [dict(path='/api/v5/trade/order', method='POST', injected_submission_busy=True)]
        if get_arrives and len(reads) >= 2:
            requests.append(dict(path='/api/v5/trade/order', method='GET'))
        return dict(requests=requests, accepted=[], fills=[])

    def bounded_poll(check, *, timeout, description):
        assert timeout == 60  # Phase publication and GET share the original bound.
        for _ in range(3):
            if result := check():
                return result
        raise AssertionError('worker GET not observed')

    def command(port, action, **kwargs):
        if action == 'stop':
            state['desired_state'] = 'stopped'

    harness = SimpleNamespace(env={}, metrics={}, control=lambda **kwargs: None,
                              start=lambda name: ('bot', 1), state=current_state,
                              ledger=ledger, sql=lambda statement: '1', mm_command=command,
                              admin=lambda port, path: (200, dict(recovery=dict(halted=False),
                                                                  automatic_recovery=dict(phase='reconciling'))))
    monkeypatch.setattr(runner, 'poll', bounded_poll)
    monkeypatch.setattr(runner, 'http', lambda port, path: (503 if path == '/ready' else 200, {}))
    monkeypatch.setattr(checks.time, 'sleep', lambda seconds: None)
    if owner_changes:
        with pytest.raises(AssertionError, match='owner changed'):
            checks.scenario(harness)
        assert state['desired_state'] == 'running'
    elif get_arrives:
        checks.scenario(harness)
        assert state['desired_state'] == 'stopped'
        assert harness.metrics['submission_uncertainty']['no_automatic_resubmission']
    else:
        with pytest.raises(AssertionError, match='worker GET not observed'):
            checks.scenario(harness)
        assert state['desired_state'] == 'running'


@pytest.mark.parametrize('case', ['delayed', 'fast', 'stuck', 'wrong_get', 'wrong_ack', 'pending', 'missing',
                                  'peer_uncertain', 'reposted', 'owner_changed'])
def test_accepted_post_requires_same_order_recovery_before_stop(monkeypatch, tmp_path, case):
    from test.e2e.offline.scenarios import mm_submission_uncertainty_checks as checks

    from scripts import test_e2e_offline as runner

    state = dict(owner_uuid='original', owner_generation=1, status=dict(running=True),
                 recovery_state=dict(automatic_recovery=dict(phase='idle', cold_recovery_supported=True)))
    order = dict(instId='BTC-USDT', clOrdId='lost', ordId='42', side='buy', state='live')
    peer = dict(order, clOrdId='peer', ordId='43', side='sell')
    post = dict(method='POST', path='/api/v5/trade/order', order=order, injected_accepted_response_lost=True)
    reads = []
    stopped = []

    def ledger():
        requests = [post]
        if case != 'delayed' or len(reads) >= 2:
            requests.append(dict(method='GET', path=post['path'], params=dict(
                instId=order['instId'], clOrdId='peer' if case == 'wrong_get' else 'lost')))
        if case == 'reposted':
            requests.append(dict(method='POST', path=post['path'], order=order))
        return dict(accepted=[order, peer], requests=requests, orders=[] if stopped else [order, peer], unknown=[])

    def sql(statement):
        if 'submission_attempts' not in statement:
            return '1'
        reads.append(None)
        # The exchange sees both sides before the owner has even persisted the pause.
        attempt_state = 'uncertain' if case == 'stuck' else 'acknowledged'
        if case == 'delayed':
            attempt_state = {1: 'possibly_sent', 2: 'uncertain'}.get(len(reads), 'acknowledged')
        assert 'bot_state' in statement and 'orders' in statement
        target = dict(state=attempt_state, exchange_order_id='43' if case == 'wrong_ack' else '42',
                      creation_pending=case == 'pending')
        attempts = {} if case == 'missing' else {'lost': target}
        if case == 'peer_uncertain':
            attempts['peer'] = dict(state='uncertain')
        snapshot = dict(state, attempts=attempts)
        if case == 'owner_changed':
            snapshot['owner_generation'] = 2
        return json.dumps(snapshot)

    def poll(check, *, description, timeout=90):
        if 'restores both' in description:
            assert timeout == 30
        for _ in range(4):
            if result := check():
                return result
        raise AssertionError('recovery did not settle')

    def command(port, action, **kwargs):
        if action == 'stop':
            stopped.append(len(reads))

    harness = SimpleNamespace(control=Mock(), env={}, start=lambda name: ('bot', 1), mm_command=command,
                              ledger=ledger, state=lambda: state, sql=sql, metrics={}, report=tmp_path,
                              admin=lambda *args: (200, {}))
    monkeypatch.setattr(runner, 'poll', poll)
    if case in ('delayed', 'fast'):
        checks.positive_scenario(harness)
        assert stopped == [3 if case == 'delayed' else 1]
        assert harness.metrics['automatic_recovery']['quotes_restored']
    else:
        expected = {'reposted': 'Lost ACK was resubmitted', 'owner_changed': 'Owner changed during recovery'}
        with pytest.raises(AssertionError, match=expected.get(case, 'recovery did not settle')):
            checks.positive_scenario(harness)
        assert not stopped
