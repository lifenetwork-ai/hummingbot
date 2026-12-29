# LIFE-USDT on OKX Spot — listing implementation plan and checklist

2026-12-29 · Proposed · Baseline `dev` at `ec76e73f3` · Live launch pending

**Goal.** Provide bounded, post-only liquidity on LIFE-USDT after continuous
trading opens. Handle an empty book without using our own orders as a price
reference. Keep Stop, cancellation and reconciliation available through a
listing delay, loss of market data or an interrupted order.

**Proposed first launch.** One dedicated OKX Spot account, one managed
PostgreSQL owner, fixed `sideways`, explicit finite session and manual Start.
Exclude auction participation, Perpetual, borrowing, Random, automatic first
Start and automatic budget increases. Review any expansion separately.
This plan does not authorize deployment, funding or Live orders.

## What exists and what is missing

| Area | Evidence at the baseline | Work still needed |
| --- | --- | --- |
| Instrument | The [OKX filter](../../hummingbot/connector/exchange/okx/okx_utils.py) accepted synthetic `live` auction and pre-quote rows 90 seconds before continuous trading | Distinguish a discoverable symbol from permission to send |
| Catalogue | The [bundled LIFE example](../../deploy/cloudrun/conf/life_mm_profiles.yaml) has two levels per side, disabled quote guards and no drawdown or outflow limits. The [Demo preset](../../deploy/cloudrun/demo/life_mm_profiles.yaml) trades BTC | Package and verify a separate LIFE launch configuration |
| Empty book | [Listing bootstrap](../life-mm-controls.md#listing-bootstrap) already limits the opening episode, persists qualification and fences queued orders | Test Spot alone under real instrument constraints and a changed opening schedule |
| Balances and orders | [Wallet admission](MM_OKX_WALLET_ADMISSION_TDD_PLAN.md) separates holding existing orders from sending new ones | Validate LIFE precision, fees, inventory, delayed balances and recovery on the candidate image |

At 08:14 UTC on 2026-12-29, the [public LIFE-USDT lookup](https://www.okx.com/api/v5/public/instruments?instType=SPOT&instId=LIFE-USDT)
returned `51001` on `www.okx.com`. The SPOT list contained no LIFE base
asset. Repeat discovery on the actual account site. Never infer a listing
date, contract identity or tick size from this observation.

Baseline checks passed locally for 25 controller and instrument tests,
16 PostgreSQL bootstrap cases and the packaged `listing-bootstrap` scenario
on image `sha256:abeac404d8cd…`. That scenario uses synthetic LIFE books
in `both` mode. The checklist below covers new work on the launch candidate.

## Decisions before release

Record the following in a reviewed release record under `reports/release/`.
A missing decision keeps Live Start blocked. Keep credentials, balances
that identify the account and private API responses out of version control.

| Owner | Inputs to confirm | When |
| --- | --- | --- |
| Token team and operations | Official token identity and network, venue announcement, site, account scope, instrument ID, opening method and UTC schedule | At announcement and again at opening |
| Risk owner | Source and validity period of the initial price, absolute band, maximum anchor deviation, inventory ceiling, approved LIFE and USDT allocations | Before building the candidate |
| Risk owner | Bootstrap budget and duration, normal allocation, level weights, fee allowance, rolling outflow window and cap, drawdown limits, maximum session duration and loss response | Before rehearsal |
| Engineering | Freshness and clock error limits, market qualification depth, spread and dwell, data outage policy, candidate and rollback image digests, catalogue hash | Before rehearsal |
| Operator | Named launch and Stop operators, alert destination, allowed observation window, stop criteria and escalation path | Before first Live Start |

## Phase 1 — Enforce the continuous trading boundary · P0

Implement before the symbol appears. Use a fake exchange clock in tests.
[OKX documents](https://www.okx.com/docs-v5/en/#public-data-rest-api-get-instruments)
that `listTime` can start an auction or pre-quote and `contTdSwTime` marks
the switch to continuous trading. The instrument can already be `live`.

- [ ] **Red.** Extend [instrument eligibility tests](../../test/hummingbot/connector/exchange/okx/test_okx_instrument_eligibility.py)
  with both early-`live` reproductions. Test one millisecond before, at
  and after the switch, stale reads, missing fields, schedule changes and
  an ordinary mature Spot instrument with no switch timestamp.
- [ ] **Green.** Parse one immutable instrument observation in the
  [Spot connector](../../hummingbot/connector/exchange/okx/okx_exchange.py).
  Include site, pair, state, opening method, timestamps, rule version,
  `tickSz`, `lotSz`, `minSz`, applicable size limits and observation age.
  Use synchronized exchange time with a conservative uncertainty bound.
- [ ] Apply the decision table below in one shared evaluator. Keep symbol
  discovery and market data available while order admission is blocked.
  Refresh on schedule changes and near the boundary using the existing
  throttler. Discard older responses that complete after a newer observation.
- [ ] Reuse the evaluator in preflight, session admission, proposal and
  [owner authorization](../../hummingbot/core/bot_ownership.py) before
  intent and at final dispatch after throttling. Recheck after each wait.
  Invalidate stale queued prices and sizes. Keep network I/O off the
  synchronous decision path. Do not consume bootstrap time while pre-open.
- [ ] Test a rule change after intent persistence and after the send marker.
  Prove unsent orders durably or preserve uncertainty. Never blindly resend.
  Verify that cancel, fill readback and Stop stay available.

| Observation | New LIFE orders | Required action |
| --- | --- | --- |
| Missing or wrong instrument, disabled account access, suspended, pre-open or unknown state | Block | Refresh authoritative evidence |
| Auction or pre-quote with unknown, contradictory or future switch time | Block | Wait for a valid schedule and a fresh observation at or after the switch |
| Fixed opening with no separate switch time | Block until the confirmed listing time | Recheck state, clock, book and trading rules |
| Schedule moves, rules change, clock becomes unreliable or evidence expires | Block | Reprice and revalidate. Withdraw unsafe working quotes and reconcile |
| Confirmed continuous trading with matching fresh rules | Evaluate ordinary gates | All account, price, risk, ownership and session checks still apply |

**Exit.** The mock exchange records zero early or stale order POSTs across
Start, restart, takeover, delayed reads and queued sends. Existing Demo,
other Spot pairs and Perpetual retain their established behavior.

## Phase 2 — Build a bounded LIFE catalogue · P0

- [ ] **Red.** Reject the bundled example, the BTC preset, a wrong market,
  missing limits, an expired anchor and configurations that permit an
  unapproved switch or unlimited first session under the launch policy.
- [ ] **Green.** Add a separately selected Live catalogue and validate the
  effective settings with [MMProfilesConfig](../../hummingbot/client/config/mm_profiles.py).
  Keep existing Demo defaults intact. Restrict Start and Switch server-side
  to the reviewed Spot profile and duration. Verify the packaged catalogue
  hash via `/api/v1/admin/profiles` against the release record.
- [ ] Require active global and controller drawdown, Spot outflow with fees,
  inventory and price bounds, quote guards and a documented fee floor.
  Specify behavior when candles, fees or valuation marks are unavailable.
  Do not rely on a new token already having enough candle history.
- [ ] Choose strict quoting if a usable external book is required. Allow
  `bootstrap_then_market` only with an approved `initial_anchor` and all
  six [bootstrap settings](../life-mm-controls.md#bootstrap-configuration).
  Forbid silent fallback from strict to bootstrap. Keep the pilot's
  `total_amount_quote` equal to its approved `bootstrap.max_quote` when
  using bootstrap. Test that qualification cannot increase the allocation.
- [ ] Exercise the real [controller](../../controllers/market_making/life_mm.py)
  sizing and fee calculations for one through ten levels per side.
  Quantize prices and sizes, check duplicate ticks, crossing, minimums
  and limits. Report viable levels and total debit per side. Require an
  explicitly reviewed smaller ladder if the requested one cannot fit.
- [ ] Prove aggregate BUY cost including fees fits available USDT, inventory
  headroom and rolling outflow. Prove SELL debits fit available LIFE.
  Include existing, pending, canceling and uncertain obligations exactly once.
  Treat bootstrap allocation as a shared total across both sides. Test the
  neutral inventory-skew fallback before outside valuation is available.

**Exit.** The candidate produces a reproducible ladder and worst-case
all-BUY and all-SELL exposure within approved limits. A smaller test
allocation never automatically increases when the book qualifies.

## Phase 3 — Expose a read-only preflight · P0

- [ ] **Red.** Prove inspection cannot start a session, bind a bootstrap
  episode, write an intent, call an order endpoint or clear a HALT.
  Cover timeouts, missing permissions, stale owner and a changed catalogue.
- [ ] **Green.** Add an authenticated, read-only `GET /api/v1/admin/mm/preflight`
  in the [admin API](../../hummingbot/cli/admin_api.py) for the deployed
  launch profile. Reuse the existing account and order readers. Bound,
  coalesce and rate-limit fresh reads. Return unavailable on missing proof.
- [ ] Show public and account instrument agreement, trading permission,
  clock and rule freshness, fee source, wallet evidence, open orders,
  unresolved fills, owner, recovery, drawdown and outflow headroom.
  Distinguish an observed empty book from missing or stale data.
- [ ] Return `blocked`, `waiting` or `ready_for_review`, reason codes,
  evidence timestamps, validity deadline, rule and catalogue versions,
  expected control version and planned level counts. Redact secrets.
  A successful result grants no future permission to trade.
- [ ] Update [OpenAPI](../api/openapi.json), generated dashboard types,
  status display and [operations guide](../okx-operations.md). Explain the
  next action per blocker. Check Start against current evidence even when
  the dashboard is old, bypassed or showing a cached success.

**Exit.** A stopped service can explain why it is waiting. A stale successful
preflight cannot authorize an order after a schedule, balance or owner
change. The current evidence must pass the same checks again.

## Phase 4 — Rehearse market and infrastructure failures · P0

- [ ] Add Spot-only listing fixtures to the [offline harness](../../scripts/test_e2e_offline.py).
  Preserve the existing `both` regression. Use independent REST, private WS,
  public book and exchange clocks. Check the physical order ledger, durable
  attempts, fees, reservations and position history after every case.
- [ ] Exercise the following matrix with deterministic event permutations
  and real PostgreSQL restarts. Save the failing seed before each fix.

| Scenario | Required result |
| --- | --- |
| Delayed launch, early `live`, suspended market, late rule change | No pre-open sends, no expired prices or sizes, no automatic Start |
| Empty or own-only book, one-sided depth, stale feed and limited scan | Only explicitly eligible bootstrap observations can quote. Missing data never proves an empty book |
| Outside liquidity appears, disappears or flickers | Two distinct samples and required dwell, durable qualification before ordinary quoting. Never re-arm after qualification |
| Bootstrap expiry during throttle, SIGKILL or owner handoff | Preserve original deadline, anchor and allocation. Expired queued orders cannot send |
| Sweep every BUY or SELL, partial and duplicate fills, price jumps and depeg | No negative available funds, cap overrun or double booking. Verify drawdown, loss of valuation and position-preserving Stop |
| ACK loss, unknown commit, delayed cancel and late fill | Reserve the full uncertain effect, reconcile exactly once and prevent duplicate sends |
| REST/WS disagreement on LIFE and USDT, stale fee evidence | Preserve only proved funded orders under existing deadlines. Block new risk pending verification |
| Network partition, database outage, operator Stop during recovery | Fence the previous owner and respect durable Stop. Reconcile on recovery without direct database repair |

- [ ] Run [economic stress replay](../life-mm-economic-stress.md) with the
  candidate ladder, thin books, fees, latency and one-sided fills. Record
  maximum inventory, net outflow, drawdown and adverse execution costs.
  Treat synthetic results as sensitivity checks. Keep assumptions explicit.

**Exit.** Zero unauthorized sends, duplicate effects, unproved releases or
risk-limit bypasses. Every unresolved case stays reserved and visible.

## Phase 5 — Qualify the release candidate · P1

- [ ] Run the repository CI matrix locally, all PostgreSQL shards and all
  offline E2E scenarios on the candidate image, including predecessor
  upgrade and rollback. Record source, image digest, effective configuration,
  simulator rules, test results and unresolved findings.
- [ ] Run the [load and soak suite](../life-mm-load-tests.md). Rehearse a
  finite Spot session, Stop, takeover and recovery in an isolated Demo
  account. If LIFE is unavailable, label the substitute pair and retain
  LIFE-specific verification as an open item.
- [ ] Compare matched 30-minute windows using the [runtime measures](MM_OKX_RUNTIME_OPTIMIZATION_TDD_PLAN.md#acceptance-measures).
  Report BUY and SELL counts, p50/p95/p99 and maximum to first write and
  durable OPEN, fill replacement, rechecks, actual withdrawals and unknown
  time. Target ≥99% two-sided eligible coverage when measurement is ready.
  Report restricted and unverified intervals separately. Sparse samples
  stay inconclusive. Never relax a risk limit to hit a coverage target.
- [ ] Exercise alerts for lost ownership, blocked quotes, HALT, stale feeds,
  outflow, position limits, unknown order outcomes and sustained one-sided
  quoting. Verify an operator can Stop without the dashboard.

**Exit.** Engineering records a reproducible release decision and the
limits of Demo evidence. Keep the Live account stopped.

## Phase 6 — Listing day and controlled Live pilot · Explicit approval

| Milestone | Operator checklist | Hold condition |
| --- | --- | --- |
| Symbol announced | Confirm token identity independently of ticker. Fetch public and signed account rules on the intended site. Repeat sizing and stress checks with those exact rules | Wrong asset, missing instrument, changed rules or invalid ladder |
| Before opening | Verify dedicated account, Live keys without withdrawal permission, separate DB and bot ID, egress, one owner, stopped state, zero unexpected orders and verified starting balances | Any unverified binding, recovery item or missing approval |
| Auction or pre-quote | Observe only. Refresh venue schedule and synchronized time | Delay, unknown or future continuous trading boundary |
| Continuous trading confirmed | Re-run preflight, review current rules, book and approved limits. Obtain explicit operator approval for the exact pilot | Stale evidence, changed release or failed check |
| Timed pilot | Use one idempotent Start with the current control version. Check command acknowledgement, actual working orders, debits, fills and guard state | Never widen limits or add levels automatically |
| Pilot ends | Verify stopped intent, cancellation outcomes, final fees, balances, reservations and order reconciliation. Record any unexplained difference | No expansion until reconciliation and review pass |

- [ ] Complete each milestone with UTC timestamps and sanitized evidence.
  Keep separate decisions for first Start and any later budget increase.
- [ ] If bootstrap expires without qualified outside liquidity, verify the
  bot withdraws its bootstrap quotes and waits. A later valid book may
  qualify within the original timed session. Never restart to renew the
  clock or create trades to force qualification. If the intended pilot
  window has closed, Stop and review before proceeding.
- [ ] On unsafe exposure, unexpected sends, identity mismatch, stale owner
  or unresolved reconciliation, issue Stop via `/api/v1/admin/commands`.
  Reuse the same request identity on an ambiguous response. Confirm the
  durable stopped state and exchange order outcomes independently.
- [ ] If the API is unavailable, follow the pre-agreed venue emergency
  procedure and verify remaining orders directly. Preserve balances,
  positions, holds, drawdown peaks and episode history. Never assume a
  stopped process canceled its exchange orders.
- [ ] Roll back only to a compatible, tested image while stopped. Keep the
  original catalogue binding and checkpoint. If compatibility is unknown,
  remain stopped. Use supported recovery procedures and review evidence
  before any new Start. Do not edit the database or reset the listing clock.

**Exit.** A recorded Live pilot reconciles every order and fill or ends
stopped with all unresolved effects accounted for. Only a fully reconciled
pilot can support a separate decision to increase exposure.

## Focused verification commands

Run from the compiled repository environment with Docker available.
These commands exercise local tests and the offline exchange only.
Use the reviewed candidate image for release evidence.

```sh
set -e
python -m pytest -q \
  test/hummingbot/connector/exchange/okx/test_okx_instrument_eligibility.py \
  test/hummingbot/strategy_v2/controllers/test_listing_bootstrap.py \
  test/hummingbot/strategy_v2/controllers/test_quote_guard.py
python scripts/test_postgres.py \
  test/integration/postgres/test_listing_bootstrap.py \
  test/integration/postgres/test_mm_order_authority.py \
  test/integration/postgres/test_mm_drawdown.py
make test-okx-replay
make test-mm-economics-probe
make build-cloudrun
python scripts/test_e2e_offline.py --image hummingbot-cloudrun:local \
  --trading-env demo --scenario listing-bootstrap
```

Add new Spot-only and preflight cases to these commands and CI as they
land. For each phase link the failing reproduction, passing test, commit,
image or configuration where applicable, remaining risks and reviewer.
Use the [Cloud Run release checklist](../cloudrun.md) for environment
verification and the [PostgreSQL guide](../postgres-runtime.md) for recovery.
