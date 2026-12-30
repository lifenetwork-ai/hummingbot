"""Decision-local observations shared across synchronous quote and order checks."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

_admission = ContextVar("order_admission", default=None)


@dataclass(frozen=True, slots=True, repr=False, eq=False)
class SpotReceipt:
    """One receiving currency with unchanged principal during an allocation dispute."""
    connector: object
    asset: str
    dispute: object

    def matches(self, other):
        return (other is not None and self.connector is other.connector
                and self.asset == other.asset and self.dispute is other.dispute)


@dataclass(slots=True)
class AdmissionSnapshot:
    """Observations only. A decision is never cached or shared across gates."""
    order: object = None
    controllers: tuple | None = None
    reductions: dict = field(default_factory=dict)
    dispatch: bool = False
    pending_handoffs: set[str] | None = None
    balances: dict | None = field(default_factory=dict)
    spot_fees: dict | None = field(default_factory=dict)
    spot_receipt: SpotReceipt | None = None

    def controllers_for(self, load):
        if self.controllers is None:
            self.controllers = tuple(load())
        return self.controllers

    def resolve(self, load, connector, pair):
        return next((value for value in self.controllers_for(load)
                     if (value.config.connector_name, value.config.trading_pair) == (connector.name, pair)), None)

    def reduction_for(self, controller):
        key = controller.config.id
        if key not in self.reductions:
            self.reductions[key] = controller._reduction_runtime()
        return self.reductions[key]


@contextmanager
def admission_snapshot(order=None, *, dispatch=False):
    """Share a synchronous proposal's reads. Each native order gate always starts fresh."""
    current = _admission.get()
    if order is None and not dispatch and current is not None and current.balances is not None:
        yield current
        return
    scope = AdmissionSnapshot(order, dispatch=dispatch)
    token = _admission.set(scope)
    try:
        yield scope
    finally:
        # A task created during a callback may have inherited the context.
        # Never let it retain a previous decision's observations.
        scope.order = None
        scope.controllers = None
        scope.reductions.clear()
        scope.pending_handoffs = None
        scope.balances = None
        scope.spot_fees = None
        scope.spot_receipt = None
        _admission.reset(token)


def receiving_asset(connector):
    """The native gate can use this asset for inventory only, never for spending."""
    scope = _admission.get()
    if scope is not None and scope.spot_receipt is not None and scope.spot_receipt.connector is connector:
        return scope.spot_receipt.asset
    return None


def current_dispatch_order():
    """Only this exact order is still local inside the synchronous post-marker gate."""
    scope = _admission.get()
    return scope.order if scope is not None and scope.dispatch else None


def admission_observations(order):
    scope = _admission.get()
    return scope if scope is not None and scope.balances is not None and scope.order is order else AdmissionSnapshot(order)


def current_balance_samples():
    scope = _admission.get()
    return scope.balances if scope is not None else None


def spot_maker_fee(connector, base, quote, order_type, side, amount, price):
    """Reuse only an exact fee observation within one synchronous gate."""
    scope = _admission.get()
    samples = scope.spot_fees if scope is not None else None
    key = (id(connector), base, quote, order_type, side, amount, price)
    if samples is not None and key in samples:
        return samples[key]
    fee = connector.get_fee(base, quote, order_type, side, amount, price, is_maker=True)
    if samples is not None:
        samples[key] = fee
    return fee
