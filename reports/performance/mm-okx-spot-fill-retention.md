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
