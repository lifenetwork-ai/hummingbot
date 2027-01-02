# OKX Spot quote handoff replay

2027-01-02 · Baseline `670363fb5` · [Replay cases](../../test/hummingbot/strategy_v2/controllers/test_spot_handoff_replay.py)

## Measurement

The Demo window on `hummingbot-demo-00654-w2f` from 10:52:04 to 11:22:04 ICT
motivated the cases. Three of four slow replacements encountered an occupied
live tick. The logs do not contain every book, executor snapshot and ACK
needed to reproduce those orders exactly.

The comparison uses the same deterministic event sequences and wallet fixtures
on both implementations. The first two scenarios start with ten BUYs and ten
SELLs on BTC-USDT. The collision cases use LIFE-USDT and two tick sizes.
Counts refer to the controller's keep set and proposals. They do not measure
exchange acceptance, actual cancellations or production latency.

| Scenario | Baseline | Patched |
| --- | ---: | ---: |
| Zero-fill cancel archived before the next report, BUY or SELL | 0 of 19 peers kept per side tested | 19 of 19 |
| SELL fill and one confirmed pre-intent SELL | 0 of 18 peers kept | 18 of 18 |
| Same fill with one more missing peer ACK | 0 of 17 eligible peers kept | 17 of 17 |
| One spare passive tick inside the gap, BUY and SELL | 0 of 2 replacements prepared on first turn | 2 of 2 |
| New book 10 ms into a 1 s idle interval | Timer at 1,000 ms | Depth event at 10 ms |
| Regression assertions | 35 of 46 passed | 46 of 46 passed |

The wake measurement uses a virtual idle interval. The test publishes a book
update before registration or during the wait, then checks the actual event
and the controller's timer. A second collision 20 ms into the 125 ms
coalescing interval leaves 105 ms on the timer. Executor progress and earlier
deadlines can still wake it sooner. The test does not simulate network time.

## Safety checks

- An archived cancel requires a terminal zero-fill proof on the same cached
  object, original order IDs, matching executor and session, and an unexpired
  300 ms handoff. A resident veto, copy, retry, conflicting fill or missing
  cache prevents reuse. The retired level remains reserved.
- Only a fresh executor lookup can establish that a SELL has never reached
  preparation. Its full fee-inclusive debit is charged and the proposal is
  withdrawn. A sent order with missing original fee evidence still blocks
  the disputed fill path. An unconfirmed peer cannot use another order's ACK.
- The spare price is one tick less aggressive and must stay strictly inside
  the next ranked level. Tight spacing, queued occupancy, quarantine, a stop,
  and venue rejection all prevent substitution. A cancel between proposal
  and preparation invalidates the replacement. The final send gate still
  checks the immutable order against current peers.

## Repeat

In two prepared checkouts, use the same replay file on both revisions.
For the baseline, copy only the linked test file into the checkout at
`670363fb5`. The local comparison loaded the five changed Python modules
from that commit in a fresh process, then ran the working tree in another.
Both runs used the same installed dependencies and compiled extensions.

```sh
python -m pytest -q --tb=short test/hummingbot/strategy_v2/controllers/test_spot_handoff_replay.py
make test-okx-replay
```

After deployment, compare equivalent Spot Sideways windows using slow
replacements per fill, time to the first proposal and OPEN by side,
withdrawals by reason, confirmed cancellations and two-sided coverage.
Keep wallet waits with changed cash or missing signed evidence separate.

## Regression scope

The local Python run passed 7,759 tests, including the 46 replay cases.
Five PostgreSQL files passed 460 tests on a disposable PostgreSQL 14 instance.
The five archive contention tests passed again after the executor hook moved
to PositionExecutor. The separate OKX lifecycle replay passed 2,048 sequences.

```sh
python -m pytest -q --tb=short test/hummingbot/strategy_v2 \
  test/hummingbot/connector/test_okx*py test/hummingbot/model/test_admin_order_failures.py \
  test/hummingbot/cli/test_service_logging.py
python scripts/test_postgres.py --tb=short \
  test/integration/postgres/test_mm_order_authority.py \
  test/integration/postgres/test_executor_archive_contention.py \
  test/integration/postgres/test_expired_receipt_recovery.py \
  test/integration/postgres/test_quote_activity.py \
  test/integration/postgres/test_quote_runtime_work.py
```
