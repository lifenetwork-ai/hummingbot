"""Coordinate physical ownership verification for recovery workers."""
import asyncio
import threading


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

        async def check():
            # Finalization must prove ownership after its last write, so do
            # not join a read that could have started before that write.
            await self._owner._wait_owner_read()
            if self._cancelled.is_set():
                raise asyncio.CancelledError()
            return await self._owner._read_owner_async(identity_only=True)

        result = asyncio.run_coroutine_threadsafe(check(), self._loop)
        try:
            return result.result(timeout=5)
        finally:
            if self._cancelled.is_set():
                raise asyncio.CancelledError()
