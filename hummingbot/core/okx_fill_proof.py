"""Validation shared by signed order proofs and read-only ledger comparisons."""
from decimal import Decimal

from hummingbot.connector.okx_account_observations import venue_update_ms
from hummingbot.connector.okx_order_status import matches_order_market, matches_tracked_order, valid_fill_price


class FillProofError(ValueError):
    """An execution cannot be attributed to this order with valid economics."""


class FillLimitViolation(FillProofError):
    """All fields can be compared, but the execution crossed the order limit."""


def validate_fill(order, raw, *, perpetual, position_side=None):
    """Check the original OKX units before any contract or fee conversion."""
    if (not order.exchange_order_id or not matches_tracked_order(raw, order)
            or not matches_order_market(raw, order, instrument_suffix='-SWAP' if perpetual else '')
            or perpetual and raw.get('posSide') != position_side or not raw.get('tradeId')):
        raise FillProofError('recovery_fill_identity_mismatch')
    try:
        fee = Decimal(str(raw.get('fee')))
    except ArithmeticError:
        raise FillProofError('recovery_fill_fee_invalid') from None
    if not raw.get('feeCcy') or not fee.is_finite():
        raise FillProofError('recovery_fill_fee_invalid')
    try:
        size, price = Decimal(str(raw.get('fillSz'))), Decimal(str(raw.get('fillPx')))
    except ArithmeticError:
        raise FillProofError('recovery_fill_values_invalid') from None
    field = 'ts' if raw.get('fillTime') in (None, '', '0', 0) else 'fillTime'
    timestamp = venue_update_ms(raw, field)
    if timestamp is None or not size.is_finite() or size <= 0 or not price.is_finite() or price <= 0:
        raise FillProofError('recovery_fill_values_invalid')
    if not valid_fill_price(order, price):
        raise FillLimitViolation('recovery_fill_values_invalid')
    return timestamp


def verified_trade(connector, order, raw, *, position_side=None):
    perpetual = connector.name == 'okx_perpetual'
    validate_fill(order, raw, perpetual=perpetual, position_side=position_side)
    try:
        trade = (connector._parse_trade_update(raw, order) if perpetual
                 else connector._trade_update_from_fill(order, raw))
    except (KeyError, ValueError, TypeError, ArithmeticError):
        raise FillProofError('recovery_fill_values_invalid') from None
    if not trade.fill_base_amount.is_finite() or trade.fill_base_amount <= 0:
        raise FillProofError('recovery_fill_values_invalid')
    return trade
