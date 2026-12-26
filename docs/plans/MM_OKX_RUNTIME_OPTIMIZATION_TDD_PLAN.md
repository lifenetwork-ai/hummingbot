# OKX market making runtime optimization — implementation plan and checklist

2026-12-22 · Starting point `dev` at `557d68a5a` · Follow-up on `dev` at `1e9a3aabb`

Original branch `fix/okx-runtime-evidence-latency` (merged in #9) · [Demo observations and local verification](../../reports/performance/mm-okx-runtime-evidence.md)

**Goal.** Keep funded quotes working, restore eligible levels sooner after a
fill or profile switch, and resolve uncertain orders as soon as evidence
permits. Cover managed OKX Spot and Perpetual orders, including shared accounts,
restart, and recovery. The first change protects position observations.
Choose subsequent performance changes using measured time lost per cause.

## Five-phase follow-up · 2026-12-23

This checklist tracks the follow-up agreed after PR #9. The numbered sections
below retain their original scope. See the [local evidence](../../reports/performance/mm-okx-runtime-evidence.md#five-phase-follow-up).

- [x] 1. Spot and Perpetual fill handoff. Replay executor retirement,
  newer fills, REST/WS ordering, unsent entries and restart. See
  `b01b0cd16` and `0bab5618c`. The load retest also covers passive
  partial fills. Signed account reads fell from 61 to 12 for 60 fills
  with the same verification rules and request budget.
- [x] 2. Recovery. Preserve verified venue clocks through both scans and
  page retries. Recheck at Reset. Commit the Spot wallet boundary with
  the repair, including transfers deferred to startup. Test rollback.
- [x] 3. Diagnostics. Separate the snapshot ring from the delivery backlog,
  split large batches, retry unacknowledged spans, count losses and flush
  on shutdown. Detect gaps in unordered log exports.
- [x] 4. Coverage and timing. Use one eligibility decision for both
  counters. Measure proposal, first write, durable OPEN, fill replacement
  and profile handoffs on the packaged image with the normal log stream.
- [x] 5. Regression. Run all PostgreSQL shards, offline E2E shards, stable
  partitions, Cloud Run regression and the OKX lifecycle replay.
  All 2,799 PostgreSQL cases passed across the initial runs and a separate
  completion run. The simultaneous local shards exceeded their time budget.

**Demo review · 2026-12-24.** [Revision 00575-qsh](../../reports/performance/mm-okx-runtime-evidence.md#demo-spot-window-on-00575-qsh)
served `b3be88fed`. Five connected checks remain open. Three need a
complete submission stream, prerequisite and restart evidence, and
attribution of each gap. The other two need full timing distributions
and comparable windows. Local replay cannot certify the deployed SLO.

**Follow-up on 00576-9l9.** The [retained submission data and wallet replay](../../reports/performance/mm-okx-runtime-evidence.md#demo-spot-window-on-00576-9l9)
cover about 11 minutes of timings within a 30-minute coverage window.

**Demo review · 2026-12-26.** [00584-kgs](../../reports/performance/mm-okx-runtime-evidence.md#connected-spot-window-on-00584-kgs)
closed the [30-minute stream check](MM_QUOTE_REPLACEMENT_LATENCY_TDD_PLAN.md#revision146-submissionprobe-evidence-follow-up).
All 712 dispatched orders matched their Spot pair, side and level.
Conditional coverage reached 99.80% with 173.13 s of unknown eligibility.
The five broader checks below remain open. Only two profiles ran, the
owner did not restart and the window provided no matched recovery comparison.

## Evidence and scope

- [x] Reproduce the position issue on the starting commit using the real
  connector with simulated REST and private WS data. Both LONG and SHORT
  accepted an older liquidation price and gave it a new local timestamp.
- [x] Capture the deployed Demo revision, image digest and effective Cloud Run settings.
  The local replay establishes a freshness defect. Its effect on actual
  admissions, missed quotes and HALTs is still unknown.
- [x] Coordinate the shared position reader with merged PR #8. Apply the
  same freshness rule to `markPx`, `liqPx` and margin. Test a mark-only
  conflict with equal clocks on LONG and SHORT, then a fresh signed read.
  Leave Dashboard formatting, historical order labels and the session-event
  index in the separate reporting review.

Keep the current strategy, sizes, spreads, fees, drawdown peaks, outflow limits,
ownership checks and deadlines. No direct edits to operational data, automatic
risk rearm, blind resend or new exchange call per quote. Only use simulated
orders during development. Connected verification is read-only on Demo.

## 0. Establish the comparison before changing runtime code

- [x] Record a fixed 30-minute Demo log window for revision `00566-tht`.
  Count warning events and slow spans separately. Keep unobserved outcomes open.
- [x] Pin baseline and candidate commits, compiled images, CPU, memory, pool
  settings, fixture seed, history size, profiles, order counts and offered
  rates. Run the same workload on each. Separate cold start, steady state,
  rollover and injected faults. Compare three paired probes, alternating
  which image runs first. Keep failures and incomplete intervals.
- [x] Reuse [engine diagnostics](../../hummingbot/core/engine_diagnostics.py).
  Correlate `order_submission_stages`, Spot replacement warnings, blocked
  replacements, `engine_stage_slow` and `engine_loop_stall` with order evidence.
  [Timing report](../../test/e2e/offline/quote_timing.py) deduplicates by
  process, revision, owner generation and session. It matches hashed order
  IDs, Spot pair, side and opaque controller/level lanes. Only count observed
  overlaps. Keep raw identifiers out of metric labels.
- [x] Qualify each simulated Spot step at 1–10 levels per side with a complete
  stream on the offline watchdog. Verify 112 OPENs per run, both replacement
  fills and all nine switches twice. See [ladder measurements](../../reports/performance/mm-okx-runtime-evidence.md#spot-ladder-and-replacement-verification).
- [x] Read submission timings through the supervised Demo admin API in
  both offline ladder scenarios. [All 51 batches matched stdout](../../reports/performance/mm-okx-runtime-evidence.md#admin-submission-stream-verification).
- [ ] Qualify every deployed step with a complete submission stream and matching
  market, pair, side and level. The [Demo admin stream](../cloudrun.md#demo-submission-timing-retention)
  covered steps 135–138 on 00584-kgs, including two complete `sideways`
  steps. The window starts and ends mid-step. It omits `follow_market`
  and does not establish the full 1–10 level comparison.
- [x] Trace a full Spot fill from tracker receipt through persistence,
  proposal, intent commit, final permission, aiohttp header callback, ACK
  observation and durable OPEN. Keep the original slow-warning clock.
  Count pending, superseded, dropped and unlinked observations. Never
  add synchronous SQL here. A write callback cannot prove acceptance.
- [ ] Verify prerequisite release and cross-restart bounds on real fills
  with the new clocks. Do not subtract monotonic times across processes.
- [x] Partition observed same-order waits, assign overlapping intervals
  once and keep uncovered or point-only observations unattributed.
- [ ] Partition each gap by the blocking prerequisite at the time. Separate
  policy holds, missing evidence, venue/network waits, SQL waits, local CPU
  and scheduling. Preserve unknown time. Count overlapping waits once on the
  critical path. Rank causes by total eligible seconds lost and tail latency.

### Acceptance measures

Use the existing [quote latency targets](MM_QUOTE_REPLACEMENT_LATENCY_TDD_PLAN.md)
and [load budgets](../life-mm-load-tests.md). These are targets for the next
comparison. Report count, p50, p95, p99 and maximum by market and side, with
all observations alongside the healthy subset. Label sparse samples explicitly.

| Outcome | How to measure | Proposed pass condition |
| --- | --- | --- |
| Fill replacement | Fill received to durable OPEN on the same eligible Spot side and level | Healthy p95 ≤ 1 s, p99 ≤ 2 s |
| Submit burst | Proposal to first HTTP write per order, from one level to ten per side | Healthy p95 ≤ 250 ms, p99 ≤ 500 ms. Include last dispatch and last OPEN per burst |
| Profile handoff | Last working quote lost to first working quote restored on each eligible side | ≤ 2 s on each healthy cutover. Zero if continuously covered. Also report full ladder time |
| Return from a hold | Last required check becomes valid to first eligible dispatch | ≤ 500 ms locally. Trace every end-to-end gap over 5 s |
| Recovery | Uncertainty to sufficient proof, then proof to committed resolution and first eligible quote | No extra retry interval after sufficient proof. Report unresolved count, age and cause separately |
| Two-sided coverage | Full 30-minute window per active market using [existing counters](../../hummingbot/core/overview_coverage.py) | Target ≥ 99% conditional eligible coverage. Also publish conservative coverage and eligible, restricted and unknown seconds |
| Safety under faults | Compare transport ledger, order history, fills, checkpoints and reservations after each replay | Zero unauthorized or duplicate sends, duplicate financial effects, or unsupported releases |

Require `measurement_ready` for coverage. A pending proposal or a ready service
does not prove a working order. Investigate any increase in unknown time or
loss of eligible time before claiming a coverage improvement. Never change
eligibility or warning thresholds to meet these targets.

## 1. P1 — Preserve position freshness across REST and WS

Start in [position evidence](../../hummingbot/connector/okx_position_evidence.py)
and the [Perpetual connector](../../hummingbot/connector/derivative/okx_perpetual/okx_perpetual_derivative.py).

- [x] **Red.** Extend [position replay](../../test/hummingbot/connector/derivative/okx_perpetual/test_position_push_order.py).
  Use a fixed clock, `configured()`, a REST position, then two private frames
  on the same leg. Keep `uTime = now − 120 s`, `tradeId = 55` and quantity
  constant. Deliver `(pTime = now − 1 s, liqPx = 81)` then
  `(pTime = now − 65 s, liqPx = 80)`. Assert 81 survives and its observation
  time does not advance. Reverse delivery and require the same final value.
- [x] Cover equal timestamps with identical and conflicting values, missing
  or future clocks, a newer row without price, reconnect, close/reopen,
  cross and isolated legs. Pause REST mid-read, apply WS, then release REST.
  Repeat with the delayed WS arriving after the signed read.
- [x] **Green.** Keep venue position changes, push time and local receipt time
  distinct. Preserve quantity, trade ID and absence checks. Order comparable
  WS observations per account, instrument and position leg. Fence REST with
  the existing read version. Never compare venue milliseconds to monotonic
  nanoseconds. When price order cannot be established, expose unavailable
  prices and use the existing refresh path. Keep prices from one accepted row.
- [x] **Verify.** A duplicate or stale price update cannot renew an expired
  quantity proof, erase a newer position or authorize a reduction. A genuine
  quantity change still triggers reconciliation even if price metadata is
  missing. Verify through `verified_hedge_amounts`, balance verification and
  the admin observation projection. In particular, expire the local
  `observed_at` used by [BalanceVerifier](../../hummingbot/core/balance_verifier.py)
  before replaying the delayed frame. Test the result at the final order
  gate. Extend `test_position_boundaries.py`.

## 2. P1 — Share wallet evidence and count reservations once

- [x] Extend [wallet timing replay](../../test/hummingbot/connector/okx_lifecycle_replay.py)
  with duplicate frames before and after a covering signed read. Verify that
  duplicates preserve the pending fault and the resolved observation. Replay
  982 observed clock patterns separately on Spot and Perpetual with synthetic amounts.
- [x] **Red.** Extend [wallet observations](../../test/hummingbot/connector/test_okx_account_observations.py)
  and [quote retention](../../test/hummingbot/strategy_v2/controllers/test_spot_wallet_retention.py).
  Interleave Spot and Perpetual updates for a shared account, a distinct
  account, omitted currency, partial fill, delayed freeze, sub-lot difference
  and genuine deficit. Change owner, session or balance between proposal and send.
- [x] **Green.** Trace `okx_account_observations.py` → `balance_verifier.py` →
  `admission_snapshot.py` → `order_submission_guard.py`. Reuse observations
  inside a synchronous decision. Revalidate on each dispatch, including
  siblings in a burst. Never reuse an authorization across an await or retry.
- [x] Compare controller budget, inventory skew, final admission and recovery
  against the same fixture. Count each local, sent, venue-frozen or uncertain
  debit once, including fees and remaining quantity. Keep independently
  funded Spot SELLs only when existing policy permits. Reject stale proof.
- [x] **Verify.** Measure signed reads per conflict, duplicate withdrawals,
  retention expiry and time to resume. Coalesce redundant reads only if
  reproduced. A change during an in-flight read must still get a fresh check
  within the original deadline. Preserve evidence for genuine deficits.
- [x] **Local regression.** Retain funded, level-bound Spot orders during
  transport without releasing reservations or authorizing new risk. Verify
  repeated USDT frames, simultaneous BTC changes, Stop, expiry and late fills.
  Compare the [36 local cases](../../reports/performance/mm-okx-runtime-evidence.md#local-follow-up-to-the-00574-dvg-withdrawals)
  separately from the deployed coverage target.
- [x] **Local regression.** Preserve the account check for a filled entry
  across executor retirement, temporary revocation and profile replacement.
  Replay delayed wallet updates after a committed Spot hold, verify both
  hedge legs and keep independently verified CLOSE orders available.
  Check that PostgreSQL restores Spot venue times with a single checkpoint
  update. [Test scope](../../reports/performance/mm-okx-runtime-evidence.md#account-evidence-after-executor-retirement)
- [x] **Local regression.** Recheck an unsent entry when a newer fill arrives
  during intent admission or final authorization. Share the existing wait
  deadline, release the database writer, and repeat admission on wake.
  Verify that dispatch cannot retry after the send marker. Track missing
  fill evidence across handoff and exclude retries from first-write timing.
  [Test scope](../../reports/performance/mm-okx-runtime-evidence.md#entry-rechecks-before-dispatch)

See [Phase 2 measurements and test scope](../../reports/performance/mm-okx-runtime-evidence.md#phase-2--wallet-evidence-and-cash-reservations).

## 3. P1 — Use consistent order proof through retry and restart

- [x] **Red.** Extend the [lifecycle replay](../../test/hummingbot/connector/okx_lifecycle_replay.py)
  and persist failing seeds. Run Spot BUY/SELL and Perpetual LONG/SHORT
  OPEN/CLOSE through each applicable case below. Interrupt before and after
  the send marker, HTTP write, receipt, fill commit and terminal commit.

| Injected evidence | Required outcome |
| --- | --- |
| Prepared, provably unsent | Resolve locally only with durable proof that transport never started |
| Matching rejection plus contradictory ACK, native ID or fill | Retain the conflict for verification. Never infer zero fill |
| Lost ACK, HTTP 504, OKX 50013 or missing order read | Preserve original identity and worst-case reservation. No automatic second POST |
| Partial fill → cancel → late or duplicate fill | Account for each execution once and prove the remaining exposure |
| DB commit reply lost, process killed or ownership changed | Read durable state under the new authority before any further effect |
| Multiple unresolved orders, stale evidence on one | Keep that reservation and enforce existing account and batch restrictions |

- [x] **Green.** Compare the decisions in [automatic recovery](../../hummingbot/core/automatic_recovery.py),
  [startup](../../hummingbot/core/startup_order_reconciliation.py) and
  [supervised checks](../../hummingbot/core/recovery_uncertain.py).
  Reuse the existing order terms, receipt and fill validators for common
  facts. Keep permission to resume, operator confirmation and risk latches
  explicit at each boundary. Preserve prior proof when a retry returns less data.
- [x] **Verify.** Assert ledger and DB equality after retry, restart and
  handoff. Missing evidence keeps new risk blocked. Complete proof must
  restore eligible quoting without duplicate effects. Test Stop during
  recovery and a drawdown HALT that technical recovery cannot clear.
- [x] **Measure.** Time signed reads, retry backoff, durable proof and
  publication separately. On a failed page or DB timeout, verify which
  completed checks can be reused under the same account and checkpoint.
  Invalidate reuse on changed bindings, fills or verification boundaries.
  Count repeated pages and SQL rows read per resolved order.

See [Phase 3 measurements and test scope](../../reports/performance/mm-okx-runtime-evidence.md#phase-3--order-evidence-through-retry-and-restart).
All six order directions run through simulated proof and tracker replay.
The PostgreSQL fault tests exercise the shared persistence boundaries on
representative orders. Packaged PR #9 results are in Phase 5. Live latency
remains unverified.

## 4. P2 — Shorten measured quote, SQL and engine waits

Pick the largest measured contributor first. For each change retain the
failing replay, the before/after trace and the safety tests. Skip a proposed
optimization if there is no reproducible cost and record the evidence.

- [x] **Quote and switch.** Replay one and ten levels per side, late fills,
  ACK loss, a delayed book and a Random rollover. Inspect `life_mm.py`,
  `SpotRequotePacing` and `profile_switch.py`. Remove duplicate waits after
  proof arrives, coalesce wakes and reuse compatible prepared feeds. Verify
  no double quoting or old-generation sends after Stop, expiry or handoff.
- [x] **PostgreSQL.** Use a disposable DB with 0, 100k and 200k historical
  rows and fixed active orders. Capture real SQL and `EXPLAIN (ANALYZE, BUFFERS)`
  for read paths. Separate checkout, queue, lock, execute and commit time.
  Check [write admission](../../hummingbot/core/submission_admission.py),
  recorder ACKs and recovery reads under concurrent fills and status polling.
  Bound repeated work to the active scope where safe. Preserve complete
  historical verification when required. Justify any index or pool change
  with a paired plan and a write-cost measurement.
- [x] **Engine replay.** Correlate loop lag with slow stages, worker queues and
  thread CPU. Replay a blocked DB worker, burst of WS messages and reconnect.
  Move or split only proven blocking work. Bound outstanding tasks, retain
  cancellation and verify financial writes, ownership heartbeat, Stop and
  admin reads still progress.
- [x] **Engine soak.** Compare stall count and longest stall per hour under
  matched sustained load. See [the measured hour and sampling limits](../../reports/performance/mm-okx-runtime-evidence.md#retest-with-a-verified-starting-checkpoint).

See [Phase 4 measurements](../../reports/performance/mm-okx-runtime-evidence.md#phase-4--quote-publication-and-worker-waits).
The Spot replay isolates two report timers. The PostgreSQL probe found no
increase in read scope that warranted an index or pool change. End-to-end
profile handoff, durable OPEN and eligible coverage remain release checks.

## 5. Verification and release checklist

Run focused tests after each change in the compiled Hummingbot environment.
The [CI workflow](../../.github/workflows/workflow.yml) defines the stable
coverage partitions, timeouts and shard counts. Run each shard on its own
disposable infrastructure and retain the failing artifacts.

- [x] Run the focused position, wallet, admission and reporting tests and
  2,048 order and wallet replay sequences.
- [x] Run the six PostgreSQL suites below on a disposable database.

```sh
set -e
python -m pytest -q \
  test/hummingbot/connector/derivative/okx_perpetual \
  test/hummingbot/connector/test_okx_lifecycle.py \
  test/hummingbot/connector/test_okx_account_observations.py \
  test/hummingbot/cli/test_reduction_admission.py \
  test/hummingbot/cli/test_admin_observations.py \
  test/hummingbot/core/test_balance_verifier.py \
  test/hummingbot/strategy_v2/controllers/test_reduction_controller.py \
  test/hummingbot/strategy_v2/controllers/test_spot_wallet_retention.py \
  test/hummingbot/strategy_v2/controllers/test_quote_progress_replay.py \
  test/hummingbot/core/test_engine_diagnostics.py
make test-okx-replay
python scripts/test_postgres.py \
  test/integration/postgres/test_send_gate_progress.py \
  test/integration/postgres/test_commit_outcome_unknown.py \
  test/integration/postgres/test_scoped_recovery_fault_matrix.py \
  test/integration/postgres/test_mm_order_authority.py \
  test/integration/postgres/test_reduction_cold_recovery.py \
  test/integration/postgres/test_mm_initial_position_bootstrap.py
```

Before qualifying a candidate, run the complete stable checks and packaged
tests against the same clean commit. Reuse the built image across shards.
The commands below mirror the local suite boundaries. CI also checks JUnit
for skips and enforces a timeout per process.

```sh
set -e
make test COVERAGE_RUN_ARGS=--parallel-mode \
  PYTEST_ARGS='--ignore=test/hummingbot/connector --ignore=test/hummingbot/strategy --ignore=test/hummingbot/strategy_v2'
for suite in strategy strategy_v2 connector; do
  make test COVERAGE_RUN_ARGS=--parallel-mode PYTEST_ARGS="test/hummingbot/$suite"
done
make test-cloudrun-regression
for shard in 1/4 2/4 3/4 4/4; do
  python scripts/test_postgres.py --postgres-shard "$shard" --durations=20
done
make build-cloudrun
for shard in 1/3 2/3 3/3; do
  make test-e2e-offline OFFLINE_E2E_SHARD="$shard"
done
make test-mm-load MM_LOAD_PROFILE=probe
make test-mm-load MM_LOAD_PROFILE=all
```

See [Phase 5 evidence](../../reports/performance/mm-okx-runtime-evidence.md#phase-5--local-verification).

- [x] Run the four stable partitions, combine coverage and confirm zero
  skipped cases. Verify OpenAPI, Cloud Run configuration and regression tests.
- [x] Check all four PostgreSQL shards for complete, disjoint coverage.
- [x] Record the red test, passing test, commit and remaining uncertainty
  for each item. Confirm packaged `scoped-oom`, `automatic-recovery`,
  `pending-terminal-ws`, `shutdown-proof`, `spot-outflow` and both reduction
  scenarios. Verify upgrade and rollback with a distinct compatible previous
  image via `CLOUDRUN_PREVIOUS_IMAGE` before claiming compatibility.
- [x] Run three paired probes and the full workloads with the same fixture
  on both images. Verify all five fault windows, including database lock
  and database loss, both independently on the candidate and after load.
- [x] Pass all load budgets on the local follow-up. Previous runs failed
  `pool_wait_growth`. Reuse the first observation SELECT for idle checks
  and funding reads. Keep the original 20 ms floor and normal write fencing.
  The final [one-hour soak and fault probes](../../reports/performance/mm-okx-runtime-evidence.md#full-load-retest-on-the-local-follow-up)
  passed with a 1.64 ms median checkout p95 over the last five samples.
- [x] Compare SQL, loop lag and exchange account reads. Retain raw output
  in `build/` and a sanitized comparison with counts and exclusions in
  `reports/performance/`.
- [x] Verify local dispatch with fresh rate capacity and retain the stress
  results. The [control](../../reports/performance/mm-okx-runtime-evidence.md#separating-dispatch-time-from-rate-limiting)
  met p95 ≤ 250 ms (118 ms BUY, 186 ms SELL). Both continuous-switch runs
  exceeded 250 ms. The 11 matched slow submits spent 200–315 ms in the
  throttle. Keep the configured rate limits. Only the simulator spaces stimuli.
- [ ] Measure dispatch, last durable OPEN, replacement, eligible coverage
  and recovery time on matched sessions with complete fills and switches.
  Verify the healthy p95 dispatch target on Demo separately from throttled
  bursts. Report both distributions and the number of missing observations.
- [x] Verify the deployed Demo image and owner against Cloud Build and
  API history. See [rollout evidence](../../reports/performance/mm-okx-runtime-evidence.md#dev-rollout-and-follow-up-on-2026-12-22).
- [ ] Compare full 30-minute windows with matching profiles and activity.
  Require actual fills and switches to qualify their respective paths.
  The [earlier Demo windows](../../reports/performance/mm-okx-runtime-evidence.md#additional-demo-windows-on-00568-bbz)
  and [00574-dvg](../../reports/performance/mm-okx-runtime-evidence.md#demo-random-rotation-on-00574-dvg)
  had different steps and fill mixes. [00575-qsh](../../reports/performance/mm-okx-runtime-evidence.md#demo-spot-window-on-00575-qsh)
  reached 99.49% conditional coverage with 36 fills and two profile
  changes. Restricted time rose from zero to 748.15 s and eligible time
  fell from 1,274.93 to 877.63 s. The windows do not establish improvement.
  Demo results do not qualify Live.

**Conditional rollback procedure**

Stop rollout for an unauthorized send, financial mismatch, stale
authorization, unexpected HALT or reproducible latency regression. Preserve
evidence, fence new risk via the supported API and verify the previous
image can read current state before rollback. Reconcile before resuming.
