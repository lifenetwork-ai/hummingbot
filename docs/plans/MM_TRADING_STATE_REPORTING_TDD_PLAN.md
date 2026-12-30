# Trading state, Dashboard snapshots and transactional outbox — implementation plan and checklist

2026-12-30 · Local verification and Demo outbox rollout · Baseline `dev` at `d93071bde` · Managed PostgreSQL on Cloud Run

**Goal.** Keep the order path responsive when Dashboard publication or
historical reporting falls behind. Reduce work on the trading loop and
updates to the row used for order authorization. Preserve the evidence
required for Stop, ownership transfer, restart and Recovery.

Start with one reproducible contention test. Ship the snapshot and heartbeat
changes independently. Introduce an outbox only for work that needs durable
delivery and benefits from it in a paired test. Keep the current Python
service and PostgreSQL. Use the existing migration process for DDL and
verify normal operation with the DML-only runtime role.

## Implementation and gates

See the [local measurement report](../../reports/performance/mm-trading-state-reporting.md)
for the failing reproductions, comparisons and known limits. A checked
item describes local code and verified behavior. Deployment and sustained
operator-visible performance have separate gates in Phase 5.

| Mode set through `MM_REPORTING_MODE` | Authority row | Optional projection | Daily balances |
| --- | --- | --- | --- |
| `legacy` | Current writer and heartbeat | Current checkpoint | Direct |
| `shadow` | Legacy remains visible | Candidate writes to independent display row | Direct |
| `display` | Control and heartbeat | Fenced display row | Direct |
| `split` | Lifecycle, control, guards, baseline | Display row and observer pulse | Direct |
| `outbox` (default) | Same as split | Same as split | Transactional sample and bounded worker |
| `drain` | Legacy writer and heartbeat | Legacy checkpoint | Direct plus draining prior accepted samples |

An explicit service setting overrides the default. For a staged upgrade, pin
`legacy` until migration 033 and compatible readers are in place. The managed
writer validates the required tables before taking ownership.
The candidate row binds a private checkpoint and public display in the
same atomic replacement. Its owner generation and sequence are the
checkpoint identity. The legacy token remains separate. A public read
requires the current revision, version, session, lifecycle and a capture
no older than five seconds. Historical recovery may import the private
checkpoint across owners within a matching session and generation.

For rollback, move the writer to `drain`, verify a new legacy heartbeat,
matching session checkpoint and command receipts, then wait until pending
and failed outbox counts both reach zero. Inspect the bounded error code
before retrying a repaired sample with `reporting_outbox.retry(store, key)`.
The key must still match the original payload. Retain all three tables.
Return to `legacy` only after validation. No worker may send an order.

## Baseline before the change

| Code | Finding | Consequence to test |
| --- | --- | --- |
| [Service observer](../../hummingbot/cli/service.py) | The loop can wake early or wait 0.5 s after a turn. Steady publication already skips busy writes and runs SQL in a thread. Snapshot capture and copying still happen on the loop | Measure capture cost separately from worker and database time |
| [State publication](../../hummingbot/model/bot_state_store.py) | A publication can include command receipts, opening cash, daily balances, a private liquidity checkpoint and guard history before the final heartbeat, status and version update | Optional work can delay a fresh observation. Existing fences and lock avoidance already protect some paths |
| [Send authorization](../../hummingbot/core/bot_ownership.py) | A heartbeat update changes the PostgreSQL row version (`xmin`). An expired shared read can require another full admission check after a proven zero-row update | Count retries attributable to publication separately from real changes to authority |
| [Fee projection](../../hummingbot/model/overview_fee_projection.py) | Bounded sweeps already revisit late commits and deduplicate contributions | Reuse this recovery path and measure the incremental cost of any new delivery mechanism |

These are mechanisms found in code. A live wallet dispute, venue latency or
a price guard can produce a similar quote gap. Keep the
[wallet evidence](MM_OKX_WALLET_ADMISSION_TDD_PLAN.md) and
[runtime targets](MM_OKX_RUNTIME_OPTIMIZATION_TDD_PLAN.md#acceptance-measures)
as independent checks.

## Consistency contract

The budgets below are proposed targets for healthy operation. Time is
measured from observation or source commit, including time spent queued.

| Data | Owner and write rule | Behavior during delay or restart |
| --- | --- | --- |
| REST/WS evidence, book, inventory inputs and proposals | Capture one versioned in-memory view per decision. Revalidate before dispatch | Rebuild from current evidence and durable obligations. Block the affected action on stale or conflicting inputs |
| Owner, control version, session, Start, Switch, Stop, HALT, Recovery, risk and reservations | Keep current fenced commits, receipts and proofs | Fail closed. No Dashboard or worker result can authorize a mutation |
| Intent, `possibly_sent`, ACK, cancellation, fills, position handoff, funding ledger, drawdown peaks and executor retirement | Preserve the journal, transaction boundaries, send checks and existing batch writers | Keep uncertainty reserved. Require durable proof before releasing capital or applying credit. Never replay an exchange request from the outbox |
| Owner heartbeat | Preserve the existing observer cadence and freshness checks independently of reporting | A reporting worker cannot renew liveness. An expired or mismatched owner remains unavailable |
| Working quotes, depth and Dashboard details | Keep the latest detached sample, publish within 2 s | Omit stale values. Keep the existing 5 s freshness ceiling for liquidity and owner availability |
| Coverage and private restart data | Accumulate on every existing sample. Checkpoint every 2 s initially and on lifecycle transitions | Restore only matching data. Count any unproved interval as unknown |
| Diagnostics and timing summaries | Bounded in-memory batches, flush within 10 s | Count dropped samples and sequence gaps. Preserve immediate alerts and incident evidence |
| Guard changes, session events and opening cash | Record each observed transition and the first eligible cash baseline before coalescing display updates | Keep original event identity, time and order. A delayed consumer cannot substitute a later balance |
| Daily balances, fee, funding, PnL and executor reports | Derive from committed facts. Target 60 s for daily samples and 30 s for other aggregates | Expose observation time and incomplete results until caught up. Keep risk calculations on authoritative inputs |

## Phase 0 — Establish a repeatable baseline

- [x] **Red.** Extend [send-gate progress](../../test/integration/postgres/test_send_gate_progress.py)
  with a barrier between a shared read and the conditional send marker.
  Commit a heartbeat-only publication, then release the barrier. Record
  authorization passes and physical sends. Repeat with Stop, a new owner,
  a new session and a reservation that exhausts the budget. Verify the
  latter four cases still block the original order.
- [x] **Red.** Hold a reporting table lock, slow snapshot encoding and saturate
  the reporting worker separately. Exercise a pending Stop, an ACK and a
  fill during each stall. Use explicit synchronization instead of sleeps.
- [x] Instrument capture, copy, encode, pool wait, SQL, lock wait, commit,
  heartbeat age and event-loop delay separately. Record rows and bytes per
  publication, skipped samples, marker retries and command receipt latency.
  Use local PostgreSQL for WAL deltas and query plans. Use application
  timings on Demo when database statistics are unavailable.
- [x] Save baseline and candidate results under
  `reports/performance/mm-trading-state-reporting.md` when measurements exist.
  Record commit, image, test seed, resources, workload, counts and limitations.
  Use opaque references. Exclude credentials, private balances and raw payloads.

## Phase 1 — Keep sampled reporting work off the trading loop

- [x] **Red.** Extend [service publication](../../test/hummingbot/cli/test_service_publication.py)
  with 100 ticks during a blocked write. Verify bounded memory, newest
  sample delivery, unchanged coverage accounting and immediate control work.
  Include a guard transition A → B → A and opening cash followed by a fill.
- [x] Separate the small lifecycle and control snapshot from optional display
  fields in `_prepare_status_publication`. Check whether a display update
  is due before constructing it. Capture immutable values on the owner loop.
  Give the worker one in-flight frame and one replaceable pending frame.
  Keep live connectors, mutable strategy objects and SQL sessions on their
  owning thread. Move encoding and compression to the worker.
- [x] Preserve the sampling cadence of [liquidity](../../hummingbot/core/mm_liquidity.py)
  and [rolling coverage](../../hummingbot/core/overview_coverage.py).
  Keep transition detection, baseline capture and incident reporting ahead
  of sample replacement. Track skipped display frames separately from
  missing observations and dropped diagnostics.
- [x] Cancel or drain pending work within the existing shutdown budget.
  Force a final sample on Switch, Stop and clean handoff when possible.
  A stalled optional write cannot delay cancellation or prove a clean Stop.
  Keep the existing publication path active while testing coalescing in
  shadow mode. Enable it only once Phase 2 can publish control state on
  its own. Verify the previous writer can be restored.

## Phase 2 — Separate display data from operational state

- [x] **Red.** Pair a fresh heartbeat with an old frame, a late frame from an
  old owner, a new session with the same profile and a stale checkpoint token.
  Reject mixed results in public reads, restart, command status and Recovery.
- [x] Inventory reads of `BotState.status`, raw SQL and `read(publication=True)`.
  Keep all fields needed by [command receipts](../../hummingbot/model/admin_store.py),
  [outflow controls](../../hummingbot/model/admin_outflow.py), credentials,
  reconciliation, readiness and Recovery in the fenced control path.
  Use an explicit allowlist of display fields. Never merge arbitrary JSON
  into operational state.
- [x] Add an additive [PostgreSQL migration](../../hummingbot/model/db_migration/postgres/scripts)
  for a latest display row per bot. Include owner UUID and generation,
  session ID and generation, control version, sample sequence, source
  observation time, payload version and checkpoint token. Validate the
  schema in the [runner](../../hummingbot/model/db_migration/postgres/runner.py).
  Test populated upgrades, migration handoff and DML-only startup.
- [x] Fence writes against current ownership and session, reject older
  sequences within the same generation and read the joined result in one
  database snapshot. Preserve public redaction. Read freshness from the
  original observation time even if the worker just committed it.
- [x] Commit each private checkpoint and its public reference atomically.
  Isolate candidate tokens from legacy tokens during comparison. Preserve
  the last valid pair on rollback, contention or an unknown commit outcome.
  After an abrupt restart, record the missing interval as unknown. Never
  infer working orders from the last saved quote count.
- [x] Compare both readers on the same inputs before enabling split reads.
  Move display writes off `bot_state` only after field parity and stale-data
  tests pass. Verify display-only updates leave `bot_state.xmin` unchanged.

## Phase 3 — Isolate heartbeat writes from order authorization

- [x] **Red.** Repeat the Phase 0 race after Phase 2. Confirm whether
  heartbeat-only updates still invalidate the shared read. Exercise an
  owner that stops making progress while its reporting thread stays alive.
- [x] Add one narrow heartbeat row per bot, updated only by a completed
  owner observation under the existing ownership fence. Match owner UUID,
  generation, revision and observed control version. Invalidate the old
  heartbeat on handoff. A delayed write cannot extend a stale observation.
  Keep ownership acquisition, control acknowledgements and lifecycle
  transitions on the existing authoritative row.
- [x] Use one heartbeat selection rule for [state reads](../../hummingbot/model/bot_state_store.py),
  [Recovery](../../hummingbot/model/recovery_store.py),
  [reconciliation](../../hummingbot/model/admin_reconciliation.py),
  outflow, balances, CLI and API. Cover direct SQL and locked reads. Keep
  the five-second checks. A missing heartbeat for a migrated owner means
  unavailable, even when the legacy column contains a recent value.
- [x] Verify heartbeat-only turns do not update the authority row. Keep
  `xmin` comparisons, zero-row handling, fresh admission after real changes
  and final transport checks intact. Verify one physical dispatch in the
  stable case and zero after lost authority. Preserve the five-connection
  [runtime pool ceiling](../../test/integration/postgres/test_runtime_pool.py).
- [x] Qualify legacy and split reads per owner generation. Enable the new
  writer only when all serving readers understand it. During rollback
  return to legacy publication under a compatible owner before retiring
  the new reader. Require a fresh matching observation before readiness.

## Phase 4 — Move derived reporting to bounded workers

Use the cheapest durable source for each consumer. Reuse committed records
when the reader can recover missing work by scanning them in bounded batches.
Use a transactional outbox for a captured fact that would otherwise be
overwritten before the worker reads it.

| Consumer | First implementation | Recovery and comparison |
| --- | --- | --- |
| Daily balances | Pilot one `balance_sample_due` outbox event per accepted reporting sample. Keep the current due rules, timezone, currency scope and first [session cash baseline](../../hummingbot/model/account_balance_changes.py) | Freeze validated input at observation time. Compare [daily rows](../../hummingbot/model/admin_reporting.py) across midnight, a restart and a late previous-day sample. Compare with direct upserts |
| Guard history | Keep [MMEvent](../../hummingbot/model/mm_event.py) as the durable transition source, including its original sequence. Derive optional summaries in the worker | Compare A → B → A, pagination, duplicate delivery and overlapping owners. Preserve synchronous session events used by Stop and Recovery |
| Fees, funding, executor statistics and reporting PnL | Start from committed fills, bills and executor records. Reuse the [fee worker](../../hummingbot/cli/overview_fee_cache.py) and contribution deduplication where applicable | Compare exact totals against source queries with late and corrected records. Add a delivery hint only if bounded scans miss the measured cost or freshness target |

- [x] **Red.** Kill the producer before commit and just after commit. Kill
  the worker before applying the report and between applying it and marking
  delivery complete. Repeat with two workers, a lost commit response, a
  duplicate event and reversed commit order. Require eventual parity and a
  single contribution per source fact.
- [x] Add a versioned PostgreSQL outbox with a unique source key per
  consumer, bot, environment, account scope and immutable event identity.
  Store source time, minimal payload or durable reference, retry count,
  next attempt, bounded error code and completion time. Index due work
  separately from completed rows. Keep payloads private and schema-validated.
- [x] Insert the event in the same transaction as acceptance of the source
  fact. For the pilot, atomically advance the reporting sample marker
  with the event under the owner fence in an independent reporting
  transaction. Advance the in-memory due signature only after commit.
  Leave it due on failure and expose an observation gap if capture is lost.
  Never queue an event per tick or add a blocking outbox dependency to
  order submission. Keep `RuntimeJournal.applied` exclusively for its
  existing [financial semantics](../../hummingbot/model/runtime_journal.py).
- [x] Claim small due batches with `FOR UPDATE SKIP LOCKED` in the existing
  optional database lane. Commit each idempotent projection and its
  completion marker together. Start with one worker, at most 32 events
  per claim and one batch per turn. Yield between batches and use finite SQL
  and lock deadlines. Never hold a claim across HTTP calls. Test the
  [control priority](../../test/integration/postgres/test_admin_control_priority.py)
  and [financial priority](../../test/integration/postgres/test_publication_financial_priority.py)
  paths with a saturated backlog.
- [x] For latest values, reject older source versions. For aggregates,
  deduplicate by source identity, apply corrections once and accept late
  history from a previous session within its original scope. A maximum
  sequence number alone cannot prove completeness.
- [x] Bound retries with backoff. Isolate invalid events, report incomplete
  scope, oldest pending age, depth, retry and failure counts. Test replay
  after repair. Prune only completed deliveries in small batches after
  the replay horizon, retaining idempotency evidence through possible
  redelivery. Pause optional production at a tested capacity limit,
  flag gaps and reconcile from source where possible. Never discard
  unprocessed rows or silently report a missing period as complete.
- [x] Keep direct writes if the pilot adds cost without reducing contention
  or improving freshness. Record the comparison and chosen mode per consumer.

## Phase 5 — Prove safety, performance and rollback

Run the following suites against the same candidate. Cover Spot,
Perpetual, shared accounts, scheduled Switch, Stop, uncertain orders,
late fills, database outage, SIGKILL, cold Recovery and owner replacement.

- [x] Run the focused publication, send barrier, outbox, balances and
  reporting integration tests on disposable PostgreSQL (260 passed).
- [x] Run all stable suites, merge coverage and verify replay and API contracts.
- [x] Run all four PostgreSQL CI shards within their existing time limits.
- [x] Run all three offline E2E shards against the same application image.
- [x] Verify the full isolated load suite with the outbox pilot enabled.
  Four healthy windows and five fault cases passed in one run.
- [x] Replay the same load with reporting idle, normal, blocked and catching
  up. Compare baseline, split publication and split publication with the
  outbox pilot. Repeat each paired run three times with fixed CPU, pool,
  input trace and Dashboard query rate. Keep results for every run.

### Deployment gates

The initial deployment kept the original settings. The operator then
selected `outbox` directly for Demo. This verifies the selected mode and
leaves the intermediate rollout comparisons open. Live was unchanged.

- [x] Verify the deployed revision, traffic, startup and logs with unchanged
  Demo settings. [Commit `394c3fed8` passed CI](https://github.com/lifenetwork-ai/hummingbot/actions/runs/52715057355).
  Demo revision `00633-bb6` served all traffic. See the
  [30-minute observation](../../reports/performance/mm-trading-state-reporting.md#demo-verification-in-legacy-mode)
  for startup, readiness and remaining warnings.
- [x] Confirm `MM_REPORTING_MODE=outbox` on Demo revision `00634-mlw`,
  100% traffic, ready probes, quoting and fresh daily balance updates.
  See the [outbox observation](../../reports/performance/mm-trading-state-reporting.md#demo-verification-in-outbox-mode)
  for remaining warnings and the partial submission timing capture.
- [ ] Release in order through additive schema, compatible readers, shadow
  comparison, split display, split heartbeat and one reporting consumer
  at a time. Use isolated shadow rows and compare by source identity.
  Keep one writer of each authoritative result. Do not double-count the
  temporary dual-write cost as steady-state performance.
- [x] Rehearse rollback during a pending report, a queued Stop and an owner
  change. Disable new producers, retain pending work, drain or resume with
  a compatible worker and verify totals. Restore legacy readers only after
  a matching legacy publication and checkpoint exist. Keep additive tables
  through the rollback window. No manual edits to financial state.
- [ ] After an approved Demo rollout, collect matched full 30-minute
  windows, including a profile change and actual fills. Record revision,
  session, owner changes and coverage readiness. Leave missing workloads
  open. This plan provides no Live rollout approval.

### Acceptance checklist

Record count, p50, p95, p99 and maximum by side and market. Separate
healthy, restricted, unknown and faulted intervals. Check an item only
after recording its failing case, passing test or measurement and commit.

| Gate | Evidence required |
| --- | --- |
| Safety | Zero unauthorized sends, duplicate financial effects, unproved releases, stale control acknowledgements or weakened Stop and Recovery checks |
| Isolation | Zero authority-row updates and marker retries caused solely by display or heartbeat writes in the split-mode race. No extra pool capacity. No reporting SQL on the trading loop |
| Cost | Lower p95 loop capture time and fewer authority writes per 1,000 submissions under matched load. Compare total SQL, WAL bytes, CPU and pool wait including worker catch-up. Reject a cost regression without a measured benefit |
| Freshness | Healthy p99 meets the budgets above. Stalls become visible as stale or incomplete. Demonstrate catch-up after a 60 s worker pause while new work continues, exact totals and bounded memory |
| Order latency | Healthy proposal to first HTTP write p95 ≤ 250 ms, p99 ≤ 500 ms. Healthy fill to durable OPEN p95 ≤ 1 s, p99 ≤ 2 s. Report ACK, cancel, last ladder OPEN and Stop separately |
| Continuity | Healthy handoff ≤ 2 s per side. Require `measurement_ready` and ≥ 99% eligible two-sided coverage. Report actual working time, conservative coverage and eligible, restricted and unknown seconds. Explain gaps over 5 s |

Stop promotion on any safety mismatch, unbounded backlog, stale evidence
presented as current or regression in control progress. Keep unmet latency
and coverage targets open even when database work improves.

## Local verification commands

Run in the compiled Hummingbot environment with Docker available. Start with
the failing case for each phase. Add the new test files to the focused runs.
The [CI workflow](../../.github/workflows/workflow.yml) defines stable test
splits, coverage and artifact checks.

```sh
set -e
python -m pytest -q \
  test/hummingbot/cli/test_service_publication.py \
  test/hummingbot/core/test_mm_liquidity.py \
  test/hummingbot/core/test_overview_coverage.py \
  test/hummingbot/cli/test_submission_stream.py
python scripts/test_postgres.py \
  test/integration/postgres/test_split_reporting.py \
  test/integration/postgres/test_reporting_outbox.py \
  test/integration/postgres/test_send_gate_progress.py \
  test/integration/postgres/test_publication_payload.py \
  test/integration/postgres/test_owner_publication_contention.py \
  test/integration/postgres/test_publication_financial_priority.py \
  test/integration/postgres/test_admin_daily_retry.py \
  test/integration/postgres/test_account_balance_changes.py \
  test/integration/postgres/test_overview_fee_projection.py \
  test/integration/postgres/test_overview_reporting_isolation.py
mkdir -p build
HBOT_PERFORMANCE_REPORT="$PWD/build/reporting-trace.json" \
  python scripts/test_postgres.py test/integration/postgres/reporting_benchmark.py -v
export COVERAGE_FILE="$(mktemp -d build/reporting-coverage.XXXXXX)/.coverage"
make test COVERAGE_RUN_ARGS=--parallel-mode \
  PYTEST_ARGS='--ignore=test/hummingbot/connector --ignore=test/hummingbot/strategy --ignore=test/hummingbot/strategy_v2'
for suite in strategy strategy_v2 connector; do
  make test COVERAGE_RUN_ARGS=--parallel-mode PYTEST_ARGS="test/hummingbot/$suite"
done
coverage combine
make test-okx-replay
make swagger-backend-check
for shard in 1 2 3 4; do
  python scripts/test_postgres.py --postgres-shard "$shard/4" --durations=20
done
make build-cloudrun
for shard in 1 2 3; do
  make test-e2e-offline OFFLINE_E2E_SHARD="$shard/3"
done
python scripts/test_mm_load.py --image hummingbot-cloudrun:local \
  --profile all --reporting-mode outbox
```
