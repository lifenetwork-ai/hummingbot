"""Replays of Spot wallet read deadlines and conflicting private frames, without wall-clock sleeps."""
import asyncio
import json
from test.hummingbot.connector.test_okx_account_observations import private_account_update, read_wallet
from test.hummingbot.strategy_v2.controllers.test_spot_wallet_retention import (
    acknowledge_ladder,
    committed_buy_guard,
    ladder,
    set_base_lot,
    use_wallet_clock,
)

import pytest

from hummingbot.connector.exchange.okx.okx_constants import OKX_BALANCE_PATH
from hummingbot.connector.okx_account_observations import balance_trusted
from hummingbot.connector.okx_account_poll import OKXAccountPolling
from hummingbot.core import order_submission_guard
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.logger.service_logging import ServiceFormatter
from hummingbot.strategy_v2.models.executor_actions import StopExecutorAction


async def timed_wallet(monkeypatch, durations):
    state = await ladder(monkeypatch, buys=3, skew=True)
    wallet = state.wallet
    wallet._time_synchronizer.add_time_offset_ms_sample(100)
    wallet.in_flight_orders.update(state.connector.in_flight_orders)
    clock = [wallet.balance_snapshot.read_started_ns + 1_000_000]
    use_wallet_clock(monkeypatch, lambda: clock[0])
    state.rows[1].update(availBal='9998', availEq='9999', frozenBal='.5')

    async def read(delay_ms, stamp):
        async def response(**kwargs):
            clock[0] += delay_ms * 1_000_000
            return dict(code='0', data=[dict(uTime=str(state.stamp + stamp), details=state.rows)])
        wallet._api_get = response
        await wallet._update_balances()
        state.sync()

    for i, duration in enumerate(durations):
        await read(duration, 110 + i)
    return state, clock, read


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('case', ['lag', 'lag_twice', 'stale', 'no_history', 'busy', 'shared', 'unbound',
                                  'last_slot', 'cooldown', 'read_at_fill'])
async def test_first_fill_followup_fits_the_original_wallet_window(monkeypatch, side, case):
    from hummingbot.core.entry_fill_guard import EntryFillEvidence

    state, clock, read = await timed_wallet(monkeypatch, [110] * 5)
    wallet = state.wallet
    owner = committed_buy_guard(state, monkeypatch).owner
    owner.connectors = {'okx': wallet}
    wallet.account_uid = None if case == 'unbound' else 'account'
    if case == 'shared':
        owner.connectors['okx_perpetual'] = object()
    notifier = wallet._poll_notifier
    received = clock[0]
    fill = EntryFillEvidence((state.stamp + 150) / 1000, received, 1)

    def wait():
        return fill.wait(wallet, 'okx', 'BTC-USDT', side, 1000, 10, owner.connectors)

    assert wait() and notifier.refresh.is_set()
    notifier.clear()
    if case != 'read_at_fill':
        clock[0] += 10_000_000
    # The signed envelope advanced. Neither currency row covers the fill.
    await notifier.read(lambda: read(100, 210))
    if case == 'no_history':
        wallet.wallet_evidence.p90_ns = 0
    elif case == 'cooldown':
        wallet.wallet_evidence.retry_after_ns = clock[0] + 1_000_000_000
    elif case == 'stale':
        clock[0] += 500_000_000
    elif case == 'last_slot':
        limit, _ = wallet.throttler.get_related_limits(OKX_BALANCE_PATH)
        for _ in range(int(limit.limit) - 1):
            async with wallet.throttler.execute_task(OKX_BALANCE_PATH):
                pass
    elif case == 'busy':
        notifier.request_refresh(active=False)
    loop = asyncio.get_running_loop()
    timers = []

    def schedule(delay, callback, *args):
        handle = asyncio.Handle(callback, args, loop)
        timers.append((delay, callback, args, handle))
        return handle

    with monkeypatch.context() as patch:
        patch.setattr(loop, 'call_later', schedule)
        for _ in range(10):
            assert wait()
    (delay, callback, args, timer), = timers
    assert not timer.cancelled()
    if case not in ('lag', 'lag_twice'):
        assert delay == .25
        return
    assert .05 <= delay <= .08
    assert not notifier.refresh.is_set()
    clock[0] += round(delay * 1e9)
    callback(*args)
    assert notifier.refresh.is_set()
    notifier.clear()
    if case == 'lag_twice':
        await notifier.read(lambda: read(60, 240))
        timers.clear()
        with monkeypatch.context() as patch:
            patch.setattr(loop, 'call_later', schedule)
            assert wait()
        (next_delay, _, _, _), = timers
        assert next_delay == .25
        return
    for row in state.rows:
        row['uTime'] = str(state.stamp + 250)
    await notifier.read(lambda: read(110, 310))
    assert wait() is None
    assert clock[0] - received < 300_000_000
    assert not wallet._pending_fill_checks and wallet._fill_retry is None


@pytest.mark.asyncio
@pytest.mark.parametrize('latencies,due', [([100] * 5, 575), ([300] * 5, 500), ([850] + [80] * 15, 595)])
async def test_prefetch_reserves_observed_latency_with_bounded_headroom(monkeypatch, latencies, due):
    state, clock, _ = await timed_wallet(monkeypatch, latencies)
    wallet = state.wallet
    start = wallet.balance_snapshot.read_started_ns
    clock[0] = start + (due - 1) * 1_000_000
    assert wallet.prefetch_quote_wallet('BTC-USDT') == pytest.approx(.001)
    clock[0] += 1_000_000
    wallet.prefetch_quote_wallet('BTC-USDT')
    assert wallet._poll_notifier.wallet_refresh


@pytest.mark.asyncio
async def test_early_prefetch_leaves_last_slot_for_urgent_confirmation(monkeypatch):
    state, clock, _ = await timed_wallet(monkeypatch, [100] * 4)
    wallet = state.wallet
    limit, _ = wallet.throttler.get_related_limits(OKX_BALANCE_PATH)
    for _ in range(int(limit.limit) - 1):
        async with wallet.throttler.execute_task(OKX_BALANCE_PATH):
            pass
    start = wallet.balance_snapshot.read_started_ns
    clock[0] = start + 575_000_000
    assert wallet.prefetch_quote_wallet('BTC-USDT') == pytest.approx(.125)
    assert not wallet._poll_notifier.wallet_refresh
    clock[0] = start + 700_000_000
    wallet.prefetch_quote_wallet('BTC-USDT')
    assert wallet._poll_notifier.wallet_refresh


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['stalled', 'stale', 'fast', 'ordinary', 'cooldown', 'late', 'new_frame',
                                  'fill', 'scope', 'last_slot', 'shared', 'changed_book'])
async def test_stalled_prefetch_leaves_room_for_the_next_private_frame(monkeypatch, case):
    # Demo 03:17:10.179. Renewal started at +578 ms, the next disputed
    # frame arrived at +899 ms, and the original proof expired at +1000 ms.
    state, clock, _ = await timed_wallet(monkeypatch, [100] * 5)
    wallet = state.wallet
    owner = committed_buy_guard(state, monkeypatch).owner
    owner.connectors = {'okx': wallet}
    wallet.account_uid = 'account'
    poll = wallet._poll_notifier
    wallet._active_poll_notifier = poll
    evidence = wallet.wallet_evidence
    before = evidence.snapshot
    start = before.read_started_ns
    clock[0] = start + (890 if case == 'late' else 578) * 1_000_000
    if case != 'ordinary':
        wallet.prefetch_quote_wallet('BTC-USDT')
        assert poll.wallet_refresh
    if case == 'cooldown':
        evidence.retry_after_ns = clock[0] + 1_000_000_000
    timers, calls = [], []
    loop = asyncio.get_running_loop()
    schedule = loop.call_later

    def capture(delay, callback, *args, **kwargs):
        handle = schedule(60, callback, *args, **kwargs)
        timers.append((delay, callback, handle))
        return handle

    async def request(**kwargs):
        assert evidence.lock.locked() and not any(calls)
        assert evidence.snapshot is before
        calls.append(True)
        try:
            if len(calls) == 1 and case != 'fast':
                if timers:
                    delay, interrupt, _ = timers[0]
                    assert delay >= .100
                    clock[0] += round(delay * 1e9)
                    if case == 'new_frame':
                        row = dict(state.rows[1], availBal='9997', availEq='9998', frozenBal='1')
                        await private_account_update(wallet, dict(uTime=str(state.stamp + 220), details=[row]))
                    elif case == 'fill':
                        wallet.request_fill_confirmation(clock[0])
                    elif case == 'scope':
                        owner.mm_wallet_scope = ('next', 2)
                    elif case == 'shared':
                        owner.connectors['okx_perpetual'] = object()
                    elif case == 'changed_book':
                        wallet.in_flight_orders.clear()
                    elif case == 'last_slot':
                        limit, _ = wallet.throttler.get_related_limits(OKX_BALANCE_PATH)
                        for _ in range(int(limit.limit) - 1):
                            async with wallet.throttler.execute_task(OKX_BALANCE_PATH):
                                pass
                    interrupt()
                    await asyncio.sleep(0)
                clock[0] = start + 1_030_000_000
            else:
                clock[0] += 100_000_000
            stamp = 101 if case == 'stale' else 200
            return dict(code='0', data=[dict(uTime=str(state.stamp + stamp), details=state.rows)])
        finally:
            calls[-1] = False

    wallet._api_get = request
    with monkeypatch.context() as patch:
        patch.setattr(loop, 'call_later', capture)
        await poll._confirmation(wallet._update_balances, wallet._balance_read_lock)
    assert len(calls) == (2 if case in ('stalled', 'stale') else 1)
    assert not any(calls) and not evidence.lock.locked() and all(h.cancelled() for _, _, h in timers)
    assert evidence.metrics.prefetch_retries == int(case in ('stalled', 'stale'))
    assert evidence.metrics.prefetch_retry_confirmed == int(case == 'stalled')
    assert evidence.metrics.slow_retries == 0
    if case == 'stalled':
        assert clock[0] < start + 899_000_000
        assert evidence.snapshot.read_started_ns == start + 578_000_000
        assert evidence.p90_ns == 100_000_000
        clock[0] = start + 899_000_000
        row = dict(state.rows[1], availBal='9997', availEq='9998', frozenBal='1')
        await private_account_update(wallet, dict(uTime=str(state.stamp + 320), details=[row]))
        fault = wallet.balance_faults['USDT']
        assert not balance_trusted(wallet, 'USDT')
        assert fault.retention_read_ns == start + 578_000_000
        assert fault.retention_deadline_ns == clock[0] + 300_000_000
    if case == 'stale':
        assert evidence.snapshot is before
    if case == 'new_frame':
        assert wallet.balance_faults and poll.refresh.is_set()
    if case == 'fill':
        assert wallet._fill_confirmation_pending


@pytest.mark.asyncio
@pytest.mark.parametrize('result', ['fresh', 'regressed', 'cancelled', 'error'])
async def test_signed_read_lifecycle_clears_inflight_without_renewing_stale_proof(monkeypatch, result):
    state, clock, _ = await timed_wallet(monkeypatch, [100] * 4)
    wallet = state.wallet
    original = wallet.balance_snapshot
    clock[0] += 50_000_000
    started = clock[0]

    async def response(**kwargs):
        assert wallet.wallet_evidence.in_flight_ns == started
        assert wallet.balance_snapshot is original
        clock[0] += 120_000_000
        if result == 'cancelled':
            raise asyncio.CancelledError
        if result == 'error':
            raise IOError('read failed')
        return dict(code='0', data=[dict(uTime=str(state.stamp + (200 if result == 'fresh' else 102)), details=state.rows)])

    wallet._api_get = response
    if result in ('cancelled', 'error'):
        with pytest.raises(asyncio.CancelledError if result == 'cancelled' else IOError):
            await wallet._update_balances()
    else:
        await wallet._update_balances()
    assert wallet.wallet_evidence.in_flight_ns is None
    assert not wallet._balance_read_lock.locked()
    assert (wallet.balance_snapshot is original) == (result != 'fresh')
    assert wallet.wallet_evidence.p90_ns == (120_000_000 if result == 'fresh' else 100_000_000)
    assert wallet.wallet_evidence.snapshot is wallet.balance_snapshot
    assert wallet.wallet_evidence.faults is wallet.balance_faults


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['renewed', 'stale', 'reordered', 'fill'])
async def test_demo_recheck_during_renewal_keeps_original_deadlines(monkeypatch, case, caplog):
    # 22:22:36.414 / .499 / .589 / .709. Replay observed offsets with synthetic amounts.
    state, clock, read = await timed_wallet(monkeypatch, [100] * 5)
    wallet = state.wallet
    original = wallet.balance_snapshot.read_started_ns
    guard = committed_buy_guard(state, monkeypatch)
    clock[0] = original + 575_000_000
    wallet.prefetch_quote_wallet('BTC-USDT')
    if wallet._poll_notifier.wallet_refresh:
        await read(100, 102 if case == 'stale' else 180)
    clock[0] = original + 707_000_000
    wallet._poll_notifier.set()
    signed = state.rows[1]
    mark = dict(signed, eq='10001', availEq='10000', frozenBal='.7')

    async def frame(at, offset, row):
        clock[0] = original + at * 1_000_000
        await private_account_update(wallet, dict(uTime=str(state.stamp + offset), details=[row]))
        state.sync()

    async def delayed(**kwargs):
        await frame(792, 210, mark)
        record = next(r for r in caplog.records if getattr(r, 'event', '') == 'okx_wallet_recheck')
        fields = json.loads(ServiceFormatter('json', {}).format(record))
        assert fields['wallet_read_in_flight']
        assert fields['wallet_read_p90_ms'] == 100
        assert fields['wallet_prefetch_after_ms'] == 575
        assert fields['wallet_read_age_ms'] == (792 if case == 'stale' else 217)
        await frame(882, 205 if case == 'reordered' else 300, signed)
        if case == 'fill':
            wallet.request_fill_confirmation(clock[0])
        clock[0] = original + 1_002_000_000
        assert not balance_trusted(wallet, 'USDT')
        actions = await state.run()
        assert not state.controller.create_actions_proposal()
        if case in ('renewed', 'fill'):
            assert not actions
            assert state.controller._quote_retention_deadline_ns == original + 1_092_000_000
        else:
            assert len(actions) == 10
        assert len(guard.projection.reservations) == 3
        return dict(code='0', data=[dict(uTime=str(state.stamp + 310), details=state.rows)])

    wallet._api_get = delayed
    await wallet._update_balances()
    # The in-flight read started before both private frames. Only a subsequent
    # signed read can settle this sequence.
    assert not balance_trusted(wallet, 'USDT')
    if case == 'fill':
        assert wallet._fill_confirmation_pending
    clock[0] += 1_000_000
    await read_wallet(wallet, state.stamp + 400, *state.rows)
    assert balance_trusted(wallet, 'USDT')


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['capped', 'below', 'changed_cash', 'reverted', 'short_base', 'pending', 'fill',
                                  'late_fill', 'reading_fill', 'shared', 'already_expired', 'replay'])
async def test_cash_capped_valuation_can_only_protect_funded_resting_sells(monkeypatch, case, caplog):
    state, clock, _ = await timed_wallet(monkeypatch, [100] * 4)
    wallet = state.wallet
    if case == 'short_base':
        state.rows[0].update(availBal='.5', availEq='.5', frozenBal='999.5')
        await read_wallet(wallet, state.stamp + 130, *state.rows)
    if case == 'pending':
        state.levels[-1].order.current_state = OrderState.PENDING_CREATE
    if case == 'fill':
        wallet.request_fill_confirmation(clock[0])
    if case == 'reading_fill':
        wallet._reading_fill_checks = frozenset({(clock[0], 'BTC-USDT')})
    guard = committed_buy_guard(state, monkeypatch)
    start = wallet.balance_snapshot.read_started_ns
    clock[0] = start + (1_000_000_000 if case == 'already_expired' else 950_000_000)
    row = dict(state.rows[1], eq='10001', availEq='9997' if case == 'below' else '10000', frozenBal='.7')
    if case == 'changed_cash':
        row['availBal'] = '9997'
    # The fixture has separate adapter and controller views of the same account.
    owner = order_submission_guard._guard
    owner.connectors = {'okx': wallet}
    if case == 'reverted':
        await private_account_update(wallet, dict(uTime=str(state.stamp + 180), details=[dict(row, availBal='9997')]))
    await private_account_update(wallet, dict(uTime=str(state.stamp + 200), details=[row]))
    if case in ('capped', 'below', 'changed_cash', 'reading_fill', 'fill'):
        record = next(r for r in caplog.records if getattr(r, 'event', '') == 'okx_wallet_recheck')
        assert json.loads(ServiceFormatter('json', {}).format(record))['wallet_cash_capped'] is (case == 'capped')
    if case == 'replay':
        await private_account_update(wallet, dict(uTime=str(state.stamp + 200), details=[row]))
    if case == 'late_fill':
        wallet.request_fill_confirmation(clock[0])
    owner.connectors = {'okx': state.connector}
    if case == 'shared':
        owner.connectors['okx_perpetual'] = object()
    state.connector._fill_confirmation_pending = wallet._fill_confirmation_pending
    state.connector._reading_fill_checks = wallet._reading_fill_checks
    state.connector._pending_fill_checks = wallet._pending_fill_checks
    state.sync()
    clock[0] = start + 1_001_000_000
    actions = await state.run()
    assert not balance_trusted(wallet, 'USDT')
    assert not state.controller.create_actions_proposal()
    assert len(guard.projection.reservations) == 3
    expected = state.levels[:3] if case in ('capped', 'replay') else state.levels
    assert {a.executor_id for a in actions} == {e.executor.config.id for e in expected}
    if case in ('capped', 'replay'):
        assert state.controller._quote_retention_deadline_ns == start + 1_250_000_000
        clock[0] = start + 1_250_000_000
        assert len(await state.run()) == 7


@pytest.mark.asyncio
@pytest.mark.parametrize('overlap', [False, True])
async def test_wallet_timeout_partitions_reader_rest_and_followup_wait(monkeypatch, overlap):
    state, clock, read = await timed_wallet(monkeypatch, [100] * 4)
    wallet = state.wallet
    original = clock[0]

    async def dispute():
        await state.dispute(frame_offset=210)

    async def response(**kwargs):
        if overlap:
            clock[0] += 30_000_000
            await dispute()
        clock[0] += 100_000_000
        # A regressed signed reply does not settle the private update.
        return dict(code='0', data=[dict(uTime=str(state.stamp + 101), details=state.rows)])

    if not overlap:
        await dispute()
        clock[0] += 30_000_000
    wallet._api_get = response
    await wallet._update_balances()
    clock[0] += 50_000_000
    await read(80, 102)
    clock[0] = original + (335 if overlap else 305) * 1_000_000
    timing = wallet.wallet_evidence.wait_fields(clock[0])
    assert timing['wallet_reader_wait_ms'] == (0 if overlap else 30)
    assert timing['wallet_rest_ms'] == 180
    assert timing['wallet_followup_wait_ms'] == (125 if overlap else 95)
    assert timing['wallet_episode_reads'] == 2
    assert timing['wallet_episode_ms'] == 305
    assert not balance_trusted(wallet, 'BTC')
    await read(100, 400)
    assert wallet.wallet_evidence.wait_fields(clock[0]) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['covered', 'new_fill', 'stale', 'newer_dispute', 'failed'])
async def test_periodic_sweep_joins_only_qualifying_inflight_dispute(monkeypatch, change):
    from unittest.mock import AsyncMock

    from hummingbot.connector.okx_account_observations import pending_wallet_rechecks

    state = await ladder(monkeypatch, skew=True)
    market = state.wallet
    market.account_uid = 'fixture'
    await state.dispute(frame_offset=100)
    waiting = [pending_wallet_rechecks(market, 'BTC-USDT') for _ in range(10)]
    assert all(events and events == waiting[0] for events in waiting)
    entered, release, queued = asyncio.Event(), asyncio.Event(), asyncio.Event()
    reads = []
    acquire = market._balance_read_lock.acquire

    async def lock():
        if market._balance_read_lock.locked():
            queued.set()
        return await acquire()

    async def response(**kwargs):
        reads.append(True)
        stamp = state.stamp + 400
        if len(reads) == 1:
            entered.set()
            await release.wait()
            if change == 'failed':
                raise IOError('first read failed')
            if change == 'stale':
                stamp = state.stamp + 10
        return dict(code='0', data=[dict(uTime=str(stamp), details=state.rows)])

    monkeypatch.setattr(market._balance_read_lock, 'acquire', lock)
    market._api_get = response
    market._update_order_status = AsyncMock()
    inflight = asyncio.create_task(market._update_all_balances())
    await asyncio.wait_for(entered.wait(), 2)
    sweep = asyncio.create_task(market._status_polling_loop_fetch_updates())
    try:
        await asyncio.wait_for(queued.wait(), 2)
        if change == 'new_fill':
            market.request_fill_confirmation(1)
        if change == 'newer_dispute':
            await state.dispute(frame_offset=200, availBal='945', availEq='945')
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(inflight, sweep), 2)
    assert len(reads) == (1 if change == 'covered' else 2)
    assert not market.balance_faults and all(event.is_set() for event in waiting[0])
    market._update_order_status.assert_awaited_once()


@pytest.mark.asyncio
async def test_defer_discretionary_refresh_only_while_signed_proof_is_pending(monkeypatch):
    state = await ladder(monkeypatch, buys=5, skew=True)
    market = state.wallet
    assert market.can_refresh_spot_quotes()
    await state.dispute(frame_offset=100)
    assert not market.can_refresh_spot_quotes()
    await read_wallet(market, state.stamp + 300, *state.rows)
    assert market.can_refresh_spot_quotes()
    market.request_fill_confirmation(1)
    assert not market.can_refresh_spot_quotes()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'echo', 'different_equity', 'new_hold', 'changed_free', 'cash_debit', 'other_currency',
    'fill', 'shared', 'stale_first', 'tied', 'different_final', 'prior_debit', 'roundtrip',
])
async def test_signed_mark_then_private_echo_reuses_only_a_fully_corroborated_retry(monkeypatch, case):
    # Demo 03:03:51.943 +138 ms. A mark races prefetch and an unchanged
    # private projection follows the first response while its retry is in flight.
    state, clock, _ = await timed_wallet(monkeypatch, [107] * 5)
    wallet = state.wallet
    owner = committed_buy_guard(state, monkeypatch).owner
    owner.connectors = {'okx': wallet}
    poll = wallet._active_poll_notifier = wallet._poll_notifier
    initial = state.rows[1]
    mark = dict(initial, eq='10001', frozenBal='.7')
    if case == 'prior_debit':
        mark.update(availBal='9997')
    prior = dict(initial, eq='10002', frozenBal='.8')
    if case == 'cash_debit':
        prior.update(availBal='9997')
    echo = dict(prior)
    if case == 'different_equity':
        echo.update(eq='10003')
    if case == 'new_hold':
        echo.update(frozenBal='.9')
    if case == 'changed_free':
        echo.update(availEq='9998')
    origin = clock[0]
    starts = []

    async def frame(offset, row):
        clock[0] = origin + offset * 1_000_000
        await private_account_update(wallet, dict(uTime=str(state.stamp + 200 + offset), details=[row]))

    async def request(**kwargs):
        starts.append(clock[0])
        if len(starts) == 1:
            await frame(3, mark)
            clock[0] = origin + 103_000_000
            at, row = (202 if case == 'stale_first' else 250), prior
        elif len(starts) == 2:
            if case == 'roundtrip':
                await frame(120, dict(prior, availBal='9997'))
            await frame(141, echo)
            if case == 'other_currency':
                await frame(145, dict(state.rows[0], availBal='999', availEq='999'))
            elif case == 'fill':
                wallet.request_fill_confirmation(clock[0])
            elif case == 'shared':
                owner.connectors['okx_perpetual'] = object()
            assert not balance_trusted(wallet, 'USDT')
            assert wallet.balance_faults['USDT'].retention_started_ns == origin + 3_000_000
            clock[0] = origin + 202_000_000
            at = 341 if case == 'tied' else 360
            row = dict(echo, eq='10004') if case == 'different_final' else echo
        else:
            assert len(starts) == 3
            assert not balance_trusted(wallet, 'USDT') or case == 'fill'
            clock[0] = origin + 315_000_000
            at, row = 480, echo
        return dict(code='0', data=[dict(uTime=str(state.stamp + at), details=[state.rows[0], row])])

    wallet._api_get = request
    try:
        await poll.read(wallet._update_balances, wallet_lock=wallet._balance_read_lock)
    finally:
        wallet._active_poll_notifier = None
    assert len(starts) == (2 if case == 'echo' else 3)
    metrics = wallet.wallet_evidence.diagnostics(clock[0])
    assert metrics['wallet_mark_echo_matches_total'] == int(case == 'echo')
    assert balance_trusted(wallet, 'USDT')
    assert wallet.balance_snapshot.read_started_ns == starts[-1]
    assert not poll.refresh.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'stalled', 'base', 'pair', 'pair_changed', 'another_market', 'p90_142', 'fast', 'no_history', 'slow_history',
    'timeout', 'cancelled', 'fresh_frame', 'expired',
    'fill', 'lost_owner', 'shared', 'last_slot', 'unbound', 'switched', 'second_fails', 'stale_retry',
    'cooldown', 'clock_resync', 'fill_during_cancel', 'owner_session', 'late_reply', 'missing_limit',
])
async def test_stalled_spot_wallet_get_has_one_serial_retry_inside_the_original_dispute(monkeypatch, case):
    # Replay 03:03:55.695. The initial GET is still outstanding after 544 ms.
    # Advance the clock and fire the scheduled callback without real sleeps.
    state, clock, _ = await timed_wallet(monkeypatch, [142 if case == 'p90_142' else 126] * 5)
    wallet = state.wallet
    owner = committed_buy_guard(state, monkeypatch).owner
    owner.connectors = {'okx': wallet}
    wallet.account_uid = None if case == 'unbound' else 'account'
    wallet._active_poll_notifier = wallet._poll_notifier
    evidence = wallet.wallet_evidence
    before = evidence.snapshot
    if case == 'cooldown':
        evidence.retry_after_ns = clock[0] + 1_000_000_000
    if case == 'missing_limit':
        monkeypatch.setattr(wallet.throttler, 'get_related_limits', lambda *args, **kwargs: (None, []))
    if case == 'no_history':
        evidence.p90_ns = 0
    if case == 'slow_history':
        evidence.p90_ns = 180_000_000
    row = dict(state.rows[1], eq='9999', availBal='9997', availEq='9998', frozenBal='1')
    base = dict(state.rows[0], availBal='990', availEq='990', frozenBal='9')
    if case == 'another_market':
        owner.spot_outflow.policy['trading_pair'] = 'ETH-USDT'
    private = {'base': [base], 'pair': [base, row], 'pair_changed': [row, base], 'another_market': [base]}.get(case, [row])
    asset = private[0]['ccy']
    signed = [base if base in private else state.rows[0], row if row in private else state.rows[1]]
    origin = clock[0]
    await private_account_update(wallet, dict(uTime=str(state.stamp + 220), details=private))
    fault = wallet.balance_faults[asset]
    assert fault.retention_deadline_ns == origin + 300_000_000
    clock[0] += 1_000_000
    started = clock[0]
    timers = []
    loop = asyncio.get_running_loop()
    schedule = loop.call_later

    def capture(delay, callback, *args, **kwargs):
        handle = schedule(60, callback, *args, **kwargs)
        timers.append((delay, callback, handle))
        return handle

    calls, inflight = [], 0

    async def request(**kwargs):
        nonlocal inflight
        assert not inflight and evidence.lock.locked()
        assert kwargs == dict(path_url=OKX_BALANCE_PATH, is_auth_required=True)
        assert not balance_trusted(wallet, asset)
        assert evidence.snapshot is before
        retry_state = evidence.wait_fields(clock[0]).get("wallet_retry_state")
        if calls:
            assert retry_state == "retrying"
        elif timers:
            assert retry_state == "scheduled"
        elif case in ("no_history", "slow_history", "cooldown"):
            assert retry_state == "timing_ineligible"
        elif case == "unbound":
            assert retry_state == "read_ineligible"
        calls.append(clock[0])
        inflight += 1
        try:
            if case == 'timeout':
                raise TimeoutError('upstream')
            if case == 'cancelled':
                raise asyncio.CancelledError
            if len(calls) == 1 and case != 'fast':
                if timers:
                    delay, callback, _ = timers[0]
                    assert .14 <= delay <= .16
                    clock[0] += int(delay * 1e9)
                    if case == 'fill':
                        wallet.request_fill_confirmation(clock[0])
                    if case == 'pair_changed':
                        await private_account_update(wallet, dict(uTime=str(state.stamp + 300), details=[
                            dict(base, availBal='989', availEq='989', frozenBal='10')]))
                    if case == 'fresh_frame':
                        await private_account_update(wallet, dict(uTime=str(state.stamp + 300), details=[dict(row, eq='10000')]))
                    if case == 'expired':
                        clock[0] = fault.retention_deadline_ns
                    if case == 'clock_resync':
                        wallet._clock_generation += 1
                    if case == 'owner_session':
                        owner.mm_wallet_scope = ('next', 2)
                    if case == 'lost_owner':
                        owner.lost = True
                    if case == 'shared':
                        owner.connectors['okx_perpetual'] = object()
                    if case == 'switched':
                        wallet.account_uid = 'other'
                    if case == 'last_slot':
                        limit, _ = wallet.throttler.get_related_limits(OKX_BALANCE_PATH)
                        for _ in range(int(limit.limit) - 1):
                            async with wallet.throttler.execute_task(OKX_BALANCE_PATH):
                                pass
                    callback()
                    if case in ("fresh_frame", "last_slot", "clock_resync", "expired", "lost_owner"):
                        assert evidence.wait_fields(clock[0])["wallet_retry_state"] == "recheck_blocked"
                    try:
                        await asyncio.sleep(0)
                    except asyncio.CancelledError:
                        if case == 'fill_during_cancel':
                            wallet.request_fill_confirmation(clock[0])
                        if case == 'late_reply':
                            return dict(code='0', data=[dict(uTime=str(state.stamp + 450), details=signed)])
                        raise
                clock[0] = origin + 545_000_000
            else:
                assert wallet.balance_faults[asset] is fault
                assert fault.retention_deadline_ns == origin + 300_000_000
                clock[0] += evidence.p90_ns
                if case == 'second_fails':
                    raise IOError('second request failed')
            stamp = 101 if case == 'stale_retry' else 450
            return dict(code='0', data=[dict(uTime=str(state.stamp + stamp), details=signed)])
        finally:
            inflight -= 1

    wallet._api_get = request
    with monkeypatch.context() as patch:
        patch.setattr(loop, 'call_later', capture)
        error = {'timeout': TimeoutError, 'cancelled': asyncio.CancelledError, 'second_fails': IOError,
                 'fill_during_cancel': TimeoutError}.get(case)
        confirmation = wallet._poll_notifier._confirmation(wallet._update_balances, wallet._balance_read_lock)
        if error:
            with pytest.raises(error):
                await confirmation
        else:
            await confirmation
    confirmed_retry = case in ('stalled', 'base', 'pair', 'p90_142')
    retried = confirmed_retry or case in ('stale_retry', 'second_fails')
    assert len(calls) == 1 + int(retried)
    assert not inflight and not evidence.lock.locked() and evidence.in_flight_ns is None
    assert all(handle.cancelled() for _, _, handle in timers)
    if error or case == 'stale_retry':
        assert not balance_trusted(wallet, asset) and not fault.signed_confirmation.is_set()
        assert evidence.snapshot is before
    elif confirmed_retry or case == 'fast':
        assert not wallet.balance_faults
        assert clock[0] < fault.retention_deadline_ns
        assert balance_trusted(wallet, asset) and fault.signed_confirmation.is_set()
        assert evidence.snapshot.read_started_ns == started
    if case in ('fill', 'fill_during_cancel'):
        assert wallet._fill_confirmation_pending
    metrics = evidence.diagnostics(clock[0])
    assert metrics['wallet_slow_retries_total'] == int(retried)
    assert metrics['wallet_slow_retry_confirmed_total'] == int(confirmed_retry)
    if retried:
        assert evidence.retry_after_ns == calls[1] + 2_000_000_000
    if confirmed_retry:
        # The next deadline needs the duration of one GET, not the sum
        # of a canceled GET and its successor.
        assert evidence.p90_ns == (142 if case == 'p90_142' else 126) * 1_000_000


async def acknowledged_book(monkeypatch, *, full_ladder=False, depth=10, pair='BTC-USDT', limit_enabled=True):
    """Expose the same tracked orders and signed wallet to the controller and the reader."""
    state = await ladder(monkeypatch, buys=depth if full_ladder else 9, depth=depth if full_ladder else 13,
                         skew=True, full_ladder=full_ladder, pair=pair)
    guard = committed_buy_guard(state, monkeypatch, limit_enabled=limit_enabled)
    set_base_lot(state, '1e-8' if pair == 'BTC-USDT' else '.001')
    wallet, connector = state.wallet, state.connector
    wallet.account_uid, wallet.trading_environment = connector.account_uid, connector.trading_environment
    for level in state.levels:
        wallet._order_tracker.start_tracking_order(level.order)
    acknowledge_ladder(state, guard)
    connector._order_tracker = wallet._order_tracker
    connector._poll_notifier = wallet._poll_notifier
    connector._fill_confirmation_pending = False
    connector._reading_fill_checks = frozenset()
    connector._mm_entry_fills = {}
    connector._last_confirmation_requested_ns = 0
    connector.wallet_evidence = wallet.wallet_evidence
    connector._order_needs_wallet_poll.side_effect = lambda *a, **kw: OKXAccountPolling._order_needs_wallet_poll(
        connector, *a, **kw)
    connector.spot_wallet_book.side_effect = lambda: OKXAccountPolling.spot_wallet_book(connector)

    return state, guard


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['covered', 'short_intermediate', 'new_fill', 'another_frame', 'expired', 'late_snapshot'])
async def test_second_usdt_frame_races_first_urgent_read(monkeypatch, case):
    """20:37:14 Demo timing. Two private changes straddle one GET, then a slow second GET."""
    state, guard = await acknowledged_book(monkeypatch, full_ladder=True)
    wallet, controller = state.wallet, state.controller
    now = wallet.balance_snapshot.read_started_ns + 10_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    base = dict(state.rows[0], availBal='998', availEq='998', frozenBal='2')
    quote = dict(state.rows[1], availBal='9900', availEq='9899', eq='9990', frozenBal='90')
    await read_wallet(wallet, state.stamp + 110, base, quote)
    start = now + 296_000_000
    first = dict(quote, availBal='9800', availEq='9799', eq='9991', frozenBal='180')
    if case == 'short_intermediate':
        first.update(availBal='90', availEq='89', frozenBal='9900')
    second = dict(quote, availBal='9850', availEq='9849', eq='9992', frozenBal='130')

    async def frame(offset, row):
        await private_account_update(wallet, dict(uTime=str(state.stamp + offset), details=[row]))

    now = start
    await frame(315, first)
    if case == 'late_snapshot':
        now += 1_000_000
        await frame(412, second)
    now = start + 2_000_000

    async def read(**kwargs):
        nonlocal now
        if case != 'late_snapshot':
            now = start + 99_000_000
            await frame(412, second)
        now = start + 106_000_000
        return dict(code='0', data=[dict(uTime=str(state.stamp + 340), details=[base, quote])])

    wallet._api_get = read
    with monkeypatch.context() as patch:
        patch.setattr(guard.owner, 'connectors', {'okx': wallet})
        await wallet._update_balances()
    state.sync()
    fault = wallet.balance_faults['USDT']
    assert wallet.balance_snapshot.spot_book is not None
    assert wallet.balance_snapshot.read_started_ns == start + 2_000_000
    assert fault.retention_started_ns == start
    assert fault.received_ns == start + (1 if case == 'late_snapshot' else 99) * 1_000_000
    before = guard.projection.status()
    ready, release = asyncio.Event(), asyncio.Event()

    async def followup(**kwargs):
        ready.set()
        await release.wait()
        return dict(code='0', data=[dict(uTime=str(state.stamp + 510), details=[base, quote])])

    now = start + 108_000_000
    wallet._api_get = followup
    task = asyncio.create_task(wallet._update_balances())
    try:
        await asyncio.wait_for(ready.wait(), 2)
        now = start + 303_000_000
        if case == 'expired':
            now = start + 408_000_000
        elif case == 'another_frame':
            await frame(460, first)
        elif case == 'new_fill':
            state.connector._last_confirmation_requested_ns = start + 50_000_000
        actions = await state.run()
        assert all(isinstance(a, StopExecutorAction) for a in actions)
        expected = {'covered': [], 'short_intermediate': state.levels[:10]}.get(case, state.levels)
        assert {a.executor_id for a in actions} == {x.executor.config.id for x in expected}, controller.processed_data
        assert guard.projection.status() == before
        assert not balance_trusted(wallet, 'USDT')
        assert not fault.signed_confirmation.is_set()
        assert not controller.create_actions_proposal()
        if case == 'covered':
            assert controller._quote_retention_deadline_ns == start + 408_000_000
    finally:
        release.set()
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'funded', 'base_short', 'quote_short', 'missing_ack', 'stale_scope', 'late_fill',
    'lagging_after_frame', 'lagging_stale', 'lagging_changed', 'lagging_expired',
    'changed_book', 'no_followup', 'late_followup', 'unrenewed', 'expired', 'read_failed',
    'base_only', 'quote_only', 'unknown_fee', 'missing_buy_hold', 'original_age', 'changed_account',
    'fill_since_snapshot', 'fee_short', 'second_tick_expiry', 'repeated_read', 'no_new_snapshot', 'no_signed_book', 'partial', 'pending_cancel', 'owner_lost',
])
async def test_resting_quotes_during_post_conflict_read(monkeypatch, case, caplog):
    """Replay the 19:51 joint dispute with synthetic balances and a slow second GET."""
    state, guard = await acknowledged_book(monkeypatch)
    wallet, connector, controller = state.wallet, state.connector, state.controller
    first = wallet.balance_snapshot.read_started_ns + 10_000_000
    now = first
    use_wallet_clock(monkeypatch, lambda: now)
    base = dict(state.rows[0], availBal='998', availEq='998', frozenBal='2')
    quote = dict(state.rows[1], availBal='9900', availEq='9899', eq='9990', frozenBal='90')
    await read_wallet(wallet, state.stamp + 110, base, quote)
    private_base = dict(base, availBal='998.000000001', availEq='998.000000001')
    private_quote = dict(quote, availBal='9800', availEq='9799', eq='9991', frozenBal='180')
    if case == 'base_short':
        private_base.update(availBal='.39', availEq='.39', frozenBal='999.61')
    if case == 'quote_short':
        private_quote.update(availBal='50', availEq='50', frozenBal='9940')
    if case == 'fee_short':
        private_quote.update(availBal='89.55', availEq='89.55', frozenBal='9900')  # Principal only.
    dispute = first + (698_000_000 if case == 'original_age' else 295_000_000)
    rows = [private_quote, private_base]
    if case == 'base_only':
        rows = [private_base]
    if case == 'quote_only':
        rows = [private_quote]

    frame = dict(uTime=str(state.stamp + 315), details=rows)
    after_frame = case.startswith('lagging_')

    async def overlapping(**kwargs):
        nonlocal now
        if not after_frame:
            now = dispute
            await private_account_update(wallet, frame)
        now += 90_000_000
        stamp = state.stamp + (109 if case in ('no_new_snapshot', 'lagging_stale') else 200)
        return dict(code='0', data=[dict(uTime=str(stamp), details=[base, quote])])

    now += 93_000_000
    if after_frame:
        now = dispute
        await private_account_update(wallet, frame)
        now += 1_000_000
    wallet._api_get = overlapping
    with monkeypatch.context() as patch:
        patch.setattr(guard.owner, 'connectors', {'okx': wallet})
        if case == 'no_signed_book':
            patch.setattr(wallet, 'spot_wallet_book', lambda: None)
        await wallet._update_balances()
    state.sync()
    assert wallet.balance_faults.keys() == {row['ccy'] for row in rows}
    if case not in ('no_new_snapshot', 'no_signed_book', 'lagging_stale'):
        assert wallet.balance_snapshot.spot_book is not None
        assert connector.spot_wallet_book() == wallet.balance_snapshot.spot_book
    confirmations = [f.signed_confirmation for f in wallet.balance_faults.values()]
    before = guard.projection.status()
    controller.executors_info = [level.executor.executor_info for level in state.levels]
    await controller.update_processed_data()
    initial = controller.spot_quote_retention()
    assert initial is not None and initial.deadline_ns == dispute + 300_000_000, controller.processed_data

    started, release = asyncio.Event(), asyncio.Event()

    async def followup(**kwargs):
        started.set()
        await release.wait()
        if case == 'read_failed':
            raise IOError('balance read failed')
        return dict(code='0', data=[dict(uTime=str(state.stamp + 450), details=[base, quote])])

    if case == 'repeated_read':
        await read_wallet(wallet, state.stamp + 190, base, quote)
        now += 20_000_000
    if case == 'late_followup':
        now = dispute + 301_000_000
    read_start = now
    wallet._api_get = followup
    task = None
    try:
        if case != 'no_followup':
            task = asyncio.create_task(wallet._update_balances())
            await asyncio.wait_for(started.wait(), 2)
        now = dispute + 302_000_000
        if case == 'missing_ack':
            del state.levels[-1].order._spot_wallet_ack
        elif case == 'stale_scope':
            guard.owner.generation += 1
        elif case == 'owner_lost':
            guard.owner.lost = True
        elif case == 'changed_account':
            connector.account_uid = 'another-account'
        elif case == 'unknown_fee':
            del state.levels[-1].order._cash_sell_reserved_base
        elif case == 'missing_buy_hold':
            guard.projection.reservations.pop(state.levels[0].order.client_order_id)
            before = guard.projection.status()
        elif case == 'partial':
            state.levels[0].order.executed_amount_base = state.levels[0].order.amount / 2
        elif case == 'pending_cancel':
            state.levels[0].order.current_state = OrderState.PENDING_CANCEL
        elif case == 'late_fill':
            connector._fill_confirmation_pending = True
        elif case == 'fill_since_snapshot':
            connector._last_confirmation_requested_ns = dispute - 1
        elif case in ('changed_book', 'lagging_changed'):
            wallet._order_tracker.stop_tracking_order(state.levels[-1].order.client_order_id)
        elif case == 'unrenewed':
            await private_account_update(wallet, dict(uTime=str(state.stamp + 320), details=[dict(private_quote, availBal='9798')]))
            state.sync()
        elif case in ('expired', 'lagging_expired'):
            now = read_start + 300_000_000
        elif case == 'read_failed':
            release.set()
            with pytest.raises(IOError):
                await task
            task = None
        caplog.set_level('INFO')
        actions = await state.run()
        expected = {
            'funded': [], 'lagging_after_frame': [], 'base_only': [], 'quote_only': [], 'missing_ack': state.levels[-1:],
            'fee_short': state.levels[:9], 'second_tick_expiry': [],
            'base_short': state.levels[9:], 'unknown_fee': state.levels[9:],
            'quote_short': state.levels[:9], 'missing_buy_hold': state.levels[:9],
        }.get(case, state.levels)
        assert all(isinstance(a, StopExecutorAction) for a in actions)
        assert {a.executor_id for a in actions} == {x.executor.config.id for x in expected}, controller.processed_data
        if case in ('funded', 'lagging_after_frame'):
            assert controller._quote_retention_deadline_ns == read_start + 300_000_000
        if not expected:
            assert not await state.run()
        if case == 'second_tick_expiry':
            now = read_start + 300_000_000
            assert len(await state.run()) == len(state.levels)
        records = [r for r in caplog.records if getattr(r, 'event', None) == 'mm_spot_resting_read']
        if len(expected) < len(state.levels):
            record, = records
            fields = json.loads(ServiceFormatter('json', {}).format(record))
            assert fields['wallet_retained_buy_peers'] == 9 - sum(x.order.trade_type.name == "BUY" for x in expected)
            assert fields['wallet_retained_sell_peers'] == 4 - sum(x.order.trade_type.name == "SELL" for x in expected)
            assert fields['wallet_episode_reads'] == 2
        else:
            assert not records
        assert not any(event.is_set() for event in confirmations)
        assert guard.projection.status() == before
        assert not controller.create_actions_proposal()
        for level in (state.levels[0], state.levels[-1]):
            assert controller.prepare_entry_order(level.executor.config) is None
    finally:
        release.set()
        if task is not None:
            await task
    if case == 'funded':
        assert all(event.is_set() for event in confirmations)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [None, "shadow", "demo"])
@pytest.mark.parametrize("during_fill_read", [False, True], ids=["stable_book", "fill_read"])
@pytest.mark.parametrize("case", ["duplicate", "rest_ws", "private_tie", "covered", "short_quote", "missing_book", "expired_book"])
@pytest.mark.parametrize('pair,limit_enabled', [('BTC-USDT', True), ('LIFE-USDT', False), ('LIFE-USDT', True)])
async def test_keep_after_fill_confirmation_read(monkeypatch, case, during_fill_read, mode, caplog, pair, limit_enabled):
    """Characterize decisions on 10 BUY + 10 SELL. No network and no real balances."""
    caplog.set_level("INFO")
    if mode is None:
        monkeypatch.delenv("MM_SPOT_FILL_RETENTION_MODE", raising=False)
    else:
        monkeypatch.setenv("MM_SPOT_FILL_RETENTION_MODE", mode)
    state, guard = await acknowledged_book(monkeypatch, full_ladder=True, pair=pair, limit_enabled=limit_enabled)
    wallet, stamp = state.wallet, state.stamp
    start = now = wallet.balance_snapshot.read_started_ns + 10_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    base = dict(state.rows[0], availBal="998", availEq="998", frozenBal="2")
    quote = dict(state.rows[1], availBal="9900", availEq="9899", eq="9990", frozenBal="90")
    with monkeypatch.context() as patch:
        patch.setattr(guard.owner, "connectors", {"okx": wallet})
        if during_fill_read:
            # A synthetic earlier fill request, not a change to any of the twenty resident orders.
            side = state.levels[-1].order.trade_type
            wallet.request_fill_confirmation(now - 1_000_000, scope=(pair, side, (stamp - 1) / 1000))
        await read_wallet(wallet, stamp + 110, base, quote)
    assert (wallet.balance_snapshot.spot_book is None) == during_fill_read

    if case != "rest_ws":
        now = start + 180_000_000
        quote = dict(quote, uTime=str(stamp + 210))
        await private_account_update(wallet, dict(uTime=str(stamp + 220), details=[quote]))
    now = start + 290_000_000
    row = dict(quote, availBal="9800", availEq="9799", eq="9991", frozenBal="180")
    if case == "duplicate":
        row = quote
    if case == "short_quote":
        row.update(availBal="0", availEq="0", frozenBal="9980")
    await private_account_update(wallet, dict(uTime=str(stamp + 315), details=[row]))
    if case == "covered":
        now += 40_000_000
        with monkeypatch.context() as patch:
            patch.setattr(guard.owner, "connectors", {"okx": wallet})
            await read_wallet(wallet, stamp + 378, base, row)
    state.sync()
    now = start + 336_000_000
    if case == "missing_book":
        wallet.wallet_evidence.resting_cash = None
        wallet.wallet_evidence.book_cause = "missing_ack"
    elif case == "expired_book":
        now += 300_000_000
    actions = await state.run()
    assert all(isinstance(action, StopExecutorAction) for action in actions)
    assert not state.controller.create_actions_proposal()
    if case in {"missing_book", "expired_book"}:
        assert len(actions) == 20
        withdrawal, = [r for r in caplog.records if getattr(r, "event", None) == "mm_spot_withdrawal"]
        data = json.loads(ServiceFormatter("json", {}).format(withdrawal))
        assert data["wallet_fault_cause"] == "signed_evidence_changed"
        if case == "missing_book":
            assert data["wallet_cover_denial"] == "missing_book" and data["wallet_book_cause"] == "missing_ack"
        else:
            assert data["wallet_cover_denial"] == "deadline_expired"
        return
    expected = 0
    if case in {"private_tie", "short_quote"}:
        if during_fill_read and mode == "shadow":
            expected = 20
            assert state.controller.processed_data.get("wallet_fault_cause") == "signed_evidence_changed"
        elif case == "short_quote":
            expected = 10
            assert {a.executor_id for a in actions} == {level.executor.config.id for level in state.levels[:10]}
    assert len(actions) == expected
    assert bool(balance_trusted(wallet, "USDT")) == (case in {"covered", "duplicate"})

    if during_fill_read and case in {"private_tie", "short_quote"}:
        assert wallet.balance_snapshot.spot_book is None
        record = next(r for r in caplog.records if getattr(r, "wallet_book_cause", None) == "fill_read")
        published = json.loads(ServiceFormatter('json', {}).format(record))
        assert published['wallet_fill_reads_total'] == published['wallet_fill_books_total'] == 1
        assert published['wallet_fill_read_result'] == 'verified'
        assert wallet.wallet_evidence.comparison.fill_peers == (10 if case == "short_quote" else 20)
        review, = [r for r in caplog.records if getattr(r, 'event', None) == 'mm_spot_fill_read_review']
        fields = json.loads(ServiceFormatter('json', {}).format(review))
        assert fields['wallet_fill_applied'] == (mode in (None, 'demo'))
        assert len(fields['wallet_keep_ids'].split(',')) == wallet.wallet_evidence.comparison.fill_peers
        assert bool(fields['wallet_fill_denials']) == (case == 'short_quote')
        assert fields['wallet_keep_deadline_ns'] == start + 590_000_000
        assert not any(level.order.client_order_id in json.dumps(fields) for level in state.levels)


@pytest.mark.asyncio
@pytest.mark.parametrize("side", [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize("case", [
    "timeout", "cancel", "missing_base", "late_fill", "equal_receipt", "same_key", "same_key_resolved",
    "changed_ack", "missing_identity", "private_during_io", "second_covered", "second_uncovered",
    "duplicate", "requeue_after_publication", "partial", "stale_currency", "foreign_pair",
])
async def test_confirmation_read_is_not_proof_of_a_settled_batch(monkeypatch, side, case):
    state, guard = await acknowledged_book(monkeypatch, full_ladder=True)
    wallet, stamp = state.wallet, state.stamp
    now = wallet.balance_snapshot.read_started_ns + 10_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    received = now if case == "equal_receipt" else now - 1
    scope = ("LINK-USDT" if case == "foreign_pair" else "BTC-USDT", side, (stamp - 1) / 1000)
    wallet.request_fill_confirmation(received, scope=scope)
    peer = TradeType.SELL if side == TradeType.BUY else TradeType.BUY
    second = ("BTC-USDT", peer, (stamp + (300 if case == "second_uncovered" else -1)) / 1000)
    if case.startswith("second_"):
        wallet.request_fill_confirmation(received - 1, scope=second)
    if case == "duplicate":
        wallet.request_fill_confirmation(received, scope=scope)
    order = state.levels[0].order

    async def read(**kwargs):
        assert wallet._reading_fill_checks and wallet.spot_wallet_book() is None
        if case == "timeout":
            raise asyncio.TimeoutError
        if case == "cancel":
            raise asyncio.CancelledError
        if case.startswith("same_key"):
            wallet.request_fill_confirmation(received, scope=scope)
            if case == "same_key_resolved":
                wallet.resolve_fill_confirmation(received, scope=scope)
        if case == "late_fill":
            wallet.request_fill_confirmation(now + 1, scope=second)
        if case == "changed_ack":
            order._spot_wallet_ack = None
        if case == "missing_identity":
            order.exchange_order_id = None
        if case == "partial":
            order.current_state = OrderState.PARTIALLY_FILLED
        base, quote = state.rows
        if case == "private_during_io":
            await private_account_update(wallet, dict(uTime=str(stamp + 10), details=[quote]))
        if case == "stale_currency":
            base = dict(base, uTime=str(stamp - 10))
        details = [quote] if case == "missing_base" else [base, quote]
        return dict(code="0", data=[dict(uTime=str(stamp + 110), details=details)])

    wallet._api_get = read
    with monkeypatch.context() as patch:
        patch.setattr(guard.owner, "connectors", {"okx": wallet})
        if case in {"timeout", "cancel"}:
            with pytest.raises(asyncio.CancelledError if case == "cancel" else asyncio.TimeoutError):
                await wallet._update_balances()
        else:
            await wallet._update_balances()
        assert not wallet._reading_fill_checks
        if case == "requeue_after_publication":
            wallet.request_fill_confirmation(received, scope=scope)
            wallet.resolve_fill_confirmation(received, scope=scope)
        cash = wallet.wallet_evidence.resting_cash
        assert bool(cash and cash.fill_read) == (case in {"second_covered", "duplicate"})
        assert bool(wallet._pending_fill_checks) == (case in {"same_key", "late_fill"})
        results = {
            'private_during_io': 'private_update', 'changed_ack': 'missing_ack', 'partial': 'partial_fill',
            'same_key_resolved': 'requeued_fill', 'late_fill': 'queued_fill', 'equal_receipt': 'read_too_early',
            'foreign_pair': 'uncovered_batch', 'second_uncovered': 'uncovered_batch', 'second_covered': 'verified',
            'duplicate': 'verified', 'requeue_after_publication': 'verified',
        }
        if case in results:
            fields = wallet.wallet_evidence.diagnostics(now)
            assert fields['wallet_fill_reads_total'] == 1
            assert fields['wallet_fill_read_result'] == results[case]
            assert fields['wallet_fill_books_total'] == int(results[case] == 'verified')
        wallet._cancel_fill_retry()


@pytest.mark.asyncio
@pytest.mark.parametrize('depth', range(1, 11))
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('case', [
    'just_before', 'deadline', 'just_after', 'ack_lost', 'new_generation', 'stop', 'shared', 'principal',
    'debit', 'pending_handoff', 'later_fill', 'new_terms', 'off', 'live', 'sink_error',
])
async def test_fill_read_rechecks_the_exact_peers_and_original_deadline(monkeypatch, depth, side, case):
    from test.hummingbot.strategy_v2.controllers.test_inventory_cap_lifecycle import fill

    monkeypatch.setenv('MM_SPOT_FILL_RETENTION_MODE', 'off' if case == 'off' else 'demo')
    state, guard = await acknowledged_book(monkeypatch, full_ladder=True, depth=depth)
    wallet, connector, stamp = state.wallet, state.connector, state.stamp
    if case == 'live':
        wallet.trading_environment = connector.trading_environment = 'live'
    now = wallet.balance_snapshot.read_started_ns + 10_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    base = dict(state.rows[0], availBal='998', availEq='998', frozenBal='2')
    quote = dict(state.rows[1], availBal='9900', availEq='9899', eq='9990', frozenBal='90')
    with monkeypatch.context() as patch:
        patch.setattr(guard.owner, 'connectors', {'okx': wallet})
        wallet.request_fill_confirmation(now - 1, scope=('BTC-USDT', side, (stamp - 1) / 1000))
        await read_wallet(wallet, stamp + 110, base, quote)
    assert wallet.balance_snapshot.spot_book is None
    first = dict(quote, uTime=str(stamp + 210))
    if case == 'debit':
        first.update(availBal='0', availEq='0', frozenBal='9980')
    if case == 'principal':
        first.update(cashBal='9999')
    now += 180_000_000
    await private_account_update(wallet, dict(uTime=str(stamp + 220), details=[first]))
    now += 110_000_000
    second = dict(quote, uTime=str(stamp + 210), availBal='9800', availEq='9799', eq='9991', frozenBal='180')
    await private_account_update(wallet, dict(uTime=str(stamp + 315), details=[second]))
    state.sync()
    order = state.levels[0 if side == TradeType.BUY else -1].order
    if case == 'new_generation':
        guard.owner.generation += 1
    if case == 'stop':
        guard.owner.allow_new_orders = False
    if case == 'shared':
        guard.owner.connectors['okx_perpetual'] = object()
    if case == 'ack_lost':
        order._spot_wallet_ack = None
    if case == 'pending_handoff':
        connector._mm_entry_fills = {order.client_order_id: object()}
    if case == 'later_fill':
        assert fill(order, 'new', str(order.amount / 2))
    if case == 'new_terms':
        order.price += 1
    if case == 'sink_error':
        def broken_sink(*args, **kwargs):
            raise OSError('offline sink unavailable')
        monkeypatch.setattr(state.controller.logger(), 'info', broken_sink)
    deadline = now + 300_000_000
    now = deadline + {'just_before': -1, 'deadline': 0, 'just_after': 1}.get(case, -10_000_000)
    state.controller.executors_info = [level.executor.executor_info for level in state.levels]
    before = guard.projection.status(), set(guard.terminal_pending)
    plan = state.controller.spot_quote_retention()
    kept = plan.keep if plan else set()
    expected = {level.executor.config.id for level in state.levels if case in ('just_before', 'sink_error')
                or case == 'debit' and level.order.trade_type == TradeType.SELL}
    assert kept == expected
    if kept:
        assert plan.deadline_ns == deadline and plan.resting_basis == 'fill_read'
    assert before == (guard.projection.status(), set(guard.terminal_pending))


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('case', ['partial', 'terminal_tracked', 'stale_base', 'settled'])
async def test_fee_bearing_fill_must_leave_the_book_and_both_rows_must_confirm(monkeypatch, side, case):
    from test.hummingbot.strategy_v2.controllers.test_inventory_cap_lifecycle import fill

    from hummingbot.core.entry_fill_guard import EntryFillEvidence, entry_fill_recheck, retain_entry_fill

    state, guard = await acknowledged_book(monkeypatch, full_ladder=True, depth=2)
    wallet = state.wallet
    order = state.levels[0 if side == TradeType.BUY else -1].order
    pair = order.trading_pair
    now = wallet.balance_snapshot.read_started_ns + 10_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    partial = case == 'partial'
    amount = str(order.amount / 2 if partial else order.amount)
    assert fill(order, '901', amount) and not fill(order, '901', amount)
    order.current_state = OrderState.PARTIALLY_FILLED if partial else OrderState.FILLED
    evidence = EntryFillEvidence.from_orders([order])
    monkeypatch.setattr("time.time", lambda: 1002.)
    retain_entry_fill(wallet, pair, side, evidence)
    released = entry_fill_recheck(wallet, 'okx', pair, side)
    with monkeypatch.context() as patch:
        patch.setattr(guard.owner, 'connectors', {'okx': wallet})

        def wait():
            return evidence.wait(wallet, 'okx', pair, side, 1002, 10, guard.owner.connectors)
        assert wait() and not released.is_set()
        if case in ('settled', 'stale_base'):
            wallet._order_tracker.stop_tracking_order(order.client_order_id)
        now += 10_000_000
        base, quote = [dict(row, uTime='1001100') for row in state.rows]
        if case == 'stale_base':
            base['uTime'] = str(state.stamp)
        before = guard.projection.status()
        await read_wallet(wallet, 1001200, base, quote)
        assert not released.is_set()
        assert wallet.balance_snapshot.spot_book is None
        cash = wallet.wallet_evidence.resting_cash
        assert bool(cash and cash.fill_read) == (case == 'settled')
        if case in ('partial', 'terminal_tracked'):
            assert wallet.wallet_evidence.fill_read_result == ('partial_fill' if partial else 'tracked_fill')
        if cash and cash.fill_read:
            assert cash.fill_read.checks == {evidence.confirmation_key(pair, side)}
            assert all(term[0] != order.client_order_id for term in cash.fill_read.book.terms)
        assert bool(wait()) == (case == 'stale_base')
        assert released.is_set() == (case != 'stale_base')
        assert guard.projection.status() == before
        wallet._cancel_fill_retry()


@pytest.mark.asyncio
async def test_fill_read_outcomes_survive_normal_refresh_without_extending_keep_proof(monkeypatch):
    state, guard = await acknowledged_book(monkeypatch, full_ladder=True)
    wallet, stamp = state.wallet, state.stamp
    monkeypatch.setattr(guard.owner, 'connectors', {'okx': wallet})
    evidence = wallet.wallet_evidence
    received = wallet.balance_snapshot.read_started_ns + 1
    scope = ('BTC-USDT', TradeType.SELL, (stamp - 1) / 1000)
    order = state.levels[0].order
    order.current_state = OrderState.PENDING_CREATE
    wallet.request_fill_confirmation(received, scope=scope)
    await read_wallet(wallet, stamp + 100, *state.rows)
    assert evidence.fill_read_result == 'pending_create'
    assert (evidence.fill_reads, evidence.fill_books) == (1, 0)
    order.current_state = OrderState.OPEN
    wallet.request_fill_confirmation(received + 1, scope=scope)
    await read_wallet(wallet, stamp + 200, *state.rows)
    assert evidence.resting_cash.fill_read is not None
    await read_wallet(wallet, stamp + 300, *state.rows)
    assert evidence.resting_cash.fill_read is None
    assert evidence.fill_read_result == 'verified'
    assert (evidence.fill_reads, evidence.fill_books, evidence.comparison.fill_reviews) == (2, 1, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('case', [
    'before_get', 'during_get', 'after_get', 'shadow', 'short_quote', 'quarantine', 'changed_receipt', 'post_churn',
    'still_active', 'missing_receipt', 'missing_terminal', 'lost_cache', 'live', 'missing_ack', 'scope_change',
    'terminal_conflict', 'pending_cancel', 'partial_status', 'foreign_owner',
    'partial', 'wrong_scope', 'wrong_fence', 'other_fill', 'private_race', 'peer_change', 'churn', 'stale_base',
    'new_owner', 'late_fill', 'expired', 'expired_during_get', 'off',
])
@pytest.mark.parametrize('pair,limit_enabled', [('BTC-USDT', True), ('LIFE-USDT', False)])
async def test_signed_fill_book_spans_only_the_proved_retirement(monkeypatch, side, case, pair, limit_enabled):
    from test.hummingbot.strategy_v2.controllers.test_inventory_cap_lifecycle import fill

    from hummingbot.connector.okx_account_observations import resting_spot_cover
    from hummingbot.core.entry_fill_guard import EntryFillEvidence, retain_entry_fill
    from hummingbot.core.okx_fill_proof import order_evidence, record_spot_fill_receipt

    monkeypatch.setenv('MM_SPOT_FILL_RETENTION_MODE', 'shadow' if case == 'shadow' else 'off' if case == 'off' else 'demo')
    state, guard = await acknowledged_book(monkeypatch, full_ladder=True, depth=3, pair=pair, limit_enabled=limit_enabled)
    wallet, stamp = state.wallet, state.stamp
    tracker = wallet._order_tracker
    monkeypatch.setattr(guard.owner, 'connectors', {'okx': wallet})
    start = now = wallet.balance_snapshot.read_started_ns + 10_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    order = state.levels[0 if side == TradeType.BUY else -1].order
    peer = state.levels[1].order
    asset = pair.split('-')[0]
    if case == 'live':
        wallet.trading_environment = 'live'
    if case == 'missing_ack':
        order._spot_wallet_ack = None
    if case == 'pending_cancel':
        order.current_state = OrderState.PENDING_CANCEL
    if case == 'partial_status':
        order.current_state = OrderState.PARTIALLY_FILLED
    assert fill(order, '901', order.amount / 2 if case == 'partial' else order.amount)
    assert order.last_fill_received_ns == start
    trade = order.order_fills['901']._replace(fill_timestamp=stamp / 1000)
    order.order_fills['901'] = trade
    if case != 'missing_receipt':
        record_spot_fill_receipt(order, trade)
    if case == 'wrong_scope':
        order._local_quote_scope = (('previous', 2), *order._local_quote_scope[1:])
    evidence = EntryFillEvidence.from_orders([order])
    retain_entry_fill(wallet, pair, side, evidence)
    if case == 'other_fill':
        retain_entry_fill(wallet, pair, TradeType.SELL if side == TradeType.BUY else TradeType.BUY, evidence)
    received, scope = evidence.confirmation_key(pair, side)
    wallet.request_fill_confirmation(received - int(case == 'wrong_fence'), scope=scope)

    delayed = case in ('after_get', 'shadow', 'short_quote', 'changed_receipt', 'post_churn', 'quarantine', 'scope_change',
                       'terminal_conflict', 'foreign_owner')

    def retire():
        order.current_state = OrderState.FILLED
        order._managed_terminal_proved = case != 'missing_terminal'
        order_evidence(order).observe(dict(ordId=order.exchange_order_id, uTime=str(stamp)), OrderState.FILLED, order.amount)
        tracker.stop_tracking_order(order.client_order_id)

    if case == 'before_get':
        retire()
    base = dict(state.rows[0], uTime=str(stamp + 5), availBal='998', availEq='998', frozenBal='2')
    quote = dict(state.rows[1], uTime=str(stamp + 5), availBal='9900', availEq='9899', eq='9990', frozenBal='90')
    calls = []

    def churn():
        tracker.stop_tracking_order(peer.client_order_id)
        ack = peer._spot_wallet_ack
        tracker.start_tracking_order(peer)
        peer._spot_wallet_ack = ack

    async def read(**kwargs):
        nonlocal now
        calls.append(now)
        assert wallet.spot_wallet_book() is None
        now += 10_000_000
        if not delayed and case not in ('before_get', 'still_active'):
            retire()
        if case == 'private_race':
            await private_account_update(wallet, dict(uTime=str(stamp + 10), details=[quote]))
        if case == 'stale_base':
            base['uTime'] = str(stamp - 1)
        if case == 'churn':
            churn()
        if case == 'expired_during_get':
            now = start + 300_000_000
        return dict(code='0', data=[dict(uTime=str(stamp + 110), details=[base, quote])])

    now += 1_000_000
    wallet._api_get = read
    await wallet._update_balances()
    if case == 'expired_during_get':
        assert wallet.wallet_evidence.fill_books == 0
        assert wallet.wallet_evidence.fill_read_result == 'expired_retirement'
    if delayed:
        assert wallet.wallet_evidence.fill_handoffs == 1
        assert wallet.wallet_evidence.fill_books == 0
        retire()
    if case == 'quarantine':
        guard.owner.automatic_recovery.quarantined.add(order.client_order_id)
    if case == 'changed_receipt':
        order._spot_fill_receipts.clear()
    if case == 'post_churn':
        churn()
    if case == 'terminal_conflict':
        order.current_state = OrderState.CANCELED
    if case == 'scope_change':
        order._local_quote_scope = (*order._local_quote_scope[:3], 'other_level')
    if case == 'foreign_owner':
        wallet.account_uid = 'other'
    if case == 'lost_cache':
        tracker._cached_orders.pop(order.client_order_id)
    if case == 'peer_change':
        peer._spot_wallet_ack = None
    if case == 'new_owner':
        guard.owner.generation += 1
    if case == 'late_fill':
        wallet.request_fill_confirmation(now, scope=scope)
    if case not in ('stale_base', 'private_race'):
        assert evidence.wait(wallet, 'okx', pair, side, 1000, 10, guard.owner.connectors) is None
    now = max(now, start + 85_000_000)
    quote = dict(quote, uTime=str(stamp + 210))
    await private_account_update(wallet, dict(uTime=str(stamp + 220), details=[quote]))
    now = max(now, start + 140_000_000)
    row = dict(quote, availBal='9800', availEq='9799', eq='9991', frozenBal='180')
    if case == 'short_quote':
        row.update(availBal='0', availEq='0', frozenBal='9980')
    await private_account_update(wallet, dict(uTime=str(stamp + 315), details=[row]))
    if case == 'expired':
        now = start + 300_000_000
    snapshot = wallet.balance_snapshot
    assert snapshot.spot_book is None and len(calls) == 1
    assert resting_spot_cover(wallet, asset, snapshot) is None
    keep = resting_spot_cover(wallet, asset, snapshot, review_fill=True)
    assert bool(keep) == (case in ('before_get', 'during_get', 'after_get', 'shadow', 'short_quote')), wallet.wallet_evidence.book_cause
    if keep:
        assert len(wallet.wallet_evidence.resting_cash.fill_read.book.terms) == 5
        assert not balance_trusted(wallet, 'USDT')
        state.levels[:] = [level for level in state.levels if level.order is not order]
        state.connector.in_flight_orders.pop(order.client_order_id, None)
        state.connector._settled_cache_entry.side_effect = wallet._settled_cache_entry
        monkeypatch.setattr(guard.owner, 'connectors', {'okx': state.connector})
        state.sync()
        actions = await state.run()
        assert all(isinstance(action, StopExecutorAction) for action in actions)
        assert not state.controller.create_actions_proposal()
        unfunded = {level.executor.config.id for level in state.levels
                    if case == 'short_quote' and level.order.trade_type == TradeType.BUY}
        expected = {level.executor.config.id for level in state.levels} if case == 'shadow' else unfunded
        assert len(actions) == len(expected)
        assert {action.executor_id for action in actions} == expected
        assert wallet.wallet_evidence.comparison.fill_peers == 5 - len(unfunded)
        assert len(calls) == 1
        assert wallet.wallet_evidence.fill_reads == 1
        assert wallet.wallet_evidence.fill_handoffs == int(delayed)
        assert wallet.wallet_evidence.fill_read_result == ('pending_retirement' if delayed else 'verified')
        assert wallet.wallet_evidence.fill_books == int(not delayed)
        if case != 'before_get':
            assert keep[0] == start + 300_000_000
    wallet._cancel_fill_retry()
