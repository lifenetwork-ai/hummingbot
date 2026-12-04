"""Schedule OKX fill confirmations independently of the regular account poll."""
import asyncio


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
    poll_notifier_class = OKXAccountPoll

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
