"""Shared OKX order limits, submission responses and retry eligibility."""
import json
from decimal import Decimal
from time import monotonic

from cachetools import TTLCache

from hummingbot.connector.okx_account_observations import venue_update_ms
from hummingbot.connector.trading_rule import s_decimal_max
from hummingbot.core.data_type.common import PositionAction, PositionMode, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState, OrderUpdate

_EXPIRED_ORDER_CODES = frozenset({"50036", "50037"})
_PRICE_LIMIT_ORDER_CODES = frozenset({"51006", "51137", "51138"})
OKX_RATE_LIMIT_CODE = '50011'
PRICE_LIMIT_RETRY_SECONDS = 5
FILL_PAGE_SIZE = 100
FILL_ARCHIVE_AGE_SECONDS = 2 * 86400


def valid_execution_price(side: str, limit: Decimal, price: Decimal) -> bool:
    """A limit fill may improve the price, but never cross the order's limit."""
    if not price.is_finite() or price <= 0 or not limit.is_finite() or limit <= 0:
        return False
    return (side == 'BUY' and price <= limit) or (side == 'SELL' and price >= limit)


def valid_fill_price(order, price):
    return (not order.order_type.is_limit_type()
            or valid_execution_price(order.trade_type.name, order.price, price))


class OKXFillPageInvalid(IOError):
    """The page cannot prove progress through the requested history."""


class OKXFillScopeLimit(IOError):
    """A bounded scan cannot establish that it reached the end."""


async def fill_pages(request_page, *, order_id=None, max_pages=None, probe_tail=False):
    """Walk OKX fills newest first using the last bill ID of each full page."""
    after = None
    pages = 0
    while True:
        at_limit = pages == max_pages
        if at_limit:
            if not probe_tail:
                raise OKXFillScopeLimit('OKX fill page budget reached.')
            # A full last page needs an empty tail, even when the quantity matches.
            response = await request_page(after=after, limit=1)
        elif after is None:
            response = await request_page()
        else:
            response = await request_page(after=after)
        code = str(response.get('code')) if isinstance(response, dict) else None
        if code == OKX_RATE_LIMIT_CODE:
            raise OKXRateLimitError('OKX rate limited the fill history request.')
        if code != '0':
            raise IOError('OKX fill history request failed.')
        rows = response.get('data')
        if not isinstance(rows, list) or len(rows) > FILL_PAGE_SIZE or any(not isinstance(row, dict) for row in rows):
            raise OKXFillPageInvalid('Malformed OKX fill history page.')
        if at_limit and rows:
            raise OKXFillScopeLimit('OKX fill history exceeds the proof budget.')
        if order_id is not None and any(str(row.get('ordId')) != order_id for row in rows):
            raise IOError('OKX fill history returned a different order.')
        if after is not None or len(rows) == FILL_PAGE_SIZE:
            boundary = int(after) if after is not None else None
            for row in rows:
                bill = str(row.get('billId') or '')
                if not bill.isascii() or not bill.isdecimal() or int(bill) <= 0:
                    raise OKXFillPageInvalid('Invalid bill ID in OKX fill history.')
                if boundary is not None and int(bill) >= boundary:
                    raise OKXFillPageInvalid('OKX fill history cursor did not advance.')
                boundary = int(bill)
        pages += 1
        yield rows
        if len(rows) < FILL_PAGE_SIZE:
            return
        after = str(rows[-1]['billId'])


def order_update_evidence(order, row):
    evidence = ({'venue_order': row} if getattr(order, '_managed_recovery_order', False)
                or 'accFillSz' in row or row.get('state') in ('filled', 'canceled', 'mmp_canceled') else {})
    if row.get('clOrdId') == order.client_order_id:
        stamp = venue_update_ms(row)
        if stamp:
            evidence['venue_update_ms'] = stamp
    return evidence or None


def validate_cleanup_order(connector, order, row):
    from hummingbot.connector.markets_recorder import MarketsRecorder

    recorder = MarketsRecorder.service_recorder_for(connector)
    if recorder is None or recorder.cleanup_operation_id is None:
        return

    perpetual = connector.name == 'okx_perpetual'
    instrument = order.trading_pair + ('-SWAP' if perpetual else '')
    matches = row.get('instId') == instrument and row.get('side') == order.trade_type.name.lower()
    if perpetual and order.position in (PositionAction.OPEN, PositionAction.CLOSE):
        long = (order.trade_type == TradeType.BUY) == (order.position == PositionAction.OPEN)
        matches = matches and row.get('posSide') == ('long' if long else 'short')
    if not matches:
        from hummingbot.connector.credential_adapters import CredentialAdapterError

        raise CredentialAdapterError('cleanup_order_identity_mismatch', status=409)


def _valid_native_id(value):
    return isinstance(value, str) and bool(value) and value.strip() == value


def matches_tracked_order(row, order):
    native_id, echo = row.get('ordId'), row.get('clOrdId')
    if not _valid_native_id(native_id):
        return False
    if order.exchange_order_id:
        return native_id == order.exchange_order_id and echo in (None, '', order.client_order_id)
    return echo == order.client_order_id


def matches_order_market(row, order, *, instrument_suffix='', position_mode=None):
    if (row.get('instId') != order.trading_pair + instrument_suffix
            or row.get('side') != order.trade_type.name.lower()):
        return False
    if not instrument_suffix:
        return True
    return matches_position_side(row, order, position_mode)


def matches_position_side(row, order, position_mode=None):
    leg = row.get('posSide')
    if leg == 'net':
        return position_mode != PositionMode.HEDGE
    if position_mode == PositionMode.ONEWAY or leg not in ('long', 'short'):
        return False
    if order.position not in (PositionAction.OPEN, PositionAction.CLOSE):
        return True
    long = (order.trade_type == TradeType.BUY) == (order.position == PositionAction.OPEN)
    return leg == ('long' if long else 'short')


def matches_managed_order_mode(row, order, *, perpetual, sparse=False, require_mode=False):
    """An outgoing order must specify its mode. Incoming updates can omit unchanged terms."""
    mode = 'cross' if perpetual else 'cash'
    if row.get('tdMode', None if require_mode else mode) != mode:
        return False
    if not perpetual:
        # Cash orders have no hedge leg. A private Spot update can still
        # carry a placeholder posSide. Never send it on a cash request.
        return not require_mode or 'posSide' not in row
    return (order.position in (PositionAction.OPEN, PositionAction.CLOSE)
            and ((sparse and 'posSide' not in row) or matches_position_side(row, order, PositionMode.HEDGE)))


def matches_order_creation_time(row, order):
    if order.exchange_order_id:
        return True
    if 'cTime' not in row and not getattr(order, '_okx_poll_after_submission', False):
        return True
    created = venue_update_ms(row, 'cTime')
    return created is not None and created >= int(order.creation_timestamp * 1000)


async def apply_order_event(connector, row, states, parse_fill, observe_cancel=None, *, instrument_suffix='',
                            position_mode=None):
    """Handle one private orders row. A bad row must not drop its siblings."""
    if not isinstance(row, dict):
        connector._poll_notifier.set()
        return
    identity = row.get("clOrdId")
    if not isinstance(identity, str) or not identity:
        return
    tracker = connector._order_tracker
    fillable = tracker.fetch_fillable_order(identity)
    updatable = tracker.fetch_updatable_order(identity)
    order = updatable or fillable
    if order is None:
        return
    if not matches_order_market(row, order, instrument_suffix=instrument_suffix, position_mode=position_mode):
        connector._poll_notifier.set()
        return
    if order.exchange_order_id is None:
        # A private push cannot bind a new order using a reusable clOrdId alone.
        if matches_tracked_order(row, order):
            if getattr(order, '_local_submission_in_progress', False):
                state = row.get('state')
                if state == 'live':
                    return  # The normal create ACK already reports OPEN.
                order._okx_poll_after_submission = True
                if state == 'partially_filled':
                    return  # Poll fills by ordId when the ACK arrives.
            connector._poll_notifier.set()
        return
    trade = update = None
    try:
        if not matches_tracked_order(row, order):
            raise ValueError("Conflicting or missing native order ID")
        state = states[row["state"]]
        if fillable is not None and state in (OrderState.PARTIALLY_FILLED, OrderState.FILLED):
            if row.get("tradeId"):
                # The orders channel reports the fee for this execution separately from cumulative fees.
                fill = dict(row, fee=row["fillFee"], feeCcy=row["fillFeeCcy"], ts=row.get("uTime"))
                trade = parse_fill(fillable, fill)
                if (not trade.fill_base_amount.is_finite() or trade.fill_base_amount <= 0
                        or not trade.fill_price.is_finite() or trade.fill_price <= 0 or trade.fill_timestamp <= 0
                        or not valid_fill_price(fillable, trade.fill_price)
                        or not fill['feeCcy'] or not trade.fee.flat_fees[0].amount.is_finite()):
                    raise ValueError("Invalid execution amounts or fee")
            else:
                connector._poll_notifier.set()  # Fetch the missing execution from signed history.
        if updatable is not None:
            stamp = venue_update_ms(row)
            if stamp is None:
                connector._poll_notifier.set()
            else:
                update = OrderUpdate(trading_pair=updatable.trading_pair, update_timestamp=stamp / 1000,
                                     new_state=state, client_order_id=identity, exchange_order_id=row['ordId'],
                                     misc_updates=order_update_evidence(updatable, row))
    except (KeyError, ValueError, TypeError, ArithmeticError):
        connector.logger().warning("Invalid OKX order update for %s. Requesting signed reconciliation.", identity)
        connector._poll_notifier.set()
        return
    if trade is not None:
        try:
            if await tracker.apply_trade_update(trade) is False:
                connector._poll_notifier.set()
                return
        except Exception as error:
            # Keep this order's terminal update behind its fill. The signed
            # poll can retry it while the stream processes other orders.
            connector._poll_notifier.set()
            connector.logger().warning("Could not apply OKX fill for %s (%s). Requesting signed reconciliation.",
                                       identity, type(error).__name__)
            return
    if update is not None and tracker.fetch_updatable_order(identity) is updatable:
        if observe_cancel is not None:
            observe_cancel(updatable, row)
        tracker.process_order_update(update)


def fill_timestamp_ms(row, fallback):
    """OKX reports match time separately from the order update or fill record time."""
    stamp = row.get('fillTime')
    if stamp in (None, '', '0', 0):
        stamp = row[fallback]
    return int(stamp)


def fill_timestamp(row, fallback):
    return fill_timestamp_ms(row, fallback) / 1000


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


class OKXFillHistoryIncomplete(IOError):
    """A returned fill could not be verified for Cleanup."""


class OKXRateLimitError(IOError):
    """The OKX response body explicitly rate limited a read."""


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


class OKXInsufficientFundsRejection(OKXOrderRejection):
    reason_code = 'exchange_insufficient_funds'

    def __init__(self, client_order_id):
        super().__init__(client_order_id, 'OKX rejected the order for insufficient funds (51008).')


def check_order_submission(response, client_order_id):
    """Return a correlated ACK or raise, preserving explicit pre-admission rejections."""
    rows = response.get("data") if isinstance(response, dict) else None
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise IOError("Malformed OKX order submission response.")
    row = rows[0]
    if row.get("clOrdId") != client_order_id:
        raise IOError("OKX order submission returned a different client order ID.")
    envelope, code, native_id = str(response.get("code")), str(row.get("sCode")), row.get("ordId")
    if envelope == "0" and code == "0" and _valid_native_id(native_id):
        return native_id, (venue_update_ms(row, "ts") or 0) / 1000
    if envelope in ("0", "1") and native_id == "":
        if code in _EXPIRED_ORDER_CODES:
            raise OKXExpiredOrderRejection(client_order_id, code)
        if code in _PRICE_LIMIT_ORDER_CODES:
            raise OKXPriceLimitOrderRejection(client_order_id, code)
        if code == '51008':
            raise OKXInsufficientFundsRejection(client_order_id)
    raise IOError(f"Unconfirmed OKX order submission (code={envelope}, sCode={code}).")


def order_status_data(response, tracked_order=None):
    if not isinstance(response, dict):
        raise IOError("Malformed OKX order-status response.")
    code, rows = str(response.get("code")), response.get("data")
    if code == "51603" and rows == []:
        raise OKXOrderNotFoundError("OKX order does not exist (51603).")
    if code == OKX_RATE_LIMIT_CODE:
        raise OKXRateLimitError('OKX rate limited the order-status request.')
    if code != "0":
        # Preserve the existing time-synchronizer error-code format, without
        # echoing exchange messages or order/account payloads into logs.
        raise IOError("OKX order-status request failed: " + json.dumps({"code": code}, separators=(",", ":")))
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise IOError("Malformed OKX order-status data.")
    if tracked_order is not None:
        row = rows[0]
        if not matches_tracked_order(row, tracked_order):
            raise IOError("OKX order status does not match the requested order.")
        if not matches_order_creation_time(row, tracked_order):
            raise IOError("OKX order status could not confirm the creation time.")
    return rows[0]


def cancel_status_code(response, order):
    rows = response.get('data') if isinstance(response, dict) else None
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise IOError('Malformed OKX cancellation response.')
    row = rows[0]
    code = row.get('sCode')
    if (code == '0' and (str(response.get('code')) != '0' or not matches_tracked_order(row, order))
            or row.get('ordId') and order.exchange_order_id and row['ordId'] != order.exchange_order_id
            or row.get('clOrdId') and row['clOrdId'] != order.client_order_id):
        raise IOError('OKX cancellation response does not match the requested order.')
    return code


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
