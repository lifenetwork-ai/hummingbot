"""Retry handling for explicitly read-only venue operations."""
import asyncio
import math
import random
import re
import time
from email.utils import parsedate_to_datetime

from aiohttp import ClientConnectionError, ClientResponseError

from hummingbot.connector.okx_order_status import OKX_RATE_LIMIT_CODE, OKXRateLimitError


def http_status(error):
    if isinstance(error, ClientResponseError):
        return error.status
    # RESTAssistant retains the HTTP status in the exception message.
    status = re.search(r"HTTP status is (\d{3})", str(error))
    return int(status[1]) if status else None


def _retryable_http_status(status):
    return status is not None and (status in (408, 429) or 500 <= status < 600)


def retryable_http_error(error):
    return isinstance(error, (OSError, ClientResponseError)) and _retryable_http_status(http_status(error))


def transient_read(error):
    if isinstance(error, ClientResponseError):
        return _retryable_http_status(error.status)
    if isinstance(error, (TimeoutError, ClientConnectionError)):
        return True
    if isinstance(error, OSError):
        status = http_status(error)
        return status is None or _retryable_http_status(status)
    return False


async def shutdown_order_read(fetch, *args, deadline=None, **kwargs):
    """Retry brief gateway failures and rate limits within the shutdown deadline."""
    loop = asyncio.get_running_loop()
    for delay in ((.15, .35, None) if deadline is not None else (None,)):
        try:
            response = await fetch(*args, **kwargs)
            if isinstance(response, dict) and str(response.get('code')) == OKX_RATE_LIMIT_CODE:
                raise OKXRateLimitError('OKX rate limited the shutdown order proof.')
            return response
        except (OSError, ClientResponseError) as error:
            if delay is None or (not isinstance(error, OKXRateLimitError) and http_status(error) not in (429, 502, 503, 504)):
                raise
            delay = max(delay, _retry_after(error))
            if loop.time() + delay >= deadline:
                raise
            await asyncio.sleep(delay)
            if loop.time() >= deadline:
                raise


def retry_delay(attempt, error=None):
    delay = min(30, 2 ** min(max(0, attempt - 1), 5)) * random.uniform(.8, 1)
    return max(delay, _retry_after(error))


def _retry_after(error):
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
