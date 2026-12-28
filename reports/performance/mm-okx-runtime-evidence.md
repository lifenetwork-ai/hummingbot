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
| Sub-lot excess on private, signed, lagging signed or dual-currency updates | 0 stops of the funded local waiter in 8 BUY/SELL cases. New proposals stayed blocked until confirmation. A fee shortfall withdrew the SELL side. |
| Independent signed read covers the wallet wakeup during a history poll | Confirmation calls fell from 2 to 1. A subsequent wallet or fill request still triggered a second call. |
| PostgreSQL send marker with one open BUY and one prepared BUY | The verified cost remained 101 including fees through the marker write. Previously the cost became unavailable. Both orders reached transport exactly once. |

### Spot withdrawal follow-up

In the 2026-12-22 08:06:12–08:36:12 UTC Demo sample on revision
`00569-85r`, 475 failed orders matched `executor_stopping` at the final
gate. Of these, 231 had a `pending_create` wallet withdrawal in the preceding
second for the same hashed order ID. In 205 cases (79 BUY and 126 SELL),
the same session logged a BTC sub-lot excess within 300 ms before withdrawal.
Timing alone cannot establish which orders would have passed dispatch.

Only a verified local waiter can use the discounted free-balance proof
before sending. A marker write and a transport waiting for an ACK require
the stricter pending-order proof. No stage extends the original deadline.
The `withdrawal_stages` field follows the same order as `withdrawal_reasons`
when pending stages are available. Compare `before_send`, `recording_send`,
`awaiting_ack` and `unverified` separately on the next revision. Normalize
counts by attempted orders and check two-sided coverage and actual sends.
The local cases above do not measure a change in Demo failure rate.

Local verification on image `4930ddf20c19` passed 3,246 focused tests,
513 PostgreSQL integration cases and 2,048 replay sequences (the Python
tests and replay ran on the host). The 2-CPU load run
`20261222-162431-d12c98` passed warmup, mixed traffic, bursts, the
one-hour soak and all five fault scenarios. Soak API read p95/p99 was
103.70/176.99 ms at 20 reads/s and 100 market updates/s.

Both offline ladders exercised 112 orders including two verified replacements.
Each recorded 103 submit spans. Throttle and journal maxima below cover only
those spans. The spaced control waits between scenarios in the harness.

| Ladder run | Last OPEN at 10 levels per side | Max throttle wait | Max final journal |
| --- | ---: | ---: | ---: |
| Continuous `20261222-162338-4b62de` | 433.25 ms | 1,036.27 ms | 6.07 ms |
| Spaced `20261222-175227-12712a` | 252.59 ms | 0.21 ms | 6.61 ms |

### Demo follow-up and terminal reconciliation

The 2026-12-22 11:45:11–12:15:11 UTC sample on `00570-phb` included
3,220 Spot orders. Of 544 `OrderFailure` records (16.89%), 78 matched
`executor_stopping`, 129 matched `spot_outflow_reconciling` and 124
matched a final `account_balance_unavailable` entry denial. Joins use the
client order ID. The earlier sample had 1,362 failures in 5,248 orders
(25.95%). Profile mix, market activity and eligibility differed.

Two-sided quotes covered 1,114.1 of 1,169.5 eligible seconds (95.26%).
Eligibility was unknown for 630.5 seconds. Total two-sided time across
the entire 1,800-second window was 1,314.7 seconds (73.04%).

The regression for `0d9b64aa9` injects a terminal verification during intent or
final admission. Both used to reject a BUY even when proof completed on
the next event-loop turn. The original order now waits outside the writer,
sharing the existing 300 ms deadline per stage with wallet verification.
Only fresh authorization can send it. A timeout, revoked authority or a
conflict at dispatch still produces zero sends.

#### Demo 00571-bxz and remaining waits

On 2026-12-22 from 16:56:33 to 17:26:33 UTC the Demo owner ran `0d9b64aa9`.
The window covered 18 BUY fills, two profile changes and one repeat of
`follow_market`. The earlier 00570 sample contained 74 fills and a
different profile mix. These observations do not isolate the patch effect.

| Spot measure | 00570-phb | 00571-bxz |
| --- | ---: | ---: |
| OrderFailure / orders | 544 / 3,220 | 274 / 2,141 |
| Failed BUYs matched to spot_outflow_reconciling / BUYs | 129 / 1,544 | 51 / 1,126 |
| Two-sided eligible seconds / eligible seconds | 1,114.1 / 1,169.5 | 1,287.4 / 1,336.6 |
| Conditional eligible coverage | 95.26% | 96.32% |
| Unknown eligibility | 630.5 s | 463.4 s |
| Two-sided time / 1,800 s | 73.04% | 81.03% |

One dispatched order spent 63 ms in `admission_outflow_wait_ms`.
Warnings do not provide a complete distribution for either admission
or final checks. Five slow BUY replacements took 1.50–3.81 s from fill
receipt to durable OPEN. The longest spent 3.21 s from checkpoint commit
to first proposal. Samples showed pending terminal proof, unconfirmed
balances and quote pacing. Six wait transitions were dropped for this
order, so the exact time per cause remains unknown.

Local regression cases cover a recorder commit during an incomplete REST
read or its retry delay, and a signed zero-fill cancellation during a
wallet recheck. Verify on the next revision whether terminal fill coverage
incidents and withdrawals of funded peers decline. Compare matched steps,
including failed checks, missing observations and the full coverage window.

Local image `6814479d93ea` passed `spot-outflow` and `scoped-uncertainty`.
Both spaced simulator runs below recorded 56 sends and one replacement
per side. The first overlapped other local tests. The second ran alone.
Four fills cannot establish replacement percentiles or a Demo improvement.

| Local run | Dispatch p95 BUY / SELL | Fill receipt to OPEN BUY / SELL | Last OPEN at 10 levels per side |
| --- | ---: | ---: | ---: |
| `20261223-010213-a57774` | 165 / 243 ms | 599 / 261 ms | 320 ms |
| `20261223-010444-42fabb` | 151 / 236 ms | 444 / 576 ms | 301 ms |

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

### Retest with a verified starting checkpoint

**Release blocked.** On 2026-12-21–22 both images failed only
`pool_wait_growth` in the full workload. No rollout or change to pool size,
pre-ping, owner fencing, risk limits or timing budgets was made.

The local backend rerun on `4ea61c821` passed 17,202 stable tests with
zero skips and 76.02% combined coverage. The four PostgreSQL shards passed
2,754 distinct tests. All Cloud Run regression groups passed (238, 11,
4,423 and 3,995 tests), along with 2,048 replay sequences, OpenAPI and
configuration validation. The E2E merger confirmed 45 scenarios across
three shards on the candidate, including upgrade and rollback with
`557d68a5a`. The merged E2E success flag applies only to that suite.

The new candidate `4ea61c821` used manifest
`sha256:e12e45d65fd969357d1f42734c316afea39a3d74b1b518cae358f6d968966eb5`.
The baseline Docker reference expired before the first long comparison.
Rebuilding from the saved checkout recovered the original image ID and
manifest digest. That baseline also halted in the original database lock
fixture. Keep those two failed runs separate from the comparison below.

Run the probe command above with the updated harness, then substitute
`--profile all` for each image in sequence. The standalone candidate
`--profile faults` passed before these runs. The final full runs have
identical fixture hashes, resource limits and offered rates. The Random
profile choices were not pinned to an identical sequence. Each image ran
one continuous hour, with 58 minute samples and all sampled states running.
Compare distributions as observations of these runs only.

| 60 s probe, in execution order | Read p95 ms | Read p99 ms | Engine lag p95 ms | Exchange account reads |
| --- | ---: | ---: | ---: | ---: |
| Baseline 1 | 102.66 | 338.17 | 5.99 | 14 |
| Candidate 1 | 97.20 | 120.69 | 5.77 | 15 |
| Candidate 2 | 98.10 | 109.11 | 5.57 | 15 |
| Baseline 2 | 97.74 | 117.29 | 5.78 | 12 |
| Baseline 3 | 98.22 | 115.97 | 7.57 | 13 |
| Candidate 3 | 97.43 | 110.14 | 6.87 | 13 |

All six passed with 60 matched fills per run. All four healthy windows
completed the requested primary reads on both versions with zero unexpected
errors. Each number below is measured in its own window.

| Window | Reads per run | Baseline p95 / p99 ms | Candidate p95 / p99 ms |
| --- | ---: | ---: | ---: |
| Warmup, 300 s | 6,000 | 99.23 / 241.58 | 96.59 / 126.18 |
| Mixed, 900 s | 18,000 | 100.50 / 396.29 | 94.58 / 130.72 |
| Bursts, 90 s | 1,800 | 100.08 / 313.85 | 93.49 / 112.40 |
| Random, 3,600 s | 72,000 | 107.21 / 389.01 | 105.60 / 329.47 |

| Random hour | Baseline | Candidate |
| --- | ---: | ---: |
| Valid partial fills, of 3,600 scheduled | 3,595 | 3,594 |
| Matched fills cumulative through the hour | 4,885 | 4,884 |
| Exchange account reads | 763 | 782 |
| Retained memory growth, MiB | 34.21 | 37.25 |
| Engine checkout p95, first → last five samples, ms | 9.01 → 20.24 | 10.68 → 23.24 |
| Engine queue p95, ms | 0.06 → 0.04 | 0.04 → 0.04 |
| Engine database ping p95, ms | 11.78 → 23.88 | 13.26 → 29.76 |
| Engine SQL p95, ms | 3.26 → 8.38 | 2.68 → 8.73 |
| Engine loop lag p95, ms | 14.01 → 43.30 | 6.96 → 20.59 |
| Largest lag in rolling engine snapshots, ms | 1,000.13 | 1,576.76 |
| Distinct stalled heartbeats observed | 14 | 4 |
| Longest watchdog sample, ms | 602.78 | 347.16 |

The soak gate compares the median of the last five per-sample checkout
p95s against the larger of 20 ms and the first five median plus 5 ms.
Both thresholds were 20 ms. The engine was the slower role. Ping and
checkout have different sample populations, so their p95s cannot be
subtracted to attribute time. Queue time stayed small. A larger pool is
unsupported by these data. Profile the same ping against server time and
worker scheduling under matched load before selecting the next fix.

Count `loop_stall` rows inside each client's monotonic window by distinct
`last_beat_ns`. Use the longest observed lag per heartbeat. The watchdog
samples a heartbeat at least 200 ms old and can miss a pause if its own
thread is delayed. Rolling lag measures lateness against a scheduled timer.
The higher candidate maximum there remains unexplained. The engine sinks
reported zero dropped records and zero suppressed incidents at the end
of the hour. Bounded tracing omitted child spans, with cumulative counters
of 18,300 and 18,722. No complete causal breakdown can be inferred.

Ledger identities and positions matched. During Random the generator pauses
near handover and while admission is closed. Retain the five and six missing
fills in the denominator. All five injected fault windows passed on each
image, including both database recoveries without manual changes. Expected
interruptions during faults are excluded from healthy read latency.
Burst switch completion was 2.59 and 2.65 s. This is a command timer.
It cannot establish per-side handoff, first dispatch, last durable OPEN
or eligible coverage. Those measurements and a matching 30-minute Demo
window remain open.

Local evidence is under `build/phase5-4ea61c821/`. Full load directories
under `build/mm-load/` are `20261221-210728-1af7a9` (candidate) and
`20261221-223447-60a2a3` (baseline). The first failed fixture runs are
`20261221-175538-f4e5f6` and `20261221-192400-6d8e09`.

## Dev rollout and follow-up on 2026-12-22

All times below are UTC. Verification used read-only Cloud Run, build,
logging and admin API requests. No control commands or exchange requests
were issued against Demo. Measurements on the two deployed commits exclude
the local changes described later.

| Serving revision | dev commit | Verified image digest | Owner generation observed |
| --- | --- | --- | --- |
| 00566-tht | Unverified | See previous observation | 981 |
| 00567-bv8 | `93e1023fa` | `sha256:0b5fe13004ba9b072280aad2b5c4356f3a3870d689971fd19cee11b6ad7a19c4` | 982, then 983 |
| 00568-bbz | `1e9a3aabb` | `sha256:ff3c4f6d7fd7a7fad9a01518bf824046cddda34bd0c708130c34674e8da14855` | 984 |

Cloud Build deployment lines match the running digests. Each new revision
served 100% of Demo traffic when checked, with 2 vCPU and 1 GiB. The
second deployment includes PR #8. Keep the two windows separate.

### Spot BTC-USDT before and after PR #9

Full 30-minute exports from one session. Filters use log emission time,
order creation time and execution time respectively. Read all pages of
order and fill history. A completed order can have multiple executions.
OrderFailure includes local failures and cannot establish a venue rejection.

| Signal | 00566, 02:24–02:54 | 00567, 03:01:23.349535–03:31:23.349535 |
| --- | ---: | ---: |
| Created orders / OrderFailure | 3,340 / 619 | 4,042 / 1,070 |
| Fills / completed orders | 107 / 103 | 138 / 135 |
| Slow stage warnings / distinct slow spans | 34 / 97 | 41 / 221 |
| Logged loop stalls | 0 | 0 |
| Wallet rechecks / signed conflicts | 3,549 / 3,467 | 4,116 / 4,002 |
| Blocked submissions / market not ready / outflow reconciling | 817 / 582 / 229 | 1,316 / 896 / 399 |
| Slow or sampled replacement OPENs linked to both ledger legs | 24 | 29 |

Six submission safety errors on 00567 clustered immediately after the
03:17:59.692 step change. The new step started at 03:18:01.097. This
timing establishes overlap only. An owner change around 03:30 occurred
within the same revision and session. Never join monotonic clocks across it.

At the end of the 00567 window, the API reported 836.38 s with both
sides out of 933.98 s eligible, **89.55%**, below 99%. Conservative
coverage was 46.47%, unconditional 59.17%. Restricted time was 0 s.
866.02 s had unknown eligibility, including 28.37 s unobserved. Of the
eligible time, 97.59 s lacked confirmed two-sided quotes. Unknown time is
neither confirmed downtime nor confirmed eligibility. Per-minute warnings
included 328.54 s of transitions involving unavailable account balances,
188.92 s involving outflow reconciliation and 184.39 s of other transitions.
Only one endpoint may have that reason. The warnings are thresholded and
their boundaries differ from the rolling window. The post-fill series
reported 23 recovered and 115 pending, p95 upper bound 4.574 s, with
incomplete history. Pending observations do not count unresolved orders.

| Sampled fill marker to OPEN, ms | n | p50 | p95 | p99 | Max |
| --- | ---: | ---: | ---: | ---: | ---: |
| 00566 BUY | 7 | 1,821 | 2,138 | 2,138 | 2,138 |
| 00566 SELL | 17 | 1,334 | 2,817 | 2,817 | 2,817 |
| 00567 BUY | 2 | 2,151 | 2,155 | 2,155 | 2,155 |
| 00567 SELL | 27 | 1,374 | 2,852 | 3,137 | 3,137 |

These sparse samples are dominated by warnings. INFO submission batches
were unavailable. No slow span directly overlapped a sampled OPEN for the
same order. For 00567 the 47.94 order-seconds included 2.48 s sampled
outflow reconciliation, 1.88 s checkpoint work, 1.38 s unavailable balance,
0.85 s wallet wait, 0.13 s guard recovery and 41.22 s unattributed.
Concurrent orders can overlap. These are not lost coverage seconds.
One pending observation lacked a matching sampled OPEN. Across both
processes the last available cumulative summaries reported 84 completions,
one expiration, zero supersessions or evictions and 3,352 unlinked OPENs
(including ordinary new quotes). Counts include time before the window.

Restricting the comparison to Sideways at the same offset within two
consecutive steps (02:41:30–02:53:30 vs 03:01:30–03:13:30) still gives
31 vs 70 fills, 1,570 vs 2,895 orders and 6 vs 16 sampled replacements.
No matched-volume improvement or regression can be claimed. The 03:48
switch from Sideways to Follow Market had positive counts on both sides
at 03:47:59.518 and 03:48:02.981 with unavailable counts in between.
The 3.463 s sampling interval does not measure continuous exchange downtime.
Both sides showed three orders by 03:48:03.715. The intermediate stop flag
cleared as the new step started.

### Latest deployed window after PR #8

00568-bbz, 03:51:22.948002–04:21:22.948002, owner generation 984 in
all 5,961 exported records. Same session as 00567. At the final observation
the service was running with ten acknowledged BUYs, eight SELLs, recovery
idle and no HALT. The history had 3,551 orders, 676 OrderFailure records,
13 fills and 11 completed orders. Activity changed substantially from the
138-fill window. Do not attribute differences to the new revision.

- Two-sided coverage on eligible time was **92.67%** (992.36 of 1,070.86 s).
  The gap to target is 6.33 percentage points. Conservative coverage was
  55.15%, unconditional 67.65%, restricted time 0.58 s and unknown eligibility
  728.55 s, including 2.00 s unobserved. The post-fill view had two recovered
  observations and eleven pending, with incomplete history.
- The 27 eligibility warnings included 255.07 s of transitions involving
  balance evidence and 185.43 s involving outflow. Consistent outflow waits
  accounted for 107.21 s. The 3,653 wallet rechecks included 3,639 signed
  conflicts. Of 845 submission blocks, 582 reported market not ready, 257
  outflow reconciling and six spread policy. These are event counts.
- 36 slow warnings carried 109 distinct spans. No ERROR or loop stall
  was logged. Two service incidents reported terminal fill coverage and
  unavailable funding observations. The last 1,024 ready-to-dispatch
  samples had p95 280.78 ms, p99 741.41 ms and maximum 2,079.11 ms.
  This internal timing starts after proposal and ends before network I/O.
- Both sampled slow replacements linked to a fill and new order. BUY took
  2,663 ms with proposal at 1,512 ms, dispatch at 2,476 ms and 1,180 ms
  sampled outflow wait. SELL took 1,703 ms with proposal at 630 ms and
  dispatch at 1,461 ms. Both show a rejected attempt and a new proposal.
  Across both, 2.57 of 4.37 order-seconds remain unidentified.
- At 03:57:59.541 the session changed from Follow Market to Sideways.
  Both sides were positive at 03:57:59.450. The first observed new BUY
  was at 03:58:02.054, SELL at 03:58:04.024 and both at 03:58:05.335.
  The intermediate snapshots include unavailable counts and a sample with
  both counts zero. We cannot certify the two-second healthy handoff target.
  The next two steps continued Sideways.

### Local follow-up on 1e9a3aabb

A mark-only disagreement at equal push time now withdraws all optional
position prices until a fresh observation. While testing before #8 merged,
an incomplete integration of the new reader exposed a schema rejection on
the positions endpoint. The merged API, generated types and HTTP tests
already cover that nullable field. The follow-up only changes the reader
and adds ordering tests. The old partial run and the superseded warmup
are excluded from the release comparison.

A PostgreSQL 14 replay ran SQLAlchemy pre-ping on a persistent connection
using the service's deadline connection under competing Python work. A
second thread alternated 25 ms of Python arithmetic with a 2 ms sleep.
With 250 pings per block, switch intervals of 5, 1, 1 and 5 ms gave p95
6.976, 2.073, 2.157 and 6.569 ms respectively. At 5 ms all 55 calls over
5 ms spent at least 75% of elapsed time on other threads' CPU. At 1 ms
zero of 500 exceeded 5 ms. Server-side durations were below 1 ms. This
reproduces a scheduling contribution, without establishing it as the sole
cause on Demo. The dedicated engine process caps the interpreter switch
interval at 1 ms. Pool size, ping, timeouts, admission and API processes
are unchanged.

The first diagnostic replay observed an OPEN without a linked fill even
after waiting for the watchdog. A full committed execution now also links
at terminal publication using the native order's session, controller and
level when the executor notification is absent. A partial fill cannot create
this link. The same order cannot create two pending observations. No extra
database read or HTTP request is made on the trading path.

In `20261222-105746-0dcfc1`, the simulated BUY replacement matched both
ledger legs. Elapsed milliseconds from entry to the tracker were 19.60 at
fill persistence, 74.83 at completion observation, 81.30 at the release
report, 82.57 at proposal, 96.12 at intent completion, 102.41 after final
permission, 102.65 at the header callback, 107.52 at ACK observation and
116.28 at durable OPEN. The original alert clock measured 41.45 ms.
The header callback is a client-side marker. ACK can arrive over WS and
does not identify exchange processing time. The other eight OPENs did not
replace a sampled fill. No slow span or stall overlapped the replacement.
The separate profile-switch scenario observed a 430 ms BUY gap and 446 ms
SELL gap on the simulator. These are sparse functional checks.

Run `python test/e2e/offline/quote_timing.py --ledger exchange-ledger.json
engine.log` on a saved simulator run. For Cloud Logging, supply the JSON
export with `--orders orders.json --fills fills.json` (arrays of admin items
from the same market and window). A verified link means both hashed IDs,
the pair and side matched. It never proves eligibility or permission to trade.
The report keeps process lifetimes separate, deduplicates repeated log
snapshots and reports a burst only if every expected executor has a write
marker and durable OPEN. Entirely missing bursts are not observable.

### Additional Demo windows on 00568-bbz

All times below are UTC on 2026-12-22. These are observations of deployed
dev, before the local follow-up. Both exports contain only warnings for
owner generation 984. No complete INFO submission stream was available.

| Window | Orders / fills | Eligible / two-sided (s) | Policy (s) | Unverified eligibility (s) | Conditional / conservative |
| --- | --- | --- | --- | --- | --- |
| 05:01:19–05:31:19 | 324 / 20 | 107.61 / 103.86 | 1,582.19 | 110.19 | 96.51% / 47.68% |
| 06:28:07–06:58:07 | 1,880 / 62 | 206.14 / 179.08 | 1,174.47 | 419.39 | 86.88% / 28.63% |

The first window had three Follow Market continuations and only SELL fills.
The second changed from Sideways to Follow Market, Follow Token and back
to Sideways. Its 43 BUY and 19 SELL fills therefore cannot serve as a
matched workload. At 06:58:07 the service was running without a HALT, with
10 working SELL orders. The BUY side had zero orders and explicitly reported
`spot_outflow_limit`. No limit was changed. The remaining eligible gap was
27.05 s. Policy time is excluded from that gap.

Of 3,473 warnings in the second window, the report matched 23 sampled
replacements to both ledger legs. Two pending observations remained unmatched.
The sampled fill-to-OPEN p50/p95/max was 1,830/2,799/2,875 ms for 21 BUYs
and 370/14,017/14,017 ms for two SELLs. The longest SELL at 06:47:36 took
5 ms to record a missing account prerequisite, reached account readiness
at 13,594 ms, committed its checkpoint at 13,700 ms and proposed at
13,706 ms. After one rejected attempt, dispatch was observed at 13,876 ms.
The 13,589 ms between missing and ready bounds the observed wait. It does
not isolate the time spent at OKX, reading the account or scheduling.

Across those 23 observations, the two largest bounded intervals were account
evidence (14.55 s) and outflow reconciliation (12.85 s). There were 1.06 s
in checkpoint stages and 26.18 s without attribution. These are sums over
orders, which may run concurrently or while restricted. They cannot be
subtracted from eligible coverage. No engine stall was logged. The older
marker starts at the sampled fill, so do not compare directly to the new
tracker clock.

### Full load retest on the local follow-up

Two `--profile all --cpus 2 --daily-cache-ttl-seconds 15 --keep-going
--incident-diagnostics` runs on emulated amd64 used the same load budgets.
Artifacts are local under `build/mm-load/`. The earlier PR #9 comparisons
above remain historical.

- `20261222-105903-61560c`, image `sha256:6c21563901280115ebe5858f0acf9921971e1f6a398697d775270f8bac94896a`,
  passed all five fault probes and failed only `pool_wait_growth`. The
  interpreter change alone was insufficient. Of 65 sampled pre-ping stacks,
  34 included the idle reconciliation poll and 11 a funding checkpoint read.
  Stack samples describe where time was observed, not the number of calls.
- `20261222-123014-c5b971`, image `sha256:05bd9e8e36444261d62aec6ed2d8013e5d24b4f5ac05911fbf0f5a5c27964b0a`,
  passed the full load profile and all five fault windows. The initial
  reconciliation hint and funding checkpoint SELECT now verify the connection.
  Only an invalidated read can retry once. Claims still lock and recheck
  the owner and receipt in a separate ordinary transaction. Tests first
  reproduced one unnecessary ping per read, then verified a dead backend,
  a missing state row, stale ownership and concurrent completion.
- Minute coverage groups validated rows and sums their numeric columns
  once per minute. The regression reproduced a fractional restriction sum
  of 5.899999999999995 instead of 5.9. A local 1,800-bucket projection
  took 1.382 ms before and 0.666 ms after (best of five 200-call runs).
  No eligibility rule or window boundary changed.

| Median of minute p95s, first five → last five, ms | First follow-up | Final follow-up |
| --- | --- | --- |
| Engine checkout | 10.03 → 21.64 | 1.56 → 1.64 |
| Engine queue | 0.044 → 0.040 | 0.043 → 0.040 |
| Engine pre-ping | 12.10 → 26.54 | 2.03 → 2.21 |
| Engine SQL | 2.89 → 8.20 | 3.94 → 8.96 |
| Engine loop lag | 9.03 → 19.81 | 10.69 → 17.42 |

Each soak ran for one hour with 58 samples. The checkout floor remained
20 ms. There are fewer ping calls in the new population. Checkout results
do not establish faster SQL or HTTP. API checkout rose from 1.71 to
7.76 ms. Soak HTTP read p99 increased from 442.09 to 675.09 ms on this
pair of runs. Repetition would be needed to attribute the difference.

| Final window | Completed reads | p95 / p99 ms | Fills | Exchange account reads |
| --- | --- | --- | --- | --- |
| Warmup | 6,000 | 102.88 / 472.55 | 300 | 62 |
| Mixed | 18,000 | 102.71 / 386.97 | 900 | 189 |
| Bursts | 1,800 | 104.44 / 621.82 | 90 | 26 |
| Soak | 72,000 | 111.38 / 675.09 | 3,596 | 768 |

Each window had zero unexpected errors. The soak generated four fewer
fills than the nominal target. All 4,886 unique fills matched the recorder
and positions matched. Retained growth was 33.90 MiB against 64 MiB.
Feed loss, owner restart, queue expiry, database delay and database
failure passed. This verifies the local load gate only.

### Spot ladder and replacement verification

Run `python scripts/test_e2e_offline.py --image hummingbot-cloudrun:okx-followup --trading-env demo --scenario quote-timing`.
This opt-in test keeps the regular E2E shards unchanged. A first run with the
usual bounded logs (`20261222-122540-43f9ee`) passed the simulator checks
but dropped 602 submission rows and could not qualify eight bursts.
Those runs used an offline entrypoint that copied quote sends, OPENs and submit spans
into a bounded queue drained on the watchdog. The [follow-up](#five-phase-follow-up)
removed that separate stream. Counters spanning switches are read once per engine. Replaying
two snapshots previously counted six unlinked OPENs instead of four.

The final image ran twice, A `20261222-135751-420570` and B
`20261222-140149-ead7e5`. Each replay starts at one level and switches
to two through ten. Each step has distinct lanes on one process clock,
matching simulator order IDs, pair and side, submission header markers and
durable OPENs. Both runs delivered all 112 OPENs in 12 bursts with zero
offline stream drops. The last step fills a BUY and a SELL, duplicates the
notifications, restores both orders and stops with two unique stored fills
and no working or unknown orders.

| Levels per side | A last dispatch / OPEN ms | B last dispatch / OPEN ms | A BUY / SELL handoff ms | B BUY / SELL handoff ms |
| --- | --- | --- | --- | --- |
| 1 | 70 / 103 | 58 / 89 | start | start |
| 2 | 84 / 110 | 58 / 89 | 265 / 284 | 238 / 255 |
| 3 | 63 / 90 | 59 / 92 | 239 / 254 | 238 / 253 |
| 4 | 80 / 114 | 78 / 106 | 238 / 261 | 251 / 273 |
| 5 | 94 / 123 | 92 / 126 | 254 / 281 | 254 / 279 |
| 6 | 208 / 232 | 403 / 428 | 395 / 446 | 261 / 313 |
| 7 | 216 / 244 | 158 / 199 | 479 / 323 | 602 / 353 |
| 8 | 367 / 392 | 286 / 315 | 381 / 424 | 926 / 555 |
| 9 | 255 / 285 | 327 / 358 | 431 / 412 | 484 / 331 |
| 10 | 279 / 309 | 335 / 361 | 480 / 431 | 438 / 497 |

Step times start at the earliest matched proposal. Handoff uses the
simulator clock from each side's final previous cancellation to its first
new order. All 18 cutovers were below 2 s per side. The longest time from
the last cancellation across both sides to the last new order was 722 ms.

| Proposal to header callback, ms | n | p50 | p95 | p99 / max |
| --- | --- | --- | --- | --- |
| A BUY | 56 | 67.37 | 263.84 | 278.70 |
| A SELL | 56 | 149.90 | 254.69 | 366.43 |
| B BUY | 56 | 58.42 | 273.78 | 371.09 |
| B SELL | 56 | 120.93 | 337.76 | 402.45 |

All four distributions exceed the proposed 250 ms p95. None exceeds
500 ms p99. These include all orders under instrumentation and emulation.
They cannot certify the healthy-only latency goal. Tracker receipt to
durable OPEN was 481.88/344.11 ms (BUY/SELL) in A and 678.95/421.18 ms
in B. Release report to first write took 170.63/24.76 ms and
373.68/338.50 ms respectively. Only first attempts count in this last
metric. The report is a proxy for release, not proof of when every
prerequisite became valid. Four replacements cannot establish tail
latency on Demo. No process restart or unresolved outcome was forced in
these two replays.

Local follow-up checks included 1,158 focused tests, a separate 43-test
harness and reporting run with overlapping cases, 103 PostgreSQL tests,
2,048 replay sequences and schema/type checks. The full CI and packaged
suite results earlier in this file belong to the original PR. The local
follow-up has not been deployed. Qualifying a new deployment still requires
a complete submission stream, matching 30-minute traffic and step windows,
and real fill and recovery evidence across restarts. A warning-only export
cannot establish a healthy percentile or prove the absence of slower paths.

### Separating dispatch time from rate limiting

The report splits writes above 250 ms only when the same order has ordered
proposal, durable intent, final permission and header markers. In A, 7
writes crossed the threshold. Their summed 2,054 ms consisted of 379 ms to
intent, 1,673 ms from intent to permission and 2 ms to headers. In B,
24 writes crossed it with 1,303, 5,889 and 6 ms respectively. Permission
is the end of the middle interval. That interval includes rate limiting
and scheduling as well as the authorization itself.

The regular sampled log retained matching `order.submit` spans on 11 of
those 31 orders. Each showed 200–315 ms of throttle wait and 5–41 ms
of final authority work. The remaining 20 lack that span. The test-only
watchdog now includes those spans. The local Spot connector is configured
for 20 POSTs per 2 s with 5% safety margin. A ten-level two-sided ladder
alone uses 20 POSTs. Previous placements can still consume capacity at
a rapid switch. To isolate this effect, use `--scenario quote-timing-spaced`.
This control waits 2.2 s after the ladder is working and before requesting
each switch or injecting the fills. It changes no runtime pacing, permission,
or exchange budget. Keep the continuous-switch results alongside it.

Control `20261222-140517-264cbb` used the same image, two CPUs and the
same 112 observed sends and durable OPENs. The 103 available submit spans
had throttle p95 0.181 ms and max 0.201 ms. Nine submit spans were
unavailable, so their throttle times remain unknown. Proposal-to-write
p50/p95/p99/max fell to 59/118/131/131 ms on BUY and 121/186/199/199 ms
on SELL (56 per side). At ten levels the last dispatch was at 199 ms
and last OPEN at 254 ms. Maximum per-side switch gap was 374 ms.
Tracker-to-OPEN measured 191 ms BUY and 749 ms SELL. The SELL release
report followed its proposal, so no release-to-first-write duration was
inferred for it. These results meet the local dispatch target with fresh
rate capacity. They do not qualify back-to-back bursts or Demo. There is
no reason to introduce a fixed sleep into the runtime.

### Account evidence after executor retirement

Local replay reproduced a temporary withdrawal followed by admission with a
pre-fill account snapshot. Once the executor had transferred its position,
another level could pass the final order check using the old amount.
The connector now retains the latest fill evidence per pair and side.
Spot rechecks both currencies before reusing the affected side. Perpetual
entries share the gross position limit, so either unconfirmed leg blocks
new exposure. Existing checks still govern reductions.

The [admission tests](../../test/hummingbot/strategy_v2/controllers/test_entry_fill_admission.py)
exercise partial fills, a profile switch and equal venue timestamps. The
[controller replay](../../test/hummingbot/strategy_v2/controllers/test_quote_progress_replay.py)
delays the wallet until after the executor retires and verifies that a
wallet update wakes the controller. The [PostgreSQL tests](../../test/integration/postgres/test_filled_entry_handoff.py)
restore native Spot fill times from a committed hold. The new process starts
its own receipt clock for equal-millisecond signed reads. Older checkpoints
without these times keep their existing startup checks. Perpetual startup
continues to reconcile signed positions against restored holdings.

This local evidence does not measure deployed replacement latency or
qualify the 30-minute two-sided coverage target.


### Entry rechecks before dispatch

A new fill can invalidate a queued maker entry after proposal. The
[PostgreSQL replay](../../test/integration/postgres/test_submission_admission_fairness.py)
injects the fill at intent admission, final authorization and dispatch.
Before the fix, the unsent order retired even when account proof arrived
on the next turn. The first two gates now share each stage's existing
300 ms budget across wallet, outflow and fill waits. They release the
writer before waiting, keep the same order ID and repeat admission on
wake. The 18 BUY and SELL cases cover proof arrival, revocation and timeout.
The mock venue observes one send only on a successful pre-marker recheck.
After the send marker, a failed gate cannot enter this wait.

A newer fill advances the evidence required by all waiters. Spot checks
the affected side. Perpetual requires both outstanding hedge legs before
the controller resumes opening risk. [REST and WebSocket replay](../../test/hummingbot/connector/derivative/okx_perpetual/test_position_absence_proof.py)
verifies that an older position update cannot release a retired entry.

The controller reports `entry_fill_pending` during the handoff and after
retirement. Coverage treats missing evidence as unverified. Submission
spans record `admission_fill_wait_ms` and `final_fill_wait_ms` separately.
The first-write metric requires a single proposal, a single submission
and no observed rejection or retry. Older rows without a submission count
remain in the overall replacement sample only. These checks use local
fixtures and do not measure deployed latency.


### Five-phase follow-up

Local verification on 2026-12-23, starting at `0bab5618c`. The Spot and
Perpetual handoff replays are described in the two sections above.

**Recovery.** Before the change, the service tests could confirm a pair of
pending Spot fills, restart and lose the wallet boundary. The tests deliberately
use different recorder, billing and execution times. Both the immediate repair
and deferred startup path now retain the latest verified execution time per
pair and side. Segmented proof keeps one clock per pending journal ID in
private progress across page retries and compares it on the second scan.
Complete-history proof takes the maximum during its existing reads. Reset
compares the fresh evidence with Check. An injected audit failure rolls back
the position and clock together. No extra ledger scan or public clock field
was added. A legacy incomplete proof missing the required clocks must be
checked again.

**Diagnostics.** A 270-span burst previously lost 206 completions to the
64-row snapshot ring before delivery. A separate 256-row backlog retained
256 and reported the 14 that overflowed. A 160-row burst with a failed
second write delivered every sequence once after retry. The watchdog splits
the stream into records up to 24,000 bytes, including sequence bounds, and
makes a final delivery attempt at shutdown. A permanent sink failure or
abrupt process death can still lose data. The report detects sequence gaps
inside an export. It cannot infer an absent prefix or suffix.

**Eligibility.** A two-second inventory restriction formerly added two
eligible seconds to the session and zero to the rolling window. Both now
use the same interval and endpoint evidence. The transition to running
earns no eligibility credit. Missing evidence remains unknown. Pending
orders can establish eligibility without proving a working quote. Earlier
session totals are retained as recorded. No risk or coverage threshold
changed.

**Local regression.** All 17,373 stable cases passed across four partitions
(6,028 / 327 / 2,295 / 8,723). Combined code coverage was 76.09%.
OpenAPI verification, 8,759 Cloud Run regression tests and 2,048 generated
order/wallet sequences passed. The suites overlap. Two additional harness
tests and a report test added after the stable run passed in targeted runs.

The four simultaneous PostgreSQL jobs hit the local 1,800-second limit
while sharing Docker with the E2E suite. The logs identified 1,853
distinct passing cases. The other 946, including the earlier failures,
passed together on a fresh disposable PostgreSQL 14 instance. Comparing
the exact test IDs against collection gave 2,799 unique passes, no missing
cases and no duplicates. This run does not certify CI shard timing.

All 44 offline scenarios passed on the same amd64 manifest
`sha256:95ee687d2d753165a669deb22325442dba9052bb1dbd67e5375c02829519dfe9`.
Local runs were `20261223-025707-e5419c`, `20261223-025722-f48757` and
`20261223-024850-41553b`. A separate image upgrade and rollback from
`0bab5618c` passed in `20261223-032045-7f173b`. Two initial harness
failures prompted new assertions. The cold guard check now compares
persisted recovery events with the first simulated acceptance after
restart. The inventory check waits for turnover of orders placed between
the two fills before checking budget and sizing.

**Controller replay.** Five runs of six native ACK cases produced 30
samples. Fill to send p95 was 12.61 ms, fill and cash ready to send p95
was 11.05 ms, and fill to OPEN p95 was 13.82 ms. The venue is mocked
and these measurements omit deployed database and network latency.

**Packaged diagnostics.** The ordinary stream exposed a second problem in
`20261223-032823-098601`. All 112 orders reached OPEN but only 103 submit
spans were available. A flush across a profile switch also split a two-order
burst across two session labels. Replaying the log with the new analyzer
finds the same nine missing submit spans and correctly groups the burst.

Twenty concurrent orders can have 60 active submit, placement and ACK
spans. The default active limit is now 64, up from 32. The report joins
the same revision, owner, generation, process, burst clock, executor, order,
lane and send time. A session label added at log flush is insufficient to
split a burst. Each OPEN needs a unique matching submit spanning the write.
Only the diagnostics capacity changed in the runtime after the full suites.
The diagnostics image `sha256:b523e7d75ff3869093cca2194935b8d5a499dac32081fb5e803266de9c9cd9c0`
passed the diagnostics-enabled shutdown scenario (24 created orders, five
intent batches) and the three runs below. The focused diagnostics retest included
454 unit tests and 15 PostgreSQL tests.

Each run exercised one through ten Spot levels per side in the unmodified
service process with diagnostics enabled. B paused 2.2 seconds between
stimuli, outside each measured interval. A and C issued consecutive
switches. Each run had 56 dispatched orders on each side, 12 complete
bursts, zero reported drops and zero internal sequence gaps. In each run,
one additional BUY attempt was blocked by `market_readiness_blocked` and
retried. It does not count as a venue dispatch or a first-attempt release.

| Run | Proposal to write BUY p95 / p99 ms | SELL p95 / p99 ms | 10 levels last write / OPEN ms | Worst handoff BUY / SELL ms | Fill receipt to OPEN BUY / SELL ms |
| --- | --- | --- | --- | --- | --- |
| A · `20261223-033135-d98339` | 131 / 174 | 232 / 407 | 191 / 237 | 611 / 578 | 413 / 135 |
| B · `20261223-033221-a52142` | 168 / 186 | 269 / 287 | 204 / 253 | 329 / 430 | 412 / 161 |
| C · `20261223-033326-1f5fa0` | 515 / 717 | 579 / 660 | 260 / 286 | 698 / 761 | 1,043 / 758 |

The two-second handoff target held on all 27 switches. The 250 ms p95
and 500 ms p99 write targets were not consistently met. For writes over
250 ms the summed throttle waits were 630 ms across two orders in A,
1 ms across five in B and 5,527 ms across 18 in C. Final authorization
took 20, 643 and 2,536 ms respectively, including 7, 602 and 2,192 ms
waiting for a slot. These are overlapping per-order durations. Adding
them together would overstate elapsed time. In C the BUY replacement
alone waited 615 ms on throttling. The six fills do not establish a tail
percentile. No venue limit, admission check or warning threshold changed.
These offline tests cannot establish the deployed 30-minute coverage SLO.

**Partial fill load retest.** The first 60-second probe exceeded the budget
of 34 balance and position reads. Its ledger shows a balance request after
each Spot fill and a position request after each Perpetual fill. All fills
were partial. The simulated wallet and position events carry the same
millisecond as the execution, without a matching position trade ID.
The account progress listener requested signed evidence even when no
level needed to open or retire. The budget assertion alone could not
attribute these reads to Dashboard traffic.

Four failing tests reproduced the extra requests across both markets and
sides. The observer now checks incoming evidence without initiating reads
for a resting partial. The fill still fences admission immediately. A
handoff, new entry or waiting dispatch requests signed proof when needed.
Further observations keep the existing retry path until proof arrives.

| Local probe | Admin reads | Fills | Exchange account reads | Admin p95 / p99 ms | Unexpected errors |
| --- | --- | --- | --- | --- | --- |
| Before · `20261223-033539-f22cd6` | 1,200 | 60 | 61 | 103.59 / 194.54 | 0 |
| After · `20261223-034201-b7a94f` | 1,200 | 60 | 12 | 104.69 / 232.67 | 0 |

Both probes used two CPUs, the same simulator and 15 fills per market and
side. The second passed all probe budgets on
`sha256:47c85a894f905f626975e8408b6300ca266b3d83b8e80c05319d6dff064588b4`.
The 80% reduction concerns exchange reads only. The pair does not show
lower HTTP latency or establish soak performance. The final change passed
3,604 focused tests across account observations, admission and handoff.

On that last build, 56 PostgreSQL handoff, Recovery store and service
tests passed. Packaged retests passed for initial position restart
(`20261223-034412-3b1448`), inventory skew (`20261223-034528-a71ee1`),
V2 Perpetual (`20261223-034700-a21947`) and spaced Spot timing
(`20261223-034832-767804`). The latter recorded 112 dispatches, 112
OPENs, one blocked attempt, zero drops and zero sequence gaps. BUY and
SELL proposal-to-write p95 were 154 and 232 ms respectively. The last
OPEN at ten levels took 301 ms. The slowest full ladder handoff took
656 ms. This is a single spaced run. The continuous-switch results above
remain relevant. The complete regression matrix predates this last change.

## Demo Random rotation on 00574-dvg

On 2026-12-23 the Spot BTC-USDT coverage window ran from 12:38:09.784666
to 13:08:09.784666 UTC, excluding the endpoint. Cloud Run routed 100% of
Demo traffic to `hummingbot-demo-00574-dvg`. Its image digest
`sha256:be392a902764773e44d294e38450b8841d834a89833aba46d1577a2c4160b364`
matched Cloud Build `d6532bd1-9091-478e-a04e-e4db0a9971ee` at
`a224ca07f`. The status snapshot and Cloud Run observations covered one
Random session and owner generation 990. At the end the bot was running
with recovery idle and three working orders per side.

### Rotation and coverage

The table splits API order creation and fill timestamps at `step_changed`
events. A fill can belong to an earlier step's order. The first and last
steps are partial. The last profile has only about ten seconds of exposure.

| Step | Profile | Start within window (UTC) | Orders BUY / SELL | Fills BUY / SELL |
| --- | --- | --- | ---: | ---: |
| 761 | Sideways | Already running | 511 / 661 | 9 / 0 |
| 762 | Sideways repeated | 12:47:59.636 | 617 / 822 | 23 / 4 |
| 763 | Follow Token | 12:57:59.700 | 99 / 113 | 9 / 21 |
| 764 | Follow Market | 13:07:59.689 | 3 / 3 | 0 / 0 |

The API reported a complete, measurement-ready 1,800 s window. Two-sided
quotes covered 1,245.53 of 1,274.93 eligible seconds (97.69%, target 99%).
The eligible gap was 29.40 s. Eligibility was unknown for 525.07 s,
including 5.60 s unobserved. Restricted time was zero. Across the whole
window, two-sided coverage was 83.23% and conservative coverage was 69.20%.
Keep these denominators separate. Different step durations and fill mixes
preclude a matched comparison with earlier revisions.

Of 2,829 orders, 2,324 were cancelled, 66 completed, six were created and
433 had `OrderFailure` without an exchange ID, failure reason or exchange
code. All 11 ERROR entries were `submission_safety_blocked` on six distinct
SELL IDs during the second containing the step 763 switch. None of those
six IDs appeared in the window's order history. These entries cannot
establish an exchange rejection or explain all 433 failures.

### Timing evidence and limits

Cloud Logging returned 4,828 warnings and 11 errors. The active `_Default`
sink exclusion filters Cloud Run logs below WARNING for this service.
Diagnostics were enabled, but the export contained zero
`order_submission_stages` INFO batches. The offline `quote_timing.summarize`
reader matched 56 distinct OPEN samples to API orders. Only 22 replacements
linked to fills. There were 15 unverified submit spans and 26 incomplete
bursts. The following warning-selected samples cannot establish healthy
dispatch percentiles or qualify every level.

| Interval (ms) | n | p50 | p95 | p99 | Max |
| --- | ---: | ---: | ---: | ---: | ---: |
| BUY proposal to write | 40 | 132 | 530 | 731 | 731 |
| SELL proposal to write | 16 | 121 | 552 | 552 | 552 |
| BUY proposal to durable OPEN | 40 | 315 | 746 | 937 | 937 |
| SELL proposal to durable OPEN | 16 | 284 | 730 | 730 | 730 |
| BUY fill receipt to durable OPEN | 20 | 2,044 | 6,341 | 6,568 | 6,568 |
| SELL fill receipt to durable OPEN | 2 | 445 | 1,241 | 1,241 | 1,241 |
| BUY release report to first write | 15 | 503 | 4,356 | 4,356 | 4,356 |
| SELL release report to first write | 2 | 82 | 151 | 151 | 151 |
| Complete burst to last write | 35 | 121 | 285 | 731 | 731 |
| Complete burst to last durable OPEN | 35 | 284 | 614 | 937 | 937 |

Two BUY replacements with orders created at 12:54:37 UTC took 6.34 and
6.57 s from fill receipt to durable OPEN. Their first proposals appeared
4.63 and 4.66 s after receipt. Each recorded two proposals and two submits.
Across all linked replacements, 36.69 of 54.38 cumulative order-seconds
remained unattributed. Concurrent waits can overlap. These totals cannot
be subtracted from the coverage gap.

The window contained 37 slow-stage reports and no reported loop stall.
Of 3,256 wallet rechecks, 3,230 cited `wallet_signed_conflict`. Of 964
Spot withdrawal requests, 957 cited `account_balance_unavailable`. These
counts suggest checking balance evidence during the pre-proposal waits.
They do not establish depletion or account for all unknown seconds.

For the next comparison, retain the submission INFO event specifically
for Demo, verify stream completeness and collect two matched windows
with fills and switches. Cross-restart timing and probe acceptance still
require separate evidence.

### Why quotes were withdrawn on 00574-dvg

For the same 30 minutes, join each withdrawal's order reference to the
API client order ID using the diagnostic hash. The 2,829 API keys were
unique. The 957 `account_balance_unavailable` withdrawal reports selected
2,615 executors. Of these, 82 lacked an order ID and 89 referenced an
order outside the returned set. The remaining 2,444 matched 2,209
cancellations, 219 failures and 16 completions. A stop request can race
a fill. Keep the reservation until terminal proof.

Of 2,324 cancellations, 2,209 (95.05%) had a matching withdrawal during
a balance wait. For 2,170 the API update followed the request by less
than a second. This association includes other withdrawal policies.
It does not mean all 2,209 could have been avoided.

| Classification of matched cancellations, counted once | Orders |
| --- | ---: |
| Original 300 ms dispute deadline expired | 598 |
| Still awaiting venue ACK when selected | 595 |
| Pending creation without verified task stage | 398 |
| Invalid evidence, underlying exception unavailable | 262 |
| Order identity mismatch | 145 |
| Other reasons including price policy and refresh | 211 |

All 3,230 signed conflicts retained the currency timestamp. In 3,227 the
private frame was newer than the signed account timestamp. In all 1,528
USDT cases, available plus frozen cash was below total cash on both
views. The difference changed in 1,451 cases. These observations do not
prove insufficient funds. The 3,230 records also include 648 shared
BTC/USDT frame times and coalesced requests. They are not a count of HTTP
calls.

The [wallet verifier](../../hummingbot/connector/okx_account_observations.py)
requires an exact cash split for a matching in-flight read to clear the
freeze dispute early. A residual prevents that shortcut. New private
changes can advance the required read start without extending the original
retention deadline. The [controller](../../controllers/market_making/life_mm.py)
can also request a stop before that deadline for a BUY awaiting ACK during
a quote-wallet dispute, or a SELL without independent base cover.

At 12:54:31 UTC four BUY fills coincided with a market-price readiness
withdrawal and pending terminal evidence. The two slow replacement orders
above linked to different first-attempt denials. One lacked verified
balances at intent, the other awaited Spot outflow reconciliation.
Successful outflow previews had ample headroom. The HTTP response followed
the successful write by about 108 and 101 ms respectively. For the first
order the write was at 12:54:37.695, withdrawal at 37.793 while awaiting
ACK, ACK at 37.865, durable OPEN at 38.025 and recorded cancellation at
38.614. The engine's bounded history dropped 13 and nine pre-proposal
transitions respectively, so the entire pre-proposal delay cannot be
assigned to either cause.

Local verification used the exact window's 3,230 clock patterns with
synthetic amounts in the [wallet replay](../../test/hummingbot/connector/okx_lifecycle_replay.py).
All passed, as did 3,133 account and retention tests. A separate local
experiment used the [ten-order fixture](../../test/hummingbot/strategy_v2/controllers/test_spot_wallet_retention.py).
It crossed three ACK states (all open, BUY pending, SELL pending), two
dispute scopes (USDT alone or both), three read cases (residual with or
without overlapping REST, exact split with overlapping REST), and two
follow-up schedules (covering read after 200 ms or none before expiry).
All 36 cases behaved as expected. For ten open orders with a residual,
the covering read prevented all stops. Without it all ten were selected
at expiry. During a USDT dispute a pending BUY could be selected before
that read. A pending SELL with independently verified BTC stayed when
only USDT was disputed. These controlled cases establish the mechanism.
The warning stream lacks per-read start and completion times to count
actual overlapping reads on Demo.

### Local follow-up to the 00574-dvg withdrawals

The 36-case experiment above was repeated against `8fb874fa8` and the
working tree. Both used identical task bindings to the original executor,
session, generation, controller and level. Each case started with five
BUYs and five SELLs. Counts below are stop requests across independent
cases. Early requests also count in the corresponding schedule total.

| Requests | Before | After |
| --- | ---: | ---: |
| Before the deadline, across all 36 cases | 12 | 0 |
| Total with a covering read at 200 ms | 6 | 0 |
| Total without a follow-up read | 120 | 120 |

In both versions, an unresolved dispute still withdrew all ten orders
at or before 300 ms. No timer was extended. The [new retention tests](../../test/hummingbot/strategy_v2/controllers/test_spot_wallet_retention.py)
check the fee-inclusive reservation, loss of authority, intervening cash
shortfall, fill, wrong level and Stop. The [native PostgreSQL case](../../test/integration/postgres/test_submission_admission_fairness.py)
verifies one submission and one reservation even before the first OPEN.

The [account tests](../../test/hummingbot/connector/test_okx_account_observations.py)
also exercise a second USDT frame with a later envelope but identical
amounts. If the signed request began after the last amount change and
its response proves the latest frame and all affected rows, the poll
uses one read instead of two. A real intervening change, a tied account
clock, a mismatching response or an independent fill still requires
another read. The residual itself provides no spending power.

The [diagnostic tests](../../test/hummingbot/core/test_submission_stage_evidence.py)
retain up to 24 proposal and 24 retry transitions per replacement, preserve
drop counts and split large reports at the 24,000-byte limit. Expired
holds expose elapsed wait and last frame age in milliseconds. Use these
fields to separate a continuing stream of changes from a stalled recheck.
The local experiment cannot predict the proportion of Demo withdrawals
that qualify or establish the 99% coverage target.

Local runs passed 4,591 controller, wallet, guard and diagnostic tests,
690 OKX connector and timing tests, and 143 PostgreSQL tests across
submission admission, fill handoff, Spot outflow and quote runtime work.
The 36-case comparison is now a parameterized regression test alongside
the 22 scoped-transport cases. All 58 passed together. Timing replay
passed 3,230 inputs per adapter and 2,048 generated lifecycle sequences.

The subsequent local CI run passed 17,486 stable backend tests and
2,818 PostgreSQL tests across four shards. The offline E2E merger verified
all 44 scenarios across three shards on the same Linux amd64 image
(`sha256:75d55a66938b7f9776b5a93f0fa3ba6e0bec8f767adf608533d2d383543c007b`
manifest). No previous image was supplied for the optional upgrade check.
These regressions do not measure post-deploy coverage on Cloud Run.

## Demo Spot window on 00575-qsh

On 2026-12-24 Cloud Run routed 100% of Demo traffic to
`hummingbot-demo-00575-qsh`. The deployed image digest
`sha256:dbf0f9ec14583634f9dbf6b1ea94247db9373bc6815eadd13898fc6ed19a1b94`
matched the deployment log for Cloud Build `ca79148a-a47f-43e5-8f62-dc666c806d19`
at `b3be88fed`. The Spot BTC-USDT window spanned 01:50:44.121468 to
02:20:44.121468 UTC, end exclusive. All 1,419 retained log entries
matched one Random session, revision and owner generation 991.

The status API reported a full, measurement-ready window. The 99% target
was met for eligible seconds in this window only. The two revisions had
different activity and restrictions, so the results cannot isolate the
effect of the wallet change.

| 30-minute measure | 00574-dvg | 00575-qsh |
| --- | ---: | ---: |
| Eligible seconds | 1,274.93 | 877.63 |
| Two-sided eligible seconds | 1,245.53 | 873.17 |
| Eligible gap in seconds | 29.40 | 4.46 |
| Restricted seconds | 0 | 748.15 |
| Eligibility unknown in seconds | 525.07 | 174.22 |
| Conditional eligible coverage | 97.69% | 99.49% |
| Conservative eligible coverage | 69.20% | 83.01% |
| Two-sided across the whole window | 83.23% | 55.56% |

API history contained 679 distinct orders and 36 fills. Rows below use
order creation and fill timestamps split at `step_changed`. The first
and last steps are partial. A fill can follow its order into a later step.

| Step | Profile | Start within window (UTC) | Orders BUY / SELL | Fills BUY / SELL |
| --- | --- | --- | ---: | ---: |
| 840 | Sideways | Already running | 180 / 258 | 13 / 0 |
| 841 | Follow Token | 01:57:59.645 | 66 / 76 | 17 / 4 |
| 842 | Follow Token repeated | 02:07:59.640 | 0 / 43 | 2 / 0 |
| 843 | Sideways | 02:17:59.872 | 0 / 56 | 0 / 0 |

At the endpoint and again at 02:23:41 UTC the bot was running with
recovery idle, zero BUYs and ten SELLs. The active 500 USDT hourly Spot
limit had zero allowance left. The controller reported `spot_outflow_limit`.
These snapshots do not explain every restricted second. The later
`/ready` probe returned 200 with `X-Hbot-Health-Source: api`.

The export included 1,384 warnings and 35 errors. All errors were
`submission_safety_blocked` from 01:57:59.703 to 01:58:00.218 UTC during
the first switch. None of the 59 `OrderFailure` rows supplied a failure
reason or exchange code. These counts cannot prove venue rejection.

The active `_Default` sink exclusion `drop-cloudrun-below-warning`
still filtered Demo INFO. The export had zero `order_submission_stages`
batches. The offline timing reader matched 18 BUY and 11 SELL proposal
to write spans, 20 complete bursts and 13 BUY fill replacements. It
reported 13 unverified submit spans and 10 incomplete bursts. The longest
linked fill to durable OPEN took 6.61 s. Of 34.82 cumulative replacement
seconds, 19.00 remained unattributed. These warning-selected samples do
not qualify healthy percentiles, SELL replacements or cross-restart bounds.
No recovery duration can be inferred from an idle endpoint.

Before comparing again, verify retention of the Demo submission event,
then collect matched profiles, fills, switches and restriction exposure.
Keep risk limits unchanged. The [five outstanding checks](../../docs/plans/MM_OKX_RUNTIME_OPTIMIZATION_TDD_PLAN.md#five-phase-follow-up--2026-12-23)
still require connected evidence.

## Admin submission stream verification

On 2026-12-24 the shared INFO exclusion remained in place. Revision
`00575-qsh` had both Demo diagnostics and the admin API enabled, but it
predates the [submission stream](../../docs/cloudrun.md#demo-submission-timing-retention).
The following offline runs used the same local linux/amd64 image with manifest
`sha256:b14411827477bf2e1fe9ecc8ee802d8615f14d1e39aeebeb28eccadd58c9906f`.

| Simulator run | Admin batches matching stdout | Missing sequences | Dropped rows | Verified replacements |
| --- | ---: | ---: | ---: | ---: |
| `quote-timing` (094822-3b2ed3) | 23/23 | 0 | 0 | 2 |
| `quote-timing-spaced` (094950-44a1c5) | 28/28 | 0 | 0 | 2 |

The [scenario](../../test/e2e/offline/scenarios/mm_quote_timing.py) compared
the API messages with the observed stdout prefix, the resulting timing report
and all ten ladder steps. Each run covered one BUY and one SELL replacement.
Both used a simulated venue and disposable PostgreSQL. These checks verify
local delivery only. The connected 30-minute comparison remains open.

## Demo Spot window on 00576-9l9

On 2026-12-24 from 08:37:54 to 09:07:54 UTC, revision `00576-9l9`
(`2ed61d519`, owner generation 992) recorded 1,590.11 two-sided seconds
in 1,608.12 eligible seconds for BTC-USDT. Conditional coverage was 98.88%
against a 99% target. Eligibility was unknown for 191.88 seconds. Counting
only verified two-sided eligible time over all 1,800 seconds gives 88.34%.

The admin buffer retained the last 128 of 377 batches, covering 08:57:16
through 09:07:53 UTC. No sequence gaps or dropped rows appeared within
that segment. Timings below use only matched samples in that segment.

| Side | OPENs | Proposal to first write p95 | Verified replacements | Fill receipt to durable OPEN p95 |
| --- | ---: | ---: | ---: | ---: |
| BUY | 116 | 389.4 ms | 3 | 1,535.7 ms |
| SELL | 147 | 323.6 ms | 42 | 1,355.5 ms |

Of 43 writes taking over 250 ms from proposal, 30 waited at least 1 ms
on the wallet and 13 waited at least 50 ms for the final writer. Among
the other 220 writes those counts were 35 and 4. These groups overlap.
The previous 250 ms writer evidence threshold missed waits inside slow
submissions. The new 50 ms threshold records the contributing writers
without changing the dispatch target. Wallet recheck events can share
a signed read, so event counts cannot establish the number of redundant
HTTP requests.

### Local replay of six prepared Spot orders

Run `python scripts/test_postgres.py test/integration/postgres/test_quote_runtime_work.py -k six_prepared -s`.
The test uses disposable PostgreSQL, three BUYs and three SELLs, a simulated
75 ms signed balance read and a simulated venue. The clock starts at release
of the prepared orders and stops at transport entry. Values are medians of
three paired runs, alternating which version runs first.

| Private update during signed read | Version | Signed reads after release | First send | Sixth send |
| --- | --- | ---: | ---: | ---: |
| Repeated base amounts with a cash residual | `2ed61d519` | 2 | 169.8 ms | 223.2 ms |
| Same repeat | Patched | 1 | 86.6 ms | 121.9 ms |
| New freeze | `2ed61d519` | 2 | 173.6 ms | 227.5 ms |
| New freeze | Patched | 2 | 165.1 ms | 193.0 ms |

Only the repeated frame saved a read. Local scheduling and database time
varied between runs. The regression checks read counts, six acknowledgements
and no pending creations. A separate deterministic test schedules a cancel
ACK during the idle writer yield and checks the order of execution. Neither
test establishes the deployed latency improvement. Collect another full
window after rollout and compare the same stages, volume and side mix.

## SELL contention replay on 00577-9vv

The retained Demo submission batches for 2026-12-24 15:41:15–15:59:08 UTC
contain 262 matched BTC-USDT SELLs. Of the 43 above 250 ms from proposal to
first write, four waited for the wallet and for both an intent and a cancel
ACK at final authorization. One took 523.1 ms from proposal to first write.
Its final authorization took 333.1 ms, including 100.0 ms of wallet wait
and 198.0 ms of writer wait (117.2 ms intent, 79.6 ms cancel ACK plus
tracker updates and scheduling). The trace does not establish the order
of those waits or the number of balance requests.

Run `python scripts/test_postgres.py test/integration/postgres/test_quote_runtime_work.py -k sell_dispatch -s`.
The local test on `9b2fe5ef5` uses disposable PostgreSQL and the native
Spot connector with simulated LIFE-USDT orders. Time starts when the
prepared SELL enters final authorization and ends at simulated transport
entry. Each signed wallet read costs 50 ms. The SQL delay below is injected
per worker statement, independent of the observed cloud timings. Values
are medians of three runs for each schedule.

| Wallet | Other writes | Added ms per SQL statement | Wallet wait ms | Writer wait ms | Dispatch ms |
| --- | --- | ---: | ---: | ---: | ---: |
| Stable | After dispatch | 0 | 0 | 0.0 | 5.5 |
| Stable | Queued | 0 | 0 | 22.3 | 27.2 |
| Changed | Queued | 0 | 103.4 | 49.2 | 161.1 |
| Stable | After dispatch | 8 | 0 | 0.0 | 28.4 |
| Changed | After dispatch | 8 | 103.2 | 0.0 | 140.6 |
| Stable | Queued | 8 | 0 | 175.8 | 208.7 |
| Repeated | Queued | 8 | 51.6 | 188.2 | 275.6 |
| Changed | Queued | 8 | 103.1 | 189.2 | 328.0 |
| Changed | During wallet I/O | 8 | 103.7 | 66.4 | 204.7 |

The queued schedule releases the sibling's remaining SQL when the target
requests the writer. Starting that work during wallet I/O instead saved
123.3 ms in this comparison. Both schedules executed eight statements
during the sibling intent, five during cancellation and two at final
authorization. Both changed-wallet cases required two reads. This isolates
the cost of the schedule under load. It does not establish Cloud SQL latency
or the benefit of a deployed change.

### Shared wallet wake and PostgreSQL write comparison

The same replay cases ran three times each against `9b2fe5ef5` and the
patch in alternating order (old/new, new/old, old/new). All runs injected
8 ms per worker statement and required two 50 ms signed reads after a
balance change. The table shows medians from final authorization to
simulated transport entry and the time spent waiting for the writer.

| Other work | Dispatch before (ms) | Dispatch after (ms) | Writer wait before (ms) | Writer wait after (ms) |
| --- | ---: | ---: | ---: | ---: |
| New intent wakes on the same balance proof | 221.8 | 124.6 | 99.3 | <0.1 |
| Intent in progress and cancel ACK queued | 309.7 | 246.9 | 180.4 | 113.9 |
| Both writers progress during wallet I/O | 167.1 | 133.3 | 42.1 | 9.4 |

In the first case the sibling registered first. On the baseline it started
writing before the prepared SELL in all three runs. Giving fresh intents
one event loop turn after wallet confirmation let the prepared SELL claim
the writer first in all three patched runs. An active writer still runs
to completion. Combining writes within the same transaction reduced the
queued intent from eight statements to six and cancellation from five to
four. Final authorization still used two statements.

Tests check ordering, work counts, durable records and send safety. Wall
times vary with host load (the first queued baseline took 1,304.8 ms).
These three-run medians cannot predict a Cloud Run percentile. Compare
proposal-to-first-write and final writer wait on matched Demo SELLs after
deployment.

## Connected Spot window on 00584-kgs

On 2026-12-26 the Demo BTC-USDT coverage window ran from 02:12:14.424930
to 02:42:14.424930 UTC. Cloud Build linked `9b5aceebb` to the serving
image `sha256:6ed01d267f90dbac42583a0ccc3490390f17a38397a09230d151566e772398c5`.
The revision had 100% traffic, 2 vCPUs and 1 GiB memory. The observation
used read-only admin requests and Cloud Logging.

### Submission and history checks

Three overlapping reads of the [admin buffer](../../docs/cloudrun.md#demo-submission-timing-retention)
gave 253 unique batches from 02:11:31.499 through 02:42:25.097 UTC after
removing 132 duplicate copies. All shared one revision, owner generation
1001, session and engine process. Each batch passed `valid_submission_batch`.
Sequences 66,258–72,025 were contiguous with zero drops. The 245 batches
inside the coverage window contained 5,636 completions (66,346–71,981).
Selecting by completion time gave the same batches. All history pages
were drained with time on either side of the window.

- All 772 order IDs in history matched a submit. The 712 dispatched orders
  each had one send, response and durable OPEN with a consistent lane.
  The other 60 had blocked submissions and `OrderFailure` in history.
  Ten additional blocked attempts had only admission and submit evidence.
  The corresponding warnings cited market readiness five times and
  outflow reconciliation five times. None had a placement span.
- The 26 fills belonged to 24 orders. Summed amounts and sides matched
  all 24 history records. Each of the 23 fully filled orders had a
  replacement OPEN on the same lane. One partially filled SELL was
  cancelled with a remainder and was excluded from full-fill latency.
- Recomputing the lane from session, controller, pair, side, level and
  generation matched all 712 OPENs. Steps 135–137 used `sideways` (657 OPENs
  across ten levels per side). Step 138 used `follow_token` (55 OPENs across
  three levels per side). Only the last of three step changes switched
  profile. The first and last steps were partial. Level counts are the
  distinct levels observed over time, not simultaneous depth.

### Coverage and latency

The full 1,800 s window had `measurement_ready=true`. Two-sided quotes
covered 1,623.54 of 1,626.87 eligible seconds (99.80%, target 99%).
The eligible gap was 3.32 s. Restricted time was zero and eligibility
was unknown for 173.13 s. Conservative coverage was 90.20%. The separate
rolling two-sided counter measured 1,743.54 s (96.86%). At the final
snapshot the bot was running with three orders on each side, idle
recovery and zero quarantined orders.

[Timing report](../../test/e2e/offline/quote_timing.py) results in ms
for the 245 batches, with nearest-rank percentiles. BUY and SELL rows
include every matched observation. Fill samples are sparse.

| Interval | Count | p50 | p95 | p99 | Max |
| --- | ---: | ---: | ---: | ---: | ---: |
| BUY proposal to first write | 363 | 200.6 | 579.5 | 733.9 | 997.9 |
| SELL proposal to first write | 349 | 112.8 | 338.6 | 570.5 | 779.0 |
| BUY proposal to durable OPEN | 363 | 377.7 | 793.6 | 1,067.7 | 1,194.0 |
| SELL proposal to durable OPEN | 349 | 275.3 | 524.9 | 768.3 | 1,038.5 |
| BUY fill receipt to durable OPEN | 11 | 470.5 | 1,113.1 | 1,113.1 | 1,113.1 |
| SELL fill receipt to durable OPEN | 12 | 521.8 | 1,374.9 | 1,374.9 | 1,374.9 |
| Burst to last write | 460 | 112.5 | 389.9 | 617.0 | 712.1 |
| Burst to last durable OPEN | 460 | 274.2 | 583.6 | 799.2 | 1,038.5 |

The report excluded 22 incomplete bursts from burst percentiles. A complete
stream can contain bursts where some proposed orders never reach OPEN.
Of 171 dispatches over 250 ms, 119 waited at least 50 ms for the final
writer, 80 waited at least 1 ms for the final wallet check and 60 did both.
Maximum recorded throttle wait was 0.689 ms across all 712 dispatches.
The two replacements over 1 s still had 641 ms (BUY) and 998 ms (SELL)
unattributed by the interval partition.

Cloud Logging recorded 20 slow-stage warnings spanning 38 operations,
two slow replacements, no loop stall and no ERROR during the window.
Of 17 unknown-eligibility events, 16 cited account balance availability
and one cited outflow reconciliation. These counts cannot assign seconds
to each cause. All 21 OKX 51603 status warnings matched recorded orders.
Seventeen subsequently reached durable OPEN and four were blocked before
dispatch. No `order_identity` withdrawal denial or
`position_checkpoint_pending` warning appeared in this interval.

This verifies stream continuity and the conditional coverage target for
one Demo window. It leaves the healthy latency subset, cross-restart
timings, recovery under uncertainty and matched before/after measurements
open.

## Local follow-up to 00584-kgs

On PostgreSQL 14, compare the pooled final authority query at `5c0f4419c`
with the grouped JSONB projection. Both versions returned the same fields
and values apart from the database clock. Each pair used the same row and
connection, alternating execution order. After two warm-up pairs, collect
40 pairs with `EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON)`.
The extra history is a synthetic string in `recovery_state.history`.

| Added history | Median server execution before / after (ms) | Median shared block visits before / after |
| --- | ---: | ---: |
| None | 0.370 / 0.341 | 15 / 11 |
| 8 KiB | 0.375 / 0.317 | 36 / 17 |
| 64 KiB | 0.627 / 0.405 | 92 / 33 |
| 256 KiB | 1.016 / 0.477 | 253 / 79 |

Other integration tests ran on the same host. These measurements exclude
network, writer queue and commit time. The regression test in
`test_send_gate_progress.py` bounds block visits for both checkpoint and
session history relative to a single read of the same value.

In the Spot wallet race test, a signed read that covered the queued
refresh reduced balance calls from two to one. A concurrent fill still
required a second call, down from three. Stale replies and newer disputes
also required another read. Both BUY and SELL deferred the status poll
during the local send-marker write and allowed it at transport entry.

With six prepared Spot orders and a simulated 75 ms balance endpoint,
the connector shared one signed read for a repeated wallet update (last
dispatch at 105 ms). A new freeze required two reads (last dispatch at
194 ms). All six orders received durable ACKs in each run. These are
individual local runs with a simulated venue.

The contribution of these races to Demo warnings and dispatch latency
still needs a matched post-deploy window.

## Spot wallet rechecks on 00585-nhg

From 06:14 to 06:44 UTC on 2026-12-26, 717 of 783 Demo wallet warnings
reported a changed cash residual. All 717 private frames postdated the
signed account time and retained the signed currency time. No frame
timestamp repeated within a currency. In 196 USDT rows only equity and
frozen balance changed. Another 119 also changed available equity. The
remaining 402 changed available cash (253 USDT, 149 BTC).

Replay each timestamp pair and field mask independently with synthetic
amounts satisfying the logged cash split. The log lacks amounts, HTTP
start times and subsequent REST replies. Each column below imposes a
response order and content on the same 717 observations.

| Replay condition | One balance read | Two balance reads |
| --- | ---: | ---: |
| Frame before request, later matching signed reply | 717 | 0 |
| Frame during request, later matching signed reply | 196 | 521 |
| Frame during request, matching reply tied at the frame time | 0 | 717 |
| Frame during request, later reply with previous amounts | 0 | 717 |

The 196 count describes an opportunity under forced overlap. Actual
savings depend on how often these events overlap a read that confirms
all disputed currencies. A change to available equity still requires
a separate read in this replay. With unchanged cash and a healthy
stream, a valuation update alone need not trigger an extra order sweep.
Scheduled and urgent polls still run.

Run `python scripts/test_postgres.py test/integration/postgres/test_quote_runtime_work.py -k six_prepared -s`.
With a 75 ms simulated REST delay, the USDT valuation case at
`d3e33cdc7` used two reads and dispatched the sixth order after 233 ms.
Two local runs with the change used one read and dispatched the sixth
order after 106 and 120 ms. A new base freeze or changed USDT available
equity required two reads. All six orders received durable ACKs.
These timings include local scheduling and PostgreSQL work.

For a deployed comparison, difference the counters on successive
`okx_wallet_recheck` records within one connector lifetime. Split at
owner changes, restarts and counter resets. `wallet_reads_total` counts
signed balance read attempts, including background reads.
`wallet_fault_reads_total` counts the subset started during a dispute.
`wallet_inflight_matches_total` counts responses that settled the whole
wallet with matching concurrent evidence. `wallet_fault_ms_total` measures
time with at least one unresolved currency, including the current interval,
counting overlap once. Existing funded quotes may remain open throughout.
Measure two-sided coverage separately.

## Spot USDT valuation and available cash on 00587-g49

Cloud Run emitted 702 `okx_wallet_recheck` records between 10:55:11 and
11:21:25 UTC on 2026-12-26. Of the 272 USDT records where only equity
and frozen funds changed, 226 arrived without a signed read in flight.
Reusing a matching in-flight response could not remove the first read
for those 226 events. Splitting at the counter reset at 11:00:42 UTC,
the two intervals recorded 44 in-flight matches and 79.846 seconds
with a wallet dispute. That duration counts overlapping currencies once.
It does not measure lost two-sided coverage.

The existing logs contain field names but no private amounts. They cannot
establish how often the following narrower proof holds. In a managed
Spot-only wallet, both rows must have identical principal, available cash,
available equity and currency time. Each row must also satisfy exactly
`equity - available_equity == frozen` and `available_cash + frozen <= cash`.
Keep the original signed cash observation and its freshness, invalidate
the old frozen collateral and retain the newer private frame time as a
fence against lagging reads. A pending fill or wallet dispute still requires
verification.

Run `python scripts/test_postgres.py test/integration/postgres/test_quote_runtime_work.py -k six_prepared -s`.
In a local run, six prepared orders reached dispatch in 30 ms with matching
amounts and zero extra balance requests. A 0.01 USDT mismatch required one
75 ms simulated REST read and reached the sixth dispatch at 106 ms.
Both cases persisted six acknowledgements. These are two synthetic inputs
on the same code version.

After deployment, difference `wallet_cash_preserving_marks_total` within
each connector lifetime to count frames handled by this proof. Compare
with signed reads, dispute time, blocked admissions and eligibility
unknown seconds over matching periods. A handled frame does not necessarily
save a whole HTTP request because concurrent reads can already coalesce.

## Spot USDT rechecks on 00588-9c8

From 12:42:59 to 13:12:59 UTC on 2026-12-26, Demo emitted 586
`okx_wallet_recheck` events. In 213 USDT frames only equity and frozen
funds changed. The counter for the zero-residual proof increased by 19.
Coverage recorded 123.04 seconds of unknown eligibility. The logs do
not show how much of this time these frames caused.

For a Spot-only account compare `eq - availEq - frozenBal` between
the signed row and the private frame. A constant nonnegative remainder
can be kept unavailable if both allocations fit within `cashBal - availBal`.
Require exact decimal arithmetic, unchanged principal and available limits,
and the same clock, freshness and pending-fill checks as for zero.
Discard prior frozen collateral. Never advance the signed observation.

Replay each of the 213 clock pairs separately with a fresh signed row,
no other faults and synthetic amounts. With cash 100, available cash 80,
available equity 79 and frozen funds moving from 10 to 11, an equity move
from 89.5 to 90.5 preserved cash in 211 cases. Two frames exceeded the
one-second clock bound. An equity move to 90.51 required rechecking
all 213. The actual amounts were absent from the logs.

In the six-order PostgreSQL test above, `usdt-fixed-hold` used one
simulated 75 ms read at `2fdeebc2b` and zero after this change. The last
dispatch took 127 ms and 28 ms respectively in single local runs.
All six orders received durable ACKs in both runs.

After deployment, measure the increase in `wallet_fixed_hold_marks_total`
within each connector lifetime. It is a subset of
`wallet_cash_preserving_marks_total`. Group remaining mark rechecks by
`wallet_mark_recheck_reason` before attributing any change in coverage.

## Spot fills during withdrawal on 00589-746

On 2026-12-26 around 13:55–13:56 UTC, four slow SELL replacements
coincided with withdrawal of the filled order. Three took 960, 975
and 1,999 ms from fill to the start of checkpointing. The last of
these spent 37 ms in the checkpoint itself. The fourth reached the
checkpoint in 22 ms and later encountered quote and retry waits.
This sample alone cannot prove that an account notification was lost.

The local replay at `7f8f7ee2c` filled an order during cancellation,
waited for the executor to request account evidence, published the
wallet update while blocked, then reopened the gate after 25 ms.
The stream stayed quiet. The executor interval was one second.
These single runs measure milliseconds from entering the account wait
to executor closure. They exclude checkpoint commit and exchange ACK.

| Scenario | SELL before | SELL after | BUY before | BUY after |
| --- | ---: | ---: | ---: | ---: |
| Report awaiting checkpoint | 1,001 | 30 | 1,006 | 30 |
| Session temporarily revoked | 1,005 | 30 | 1,006 | 32 |
| Wallet arrives after 1,080 ms during report wait | 2,007 | 1,116 | 2,008 | 1,113 |

The regression test `test_fill_during_withdrawal_rechecks_wallet_when_gates_reopen`
parks both clocks for 60 seconds and requires a fresh proposal after
exactly one position checkpoint. It covers both Spot and Perpetual.
On the next deployment compare `shutdown_account_recheck` with
fill-to-checkpoint time for the same order. Separate fills with
`report_deferred_at_ns` or `session_deferred_at_ns` from waits with
no observed deferral. Keep post-checkpoint delays separate.

## Spot BUY retries on 00590-lk6

At 14:45:22 UTC on 2026-12-26, two BTC-USDT BUY fills coincided with a
wallet withdrawal. The first replacement proposals came 276 and 648 ms
after the respective full-fill markers. The orders that reached OPEN took
1,587 and 2,298 ms, including 183 and 145 ms from final send to durable
OPEN. The second level had four proposals. The trace showed wallet pacing,
unverified balances and outflow reconciliation. It does not establish that
every rejected proposal would have remained valid.

Two local checks isolate avoidable work.

- In `test_known_terminal_backlog_keeps_buy_out_of_writer_until_proof`,
  a known terminal backlog caused two PostgreSQL authority reads at the
  affected boundary, one before and one after verification. Deferring the
  first turn reduced this to one for both intent admission and final send.
  A funded SELL proceeded during the wait. Revoking readiness during the
  wait prevented the BUY from reaching transport.
- In the `paced` cases of `test_wallet_rebuild_bypasses_only_proven_filled_levels`,
  wallet confirmation arrived 100 ms into the peer's 200 ms interval.
  The first eligible turn now proposes the proven filled levels on both
  sides in their respective tests. Repeated same-price withdrawals retain
  their backoff.

These tests measure local work and scheduling. Compare proposal counts,
time to first proposal and time from first proposal to durable OPEN on a
new revision before estimating the effect on Demo coverage.

## Mixed Spot withdrawals and wallet retries on 00592-r6z

In the 30 minutes ending at 17:03:58 UTC on 2026-12-26, the overview
reported 1,662.9 s of two-sided eligible quotes, 1,667.6 s eligible and
132.4 s unverified. Conservative coverage was 92.38% against a 99% goal.
The warning log contained 742 wallet recheck events, 12 withdrawals at
the dispute deadline and five at signed read expiry. Several events can
share a read. The 742 events do not establish the number of REST calls.

At 16:36:06.947 UTC the controller withdrew six entries together. Two
BUYs were in fill handoff. The trace for one BUY reached checkpoint
commit at 218 ms, first proposal at 493 ms, send at 868 ms and durable
OPEN at 1,063 ms from the full-fill marker. Proposal checks recorded
`wallet_requote_wait`, `account_balance_unavailable` and
`spot_outflow_reconciling`. Those observations cannot assign the entire
275 ms from checkpoint to proposal to any one cause.

The regression cases use synthetic amounts and controlled clocks. The
baseline is `89b368dc4`. Both sides use the same criteria.

| Replay | Baseline | Required and observed locally |
| --- | --- | --- |
| Two completed levels and one open peer on a side, wallet and publication ready at 100 ms | Only an ordinary level proposed, or no proposal during an existing pacing interval | Both completed levels in the first eligible batch. A fresh dispute still blocks the native send check |
| Two debits followed by a repeated allocation at offsets 0, 88 and 197 ms, with identical signed amounts | Third read ends at 330 ms | Second read ends at 220 ms, within the original 300 ms deadline |

The second case follows the timing of the burst at 16:37:04.952 UTC.
The log lacks exact private and signed amounts, so it cannot establish
whether that particular retry qualified. For the next matched window,
compare `wallet_retry_matches_total` deltas, deadline withdrawals and
`wallet_handoff_levels` with linked replacement proposals and durable
OPENs. Measure the full window again before attributing a coverage change.

## Spot wallet rechecks on 00610-9lc

In the 30 minutes ending at 03:39:19 UTC on 2026-12-28, Demo logged
651 signed wallet conflicts. Of these, 415 changed available cash and
65 changed available equity without changing available cash. The other
171 changed only equity and frozen balance. Three already had a disputed
wallet and one had an expired read. The remaining 167 had a negative
or changing residual from `eq - availEq - frozenBal`.

The [OKX balance fields](https://www.okx.com/docs-v5/en/#trading-account-rest-api-get-balance)
distinguish frozen balance from open-order margin. For a fresh Spot-only
USDT observation, the additional check requires unchanged cash and both
spending limits, unchanged `ordFrozen`, and an equity delta fully explained
by `upl`. It also requires a stable book of acknowledged maker orders and
full coverage of the committed BUY reservations including fees. It retains
the signed read's original expiry and discards the prior frozen quote.

Run `python -m test.hummingbot.connector.okx_lifecycle_replay --spot-marks "$export"`
with the Cloud Logging JSON export. Each row supplies the currency and
account clocks, frame time, read age (109–675 ms here) and conflict class.
Amounts and order states are synthetic. The table counts recheck decisions.

| Scenario | Baseline `ecf47576f` | Local change |
| --- | ---: | ---: |
| Stable acknowledged book and corroborated valuation | 167 | 0 |
| Open-order margin changed | 167 | 167 |
| BUY pending cancellation | 167 | 167 |

The logs cannot establish how many of these rows had sufficient evidence
or how many HTTP requests they triggered. After deployment compare deltas
within a single owner for `wallet_order_backed_marks_total` (included in
`wallet_cash_preserving_marks_total`), `wallet_fault_reads_total` and
`wallet_fault_ms_total`. Group outstanding rechecks by
`wallet_mark_recheck_reason` and compare two-sided coverage over matched
windows before claiming a live improvement.

## Spot submission and wallet replay on 00612-c9h

From 08:04:11 to 08:24:10 UTC on 2026-12-28, Demo recorded 477 submissions.
Of 465 that reached dispatch, 65 waited for the wallet. Median submission
time was 339 ms with a wallet wait and 222 ms without one. Of 12 local
blocks, seven followed a send marker. Five coincided with an availability
change. Timing alone cannot establish the final reason for those blocks.
Compare `blocked_gate`, `blocked_reason` and `wallet_pending` on a new revision.

The table compares local medians over nine runs per case against
`d9207bc03`. The first four cases start at a proved unsent rejection and
end at a fresh controller proposal. The local replay uses the default
50 ms report coalescing interval and a simulated signed balance event.
The last case starts at an inconsistent own-depth observation, with
fresh public books after 40 ms and every 100 ms thereafter.

| Local interval | Baseline | With change |
| --- | ---: | ---: |
| BUY, wallet confirmed at 10 ms | 52.6 ms | 11.8 ms |
| SELL, wallet confirmed at 10 ms | 52.6 ms | 11.5 ms |
| BUY, wallet confirmed at 100 ms | 104.2 ms | 102.8 ms |
| SELL, wallet confirmed at 100 ms | 102.2 ms | 104.0 ms |
| Two new book samples qualify | 252.4 ms | 140.5 ms |

Run `python -m test.hummingbot.connector.okx_lifecycle_replay --spot-marks "$export"`
to reproduce the recheck decisions. The 99 small PnL conflicts supply
only the timing, changed fields and residual band. Each independent replay
uses synthetic amounts. With a positive residual of 0.000000000001 USDT,
cash limiting spending and every reservation verified, rechecks fell from
99 to zero. Five controls still required all 495 rechecks across a debit,
equity limiting spending, changed margin, pending cancellation and changed
availability. Driving each requested poll separately against a mock balance
endpoint gave the same counts. Live polls can coalesce.

These measurements exclude venue ACKs. They cannot predict live savings
from the 99 historical conflicts. Compare per-owner changes in
`wallet_cash_capped_marks_total`, `wallet_fault_reads_total` and
`wallet_fault_ms_total` alongside fill-to-OPEN and two-sided coverage.

## Spot USDT valuation rechecks on 00613-dr8

From 10:41:38 to 11:11:38 UTC on 2026-12-28, Demo logged 800 wallet
rechecks for one owner. Available cash changed in 510 events. In 205
others, only equity and frozen balance changed, UPL moved and the two
values of `eq - upl` differed by less than 0.00000001 USDT. The old
comparison classified 105 as `lower_basis` and 100 as `signed_basis`.
It could not distinguish a shrinking surplus from a shortfall. The logs
lack the two distances from cash and proof of the remaining order checks.

Run `python -m test.hummingbot.connector.okx_lifecycle_replay --spot-marks "$export"`
with a Cloud Logging JSON export. The replay uses each recorded time
sequence independently for each scenario, with synthetic balances and
orders. Each cell counts recheck decisions across 205 sequences.

| Signed and private evidence | Baseline `13f051ccf` | Local change |
| --- | ---: | ---: |
| Surplus rises from 2 to 3 trillionths of a USDT | 205 | 0 |
| Surplus falls from 2 to 1 trillionth of a USDT | 205 | 0 |
| Signed basis exactly at cash, WS slightly above | 0 | 0 |
| Either basis below cash, per scenario | 205 | 205 |
| Private residual reaches the limit despite a small move | 205 | 205 |
| Equity limits spending, changed margin, pending cancellation or changed availability, per scenario | 205 | 205 |

Driving each triggered poll against a mock balance endpoint gave the
same counts for rising and falling surplus and a private shortfall.
Twenty of the original 205 events occurred during a signed read.
Live polls can coalesce. These results do not estimate HTTP requests
saved on Demo. After rollout compare per-owner deltas in
`wallet_signed_surplus_marks_total`, `wallet_fault_reads_total` and
`wallet_fault_ms_total` over matched windows, together with actual
fill-to-OPEN times and two-sided coverage. Count changes to spending
limits separately.
