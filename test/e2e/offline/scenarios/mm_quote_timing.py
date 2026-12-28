"""Opt-in Spot ladder measurements, using only the offline exchange and temporary catalogue."""
import json
import time
from collections import Counter
from test.e2e.offline.quote_timing import ladder_step, summarize, venue_items

import yaml

from scripts.test_e2e_offline import docker, poll


def handoff(old, new):
    assert old and all(row['state'] == 'canceled' for row in old)
    last = max(int(row['uTime']) for row in old)
    assert min(int(row['cTime']) for row in new) >= last
    gaps = {}
    for side in ('buy', 'sell'):
        first = min(int(row['cTime']) for row in new if row['side'] == side)
        gaps[side] = first - max(int(row['uTime']) for row in old if row['side'] == side)
    gaps['full_ladder'] = max(int(row['cTime']) for row in new) - last
    return gaps


def scenario(harness, *, spaced=False):
    path = harness.assets / 'life_mm_profiles.yaml'
    original = path.read_bytes()
    config = yaml.safe_load(original)
    for count in range(1, 11):
        levels = {side: [dict(spread_pct=str(level)) for level in range(1, count + 1)]
                  for side in ('buy', 'sell')}
        config['profiles'][f'ladder_{count}'] = dict(scenario='sideways', quote_levels=dict(spot=levels))
    harness.env.update(ADMIN_API_ENABLED='true', ADMIN_BASIC_AUTH_ENABLED='true', ADMIN_API_USERNAME='operator',
                       ADMIN_API_PASSWORD='offline-admin', ENGINE_DIAGNOSTICS_ENABLED='true')
    try:
        path.write_text(yaml.safe_dump(config))
        # Control for the connector's 20 POSTs / 2 s plus 5% safety margin.
        # Wait before issuing the next stimulus, never inside a measured gap.
        measure(harness, 2.2 if spaced else 0)
    finally:
        path.write_bytes(original)


def measure(harness, pause):
    harness.metrics['between_stimuli_seconds'] = pause
    bot, port = harness.start('ladder', cpus=2)
    gaps = harness.metrics['handoff_ms'] = {}
    steps = {}
    expected_sessions = {}
    owner = poll(lambda: harness.state().get('owner_uuid'), description='ladder owner established')

    def working(count):
        rows = [r for r in harness.ledger()['orders'] if r['state'] in ('live', 'partially_filled')]
        if Counter(r['side'] for r in rows) == dict(buy=count, sell=count):
            return rows

    previous = set()
    for count in range(1, 11):
        harness.mm_command(port, 'switch' if previous else 'start', market_mode='spot', selection='fixed',
                           profile_id=f'ladder_{count}', duration_seconds=600)
        rows = poll(lambda: working(count), description=f'{count} working quotes per side')
        steps[count] = rows
        if previous:
            old = [r for r in harness.ledger()['orders'] if r['clOrdId'] in previous]
            assert len(old) == len(previous)
            gaps[count] = handoff(old, rows)
        previous = {r['clOrdId'] for r in rows}
        state = harness.state()
        assert state['owner_uuid'] == owner and not state['recovery_state'].get('halt')
        session = state['mm_session']
        expected_sessions.update({identity: [session['id'], session['generation']] for identity in previous})
        if pause:
            time.sleep(pause)

    for side in ('buy', 'sell'):
        quote = next(row for row in rows if row['side'] == side)
        harness.control(fill=dict(clOrdId=quote['clOrdId'], amount=quote['sz'], fee='0.001'), duplicate=True)
    poll(lambda: harness.sql('SELECT count(*) FROM trade_fills') == '2', description='two unique Spot fills')
    poll(lambda: working(10), description='full ladder after both fills')
    # One read outside the timed switches and replacements. Compare the
    # original order scopes even when a later session flushed the logs.
    order_sessions = json.loads(harness.sql(
        "SELECT json_object_agg(order_id, context->'session') FROM submission_attempts"))
    assert all(order_sessions.get(key) == scope for key, scope in expected_sessions.items()), (
        'Ladder order missing its original session or generation')

    observed = []

    def ladder_timings(entries):
        return {n: ladder_step(entries, orders, order_sessions=order_sessions) for n, orders in steps.items()}

    def trace():
        logs = docker('logs', bot)
        entries = [json.loads(line) for line in (logs.stdout + logs.stderr).splitlines()
                   if line.startswith('{') and 'Engine diagnostic ' in line]
        stream = [entry for entry in entries if json.loads(
            entry['message'].removeprefix('Engine diagnostic ')).get('event') == 'order_submission_stages']
        observed[:] = [entry['message'] for entry in stream]
        summary = summarize(stream, **venue_items(harness.ledger()))
        harness.metrics['spot_quote_timing'] = summary
        timing = ladder_timings(stream)
        harness.metrics['ladder_ms'] = timing
        return (all(timing.values()) and not summary.get('dropped') and not summary.get('incomplete_bursts')
                and summary.get('submission_batches') and not summary.get('missing_sequences') and not summary.get('invalid_batches')
                and not summary.get('unverified_submit_spans')
                and summary.get('verified_replacements') == 2 and not summary.get('unverified_replacements')
                and all(summary[side].get('fill_receipt_to_open_ms', {}).get('count') == 1 for side in ('buy', 'sell')))

    poll(trace, timeout=10, description='both replacements linked to committed fills and durable OPENs')
    if harness.env['OKX_TRADING_ENV'] == 'demo':
        # Read through the separate API child. Require the same timing evidence
        # even when the operator has no access to container logs.
        cursor, exported = '', []
        for _ in range(16):
            code, page = harness.admin(port, '/diagnostics/submissions' + cursor)
            assert code == 200 and not page['discontinuity'], code
            exported.extend(page['items'])
            if not page['has_more']:
                break
            cursor = '?cursor=' + page['next_cursor']
        else:
            raise AssertionError('Submission buffer did not drain')
        # Later completions can arrive between the two reads.
        exported = exported[:len(observed)]
        assert [entry['message'] for entry in exported] == observed
        assert summarize(exported, **venue_items(harness.ledger())) == harness.metrics['spot_quote_timing']
        assert ladder_timings(exported) == harness.metrics['ladder_ms']
        harness.metrics['admin_submission_batches'] = len(exported)
    harness.mm_command(port, 'stop')
    ledger = harness.ledger()
    assert not ledger['unknown'] and all(r['state'] in ('filled', 'canceled') for r in ledger['orders'])
    assert harness.sql('SELECT count(*) FROM trade_fills') == '2'
