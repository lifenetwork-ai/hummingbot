# OKX position freshness and wallet replay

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

## Local checks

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

The local checks do not qualify a release. Paired latency probes, complete CI,
packaged E2E and a post-deployment comparison remain open.
