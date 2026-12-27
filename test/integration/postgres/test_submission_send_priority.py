"""Fresh native bursts measure enqueue-to-venue latency with unchanged SQL fences."""
import asyncio
import json
import time
from decimal import Decimal
from statistics import mean
from test.integration.postgres.test_ownership import owned as owned_fixture
from test.integration.postgres.test_performance import queries, report
from test.integration.postgres.test_submission_admission_fairness import native as native_fixture
from unittest.mock import patch

import pytest
from sqlalchemy import event, func, literal, select, update

from hummingbot.connector import markets_recorder
from hummingbot.core import bot_ownership, engine_diagnostics
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState, OrderUpdate
from hummingbot.core.event.event_forwarder import EventForwarder
from hummingbot.core.event.events import MarketEvent
from hummingbot.core.order_submission_guard import session_order_scope
from hummingbot.core.submission_admission import MAX_READY_SENDS
from hummingbot.model.bot_state import BotState
from hummingbot.model.db_migration.postgres.connection import _OBSERVATION_ENGINE
from hummingbot.model.order import Order
from hummingbot.model.order_status import OrderStatus
from hummingbot.model.runtime_journal import SubmissionAttempt

owned = owned_fixture
native = native_fixture


class FIFOAdmission(asyncio.Lock):
    async def acquire(self, *, final=False, work=None, operation=None):
        return await super().acquire()

    def take_work(self, maximum, compatible=None, *, final=False, across_send_write=False):
        return []

    def final_send(self, *, operation=None):
        return self

    def receipt_write(self):
        return self

    def intent_write(self):
        return self

    def write(self, operation, *, final=False, observe_wait=False, respect_queued_writes=False):
        return self


def test_ready_send_passes_admission_waiting_on_recorder(native, monkeypatch):
    first_ready, enter_final = asyncio.Event(), asyncio.Event()
    next_waiting = asyncio.Event()
    actions = []
    authorize = native.owner.authorize_rest
    acquire = native.recorder.order_writes.acquire
    persist = native.recorder.persist_order_intent
    reply = native.transport.call.side_effect

    async def hold_first_before_final(request):
        if json.loads(request.data)['clOrdId'] == 'ready':
            first_ready.set()
            await enter_final.wait()
        return await authorize(request)

    async def observe_recorder_wait(**kwargs):
        if kwargs.get('intent_write') and asyncio.current_task().get_name() == 'next-intent':
            next_waiting.set()
        return await acquire(**kwargs)

    async def record(connector, order):
        result = await persist(connector, order)
        actions.append(('intent', order.client_order_id))
        return result

    async def venue(request):
        identity = json.loads(request.data)['clOrdId']
        assert identity in native.owner.sent_intents
        actions.append(('wire', identity))
        return await reply(request)

    async def exercise():
        def submit(identity, **kwargs):
            return asyncio.create_task(native.market._create_order(
                TradeType.BUY, identity, 'LIFE-USDT', Decimal('5'),
                OrderType.LIMIT_MAKER, Decimal('10')), **kwargs)

        with session_order_scope(native.session.id, native.session.generation):
            first = submit('ready')
            await asyncio.wait_for(first_ready.wait(), 2)
            async with native.recorder.order_writes:
                following = submit('next', name='next-intent')
                await asyncio.wait_for(next_waiting.wait(), 2)
                enter_final.set()
                await asyncio.sleep(0)
            await asyncio.gather(first, following)

    monkeypatch.setattr(native.owner, 'authorize_rest', hold_first_before_final)
    monkeypatch.setattr(native.recorder.order_writes, 'acquire', observe_recorder_wait)
    monkeypatch.setattr(native.recorder, 'persist_order_intent', record)
    native.transport.call.side_effect = venue
    native.loop.run_until_complete(asyncio.wait_for(exercise(), 5))
    assert actions == [('intent', 'ready'), ('wire', 'ready'), ('intent', 'next'), ('wire', 'next')]
    with native.manager.get_new_session() as db:
        assert {row.order_id: row.state for row in db.query(SubmissionAttempt)} == {
            'ready': 'acknowledged', 'next': 'acknowledged',
        }
    assert not native.store.read()['recovery_state'].get('halt')


@pytest.mark.parametrize('interleave', ['none', 'receipt', 'authority', 'authority_burst', 'mixed'])
@pytest.mark.parametrize('size', [2, 10])
def test_received_open_acks_commit_as_a_batch_before_queued_recorder_work(native, monkeypatch, interleave, size):
    ids = tuple(f'private-open-{index}' for index in range(size))
    authorities = {'authority': 1, 'authority_burst': MAX_READY_SENDS, 'mixed': MAX_READY_SENDS - 1}.get(interleave, 0)
    with_receipt = interleave in ('receipt', 'mixed')
    receipt_id = 'http-response'
    submitted_ids = (*ids, receipt_id) if with_receipt else ids
    dispatched, all_dispatched = set(), native.loop.create_future()
    release_rest, release_receipt, interleaved_queued = (asyncio.Event() for _ in range(3))
    ack_queued = asyncio.Queue()
    ordinary_observations, authority_observations, writes = [], [], []
    reply = native.transport.call.side_effect
    slot = native.recorder.order_writes
    acquire = slot.acquire
    persist = native.recorder._persist_order_acknowledgements

    async def venue(request):
        identity = json.loads(request.data)['clOrdId']
        assert identity not in dispatched
        dispatched.add(identity)
        if dispatched == set(submitted_ids):
            all_dispatched.set_result(None)
        await (release_receipt if identity == receipt_id else release_rest).wait()
        return await reply(request)

    async def observe_queue(**kwargs):
        if kwargs.get('operation') == 'open_ack':
            ack_queued.put_nowait(None)
        if (kwargs.get('operation') == 'transport_receipt'
                or asyncio.current_task().get_name() == 'interleaved-final-authority'):
            interleaved_queued.set()
        return await acquire(**kwargs)

    async def persist_acks(market, prepared):
        writes.append(tuple(plan.event.order_id for _, _, plan in prepared))
        return await persist(market, prepared)

    async def ordinary_write():
        async with slot:
            with native.manager.get_new_session() as db:
                ordinary_observations.append([db.get(Order, identity).creation_pending for identity in ids])

    async def final_authority():
        async with slot.write('final_authority', final=True, respect_queued_writes=True):
            with native.manager.get_new_session() as db:
                authority_observations.append([db.get(Order, identity).creation_pending for identity in ids])

    async def exercise():
        with session_order_scope(native.session.id, native.session.generation):
            submissions = [asyncio.create_task(native.market._create_order(
                TradeType.BUY, identity, 'LIFE-USDT', Decimal('5'),
                OrderType.LIMIT_MAKER, Decimal('10'))) for identity in submitted_ids]
        try:
            # REST replies are held until the private events are queued.
            # Race the barrier against early exits, using the real transport
            # deadline and the outer exercise timeout to bound this wait.
            done, _ = await asyncio.wait([all_dispatched, *submissions], return_when=asyncio.FIRST_COMPLETED)
            assert done == {all_dispatched}, f"Submission ended before ACK barrier, dispatched={dispatched}"
            queued_writes = []
            async with slot:
                if not authorities:
                    queued_writes.append(asyncio.create_task(ordinary_write()))
                    await asyncio.sleep(0)
                # Queue a response or final send checks between the first two private OPEN events.
                acks = []
                for index, identity in enumerate(ids):
                    if index == 1:
                        if with_receipt:
                            release_receipt.set()
                            await asyncio.wait_for(interleaved_queued.wait(), 3)
                        if authorities:
                            for _ in range(authorities):
                                interleaved_queued.clear()
                                queued_writes.append(asyncio.create_task(
                                    final_authority(), name='interleaved-final-authority'))
                                await asyncio.wait_for(interleaved_queued.wait(), 3)
                            queued_writes.append(asyncio.create_task(ordinary_write()))
                    acks.append(native.market._order_tracker.process_order_update(OrderUpdate(
                        trading_pair='LIFE-USDT', update_timestamp=time.time(), new_state=OrderState.OPEN,
                        client_order_id=identity, exchange_order_id='venue-' + identity)))
                    await asyncio.wait_for(ack_queued.get(), 3)
            await asyncio.gather(*queued_writes, *acks)
        finally:
            release_receipt.set()
            release_rest.set()
            await asyncio.gather(*submissions)

    native.transport.call.side_effect = venue
    monkeypatch.setattr(slot, 'acquire', observe_queue)
    monkeypatch.setattr(native.recorder, '_persist_order_acknowledgements', persist_acks)
    native.loop.run_until_complete(asyncio.wait_for(exercise(), 10))
    assert ordinary_observations == [[False] * size]
    assert authority_observations == [[False] * size] * authorities
    assert writes == ([ids, (receipt_id,)] if with_receipt else [ids])
    assert native.transport.call.await_count == len(submitted_ids)
    assert not slot.locked()
    with native.manager.get_new_session() as db:
        attempts = {row.order_id: row for row in db.query(SubmissionAttempt)}
        assert {identity: row.state for identity, row in attempts.items()} == dict.fromkeys(submitted_ids, 'acknowledged')
        assert all(row.receipt['order']['ordId'] == 'venue-' + identity for identity, row in attempts.items())
        assert db.query(OrderStatus).filter(OrderStatus.status == 'BuyOrderCreated').count() == len(submitted_ids)
    assert not native.store.read()['recovery_state'].get('halt')


@pytest.mark.parametrize('previous_ack_limit', [8, None], ids=['previous', 'candidate'])
def test_two_sided_ladder_uses_native_persistence_with_production_batch_limits(native, monkeypatch, previous_ack_limit):
    if previous_ack_limit is not None:
        monkeypatch.setattr(markets_recorder, 'MAX_ORDER_ACK_BATCH', previous_ack_limit)
    first_ready = 0.0
    dispatched, acknowledgements = {}, []
    reply = native.transport.call.side_effect

    def roundtrip(*args):
        time.sleep(.003)

    async def venue(request):
        identity = json.loads(request.data)['clOrdId']
        assert identity not in dispatched
        dispatched[identity] = (time.perf_counter() - first_ready) * 1000
        return await reply(request)

    def acknowledge(created):
        elapsed = (time.perf_counter() - first_ready) * 1000
        order = native.market.in_flight_orders[created.order_id]
        acknowledgements.append((created.order_id, elapsed, order.current_state))

    async def burst():
        nonlocal first_ready
        first_ready = time.perf_counter()
        with session_order_scope(native.session.id, native.session.generation):
            await asyncio.gather(*(native.market._create_order(
                side, f'ladder-{side.name}-{level}', 'LIFE-USDT', Decimal('1'),
                OrderType.LIMIT_MAKER, Decimal('10')) for side in (TradeType.BUY, TradeType.SELL) for level in range(10)))

    # Measure the committed event visible to the strategy without replacing the tracker.
    listener = EventForwarder(acknowledge)
    tags = (MarketEvent.BuyOrderCreated, MarketEvent.SellOrderCreated)
    for tag in tags:
        native.market.add_listener(tag, listener)
    event.listen(native.engine, 'after_cursor_execute', roundtrip)
    try:
        with patch.object(native.transport.call, 'side_effect', venue), \
                queries(native.engine) as statements:
            native.loop.run_until_complete(asyncio.wait_for(burst(), 10))
    finally:
        event.remove(native.engine, 'after_cursor_execute', roundtrip)
        for tag in tags:
            native.market.remove_listener(tag, listener)
    opened = {identity: elapsed for identity, elapsed, _ in acknowledgements}
    assert len(dispatched) == len(acknowledgements) == len(opened) == native.transport.call.await_count == 20
    assert all(state is OrderState.OPEN for _, _, state in acknowledgements)
    assert dispatched.keys() == opened.keys()
    assert all(opened[identity] >= dispatched[identity] for identity in dispatched)
    with native.manager.get_new_session() as db:
        assert db.query(SubmissionAttempt).filter_by(state='acknowledged').count() == 20
        assert db.query(Order).filter_by(creation_pending=False).count() == 20
    assert not native.store.read()['recovery_state'].get('halt')
    report(f'two_sided_ladder_ack_{markets_recorder.MAX_ORDER_ACK_BATCH}', {
        'first_dispatch_ms': min(dispatched.values()), 'last_dispatch_ms': max(dispatched.values()),
        'last_open_ms': max(opened.values()), 'sql_statements': len(statements),
    })


@pytest.mark.parametrize('size', [10, 20])
@pytest.mark.parametrize('reuse', [False, True], ids=['separate-checkouts', 'shared-checkout'])
def test_mm_send_burst_reuses_the_connection_that_read_authority(native, monkeypatch, size, reuse):
    read_connections, marker_connections, covered = {}, {}, set()
    checkout = native.engine.dialect.do_ping
    select_owner = native.owner._select_pooled_owner
    initially_checked_out = native.engine.pool.checkedout()
    tracer = engine_diagnostics.EngineDiagnostics(max_active=64)
    placements = []
    retain_submission = tracer._retain_submission

    def retain(row):
        retain_submission(row)
        if row['operation'] == 'order.place':
            placements.append(row)

    def ping(connection):
        if _OBSERVATION_ENGINE.get() is not native.engine:
            time.sleep(.008)  # Model the extra round trip when pre-ping reaches PostgreSQL.
        return checkout(connection)

    def read(statement, parameters=None, *, lease=None):
        return select_owner(statement, parameters, lease=lease if reuse else None)

    def observe(connection, cursor, statement, parameters, *_):
        if 'prepared_send_context' in statement and 'send_order_id' in parameters:
            read_connections[parameters['send_order_id']] = connection
            covered.add(parameters['send_order_id'])
            covered.update(parameters.get('peer_ids', ()))
        if statement.startswith('UPDATE submission_attempts') and 'possibly_sent' in parameters.values():
            marker_connections[parameters['order_id_1']] = connection

    async def burst():
        with session_order_scope(native.session.id, native.session.generation):
            await asyncio.gather(*(native.market._create_order(
                TradeType.BUY if index % 2 else TradeType.SELL, f'checkout-{index}', 'LIFE-USDT',
                Decimal('1'), OrderType.LIMIT_MAKER, Decimal('10')) for index in range(size)))

    monkeypatch.setattr(native.engine.dialect, 'do_ping', ping)
    monkeypatch.setattr(native.owner, '_select_pooled_owner', read)
    monkeypatch.setattr(engine_diagnostics, '_ACTIVE', tracer)
    monkeypatch.setattr(tracer, '_retain_submission', retain)
    event.listen(native.engine, 'before_cursor_execute', observe)
    try:
        native.loop.run_until_complete(asyncio.wait_for(burst(), 10))
    finally:
        event.remove(native.engine, 'before_cursor_execute', observe)
    assert len(marker_connections) == native.transport.call.await_count == size
    assert covered == set(marker_connections)
    assert len(read_connections) * MAX_READY_SENDS >= size
    # Every marker must use the connection that read its own prepared context,
    # including a peer that inherited the group's idle checkout.
    used = set(marker_connections.values())
    if reuse:
        assert used == set(read_connections.values())
        assert all(marker_connections[key] is connection for key, connection in read_connections.items())
    else:
        assert used.isdisjoint(read_connections.values())
    assert native.engine.pool.checkedout() == initially_checked_out
    with native.manager.get_new_session() as db:
        assert db.query(SubmissionAttempt).filter_by(state='acknowledged').count() == size
    assert len(placements) == size
    latencies = sorted(span['ready_to_dispatch_ms'] for span in placements)
    slot_waits = sorted(span['final_slot_wait_ms'] for span in placements)
    p95_index = (size * 95 + 99) // 100 - 1
    report(f'mm_send_checkout_{size}_{reuse}', {
        'ready_to_dispatch_p95_ms': latencies[p95_index],
        'final_slot_wait_p95_ms': slot_waits[p95_index],
        'ready_to_dispatch_max_ms': latencies[-1],
        'pooled_authority_and_marker_checkouts': len(used | set(read_connections.values())),
    })


@pytest.mark.parametrize('trial,fifo', [(i, fifo) for i in range(3) for fifo in (True, False)])
def test_fresh_twelve_order_enqueue_to_acceptance(native, trial, fifo, monkeypatch):
    # Compare scheduling alone, with intent batching disabled for both modes.
    monkeypatch.setattr(bot_ownership, 'MAX_INTENT_BATCH', 1)
    if fifo:
        native.recorder.order_writes = FIFOAdmission()
    original_record, original_reply = native.recorder.persist_order_intent, native.transport.call.side_effect
    accepted, admissions, probes = [], [], []
    origin = [0.0]

    async def record(connector, order):
        cancelled = await original_record(connector, order)
        admissions.append(order.client_order_id)
        if len(admissions) == 1:
            queued = time.perf_counter()
            asyncio.get_running_loop().call_soon(
                lambda: probes.append(dict(admissions=len(admissions), wait_ms=(time.perf_counter() - queued) * 1000)))
        return cancelled

    async def venue(request):
        accepted.append(dict(order=json.loads(request.data)['clOrdId'],
                             elapsed_ms=(time.perf_counter() - origin[0]) * 1000))
        return await original_reply(request)

    def roundtrip(*args):
        time.sleep(.002)

    async def burst():
        origin[0] = time.perf_counter()
        with session_order_scope(native.session.id, native.session.generation):
            tasks = [asyncio.create_task(native.market._create_order(
                TradeType.BUY, 'priority-' + str(i), 'LIFE-USDT', Decimal('5'),
                OrderType.LIMIT_MAKER, Decimal('10'))) for i in range(12)]
        await asyncio.gather(*tasks)
        await asyncio.sleep(0)

    event.listen(native.engine, 'after_cursor_execute', roundtrip)
    try:
        with patch.object(native.recorder, 'persist_order_intent', side_effect=record), \
                patch.object(native.transport.call, 'side_effect', venue), queries(native.engine) as statements:
            native.loop.run_until_complete(burst())
    finally:
        event.remove(native.engine, 'after_cursor_execute', roundtrip)
    assert len(admissions) == len(accepted) == native.transport.call.await_count == 12
    assert probes[0]['admissions'] == 1
    assert not native.owner.submission_tasks and not native.owner.transport_tasks
    assert not native.owner.submission_admission.locked()
    with native.manager.get_new_session() as db:
        assert db.query(Order).count() == db.query(SubmissionAttempt).count() == 12
        assert not db.query(Order).filter(Order.creation_pending.is_(True)).count()
        assert {row.state for row in db.query(SubmissionAttempt)} == {'acknowledged'}
        assert all(row.payload_hash and row.receipt['http_status'] == 200 for row in db.query(SubmissionAttempt))
    assert not native.store.read()['recovery_state'].get('halt')
    values = [row['elapsed_ms'] for row in accepted]
    report(f'send_priority_{trial}_{"fifo" if fifo else "priority"}', dict(
        offered_orders=12, sql_statements=len(statements), injected_roundtrip_seconds=.002,
        first_accept_ms=min(values), mean_accept_ms=mean(values), last_accept_ms=max(values),
        accepts=accepted, callback=probes[0],
        scope='Fresh equal ledgers; native connector and real PG; not HTTP/exchange performance qualification'))


@pytest.mark.parametrize('change', ['stop', 'version'])
def test_control_callback_after_first_prioritized_send_fences_queued_orders(native, change):
    original = native.owner._record_send_attempt
    sent, revoked = [], []

    def revoke():
        if change == 'stop':
            native.store.control(expected_version=native.owner.version, desired_state='stopped')
        else:
            # Simulate the version advance from a separate MM control writer.
            # Legacy start is intentionally unavailable with armed spot_outflow.
            with native.engine.begin() as connection:
                changed = connection.execute(update(BotState).where(
                    BotState.bot_id == native.store.bot_id, BotState.control_version == native.owner.version
                ).values(control_version=native.owner.version + 1))
                assert changed.rowcount == 1
        revoked.append(change)

    async def record(identity, *args):
        await original(identity, *args)
        sent.append(identity)
        if len(sent) == 1:
            asyncio.get_running_loop().call_soon(revoke)

    async def burst():
        with session_order_scope(native.session.id, native.session.generation):
            tasks = [asyncio.create_task(native.market._create_order(
                TradeType.BUY, 'revoked-' + str(i), 'LIFE-USDT', Decimal('5'),
                OrderType.LIMIT_MAKER, Decimal('10'))) for i in range(12)]
        await asyncio.gather(*tasks)
        await asyncio.sleep(0)

    with patch.object(native.owner, '_record_send_attempt', side_effect=record):
        native.loop.run_until_complete(burst())
    assert revoked == [change]
    assert len(sent) == native.transport.call.await_count == 1
    assert not native.owner.submission_tasks and not native.owner.transport_tasks
    assert not native.owner.submission_admission.locked()
    with native.manager.get_new_session() as db:
        assert db.query(SubmissionAttempt).filter(SubmissionAttempt.state == 'acknowledged').count() == 1
        assert not db.query(Order).filter(Order.creation_pending.is_(True)).count()
    assert not native.store.read()['recovery_state'].get('halt')


@pytest.mark.parametrize('interruption', [
    'individual', 'none', 'stop', 'cancel', 'new_pending', 'aged', 'context', 'runtime', 'heartbeat', 'projection'
])
def test_consecutive_spot_sends_share_only_the_read_not_authorization(native, monkeypatch, interruption):
    """Queue four prepared orders together. Every dispatch still needs its own marker."""
    owner, slot = native.owner, native.recorder.order_writes
    checkouts = native.engine.pool.checkedout()
    authorize, transport = owner.authorize_rest, native.transport.call.side_effect
    ready, dispatched, elapsed = [], [], []
    arrive = asyncio.Event()
    if interruption == 'individual':
        monkeypatch.setattr(slot, 'adjacent_reads', lambda first: [])
    # Force both age branches without depending on runner load.
    if interruption not in ('runtime', 'individual'):
        monkeypatch.setattr(bot_ownership, 'MAX_SEND_READ_AGE_SECONDS', 0 if interruption == 'aged' else 30)
    started = None
    ids = [f'cohort-{i}' for i in range(MAX_READY_SENDS)]

    async def barrier(request):
        ready.append((asyncio.current_task(), json.loads(request.data)['clOrdId']))
        await arrive.wait()
        return await authorize(request)

    async def venue(request):
        identity = json.loads(request.data)['clOrdId']
        elapsed.append(round((time.perf_counter() - started) * 1000, 3))
        assert identity not in dispatched
        with native.manager.get_new_session() as db:
            assert db.get(SubmissionAttempt, identity).state == 'possibly_sent'
        dispatched.append(identity)
        if len(dispatched) == 1:
            if interruption == 'stop':
                native.store.control(expected_version=owner.version, desired_state='stopped')
            elif interruption == 'cancel':
                ready[1][0].cancel()
            elif interruption == 'context':
                with native.engine.begin() as db:
                    db.execute(update(SubmissionAttempt).where(
                        SubmissionAttempt.order_id == ready[1][1]).values(state='uncertain'))
            elif interruption == 'projection':
                projection = owner.spot_outflow.projection
                with native.engine.connect() as db:
                    now_ms = int(db.scalar(select(func.extract('epoch', func.clock_timestamp()) * 1000)))
                assert now_ms > projection.now_ms
                projection.advance(now_ms)
            elif interruption == 'heartbeat':
                with native.engine.begin() as db:
                    db.execute(update(BotState).values(heartbeat=BotState.heartbeat))
            elif interruption == 'new_pending':
                with native.engine.begin() as db:
                    db.execute(Order.__table__.insert().from_select(
                        [c.name for c in Order.__table__.columns],
                        select(*(literal('unrelated') if c.name == 'id' else c for c in Order.__table__.columns))
                        .where(Order.id == identity)))
        return await transport(request)

    async def exercise():
        nonlocal started
        with session_order_scope(native.session.id, native.session.generation):
            tasks = [
                asyncio.create_task(native.market._create_order(
                    TradeType.BUY, identity, 'LIFE-USDT', Decimal('1'), OrderType.LIMIT_MAKER, Decimal('10')))
                for identity in ids
            ]
            while len(ready) < len(tasks):
                await asyncio.sleep(.001)
            async with slot:
                arrive.set()
                await asyncio.sleep(0)
                started = time.perf_counter()
            outcomes = await asyncio.gather(*tasks, return_exceptions=True)
            for result in outcomes:
                if isinstance(result, BaseException) and not (interruption == 'cancel' and isinstance(result, asyncio.CancelledError)):
                    raise result

    monkeypatch.setattr(owner, 'authorize_rest', barrier)
    native.transport.call.side_effect = venue
    with queries(native.engine) as statements:
        native.loop.run_until_complete(asyncio.wait_for(exercise(), 12))
    assert native.engine.pool.checkedout() == checkouts
    assert not slot.locked()
    assert dispatched[0] == ready[0][1]
    if interruption in ('none', 'individual', 'aged', 'runtime'):
        assert dispatched == [identity for _, identity in ready]
        reads = [s for s in statements if 'prepared_send_context' in s and 'pg_locks' in s]
        if interruption == 'runtime':
            assert 1 <= len(reads) <= len(ids)
        else:
            assert len(reads) == (1 if interruption == 'none' else len(ids))
        report('prepared_spot_' + interruption, dict(reads=len(reads), dispatch_ms=elapsed))
    elif interruption in ('heartbeat', 'projection'):
        assert dispatched == [identity for _, identity in ready]
        assert sum('prepared_send_context' in s and 'pg_locks' in s for s in statements) >= 2
        assert not owner.spot_outflow.projection.clock_failure
    elif interruption in ('cancel', 'context'):
        assert ready[1][1] not in dispatched
    else:
        assert len(dispatched) == 1
