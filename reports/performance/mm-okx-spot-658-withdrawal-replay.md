# OKX Spot wallet withdrawal replay

## Evidence boundary

Demo revision `hummingbot-demo-00658-kbl`, BTC-USDT Spot, fixed sideways.
The sample spans 2027-01-02 18:32:04 to 19:02:05 UTC. Select
`mm_spot_withdrawal` with `reason_code=account_balance_unavailable` and
`order_count >= 10`. Ten of 46 wallet withdrawals meet that threshold.
Three other large withdrawals were due to market price availability and are excluded.

The logs supply the requested sides, counts, episode age and symptoms.
They do not contain a complete signed wallet, private frames or per-order ACK
history. The replay reconstructs these inputs to exercise the decision paths.
A missing ACK is modeled during a fill confirmation read. An ineligible dispute
is modeled with a principal change. A frame ordering rejection is modeled as a
private timestamp tie, with a separate negative test for an older frame.
These are hypotheses about the recorded events. The replay measures controller
stop actions. It cannot establish which historical orders could actually have
stayed open, exchange cancellation counts, fill rates or a latency improvement.

## Same-input benchmark

Each column gives BUY / SELL stop actions. The baseline is `80f7aed2b`.

| UTC | Age (ms) | Book or wallet symptom | Before | After |
| --- | ---: | --- | ---: | ---: |
| 18:34:39 | 181 | Pending create and fill | 0 / 10 | 0 / 10 |
| 18:35:43 | 57 | Queued fill and unmatched orders | 9 / 10 | 9 / 10 |
| 18:39:45 | 314 | Dispute timeout | 9 / 9 | 9 / 9 |
| 18:40:52 | 25 | Pending cancel | 10 / 10 | 0 / 1 |
| 18:40:56 | 82 | Missing ACK on fill read | 6 / 6 | 6 / 6 |
| 18:46:24 | 35 | Requeued fill and unverified base split | 10 / 10 | 10 / 10 |
| 18:47:25 | 64 | Private tie | 10 / 10 | 0 / 0 |
| 18:48:31 | 15 | Missing ACK on fill read | 10 / 10 | 10 / 10 |
| 18:52:35 | 81 | Ineligible dispute | 9 / 10 | 9 / 10 |
| 19:01:39 | 53 | Pending create and private tie | 9 / 10 | 0 / 1 |
| **Total** | | | **82 / 95** | **53 / 67** |

The replay produced 120 stop actions instead of 177, a reduction of 57
(32.2%). Seven episodes still withdrew at least ten orders. All ten scenarios
kept new proposals blocked and preserved the reservation projection.

Run the same test module in both checkouts with the baseline using a copy
of the candidate test file. The baseline should fail the three changed rows.

```sh
python -m pytest -q -s --tb=short \
  test/hummingbot/strategy_v2/controllers/test_spot_wallet_withdrawal_replay.py \
  -k test_withdrawal_replay
```

## Decision boundary and rollout

An authoritative low balance continues to constrain order sizing. During
disagreement a low observed floor prevents retention on the affected side,
but cannot by itself prove an actual shortage. Only already acknowledged
and independently funded peers can wait for the wallet. An unsettled
sibling remains charged. No new order, sizing, valuation or coverage
permission comes from this evidence. Retention expires at the earlier
of 300 ms from the first dispute and 1 s from the signed read, subject
to the existing quote deadlines.

These paths require Demo and `MM_SPOT_FILL_RETENTION_MODE=demo`.
Setting it to `shadow` disables these paths and the existing active fill-read
retention. Compare `mm_spot_resting_pending_peer`, `mm_spot_resting_private_tie`,
large wallet withdrawal rates per running hour, side coverage, unverified time,
submission latency and recovery across the 24-hour observation window.
Report missing samples and revision changes separately.
