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

The local checks do not qualify a release. Paired latency probes, complete CI,
packaged E2E and a post-deployment comparison remain open.
