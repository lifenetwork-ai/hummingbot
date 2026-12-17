"""Opt-in slow proof with the real five-minute escalation threshold and a disposable account."""
import json
import time
from test.e2e.offline.scenarios.mm_managed_lifecycle import initialize

import yaml

from scripts.test_e2e_offline import poll


def _baseline(harness, port):
    # Simulate a technical incident on the empty fixture. Only the normal
    # operator API can establish the reviewed anchor required by later checks.
    assert harness.pg.startswith('hbot-e2e-') and not harness.ledger()['orders']

    def acknowledged():
        state = harness.state()
        return state if state['control_version'] == state['acknowledged_version'] else None

    state = poll(acknowledged, description='managed credentials acknowledged')
    incident = dict(halt=True, reason='Strategy initialization/reconciliation failed; inspect sanitized logs.')
    harness.sql("UPDATE bot_state SET config_type='mm-session', config_file_path='life_mm_profiles.yaml', "
                f"recovery_state=recovery_state || '{json.dumps(incident)}'::jsonb")

    def operation(action, **fields):
        body = dict(expected_version=state['control_version'], **fields)
        code, receipt = harness.admin(port, '/recovery/' + action, body, key='baseline-' + action)
        assert code == 202, (code, receipt.get('code'))

        def done():
            result = harness.admin(port, '/recovery/operations/' + receipt['id'])[1]
            assert result['status'] != 'failed', result['blockers']
            return result if result['status'] == 'succeeded' else None

        return poll(done, description='baseline ' + action)

    check = operation('check')
    assert check['can_recover'] and not check['proposed_changes'] and not check['proposed_order_changes']
    reset = operation('reset', check_id=check['id'], confirmation_token=check['confirmation_token'])
    assert reset['stage'] == 'recovered' and reset['verification']['recovery_anchor']
    poll(acknowledged, description='reviewed baseline acknowledged')


def scenario(harness):
    path = harness.assets / 'life_mm_profiles.yaml'
    profiles = yaml.safe_load(path.read_text())
    profiles['markets']['spot'].update(buy_spreads=[.01], sell_spreads=[.01], total_amount_quote='80')
    profiles['spot_outflow'] = dict(window_seconds=300, max_net_outflow_quote='100', fee_allowance_rate='.01')
    path.write_text(yaml.safe_dump(profiles))
    harness.env['MM_SCOPED_RECOVERY_ENABLED'] = 'true'
    harness.control(submission_busy_side='buy')
    environment = harness.env['OKX_TRADING_ENV']
    assert 'MM_AUTO_RECOVERY_ENABLED' not in harness.env
    _, port = initialize(harness, cpus=2, memory_mib=1024, environment=environment)
    _baseline(harness, port)
    harness.mm_command(port, 'start', wait=False, market_mode='spot', selection='fixed',
                       profile_id='follow_market', duration_mode='until_stopped')

    def isolated():
        state = harness.admin(port, '/status')[1]
        return state if (state.get('automatic_recovery') or {}).get('isolated') else None

    before = poll(isolated, description='one uncertain Spot BUY')
    assert before['automatic_recovery']['quarantined_orders'] == 1
    identity = before['automatic_recovery']['order_id']
    harness.control(submission_busy_side=None)

    def resumed():
        state = harness.admin(port, '/status')[1]
        assert not state['recovery']['halted']
        if (state['running'] and state['session']['id'] != before['session']['id']
                and state['automatic_recovery']['phase'] == 'idle'):
            assert state['session']['request'] == before['session']['request']
            if {order['side'] for order in harness.ledger()['orders'] if order['state'] == 'live'} == {'buy', 'sell'}:
                return state
        time.sleep(4)

    after = poll(resumed, timeout=450, description=f'reviewed {environment} restart with both sides working')
    for state in (before, after):
        for key in ('process_identity', 'owner_identity'):
            assert state[key]['trading_environment'] == environment
    assert after['control_version'] == before['control_version'] + 3
    result = harness.admin(port, '/recovery?uncertain_order_id=' + identity)[1]['operation']
    assert result['stage'] == 'recovered' and result['repaired_uncertain_order']['id'] == identity
    assert harness.admin(port, '/orders/' + identity)[1]['order']['status'] == 'OrderFailure'
    posts = [row for row in harness.ledger()['requests'] if row['method'] == 'POST'
             and row['path'] == '/api/v5/trade/order' and row.get('order', {}).get('clOrdId') == identity]
    assert len(posts) == 1 and posts[0]['injected_submission_busy']
    assert posts[0]['simulated'] == ('1' if environment == 'demo' else None)
    harness.mm_command(port, 'stop')
    harness.metrics['order_recovery'] = dict(environment=environment, recovered=True, both_sides=True, original_submissions=len(posts))
