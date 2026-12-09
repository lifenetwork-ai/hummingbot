"""Schedule OKX fill confirmations independently of the regular account poll."""
import asyncio
import json
from decimal import Decimal
from functools import partial
from time import time

from hummingbot.connector.okx_order_status import (
    FILL_ARCHIVE_AGE_SECONDS,
    OKX_RATE_LIMIT_CODE,
    OKXRateLimitError,
    fill_pages,
)


def swap_contract_size(instrument):
    size = Decimal(instrument['ctVal'])
    if not size.is_finite() or size <= 0:
        raise ValueError('Missing or invalid contract size in instrument metadata')
    return size


class OKXAccountPoll(asyncio.Event):
    def __init__(self):
        super().__init__()
        self.full_poll = False
        self.refresh = asyncio.Event()

    def set(self):
        self.full_poll = True
        super().set()

    def clear(self):
        self.full_poll = False
        super().clear()

    def request_refresh(self, *, active):
        pending = self.refresh.is_set()
        self.refresh.set()
        if not active:
            super().set()
        return not pending

    async def read(self, confirm, *other_reads):
        if not other_reads:
            while True:
                self.refresh.clear()
                await confirm()
                if not self.refresh.is_set():
                    return

        # Keep one serial confirmation reader, even if a fill arrives while a
        # slower history or order-status request is still in flight.
        children = [asyncio.create_task(read()) for read in other_reads]
        account = asyncio.gather(*children)
        confirmation = requested = None
        try:
            while True:
                self.refresh.clear()
                confirmation = asyncio.create_task(confirm())
                await asyncio.wait((account, confirmation), return_when=asyncio.FIRST_COMPLETED)
                if account.done():
                    await account
                await confirmation
                if self.refresh.is_set():
                    continue
                if account.done():
                    return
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
    _urgent_status_workers = 3
    poll_notifier_class = OKXAccountPoll

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._clock_refresh_lock = asyncio.Lock()
        self._clock_generation = 0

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

    async def _read_account_swap_positions(self, **request_options):
        response = await self._api_get(path_url='/api/v5/account/positions', params={'instType': 'SWAP'},
                                       is_auth_required=True, **request_options)
        code = str(response.get('code')) if isinstance(response, dict) else None
        if code == OKX_RATE_LIMIT_CODE:
            raise OKXRateLimitError('OKX rate limited the position snapshot.')
        if code != '0' or not isinstance(response.get('data'), list):
            raise ValueError('OKX SWAP position snapshot is invalid.')
        rows = []
        for row in response['data']:
            try:
                instrument = row['instId']
                amount = Decimal(str(row['pos']))
                if not isinstance(instrument, str) or not instrument or not amount.is_finite():
                    raise ValueError()
            except (KeyError, ArithmeticError, ValueError, TypeError):
                raise ValueError('OKX SWAP position snapshot is invalid.') from None
            rows.append((instrument, amount, row))
        return rows

    async def _update_order_status(self):
        tracker = self._order_tracker
        active = tracker.active_orders.copy()
        late = [order for key, order in tracker.all_fillable_orders.items() if key not in active]
        canceling = {key: order for key, order in active.items()
                     if order.exchange_order_id and order.is_pending_cancel_confirmation}
        awaiting_ack = {key: order for key, order in active.items()
                        if order.is_pending_create and self._can_poll_order_status(order)}
        error_handler = self._handle_update_error_for_active_order
        async with asyncio.TaskGroup() as reads:
            # Give each group its own workers. They share its iterator and
            # take the next order as soon as a request completes.
            for orders in (canceling, awaiting_ack):
                pending = iter(orders.values())
                for _ in range(min(self._urgent_status_workers, len(orders))):
                    reads.create_task(self._update_orders_with_error_handler(pending, error_handler))
            await self._update_orders_fills(list(active.values()))
            await self._update_orders(skip_ids=canceling.keys() | awaiting_ack.keys())
        # Terminal and lost orders can still receive late fills. Read them
        # after live status so they cannot delay cancellation confirmation.
        if late:
            await self._update_orders_fills(late)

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
        if self._fill_confirmation_pending:
            return self.SHORT_POLL_INTERVAL
        return super()._get_poll_interval(timestamp)

    def _notify_status_poll(self, timestamp):
        if self._fill_confirmation_pending:
            self._poll_notifier.request_refresh(active=self._active_poll_notifier is self._poll_notifier)
            interval = super()._get_poll_interval(timestamp)
            if int(timestamp / interval) == int(self._last_timestamp / interval):
                return
        super()._notify_status_poll(timestamp)

    async def _run_status_poll(self, notifier):
        full = notifier.full_poll
        notifier.clear()
        if full:
            await self._status_polling_loop_fetch_updates()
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
        await notifier.read(confirm, *other_reads)
