"""Conservative cash-only admission during bounded Spot order uncertainty.

This module supplies no ownership, session or financial authority. It never
credits unproved executions, cash proceeds or rebates, and never resolves an ID.
"""
from decimal import ROUND_DOWN, Decimal, InvalidOperation, localcontext
from typing import NamedTuple

from hummingbot.core.admission_snapshot import spot_maker_fee
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, DeductedFromReturnsTradeFee
from hummingbot.core.order_submission_guard import (
    MarketReadinessBlocked,
    active_guard,
    admission_balance,
    has_rejection_proof,
    no_ack_or_fill,
)

MAX_UNCERTAIN = 64
MAX_RESIDENT = 64
SELL_RECHECK_SECONDS = {
    'uncertain_reservation_limit': 3,
    'uncertain_fee_unavailable': 1,
    'uncertain_balance_unavailable': 1,
    'uncertain_base_reserved': 1,
}
ZERO = Decimal(0)


def _buy_holds(amount, price, percent, token, base, quote):
    return (amount * (1 + max(ZERO, -percent) if token == base else 1),
            amount * price * (1 + max(ZERO, percent) if token == quote else 1))


def _fee_terms(fee, base, quote, side):
    if not isinstance(fee, (AddedToCostTradeFee, DeductedFromReturnsTradeFee)):
        raise MarketReadinessBlocked('uncertain_fee_unavailable')
    percent = Decimal(str(fee.percent))
    spend, receive = (quote, base) if side == TradeType.BUY else (base, quote)
    token = fee.percent_token or (spend if isinstance(fee, AddedToCostTradeFee) else receive)
    if not percent.is_finite() or abs(percent) >= 1 or token not in (base, quote):
        raise MarketReadinessBlocked('uncertain_fee_unavailable')
    return percent, token


class SpotCashDebit(NamedTuple):
    total: Decimal
    rate: Decimal
    flat: Decimal

    def funded_notional(self, free, side, price):
        """Translate free spending units into the pre-fee quote sizing limit."""
        with localcontext() as context:
            context.rounding = ROUND_DOWN
            principal = max(ZERO, free - self.flat) / (1 + self.rate)
            return principal if side == TradeType.BUY else principal * price


def spot_cash_debit(connector, pair, side, amount, price, *, order_type=OrderType.LIMIT_MAKER):
    """Charge the spending currency once. Never fund an order with future rebates."""
    base, quote = pair.split('-')
    fee = spot_maker_fee(connector, base, quote, order_type, side, amount, price)
    percent, token = _fee_terms(fee, base, quote, side)
    base_rate = max(ZERO, percent) if token == base else ZERO
    quote_rate = max(ZERO, percent) if token == quote else ZERO
    base_flat = quote_flat = ZERO
    for flat in fee.flat_fees:
        value = Decimal(str(flat.amount))
        if not value.is_finite() or flat.token not in (base, quote):
            raise MarketReadinessBlocked('uncertain_fee_unavailable')
        if flat.token == base:
            base_flat += max(ZERO, value)
        else:
            quote_flat += max(ZERO, value)
    if side == TradeType.BUY and amount * base_rate + base_flat < amount:
        _, quote_hold = _buy_holds(amount, price, percent, token, base, quote)
        return SpotCashDebit(quote_hold + quote_flat, quote_rate, quote_flat)
    if side == TradeType.SELL and amount * price * quote_rate + quote_flat < amount * price:
        return SpotCashDebit(amount + amount * base_rate + base_flat, base_rate, base_flat)
    raise MarketReadinessBlocked('uncertain_fee_unavailable')


def buy_fee_envelope(connector, order):
    """Persist supported fee assumptions before transport, never reconstruct them later."""
    try:
        if connector.name != 'okx' or order.trade_type != TradeType.BUY or order.order_type != OrderType.LIMIT_MAKER:
            return None
        base, quote = order.trading_pair.split('-')
        fee = spot_maker_fee(connector, base, quote, order.order_type, order.trade_type, order.amount, order.price)
        percent, token = _fee_terms(fee, base, quote, order.trade_type)
        if fee.flat_fees:
            return None
        base_hold, quote_hold = _buy_holds(order.amount, order.price, percent, token, base, quote)
        return {'version': 1, 'percent': str(percent), 'percent_token': token,
                'base_hold': str(base_hold), 'quote_hold': str(quote_hold)}
    except (MarketReadinessBlocked, ArithmeticError, ValueError, TypeError, AttributeError):
        return None


def number(value, *, positive=False):
    try:
        result = Decimal(str(value))
        if isinstance(value, bool) or not result.is_finite() or result < 0 or positive and result == 0:
            raise ValueError
        return result
    except (InvalidOperation, TypeError, ValueError):
        raise MarketReadinessBlocked('uncertain_reservation_unavailable') from None


def cohort(attempts, *, bindings, environment, config_file_path, max_quote):
    """Validate a complete bounded cohort; no persisted proof is inferred here."""
    if not attempts or len(attempts) > MAX_UNCERTAIN:
        raise MarketReadinessBlocked('uncertain_reservation_limit')
    seen, base_holds, quote_hold, sell_notional = set(), {}, ZERO, ZERO
    for attempt in attempts:
        context = attempt.get('context') or {}
        order, executor = context.get('order') or {}, context.get('executor') or {}
        identity, pair, side = attempt.get('order_id'), order.get('trading_pair'), order.get('trade_type')
        if (not isinstance(identity, str) or not identity or identity in seen
                or attempt.get('state') not in ('uncertain', 'possibly_sent') or context.get('environment') != environment
                or context.get('config_file_path') != config_file_path
                or context.get('bindings') != bindings or executor.get('connector_name') != 'okx'
                or side not in ('BUY', 'SELL') or order.get('position') not in ('NIL', 'OPEN')
                or (side == 'SELL' and order.get('position') != 'NIL')
                or order.get('order_type') != 'LIMIT_MAKER' or not isinstance(pair, str)
                or not pair.endswith('-USDT') or len(pair.split('-')) != 2 or pair.split('-')[0] in ('', 'USDT')
                or order.get('client_order_id') != identity or executor.get('trading_pair') != pair
                or executor.get('type') != 'position_executor'):
            raise MarketReadinessBlocked('uncertain_reservation_scope')
        seen.add(identity)
        amount, price = number(order.get('amount'), positive=True), number(order.get('price'), positive=True)
        if number(executor.get('amount'), positive=True) < amount:
            raise MarketReadinessBlocked('uncertain_reservation_scope')
        base = pair.split('-')[0]
        reservation = context.get('reservation') or {}
        if side == 'SELL':
            cost = number(reservation.get('cash_sell_base_cost'), positive=True)
            if (cost < amount or reservation.get('side') != 'SELL'
                    or number(reservation.get('base')) != amount or number(reservation.get('quote')) != amount * price):
                raise MarketReadinessBlocked('uncertain_reservation_unavailable')
            base_holds[base] = base_holds.get(base, ZERO) + cost
            sell_notional += cost * price
            continue  # Reserve the full debit without crediting unverified proceeds.
        fee = reservation.get('cash_buy_fee') or {}
        try:
            percent = Decimal(str(fee['percent']))
            token = fee['percent_token']
            expected_base, expected_quote = _buy_holds(amount, price, percent, token, base, 'USDT')
            if (type(fee['version']) is not int or fee['version'] != 1 or not percent.is_finite()
                    or abs(percent) >= 1 or token not in (base, 'USDT')
                    or number(fee['base_hold'], positive=True) != expected_base
                    or number(fee['quote_hold'], positive=True) != expected_quote):
                raise ValueError
        except (ArithmeticError, ValueError, KeyError, TypeError):
            raise MarketReadinessBlocked('uncertain_fee_unavailable') from None
        # Subtract even the possible acquired base: it is not spendable proof.
        base_holds[base] = base_holds.get(base, ZERO) + expected_base
        quote_hold += expected_quote
    if quote_hold + sell_notional > number(max_quote, positive=True):
        raise MarketReadinessBlocked('uncertain_reservation_limit')
    return base_holds, quote_hold


def sell_cost(connector, order):
    amount, price = number(order.amount, positive=True), number(order.price, positive=True)
    cost = spot_cash_debit(connector, order.trading_pair, TradeType.SELL, amount, price, order_type=order.order_type)
    return reserved_sell_base(order, cost.total)


def reserved_sell_base(order, cost):
    """Never reduce a committed fee-inclusive reservation while an order can still fill."""
    original = getattr(order, '_cash_sell_reserved_base', None)
    return max(cost, number(original, positive=True)) if original is not None else cost


def _unprepared_peer(owner, connector, order):
    """Only a live local create before its intent can still lack an original fee."""
    if owner is None or owner.lost or getattr(order, '_managed_before_transport', False) is not True:
        return False
    identity = order.client_order_id
    task = owner._submission_order_tasks.get(id(order))
    return (task is not None and not task.done() and identity not in owner.sent_intents
            and identity not in owner.active_intents and connector.in_flight_orders.get(identity) is order
            and getattr(order, '_local_submission_in_progress', False) is True
            and order.is_pending_create and no_ack_or_fill(order))


def retained_sell_debit(connector, order, amount, *, before_send):
    """Keep the original debit. Only a local pre-intent SELL may use current fees."""
    if getattr(order, '_cash_sell_reserved_base', None) is not None:
        return reserved_sell_base(order, amount)
    if not before_send or not _unprepared_peer(active_guard(), connector, order):
        return None
    try:
        return max(amount, sell_cost(connector, order))
    except (MarketReadinessBlocked, ArithmeticError, ValueError, TypeError, AttributeError, LookupError):
        return None


def authorize_cash_sell(connector, order, base_holds, *, now, max_age, owner=None, reserved_sells=None):
    if (connector.name != 'okx' or order.trade_type != TradeType.SELL
            or order.order_type != OrderType.LIMIT_MAKER or not order.trading_pair.endswith('-USDT')
            or order.trading_pair.split('-')[0] in ('', 'USDT')):
        raise MarketReadinessBlocked('uncertain_order_risk_paused')
    base = order.trading_pair.split('-')[0]
    try:
        balance = admission_balance(connector, base, connectors=getattr(owner, 'connectors', None))
        cash = balance.spendable(spot=True, require_cash=True, now=now, max_age=max_age)
    except ValueError:
        raise MarketReadinessBlocked('uncertain_balance_unavailable') from None
    reserved = base_holds.get(base, ZERO)
    tracker = getattr(connector, '_order_tracker', None)
    # A cached terminal SELL may have executed after the balance sample. Its
    # debit must remain reserved until that account observation catches up.
    orders = tracker.all_fillable_orders if tracker is not None else connector.in_flight_orders
    # The map sizes only bound the scan. Recheck each exact object for late
    # exchange evidence, without copying the full rejection history per send.
    proof_limit = len(owner.unsent_rejections) + len(owner.exchange_rejections) if owner is not None else 0
    if len(orders) > MAX_RESIDENT + proof_limit:
        raise MarketReadinessBlocked('uncertain_reservation_limit')
    count = 0
    for identity, resident in orders.items():
        if resident.is_done and has_rejection_proof(owner, resident):
            continue
        count += 1
        if count > MAX_RESIDENT:
            raise MarketReadinessBlocked('uncertain_reservation_limit')
        if (identity != order.client_order_id and resident.trading_pair == order.trading_pair
                and resident.trade_type == TradeType.SELL
                and (not resident.is_done or not balance.covers(
                    resident.last_update_timestamp, getattr(resident, 'last_fill_received_ns', 0)))):
            previous = (reserved_sells or {}).get(identity)
            if (getattr(resident, '_cash_sell_reserved_base', None) is None
                    and (previous is not None or not _unprepared_peer(owner, connector, resident))):
                raise MarketReadinessBlocked('uncertain_fee_unavailable')
            # Reserve the whole native amount, including unacknowledged creates.
            cost = sell_cost(connector, resident)
            if previous and (resident.trading_pair, resident.amount) == previous[:2]:
                # base_holds already covers the original debit. Cover any fee increase.
                cost = max(ZERO, cost - previous[2])
            reserved += cost
    if sell_cost(connector, order) + reserved > cash:
        raise MarketReadinessBlocked('uncertain_base_reserved')
