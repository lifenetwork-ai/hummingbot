"""Queued order admission retains lifecycle authority without starving callbacks."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hummingbot.core import bot_ownership, order_submission_guard as gates
from hummingbot.core.bot_ownership import BotOwnership
from hummingbot.core.engine_diagnostics import EngineDiagnostics
from hummingbot.core.submission_admission import MAX_READY_SENDS, SubmissionAdmission
from hummingbot.core.web_assistant.connections.data_types import RESTMethod


@pytest.mark.asyncio
async def test_recorder_wait_identifies_one_long_hold_and_multiple_short_turns(monkeypatch):
    from hummingbot.core import engine_diagnostics

    now = [0]
    tracer = EngineDiagnostics(clock=lambda: now[0] * 1_000_000)
    monkeypatch.setattr(engine_diagnostics, '_ACTIVE', tracer)
    recorder = SubmissionAdmission(track_writes=True)

    async def write(operation, duration_ms):
        async with recorder.write(operation):
            now[0] += duration_ms

    async def send():
        with tracer.span('order.place', order='offline-order'):
            async with recorder.write('final_authority', observe_wait=True):
                now[0] += 10

    async with recorder.write('open_ack'):
        now[0] += 40  # This part of the ACK predates the final send's wait.
        ahead = [asyncio.create_task(write('position_checkpoint', 20)) for _ in range(2)]
        waiting = asyncio.create_task(send())
        await asyncio.sleep(0)
        now[0] += 280
    await asyncio.gather(*ahead, waiting)
    span, = tracer.snapshot()['submission_recent']
    assert span['final_slot_wait_evidence'] == dict(
        wait_ms=320,
        writers={'open_ack': dict(turns=1, total_ms=280, max_overlap_ms=280, max_hold_ms=320),
                 'position_checkpoint': dict(turns=2, total_ms=40, max_overlap_ms=20, max_hold_ms=20)},
        unattributed_ms=0, truncated=False)


@pytest.fixture
def owner(monkeypatch):
    value = BotOwnership(None, 'test')
    monkeypatch.setattr(gates, 'postgres_requested', lambda: True)
    monkeypatch.setattr(gates, '_guard', value)
    return value


@pytest.mark.asyncio
async def test_failure_resolution_names_the_writer_blocking_admission(owner, monkeypatch):
    from hummingbot.core import engine_diagnostics

    now = [0]
    tracer = EngineDiagnostics(clock=lambda: now[0] * 1_000_000)
    monkeypatch.setattr(engine_diagnostics, '_ACTIVE', tracer)
    recorder = SubmissionAdmission(track_writes=True)
    owner._order_recorder = lambda: SimpleNamespace(order_writes=recorder)

    async def admit():
        with tracer.span('order.admission', order='sibling'):
            async with recorder.intent_write():
                pass

    async def reject(*args):
        nonlocal waiting
        waiting = asyncio.create_task(admit())
        await asyncio.sleep(0)
        now[0] += 275
        return False

    waiting = None
    owner.resolve_order_failure = reject
    assert not await gates.resolve_order_failure(None, SimpleNamespace(client_order_id='failed'))
    await waiting
    span, = tracer.snapshot()['submission_recent']
    assert span['recorder_lock_wait_evidence']['writers']['order_failure']['total_ms'] == 275


@pytest.mark.asyncio
@pytest.mark.parametrize('tracing', [False, True])
async def test_intent_diagnostics_cannot_fail_completed_admission(owner, monkeypatch, tracing):
    from hummingbot.core import engine_diagnostics

    reads = []

    class UnreadableMetadata:
        @property
        def client_order_id(self):
            reads.append(True)
            raise RuntimeError('diagnostic metadata unavailable')

    monkeypatch.setattr(engine_diagnostics, '_ACTIVE', EngineDiagnostics() if tracing else None)
    owner.before_order = Mock()
    order = UnreadableMetadata()
    await gates.before_order('spot', order)
    owner.before_order.assert_called_once_with('spot', order)
    if not tracing:
        assert not reads


@pytest.mark.asyncio
async def test_shared_owner_yields_across_connectors_and_preserves_task_scopes(owner):
    recorded, probe = [], []
    loop = asyncio.get_running_loop()

    def admit(connector, order):
        recorded.append((connector, order, gates.current_session_scope(), gates.current_quote_level()))
        if len(recorded) == 1:
            loop.call_soon(lambda: probe.append(len(recorded)))

    owner.before_order = admit
    tasks = []
    for index in range(8):
        with gates.session_order_scope('session-' + str(index), index, level_id='level-' + str(index)):
            tasks.append(asyncio.create_task(gates.before_order('spot' if index % 2 else 'perpetual', index)))
    await asyncio.gather(*tasks)
    await asyncio.sleep(0)
    assert probe == [1]
    assert [row[1] for row in recorded] == list(range(8))
    assert all(scope == ('session-' + str(index), index) and level == 'level-' + str(index)
               for _, index, scope, level in recorded)
    assert not owner.submission_tasks


@pytest.mark.asyncio
@pytest.mark.parametrize('queued', [False, True])
async def test_cancel_before_admission_never_calls_writer_and_remains_tracked_until_done(owner, queued):
    owner.before_order = Mock()
    if queued:
        await owner.submission_admission.acquire()
    task = asyncio.create_task(gates.before_order(None, None))
    await asyncio.sleep(0)
    assert task in owner.submission_tasks and not task.done()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    if queued:
        owner.submission_admission.release()
    await asyncio.sleep(0)
    owner.before_order.assert_not_called()
    assert task.cancelled() and not owner.submission_tasks
    assert not owner.submission_admission.locked()
    # A canceled waiter must not leave the next admission permanently blocked.
    await gates.before_order(None, None)
    owner.before_order.assert_called_once()


@pytest.mark.asyncio
async def test_guard_replacement_while_waiting_cannot_call_old_owner_writer(owner, monkeypatch):
    owner.before_order = Mock()
    await owner.submission_admission.acquire()
    task = asyncio.create_task(gates.before_order(None, None))
    await asyncio.sleep(0)
    monkeypatch.setattr(gates, '_guard', object())
    owner.submission_admission.release()
    with pytest.raises(gates.SubmissionBlocked, match='owner changed'):
        await task
    await asyncio.sleep(0)
    owner.before_order.assert_not_called()
    assert not owner.submission_tasks and not owner.submission_admission.locked()


@pytest.mark.asyncio
async def test_admission_failure_does_not_poison_siblings_or_detach_tasks(owner):
    calls = []

    def admit(connector, identity):
        calls.append(identity)
        if identity == 0:
            raise OSError('test admission unavailable')

    owner.before_order = admit
    tasks = [asyncio.create_task(gates.before_order(None, index)) for index in range(3)]
    result = await asyncio.gather(*tasks, return_exceptions=True)
    await asyncio.sleep(0)
    assert isinstance(result[0], OSError) and result[1:] == [None, None]
    assert calls == [0, 1, 2] and not owner.submission_tasks


@pytest.mark.asyncio
async def test_waiting_for_transport_does_not_hold_the_shared_admission_slot(owner):
    owner.before_order = Mock()
    release, posted = asyncio.Event(), []

    async def submit(index):
        await gates.before_order(None, index)
        posted.append(index)
        await release.wait()

    tasks = [asyncio.create_task(submit(index)) for index in range(8)]
    try:
        async with asyncio.timeout(1):
            while len(posted) != 8:
                await asyncio.sleep(0)
        assert len(owner.submission_tasks) == 8 and not owner.submission_admission.locked()
    finally:
        release.set()
        await asyncio.gather(*tasks)
    await asyncio.sleep(0)
    assert not owner.submission_tasks


@pytest.mark.asyncio
async def test_no_postgres_guard_preserves_immediate_legacy_path(monkeypatch):
    monkeypatch.setattr(gates, 'active_guard', lambda: None)
    marker = SimpleNamespace(called=False)
    asyncio.get_running_loop().call_soon(lambda: setattr(marker, 'called', True))
    await gates.before_order(None, None)
    assert not marker.called


@pytest.mark.asyncio
async def test_final_gate_waits_for_its_turn_before_rechecking_guard_identity(owner, monkeypatch):
    owner._authorize_rest = AsyncMock()
    await owner.submission_admission.acquire()
    task = asyncio.create_task(owner.authorize_rest(SimpleNamespace(url='https://offline.invalid/api/v5/trade/order')))
    await asyncio.sleep(0)
    assert task in owner.submission_tasks
    monkeypatch.setattr(gates, '_guard', object())
    owner.submission_admission.release()
    with pytest.raises(gates.SubmissionBlocked, match='owner changed'):
        await task
    owner._authorize_rest.assert_not_awaited()
    await asyncio.sleep(0)
    assert not owner.submission_tasks and not owner.submission_admission.locked()


@pytest.mark.asyncio
async def test_final_gate_rechecks_recorder_identity_after_its_turn(owner, monkeypatch):
    from hummingbot.connector.markets_recorder import MarketsRecorder

    def recorder():
        return SimpleNamespace(sql_manager=SimpleNamespace(engine=owner.engine), order_writes=SubmissionAdmission())

    original = recorder()
    monkeypatch.setattr(MarketsRecorder, '_shared_instance', original)
    owner._authorize_rest = AsyncMock()
    async with original.order_writes:
        task = asyncio.create_task(owner.authorize_rest(
            SimpleNamespace(url='https://offline.invalid/api/v5/trade/order')))
        await asyncio.sleep(0)
        assert task in owner.submission_tasks
        monkeypatch.setattr(MarketsRecorder, '_shared_instance', recorder())
    with pytest.raises(gates.SubmissionBlocked, match='recorder changed'):
        await task
    owner._authorize_rest.assert_not_awaited()
    assert not owner.submission_tasks and not original.order_writes.locked()


@pytest.mark.asyncio
async def test_ready_send_burst_leaves_turns_for_checkpoint_and_intent_writes(owner, monkeypatch):
    from hummingbot.connector.markets_recorder import MarketsRecorder

    recorder = SubmissionAdmission()
    monkeypatch.setattr(MarketsRecorder, '_shared_instance', SimpleNamespace(
        sql_manager=SimpleNamespace(engine=owner.engine), order_writes=recorder))
    turns = []

    async def authorize(request):
        turns.append(request.index)

    async def write(scope, label):
        async with scope:
            turns.append(label)

    owner._authorize_rest = authorize
    count = MAX_READY_SENDS * 2 + 1
    async with recorder:
        sends = [asyncio.create_task(owner.authorize_rest(SimpleNamespace(
            url='https://offline.invalid/api/v5/trade/order', index=i))) for i in range(count)]
        checkpoint = asyncio.create_task(write(recorder.write('position_checkpoint'), 'checkpoint'))
        intent = asyncio.create_task(write(recorder.intent_write(), 'intent'))
        await asyncio.sleep(0)
    await asyncio.gather(checkpoint, intent, *sends)
    assert turns == [*range(MAX_READY_SENDS), 'checkpoint', *range(MAX_READY_SENDS, 2 * MAX_READY_SENDS),
                     'intent', count - 1]
    assert not recorder.locked() and not owner.submission_tasks


@pytest.mark.asyncio
async def test_cancel_and_account_paths_do_not_queue_behind_order_send_admission(owner):
    owner._authorize_rest = AsyncMock(return_value='original-authority-result')
    await owner.submission_admission.acquire()
    try:
        for path in ('/api/v5/trade/cancel-order', '/api/v5/trade/cancel-batch-orders', '/api/v5/account/set-leverage'):
            request = SimpleNamespace(url='https://offline.invalid' + path)
            assert await owner.authorize_rest(request) == 'original-authority-result'
        assert owner._authorize_rest.await_count == 3 and not owner.submission_tasks
    finally:
        owner.submission_admission.release()


@pytest.mark.asyncio
async def test_final_gate_releases_admission_before_network_wait_and_retains_scopes(owner):
    release, calls, authorized = asyncio.Event(), [], []

    async def authorize(request):
        calls.append((request.index, gates.current_session_scope()))

    owner._authorize_rest = authorize

    async def send(index):
        with gates.session_order_scope('session', index):
            context = await gates.before_rest(SimpleNamespace(
                url='https://offline.invalid/api/v5/trade/order', index=index, is_auth_required=True, method=RESTMethod.POST))
            try:
                authorized.append(index)
                await release.wait()
            finally:
                gates.completed_rest(context)

    tasks = [asyncio.create_task(send(i)) for i in range(8)]
    try:
        async with asyncio.timeout(1):
            while len(authorized) < 8:
                await asyncio.sleep(0)
        assert calls == [(i, ('session', i)) for i in range(8)]
        assert not owner.submission_admission.locked() and len(owner.transport_tasks) == 8
    finally:
        release.set()
        await asyncio.gather(*tasks)
    await asyncio.sleep(0)
    assert not owner.submission_tasks and not owner.transport_tasks


@pytest.mark.asyncio
async def test_direct_final_gate_does_not_retain_its_long_lived_caller_after_authorization(owner):
    owner._authorize_rest = AsyncMock()
    await owner.authorize_rest(SimpleNamespace(url='https://offline.invalid/api/v5/trade/order'))
    assert asyncio.current_task() not in owner.submission_tasks
    assert not owner.submission_admission.locked()


@pytest.mark.asyncio
async def test_repeated_proven_unsent_contention_waits_without_failure_or_holding_send_slot(owner, caplog):
    calls, posted, probes = [], [], []
    busy = asyncio.Event()

    def admit(connector, identity):
        calls.append(identity)
        if len(calls) <= 3:
            owner._intent_admission_retry_at = time.monotonic() + .1
            busy.set()
            raise gates.IntentAdmissionBusy('proven unsent rollback')

    owner.before_order = admit
    owner._authorize_rest = AsyncMock(return_value=None)

    async def submit():
        await gates.before_order(None, 'same-native-identity')
        posted.append('same-native-identity')

    task = asyncio.create_task(submit())
    try:
        await asyncio.wait_for(busy.wait(), 1)
        assert not task.done(), 'Contention must wait, not become an executor failure/retry'
        assert task in owner.submission_tasks and not owner.submission_admission.locked()
        # Already prepared final sends and health callbacks must not wait for
        # the new-intent cooldown. This gate still rechecks its own authority.
        await asyncio.wait_for(owner.authorize_rest(SimpleNamespace(url='https://offline.invalid/api/v5/trade/order')), 1)
        asyncio.get_running_loop().call_soon(lambda: probes.append(True))
        await asyncio.sleep(.01)
        assert probes and calls == ['same-native-identity'] and not posted
        await asyncio.wait_for(task, 1)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert calls == ['same-native-identity'] * 4 and posted == ['same-native-identity']
    assert not owner.submission_tasks and not owner.submission_admission.locked()
    warnings = [r for r in caplog.records if getattr(r, 'reason_code', None) == 'intent_admission_busy']
    assert len(warnings) == 1, 'Repeated contention must retain a bounded diagnostic'


def test_confirmed_contention_retries_ramp_to_a_cap_and_reset_after_a_write(owner, monkeypatch):
    clock = SimpleNamespace(monotonic=lambda: 10.)
    monkeypatch.setattr(bot_ownership, 'time', clock)
    order = SimpleNamespace(client_order_id='waiting')
    owner._release_unsent_admission = Mock()
    recorder = Mock()
    owner._prepare_order_intent = Mock(return_value=recorder)

    for delay in (.025, .075, .15, .25, .5, .5):
        owner._release_busy_intent(order)
        assert owner._intent_admission_retry_at == pytest.approx(10. + delay)

    clock.monotonic = lambda: 11.
    owner.before_order(None, order)
    recorder.record_order_intent.assert_called_once_with(None, order)
    owner._release_busy_intent(order)
    assert owner._intent_admission_retry_at == pytest.approx(11.025)


@pytest.mark.asyncio
@pytest.mark.parametrize('interrupt', ['cancel', 'replace', 'fatal'])
async def test_cooldown_cancellation_and_authority_changes_never_replay_an_admitted_send(owner, monkeypatch, interrupt):
    owner._intent_admission_retry_at = time.monotonic() + .03
    owner.before_order = Mock(side_effect=OSError('unknown write outcome') if interrupt == 'fatal' else None)
    task = asyncio.create_task(gates.before_order(None, 'unsent'))
    await asyncio.sleep(.005)
    assert task in owner.submission_tasks and not task.done()
    owner.before_order.assert_not_called()
    assert not owner.submission_admission.locked()
    if interrupt == 'cancel':
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        owner.before_order.assert_not_called()
    elif interrupt == 'replace':
        monkeypatch.setattr(gates, '_guard', object())
        with pytest.raises(gates.SubmissionBlocked, match='owner changed'):
            await task
        owner.before_order.assert_not_called()
    else:
        with pytest.raises(OSError, match='unknown write outcome'):
            await task
        owner.before_order.assert_called_once()
    await asyncio.sleep(0)
    assert not owner.submission_tasks and not owner.submission_admission.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize('mixed', [False, True])
async def test_aged_intent_does_not_wait_for_nested_bursts_of_recorder_writes(monkeypatch, mixed):
    from hummingbot.core import engine_diagnostics, submission_admission

    clock = SimpleNamespace(ms=0)
    monkeypatch.setattr(submission_admission, 'monotonic', lambda: clock.ms / 1000, raising=False)
    tracer = EngineDiagnostics(clock=lambda: clock.ms * 1_000_000)
    monkeypatch.setattr(engine_diagnostics, '_ACTIVE', tracer)
    recorder = SubmissionAdmission(track_writes=True)
    turns = []

    async def write(scope, label):
        async with scope:
            turns.append(label)
            clock.ms += 60

    async def admit():
        with tracer.span('order.admission', order='new-maker'):
            await write(recorder.intent_write(), 'intent')

    async with recorder.write('open_ack'):
        tasks = [asyncio.create_task(admit())]
        if mixed:
            tasks.extend(asyncio.create_task(write(recorder.receipt_write(), f'receipt-{i}')) for i in range(10))
        tasks.extend(asyncio.create_task(write(recorder.write('fill'), f'fill-{i}')) for i in range(5))
        await asyncio.sleep(0)
        clock.ms += 280
        assert not turns  # No preemption of the current holder.
    await asyncio.gather(*tasks)
    assert turns.index('intent') <= (3 if mixed else 1)
    assert [t for t in turns if t.startswith('fill')] == [f'fill-{i}' for i in range(5)]
    if mixed:
        assert turns[0] == 'receipt-0'
        assert [t for t in turns if t.startswith('receipt')] == [f'receipt-{i}' for i in range(10)]
    span, = tracer.snapshot()['submission_recent']
    evidence = span['recorder_lock_wait_evidence']
    assert evidence['writers']['open_ack']['total_ms'] == 280
    assert evidence['wait_ms'] == 280 + turns.index('intent') * 60
    assert not recorder.locked()


@pytest.mark.asyncio
async def test_cancelled_intent_does_not_pass_its_age_to_next_writer(monkeypatch):
    from hummingbot.core import submission_admission

    clock = SimpleNamespace(ms=0)
    monkeypatch.setattr(submission_admission, 'monotonic', lambda: clock.ms / 1000)
    recorder = SubmissionAdmission(track_writes=True)
    turns = []

    async def write(scope, label):
        async with scope:
            turns.append(label)

    async with recorder.write('open_ack'):
        retired = asyncio.create_task(write(recorder.intent_write(), 'retired'))
        await asyncio.sleep(0)
        clock.ms += 500
        tasks = [asyncio.create_task(write(recorder.intent_write(), 'next'))]
        tasks.extend(asyncio.create_task(write(recorder.receipt_write(), i)) for i in range(5))
        await asyncio.sleep(0)
        retired.cancel()
        with pytest.raises(asyncio.CancelledError):
            await retired
    await asyncio.gather(*tasks)
    assert turns == [0, 1, 2, 3, 'next', 4]
    assert not recorder.locked() and not recorder._intent_since


@pytest.mark.asyncio
async def test_prepared_send_behind_cancel_ack_gets_one_turn_before_later_intent(monkeypatch):
    from hummingbot.core import submission_admission

    clock = SimpleNamespace(ms=0)
    monkeypatch.setattr(submission_admission, 'monotonic', lambda: clock.ms / 1000)
    recorder = SubmissionAdmission(track_writes=True)
    turns = []

    async def take(scope, label, cost):
        async with scope:
            turns.append((label, clock.ms))
            clock.ms += cost

    async with recorder.write('open_ack', final=True):
        tasks = [asyncio.create_task(take(recorder.write('cancel_ack'), 'cancel', 110))]
        tasks.extend(asyncio.create_task(take(recorder.write(
            'final_authority', final=True, respect_queued_writes=True), i, 140)) for i in range(5))
        tasks.append(asyncio.create_task(take(recorder.intent_write(), 'intent', 192)))
        await asyncio.sleep(0)
    await asyncio.gather(*tasks)
    assert turns[:3] == [('cancel', 0), (0, 110), ('intent', 250)]
    assert [label for label, _ in turns[3:]] == [1, 2, 3, 4]
    assert not recorder.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['admission', 'place'])
async def test_slow_submit_attributes_short_repeated_recorder_waits(monkeypatch, phase):
    from hummingbot.core import engine_diagnostics

    clock = SimpleNamespace(ms=0)
    tracer = EngineDiagnostics(clock=lambda: clock.ms * 1_000_000)
    monkeypatch.setattr(engine_diagnostics, '_ACTIVE', tracer)
    recorder = SubmissionAdmission(track_writes=True)
    field = 'recorder_lock_wait_evidence' if phase == 'admission' else 'final_slot_wait_evidence'

    async def wait():
        async with recorder.write('intent' if phase == 'admission' else 'final_authority', observe_wait=True):
            pass

    with tracer.span('order.submit', order='test'):
        with tracer.span('order.' + phase, order='test'):
            for kind, duration in [('cancel_ack', 110), ('intent', 190), ('cancel_ack', 60)]:
                async with recorder.write(kind):
                    task = asyncio.create_task(wait())
                    await asyncio.sleep(0)
                    clock.ms += duration
                await task
        clock.ms += 800
    child, parent = tracer.snapshot()['submission_recent']
    evidence = parent[field]
    assert child[field] == evidence
    assert evidence['wait_ms'] == 360
    assert evidence['writers']['cancel_ack'] == dict(turns=2, total_ms=170, max_overlap_ms=110, max_hold_ms=110)
    assert evidence['writers']['intent']['total_ms'] == 190


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['older_intent', 'cancel_ready', 'cancel_intent', 'cancel_granted'])
async def test_deferred_authority_cannot_steal_turns_or_strand_writer(monkeypatch, case):
    from hummingbot.core import submission_admission

    now = [0.]
    monkeypatch.setattr(submission_admission, 'monotonic', lambda: now[0])
    recorder = SubmissionAdmission()
    turns = []

    async def take(slot, name):
        async with slot:
            turns.append(name)
            if name == 'ack':
                now[0] += .2
                if case == 'cancel_granted':
                    # Run after the ACK grants the writer but before the send resumes.
                    asyncio.get_running_loop().call_soon(send.cancel)
            if name == 'ready' and case == 'cancel_intent':
                intent.cancel()

    def ready(name):
        return asyncio.create_task(take(recorder.write(
            'final_authority', final=True, respect_queued_writes=True), name))

    async with recorder.write('open_ack', final=True):
        ack = asyncio.create_task(take(recorder.write('cancel_ack'), 'ack'))
        if case == 'older_intent':
            intent = asyncio.create_task(take(recorder.intent_write(), 'intent'))
        send = ready('ready')
        if case != 'older_intent':
            intent = asyncio.create_task(take(recorder.intent_write(), 'intent'))
        last = ready('last')
        await asyncio.sleep(0)
        if case == 'cancel_ready':
            send.cancel()
    outcomes = await asyncio.gather(ack, send, intent, last, return_exceptions=True)
    expected = {'older_intent': ['ack', 'intent', 'ready', 'last'],
                'cancel_ready': ['ack', 'intent', 'last'],
                'cancel_intent': ['ack', 'ready', 'last'],
                'cancel_granted': ['ack', 'intent', 'last']}
    assert turns == expected[case]
    assert all(result is None or isinstance(result, asyncio.CancelledError) for result in outcomes)
    assert not recorder.locked() and not recorder._deferred_authorities and recorder._owed_intent is None


@pytest.mark.asyncio
@pytest.mark.parametrize('size', [1, 2, 3, 6, 10])
async def test_idle_send_burst_leaves_writer_free_for_cancel_ack_before_final_proof(owner, size):
    writer = SubmissionAdmission()
    recorder = SimpleNamespace(order_writes=writer)
    owner._order_recorder = lambda: recorder
    turns = []

    async def authorize(request):
        assert writer.locked()
        turns.append(request.index)

    owner._authorize_rest = authorize
    requests = [SimpleNamespace(url='https://offline.invalid/api/v5/trade/order', index=i) for i in range(size)]
    tasks = [asyncio.create_task(owner.authorize_rest(request)) for request in requests]
    await asyncio.sleep(0)
    async with writer.write('cancel_ack'):
        turns.append('ack')
    await asyncio.gather(*tasks)
    assert turns == ['ack', *range(size)]
    assert not writer.locked()


@pytest.mark.asyncio
async def test_wallet_dispute_during_idle_yield_does_not_queue_behind_an_ack(owner):
    writer = SubmissionAdmission()
    recorder = SimpleNamespace(order_writes=writer)
    owner._order_recorder = lambda: recorder
    owner._authorize_rest = AsyncMock()
    confirmed = asyncio.Event()
    pending = ()
    owner._send_wallet_rechecks = lambda request: pending
    request = SimpleNamespace(url='https://offline.invalid/api/v5/trade/order')
    task = asyncio.create_task(owner.authorize_rest(request))
    try:
        await asyncio.sleep(0)
        async with writer.write('cancel_ack'):
            pending = (confirmed,)
            await asyncio.sleep(0)
            assert not writer._sends and not writer._admissions
            owner._authorize_rest.assert_not_awaited()
            pending = ()
            confirmed.set()
        await asyncio.wait_for(task, 1)
        owner._authorize_rest.assert_awaited_once_with(request, waited_for='wallet')
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['admission', 'place'])
async def test_recorder_wait_evidence_covers_fifty_ms_of_the_dispatch_budget(monkeypatch, phase):
    from hummingbot.core import engine_diagnostics

    clock = SimpleNamespace(ms=0)
    tracer = EngineDiagnostics(clock=lambda: clock.ms * 1_000_000)
    monkeypatch.setattr(engine_diagnostics, '_ACTIVE', tracer)
    recorder = SubmissionAdmission(track_writes=True)

    async def wait():
        with tracer.span('order.' + phase, order='queued'):
            async with recorder.write('intent' if phase == 'admission' else 'final_authority', observe_wait=True):
                pass

    for duration in (49, 50, 249, 250):
        async with recorder.write('cancel_ack'):
            task = asyncio.create_task(wait())
            await asyncio.sleep(0)
            clock.ms += duration
        await task
    short, tracked, longer, warned = tracer.snapshot()['submission_recent']
    key = 'recorder_lock_wait_evidence' if phase == 'admission' else 'final_slot_wait_evidence'
    assert key not in short
    assert tracked[key]['writers']['cancel_ack']['total_ms'] == 50
    assert longer[key]['wait_ms'] == 249
    assert [span['id'] for span in tracer._slow] == [warned['id']]


@pytest.mark.asyncio
async def test_already_queued_authority_does_not_sleep_holding_the_writer(owner, monkeypatch):
    recorder = SimpleNamespace(order_writes=SubmissionAdmission())
    owner._order_recorder = lambda: recorder
    owner._authorize_rest = AsyncMock()
    sleep = asyncio.sleep
    yields = []

    async def record_sleep(delay):
        if asyncio.current_task() is task:
            yields.append(recorder.order_writes.locked())
        await sleep(delay)

    async with recorder.order_writes:
        task = asyncio.create_task(owner.authorize_rest(SimpleNamespace(url='https://offline.invalid/api/v5/trade/order')))
        monkeypatch.setattr(asyncio, 'sleep', record_sleep)
        await sleep(0)
        owner._authorize_rest.assert_not_awaited()
    await task
    owner._authorize_rest.assert_awaited_once()
    assert True not in yields


@pytest.mark.asyncio
async def test_dispute_during_writer_queue_does_not_start_an_intent_batch(owner, monkeypatch):
    from hummingbot.connector.markets_recorder import MarketsRecorder
    from hummingbot.core.data_type.common import OrderType

    writer = SubmissionAdmission()
    recorder = SimpleNamespace(order_writes=writer)
    monkeypatch.setattr(MarketsRecorder, 'service_recorder_for', lambda connector: recorder)
    owner._read_order_authority = AsyncMock(side_effect=AssertionError('wallet proof still pending'))
    connector = SimpleNamespace(name='okx')
    pending = ()
    wallet = bot_ownership._WalletWait('admission_wallet_wait_ms', lambda: pending)
    async with writer:
        turns = [asyncio.create_task(owner._admit_intent_turn(
            connector, SimpleNamespace(client_order_id=str(i), order_type=OrderType.LIMIT_MAKER), wallet))
            for i in range(3)]
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert owner.submission_admission.locked()
        pending = (asyncio.Event(),)
    results = await asyncio.wait_for(asyncio.gather(*turns, return_exceptions=True), 2)
    owner._read_order_authority.assert_not_awaited()
    assert results == [False] * 3
    assert not writer.locked() and not owner.submission_admission.locked()
