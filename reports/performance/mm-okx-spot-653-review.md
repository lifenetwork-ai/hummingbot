# OKX Spot Demo, price retries and wallet withdrawals

The observation covers 2027-01-02 00:52:43–09:18:12 ICT (UTC+7) on
`hummingbot-demo-00653-mmm`. All measurements below precede the local changes.

## Repeated price failures

Between 04:25:24 and 06:24:13 the API returned 4,916 BUY failures without
a reason, spanning 618 prices. At 4,110 of these failures, the previous
failure at that price was 5 to <7 seconds earlier, measured by update time.
Only 763 order IDs matched explicit `exchange_price_limit` messages. The old
logger grouped local and venue outcomes with other refresh warnings. Its
suppression counts cannot prove the reason for an individual missing ID.

Replaying only the 763 direct matches suppressed zero additional attempts.
As a sensitivity check, treating all 4,916 as venue price rejections and
replaying their update times with no intervening successes suppressed 3,216.
This assumption cannot be verified. Neither simulation predicts live
coverage or the number of rejected requests saved.

A controlled test polls one unchanged price every second for 120 seconds
and rejects each eligible attempt. Spot tries at 0, 5, 15, 35, 65 and 95
seconds, versus 24 attempts under the original five-second rule. A different
price, side or pair is immediately eligible for normal checks. A confirmed
retry clears the expired penalty. An ACK arriving during an active penalty
cannot remove it. Perpetual keeps the five-second rule.

## Wallet withdrawal audit

For each `mm_spot_withdrawal`, pair the ordered list of references with
`withdrawal_decisions`. Count only `collateral_unverified` levels and group by
`wallet_fault_cause` when present, otherwise `retention_detail`. Join references
having one order to the API history using the first 16 hex digits of SHA-256
of the client ID. Check uniqueness before joining. The cancellation column
counts distinct orders with final status `OrderCancelled`.

| Reason | Episodes | Requested levels | Confirmed cancellations |
| --- | ---: | ---: | ---: |
| signed_evidence_changed | 62 | 531 | 471 |
| currency_time_changed | 25 | 215 | 192 |
| dispute_timeout | 25 | 165 | 156 |
| sell_cost_unverified | 8 | 67 | 67 |
| frame_not_newer | 5 | 74 | 70 |
| fill_handoff_expired | 5 | 63 | 63 |
| wallet_disputed | 4 | 51 | 49 |
| fill_scope_changed | 3 | 20 | 18 |
| fill_pending | 3 | 34 | 31 |
| signed_read_expired | 3 | 39 | 39 |
| base_cash_split_unverified | 2 | 17 | 16 |
| fill_handoff_missing | 2 | 12 | 9 |
| fill_cash_changed | 1 | 2 | 0 |
| fill_cover_unverified | 1 | 20 | 19 |
| **Total** | **149** | **1,310** | **1,200** |

The cancellations split into 611 BUY and 589 SELL. The remaining 110
references include 69 completed orders, 11 failures, 13 missing from the
history and 17 without a unique order reference. A terminal status alone
cannot prove which cancellation request won a race.

Of the 62 signed-evidence episodes, 34 also recorded a fill handoff.
The logs omit complete wallet rows and peer ACK history, so these observations
cannot establish that keeping any particular order would have been safe.
Across the 25 dispute timeouts, recorded REST time was 296–431 ms, or
99.0% of total episode time. This includes time in the client request path.
It does not isolate exchange latency. Keep existing deadlines, cash floors,
order matching and fill checks intact.

## Sideways guard

At 06:24:13 the reference guard tripped. It entered recovery at 06:24:36
and tripped again at 06:25:32. No new orders appear from 06:24:14 through
06:33:19. The next step started at 06:33:21. The sideways anchor was
48,528.5 and the next step opened at 47,160.45. The latter is a different
observation, so it cannot establish the deviation at the time of the trip.
Keep the fixed anchor and the inner recovery band.

## Next Demo verification

- Compare venue rejections separately from local blocks using
  `price_limit_source`. Measure two-sided coverage alongside the longest
  wait for a valid replacement, especially when a rejected tick becomes
  valid again before the 30-second cap.
- Group withdrawals by `wallet_cover_denial`, `wallet_book_cause` and
  `wallet_retry_state` when present. The book cause describes the wallet
  book and the retry state describes the in-flight request. Neither grants
  permission to trade.
- Match `mm_reference_deviation` start and end events by controller, session
  and revision. A controller stop ends observation without proving recovery.
  Leave intervals with no end event open.
