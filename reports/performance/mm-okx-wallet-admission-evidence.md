# OKX Spot wallet admission verification

2026-12-28 · Local and Demo verification of the [wallet admission plan](../../docs/plans/MM_OKX_WALLET_ADMISSION_TDD_PLAN.md)

The baseline is `1bf16332b`. The comparison build is `c0f1f5da3`.
Test groups overlap. Counts below describe individual runs and must not be
added together. Replay amounts and clocks are synthetic. The Demo window in
the plan predates this change and had no fills. It cannot qualify this build.

## What the tests establish

| Phase | Commit | Failing observation before the change | Result after the change |
| --- | --- | --- | --- |
| Attribution | `7c9348331` | Three failures. The trigger and depth sample were absent. Reserializing a split batch counted a duplicate. | 1,131 focused tests passed. Mixed reasons survive per level. A depth restriction with a working bid and a later missing bid are distinct. |
| Obligations | `670eea08f` | The signed mark embedded the working book. A caller could not distinguish proved absence from missing evidence. | 3,081 focused tests and six signed-mark PostgreSQL tests passed. Thirty-two book and valuation combinations plus eight zero-margin SELL variants count mock GETs. Fifteen invalidation cases require unknown evidence. |
| Decisions | `a3f02b803` | Eleven tests failed before the action policy and dual currency capture existed. Failure reading USDT suppressed the BTC observation. | 4,191 focused tests passed. Evidence for one side survives missing evidence for the other. A retention result or a sizing result cannot authorize a new order. |
| Reads and send boundary | `14c2aea8c` | A periodic sweep duplicated the in-flight read. In both native directions the writer could reach the marker with a dispute that began during the authority SELECT. | 32 wallet polling tests, 136 admission checks and both injected PostgreSQL cases passed. The writer becomes available to the confirmation task. A second authority read precedes the only marker and dispatch. |
| Side-by-side checks | `c0f1f5da3` | The comparison state was absent. | 4,253 focused tests passed. Twelve deliberately unsafe comparison results and one injected comparison exception left the hold, signed evidence and rejection intact. The comparison initiated zero API calls. |

### How to interpret the evidence

- [Attribution tests](../../test/hummingbot/core/test_quote_timing_report.py) check overlaps, unknown intervals, distinct bursts, reordering, session switches and owner restarts. A submit span and a first-write span have different endpoints. Use the per-process completion sequence to detect loss. Match the scoped order reference before attributing a withdrawal. A request to cancel does not establish that the venue confirmed it.
- [Wallet intervals](../../test/hummingbot/strategy_v2/controllers/test_spot_wallet_evidence.py) cover a 305 ms dispute with two reads. The deterministic split was 30 ms queued, 180 ms in REST and 95 ms between reads. For a read already in progress it was 0, 180 and 125 ms. Report SQL and scheduling separately when spans exist. Leave a residual unknown. Overlapping level time in `mm_working_depth` cannot be added to elapsed coverage time.
- [The obligation matrix](../../test/hummingbot/connector/test_okx_wallet_obligations.py) uses the original signed cash anchor. With a verified positive BUY reservation, equal, rising and falling residuals inside the existing bounds avoid an extra read. Missing holds, shortfalls, the excluded upper bound, changed margin or availability still require a signed read. Even proved zero BUY exposure does not explain a changed frozen amount.
- [Retention](../../test/hummingbot/strategy_v2/controllers/test_spot_wallet_retention.py) exercises pending fills, fee and price guards, skew, disputed currencies, expiry and Stop. [Balance verification](../../test/hummingbot/core/test_balance_verifier.py) checks a single sample per turn, a fresh native check and shared wallet resolution. Independent SELL sizing is a pure calculation only. The active send policy still requires both currencies.
- [Native gate tests](../../test/integration/postgres/test_send_gate_progress.py) distinguish a pre-marker wait from a post-marker rejection. After the marker, only proof that the request was unsent permits local retirement. Unknown transport outcomes remain reserved for reconciliation.

## Signed reads per coordinated sweep

Ten consumers wait on the same disputed currency during one periodic sweep.
The measurement counts calls to the signed balance endpoint in the replay.
A status poll still runs. These counts cannot be extrapolated to live traffic.

| Input | Baseline | Candidate |
| --- | ---: | ---: |
| In-flight response covers the original dispute | 2 | 1 |
| Fill during the first read | 3 | 2 |

A changed binding, expired budget, failed read or newer conflicting frame
cannot use the original response as sufficient proof. A new request keeps
the existing hold deadline. The rollback boundaries and guard conditions
are in the plan. Leave the reference decision in control pending acceptance.

## Local release checks

The stable partitions ran under Python 3.13 on macOS, with the CI selectors
and pytest options. All four XML files reported zero skips. Core passed
6,155 tests, strategy 327, Strategy V2 2,883 and connectors 9,116. Combined
coverage was 76.27%. Diff coverage against the baseline passed the 80% gate
at 92% (24 uncovered lines out of 320). The offline service template check
passed. The Cloud Run regression target passed 2,048 generated sequences and
four groups of 238, 11, 4,604 and 4,388 tests. The local shell used the test
timeouts without the outer GNU timeout wrapper used by Actions. After the
test-only ladder change, core passed 6,156 tests with zero skips. Replacing
the earlier core count gives 18,482 stable cases across the four groups.

The initial local image was discarded before comparison. A restrictive file
mode on the new module prevented the non-root service user from importing it.
Both images were rebuilt from Git archives with standard checkout permissions.
The service import and readability check passed in both images. The local
image IDs start with `8d8f56263cc4` (baseline) and `b66f4aedc18d` (candidate).

### Paired diagnostic probes

Order was A/B, B/A, A/B. Each run used an independent offline venue, a
PostgreSQL history of 100,000 rows, two application CPUs, 2 GiB, tracing
and a 60-second measurement window. A is the baseline and B is the candidate.
Each completed 1,200 admin reads and 60 valid fills with no budget violations
or trace drops. All ran on an arm64 host emulating amd64 while other suites
shared the machine. Use these as diagnostics only.

| Pair | Build | Balance GETs | Positions GETs | Admin read p50 / p95 / p99 (ms) | SQL statements | Pool queue p95 (ms) | Loop lag p99 (ms) | Peak RSS (MiB) | CPU (s) |
| --- | --- | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 1 | A | 1 | 12 | 21.5 / 192.5 / 530.5 | 4,991 | 0.138 | 69.9 | 584.1 | 92.8 |
| 1 | B | 3 | 13 | 19.2 / 185.9 / 528.1 | 4,963 | 0.137 | 30.0 | 582.9 | 69.2 |
| 2 | B | 4 | 12 | 21.5 / 187.9 / 483.9 | 4,860 | 0.287 | 51.7 | 584.9 | 89.7 |
| 2 | A | 3 | 12 | 17.5 / 163.2 / 375.8 | 4,942 | 0.121 | 35.0 | 583.8 | 71.6 |
| 3 | A | 4 | 12 | 19.5 / 179.3 / 336.9 | 4,955 | 0.308 | 41.8 | 584.2 | 70.5 |
| 3 | B | 1 | 12 | 15.9 / 190.2 / 658.9 | 4,733 | 0.168 | 53.8 | 586.6 | 87.6 |

Balance and position counts use the venue request path and the probe's UTC
start and end. Their sums agree with the load client's account counter.
SQL, queue, loop and CPU are runtime snapshots with cumulative counters,
including setup. CPU is cgroup usage in seconds. The three candidate logs
contained 13 working-depth summaries. The baseline had no such event.

**Result.** Both builds made eight signed balance reads across the three
windows. Positions accounted for the additional read on B (37 versus 36).
Candidate admin p95 was higher in two pairs. These samples cannot establish
a general speedup or lower wallet cost. They lack the scoped engine spans
needed to classify BUY/SELL submission latency, blocked sends and time from
fill to durable OPEN. Those acceptance gates remain open.

## PostgreSQL and offline Cloud Run checks

All 2,940 collected PostgreSQL node IDs appeared once across four successful
shard runs. Shard 1 took 20m27s on repeat, shard 2 took 29m02s, shard 3 took
21m15s and shard 4 took 20m29s. The initial shard 1 reached 686 passes before
the 30-minute watchdog. All 49 remaining tests passed separately before the
complete shard rerun. No timeout was changed.

An earlier targeted run passed 708 of 709. PostgreSQL terminated an idle
transaction while `clone_pending` was seeding the `risk` case in
`test_delayed_scoped_proof_never_overrides_a_newer_authority_or_failed_database`.
The error preceded the delayed proof. All four variants passed on a separate
run, and the original case also passed in the full shard. The failed run
remains evidence of sensitivity to the local test environment. The complete
focused suite then passed all 709 cases in 15m49s on the candidate.

All 44 standard offline Cloud Run scenarios passed (15, 15, 14). This
includes both perpetual reductions, automatic and scoped recovery, delayed
terminal evidence, outflow, rolling refresh and profile switching. A separate
upgrade scenario exercised handoff to the candidate and rollback to the
baseline. The ledger and the additive fixture survived rollback. The local
manifest digests started with `286a80c92271` and `9a4809c5b504` respectively.

### Sustained load and faults

The first 300-second warmup exceeded the 1,000 ms admin read p99 limit
at 1,037 ms. The maximum sampled event-loop lag reached 1,627 ms. A separate
fault run passed feed loss, owner restart, queued expiry, database delay and
database failure. The full repeat used the same image and `--keep-going`,
which collects the remaining windows while preserving a failed exit on any
budget violation.

| Repeat window | Valid fills | Admin read p95 / p99 (ms) | Budget result |
| --- | ---: | ---: | --- |
| Warmup, 300 s | 300 | 158 / 490 | Pass |
| Mixed, 900 s | 900 | 197 / 661 | Pass |
| Burst, 90 s | 90 | 733 / 1,548 | Over both limits. Auxiliary p99 was 1,439 ms |
| Soak, 3,600 s | 3,594 | 139 / 445 | Pass |

During the burst, the backlog drained in 4.74 s. The slowest admin page
sizes were 500 orders (p95 1,277 ms) and 500 fills (p95 1,205 ms). The
API worker queue and event-loop lag reached p99 values of 446 and 365 ms
respectively in the runtime snapshot. These observations do not identify
a cause. The parallel suite load makes attribution to this change uncertain.
The soak completed 72,000 admin reads with zero unexpected errors. Memory
growth was 22.9 MiB over 58 samples, within the 64 MiB budget. All five
faults passed. The command still exited with status 1 for the failed burst.

After the concurrent suites finished, isolated 90-second burst replays each
completed 1,800 admin reads and 90 valid fills without violations.

| Image | Admin p95 / p99 (ms) | Auxiliary p99 (ms) | Backlog drained (s) |
| --- | ---: | ---: | ---: |
| Baseline | 104 / 500 | 761 | 2.30 |
| Candidate | 100 / 124 | 46 | 0.95 |

The two short replays do not cover the effects of accumulated history or
establish a causal speedup. The release run starts from a clean instance
and retains the same service limits and latency thresholds.

#### Isolated full run

The first isolated run passed the warmup, mixed and burst windows. During
the soak 71,997 of 72,000 admin reads succeeded. The zero-error gate failed.
The run stopped before the fault sequence. The following data preserve that
failure separately from the run under concurrent test load.

| Window | Fills | Account reads | Admin p50 / p95 / p99 (ms) | Peak RSS (MiB) | SQL | Pool p95 (ms) | Loop p99 (ms) | CPU (s) |
| --- | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| Warmup | 300 | 62 | 11.9 / 100.6 / 152.3 | 586.4 | 19,979 | 0.021 | 12.1 | 104.1 |
| Mixed | 900 | 188 | 11.9 / 106.2 / 455.8 | 616.1 | 80,789 | 0.018 | 202.2 | 448.3 |
| Burst | 90 | 26 | 10.0 / 99.3 / 128.3 | 636.1 | 87,347 | 0.018 | 41.5 | 482.4 |
| Soak | 3,595 | 783 | 12.8 / 139.2 / 850.8 | 650.3 | 349,548 | 0.021 | 148.3 | 2,242.8 |

SQL and CPU are cumulative snapshots. The burst drained in 4.84 seconds.
Soak memory growth was 28.3 MiB. At 15:04:24 UTC PostgreSQL cancelled the
fill aggregate for a 500-order page. One Orders request returned HTTP 503.
At 15:27:46 UTC it cancelled a daily report query. Two daily requests
exceeded the client timeout. Engine probes timed out during both episodes,
and an API probe timed out during the first. These timestamps show concurrent
delays in the offline stack. They do not identify the cause of either delay
or demonstrate an incident on Demo.

#### Isolated repeat with faults

A clean repeat on the same candidate completed at 17:28 UTC. The invocation
used the same two CPUs, 15-second daily cache TTL and unchanged acceptance
thresholds. The host stayed awake with `caffeinate -i`. The `--keep-going`
option allows all fault scenarios to run even if an earlier budget fails.
The command exited zero with both `passed` and `release_scope_complete` true.
All four windows recorded zero unexpected errors across 97,800 admin reads.

| Window | Fills | Account reads | Admin p50 / p95 / p99 (ms) | Peak RSS (MiB) | SQL | Pool p95 (ms) | Loop p99 (ms) | CPU (s) |
| --- | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| Warmup | 300 | 68 | 11.4 / 111.2 / 767.3 | 587.5 | 19,911 | 0.026 | 81.6 | 128.4 |
| Mixed | 900 | 198 | 12.8 / 109.9 / 556.9 | 619.3 | 80,749 | 0.022 | 82.7 | 492.9 |
| Burst | 90 | 23 | 12.9 / 115.2 / 842.8 | 639.0 | 87,200 | 0.022 | 124.6 | 532.7 |
| Soak | 3,595 | 797 | 13.2 / 118.7 / 637.3 | 646.1 | 349,454 | 0.020 | 95.4 | 2,211.5 |

The burst drained in 3.56 seconds. Auxiliary p99 was 965.1 ms, close to
the 1,000 ms limit. The soak had 58 samples and 21.5 MiB of memory growth.
Feed loss, owner restart, queued expiry, database delay and database failure
all passed. The prior SQL timeouts did not recur. The image was unchanged,
so this repeat does not establish a fix for the intermittent timeouts.

### Interrupted Demo reference

At 15:07:01 UTC the existing Demo revision `00614-thw` had a complete
30-minute coverage window. Both sides were working for 1,740.5 seconds.
Of 1,590.1 eligible seconds, 1,583.1 were two-sided. Unknown eligibility
accounted for 209.9 seconds, with no restricted time. Conditional coverage
was 99.56% and conservative coverage was 87.95%. The history had 11 BUY
and 96 SELL fills. The submission buffer covered only the last 11 minutes.

A new continuous capture on that same revision encountered three
`okx_http_403` backoff events between 15:13:49 and 15:14:35 UTC.
Four submit outcomes were uncertain. The supervisor stopped the session
and checked one BUY and three SELLs. The subsequent Reset stopped during
the second exchange scan at 15:25:21 UTC with
`recovery_credentials_unavailable`. Local zero fills alone cannot resolve
these orders. The interrupted capture is excluded from matched comparisons.
All of these events preceded deployment of the candidate.

### Demo deployment

Cloud Build completed at 15:29:40 UTC for
`e9d0c81cb247c4b6a30ce42b35be6ab76609b768`. The deployment log selected
`sha256:b67811fc4d701e00eb784f0c9eb7bfd36588b5ffe7654b11270da2c813aed198`.
The service template and serving revision matched this digest. Revision
`00615-w4b` received 100% of traffic. At 15:30:35 UTC the process and
active owner both reported that revision in Demo, with the prior session
stopped and its requested and acknowledged versions equal.

This was one deployment from the direct push to `dev` during the isolated
load run. The commits retain separate rollback boundaries. There are no
intermediate Demo measurements to isolate each change. Only host tests
changed between the local application build and the deployed commit.
The comparison path has no transport authority.

During startup the owner handover indicator showed zero quarantined orders.
The complete open-order response still contained the original four pending
identities. Verification used the durable orders and exact scoped Check.

The new Check completed at 15:34:36 UTC. It verified the checkpoint and
proposed exactly four uncertain-order changes, with zero pending orders
at the venue. Reset repeated the exchange scans, completed at 15:38:38 UTC
and retired the four pending records as `OrderFailure`. There were no
additional order repairs or position changes. The API then reported zero
open orders, no pending mutation, no HALT and no quarantined order.
No direct database changes or credential updates were made.

Start succeeded at 15:39:06 UTC. The new continuous Spot session matched
the pinned random profile configuration and the original rolling outflow
policy. At 15:39:13 UTC, order history showed ten working BUYs and five
working SELLs in the sideways profile. Other SELL sizes were below the
venue minimum after inventory skew. A 4,535 ms SQL span during the stopped
Check and 1,101 ms for startup reconciliation fall outside steady trading.
A successful retry does not establish the cause of the earlier HTTP 403s.

## Paced Spot ladder replay

The additional timing scenario originally timed out on both images. Both
replacement OPENs were present. The reporter required the entire ladder
to be proposed as one burst even though three levels per side produced
complete bursts of four and two orders. Starting at three levels, the
reporter discarded valid timing data.

Test-only commit `e9d0c81cb` checks the durable session and generation of
every venue order after the timed transitions. It requires exact membership
and size for each burst, unique lanes, ordered timestamps and one owner,
revision and process. Different burst sizes, missing or additional orders,
a new generation and a different process fail the regression test. The
comparison with the separate admin stream remains mandatory.

All four replays passed after the reporting fix, using the original two
images. A focused rerun passed 1,140 tests and four PostgreSQL submission
stream tests. Repeating the stable core partition with the new regression
test gave 6,156 passes and zero skips. The resulting four-partition total
is 18,482. Each replay tested one through ten levels per side, nine switches,
112 successful sends and two distinct fills with duplicate delivery. All
eight replacements were matched to the venue and durable OPEN. No submission
sequence gaps or drops were reported. The spaced case waits 2.2 seconds
between stimuli, outside the measured gaps.

### Order and handoff timings in milliseconds

Each percentile row has 56 successful submissions. Values in the two timing
columns are p50 / p95 / p99 / maximum. With this sample size p99 equals the
maximum. Handoff is the maximum interval from the prior side's last cancel
to the new side's first working quote, measured by the offline venue.

| Stimuli | Build | Side | Proposal to first write | Full submit | Max throttle wait | Max handoff | Single fill to OPEN |
| --- | --- | --- | --- | --- | ---: | ---: | ---: |
| Immediate | A | BUY | 65 / 162 / 199 / 199 | 122 / 271 / 320 / 320 | 3.2 | 2,346 | 905 |
| Immediate | A | SELL | 76 / 175 / 222 / 222 | 126 / 271 / 303 / 303 | 4.1 | 2,351 | 423 |
| Immediate | B | BUY | 64 / 112 / 161 / 161 | 116 / 161 / 196 / 196 | 0.8 | 865 | 1,041 |
| Immediate | B | SELL | 73 / 122 / 169 / 169 | 124 / 180 / 211 / 211 | 2.1 | 869 | 363 |
| Spaced | A | BUY | 72 / 235 / 397 / 397 | 133 / 295 / 424 / 424 | 1.4 | 1,246 | 360 |
| Spaced | A | SELL | 85 / 251 / 447 / 447 | 143 / 330 / 472 / 472 | 1.9 | 1,250 | 315 |
| Spaced | B | BUY | 68 / 126 / 184 / 184 | 128 / 164 / 287 / 287 | 0.7 | 708 | 778 |
| Spaced | B | SELL | 79 / 136 / 190 / 190 | 131 / 188 / 246 / 246 | 0.3 | 716 | 372 |

One additional attempt on the immediate candidate run was blocked at
dispatch with `position_checkpoint_pending`. Its 592 ms total included
316 ms of throttle wait. It is excluded from successful sends. No other
attempt was blocked. Keep the checkpoint check in force.

The last durable OPEN for the 20-order ladder took 682 ms on A and
794 ms on B for immediate switches, and 1,004 ms on A and 847 ms on B
for spaced switches. The longest venue gap until the full ladder was
working was 2,917 / 1,390 ms for immediate A/B and 2,625 / 1,451 ms
for spaced A/B. These are different endpoints. Four candidate fills
are insufficient to qualify replacement percentiles. The immediate BUY
exceeded one second. The local measurements do not establish a Demo gain.

Reproduce with distinct locally cached immutable image references and
disposable databases. Keep the timing harness on the same commit for A and B.

```sh
python scripts/test_e2e_offline.py --image "$IMAGE" --trading-env demo --scenario quote-timing
python scripts/test_e2e_offline.py --image "$IMAGE" --trading-env demo --scenario quote-timing-spaced
python scripts/test_e2e_offline.py --image "$CANDIDATE" --previous-image "$BASELINE" --trading-env demo --scenario upgrade
python scripts/test_mm_load.py --image "$IMAGE" --profile probe --probe-seconds 60 --history-rows 100000 --trace
python scripts/test_mm_load.py --image "$CANDIDATE" --profile all --cpus 2 --daily-cache-ttl-seconds 15 --keep-going
```

## Demo observations after recovery

From 15:40:17 to 16:10:17 UTC on 2026-12-28, one Demo owner on
`00615-w4b` ran Spot BTC-USDT. The session moved from sideways to
follow_token, follow_market and follow_token again. All 31 sampled states
had orders on both sides, with no quarantined orders or HALT. The order
and fill histories show 29 BUY and 10 SELL fills inside the window.
The 30-minute coverage measurement was ready.

| Coverage signal | Observed |
| --- | ---: |
| Actual two-sided time | 1,749.23 s / 1,800 s (97.18%) |
| Eligible time with both sides | 1,347.53 s / 1,354.02 s (99.52%) |
| Policy restricted | 282.75 s |
| Eligibility unknown | 163.23 s |
| Conservative eligible coverage | 88.81% |

Five status samples recorded the rolling Spot BUY outflow limit as the
last denial. That limit can block an addition while a funded quote is still
working. The coverage denominator and risk thresholds are unchanged.

The admin stream contained 286 intact batches and consecutive completion
sequences 1 through 4,703, with no drops, invalid batches or missing
sequences. It includes 75.6 seconds before and 15.9 seconds after the
measurement window. Validate sequence continuity before filtering events by
time. Use the wall/monotonic pair in each batch to select submit starts and
fill events, then link to OPEN across both boundaries within the same engine.
One SELL fill started 272 ms before the window ended and its OPEN occurred
191 ms after the boundary. A BUY fill at 15:48:59.839 had no paired OPEN
across the switch. Lifetime counters included one expired replacement.
Do not treat it as a zero-duration replacement.

| Endpoint | Count | p50 (ms) | p95 (ms) | p99 (ms) | Max (ms) |
| --- | ---: | ---: | ---: | ---: | ---: |
| BUY proposal to first write | 296 | 98.9 | 226.8 | 414.0 | 485.8 |
| SELL proposal to first write | 242 | 110.7 | 277.5 | 386.4 | 434.6 |
| BUY with wallet wait, proposal to write | 35 | 214.5 | 434.5 | 485.8 | 485.8 |
| SELL with wallet wait, proposal to write | 31 | 224.6 | 386.4 | 434.6 | 434.6 |
| BUY filtered proposal to write | 257 | 91.4 | 170.8 | 246.5 | 363.1 |
| SELL filtered proposal to write | 210 | 104.2 | 224.1 | 339.8 | 398.0 |
| SELL throttle wait above 1 ms, proposal to write | 1 | 209.8 | 209.8 | 209.8 | 209.8 |
| BUY full submit, dispatched | 296 | 248.9 | 436.7 | 570.4 | 727.8 |
| SELL full submit, dispatched | 242 | 269.2 | 460.1 | 544.4 | 601.8 |
| Blocked submit, both sides | 34 | 219.1 | 749.0 | 1,096.1 | 1,096.1 |
| BUY fill receipt to durable OPEN | 28 | 612.7 | 1,858.0 | 2,017.5 | 2,017.5 |
| SELL fill receipt to durable OPEN | 10 | 676.5 | 1,614.0 | 1,614.0 | 1,614.0 |
| BUY filtered fill to OPEN | 13 | 515.0 | 612.7 | 612.7 | 612.7 |
| SELL filtered fill to OPEN | 3 | 499.6 | 740.7 | 740.7 | 740.7 |

Filtered observations exclude measured wallet waits, throttle spans over
1 ms, submission errors and previous rejections or retry waits. The fill
subset also requires a single proposal and attempt without proposal waits.
These are diagnostic subsets. They do not prove healthy dependencies across
the full interval. No BUY throttle span exceeded 1 ms. Of the blocked
submits, 17 matched a BUY, three matched a SELL and 14 lacked a durable
order match. The last group was blocked at intent. Leave its side unknown.

The slowest BUY replacement took 2,017.5 ms. Its checkpoint completed
408 ms after receipt and the first controller evaluation occurred at 414 ms.
A rejected attempt recorded `spot_outflow_pending`. The successful proposal
came at 1,607 ms and wrote at 1,823 ms. The observed waits do not account
for the entire interval. Six of the 16 linked replacements over one second
retried after this rejection. No linked replacement exceeded five seconds.
A complete per-side handoff timeline is unavailable from the sampled statuses.

The log export contained 814 wallet recheck events, including 553 available
cash changes and 186 mark PnL conflicts. Between the first and last sampled
counters at 15:40:18 and 16:10:15 UTC, the connector recorded 3,573 reads,
816 fault reads, 88.60 seconds of disputes and zero coalesced sweeps.
Thirteen of the 572 submits were blocked for unavailable account balances
(22.7 per 1,000). The comparison counter increased by 22,740, with zero
differences, unsupported permissions or drops. It uses the existing wallet
requirements, so parity cannot authorize relaxing them.

**Release limits.** The Cloud Logging export returned no INFO working-depth
summaries. There is no matching 30-minute baseline with the same activity,
depth and outflow usage. The older continuous capture was interrupted and
the earlier architecture sample had no fills. The observed conditional
coverage clears 99%, but the unfiltered SELL dispatch and both replacement
p95 values exceed the latency targets. Keep comparison enabled and retain
the existing admission rules. This window does not establish fewer signed
reads, a reduction in blocks or a resolution of the earlier exchange errors.

In a later observation at 16:27:31 UTC the rolling outflow limit left
0.13 USDT, below the next 2.91 USDT requirement. The API showed ten SELLs,
no BUY and no unresolved orders. The next scheduled release was 16:44:35
UTC if nothing else changed. The venue recorded SELL fills starting at
16:31:49. At 16:32:49 the observer saw two BUYs again. At 16:46:02 the
Orders API confirmed three on each side. No change to the limit or session
was required. In the 30 minutes ending then, conditional coverage was 99.81%
while actual two-sided coverage was 62.12%. The two measures answer
different questions.

At 17:28:43 UTC, after ten profile steps, the same session had 48 BUY
and 124 SELL fills. The order history confirmed ten working BUYs and five
working SELLs. No order was quarantined and automatic recovery was idle.
For the trailing 30 minutes, actual two-sided coverage was 99.45%,
conditional coverage was 99.95% and conservative coverage was 92.18%.
Unknown eligibility accounted for 139.93 seconds. These later observations
overlap the same session and are separate from the timed capture above.

## 2026-12-29 · BUY replacement and terminal proof

Between 01:56:49 and 02:04:42 UTC on Demo revision `hummingbot-demo-00615-w4b`,
19 of 45 linked Spot BUY replacements took over a second from fill receipt to
durable OPEN. The p95 was 1,898 ms and the maximum was 2,356 ms. Only one
SELL had a linked replacement. This sample predates the changes below.

Of 38 withdrawal events, 32 reported unavailable balances and six reported
unavailable prices. Eight included `fill_pending`. At 02:00:47 UTC one BUY
was handing off a fill and all ten BUY levels received that reason. The
longest replacement overlapped a separate loss of market price on both
sides. The slowest terminal proof in that burst took 710 ms, including
523 ms in the recording stage. That stage includes queueing and validation.
The timing alone cannot isolate database execution time.

| Local regression | Before | After |
| --- | --- | --- |
| One committed full BUY, ten levels, signed wallet overlap and independent cover including fees | No BUY peers retained | Nine acknowledged peers retained within the original 300 ms window. No new send permission. |
| A matching full fill commits while the complete REST page arrives | A second status read could fail the proof | One status read and one history read suffice when the owner, execution and committed receipt still agree. |
| A proved empty cancellation is already recorded while another order holds the recorder lock | Timed out behind the unrelated writer | Rechecks the same order under its event lock after status, history and repeat status. A changed owner, fill or pending proof preserves the reservation. |

The market-price guard and outflow limits remain in effect. Compare matched
30-minute Demo windows before attributing any change in p95 to these fixes.
The local `quote-timing` run contained just one replacement per side.
`rolling-refresh` observed both sides in all 116 samples without injecting
fills. Neither run estimates production replacement latency.

### A separate wait for outflow capacity

At 02:35:35 UTC the same Demo revision had three working SELLs and no BUYs.
All 93 fills in the trailing hour reconciled to 876.05 USDT of net outflow.
The last BUY was created at 02:11:13 when net outflow was 490.62 USDT.
During the six seconds before its 9.29 USDT fill, six earlier SELLs worth
47.38 USDT aged out of the rolling hour. This explains how the total crossed
500 USDT with no further BUY submissions. A faster wallet check cannot
restore capacity while that limit binds.

## 2026-12-29 · Two USDT verification delays on Demo revision 00616-f29

| Start (UTC) | Observed on Demo | Local replay |
| --- | --- | --- |
| 03:03:51.943 | An equity and frozen balance update overlapped a signed read. A second frame arrived 138 ms later. Three reads overlapped the wait and 18 levels were withdrawn after 304 ms. | When the second frame exactly repeats the renewed allocation and a newer signed response confirms it, two reads settle the dispute in 202 ms from the first request. A changed allocation or pending fill still requires fresh evidence. |
| 03:03:55.695 | One read occupied 303 ms of a 304 ms wait. The bot withdrew 16 levels. The read was still pending at 544 ms. | A loopback HTTP server delayed the first response by 544 ms and the next by 126 ms. With no latency history the two control runs took 548–551 ms. With a 126 ms historical p90, six trials took 282–285 ms each, including cancellation of the first request. |

The replays use synthetic amounts and timings. The logs omit raw balances
and cannot establish whether every condition for reuse held on Demo.
The retry costs one extra signed GET and can discard a first response that
would have arrived in time. It requires spare rate capacity and keeps the
original 300 ms limit. A second slow response can still cause withdrawal.

After deployment compare changes in `wallet_mark_echo_matches_total`,
`wallet_slow_retries_total`, `wallet_slow_retry_confirmed_total`, total reads
and `dispute_timeout` withdrawals within the same owner and revision.
Track signed expiry and repeated changes in available cash separately.
The four-read episode ending at 03:16:14.322 included cash changes and
cannot be classified as an unchanged echo.

## 2026-12-29 · SELL withdrawals and BUY cancellation proofs on Demo revision 00617-lgr

One owner reported 100 Spot BUY opens and 120 SELL opens between
03:29:17 and 03:41:59 UTC. Proposal to request headers took 382 ms at p95
for BUY and 206 ms for SELL. All 12 BUYs taking at least 250 ms waited for
wallet verification. Nine also waited 26–203 ms for the outflow gate.
The timings overlap and cannot be added to predict an improvement.

At 03:41:49.860, 03:42:27.007 and 03:42:35.547 UTC the controller requested
withdrawal of all ten SELL levels with `fill_pending`. In the local replay
one fully recorded SELL formerly caused nine resting peers to be withdrawn.
The peers now remain only with individual committed acknowledgements in
the same scope, a verified fill handoff and enough independent base to
cover the entire ladder including fees. The 300 ms deadline still applies.
A private USDT valuation change cannot fund a new order. The logs do not
contain the raw balances needed to prove eligibility for all three incidents.

For the BUY comparison, alternate the existing worker with early wakeup
disabled and enabled on local PostgreSQL 14. Inject 120 ms before recording
a zero-fill cancellation and 90 ms for each venue read. Measure from
dispatching the cancellation update until the terminal worker releases
the hold. Both variants require two order status reads and one fill history
read. Only the first status and history reads can overlap the native write.

| Local load | Pairs | Serial median (ms) | Early median (ms) | Early range (ms) |
| --- | ---: | ---: | ---: | ---: |
| Other test suites running | 5 | 340.1 | 241.3 | 233.5–392.3 |
| Isolated | 10 | 336.6 | 245.0 | 230.0–253.5 |

One loaded trial regressed. These synthetic delays measure the overlap
available during cancellation and do not predict end-to-end trading latency.
The offline rolling refresh scenario observed both sides in all 128 samples.
It tested stale withdrawal and Stop separately and injected no fills.

After deployment compare `proof_cancel_prefetch`, total outflow proof time,
admission and final outflow waits, and `wallet_retained_sell_peers` against
withdrawals per fill. Match profile and load, and count retries separately.

## 2026-12-29 · Spot quote retention on Demo revision 00618-65h

At 04:46:14.450 UTC one fill check overlapped a signed USDT dispute.
The first difference between the two views was available equity. At
04:46:14.468 the controller requested withdrawal of 20 levels. Order
history for that second shows one completed SELL, nine canceled SELLs
and ten canceled BUYs. At 04:46:37.927 the difference was equity alone
and nine SELL peers survived. At 04:49:28.496 a similar equity dispute
followed a fill handoff, but the controller requested all 20 withdrawals
at 04:49:28.592. The logs establish the sequence. They omit the balances
and the exact waiter state needed to prove which orders could safely stay.

Local tests reproduce three distinct causes of unnecessary withdrawals.

| Overlap | Required result |
| --- | --- |
| One SELL fills while available equity differs | Keep 19 acknowledged orders only when both cash views cover the full exposure including fees, excluding provisional credits. Insufficient quote cover withdraws the ten BUYs. |
| Both currencies cover a fill during a signed read | Disregard only that completed check when assessing existing orders. A retry or another fill invalidates the decision. Poll scheduling and new orders still see the dispute. |
| A zero-fill BUY cancellation awaits its database write | Keep nine BUY peers only while the order lock, zero-fill evidence, original terms, inventory and reservations agree. The canceled BUY remains fully charged until terminal proof completes. |

The signed dispute still has its original 300 ms limit. A cash principal
or available cash mismatch during a fill cannot use this exception.
Stop takes priority. No extra exchange request or database write is needed.

In one offline quote timing run, the ten levels per side reached durable
OPEN 657.6 ms after the first proposal. The run verified one replacement
per side, 550.4 ms for BUY and 723.8 ms for SELL from fill receipt to OPEN.
All 25 submission batches were present. The separate rolling refresh
scenario sampled both sides 148 times in 78.8 seconds with no missing
side. Stale withdrawal and Stop both passed. These offline observations
cannot establish a production latency improvement.

After deployment compare multi-level withdrawals per fill and per
cancellation, holding profile and ladder depth constant. Check
`wallet_resolved_fill_checks` against `wallet_overlap_fill_checks` and
`wallet_fault_cause`. Separate `ack_unverified` decisions from wallet
timeouts and real shortfalls. Track two-sided coverage and time to
replacement alongside cancellations.

## 2026-12-29 · Concurrent BTC and USDT disputes on Demo revision 00619-5hg

From 06:54:43 to 07:24:43 UTC, four Spot withdrawals affected at least
ten orders each. Joining the logged order references to the order API
identified 64 distinct orders. Two BUYs completed and 62 orders were
canceled. A request to withdraw an executor alone cannot establish that
the exchange canceled its order.

| UTC | Requested | Canceled | Evidence at withdrawal |
| --- | ---: | ---: | --- |
| 06:56:17.466 | 18 | 18 | BTC and USDT disputed, then a private BTC tie |
| 06:56:21.904 | 10 | 9 | Both assets disputed, then two private ties |
| 07:16:05.256 | 18 | 17 | Market price unavailable. The first wallet warning followed 124 ms later |
| 07:17:25.439 | 18 | 18 | USDT valuation differed. The wallet clock check failed during a signed read |

A subsequent check through 07:40:20 found three more withdrawals at the
300 ms wallet deadline, covering 17 canceled orders. One read had a recent
p90 of 142 ms. Another saw a new private allocation about 151 ms into
the wait. A third began with a BTC dispute. The tests exercise those
conditions separately. When the allocation changes during a read the old
retry must still yield to a new verification.

At 07:31:06 the session recorded inconsistent own depth with a 57 ms
old public book. Readiness returned 243 ms after the blocked observation
was recorded. The earlier 07:16 withdrawal lacks that detail. Neither
event contains the original book levels or the two raw streams. The
local moving-book test proves a specific ordering defect without assuming
it explains either production event.

### Local replay and release checks

The [lifecycle replay](../../test/hummingbot/connector/okx_lifecycle_replay.py)
passed all 727 signed conflict timings from this window (564 USDT, 163
BTC). It uses synthetic amounts and replays each conflict independently.
For the 184 USDT mark conflicts with a changed unrealized PnL and a gap
below 1e-8, the three supported valuation cases avoided a recheck in
every replay. All seven adverse variants, including changed margin and
changed available cash, still required verification. These are model
outcomes. The export cannot establish the original funding amounts.

The [wallet tests](../../test/hummingbot/strategy_v2/controllers/test_spot_wallet_retention.py)
replay synthetic allocations and a fill retired during the read. Before
the change, adding a BTC conflict to a USDT valuation change withdrew all
20 orders. With both legs tied to one snapshot and the full fee-inclusive
reservations covered, 20 acknowledged orders can wait. A short base or
quote floor withdraws the corresponding ten. A missing peer ACK withdraws
that peer. New risk stays blocked. The original 300 ms deadline and
signed-read age still apply.

The [poll tests](../../test/hummingbot/strategy_v2/controllers/test_spot_wallet_evidence.py)
exercise a single serial retry on either asset and both together, including
a 142 ms p90, a changed sibling and an unrelated market. The
[book tests](../../test/hummingbot/strategy_v2/controllers/test_quote_guard.py)
require one bounded rescan on a moving snapshot. Stable inconsistent
depth continues to block trading. Check the withdrawal's `market_detail`
alongside the session events after deployment.

One offline quote timing run reached durable OPEN for ten levels per
side in 668.5 ms from the first proposal. Fill receipt to OPEN took
730.0 ms for one BUY and 330.9 ms for one SELL, with all 23 diagnostic
batches present. These two fills cannot establish a change in Demo
latency or how many real withdrawals could safely have been avoided.

Local regression checks passed for 8,573 tests across the strategy,
OKX, core and logging suites, 9 submission stream tests and 2,048
generated order and wallet sequences. The PostgreSQL runs passed 762
and 105 cases respectively, with selected admission tests repeated.
Four offline scenarios passed on the same image (`sha256:abeac404d8cd…`).
They covered `quote-timing`, `quote-guards`, `rolling-refresh` and
`inventory-skew`. After deployment, compare withdrawals by trigger,
two-sided coverage and fill-to-OPEN latency over a matching 30-minute
window. Keep the live performance check open until then.

## 2026-12-29 · Spot depth and wallet reads on Demo revision 00620-mjc

The 08:30–09:00 UTC sample predates this patch. At 08:43:59.655 and
08:44:01.075 UTC the controller requested withdrawal of 10 and 4 orders
with `inconsistent_own_depth`. A SELL was waiting for terminal proof
during the first withdrawal. The export lacks the original book rows
and cumulative execution messages, so the overlap cannot establish
the cause of both incidents.

The [depth replay](../../test/hummingbot/strategy_v2/controllers/test_quote_guard.py)
reproduces the gap between a native full execution and local settlement
for BUY and SELL. Only the correlated order can be absent while proof
is pending. The filter still removes its full size, requires stable
peers at the same tick and rejects own-only books. Slippage now uses
the external levels from the same scan. Retiring an order after that
scan cannot make its old public size executable in the estimate.

Of 387 wallet recheck events, 46 requested a full sweep, including 30
BTC residual changes with only available cash and available equity
changed. These counts describe scheduling decisions, not completed
HTTP requests. The [poll tests](../../test/hummingbot/connector/test_okx_account_observations.py)
use 20 acknowledged maker orders. A fresh managed Spot base availability
change with unchanged principal, equity and frozen amount requires one
signed balance GET and zero order or fill polls. The same test with a
pending cancel, uncertain submission, terminal proof, conflicting fill
evidence or overdue sweep still checks all 20 orders and fills. The
new path never credits an unconfirmed balance or moves the sweep clock.

The replay covered the 384 signed conflicts using logged clocks and
synthetic amounts. The two signed disputes and one private tie fall
outside that replay. The 147 PnL conflicts still require verification
when a basis falls below cash. Another 2,048 generated order and wallet
sequences passed.

### Local database work

| Operation | Before | After |
| --- | --- | --- |
| Archive 32 complete executors | SELECT and INSERT | One fenced upsert |
| Record three simultaneous guard changes | Three INSERTs | One INSERT, three event keys |
| Check for outstanding control receipts while idle | Separate SQL statement | Included in the authority read |
| Encode private checkpoint history | Twice with an intermediate decode | Once |

A local paired benchmark used 40 iterations per version with the
[large publication fixture](../../test/integration/postgres/test_publication_payload.py).
For 661,304 bytes of JSON, median normalization, encoding and compression
time fell from 26.69 ms to 9.95 ms. The packed checkpoint was byte-identical
at 62,326 bytes. The benchmark excludes PostgreSQL, transport and shutdown
proofs. The 1,017 ms observer cycle overlapped a 128 ms executor archive.
The 528 ms publication included 211 ms of checkpoint writing. Compare both
on the next deployed revision before drawing a conclusion about end-to-end
latency.

### Regression checks

The selected unit suites passed 8,914 tests. Two PostgreSQL runs passed
230 and 47 cases, with 14 recorder liveness cases in both runs. On the
failing Stop variant, delaying the cancellation worker by 2.2 seconds
reproduced the old setup timeout before Stop. The test now waits for
either the actual commit barrier or completion of the cancellation task.
It still holds the transaction open while probing `/live` and requires a
response below 300 ms.

The final offline image (`sha256:273225c3cf0f…` manifest) passed
`quote-guards` and `quote-timing`. The timing export contained 25 batches
with no missing sequences or dropped batches. One BUY replacement took
833 ms and one SELL replacement took 615 ms from fill receipt to OPEN.
One sample per side cannot establish a latency trend. These targeted
runs do not cover the full release suite.

## 2026-12-29 · Fill receipt before terminal proof on Demo revision 00621-df7

Between 09:36:49 and 10:06:49 UTC, four `inconsistent_own_depth`
withdrawals covered 23 distinct Spot orders. Five SELLs completed and
18 orders were cancelled. Each group included one execution that the
tracker had received but had yet to commit. Approximate timings use the
submission diagnostics clock mapped to the Cloud Run log timestamp.

| Withdrawal (UTC) | Orders | Receipt to withdrawal | Withdrawal to commit |
| --- | ---: | ---: | ---: |
| 09:52:29.783 | 5 | 4 ms | 48 ms |
| 10:01:07.391 | 6 | 90 ms | 19 ms |
| 10:05:06.353 | 6 | 17 ms | 23 ms |
| 10:06:06.560 | 6 | 63 ms | 39 ms |

A WebSocket execution waits for persistence before forwarding its order
status. The earlier terminal-proof check could therefore see an OPEN
order without knowing why the public quantity had disappeared. The
[tracker tests](../../test/hummingbot/strategy_v2/controllers/test_spot_fill_visibility.py)
hold the writer before lock acquisition and during persistence. A
correlated full fill can explain missing depth only for its own order.
The guard still subtracts the entire size. A conflicting execution,
rollback or cancelled writer cannot grant a lasting exemption. The
[PostgreSQL test](../../test/integration/postgres/test_pending_cancel_polling.py)
checks the ledger from a separate session while commit is blocked.

A local replay used the observed order prices, quantities and relative
event order with synthetic book depth and execution messages. Both
REST and WebSocket replays failed for all four groups on `1f9151c27`.
The patched guard accepted all eight observations and rejected all
eight controls with an additional working BUY missing. The original
public book and raw venue messages were unavailable. Recheck withdrawal
groups against fill timestamps after deployment to measure live impact.

The final local run passed 8,243 selected unit tests and 32 focused
PostgreSQL cases. Both `quote-guards` and `quote-timing` passed offline
on manifest `sha256:a0a929490a91…`. All 27 exported submission batches
were contiguous. Receipt to OPEN took 363 ms for one BUY and 273 ms
for one SELL. These two simulated fills do not measure Demo latency.

## 2026-12-29 · Expiry during a second signed read on Demo revision 00623-czb

At 12:51:05.261 UTC a private update disputed USDT and BTC while a signed
read was in flight. The original signed snapshot was 295 ms old. The next
published snapshot's read had started about 93 ms after the original.
At 12:51:05.565 the controller requested withdrawal of nine BUYs and four
SELLs with `dispute_timeout`. The 302 ms reported in `wallet_rest_ms`
includes parts of two attempts. It cannot establish the latency of either
GET. Twelve orders were subsequently recorded as cancelled and one as
OrderFailure.

The [controller replay](../../test/hummingbot/strategy_v2/controllers/test_spot_wallet_evidence.py)
uses these timings with synthetic cash, order acknowledgements and an
unchanged order book. The follow-up GET starts 90 ms into the dispute in
the test. Its actual start and the free balance floors on Demo were
unavailable. At 302 ms the controller requested the following withdrawals.

| Replay input | BUY / SELL on `a84f96958` | BUY / SELL after change |
| --- | ---: | ---: |
| Independently covered orders | 9 / 4 | 0 / 0 |
| Insufficient free base | 9 / 4 | 0 / 4 |
| USDT covers principal only | 9 / 4 | 9 / 0 |
| Missing one SELL acknowledgement | 9 / 4 | 0 / 1 |
| Account or owner changed | 9 / 4 | 9 / 4 |
| Fill since original signed snapshot | 9 / 4 | 9 / 4 |

The same 27 cases had ten failures on the baseline and none with the
change. In a stalled follow-up the covered orders are withdrawn at 390 ms.
The ordinary recheck deadline remains 300 ms. No case authorizes a new
entry or releases its reservation during the dispute.

On the next deployment, match `mm_spot_resting_read` counts to subsequent
withdrawals, fill evidence and working depth. Compare equal observation
windows with similar fill activity. The replay cannot establish how many
of the 13 orders on Demo qualified or whether total coverage improved.

## 2026-12-29 · Two private frames and a pending BUY on Demo revision 00626-mng

At 13:37:14.321 UTC a USDT update disputed a signed snapshot aged 296 ms.
The urgent GET started about 2 ms later. A second frame arrived at +99 ms
with a new available balance and the same currency clock. At +303 ms the
controller requested withdrawal of ten BUYs and ten SELLs during read two.
The previous check compared the first GET start to the first frame, missing
the overlap with the second.

The [controller replay](../../test/hummingbot/strategy_v2/controllers/test_spot_wallet_evidence.py)
uses synthetic balances, a stable acknowledged book and a follow-up starting
at +108 ms. Counts below are requested withdrawals at +303 ms.

| Account evidence | BUY / SELL on `79a9a5dfb` | BUY / SELL after change |
| --- | ---: | ---: |
| Independent funding on both sides | 10 / 10 | 0 / 0 |
| First frame lacks USDT for the ladder | 10 / 10 | 10 / 0 |
| New fill or another disputed frame during read two | 10 / 10 | 10 / 10 |

At +408 ms the replay withdraws all 20 if the read still has not finished.
Funding on Demo and the precise start of the second GET remain unknown.

At 13:40:17.166 UTC a native BUY reported pending terminal evidence. At
13:40:17.503 the outflow proof reported `recording/not_terminal`. The same
order reached `BuyOrderCompleted` at 13:40:20.191. Its replacement took
4,762 ms from fill to OPEN, including 4,458 ms before the proposal. Both
outflow reconciliation and balance verification delayed the proposal.

The [PostgreSQL replay](../../test/integration/postgres/test_spot_outflow.py)
interrupts the initial durable fill read. On `79a9a5dfb` a complete signed
proof left the tracker open. The same two status reads and one history read
now complete the pending BUY in that pass. Replaying the late terminal
update leaves one fill and one completion. A deferred tracker write keeps
the reservation. After deployment compare `proof_apply_us` on verified
outflow proofs, recurring `recording/not_terminal` waits and replacement
times under similar fill activity. The replay does not measure Demo speedup.

## 2026-12-29 · Demo 00628-79z with the Spot BUY limit off

The BTC-USDT window ending at 15:34:20 UTC measured 1,748.77 seconds
of two-sided quoting in 1,800 seconds (97.15%). Coverage within verified
eligible time was 1,587.84 / 1,593.60 seconds (99.64%). The remaining
206.40 seconds had unknown eligibility. The two percentages have different
denominators. All 277 API samples showed the BUY limit off.

Of 103 measured BUY replacements, 23 took longer than one second from
fill receipt to OPEN. Of those, 21 included terminal reconciliation,
17 waited on the account balance and 16 had both waits.
The BUY p95 was 2,137 ms. The SELL sample
contained only ten replacements. At 15:22:33 three successful proofs spent
1,138–1,326 ms on their second status GET and 2–9 ms recording the result.
The timing includes any wait for a venue request slot. It cannot isolate
network latency. The terminal checks still apply with the BUY limit off.

### Local reproductions against 9024052ab

- With a proven fill, a signed base residual and a USDT valuation dispute,
  [the controller replay](../../test/hummingbot/strategy_v2/controllers/test_spot_wallet_retention.py)
  previously kept zero of 19 peers. It now keeps all 19 when independently
  covered, excludes the pending proceeds and drops peers without an ACK.
  An older frozen-only WS update cannot increase the spending limit.
- When the first GET starts just after a single private update but the
  signed envelope still trails it, [the follow-up replay](../../test/hummingbot/strategy_v2/controllers/test_spot_wallet_evidence.py)
  keeps 13 funded, acknowledged peers at +302 ms. A changed book,
  expired read or two private allocations before that GET still block it.
- With one proof held open and seven follow-up identities allowed,
  [the staggered cancellation replay](../../test/hummingbot/core/test_spot_outflow_fairness.py)
  previously left idle workers after four late arrivals. It now admits
  nine (two initial spare slots plus seven) and leaves the tenth queued.
- A [shutdown worker](../../test/hummingbot/connector/test_okx_order_status.py)
  starts the exact acknowledged order's read while another cancel is
  outstanding. Every order still needs status and fill history. A synthetic
  first-pass probe used 20 orders, ten slots, 50 ms per GET and 40 GETs
  per run. Across five runs per case, median time with one 170 ms cancel
  and 19 at 5 ms changed from 377.8 to 274.4 ms. With all cancels at 5 ms
  it changed from 213.0 to 212.7 ms. This omits the recorder and second
  checkpoint pass.
- A funding warning at 15:10:37 identified only the exception class.
  [PostgreSQL tests](../../test/integration/postgres/test_funding_bills.py)
  distinguish a busy checkpoint from lost authority. A held row now causes
  two attempts instead of four. The observer reports the deferral and
  retries from durable progress. An owner conflict stops after one attempt.

Local verification passed 5,182 targeted tests, 313 PostgreSQL cases and
the offline `shutdown-proof`, `spot-outflow` and `funding` scenarios.
The observed window predates these changes. Compare replacement p95,
withdrawals, verification waits, total switch time and both coverage
denominators on another full window with similar depth and fill activity.
The synthetic timings do not establish a Demo speedup.

## 2026-12-29 · Spot replacements on Demo 00629-czv

Two SELL replacements on BTC-USDT exceeded one second. Each opened
after another BUY and SELL had already been proposed. All times below
are milliseconds from local fill receipt on the same process clock.

| Warning time (UTC) | Account ready | Peer proposals | Level released | Replacement proposal | Durable OPEN |
| --- | ---: | ---: | ---: | ---: | ---: |
| 16:47:00 | 790 | 790 | 889 | 1,120 | 1,486 |
| 16:50:31 | 766 | 763 | 856 | 1,168 | 1,407 |

Both traces report `wallet_requote_wait` then `proposal_pending_confirmation`.
The two waits after release cost 231 and 312 ms respectively. The traces
do not identify the exact retry timer or the status of every peer at release.

- In the [wallet replay](../../test/hummingbot/strategy_v2/controllers/test_spot_wallet_evidence.py),
  the first signed read finishes at +110 ms with lagging currency rows.
  At a 110 ms p90 the first retry waits 60 ms instead of 250 ms. A valid
  reply then covers both currencies at +280 ms instead of +470 ms.
  A second stale reply retains the ordinary retry cadence. A dispute,
  another account reader or insufficient rate capacity disables acceleration.
- In the [checkpoint replay](../../test/hummingbot/strategy_v2/controllers/test_spot_submission_window.py),
  the filled level becomes available 95 ms after the first pair is queued.
  On `60dbacd62` that turn produced no replacement. Now one fully admitted
  replacement can join those two pending creates within the four-send limit.
  An unrelated executor, cancellation, expired turn or renewed dispute blocks
  the exception. The test exercises both BUY and SELL.

At 17:14:55 UTC the deployed revision showed three confirmed orders per side.
The preceding 30 minutes measured 99.10% two-sided time and 99.79% within
verified eligible time, with 119.93 seconds of unknown eligibility. This is
the pre-change baseline. Compare the same intervals and coverage measures
on a deployed build before attributing any gain to these changes.

Local checks passed 5,294 targeted tests and 212 distinct PostgreSQL cases
across two runs. The offline `quote-timing`, `spot-outflow` and
`rolling-refresh` scenarios passed. The timing scenario recorded just one
replacement per side (704 ms BUY, 732 ms SELL), too few to estimate p95.

## 2026-12-30 · Demo 00631-27m and local handoff replay

The 03:14:53–03:28:58 UTC capture linked 68 distinct canceled orders to
wallet withdrawal decisions. Of those, 45 reached the fee floor and 10
the spread floor. Four exhausted the signed read lifetime, four reached the
dispute deadline, three lost entry identity and two were pending a fill or
creation. These counts cover only orders matched to a withdrawal trace.

At 03:20:07.866 a SELL was recorded canceled. At .906 its executor had
no reported entry ID and all three BUYs were withdrawn. The trace does
not identify the executor's archive state. A [local replay](../../test/hummingbot/strategy_v2/controllers/test_spot_wallet_retention.py)
reproduces that outcome for either side when archiving overtakes a
stopping report. With the change, five funded peers survive on a six-order
book only when the canceled entry still has matching proof. A late fill,
scope change or lost cache entry invalidates the plan.

In the [clocked replay](../../test/hummingbot/strategy_v2/controllers/test_spot_wallet_evidence.py)
the prefetch at +578 ms stalls. One serial retry with a 100 ms response
finishes before the +899 ms frame. The frame still blocks new risk.
Compare `wallet_prefetch_retries_total` with
`wallet_prefetch_retry_confirmed_total` and signed reads per submit on
rollout. The separate 301 ms wait across three GETs still requires
withdrawal if independent evidence expires.

PostgreSQL integration measured three statements before and two after
for a changed warm checkpoint with idle receipts and no balance write.
The 1,433 ms Demo publication occurred separately. Measure its latency
again after deployment before attributing any timing gain to this change.

Local checks passed 8,817 targeted tests, 217 distinct PostgreSQL cases
across overlapping runs, 2,048 lifecycle sequences and offline
`rolling-refresh`, `inventory-skew` and `spot-outflow` on the same image.
Full release validation and post-deployment observation remain open.

## 2026-12-31 · Repeated Spot withdrawals on Demo 00644-btj

In the hour ending around 04:31 UTC, 14 of 25 withdrawal observations
covering at least seven orders had another withdrawal within 2.1 seconds.
The controller requested ten SELL stops at 03:37:25.799 and ten BUY plus
three SELL stops 668 ms later. Its next comparable pair of withdrawals at
03:38:35.498 was 622 ms apart. Stop requests include orders that can fill
or fail before a cancel reaches OKX. Two slow single cancels took 1,564
and 1,634 ms, including 1,456 and 1,537 ms in the local throttler.

The [OKX single cancel limit](https://www.okx.com/docs-v5/en/#order-book-trading-trade-post-cancel-order)
is 60 requests per two seconds per user and instrument for Spot. The
connector now allows 40 across instruments before applying the configured
rate share. Placement and signed balance reads keep their prior limits.
The [managed controller](../../controllers/market_making/life_mm.py)
paces optional depth once ten cancels consume half the ordinary allowance
at full share. It preserves the first admitted quote on a missing side
and eligible fill replacements. After one second without a new cancel,
additional levels can use remaining capacity. The hint reserves no slots.
Mandatory stops, wallet checks and terminal proof remain in force.

### Local comparison against 4cdcc8642

The [clocked regression cases](../../test/hummingbot/strategy_v2/controllers/test_spot_cancel_pressure.py)
exercise controller proposals, executor reports and the OKX throttler.
A paired replay used 100 ms synthetic acknowledgements, a single signed
wallet fixture and mocked OKX transport. The first run requested a second
withdrawal at 600 ms. A separate uninterrupted run measured the last ACK.
Times below are simulated. The local queue wait advances to the first
millisecond beyond the 2.1 second window including the safety margin.

| Initial state | New orders before second withdrawal | Second cancel requests | Last cancel waiting for a slot | Last ACK without second withdrawal |
| --- | ---: | ---: | ---: | ---: |
| Cold, no cancels | 20 → 20 | 20 → 20 | 0 → 0 ms | 500 → 500 ms |
| 10 BUYs retained, 10 recent cancels | 10 → 1 | 20 → 11 | 1,501 → 0 ms | 300 → 1,300 ms |
| Empty, 16 recent cancels | 20 → 4 | 20 → 4 | 1,501 → 0 ms | 500 → 1,400 ms |
| Empty, 20 recent cancels | 20 → 2 | 20 → 2 | 1,501 → 0 ms | 500 → 1,500 ms |

Both versions reached two sides at 100 ms and held them for 500 of the
first 600 ms. Each used one simulated balance GET. A separate run with
nine recent cancels and ten BUYs still working kept all ten replacement
SELLs and eliminated the modeled queue wait. Recheck actual signed reads
per fill, cancel wait, full depth and two-sided coverage together in
matched Demo windows. The replay cannot establish production coverage
or predict how often a wallet dispute will occur.

## 2026-12-31 · Late wallet valuations during a fill on Demo 00647-hwj

Before the change, the window ending 10:45:16 UTC contained 25 BUY and
63 SELL fills. Two-sided quotes covered 1,660.31 of 1,670.74 eligible
seconds (99.38%) and 1,756.72 of 1,800 total seconds (97.60%). Eligibility
was unknown for 129.26 seconds. These are separate measurements.

At 10:37:26.916 UTC the signed read disputed a private USDT valuation
during a BUY fill. The next private message arrived 3 ms later. Its
envelope time preceded the signed envelope by 4 ms at the same currency
timestamp. At 10:37:27.006 the controller reported
`signed_evidence_changed` and requested 15 withdrawals. Order history
showed nine BUY and five SELL cancellations in that second. The logs
establish timing and counts. They cannot prove the cash cover of each
order at the time.

The [replay](../../test/hummingbot/strategy_v2/controllers/test_spot_resting_cover.py)
uses synthetic balances with the two private envelopes at +75 and
+174 ms and the signed envelope at +178 ms relative to the currency
clock. Before the change, all six delivery permutations withdrew every
peer in the funded fixture. With one fill in a 20-order book, all six
retain the 19 independently acknowledged peers for either fill side.
Removing one peer ACK excludes that peer. Replays preserve the original
deadline. New sends still need verified balances.

### Post-deploy verification

- [x] Exercise both fill sides, all six delivery orders, missing ACKs,
  changed cash and free limits, inadequate cover, a changed fill set,
  stale currency time, shared accounts, expiry and a later signed read.
- [x] Run the local regression selection (6,888 passed), the 70-test
  submission diagnostics suite including the mixed fast and slow sample,
  2,048 OKX replay sequences, and 142 PostgreSQL tests from
  `test_send_gate_progress.py` and `test_quote_activity.py`. The offline
  `quote-guards` and `rolling-refresh` scenarios passed on one image.
  The test selections overlap and cover a subset of CI.
- [ ] Compare 24 hours of matched Demo activity with the baseline.
  Separate owners, revisions and connector restarts. Count withdrawals
  and completed cancellations separately. Investigate each mass
  withdrawal and every gap over five seconds.
- [ ] Check both coverage denominators, unknown time, signed reads per
  fill, and healthy fill-to-durable-OPEN latency against the
  [release criteria](../../docs/plans/MM_OKX_WALLET_ADMISSION_TDD_PLAN.md).
  Keep the check open if the observation stream lacks linked evidence.

Use deltas of `wallet_fill_keeps_total`, `wallet_fill_buy_peers_total`
and `wallet_fill_sell_peers_total` on wallet rechecks within a connector
lifetime. These count retention decisions and peers at the first decision
per proof. A peer can appear in several decisions. They cannot establish
how many cancellations were prevented. The `quote_replacement` summary
on slow replacement warnings includes up to 1,024 recent completed links
per side, including fast replacements. It is a process-local rolling
sample. Use linked traces to classify healthy replacements and verify
durable OPEN. Do not average warning percentiles.
