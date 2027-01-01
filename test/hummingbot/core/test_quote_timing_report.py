import hashlib
import json
from test.e2e.offline.quote_timing import partition, summarize


def event(*rows, generation=1, process=8, **fields):
    payload = dict(event=fields.pop('event', 'order_submission_stages'), process_id=process, completed=list(rows), **fields)
    return dict(revision='rev', session_id='private', owner_generation=generation, owner_uuid='owner',
                message='Engine diagnostic ' + json.dumps(payload))


def opened(executor='a', **kwargs):
    identity = hashlib.sha256(executor.encode()).hexdigest()[:16]
    row = dict(operation='quote.buy_open', side='buy', lane='lane', order=identity,
               at_ns=20_000_000, burst_at_ns=1, burst_size=2, proposal_at_ns=5_000_000,
               proposal_executor=executor, headers_sent_at_ns=10_000_000, durable_open_at_ns=20_000_000)
    return {**row, **kwargs}


def test_distinct_attempts_in_one_process_required_to_confirm_burst():
    first, second = opened(), opened('b', at_ns=21_000_000, durable_open_at_ns=21_000_000)
    partial = summarize([event(first), event(first), event(second, generation=2), event(second, process=7)])
    assert partial['incomplete_bursts'] == 3 and not partial['bursts']
    result = summarize([event(first, second), event(first, second)])
    assert result['bursts']['last_open_ms']['p95'] == 21
    assert result['bursts']['last_write_ms']['count'] == 1
    assert result['buy']['proposal_to_write_ms']['count'] == 2
    assert 'private' not in json.dumps(result)
    assert summarize([event(first, opened('b', headers_sent_at_ns=None))])['incomplete_bursts'] == 1


def test_withdrawal_account_recheck_needs_two_observations_and_can_overlap_a_report():
    row = dict(fill_at_ns=0, at_ns=100, shutdown_account_wait_at_ns=10, report_deferred_at_ns=20)
    assert partition(row) == {'unknown': 100}
    row.update(shutdown_account_ready_at_ns=60, checkpoint_started_at_ns=50, checkpoint_committed_at_ns=70)
    assert partition(row) == {'unknown': 40, 'shutdown_account_recheck': 40, 'overlapping': 10, 'checkpoint': 10}


def test_unknown_gaps_and_overlapping_waits_are_not_charged_twice():
    row = dict(fill_at_ns=0, at_ns=100, checkpoint_started_at_ns=10, checkpoint_committed_at_ns=30,
               proposal_waits=[dict(at_ns=20, last_observed_at_ns=50, reason_code='account_balance_unavailable'),
                               dict(at_ns=50, reason_code='inventory_skew_sell_below_minimum')],
               sent_at_ns=60, headers_sent_at_ns=70, ack_observed_at_ns=90, durable_open_at_ns=100)
    assert partition(row) == dict(checkpoint=10, overlapping=10, account_balance_unavailable=20,
                                  permission_to_headers=10, venue_or_network=20, ack_publication=10, unknown=20)


def test_retry_partitions_observed_waits_separately_from_the_unsampled_intervals():
    row = dict(fill_at_ns=0, at_ns=150, proposal_at_ns=140, intent_committed_at_ns=150, retry_waits=[
        dict(reason_code='rejected', proposal_at_ns=20, submitted_at_ns=30, at_ns=50),
        dict(reason_code='resubmitted', at_ns=60),
        dict(reason_code='rejected', submitted_at_ns=60, at_ns=70),
        dict(reason_code='level_price_occupied', at_ns=80, last_observed_at_ns=120),
        dict(reason_code='entry_fill_pending', at_ns=130),
        dict(reason_code='proposed', at_ns=140),
    ])
    assert partition(row) == dict(unknown=20, rejected_proposal_to_submit=10, submit_to_rejection=30,
                                  retry_between_observations=40, level_price_occupied=40, proposal_to_intent=10)
    # The retained first sample cannot bridge an evicted prefix of retry history.
    row['retry_waits_dropped'] = 2
    assert partition(row)['unknown'] == 30
    assert partition(row)['retry_between_observations'] == 30


def test_resubmission_does_not_charge_the_original_proposal_twice():
    row = dict(fill_at_ns=0, at_ns=100, proposal_at_ns=10, intent_committed_at_ns=100,
               replacement_submit_at_ns=80, retry_waits=[
                   dict(reason_code='rejected', proposal_at_ns=10, submitted_at_ns=30, at_ns=50),
                   dict(reason_code='resubmitted', at_ns=80)])
    assert partition(row) == dict(unknown=10, rejected_proposal_to_submit=20, submit_to_rejection=20,
                                  retry_between_observations=30, resubmit_to_intent=20)


def test_retry_without_contiguous_evidence_does_not_impute_a_price_wait():
    row = dict(fill_at_ns=0, at_ns=100, retry_waits=[
        dict(reason_code='rejected', at_ns=10),
        dict(reason_code='level_price_occupied', at_ns=30),
        dict(reason_code='proposed', at_ns=50)])
    assert partition(row) == dict(unknown=60, retry_between_observations=40)
    row['retry_waits'].pop()
    assert partition(row) == dict(unknown=80, retry_between_observations=20)


def test_legacy_trace_links_only_the_exact_rejected_executor_before_reproposal():
    row = dict(fill_at_ns=0, at_ns=100, first_proposal_at_ns=10, first_proposal_executor='first',
               proposal_at_ns=90, proposal_executor='next', submit_count=2, proposal_count=2,
               last_rejection=dict(at_ns=40, executor='first'),
               retry_waits=[dict(reason_code='rejected', at_ns=40), dict(reason_code='proposed', at_ns=90)])
    assert partition(row) == dict(unknown=20, rejected_proposal_to_rejection=30, retry_between_observations=50)
    for change in (dict(first_proposal_executor='different'), dict(submit_count=3),
                   dict(last_rejection=dict(at_ns=25, executor='first'))):
        assert partition({**row, **change}) == dict(unknown=50, retry_between_observations=50)


def test_warning_and_batch_deduplicate_and_validate_against_both_ledger_legs():
    row = opened(replaces='filled', fill_at_ns=1, fill_to_open_ms=20)
    warning = event(replacements=[row], pending=[dict(side='buy', order='filled', lane='lane', fill_at_ns=1)])
    logs = [warning, event(row, dropped_since_previous=3)]
    result = summarize(logs, orders=[dict(id='a', market='spot', pair='X-Y', side='BUY')], fills=[])
    assert result['unverified_replacements'] == 1
    assert result['pending'] == 0 and result['dropped'] == 3
    row['replaces'] = hashlib.sha256(b'original').hexdigest()[:16]
    result = summarize([event(row)], orders=[dict(id='a', market='spot', pair='X-Y', side='BUY')],
                       fills=[dict(order_id='original', market='spot', pair='X-Y', side='BUY')])
    assert result['verified_replacements'] == 1
    assert 'fill_receipt_to_open_ms' not in result['buy']


def test_slow_spans_and_stalls_only_join_inside_same_process_and_attempt():
    row = opened(replaces='prior', fill_at_ns=1, fill_to_open_ms=20)
    span = dict(operation='order.submit', order=row['order'], at_ns=6, end_ns=15, duration_ms=.000009, id=2)
    other = dict(span, order='other', id=4)
    stall = event(process=10, event='engine_loop_stall', heartbeat_ns=5, at_ns=20)
    result = summarize([event(row), event(slow=[span, other]), event(slow=[span]), stall])
    assert result['correlation'] == {'slow_spans': 2, 'linked_spans': 1, 'stalls': 1, 'overlapping_stalls': 0}
    same_process = event(event='engine_loop_stall', heartbeat_ns=5, at_ns=20)
    assert summarize([event(row), same_process])['correlation']['overlapping_stalls'] == 1


def test_venue_ledger_keeps_spot_and_swap_separate():
    from test.e2e.offline.quote_timing import venue_items

    row = opened(replaces=hashlib.sha256(b'old').hexdigest()[:16], fill_at_ns=1, fill_to_open_ms=20)
    ledger = dict(orders=[dict(instId='LIFE-USDT', tdMode='cash', clOrdId='a', side='buy')],
                  fills=[dict(instType='SWAP', instId='LIFE-USDT', clOrdId='old', side='buy')])
    assert summarize([event(row)], **venue_items(ledger))['unverified_replacements'] == 1
    ledger['fills'][0]['instType'] = 'SPOT'
    assert summarize([event(row)], **venue_items(ledger))['verified_replacements'] == 1


def test_ladder_gap_requires_both_sides_and_all_prior_orders_terminal():
    from test.e2e.offline.scenarios.mm_quote_timing import handoff

    import pytest

    old = [dict(side='buy', state='canceled', uTime='5'), dict(side='sell', state='canceled', uTime='7')]
    new = [dict(side='buy', cTime='9'), dict(side='sell', cTime='10'),
           dict(side='buy', cTime='15'), dict(side='sell', cTime='11')]
    assert handoff(old, new) == dict(buy=4, sell=3, full_ladder=8)
    with pytest.raises(AssertionError):
        handoff(old, [dict(new[0], cTime='6'), *new[1:]])
    with pytest.raises(AssertionError):
        handoff([dict(old[0], state='live'), old[1]], new)


def test_step_needs_exact_venue_orders_distinct_lanes_and_one_clock():
    from test.e2e.offline.quote_timing import ladder_step

    orders = [dict(clOrdId=k, instId='BTC-USDT', tdMode='cash', side=side)
              for k, side in [('a', 'buy'), ('b', 'sell')]]
    buy = opened()
    sell = opened('b', lane='sell', operation='quote.sell_open', side='sell')
    logs = [event(buy, sell)]
    assert ladder_step(logs, orders) == dict(buy=5., sell=5., full_dispatch=5., full_open=15.)
    assert ladder_step(logs * 2, orders) == ladder_step(logs, orders)
    assert ladder_step([event(buy), event(sell, process=3)], orders) is None
    assert ladder_step([event(buy, dict(sell, lane=buy['lane']))], orders) is None
    assert ladder_step([event(buy, dict(sell, headers_sent_at_ns=None))], orders) is None
    assert ladder_step([event(buy, dict(sell, side='buy'))], orders) is None
    assert ladder_step(logs, [*orders, dict(orders[0], clOrdId='x')]) is None
    assert ladder_step(logs, [orders[0], dict(orders[1], instId='ETH-USDT')]) is None


def test_lifetime_counters_are_per_engine_across_switches():
    counts = dict(completed=1, expired=0, superseded=0, evicted=0, unlinked_open=2)
    first = event(at_ns=1, quote_replacement={'buy': counts})
    second = dict(event(at_ns=2, quote_replacement={'buy': dict(counts, unlinked_open=4)}), session_id='second')
    assert summarize([second, first])['lifetime_counters']['unlinked_open'] == 4


def test_wait_for_evidence_requires_both_observations_and_keeps_unexplained_time():
    row = dict(fill_at_ns=0, at_ns=100, account_wait_at_ns=5, account_ready_at_ns=65,
               release_report_at_ns=72, first_controller_cycle_at_ns=82,
               proposal_at_ns=85, intent_committed_at_ns=90, sent_at_ns=96, headers_sent_at_ns=99)
    assert partition(row) == dict(account_evidence=60, release_to_cycle=10,
                                  proposal_to_intent=5, intent_to_permission=6, permission_to_headers=3, unknown=16)
    row.pop('account_ready_at_ns')
    assert 'account_evidence' not in partition(row)
    assert partition(row)['unknown'] == 76


def test_release_to_first_dispatch_does_not_use_a_later_retry():
    row = opened(fill_at_ns=1, fill_to_open_ms=20, replaces='old', release_report_at_ns=2_000_000,
                 first_proposal_at_ns=5_000_000, proposal_count=1, submit_count=1)
    assert summarize([event(row)])['buy']['release_report_to_first_write_ms']['p95'] == 8
    for changed in (dict(proposal_count=2), dict(submit_count=2), dict(submit_count=None),
                    dict(last_rejection={'reason_code': 'order_failure'}), dict(retry_waits=[{'at_ns': 8_000_000, 'reason_code': 'rejected'}]),
                    dict(release_report_at_ns=6_000_000), dict(headers_sent_at_ns=None)):
        assert 'release_report_to_first_write_ms' not in summarize([event({**row, **changed})])['buy']


def test_slow_dispatch_breakdown_requires_ordered_complete_markers():
    row = opened(burst_size=1, proposal_at_ns=1, intent_committed_at_ns=50_000_001,
                 sent_at_ns=257_000_001, headers_sent_at_ns=258_000_001, durable_open_at_ns=270_000_001,
                 at_ns=270_000_001)
    for changed in (dict(intent_committed_at_ns=None), dict(sent_at_ns=2)):
        result = summarize([event({**row, **changed})])
        assert result['slow_dispatch_unattributed'] == 1 and not result['slow_dispatch_ms']
    result = summarize([event(row), event(row)])
    assert {key: values['total'] for key, values in result['slow_dispatch_ms'].items()} == {
        'proposal_to_intent': 50, 'intent_to_permission': 207, 'permission_to_headers': 1}
    assert not summarize([event(dict(row, sent_at_ns=250_000_001, headers_sent_at_ns=250_000_001))])['slow_dispatch_ms']


def test_sequence_gaps_exclude_out_of_window_prefix_and_separate_owner_restart():
    first = event(opened(completion_sequence=101), from_sequence=101, to_sequence=101)
    last = event(opened(completion_sequence=105), from_sequence=104, to_sequence=105, dropped_since_previous=1)
    other = event(opened(completion_sequence=102), from_sequence=102, to_sequence=102, generation=2)
    report = summarize([last, first, other, first])
    assert report['missing_sequences'] == 2
    assert report['dropped'] == 1
    middle = event(opened(completion_sequence=102), opened(completion_sequence=103), from_sequence=102, to_sequence=103)
    assert summarize([last, first, middle])['missing_sequences'] == 0


def test_sequence_report_detects_incomplete_rows_within_batch():
    broken = event(opened(completion_sequence=1), opened(completion_sequence=1), from_sequence=1, to_sequence=2)
    assert summarize([broken])['invalid_batches'] == 1


def test_slow_write_joins_only_one_submit_for_the_same_order_and_clock():
    row = opened(burst_size=1, proposal_at_ns=1, intent_committed_at_ns=50_000_001,
                 sent_at_ns=257_000_001, headers_sent_at_ns=258_000_001, durable_open_at_ns=270_000_001,
                 at_ns=270_000_001)
    submit = dict(id=1, operation='order.submit', order=row['order'], at_ns=10, end_ns=280_000_000,
                  throttle_wait_ms=190, final_authority_ms=10, final_slot_wait_ms=3, final_wallet_wait_ms=4,
                  final_owner_read_ms=1, final_journal_ms=2, admission_wallet_wait_ms=20, recorder_lock_wait_ms=5,
                  error=False)
    logs = [event(row), event(submit), event(submit), event(submit, process=9), event(dict(submit, order='other'))]
    report = summarize(logs)
    assert report['slow_submit_ms']['throttle_wait_ms']['total'] == 190
    assert report['slow_submit_ms']['final_authority_ms']['total'] == 10
    for key in ('final_slot_wait_ms', 'final_wallet_wait_ms', 'final_owner_read_ms', 'final_journal_ms',
                'admission_wallet_wait_ms', 'recorder_lock_wait_ms'):
        assert report['slow_submit_ms'][key]['total'] == submit[key]
    for other in ([event(dict(submit, end_ns=200))], [event(submit, process=9)],
                  [event(submit), event(dict(submit, id=2))]):
        report = summarize([event(row), *other])
        assert not report['slow_submit_ms'] and report['slow_submit_unverified'] == 1


def test_switch_between_emissions_keeps_exact_attempt_on_one_engine_clock():
    from test.e2e.offline.quote_timing import ladder_step

    buy = opened(sent_at_ns=9_000_000)
    sell = opened('b', lane='sell', operation='quote.sell_open', side='sell', sent_at_ns=9_100_000)
    sent = dict(buy, operation='quote.buy_send', at_ns=buy['sent_at_ns'])
    orders = [dict(clOrdId=k, instId='BTC-USDT', tdMode='cash', side=side)
              for k, side in [('a', 'buy'), ('b', 'sell')]]
    logs = [event(sent), dict(event(buy), session_id='next'), dict(event(sell), session_id='next')]
    assert summarize(logs).get('incomplete_bursts', 0) == 0
    assert ladder_step([event(buy), logs[2]], orders) is not None
    for changed in (dict(order='other'), dict(lane='other'), dict(sent_at_ns=1), dict(proposal_executor='other')):
        assert summarize([event(dict(sent, **changed)), *logs[1:]])['incomplete_bursts']
    assert ladder_step([event(buy), dict(event(dict(sell, burst_at_ns=2)), session_id='next')], orders) is None


def test_report_counts_missing_submit_evidence_independently_of_batch_overflow():
    first, second = opened(), opened('b', lane='sell', side='sell', operation='quote.sell_open')
    span = dict(id=1, operation='order.submit', order=first['order'], at_ns=6_000_000, end_ns=21_000_000, error=False)
    report = summarize([event(first, span), event(second, span)])
    assert report['unverified_submit_spans'] == 1 and report['dropped'] == 0


def test_same_timestamp_sequence_chunks_deduplicate_after_reordering():
    chunks = [event(opened(completion_sequence=i), from_sequence=i - 1, to_sequence=i, at_ns=50,
                    dropped_since_previous=1) for i in (2, 4)]
    replay = dict(chunks[0], message='Engine diagnostic ' + json.dumps(
        json.loads(chunks[0]['message'].removeprefix('Engine diagnostic ')), sort_keys=True))
    report = summarize([chunks[1], replay, chunks[0], dict(chunks[0], revision='next')])
    assert report['missing_sequences'] == 0
    assert report['dropped'] == 3


def test_paced_ladder_requires_complete_bursts_and_durable_session_for_each_order():
    from test.e2e.offline.quote_timing import ladder_step

    orders = [dict(clOrdId=str(i), instId='BTC-USDT', tdMode='cash', side=('buy', 'sell')[i % 2]) for i in range(6)]
    sessions = {row['clOrdId']: ['session', 1] for row in orders}
    rows = [opened(str(i), lane=f'level-{i}', side=row['side'], operation=f"quote.{row['side']}_open",
                   burst_size=4 if i < 4 else 2, burst_at_ns=1 if i < 4 else 30_000_000,
                   proposal_at_ns=5_000_000 if i < 4 else 30_000_000,
                   headers_sent_at_ns=10_000_000 if i < 4 else 40_000_000,
                   durable_open_at_ns=20_000_000 if i < 4 else 55_000_000)
            for i, row in enumerate(orders)]
    first, second = event(*rows[:4]), dict(event(*rows[4:]), session_id='flushed-later')
    logs = [second, first, second]
    assert ladder_step(logs, orders) is None
    assert ladder_step(logs, orders, order_sessions=sessions) == dict(buy=5., sell=5., full_dispatch=35., full_open=50.)
    for wrong in (None, ['', 1], ['session', True], ['session', 2], ['other', 1]):
        assert ladder_step(logs, orders, order_sessions={**sessions, '5': wrong}) is None
    assert ladder_step([first, event(*rows[4:], process=7)], orders, order_sessions=sessions) is None
    for extra in (dict(rows[-1], burst_size=3), dict(rows[-1], lane='level-0'), dict(rows[-1], burst_at_ns=1)):
        assert ladder_step([first, event(rows[4], extra)], orders, order_sessions=sessions) is None
    assert ladder_step([first, event(rows[4])], orders, order_sessions=sessions) is None
    assert ladder_step([*logs, event(opened('outside', burst_size=4))], orders, order_sessions=sessions) is None


def test_qualification_requires_both_edges_per_engine_even_with_duplicate_batches():
    engine = ('rev', 'owner', 1, 8)
    bounds = {engine: (1, 3)}
    batches = [event(opened(completion_sequence=i), from_sequence=i, to_sequence=i) for i in range(1, 4)]
    for logs, missing in (([], 3), (batches[:2], 1), (batches[1:], 1), ([batches[1]] * 2, 2),
                          (batches + batches, 0), (list(reversed(batches)), 0)):
        result = summarize(logs, sequence_bounds=bounds)
        assert result['missing_sequences'] == missing
        assert result['window_complete'] is (missing == 0)
    assert summarize(batches)['window_complete'] is None
    assert not summarize([*batches, event(opened(completion_sequence=1), process=9,
                                          from_sequence=1, to_sequence=1)], sequence_bounds=bounds)['window_complete']
    assert not summarize([event(from_sequence=1, to_sequence=3, dropped_since_previous=3)],
                         sequence_bounds=bounds)['window_complete']


def test_no_open_and_late_open_do_not_disappear_from_a_healthy_percentile():
    fill = dict(operation='quote.buy_fill', lane='lane', order='prior', at_ns=4)
    sent = opened(operation='quote.buy_send', replaces='prior', sent_at_ns=10, fill_at_ns=4)
    final = opened(replaces='prior', sent_at_ns=10, fill_at_ns=4, fill_to_open_ms=20,
                   first_proposal_at_ns=2_000_000, proposal_count=2)
    failed = dict(operation='order.submit', order='lost', error=True, at_ns=9, id=5)
    trace = event(fill, sent, failed)
    for logs in ([trace], [trace, event(final, generation=2)]):
        report = summarize(logs)
        assert report['pending'] == report['sends_without_open'] == report['failed_submissions'] == 1
    result = summarize([event(final), trace, trace])
    assert result['pending'] == result['sends_without_open'] == 0
    assert result['buy']['first_to_final_proposal_ms']['p95'] == 3
    assert result['failed_submissions'] == 1


def test_withdrawal_outcomes_require_matching_durable_and_exchange_evidence():
    from test.e2e.offline.quote_timing import withdrawal_outcomes

    refs = [['BUY', 'opaque', [hashlib.sha256(b'local').hexdigest()[:16]]], ['SELL', 'another', []]]
    logs = [dict(event='mm_spot_withdrawal', withdrawal_decisions='quote_refresh,other',
                 message='Spot withdrawal requested ' + json.dumps(refs))]
    venue = [dict(clOrdId='local', state='canceled')]
    assert withdrawal_outcomes(logs, venue, {'local': 'OrderCancelled'}) == {
        'quote_refresh': {'canceled': 1}, 'other': {'unverified': 1}}
    assert withdrawal_outcomes(logs, venue, {'local': 'BuyOrderCompleted'})['quote_refresh'] == {'unverified': 1}


def test_seeded_wallet_tie_keeps_principal_and_leaves_the_signed_fixture_consistent():
    import asyncio
    from decimal import Decimal
    from test.e2e.offline.exchange import Exchange
    from unittest.mock import AsyncMock

    account = dict(uTime='500', details=[dict(ccy='USDT', cashBal='100', availBal='100', eq='100', uTime='500')])
    exchange = Exchange(dict(balances=dict(data=[account])))
    exchange.broadcast = AsyncMock()
    # The borrowed connector fixture carries a historical freeze even though
    # the offline venue models all cash as available.
    quote = exchange.fixtures['balances']['data'][0]['details'][0]
    quote['frozenBal'] = '5'
    asyncio.run(exchange.control(dict(prepare_fill_tie=True)))
    assert quote['frozenBal'] == '0'
    asyncio.run(exchange.control(dict(private_allocation_tie=True)))
    first, second = [call.args[0]['data'][0] for call in exchange.broadcast.await_args_list]
    a, b = first['details'][0], second['details'][0]
    assert a['uTime'] == b['uTime'] and int(first['uTime']) < int(second['uTime'])
    assert a['availBal'] != b['availBal']
    for row in (a, b):
        assert Decimal(row['availBal']) + Decimal(row['frozenBal']) == Decimal(row['cashBal']) == 100
    signed = exchange.fixtures['balances']['data'][0]
    assert signed['details'][0]['availBal'] == '100' and int(signed['uTime']) > int(second['uTime'])


def test_flush_after_switch_keeps_exact_attempt_on_the_same_engine_only():
    first = event(dict(operation='quote.buy_fill', lane='lane', order='prior', at_ns=4),
                  opened(operation='quote.buy_send', replaces='prior', sent_at_ns=10, fill_at_ns=4))
    last = event(opened(replaces='prior', sent_at_ns=10, fill_at_ns=4, fill_to_open_ms=20))
    last['session_id'] = 'next'
    assert summarize([first, last])['sends_without_open'] == summarize([first, last])['pending'] == 0
    last['owner_uuid'] = 'successor'
    assert summarize([first, last])['sends_without_open'] == summarize([first, last])['pending'] == 1


def test_timing_export_preserves_cursor_and_rejects_missing_prefix_and_restarts():
    from test.e2e.offline.scenarios.mm_quote_timing import SubmissionExport
    from unittest.mock import Mock

    import pytest

    def page(position, *rows, gap=False, more=False):
        return 200, dict(items=list(rows), next_cursor=f'stream-{position}', discontinuity=gap, has_more=more)

    harness = Mock()
    harness.admin.side_effect = [page(0), page(1, 'first', more=True), page(2, 'second'), page(2, gap=True)]
    export = SubmissionExport(harness, 123)
    export.drain()
    export.drain()
    assert export.items == ['first', 'second']
    assert harness.admin.call_args.args[-1].endswith('cursor=stream-1')
    with pytest.raises(AssertionError):
        export.drain()
    harness.admin.side_effect = [page(3, 'only last retained')]
    with pytest.raises(AssertionError):
        SubmissionExport(harness, 123).drain()


def test_last_quote_loss_distinguishes_partial_ladder_cancel_and_fill_gaps():
    from test.e2e.offline.quote_timing import fill_window_losses

    def order(key, side, start, end=None, state='live'):
        return dict(clOrdId=key, side=side, instId='LIFE-USDT', tdMode='cash', cTime=str(start),
                    uTime=str(end or start), state=state)

    initial = [order('a', 'buy', 1), order('b', 'buy', 2), order('c', 'sell', 3)]
    final = [order('a', 'buy', 1, 5, 'filled'), order('b', 'buy', 2, 6, 'canceled'),
             order('c', 'sell', 3, 10, 'filled'), order('d', 'buy', 9, 11, 'filled'),
             order('e', 'sell', 10), order('f', 'sell', 12)]
    result = fill_window_losses(initial, final)
    assert result['buy'] == [{'terminal': ['canceled'], 'gap_ms': 3}, {'terminal': ['filled'], 'gap_ms': None}]
    assert result['sell'] == [{'terminal': ['filled'], 'gap_ms': 0}]
    assert fill_window_losses(initial, [*final, order('g', 'buy', 4)])['buy'] == []


def test_same_tick_new_order_cancel_does_not_lose_an_existing_quote():
    from test.e2e.offline.quote_timing import fill_window_losses

    original = dict(clOrdId='resident', side='buy', instId='LIFE-USDT', tdMode='cash', cTime='5', state='live')
    short_lived = dict(original, clOrdId='peer', cTime='8', uTime='8', state='canceled')
    assert fill_window_losses([original], [original, short_lived])['buy'] == []


def test_checkpoint_distinguishes_waiting_for_the_recorder_from_persistence():
    row = dict(fill_at_ns=0, at_ns=100, shutdown_account_ready_at_ns=10, checkpoint_started_at_ns=60,
               checkpoint_committed_at_ns=95)
    assert partition(row) == dict(unknown=15, before_checkpoint=50, checkpoint=35)
    row.update(checkpoint_prefetch_at_ns=20, checkpoint_writer_wait_at_ns=30, checkpoint_writer_ready_at_ns=55)
    assert partition(row) == dict(unknown=15, before_checkpoint=10, checkpoint_prefetch=10,
                                  checkpoint_writer_wait=25, checkpoint_plan=5, checkpoint=35)
