"""Retry handling for explicitly read-only venue operations."""
import asyncio
import math
import random
import re
import time
from contextlib import nullcontext
from email.utils import parsedate_to_datetime

from aiohttp import ClientConnectionError, ClientError, ClientPayloadError, ClientResponseError, ClientSSLError

from hummingbot.connector.okx_order_status import OKX_RATE_LIMIT_CODE, OKXRateLimitError


def http_status(error):
    if isinstance(error, ClientResponseError):
        return error.status
    if isinstance(error, ClientSSLError):
        return None
    # RESTAssistant retains the HTTP status in the exception message.
    status = re.search(r"HTTP status is (\d{3})", str(error))
    return int(status[1]) if status else None


def _retryable_http_status(status):
    return status is not None and (status in (408, 429) or 500 <= status < 600)


def retryable_http_error(error):
    return isinstance(error, (OSError, ClientResponseError)) and _retryable_http_status(http_status(error))


def transient_read(error):
    if isinstance(error, ClientSSLError):
        return False
    if isinstance(error, ClientResponseError):
        return _retryable_http_status(error.status)
    if isinstance(error, (TimeoutError, ClientConnectionError, ClientPayloadError)):
        return True
    if isinstance(error, OSError):
        status = http_status(error)
        return status is None or _retryable_http_status(status)
    return False


def _retryable_shutdown_read_error(error):
    if isinstance(error, ClientSSLError):
        return False
    if isinstance(error, (ConnectionError, TimeoutError, ClientConnectionError, ClientPayloadError, OKXRateLimitError)):
        return True
    return isinstance(error, (OSError, ClientResponseError)) and http_status(error) in (408, 429, 502, 503, 504)


async def shutdown_order_read(fetch, *args, deadline=None, timeout=None, limiter=None, **kwargs):
    """Retry transient venue reads within a single shutdown deadline."""
    loop = asyncio.get_running_loop()
    delays = (.15, .35, None) if deadline is not None else (None,)
    async with asyncio.timeout_at(deadline) as budget:
        for delay in delays:
            try:
                # Only a live read uses a shared slot. The local budget starts
                # at first admission and covers subsequent attempts and backoff.
                async with limiter if limiter is not None else nullcontext():
                    if timeout is not None:
                        limit = loop.time() + timeout
                        deadline = limit if deadline is None else min(deadline, limit)
                        timeout = None
                        budget.reschedule(deadline)
                    if deadline is not None and loop.time() >= deadline:
                        raise TimeoutError('Shutdown order read deadline expired.')
                    response = await fetch(*args, **kwargs)
                if isinstance(response, dict) and str(response.get('code')) == OKX_RATE_LIMIT_CODE:
                    raise OKXRateLimitError('OKX rate limited the shutdown order proof.')
            except (OSError, ClientError) as error:
                if delay is None or not _retryable_shutdown_read_error(error):
                    raise
                delay = max(delay, retry_after(error))
                if loop.time() + delay >= deadline:
                    raise
                await asyncio.sleep(delay)
                if loop.time() >= deadline:
                    raise
            else:
                if deadline is not None and loop.time() >= deadline:
                    raise TimeoutError('Shutdown order read deadline expired.')
                return response


def retry_delay(attempt, error=None):
    delay = min(30, 2 ** min(max(0, attempt - 1), 5)) * random.uniform(.8, 1)
    return max(delay, retry_after(error))


def retry_after(error):
    minimum = getattr(error, "retry_after_seconds", None)
    if isinstance(minimum, (int, float)) and math.isfinite(minimum):
        return minimum
    headers = getattr(error, "headers", None)
    value = headers.get("Retry-After") if headers else None
    if value is not None:
        try:
            minimum = float(value)
        except ValueError:
            try:
                minimum = parsedate_to_datetime(value).timestamp() - time.time()
            except (ValueError, TypeError, OverflowError):
                minimum = 0
        if math.isfinite(minimum):
            return minimum
    return 0
