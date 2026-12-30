# OKX wallet evidence and order admission — implementation plan and checklist

2026-12-28 · Deployed to Demo, release verification in progress · Baseline `dev` at `1bf16332b` · Demo `00614-thw`

[Evidence by phase](../../reports/performance/mm-okx-wallet-admission-evidence.md) records
the failing cases, implementation commits, passing suites and limits of the
measurements. Checked items describe tested behavior. Production admission
continues to use the reference decision.

**Goal.** Keep a change in USDT valuation from unnecessarily interrupting
funded Spot quotes. Make the evidence required to keep, propose and send each
order explicit. Detect changed evidence before a durable send marker whenever
possible. Preserve the final check after the marker.

This plan follows the [runtime optimization plan](MM_OKX_RUNTIME_OPTIMIZATION_TDD_PLAN.md).
Its [connected checks](MM_OKX_RUNTIME_OPTIMIZATION_TDD_PLAN.md#5-verification-and-release-checklist)
remain open. Use the [existing measurements](../../reports/performance/mm-okx-runtime-evidence.md)
for historical context. Check an item only after recording the relevant
test or measurement, commit and remaining limitations.

## What the review established

Demo Spot BTC-USDT, 2026-12-28 11:33:17–12:03:17 UTC, one owner, with a
profile change. The admin stream covered completion sequences 1–2,436.
These observations motivate the work. The window had no new fills and
cannot establish a fill replacement baseline.

| Signal | Observed | Interpretation |
| --- | ---: | --- |
| Submit attempts | 311 | 307 dispatched, three blocked after the marker and one at final admission |
| Submit with wallet wait | 31, p50 313 ms, p95 491 ms | Full submit duration for dispatched orders |
| Submit without wallet wait | 276, p50 208 ms, p95 281 ms | Different workload mix. The gap cannot all be attributed to REST |
| Wallet recheck events | 366 | 176 PnL conflicts, 121 available cash changes, 57 unverified BUY reservations and 12 others |
| Time with a wallet dispute | 72.4 s | Overlapping disputes count once. Working orders can remain during a dispute |
| Withdrawal events | 16 | Eight included price or fee policy as the reason for withdrawing, despite the general wallet label |
| Actual two-sided time | 501.9 s | 1,700.3 s classified as policy restricted, only 2.25 s eligible and 97.47 s unverified |

The [coverage calculation](../../hummingbot/core/overview_coverage.py) can
classify an interval as restricted while both sides still have orders.
At least 402.2 s overlapped in this window. A denied extra level does not
establish the loss of a whole side.

A local replay used the same signed and private USDT rows with two books.
With an acknowledged BUY and SELL, the valuation change required no extra
read. With only a SELL, even at zero order margin, it triggered a read and
blocked the common entry budget. BTC availability stayed unchanged. The
historical logs cannot prove which live rechecks meet those conditions.

## Design and boundaries

Keep the current process, PostgreSQL journal and connector polling loop.
Use one owner for each kind of fact. These changes apply to managed OKX
Spot. Test Perpetual, shared accounts, recovery and restart for compatibility.

| Responsibility | Existing code to extend | Contract |
| --- | --- | --- |
| Observe REST and WS | [WalletEvidence](../../hummingbot/connector/okx_account_observations.py) | Track signed cash, spending limits, frozen funds, valuation and fill evidence separately per account and currency. Preserve origin, clocks, read start, expiry and disagreements |
| Establish obligations | [SpotOutflowGuard](../../hummingbot/core/spot_outflow_guard.py), [order guard](../../hummingbot/core/order_submission_guard.py) | Read the existing ledger and tracker once per decision. Distinguish proved zero, verified exposure including fees, and unknown exposure |
| Decide an action | [AdmissionSnapshot](../../hummingbot/core/admission_snapshot.py), [BalanceVerifier](../../hummingbot/core/balance_verifier.py) | Compare the required facts for this side, action and order. Return the decision, specific reason, missing evidence, versions and deadline without I/O |
| Schedule a read | [OKXAccountPoll](../../hummingbot/connector/okx_account_poll.py) | Coalesce compatible needs. Settle only needs covered by the returned signed observation |
| Execute a decision | [LIFE controller](../../controllers/market_making/life_mm.py), [BotOwnership](../../hummingbot/core/bot_ownership.py) | Controllers plan and retire quotes. Only the native order gate may authorize transport under current ownership |

A decision belongs to one synchronous turn. Capture the account binding,
owner generation, session, tracker generation, obligations and relevant
currency versions together. Reacquire evidence after an await or retry.
Never reuse permission between proposal, intent, final authorization and
dispatch. A matching numeric balance cannot hide an intervening debit.

**Safety constraints**

- Preserve exact comparisons of cash and spending limits. Keep the existing
  valuation bounds, freshness limits, timeouts and rate limits. A valuation
  update cannot extend signed freshness, grant credit or confirm a fill.
- Preserve Stop, mandatory cancellation, drawdown, inventory, fee, price,
  shared-account and recovery guards. Uncertain orders remain reserved
  until their established resolution path has sufficient proof.
- Keep the rolling outflow limit independent. Older SELL credits can expire
  before BUY debits. Do not change the cap, pacing, profiles or eligibility
  denominator to improve a benchmark. Test [existing pacing](../life-mm-controls.md#optional-spot-buy-pacing)
  separately if needed.
- No new balance ledger, synchronous SQL in proposal evaluation or database
  changes to repair a live account. Keep the existing API compatible.

## Phase 1 — Attribute waits and withdrawals correctly

- [x] **Red.** Reproduce a mixed withdrawal where one level violates the
  fee floor while a sibling needs wallet proof. Reproduce a denied extra BUY
  level with both sides still working, then a real loss of the last BUY.
  Include unknown eligibility and an interval crossing a minute boundary.
- [x] **Green.** In [engine diagnostics](../../hummingbot/core/engine_diagnostics.py)
  record the reason that started the evaluation separately from the reason
  each selected order must leave. Preserve the existing event and fields.
  Use bounded reason codes, opaque order references, side, stage and evidence
  versions. Update the [logging allowlist](../../hummingbot/logger/service_logging.py).
- [x] Attribute time to queued reads, REST, retries, database work and
  scheduling using observed intervals. Count overlaps once and leave
  unexplained time unassigned. Separate recheck events, actual signed reads,
  blocked submissions and confirmed cancellations.
- [x] In [liquidity reporting](../../hummingbot/core/mm_liquidity.py) expose
  working-side time, retained levels, blocked additions and unknown time
  side by side in diagnostics. Keep the current public coverage calculation.
- [x] Verify split batches with equal timestamps, duplicates, sequence gaps,
  restarts and reordered delivery in the [timing report](../../test/e2e/offline/quote_timing.py).
  Match by process, revision, owner, session and sequence. Never log raw
  orders, account IDs, balances or credentials.

**Exit.** Mixed causes are recoverable per level. A restriction on depth
cannot be reported as a lost side without working-order evidence. Compare
the old and new trading decisions on identical input and require parity.

## Phase 2 — Separate wallet observations from order obligations

Start with `managed_spot_book()`, `cash('BTC', 1000)` and
`mark_rows(1000, 'hold_negative')` in the replay module. Keep the BTC
row fixed. Use these synthetic USDT values for the first comparison.

| Source | Account time (ms) | Currency time (ms) | cashBal | availBal | availEq | eq | upl | frozenBal | ordFrozen |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Signed REST | 1100 | 1000 | 100 | 80 | 80 | 88.5 | -11.500000000002 | 10 | 5 |
| Private WS | 1200 | 1000 | 100 | 80 | 80 | 90 | -10.000000000001 | 11 | 5 |

Construct each book before the signed read and leave it unchanged through
the WS frame. Count actual mock balance requests as well as recheck decisions.
For negative controls set WS `upl` to `-9.999999999999` or `availBal` to
`79` in separate runs. Both controls must still require signed proof.

- [x] **Red.** Turn the review replay into a committed fixture in
  [OKX lifecycle replay](../../test/hummingbot/connector/okx_lifecycle_replay.py).
  Cross a mixed book, SELL-only, BUY-only and empty book with equal, rising
  and falling valuation residuals, a shortfall on either source, the exact
  upper bound, changed availability and changed order margin. Include the
  SELL-only case with zero margin. Use synthetic amounts and deterministic clocks.
- [x] Replay WS before, during and after REST, duplicate and tied timestamps,
  late responses, omissions and A → B → A changes. Assert the same raw
  observation for the same feed regardless of book contents. Assert the
  resulting permissions separately.
- [x] **Green.** Move the order-dependent part of `_SpotMark.failure` out
  of feed classification. Keep the original valuation evidence and the
  signed cash anchor. Preserve the existing decision by joining that evidence
  with the book in the policy layer. Keep a reference path for comparison.
- [x] Represent `open_buy_reservation` outcomes explicitly. Prove zero only
  if the current binding, owner, session, tracker and committed holds agree
  and no pending intent, lost ACK, cancellation, late fill or recovery
  obligation can contradict zero. An absent ledger, lookup failure or missing
  owner stays unknown. Proved zero alone never qualifies a differing mark.
- [x] Invalidate the projection on order, fill, scope or binding changes.
  Reuse existing reservations exactly once across pending, sent, frozen,
  partially filled and retiring orders. Check for double counting on restart.

**Exit.** The feed classification no longer calls into the active owner
to establish spending permission. No financial state is duplicated. Tests
distinguish missing evidence from proved absence and preserve authorization
outcomes before the new policy is enabled.

## Phase 3 — Apply one policy to each side and action

- [x] **Red.** Extend [Spot retention](../../test/hummingbot/strategy_v2/controllers/test_spot_wallet_retention.py)
  and [balance verification](../../test/hummingbot/core/test_balance_verifier.py).
  A funded resting SELL may survive a USDT recheck under the current rules.
  The same evidence cannot authorize a new SELL. Repeat with a BTC debit,
  a quote-denominated fee, inventory skew, pending fill, shared Perpetual
  wallet, changed owner and Stop.
- [x] **Green.** Extract a pure decision function shared by
  [entry sizing](../../hummingbot/strategy_v2/utils/mm_admission.py),
  `_entry_budget`, `spot_quote_retention`, `native_entry_denial` and the
  owner gate. Give it an explicit action and side. Publish per-side missing
  dependencies instead of aborting both budgets on the first unavailable row.
- [x] Resolve spending, fee and policy dependencies before requesting a wait.
  Permit independent proposal calculations without treating a calculation
  as permission to send. Keep the current send restrictions in force while
  comparing the candidate. Missing mandatory evidence always blocks.
- [x] Compare the same fixture through the controller, inventory skew,
  recorder, dispatch and recovery. Reuse the same rules for shared facts.
  Keep recovery checks, Perpetual margin, CLOSE and fill boundaries distinct.
- [x] Replay [conflicting allocations and fill handoffs](../../test/hummingbot/strategy_v2/controllers/test_spot_resting_cover.py)
  on a 20-order Spot ladder. For a private timestamp tie or a change inside
  the signed interval, require an unchanged book and principal. Use the
  lowest available amounts seen since the signed read, including late rows.
  Check each venue ACK and charge each side's full debit with fees.
  End this hold at the earlier of 300 ms after the first dispute or
  one second after the signed read began. A replay cannot extend it.
- [x] With a fill pending, exclude incoming credits. If the signed base
  split exceeds cash by less than one lot, require matching currency clocks
  covering the fill in the same response. Deduct the excess from both
  free base and inventory headroom. Keep all submission checks in force.
- [x] Replay a [cancel before the next executor report](../../test/hummingbot/strategy_v2/controllers/test_spot_wallet_retention.py)
  for both sides. After archive, require the exact settled zero-fill order
  in the tracker cache. Reject late fills, changed scope and conflicting
  resident evidence. Keep charging the old reservation during the handoff.

For rollout, compare retained BUY and SELL counts in
`mm_spot_resting_allocation` and `mm_spot_resting_fill` with
`mm_spot_withdrawal` and actual cancellations. A retention decision alone
does not establish two-sided coverage.

| Action | Required evidence in addition to common safety checks |
| --- | --- |
| Keep an existing order | Exact order identity, existing reservation, bounded retention proof, current price and fee policy. Withdraw on expiry or mandatory stop |
| Calculate a Spot BUY | USDT cost and fees, BTC inventory headroom, outstanding obligations, outflow capacity and applicable skew |
| Calculate a Spot SELL | BTC debit and fees, outstanding SELLs, inventory, and USDT where a fee, skew, valuation or shared risk rule requires it |
| Send a new order | Fresh permission for the exact immutable terms, session and owner, including all mandatory wallet and policy checks at the native gate |
| Cancel or reconcile | Preserve independent cancellation authority, terminal proof and late fills. Never release a reservation based on the absence of a working order alone |

**Exit.** Every result names its blocking dependency or sufficient proof.
A dispute in one currency can no longer hide the decision for the other.
Any proposed expansion of send eligibility has its own test and remains
inactive pending explicit review of the safety evidence.

## Phase 4 — Coordinate signed reads and protect the send boundary

- [x] **Red.** In [wallet polling tests](../../test/hummingbot/strategy_v2/controllers/test_spot_wallet_evidence.py)
  combine a periodic refresh, multiple levels waiting on a currency, a
  delayed signed response and a fill received during I/O. Verify when one
  response suffices and when a further read is mandatory.
- [x] **Green.** Extend the existing serial reader. Carry the affected
  currencies, minimum account and currency clocks, required read start,
  fill checks and original deadline per need. Merge compatible requests
  within a connector. Preserve urgent reads, scheduled sweeps, fairness
  and independent Spot and Perpetual confirmation boundaries.
- [x] Make every waiter re-evaluate on wake. Preserve the original deadline
  across requeues. A retry, newer frame or replay cannot restart a hold.
  No SQL transaction or writer slot may be held while waiting for REST.
- [x] Replay a [stalled prefetch](../../test/hummingbot/strategy_v2/controllers/test_spot_wallet_evidence.py)
  before a private frame. Budget at most one serial retry within the old
  deadline. Sample the successful GET separately from total elapsed time.
- [x] Verify the [steady publication path](../../test/integration/postgres/test_publication_payload.py)
  uses two SQL statements on an idle receipt queue when balances are not due.
  Check rollback on HALT, session change, lost ownership and concurrent Stop.
- [x] **Red.** Inject a change before queuing, while waiting for the writer,
  during the marker commit and immediately before dispatch in
  [PostgreSQL send-gate tests](../../test/integration/postgres/test_send_gate_progress.py).
  Cover BUY and SELL, commit reply loss, expiry, owner loss and cancellation.
- [x] **Green.** Check relevant versions before taking the writer and again
  before recording the marker. If dependencies changed, release the slot
  and reevaluate within the existing budget. After the marker, repeat the
  full native checks. Do not yield between final proof and transport.
- [x] If the final check blocks, complete the existing durable unsent path
  only with proof of no dispatch. Retain unknown outcomes for reconciliation.
  Never replay a marked identity. Verify exactly one durable outcome
  through retries, restart and delayed exchange acknowledgement.
- [x] Defer discretionary depth refreshes that would compete with a pending
  wallet change only within existing refresh deadlines. Prioritize a missing
  eligible side. Never delay mandatory withdrawal, Stop or fill handling.

**Exit.** Compatible waiters share one qualifying read in deterministic
tests. New evidence still forces a fresh read when required. There are
zero unauthorized sends, duplicate effects or early releases, including
when PostgreSQL loses a commit reply.

## Phase 5 — Compare, roll out and verify

- [x] Run both decisions on the same immutable input. Initially the existing
  decision alone controls trading. Bound the comparison work and record
  dropped comparisons. The candidate must not schedule reads, write SQL,
  reserve funds, wake controllers or call transport during comparison.
- [x] Classify differences by side, action, old and new decision, blocking
  dependency and evidence versions. Reproduce every unexplained difference
  locally. Treat any unsupported permission or release as a release blocker.
- [x] Run the focused unit suites, all stable CI partitions and Cloud Run regression.
- [x] Verify the focused PostgreSQL suite, all PostgreSQL shards and all
  offline E2E shards against one clean candidate. Include `spot-outflow`, `scoped-uncertainty`, `automatic-recovery`,
  `pending-terminal-ws`, `rolling-refresh`, shared accounts and both reductions.
  Retain failure evidence and verify rollback with a distinct previous image.
- [x] Verify [one through ten Spot levels](../../reports/performance/mm-okx-wallet-admission-evidence.md#paced-spot-ladder-replay)
  with consecutive and spaced switches. Require every paced burst to be
  complete and every venue order to match the same durable session and generation.
- [x] Compare three paired load probes in alternating order with identical
  inputs. [Probe results](../../reports/performance/mm-okx-wallet-admission-evidence.md#paired-diagnostic-probes) are inconclusive on overall wallet cost.
- [x] Run the [full load and fault checks](../life-mm-load-tests.md).
  The [isolated repeat](../../reports/performance/mm-okx-wallet-admission-evidence.md#isolated-repeat-with-faults)
  passed all windows and faults. Earlier intermittent SQL timeouts remain documented.
  Include market switches, one to ten levels, late fills, HTTP timeouts,
  stale REST, restart and database outage. Check CPU, memory, loop lag,
  SQL query counts and connection wait alongside account reads.
- [x] Verify the [Demo deployment](../../reports/performance/mm-okx-wallet-admission-evidence.md#demo-deployment)
  against the image digest, commit, traffic and active owner.
- [ ] Introduce diagnostics first, then observation and retention changes,
  then scheduling, and finally any reviewed change to admission. Keep each
  step independently reversible. The direct push to `dev` released the first
  three groups together. Their separate effects on Demo remain unverified.
- [ ] Compare complete 30-minute windows matched by revision, market,
  profile, depth, load, fill mix and outflow utilization. Report restricted
  periods separately. Require real fills and switches to qualify those
  paths. Mark sparse or incomplete comparisons inconclusive.
  The [Demo observation](../../reports/performance/mm-okx-wallet-admission-evidence.md#demo-observations-after-recovery)
  covers 39 fills and three switches, but the reference capture was interrupted.
- [x] Record local results, sample counts, exclusions and remaining uncertainty in
  [performance reports](../../reports/performance/mm-okx-wallet-admission-evidence.md).
- [ ] Record rollout results and retire the comparison path only after the
  acceptance checks and rollback rehearsal pass. Keep the reference decision
  in control until wallet cost and latency are qualified.

### Acceptance and rollback

Keep each phase independently reviewable. Use separate commits for the
changes below so an observation-only release can run with the previous
decision logic.

| Phase | Rollback boundary |
| --- | --- |
| 1 | Revert additive diagnostics. Existing counters and event consumers continue to work |
| 2 | Discard the new read-only projection and rebuild from the existing ledger and fresh signed evidence |
| 3 | Return all actions to the previous policy together. Invalidate queued proposals and recheck on the next turn |
| 4 | Restore the prior read scheduler and writer ordering. Drain in-flight work under its original ownership and preserve unresolved markers |
| 5 | Stop the comparison or restore the verified image through the normal owner handoff. Reconcile durable state before resuming |

Apply the [existing latency and coverage targets](MM_OKX_RUNTIME_OPTIMIZATION_TDD_PLAN.md#acceptance-measures).
Report p50, p95, p99 and maximum for BUY and SELL, including throttled
and blocked attempts separately. Total submit duration and time to first
HTTP write have different endpoints.

| Check | Evidence required to close |
| --- | --- |
| Safety | Zero unauthorized sends, duplicate sends, duplicate financial effects, unproved releases or weakened Stop and recovery checks |
| Wallet cost | Fewer signed reads per comparable workload and fewer wallet-related blocks per 1,000 submits, without longer disputes, missed fills or increased unknown time |
| Dispatch and replacement | Healthy proposal to first write p95 ≤ 250 ms and p99 ≤ 500 ms. Healthy fill to durable OPEN p95 ≤ 1 s and p99 ≤ 2 s |
| Quote continuity | Healthy handoff gap ≤ 2 s per side. Report last ladder OPEN, actual two-sided time, conditional target ≥ 99%, conservative coverage and seconds eligible, restricted and unknown |
| Attribution | Explain every gap over 5 s or leave the check open. No comparison across process-local clocks. No qualification from a window without relevant activity |

Stop promotion on a safety mismatch, unbounded reader backlog, lost
diagnostics or a regression against the agreed budgets. During comparison,
disable candidate evaluation. After cutover, restore the last verified
compatible revision through the normal deployment and owner handoff.
Recheck owner, reservations, uncertain orders, fills and the checkpoint
before resuming. Preserve HALT and all risk limits. Do not edit the
database, clear a reservation or send a duplicate to recover a rollout.

## Local verification commands

Run in the compiled Hummingbot environment from the repository root.
Start with the failing test for the current change. Record the failure
before implementing the fix, then rerun the focused suites.

```sh
set -e
python -m pytest -q \
  test/hummingbot/core/test_engine_diagnostics.py \
  test/hummingbot/core/test_overview_coverage.py \
  test/hummingbot/core/test_mm_liquidity.py \
  test/hummingbot/core/test_quote_timing_report.py \
  test/hummingbot/cli/test_submission_stream.py \
  test/hummingbot/cli/test_service_logging.py
python -m pytest -q \
  test/hummingbot/connector/test_okx_account_observations.py \
  test/hummingbot/connector/test_okx_lifecycle.py \
  test/hummingbot/core/test_balance_verifier.py \
  test/hummingbot/core/test_spot_outflow*.py \
  test/hummingbot/strategy_v2/controllers/test_spot_wallet_evidence.py \
  test/hummingbot/strategy_v2/controllers/test_spot_resting_cover.py \
  test/hummingbot/strategy_v2/controllers/test_spot_wallet_retention.py \
  test/hummingbot/strategy_v2/controllers/test_quote_progress_replay.py
make test-okx-replay
python scripts/test_postgres.py \
  test/integration/postgres/test_send_gate_progress.py \
  test/integration/postgres/test_mm_order_authority.py \
  test/integration/postgres/test_okx_order_lifecycle.py \
  test/integration/postgres/test_commit_outcome_unknown.py \
  test/integration/postgres/test_scoped_recovery_fault_matrix.py \
  test/integration/postgres/test_spot_outflow.py
```

For release validation use the [full local commands](MM_OKX_RUNTIME_OPTIMIZATION_TDD_PLAN.md#5-verification-and-release-checklist)
and confirm the partitions, timeouts and skip checks against the
[CI workflow](../../.github/workflows/workflow.yml). Use disposable
PostgreSQL instances and the offline venue. Keep raw logs under `build/`
and publish only sanitized aggregates.
