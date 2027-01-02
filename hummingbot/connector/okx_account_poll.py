"""Schedule OKX fill confirmations independently of the regular account poll."""
import asyncio
import json
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from functools import partial
from time import monotonic, monotonic_ns, time

from hummingbot.connector.exchange.okx.okx_constants import OKX_BALANCE_PATH
from hummingbot.connector.okx_account_observations import (
    BASE_PREFETCH_INTERVAL_NS,
    MAX_RETENTION_READ_AGE_NS,
    WalletEvidence,
    WalletReadNeed,
)
from hummingbot.connector.okx_order_status import (
    FILL_ARCHIVE_AGE_SECONDS,
    OKX_RATE_LIMIT_CODE,
    OKXRateLimitError,
    fill_pages,
)
from hummingbot.connector.okx_position_evidence import position_contracts, swap_position_rows
from hummingbot.core.data_type.common import OrderType
from hummingbot.core.data_type.in_flight_order import OrderState

_WALLET_ORDER_STATES = {
    OrderState.PENDING_CREATE: 'pending_create',
    OrderState.PENDING_CANCEL: 'pending_cancel',
    OrderState.PARTIALLY_FILLED: 'partial_fill',
    OrderState.FILLED: 'tracked_fill',
}


def _wallet_poll_reason(connector, order, *, for_mark):
    """Use the same stability checks for order polling and signed book diagnostics."""
    from hummingbot.core.order_submission_guard import managed_order_needs_wallet_poll

    if order.current_state != OrderState.OPEN:
        return _WALLET_ORDER_STATES.get(order.current_state, 'unstable_order')
    if not order.exchange_order_id:
        return 'missing_exchange_id'
    if order.executed_amount_base != 0 or order.executed_amount_quote != 0 or order.order_fills:
        return 'tracked_execution'
    if getattr(order, '_restored_fill_receipts_pending', False):
        return 'restored_receipts'
    if connector._order_tracker.order_needs_short_status_poll(order):
        return 'short_status_poll'
    if managed_order_needs_wallet_poll(connector, order, for_mark=for_mark):
        return 'managed_order_unverified'
    return None


async def read_swap_position_rows(connector, **request_options):
    response = await connector._api_get(path_url='/api/v5/account/positions', params={'instType': 'SWAP'},
                                        is_auth_required=True, **request_options)
    if isinstance(response, dict) and str(response.get('code')) == OKX_RATE_LIMIT_CODE:
        raise OKXRateLimitError('OKX rate limited the position snapshot.')
    return swap_position_rows(response, position_mode=getattr(connector, 'position_mode', None))


@dataclass(frozen=True, slots=True)
class SwapPositionScope:
    configured: dict[str, list[dict]]
    outside_open: list[dict]
    outside_closed: list[dict]


async def read_swap_position_scope(connector, symbols) -> SwapPositionScope:
    """Keep even explicit closes so callers can order the read against private updates."""
    scope = SwapPositionScope({symbol: [] for symbol in symbols}, [], [])
    for row in await read_swap_position_rows(connector):
        instrument = row['instId']
        if instrument in symbols:
            scope.configured[instrument].append(row)
        elif position_contracts(row):
            scope.outside_open.append(row)
        else:
            scope.outside_closed.append(row)
    return scope


def swap_contract_size(instrument):
    size = Decimal(instrument['ctVal'])
    if not size.is_finite() or size <= 0:
        raise ValueError('Missing or invalid contract size in instrument metadata')
    return size


class OKXAccountPoll(asyncio.Event):
    def __init__(self):
        super().__init__()
        self.full_poll = False
        self.wallet_triggered = False
        self.last_full_started = None
        self.refresh = asyncio.Event()
        self._wallet_only_refresh = False
        self.wallet_refresh = False
        self._wallet_retry = None
        self.prefetch_logged_ns = {}
        self.cancel_ready = asyncio.Event()
        self.pending_cancels = {}

    def settle_wallet_refresh(self, *, matched):
        """A request raised after the read began still needs its own proof."""
        # consume_wallet_refresh resets wallet_refresh at the actual start
        # of I/O. A wallet-only wakeup queued before that is already covered.
        # A coalesced fill must always retain its follow-up read.
        if self._wallet_only_refresh and (not self.wallet_refresh or matched):
            self.refresh.clear()
            self.wallet_refresh = False
            self._wallet_only_refresh = False
            if not self.full_poll:
                super().clear()

    async def wait(self):
        # An independent signed read may have covered a wallet-only wakeup
        # between Event.set() and the poll task resuming.
        while not self.is_set():
            await super().wait()
        return True

    def consume_wallet_refresh(self):
        self.wallet_refresh = False
        if self._wallet_retry is not None:
            self._wallet_retry.cancel()
            self._wallet_retry = None

    def defer_wallet_refresh(self, connector, *, delay):
        """After two stale replies give the venue one turn to catch up.
        A normal signed read consumes this wakeup for the entire account.
        """
        if self._wallet_retry is not None or self.wallet_refresh or self.full_poll:
            return

        def wake():
            self._wallet_retry = None
            if connector._poll_notifier is self and connector.balance_faults:
                self.request_refresh(active=connector._active_poll_notifier is self, wallet=True)

        self._wallet_retry = asyncio.get_running_loop().call_later(delay, wake)

    def queue_cancel(self, order):
        self.pending_cancels[order.client_order_id] = order
        self.cancel_ready.set()

    def set(self, *, wallet_triggered=False):
        # A scheduled sweep always wins, in either arrival order.
        self.wallet_triggered = wallet_triggered and (not self.full_poll or self.wallet_triggered)
        self.full_poll = True
        super().set()

    def clear(self):
        self.wallet_triggered = False
        self.full_poll = False
        super().clear()

    def request_refresh(self, *, active, wallet=False):
        pending = self.refresh.is_set()
        self._wallet_only_refresh = wallet and (not pending or self._wallet_only_refresh)
        self.wallet_refresh |= wallet
        self.refresh.set()
        if not active:
            super().set()
        return not pending

    async def _queued_wallet_read(self, confirm, wallet_lock):
        # Keep the wakeup visible until a concurrent signed Spot read has
        # settled. Only settle_wallet_refresh can clear a covered wallet
        # request. New disputes, stale replies and fills still require I/O.
        async with wallet_lock:
            if not self.refresh.is_set():
                return
            self.refresh.clear()
        await confirm()

    def _confirmation(self, confirm, wallet_lock):
        if wallet_lock is not None and self._wallet_only_refresh and self.refresh.is_set():
            return self._queued_wallet_read(confirm, wallet_lock)
        self.refresh.clear()
        return confirm()

    async def read(self, confirm, *other_reads, wallet_lock=None):
        if not other_reads:
            while True:
                if self._wallet_only_refresh and self.wallet_refresh and self.refresh.is_set():
                    # Let already runnable private frames join the same account
                    # read before its start fence. Never delay a queued fill.
                    await asyncio.sleep(0)
                    if not self.refresh.is_set():
                        return  # An independent signed read settled this wakeup.
                await self._confirmation(confirm, wallet_lock)
                if not self.refresh.is_set():
                    return

        # Keep one serial confirmation reader, even if a fill arrives while a
        # slower history or order-status request is still in flight.
        children = [asyncio.create_task(read()) for read in other_reads]
        account = asyncio.gather(*children)
        confirmation = requested = None
        try:
            while True:
                # The first full sweep is mandatory, even if a wallet read
                # is already in flight. Only its wallet follow-ups can merge.
                followup_lock = wallet_lock if confirmation is not None else None
                confirmation = asyncio.create_task(self._confirmation(confirm, followup_lock))
                await asyncio.wait((account, confirmation), return_when=asyncio.FIRST_COMPLETED)
                if account.done():
                    await account
                await confirmation
                # An independent signed read can settle the wallet after
                # Event.set() wakes us. Recheck before issuing another read.
                while not account.done() and not self.refresh.is_set():
                    requested = asyncio.create_task(self.refresh.wait())
                    await asyncio.wait((account, requested), return_when=asyncio.FIRST_COMPLETED)
                    requested.cancel()
                    await asyncio.gather(requested, return_exceptions=True)
                if account.done():
                    await account
                    if not self.refresh.is_set():
                        return
        finally:
            children += [account] + [task for task in (confirmation, requested) if task is not None]
            for task in children:
                task.cancel()
            await asyncio.gather(*children, return_exceptions=True)
            if self.refresh.is_set():
                super().set()


class OKXAccountPolling:
    _order_fill_workers = 3
    _open_status_workers = 3
    _urgent_status_workers = 3
    poll_notifier_class = OKXAccountPoll

    def __init__(self, *args, **kwargs):
        # Both adapters use the same wallet protocol, with independent reads
        # and confirmations on each connector instance.
        self.account_balance_observations = {}
        self._wallet_observer = None
        self.balance_observation_times = {}
        self.wallet_evidence = WalletEvidence()
        self._account_update_ms = 0
        self._account_equity_version = (0, None)
        self.account_equity_conflict = None
        self.account_equity_gap = None
        self.frozen_quote_observation = None
        self._last_confirmation_requested_ns = 0
        self._fill_confirmation_pending = False
        super().__init__(*args, **kwargs)
        self._clock_refresh_lock = asyncio.Lock()
        self._clock_generation = 0
        self._cancel_read_slots = asyncio.Semaphore(self._urgent_status_workers)
        self._status_reads = {}
        self._shutdown_reads = defaultdict(set)
        self._fill_reads = {}

    @property
    def balance_snapshot(self):
        return self.wallet_evidence.snapshot

    @property
    def balance_faults(self):
        return self.wallet_evidence.faults

    @property
    def _wallet_frame_ms(self):
        return self.wallet_evidence.frames

    @property
    def _balance_read_lock(self):
        return self.wallet_evidence.lock

    @property
    def _wallet_read_metrics(self):
        return self.wallet_evidence.metrics

    async def _api_get(self, *args, **kwargs):
        if not kwargs.get('is_auth_required'):
            return await super()._api_get(*args, **kwargs)
        generation = self._clock_generation
        try:
            response = await super()._api_get(*args, **kwargs)
        except IOError as error:
            try:
                response = json.loads(str(error).rsplit('Error: ', 1)[-1])
            except ValueError:
                response = None
            if not isinstance(response, dict) or str(response.get('code')) != '50102':
                raise
        else:
            if not isinstance(response, dict) or str(response.get('code')) != '50102':
                return response
        # Coalesce expired reads. Only retry the authenticated GET.
        async with self._clock_refresh_lock:
            if generation == self._clock_generation:
                self._time_synchronizer.clear_time_offset_ms_samples()
                await self._update_time_synchronizer()
                self._clock_generation += 1
        return await super()._api_get(*args, **kwargs)

    async def _read_spot_wallet(self):
        """Retry one stalled signed GET, serially, without renewing any dispute or fill clock."""
        from hummingbot.core.order_submission_guard import spot_wallet_scope

        def request():
            return self._api_get(path_url=OKX_BALANCE_PATH, is_auth_required=True)

        evidence = self.wallet_evidence
        need = WalletReadNeed.capture(self, allow_prefetch=True)
        delay = need.retry_delay(self) if need is not None else None
        if delay is None or self._active_poll_notifier is not self._poll_notifier:
            evidence.retry_state = "read_ineligible" if need is None else "timing_ineligible" if delay is None else "inactive_poll"
            return await request()
        scope = spot_wallet_scope(self, disputed_assets=evidence.faults)
        notifier = self._poll_notifier
        generation = self._clock_generation
        limit, _ = self.throttler.get_related_limits(OKX_BALANCE_PATH)
        if scope is None or limit is None or not self._time_synchronizer.has_time_offset:
            evidence.retry_state = "scope_ineligible"
            return await request()

        def can_retry():
            # A changed frame or fill must get its normal queued read. Leave
            # one rate-limit slot for that path even after the retry.
            return (self._active_poll_notifier is self._poll_notifier is notifier and not notifier.refresh.is_set()
                    and self._time_synchronizer.has_time_offset and self._clock_generation == generation
                    and not self._clock_refresh_lock.locked()
                    and spot_wallet_scope(self, disputed_assets=evidence.faults) == scope
                    and evidence.snapshot is need.previous
                    and all(evidence.faults.get(asset) is fault for asset, fault in need.disputes)
                    and WalletReadNeed.capture(self, allow_prefetch=True) == need
                    and need.retry_delay(self) is not None
                    and monotonic_ns() + evidence.p90_ns < need.deadline_ns
                    and self.throttler.execute_task(OKX_BALANCE_PATH).has_capacity_for(2))

        loop = asyncio.get_running_loop()
        alarm = asyncio.timeout(None)

        def interrupt_stalled_read():
            if can_retry():
                evidence.retry_state = "interrupting"
                alarm.reschedule(loop.time())
            else:
                evidence.retry_state = "recheck_blocked"

        try:
            async with alarm:
                evidence.retry_state = "scheduled"
                timer = loop.call_later(delay, interrupt_stalled_read)
                try:
                    return await request()
                finally:
                    timer.cancel()
        except TimeoutError:
            # A transport error or external cancellation is never a retry signal.
            if not alarm.expired() or not can_retry():
                raise

        # The first GET has unwound. Keep the same lock and logical read
        # start so later account changes cannot gain earlier confirmation.
        evidence.start_retry(need, limit.time_interval)
        return await request()

    async def _read_account_swap_positions(self, **request_options):
        rows = await read_swap_position_rows(self, **request_options)
        return [(row['instId'], Decimal(str(row['pos'])), row) for row in rows]

    def recent_wallet_recheck(self, trading_pair: str) -> bool:
        """Scheduling hint for one short poll after signed dispute resolution."""
        now = monotonic_ns()
        confirmed = self._wallet_read_metrics.last_confirmed_ns
        return any(asset in confirmed and 0 <= now - confirmed[asset] < self.SHORT_POLL_INTERVAL * 1e9
                   for asset in trading_pair.split('-'))

    def prefetch_quote_wallet(self, trading_pair: str, *, create_queued=False) -> float | None:
        """Leave one recheck window before expiry. Only the serial reader can renew proof."""
        if self.name != 'okx':
            return None
        poll = self._poll_notifier
        snapshot = self.balance_snapshot
        start = snapshot.read_started_ns
        if not start or not snapshot.observed_at:
            return None
        now = monotonic_ns()
        age = now - start
        if age < 0:
            return None
        interval = self.wallet_evidence.prefetch_interval_ns
        # A poll in progress is not proof of renewal. Always arm the original
        # deadline even when another read is currently holding the reader.
        if not create_queued and not any(
                order.trading_pair == trading_pair and order.order_type == OrderType.LIMIT_MAKER
                and order.current_state == OrderState.OPEN and order.exchange_order_id
                for order in self.in_flight_orders.values()):
            return None
        if age < interval:
            return (interval - age) / 1e9

        def deferred(reason, *, retry=False):
            # Bound both the logs and the wakeups. Once expired, ordinary
            # polling and mandatory signed reads handle the stale snapshot.
            last = poll.prefetch_logged_ns.get(reason)
            if last is None or now - last >= 60_000_000_000:
                poll.prefetch_logged_ns[reason] = now
                self.logger().warning(
                    'Spot wallet prefetch deferred (%s)', reason,
                    extra=dict(event='okx_wallet_prefetch_deferred', reason_code=reason,
                               wallet_read_age_ms=age // 1_000_000))
            if retry and age < MAX_RETENTION_READ_AGE_NS:
                return min(.05, (MAX_RETENTION_READ_AGE_NS - age) / 1e9)
            return None

        if self.balance_faults or self._fill_confirmation_pending:
            # The urgent read may finish without publishing a new snapshot or
            # waking the controller. Recheck scheduling only, never queue a
            # speculative GET ahead of it or extend the original proof.
            return deferred('dispute' if self.balance_faults else 'fill_pending', retry=True)
        if not self._time_synchronizer.has_time_offset:
            return deferred('clock_unavailable')
        if self._balance_read_lock.locked():
            return deferred('in_flight', retry=True)
        if poll.is_set() or poll.refresh.is_set():
            return deferred('poll_queued', retry=True)
        if self.wallet_evidence.prefetched_read_ns == start:
            return deferred('already_requested')
        # At most one speculative request per snapshot, even after a stale
        # response. Urgent wallet/fill polls never consult this marker.
        capacity = self.throttler.execute_task(OKX_BALANCE_PATH)
        # Keep the last slot available for a fill or dispute during the extra lead time.
        if age < BASE_PREFETCH_INTERVAL_NS:
            if not capacity.has_capacity_for(2):
                return (BASE_PREFETCH_INTERVAL_NS - age) / 1e9
        elif not capacity.within_capacity():
            return deferred('throttled', retry=True)
        self.wallet_evidence.prefetched_read_ns = start
        poll.request_refresh(active=self._active_poll_notifier is poll, wallet=True)
        return interval / 1e9

    def _can_poll_order_status(self, order):
        if not super()._can_poll_order_status(order):
            return False
        if getattr(order, '_send_marker_task', None) is None:
            return True
        from hummingbot.core.order_submission_guard import recording_spot_send

        # sent_intents also protects an in-flight journal write against a
        # lost commit reply. Only defer the GET while that exact task still
        # has to pass its final check. Both wallet and status polls use this.
        return not recording_spot_send(self, order)

    def _spot_sweep_age(self, notifier):
        started = notifier.last_full_started
        if self.name != 'okx' or started is None or not self._time_synchronizer.has_time_offset:
            return None
        elapsed = monotonic() - started
        return elapsed if elapsed >= 0 else None

    def _wallet_stream_fresh(self, now):
        # WSConnection stamps receipts with time.time(). The strategy clock
        # advances in ticks and can still precede the frame requesting this poll.
        stream = self._user_stream_tracker
        received = stream.last_recv_time if stream is not None else 0
        # The tick only establishes that regular polling is running.
        return self.current_timestamp > 0 and received > 0 and 0 <= now - received <= self.TICK_INTERVAL_LIMIT

    def wallet_refresh_busy(self):
        """Discretionary depth changes must give way to the active wallet read and cancellations."""
        return bool(self.balance_faults or self._fill_confirmation_pending or getattr(self, '_reading_fill_checks', None)
                    or self._poll_notifier.pending_cancels)

    def can_refresh_wallet_only(self, *, valuation_update=False, availability_update=False):
        """A dated Spot dispute needs fresh cash, even just after a full sweep."""
        notifier = self._poll_notifier
        elapsed = self._spot_sweep_age(notifier)
        if notifier.full_poll or elapsed is None:
            return False
        if any(order.is_pending_cancel_confirmation or (order.is_pending_create and self._can_poll_order_status(order))
               for order in self.in_flight_orders.values()):
            return False
        if elapsed < self.SHORT_POLL_INTERVAL:
            return True
        # USDT valuations and isolated availability changes still need a
        # signed read. Neither moves the regular or urgent order sweep clock.
        now = time()
        return ((valuation_update or availability_update) and not self._fill_confirmation_pending
                and self._wallet_stream_fresh(now) and elapsed < super()._get_poll_interval(now))

    def _can_limit_wallet_poll(self, notifier):
        # Recheck at dispatch. A queued request may have aged out, lost its
        # clock or acquired an independent fill confirmation in the meantime.
        if not notifier.wallet_triggered or self._fill_confirmation_pending:
            return False
        elapsed = self._spot_sweep_age(notifier)
        return elapsed is not None and elapsed < self.SHORT_POLL_INTERVAL and self._wallet_stream_fresh(time())

    def _order_needs_wallet_poll(self, order, *, for_mark=False):
        return _wallet_poll_reason(self, order, for_mark=for_mark) is not None

    def spot_wallet_book(self):
        """Only acknowledged, unfilled maker orders can corroborate a Spot valuation."""
        if getattr(self, '_reading_fill_checks', None):
            return None
        return OKXAccountPolling._inspect_spot_book(self)[0]

    def _inspect_spot_book(self, *, fill_read=False, handoffs=None, retention_only=False):
        """Only KEEP may inspect peers during fill confirmation or a pending create/cancel."""
        from hummingbot.core.order_submission_guard import spot_wallet_scope
        from hummingbot.core.spot_wallet_policy import SpotBook

        tracker = self._order_tracker
        scope = spot_wallet_scope(self)
        if scope is None:
            return None, 'scope'
        if tracker.lost_orders:
            return None, 'lost_order'
        cancels = self._poll_notifier.pending_cancels
        if cancels and (not retention_only or any(
                tracker.active_orders.get(key) is not order or order.current_state != OrderState.PENDING_CANCEL
                for key, order in cancels.items())):
            return None, 'pending_cancel'
        if self._fill_confirmation_pending:
            return None, 'queued_fill'
        terms = []
        for key, order in tracker.active_orders.items():
            if order.order_type != OrderType.LIMIT_MAKER or key != order.client_order_id:
                return None, 'order_identity'
            if fill_read and not getattr(order, '_spot_wallet_ack', None):
                return None, 'missing_ack'
            if not getattr(order, '_managed_recovery_order', False):
                return None, 'unmanaged_order'
            # A pending sibling remains a full debit. It can never be part of a
            # valuation book or grant permission to send, even after a clean GET.
            if retention_only and order.current_state in (OrderState.PENDING_CREATE, OrderState.PENDING_CANCEL):
                if (order.order_fills or order.executed_amount_base or order.executed_amount_quote
                        or getattr(order, '_terminal_proof_pending', False) or getattr(order, '_terminal_proof_active', False)
                        or getattr(order, '_restored_fill_receipts_pending', False)
                        or bool(order.exchange_order_id) != (order.current_state == OrderState.PENDING_CANCEL)):
                    return None, 'unstable_order'
            elif reason := _wallet_poll_reason(self, order, for_mark=True):
                if (fill_read and handoffs is not None and reason == 'tracked_execution'
                        and order.executed_amount_base == order.amount):
                    handoffs.append(order)
                    continue
                return None, reason
            term = (key, order.exchange_order_id, order.trading_pair, order.trade_type, order.amount, order.price)
            if retention_only:
                local = getattr(order, '_local_quote_scope', None)
                if not local or not scope[2] or local[0] != scope[2]:
                    return None, 'scope'
                term += (id(order), order.current_state, local, getattr(order, '_spot_wallet_ack', None), key in cancels)
            terms.append(term)
        return SpotBook(scope, tracker.tracking_generation, tuple(terms)), None

    def spot_wallet_obligations(self, anchor):
        from hummingbot.core.order_submission_guard import spot_buy_obligations
        from hummingbot.core.spot_wallet_policy import BuyObligations

        if anchor is None or self.spot_wallet_book() != anchor:
            return BuyObligations(blocker='mark_book_unsettled')
        return spot_buy_obligations(self, anchor)

    async def _update_order_status(self, *, urgent_only=False):
        tracker = self._order_tracker
        active = tracker.active_orders.copy()
        now = monotonic()
        late = [order for key, order in tracker.all_fillable_orders.items()
                if key not in active and self._fill_poll_due(order, now)]
        # A local wallet dispute can coincide with one pending ACK or
        # cancel. Keep late fills and all unresolved orders on the same path.
        selected = active
        if urgent_only:
            selected = {key: order for key, order in active.items() if self._order_needs_wallet_poll(order)}
            self._wallet_read_metrics.urgent_polls += 1
            self._wallet_read_metrics.open_peers_skipped += len(active) - len(selected)
        canceling = {key: order for key, order in selected.items()
                     if order.exchange_order_id and order.is_pending_cancel_confirmation}
        awaiting_ack = {key: order for key, order in selected.items()
                        if order.is_pending_create and self._can_poll_order_status(order)}
        error_handler = self._handle_update_error_for_active_order
        urgent = canceling.keys() | awaiting_ack.keys()
        workers = min(self._open_status_workers, len(selected))
        ready = asyncio.Queue()

        async def read_open():
            while (order := await ready.get()) is not None:
                if (order.client_order_id not in urgent and tracker.fetch_tracked_order(order.client_order_id) is order
                        and self._can_poll_order_status(order)):
                    await self._update_orders_with_error_handler((order,), error_handler)

        async with asyncio.TaskGroup() as reads:
            # Give each group its own workers. They share its iterator and
            # take the next order as soon as a request completes.
            for orders, poll in ((canceling, self._read_cancel_statuses), (awaiting_ack, self._update_orders_with_error_handler)):
                pending = iter(orders.values())
                for _ in range(min(self._urgent_status_workers, len(orders))):
                    reads.create_task(poll(pending, error_handler))
            # Keep status behind this order's fills without holding up unrelated orders.
            # Use separate workers so slow status GETs never occupy fill slots.
            for _ in range(workers):
                reads.create_task(read_open())
            await self._update_orders_fills(list(selected.values()), on_complete=ready.put_nowait)
            for key, order in tracker.active_orders.items():
                if active.get(key) is not order:
                    ready.put_nowait(order)
            for _ in range(workers):
                ready.put_nowait(None)
        # Terminal and lost orders can still receive late fills. Read them
        # after live status so they cannot delay cancellation confirmation.
        if late:
            await self._update_orders_fills(late)

    def _settled_cache_entry(self, order):
        return (getattr(order, '_managed_terminal_proved', False) is True
                and order.current_state in (OrderState.CANCELED, OrderState.FILLED)
                and not getattr(order, '_terminal_proof_pending', False)
                and not getattr(order, '_restored_fill_receipts_pending', False)
                and self._order_tracker.fetch_cached_order(order.client_order_id) is order)

    def _fill_poll_due(self, order, now):
        return now >= getattr(order, '_next_cached_fill_read', 0) or not self._settled_cache_entry(order)

    @contextmanager
    def share_fill_read(self, order):
        """Let routine polls join this exact read. Mandatory proofs never join an older poll."""
        identity = id(order)
        if identity in self._fill_reads:
            # Leave the earlier reader and its waiters alone.
            yield lambda: None
            return
        settled = self._settled_cache_entry(order)
        started = monotonic() if settled else None
        before = order.executed_amount_base
        done = self._fill_reads[identity] = asyncio.get_running_loop().create_future()
        completed = False

        def complete():
            nonlocal completed
            completed = True

        try:
            yield complete
            # A slow GET must not extend the interval for checking late fills.
            if settled and completed and order.executed_amount_base == before and self._settled_cache_entry(order):
                order._next_cached_fill_read = started + self.SHORT_POLL_INTERVAL
        finally:
            del self._fill_reads[identity]
            done.set_result(completed)

    async def _poll_order_fills(self, order):
        # A checkpoint may have finished while this order waited in the queue.
        if not self._fill_poll_due(order, monotonic()):
            return
        identity = id(order)
        while identity in self._fill_reads:
            if await asyncio.shield(self._fill_reads[identity]):
                return
        with self.share_fill_read(order) as publish:
            complete = True

            def incomplete():
                nonlocal complete
                complete = False

            async for page in self._trade_update_pages(order, on_invalid=incomplete):
                if not await self._order_tracker.apply_trade_updates(order, page):
                    complete = False
            if complete:
                publish()

    @contextmanager
    def shutdown_status_reads(self, orders, cancellation):
        """Feed bounded proof workers terminal orders and exact cancel ACKs first.

        An ACK only schedules a fresh status/fills read. Failed cancels and
        orders without a venue ID still wait for the batch barrier.
        """
        ready = asyncio.Queue()
        waiting = {}
        registered = {}

        def acknowledge(order):
            identity = id(order)
            if registered.get(identity) == order.exchange_order_id and waiting.get(identity) is order:
                ready.put_nowait(waiting.pop(identity))

        for order in orders:
            if order.exchange_order_id:
                registered[id(order)] = order.exchange_order_id
                self._shutdown_reads[id(order)].add(acknowledge)
            if order.is_open or not order.exchange_order_id:
                waiting[id(order)] = order
            else:
                ready.put_nowait(order)

        def finish(_):
            for order in waiting.values():
                ready.put_nowait(order)
            waiting.clear()
            ready.put_nowait(None)

        async def next_ready():
            order = await ready.get()
            if cancellation.done():
                cancellation.result()  # Propagate failure before reading the remaining orders.
            if order is None:
                ready.put_nowait(None)  # One end marker shared by all workers.
            return order

        cancellation.add_done_callback(finish)
        try:
            yield next_ready
        finally:
            cancellation.remove_done_callback(finish)
            for identity in registered:
                readers = self._shutdown_reads[identity]
                readers.remove(acknowledge)
                if not readers:
                    del self._shutdown_reads[identity]

    async def _update_orders_with_error_handler(self, orders, error_handler):
        from hummingbot.core.order_submission_guard import recovery_polls_order

        for order in orders:
            identity = id(order)
            if identity in self._status_reads or identity in self._shutdown_reads or recovery_polls_order(self, order):
                continue
            notifier = self._poll_notifier
            self._status_reads[identity] = False
            try:
                update = await self._request_order_status(tracked_order=order)
                if self._order_tracker.fetch_updatable_order(order.client_order_id) is order:
                    self._order_tracker.process_order_update(update)
            except Exception as error:
                if self._order_tracker.fetch_updatable_order(order.client_order_id) is order:
                    await error_handler(order, error)
            finally:
                refresh = self._status_reads.pop(identity)
                if refresh and order.is_open and notifier is self._poll_notifier:
                    notifier.queue_cancel(order)

    async def _read_cancel_statuses(self, orders, error_handler, *, after_ack=False):
        for order in orders:
            async with self._cancel_read_slots:
                if order.is_open and self._order_tracker.fetch_tracked_order(order.client_order_id) is order:
                    if after_ack and id(order) in self._status_reads:
                        # A GET started before the ACK. Ask for a fresh read
                        # once it finishes without holding a worker meanwhile.
                        self._status_reads[id(order)] = True
                        continue
                    await self._update_orders_with_error_handler((order,), error_handler)

    async def _status_polling_loop(self):
        notifier = self._poll_notifier

        async def read_new_cancels():
            pending = notifier.pending_cancels
            while True:
                await notifier.cancel_ready.wait()
                if not pending:
                    continue
                order = pending.pop(next(iter(pending)))
                if not pending:
                    notifier.cancel_ready.clear()
                await self._read_cancel_statuses((order,), self._handle_update_error_for_active_order, after_ack=True)

        # Keep these workers alive for ACKs arriving while the ordinary poll
        # is busy. The same bounded read slots serve the periodic fallback.
        async with asyncio.TaskGroup() as polls:
            workers = [polls.create_task(read_new_cancels()) for _ in range(self._urgent_status_workers)]
            try:
                await super()._status_polling_loop()
            finally:
                for worker in workers:
                    worker.cancel()

    async def _execute_order_cancel_and_process_update(self, order):
        notifier = self._poll_notifier
        cancelled = await super()._execute_order_cancel_and_process_update(order)
        if cancelled and order.exchange_order_id and id(order) in self._shutdown_reads:
            for acknowledge in self._shutdown_reads[id(order)]:
                acknowledge(order)
        elif (cancelled and order.exchange_order_id and order.is_open
              and notifier is self._poll_notifier is self._active_poll_notifier):
            # The regular poll plans its urgent reads at the start. Queue an
            # extra turn only when that pass can miss this new ACK.
            notifier.queue_cancel(order)
        return cancelled

    async def cancel_all(self, timeout_seconds, *, ignore_fill_total=True):
        return await super().cancel_all(timeout_seconds, ignore_fill_total=ignore_fill_total)

    def _fill_pages_for_order(self, order, *, reconcile=False):
        request = partial(self._request_order_fills, order=order)
        if time() - order.creation_timestamp >= FILL_ARCHIVE_AGE_SECONDS:
            from hummingbot.connector.markets_recorder import MarketsRecorder

            recorder = MarketsRecorder.service_recorder_for(self)
            if (reconcile or getattr(order, '_terminal_proof_pending', False)
                    or recorder is not None and recorder.cleanup_operation_id is not None):
                request = partial(request, archive=True)
        return fill_pages(request, order_id=order.exchange_order_id)

    async def _place_order_and_process_update(self, order, **kwargs):
        try:
            return await super()._place_order_and_process_update(order, **kwargs)
        finally:
            if getattr(order, '_okx_poll_after_submission', False):
                del order._okx_poll_after_submission
                if order.is_open:
                    self._poll_notifier.set()

    def request_fill_confirmation(self, fill_received_ns):
        self._fill_confirmation_pending = True
        if fill_received_ns > self._last_confirmation_requested_ns:
            self._last_confirmation_requested_ns = fill_received_ns
            self._poll_notifier.request_refresh(active=self._active_poll_notifier is self._poll_notifier)

    def _get_poll_interval(self, timestamp):
        if self._fill_confirmation_pending or self.balance_faults:
            return self.SHORT_POLL_INTERVAL
        return super()._get_poll_interval(timestamp)

    def _notify_status_poll(self, timestamp):
        if self._fill_confirmation_pending:
            self._poll_notifier.request_refresh(active=self._active_poll_notifier is self._poll_notifier)
            interval = super()._get_poll_interval(timestamp)
            # Perpetual fill confirmation reads positions only. A wallet
            # fault also needs the signed balance request from a full poll.
            if not self.balance_faults and int(timestamp / interval) == int(self._last_timestamp / interval):
                return
        super()._notify_status_poll(timestamp)

    async def _run_status_poll(self, notifier):
        full = notifier.full_poll
        urgent_only = self._can_limit_wallet_poll(notifier)
        notifier.clear()
        if urgent_only:
            # Do not move the regular sweep clock for a partial refresh.
            await self._read_account_updates(self._update_all_balances, partial(self._update_order_status, urgent_only=True))
        elif full:
            # Measure from the start. A slow or failed sweep must not buy
            # another interval without order reads.
            started = monotonic()
            notifier.last_full_started = None
            await self._status_polling_loop_fetch_updates()
            notifier.last_full_started = started
            self._last_poll_timestamp = self.current_timestamp
        else:
            await self._status_polling_loop_fetch_updates(confirmation_only=True)

    async def _read_account_updates(self, confirm, *other_reads):
        notifier = self._poll_notifier
        if other_reads and self._active_poll_notifier is notifier:
            if self._time_synchronizer.has_time_offset:
                other_reads += (self._update_time_synchronizer,)
            else:
                # The first authenticated reads need a synchronized clock.
                await self._update_time_synchronizer()
        wallet_lock = self._balance_read_lock if self.name == 'okx' else None
        need = WalletReadNeed.capture(self) if wallet_lock is not None and other_reads and wallet_lock.locked() else None
        if need is None:
            return await notifier.read(confirm, *other_reads, wallet_lock=wallet_lock)

        async def join_first_read():
            nonlocal need
            if need is not None:
                captured, need = need, None
                async with wallet_lock:
                    if not notifier.refresh.is_set() and captured.covered(self):
                        self._wallet_read_metrics.shared_sweeps += 1
                        return
                    # The full confirmation below consumes queued fills too.
                    # A new fill during its I/O always schedules a follow-up.
                    notifier.refresh.clear()
            await confirm()

        await notifier.read(join_first_read, *other_reads, wallet_lock=wallet_lock)
