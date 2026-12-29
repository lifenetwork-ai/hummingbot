"""Bounded rolling projection of committed recorder fills and pending BUY risk."""
import heapq
import json
from collections import deque
from copy import deepcopy
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal, localcontext
from typing import Dict

from pydantic import BaseModel, ConfigDict, Field

ZERO = Decimal("0")
MAX_FILLS = 250000
MAX_RESERVATIONS = 256
MAX_ORDER_FILLS = 10000
ADVANCE_BATCH = 512


class SpotOutflowTerms(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    window_seconds: int = Field(gt=0, le=604800, strict=True)
    max_net_outflow_quote: Decimal = Field(gt=0, allow_inf_nan=False)
    fee_allowance_rate: Decimal = Field(ge=0, le=1, allow_inf_nan=False)


class SpotOutflowConfig(SpotOutflowTerms):
    buy_limit_enabled: bool = Field(
        default_factory=lambda: True, strict=True,
        description="Initial rolling USDT BUY limit and pacing. Omitted on legacy enabled policies. Existing accounts keep the saved switch.")


class SpotOutflowPolicy(SpotOutflowTerms):
    trading_pair: str = Field(pattern=r"^[A-Z0-9][A-Z0-9._]*-USDT$")


@dataclass
class Reservation:
    amount: Decimal
    price: Decimal
    flat_fee: Decimal
    committed: Decimal = ZERO
    seen: set = field(default_factory=set)
    terminal_amount: Decimal = None


def checkpoint_buy_limit_enabled(checkpoint):
    """Pinned catalogues and checkpoints predating the switch always enforce the bound ceiling."""
    enabled = checkpoint.get("buy_limit_enabled", True)
    if type(enabled) is not bool:
        raise ValueError("Invalid Spot BUY limit switch")
    return enabled


class SpotOutflowProjection:
    def __init__(self, config, pair, *, coverage_start_ms, pacing_slices=1):
        if type(pacing_slices) is not int or not 1 <= pacing_slices <= 24:
            raise ValueError("Invalid Spot BUY pacing slices")
        self.pacing_window_ms = self.pacing_limit = None
        self.pacing_expiry = []
        self.pacing_net = ZERO
        if config.buy_limit_enabled and pacing_slices > 1:
            self.pacing_window_ms = (config.window_seconds * 1000 + pacing_slices - 1) // pacing_slices
            self.pacing_limit = config.max_net_outflow_quote / pacing_slices
        self.config, self.pair = config, pair
        self.coverage_start_ms = coverage_start_ms
        self.now_ms = 0
        self.entries, self.future, self.expiry = {}, [], []
        self.pending_fills = deque()
        self._latest_expiry_ms = 0
        self.reservations: Dict[str, Reservation] = {}
        self.net = ZERO
        self.future_risk = ZERO
        # Gross positive future cash by order. Its live reservation covers the
        # whole order once, including one flat allowance, not once per fill.
        self.future_costs = {}
        self.fees = {}
        self.failure = None
        self.invalid = set()
        self.clock_failure = False

    def catching_up(self):
        return bool(self.pending_fills or self._due_work())

    def _due_work(self):
        return ((self.future and self.future[0][0] < self.now_ms)
                or (self.pacing_expiry and self.pacing_expiry[0][0] < self.now_ms - self.pacing_window_ms)
                or (self.expiry and self.expiry[0][0] < self.now_ms - self.config.window_seconds * 1000))

    def advance(self, now_ms, *, max_work=None):
        if max_work is not None and (type(max_work) is not int or max_work <= 0):
            raise ValueError('Clock advance work budget must be a positive integer')
        self.clock_failure = not isinstance(now_ms, int) or now_ms < self.now_ms
        if self.clock_failure:
            return
        self.now_ms = now_ms
        start = now_ms - self.config.window_seconds * 1000
        work, limit = 0, max_work if max_work is not None else float('inf')
        while self.future and self.future[0][0] < now_ms and work < limit:
            stamp, key = heapq.heappop(self.future)
            work += 1
            value = self.entries.get(key)
            if value is None:
                continue
            cost = max(ZERO, Decimal(value[2])) if value[2] is not None else ZERO
            self.future_risk -= cost
            remaining = self.future_costs.get(key[1], ZERO) - cost
            if remaining:
                self.future_costs[key[1]] = remaining
            else:
                self.future_costs.pop(key[1], None)
            reservation = self.reservations.get(key[1])
            if reservation is not None and key not in reservation.seen:
                self._commit_quantity(reservation, key, Decimal(value[1]))
            if stamp >= start:
                self._activate(key, value)
            else:
                self.invalid.discard(key)
                self.entries.pop(key, None)
        if not self.future:
            self.future_risk = ZERO
            self.future_costs.clear()
        # Drain the short window first while its entries are still in the shared ledger.
        while self.pacing_expiry and self.pacing_expiry[0][0] < now_ms - self.pacing_window_ms and work < limit:
            _, key = heapq.heappop(self.pacing_expiry)
            work += 1
            self.pacing_net -= Decimal(self.entries[key][2] or '0')
        if not self.pacing_expiry:
            self.pacing_net = ZERO
        if max_work is None and len(self.expiry) >= 1024 and self._latest_expiry_ms < start:
            # All entries in this heap are due. Sorting once preserves exactly
            # the heappop order (including Decimal arithmetic) without repeated
            # heap repair during a large same-time expiry. Future risk is separate.
            self.expiry.sort()
            expired, self.expiry = self.expiry, []
            for _, key in expired:
                value = self.entries.pop(key, None)
                if value is not None:
                    self._apply(value, -1)
                    self.invalid.discard(key)
        else:
            while self.expiry and self.expiry[0][0] < start and work < limit:
                _, key = heapq.heappop(self.expiry)
                work += 1
                value = self.entries.pop(key, None)
                if value is not None:
                    self._apply(value, -1)
                    self.invalid.discard(key)
        if not self.expiry:
            self._latest_expiry_ms = 0
        # Committed arrivals cannot reorder Decimal arithmetic across a clock
        # catch-up. Replay detached fills only after all due heap work is done.
        while self.pending_fills and not self._due_work() and work < limit:
            try:
                self._add_fill(self.pending_fills.popleft())
            except (ValueError, TypeError, KeyError, ArithmeticError):
                # Match the owner's synchronous committed-fill boundary: bad
                # data blocks BUY without escaping through the service loop.
                self.failure = 'spot_outflow_fill_invalid'
            work += 1
        if self.catching_up():
            return
        for key, reservation in list(self.reservations.items()):
            if reservation.terminal_amount is not None and reservation.committed >= reservation.terminal_amount:
                del self.reservations[key]

    def _activate(self, key, value):
        stamp = value[0]
        self._apply(value, 1)
        heapq.heappush(self.expiry, (stamp, key))
        self._latest_expiry_ms = max(self._latest_expiry_ms, stamp)
        if self.pacing_window_ms and stamp >= self.now_ms - self.pacing_window_ms:
            self.pacing_net += Decimal(value[2] or '0')
            heapq.heappush(self.pacing_expiry, (stamp, key))

    def _apply(self, value, direction):
        _, _, cash, fees, _ = value
        if cash is not None:
            self.net += Decimal(cash) * direction
            for token, amount in fees:
                self.fees[token] = self.fees.get(token, ZERO) + Decimal(amount) * direction

    def _commit_quantity(self, reservation, key, amount):
        if len(reservation.seen) >= MAX_ORDER_FILLS:
            self.failure = "spot_outflow_order_fill_limit"
            return
        reservation.seen.add(key)
        reservation.committed += amount

    def add_fill(self, row):
        if row["market"] != "okx" or row["symbol"] != self.pair:
            return
        if self.catching_up():
            if len(self.entries) + len(self.pending_fills) >= MAX_FILLS:
                self.failure = 'spot_outflow_projection_limit'
            else:
                self.pending_fills.append(deepcopy(row))
            return
        self._add_fill(row)
        self.advance(self.now_ms, max_work=ADVANCE_BATCH)

    def _add_fill(self, row):
        if row["market"] != "okx" or row["symbol"] != self.pair:
            return
        key = (row["market"], row["order_id"], row["exchange_trade_id"])
        stamp, amount, price = int(row["timestamp"]), Decimal(row["amount"]), Decimal(row["price"])
        if (stamp < 0 or not amount.is_finite() or amount <= 0 or not price.is_finite() or price <= 0
                or row["trade_type"] not in ("BUY", "SELL")):
            self.failure = "spot_outflow_fill_invalid"
            return
        cash, fees = None, {}
        try:
            original = row["trade_fee"]
            # OKX actual fees are flat amounts. A percentage is an estimate,
            # not an identified original-currency payment (same as reconciliation).
            if Decimal(str(original["percent"])) != 0:
                raise ValueError("Actual fee amount is unavailable")
            for fee in original["flat_fees"]:
                token, cost = fee["token"], Decimal(str(fee["amount"]))
                if not token or not cost.is_finite():
                    raise ValueError("Invalid original fee")
                fees[token] = fees.get(token, ZERO) + cost
            cash = price * amount * (1 if row["trade_type"] == "BUY" else -1) + fees.pop("USDT", ZERO)
        except (KeyError, ValueError, TypeError, ArithmeticError):
            pass
        if key in self.entries:
            old_stamp, old_amount, old_cash, old_fees, (old_price, old_side, old_payload) = self.entries[key]
            # Compare decoded values, preserving Decimal numeric equality (even
            # with different quantum) and normal JSON object/list equality.
            if (old_stamp != stamp or Decimal(old_amount) != amount
                    or (None if old_cash is None else Decimal(old_cash)) != cash
                    or {token: Decimal(cost) for token, cost in old_fees} != fees
                    or Decimal(old_price) != price or old_side != row["trade_type"]
                    or json.loads(old_payload) != row["trade_fee"]):
                self.failure = "spot_outflow_fill_conflict"
            return
        reservation = self.reservations.get(row["order_id"])
        if reservation is not None and key in reservation.seen:
            return
        if stamp < self.now_ms:
            if reservation is not None:
                self._commit_quantity(reservation, key, amount)
            if stamp < self.now_ms - self.config.window_seconds * 1000:
                return
        if len(self.entries) >= MAX_FILLS:
            self.failure = "spot_outflow_projection_limit"
            return
        # Exact text avoids retaining a large graph of GC-tracked Decimals and
        # mutable fee JSON for the entire rolling window. Decode only when a
        # fill is applied, expires or is replayed; arithmetic remains Decimal.
        # Snapshot the original JSON rather than retaining the caller's object.
        value = (stamp, str(amount), None if cash is None else str(cash),
                 tuple((token, str(cost)) for token, cost in fees.items()),
                 (str(price), row["trade_type"], json.dumps(row["trade_fee"], separators=(",", ":"))))
        self.entries[key] = value
        if cash is None:
            self.invalid.add(key)
        if stamp < self.now_ms:
            self._activate(key, value)
        else:
            cost = max(ZERO, cash or ZERO)
            if cost:
                self.future_costs[key[1]] = self.future_costs.get(key[1], ZERO) + cost
                self.future_risk += cost
            heapq.heappush(self.future, (stamp, key))

    def reason(self):
        if self.failure:
            return self.failure
        if self.clock_failure:
            return "spot_outflow_clock_unavailable"
        if self.catching_up():
            return 'spot_outflow_projection_catching_up'
        if self.invalid:
            return "spot_outflow_fee_unavailable"
        if self.now_ms - self.coverage_start_ms < self.config.window_seconds * 1000:
            return "spot_outflow_legacy_window_uncovered"
        return None

    def required_quote(self, amount, price, flat_fee):
        """Use the same allowance for proposed, local and committed BUYs."""
        return amount * price * (1 + self.config.fee_allowance_rate) + flat_fee

    def funded_notional(self, remaining, flat_fee):
        """Invert required_quote for sizing only. Reprice the rounded order before admission."""
        with localcontext() as context:
            context.rounding = ROUND_DOWN
            return max(ZERO, remaining - flat_fee) / (1 + self.config.fee_allowance_rate)

    def reserved(self):
        return self.future_risk + sum((
            max(ZERO, self.required_quote(max(ZERO, item.amount - item.committed), item.price, item.flat_fee)
                - self.future_costs.get(identity, ZERO))
            for identity, item in self.reservations.items()), ZERO)

    def _capacity(self, net, paced):
        # SELL proceeds offset spend in their own window, never increase either cap.
        room = self.config.max_net_outflow_quote - max(ZERO, net)
        if self.pacing_limit is not None:
            room = min(room, self.pacing_limit - max(ZERO, paced))
        return room

    def available_quote(self):
        if not self.config.buy_limit_enabled:
            return None
        return self._capacity(self.net, self.pacing_net) - self.reserved()

    def next_buy_at_ms(self, required):
        """First expiry covering this example with unchanged reservations and no new fills.

        Walk the two heaps without copying the ledger. A tie must be fully resolved,
        including expiring SELL credits. Omit the estimate if the work budget runs out.
        """
        if not self.config.buy_limit_enabled or self.reason() or self.future or required <= ZERO:
            return None
        target = self.reserved() + required
        net, paced = self.net, self.pacing_net
        if self._capacity(net, paced) >= target or self._capacity(ZERO, ZERO) < target:
            return None
        windows = ((self.expiry, self.config.window_seconds * 1000), (self.pacing_expiry, self.pacing_window_ms))
        frontier = []

        def visit(window, index):
            heap, width = windows[window]
            if index < len(heap):
                stamp, key = heap[index]
                heapq.heappush(frontier, (stamp + width + 1, window, key, index))

        visit(0, 0)
        visit(1, 0)
        for _ in range(ADVANCE_BATCH):
            if not frontier:
                break
            expires, window, key, index = heapq.heappop(frontier)
            cash = Decimal(self.entries[key][2])
            if window:
                paced -= cash
            else:
                net -= cash
            visit(window, 2 * index + 1)
            visit(window, 2 * index + 2)
            if (not frontier or frontier[0][0] != expires) and self._capacity(net, paced) >= target:
                return expires
        return None

    def covered_reservation(self, additional=ZERO):
        """Check the cap and return the cost from the same pass over the holds."""
        reserved = self.reserved()
        if not self.config.buy_limit_enabled or reserved + additional <= self._capacity(self.net, self.pacing_net):
            return reserved + additional
        return None

    def within_limit(self, additional=ZERO):
        return self.covered_reservation(additional) is not None

    def reserve(self, order, flat_fee=ZERO):
        if self.reason():
            return False
        amount, price, flat_fee = Decimal(order.amount), Decimal(order.price), Decimal(flat_fee)
        if any(not value.is_finite() or value <= 0 for value in (amount, price)) or not flat_fee.is_finite() or flat_fee < 0:
            return False
        existing = self.reservations.get(order.client_order_id)
        if existing is not None:
            return ((existing.amount, existing.price, existing.flat_fee) == (amount, price, flat_fee)
                    and self.within_limit())
        cost = self.required_quote(amount, price, flat_fee)
        if len(self.reservations) >= MAX_RESERVATIONS or not self.within_limit(cost):
            return False
        self.reservations[order.client_order_id] = Reservation(amount, price, flat_fee)
        return True

    def confirm_terminal(self, order_id, committed_amount):
        item = self.reservations.get(order_id)
        if item is not None:
            if not committed_amount.is_finite() or not ZERO <= committed_amount <= item.amount:
                raise ValueError("Terminal quantity is invalid")
            item.terminal_amount = committed_amount
            self.advance(self.now_ms, max_work=ADVANCE_BATCH)

    def release_unsent(self, order_id):
        self.reservations.pop(order_id, None)

    def status(self):
        reason = self.reason()
        reserved = None if self.catching_up() else self.reserved()
        return dict(ready=reason is None, reason_code=reason,
                    recorded_net_outflow_quote=None if reason else self.net,
                    reserved_quote=reserved,
                    remaining_quote=None if reason or not self.config.buy_limit_enabled else max(
                        ZERO, self._capacity(self.net, self.pacing_net) - reserved),
                    pacing_window_ms=self.pacing_window_ms, pacing_limit_quote=self.pacing_limit,
                    non_usdt_fees={token: value for token, value in self.fees.items() if value},
                    window_start_ms=max(0, self.now_ms - self.config.window_seconds * 1000), window_end_ms=self.now_ms,
                    coverage_start_ms=self.coverage_start_ms, fill_count=len(self.entries))
