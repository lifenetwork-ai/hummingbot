# Spot inventory skew and a bounded minimum quote

**Scope.** Diagnose a missing Spot side and distinguish a proven inventory
restriction from a loss of coverage. The extra order mode below is a design
proposal. This release adds no new trading permission or configuration key.

## 1. Measurement and acceptance

- [x] Use the same proposal for the reason, whole-side allocation after skew,
  evaluated order price and lot-rounded minimum. Keep the cheapest evaluated
  minimum for the side. No new exchange or database reads.
- [x] Verify the original level could fund the minimum for BUY and SELL.
  Reject invalid sizing evidence. Treat an already undersized baseline as
  `order_size_rejected`.
- [x] For a below-minimum wait, require a fresh, admitted Spot observation,
  an empty side, zero proposals, zero pending creates and cancels, only the
  matching reason and a positive budget strictly below the smallest evaluated
  minimum. Require independent evidence for the opposite side. Keep partial
  ladders and pending orders in the normal coverage calculation.
- [x] Exercise the 48% and 52% boundaries, including the immediately adjacent
  values below. Preserve unknown transition time and elapsed two-sided time.
- [x] Display the same evidence in status, liquidity and the missing-side
  warning. Omit stale, unavailable and legacy measurements.

| Base share | Side | Expected result in the boundary test |
| --- | --- | --- |
| 47.999%, 48% | SELL | Lower bound suppresses SELL, zero budget |
| 48.001% | SELL | Below minimum when a transfer would strand BUY |
| 51.999% | BUY | Below minimum, no transfer from SELL |
| 52%, 52.001% | BUY | Upper bound suppresses BUY, zero budget |

The test uses a 50% target and 2 percentage point half-width. These values
belong to the fixture. Use each session's effective range in production.
The existing controller may already consolidate a side or fund a minimum
SELL from residual BUY allocation. A working order remains working even when
one of the other levels is too small.

## 2. Proposed minimum order mode

- [x] Specify an opt-in policy, risk limits, reservation lifetime and rollback.

Keep the current path as the default. The proposed mode applies to managed
OKX Spot with percentage bands. It can add at most one minimum post-only
order for the account and pair when the ordinary path produced no order for
that side. It never runs on Perpetual, during bootstrap, or as a substitute
for ordinary same-side consolidation.

| Proposed policy input | Meaning |
| --- | --- |
| `mode` | `off` by default, then `shadow` for measurements, then explicit `enabled` |
| `max_order_quote` | Absolute ceiling for the full minimum order including a fee reserve |
| `max_extra_quote_per_hour` | Rolling 3,600 s cap on additional allocation across both sides, including outstanding reservations |
| `inventory_buffer_pct` | Nonnegative fraction of portfolio value to keep inside both effective edges, strictly less than the half-width |

Require explicit, finite, positive quote caps for shadow or enabled mode.
Missing policy on a historical session means off. Pin the policy to the
session. Keep the same account and pair ledger through profile changes,
restarts and session switches. An environment or account mismatch blocks use.

### Decision and order lifecycle

1. Use the controller's admitted cash, reservations, book, fees, trading rules
   and profile snapshot. Require a genuine skew shortfall, an otherwise valid
   original level and no same-side working, queued, cancelling, lost or uncertain
   order. Do not derive trading permission from a dashboard or coverage sample.
2. Select one passive tick via the existing maker path. For lot increment
   `L` and price `P`, use the controller's minimum quantity
   `L × ceil(max(1, min_size / L, min_notional / (P × L)))`. Recheck quantization,
   price limits and maximum size. Never exceed the original level allocation.
3. Express the full worst-case cost including fees in quote currency. Reserve
   `max(0, cost - available_side_budget)` against the hourly extra cap. The
   full order must fit uncommitted campaign allocation, the per-order cap,
   available cash and all existing balance, exposure, outflow and guard limits.
   Do not cancel or shrink a funded peer to obtain room.
4. Require the current inventory fraction and both projected extremes after
   fills to lie strictly inside the buffered band. For each extreme include
   the candidate and all outstanding risk that moves inventory toward that
   edge. Ignore offsetting fills. Include fee asset and worst-case fee.
   Revalue base and quote at the same verified mark. Reject unknown inputs,
   nonpositive portfolio value and equality with either buffered edge.
5. Share one planner across proposal, queued preparation and final send
   revalidation. In the intent transaction reserve the additional risk once
   under the owner fence, keyed by client order ID. Recheck limits before
   transport. A late ACK, pending cancellation or timeout retains its reservation.
   Apply fills idempotently, moving the filled share into rolling usage.
   Release the unused share only on durable terminal proof, including a
   verified unsent outcome. Recovery reconstructs the ledger before admission.
6. If the buffer, funding or policy no longer holds, stop creating extra
   orders and withdraw only the extra order through normal cancellation.
   Preserve its reservation until verified. Stop and HALT always take precedence.

### Verification before implementation can be enabled

- [ ] Test proposal, preparation and send with inputs just inside, on and
  outside each edge, including a minimum fill that would cross the edge.
- [ ] Test exact cap equality, one lot over, quote and base fees, unavailable
  valuation, simultaneous fills and late cancel ACKs on BUY and SELL.
- [ ] Prove ownership fencing, duplicate suppression and rolling cap conservation
  after crashes, retries and changes of profile using PostgreSQL and offline E2E.
- [ ] Compare shadow decisions with the default on identical replay. Record
  minimum eligibility, blocked reasons, extra risk used, elapsed two-sided
  coverage and eligible coverage separately. Shadow must emit zero orders.
- [ ] Review caps before enabling on Demo. Roll back to off on any unreserved
  order, duplicate, cap breach or unexplained inventory change. Live activation
  requires a separate explicit decision.
