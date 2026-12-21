# OKX positions, wallet evidence and order recovery

2026-12-21 · [Implementation checklist](../../docs/plans/MM_OKX_RUNTIME_OPTIMIZATION_TDD_PLAN.md)

## What changed locally

The starting checkout (`dev`, `557d68a5a`) accepted a delayed private position
update with unchanged size, `uTime` and trade ID. On LONG and SHORT this
replaced liquidation price 81 with 80 and reset its age to local receipt time.
Fourteen of the first fifteen regression cases failed on that checkout.

The working branch `fix/okx-runtime-evidence-latency` now orders comparable
pushes per leg by `pTime`. A signed read fences queued pushes for an unchanged
position. Conflicting, unordered prices are withheld together until refreshed.
Execution evidence still determines size. A first numbered trade on a delayed
frame cannot displace a newer observation solely because the newer one lacked
an ID. The final CLOSE check rejects expired evidence after a replay and
accepts the subsequent fresh signed read in the simulated case.

## Observations on the existing Demo

Cloud Run served 100% of traffic on `hummingbot-demo-00566-tht` in
`asia-southeast1`, with 2 vCPU, 1 GiB memory, CPU throttling disabled,
PostgreSQL and OKX Demo. The serving digest was
`sha256:c30c666f539cffe4ed80b7786505821081b20f749f0aaa868d49126703c324f7`.
There was no verified commit label. This observation predates the local fix.

Cloud Logging, that revision only, 2026-12-21 from 07:14 inclusive to
07:44 UTC exclusive. No trading actions were issued.

| Signal | Observed |
| --- | --- |
| Slow engine stages | 22 warnings containing 62 spans, including 14 SQL, 9 intent batches, 7 checkpoint writes and 6 commits |
| Longest observed stages | `service.observe` 1,175.61 ms, `order.submit` 1,135.20 ms and `startup.reconcile` 1,101.37 ms |
| Slow Spot replacements | 4 BUY, 3 SELL. One SELL at 4,495.82 ms also reported `level_price_occupied` |
| Wallet rechecks | 982 `wallet_signed_conflict`, 16 `wallet_signed_dispute` and 7 `wallet_private_tie` records |
| Loop stalls and errors | 0 `engine_loop_stall` events and 0 entries with severity ERROR or higher |

Spans can overlap. A reported hold does not explain the whole gap. The warning
sample cannot establish coverage, percentiles, missed admissions, request
counts or how often a delayed Perpetual position actually affected Demo.

## Phase 1 local checks

- The focused connector, wallet, admission, reporting, controller and
  diagnostics suites passed 3,840 tests and 18 subtests with six warnings.
  This includes 21 private position cases. Reconnect uses simulated frame
  delivery against retained state.
- `make test-okx-replay` passed 2,048 sequences starting at seed 0.
- Six focused PostgreSQL suites passed 517 cases with six warnings in
  494.02 s using a disposable database. The run started before the last
  two private frame edge cases were fixed. All eight Perpetual cold recovery
  cases passed again on the final code. They are included in the 517.
- The wallet runner replayed 982 conflict records on each connector, with
  zero unsupported conflicts skipped. Each record supplies field names and
  timing only. The runner supplies amounts, a repeated private message and
  signed reads. Records are independent, so this does not measure aggregate
  REST calls or simultaneous Spot and Perpetual admission.

To replay a local, sanitized export, retain only `jsonPayload` fields
`event`, `reason_code`, `asset`, `currency_ms`, `account_ms`, `wallet_frame_ms`,
`wallet_row_ms` and `wallet_changed_fields`. Keep the array under ignored
`build/`. The synthetic fixture in `test_okx_lifecycle.py` also runs without
Cloud access.

```sh
python -m test.hummingbot.connector.okx_lifecycle_replay --cloud-log build/okx-runtime-00566-wallet-clocks.json
python -m test.hummingbot.connector.okx_lifecycle_replay --cloud-log build/okx-runtime-00566-wallet-clocks.json --perpetual
```

## Phase 2 — Wallet evidence and cash reservations

The original Spot-only provider could give inventory skew and fill checks a
different wallet from the one used for dispatch. With 10 BTC reported locally
and a newer 4 BTC on the same account's Perpetual connector, the fixture now
uses 4 BTC throughout. A newer complete read omitting BTC gives zero. An
invalid row or mismatched account blocks admission. Each sibling order checks
its own snapshot and account binding again.

The [shared wallet tests](../../test/hummingbot/connector/test_okx_account_observations.py)
and [quote retention tests](../../test/hummingbot/strategy_v2/controllers/test_spot_wallet_retention.py)
measure the following with simulated orders and wallets.

| Case | Local result |
| --- | --- |
| Inventory, balance, entry funds and fill checks in one decision | Shared wallet resolutions fell from 7 to 2, one per currency. These are in-process comparisons. |
| Dispatch and recovery cost for identical order terms within one gate | 1 maker fee lookup. A change after the durable send marker blocks an underfunded BUY or SELL before transport. |
| BTC freeze and USDT release in one private update | 1 signed wallet read for both disputes. Two lagging replies in a separate test required 3 reads. |
| Duplicate dispute with a covering read at 50 or 250 ms | 0 withdrawals of 10 funded SELLs. The first controller pass after confirmation proposed the missing BUY. Both delays were injected. |
| Repeated conflicts through expiry | 10 withdrawals for 10 orders. Signed read ages of 50, 450 and 900 ms allowed waits of 300, 300 and 100 ms respectively. |

The Spot cash budget now includes fees payable in the spending currency.
Only eligible proposals can shrink to fit. Native orders retain their original
terms. The outflow cap separately uses its configured allowance and flat fee
before and after intent persistence. A committed hold offsets only its own
principal. A cash shortfall of `1e-10` still blocks full-size admission.
Unsupported durable fee evidence such as a flat BUY fee remains ineligible
for relaxed recovery.

Before the fix, the retention helper accepted an uncommitted BUY with only
principal covered. It also returned a cost for a mismatched pair, side or
order type when called directly. The helper now checks those terms before
counting a local order. The tests do not establish any incorrect live send.

The focused run passed 4,969 tests and 18 subtests with eight warnings.
Both 982-case wallet replays and the 2,048-sequence replay passed again.
The five PostgreSQL suites below passed 615 cases with six warnings in
526.31 s after the mock market was given an explicit fee. The run began
before the last changes to pre-intent retention. The 58 cases covering
outflow, gate reuse and dispatch cash checks passed again after those
changes and are included in the 615.

```sh
python scripts/test_postgres.py \
  test/integration/postgres/test_mm_order_authority.py \
  test/integration/postgres/test_scoped_uncertain_recovery.py \
  test/integration/postgres/test_spot_outflow.py \
  test/integration/postgres/test_send_gate_progress.py \
  test/integration/postgres/test_mm_joint_send_readiness.py
```

## Phase 3 — Order evidence through retry and restart

Before the change, six cold recovery cases could retire a prepared order or
accept a rejection even though a signed status was waiting for application.
The contradictory status could be in memory, the original intent or the
saved tracker. Three synchronous failure cases also exposed premature release,
including a durable send marker missing from memory.

The rejection path now checks the live order and serialized proof before
removing a reservation. A pending local cancel is allowed only in the saved
tracker. A signed observation, unresolved conflict, venue ID, ACK or fill
prevents a local rejection. A prepared order also needs a fenced check of
the persisted send marker and fills. Operator confirmation, Stop and
drawdown still have their own authority checks.

The [interrupted proof replay](../../test/hummingbot/connector/okx_lifecycle_replay.py)
and [order history tests](../../test/hummingbot/cli/test_automatic_recovery_proof.py)
cover Spot BUY and SELL and opening and closing LONG and SHORT. They simulate
OKX replies and round-trip the tracker through JSON. After a status timeout,
an incomplete fill list keeps the order unresolved. Restoring the missing
execution applies it once, even with a duplicate after restart.
PostgreSQL tests exercise the shared send, receipt, fill and terminal
boundaries, including process death and lost commit replies. Those physical
faults run on representative orders. The six-way matrix runs at the proof
and tracker layers.

### Work repeated after interruption

The [PostgreSQL retry test](../../test/integration/postgres/test_segmented_recovery.py)
uses 301 orders with one fill each, 100 rows per page and two mandatory
history scans. A timeout on page four used to discard three verified pages.
On a transient GET error the worker now saves the verified prefix and cursor
in one fenced transaction before propagating the error. Cancellation and
invalid data do not trigger this write. A partial result cannot authorize
recovery. The next attempt rechecks the account, checkpoint and venue
boundaries. Ledger hash and positions must still match after publication.

| Fault | Fills retained | Page attempts | SQL lookup rows | Rows/order | Mock GET ms | Lookup ms | Proof writes ms | Publish ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Page four timeout, before | 0 | 12 | 902 | 3.00 | 1.27 | 115.66 | 56.71 | 30.36 |
| Page four timeout, after | 300 | 9 | 602 | 2.00 | 0.89 | 76.65 | 60.77 | 29.40 |
| Storage timeout before commit | 0 | 12 | 903 | 3.00 | 2.10 | 129.60 | 56.94 | 28.12 |
| Storage timeout after commit | 301 | 8 | 602 | 2.00 | 1.05 | 84.73 | 60.11 | 25.18 |

Page attempts include the failed request. SQL rows count matched fills
returned to the verifier. Each run scheduled the same 2 s backoff and the
fixture advanced the retry clock. Times are sums per operation in one local
run and can overlap. The regression checks assert work counts and outcomes.
Network latency and end-to-end Demo recovery time remain unmeasured.

### Local verification

The focused Python run passed 6,092 tests and 23 subtests with eight
warnings. All 2,048 lifecycle sequences passed from seed 0. Each connector
passed all 982 wallet timing cases. Four disjoint groups on disposable
PostgreSQL databases passed 873 tests, with six warnings per run.

| PostgreSQL group | Passed |
| --- | ---: |
| Supervised recovery, checkpoint and segmented proof | 318 |
| Ownership, expired receipts and send gate | 347 |
| Automatic recovery, scoped faults, reductions and startup visibility | 186 |
| Process death and unknown commit outcomes | 22 |

```sh
make test-okx-replay
python scripts/test_postgres.py test/integration/postgres/test_segmented_recovery.py \
  -k test_retry_work_per_order_after_last_page_timeout --log-cli-level=INFO
```

## Phase 4 — Quote publication and worker waits

### Two report timers delayed eligible Spot replacements

With the report timer held at 60 s, the [controller replay](../../test/hummingbot/strategy_v2/controllers/test_quote_progress_replay.py)
could not replace a fully filled BUY or SELL in either wallet arrival order.
One timer delayed publication of the full fill or its covering cash. A second
timer delayed the position hold checkpoint. The strategy now queues each
ready step on the next loop turn. A burst of 100 immediate notifications
retains one callback. The controller rechecks the session and wallet, and
a failed checkpoint keeps the level reserved. Partial fills and Perpetual
entries retain their previous schedule.

The [wallet replay](../../test/hummingbot/strategy_v2/executors/test_entry_account_progress.py)
observed 4 balance reads at one level per side and 40 at ten. A synchronous
snapshot now needs two reads in both cases. A subsequent wallet event reads
both assets again. A delayed reference book also used to miss a 250 ms guard
poll. Preparation now samples missing guards as the feeds become usable.
Early readiness and preparation completion wake the observer once. The
regular sampler, qualification delay and fresh book check at handoff remain.

Three local pairs alternated baseline first, candidate first, baseline first.
The baseline loaded the strategy and position executor from `6b66f418e`.
Each run used the same [native ACK replay](../../test/hummingbot/strategy_v2/controllers/test_quote_native_ack_replay.py)
with LIFE BUY, LIFE SELL and BTC SELL, each in both wallet arrival orders.
The six runs completed all 36 cases without duplicate sends. Persistence,
balances, the book and HTTP responses were simulated. Ready means the later
of the full fill and covering wallet update. Send means transport entry.

| Spot side | Cases per version | Ready to send p50 ms, before → after | Ready to send p95/p99/max ms | Fill to simulated OPEN p50 ms | Fill to simulated OPEN p95/p99/max ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| BUY | 6 | 119.12 → 6.17 | 126.00 → 12.04 | 147.44 → 7.68 | 180.67 → 14.51 |
| SELL | 12 | 115.78 → 5.11 | 123.08 → 11.38 | 145.58 → 7.08 | 182.06 → 13.54 |
| Combined | 18 | 116.07 → 5.11 | 126.00 → 12.04 | 145.58 → 7.08 | 182.06 → 14.51 |

Nearest-rank p95 and p99 both equal the maximum with these small samples.
Median ready to checkpoint callback fell from 108.14 to 2.31 ms. In the
late-wallet cases the fixture releases cash after a controller cycle.
The simulated OPEN measurements include that dependency and the ACK barrier.
They cannot establish durable OPEN latency or production coverage.

### Disposable PostgreSQL and engine probes

The [history probe](../../test/integration/postgres/test_quote_runtime_work.py)
seeded closed orders and terminal submission attempts, submitted one native
order, then submitted four more during a partial fill and a status read.
Replaying the fill left exactly one trade. Recovery found no pending intent.
Each run took 16 pool checkouts, 53 statements and 19 commits. The probe
replayed seven distinct unlocked order and attempt reads with
`EXPLAIN (ANALYZE, BUFFERS)` after the workload. Visits sum actual and
filtered rows times loops across plan nodes. The table shows the largest
visit count per plan and total milliseconds per stage. Concurrent waits
overlap. Recorder lock time measures application contention.

| Closed orders | Max visits | Checkout | Admission queue | Recorder lock | Final queue | Execute | Commit |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 0 | 65 | 11.59 | 87.06 | 28.12 | 33.17 | 58.77 | 3.88 |
| 100,000 | 72 | 11.66 | 97.60 | 31.72 | 30.73 | 60.94 | 4.29 |
| 200,000 | 73 | 11.59 | 90.78 | 29.50 | 26.48 | 62.58 | 3.60 |

One run per size showed bounded active-order reads. The pool, indexes
and full history verification are unchanged. A separate ten-level-per-side
test with 3 ms added per SQL statement dispatched the first order at
71.78 ms and the last at 353.88 ms. All 20 OPEN events committed by
434.40 ms in 70 statements. This burst has no paired baseline.

While an intent worker was paused, 100 private wallet frames, an owner
refresh and a status read completed. Stop prevented dispatch after release.
Over 349.39 ms the loop thread used 7.61 ms CPU and the watchdog reported
zero stalls. The longest sample gap was 30.39 ms, including the initial
burst and reads before the 10 ms sampling interval. Separate reconnect
tests restored retained feeds. A sustained hourly comparison is still due.

### Local verification

The focused Python run passed 6,981 tests and 33 subtests with 37 warnings.
The lifecycle replay passed 2,048 sequences starting at seed 0. Both Spot
and Perpetual passed all 982 wallet timing cases each. Two disjoint runs
on disposable PostgreSQL passed 573 admission, checkpoint, authority and
engine tests plus 123 recovery and scoped fault tests, with six warnings
per run.

To repeat, run the ACK replay three times per version with distinct XML
paths, alternating which version runs first. Collect the timing properties
from each test case. Run the database probes on a disposable instance.

```sh
python -m pytest -q test/hummingbot/strategy_v2/controllers/test_quote_native_ack_replay.py \
  -o junit_family=legacy --junitxml=build/okx-ack.xml
HBOT_PERFORMANCE_REPORT=build/okx-work.json python scripts/test_postgres.py \
  test/integration/postgres/test_quote_runtime_work.py \
  test/integration/postgres/test_submission_send_priority.py
```

## Phase 5 — Local verification

2026-12-21. The local baseline is `557d68a5a`. Its relationship to the
serving Demo digest is unverified. The candidate is `c15e6203d`, including
the fixes found by the complete backend suites. The preceding commits cover
positions (`d78fea672`), wallets (`7573f4a4f`), recovery (`6b66f418e`) and
quote replacement and preparation (`fff234fcb`).

### Failures found before qualification

- The rolling SELL credit expiry replay admitted no BUYs. Its fee stub
  rejected the positional arguments used by the connector. After matching
  the calling convention, the replay admitted 12 BUYs and measured a peak
  of 60.292 after credits expired. All 20 economics tests passed.
- The synchronous pre-insert failure in `test_pre_intent_cleanup.py` retained
  10.10 USDT and halted. The resolution now requires a matching failed
  first write and a fenced, healthy recorder transaction proving absence
  across order, attempt, fill, journal and tracking state. Conflicting
  evidence still blocks release. All 13 cleanup cases passed.
- Running PostgreSQL alongside three emulated E2E shards hit the 30-minute
  deadline on shards 1 and 2 in the initial attempt. The candidate reruns
  without concurrent E2E took 758 and 754 seconds. The timeout was unchanged.

### Local backend and packaged checks

| Check | Result |
| --- | --- |
| Stable on macOS, Python 3.13.15 | 5,935 core, 327 strategy, 2,237 strategy v2, 8,695 connector. 17,194 total, zero skips, 76.01% combined coverage |
| PostgreSQL | 689 + 689 + 688 + 688 passed. 2,754 distinct test IDs |
| Cloud Run regression | 238 + 11 + 4,415 + 3,995 passed, overlapping the stable suite |
| Other checks | 2,048 replay sequences from seed 0, OpenAPI and offline deployment validation passed |
| Offline E2E | 15 + 15 + 15 passed. The merged report verified all 45 scenarios with upgrade required |

The packaged scenarios include scoped OOM, automatic recovery, pending
terminal WS, shutdown proof, Spot outflow and both reduction directions.
The upgrade scenario started the previous image, the candidate and the
previous image again against the same disposable database. Local manifests
were pinned to the following digests.

| Commit | Manifest |
| --- | --- |
| `557d68a5a` | `sha256:2ef34a24fb8bf34e75f0c3b24d9dba6f7117a9f2d24c334cafd0710780d705ab` |
| `c15e6203d` | `sha256:aa154b9066da499dfb2f808679c1e08da8ef5bb698e88798879e6b19a8b5ef48` |

### Paired probes

The arm64 host ran amd64 images under emulation. The application had
2 CPUs and 2 GiB, with three engine and two API database slots. PostgreSQL
had 2 CPUs and 512 MiB. The simulator and client each had 1 CPU and 512 MiB.
The daily cache TTL was 15 seconds. The same effective profile file
(`f7a289fb631dd504`, SHA-256 prefix) and generated history rows 1–100,000
for each of orders and fills were used throughout. Probes used the local
image IDs corresponding to the manifests above.

Run `python scripts/test_mm_load.py --image "$IMAGE" --profile probe --cpus 2 --daily-cache-ttl-seconds 15 --keep-going --incident-diagnostics`
once per row in the order below. Each 60-second probe began with eight
working quotes on both markets combined under `follow_market`. All passed
with 1,200 primary reads, zero unexpected errors, 100 offered book updates/s
and 60 matched partial fills, 15 per market and side. Each ledger check
confirmed positions. The timing columns are milliseconds.

| Image and run | Read p50 | Read p95 | Read p99 | Engine SQL p95 | Engine checkout p95 | Engine lag p95 | Exchange account reads |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Baseline 1 | 12.63 | 97.99 | 116.55 | 2.37 | 3.14 | 8.96 | 15 |
| Candidate 1 | 12.21 | 98.32 | 115.76 | 2.48 | 2.79 | 8.46 | 15 |
| Candidate 2 | 12.57 | 99.42 | 116.85 | 2.31 | 3.06 | 6.89 | 15 |
| Baseline 2 | 11.72 | 97.50 | 120.65 | 2.33 | 3.17 | 9.58 | 12 |
| Baseline 3 | 12.44 | 100.37 | 318.05 | 2.46 | 3.12 | 9.04 | 13 |
| Candidate 3 | 11.78 | 97.73 | 117.99 | 2.36 | 2.87 | 6.58 | 12 |

Median engine lag p95 fell from 9.04 to 6.89 ms across these three pairs.
Median read p95 was essentially flat at 97.99 and 98.32 ms. Account reads
totalled 40 and 42. Neither a general API speedup nor a reduction in REST
traffic is established. Engine columns are per-role runtime snapshots.
Partial fills do not measure complete fill to durable replacement OPEN.

### First full load attempt

The `c15e6203d` run failed. Its 300 s warmup, 900 s mixed load and 90 s
burst passed. The hour produced 72,000 reads, zero unexpected errors and
3,595 partial fills. All 4,885 cumulative fills matched across the simulator
and recorder. The five-sample median of checkout p95 rose from 8.40 to
20.93 ms, above the 20 ms limit. Queue p95 went from 0.05 to 0.04 ms and
ping p95 from 12.01 to 24.25 ms. Pool saturation was not established.

The watchdog sampled nine distinct stalled engine heartbeats. Five stack
samples included recovery checkpoint copying and three included coverage
projection. Samples can share a heartbeat and do not attribute all delay.
Two failing tests reproduced recursive copying and repeated numeric checks
on immutable rows. Detach the mutable lists, maps and samples, retain deep
copy for nested extensions, and validate numeric rows on construction or
JSON input. Check the second key on every projection. In five batches of
five local iterations the median fell from 20.32 to 5.12 ms per iteration.
Each iteration projected two 1,800-second markets and took two recovery
and two liquidity snapshots with 900 recovered samples and 2,000 seen keys
per market. This isolates reporting work from database and exchange waits.

Feed, owner restart and queued expiry passed. After the database lock the
successor retained HALT, so database loss was not exercised in that run.
The default fixture seeded 100,000 historical fills before the first
Start. An independent read on the original baseline confirmed zero runtime
checkpoints while running. Startup intentionally refuses to certify legacy
fills. The fixture now runs the normal Start and Stop before seeding and
requires the empty-ledger checkpoint. It never inserts a checkpoint or
clears a HALT. The simulator still checks the original fault deadlines.
