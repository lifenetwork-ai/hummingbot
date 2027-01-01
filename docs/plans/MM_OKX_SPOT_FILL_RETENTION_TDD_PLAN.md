# OKX Spot quote retention during fill confirmation — implementation plan and checklist

2027-01-01 · Demo Spot coverage verified on `00651-26g`, release qualification open · Code reviewed at `a0d967533` · Demo baseline `00649-ndt`

**Goal.** Preserve funded, acknowledged Spot orders when a wallet update
arrives just after a fill confirmation. Reduce the time to restore a missing
side while preserving the existing rules for sending, canceling and recording
orders. Start with one managed OKX Spot pair in USDT and derive the base
asset and lot size from the pair and trading rules.

This follows the [wallet admission plan](MM_OKX_WALLET_ADMISSION_TDD_PLAN.md).
Keep its open release checks. The [earlier replay](../../reports/performance/mm-okx-wallet-admission-evidence.md#2026-12-31--late-wallet-valuations-during-a-fill-on-demo-00647-hwj)
covered a private update **during** a disputed read. The first case here is
a private timestamp tie **after** a clean read that consumed a fill check.
See [local results](../../reports/performance/mm-okx-spot-fill-retention.md).
Both [Demo Spot checks](../cloudrun.md#okx-demo-spot-order-checks) now default
to enabled. For the reference run set `MM_SPOT_FILL_RETENTION_MODE=shadow`
and `MM_SPOT_EARLY_STOP_CHECK=off` explicitly. Live decisions are unchanged.
A checked local replay does not qualify a deployment. Record new measurements under
`reports/performance/` with the image digest, workload and exclusions.

## Baseline and limits of the evidence

- [x] Correlate Cloud Run warnings, completed submissions, order history and
  minute coverage for BTC-USDT on 2027-01-01, 12:01–14:11 UTC+7.
- [x] Run a local characterization with two read histories and five private
  update patterns. All ten cases reproduce the current behavior. The test
  uses a synthetic prior fill request. Phase 1 adds a real executor replay.

| Interval (UTC+7) | Wallet recheck warnings | Fill events in replacement diagnostics | Collateral withdrawals (episodes / levels) | Observed seconds missing a side | Eligibility unknown (s) |
| --- | ---: | ---: | ---: | ---: | ---: |
| 12:01–14:11 | 2,466 | 154 | 15 / 139 | 27.55 | 370.80 |
| 13:24–13:33 | 350 | 57 | 6 / 75 | 11.61 | 57.22 |
| 13:41–14:11 | 535 | 3 | 0 / 0 | 0.67 | 82.89 |

The last two rows are different workloads within the first. Count actual
signed GETs separately. Eligibility and working orders can overlap. The 139
levels map to 123 canceled orders, five completed orders and 11 levels without
a confirmed identity. The data cannot establish how many were safe to keep.

At 13:32:43.364 a SELL fill arrived. After 111 ms a USDT `wallet_private_tie`
reported `resting_book_missing`. Another 46 ms later the controller requested 20 stops
with `signed_evidence_changed`. Ten BUYs and nine SELLs were canceled and one
SELL completed. The logs lack the exact reason the book was unavailable.

Across 91 BUY and 63 SELL replacements, fill receipt to durable OPEN p95 was
938 ms and 1,368 ms respectively, including retries. The slowest SELL took
2,141 ms, including 780 ms waiting for account evidence, 64 ms writing the
checkpoint and 557 ms between proposals. Four of ten replacements over one
second needed another proposal. Two met a stopping executor and two lacked
verified balances. Reader queue time was at most 4 ms in the 15 withdrawals.

## Decision boundaries

| Stage | Owner and required behavior |
| --- | --- |
| Start a signed read | [OKX exchange](../../hummingbot/connector/exchange/okx/okx_exchange.py) moves queued confirmations into the current read. [Account polling](../../hummingbot/connector/okx_account_poll.py) currently declines a stable book during this batch. Preserve that public contract. |
| Publish observations | [WalletEvidence](../../hummingbot/connector/okx_account_observations.py) merges signed and private rows. Retain the original clocks, intervening reductions and evidence of what this exact read covered. |
| Verify fills and obligations | [Entry fill guard](../../hummingbot/core/entry_fill_guard.py), [balance verifier](../../hummingbot/core/balance_verifier.py) and [order guard](../../hummingbot/core/order_submission_guard.py) own fill coverage, account scope, reservations, inventory and fees. Reuse their rules and existing ledger. |
| Keep a working order | [Spot wallet policy](../../hummingbot/core/spot_wallet_policy.py) checks the individual order after aggregate cover. A failure before this step can currently withdraw the entire ladder. |
| Rebuild and dispatch | [LIFE controller](../../controllers/market_making/life_mm.py) schedules work. [Admission](../../hummingbot/strategy_v2/utils/mm_admission.py) and [ownership](../../hummingbot/core/bot_ownership.py) independently revalidate new risk. |

**Safety rules for all phases**

- New evidence can only support KEEP of an unchanged, acknowledged, unfilled
  maker order. It grants no authority for sizing, dispatch, public depth,
  valuation, fill settlement, reservation release or Recovery. Leave shared
  wallets, Perpetual, CLOSE, uncertain orders and restored orders on the
  existing paths. Stop, mandatory cancellation and stricter policy always win.
- Bound the new proof by the earliest applicable deadline, including 300 ms
  from the first dispute and one second from signed read start. Never reset a
  deadline on another frame, retry or wake. Do not combine independent holds.
- No new ledger, schema, synchronous SQL, polling stream or higher rate limit.
  Keep comparison data in memory, scoped to the read and current ladder.
  Rebuild decisions after every await. Discard temporary proof on restart,
  owner loss, session switch, account change or conflicting evidence.

## Phase 1 — Reproduce and identify the missing proof (P0)

- [x] **Red.** Extend [wallet evidence tests](../../test/hummingbot/strategy_v2/controllers/test_spot_wallet_evidence.py)
  using `acknowledged_book(monkeypatch, full_ladder=True)` and a controlled clock. Run
  each case below both with a stable book and with a prior SELL confirmation
  queued 1 ms before GET. Start with ten BUYs and ten SELLs. Keep all other
  order terms identical.
- [x] Use the fixture clock as origin. Return signed account time +110 ms.
  For the tie, deliver USDT envelopes at +220 and +315 ms with currency time
  +210 ms, unchanged principal and different available/frozen amounts.
  Evaluate 46 ms after the second receipt. For the confirmation control,
  publish a covering GET before evaluation. Drive receipt and venue clocks
  separately. Assert exact executor IDs, reservations and zero new sends.

Use the helper's original cash principals. The following synthetic tuples
give `(availBal, availEq, eq, frozenBal)` as exact decimals. Keep the base
row at `(998, 998, 1000, 2)`. Start USDT at `(9900, 9899, 9990, 90)` and
use that allocation in the first private row. Send `(9800, 9799, 9991, 180)`
in the second, or `(0, 0, 9991, 9980)` in the short-quote control.
For the signed-time case omit the first private row and retain the signed
currency time. A duplicate changes only the envelope time.

| Fixture | Current stops with stable book / fill read | Expected stops after sufficient proof |
| --- | --- | --- |
| Identical WS repeat | 0 / 0 | 0 |
| Private allocation change at signed currency time | 0 / 0 | 0 |
| Two different private allocations at the later currency time | 0 / 20 | 0 |
| Same tie, then timely signed confirmation | 0 / 0 | 0 |
| Same tie, zero available USDT and independently funded base | 10 BUY / 20 | 10 BUY |

- [x] Reproduce with a real tracked BUY and SELL fill separately, fees,
  executor shutdown and checkpoint publication. Test both a completed
  confirmation and a still-pending one. A synthetic queue entry alone cannot
  justify retaining orders. Preserve the six existing delivery permutations
  in [resting cover tests](../../test/hummingbot/strategy_v2/controllers/test_spot_resting_cover.py).
- [x] **Green for diagnostics only.** Record bounded causes at book capture,
  signed publication and KEEP denial. Separate a fill read, queued fill,
  pending cancel, missing ACK, unstable tracker, missing mark, changed scope,
  short collateral and expired proof. Preserve the trigger and each order's
  actual withdrawal reason in [diagnostics](../../hummingbot/core/engine_diagnostics.py)
  and the [log allowlist](../../hummingbot/logger/service_logging.py).
  Join by process, owner generation, session, read version and opaque order
  references. Exclude raw wallet values, order IDs and credentials.

**Exit.** Explain the first failing check in the replay, prove identical
trading decisions with instrumentation enabled and retain the failing KEEP
assertion for Phase 2. Record any Demo case that still lacks a causal trace.

## Phase 2 — Retain funded orders after a completed fill read (P0)

- [x] **Red.** Show that clearing `_reading_fill_checks` in `finally` also
  happens on failure. Test timeout, cancellation, stale response, one missing
  currency, an equal timestamp with GET started before receipt, and a fill
  requeued under the same key during I/O. None may grant the new proof.
- [x] **Green.** Factor the existing book checks into one pure evaluation.
  If the consumed fill batch is the *only* obstacle to capturing the book,
  retain an immutable candidate for this GET. Include account binding, owner,
  session, generation, tracker generation, exact client and venue identities,
  side, pair, price, amount, ACK evidence and consumed confirmation keys.
  Preserve the existing `spot_wallet_book()` and `BalanceSnapshot.spot_book`
  results for all consumers.
- [x] At publication, require a clean accepted response and verify each key
  against both currency rows of that read using the existing fill rules.
  Preserve exact read-start ordering. Recheck the book and binding after I/O.
  Reject changed terms, missing peers, later fills and incomplete checks.
  An outstanding handoff cannot authorize KEEP. Bind the candidate to the
  published snapshot. Never reconstruct the pre-read book from later data.
- [x] Reproduce a full execution still tracked as OPEN at GET start. In
  Demo Spot only, preserve a provisional peer set across exactly one
  removal. Require the original committed trades, cached terminal proof,
  current owner, unchanged peer ACKs and the original 300 ms deadline.
  Count pending removals separately from verified books at publication.
- [x] At the subsequent private tie, narrow the available cash floor with
  every relevant observation. Recheck the same book, ACKs and current
  obligations before deciding. Include fees, pending debits and inventory
  headroom exactly once. A lower intermediate amount must survive a return
  to the original amount. Unverified proceeds cannot fund either side.
- [x] Compare reference and candidate **before** `spot_retention_proof` can
  raise `SpotRetentionDenied`. Use the same immutable inputs and compare
  retained IDs, withdrawal causes and expiry. Calling the same downstream
  `blocker()` twice cannot catch a missing proof. Keep the reference in
  control in shadow mode. Comparison must have bounded cost and no side effects.

**Exit.** The candidate passes the funded and short-quote cases in Phase 1
while the reference still reproduces the original stops. Unknown obligations
preserve the reference denial. No change to
SEND, SIZE, mark acceptance, order sweeps, public depth waits or the number
of signed reads on identical inputs.

## Phase 3 — Handle bursts and intervening updates (P1)

- [x] **Red.** Replay a second fill before, during and after GET, including
  same-side bursts, alternating sides, partial fills, late fills after cancel,
  duplicate receipts, WS disconnect and reordered REST. Test a principal
  change, an intermediate debit, insufficient fees, lost ACK, missing
  identity, owner handoff, Stop and a change to a shared account.
- [x] **Green.** Keep consumed, explicitly resolved and newly queued checks
  distinct across the serial reader and `EntryFillEvidence`. A later request
  remains pending until its own evidence is sufficient. Coalesce compatible
  checks only within their original scope and deadline. Preserve mandatory
  retries and order-status sweeps. Never infer settlement from an empty queue.
- [x] Reuse `spot_fill_handoff` for the exact proved fill set. Keep a pending
  order out of the eligible peer set while charging its entire known debit.
  Recompute per-side coverage from all outstanding obligations before
  applying per-order policy. If a new fill invalidates Phase 2, fall back to
  existing verification and wait for fresh proof. Do not combine independent
  snapshots or extend one-sided handoff rules to a mixed unresolved batch.
- [x] Exercise ACK loss and allocation changes before and after the original
  deadline, including one tick on either side. Parameterize BUY and SELL,
  one through ten levels and inventory skew. Keep shared Spot/Perpetual decisions,
  restart, Recovery and terminal reservations unchanged.
- [x] Cross-check enabled and disabled outflow on a non-BTC USDT pair with a different lot.

**Exit.** Equivalent evidence under each delivery order produces equivalent
decisions at the same verification point. A new debit, missing evidence or
expiry can only narrow permission until fresh proof arrives. No additional
poll per level, duplicate debit, early release or lost waiter.

## Phase 4 — Restore a missing side without obsolete proposals (P1)

- [x] **Red.** Reproduce the slow SELL sequence and its BUY mirror with
  explicit barriers. Stop an executor after proposal, change the wallet
  during writer wait, then deliver confirmation. Distinguish an already
  obsolete proposal from a valid proposal invalidated after queueing.
- [x] Reject stale executor identity and scope before waiting or joining the
  intent writer. Keep the normal authorizations after queueing and before send.
- [x] **Green.** Reuse controller progress events and `SpotRequotePacing`.
  On release, reevaluate the affected level against the current session,
  executor lifecycle, occupied ticks, inventory and policy. Drop obsolete
  work before enqueue. Keep the existing pre-intent and final dispatch checks
  for changes during awaits. No new wait after final authorization.
- [x] Exercise a missing side with one or ten peers, simultaneous fill
  replacements, a second dispute and recent cancel pressure. Preserve
  first-pair priority, fill ordering and fairness across sides. Avoid
  wakeup loops and starvation of deeper levels. Verify with the
  [submission window](../../test/hummingbot/strategy_v2/controllers/test_spot_submission_window.py)
  and [cancel pressure](../../test/hummingbot/strategy_v2/controllers/test_spot_cancel_pressure.py) suites.

**Exit.** In deterministic races an already stopped executor never queues
another intent. Later invalidation follows the durable unsent or uncertain
path as appropriate. Report first restored side, last level OPEN, retries,
cancel wait and signed GETs together to detect displaced latency.

### 2027-01-01 local follow-up

- [x] Replay the slow BUY batch and SELL handoff. Separate prefetch, writer
  wait and planning from the guarded write. Check duplicate rejection with
  and without a checkpoint and assert one baseline query for 1, 6 and 101 holds.
- [x] Exercise both sides with a retired full fill and a missing tracker
  without fill evidence. Keep the filled level occupied until release.
- [x] Distinguish published reads, verified books and KEEP reviews. Capture
  the latest rejection at the seeded private tie in the
  [offline run](../../reports/performance/mm-okx-spot-fill-retention.md#local-candidate-based-on-86e16f65c).
  No promotion credit for a run with zero qualifying books.

## Phase 5 — Qualify and roll out (P0 release gate)

- [x] Compare the [local tracker timing replay](../../reports/performance/mm-okx-spot-fill-retention.md#2027-01-02-local-tracker-timing-replay)
  with `9edede7a6` for both sides of BTC-USDT and LIFE-USDT. Separate
  controller stop proposals from confirmed venue cancellations.
- [x] Detect gaps at both boundaries against independent sequence bounds,
  deduplicate exact batches and count unresolved sends, fills and failed submits.
- [x] **Red.** Add a seeded burst of fills followed by tied private rows
  to the [offline timing scenario](../../test/e2e/offline/scenarios/mm_quote_timing.py).
  Simulate missing and duplicated diagnostic batches, incomplete exports,
  a proposal without OPEN and an order canceled during replacement. The
  [timing report](../../test/e2e/offline/quote_timing.py) must expose
  unpaired events and incomplete windows even at the start or end.
- [x] Follow the paginated diagnostic export from startup and reject gaps, restarts or a truncated prefix.
- [x] Match opaque withdrawal references against the independent ledger and
  durable terminal status. Track sends missing an OPEN across session changes.
- [x] **Green.** Stream diagnostics from before the first stimulus through
  settlement. Check sequence bounds and drop counters per process. Join
  withdrawal requests to independent venue history and durable outcomes.
  Separate first and final proposals, failed attempts, unresolved fills and
  actual loss of the last working order. Never subtract clocks across owners.
- [x] Run focused tests after each phase, the stable partitions and Cloud Run regression locally.
- [x] Verify all three timing scenarios on the final local runtime image.
  Report the candidate comparison count separately from stream completeness.
- [x] Cover all 3,086 local PostgreSQL cases across the initial and resumed runs.
  Check distinct node IDs, including the failed test and interrupted cases.
- [x] Exercise all 44 offline E2E scenarios locally across the two image builds.
  Repeat shard 1 in full after the startup-latency failure.
- [ ] On one clean candidate run all stable CI partitions, Cloud Run regression,
  four isolated PostgreSQL shards and three offline E2E shards against one
  built image. For release rehearse upgrade and rollback with an unsharded
  `all` run against a distinct compatible previous image.
- [ ] Run three paired probes alternating reference and candidate order,
  then the [full load and faults](../life-mm-load-tests.md). Match workload,
  resources and seeds. Include lost ACK, SQL timeout, restart, ownership
  loss, recovery, both market modes and profile rollover. Report loop lag,
  CPU, memory, SQL and connection waits alongside exchange load.
- [ ] Deploy diagnostics and observe both decisions with the reference
  controlling Demo. Resolve every unexplained divergence and dropped
  comparison. Then qualify the KEEP change and the rebuild change in
  separate reversible revisions. Select the candidate only at the KEEP
  decision boundary for the proved Spot scope. Fall back to the reference
  on unsupported input. Verify image, traffic and active owner after each
  handoff. Leave Live unchanged.
- [x] **Spot Demo coverage on 00651-26g.** Verify the ≥ 99% conditional
  two-sided target for BTC-USDT in complete, non-overlapping 30-minute
  windows with `measurement_ready=true`. The [three measured windows](../../reports/performance/mm-okx-spot-fill-retention.md#demo-00651-spot-coverage)
  reached 99.94%, 99.84% and 99.79%. Cross-revision continuity, unknown time
  and handoff performance still require matched evidence.
- [ ] Compare complete, non-overlapping 30-minute Demo windows with
  `measurement_ready` on each revision. Match pair, profile, depth, fill
  density and side mix, outflow utilization and switches. Include busy
  periods and quiet controls. Missing matched traffic, incomplete streams
  or sparse samples leave the relevant claim open.

### Acceptance and rollback

Record all attempts and the healthy subset separately, with count, p50,
p95, p99 and maximum for each side. Use the existing
[runtime measures](MM_OKX_RUNTIME_OPTIMIZATION_TDD_PLAN.md#acceptance-measures).
Keep identical eligibility and timeout definitions across runs.

| Decision | Required evidence |
| --- | --- |
| Safety | Zero unauthorized or duplicate sends, double financial effects, unsupported releases or retention past deadline. No change to Stop, risk limits or recovery outcomes. |
| Retention | Zero avoidable stops in the fully proved replay. Fewer confirmed collateral-related cancellations per 100 fills **and** per 1,000 OPENs on matched busy workloads. Report unmatched IDs and complete-side losses separately. |
| Latency | Healthy fill to durable OPEN p95 ≤ 1 s and p99 ≤ 2 s. Proposal to first HTTP write p95 ≤ 250 ms and p99 ≤ 500 ms. First eligible dispatch ≤ 500 ms after local release. Explain every gap over 5 s. |
| Continuity | Conditional eligible two-sided coverage ≥ 99%. Report actual two-sided seconds, conservative coverage, restricted, eligible and unknown seconds. No increase in unknown time or regression in handoff and full-depth recovery. |
| Cost | Compare actual signed GETs per minute and per fill, wallet blocks per 1,000 submits, dispute time, retries and queue latency. Require no regression. Keep the parent plan's cost reduction gate open until reads and blocks both improve. |

Roll back immediately on a safety mismatch. Pause promotion on incomplete
evidence or a missed performance target. Keep a known-good image for each
phase. Revert the affected revision through the existing owner handoff,
discard process-local proofs, confirm one owner and reconcile durable orders,
fills and holds before resuming. Never clear a reservation or edit the
database to complete a rollout.

### Verification commands

From the compiled checkout, use the
[focused wallet and PostgreSQL suites](MM_OKX_WALLET_ADMISSION_TDD_PLAN.md#local-verification-commands)
and the [full CI commands](MM_OKX_RUNTIME_OPTIMIZATION_TDD_PLAN.md#5-verification-and-release-checklist).
Confirm current partitions against the [workflow](../../.github/workflows/workflow.yml).
The extra timing scenarios run after building the candidate image.

```sh
set -e
python -m pytest -q \
  test/hummingbot/strategy_v2/controllers/test_spot_wallet_evidence.py \
  test/hummingbot/strategy_v2/controllers/test_spot_resting_cover.py \
  test/hummingbot/strategy_v2/controllers/test_spot_wallet_retention.py \
  test/hummingbot/strategy_v2/controllers/test_spot_recheck.py \
  test/hummingbot/strategy_v2/controllers/test_spot_submission_window.py \
  test/hummingbot/strategy_v2/controllers/test_spot_cancel_pressure.py
make test-okx-replay
for scenario in quote-timing quote-timing-spaced quote-timing-fill; do
  python scripts/test_e2e_offline.py --image hummingbot-cloudrun:local \
    --trading-env demo --scenario "$scenario"
done
```
