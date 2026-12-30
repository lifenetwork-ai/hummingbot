# Trading state and reporting measurements

2026-12-30 · Local implementation on top of `d93071bde` · [Plan and release gates](../../docs/plans/MM_TRADING_STATE_REPORTING_TDD_PLAN.md)

## Decision

The split writer eliminates the measured heartbeat invalidation of the send
proof. It trades extra SQL round trips for less work on the observer and
less WAL on large active frames. The original deployment used `legacy`.
The operator subsequently selected `outbox` on Demo and as the managed
runtime default. Set `legacy` explicitly on older installations until
migration 033 and compatible readers are in place. Fees, executor
history and funding retain their existing committed sources.

## Method

- Python 3.13.15 on macOS. PostgreSQL 14 Alpine in a disposable Docker
  database. The Docker VM had eight CPUs and roughly 8 GiB available.
  The engine pool limit stayed at five. Other local CI workloads shared
  the host. Timings are samples under contention and are unsuitable for
  extrapolation to Cloud Run.
- [Trace](../../test/integration/postgres/reporting_benchmark.py) with a
  deterministic 24-turn input, three rotations of mode order per workload,
  one public read per turn, a warm pool and simulated 0.5 s eligibility
  spacing. No exchange traffic. The normal trace uses a roughly 729 kB
  frame including both markets, 3,600 coverage buckets and 4,000 recovery
  records. Each turn detaches the observer frame, prepares control, runs
  the writers sequentially and reads the public view. This measures work
  per turn separately from actual worker scheduling.
- Idle omits the large frame and daily sample. Blocked locks the candidate
  display table for one offer. Catch-up coalesces six display offers and
  resumes at mid-trace. The reference writer does not use that table or
  mailbox. A separate test pauses the daily worker for a real minute.
- Loop delay includes the observer copy and time until a scheduled callback
  runs. Capture measures preparation after that first copy. SQL counts
  include worker calls, public reads and savepoints, excluding observer
  probes, driver pings and commits. Authority changes use successive
  `xmin` values. WAL uses insert-LSN deltas in the disposable server.
  CPU is process time. No time here measures exchange ACK or fill latency.

## Normal workload

Median of the three per-run values. Timing columns use milliseconds.

| Measure | Legacy | Split | Outbox |
| --- | ---: | ---: | ---: |
| Loop delay p95 | 27.966 | 14.929 | 14.531 |
| Publication capture p95 | 10.168 | 0.156 | 0.267 |
| Observer or writer copy p95 | 11.638 | 13.661 | 13.083 |
| Checkpoint encode p95 | 15.438 | 12.96 | 19.264 |
| Checkout including ping p95 | 8.728 | 5.103 | 11.483 |
| SQL statement p95 | 29.458 | 14.574 | 22.528 |
| Commit p95 | 10.324 | 10.992 | 12.463 |
| Control publication p95 | 66.835 | 54.866 | 71.082 |
| Public read p95 | 29.13 | 28.404 | 34.933 |
| Heartbeat age at read p99 | 55.292 | 229.031 | 187.428 |
| Control row status bytes | 856 | 176 | 180 |
| Authority updates | 24 | 0 | 0 |
| SQL calls | 76 | 111 | 135 |
| WAL bytes | 677,480 | 342,104 | 343,648 |
| Process CPU ms | 794.98 | 557.51 | 475.07 |

The heartbeat age includes the time spent publishing a split observation.
Legacy uses the later database write time. Both readers apply the existing
five-second ceiling. Each split run had zero display or heartbeat changes
to the authority row after warmup.

## Every paired run

Each row includes 24 public reads. Loop timing gives p50, p95, p99 and
maximum in milliseconds. For 24 observations the nearest-rank p99 equals
the maximum. The lock column includes the whole failed display attempt.

| Trace | Run | Mode | Loop p50 / p95 / p99 / max | Control p95 | SQL | Authority writes | WAL bytes | CPU ms | Skipped | Lock ms |
| --- | ---: | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| idle | 1 | legacy | 0.12 / 0.15 / 0.20 / 0.20 | 26.12 | 72 | 24 | 7,776 | 151.5 | 0 | — |
| idle | 1 | split | 0.13 / 0.27 / 0.97 / 0.97 | 29.03 | 108 | 0 | 9,312 | 174.8 | 0 | — |
| idle | 1 | outbox | 0.14 / 0.30 / 0.53 / 0.53 | 53.77 | 124 | 0 | 9,328 | 179.8 | 0 | — |
| idle | 2 | legacy | 0.10 / 0.16 / 0.19 / 0.19 | 21.83 | 72 | 24 | 7,792 | 115.6 | 0 | — |
| idle | 2 | split | 0.12 / 0.18 / 5.85 / 5.85 | 20.71 | 108 | 0 | 9,304 | 155.4 | 0 | — |
| idle | 2 | outbox | 0.13 / 0.16 / 0.17 / 0.17 | 21.32 | 124 | 0 | 9,304 | 145.1 | 0 | — |
| idle | 3 | legacy | 0.13 / 0.30 / 2.17 / 2.17 | 28.30 | 72 | 24 | 7,800 | 131.8 | 0 | — |
| idle | 3 | split | 0.14 / 0.20 / 0.33 / 0.33 | 24.78 | 108 | 0 | 9,304 | 161.7 | 0 | — |
| idle | 3 | outbox | 0.13 / 0.20 / 0.21 / 0.21 | 26.11 | 124 | 0 | 9,296 | 157.1 | 0 | — |
| normal | 1 | legacy | 8.01 / 27.97 / 300.26 / 300.26 | 56.28 | 76 | 24 | 677,544 | 773.2 | 0 | — |
| normal | 1 | split | 4.45 / 15.74 / 150.13 / 150.13 | 56.72 | 111 | 0 | 342,104 | 557.5 | 0 | — |
| normal | 1 | outbox | 5.13 / 11.08 / 19.59 / 19.59 | 44.22 | 135 | 0 | 343,648 | 411.1 | 0 | — |
| normal | 2 | legacy | 12.83 / 21.60 / 224.70 / 224.70 | 125.74 | 76 | 24 | 677,480 | 795.0 | 0 | — |
| normal | 2 | split | 3.61 / 14.93 / 15.51 / 15.51 | 54.87 | 111 | 0 | 342,568 | 593.5 | 0 | — |
| normal | 2 | outbox | 7.23 / 14.53 / 22.82 / 22.82 | 148.40 | 135 | 0 | 343,632 | 475.1 | 0 | — |
| normal | 3 | legacy | 10.63 / 29.42 / 234.62 / 234.62 | 66.84 | 76 | 24 | 677,096 | 851.4 | 0 | — |
| normal | 3 | split | 3.84 / 11.89 / 12.10 / 12.10 | 44.65 | 111 | 0 | 341,936 | 399.3 | 0 | — |
| normal | 3 | outbox | 8.07 / 16.55 / 297.99 / 297.99 | 71.08 | 135 | 0 | 344,264 | 673.9 | 0 | — |
| blocked | 1 | legacy | 18.02 / 35.64 / 283.86 / 283.86 | 88.64 | 76 | 24 | 677,632 | 1038.2 | 0 | — |
| blocked | 1 | split | 9.07 / 16.36 / 219.15 / 219.15 | 45.68 | 109 | 0 | 314,176 | 712.9 | 0 | 81.56 |
| blocked | 1 | outbox | 6.85 / 14.29 / 14.76 / 14.76 | 58.12 | 133 | 0 | 315,688 | 544.8 | 0 | 76.93 |
| blocked | 2 | legacy | 14.05 / 29.82 / 222.10 / 222.10 | 95.80 | 76 | 24 | 677,480 | 997.4 | 0 | — |
| blocked | 2 | split | 5.60 / 24.43 / 703.35 / 703.35 | 69.58 | 112 | 0 | 342,656 | 828.8 | 0 | 75.83 |
| blocked | 2 | outbox | 9.16 / 15.45 / 22.86 / 22.86 | 93.04 | 133 | 0 | 315,856 | 559.3 | 0 | 82.36 |
| blocked | 3 | legacy | 13.29 / 41.07 / 295.08 / 295.08 | 99.55 | 76 | 24 | 677,176 | 1014.7 | 0 | — |
| blocked | 3 | split | 6.34 / 15.08 / 328.99 / 328.99 | 63.24 | 109 | 0 | 314,016 | 768.3 | 0 | 89.63 |
| blocked | 3 | outbox | 9.61 / 16.21 / 21.17 / 21.17 | 87.32 | 133 | 0 | 316,360 | 584.5 | 0 | 101.72 |
| catch_up | 1 | legacy | 10.61 / 23.49 / 413.00 / 413.00 | 101.27 | 76 | 24 | 677,552 | 1046.7 | 0 | — |
| catch_up | 1 | split | 7.06 / 15.64 / 21.29 / 21.29 | 82.69 | 93 | 0 | 174,144 | 442.8 | 6 | — |
| catch_up | 1 | outbox | 5.08 / 12.63 / 17.13 / 17.13 | 35.54 | 105 | 0 | 176,192 | 332.3 | 6 | — |
| catch_up | 2 | legacy | 10.48 / 26.74 / 218.40 / 218.40 | 86.94 | 76 | 24 | 677,440 | 819.7 | 0 | — |
| catch_up | 2 | split | 6.11 / 22.03 / 340.26 / 340.26 | 45.81 | 93 | 0 | 174,608 | 662.6 | 6 | — |
| catch_up | 2 | outbox | 5.26 / 16.08 / 36.08 / 36.08 | 45.34 | 105 | 0 | 176,168 | 361.9 | 6 | — |
| catch_up | 3 | legacy | 9.15 / 16.83 / 392.52 / 392.52 | 81.02 | 76 | 24 | 677,088 | 915.9 | 0 | — |
| catch_up | 3 | split | 5.00 / 40.22 / 242.10 / 242.10 | 64.42 | 93 | 0 | 174,464 | 572.1 | 6 | — |
| catch_up | 3 | outbox | 5.46 / 11.45 / 13.11 / 13.11 | 52.87 | 105 | 0 | 176,304 | 374.3 | 6 | — |

## Durability and contention

- [Send barrier](../../test/integration/postgres/test_send_gate_progress.py)
  reproduced a second full authorization read on the original heartbeat
  path. Split heartbeat and display each retained one proof and one
  physical send. Stop, owner replacement, session replacement, a restored
  peer reservation and pending mutation each produced zero sends.
- [Reporting fault tests](../../test/integration/postgres/test_split_reporting.py)
  cover a blocked encoder, held relation lock and saturated consumer,
  including a real ACK, fill and Stop. The first opening sample survived
  the later balance and owner handoff. Stop publication to persisted
  receipt readback was 41.78 / 27.47 / 67.29 ms for legacy, split and outbox respectively.
  These are single observations after lifecycle cleanup.
- [Outbox tests](../../test/integration/postgres/test_reporting_outbox.py)
  cover interrupted transactions, lost commit replies, concurrent claims,
  reversed source times, midnight, capacity, quarantine and replay.
  A 60.19 s consumer pause ended with both accepted
  samples delivered in 59.53 ms and the expected
  balance. The due-key EXPLAIN probe used the partial
  `idx_reporting_outbox_due` index on the small test set.
- The worker capacity experiment and immutable-image scenarios are
  separate from this SQL trace. Re-run the image tests after changing
  worker scheduling.

## Integration evidence

- Stable suites passed 6,181 core, 327 strategy, 3,420 strategy V2 and
  9,138 connector tests. Combined the four coverage files and verified
  the OpenAPI contract. Replayed 2,048 order and wallet sequences from
  seed zero. The focused PostgreSQL suite passed 260 tests.
- PostgreSQL integration passed all 3,039 tests. Shards 1 through 4
  passed 760, 760, 760 and 759 tests in 19:48, 18:09, 17:30 and 16:43.
  The initial attempt exceeded the 30-minute shard deadline during
  overlapping test and load runs. Re-runs used the original deadlines and
  lower host concurrency. Both bootstrap inventory cases and the first-tick
  Recovery boundary case passed in their full shards.
- The CI report merger verified all 44 offline E2E scenarios across
  three shards (15, 15 and 14) on the same local linux/amd64 image,
  `sha256:bc18595769ca70bf31d88a9d1042f41e18e9ee4977e99bffb6bd29303a6a7af1`.
  These exercised the then-default legacy writer. No previous release image
  was supplied for a cross-version upgrade qualification.
- The intermediate outbox image failed a 300 s warm-up while two E2E and
  two integration suites were active. Read p95 was 638.49 ms and p99
  was 1,155.82 ms. Auxiliary read p95 was 516.90 ms. These exceeded the
  declared latency limits despite zero unexpected HTTP errors.
- After rescheduling optional writes and bounding busy-pool retries,
  a 90 s outbox probe on local image `d86d27d3cf3f` completed 20 reads/s
  at about 100 market updates/s with 100,000 historical orders and fills
  per table. Read p50/p95/p99 was 28.96 / 306.40 / 701.38 ms. Auxiliary
  read p95 was 169.35 ms. Zero unexpected HTTP errors. Four temporary
  daily capture incidents cleared. All four delivered batches reported
  zero pending and zero failed. One display checkout exhausted retries.
  The windows differ in duration and host load, so these measurements
  cannot isolate the effect of the scheduling change.

### Isolated Docker run with the outbox enabled

The final E2E image was tested with a 2 CPU, 2 GiB application container,
2 CPU, 512 MiB PostgreSQL and separate 1 CPU, 512 MiB simulator and load
client containers. The fixture contained 100,000 orders and 100,000 fills.
The other local integration and E2E jobs had finished. All four healthy
windows met the existing budgets with zero unexpected HTTP errors.

| Window | Duration | Reads/s | Updates/s | Fills/s | API read p50 / p95 / p99 (ms) |
| --- | ---: | ---: | ---: | ---: | --- |
| Warm-up | 300 s | 20 | 100 | 1 | 10.00 / 99.85 / 150.43 |
| Mixed | 900 s | 20 | 100 | 1 | 12.29 / 99.59 / 147.29 |
| Bursts | 90 s | 20 | 144.43 | 1 | 11.90 / 101.15 / 141.85 |
| Soak | 3,600 s | 20 | 100 | 0.999 | 13.29 / 104.97 / 171.20 |

A database check near the end of the soak saw 88 completed samples, no
pending or failed events and a maximum 5.01 s from acceptance to delivery.
This excludes capture deferrals. Through the last sampled minute, all
15 daily capture incidents recovered, the longest in 3.89 s. The last
display log counted 4,623 publications and 34 deferrals. Deferring a frame
can make it temporarily unavailable. The service still enforces its
five-second freshness check. These results describe local API reads.
They do not establish any improvement in Demo order latency.

The first isolated run passed the four healthy windows but timed out
on the database restart check. The API reported a fresh running owner.
The load verifier was looking for `availability` in raw control status
after it had moved to the pulse. The test now uses the same projection
and ownership fences as the API. Raw state equality is still required for
fixture seeding. The targeted rerun passed feed loss, owner restart,
queued expiry, database delay and database failure. The table above uses
the subsequent full run, which passed all four healthy windows and
all five fault scenarios in sequence.

## Reproduce

```sh
HBOT_PERFORMANCE_REPORT="$PWD/build/reporting-trace.json" \
  python scripts/test_postgres.py test/integration/postgres/reporting_benchmark.py -v
make build-cloudrun
python scripts/test_mm_load.py --image hummingbot-cloudrun:local \
  --profile all --reporting-mode outbox
```

## Demo verification in legacy mode

On 2026-12-30 [implementation commit `394c3fed8`](https://github.com/lifenetwork-ai/hummingbot/commit/394c3fed841b2a803380c8191f4ad002a5e0361d)
passed [CI](https://github.com/lifenetwork-ai/hummingbot/actions/runs/52715057355)
and Cloud Build. Revision `hummingbot-demo-00633-bb6` received 100% of
traffic. Both revisions used the then-default legacy writer. Deployment kept
the Cloud Run settings unchanged.

The startup log had one liquidity observation timeout at 08:51:07 UTC,
before build completion. It did not repeat during the following window.
Seven checks from initial deployment through the end of observation
returned HTTP 200 on each of `/startup`, `/live` and `/ready`. No migration
failure or HALT message was observed. Readiness alone cannot prove
two-sided quoting.

| Cloud Run observation | 00632-hwz | 00633-bb6 |
| --- | ---: | ---: |
| UTC window | 08:20:30–08:50:30 | 08:51:23–09:21:23 |
| Distinct logged sessions / owner generations | 1 / 1 | 1 / 1 |
| Error or higher | 0 | 0 |
| Engine loop stall warnings | 0 | 0 |
| Slow stage warnings | 9 | 7 |
| Slow BUY / SELL replacement warnings | 2 / 0 | 4 / 3 |
| Invalid or conflicting wallet row warnings | 518 | 867 |
| Unverified eligibility messages | 30 | 30 |

A single warning can contain several replacements. The new window recorded
four slow BUY samples and six slow SELL samples. Their longest observed
fill-to-open times were 2.40 s and 1.34 s respectively. Slow stage records
included `service.observe` at 1.43 s and `service.checkpoint_write` at
110 ms. Warning counts lack denominators for total fills and wallet updates.
The two windows do not establish a change in trading performance.

## Demo verification in outbox mode

On 2026-12-30, the same deployed image switched to an explicit
`MM_REPORTING_MODE=outbox` on `hummingbot-demo-00634-mlw`. The revision
received all Demo traffic. The code change making this the fallback for
an absent variable was tested locally. The running service used its explicit
setting throughout the observation.

- Cloud Logging from 09:30:15 to 10:00:15 UTC contained one session and
  one owner generation. No HALT or engine loop stall was logged. There
  were seven slow stage warnings and five slow Spot BUY replacement warnings.
  Three HTTP 503 responses occurred by 09:30:33 UTC, two on submission
  diagnostics and one on status. Subsequent health checks returned HTTP 200
  on all three probes.
- All 21 successful daily balance reads around this window returned
  `fresh` with 20 distinct latest update timestamps. The oldest latest
  observation at read time was 91.15 seconds old. Local polling had a gap
  from 09:48 to 09:56 UTC. Cloud Logging recorded 26 `daily_balances`
  warnings with no error type and three deferred display writes. These
  reads cannot establish delivery of every individual sample.
- The dashboard window ending at 10:00:29 UTC was measurement-ready.
  Spot quotes worked on both sides for 1,778.95 of 1,800 seconds (98.83%).
  There were 1,654.94 eligible seconds, 1,653.62 of them two-sided
  (99.92%). No seconds were classified as restricted. Eligibility was
  unverified for 145.06 seconds, giving 91.87% conservative eligible coverage.
  The profile changed from `sideways` to `follow_token`.
- Submission diagnostics ran from 09:40:48 to 09:49:00 UTC before local
  collection was interrupted. The 78 captured batches had no missing
  sequences. Proposal to first write p95 was 277 ms for 56 BUY samples
  and 197 ms for 53 SELL samples. The engine reported 16 BUY
  fill-to-open intervals with a p95 of 2.31 seconds. These replacements
  lack independent venue records in this capture. This partial sample
  cannot establish a latency improvement over the legacy window.

## Remaining rollout gates

Demo moved directly from `legacy` to `outbox` on revision `00634-mlw`.
Separate shadow and split comparisons, matched latency and coverage
windows and mixed-revision handoff remain open. No Live rollout is included.
