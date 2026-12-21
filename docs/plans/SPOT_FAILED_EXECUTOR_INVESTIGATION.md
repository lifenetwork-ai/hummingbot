# Spot controller FAILED executor count

## Question

Dashboard Statistics reported **52,144 FAILED** for a Spot controller. What does this count represent, and when should an operator investigate a quoting problem?

The figure comes from `close_type_counts` in `GET /api/v1/admin/performance`. The environment, controller ID, observation time and accumulation period remain unverified. The total alone cannot establish a failure rate or a count of rejected OKX orders.

## Source review

1. Confirm how the [performance report](../../hummingbot/strategy_v2/executors/executor_orchestrator.py#L479) combines stored and active executors. Identify the counter's lifetime, reset conditions and behavior across sessions and restarts.
2. Trace the executor types used by the deployed Spot strategy. Check which [startup, retry and shutdown paths](../../hummingbot/strategy_v2/executors/executor_base.py#L208) can produce FAILED.
3. For quote refresh, price movement, expiry, cancellation and pre-dispatch denial, identify the resulting close type. Check [order failure handling](../../hummingbot/strategy_v2/executors/order_executor/order_executor.py#L443) before attributing a close to an exchange rejection.

## Evidence if source review is inconclusive

Confirm the environment, deployed revision, controller, pair and report timestamp before comparing records. Use read-only data from the corresponding environment or a matching snapshot.

- Compare the reported count with executor records for the same scope. Report the total number of closed executors and the period covered where available.
- Sample failures with and without fills. Match order attempts and logs by identity. Separate confirmed exchange rejections, local failures and unresolved cases.
- Where aligned samples exist, compare changes in FAILED with one-sided quoting, gaps in working orders and two-sided coverage. Record missing intervals and avoid attributing cause from timing alone.

## Expected outcome

Document the counter semantics, known causes, evidence gaps and actionable signs of degraded quoting. If a defect is confirmed, track remediation separately. No API, schema or trading behavior changes are proposed.
