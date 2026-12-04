"""Shared OKX order limits, submission responses and retry eligibility."""
import json
from decimal import Decimal
from time import monotonic

from cachetools import TTLCache

from hummingbot.connector.okx_account_observations import venue_update_ms
from hummingbot.connector.trading_rule import s_decimal_max

_EXPIRED_ORDER_CODES = frozenset({"50036", "50037"})
_PRICE_LIMIT_ORDER_CODES = frozenset({"51006", "51137", "51138"})
REVIEWED_ORDER_REJECTION_CODES = _EXPIRED_ORDER_CODES | _PRICE_LIMIT_ORDER_CODES
PRICE_LIMIT_RETRY_SECONDS = 5
FILL_PAGE_SIZE = 100


async def fill_pages(request_page, *, order_id=None):
    """Walk OKX fills newest first using the last bill ID of each full page."""
    after = None
    while True:
        response = await request_page() if after is None else await request_page(after=after)
        if not isinstance(response, dict) or str(response.get('code')) != '0':
            raise IOError('OKX fill history request failed.')
        rows = response.get('data')
        if not isinstance(rows, list) or len(rows) > FILL_PAGE_SIZE or any(not isinstance(row, dict) for row in rows):
            raise IOError('Malformed OKX fill history page.')
        if order_id is not None and any(str(row.get('ordId')) != order_id for row in rows):
            raise IOError('OKX fill history returned a different order.')
        if after is not None or len(rows) == FILL_PAGE_SIZE:
            boundary = int(after) if after is not None else None
            for row in rows:
                bill = str(row.get('billId') or '')
                if not bill.isascii() or not bill.isdecimal() or int(bill) <= 0:
                    raise IOError('Invalid bill ID in OKX fill history.')
                if boundary is not None and int(bill) >= boundary:
                    raise IOError('OKX fill history cursor did not advance.')
        yield rows
        if len(rows) < FILL_PAGE_SIZE:
            return
        after = str(rows[-1]['billId'])


def order_update_evidence(order, row):
    evidence = {'venue_order': row} if getattr(order, '_managed_recovery_order', False) else {}
    if row.get('clOrdId') == order.client_order_id:
        stamp = venue_update_ms(row)
        if stamp:
            evidence['venue_update_ms'] = stamp
    return evidence or None


def fill_timestamp(row, fallback):
    """OKX reports match time separately from the order update or fill record time."""
    stamp = row.get('fillTime')
    if stamp in (None, '', '0', 0):
        stamp = row[fallback]
    return int(stamp) / 1000


def max_limit_order_size(instrument, contract_size=Decimal(1)):
    size = instrument.get('maxLmtSz')
    if size in (None, ''):
        return s_decimal_max
    size = Decimal(size)
    if not size.is_finite() or size < 0:
        raise ValueError('Invalid OKX maximum limit order size')
    return size * contract_size


def remember_rejected_price(connector, pair, side, price):
    prices = getattr(connector, '_okx_rejected_prices', None)
    if not isinstance(prices, TTLCache):
        prices = connector._okx_rejected_prices = TTLCache(maxsize=256, ttl=PRICE_LIMIT_RETRY_SECONDS, timer=monotonic)
    prices[pair, side, price] = True


def price_recently_rejected(connector, pair, side, price):
    prices = getattr(connector, '_okx_rejected_prices', None)
    return isinstance(prices, TTLCache) and (pair, side, price) in prices


class OKXOrderNotFoundError(IOError):
    """An explicit 51603 response, not a transport failure or missing payload."""


class OKXOrderRejection(IOError):
    """An explicitly correlated order rejection without venue admission."""

    def __init__(self, client_order_id, message):
        super().__init__(message)
        self.client_order_id = client_order_id


class OKXExpiredOrderRejection(OKXOrderRejection):
    """A correlated OKX response proving this request expired before admission."""

    reason_code = "exchange_expired_request"

    def __init__(self, client_order_id, code="50036"):
        super().__init__(client_order_id, f"OKX rejected the expired order request ({code}).")


class OKXPriceLimitOrderRejection(OKXOrderRejection):
    """OKX explicitly rejected the requested price before accepting the order."""

    reason_code = "exchange_price_limit"

    def __init__(self, client_order_id, code="51006"):
        super().__init__(client_order_id, f"OKX rejected the order price ({code}).")


def check_order_submission(response, client_order_id):
    """Classify only reviewed rejection codes with unambiguous order identity."""
    if isinstance(response, dict) and str(response.get("code")) in ("0", "1"):
        rows = response.get("data")
        if isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict):
            row = rows[0]
            if row.get("clOrdId") == client_order_id and row.get("ordId") == "":
                code = str(row.get("sCode"))
                if code in _EXPIRED_ORDER_CODES:
                    raise OKXExpiredOrderRejection(client_order_id, code)
                if code in _PRICE_LIMIT_ORDER_CODES:
                    raise OKXPriceLimitOrderRejection(client_order_id, code)
    raise IOError("OKX order submission failed or returned an ambiguous response.")


def order_status_data(response):
    if not isinstance(response, dict):
        raise IOError("Malformed OKX order-status response.")
    code, rows = str(response.get("code")), response.get("data")
    if code == "51603" and rows == []:
        raise OKXOrderNotFoundError("OKX order does not exist (51603).")
    if code != "0":
        # Preserve the existing time-synchronizer error-code format, without
        # echoing exchange messages or order/account payloads into logs.
        raise IOError("OKX order-status request failed: " + json.dumps({"code": code}, separators=(",", ":")))
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise IOError("Malformed OKX order-status data.")
    return rows[0]


def order_rejection_reason(receipt, client_order_id):
    """Only a persisted HTTP 200 receipt with exact venue rejection is proof."""
    if not isinstance(receipt, dict) or type(receipt.get('http_status')) is not int or receipt['http_status'] != 200:
        return None
    try:
        check_order_submission({'code': receipt.get('code'), 'data': [receipt.get('order')]}, client_order_id)
    except OKXOrderRejection as rejection:
        return rejection.reason_code
    except IOError:
        return None
