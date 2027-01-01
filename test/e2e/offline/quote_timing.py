"""Summarize a bounded engine log export. Never mix monotonic clocks or print identities."""
import argparse
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path


def distribution(values):
    samples = sorted(values)
    n = len(samples)
    return dict(count=n, total=round(sum(samples), 3), max=round(samples[-1], 3),
                **{f'p{p}': round(samples[(p * n + 99) // 100 - 1], 3) for p in (50, 95, 99)})


def partition(row):
    """Account once per ns. Two observations bound a sampled wait, a single point cannot."""
    start = row.get('fill_received_at_ns', row['fill_at_ns'])
    end = row['at_ns']
    spans = []

    def add(label, left, right):
        if left is not None and right is not None and start <= left < right <= end:
            spans.append((left, right, label))

    retries = row.get('retry_waits', ())
    previous = None
    for index, wait in enumerate(retries):
        at = wait['at_ns']
        if wait['reason_code'] == 'rejected':
            submitted = wait.get('submitted_at_ns')
            add('rejected_proposal_to_submit', wait.get('proposal_at_ns'), submitted)
            add('submit_to_rejection', submitted, at)
            # Older traces retained only the first proposal and last rejection.
            # They prove one interval only when the two attempts are distinct.
            rejection = row.get('last_rejection') or {}
            if (submitted is None and index == 0 and row.get('submit_count') == row.get('proposal_count') == 2
                    and rejection.get('at_ns') == at and rejection.get('executor') and row.get('proposal_executor')
                    and rejection['executor'] == row.get('first_proposal_executor') != row['proposal_executor']
                    and at <= row.get('proposal_at_ns', 0)):
                add('rejected_proposal_to_rejection', row.get('first_proposal_at_ns'), at)
        elif previous is not None and not (index == 1 and row.get('retry_waits_dropped')):
            # A change in reason bounds an interval, not its cause. An
            # evicted history keeps the first point and a contiguous tail.
            add('retry_between_observations', previous, at)
        previous = (None if wait['reason_code'] in ('proposed', 'resubmitted')
                    else wait.get('last_observed_at_ns', at))

    # Resubmitting on the same executor reuses its original proposal time.
    # The earlier submission and retry already account for that interval.
    if retries and retries[-1]['reason_code'] == 'resubmitted':
        add('resubmit_to_intent', row.get('replacement_submit_at_ns'), row.get('intent_committed_at_ns'))
    else:
        add('proposal_to_intent', row.get('proposal_at_ns'), row.get('intent_committed_at_ns'))
    # Older traces and late joiners only bound the total gap before persistence.
    add('before_checkpoint', row.get('shutdown_account_ready_at_ns'),
        row.get('checkpoint_prefetch_at_ns', row.get('checkpoint_started_at_ns')))
    for label, begin, finish in (
        ('checkpoint_prefetch', 'checkpoint_prefetch_at_ns', 'checkpoint_writer_wait_at_ns'),
        ('checkpoint_writer_wait', 'checkpoint_writer_wait_at_ns', 'checkpoint_writer_ready_at_ns'),
        ('checkpoint_plan', 'checkpoint_writer_ready_at_ns', 'checkpoint_started_at_ns'),
        ('fill_persistence', 'fill_received_at_ns', 'fill_committed_at_ns'),
        ('account_evidence', 'account_wait_at_ns', 'account_ready_at_ns'),
        ('shutdown_account_recheck', 'shutdown_account_wait_at_ns', 'shutdown_account_ready_at_ns'),
        ('checkpoint', 'checkpoint_started_at_ns', 'checkpoint_committed_at_ns'),
        ('release_to_cycle', 'release_report_at_ns', 'first_controller_cycle_at_ns'),
        ('intent_to_permission', 'intent_committed_at_ns', 'sent_at_ns'),
        ('permission_to_headers', 'sent_at_ns', 'headers_sent_at_ns'),
        ('venue_or_network', 'headers_sent_at_ns', 'ack_observed_at_ns'),
        ('ack_publication', 'ack_observed_at_ns', 'durable_open_at_ns'),
    ):
        add(label, row.get(begin), row.get(finish))
    for field in ('proposal_waits', 'retry_waits'):
        for wait in row.get(field, ()):
            add(wait['reason_code'], wait['at_ns'], wait.get('last_observed_at_ns'))
    edges = sorted({start, end} | {t for a, b, _ in spans for t in (a, b)})
    result = Counter()
    for left, right in zip(edges, edges[1:]):
        labels = {label for a, b, label in spans if a <= left and right <= b}
        result['overlapping' if len(labels) > 1 else next(iter(labels), 'unknown')] += right - left
    return result


def _index(rows, key):
    return {hashlib.sha256(r[key].encode()).hexdigest()[:16]: (r['pair'], r['side'].lower())
            for r in rows if r['market'] == 'spot'}


def venue_items(ledger):
    return dict(orders=[dict(id=r['clOrdId'], market='spot', side=r['side'], pair=r['instId'])
                        for r in ledger['orders'] if r.get('tdMode') == 'cash'],
                fills=[dict(order_id=r['clOrdId'], market='spot', side=r['side'], pair=r['instId'])
                       for r in ledger['fills'] if r.get('instType') == 'SPOT'])


def fill_window_losses(before, after):
    """Replay one Spot pair on the venue clock, excluding profile changes and Stop.

    A zero gap is a tie at venue precision. None means no replacement by the
    end of the observation. Only a positive interval proves a measured gap.
    """
    working = ('live', 'partially_filled')
    seen = {r['clOrdId'] for r in before}
    active = {r['clOrdId'] for r in before if r['state'] in working}
    changes = {'buy': defaultdict(dict), 'sell': defaultdict(dict)}
    assert seen <= {r['clOrdId'] for r in after}
    assert len({r['instId'] for r in after}) == 1 and all(r['tdMode'] == 'cash' for r in after)
    for row in after:
        key = row['clOrdId']
        if key in seen and key not in active:
            continue
        events = changes[row['side']]
        if key not in active:
            events[int(row['cTime'])][key] = 'open'
        if row['state'] not in working:
            assert row['state'] in ('filled', 'canceled') and int(row['uTime']) >= int(row['cTime'])
            # A new order closed in its creation tick has no measurable lifetime.
            events[int(row['uTime'])][key] = row['state']

    result = {'buy': [], 'sell': []}
    for side, events in changes.items():
        current = {r['clOrdId'] for r in before if r['side'] == side and r['state'] in working}
        lost_at = None
        for timestamp, updates in sorted(events.items()):
            closing = current.intersection(updates)
            if current and closing == current:
                result[side].append(dict(terminal=sorted(updates[key] for key in closing), gap_ms=None))
                lost_at = timestamp
            current.difference_update(closing)
            current.update(key for key, state in updates.items() if state == 'open')
            if current and lost_at is not None:
                result[side][-1]['gap_ms'] = timestamp - lost_at
                lost_at = None
        assert current == {r['clOrdId'] for r in after if r['side'] == side and r['state'] in working}
    return result


def withdrawal_outcomes(logs, venue, durable):
    """Count requested levels. Missing or conflicting evidence never counts as a cancellation."""
    def opaque(identity):
        return hashlib.sha256(identity.encode()).hexdigest()[:16]

    states = {opaque(row['clOrdId']): (row['state'], durable.get(row['clOrdId'])) for row in venue}
    counts = defaultdict(Counter)
    for entry in logs:
        if entry.get('event') != 'mm_spot_withdrawal':
            continue
        refs = json.loads(entry['message'].removeprefix('Spot withdrawal requested '))
        reasons = (entry.get('withdrawal_decisions') or '').split(',')
        for i, (side, _, ids) in enumerate(refs):
            reason = reasons[i] if i < len(reasons) and reasons[i] else 'unknown'
            result = states.get(ids[0]) if len(ids) == 1 else None
            outcome = 'unverified'
            if result == ('canceled', 'OrderCancelled'):
                outcome = 'canceled'
            elif side in ('BUY', 'SELL') and result == ('filled', side.title() + 'OrderCompleted'):
                outcome = 'filled'
            counts[reason][outcome] += 1
    return {reason: dict(items) for reason, items in counts.items()}


def submission_bounds(logs):
    """Lifetime bounds from the complete producer log starting at process startup."""
    ends = Counter()
    for scope, body in _events(logs):
        if body['event'] == 'order_submission_stages' and valid_submission_batch(body):
            key = _engine(scope)
            ends[key] = max(ends[key], body['to_sequence'])
    return {key: (1, end) for key, end in ends.items()}


def _events(logs):
    seen = set()
    for log in logs:
        fields = log.get('jsonPayload', log)
        message = fields.get('message', '')
        if not message.startswith('Engine diagnostic '):
            continue
        body = json.loads(message.removeprefix('Engine diagnostic '))
        scope = tuple(fields.get(k) for k in ('revision', 'owner_uuid', 'owner_generation', 'session_id'))
        scope += (body['process_id'],)
        # Equivalent Cloud Logging exports can serialize a batch with different
        # key order. A timestamp alone can also identify multiple chunks.
        canonical = json.dumps(body, sort_keys=True, separators=(',', ':'))
        key = scope, hashlib.sha256(canonical.encode()).digest()
        if key not in seen:
            seen.add(key)
            yield scope, body


def _engine(scope):
    # Service logging attaches the current session when flushing. A Switch
    # can occur between chunks of the same burst. Never span owner or PID.
    return scope[:3] + scope[-1:]


def _burst(scope, row):
    return _engine(scope), row['burst_at_ns'], row['burst_size']


def _attempt(row):
    return row['proposal_executor'], row['order'], row['lane'], row.get('sent_at_ns')


def ladder_step(logs, orders, *, order_sessions=None):
    """Only compare a complete set of working Spot orders on one clock."""
    if not orders or len({r['instId'] for r in orders}) != 1 or any(r['tdMode'] != 'cash' for r in orders):
        return None
    expected = {hashlib.sha256(r['clOrdId'].encode()).hexdigest()[:16]: r['side'] for r in orders}
    if len(expected) != len(orders) or set(expected.values()) != {'buy', 'sell'}:
        return None
    # A paced ladder can span several proposal bursts. The session attached
    # when a batch is flushed may already be the next one. Only durable
    # attempt scopes for the exact venue IDs can join separate bursts.
    if order_sessions is not None:
        session = order_sessions.get(orders[0]['clOrdId'])
        if (not isinstance(session, list) or len(session) != 2 or not isinstance(session[0], str) or not session[0]
                or type(session[1]) is not int or session[1] < 0):
            return None
        for order in orders:
            bound = order_sessions.get(order['clOrdId'])
            if bound != session or type(bound[1]) is not int:
                return None
    matched = {}
    members = defaultdict(set)
    for scope, body in _events(logs):
        for row in body.get('completed', ()):
            order = row.get('order')
            if row['operation'] not in ('quote.buy_open', 'quote.sell_open'):
                continue
            burst = _engine(scope), row.get('burst_at_ns')
            members[burst].add(order)
            if order not in expected:
                continue
            if (row['side'] != expected[order] or row['operation'] != f"quote.{row['side']}_open"
                    or not row.get('lane') or not row.get('proposal_at_ns') or not row.get('headers_sent_at_ns')
                    or not row.get('durable_open_at_ns')
                    or not row['proposal_at_ns'] <= row['headers_sent_at_ns'] <= row['durable_open_at_ns']
                    or not row.get('burst_at_ns') or row['burst_at_ns'] > row['headers_sent_at_ns']
                    or type(row.get('burst_size')) is not int or row['burst_size'] <= 0
                    or matched.setdefault(order, (burst, row)) != (burst, row)):
                return None
    bursts = Counter(burst for burst, _ in matched.values())
    if (matched.keys() != expected.keys() or len({engine for engine, _ in bursts}) != 1
            or (len(bursts) > 1 and order_sessions is None)
            or any(bursts[burst] != row['burst_size'] or len(members[burst]) != row['burst_size']
                   for burst, row in matched.values())
            or len({row['lane'] for _, row in matched.values()}) != len(orders)):
        return None
    rows = [row for _, row in matched.values()]
    start = min(row['proposal_at_ns'] for row in rows)
    result = {side: round((min(r['headers_sent_at_ns'] for r in rows if r['side'] == side) - start) / 1e6, 3)
              for side in ('buy', 'sell')}
    for label, field in (('full_dispatch', 'headers_sent_at_ns'), ('full_open', 'durable_open_at_ns')):
        result[label] = round((max(row[field] for row in rows) - start) / 1e6, 3)
    return result


def valid_submission_batch(body):
    begin, end = body.get('from_sequence'), body.get('to_sequence')
    rows = body.get('completed', ())
    dropped = body.get('dropped_since_previous', 0)
    return (type(begin) is int and type(end) is int and 0 < begin <= end
            and type(dropped) is int and dropped >= 0 and len(rows) + dropped == end - begin + 1
            and all(row.get('completion_sequence') == i for i, row in enumerate(rows, begin + dropped)))


def summarize(logs, *, orders=None, fills=None, sequence_bounds=None):
    """Bounds must come from the producer or an independent stream, never the export under test."""
    orders, fills = _index(orders or (), 'id'), _index(fills or (), 'order_id')
    opened, pending, snapshots = {}, set(), {}
    slow, stalls = {}, {}
    submissions = defaultdict(dict)
    sequences = defaultdict(list)
    sent, acknowledged, failures = set(), set(), set()
    intervals = defaultdict(list)
    bursts, totals = defaultdict(dict), Counter()
    metric = {name: defaultdict(list) for name in ('buy', 'sell', 'bursts', 'partition_ms', 'slow_dispatch_ms', 'slow_submit_ms')}
    for scope, body in _events(logs):
        for span in body.get('slow', ()):
            slow[scope, span['id'], span['at_ns']] = span
        if body['event'] == 'engine_loop_stall':
            beat = scope, body['heartbeat_ns']
            stalls[beat] = max(body['at_ns'], stalls.get(beat, 0))
        totals['dropped'] += body.get('dropped_since_previous', 0) + body.get('dropped', 0)
        # These counters survive session switches on the same engine.
        engine = _engine(scope)
        if body['event'] == 'order_submission_stages' and ('from_sequence' in body or 'to_sequence' in body):
            if valid_submission_batch(body):
                sequences[engine].append((body['from_sequence'], body['to_sequence']))
            else:
                totals['invalid_batches'] += 1
        if 'quote_replacement' in body and body['at_ns'] > snapshots.get(engine, (0,))[0]:
            snapshots[engine] = body['at_ns'], body['quote_replacement']
        for row in body.get('pending', ()):
            pending.add((engine, row['lane'], row['order'], row['fill_at_ns']))
        for field in ('completed', 'replacements', 'submission_recent'):
            for row in body.get(field, ()):
                if (row['operation'] == 'order.submit' and row.get('order') and row.get('error') is False
                        and type(row.get('id')) is int and type(row.get('at_ns')) is int and type(row.get('end_ns')) is int):
                    submissions[engine, row['order']][row['id'], row['at_ns']] = row
                if row['operation'] == 'order.submit' and row.get('error') is True:
                    failures.add((engine, row.get('order'), row.get('id'), row.get('at_ns')))
                if row['operation'] in ('quote.buy_fill', 'quote.sell_fill'):
                    pending.add((engine, row['lane'], row['order'], row['at_ns']))
                if row['operation'] not in ('quote.buy_open', 'quote.sell_open', 'quote.buy_send', 'quote.sell_send'):
                    continue
                attempt = (engine, row['lane'], row['order'], row.get('sent_at_ns'))
                (sent if row['operation'].endswith('_send') else acknowledged).add(attempt)
                if 'burst_at_ns' in row:
                    group = bursts[_burst(scope, row)]
                    group.setdefault(_attempt(row), None)
                if row['operation'].endswith('_open'):
                    opened[scope, row['lane'], row['order'], row['at_ns']] = row

    totals['failed_submissions'] = len(failures)
    totals['sends_without_open'] = len(sent - acknowledged)
    # Partial exports can only prove internal gaps. A full-run comparison
    # also accounts for missing processes and truncated first/last batches.
    for engine in sequences.keys() | (sequence_bounds or {}).keys():
        ranges = sequences[engine]
        bounds = (sequence_bounds or {}).get(engine)
        if sequence_bounds is not None and not bounds:
            totals['invalid_batches'] += 1
        previous = bounds[0] - 1 if bounds else None
        for begin, end in sorted(ranges):
            if previous is not None:
                totals['missing_sequences'] += max(0, begin - previous - 1)
                if begin <= previous:
                    totals['invalid_batches'] += 1
            previous = max(previous or 0, end)
        if bounds:
            totals['missing_sequences'] += max(0, bounds[1] - previous)
            if previous > bounds[1] or not 0 < bounds[0] <= bounds[1]:
                totals['invalid_batches'] += 1
        totals['submission_batches'] += len(ranges)
    totals['window_complete'] = None if sequence_bounds is None else bool(
        sequence_bounds and not (totals['missing_sequences'] or totals['invalid_batches'] or totals['dropped']))

    for (scope, lane, order, _), row in opened.items():
        side = row['side']
        start = (row.get('fill_received_at_ns') or row.get('fill_at_ns')
                 or row.get('proposal_at_ns') or row.get('sent_at_ns'))
        if start is not None:
            intervals[scope, order].append((start, row['at_ns']))
        if 'burst_at_ns' in row:
            group = bursts[_burst(scope, row)]
            group[_attempt(row)] = row
        proposal = row.get('proposal_at_ns')
        write = row.get('headers_sent_at_ns')
        if proposal is None or write is None:
            attempts = []
        else:
            attempts = [s for s in submissions.get((_engine(scope), order), {}).values()
                        if proposal <= s['at_ns'] <= write <= s['end_ns']]
        if len(attempts) != 1:
            totals['unverified_submit_spans'] += 1
        if proposal is not None and write is not None and write - proposal > 250_000_000:
            # Subspans explain the write. Do not add them to the enclosing
            # stage totals or guess which attempt sent a retried order.
            if len(attempts) == 1:
                for key in ('admission_slot_wait_ms', 'recorder_lock_wait_ms', 'admission_wallet_wait_ms',
                            'admission_fill_wait_ms', 'admission_outflow_wait_ms', 'throttle_wait_ms',
                            'final_authority_ms', 'final_slot_wait_ms', 'final_wallet_wait_ms',
                            'final_fill_wait_ms', 'final_outflow_wait_ms', 'final_owner_read_ms', 'final_journal_ms'):
                    value = attempts[0].get(key)
                    if type(value) in (int, float) and 0 <= value <= (write - proposal) / 1e6 + .001:
                        metric['slow_submit_ms'][key].append(value)
            else:
                totals['slow_submit_unverified'] += 1
            intent, permission = row.get('intent_committed_at_ns'), row.get('sent_at_ns')
            if intent is not None and permission is not None and proposal <= intent <= permission <= write:
                stages = metric['slow_dispatch_ms']
                stages['proposal_to_intent'].append((intent - proposal) / 1e6)
                stages['intent_to_permission'].append((permission - intent) / 1e6)
                stages['permission_to_headers'].append((write - permission) / 1e6)
            else:
                totals['slow_dispatch_unattributed'] += 1
        for name, left, right in (
            ('first_to_final_proposal_ms', 'first_proposal_at_ns', 'proposal_at_ns'),
            ('proposal_to_write_ms', 'proposal_at_ns', 'headers_sent_at_ns'),
            ('proposal_to_open_ms', 'proposal_at_ns', 'durable_open_at_ns'),
            ('fill_receipt_to_open_ms', 'fill_received_at_ns', 'durable_open_at_ns'),
        ):
            if name.startswith('fill_') and 'fill_to_open_ms' not in row:
                continue
            a, b = row.get(left), row.get(right)
            if a is not None and b is not None and a <= b:
                metric[side][name].append((b - a) / 1e6)
        if 'fill_to_open_ms' not in row:
            continue
        release = row.get('release_report_at_ns')
        # The same executor may resubmit without a second controller proposal.
        if (row.get('proposal_count') == 1 and row.get('submit_count') == 1
                and not row.get('last_rejection') and not row.get('retry_waits')
                and proposal == row.get('first_proposal_at_ns')
                and release and proposal and write and row['fill_at_ns'] <= release <= proposal <= write <= row['at_ns']):
            metric[side]['release_report_to_first_write_ms'].append((write - release) / 1e6)
        pending.discard((_engine(scope), lane, row['replaces'], row['fill_at_ns']))
        pair_side = orders.get(order)
        verified = pair_side and pair_side[1] == side and pair_side == fills.get(row['replaces'])
        totals['verified_replacements' if verified else 'unverified_replacements'] += 1
        metric[side]['sampled_fill_to_open_ms'].append(row['fill_to_open_ms'])
        for reason, elapsed in partition(row).items():
            metric['partition_ms'][reason].append(elapsed / 1e6)

    for (_, start, size), group in bursts.items():
        if len(group) != size or len({key[0] for key in group}) != size or not all(
            r and r.get('headers_sent_at_ns') and r.get('durable_open_at_ns')
            and start <= r['headers_sent_at_ns'] <= r['durable_open_at_ns'] for r in group.values()
        ):
            totals['incomplete_bursts'] += 1
            continue
        for name, field in [('last_open_ms', 'durable_open_at_ns'), ('last_write_ms', 'headers_sent_at_ns')]:
            metric['bursts'][name].append((max(r[field] for r in group.values()) - start) / 1e6)
    counters = Counter()
    for _, snapshot in snapshots.values():
        for stats in snapshot.values():
            for key in ('completed', 'expired', 'superseded', 'evicted', 'unlinked_open'):
                counters[key] += stats[key]
    linked = sum(any(a < span['end_ns'] and b > start
                     for a, b in intervals.get((scope, span.get('order')), ()))
                 for (scope, _, start), span in slow.items())
    overlap = sum(any(a < end and b > start for (owner, _), times in intervals.items()
                      if owner == scope for a, b in times) for (scope, start), end in stalls.items())
    correlation = dict(slow_spans=len(slow), linked_spans=linked, stalls=len(stalls), overlapping_stalls=overlap)
    return dict(correlation=correlation, pending=len(pending), lifetime_counters=dict(counters), **totals,
                **{k: {m: distribution(v) for m, v in values.items()} for k, values in metric.items()})


def records(path):
    text = path.read_text()
    if text.lstrip().startswith('['):
        yield from json.loads(text)
    else:
        for line in text.splitlines():
            if line.startswith('{') and 'Engine diagnostic ' in line:
                yield json.loads(line)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('logs', nargs='+', type=Path)
    parser.add_argument('--orders', type=Path, help='JSON array of admin order items')
    parser.add_argument('--fills', type=Path, help='JSON array of admin fill items')
    parser.add_argument('--ledger', type=Path, help='Offline simulator exchange-ledger.json')
    args = parser.parse_args()
    if args.ledger and (args.orders or args.fills) or bool(args.orders) != bool(args.fills):
        parser.error('Supply --ledger or both --orders and --fills for history checks')
    history = {}
    if args.ledger:
        history = venue_items(json.loads(args.ledger.read_text()))
    elif args.orders:
        history = dict(orders=json.loads(args.orders.read_text()), fills=json.loads(args.fills.read_text()))
    print(json.dumps(summarize((item for path in args.logs for item in records(path)), **history), indent=2))
