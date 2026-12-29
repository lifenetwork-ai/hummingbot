"""Incomplete terminal proofs must not starve later independently provable orders."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.order_submission_guard import SubmissionBlocked
from hummingbot.core.spot_outflow_guard import SpotOutflowGuard


def guard_with_pending(count=9):
    guard = SpotOutflowGuard(SimpleNamespace(), dict(trading_pair='LIFE-USDT', window_seconds=60,
                                                     max_net_outflow_quote='100', fee_allowance_rate='.01'))
    for index in range(count):
        identity = f'order-{index}'
        guard.orders[identity] = (None, SimpleNamespace(is_done=True, current_state=OrderState.CANCELED))
        guard.mark_terminal_pending(identity)
    return guard


@pytest.mark.parametrize('failure', [None, ValueError, OSError, asyncio.TimeoutError])
def test_bounded_polls_reach_later_successes_behind_four_incomplete_proofs(failure):
    guard = guard_with_pending()
    blocked = set(list(guard.terminal_pending)[:4])
    ready = set(guard.orders) - blocked
    attempts = []

    async def confirm(identity):
        attempts.append(identity)
        if identity in blocked:
            if failure:
                raise failure('Unconfirmed terminal proof')
            return False
        return True

    guard._confirm = confirm

    async def poll():
        for _ in range(3):
            before = len(attempts)
            await guard.reconcile_terminal()
            assert len(attempts) - before <= 4

    asyncio.run(poll())
    assert ready <= set(attempts)
    assert set(guard.terminal_pending) == set(guard.orders) == blocked


def test_cancellation_retains_pending_order_and_next_poll_starts_elsewhere():
    guard = guard_with_pending(5)
    original = list(guard.terminal_pending)
    interrupted = set()

    async def cancel_proof(identity):
        interrupted.add(identity)
        raise asyncio.CancelledError

    guard._confirm = cancel_proof
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(guard.reconcile_terminal())
    assert set(guard.terminal_pending) == set(guard.orders)
    assert len(guard.terminal_pending) == 5
    attempted = []

    async def confirm(identity):
        attempted.append(identity)
        return False

    guard._confirm = confirm
    asyncio.run(guard.reconcile_terminal())
    waiting = [identity for identity in original if identity not in interrupted]
    assert 1 <= len(interrupted) <= 3
    assert attempted[:len(waiting)] == waiting  # Untouched proof work still leads the queue.


def test_unsent_removal_and_new_arrival_during_proof_do_not_resurrect_queue_entries():
    guard = guard_with_pending(5)
    original = list(guard.terminal_pending)
    removed, first = original[1], original[0]
    attempts = []

    async def confirm(identity):
        attempts.append(identity)
        if identity == first:
            guard.release_unsent(removed)
            guard.orders['new'] = (None, SimpleNamespace(is_done=True, current_state=OrderState.CANCELED))
            guard.mark_terminal_pending('new')
        return False

    guard._confirm = confirm
    asyncio.run(guard.reconcile_terminal())
    assert removed not in guard.orders and removed not in guard.terminal_pending
    assert removed not in attempts
    assert 'new' not in attempts  # This poll's four-candidate snapshot is bounded.
    asyncio.run(guard.reconcile_terminal())
    assert 'new' in attempts
    assert set(guard.terminal_pending) == set(guard.orders)


def test_repeated_terminal_observation_preserves_retry_order_without_duplicates():
    guard = guard_with_pending(6)
    original = list(guard.terminal_pending)
    guard._confirm = AsyncMock(return_value=False)
    asyncio.run(guard.reconcile_terminal())
    assert list(guard.terminal_pending) == original[4:] + original[:4]
    for identity in original:
        guard.mark_terminal_pending(identity)
    assert list(guard.terminal_pending) == original[4:] + original[:4]
    assert len(guard.terminal_pending) == len(guard.orders) == 6


def test_all_orders_checks_entire_batch_but_still_rejects_incomplete_recovery():
    guard = guard_with_pending(9)
    blocked = next(iter(guard.terminal_pending))
    attempted = []

    async def confirm(identity):
        attempted.append(identity)
        return identity != blocked

    guard._confirm = confirm
    with pytest.raises(SubmissionBlocked, match='terminal fill reconciliation is incomplete'):
        asyncio.run(guard.reconcile_terminal(all_orders=True))
    assert len(attempted) == 9 and len(set(attempted)) == 9
    assert set(guard.orders) == set(guard.terminal_pending) == {blocked}
    guard._confirm = AsyncMock(return_value=True)
    asyncio.run(guard.reconcile_terminal(all_orders=True))
    assert not guard.orders and not guard.terminal_pending


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['cancel', 'owner_changed', 'failure'])
async def test_live_batch_never_forgets_unverified_or_late_orders(case):
    guard = guard_with_pending(1)
    started, joined, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    attempts = []

    async def confirm(identity):
        attempts.append(identity)
        (started if identity == 'order-0' else joined).set()
        await release.wait()
        return identity != 'late'

    guard._confirm = confirm
    live = True
    task = asyncio.create_task(guard.reconcile_terminal(can_join=lambda: live))
    try:
        await asyncio.wait_for(started.wait(), 2)
        live = case != 'owner_changed'
        guard.orders['late'] = (None, SimpleNamespace(is_done=True, current_state=OrderState.CANCELED))
        guard.mark_terminal_pending('late')
        if live:
            await asyncio.wait_for(joined.wait(), 2)
        if case == 'cancel':
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert set(guard.terminal_pending) == set(guard.orders) == {'order-0', 'late'}
        else:
            release.set()
            assert not await task
            assert set(guard.terminal_pending) == set(guard.orders) == {'late'}
            assert bool(guard.terminal_failures) is live
        assert attempts == (['order-0', 'late'] if live else ['order-0'])
        assert guard._terminal_arrival is None
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_staggered_cancels_use_idle_workers_within_one_ladder_budget():
    guard = guard_with_pending(1)
    release, seen = asyncio.Event(), asyncio.Queue()

    async def confirm(identity):
        seen.put_nowait(identity)
        if identity == 'order-0':
            await release.wait()
        return True

    guard._confirm = confirm
    # Two idle slots in the original batch, then seven additional identities.
    task = asyncio.create_task(guard.reconcile_terminal(can_join=lambda: True, followup_limit=7))
    try:
        assert await asyncio.wait_for(seen.get(), 1) == 'order-0'
        for index in range(1, 11):
            identity = f'order-{index}'
            guard.orders[identity] = (None, SimpleNamespace(is_done=True, current_state=OrderState.CANCELED))
            guard.mark_terminal_pending(identity)
            if index < 10:
                assert await asyncio.wait_for(seen.get(), 1) == identity
        assert 'order-0' in guard.terminal_pending
        release.set()
        assert not await task
        assert seen.empty()
        assert set(guard.terminal_pending) == set(guard.orders) == {'order-10'}
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
