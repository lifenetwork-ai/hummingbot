"""One owner-loop slot with bounded preference for ready work."""
import asyncio
from collections import deque
from contextlib import asynccontextmanager
from contextvars import Context, copy_context
from dataclasses import dataclass, field
from time import monotonic
from typing import Callable, Optional

from hummingbot.core.engine_diagnostics import RecorderWriteTiming

MAX_INTENT_BATCH = 10
MAX_READY_SENDS = 4
INTENT_PRIORITY_WAIT_SECONDS = .1


@dataclass(kw_only=True)
class QueuedWrite:
    context: Context = field(default_factory=copy_context)
    claimed: bool = False
    cancelled: bool = False
    on_claim: Optional[Callable[[], None]] = None


@dataclass
class QueuedIntent(QueuedWrite):
    connector: object
    order: object


@dataclass(frozen=True)
class QueuedSendRead:
    """A scheduling hint only. Never grants a send or removes a peer from the queue."""
    client_id: str
    scope: tuple
    lease: object = field(repr=False)


class SubmissionAdmission:
    """FIFO grants within each class, with bounded priority at the recorder.

    Received venue evidence gets bounded priority over ordinary writes.
    New intents can wait behind ready sends and other ordinary writes without
    reordering those writes.
    """

    def __init__(self, *, track_writes=False):
        self._locked = False
        self.turn = 0
        self._admissions, self._sends, self._intent_writes = deque(), deque(), deque()
        self._queued_writes = {}
        self._intent_since = {}
        self._send_write_waiters = {}
        self._deferred_authorities = set()
        self._owed_intent = None
        self._send_streak = 0
        self._write_streak = 0
        self._write_timing = RecorderWriteTiming() if track_writes else None

    def locked(self):
        return self._locked

    async def acquire(self, *, final=False, work=None, intent_write=False, operation='other_write', send_read=None):
        queue = self._sends if final else self._intent_writes if intent_write else self._admissions
        if not self._locked and not (self._admissions or self._sends or self._intent_writes):
            self._locked = True
            self._count_grant(queue)
            if self._write_timing is not None:
                self._write_timing.acquired(operation)
            return True
        future = asyncio.get_running_loop().create_future()
        if queue is self._intent_writes:
            self._intent_since[future] = monotonic()
        if work is not None:
            self._queued_writes[future] = work
        send_write = final and operation in ('transport_receipt', 'final_authority')
        if send_write:
            self._send_write_waiters[future] = send_read if send_read is not None else operation
        # A prepared send can be in the ordinary FIFO behind a tracker
        # update. Remember only those that preceded the waiting intent.
        deferred = queue is self._admissions and operation == 'final_authority' and not self._intent_writes
        if deferred:
            self._deferred_authorities.add(future)
        queue.append(future)
        if not self._locked:
            self._wake_next()
        try:
            granted = await future if work is None else await asyncio.shield(future)
            if granted is True and self._write_timing is not None:
                self._write_timing.acquired(operation)
            return granted
        except BaseException:
            if work is not None and work.claimed:
                work.cancelled = True
                # The original caller must wait for a claimed transaction.
                while not future.done():
                    try:
                        await asyncio.shield(future)
                    except asyncio.CancelledError:
                        continue
            elif future.done() and not future.cancelled() and future.result() is True:
                # A grant reserves the slot before the task resumes. Hand it on
                # if that task is canceled at exactly this boundary.
                self.release()
            else:
                future.cancel()
                try:
                    queue.remove(future)
                except ValueError:
                    pass
                if not self._locked:
                    self._wake_next()
            raise
        finally:
            self._queued_writes.pop(future, None)
            if queue is self._intent_writes:
                self._intent_since.pop(future, None)
                if self._owed_intent is future:
                    self._owed_intent = None
            if deferred:
                self._deferred_authorities.discard(future)
            if send_write:
                self._send_write_waiters.pop(future, None)

    def take_work(self, maximum, compatible=None, *, final=False, across_send_write=False):
        """Collect peers across one bounded send burst, preserving writer order."""
        queue = self._sends if final else self._admissions
        peers = []
        interleaved = []
        can_cross = across_send_write
        crossed_receipt = False
        try:
            while queue and len(peers) < maximum:
                future = queue[0]
                if future.done():
                    queue.popleft()
                    continue
                if can_cross and future in self._send_write_waiters:
                    receipt = self._send_write_waiters[future] == 'transport_receipt'
                    if receipt and crossed_receipt:
                        break
                    crossed_receipt |= receipt
                    interleaved.append(queue.popleft())
                    can_cross = len(interleaved) < MAX_READY_SENDS
                    continue
                work = self._queued_writes.get(future)
                if work is None or compatible is not None and not compatible(work):
                    break
                if interleaved:
                    can_cross = False
                queue.popleft()
                work.claimed = True
                if work.on_claim is not None:
                    work.on_claim()
                peers.append((work, future))
        finally:
            queue.extendleft(reversed(interleaved))
        return peers

    def _wake_next(self):
        for queue in (self._admissions, self._sends, self._intent_writes):
            while queue and queue[0].done():
                queue.popleft()
        # Two nested bursts can otherwise cost a queued intent 4 * 5 + 4
        # recorder turns. Once it ages, rotate all three classes one at a
        # time. Never preempt the holder or reorder evidence within a class.
        burst = MAX_READY_SENDS
        if self._intent_writes and monotonic() - self._intent_since[self._intent_writes[0]] >= INTENT_PRIORITY_WAIT_SECONDS:
            burst = 1
        if self._intent_writes and self._intent_writes[0] is self._owed_intent:
            queue = self._intent_writes
        elif self._sends and (not (self._admissions or self._intent_writes) or self._send_streak < burst):
            queue = self._sends
        elif self._admissions and (not self._intent_writes or self._write_streak < burst):
            queue = self._admissions
        elif self._intent_writes:
            queue = self._intent_writes
            # The ACK that forced this send into the FIFO may have used
            # the last ordinary turn. Finish one earlier authority check,
            # then repay the intent immediately, even under a receipt burst.
            if self._admissions and self._admissions[0] in self._deferred_authorities:
                self._owed_intent = queue[0]
                queue = self._admissions
        else:
            self._send_streak = self._write_streak = 0
            return
        self._count_grant(queue)
        self._locked = True
        queue.popleft().set_result(True)

    def adjacent_reads(self, first):
        """Peek only. Peers keep their own FIFO slots, cancellations and final checks."""
        if self._admissions or self._intent_writes:
            return []
        peers = []
        seen = {first.client_id}
        for future in self._sends:
            work = self._send_write_waiters.get(future)
            if (future.done() or not isinstance(work, QueuedSendRead)
                    or work.scope != first.scope or work.client_id in seen):
                break
            peers.append(work)
            seen.add(work.client_id)
            if len(seen) >= MAX_READY_SENDS:
                break
        return peers

    def _count_grant(self, queue):
        self.turn += 1
        self._send_streak = min(MAX_READY_SENDS, self._send_streak + 1) if queue is self._sends else 0
        if queue is self._admissions:
            self._write_streak = min(MAX_READY_SENDS, self._write_streak + 1)
        elif queue is self._intent_writes:
            self._write_streak = 0

    def release(self):
        if not self._locked:
            raise RuntimeError('Submission admission slot is not acquired')
        if self._write_timing is not None:
            self._write_timing.released()
        self._locked = False
        self._wake_next()

    async def __aenter__(self):
        await self.acquire()

    async def __aexit__(self, *_):
        self.release()

    def final_send(self, *, operation='other_write'):
        return self.write(operation, final=True)

    def receipt_write(self):
        return self.write('transport_receipt', final=True)

    def intent_write(self):
        return self.write('intent', intent_write=True, observe_wait=True)

    @asynccontextmanager
    async def write(self, operation, *, final=False, intent_write=False, observe_wait=False,
                    respect_queued_writes=False, send_read=None):
        timing = self._write_timing if observe_wait and self._locked else None
        wait = timing.begin_wait() if timing is not None else None
        # An earlier ordinary write can retire a prepared order in the tracker.
        if respect_queued_writes and self._admissions:
            final = False
        if send_read is not None and final:
            await self.acquire(final=True, operation=operation, send_read=send_read)
        else:
            await self.acquire(final=final, intent_write=intent_write, operation=operation)
        try:
            if wait is not None:
                timing.report_wait(wait)
            yield
        finally:
            self.release()
