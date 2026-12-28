"""Bounded send priority must improve acceptance, not just a nested call timer."""
import asyncio
from types import SimpleNamespace

import pytest

from hummingbot.core import order_submission_guard as gates
from hummingbot.core.bot_ownership import BotOwnership
from hummingbot.core.submission_admission import MAX_READY_SENDS, QueuedWrite


class FIFOAdmission(asyncio.Lock):
    def final_send(self):
        return self


@pytest.mark.asyncio
async def test_twelve_order_pipeline_improves_enqueue_to_acceptance_with_equal_work(monkeypatch):
    async def run(fifo):
        owner = BotOwnership(None, 'test')
        monkeypatch.setattr(gates, 'active_guard', lambda: owner)
        if fifo:
            owner.submission_admission = FIFOAdmission()
        clock, accepted, events, health = [0], [], [], []

        def before(connector, order):
            clock[0] += 1
            events.append(('admit', order))
            asyncio.get_running_loop().call_soon(lambda: health.append(len(events)))

        async def authorize(request):
            clock[0] += 1
            events.append(('send', request.identity))

        owner.before_order, owner._authorize_rest = before, authorize

        async def order(identity):
            await owner.admit_order(None, identity)
            await owner.authorize_rest(SimpleNamespace(
                url='https://offline.invalid/api/v5/trade/order', identity=identity))
            accepted.append((identity, clock[0]))

        await asyncio.gather(*(order(i) for i in range(12)))
        await asyncio.sleep(0)
        assert not owner.submission_tasks and not owner.submission_admission.locked()
        assert [i for kind, i in events if kind == 'admit'] == list(range(12))
        assert [i for i, _ in accepted] == list(range(12))
        assert health[0] == 1
        return [cost for _, cost in accepted], events

    before, fifo_events = await run(True)
    after, priority_events = await run(False)
    assert len(fifo_events) == len(priority_events) == 24
    assert min(after) < min(before)
    assert sum(after) <= sum(before) * .8
    assert max(after) <= max(before)


@pytest.mark.asyncio
async def test_committed_four_order_batch_can_send_before_the_next_waiting_admission():
    gate = BotOwnership(None, 'test').submission_admission
    await gate.acquire()
    granted = []

    async def take(label, final):
        async with gate.final_send() if final else gate:
            granted.append(label)
            await asyncio.sleep(0)

    tasks = [asyncio.create_task(take('admit-' + str(i), False)) for i in range(2)]
    tasks += [asyncio.create_task(take('send-' + str(i), True)) for i in range(6)]
    await asyncio.sleep(0)
    gate.release()
    await asyncio.gather(*tasks)
    assert granted == ['send-0', 'send-1', 'send-2', 'send-3', 'admit-0', 'send-4', 'send-5', 'admit-1']
    assert not gate.locked()


@pytest.mark.asyncio
async def test_ready_sends_and_order_updates_keep_fifo_as_they_pass_a_waiting_intent():
    gate = BotOwnership(None, 'test').submission_admission
    granted = []

    async def wait_for_slot(label, scope):
        async with scope:
            granted.append(label)

    async with gate.intent_write():
        tasks = [asyncio.create_task(wait_for_slot('intent', gate.intent_write()))]
        tasks += [asyncio.create_task(wait_for_slot(label, gate))
                  for label in ('fill', 'send-0', 'cancel', 'send-1', 'send-2')]
        tasks.append(asyncio.create_task(wait_for_slot('receipt', gate.final_send())))
        await asyncio.sleep(0)
    await asyncio.gather(*tasks)
    assert granted == ['receipt', 'fill', 'send-0', 'cancel', 'send-1', 'intent', 'send-2']


@pytest.mark.asyncio
@pytest.mark.parametrize('final', [False, True])
async def test_claiming_batch_does_not_skip_an_intervening_recorder_write(final):
    gate = BotOwnership(None, 'test').submission_admission
    queue = [QueuedWrite(), None, QueuedWrite()]
    granted = []

    async def wait_for_slot(index, work):
        if await gate.acquire(work=work, final=final):
            try:
                granted.append(index)
            finally:
                gate.release()

    async with gate:
        tasks = [asyncio.create_task(wait_for_slot(index, work)) for index, work in enumerate(queue)]
        await asyncio.sleep(0)
        (work, future), = gate.take_work(8, lambda item: isinstance(item, QueuedWrite), final=final, across_send_write=final)
        assert work is queue[0] and not queue[2].claimed
        future.set_result(None)
    await asyncio.gather(*tasks)
    assert granted == [1, 2]
    assert not gate.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize('size', [MAX_READY_SENDS, MAX_READY_SENDS + 1])
async def test_open_batch_crosses_at_most_one_contiguous_ready_burst(size):
    gate = BotOwnership(None, 'test').submission_admission
    granted = []
    ack = QueuedWrite()

    async def send(index):
        async with gate.write('final_authority', final=True):
            granted.append(index)

    async def acknowledge():
        if await gate.acquire(final=True, work=ack, operation='open_ack'):
            granted.append('ack')
            gate.release()

    async with gate:
        tasks = [asyncio.create_task(send(index)) for index in range(size)]
        tasks.append(asyncio.create_task(acknowledge()))
        await asyncio.sleep(0)
        peers = gate.take_work(9, final=True, across_send_write=True)
        for work, future in peers:
            assert work is ack
            future.set_result(None)
    await asyncio.gather(*tasks)
    assert ack.claimed == (size <= MAX_READY_SENDS)
    assert granted == list(range(size)) + ([] if ack.claimed else ['ack'])
    assert not gate.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize('first,second', [('transport_receipt', 'transport_receipt'),
                                          ('final_authority', 'transport_receipt'),
                                          ('transport_receipt', 'final_authority'),
                                          ('final_authority', 'final_authority')])
async def test_open_batch_never_crosses_a_second_group_of_send_writers(first, second):
    gate = BotOwnership(None, 'test').submission_admission
    first_ack, last_ack = QueuedWrite(), QueuedWrite()
    granted = []

    async def send_write(operation, index):
        async with gate.write(operation, final=True):
            granted.append((operation, index))

    async def acknowledge(work):
        if await gate.acquire(final=True, work=work):
            granted.append(('ack', work is last_ack))
            gate.release()

    async with gate:
        tasks = [asyncio.create_task(send_write(first, 1)), asyncio.create_task(acknowledge(first_ack)),
                 asyncio.create_task(send_write(second, 2)), asyncio.create_task(acknowledge(last_ack))]
        await asyncio.sleep(0)
        (work, future), = gate.take_work(8, final=True, across_send_write=True)
        assert work is first_ack and not last_ack.claimed
        future.set_result(None)
    await asyncio.gather(*tasks)
    assert granted == [(first, 1), (second, 2), ('ack', True)]
    assert not gate.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize('final', [False, True])
@pytest.mark.parametrize('granted_before_cancel', [False, True])
async def test_cancel_waiting_or_granted_task_cannot_leak_the_shared_slot(final, granted_before_cancel):
    gate = BotOwnership(None, 'test').submission_admission
    await gate.acquire()
    calls = []

    async def take(label):
        async with gate.final_send() if final else gate:
            calls.append(label)

    canceled = asyncio.create_task(take('canceled'))
    following = asyncio.create_task(take('following'))
    await asyncio.sleep(0)
    if granted_before_cancel:
        gate.release()
    canceled.cancel()
    if not granted_before_cancel:
        await asyncio.gather(canceled, return_exceptions=True)
        gate.release()
    await asyncio.gather(canceled, following, return_exceptions=True)
    assert canceled.cancelled() and calls == ['following']
    assert not gate.locked()
    async with gate:
        assert gate.locked()


@pytest.mark.asyncio
async def test_failed_final_holder_releases_slot_for_both_queues():
    gate = BotOwnership(None, 'test').submission_admission
    with pytest.raises(OSError, match='test gate failure'):
        async with gate.final_send():
            raise OSError('test gate failure')
    async with gate:
        assert gate.locked()
    assert not gate.locked()
    with pytest.raises(RuntimeError):
        gate.release()


@pytest.mark.asyncio
async def test_cancel_all_queued_classes_before_handoff_leaves_no_stale_grant():
    gate = BotOwnership(None, 'test').submission_admission
    await gate.acquire()
    entered = []

    async def take(identity, final):
        async with gate.final_send() if final else gate:
            entered.append(identity)
            await asyncio.sleep(0)

    tasks = [asyncio.create_task(take(i, i < 2)) for i in range(3)]
    await asyncio.sleep(0)
    for task in tasks:
        task.cancel()
    # Release before the canceled tasks resume and unlink their waiters.
    gate.release()
    fresh = asyncio.create_task(take('fresh', False))
    await asyncio.gather(*tasks, fresh, return_exceptions=True)
    assert all(task.cancelled() for task in tasks)
    assert entered == ['fresh'] and not gate.locked()


@pytest.mark.asyncio
async def test_final_context_exit_never_yields_after_fresh_send_permission(monkeypatch):
    owner = BotOwnership(None, 'test')
    monkeypatch.setattr(gates, 'active_guard', lambda: owner)
    callbacks = []

    async def fresh_permission(request):
        asyncio.get_running_loop().call_soon(callbacks.append, 'control callback')
        return 'fresh send permission'

    owner._authorize_rest = fresh_permission
    request = SimpleNamespace(url='https://offline.invalid/api/v5/trade/order')
    assert await owner.authorize_rest(request) == 'fresh send permission'
    assert not callbacks
    assert not owner.submission_admission.locked()
    await asyncio.sleep(0)
    assert callbacks == ['control callback']


@pytest.mark.asyncio
async def test_okx_busy_burst_delays_only_new_entries_before_intent(monkeypatch):
    from unittest.mock import ANY, AsyncMock

    from hummingbot.core import bot_ownership
    owner = BotOwnership(None, 'test')
    now = 5.
    monkeypatch.setattr(bot_ownership, 'time', SimpleNamespace(monotonic=lambda: now))
    order = SimpleNamespace(client_order_id='new')
    connector = SimpleNamespace(name='okx')
    owner._observe_order_pressure({'http_status': 500, 'code': '50013'})
    assert owner._entry_delay(connector, order) == 0
    owner._observe_order_pressure({'http_status': 503, 'code': '50001'})
    assert 0 < owner._entry_delay(connector, order) <= 1
    assert owner._entry_delay(SimpleNamespace(name='other'), order) == 0
    monkeypatch.setattr('hummingbot.core.cleanup_authority.current_cleanup_scope', lambda: 'emergency')
    assert owner._entry_delay(connector, order) == 0
    monkeypatch.setattr('hummingbot.core.cleanup_authority.current_cleanup_scope', lambda: None)
    owner._track_submission_task = lambda order: None
    owner._quote_wallet_rechecks = lambda *args: ()
    owner._admit_intent_turn = AsyncMock(return_value=True)

    async def sleep(delay):
        nonlocal now
        owner._admit_intent_turn.assert_not_awaited()
        now += delay

    monkeypatch.setattr(asyncio, 'sleep', sleep)
    await owner.admit_order(connector, order)
    owner._admit_intent_turn.assert_awaited_once_with(connector, order, ANY)
    assert now == pytest.approx(5.6)
    assert owner._entry_delay(connector, order) == pytest.approx(.1)
    now = 7.
    assert owner._entry_delay(connector, order) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('operations,grouped', [
    (['transport_receipt', 'final_authority'], True),
    (['final_authority', 'transport_receipt', 'final_authority'], True),
    (['transport_receipt', 'transport_receipt'], False),
    (['final_authority'] * MAX_READY_SENDS + ['transport_receipt'], False),
    (['transport_receipt', 'other_write'], False),
])
async def test_open_can_share_one_bounded_mixed_burst_without_reordering_writers(operations, grouped):
    gate = BotOwnership(None, 'test').submission_admission
    ack = QueuedWrite()
    grants = []

    async def writer(index, op):
        async with gate.write(op, final=True):
            grants.append(index)

    async def receive():
        if await gate.acquire(final=True, work=ack, operation='open_ack'):
            gate.release()

    async with gate:
        tasks = [asyncio.create_task(writer(i, op)) for i, op in enumerate(operations)]
        tasks.append(asyncio.create_task(receive()))
        await asyncio.sleep(0)
        for work, future in gate.take_work(8, final=True, across_send_write=True):
            assert work is ack
            future.set_result(None)
    await asyncio.gather(*tasks)
    assert grants == list(range(len(operations)))
    assert ack.claimed is grouped
    assert not gate.locked()


def test_forbidden_order_paces_new_entries_immediately_and_preserves_exit_paths(monkeypatch):
    from hummingbot.core import bot_ownership
    from hummingbot.core.data_type.common import PositionAction

    owner = BotOwnership(None, 'test')
    now = 5.
    monkeypatch.setattr(bot_ownership, 'time', SimpleNamespace(monotonic=lambda: now))
    spot = SimpleNamespace(name='okx')
    order = SimpleNamespace(client_order_id='new')
    owner._observe_order_pressure({'http_status': 403})
    assert owner._entry_delay(spot, order) == pytest.approx(.5)
    assert owner._entry_delay(SimpleNamespace(name='okx_perpetual'), SimpleNamespace(position=PositionAction.CLOSE)) == 0
    assert owner._entry_delay(spot, order) == pytest.approx(.6)
    with monkeypatch.context() as patch:
        patch.setattr('hummingbot.core.cleanup_authority.current_cleanup_scope', lambda: 'cleanup')
        assert owner._entry_delay(spot, order) == 0
    now += 2
    assert owner._entry_delay(spot, order) == 0
