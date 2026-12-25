# LIFE MM local load testing

Workload, commands and acceptance budgets for offline verification. Historical
results and measured fixes are in [the load report](../reports/performance/life-mm-load-tests.md).

For nonzero history, the main load runner first uses MM Start and Stop on
the empty fixture and verifies its runtime checkpoint. Without that proof
the first startup after seeding treats the synthetic fills as legacy history
and a database fault cannot exercise automatic recovery. Preparation then
performs a planned **full service stop and start before measurement**.
It preserves the verified empty-DB outflow origin when enabled,
requires acknowledged MM Stop, clean process exit, released ownership, no app DB
connections and no pending orders, then seeds the original history and runs
CHECKPOINT while the service is offline. Normal startup/migrations must acquire
a new owner generation with stopped intent, no recovery block and fresh role
metrics before the usual workload commands can run. No recovery reset or intent
rewrite is used. A failed seed/CHECKPOINT leaves the service offline; unexpected
child failure/restart prevents workload admission.

`result.json.history_preparation` retains stages, timestamps, row counts,
offline checks and owner generations. The administrative fixture seed/CHECKPOINT
has a 180s Docker-command budget; runtime statement/lock/I/O deadlines are
unchanged. Rows, timestamp generation, outflow expiry, offered rates, durations
and acceptance thresholds remain unchanged. A slow preparation that misses the
original active-outflow condition still fails rather than re-dating its rows.
The planned setup restart is separate from an unexpected in-window restart.
Earlier concurrent-seed failures and the intentional WAL-pressure diagnostic
remain retained; this change does not qualify a new measured hour by itself.

Main load, reporting isolation, production control, random handover, memory and
process-isolation diagnostics use the same preparation helper. Verification and
its scope are recorded in the [offline preparation correction](../reports/README.md#historical-records) (Git: `reports/investigations/mm-owner-publication-timeout.md`).

For the separate **single-service process-isolation experiment**, run
`make test-mm-process-isolation MM_PROCESS_CPUS=1 MM_PROCESS_SECONDS=90`
and repeat with `MM_PROCESS_CPUS=2 MM_PROCESS_SECONDS=180`. The script uses
test-only wrappers for one combined process versus an API/engine process pair
inside the same container; it retains the existing engine, API and SQL. It adds
a controlled 2.5s engine-loop stall and critical-child death tests on the isolated
exchange. This is an architectural diagnostic, not a deployment entrypoint or
the final hour gate. Healthy latency/error violations remain nonzero failures.
Raw artifacts go under `build/mm-process-isolation/`; the
[experiment report](../reports/README.md#historical-records) (Git: `reports/investigations/mm-process-isolation-experiment.md`) records its
scope and unresolved limits.

The ordinary runtime now supervises API and engine independently inside one
container. Current integration evidence and open final gates are in
[supervision verification](../reports/README.md#historical-records) (Git: `reports/release/mm-service-supervision.md`); the prototype
experiment above does not replace actual shipping-role verification.

Healthy load also checks daily-statistics freshness. HTTP 200 with an explicit
`freshness: "stale"` counts as an unexpected error and fails the unchanged
zero-error gate. Bounded reporting fallback is useful for operator UX, but does
not count as healthy reporting availability or close the SQL timeout limitation.

Run with the compiled environment and Docker available:

Keep the host awake for continuous acceptance (on a Mac, leave the lid open and
connect power). Run a sleep assertion in a foreground tool/session tied to the
gate process; a detached child may be cleaned up when its launcher exits.
A sixty-minute soak needs at least 55 valid minute samples with strictly
increasing finite wall-clock timestamps and no gap over 90 seconds. Host sleep,
clock reversal or missing timestamps invalidate that acceptance even if enough
active-time samples are eventually collected. This adds a continuity check;
offered rates, durations, latency/error and resource budgets remain unchanged.

Fill generation stops at the end of each measurement window. Drain waits for
already-dispatched requests; it must not create new fills afterward to meet a
quota. Results expose `fill_target_shortfall` and
`fill_drain_policy: "await_dispatched_requests_only"`. Fixed-profile throughput
budgets still reject insufficient delivered fills; Random-soak rates remain
observational around scheduled admission gaps. Actual stuck requests still fail
the ten-second drain and zero-error checks. Historical runs with the old
post-window catch-up behavior retain their original results; see the
[producer investigation](../reports/README.md#historical-records) (Git: `reports/investigations/mm-random-handover.md`).

```sh
make build-cloudrun
make test-mm-load
# Short diagnostics only:
make test-mm-load MM_LOAD_PROFILE=probe
# Add operator-history/configuration polling to the same diagnostic workload:
python scripts/test_mm_load.py --profile probe --probe-seconds 60 --history-rows 100000 --operations
```

For opt-in volatility defense, use the dedicated image scenario and the same
declared load budgets. The fixture uses three 50/30/20 levels per side, synthetic
one-second candles and explicit defense thresholds; production YAML is untouched.

```sh
python scripts/test_e2e_offline.py --scenario volatility-defense --trading-env demo
make test-mm-load-defense MM_LOAD_PROFILE=probe
# Full mixed/burst/sixty-minute/fault gates with the existing enhancements enabled:
python scripts/test_mm_load.py --image YOUR_TESTED_IMAGE --profile all \
  --enhancements --volatility-defense --operations --gc-diagnostics \
  --cpus 2 --daily-cache-ttl-seconds 15
```

The dedicated scenario covers partial fills, deliberately delayed cancellation,
first terminal proof before replacement, paused candle outage, clean restart,
Stop/new continuous random session, fresh-data recovery and spot/perpetual/both.
It compares one ledger snapshot at a time; separate reads during replacement
cannot establish a consistent count/allocation observation. The simulator keeps
the first cancellation terminal timestamp separately from later duplicate acks.
The optional fixture changes the expected working-level count from eight to
twelve; offered rates, healthy error/latency budgets and full durations stay the
same. Intentional defense fault windows do not replace healthy acceptance.

With `--volatility-defense`, the full fault profile also runs a separate
90-second window at the existing read load: reduced allocation, extreme-volatility
pause, stale candles while paused and fresh-data recovery. It compares controlled
volatility-input timestamps with independent first terminal-cancel acknowledgments
(a conservative upper bound on decision-to-cancel, with the same 5-second budget
on the responsive simulator). It separately observes the first joint pause;
if widening has already canceled all quotes, pause-only latency is not applicable.
It verifies durable latches/no submissions during the outage and retains filled
exposure. This window is additional to the
unchanged healthy mixed/burst/sixty-minute gates.

With opt-in close-first, a complete cohort can contain fewer than twelve orders:
it must retain every OPEN level and reserve exactly the remaining owned CLOSE
quantity, without duplicate or excessive reservations. OPEN sizing reductions
retain the original five-second input-to-first-terminal bound. A small CLOSE
can remain valid after sizing shrinks; its spread-restriction cancellation is
measured from the independently logged first `reduced` controller decision, also
within five seconds. The all-order input upper bound remains recorded separately
and must not be presented as satisfying that older uniform measurement. Extreme
pause still cancels every working quote within its existing decision budget.
Failed predecessor executions remain failed when the corrected host fixture is
qualified separately on the same runtime image.

`CLOUDRUN_IMAGE` selects the deployment artifact. Full profiles pin its registry
manifest through a disposable loopback-only registry, then remove the registry.
Probe uses its immutable image ID and cannot count as final acceptance. Reports
are sanitized JSON under `build/mm-load/<run>/`; failures retain logs and exit
nonzero. Every test container/network is cleaned in `finally`. No local `.env`
or real exchange credentials are used. Application, PostgreSQL, exchange and
client run on an internal Docker network with dummy Demo credentials.

`--operations` preserves the original eleven-route read population and all its
budgets. In addition to the existing event/liquidity reads, it adds one command
list, session list and pinned-configuration read per second. The additional reads
share the auxiliary latency/error gates and have per-route measurements. This
bounded multi-widget workload is not a replacement for the unchanged hour soak
or an actual FE browser test.

The gate reuses the deployment-image E2E harness, real OKX adapters, real recorder,
session/ownership guard, V2 executors and PostgreSQL schema runner. Its simulator
has no database access and records its own order/fill/fee/position truth. It is
scripted test infrastructure, not a matching engine. Runtime instrumentation is
an explicitly mounted test wrapper around the normal service entry point. It
measures SQL/pool/recorder/handler timing and book queues without replacing
trading decisions or adding a production metrics endpoint.

## OKX order and wallet replay

The stable connector tests cover 64 deterministic event sequences. Backend
CI also runs `make test-okx-replay` with 2,048 sequences outside coverage
to limit tracing overhead. Sequences start at `PENDING_CREATE` and vary the
order of the first venue ACK, client-ID cancellation and checkpoint restore.
Each sequence mixes a Spot or Perpetual BUY or SELL with
partial execution, duplicate fills, cancel and terminal messages, late ACKs,
an order checkpoint round trip, conflicting BTC and USDT updates and signed
wallet reads. After every event the test checks the venue ID, fill totals, cancel and
terminal states and which balances the admission gate trusts. A fresh signed
read and complete execution evidence must eventually settle the sequence.

Run a five-minute soak with `make test-okx-soak`. To run an hour starting
at a different seed, use `make test-okx-soak OKX_SOAK_SECONDS=3600 OKX_SOAK_SEED=1000000`.
The runner reports the failing seed. Reproduce that sequence on the same
Python version with the command below, replacing 2048 with that seed.

```sh
python -m test.hummingbot.connector.okx_lifecycle_replay --seed 2048 --cases 1
```

To reproduce wallet timing from Cloud Logging, export the relevant revision
and connector to a local JSON array. Keep the export outside the repository.

```sh
python -m test.hummingbot.connector.okx_lifecycle_replay --cloud-log /tmp/wallet.json
```

Use `--perpetual` for a Perpetual export. Each supported
`okx_wallet_recheck` / `wallet_signed_conflict` event (INFO or WARNING) supplies the asset,
account and currency clocks, WebSocket frame clock and changed field names.
The runner uses synthetic amounts and simulates a lagging read when the frame
is newer, followed by a covering read. For `balance_projection` it inserts a
synthetic freeze one millisecond before the frame to check that a return to
the original amounts still requires a covering read. It reports unsupported conflicts and
fails if none can be replayed. These events cannot reconstruct the original
balances or intervening events. This offline check exercises the tracker,
wallet merge and admission observations. PostgreSQL and full process restarts
are covered separately by integration and deployment-image tests.

## Workload and resources

For the focused E0 availability matrix, run
`python scripts/test_e2e_offline.py --image <image> --scenario availability --trading-env demo`.
It uses the same disposable PostgreSQL/internal exchange network and real service,
with an explicitly mounted test wrapper injecting read-only startup failures,
optional report/snapshot/check-claim errors and a failed controller task. Required
feed staleness comes from the simulator. It checks process survival, automatic
recovery, preserved session anchors/deadline and durable HALT for the failed
trading task. The wrapper is test-only; it adds no production fault endpoint and
does not replace a full load/soak gate. `--scenario all` includes this matrix.

E1 adds the `quote-guards` simulator scenario to `--scenario all`. It explicitly
enables strict guards, includes bot orders in observed depth, and tests own-only
liquidity, joint cancellation, manual breakout, deviation, partial fills, delayed
resume and a clean restart retaining anchors/deadline. Run it independently with
`python scripts/test_e2e_offline.py --image <image> --scenario quote-guards --trading-env demo`.
The diagnostic `python scripts/test_mm_load.py --image <image> --profile probe
--strict-guards` enables the policy on the ordinary short load workload. Its
effective YAML and flag are retained with evidence. Default production guards
remain disabled; this probe does not certify E6 mixed/burst/sixty-minute acceptance.

E2a adds `--scenario drawdown` to the image matrix. It checks partial-fill
preservation, retained perpetual valuation after switching to spot, stale-feed
wait/recovery, clean restart and durable risk HALT. The probe's `--drawdown` flag
explicitly sets test-only global/controller limits and can be combined with
`--strict-guards`. The effective YAML is retained; production limits remain
disabled by default. It is a short diagnostic, not a replacement for E6.

E2b adds `--scenario spot-outflow` to the image matrix: partial BUY, fee/rebate,
BUY-only cap, funded SELL recovery, terminal proof, cold restart and market-mode
changes. Explicit `--spot-outflow` enables explicit spending limits and binds
the empty test DB before seeding yesterday's historical rows. It can be combined
with `--drawdown --strict-guards`; it never bypasses the legacy-origin wait.

The current default bot policy is 2 CPUs and 2 GiB (`--cpus 1` remains available
for explicit comparison); PostgreSQL has 2 CPUs / 512 MiB; simulator and load
client each have 1 CPU / 512 MiB. The existing daily reporting cache is explicitly
set to 15s by this harness; the shared application default remains 5s. Make also
exposes `MM_LOAD_CPUS` and `MM_LOAD_DAILY_CACHE_TTL_SECONDS`. Earlier reports keep
their original one-CPU/cache policies; do not attribute a difference between
different policies solely to process separation. Total DB slots remain five:
API two, engine three. Swap limits equal memory limits. Record the host
architecture, amd64 emulation, immutable image identity, source/fixture hashes
and effective YAML. Seed 100,000 closed orders and 100,000 fills from yesterday,
using natural PostgreSQL NUMERIC units. Older recorded runs used the prior
scaled-six schema; each report retains its original image/schema scope. Both
markets and the deployed weighted basket run throughout the fixed workload. Tiny partial fills retain
the actual inventory/exposure limits without requiring unrealistic virtual capital.

- Warmup: 5 real minutes; mixed: another 15 real minutes. Ten FE workers receive
  an open-loop aggregate 20 reads/s, while the exchange sends 100 aggregate book
  updates/s and one valid partial fill/s. History pages include limits 1/100/500;
  daily statistics and cached V2 performance are polled alongside status/accounts.
- Bursts: 90 seconds, including 10 seconds at 500 book updates/s, older/duplicate
  fill replay, ten simultaneous retries of one command, ten stale-version
  conflicts, and actual switch/stop/start completion under concurrent reads.
- Soak: 60 real minutes in both markets, random steps every 600 seconds and a
  finite two-hour session. Rates are recorded across intentional admission gaps;
  the fixed mixed window is the sustained-rate acceptance window. Synthetic
  fills pause during the five seconds before a scheduled step handover and while
  admission is closed; the generator catches up afterward. This isolates healthy
  recovery from the separate fill-during-shutdown uncertainty/HALT regression.
- Separate 20-read/s fault windows interrupt a basket source, restart the owner,
  expire a session while book events queue, block DB reads with a real table
  lock and stop PostgreSQL. Fault errors are retained separately from healthy
  latency/error acceptance. After DB loss the service must fail closed.
  With a verified checkpoint the successor must reconcile previous orders
  before resuming. A retained HALT fails this recovery scenario.

An observational reconciliation runs once per healthy window while fills may
continue. A concurrent-state `incomplete` report is valid; it must finish within
its existing bounds and never mutate control or trading state. End-of-window
checks compare independent unique fill identities, base/contract units, prices,
fees and actual perpetual positions with PostgreSQL/API observations. Daily
counts include both seeded history and live test fills, and real daily balance
snapshot writes must exist. FE polls must not create per-request exchange reads.

## Budgets declared before final execution

Healthy aggregate reads and command acceptance: p95 ≤500 ms, p99 ≤1 s and no
unexpected errors. Actual stop/cancel ≤5 s; actual start/switch ≤15 s. Record
per-route latency as well, so a slower individual endpoint remains visible.
Offered and achieved rates are separate. Market rate uses the simulator's
monotonic counter observation interval, with one four-book batch permitted at
the measurement boundary. A short diagnostic never replaces the full durations.

The normal-window counter markers use the existing lightweight `/market-metrics`
endpoint, after financial-ledger/status preparation and before final ledger
collection, matching the burst counter source. Record both actual counter and
monotonic timestamp snapshots in each result. This avoids charging pre-workload
ledger serialization to the producer; financial before/after ledgers still verify
fills and account-read counts. It does not change offered rates, window durations,
the four-frame tolerance or acceptance limits. A slow producer still fails. Older
ledger-marked attempts retain their original results and are not reclassified.

Burst book backlog must return to its steady queue within 10 seconds. Peak bot
memory ≤1.5 GiB. For supervised roles the aggregate uses cgroup current/peak,
including page cache; separate per-role RSS avoids double-counting shared pages.
Missing/stale role metrics cannot certify a window. Timing distributions use
the maximum per-role quantile, not an exact pooled percentile. Minute samples
preserve CPU, memory, loop lag, event age/backlog,
recorder latency, query counts, pool checkout latency and PG connections/locks.
Soak requires at least 55 minute samples. Comparing the first/last five samples,
median RSS growth must be ≤64 MiB, book backlog ≤max(10, initial+4), and pool
checkout p95 ≤max(20 ms, initial+5 ms). Pool timing includes pre-ping/checkout;
it is not a pure server execution measurement. Existing bounded query-count
checks remain: order pages ≤3 SQL statements, fills and cached performance ≤1.
The supervised hour gate also requires stable PID for each of supervisor,
engine and API; per-role median RSS growth ≤64 MiB, thread growth ≤4 and file
descriptor growth ≤8. A deliberate recovery fault belongs in its separate
classified window, not in the healthy hour.

## Opt-in causal diagnostics

For a lower-overhead GC-only diagnostic, add `--gc-diagnostics` to a probe:
`python scripts/test_mm_load.py --profile probe --probe-seconds 300 --enhancements --volatility-defense --operations --gc-diagnostics`.
The mounted test wrapper retains at most 128 generation-two collection timings,
including wall and collecting-thread CPU time, in runtime metrics. It does not
record object references, enable span tracing or change GC policy/thresholds.
This is test instrumentation; it adds no production environment setting or API.
Compare identical workloads and keep diagnostic results separate from full
untraced release acceptance.

```sh
make test-mm-load MM_LOAD_PROFILE=mixed MM_LOAD_TRACE=true
make test-mm-load MM_LOAD_PROFILE=soak MM_LOAD_TRACE=true
python scripts/analyze_mm_load_trace.py build/mm-load/<run> --window mixed
```

`--trace` adds a test-only writable output mount; the bot filesystem remains
read-only. Request IDs link client scheduling/network timing to server spans
for pool checkout, SQL, commit/rollback, recorder and existing observation tasks.
A watchdog samples the event-loop stack during stalls above 200 ms, GC pauses
and cgroup CPU counters. One additional PostgreSQL connection in the existing
client samples activity, waits and blocking PIDs every 250 ms. No extra service
or production endpoint is added. SQL bind parameters, request bodies, credentials
and frame locals are excluded; literal SQL values are redacted.

Server roots below 100 ms are discarded; retained roots have at most 128 spans.
Each JSONL stream has a 128 MiB limit and a 2,048-record nonblocking queue;
dropped records/spans and sampler errors are reported. Client data appends across
warmup and mixed windows. Trace files, hashes and runtime samples stay under
ignored `build/mm-load/<run>/trace/`. Keep portable findings under `reports/`.
The analyzer excludes startup using the workload's monotonic window and matches
wait observations by backend PID and overlapping time. Stack/SQL/CPU overlap is
observational evidence; a missing wait between samples does not rule out DB I/O.
Nested span durations and async thread CPU are inclusive and must not be added.
Tracing consumes CPU/I/O and adds one database connection; traced timings must
be identified as such, with original latency budgets unchanged.

For complete diagnostic windows even after latency-budget violations, use
`python scripts/test_mm_load.py --profile mixed --trace --keep-going` (and then
`--profile soak`). `--keep-going` preserves failures and the final nonzero exit.
The analyzer retains up to twenty slowest requests plus twenty failed requests,
so timeouts keep their server correlation when queued successes rank slower.


## Bounded probe incident analysis

Use `--incident-diagnostics` for the existing flight recorder instead of
`--trace`; the two modes are mutually exclusive. For a short diagnostic:

```sh
python scripts/test_mm_load.py --image hummingbot-cloudrun:probe-review \
  --profile probe --probe-seconds 300 --diagnostic --enhancements \
  --volatility-defense --operations --incident-diagnostics
python scripts/analyze_mm_load_trace.py build/mm-load/<run> --window probe --incidents
```

Incident history remains bounded to256 records/512KiB per role, with a256-record
writer queue and32MiB disk ceiling. Of that disk ceiling,8MiB is reserved for
probe failure/recovery, loop-stall and GC evidence. Reservation does not eliminate
queue or file exhaustion; summaries expose dropped records by kind. Append mode
counts existing bytes before admitting more records. Retained child spans are
the longest within the existing capacity (16 in incident mode,128 in full trace),
returned in completion order with omitted-span counters.

Incident capture holds its producer lock only for bounded history/state updates.
It snapshots immutable serialized history, then decodes and submits it outside
the lock so watchdog output cannot hold up an engine producer acquiring that
lock. A flush can temporarily retain one additional bounded history snapshot.
Concurrent live events may reach the sink before older history; analyzers use
event timestamps rather than file order. This removes that lock dependency,
not all tracing CPU, GIL contention or sink overhead.

Every outflow-advance call contributes scalar timing/count metrics, while only
completed calls lasting at least100ms allocate detailed leaf spans. In-progress
work remains visible through enclosing spans and watchdog stacks. Phase timings
also distinguish ownership checks, fill storage and market-state checkpoints.
Scalar deques retain at most12,000 samples; counters cover all observed calls.

The incident analyzer deduplicates shared supervisor markers, handles sequence
resets and reports missing recovery explicitly. It selects same-role context
including one second before a reported timeout; `intersects_transition` labels
whether a retained interval actually intersects the failure/recovery markers.
Observed transition time is not quote downtime, and overlap is not causation.
Inspect loss counters before drawing conclusions. A short probe does not replace
the full release/hour gate. See the [verified follow-up](../reports/README.md#historical-records) (Git: `reports/investigations/mm-engine-probe-latency.md`).

## MM activity and independent quote observations

Process/PID continuity does not prove continuous MM execution. For a bounded
offline diagnostic, opt in without changing the shipping service or health rules:

```sh
python scripts/test_mm_load.py --image <image> --profile probe --probe-seconds 180 \
  --enhancements --volatility-defense --operations --incident-diagnostics \
  --incident-max-captures 128 --mm-activity
python scripts/analyze_mm_load_trace.py build/mm-load/<run> --window probe --incidents
```

`--mm-activity` requires the probe profile and incident capture. It is test-only,
disabled by default, and never qualifies as a new full release/load acceptance.
There is no new production `.env` or API setting. Existing shipping R1/R2 results
keep their original image and fixture scope.

The existing test wrapper records strategy tick and LIFE controller-cycle start
gaps/durations, instance identity and readiness, plus OKX spot/perpetual connector
submit/cancel call-to-return wall time. Errors, cancellation and false returns
stay distinct. A completed tick does not prove quote admission; connector return
does not prove terminal cancellation, and its timing excludes work before that
connector method was entered. Only order/controller/connector identity, readiness
and timing are recorded; request payloads, balances and credentials are omitted.
Runtime counters/maxima cover process lifetime through the latest export,
including startup and command preparation. Per-incident timestamps provide the
separate context window; missing completion events are not zero-duration calls.

An independent task in the load-client container samples simulator live quotes
once per second, even while the engine is paused. Age starts at simulated venue
acceptance, using the shared Linux-kernel monotonic clock; request/response bounds
validate clock alignment. Filled/canceled quotes leave the active set. Simulator
cancel request-to-terminal timing is recorded separately from connector RTT.
Resting age alone does not mean a price is stale or a refresh is overdue.

Tracking holds at most256 live identities and256 terminal events; overflow and
terminal-history eviction counters are explicit. Client output is bounded to16MiB
with a128-record queue; engine activity uses256 recent scalar events and weak
runner references, alongside the existing bounded incident recorder. Samples and
their errors are excluded from the original API latency population and add one
simulator read per second. This added measurement work must be stated when
comparing diagnostic runs. Diagnostic I/O/readiness-observation failures do not
change original trading-call returns or exceptions.

Incident analysis includes engine activity for both engine and API probe episodes,
with bracketing venue samples, sample gaps, call outcomes and terminal observations.
Events are deduplicated and capped per episode; missing clocks/tracking/samples
and retained loss counters remain visible. Old runs return `not_instrumented`,
not zero MM downtime. Discrete observations cannot prove uninterrupted quoting.
These simulator timestamps do not measure remote OKX latency, real matching,
market-price validity or profitability. An injected engine pause is a separately
classified fault diagnostic and must never be reported as a healthy acceptance.

The quote-replacement follow-up additionally keeps `incidents/mm-activity.jsonl`
for the whole bounded probe: an8MiB archive with a128-record queue and explicit
loss summary. It records nonempty stop proposals (refresh, spread invalidation,
readiness/inventory and early stop) and executor shutdown spans with initial
tracked order identities and final terminal-state checks. This allows examining
quote gaps even when no private health probe fails. Proposal markers are decisions,
not proof that the corresponding request reached the venue. This extra archive
is enabled only by `--mm-activity`; ordinary shipping/load defaults are unchanged.

## Quick CPU replay before long-run acceptance

`python scripts/benchmark_admin_serialization.py --baseline <previous-admin-models.py> --output <result.json>`
compares the real order/fill DTO implementations with counterbalanced repetitions
and identical JSON outputs. `scripts/replay_mm_executor_reports.py` reuses the
existing report math on a stored offline executor batch without starting actors
or a database. These isolate small stages; their scope excludes live scheduling
and does not replace the zero-error soak gate. Commands, excluded state and the
measured iteration are in the [short diagnostic review](../reports/README.md#historical-records) (Git: `reports/investigations/life-mm-short-repro-review.md`).

The test wrapper also measures separate pool queue/connect/pre-ping operations
and wall/thread CPU for executor reports and response validation/serialization.
Synchronous stage CPU includes child work; operation timings include scheduling.
Maxima from different calls must not be added.

## E6 all-feature acceptance

Use the cached final image manifest (or a tag that resolves to it):

```sh
# Same all-feature gate through Make (MM_LOAD_PROFILE defaults to all):
make test-mm-load-enhancements CLOUDRUN_IMAGE=<image>
# Short diagnostic, including the active expiry burst:
python scripts/test_mm_load.py --image <image> --profile probe \
  --probe-seconds 150 --enhancements --trace
# Final unchanged window durations: warmup 300s, mixed 900s, burst 90s,
# random soak 3600s, followed by separately classified fault windows.
python scripts/test_mm_load.py --image <image> --profile all --enhancements
```

`all` selects every time window; the enhancement fixture is selected separately.
`make test-mm-load MM_LOAD_ENHANCEMENTS=true` is equivalent to the dedicated
target. `MM_LOAD_TRACE=true` remains opt-in. Successful fault cases are saved
individually and into the root result as they finish, even if a later case fails;
partial evidence never marks the overall run passed. Command failures retain the
last receipt and readiness reason without dumping request/configuration payloads.

E6 release acceptance uses the ordinary bounded instrumentation without the
opt-in diagnostic tracer, matching the production default. Add `--trace` for
request/SQL/GC investigation and label those results separately. The accepted
full profile and retained cold/traced stress failures are recorded in the
[E6 verification report](../reports/README.md#historical-records) (Git: `reports/implementation/life-mm-e6-verification.md`); passing the
ordinary gate does not certify a traced soak.

`--enhancements` selects explicit test-only strict/bootstrap guards, drawdown,
outflow, inventory skew and maker fee/NATR policies. Production defaults remain
disabled. Healthy outside depth and completed candles are supplied independently
by the existing simulator; no fills are used to qualify bootstrap. The effective
YAML, hashes and all settings are saved with each result. Individual policy flags
also work with full profiles; earlier phase probe results remain diagnostics.

The original eleven-route read stream, rates, scheduled slots, latency population,
window lengths, limits and budgets are preserved. One event-history and one
liquidity read/s are added **on top**. Their scheduled latency has its own identical
500ms p95 / 1000ms p99 gate; errors from either stream fail the zero-error gate.
Primary requested/completed counts remain comparable with earlier runs. Auxiliary
counts/statuses/latencies are reported separately. Event pages must use two queries,
liquidity one; FE reads must not multiply exchange account requests.

The fixture still contains exactly 100000 orders/fills. For all-feature tests,
all synthetic historical rows share one timestamp about a day ago: 120 seconds
before the end of the configured one-day outflow window. The 50000 spot fills
therefore enter the real projection together and expire together under the
1-CPU bot limit. Historical terminal orders remain outside the ordinary one-hour
reconciliation scope. The empty test database is bound before fixture insertion;
no production coverage/reconciliation check is bypassed. Initial retained count
and post-expiry count are recorded; warmup asserts the large burst actually expires.

Existing bounded test instrumentation also measures NATR, cached spread composition,
candle sampling, liquidity observation and outflow advance with wall/thread-CPU
distributions. No production tracing endpoint, background task or cache is added.
Healthy gates and intentional fault windows retain distinct classifications.
E6 is acceptance of the new image; the previously closed historical timeout
reproduction remains closed.

The burst emitter sends genuine book frames with 2% headroom above its requested
minimum (only above the ordinary 100/s rate), allowing modest batching/timer
jitter. Actual delivered throughput still must pass; headroom is not a guarantee
against producer saturation. The required 500/s minimum and all latency/error budgets remain
unchanged; counters increment only after actual sends. Exact delivered frames,
measurement duration and rate are retained. The burst helper restores the steady
rate in `finally`, including a failed measurement. An early E6 run that delivered
499.51/s is retained as failed; its passing HTTP results do not close the burst gate.


The simulator's internal hot readers use `/working-orders` for fill candidates
and `/market-metrics` for the actual-send counter plus a monotonic timestamp.
They avoid transferring an ever-growing request/fill ledger during generation.
Full independent `/ledger` snapshots remain the accounting source before/after
windows and during verification. These internal test endpoints are not deployed
application APIs and do not replace any scheduled admin read or lower a load gate.

## API worker admission diagnostic

The mounted load wrapper exports `api_worker_queue_ms`: time from API executor
submission to physical thread start. Compare it with `pool_queue_ms` and
`pool_checkout_ms`; a small connection-pool wait does not establish a small API
work queue. Trace mode emits `api_database_worker_start` with `queue_wait_ms`,
request identity, pending count and control/report role. The brief event's own
span duration is not the preceding queue wait. No SQL parameters or function
arguments/results are recorded. Samples use the existing bounded 12k retention.
Instrumentation does not alter production capacity, priority or scheduling.
