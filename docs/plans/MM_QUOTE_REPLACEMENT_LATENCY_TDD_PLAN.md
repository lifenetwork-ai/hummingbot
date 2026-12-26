# MM quote replacement latency

Scope: optimize the verified revision110 path without changing caps, fee-inclusive
breakeven, terminal proof, native financial commits or quote qualification.
Existing Demo runs and failed quote windows retain their original scope.

**Evidence review · 2026-12-24.** Six deployment, observation and API
tasks below have supporting records. A completed observation can still
fail its target. The [latest Demo window](../../reports/performance/mm-okx-runtime-evidence.md#demo-spot-window-on-00575-qsh)
measured 99.49% conditional eligible coverage and 83.01% conservative
eligible coverage. Neither replaces the historical two-second classifier.

## Revision 292 latency plan for 2026-11-25

The user-visible outcomes are time to replenish a filled level, time without a
working quote on either eligible side during a switch, and time to publish the
requested ladder. Record three separate clocks for these outcomes. A working
quote requires native order evidence. A controller reporting ready can precede
the first working quote.

| Observed on Demo revision `00292-rwk` | Evidence and scope |
| --- | --- |
| 12.68 s from fill to replacement OPEN | Earlier Spot SELL episode around 14:07 ICT. Two guard-recovery intervals occurred before the viable proposal. |
| 60.74 s from Random step change to running | At 15:30 ICT, switching sideways to follow_market. Across about 48.5 s, Spot and Perpetual order-book clients each logged 43 public Demo WS handshake errors with HTTP 502. The actual interval without a working quote and the reason each connection needed to open remain to be measured. |
| About 10.9 s from inconsistent own depth to Spot ready | Separate episode at 15:32 ICT. Public depth and the private view of own orders disagreed. The warm-guard change is local. |
| 1.71 s for a complete submit span | Slowest detailed sample in the 15:07–15:37 ICT window. Another order in the burst waited 906 ms for the recorder, including 405 ms across four OPEN ACK grants and 396 ms across eleven final authority grants. |

### Proposed targets

| Interval | Initial engineering target |
| --- | --- |
| Fill received to replacement OPEN on the same eligible Spot side and level, with healthy dependencies | p95 ≤ 1 s and p99 ≤ 2 s |
| Loss of the last working quote on an eligible side to first working quote on that side during a healthy profile change | ≤ 2 s per side on the cutovers reviewed. A side that retains coverage has zero gap. Also report time to restore every eligible level. |
| A level's proposal ready to first HTTP dispatch, across bursts of up to ten levels per side | p95 ≤ 250 ms and p99 ≤ 500 ms. Report first and last dispatch for each burst and time to the last durable OPEN. |
| All required data and safety checks valid again after an outage to first eligible proposal dispatched | ≤ 500 ms locally. Report first successful connection, first usable book, full qualification and first durable OPEN separately. |

These budgets are proposed acceptance criteria. Preserve the end-to-end totals,
including outages and risk holds. Publish the healthy cohort alongside them.
Flag every gap over 5 s with its timeline, outstanding prerequisite and affected
levels. Count unfinished or ambiguously linked replacements explicitly.

### Execution order

1. **Capture the full timeline on the current path.** Extend the existing bounded
   diagnostics in `hummingbot/core/engine_diagnostics.py`. The current slow
   replacement warning requires a Spot SELL to reach OPEN and a slow interval
   between its first proposal and submit. Cover BUY and SELL, waits before the
   first proposal, HTTP/ACK waits, and work still outstanding. Join by session,
   step, market, side, level and native identities. Use a monotonic clock within
   each process. Label venue timestamps and any sampled bounds. Keep aggregates
   over ordinary completions as well as bounded slow traces. Include the
   number of dropped, superseded and unlinked samples. Exercise each missing
   case with a deterministic clock and confirm collection adds no synchronous
   database write on the submit path.
2. **Qualify the pending warm-guard fix first.** Replay a fill that reaches the
   tracker before the public book catches up, then reverse delivery order.
   Verify the warm strict guard closes immediately and accepts two strictly
   newer qualifying public books. Tracker-only changes and replayed book
   timestamps must leave it closed. Exercise cold start, stale/empty/own-only
   books, reconnect and price deviation with their normal recovery rules. Run
   the native quote replay and packaged `quote-guards` and `rolling-refresh`.
   Measure second qualified update to proposal. If a sleeping controller
   accounts for the residual, test a coalesced wake while that guard is
   recovering, retaining its periodic freshness check.
3. **Run the Random handoff and feed work in parallel with guard qualification.**
   Instrument `hummingbot/cli/service.py` and `hummingbot/cli/profile_switch.py`
   at next-target selection, dependency acquisition, promotion decision,
   old-order drain, stream reuse/reconnect and new generation readiness. Random
   currently starts preparing at most 10 s before expiry. Only a promoted
   preparation can select the path that retains market data. Reproduce a late
   preparation on an otherwise healthy feed and a separate 50 s public Demo
   handshake outage. Measure which connections and reference pairs each profile
   actually needs, including retained-exposure valuation. Use that evidence to
   select the warmup lead, preserve the selected target across handoff, retain
   compatible healthy public feeds across a late preparation, and start guard
   sampling as soon as its inputs qualify. Scope reuse by environment, market,
   pair and current credentials where applicable. Give each failed subscription
   one bounded reconnect loop with jitter if duplicate work is reproduced.
   Verify quick detection when connectivity returns. The old generation may
   quote only while authorized. Stop, expiry, a changed owner or account, and
   unresolved orders must still fence the handoff. Run packaged
   `startup-latency`, `until-stopped` and `shutdown-proof`, including a
   spot-only case with and without genuine perpetual data dependencies.
4. **Reduce the shared recorder wait under a real burst.** Replay one order,
   then 10 BUY plus 10 SELL with the deployed batching settings and real
   PostgreSQL. Inject a controlled database round-trip delay and overlap
   receipts, OPEN ACKs, late fills and a terminal update. Compare queue time,
   SQL/flush/commit time inside each grant, pool checkout, and HTTP time on
   the same workload. Inspect `hummingbot/core/bot_ownership.py` and
   `hummingbot/connector/markets_recorder.py`. Shorten the longest measured
   ACK or per-order authority work first. A pool change needs measured checkout
   contention. Use the existing submission-stage, send-priority and send-gate
   PostgreSQL tests. Stop between siblings, owner loss, cancellation, unknown
   COMMIT and restart must retain durable intent, reservations and exactly-once
   financial application. For an uncertain send, verify zero automatic resends.
   Compare first/last dispatch and last OPEN so prioritizing one level cannot
   hide slower completion of the ladder.
5. **Qualify each change independently.** Compare baseline and candidate images
   with the same resources, profiles, market replay and fault schedule. Run the
   full CI suite on the release candidate. Observe one active Demo revision per
   window, beginning with 30 minutes, and extend across at least ten healthy
   cutovers. Report count, maximum and unfinished cases per cohort. Require at
   least 100 completed samples for a p95 and 1,000 for a p99 before using them
   to qualify a target. With fewer cutovers report each one. Check the existing
   99% two-sided quote gate with its unchanged classifier. A duplicate send,
   lost fill, stale-generation send, spurious HALT or regression in quote
   coverage blocks promotion. Revert the offending change and retain the failed
   window for comparison. Measure the 502 replay separately from healthy handoffs.

### Local implementation and replay

- The warm strict guard resumes after two distinct, newer, qualified public
  books when a previously ready market briefly disagrees with its tracked
  orders. The tests exercise a private-only correction, duplicate public
  timestamp, cold start, stale book and deviation.
- Random prepares up to 20 seconds before expiry, bounded by half of the step.
  Guard sampling overlaps the other preparations. A matching pending preview
  retains its selected profile and provider as the old generation drains.
  Concurrent Stop, control-version change and account mutation force the
  ordinary cleanup path. Packaged guarded Switch measured a 576 ms gap from
  final old terminal evidence to first new venue order. With new public
  WebSocket handshakes returning HTTP 502 and existing sockets still connected,
  another run measured 198 ms for BUY and 209 ms for SELL. The simulator saw
  only the explicit failing handshake probe. Both transitions retained
  Perpetual valuation under a Spot-only profile.
- Diagnostics keep bounded fill, proposal, dispatch and OPEN milestones by
  Spot side and level. A warning also shows samples still waiting for proposal,
  dispatch or OPEN. The aggregate retains the latest 1,024 completions per
  side and counts expired, superseded, evicted and unlinked observations.
- With ten private OPEN events already queued, real PostgreSQL tests reduce
  their commits from two to one, including a queued transport receipt. A
  fresh 10 BUY plus 10 SELL run with 3 ms added per SQL statement had 146
  statements at either ACK limit. The paired runs took 1,168 and 1,177 ms
  through the last OPEN with limits eight and ten respectively. The mixed
  burst remains outside the planned dispatch budget.
- Packaged Demo-image overlays passed `quote-guards`, `rolling-refresh`,
  `profile-switch`, `startup-latency`, `until-stopped`, `shutdown-proof` and
  `feed-recovery`. The latter forced two HTTP 502 responses after closing
  public sockets. No quote was sent while the reference was stale. All eight
  quotes returned 2.05 s after enabling handshakes, on the same process.
  The local stable backend run passed 12,177 tests. The targeted PostgreSQL
  regression passed 86 tests, and the paired 20-order benchmark was also
  verified against both ACK limits.
  The 50-second outage replay and connected Demo measurements remain open.

## Intent contention cooldown and readiness evidence — local 2026-11-18

- [x] Reproduce four unit and four real PostgreSQL failures before changing
  admission: proven unsent contention escapes to executor failure/retry rather
  than waiting. Preserve the narrower confirmed-prewrite-rollback classifier.
- [x] Wait on the same native identity across the shared 500 ms cooldown,
  outside the admission slot. Recheck owner/session/native state/price/risk on
  resumption; retain final-send priority and task cancellation/draining.
- [x] Prove eight native waiters share the cooldown, leave callbacks running,
  produce no order-failure events and send eight distinct IDs exactly once.
  Stop, tracker retirement and a changed quote reject before durable admission.
- [x] Bound continuing contention warnings and report admission recovery. Keep
  ambiguous COMMIT, post-fence write/rollback failure and ownership loss fatal.
- [x] RED/GREEN real local HTTP tests distinguish engine-proxy timeout,
  connection loss, invalid response and engine-not-ready. Add API source header
  and bounded failure/recovery diagnostics; retain readiness 503 and its 300 ms
  deadline. The historical empty-JSON 503 remains unattributed.
- [x] Run focused executor/health regressions, real PostgreSQL lifecycle tests
  and network-at-COMMIT fault tests. Counts and receipts are recorded in the
  [connected incident report](../../reports/demo/cloudrun-inventory-skew-percent-20261118.md).
- [x] Deploy the cooldown and health diagnostics and verify the immutable image.
  [Revision 174](../../reports/demo/cloudrun-inventory-skew-percent-20261118.md#revision-174-observation-and-later-status--19-november-follow-up)
  served `5350c50fa` at 100% traffic. Every sampled readiness request
  returned 200 during its 22m40s observation. [Revision 575](../../reports/performance/mm-okx-runtime-evidence.md#demo-spot-window-on-00575-qsh)
  also returned the API source header. Capture source headers, body and
  heartbeat on any subsequent failure. The earlier 503 remains unexplained.
- [ ] Measure 30 minutes on one deployed image and run the release soak; keep
  two-sided quote qualification, breakeven fill handoff and latency follow-ups
  separate from absence of HALT. Do not change risk limits to manufacture a pass.

The regular Random window has16 Spot and57 perpetual missing-quote samples;
the conservative two-sided fractions are95.32%/92.65%. Twenty native replacement
pairs have median1.1915s and maximum5.508s between last fill and next venue
creation. Those timestamps do not identify a unique code bottleneck or prove
continuous quote downtime.

Code inspection finds an unconditional5s sleep inside order-executor shutdown,
plus its normal loop sleep. A cancel ACK can update the order during that wait
without waking the task. Managed closing quotes will use a coalescing wake event;
legacy executors retain their timing. Waking a loop grants no new order authority.

## Native quote pipeline follow-up — local 2026-11-16

- [x] Preserve154's classifier and failed95.07% result. Join all three SELL gaps
  to recorded order/fill timelines with opaque IDs. Recorded second-resolution
  timestamps and absent retained per-order phases cannot prove exact DB/ACK
  delays. Treat sampled pending states separately from a demonstrated defect.
- [x] Resolve the seven unknown samples: five startup frames without usable
  liquidity, one old-generation shutdown fence and one wait for the first
  drawdown report. Keep every sample unknown; do not reclassify startup as quotes.
- [x] Extend native composition through proposal, executor, actual OKX connector,
  REST/authentication, tracker ACK and `own_quotes`. Four BUY/SELL and account-
  ordering cases retain account/commit gates, observe no-working/pending states
  and one send while ACK is held, then regain two-sided observation after ACK.
- [x] RED three independent report-readiness defects: failed native hold commit
  re-publishes old action readiness; ordinary report/valuation failure leaves
  prior readiness set. Only successful native report publication may set it;
  failure clears readiness while retaining exposure data and normal retries.
- [x] Exercise real PostgreSQL errors after flush and before COMMIT: financial
  rows roll back, the failed-writer latch remains closed and listener/controller
  readiness cannot bypass it. No automatic latch reset or fresh send authority.
- [x] Frozen Cloud Run regression passes3849 tests +16 subtests;101 related
  disposable PostgreSQL tests and hooks pass. The focused7 native cases overlap
  the target. Runtime/test source hashes match the validated snapshot.
- [x] Commit and deploy the report-readiness correction. Git ancestry
  confirms `e9549a6cd` is in [revision 169](../../reports/demo/cloudrun-recorder-ack-recovery-20261117.md#revision169-five-order-api-recovery-completed)
  at `8036235c2`.
- [x] Observe an image containing the correction. The [revision 169 observation](../../reports/demo/cloudrun-recorder-ack-recovery-20261117.md#authorized-continuous-start30-minute-runtime-observation)
  recorded 39 Spot fills and a startup 503. It failed the strict health
  check and cannot attribute revision 154's waits or qualify 99% coverage.

Evidence: `build/quote-handoff-followup-20261116/`; see
[native follow-up](../../reports/performance/mm-quote-replacement-latency.md#native-quote-pipeline-follow-up--local-2026-11-16).

## Final send gate progress — local 2026-11-16

- [x] Correlate153's actual retained thread/stack evidence: the367.70 ms SQL is
  on a worker; five of ten in-window stall stacks explicitly enter send-journal
  work. Keep terminal writes, sampled gaps and missing INFO as separate limits.
- [x] RED four real PostgreSQL cases before editing runtime: journal read budget,
  health callback progress, Stop between final gates and queued cancellation.
  Share admission's cooperative loop turn at final authorization; keep network
  I/O outside that slot and freshly recheck guard/owner/session after the wait.
- [x] Reduce the journal transition to one conditional UPDATE/RETURNING while
  retaining validation, atomic rollback, physical ownership, commit-before-send
  and ambiguous-COMMIT protection. Account/cancel authority is unchanged.
- [x] RED two tracker-retirement false-HALT cases. Original-authorization controls
  reproduce the same pre-existing throttle race. Resolve only locally proven
  unsent identities via the native failure handler; retain unknown-send fences.
- [x] Keep direct-call queue tracking scoped to final authorization; a draft
  lifecycle RED catches retention of a long-lived service task. Native create
  tracking and transport counters retain their original lifetimes.
- [x] Paired fresh-ledger replay with3 ms injected per SQL retains eight sends/
  receipts,56→48 statements, health callback392–410→16–17 ms and heartbeat
  gap437–453→102–124 ms on final frozen source. One complete burst is slower;
  this qualifies callback fairness, not improved whole-burst throughput or
  Cloud quote performance. Earlier draft timings remain separately recorded.
- [x] Final source-frozen regression passes3842 tests +16 subtests;197
  disposable PostgreSQL cases pass (191 related +4 paired +2 original controls).
  Focused39 native lifecycle cases overlap the target. Hooks/hashes pass.
- [x] Commit/deploy7008a0d1f on154 at100% traffic with matching immutable digest
  and unchanged non-image spec. No environment or migration change required.
- [x] Complete the unchanged30-minute window:901 samples, quality pass,149
  recorded orders/17 Spot fills, no failed reads/restarts/ownership loss or
  in-window probe timeout. One temporary shutdown fence auto-clears; retain the
  separate startup probe. Final health200/running/no HALT/control90.
- [ ] Close99% quotes and residual startup/terminal latency:154 Spot95.07%
  conservative fails (193 two-sided/3 gaps/7 unknown); Perpetual has no eligible
  samples. Retain two loop-stall/recovery pairs and INFO limitations. These
  differently guarded windows are not a controlled performance comparison.

[154 verification](../../reports/performance/mm-quote-replacement-latency.md#revision154-deployment-verification--2026-11-16).

See [scope and receipts](../../reports/performance/mm-quote-replacement-latency.md#final-send-gate-progress--local-2026-11-16).

## Cold indicator preparation — local 2026-11-15

- [x] Correlate152's6816.68 ms controller cycle with the first probe window.
  Its children have already left the retained recent ring; no unique Cloud
  cause is proven. Reproduce synchronous first-use NATR import/calculation in
  fresh processes instead of treating warmed unit calls as a cold-start test.
- [x] RED five native preparation cases. Share one pure worker job for enabled
  volatility, await preparation within the existing startup budget and discard
  its synthetic result. Actual completed candles still supply every quote.
- [x] Preserve cancellation, current execution context and declared static/wait
  fallback. The draft pending-worker test catches a postponed freshness check;
  normal retries now poll without waiting and cannot create another worker.
  Revocation during preparation cannot reopen quotes after completion.
- [x] Add bounded reference/proposal/action/policy subspans and a preparation
  stage. The missing-subphase RED is retained. Async preparation elapsed time
  is distinguished from heartbeat stalls; no health threshold is changed.
- [x] The full source-frozen regression passes3830 tests +16 subtests;28
  disposable PostgreSQL cases pass. Final indicator/catalogue selection21
  passes (overlapping coverage). The pre-existing historical catalogue hash
  failure is reproduced on committed source and corrected only in its fixture;
  current2,500/5,000 policy remains independently hashed/session-pinned.
- [x] Fresh-process native controls retain identical NATR and native proposals:
  first-cycle273–542 ms becomes6.2–6.6 ms, sampled heartbeat gap278–546 ms becomes
  15–20 ms. Packaged pure-indicator smoke at2CPU/1GiB also preserves NATR;
  its686→127 ms heartbeat observation is not a full-service or Cloud acceptance.
- [x] Verify153/`9a73fae97` with matching immutable digest and unchanged spec;
  complete the unchanged30-minute cold-start/Random follow-up:901 samples,
  quality pass, same session/control90. Controller max17.71 ms; startup pure
  preparation max3.83 s is outside the hot cycle. No live mutation is performed.
- [ ] Close99% quotes and residual probes: Spot96.45% conservative fails;
  Perpetual has no eligible samples. Five probes recover in-window, three
  earlier. One sampled shutdown fence auto-clears; no restart/operator-required
  HALT. Keep SQL367.70 ms and pending-send gap samples for further correlation.
  See [153 verification](../../reports/performance/mm-quote-replacement-latency.md#revision153-deployment-verification--2026-11-16).

Evidence: `build/controller-cycle-followup-20261115/`; see
[scope and measurements](../../reports/performance/mm-quote-replacement-latency.md#cold-indicator-preparation--local-2026-11-15).

## Bounded checkpoint fill-read batching — local 2026-11-15

- [x] Follow the local blocking-write replay into the actual recorder. Do not
  move the ownership-lock connection or native financial writes into an
  unsynchronized worker. RED three real PostgreSQL query-budget failures:
  six orders read fills six times,101 orders101 times, and one executor with
  two held orders reads twice.
- [x] Batch fill reads in groups of at most eight, on the original transaction,
  with an independent1001-row sentinel on every member. Keep the one-order
  fast path, ordered proof consumption, exact amounts/original fees, identity
  and financial hashes, physical ownership checks, one commit and rollback.
  No proof cache survives this transaction.
- [x] Check compatibility against actual SQLite too. Keep the two failing
  candidate SQL syntax cases separate from the original PostgreSQL RED;
  nesting the limited members preserves both supported dialects.
- [x] Wire the local composition and fill-read tests into the existing Cloud Run
  regression target. Validate both the legal1000-fill boundary and1001-fill
  rejection, including a later chunk; a shared outer LIMIT must not hide or
  truncate another order's proof.
- [x] Validate216 native tests +5 subtests,62 related disposable PostgreSQL
  cases and hooks. The alternating six-order PostgreSQL replay with50 ms
  injected per fill-read round trip reduces six reads to one and median
  checkpoint duration391.42 ms to125.04 ms. These are scoped local injected
  measurements, not Cloud performance or a latency pass threshold.
- [x] Verify152/`caab218c1` at100% traffic, matching immutable artifact/revision
  digest and unchanged non-image spec. Same session/control90, policy and peaks;
  short GET smoke and recorded activity pass. A retained snapshot has28
  completed checkpoints/zero errors, max204.56 ms; no batch-size attribution.
- [ ] Complete the unchanged connected30-minute quote/performance target.
  The short152 check retains two recovered probes, one6.82 s controller cycle,
  one report-wait sample and a transient `/ready`503 near generation36→37.
  Health returns200, without observed restart/ownership loss or application
  exception. These observations do not establish a unique cause or a Cloud
  performance gain from batching.

This reduces repeated waits when several entries hand off together. It does
not remove an individually slow synchronous DB call or establish Cloud probe
causality. Qualification/results are recorded in the
[existing report](../../reports/performance/mm-quote-replacement-latency.md#bounded-checkpoint-fill-read-batching--local-2026-11-15).

## Offline composition replay without Cloud INFO — 2026-11-15

- [x] Reproduce representative fill/account, cancellation and financial-report
  waits through native LifeMM/PositionExecutor loops, the strategy action
  listener, account watcher and coalesced report publisher. Run both sides and
  account-before/after-fill orderings; hold cancellation ACK and deliver a late
  partial fill twice. Fake only external observations/persistence, not the
  native handoff/report decisions.
- [x] Verify failed hold persistence keeps the level reserved until the regular
  native report retry succeeds; revoked sessions cannot reopen from late cash
  updates. Preserve exact quantity/fees and no early replacement.
- [x] Inject a400 ms synchronous checkpoint delay within that composition:
  the actual watchdog records a loop stall with `strategy.reports` and
  `position.checkpoint` active, records recovery, and native proposal progress
  resumes only after the write returns. This is an injected cause, not proof
  of the reason for any particular Cloud probe.
- [x] All12 composition cases and the related native regression pass:130 tests
  total, hooks pass. The60 s test interval isolates event wakeups; the500 ms
  completion assertions are local test deadlines, not Cloud SLO measurements.
- [ ] Identify the actual causes of the remaining connected gaps/probes.
  No new production defect is established by this replay; the initial fixture
  failures (legacy configured-price flag/default controller ID) are not RED
  evidence of a runtime bug. The initial replay alone changes no runtime, risk
  limit, timeout or qualification classifier. The revision150 Spot95.43%/99% failure and unknowns
  remain; this work does not qualify submission/proposal ACK latency on Cloud.

Receipt: `build/local-quote-progress-20261115/native-junit.xml`; see
[local replay limits](../../reports/performance/mm-quote-replacement-latency.md#offline-composition-replay-without-cloud-info--2026-11-15).

## Revision146 submission/probe evidence follow-up

- [x] Review all18 retained gap samples and nearby recorded orders/fills. The
  busiest40 s contains27 BUY orders/24 BUY fills; pending tracker IDs and exact
  phase boundaries are absent in the old observations. Proximity does not prove
  one ACK delay. Preserve95.06%/all unknowns and the six probe warnings.
- [x] RED six evidence failures: SQL churn evicts short submission spans,
  admission/placement phases are absent, queued cancellation is not timed,
  a30 s warning budget suppresses a separate stall stack, and INFO/sink retry
  behavior is unqualified. Add a real watchdog/off-loop delivery check.
- [x] Retain hashed completed phases in a separate bounded ring; publish only
  from the watchdog, at most once per2 s. Use completion sequence rather than
  span ID so late-finishing parents survive; expose overflow and sink retry.
  Keep placement separate from Created publication and authority.
- [x] Preserve the first packaged result: both flows pass but the32-entry buffer
  loses22 timing records and each flow logs one probe warning. RED the complete
  eight-order/five-phase burst, then increase the fixed bound to64. Keep24 KB
  packets, no raw arguments/IDs and unchanged native financial/send gates.
- [x] Keep WARNING capture at30 s and add INFO samples for suppressed separate
  stalls at most once per5 s; do not change the300 ms supervisor limit or infer
  that every probe is now explained.
- [x] Final461 native checks plus9 subtests pass;25 distinct PostgreSQL cases
  pass, including actual native admission/ACK/owner and unknown-COMMIT paths.
  Re-run the two native PostgreSQL stage cases after the final buffer change.
  Swagger remains unchanged. Preserve the initial amd64-build selection error.
- [x] Final same-image shutdown/outflow qualification passes on config
  `81a1fb84711e`, manifest `17fdc66d925a`. All three changed runtime files match
  the packaged bytes. The enabled flow retains168 completed phase records with
  zero drops and packets<=19,733 bytes; the outflow flow checks the disabled path.
  Final flows retain9 WARNING total/no ERROR/probe transition. Preserve the
  initial32-entry drops/probes and do not infer a connected probe speedup.
- [x] Verify a complete connected `order_submission_stages` window via the
  [Demo admin stream](../cloudrun.md#demo-submission-timing-retention).
  [Demo 00584-kgs](../../reports/performance/mm-okx-runtime-evidence.md#connected-spot-window-on-00584-kgs)
  covered both boundaries of a 30-minute window on 2026-12-26. All 245
  in-window batches were continuous with zero drops. Matched 772 orders
  and 26 fills across 24 orders. The shared INFO exclusion remains in place.
- [x] Deploy147/`f3567186c`, verify immutable image/100% traffic and unchanged
  non-image settings. Inherited Spot drawdown stop is established on146 at
  09:12:45 ICT, before147 Ready09:19; DB hashes match with no unresolved work.
  Startup/live200, ready503, zero post-Ready orders/fills. No risk reset/change.
- [ ] Repeat unchanged connected qualification after operator review of the
  drawdown stop and timing availability. No 30-minute window is started while halted;
  no latency improvement, old timeout cause, perpetual or99% pass is established.
- [x] Observe source revision150/`3d59c383f` for30 minutes after policy approval:
  901 samples pass collection quality on one revision/session/control90;
  222 recorded orders/99 Spot fills and final native financial/binding hashes
  match. All health200, peaks/2,500–5,000 limits preserved, no ERROR/restart/
  ownership loss or operator-required HALT. Keep three transient Random shutdown
  fences and nine unknowns. Spot459/481=95.43% fails99%; Perpetual has no eligible
  two-sided sample. Five probes recover in-window; three pre-window remain
  separate. INFO retention and performance/quote acceptance stay open. See
  [the source deployment](../../reports/demo/cloudrun-drawdown-2500-5000.md#revision150-source-deployment-and-connected-follow-up).
- [x] Revalue stopped147 read-only using the native cold-start history/held
  report path and two fresh Demo book samples. At10:07:10 ICT, Spot drawdown
  1,477.60 exceeds1,000; Perpetual398.57/global1,323.52 remain below1,000/2,000.
  GET-only account/quantity/pending-order and audited Spot cash-delta checks pass;
  snapshots preserve financial hashes, risk peaks/policy and journal watermark.
  Native in-memory latch-only rearm replay stops again for the same Spot reason.
  At that read-only step no live rearm or new risk policy is selected. See [risk review](../../reports/demo/cloudrun-quote-replacement-acceptance.md#revision147-drawdown-revaluation-and-unchanged-policy-replay).
- [x] Apply the subsequent explicit2,500/controller/5,000/global Demo approval:
  native replay/binding and37 profile/drawdown tests pass; exclusive reviewed
  maintenance preserves peaks/all financial rows and appends audit315. Overlay
  only the YAML on147, restore149 and Start at control90. Thirteen short readbacks
  show all health200/no HALT,13 recorded orders/one Spot SELL fill. Venue GET
  confirms live SELL quotes on both markets; retain BUY size/inventory guards
  and one recovered startup probe. Source YAML carries the same approved limits.
  This is not a new30-minute quote/probe gate. See [maintenance](../../reports/demo/cloudrun-drawdown-2500-5000.md).
- [x] TDD the separate presentation bug: a valid breached drawdown checkpoint
  must retain `recovery_risk_stop` without being mislabeled checkpoint-invalid.
  Malformed checkpoints and every risk latch must still block recovery/reset.
  Four native/HTTP and two PostgreSQL RED failures reproduce the false invalid
  label. The local correction checks the actual invalid-checkpoint reason;
  142 native and34 PostgreSQL checks pass, including durable reset rejection
  with unchanged peaks/latch/audit. Swagger is unchanged; hooks pass. This
  correction is local and not part of the deployed150 observation.
- [x] Deploy151/`4b302019a`: immutable revision/artifact digest and100% traffic
  match, with unchanged non-image settings and preserved session/control90,
  peaks/2,500–5,000 limits. Native financial/binding hashes, live OpenAPI and
  healthy recovery API smoke pass.91 short samples retain runtime/identity,
  49 recorded orders/14 Spot fills follow Ready and final health200/no HALT.
  Retain four recovered probes and the separate150 expired-order rejection;
  this is not a new quote/performance pass. See [verification](../../reports/demo/cloudrun-drawdown-2500-5000.md#revision151-recovery-label-deployment-verification).

Evidence: `build/quote-gap146-followup-20261115/`.

## Revision145 status/probe follow-up

- [x] Retain the failed connected window: 9 gaps (4 executor-activity,
  4 submission-pending, 1 proposal-confirmation), 7 unknown and one status-read
  timeout. The available history does not prove one per-order ACK bottleneck.
- [x] RED four status cases against the original handler; bound the authenticated
  handler to 5 s across queue/primary worker/optional recovery lookup. Return
  qualified 503, retain physical worker capacity and skip expired queued work.
- [x] Separate queue/run timing, safe server request ID and hashed optional
  client correlation. Opt-in collector retains header/body phase and reviewed
  numeric Server-Timing without changing the 10 s sampling budget/classifier.
- [x] RED real PostgreSQL pre-ping visibility; add opt-in `db.ping` timing while
  preserving native validation, reconnects and owner/write fences. A real
  response-loss proxy confirms bounded status response, live API and retained
  physical work without losing the independent owner.
- [x] Complete final native/PostgreSQL and same-image packaged regression:
  1,524 native checks, final30 HTTP checks and63 distinct selected PostgreSQL
  cases pass. Same-image shutdown/Spot-outflow flows preserve fills/fees,
  duplicate handling and owner handoff.155 completed pings are positively
  observed; finite logs retain seven WARNING/no ERROR/probe transition.
  Preserve setup failures and the corrected RED; update only the old tracked-
  order fixture, not its runtime gate. Swagger check passes.
- [x] Deploy146/`3e0392607` at100% traffic with unchanged env/resources and
  complete901 samples on one revision/session. Collection quality passes;
  all status/liquidity reads200 and final health/checkpoint hashes match.
  Header queue/run/server-ID timing and native pre-ping spans are observed.
- [ ] Close the original timeout/probe/quote gates. Fast INFO is excluded by the
  project sink, so full retained server-log correlation is unverified; no5 s
  timeout occurs. Six in-window probes remain (two with limited synchronous
  overlap), no ERROR/restart/ownership loss. Spot95.06% fails99%;5 unknowns include
  one temporary shutdown fence. Perpetual has no confirmed eligible sample.
  No guard is widened. See [revision146 evidence](../../reports/demo/cloudrun-quote-replacement-acceptance.md#revision146-status-timing-and-native-pre-ping-observation).

Evidence: `build/status-probe-followup-20261115/` and
`build/status-probe-postdeploy-20261115-080255/`.

## Checks

- [x] RED: cancel ACK during the5s wait must retire a managed CLOSE promptly,
  retaining all original and late partial fills. Include ACK-before-wait,
  both hedge directions, duplicate/unrelated events and cancellation cleanup.
- [x] GREEN: wake managed executor waits on relevant state changes; keep legacy
  waits and the indeterminate-outcome fence. Commit remains the capacity boundary.
- [x] Verify a completed order does not leave a managed loop sleeping; an ACK
  without financial commit cannot release the controller level.
- [x] Reproduce and remove the extra managed-controller scheduling wait after
  publication, with coalescing, no busy loop and no concurrent control cycles.
- [x] Add bounded stage timing to the existing opt-in offline activity collector
  for terminal callbacks, native checkpoint and subsequent quote processing.
- [x] Run focused executor/controller/financial tests and disposable PostgreSQL
  commit/rollback/recovery checks. Qualify the packaged candidate separately.
- [x] Review profile preparation and status/liquidity sampling delays using
  retained evidence. Preserve the shutdown fence and unknown-as-failure rule.
- [x] Deploy the earlier correction and repeat connected quote qualification.
  Revision111/112 windows retain their failures; deployment is not a99% pass.

## Revision144 fill-to-replacement follow-up

- [x] Inspect the nine Spot gaps: five executor-activity and four submission
  waits, with seven clustered within one minute. Nearby creations/fills do not
  identify a unique per-order ACK delay; preserve the failed 93.70% result.
  Perpetual BUY is inventory-limited while SELL quotes work; retain its caps,
  fee-inclusive breakeven policy and unqualified two-sided result.
- [x] RED on disposable PostgreSQL: the ordinary single-executor held transfer
  autoflushes pending financial writes during metadata/fill validation. Five
  new cases fail before changing runtime, including existing/new executor rows
  and invalid fee/fill identity/missing-order proofs. Rollback already protects
  correctness; the unnecessary guarded flushes consume synchronous loop time.
- [x] Group the single transfer's writes after validation, preserving exact
  fill/fee coverage, per-order bounds, physical-owner fences and final COMMIT.
- [x] Run native handoff/controller/publication regression and PostgreSQL
  rollback, ownership-loss, replay and cost-basis tests; measure SQL/flush cost
  with the previous schedule as control. Native 860 tests +5 subtests pass;
  149 PostgreSQL cases pass, then a corrected 24-case held suite closes one
  benchmark setup failure (150 distinct selected cases). Seven measured pairs
  show SQL 23→20/flushes 4→2 and component median 28.91→25.37 ms; this is not
  whole-MM latency evidence. Keep the initial setup failure and RED artifacts.
- [x] Complete same-candidate packaged shutdown and Spot-outflow qualification
  on `9af647729fb0`: delayed terminal proof, exact fills/fees, duplicate receipts,
  clean restart and revision handoff pass. Finite-flow logs retain seven WARNING
  entries with no ERROR/probe timeout. This is not full release qualification.
- [x] Deploy on145/`f5f181e92` and collect the unchanged 30-minute window:
  897 samples, 187 recorded orders/76 Spot fills, matching checkpoints and no
  restart/ownership loss. Quality FAIL after one status-read timeout; Spot95.74%
  fails99% with9 gaps/7 unknown. Preserve the descriptive result, not a pass.
- [ ] Resolve the quality/read timeout, ordinary quote gaps/profile unknowns
  and four residual probes with scoped evidence. Perpetual remains unqualified;
  final quote withdrawal is `reference_deviation` above the configured2% guard.
  Do not reset HALT or widen guards to obtain an acceptance result. See
  [revision145](../../reports/demo/cloudrun-quote-replacement-acceptance.md#revision145-single-held-checkpoint-deployment-and-observation).
- [x] Preserve the separate 03:18:23 ICT readback: generation175 running/no HALT,
  health200, Spot2 BUY/2 SELL and Perpetual0 BUY/2 SELL, unchanged control88/88.
  No guard/control mutation is used; the failed window remains failed.

Evidence: `build/quote-gap144-followup-20261115/`; see
[the local scope](../../reports/performance/mm-quote-replacement-latency.md#revision144-single-held-transfer-follow-up--local-2026-11-15).

## Local probe callback fairness — 2026-11-15

- [x] Reconstruct the retained local303.954ms timeout. Two heartbeat values are
  386.608ms apart; supervisor1.043s includes the next poll, not a continuous
  engine freeze. Keep the original warning and its limited causal evidence.
- [x] RED on native OKX/real PostgreSQL: eight ready create tasks delay a queued
  callback until eight synchronous admissions finish. No single300ms SQL is
  established. The paired same-DB replay records callback wait941→52ms with
  the same2ms SQL injection; timing is not a Cloud latency assertion.
- [x] Share an owner admission slot across connectors and yield one loop turn
  before synchronous admission. Preserve task scope, fresh owner/risk checks,
  intent/financial COMMIT and the separate final send gate. Release before HTTP.
- [x] Register queued tasks for shutdown; cover canceled waiters, guard changes,
  admission errors, transport concurrency and Stop between native admissions.
  Reject retired/untracked native identities before writing an intent.
- [x] Qualify the final candidate:958 native +9 subtests,222 PostgreSQL tests
  and three same-image packaged shutdown-proof, Spot outflow and managed
  Disconnect visibility flows pass. No ERROR/probe timeout is logged in these
  finite flows; the historical warning stays retained.
- [x] Check total MM burst progress too: two fresh-ledger controls pass with
  272 SQL each, callback wait978→38ms and all-eight completion1569→1594ms.
  The single total is1.6% higher; do not call it a throughput improvement or
  replace the connected quote acceptance window with callback timing.
- [x] Deploy and repeat unchanged connected30-minute observation on144/4fa9ef95c:
  901 samples/quality pass,230 recorded orders/102 Spot fills, matching final
  checkpoints and three successful profile shutdowns. No in-window ERROR/
  restart/ownership loss; final running/control88/88/health200.
- [ ] Close remaining gates: Spot93.70% fails99%(9gaps/6unknown), perpetual
  has no confirmed eligible two-sided samples/new fills, and one300.798ms probe
  timeout remains without a unique blocking cause. Retain the invalid first
  Mac-sleep attempt and all historical failures. See
  [revision144](../../reports/demo/cloudrun-quote-replacement-acceptance.md#revision144-guarded-admission-deployment-and-observation).

Evidence: `build/probe-admission-followup-20261115/`; see
[the exact local timeline and scope](../../reports/demo/cloudrun-quote-replacement-acceptance.md#probe-callback-fairness--local-follow-up-2026-11-15).

## Revision142 intent/ACK persistence follow-up

- [x] Correlate the15 missing Spot samples, including three consecutive pending
  BUY observations, with retained native history/spans. Multiple order pairs
  progress during that episode; aggregate samples cannot identify one4s ACK.
  Retain the original gaps, unknowns and failed95.32% result.
- [x] RED ordinary intent/Created paths on real PostgreSQL: both perform four
  flushes instead of two. Group independent metadata/history lookups only;
  preserve cleanup audit fencing, fresh admission reads and final COMMIT.
- [x] Cover owner loss after flush, commit failure, terminal/uncertain duplicate
  ACKs and an unadmitted sibling tracker. Economic history and snapshot roll
  back together; a stale/uncertain outcome never gains send authority.
- [x] Alternate predecessor/candidate flush schedules on the same DB and assert
  two fewer owner reads/SQL statements per stage. Record wall timing separately.
- [x] Add bounded hashed-ID intent/Created timing and verify the real recorder's
  successful/error stages, without exporting raw IDs, SQL or exception text.
- [x] Native929 +9 subtests and217 disposable PostgreSQL regressions pass,
  including creation rollback/precedence, cleanup and unknown-COMMIT cases.
- [x] Qualify shutdown-proof with diagnostics on and Spot outflow on the same
  immutable local candidate. Both pass with existing deadlines and economic
  assertions; completed stages are positively observed. Keep the final local
  probe timeout303.954ms/recovered1.043s, without restart/HALT, as open evidence.
- [x] Deploy the coalescing fix on143 and observe it together with admission
  fairness on144. The repeated901-sample window passes quality, not the quote
  target; DB stage versus transport/probe attribution remains separate.
  Unknown-as-failure and financial/risk/ownership gates are unchanged.

Evidence: `build/quote-gap142-followup-20261114/`; see
[the local acceptance scope](../../reports/demo/cloudrun-quote-replacement-acceptance.md#revision142-intentack-db-follow-up--local).

## Revision138 probe correlation and startup history

- [x] Inspect the deployed revision138 diagnostics. One initial probe wait
  contains a cold import stack; three sampled profile startups stop inside
  projected executor-history `fetchmany`. Separate physical-owner/COMMIT waits
  remain visible. These are multiple blocking paths, not one established cause
  of every client timeout.
- [x] Replay the prepatch TradingCore initializer with the corrected blocked-read
  fixture: loop progress, cancellation draining, malformed-history publication
  and recorder replacement fail. Move only the streamed history reduction to a
  worker; construct strategy/native objects on their loop after the read.
- [x] Retain projected batches, native Decimal row order and exact close counts.
  Close the reader on invalid rows/transport failure and drain it on repeated
  cancellation. Recheck recorder, persistence and controller scope before use;
  the existing owner/control/credential fence still precedes clock admission.
- [x] Run the Cloud Run regression and disposable PostgreSQL history tests.
  The packaged continuous Random/cold restart/overlapping-owner-handoff/Stop
  scenario passes. This is local qualification, not a deployed probe result.
- [x] Finish the unchanged 30-minute revision138 window:901 samples/quality pass,
  one probe timeout with direct history-fetch stack overlap, zero ERROR/restart.
  Keep quote gate failed (Spot95.24%, perpetual no confirmed eligible samples),
  all8 unknown samples/market and three transient shutdown fences.
- [x] Deploy the startup-history correction and compare a fresh window on one
  immutable image. Revision139/`6cb7e7f56`:901 samples/quality pass,161 recorded
  orders/39 Spot fills, zero ERROR/restart/probe timeout in the exact window and
  no sampled main-thread history-fetch recurrence. Final checkpoints match.
- [ ] Close the remaining quote/probe causes: Spot96.51% still fails99%; perpetual
  has no confirmed eligible two-sided samples. A separate startup probe timeout
  and sampled physical writer/ownership/flush/point-read waits remain. Do not
  raise thresholds or treat sampled absence as proof of zero loop delay.

Evidence: `build/probe-correlation-20261114-1338/`; the existing
[latency report](../../reports/performance/mm-quote-replacement-latency.md)
records the correction and its limits.

## Revision139 cash-observation progress follow-up

- [x] Correlate all six Spot missing-quote samples and five unknown samples with
  bounded native order details and retained diagnostics. Two full-entry reports
  precede the required fresh cash observations; other samples include pending
  submissions/ACKs, guard transitions and financial DB waits. No single cause
  is established for all six. Keep every original failed/unknown sample.
- [x] RED/GREEN the later-account path using the native Spot connector,
  PositionExecutor, StrategyV2Base report publisher and existing controller cash
  coverage predicate. A coalescing balance event requests one report when both
  assets cover a current full fill; unchanged native commit/controller handoff
  still owns capacity. No polling or direct quote submission is added.
- [x] RED/GREEN repeated account updates after the same covered fill; do not
  turn a balance stream into a periodic reporter. Reject invalid/stale cash,
  retired scope, revoked admission, report failures and late updates after Stop.
- [x] Qualify the deduplicated candidate:3,757 native tests +16 subtests, hooks
  and two packaged E2Es on one immutable manifest pass. Spot outflow preserves
  committed fills/original fees and no local retry; continuous Random rollover,
  overlapping-owner handoff, cold restart and Stop retain session/control and
  four exact fills. These are scoped regression checks, not a latency A/B.
- [x] Verify current perpetual CLOSE payload hashes against saved submission
  attempts and receipts. LONG0.0498 has two working SELL CLOSE quotes; there is
  no opening-SHORT fallback. Fee-inclusive closing math and native fee-readiness
  are recorded separately from an independent current exchange fee read.
- [x] Deploy this follow-up and repeat the unchanged30-minute quote window.
  Revision140/`53f21fa38`:901 samples/quality pass,204 recorded orders/65 Spot
  fills, no in-window ERROR/restart and matching final checkpoints. This does
  not establish exact ACK latency or a controlled latency improvement.
- [ ] Close the remaining quote/probe/shutdown gates. Spot97.68% still fails99%,
  with5 gaps/6 unknown and8 probe timeouts. A separate pre-window8s shutdown
  deadline causes one engine restart before automatic resumed quotes; retain
  that incident. Perpetual has no new fill or confirmed eligible two-sided
  sample. Keep caps, fee policy and unknown-as-failure unchanged. See
  [revision140](../../reports/demo/cloudrun-quote-replacement-acceptance.md#revision140-cash-progress-deployment-and-observation).

Evidence: `build/quote-gap139-review-20261114-1515/`; see the
[correlation and limits](../../reports/demo/cloudrun-quote-replacement-acceptance.md#revision139-cash-progress-correlation-and-local-correction).

## Revision140 shutdown/probe follow-up

- [x] Reproduce duplicate status/fill reads across owner cleanup and Spot cashflow
  proof with real PostgreSQL/native connector parsing. A controlled1.25s/request
  clock exhausts the unchanged8s budget before the fix.
- [x] Share the stronger existing status/full-paginated-fills/status proof within
  a phase; retain fresh post-checkpoint readback, current owner/account/order,
  original fees, future-fill reservations and the3-request concurrency bound.
- [x] Use full-service fault RED to catch cancel ACK/local tracker lag. Add native
  `OPEN`, `PARTIALLY_FILLED`, `PENDING_CANCEL`, `CANCELED` cases; venue proof is
  mandatory regardless of local state. Reject late fills/changed terms/binding
  or owner loss, including changes during the native terminal callback.
- [x] Remove the extra cash-update report after the controller already queued
  handoff. Preserve regular-clock retry and all financial/capacity boundaries.
- [x] Retain completed shutdown stage timings for the current root and completed
  slow spans in existing recovery diagnostics. Test bounded/redacted payloads,
  SQL churn and throttled periodic logs. No causal claim for all8 probe waits.
- [x] Qualify final source:3,760 native +16 subtests,98 PostgreSQL and two packaged
  E2Es pass. The predecessor restarts under the slow-proof fault; the final image
  handles10 delayed requests at1.25s each with the same owner and exact fills/fees,
  then passes cold/overlapping handoff and Stop at2CPU/1GiB. Keep the first failed
  candidate and fixture failures as separate evidence.
- [x] Commit/deploy the qualified follow-up and repeat the unchanged connected
  30-minute quote/probe window. Revision141/`d56186f29` retains898 samples/quality
  pass,186 recorded orders/47 Spot fills, matching checkpoints and three
  completed profile shutdowns at1.588/1.404/1.521s without restart/ownership loss.
- [ ] Close remaining connected gates: Spot98.06% fails99% with6 gaps/8 unknown;
  perpetual remains unqualified. Retain5 probe timeouts, one delayed observation
  and7 ERROR entries for four shutdown-fenced BUY attempts/paired retry logs.
  TDD queued-versus-fresh retry and transport identity before changing generic
  safety-block behavior. Do not suppress ownership/unknown-effect protection.
  See [revision141](../../reports/demo/cloudrun-quote-replacement-acceptance.md#revision141-shutdown-proof-deployment-and-observation).

Evidence: `build/shutdown-proof-followup-20261114/`; see
[the full local correction](../../reports/demo/cloudrun-quote-replacement-acceptance.md#revision140-shutdown-proof-sharing-and-local-correction).

## Revision141 session-fence retry follow-up

- [x] Reproduce the shutdown-fenced entry burst with the native OKX connector,
  executor callbacks and disposable PostgreSQL. Both before-intent and
  after-throttle cuts produce12 local client IDs without a transport call.
- [x] Classify only an explicitly closed, same-config `shutdown_pending` fence
  with no reason/pending mutation as expected session closure. Different config,
  manual HALT, pending effects and lost ownership retain their safety errors.
- [x] Retire managed maker entries on typed session closure without spending an
  exchange retry. Preserve cached native partials/original fees, duplicate-event
  idempotence, both markets/sides, configured/legacy distinction and terminal
  proof. The real after-throttle unsent intent must become non-pending/terminal.
- [x] Run native and PostgreSQL regression, including ownership, ambiguous COMMIT,
  shutdown and driver deadlines. Audit the sampled SQL flush/pool pre-ping paths;
  retain required ping/financial commits and avoid an unproved probe-fix claim.
- [x] Complete packaged shutdown-proof/outflow regression on the same final
  candidate. Delayed proof retains owner/session and exact fills/fees; native
  outflow cap denial, funded SELLs, duplicate events and restart binding pass.
  The exact fenced-entry fault is reproduced in native connector/PG tests.
- [x] Deploy the correction and repeat the unchanged30-minute connected window.
  Revision142/`f61e6516c` retains901 samples/quality pass,270 recorded orders/
  141 Spot fills, matching checkpoints and three completed profile shutdowns.
  No in-window ERROR/restart/ownership loss; three probe timeouts remain.
- [ ] Close the remaining connected gates. Spot95.32% still fails99% with15
  gaps/6 unknown; one three-sample submission-pending episode spans4.037s.
  No submission-block event occurs, so positive connected qualification of the
  fixed branch stays open. Keep residual probe and perpetual gates and all
  historical revision141 failures. See
  [revision142](../../reports/demo/cloudrun-quote-replacement-acceptance.md#revision142-session-fence-deployment-and-observation).

Evidence: `build/session-shutdown-retry-20261114/`; see
[the local correction](../../reports/demo/cloudrun-quote-replacement-acceptance.md#revision141-session-fence-retry-correction--local).

## Additional incident found during connected observation

At04:28–04:30UTC on2026-11-12, revision110/owner483 is not trading:
`bootstrapping_recovery` waits on a Spot creation intent with a durable HTTP200,
matching client ID, empty venue order ID and `sCode=50037` receipt. The existing
classifier recognizes50036 only. Repeated51603 reads then remain inconclusive.
The startup retry path also fails to raise `operator_required` after five minutes.

- [x] RED four classifier/connector cases for50037, then GREEN for both50036/50037.
- [x] RED PostgreSQL replay and startup escalation; reject only exact saved
  receipts after current account/environment validation. Keep ambiguous receipts,
  local fills and acknowledged venue identities protected.
- [x] Resolve intent, saved tracker and runtime audit in one transaction;
  interruption rolls all three back. Native FAILED callback follows commit.
- [x] Verify a real successor owner resolves the receipt with no second POST and
  no financial/checkpoint change; ordinary51603 still pauses and requests review.
- [x] Startup and post-cancellation bootstrap waits use the same attention policy.
  Operator presentation requests support without inventing a HALT or reset button.
- [x] Deploy the qualified changes and verify the existing blocked intent follows
  the native recovery path, then repeat connected quote qualification.

Do not mark this incident fixed on Cloud Run from local tests. No manual Cloud DB
update or trading Start has been issued in this follow-up.

## Local outcome

Main regression:3,483 tests plus16 subtests pass. All738 PostgreSQL tests pass;
the17-case expiry selection includes two additional final native-transport cases.
The final stopped-Start attention edge was RED before correction; its16 operator
and API tests pass. Pre-commit and whitespace checks pass.

The300-second diagnostic image probe passes its original budgets with300 matching
fills, four actual closing fills across both hedge legs and verified managed-key
cleanup. Four matched terminal→financial-commit→next-controller observations are
retained. The final image differs only in the operator presentation edge and
passes a real-network simulator lost-ACK E2E: recovery2.97s, same owner, no duplicate
submission, quotes restored. This is scoped local acceptance, not a full new soak
or a connected quote-target pass. See the
[evidence record](../../reports/performance/mm-quote-replacement-latency.md).

## Connected revision111 and post-only follow-up

The50037 intent is resolved automatically with exactly one runtime audit; bot
control84 continues on owner484. The completed901-sample regular Random window
is quality-valid but fails99%: Spot93.46%, perpetual87.89%. The original classifier
and all unknown/guard categories are retained. No incident HALT reset or owner
restart occurs; transient profile-shutdown fences remain failing observations.
See [connected acceptance](../../reports/demo/cloudrun-quote-replacement-acceptance.md).

- [x] Prove native cancelSource31 and nineteen same-price attempts by one CLOSE
  executor; separate this from an unknown submission or a financial mismatch.
- [x] RED four live-cancel cases, then retire managed maker CLOSE through native
  terminal/financial application rather than replay its prepared price.
- [x] Verify partial/zero fills, both sides, duplicate/foreign events and the
  unmanaged path. Native3,491+16, PostgreSQL35 and both packaged hedge cases pass.
  The old image fails; its failed run is retained. No proof or risk guard is relaxed.
- [x] Deploy this additional local correction and repeat connected qualification.
  Revision112 confirms269 CLOSE orders from269 executors and five native
  post-only cancellations followed by new executors/prices. No manual reset.
- [ ] Close the unchanged99% target: the new901-sample window still fails
  Spot86.84%/perpetual94.74%, with35 probe timeout transitions. The timeout values
  are deadline-censored; cached report progress around15/18 overlapping probes
  is scoped evidence, not uninterrupted ticks. Preserve the two shutdown-fence
  samples as unknown and retain bounded timing/stack capture as follow-up.

Three event-clock timestamps exceed the manual verifier's one-second allowance;
retained native snapshots still match the actual execution times. Keep that
separate limitation visible without rewriting history or widening the tolerance.

## Follow-up: production diagnostics and terminal publication

Keep revision112's connected results intact. The following work is local until
a separately verified artifact is deployed; no Cloud policy or trading mutation
is part of this implementation.

- [x] RED native executor completion/cancellation without another engine tick:
  terminal financial application must precede controller publication. Include
  partial fills, rollback/retry, duplicate bursts, stale session and shutdown.
- [x] Coalesce managed terminal notifications on the existing strategy loop,
  using its unchanged native report/checkpoint path. No extra order authority,
  independent financial writer, report polling loop or clock acceleration. The
  one-shot50ms notification window batches adjacent ACKs; a regular report
  consumes any queued notification. Callback context excludes retired order and
  cleanup authority, including a RED/green inheritance test.
- [x] Add opt-in bounded engine heartbeat/stage/SQL diagnostics on one monotonic
  clock, with sanitized stack summaries. Capture neither locals, SQL/parameters,
  credentials nor raw arguments. Rate-limit WARNING evidence independently of
  the project's missing INFO; telemetry failure must not alter trading results.
- [x] Verify real loop stalls, task cancellation, SQL exceptions, retention,
  log budgets, disabled overhead and complete hook/task/thread teardown.
- [x] Run native regression, PostgreSQL terminal/financial tests and packaged
  LONG/SHORT replacement cases. Preserve all failed evidence and scope limits.
- [x] Deploy the candidate with diagnostics explicitly enabled and retain actual
  bounded timing/stack packets. Revision116 confirms SQL hooks are attached;
  initial stacks include startup import and synchronous SQL receipt persistence.
- [x] Deploy the verified drained-fence successor correction. Revision117 clears
  the old fence on control84 and returns to quotes again after its next scheduled
  profile change; no manual DB/reset operation. Retain3 unknown samples per market
  in the additional101-sample short observation, not a30-minute target pass.
- [ ] Investigate the original8-second cleanup timeout, remaining probe episodes
  and the broad-suite liquidity failure, then repeat the unchanged connected target.

Local qualification:3,523 tests plus16 subtests,62 related PostgreSQL tests and
both packaged hedge-leg scenarios pass. The final diagnostic image also passes
the unchanged300-second load budgets at2CPU/1GiB:300 matching fills, both-leg
closes and verified flat managed-key cleanup. This remains scoped offline
acceptance; see the [qualification record](../../reports/performance/mm-quote-replacement-latency.md#terminal-publication-and-production-diagnostics-follow-up).

## Shutdown/freshness follow-up

- [x] Capture freshness evidence at the API's exact read. Retain the original
  liquidity failure and the subsequent cold credential-status failure.
- [x] RED a delayed HTTP-server setup: snapshot/heartbeat6.0048s old correctly
  produces unavailable. Refresh fixture publications after setup using the DB
  clock; keep stale heartbeat, future timestamps and exact5s boundary coverage.
  This proves fixture fragility, not the unrecorded predicate in the first failure.
- [x] RED cross-connector proof starvation with eight tracked orders. Share the
  existing three read slots across connectors; retain fresh proof before/after
  checkpoint and cancel/drain siblings on any failed/canceled proof.
- [x] RED bounded shutdown-stage evidence and verify each waiting stage keeps
  the fence, including an actual8s deadline with eight tracked orders. Preserve
  deadline, financial, owner and risk checks; this is not a retroactive unique
  explanation of revision116's timeout.
- [x] Reproduce the regression-discovered executor ID collision by fixing the
  old five-digit nonce. New IDs use128-bit entropy with the same wire format;
  serialized/explicit historical IDs remain unchanged. Queue-bound assertions
  remain100, not an adjusted expectation for collisions.
- [x] Complete the unchanged30-minute baseline on deployed revision117:
  901 samples, quality pass, target fail (Spot98.36%, perpetual97.58%). Keep
  all unknowns/guards and the original classifier. No manual reset or Cloud write.
- [x] Finish final-image LONG/SHORT qualification, then commit the reviewed local
  changes and their exact evidence. The local image is not the Cloud117 artifact.
- [x] Deploy the qualified changes as revision118/1e5d15bda and repeat the
  unchanged connected window:897 samples, quality pass, target fail
  (Spot94.50%, perpetual94.03%). Retain all failed samples and the API latency tail.
- [ ] Meet the unchanged99% target after follow-up deployment. The original8s
  incident still has no retrospectively proved unique cause. See the
  [connected evidence](../../reports/demo/cloudrun-quote-replacement-acceptance.md#revision118-connected-window-and-position-poll-follow-up).

## Native position-poll scheduling follow-up

- [x] RED a full account poll whose history remains pending after positions
  completes. A later stale-position refresh must run before history completes.
- [x] Service a coalescing position event inside the existing native poll.
  Keep one sequential position reader; do not repeat history/status/balance
  reads for each position request or create another persistent poll worker.
- [x] Cover requests during an in-flight position read, burst coalescing,
  history/position failure and parent cancellation with complete child drain.
  Preserve native snapshot/WS-version proof and freshness/cap/financial rules.
- [x] Qualify3,541 native tests plus16 subtests and final-image LONG/SHORT
  packaged cases, including partial fills and cold restart. Scope and artifacts
  are in the [local follow-up record](../../reports/performance/mm-quote-replacement-latency.md#native-position-poll-scheduling-follow-up).
- [x] Deploy the poll correction as revision119/709700c70 and repeat901 samples:
  quality pass, unchanged quote target fail (Spot89.61%, perpetual87.59%). Retain
  two unavailable-position samples and all guard/unknown observations.

## Scoped absent-leg proof follow-up

- [x] RED: a LONG WS update during full REST preserves the newer LONG and must
  not discard independent proof that SHORT is absent. Cover the reverse direction.
- [x] Keep whole-pair REST/WS fencing and full-snapshot timestamps unchanged.
  Add per-leg absence evidence only for a complete successful scoped response,
  with exact instrument, CROSS/HEDGE, valid unique sides and finite fields.
- [x] Same-leg WS invalidates old/in-flight absence proof; net/unknown side
  invalidates both. Invalidate changed-leg metadata before WS parsing so a
  malformed/canceled event cannot reuse an old fresh observation; retain quantity.
  Positive REST presence clears old absence evidence. Stale,
  future, failed and incomplete evidence cannot borrow a fresh pair timestamp.
- [x] RED: invalid leg evidence must request a native refresh even when the pair
  timestamp is fresh. Validate cached venue evidence before skipping refresh,
  preserving the regular polling cadence and unchanged admission age limit.
- [x] Serialize native REST position callers, including cancellation/retry, so
  an older response cannot arrive last and renew obsolete proof.
- [x] Qualify21 new native cases,3,562 canonical tests plus16 subtests and exact
  final-image LONG/SHORT partial/cold-restart scenarios. The deployed window and
  new local artifact remain separate; see the
  [record](../../reports/demo/cloudrun-quote-replacement-acceptance.md#revision119-connected-window-and-per-leg-absence-proof).
- [x] Deploy scoped absence proof as revision120/847f38e1e; startup check passes.
- [ ] Repeat connected qualification after the independent startup-readiness
  HALT is resolved. Capture the exact failed predicate if position evidence fails.
  The [revision 127 window](../../reports/demo/cloudrun-quote-replacement-acceptance.md#revision127-terminal-read-and-startup-deployment)
  had zero eligible Perpetual samples. The latest window is Spot only.
- [ ] Resolve ordinary replacement gaps, profile-handoff unknowns and narrow
  shutdown proof margin without changing the original99% qualification rules.

## Connector readiness outage follow-up

- [x] Reproduce the revision120 failure: passive readiness consumes the ordinary
  reconciliation deadline and creates durable HALT before open-order reads.
- [x] Keep readiness outside that deadline, on native reconnect tasks, with no
  send authority. Preserve ownership checks and Stop/Switch cancellation.
- [x] Keep the30s post-readiness reconciliation/cancel deadline, prior HALT and
  all unresolved-order/intent/financial verification authoritative.
- [x] Test service startup/live200 versus ready503 during the wait and actual Stop;
  verify durable state against disposable PostgreSQL.
- [x] Deploy as revision121/e635f3da7. Stop/Check exposes the existing history
  limit; independent audited-prefix/native-journal verification permits delegated
  maintenance recovery with zero financial/risk changes, audit264. Normal Start
  succeeds at control86; retain the failed API receipt and short-check limits.
- [x] Implement and qualify locally reviewed checkpoint recovery above the lifetime
  order/fill caps, preserving financial/risk state. See
  [recovery follow-up](ADMIN_RECOVERY_API_TDD_PLAN.md#verified-checkpoint-history-follow-up--2026-11-13-local).
- [x] Verify revision122 deploys the recovery API follow-up, exact commit/digest
  and100% traffic. No new recovery request was issued to the running bot.
- [x] Exercise the API on a stopped technical incident. [Revision 169 Check and Reset](../../reports/demo/cloudrun-recorder-ack-recovery-20261117.md#revision169-five-order-api-recovery-completed)
  verified two 81-fill scans, repaired five zero-fill terminal orders
  and left the bot stopped with no HALT. The separate maintenance action
  on revision 121 is excluded.
- [x] Repeat the unchanged 30-minute quote gate after the [readiness outage](../../reports/demo/cloudrun-quote-replacement-acceptance.md#revision120-connector-readiness-outage).
  [Revision 127](../../reports/demo/cloudrun-quote-replacement-acceptance.md#revision127-terminal-read-and-startup-deployment)
  completed 901 samples on one revision and session. Spot failed at 90.12%
  and Perpetual had no eligible samples.


## Revision122 Spot terminal proof during profile handoff

- [x] Capture the10:31:48 local shutdown failure and one engine child restart,
  on the same revision/session/control86, as Random advances its600s profile step.
- [x] Read-only native/DB comparison: four BUYs before the incident have matching
  identity/terms; two are canceled without fills and two are fully filled. Their
  later native order/fill reads are complete. The original failing predicate was
  suppressed by the old guard, so these later reads do not establish its cause.
- [x] RED: full native execution plus committed recorder receipt still fails the
  terminal gate if a redundant REST read is unavailable.
- [x] Reuse exact committed native-fill proof for a fully filled BUY, preserving
  charges and checking account binding, owner and recorder health. Unknown,
  partial, uncommitted, expired or conflicting proof retains REST and all fences.
- [x] PostgreSQL handoff boundary, rollback and lost-owner tests; native exactness,
  fee/quantity/identity conflicts, stage diagnostics and redaction regressions.
- [x] Log the per-order proof stage and error type on failure transitions; expose
  a fixed scoped incident reason rather than only terminal-unavailable.
- [x] Deploy this follow-up and observe actual profile handoffs on one
  revision/session: revision124/`64e78147d`, generations68→69→70, two scheduled
  handoffs including one full600s interval after Spot BUY fills. No observed
  HALT, terminal-proof error or engine restart through04:53UTC. Seven probe
  timeouts self-recover; the unchanged30-minute quote gate stays open. See the
  [connected record](../../reports/demo/cloudrun-quote-replacement-acceptance.md#revision124-connected-spot-terminal-handoff-follow-up).

No spending cap, drawdown policy, perpetual cap, shutdown timeout, credential or
Cloud setting is changed. No schema/env/API route change is required. Ordinary
terminal proof remains authoritative for canceled/partial or uncertain orders.


Local qualification: **1 RED** reproduces redundant-read dependence despite a
complete committed fill. Broader shipping regression: **3,623 passed +16
subtests**; PostgreSQL ownership/recorder/recovery/COMMIT-boundary regression:
**110 passed**. Final affected native/service rerun: **78 passed**; final Spot
PostgreSQL rerun: **19 passed**. These scopes overlap and are not added together.
All hooks pass. The Cloud incident's original per-order predicate remains unknown;
this fixes the demonstrated complete-commit failure class and adds diagnosis for
remaining failures. Revision124 adds bounded connected handoff evidence; it does
not identify the original suppressed predicate or close the quote SLO.
Qualification evidence is retained locally under
`build/spot-terminal-handoff-20261113/` and
`build/spot-terminal-postdeploy-20261113/`.

## Revision124 probe SQL follow-up

- [x] Inspect the retained04:38:35–04:53:06UTC diagnostic packets. Seven sampled
  heartbeat stalls have gaps255.986–281.693ms: six stacks are in synchronous
  PostgreSQL waits (send-attempt execute/COMMIT, terminal recording and flush
  fencing), one in startup import. These are sampled locations, not proof that
  each explains an entire probe timeout; two send-path samples overlap probes
  directly. No probe threshold is changed.
- [x] RED five terminal-status cases: Order, attempt and history unnecessarily
  flush separately before the tracking checkpoint (four flushes). Suppress
  autoflush only for the attempt/history reads that do not depend on those
  pending changes. Checkpoint flush and final commit retain their owner fences.
- [x] GREEN cancellation/completion/expiry/failure, duplicate history, uncertain
  attempt retention, physical owner loss between writes, and final COMMIT error.
  Verify transaction rollback covers order, attempt, status and tracking together.
- [x] Add a bounded `db.commit` diagnostic span: cursor hooks exclude its reply
  wait. RED two missing-span contracts; GREEN actual COMMIT success/deferred
  constraint failure, telemetry failure and existing I/O/unknown-outcome tests.
- [x] Complete related native/PostgreSQL regression:107 native recorder/tracker
  tests +5 subtests,45 diagnostic/deadline/lifecycle tests,182 related PostgreSQL
  tests and18 COMMIT/diagnostic/I/O PostgreSQL tests. Scopes overlap. Paired
  cancellation uses15→13 SQL statements; local timing is component evidence,
  not proof of a whole-engine/probe improvement. Final affected rerun:13 passed.
  Alternating-pair medians22.879→18.805ms, or147.923→134.971ms with5ms injected
  per statement. All source hooks pass.
- [x] Verify revision126 deploys both corrections and the `db.commit` span at
  unchanged300ms probe limit. The bounded05:36–05:45UTC window retains8 probe
  timeouts,13 completed checkpoint spans /0 errors, one transient session fence
  and no engine restart. See the [connected record](../../reports/demo/cloudrun-quote-replacement-acceptance.md#revision126-terminal-write-and-checkpoint-batch-deployment).
- [ ] Establish comparable connected latency/quote improvement. Keep import,
  send/terminal waits and quote-target failures separate; the bounded window
  does not prove that all future probes meet300ms.

Evidence: `build/probe-sql-followup-20261113/` and
`build/checkpoint-batch-postdeploy-20261113-1239/`. Risk settings, shutdown budget
and probe policy are unchanged; no recovery/trading mutation is used for review.

## Held checkpoint metadata batching

Existing position snapshots and shutdown executor groups already commit in
batches. The remaining N+1 path is `checkpoint_held_positions`: executor/order
metadata reads and applied-fill journal updates repeat for each held executor.

- [x] RED a six-executor transfer: six metadata reads where one batch suffices.
- [x] Prefetch Executor/Order rows and update fill-journal application in groups
  of at most100 IDs, on the caller's original transaction. Shared ORM objects
  retain the duplicate-order fence; no proof is cached across callbacks.
- [x] Retain the original path for one executor/one order. A preliminary25-pair
  batch experiment reduces SQL there but makes the component slower. Batch only
  multiple executors or multiple orders; separately cover one executor with two
  orders. The final single case retains23 statements and comparable timing.
- [x] Coalesce pending writes while validating committed fills. Keep the1001-row
  sentinel and exact native fee/quantity/identity checks separately per order.
- [x] Cover1/6/101 members, mixed existing/new executors, duplicate application,
  corrupt final members, missing orders, duplicate-order use, owner loss and
  failed COMMIT. Chunks do not introduce independent commits. Keep hold-journal
  order identical to native application order. Test the corrupt final member
  across the100-ID chunk boundary.
- [x] Require a final fresh physical-owner check after the last flush, including
  a legacy baseline without a RuntimeCheckpoint. RED catches a lost owner after
  coalesced writes in that branch; GREEN rolls back all members.
- [x] Measure against the exact committed pre-batch method. Final alternating
  warmed component pairs: one member23→23 statements /31.206→30.926ms (25 pairs),
  six members78→26 /105.919→44.712ms (five pairs),32 members364→52
  /408.996→95.624ms (five pairs). Six-member fill reads remain six;
  executor/order lookups6→1 each and fill journal updates6→1. Retain earlier
  noisy/preliminary measurements; infer no Cloud/probe speedup from local timing.
- [x] Complete final regression:41 PostgreSQL batch/commit/reduction tests,
  plus the separate single-executor/two-order case;101 native tests +5 subtests.
  The earlier related pass has176 PostgreSQL tests. Scopes overlap. Three group
  measurements and the final25-pair single-path check pass; all hooks pass.
- [x] Verify deployed revision126's exact image, native checkpoint progress and
  generation74→75 handoff. Retain its transient stale/fenced sample; no restart
  or persistent stop. Live spans lack batch-size metadata, so they do not prove
  a particular multi-executor SQL reduction on Cloud.
- [ ] Close the remaining probe and unchanged30-minute quote target using
  comparable connected evidence; local batch timings do not close either gate.

No timer, queue or delayed financial acknowledgment is introduced. Native held
application order and publish-after-COMMIT remain unchanged. Evidence is retained
under `build/checkpoint-metadata-batch-20261113/`.

## Terminal read and startup loop fairness

- [x] Retain revision126's eight initial timeouts and sampled stacks. The348ms
  terminal span's detailed children have already left the bounded ring; do not
  invent a unique breakdown. Separate observed durable-fill SQL waits, startup
  report assignments, owner/write waits and other Python activity.
- [x] RED terminal SQL prevents loop progress, owner/native changes are missed
  during a slow read, and cancellation can return before the connection closes.
  Keep native receipt/fee/quantity/identity checks and fresh owner authority.
- [x] Use one concurrent read-only receipt job on its own pooled connection;
  keep the original three-slot REST proof limit. The physical owner and native
  financial writes remain on the loop. Deep-copy proof inputs; recheck current
  owner, recorder, native fills and private state after every awaited proof.
- [x] RED loop-wide cancellation of an internal child Task can detach its
  thread. Use a shielded executor Future; drain it on repeated cancellation
  before releasing the DB slot, terminal slot or lifecycle tracking.
- [x] Real PostgreSQL400ms SELECT / native `/live` HTTP300ms test: synchronous
  control times out; the candidate serves200 and heartbeat progress. No native
  position/intent is changed; the physical owner backend stays on its loop.
- [x] RED startup assigns report models per historical row and publishes a
  prefix before a malformed row fails. Accumulate in plain per-controller state
  in original Decimal order, then publish totals after full stream validation.
  Retain finite-value, close-type, hold exclusion and cursor-close behavior.
- [x] Seven alternating warmed CPU-only pairs:20,000 projected rows64.087→
  48.892ms median; one row0.008→0.011ms. Exact report equality, not a Cloud speedup.
- [x] Final shipping native regression:3,638 passed +16 subtests. Related
  PostgreSQL regression196 passed; final selected terminal/projection rerun16
  passed; focused fairness/startup14 passed. Scopes overlap. Retain an earlier
  admission failure before the changed terminal path, its successful isolated
  rerun and successful final selected rerun; no tolerance/guard is relaxed and
  no retrospectively unique fixture predicate is claimed. Hooks pass.
- [x] Complete an operational30-minute control window on deployed revision126:
  351 five-second samples /702 HTTP200s, three profile transitions,3 transient
  stale/fenced samples,19 probe timeout transitions, no ERROR/restart. Native
  diagnostic counters advance between05:54:12 and06:23:31UTC:1,751 ticks,
  234 submissions,135 cancellations and63 checkpoints. This is not proof of
  uninterrupted ticks or a canonical quote-target qualification.
- [x] User-deployed `ae553598a` resolves to revision127's exact
  `sha256:7e6078e2f46d2bc8cebf637504e1a6f11286b19df8bbeca13f0613a01e72d1d1`
  at100% traffic. Env, resources and Cloud probes compare unchanged to126.
  Full v3 observation08:24:36–08:54:37UTC:901 samples,1,802 successful reads,
  one revision/session/control86, three profile changes and3 transient fences
  retained as unknown. Logs contain13 probe timeouts versus19 in the control,
  20 loop-stall/recovery pairs and no ERROR/restart. This descriptive comparison
  is not a controlled A/B speedup or proof of uninterrupted engine ticks.
- [ ] Resolve the remaining probe paths and repeat the unchanged99% quote gate.
  Revision127 Spot is602/668 =90.12%; revision128's fresh window is676/697
  =96.99%, still fail. Perpetual has no confirmed eligible samples under the
  current inventory guards. Synchronous owner/write/COMMIT waits remain.
- [x] Reproduce the missing-terminal-evidence scheduling defects with TDD:
  healthy WS traffic leaves a managed pending cancel/proof on120s, and an event
  arriving during the native account read is discarded at poll completion.
  Eight valid RED cases cover both OKX connectors. Use the existing5s cadence
  only while managed cancel/proof is pending. Consume the wake before awaiting
  I/O; coalesce requests into a serial follow-up and retain the original failed
  poll retry/backoff. No extra worker, terminal shortcut or new env is added.
- [x] PostgreSQL native cancel/fill proof covers zero-fill cancel, partial cancel,
  full fill, missing fill and explicit51603. ACK alone remains pending;
  incomplete evidence keeps the native order active. Complete original fee/amount
  receipts are durable before termination, the physical owner stays unchanged,
  and no replacement POST is sent. Completed orders restore ordinary cadence.
- [x] Ship the new connector tests in the native regression target:3,654 passed
  +16 subtests; related PostgreSQL50 passed and final financial rerun5 passed
  (overlapping scopes). Focused connector/tracker checks56 passed; hooks pass.
- [x] Verify user-deployed `d82cd5c28` against revision128's exact digest at100%
  traffic and unchanged env/resources/probes. The09:24:55–09:54:56UTC window
  retains901 samples /1,802 successful reads, one revision/session/control86
  and three profile handoffs. Two transient fences remain unknown; no sampled
  status.error or persistent HALT. Logs have9 probe timeout transitions,
  14 loop-stall/recovery pairs and no ERROR/restart. This descriptive result
  does not uniquely establish a performance improvement over127's13 timeouts.
  Spot's sampled no-quote timer peaks at5.442s in a guard interval; the98s
  outage does not recur. One SELL pending-cancel sample clears between its
  neighboring observations (3.983s bracket), but has no wait-age/branch trace.
- [ ] Close connected missing-terminal-WS qualification and the99% quote target;
  do not infer exercise of the new5s fallback from ordinary cancellation.
  The defect is reproduced, but the unique cause of the four historical waits
  is not proven: direct venue verification lacked local Demo keys and the
  read-only managed-credential DB connection was unavailable. Retain the98s
  failure and the absence of a venue/worker-queue trace.
  Investigate the revision127 Spot cancel-confirmation gap before
  claiming availability: observed no-quote98.189s / cancel wait91.293s,2 pending
  cancels per side, then2 recorded BUY completions/2 SELL cancels at profile
  transition. A still-live WS with missing terminal evidence can leave the
  shared fallback on120s; this is a hypothesis for these four orders, not a
  proven unique cause. Bound reconciliation without bypassing venue/fill/fee
  evidence, current native state or physical ownership. Retain the failed gap.

## Revision128 gap analysis and managed entry wakeup

- [x] Inspect all14 Spot eligible gaps and7 unknown observations against exact
  probe timestamps. Twelve gaps report `executor_activity` with no pending
  create/cancel; two report `submission_pending`. Most executor gaps are minutes
  from a probe transition. Four unknowns are stale profile-transition views and
  three are startup. Keep all21 failures; this is not a unique per-order trace.
- [x] RED five real PositionExecutor loop cases before the runtime correction:
  managed stop and terminal delivery can leave the outer loop asleep even after
  its inner shutdown waiter wakes. Reuse the existing native order-change event
  for managed configured LIMIT_MAKER entries, retaining the normal periodic
  timeout, financial shutdown, held-fill and fresh-account gates.
- [x] Cover BUY/SELL, zero/partial fills, native terminal delivery during cancel,
  duplicate stops/foreign callbacks and legacy/unconfigured/taker cadence.
  Ship the nine entry cases in the canonical native regression target.
- [x] Full-service offline missing-terminal-WS qualification on the exact
  deployed128 artifact: eight native quotes, two fills hidden from REST, six
  zero-fill cancels and12 dropped terminal frames while account WS stays live.
  Both connectors actually select short polls and enter their native account
  worker twice. Missing fills keep the native orders/levels reserved; release
  restores quotes with two exact original fill/fee receipts and the same owner,
  session and engine PID. This closes local full-service branch coverage, not
  the connected quote target or the historical four-order root cause.
- [x] Native3,674 tests +16 subtests and38 related disposable PostgreSQL tests
  pass. The valid fixture RED retains11 failures against the old simulator.
  Keep the earlier E2E failure caused by test-wrapper initialization separately;
  the corrected deployed-image run passes without altering runtime budgets.
- [x] The packaged entry-wakeup candidate passes the same full-service fault
  scenario at2CPU/1GiB:12 dropped terminal frames, repeated actual5s native
  polling on both connectors, exact fill/fee receipts, reserved pending levels
  and unchanged owner/session/PID. The full-service check is not a latency A/B.
- [x] Deploy the entry-wakeup change: revision129/e1b9876ee is verified at 100%
  traffic with unchanged environment/resources. The 18:10 ICT check is running,
  no HALT, Spot 2 BUY/2 SELL.
- [ ] Complete the unchanged connected30-minute target. The interrupted
  revision129 observation retains 880 samples over 29m19s: Spot 97.54%, five
  probe timeout transitions, no observed ERROR/restart; Perpetual is unqualified
  because no confirmed eligible samples exist. A separate post-window query
  adds one probe timeout and a spot-outflow terminal-unavailable incident.
  Keep the incomplete quality gate and quote failure open. Revision128's96.99% and
  the earlier98s outage remain failed evidence. Probe/COMMIT/owner-read delays
  remain separate follow-ups; waking an executor is no new trading authority.

Evidence: `build/quote-gap-followup-20261113/` and
`build/e2e-offline/20261113-171748-f20bf3/`,
`build/e2e-offline/20261113-172030-ad7782/`; use the existing
[acceptance record](../../reports/demo/cloudrun-quote-replacement-acceptance.md)
for artifact identities and qualification scope.

### Revision129 fill-gap and terminal-backlog follow-up

- [x] Correlate all eight missing-quote samples with bounded recorder history:
  84 Spot orders and 33 timelines show full-entry completion/replenishment;
  every next two-second sample is two-sided. Keep the original failed samples.
- [x] Reproduce three missing full-entry publication cases before changing code.
  Reuse the existing coalesced report publisher for current managed full entries;
  preserve fresh-account handoff, financial commit, capacity and shutdown gates.
- [x] Reproduce two false terminal-failure/backoff cases: bounded backlog and
  arrivals during successful proof. Keep unattempted work on normal polling;
  actual failed proofs retain stage incidents/backoff and all reservations.
- [x] Compare all eight gap times with retained probe/loop diagnostics. One is
  within one second of a probe timeout; synchronous DB waits remain visible and
  are not established as the sole cause of all quote gaps.
- [x] Validate the local correction: 3,691 native tests +16 subtests, 29
  disposable PostgreSQL tests and hooks pass. Fresh 18:22 ICT Cloud status has
  no HALT, no active incident and no pending terminal Spot orders; that check
  still observes the unpatched revision129, not a candidate acceptance run.
- [x] Deploy the fill and backlog correction and repeat the unchanged
  30-minute observation on one image. [Revision 130](../../reports/demo/cloudrun-50013-intent-recovery-20261113.md#applied-and-verified)
  deployed `5bfd54cc0`. [Revision 142](../../reports/demo/cloudrun-quote-replacement-acceptance.md#revision142-session-fence-deployment-and-observation)
  includes that commit and completed 901 paired samples. Spot reached
  95.32% conservative coverage. The 99% and probe checks remain open.

Evidence: `build/quote-gap-review-20261113/`; details and limits are in the
[existing acceptance report](../../reports/demo/cloudrun-quote-replacement-acceptance.md#revision129-fill-gap-correlation-and-local-correction).

Evidence: `build/probe-terminal-investigation-20261113-1253/`. The baseline is
revision126. Connected revision127 evidence is in
`build/terminal-read-postdeploy-20261113/` and the existing acceptance report.
The separate pre-window query retains6 private-WS handshake HTTP502 ERRORs;
the exact observation window has none. Remaining synchronous owner/write/COMMIT
waits are not removed by read isolation; no zero-timeout guarantee is made.

## Terminal recorder COMMIT and probe correlation

- [x] Reproduce the recorder stall with real PostgreSQL and a deferred 400 ms
  write at COMMIT. The original `/live` probe times out in 3 of 3 trials at its
  300 ms deadline. The next probe succeeds and each cancellation is durable.
- [x] Test overlapping writes. A worker holding the market checkpoint row
  for 400 ms makes a synchronous fill for another order in the same market
  wait 408 ms. The probe times out at 302 ms. The fill alone takes 14 ms.
- [x] Cover both ambiguous terminal COMMIT outcomes with the PostgreSQL proxy.
  Neither outcome allows another send after the error. A fresh tracker and
  duplicate terminal updates converge to one cancellation. Order, attempt and
  tracker checkpoint agree.
- [x] Log probe start and finish timestamps and the child PID for correlation
  with the engine diagnostic clock. Keep the 300 ms request timeout and the
  existing watchdog policy. Cloud Logging currently excludes INFO recovery
  messages from this service's default sink.
- [x] Make Stop yield while a recorder transaction holds the ownership row.
  Close local admission immediately, then retry only a prewrite lock rejection
  until the shutdown deadline. Recheck the owner and control version on each
  attempt. PostgreSQL tests cover a concurrent fill and probe, expiry, a newer
  control version and a deferred lock error at COMMIT.
- [x] Exercise both locks together in a local prototype. Stop with a synchronous
  fill sharing the held market checkpoint still times out at 312 ms. Waiting
  asynchronously before processing that fill keeps the probe at 11 ms and
  retains the fills. The prototype uses an explicit wait in the test harness.
- [x] Serialize managed native OKX cancellation, fill and intent persistence
  through the recorder. Finish ORM staging and the ownership checks on the
  engine loop, then let a worker commit the staged transaction. Late transport
  receipts use the same lock. Publish the native event after the commit and
  drain the worker before returning from cancellation or releasing ownership.
- [x] Exercise the native recorder with a real 450 ms deferred cancellation
  COMMIT, concurrent fill and late receipt, plus parallel admission, Stop or
  cancellation of the waiting task. All three `/live` responses return HTTP 200
  in 1.1–8.7 ms, and each order/fill outcome is durable once. Cut both the
  COMMIT request and the COMMIT reply for the async cancellation, fill and
  intent paths, and verify recovery using a fresh tracker or owner.
- [x] Pass offline missing-terminal-WebSocket and shutdown-proof scenarios on
  the final local image, including Random rotation and revision handoff.
- [x] Measure a full Random rotation window on the qualified Cloud Run Demo
  image. The [30-minute observation on 00574-dvg](../../reports/performance/mm-okx-runtime-evidence.md#demo-random-rotation-on-00574-dvg)
  covered three profiles and two profile changes on one verified image.
  The 99% coverage and probe acceptance checks remain open.

Local measurements and the contention reproducer are retained under
`build/cloudrun-balance-changes-9aa676ba9/probe-commit-investigation/`.
Managed recorder verification output is retained under
`build/managed-recorder-commit-candidate/`.
