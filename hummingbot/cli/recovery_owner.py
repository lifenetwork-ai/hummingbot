"""Coordinate physical ownership verification for recovery workers."""
import asyncio
import threading

OWNER_CHECK_TIMEOUT_SECONDS = 5


class RecoveryOwnerTimeout(TimeoutError):
    """The recovery worker ran out of time to check ownership."""


class RecoveryOwner:
    def __init__(self, owner):
        self.owner_uuid, self.generation = owner.owner_uuid, owner.generation
        self._owner, self._loop = owner, asyncio.get_running_loop()
        self._cancelled = threading.Event()

    def cancel(self):
        self._cancelled.set()

    def check_owner(self):
        if self._cancelled.is_set():
            raise asyncio.CancelledError()
        deadline = self._loop.time() + OWNER_CHECK_TIMEOUT_SECONDS

        async def check():
            # Finalization must prove ownership after its last write, so do
            # not join a read that could have started before that write.
            await self._owner._wait_owner_read()
            if self._cancelled.is_set():
                raise asyncio.CancelledError()
            if self._loop.time() >= deadline:
                raise TimeoutError()
            return await self._owner._read_owner_async(identity_only=True)

        result = asyncio.run_coroutine_threadsafe(check(), self._loop)
        try:
            return result.result(timeout=max(0, deadline - self._loop.time()))
        except TimeoutError as error:
            raise RecoveryOwnerTimeout('PostgreSQL ownership check timed out') from error
        finally:
            if not result.done():
                result.cancel()
            if self._cancelled.is_set():
                raise asyncio.CancelledError()
