"""One active and one replaceable display snapshot per service process."""
import asyncio
import logging


async def optional_write(write, *args, superseded=None):
    """Retry only a busy spare checkout, off the trading and control paths."""
    from sqlalchemy.exc import TimeoutError as PoolTimeout

    for delay in (.01, .02, .04, .08, .16, .25, None):
        try:
            return await asyncio.to_thread(write, *args)
        except PoolTimeout:
            if delay is None:
                raise
            await asyncio.sleep(delay)
            if superseded is not None and superseded():
                return False


class DisplayPublisher:
    def __init__(self, write):
        self.write = write
        self.pending = self.task = None
        self.replaced = self.failed = self.published = 0

    def offer(self, frame):
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._run(frame))
        else:
            self.replaced += self.pending is not None
            self.pending = frame

    async def _run(self, frame):
        while frame is not None:
            try:
                if await optional_write(self.write, frame, superseded=lambda: self.pending is not None):
                    self.published += 1
                else:
                    self.failed += 1
            except Exception as error:
                self.failed += 1
                logging.getLogger(__name__).warning('Display publication deferred type=%s', type(error).__name__)
            frame, self.pending = self.pending, None

    async def drain(self):
        if self.task is not None:
            await asyncio.shield(self.task)
