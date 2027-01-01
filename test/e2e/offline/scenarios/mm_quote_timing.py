"""Opt-in Spot ladder measurements, using only the offline exchange and temporary catalogue."""
import json
import random
import time
from collections import Counter
from test.e2e.offline.quote_timing import (
    fill_window_losses,
    ladder_step,
    submission_bounds,
    summarize,
    venue_items,
    withdrawal_outcomes,
)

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


def scenario(harness, *, spaced=False, fill_tie=False):
    path = harness.assets / 'life_mm_profiles.yaml'
    original = path.read_bytes()
    config = yaml.safe_load(original)
    for count in range(1, 11):
        levels = {side: [dict(spread_pct=str(level)) for level in range(1, count + 1)]
                  for side in ('buy', 'sell')}
        config['profiles'][f'ladder_{count}'] = dict(scenario='sideways', quote_levels=dict(spot=levels))
    harness.env.update(ADMIN_API_ENABLED='true', ADMIN_BASIC_AUTH_ENABLED='true', ADMIN_API_USERNAME='operator',
                       ADMIN_API_PASSWORD='offline-admin', ENGINE_DIAGNOSTICS_ENABLED='true')
    if fill_tie:
        assert harness.env['OKX_TRADING_ENV'] == 'demo'
        harness.control(prepare_fill_tie=True)
    try:
        path.write_text(yaml.safe_dump(config))
        # Control for the connector's 20 POSTs / 2 s plus 5% safety margin.
        # Wait before issuing the next stimulus, never inside a measured gap.
        measure(harness, 2.2 if spaced else 0, fill_tie=fill_tie)
    finally:
        path.write_bytes(original)


class SubmissionExport:
    """Follow the API child from startup so eviction cannot silently trim a busy run."""

    def __init__(self, harness, port):
        self.harness, self.port = harness, port
        self.items = []
        self.cursor = ''

    def drain(self):
        for _ in range(16):
            code, page = self.harness.admin(self.port, '/diagnostics/submissions' + self.cursor)
            assert code == 200 and not page['discontinuity'], f'Submission stream interrupted (HTTP {code})'
            self.items.extend(page['items'])
            cursor = page['next_cursor']
            assert int(cursor.rsplit('-', 1)[1]) == len(self.items), 'Incomplete submission stream prefix'
            self.cursor = '?cursor=' + cursor
            if not page['has_more']:
                return
        raise AssertionError('Submission buffer did not drain')


def measure(harness, pause, *, fill_tie=False):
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

    export = SubmissionExport(harness, port) if harness.env['OKX_TRADING_ENV'] == 'demo' else None
    if export:
        export.drain()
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
        if export:
            export.drain()
        if pause:
            time.sleep(pause)

    before = harness.ledger()['orders']
    assert {r['clOrdId'] for r in before if r['state'] in ('live', 'partially_filled')} == previous
    seed = 20270101
    randomizer = random.Random(seed)
    if fill_tie:
        harness.metrics['fill_tie_seed'] = seed
    for side in ('buy', 'sell'):
        levels = [r for r in rows if r['side'] == side]
        quote = randomizer.choice(sorted(levels, key=lambda r: r['px'])) if fill_tie else levels[0]
        harness.control(fill=dict(clOrdId=quote['clOrdId'], amount=quote['sz'], fee='0.001'), duplicate=True)
    if fill_tie:
        harness.control(private_allocation_tie=True)
    poll(lambda: harness.sql('SELECT count(*) FROM trade_fills') == '2', description='two unique Spot fills')
    poll(lambda: working(10), description='full ladder after both fills')
    # Capture a lower bound on the final sequence before reading the logs.
    # The last API page can include additional completions by the time we compare.
    if export:
        export.drain()
    # Compare original scopes even when a later session flushed the logs.
    order_sessions = json.loads(harness.sql(
        "SELECT json_object_agg(order_id, context->'session') FROM submission_attempts"))
    assert all(order_sessions.get(key) == scope for key, scope in expected_sessions.items()), (
        'Ladder order missing its original session or generation')

    observed, bounds, withdrawals = [], {}, []

    def ladder_timings(entries):
        return {n: ladder_step(entries, orders, order_sessions=order_sessions) for n, orders in steps.items()}

    def trace():
        logs = docker('logs', bot)
        entries = [json.loads(line) for line in (logs.stdout + logs.stderr).splitlines()
                   if line.startswith('{') and any(token in line for token in (
                       'Engine diagnostic ', 'mm_spot_withdrawal', 'okx_wallet_recheck', 'mm_spot_fill_read_review'))]
        if fill_tie:
            ties = [row for row in entries if row.get('event') == 'okx_wallet_recheck'
                    and row.get('reason_code') == 'wallet_private_tie' and row.get('asset') == 'USDT']
            harness.metrics['private_ties'] = len(ties)
            if ties:
                # Older reference images omit these counters. Missing is not zero.
                harness.metrics['last_private_tie'] = {
                    key: ties[-1][key] for key in ('wallet_book_cause', 'wallet_fill_reads_total',
                                                   'wallet_fill_books_total', 'wallet_fill_handoffs_total',
                                                   'wallet_fill_read_result') if key in ties[-1]}
            harness.metrics['fill_read_reviews'] = sum(row.get('event') == 'mm_spot_fill_read_review' for row in entries)
        withdrawals[:] = [row for row in entries if row.get('event') == 'mm_spot_withdrawal']
        stream = [entry for entry in entries if entry.get('message', '').startswith('Engine diagnostic ') and json.loads(
            entry['message'].removeprefix('Engine diagnostic ')).get('event') == 'order_submission_stages']
        observed[:] = [entry['message'] for entry in stream]
        bounds.update(submission_bounds(stream))
        if export and len(observed) < len(export.items):
            return False
        summary = summarize(stream, sequence_bounds=bounds, **venue_items(harness.ledger()))
        harness.metrics['spot_quote_timing'] = summary
        timing = ladder_timings(stream)
        harness.metrics['ladder_ms'] = timing
        return (summary['window_complete'] and not summary['pending'] and not summary['sends_without_open']
                and all(timing.values()) and not summary.get('dropped') and not summary.get('incomplete_bursts')
                and summary.get('submission_batches') and not summary.get('missing_sequences') and not summary.get('invalid_batches')
                and not summary.get('unverified_submit_spans')
                and summary.get('verified_replacements') == 2 and not summary.get('unverified_replacements')
                and all(summary[side].get('fill_receipt_to_open_ms', {}).get('count') == 1 for side in ('buy', 'sell')))

    poll(trace, timeout=10, description='both replacements linked to committed fills and durable OPENs')
    if fill_tie:
        assert harness.metrics['private_ties'], 'Seeded allocation dispute was not observed by the connector'
    if export:
        export.drain()
        exported = export.items[:len(observed)]
        assert [entry['message'] for entry in exported] == observed
        assert summarize(exported, sequence_bounds=bounds, **venue_items(harness.ledger())) == harness.metrics['spot_quote_timing']
        assert ladder_timings(exported) == harness.metrics['ladder_ms']
        harness.metrics['admin_submission_batches'] = len(exported)
    assert harness.state()['owner_uuid'] == owner
    harness.metrics['fill_window_losses'] = fill_window_losses(before, harness.ledger()['orders'])
    harness.mm_command(port, 'stop')
    ledger = harness.ledger()
    durable = json.loads(harness.sql("SELECT json_object_agg(id, last_status) FROM orders"))
    harness.metrics['withdrawal_outcomes'] = withdrawal_outcomes(withdrawals, ledger['orders'], durable)
    assert not ledger['unknown'] and all(r['state'] in ('filled', 'canceled') for r in ledger['orders'])
    assert harness.sql('SELECT count(*) FROM trade_fills') == '2'
