"""OKX terms shared by the send gate, order events and read-only reconciliation.

Callers decide how much evidence is required (bound partial update, full read
or exact outbound request). A supplied term must agree in every case.
"""
from dataclasses import dataclass
from decimal import Decimal

from hummingbot.core.data_type.common import OrderType, PositionAction, PositionMode

BASE_CURRENCY = 'base_ccy'
MAX_SIGNED_ORDER_LIFETIME_MS = 5000
ORDER_TYPE_MAP = {OrderType.LIMIT: 'limit', OrderType.MARKET: 'market', OrderType.LIMIT_MAKER: 'post_only'}


def valid_native_id(value):
    return isinstance(value, str) and bool(value) and value.strip() == value


def matches_order_identity(row, client_id, exchange_id, *, allow_missing_echo=False):
    native, echo = row.get('ordId'), row.get('clOrdId')
    return (valid_native_id(native) and (exchange_id is None or native == exchange_id)
            and (echo == client_id or allow_missing_echo and bool(exchange_id) and echo in (None, '')))


def instrument_id(pair, perpetual):
    return pair + ('-SWAP' if perpetual else '')


def trading_mode(perpetual):
    return 'cross' if perpetual else 'cash'


def hedge_leg(side, action):
    if side not in ('BUY', 'SELL') or action not in ('OPEN', 'CLOSE'):
        raise ValueError('Invalid hedge effect')
    return 'long' if (side == 'BUY') == (action == 'OPEN') else 'short'


def order_payload(client_id, instrument, trade_type, order_type, price, size, *, perpetual,
                  position_action=PositionAction.NIL, position_mode=None):
    """Build native OKX fields. The caller supplies spot base units or swap contracts."""
    data = dict(clOrdId=client_id, tdMode=trading_mode(perpetual), ordType=ORDER_TYPE_MAP[order_type],
                instId=instrument, side=trade_type.name.lower(), sz=str(size))
    if order_type.is_limit_type():
        data['px'] = str(price) if perpetual else f'{price:f}'
    elif not perpetual:
        data['tgtCcy'] = BASE_CURRENCY
    if perpetual:
        if position_action not in (PositionAction.OPEN, PositionAction.CLOSE):
            raise NotImplementedError
        if position_mode == PositionMode.HEDGE:
            data['posSide'] = hedge_leg(trade_type.name, position_action.value)
        else:
            data['posSide'] = 'net'
            if position_action == PositionAction.CLOSE:
                data['reduceOnly'] = True
    return data


def matches_leg(leg, expected, position_mode):
    if leg == 'net':
        return position_mode != PositionMode.HEDGE
    return (position_mode != PositionMode.ONEWAY and leg in ('long', 'short')
            and (expected is None or leg == expected))


def base_quantity(connector, pair, size, *, perpetual):
    value = Decimal(str(size))
    if not value.is_finite():
        raise ValueError('Invalid OKX quantity')
    return connector._format_size_to_amount(pair, value) if perpetual else value


@dataclass(frozen=True, slots=True)
class OrderTerms:
    client_id: str
    instrument: str
    side: str
    native_type: str
    amount: Decimal
    price: Decimal | None
    perpetual: bool
    leg: str | None = None

    @classmethod
    def tracked(cls, order, *, perpetual, symbol=None):
        leg = None
        if perpetual and order.position in (PositionAction.OPEN, PositionAction.CLOSE):
            leg = hedge_leg(order.trade_type.name, order.position.value)
        return cls(order.client_order_id, instrument_id(order.trading_pair, perpetual) if symbol is None else symbol,
                   order.trade_type.name.lower(), ORDER_TYPE_MAP[order.order_type], order.amount,
                   order.price, perpetual, leg)

    def matches_identity(self, row, exchange_id):
        return matches_order_identity(row, self.client_id, exchange_id)

    def required_terms(self):
        fields = ('instId', 'side', 'ordType', 'sz')
        if self.native_type != 'market':
            return (*fields, 'px')
        return fields if self.perpetual else (*fields, 'tgtCcy')

    def differences(self, row, size, *, sparse=False, require_mode=False, position_mode=PositionMode.HEDGE,
                    require_leg=True):
        """Return discrepancies in base units, retaining both values for admin reports."""
        differences = {}

        def compare(field, expected, actual):
            if expected != actual:
                differences[field] = (expected, actual)

        for field, value in (('instId', self.instrument), ('side', self.side), ('ordType', self.native_type)):
            if not sparse or field in row:
                compare(field, value, row.get(field))
        if require_mode or 'tdMode' in row:
            compare('tdMode', trading_mode(self.perpetual), row.get('tdMode'))
        # A cash update can include a placeholder posSide. It is not a swap leg.
        if self.perpetual and ('posSide' in row or require_leg and not sparse):
            if not matches_leg(row.get('posSide'), self.leg, position_mode):
                differences['posSide'] = (self.leg, row.get('posSide'))
        if not sparse or 'sz' in row:
            compare('sz', self.amount, size)
        if self.native_type != 'market':
            if not sparse or 'px' in row:
                compare('px', self.price, Decimal(str(row.get('px'))))
        elif not self.perpetual and (not sparse or 'tgtCcy' in row):
            compare('tgtCcy', BASE_CURRENCY, row.get('tgtCcy'))
        return differences

    def matches_request(self, connector, pair, data):
        """An outbound request cannot introduce an extra effect such as an attached algo."""
        fields = {'clOrdId', 'tdMode', *self.required_terms()}
        if self.perpetual:
            if self.leg is None:
                return False
            fields.add('posSide')
        if self.native_type != 'market' and (self.price is None or not self.price.is_finite() or self.price <= 0):
            return False
        if (set(data) != fields or data['clOrdId'] != self.client_id
                or not self.amount.is_finite() or self.amount <= 0):
            return False
        try:
            size = base_quantity(connector, pair, data['sz'], perpetual=self.perpetual)
            return not self.differences(data, size, require_mode=True)
        except (TypeError, ValueError, ArithmeticError):
            return False
