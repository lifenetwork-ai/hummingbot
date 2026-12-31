import collections
import time
from decimal import Decimal
from typing import NamedTuple, Optional

from hummingbot.core.api_throttler.async_request_context_base import (
    MAX_CAPACITY_REACHED_WARNING_INTERVAL,
    AsyncRequestContextBase,
)
from hummingbot.core.api_throttler.async_throttler_base import AsyncThrottlerBase


class RequestCapacity(NamedTuple):
    total: int
    free: int
    next_expiry_seconds: Optional[float]
    idle_seconds: Optional[float]


class AsyncRequestContext(AsyncRequestContextBase):
    """
    An async context class ('async with' syntax) that checks for rate limit and wait for the capacity if needed.
    It uses async lock to prevent other instances of this class from running acquire fn before it finishes with it.
    """

    def within_capacity(self) -> bool:
        return self._within_capacity(1, warn=True)

    def has_capacity_for(self, requests: int) -> bool:
        """Preview current capacity without reserving slots or logging a throttle event."""
        if requests < 1:
            raise ValueError("A capacity preview needs at least one request")
        return self._within_capacity(requests, warn=False)

    def _usage(self, now: float, *, with_expiry=False):
        if self._rate_limit is None:
            return
        by_limit = collections.defaultdict(list)
        for task in self._task_logs:
            by_limit[task.rate_limit.limit_id].append(task)
        timestamp = Decimal(str(now))
        for rule, weight in [(self._rate_limit, self._rate_limit.weight), *self._related_limits]:
            used = 0
            next_change = idle = None
            for task in by_limit[rule.limit_id]:
                interval = task.rate_limit.time_interval
                elapsed = timestamp - Decimal(str(task.timestamp))
                age = elapsed - Decimal(str(interval * self._safety_margin_pct))
                if age <= interval:
                    used += task.weight
                    if with_expiry:
                        if idle is None or elapsed < idle:
                            idle = elapsed
                        remaining = Decimal(interval) - age
                        if next_change is None or remaining < next_change:
                            next_change = remaining
            yield rule, weight, used, next_change, idle

    def capacity_snapshot(self) -> Optional[RequestCapacity]:
        """Preview the same weighted limits without acquiring, refunding or flushing any slots."""
        total = free = next_change = idle = None
        for rule, weight, used, remaining, elapsed in self._usage(self._time(), with_expiry=True):
            size = int(rule.limit // weight)
            slots = max(0, int((rule.limit - used) // weight))
            total = size if total is None else min(total, size)
            free = slots if free is None else min(free, slots)
            if remaining is not None:
                next_change = remaining if next_change is None else min(next_change, remaining)
                idle = elapsed if idle is None else min(idle, elapsed)
        if total is None:
            return None
        return RequestCapacity(total, free, float(next_change) if next_change is not None else None,
                               float(idle) if idle is not None else None)

    def _within_capacity(self, requests: int, *, warn: bool) -> bool:
        now = self._time()
        for rule, weight, used, _, _ in self._usage(now):
            if used + requests * weight > rule.limit:
                if warn and self._last_max_cap_warning_ts < now - MAX_CAPACITY_REACHED_WARNING_INTERVAL:
                    msg = (f"API rate limit on {rule.limit_id} ({rule.limit} calls per "
                           f"{rule.time_interval}s) has almost reached. Limits used "
                           f"is {used} in the last {rule.time_interval} seconds")
                    self.logger().notify(msg)
                    AsyncRequestContextBase._last_max_cap_warning_ts = now
                return False
        return True

    def _time(self):
        return time.time()


class AsyncThrottler(AsyncThrottlerBase):
    """
    Handles call rate limits by providing async context (async with), it delays as needed to make sure calls stay
    within defined limits.
    A task can have multiple call rates (weight), though tasks are still ordered in sequence as they come (FIFO).
    (i.e)
        Pool 0 - rate limit is 100 calls per second
        Pool 1 - rate limit is 10 calls per second
        Task A which consumes capacity from both Pool 0 and Pool 1 can be called at 10 calls per second, any calls after
        this (whether it belongs to Pool 0 or Pool 1) will have to wait for new capacity (some of the Task A flushed out).
    """

    def execute_task(self, limit_id: str) -> AsyncRequestContext:
        """
        Creates an async context where code within the context (a task) can be run only when all rate
        limits have capacity for the new task.
        :param limit_id: the limit_id associated with the APi request
        :return: An async context (used with async with syntax)
        """
        rate_limit, related_rate_limits = self.get_related_limits(limit_id=limit_id)
        return AsyncRequestContext(
            task_logs=self._task_logs,
            rate_limit=rate_limit,
            related_limits=related_rate_limits,
            lock=self._lock,
            safety_margin_pct=self._safety_margin_pct,
            retry_interval=self._retry_interval,
        )
