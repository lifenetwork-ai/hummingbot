"""Bounded observational tracing cannot acquire authority or export raw inputs."""
import asyncio
import gc
import json
import threading
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, text

from hummingbot.core.engine_diagnostics import EngineDiagnostics, trace_runtime


def test_dispatch_percentiles_exclude_unsent_attempts_and_use_the_recent_sample_window(monkeypatch):
    from hummingbot.core import engine_diagnostics

    now = 0
    tracer = EngineDiagnostics(clock=lambda: now)
    monkeypatch.setattr(engine_diagnostics, '_ACTIVE', tracer)
    for elapsed_ms in range(1040, 0, -1):
        with engine_diagnostics.submission_timing('ready_to_dispatch_ms', finish_on_exit=False) as dispatched:
            now += elapsed_ms * 1_000_000
            dispatched()
    with engine_diagnostics.submission_timing('ready_to_dispatch_ms', finish_on_exit=False):
        now += 10_000_000_000  # An attempt that never reached the transport.
    assert tracer.snapshot()['order_dispatch'] == dict(samples=1024, p95_ms=973, p99_ms=1014, max_ms=1024)


def test_shutdown_summary_is_bounded_redacted_and_cannot_fail_cleanup(monkeypatch):
    import hummingbot.core.engine_diagnostics as diagnostic

    assert diagnostic.active_shutdown_stages() == []
    now = [1_000_000_000]
    tracer = EngineDiagnostics(clock=lambda: now[0])
    monkeypatch.setattr(diagnostic, '_ACTIVE', tracer)
    for _ in range(12):
        tracer.begin('shutdown.proof_before', order='never-export-shutdown-order')
    tracer.begin('db.sql')
    now[0] += 25_000_000
    stages = diagnostic.active_shutdown_stages()
    assert len(stages) == 8
    assert all(row == dict(operation='shutdown.proof_before', elapsed_ms=25.0) for row in stages)
    assert 'never-export' not in json.dumps(stages)
    monkeypatch.setattr(tracer, 'snapshot', lambda: (_ for _ in ()).throw(MemoryError()))
    assert diagnostic.active_shutdown_stages() == []


def test_retention_and_error_metadata_are_bounded_without_raw_identifiers():
    emitted = []
    tracer = EngineDiagnostics(emit=emitted.append, capacity=8, max_active=2)
    for _ in range(30):
        with tracer.span('strategy.tick', entity='secret-config-id'):
            pass
    first = tracer.begin('owner.read')
    second = tracer.begin('db.sql')
    assert tracer.begin('db.sql') is None
    tracer.finish(first, error=True)
    tracer.finish(second)
    snapshot = tracer.snapshot()
    assert len(snapshot['recent']) == 8 and not snapshot['active']
    assert snapshot['operations']['strategy.tick']['completed'] == 30
    assert snapshot['operations']['owner.read']['errors'] == 1
    assert snapshot['dropped_spans'] == 1
    assert 'secret-config-id' not in json.dumps(snapshot)
    assert not emitted


def test_shutdown_timeout_retains_completed_current_phases_despite_sql_churn(monkeypatch):
    import hummingbot.core.engine_diagnostics as diagnostic

    now = [1_000_000_000]
    tracer = EngineDiagnostics(clock=lambda: now[0], capacity=8)
    monkeypatch.setattr(diagnostic, '_ACTIVE', tracer)
    # A past shutdown must not be attributed to the next one.
    with tracer.span('shutdown.total'):
        with tracer.span('shutdown.cancel'):
            now[0] += 10_000_000
    with tracer.span('shutdown.total'):
        with tracer.span('shutdown.core'):
            with tracer.span('shutdown.proof_before', order='do-not-export-order'):
                now[0] += 3_000_000_000
            for _ in range(30):
                with tracer.span('db.sql'):
                    pass
            with tracer.span('shutdown.proof_after'):
                now[0] += 1_500_000_000
                stages = diagnostic.active_shutdown_stages()
                completed = [s for s in stages if s.get('phase') == 'completed']
                assert completed == [dict(operation='shutdown.proof_before', phase='completed', elapsed_ms=3000.0)]
                assert not any(s['operation'] == 'shutdown.cancel' for s in stages)
                assert {'shutdown.total', 'shutdown.core', 'shutdown.proof_after'} <= {
                    s['operation']for s in stages if s.get('phase') == 'active'}
                assert len(stages) <= 8 and 'do-not-export' not in json.dumps(stages)
    assert diagnostic.active_shutdown_stages() == []


def test_stall_threshold_uses_last_heartbeat_and_timer_overdue_uses_its_due_time():
    beat = 1_000_000_000
    due = beat + 50_019_000  # The next 50 ms timer was armed 19 microseconds after the heartbeat.
    now = beat + 249_999_999
    records = []
    tracer = EngineDiagnostics(emit=records.append, clock=lambda: now)
    tracer._started = True
    tracer.loop_thread_id = threading.get_ident()
    tracer._beat_ns = beat
    tracer._heartbeat_due_ns = due
    tracer.watch_once()
    assert not records

    now += 1
    tracer.watch_once()
    stall, = records
    assert stall['event'] == 'engine_loop_stall'
    assert stall['heartbeat_gap_ms'] == 250
    assert stall['heartbeat_timer'] == {'due_ns': due, 'overdue_ms': 199.981}


@pytest.mark.asyncio
async def test_real_loop_stall_has_stage_and_sanitized_stack_then_tears_down():
    records = []
    loop = asyncio.get_running_loop()
    stall_seen, recovery_seen = threading.Event(), asyncio.Event()

    def emit(record):
        records.append(record)
        if record['event'] == 'engine_loop_stall':
            stall_seen.set()
        elif record['event'] == 'engine_loop_recovered':
            loop.call_soon_threadsafe(recovery_seen.set)

    tracer = EngineDiagnostics(emit=emit)
    private_value = 'never-copy-this-local-or-exception'
    assert await tracer.start()
    try:
        assert tracer._record_full_gc in gc.callbacks
        await asyncio.sleep(0)  # Let the heartbeat task arm its first timer.
        with tracer.span('owner.read', entity=private_value):
            assert stall_seen.wait(5), 'Watchdog did not capture the blocked event loop'
        await asyncio.wait_for(recovery_seen.wait(), 5)
    finally:
        await tracer.close()
    stall = next(r for r in records if r['event'] == 'engine_loop_stall')
    assert stall['heartbeat_gap_ms'] >= 250
    assert any(s['operation'] == 'owner.read' for s in stall['active'])
    assert any(s['stack'] for s in stall['stacks'])
    stall_timer = stall['heartbeat_timer']
    assert stall['heartbeat_ns'] < stall_timer['due_ns'] < stall['at_ns']
    assert stall_timer['overdue_ms'] == round((stall['at_ns'] - stall_timer['due_ns']) / 1e6, 3)
    recovered = next(r for r in records if r['event'] == 'engine_loop_recovered')
    recovered_timer = recovered['heartbeat_timer']
    assert recovered_timer['due_ns'] == stall_timer['due_ns']
    assert stall['at_ns'] < recovered_timer['callback_ns'] <= recovered['heartbeat_ns']
    assert recovered_timer['overdue_ms'] == round((recovered_timer['callback_ns'] - stall_timer['due_ns']) / 1e6, 3)
    assert recovered_timer['overdue_ms'] >= stall_timer['overdue_ms']
    assert not any(r['event'] == 'engine_heartbeat_late' for r in records)
    assert private_value not in json.dumps(records)
    assert not tracer.worker.is_alive()
    assert tracer.heartbeat_task.done()
    assert not tracer.snapshot()['active']
    assert tracer._record_full_gc not in gc.callbacks


def test_late_heartbeat_reports_only_overlapping_full_gc():
    records = []
    now = [0]
    tracer = EngineDiagnostics(emit=records.append, clock=lambda: now[0])
    tracer.loop_thread_id = threading.get_ident()

    def collect(start, end, generation=2):
        now[0] = start
        tracer._record_full_gc('start', {'generation': generation})
        now[0] = end
        tracer._record_full_gc('stop', {'generation': generation, 'collected': 7})

    collect(0, 150_000_000)
    collect(250_000_000, 550_000_000, generation=1)
    collect(260_000_000, 520_000_000)
    collect(620_000_000, 745_000_000)
    assert not records
    tracer._late_heartbeat_timer = 240_000_000, 550_000_000
    tracer._publish_missed_heartbeat(now[0])
    event, = records
    pause, = event['full_gc_pauses']
    assert pause['start_ns'] == 260_000_000
    assert pause['end_ns'] == 520_000_000
    assert pause['collected'] == 7 and pause['on_loop_thread']
    assert tracer._loop_recovery_evidence(500_000_000)['full_gc_pauses'] == [pause]


@pytest.mark.asyncio
async def test_completed_late_timer_is_visible_when_watchdog_also_missed_the_stall(monkeypatch):
    records = []
    tracer = EngineDiagnostics(emit=records.append)
    watch_once = tracer.watch_once
    run_watchdog = threading.Event()

    def watch_after_stall():
        if run_watchdog.is_set():
            watch_once()

    monkeypatch.setattr(tracer, 'watch_once', watch_after_stall)
    await tracer.start()
    try:
        await asyncio.sleep(.06)
        time.sleep(.36)
        await asyncio.sleep(.12)
        run_watchdog.set()
        await asyncio.sleep(.14)
    finally:
        await tracer.close()
    late, = [r for r in records if r['event'] == 'engine_heartbeat_late']
    assert late['heartbeat_timer']['overdue_ms'] >= 250
    assert late['heartbeat_timer']['due_ns'] < late['heartbeat_timer']['callback_ns'] <= late['at_ns']
    assert not any(r['event'] == 'engine_loop_stall' for r in records)


@pytest.mark.asyncio
async def test_scheduler_samples_are_bounded_and_read_on_watchdog(monkeypatch):
    records, read_threads = [], []
    tracer = EngineDiagnostics(emit=records.append)

    def read_scheduler():
        read_threads.append(threading.get_ident())
        return {'cgroup_cpu': {'nr_throttled': len(read_threads)}}

    monkeypatch.setattr(tracer, '_read_scheduler', read_scheduler, raising=False)
    await tracer.start()
    try:
        await asyncio.sleep(.22)
        time.sleep(.4)
        await asyncio.sleep(.1)
    finally:
        await tracer.close()
    assert set(read_threads) == {tracer.worker.ident}
    recovered = next(r for r in records if r['event'] == 'engine_loop_recovered')
    samples = recovered['scheduler_samples']
    assert 2 <= len(samples) <= 4
    assert samples[0]['at_ns'] < recovered['heartbeat_timer']['due_ns']
    assert samples[-1]['cgroup_cpu']['nr_throttled'] > samples[0]['cgroup_cpu']['nr_throttled']


@pytest.mark.asyncio
async def test_decorators_preserve_return_exception_and_task_cancellation():
    tracer = EngineDiagnostics(emit=lambda _: None)
    await tracer.start()

    @trace_runtime('order.submit', order_parameter='order_id')
    async def submit(actor, order_id):
        if order_id == 'fail':
            raise ValueError('do-not-export-error-text')
        await asyncio.Event().wait()

    @trace_runtime('strategy.tick')
    def tick(actor):
        return 17

    try:
        actor = SimpleNamespace(config=SimpleNamespace(id='do-not-export-id'))
        assert tick(actor) == 17
        with pytest.raises(ValueError, match='do-not-export-error-text'):
            await submit(actor, 'fail')
        task = asyncio.create_task(submit(actor, 'private-order-id'))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not tracer.snapshot()['active']
        assert tracer.snapshot()['operations']['order.submit']['errors'] == 2
        rendered = json.dumps(tracer.snapshot())
        assert 'private-order-id' not in rendered and 'do-not-export' not in rendered
    finally:
        await tracer.close()


@pytest.mark.asyncio
async def test_sql_hooks_measure_errors_without_sql_parameters_and_are_removed():
    tracer = EngineDiagnostics(emit=lambda _: None)
    engine = create_engine('sqlite://')
    tracer.attach_engine(engine)
    assert tracer.hooks
    hooks = list(tracer.hooks)
    try:
        with engine.connect() as connection:
            assert connection.execute(text('SELECT :secret'), {'secret': 'never-log-parameter'}).scalar() == 'never-log-parameter'
            with pytest.raises(Exception):
                connection.execute(text('SELECT never_log_statement_missing_column'))
        snapshot = tracer.snapshot()
        assert snapshot['operations']['db.sql']['completed'] == 2
        assert snapshot['operations']['db.sql']['errors'] == 1
        assert not snapshot['active']
        assert 'never_log_statement' not in json.dumps(snapshot)
        assert 'never-log-parameter' not in json.dumps(snapshot)
    finally:
        await tracer.close()
        assert all(not event.contains(target, name, callback) for target, name, callback in hooks)
        engine.dispose()


def test_warning_budget_and_snapshot_size_stay_bounded():
    clock, records = [1_000_000_000], []
    tracer = EngineDiagnostics(emit=records.append, clock=lambda: clock[0])
    tracer.loop_thread_id = threading.get_ident()
    tracer._started = True
    tracer._beat_ns = 0
    for _ in range(100):
        with tracer.span('strategy.tick', entity='private'):
            pass
    tracer.watch_once()
    clock[0] += 1_000_000_000
    tracer.watch_once()
    tracer._beat_ns = clock[0]
    tracer.watch_once()
    clock[0] += 1_000_000_000
    tracer.watch_once()
    assert [r['event'] for r in records] == ['engine_loop_stall', 'engine_loop_recovered']
    assert all(len(json.dumps(r).encode()) <= 24000 for r in records)


def test_recovery_keeps_the_completed_blocking_span_when_periodic_slow_log_is_throttled():
    clock, records = [1_000_000_000], []
    tracer = EngineDiagnostics(emit=records.append, clock=lambda: clock[0], capacity=8)
    tracer.loop_thread_id, tracer._started, tracer._beat_ns = threading.get_ident(), True, 0
    token = tracer.begin('db.sql', order='never-log-this-order')
    tracer.watch_once()
    clock[0] += 400_000_000
    tracer.finish(token)
    for _ in range(30):
        with tracer.span('db.sql'):
            pass
    tracer._last_slow_emitted_ns = clock[0]
    tracer._beat_ns = clock[0]
    tracer.watch_once()
    recovered = next(row for row in records if row['event'] == 'engine_loop_recovered')
    assert any(s['id'] == token['id'] and s['duration_ms'] == 400 and s['end_ns'] == clock[0]
               for s in recovered.get('slow', []))
    assert len(recovered['recent']) <= 8
    assert 'never-log-this-order' not in json.dumps(recovered)
    assert all(len(json.dumps(row).encode()) <= 24000 for row in records)


@pytest.mark.asyncio
async def test_broken_sink_does_not_change_business_result_or_cleanup():
    def broken(_):
        raise OSError('private-sink-error')

    tracer = EngineDiagnostics(emit=broken)
    await tracer.start()
    try:
        await asyncio.sleep(.06)
        with tracer.span('strategy.tick'):
            time.sleep(.35)
        await asyncio.sleep(.1)
        assert tracer.sink_errors
    finally:
        await tracer.close()
    assert not tracer.worker.is_alive()


def test_disabled_decorator_does_not_inspect_actor_or_arguments():
    class Private:
        def __getattribute__(self, name):
            raise AssertionError('Disabled diagnostics inspected business state')

    @trace_runtime('strategy.tick')
    def tick(actor):
        return actor

    actor = Private()
    assert tick(actor) is actor


def test_slow_network_stage_is_visible_even_when_the_engine_heartbeat_is_healthy():
    clock, records = [1_000_000_000], []
    tracer = EngineDiagnostics(emit=records.append, clock=lambda: clock[0])
    tracer.loop_thread_id, tracer._started = threading.get_ident(), True
    token = tracer.begin('order.cancel', order='private-native-order')
    clock[0] += 2_000_000_000
    tracer.finish(token)
    tracer._beat_ns = clock[0]
    tracer.watch_once()
    assert [r['event'] for r in records] == ['engine_stage_slow']
    assert records[0]['slow'][0]['duration_ms'] == 2000
    assert not records[0]['active']
    assert 'private-native-order' not in json.dumps(records)
    tracer.watch_once()
    assert len(records) == 1


def test_slow_stage_warning_reports_only_new_completions():
    clock, records = [1_000_000_000], []
    tracer = EngineDiagnostics(emit=records.append, clock=lambda: clock[0])
    tracer._started = True
    earlier = tracer.begin('order.cancel')
    later = tracer.begin('service.observe')
    clock[0] += 1_100_000_000
    tracer.finish(later)
    tracer._beat_ns = clock[0]
    tracer.watch_once()

    clock[0] += 30_000_000_000
    tracer.finish(earlier)
    tracer._beat_ns = clock[0]
    tracer.watch_once()

    clock[0] += 30_000_000_000
    tracer._beat_ns = clock[0]
    tracer.watch_once()
    assert [record['event'] for record in records] == ['engine_stage_slow', 'engine_stage_slow']
    assert [[row['id'] for row in record['slow']] for record in records] == [[later['id']], [earlier['id']]]


@pytest.mark.asyncio
async def test_internal_instrumentation_failure_cannot_mask_a_return_or_original_exception(monkeypatch):
    tracer = EngineDiagnostics(emit=lambda _: None)
    await tracer.start()

    def broken(*args, **kwargs):
        raise MemoryError('private-diagnostic-error')

    @trace_runtime('strategy.tick')
    def business(actor, fail=False):
        if fail:
            raise ValueError('original-business-error')
        return 23

    try:
        monkeypatch.setattr(tracer, 'finish', broken)
        assert business(None) == 23
        with pytest.raises(ValueError, match='original-business-error'):
            business(None, fail=True)
    finally:
        await tracer.close()


@pytest.mark.asyncio
async def test_watchdog_race_is_labelled_instead_of_claiming_a_blocking_frame(monkeypatch):
    now, records = [1_000_000_000], []
    tracer = EngineDiagnostics(emit=records.append, clock=lambda: now[0])
    tracer.loop_thread_id, tracer._started, tracer._beat_ns = threading.get_ident(), True, 0

    def advanced(_):
        tracer._beat_ns = now[0]
        return []

    monkeypatch.setattr(tracer, '_stacks', advanced)
    tracer.watch_once()
    assert records[0]['heartbeat_advanced_during_capture'] is True
    assert records[0]['heartbeat_gap_ms'] == 1000


@pytest.mark.asyncio
async def test_incomplete_teardown_leaves_only_inert_weak_sql_callbacks():
    import gc
    import weakref

    engine = create_engine('sqlite://')
    tracer = EngineDiagnostics(emit=lambda _: None)
    tracer.attach_engine(engine)
    reference = weakref.ref(tracer)
    await tracer.close(detach=False)
    del tracer
    gc.collect()
    assert reference() is None
    with engine.connect() as connection:
        assert connection.execute(text('SELECT 31')).scalar() == 31
    engine.dispose()


def test_diagnostic_is_a_warning_with_the_existing_service_log_format(caplog):
    import logging

    from hummingbot.logger.service_logging import ServiceFormatter

    with caplog.at_level(logging.WARNING):
        EngineDiagnostics._log(dict(event='engine_stage_slow', heartbeat_gap_ms=10, slow=[]))
    record = next(r for r in caplog.records if getattr(r, 'event', None) == 'engine_stage_slow')
    rendered = json.loads(ServiceFormatter('json', {}).format(record))
    assert rendered['severity'] == 'WARNING' and rendered['scope'] == 'runtime'
    assert json.loads(rendered['message'].split('Engine diagnostic ', 1)[1])['event'] == 'engine_stage_slow'


def test_mixed_wallet_withdrawals_keep_trigger_and_per_order_decision(caplog):
    from hummingbot.core.engine_diagnostics import observe_spot_withdrawals
    from hummingbot.logger.service_logging import ServiceFormatter

    rows = [SimpleNamespace(id=key, config=SimpleNamespace(side=SimpleNamespace(name=side)),
                            custom_info={'order_ids': [key]}) for key, side in [('secret-a', 'SELL'), ('secret-b', 'BUY')]]
    observe_spot_withdrawals(SimpleNamespace(connector_name='okx', runtime_config_managed=True), rows,
                             [SimpleNamespace(executor_id=r.id) for r in reversed(rows)], 'account_balance_unavailable',
                             withdrawals={'secret-a': 'quote_policy', 'secret-b': 'quote_balance_unverified'},
                             policy_reasons={'secret-a': 'fee_floor'}, stages={'secret-b': 'before_send'},
                             wallet_timing={'wallet_evidence_version': 17})
    payload = json.loads(ServiceFormatter('json', {}).format(caplog.records[-1]))
    assert 'secret-' not in str(payload)
    assert payload['withdrawal_trigger'] == payload['reason_code'] == 'account_balance_unavailable'
    assert payload['withdrawal_decisions'] == 'fee_floor,quote_balance_unverified'
    assert payload['withdrawal_stages'] == 'other,before_send'
    assert payload['wallet_evidence_version'] == 17
