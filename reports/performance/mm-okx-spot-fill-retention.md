# OKX Spot fill confirmation and quote retention

2027-01-01 · Local working tree based on `a0d967533` · [Plan and release gates](../../docs/plans/MM_OKX_SPOT_FILL_RETENTION_TDD_PLAN.md)

## Decision

The initial qualification used the reference behavior by default. The
subsequent Demo default enables both checks. Live decisions are unchanged.
The replay proves a sufficient condition
for unnecessary withdrawals. The original Demo capture lacks the pre-read
book and cannot establish that this condition explains all its withdrawals.

During a signed balance read the connector moves the confirmation keys from
the queue to the active batch. A valuation book is deliberately unavailable
during this batch. The signed snapshot therefore carries no book even after
the read covers both currencies. A subsequent private allocation tie can
then fail before evaluating individual ACKs. The serial reader also clears
the active keys on failure, so their disappearance cannot prove settlement.

The candidate captures the pre-read terms and ACKs separately. A successful
read must prove every key, with unchanged binding, peers and request
generation. Any private update during the read invalidates that candidate.
After publication the lower of every intervening available balance applies.
Only the original orders can be kept, until the earlier of the existing
deadlines. A pending fill still requires the existing handoff checks.

## Controlled checks

The test clock, receipts, signed rows, private rows and ten-level book are
fixed in `test_keep_after_fill_confirmation_read`. Counts are requested
stops across twenty acknowledged orders. Neither path creates an order.

| Case after consuming a fill check | Reference | Candidate |
| --- | ---: | ---: |
| Duplicate frame | 0 | 0 |
| Allocation change at signed currency time | 0 | 0 |
| Later private tie, both currencies funded | 20 | 0 |
| Covering signed read before evaluation | 0 | 0 |
| Same tie, no available USDT | 20 | 10 BUY |

- Four of twenty characterization cases initially failed. All twenty passed after separating KEEP evidence. The log formatter test exposed four missing JSON fields across these cases. The final comparison exports opaque IDs and bounded reasons.
- Four of 34 read races initially failed. A requeued request could resolve before publication or before KEEP. The request generation invalidates both cases. All 34 passed.
- The deadline matrix covers one through ten levels per side, loss of an ACK, changed owner generation, Stop, shared account, a new fill, price change, unavailable collateral, recovery of a previously lower balance, expiry and disabled or Live modes. An injected failing log sink exposed a separate exception. The comparison now counts a drop without changing the decision.
- Eight tracked-order cases use a fee-bearing fill and a duplicate receipt on BUY and SELL. Only the waiter observing both legs can release the handoff. The existing full-loop replay separately checks executor shutdown, held position, fee and checkpoint publication.
- Four of eight writer barrier cases initially reached the writer after Stop. The revised suite also checks Live, where the early rejection is disabled. Final authorization and checks while queued still run.
- The stream replay exposed an apparent four missing OPENs. The original session had changed by the time the logging thread flushed. All four matched on engine, owner generation, lane, order and send time. Replaying the 27 batches gave two verified replacements and zero missing OPENs. Changing owner still prevents a match.

## Current settings and rollback

| Variable | Default | Demo behavior and reversal |
| --- | --- | --- |
| `MM_SPOT_FILL_RETENTION_MODE` | `demo` | `demo` permits the proved Spot KEEP candidate on Demo only. `shadow` logs the comparison. `off` skips capture. |
| `MM_SPOT_EARLY_STOP_CHECK` | `demo` | `demo` enables early rejection of stopped or superseded Spot executors on Demo. Set `off` to restore the original queue behavior. |

The switches are independent. The controller still needs ordinary fresh
admission for every new order. A restart discards temporary proofs.
No account, exchange credentials, live deployment or durable financial data
were changed for these tests.

## Qualification notes

The isolated test exchange uses LIFE-USDT. The first seeded run showed a
private tie but no candidate comparison. The mock reported all cash available
while retaining historical frozen amounts. The fill scenario now starts from
a balanced fixture. Always check the actual comparison count before attributing
a change to KEEP. A complete timing stream alone only proves delivery of
timing events for its measured interval.

The test host also ran independent PostgreSQL and coverage jobs. These
observations cannot establish busy-window percentiles, production coverage
or a reduction in exchange calls. Keep deployment, load and matched Demo
acceptance gates open until independently verified.

## Verification log

The four stable partitions passed locally across the development runs.
Core passed 6,302 tests, strategies 327, Strategy V2 4,229 and connectors
9,175. The Strategy V2 rerun includes a correction to the replay clock,
which originally evaluated eight cases before the simulated fill time.
Cloud Run regression passed, including 2,048 OKX order and wallet replays.
The timing-report suite passed 31 tests separately. These counts overlap
and should not be added to the regression total.

The first attempt to run four PostgreSQL shards concurrently with coverage
and Docker E2E hit the existing 1,800-second deadline on all four shards.
1,899 node IDs reported success. The startup performance test failed in
shard 3 before the cutoff, which prevented a final pytest traceback.
The follow-up used fresh disposable databases and the original shard
assignment, selecting every ID without a success and repeating the last
success per shard to cover possible teardown interruption. The startup
performance test passed on retry. CI timeouts and selection rules in the
repository are unchanged.

| Shard | Initial passes | Follow-up passes | Distinct successes |
| --- | ---: | ---: | ---: |
| 1 | 492 | 281 | 772 |
| 2 | 491 | 282 | 772 |
| 3 | 438 | 334 | 771 |
| 4 | 478 | 294 | 771 |

The union contains 3,086 distinct successful IDs with no overlap between
shards. These results establish individual test coverage. A single
uninterrupted run of all four shards within their deadlines remains open.
The focused wallet, submission and timing run passed 620 tests.
Flake8, isort and Git whitespace checks passed on the changed Python files.

The first offline image was
`sha256:27c628ca27b5d262c8e62aec3327c2faa80a2b7783d8812d22a0ceafb89927ce`.
Shard 1 stopped at the startup-latency owner check after a leverage call
timed out. The mock injects four seconds of delay against a five-second
request deadline. Concurrent load is a possible contributor. The same
scenario passed on the final runtime image in 92.499 seconds without
changing deadlines. Shards 2 and 3 completed all 15 and 14 scenarios
respectively on the first image. The complete rerun of shard 1 passed
all 15 scenarios on the final image, including startup-latency in 84.668
seconds. The combined scenario names match all 44 expected offline cases.
This does not cover a single-image release run or an upgrade rehearsal.

### Timing methodology

The final local runtime image is
`sha256:cd3f4fdaeafe0f8cd26a56d49baf5f35769eba1e658f4389bdca86cbf050643a`.
The ladder runs cover one through ten levels per side and one replacement
per side at the final depth. They use one owner and 2 CPUs per bot.
Check the producer timing sequence against the paginated admin export.
Count missing sends, pending replacements and dropped rows separately.
For each side, replay venue order identities from just before the fills
until settlement, excluding intentional handoffs and Stop. A zero interval
means a tie at venue precision. A missing end means no observed restoration.
A withdrawal request alone does not establish an actual cancellation.

| Run | Batches | BUY / SELL fill to durable OPEN (ms) | BUY / SELL proposal to first write p95 (ms) |
| --- | ---: | ---: | ---: |
| Seeded tie `151706-e519c5` | 36 | 791.449 / 1,230.031 | 335.593 / 410.534 |
| Unpaced `151920-1fa01f` | 32 | 252.383 / 756.826 | 190.426 / 225.891 |
| Spaced `152121-61e7cd` | 32 | 390.998 / 182.085 | 93.768 / 104.142 |
| Seeded tie with explicit observation check `152249-360544` | 34 | 427.684 / 561.370 | 264.470 / 312.105 |

Every row represents 56 OPENs per side, including one replacement. All
four windows were complete, with no outstanding fills, missing OPENs,
failed submissions or observed loss of a side in the fill window. No
withdrawal was requested in these windows. The cancellation join was
verified separately with synthetic matched and conflicting history.
The replay also excludes a newly created order canceled in the same
millisecond when a prior quote remained active.

Both seeded runs observed one USDT private tie and **zero** eligible
fill-read comparisons. The second logged `unstable_order` at book capture.
This is an expected exclusion. Neither run demonstrates the candidate
was responsible for keeping a quote. The seeded write p95 exceeded
250 ms on both sides. Different host contention, only one fill per side
per run and different stimuli prevent attributing a speedup to either
switch. Keep the performance and rollout gates open.

### Demo defaults verification

With both overrides absent, six wallet cases and one service registration
case failed before the defaults changed. The rerun passed 2,646 tests,
including Live exclusions and explicit overrides. The offline
`quote-timing-fill` run `164546-801d08` used local manifest
`sha256:6034a06f2b2661ea620ee68eff8e4f3d856aa1bdc8d3f19028ca88de96334349`
without forcing either switch. It recorded one tie, 24 complete batches,
two verified replacements and no pending or unmatched sends. It recorded
zero fill-read reviews, so the controlled wallet cases remain the evidence
for the changed retention decision. No Cloud Run revision was changed.

## Demo 00651 Spot coverage

**The conditional 99% target passed for Spot BTC-USDT in all three windows.**
On 2027-01-01 Cloud Run routed 100% of Demo traffic to
`hummingbot-demo-00651-26g` at the time of inspection. The observed owner
revision matched. The first two windows are the earliest non-overlapping
full windows from the archived five-minute snapshots after that owner
appeared. The third comes from the later status check in the same session.
There is no continuous capture between the second and third windows.

| Time on Jan 1 (UTC+7) | Eligible two-sided / eligible (s) | Conditional | Two-sided (s) / full window | Conservative | Eligibility unknown (s) | Observation unknown (s) | BUY / SELL fills |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 16:55:25–17:25:25 | 1,693.347 / 1,694.284 | 99.94% | 1,788.835 / 99.38% | 94.07% | 105.716 | 7.152 | 1 / 0 |
| 17:25:39–17:55:39 | 1,717.435 / 1,720.120 | 99.84% | 1,795.315 / 99.74% | 95.41% | 79.880 | 1.815 | 0 / 3 |
| 22:31:53–23:01:53 | 1,715.510 / 1,719.057 | 99.79% | 1,788.578 / 99.37% | 95.31% | 80.943 | 4.809 | 23 / 5 |

Each admin Spot coverage snapshot had `full_window=true`,
`measurement_ready=true`, 1,800 elapsed seconds and zero restricted seconds.
The per-minute buckets, including partial minutes at both ends, sum to the
reported durations. Ratios use unrounded values. Fill counts use the Spot
fills endpoint and the exact window bounds. Unknown eligibility and unknown
observation time measure different things and should not be added together.

At 17:13:20 one sample recorded `recovery.halted=true` and no working
orders at the transition from step 225 to 226. The next sample at 17:13:50
reported running with ten orders per side. The interval between samples
does not establish the duration or cause of that flag. The coverage result
does not certify uninterrupted operation.

In the last window 3.547 eligible seconds lacked two-sided coverage.
Cloud Logging recorded 545 wallet rechecks and 16 level withdrawal requests
marked `collateral_unverified` across three events. The fill-read comparison
counter stayed at zero in the observed rechecks. The different fill mixes
and lack of a matched reference leave the effect of the new defaults,
wallet cost, replacement latency and handoff continuity unqualified.

## 2027-01-01 follow-up on revision `00651-26g`

Replaying 645 archived submission batches linked 41 Spot replacements.
Times below start at local receipt of the fill and include waits. Each
replacement contributes a sample, so a batch with three fills can contribute
three observations of one checkpoint.

| Side | Samples | Receipt to OPEN p50 / p95 (ms) | Shutdown account ready to checkpoint start p95 (ms) | Checkpoint start to commit p95 (ms) |
| --- | ---: | ---: | ---: | ---: |
| BUY | 28 | 465 / 1,031 | 148 | 231 |
| SELL | 13 | 584 / 2,336 | 98 | 71 |

- At 11:12:57 UTC three BUY fills took 616–703 ms from receipt through
  the same checkpoint. About 147–148 ms elapsed between account readiness
  and persistence. The persistence interval was 231 ms, including work
  outside SQL. Prior logs do not distinguish prefetch, writer wait and plan
  preparation. New traces split these intervals when both endpoints exist.
- At 11:00:15 UTC one SELL took 2,336 ms from receipt to OPEN. Its checkpoint
  took 43 ms. The subsequent 1,757 ms to the first proposal included 673 ms
  of observed pending confirmation, 295 ms of unavailable market price and
  91 ms of unavailable balance. Gaps between samples remain unclassified.
  This trace cannot establish which executor held a slot.
- In the later 22:31–23:01 UTC+7 window, 533 of 545 wallet rechecks were
  `wallet_signed_conflict`, 11 were `wallet_signed_dispute` and only one
  was a private tie. That tie recorded `unstable_order`. Elapsed monitoring
  time alone cannot provide a matched KEEP comparison.

The local writer replay had one retired full fill awaiting handoff and
two other candidates. Both BUY and SELL now use both available slots,
up from one. An absent tracker without a completed fill still occupies
one slot. The filled level remains occupied until durable release. The
PostgreSQL replay guard and checkpoint baseline now use one SELECT
instead of two for batches of 1, 6 and 101. A previously applied hold
still blocks replay when the checkpoint is missing.

For a single connector lifetime, compare changes in `wallet_fill_reads_total`
(published confirmation reads), `wallet_fill_books_total` (those with a
verified book) and `wallet_fill_reviews_total` (subsequent KEEP comparisons).
A book does not imply a comparison. `wallet_fill_read_result` describes
the last confirmation read and `wallet_book_cause` describes the current
snapshot. A normal GET can replace that snapshot. Never subtract counters
across process or connector restarts.

### Local candidate based on `86e16f65c`

- Passed 5,354 focused tests, 85 PostgreSQL checkpoint and handoff cases,
  15 PostgreSQL wallet cases and 2,048 seeded OKX lifecycle replays.
- The offline `quote-timing-fill` scenario passed on amd64 image
  `sha256:71d917554823c858b57c2191d62761a985afbeb64de6c645ed8abbd30763e118`.
  The run used seed 20270101, ladder depths 1–10, no pause between
  stimuli and both Demo defaults. The complete 24-batch submission
  window had two verified replacements, zero pending submissions and
  zero sends without OPEN. One BUY took 128 ms from receipt to OPEN,
  one SELL 90 ms. Writer waits were 8–20 ms and persistence took 18–25 ms.
- At the USDT tie, two confirmation reads had published, zero books
  qualified and zero fill reviews ran. The last read reported
  `tracked_execution`. A tracked OPEN order already carried execution
  evidence, so its original unfilled amount could not support the proof.
  The earlier Demo trace only reports `unstable_order` and cannot establish
  that the same condition occurred there.

This synthetic run verifies attribution, not a latency improvement on
Cloud Run. Preserve the existing release gates and compare matched windows
after deployment. The two replacements cannot establish a steady-state p95.

## 2027-01-02 local tracker timing replay

The recorder could commit the full trade before the tracker retired its
OPEN order. A signed balance request starting in that interval lost the
entire peer book to `tracked_execution`. The Demo candidate remembers the
unfilled peers for one exact retirement. The public balance snapshot still
has no signed book. KEEP requires the cached FILLED order, the original
trade receipts and ACK, a cleared fill fence and exactly the expected
tracker generation. The window ends at the original fill deadline, even
when the private tie arrives later.

### Paired controller decisions

Ran the same [controlled replay](../../test/hummingbot/strategy_v2/controllers/test_spot_wallet_evidence.py)
against the modules at `9edede7a6` and the working tree. Each row covers
BUY and SELL on BTC-USDT with the outflow limit enabled and LIFE-USDT
with it disabled. Each run starts with three levels per side. One order
fills completely. Two subsequent USDT frames disagree on the allocation
at the same currency timestamp. Five funded peers remain.

| Tracker removal | Cases | Stop proposals before | Stop proposals after | Signed GETs before / after |
| --- | ---: | ---: | ---: | ---: |
| Before GET | 4 | 0 | 0 | 4 / 4 |
| During GET | 4 | 20 | 0 | 4 / 4 |
| After GET, before review | 4 | 20 | 0 | 4 / 4 |

These counts measure controller proposals. No venue cancellations were
measured in this replay. Neither version proposed a new order. The
128-case regression matrix also checks insufficient USDT, missing
receipts, a second fill, tracker churn, expiry, ownership changes and
exclusion of Live. With insufficient USDT only the remaining BUYs were
selected for withdrawal.

### Reading the counters

`wallet_fill_handoffs_total` counts provisional books awaiting terminal
proof at publication. These reads report `pending_retirement` and are
excluded from `wallet_fill_books_total`. A later KEEP review increments
`wallet_fill_reviews_total` independently. A provisional book can expire
or be invalidated without any review. A read that finishes at or after
the handoff deadline reports `expired_retirement`.

### Offline Docker check

Both linux/amd64 images passed `quote-timing-fill` with the Demo defaults,
seed 20270101, depths 1–10 and no pause. The loopback registry manifests were
`sha256:c4f4cfcf5f7ef407baaa16ef477ee087ec9394376661a0141c966e8aa9a4c44e`
for the reference and
`sha256:6282edbc81cbea58e983b2eb12bd7e10fb2118d0d5390904588bb6c0edaee947`
for the final local candidate.

| Observation | Reference | Candidate |
| --- | ---: | ---: |
| Complete submission batches | 26 | 28 |
| Verified replacements | 2 | 2 |
| Confirmation reads | 2 | 2 |
| Last confirmation result | `tracked_execution` | `pending_retirement` |
| Books verified at publication | 0 | 0 |
| Fill KEEP reviews | 0 | 0 |
| Single BUY receipt to OPEN (ms) | 406.316 | 208.642 |
| Single SELL receipt to OPEN (ms) | 145.634 | 146.048 |
| BUY proposal to write p95 (ms) | 87.102 | 111.062 |
| SELL proposal to write p95 (ms) | 95.472 | 129.125 |

Both runs had complete diagnostic windows, no pending or failed submissions,
and no sends without OPEN. The candidate counted two provisional handoffs.
Its replacements opened at 17:43:25.634 and 17:43:25.966 UTC on January 1.
The private tie followed at 17:43:26.204 UTC, after the book changed.
Neither run exercised a positive KEEP review. The candidate shared the host
with regression tests. Proposal-to-write p95 increased on both sides and
each run sampled just one replacement per side. These observations cannot
establish a latency improvement, a reduction in GETs or a Demo coverage gain.

Local regression checks passed across 5,510 focused tests, 2,048 seeded
lifecycle replays and 164 PostgreSQL tests covering runtime writes, fill
handoff and pending cancellations. The final 128-case matrix includes four
additional insufficient-USDT cases and overlaps the focused run.
