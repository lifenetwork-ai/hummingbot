# OKX operations

The [environment/credential contract](#environment-and-credentials) applies to
the whole process. The [explicit Demo preset](#demo-preset) packages BTC-USDT
spot/perpetual and enabled example policies for testing before LIFE is listed.
Keep Demo and live accounts, secrets and database history separate.

For policy calculations use [MM controls](life-mm-controls.md); for migrations,
ownership and HALT recovery use [PostgreSQL operations](postgres-runtime.md).
Deployment is documented in [Cloud Run operations](cloudrun.md), and FE session
controls in [FE integration](fe-integration.md).

The Demo YAML sets `default_duration_mode: until_stopped` with
`allow_until_stopped: true`. New Start/Switch commands can omit duration fields
to run continuously; explicit Timed still uses the configured bounds/default
seconds. Random rotates every ten minutes. This default applies only after
deploying the supporting code and YAML, and does not start or alter a saved
session. See [session duration defaults](life-mm-controls.md#session-duration-defaults).

Active LIFE controllers share bounded public snapshot recovery for each required
OKX book. A book at half its configured freshness budget may request its native
REST snapshot; healthy books need no extra request. At most two reads run at once,
with a three-second request timeout, capped failure backoff and one pending
snapshot per book. Venue timestamps and the original readiness/risk guards remain
authoritative; a failed or old REST response cannot count as fresh data. Stop
releases controller leases and drains pending work.

Expected unavailable drawdown valuations and protected quote refreshes use bounded
WARNING summaries and INFO recovery. Quote failures retain per-order bookkeeping;
unexpected exceptions retain ERROR traces. Use readiness, quote diagnostics and
working-order evidence to assess trading, rather than counting log lines.

### Initial exposure and managed MM restart

For an admin-managed MM session, YAML `initial_positions` is a bootstrap seed
for a controller with no durable position rows. Once PostgreSQL holds exist,
restart restores their quantity, cost basis and accumulated fees. A zero or
partial durable snapshot still suppresses the old YAML seed; unknown exposure
continues to require reconciliation. A database read failure cannot authorize
an empty bootstrap. Unmanaged upstream strategies retain explicit YAML position
override behavior. Changing the YAML seed does not repair existing MM exposure;
use the reviewed recovery procedure in [PostgreSQL operations](postgres-runtime.md).

### Managed hedge position checks

Every managed OKX perpetual entry requires fresh evidence for both LONG and
SHORT. A missing cross leg needs a recent signed account read proving its
absence. This applies even with inventory reduction disabled. The position
worker requests a refresh through the native account reader halfway through
the freshness window. Quote and send checks use local evidence only.

The lifecycle tests enforce the following acceptance criteria.

- A malformed update cannot erase known exposure or confirm a fill. A read
  already in flight when a margin identity becomes invalid cannot prove the
  account flat. A subsequent valid signed read can restore admission.
- Duplicate legs invalidate a snapshot. On a hedge account, even a flat
  net row outside the configured pairs invalidates an account-wide check.
  After a mode conflict, startup must confirm hedge mode with a signed
  account read and obtain a new position snapshot before enabling orders.
- Startup, admin reconciliation and Recovery only match cross positions
  against restored holds. An open isolated position prevents a match even
  when the total quantity agrees. Startup checks again immediately before
  enabling orders.
- A private SWAP update outside the configured pairs can block entry before
  its contract size or margin mode is known. The poll worker then reads the
  whole account. An unexpected open position keeps entry blocked. A fresh
  complete read can retire a cached position if the leg is absent or a
  valid zero supersedes it. A valid timestamp on a private update with
  unknown margin mode still fences older rows for that instrument and
  side in both modes. A missing isolated position ID only fences isolated
  rows. Neither update establishes quantity or confirms a fill.
- A signed read racing an outside update must be repeated before deciding
  whether that position is open. When one leg is stale, other ordered open
  legs remain pending across retries. No partial closes are applied. Even
  the first explicit zero for an unconfigured SWAP records an ordering
  watermark so an older private replay cannot reopen the position.
- An unfiltered admin check uses one account-wide SWAP read. A check with
  an explicit pair only reports that pair. Neither changes trading state.
- Stale evidence blocks queued BUY and SELL entries before submission. A
  completed entry waiting for account confirmation keeps its reservation
  while working quotes can be withdrawn. Isolated exposure counts toward
  opening limits and cannot fund a cross close.

The connector and strategy V2 test suites run these checks in CI. For a
focused local run use

```sh
python -m pytest -q \
  test/hummingbot/connector/derivative/okx_perpetual/test_position_lifecycle.py \
  test/hummingbot/connector/derivative/okx_perpetual/test_position_boundaries.py \
  test/hummingbot/strategy_v2/controllers/test_entry_quote_preparation.py \
  test/hummingbot/strategy_v2/controllers/test_filled_entry_handoff.py \
  test/hummingbot/strategy_v2/controllers/test_reduction_controller.py
```

## Opt-in perpetual inventory reduction

Managed OKX HEDGE/CROSS sessions can select this YAML policy:

```yaml
inventory_reduction:
  mode: close_first
  price_mode: breakeven
```

The BTC Demo preset enables this policy. BUY closes an owned SHORT before opening
a LONG. SELL closes an owned LONG before opening a SHORT. Each side waits for
verified opposing inventory and a supported closing price before it can reduce
that inventory.

The maker price must cover allocated **remaining opening trading fees** and a
fresh authenticated closing-fee bound. Funding is accounted separately. This
policy can leave positions open indefinitely while prices are unfavorable; it
does not promise fills, profitability or continuous two-sided liquidity.

Closing capacity uses the lesser of fresh venue exposure and durable bot-owned
exposure, minus queued, working, canceling and terminal-unapplied reservations.
Unknown legacy remaining costs require verified initialization before that leg
can close. Never copy lifetime cumulative fees into its remaining opening costs.
For a supported legacy history, `scripts/mm_reduction_baseline.py` can prepare
a read-only proposal from a stopped maintenance snapshot, complete independent
venue proof and exact contract metadata. It checks native financial replay,
original fees, verified flat anchors and the remaining opening tail; duplicate,
foreign or isolated venue positions are rejected. The output is not an applied
checkpoint. Applying it requires fresh venue evidence, matching financial/account
hashes, stopped writers and an audited operator-reviewed maintenance transaction.
Do not apply a proposal prepared before subsequent fills or account changes.
An above-cap close still requires the ordinary session, ownership, credential,
data, price and drawdown checks. Existing Stop/Disconnect workflows remain separate.

The background fee read is bounded and cached; failed/expired evidence cancels
obsolete closes and waits for fresh data. Status exposes `inventory_reduction`
with effect, target leg, owned/venue/reserved/available quantity and freshness.
Reasons such as `reduction_price_not_profitable`, `reduction_fee_unavailable`,
`reduction_reserved` and `reduction_dust` explain waiting; none authorizes an
automatic taker exit. Unsupported rollback must reject an enabled stored policy.
Failed reads cannot renew [position evidence](#managed-hedge-position-checks).
When `reduction_position_unavailable` appears, the controller is waiting for
verified data.
See the [implementation and qualification checklist](plans/MM_PERPETUAL_REDUCTION_QUOTE_TDD_PLAN.md)
before activation; local tests alone do not close Demo or release gates.

### Optional perpetual caps based on allocated capital

Under the perpetual market in `life_mm_profiles.yaml`, add this block to an
enabled `close_first` policy. The values below illustrate the fraction syntax.

```yaml
max_gross_base: "0.1"
perpetual_exposure_budget:
  allocated_capital_quote: "10000"
  max_long_pct: "0.50"
  max_short_pct: "0.25"
  max_gross_pct: "0.75"
```

`allocated_capital_quote` is the operator-selected USDT allocation pinned in
the session. Each cap starts with allocation times its fraction divided by the
latest OKX mark price. `max_gross_base` is the required gross BTC ceiling. In
this mode, `max_long_base` and `max_short_base` are optional BTC ceilings for the
individual legs. Gross adds both hedge legs and open-order reservations. Order
sizes round down to exchange lots.
The quote budget `total_amount_quote` continues to determine quote sizes before
the exposure caps apply.

Missing or expired mark data blocks and withdraws opening quotes. Verified
closing quotes can continue under the existing breakeven and market guards.
The default 15-second mark age accommodates the 10-second unchanged-price
cadence of the [OKX mark price channel](https://www.okx.com/docs-v5/en/#public-data-websocket-mark-price-channel).
Overview shows the effective cap when a fresh mark is available. Hard ceilings
and the allocation remain visible in the pinned session configuration. Fixed BTC
mode uses all three `max_*_base` values. A new session is needed after deployment.

## Explicit expired submission receipts

OKX50036 and50037 can prove request expiry when the HTTP200 response contains
exactly the requested `clOrdId`, an empty `ordId` and the explicit rejection code.
The normal connector failure path retires that intent without resubmitting it.
After a crash, managed recovery may consume the same persisted receipt only after
checking current account/environment bindings and absence of conflicting fills or
venue identity. Intent, saved tracker and runtime audit commit together; no
position, cost basis or risk checkpoint is reset.

A `51603` read, timeout, elapsed time or retry count does not prove non-admission.
Those cases remain fenced. After five minutes, both startup and warm recovery
request operator investigation while reads continue; the operator panel directs
support instead of offering a blind reset. This does not itself create a HALT.
The official meanings are in the [OKX error-code reference](https://www.okx.com/docs-v5/en/#error-code).

## Environment and credentials

`OKX_TRADING_ENV=live|demo` selects one environment for the entire process,
independent of API `market_mode: spot|perpetual|both`. The compatible default is
`live`. Changing environment requires a process restart, dedicated credentials
and a separate database/BOT_ID deployment. The admin API cannot hot-switch it.

`OKX_SITE=www|app|my` selects Global/US/EEA account registration. The existing
`HBOT_OKX_REGISTRATION_SUB_DOMAIN` is also recognized; conflicting explicit
connector/site selections fail validation. Unknown modes/sites do not fall back.
The existing AWS perpetual variant is retained only for global live routing.

| Site | REST host | Live WS host | Demo WS host |
|---|---|---|---|
| `www` | `www.okx.com` | `ws.okx.com` | `wspap.okx.com` |
| `app` | `us.okx.com` | `wsus.okx.com` | `wsuspap.okx.com` |
| `my` | `eea.okx.com` | `wseea.okx.com` | `wseeapap.okx.com` |

REST reuses the connector's existing supported account host. All Demo REST requests
through the connector factory carry `x-simulated-trading: 1`, including public
instrument reads. Live requests remove that header. Both public/private WS and
business candle feeds use the selected host and default TLS port 443; reconnects
retain the environment. Public reference discovery uses the same process settings.

PostgreSQL/service credential loading requires dedicated variables in Demo mode:

```dotenv
OKX_TRADING_ENV=demo
OKX_SITE=www
HBOT_OKX_DEMO_API_KEY=
HBOT_OKX_DEMO_SECRET_KEY=
HBOT_OKX_DEMO_PASSPHRASE=
HBOT_OKX_PERPETUAL_DEMO_API_KEY=
HBOT_OKX_PERPETUAL_DEMO_SECRET_KEY=
HBOT_OKX_PERPETUAL_DEMO_PASSPHRASE=
```

Populate these with **Demo** API credentials through injected secrets or the
existing dotenv mechanism. Demo mode never falls back to `HBOT_OKX_API_KEY` or
`HBOT_OKX_PERPETUAL_API_KEY` and their live secret/passphrase fields. The runtime
cannot inspect a key's actual exchange permissions or origin; final P6 verifies
the dedicated account. Original file credential storage remains available in file
mode; selecting Demo there likewise requires supplying actual Demo keys.

Local transport tests use only public dummy credentials and a loopback HTTP/WS
server. They instantiate real connectors/auth/data sources and inspect final REST
headers, WS login and repeated connect routes. They do not contact OKX. The isolated
image simulator exercises LIFE listing behavior even when Demo lacks LIFE pairs.

References, checked on 2026-10-25:
[Global Demo services](https://www.okx.com/docs-v5/en/#overview-demo-trading-services),
[US API](https://app.okx.com/docs-v5/en/),
[EEA API](https://my.okx.com/docs-v5/en/), and
[official port 8443 retirement](https://www.okx.com/en-eu/help/okx-websocket-port-8443-discontinuation-announcement).
OKX documents port 443 as already available and retires public-internet 8443 on
2026-10-31. Regional Demo WS hosts are also listed in that announcement.

## Demo preset

Use this preset to exercise the existing PostgreSQL service and admin API with
BTC-USDT spot/perpetual before LIFE is listed. The default LIFE catalogue and
shared environment defaults remain separate. The preset contains example paper
limits; select actual LIFE policies separately when its instruments are available.

The packaged Demo and normal catalogues explicitly set `allow_until_stopped: true`.
This is permission only: omitted API duration mode still means a timed session.
To rotate continuously, select `selection: random`, `duration_mode: until_stopped`
and omit duration_seconds. The YAML pool/step timing and all risk/bootstrap limits
still apply. Older locally copied YAML without this key defaults to disallowing
new continuous sessions; update the deployed/copied catalogue intentionally.

| File | Purpose |
| --- | --- |
| [Demo catalogue](../deploy/cloudrun/demo/life_mm_profiles.yaml) | Three profiles, both markets, explicit enabled policies and limits |
| [Demo environment example](../deploy/cloudrun/demo/env.example) | PostgreSQL, migrations, admin API and dedicated Demo credential names |
| [Demo image layer](../deploy/cloudrun/Dockerfile.demo) | Inherits the existing runtime and packages this catalogue at its normal path |

### Enable switches

Environment precedence and API/YAML ownership follow [the integration contract](fe-integration.md#what-can-change-and-when).

| Switch | Enabled | Disabled |
| --- | --- | --- |
| `ENABLE_AUTO_MIGRATION` | Runs startup SQL before trading admission | Validates the existing schema without applying migrations |
| `ADMIN_API_ENABLED` | Exposes Basic Auth control/reporting/Swagger endpoints; credentials required | Health endpoints remain separate; admin endpoints are unavailable |
| `quote_guards.enabled` | Qualifies outside depth and enforces reference deviation/recovery | Ordinary price, balance, inventory and ownership checks still apply |
| `inventory_skew.enabled` | Changes spot BUY/SELL quantities from account cash inventory | Uses the ordinary configured allocation |
| `spread_policy.fee_floor` | Widens insufficient spreads using estimated maker fees | Applies no optional fee floor |
| `spread_policy.volatility.enabled` | Scales spreads using completed-candle NATR | Uses configured fixed spreads, with fee floor if enabled |

For this preset, missing optional candles selects its explicit static fallback;
the process continues and the fee floor remains enabled. A strict guard with no
qualified two-sided depth waits for recovery. Inventory skew can suppress a side.
Fee coverage of proposals does not guarantee realized profit.

Spot inventory skew supports two mutually exclusive range policies:

```yaml
inventory_skew:
  enabled: true
  target_base_pct: "0.5"
  inventory_range_pct: "0.02"
```

The Demo preset uses this percentage policy: target 50%, half-width two
percentage points, hence a 48–52% BTC band. `0.02` is a fraction of the observed
BTC+USDT account **cash value**, not 2% of the target or quote budget. It excludes
unrelated assets and perpetual equity; it does not isolate a campaign wallet.
Inside the band, the existing upstream interpolation continuously adjusts BUY/
SELL quantities (50.19% BTC gives approximately 0.905/1.095). At/below 48% it
suppresses SELL; at/above 52% it suppresses BUY. The same outside-market valuation,
mandatory balance checks, min lots, total/active quote budget, outflow and inventory
caps still apply. A positive multiplier does not prove that an order can be sent.

Omitting `inventory_range_pct` keeps legacy `inventory_range_multiplier` mode,
whose range depends on the total unskewed order size. Supplying both fields is
rejected, as are zero/nonfinite percentages or a band extending outside 0–100%.
Legacy catalogue/session serialization and hashes remain unchanged. New percentage
snapshots omit the inactive multiplier so cold restore can revalidate them.

This YAML change affects the deployed catalogue after rebuilding. An existing
session keeps its pinned catalogue; apply the new policy through a separately
reviewed Switch/Start using the new catalogue hash. Deployment alone does not
rewrite a running session's skew, position, risk limits or credentials.

`max_global_drawdown_quote` / `max_controller_drawdown_quote` enable their limits
when positive and disable them when null. A new account with `spot_outflow: null`
has no rolling spending policy. A populated policy uses `buy_limit_enabled`
at first binding and retains the saved switch afterwards. An omitted switch
keeps the limit enabled. The `fee_allowance_rate` sets the reservation allowance.

### Availability while policies are enabled

Track service availability and trading admission separately. Guard waits retain
the running process and admin control while their required DB path is healthy.
`/live` can remain healthy while `/ready` reports that trading is not admitted.
Status exposes the reason rather than promising continuous quote uptime.

- A quote-guard breach cancels quotes and waits for qualified recovery. In `both`,
  required-market readiness can close both quote sets.
- This preset's optional-candle failure uses static spreads; the fee floor and
  all mandatory feed/ownership checks still apply. Unknown fee basis waits.
- Inventory skew may intentionally remove one quote side; unavailable optional
  inputs use neutral sizing while mandatory balance checks remain authoritative.
- A covered spot outflow cap blocks BUY; funded SELL and cancellation remain
  subject to their existing checks. Binding/provenance failures require review.
- A drawdown breach triggers the existing scoped stop/HALT behavior. Restart does
  not automatically erase a bound loss peak or unresolved effects.
- Lost DB ownership, recorder failure or unsafe cleanup can still require a
  controlled process exit. The existing durable recovery rules apply afterward.

The E6 [availability/load evidence](../reports/README.md#historical-records) (Git: `reports/implementation/life-mm-e6-verification.md`)
describes the tested runtime artifact and fault scopes. This configuration
example does not change those runtime rules or certify a new image digest.

#### What to do when quoting is blocked

Read `GET /api/v1/admin/status` first: process/session phase, market readiness,
`quote_guard`, `spread_policy`, `inventory_skew`, `spot_outflow`, service incidents
and their freshness/reason fields. A command receipt alone does not imply admission.

| Reported condition | Response |
| --- | --- |
| Stale feed, `market_price_unavailable`, guard recovery | Check connectivity, book freshness and outside depth; the normal loop retries/requalifies automatically |
| Reference deviation | Inspect the selected reference pairs, model anchor and configured boundaries; correct an erroneous configuration through the normal reviewed configuration workflow |
| Candle fallback | Verify explicit static spreads are effective; optional candles can recover on the same controller |
| `volatility_paused` | Keep the service running and inspect fresh NATR, required prices and working-order cancellation. Recovery needs distinct completed candles plus the configured delay; restarting/profile switching does not clear the pause |
| `volatility_checkpoint_pending` | Wait for owner/account identity or durable transition confirmation. Check DB/ownership health if persistent; do not bypass the final-send gate |
| `volatility_pause_policy_bound` | Restore the saved market defense policy in YAML and let it recover, or arrange operator-reviewed maintenance. The API cannot reset this latch |
| Unknown fee basis | Inspect fee/currency observations; new quotes wait until the basis is usable |
| Spot capacity exhausted | Inspect recorded outflow and reserved BUY amounts; capacity is reevaluated as the rolling window/cashflow changes and terminal orders are proven |
| Only one spot quote side | Inspect observed cash inventory and skew target; zero allocation may be an intentional policy result |
| Drawdown or unresolved-effect HALT | Stop/review exposure, orders, fills and fees against exchange truth; follow the existing operator-reviewed recovery procedure |

For a Spot BUY budget wait, compare the last proposed cost with the remaining
allowance in Capital Protection. The [pacing and estimate rules](life-mm-controls.md#optional-spot-buy-pacing)
apply to Demo and Live.

For `mm_spot_withdrawal`, match `withdrawal_policy` to `withdrawal_reasons`
in executor order. A `quote_policy` withdrawal distinguishes price bounds,
the configured spread floor, volatility defense and the actual maker fee.
Only fully acknowledged and independently funded Spot cash SELLs qualify
for the extended read age during a USDT mark dispute with unchanged cash
principal and effective availability.
That SELL hold ends at the earlier of 300 ms from the first dispute and 1.3 s
from the signed read. BUYs and other disputes retain the 1 s signed-read
bound. For an overlapping read on an unchanged book, see
[resting orders during a signed recheck](#resting-orders-during-a-signed-recheck).
No new quote can use the disputed balance.

A complete native Spot BUY execution may finish its spending reservation without
another REST lookup only when its exact order/trade identities, quantities,
execution prices and original fees match the recorder's committed projection.
Filled flags or approximate totals alone do not qualify. Ownership, account
binding and recorder health are rechecked. This removes a redundant dependency
when switching profiles; it does not refund already-spent USDT. Canceled,
partially filled, uncommitted or conflicting orders still require full terminal
readback and retain the existing shutdown deadline/fence if proof is unavailable.

`spot_terminal_proof_wait` logs the affected order, fixed proof stage and exception
type without raw provider errors. `service.incidents` uses the corresponding
`spot_outflow_terminal_*` reason so an unresolved proof can be distinguished from
a spending cap. Do not clear protective state to make this wait disappear.
The regular poll verifies terminal orders in batches of up to four. After the
first successful batch, the active owner budgets extra batches for at most one
queued BUY ladder. Further arrivals cannot extend this budget. Unverified orders
keep their reservations until the next poll. Failed proofs retain their stage
incident and retry backoff.

Funding a wallet does not erase recorded trading outflow. A local cancel request
alone does not release uncertain reservations. Restart does not reset HALT or
bound policy/peak state. The admin [reviewed recovery API](fe-integration.md#admin-recovery)
can preview and repair proven technical incidents while stopped; it cannot force
risk resets or bypass missing evidence. Follow [ownership/recovery operations](postgres-runtime.md)
for blocked cases and maintenance; resolve provenance and pending effects rather
than changing only the halt flag.

For a future thin LIFE listing, choose the bounded bootstrap policy before that
session using its guide and required risk bindings. The BTC strict preset does
not synthesize outside liquidity or automatically turn bootstrap on when blocked.

### Effective behavior

| Setting | Demo value and effect |
| --- | --- |
| Environment | `demo`; dedicated Demo credentials for both connectors |
| Persistence | Pre-migrated PostgreSQL, `ENABLE_AUTO_MIGRATION=false`, `BOT_ID=hummingbot-demo` |
| Control | Basic Auth admin API enabled; username/password required |
| Markets | BTC-USDT on `okx` and `okx_perpetual`; API selects spot/perpetual/both |
| Quote allocation | 100 USDT per market, combined maximum 200 USDT |
| Follow market | BTC-USDT 60%, ETH-USDT 40%. Spot quotes at 0.10%, 0.20% and 0.40% per side. |
| Follow token | AVAX-USDT 100%. Spot quotes at 0.10%, 0.20% and 0.40% per side. |
| Sideways | Uses `session_start_mid` as the anchor. Spot uses ten levels per side from 0.30% to 1.56%, with 56% of each side's allocation in the three closest levels. |
| Random | Equal selection among the three profiles, ten-minute steps |
| Sessions | Default 30 minutes; accepted duration 60–7200 seconds |
| Quote guard | Strict, 200-bps deviation limit, 100-bps resume boundary, five-second recovery delay |
| Drawdown | Global 2,000 USDT, per controller 1,000 USDT from covered V2 PnL peaks |
| Spot outflow | BUY limit off at first binding. When enabled, the cap is 1,000 USDT per rolling hour. The reservation fee allowance is 1%. |
| Maker fee floor | Enabled on both markets |
| NATR | Enabled, completed one-minute candles, length 14, target 0.01, multiplier 0.5–3 |
| Candle fallback | Spot uses the selected profile's base spreads. Perpetual uses 0.1% and 0.2%. The fee floor applies to both. |
| Spot inventory skew | Enabled; target 50% BTC share of observed BTC+USDT cash value, range multiplier 1 |
| Perpetual | HEDGE/CROSS, leverage 1; long/short/gross caps 0.05/0.05/0.1 BTC |

For a previously bound Demo account, check `spot_outflow.buy_limit_enabled`
in the admin status. To change it, [review and confirm the switch while stopped](life-mm-controls.md#turn-the-rolling-spot-buy-limit-off-or-on).
If Demo already has a different Spot amount bound to its account, stop the session
before deploying and [review and confirm the limit change](life-mm-controls.md#review-a-deployed-spot-limit-change)
through the admin API before restarting. The rolling window retains its recorded fills.

`total_amount_quote` limits proposals; the spending cap, actual account balance,
inventory/exposure limits, post-only checks and ownership fence remain independent.
The drawdown limits are not wallet-equity stops. Inventory skew uses account cash,
so an imbalanced Demo wallet can reduce one quote side to zero. Adjust its target
for the test wallet if two-sided quoting is required. A lack of fills is possible:
the fee floor and spreads remain enabled and the bot never forces a match.

BTC uses strict external-depth qualification. Listing bootstrap is intentionally
absent from this liquid-market preset; use the existing
[bootstrap guide](life-mm-controls.md#listing-bootstrap) and offline simulator for
empty/own-only LIFE books. Perpetual has no spot-cash inventory skew.

In the current HEDGE preset, both quote sides open positions. Refresh and filled
entry handoff keep the position; an opposite-side quote opens the opposite hedge
leg rather than reducing the first leg. Gross exposure is the sum of absolute
long and short amounts. Under the former 0.005/0.005/0.008 BTC policy, long 0.0030 BTC plus short
0.0049 BTC left only 0.0001 BTC gross headroom and blocked larger new entries on
both sides. The operator revised the Demo policy to long 0.05, short 0.05 and
gross 0.1 BTC; the same whole-entry reservation checks still apply. A restart does not
clear these positions or create headroom. Continuous inventory reduction needs
an explicit close/reduce policy; it is not provided by this entry-and-hold preset.
The existing Disconnect workflow can close managed perpetual positions and verify
them before detaching credentials; reconnecting the same account preserves history.

### Build and run locally

For local API/FE integration, use one service container (two CPUs / 2 GiB) plus
the existing persistent PostgreSQL container. Keep `ENV=dev` for Swagger,
`OKX_TRADING_ENV=demo`, `DB_POOL_SIZE=5`, admin API enabled and JSON/INFO logging.
Bind HTTP only to `127.0.0.1:8080`; the browser URL and authenticated Swagger path
are listed below. `ADMIN_CORS_ORIGINS=*` is the current local default. The FE still
uses Basic Auth; no application token/login session is issued.

The [current-image Demo evidence](../reports/demo/okx-demo-current-image.md) verifies
this two-CPU runtime with preserved private policies/history, all three profiles
in spot/perpetual/both, real Random rollover and active restart. It records exact
terminal orders and unchanged retained positions, with no natural new fills;
positive new-fill/original-fee processing is explicitly outside that observation.

Start the service stopped, verify API/status first and use an explicit short
timed session only when testing trading. Merely enabling until-stopped permission
in YAML does not require a continuous session. Existing DB desired state must be
checked before starting a replacement service: saved running intent can resume.
Use the current tested runtime rather than an old stopped container's image.

Reuse the matching private environment, catalogue and DB from an existing Demo
account when they already hold positions/policy bindings. Do not overwrite those
files with the public example or reduce/reset their bound limits to simplify FE
testing. Preserve the original `BOT_ID`, controller IDs and policy values. The
public example is for a separately reviewed new setup, not an upgrade command.

Use a dedicated Demo account and PostgreSQL database with known exposure/history.
The service reconciles existing exchange positions and orders before trading.
An empty DB does not establish provenance for an account's existing positions.
Keep the corresponding DB when preserving positions. Drawdown/outflow policy
bindings persist; changing account, pair, policy or controller IDs requires the
existing reviewed maintenance process, rather than resetting HALT or deleting rows.

Copy the environment example outside the repository and fill its database URL,
admin password and six Demo credential fields. Leave the shared/private files
used by earlier acceptance runs separate:

```sh
mkdir -p "$HOME/.config/hummingbot"
cp deploy/cloudrun/demo/env.example "$HOME/.config/hummingbot/cloudrun-demo.env"
chmod 600 "$HOME/.config/hummingbot/cloudrun-demo.env"
```

The example DB host `host.docker.internal` assumes Docker Desktop and an existing
host PostgreSQL instance. Set a reachable host for the actual Docker network.
Provision the database/role using the existing [PostgreSQL guide](postgres-runtime.md).

The Demo preset uses `ADMIN_STATISTICS_CACHE_TTL_SECONDS=15` for daily history
charts. The shared application default remains five seconds. A longer interval
reduces repeated history aggregation and retains the original observation time;
current balances, positions, trading guards and admin controls use separate
paths. Set this through the environment file when preparing a new setup. The
local [measurement report](../reports/README.md#historical-records) (Git: `reports/investigations/mm-process-isolation-experiment.md`) records
the tested resource shape and remaining acceptance limits.

Build the normal runtime first if it is unavailable or its runtime source changed.
Then add only the public Demo configuration layer:

```sh
# Existing runtime: make build-cloudrun
make build-cloudrun-demo
docker run --rm --name hummingbot-demo --platform linux/amd64 \
  --read-only --tmpfs /tmp:rw,nosuid,size=256m --cpus 2 --memory 2g \
  --env-file "$HOME/.config/hummingbot/cloudrun-demo.env" \
  --publish 127.0.0.1:8080:8080 hummingbot-cloudrun:demo
```

`CLOUDRUN_IMAGE` selects the base and `CLOUDRUN_DEMO_IMAGE` selects the output tag.
Both image settings and the environment example explicitly choose Demo. Runtime
environment values can override image defaults; retain `OKX_TRADING_ENV=demo`.
The inherited UID, command, SQL and Python runtime are unchanged. No secret or
local `.env` is copied into the image.
The base and Demo tags share runtime layers. Run the Demo image for this preset;
building its base does not start a second bot container.

A fresh DB starts stopped. Inspect `/startup`, `/live`, and the authenticated
`/api/v1/admin/status`; `/ready` waits for active trading. Open the Basic Auth
Swagger UI at `/api/v1/admin/docs`. For a fresh version-zero database, this
starts both markets for 30 minutes; otherwise use the actual `control_version`
from status and a new idempotency key:

```sh
curl --fail-with-body --user demo-admin \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: demo-first-start-001' \
  --data '{"action":"start","expected_version":0,"market_mode":"both","selection":"fixed","profile_id":"follow_market","duration_seconds":1800}' \
  http://127.0.0.1:8080/api/v1/admin/commands
```

`curl` prompts for the admin password. Use `selection: random` instead of the
fixed selection/profile fields to draw from the configured `random.profile_ids`.
Switch/stop require the current session ID and control version; follow the
[admin API contract](fe-integration.md). A command receipt is not proof of quote
admission: inspect its completion and the market readiness/reason fields.

### Startup sees an untracked pending order

Native cold restore deliberately excludes canceled orders from the active tracker;
their ledger/history remains. The account pending-list can temporarily disagree
with that terminal state. Startup permits a bounded GET-only visibility check for
at most10 locally acknowledged zero-fill limit cancellations in the same
configuration. Order/exchange/instrument/side/size/price identities must match,
the individual status must be canceled and the scoped fill list empty, both before
and after the pending entry disappears. There are at most five pending-list
rechecks one second apart inside the existing30-second startup deadline.

Unknown identities, fills, conflicting reads or an entry still pending retain
HALT. Startup never cancels/resubmits those untracked identities or clears an
existing HALT. Rejection logs bounded client/exchange/instrument identifiers and
stores `recovery_state.startup_untracked_orders`, including control version and
owner generation, for technical investigation. No credential payload is logged.
Use the existing Stop → Check → reviewed Recover workflow for a retained HALT.

### Busy submission with unknown outcome

HTTP429/OKX50013 means the venue is busy; it is not a local spread guard rejection.
Treat a request already passed to transport as unresolved until positive order
evidence or reviewed reconciliation proves its outcome. A single 51603 lookup
and an empty recent fill page do not establish that proof. See the official
[OKX request-expiry contract](https://www.okx.com/docs-v5/en/#overview-transaction-timeouts);
the request deadline does not by itself prove there were no earlier fills.

Managed order creation keeps its pending tracker entry and records
`order_submission_uncertain`, rather than publishing a false OrderFailure that
prompts retries. Late native status/fills are still processed. Supported managed
MM maker entries now enter automatic reconciliation with new shared-account risk
paused, without latching a manual HALT. A bounded read-only worker proves the exact
order and complete original fills before reopening admission under current
ownership/session/control/credentials/readiness. Unknown/not-found stays paused;
the worker never resubmits an uncertain POST. Known cancel transport failures use
the same proof path; an ACK of the cancel request is not terminal evidence.

Authenticated OKX order POSTs use a separate connection pool with a two-second
idle timeout. A transport failure before response headers emits
`okx_order_transport_error` with `connection_reused`, `headers_sent`,
`elapsed_ms` and `error_type`. These fields cannot prove exchange acceptance.
The transport never replays a POST or follows a redirect.

During scoped recovery, the recovery worker schedules status reads for the
quarantined pending create, including a pending cancel without an exchange ID.
Normal cancel polling continues when the exchange ID is known.
Fill reads, private updates and polling for other
orders continue. On retry, if both the direct lookup and terminal history miss,
the worker checks authenticated open orders. Orders on the same connector share
one discovery scan per retry round. A unique match must pass identity, timing
and order-term checks. The worker verifies fills and reads status again before
committing the result. An empty scan leaves the reservation in place.

Funded Spot cash SELLs still require a verified balance. When two local creates
overlap before transport, each accounts for the other's full amount and fees.
A missing original debit for an already submitted peer still blocks the SELL.
For `okx_wallet_recheck`, compare the asset and both native timestamps. Repeated
reports of the same balance conflict can share a pending signed read even if
USD marks or decimal formatting change. The serial balance reader can recheck
while order requests are still in flight. After a strictly later signed recheck,
an exact replay against the same verified currency observation cannot renew
freshness or trigger another withdrawal. New amounts or timestamps still require
verification.

For a Spot dispute, `wallet_cash_split` compares private available cash plus
frozen cash with total cash. `above_cash` and `below_cash` identify the direction
of a mismatch without recording balances. Even `balanced` requires a signed
recheck before new orders can use the wallet.

For a Spot conflict, `wallet_cash_change` reports `freeze` or `release` only
when the cash principal and the gap match the signed observation. It describes
the direction of the change and cannot identify the order that caused it.
`principal_changed` identifies a change to total cash. `residual_changed`
means the gap changed with total cash unchanged. `equity_only` indicates
that cash and its allocation stayed constant while equity changed.
Routine Spot freezes, releases and USDT equity updates can log at INFO
when the clocks and cash split agree with the signed evidence. Check both
INFO and WARNING for recheck counts. Both still require signed verification.
`wallet_refresh_action` records what was requested. Values are a wallet
read (`wallet`), a request for order checks too (`full`), or a request
sharing pending work (`coalesced`). Count actual REST requests separately.
A signed read that confirms all disputed currencies can clear a pending
wallet-only wakeup. Fill confirmations and full sweeps remain scheduled.
A wallet-only poll yields one event-loop turn so buffered BTC
and USDT updates can share a single request. An update arriving after the
request begins still needs evidence covering that update.

A Spot wallet request for order checks can skip healthy open orders if
a full sweep started less than five seconds ago and completed. The connector
checks WebSocket freshness against wall time at dispatch, since a frame can
arrive between strategy ticks. Scheduled sweeps, stale or future timestamps
and pending fill confirmations still require the full check. Compare deltas
of `wallet_urgent_polls_total` and `wallet_open_peers_skipped_total` within
one process. The second counter counts orders skipped across those polls.

If a signed Spot read starts after a USDT allocation change, later updates
to equity and frozen funds together can share that read. Total cash, both
availability limits and the currency timestamp must stay unchanged. The
signed response must be strictly newer than the last frame and match all
its amounts. A change and reversal of either availability limit still
requires a fresh read. This optimization cannot confirm a fill.

On a Spot-only account, a first USDT valuation update may change available
equity while it stays at or above the same available cash limit. The wallet
remains blocked until a signed response confirms the amounts.
`wallet_cash_capped` identifies this case on `okx_wallet_recheck`. Existing
SELLs may bridge the 1 s boundary only if the dispute began before expiry,
no fill check is pending or in progress, and signed free base still covers
every SELL including fees. A repeated frame cannot extend the wait. An in-flight
read can settle this case when the currency timestamp is unchanged, the
account timestamp is strictly newer than the frame and every amount matches.
`wallet_capped_equity_matches_total` counts these matches as a subset of
`wallet_inflight_matches_total`. This does not establish fill coverage.

If a debit changes during a signed read, the reader still retries. An
identical WebSocket update during that retry can settle with the retry
when both signed responses agree with the repeated amounts, including
frozen cash. The retry must start after the last change and cover the
latest frame with a strictly newer account time. A pending fill, a cash
excess or an unresolved sibling prevents this shortcut. The connector
counts these matches in `wallet_retry_matches_total`, a subset of
`wallet_inflight_matches_total`. Compare counter deltas within one process.

When WebSocket reports a new USDT currency timestamp first and REST
disagrees at that same timestamp, check `wallet_overlap_retention` on
`wallet_signed_dispute`. A true value means the signed account time is
later than the private update and both cash allocations can be checked.
The controller uses the lower free balance across both rows for the
existing 300 ms hold. Insufficient USDT withdraws BUYs while independently
funded SELLs may remain. Another disputed currency or a pending fill
rules out this hold. New orders still wait for a separate signed read.

On Spot, a change in USDT equity or its frozen allocation can arrive
without any change in total cash, available cash or available equity.
For a first, dated equity change with those amounts unchanged and a
valid cash split, the connector can keep the normal order polling
schedule while it fetches the signed balance. This requires a healthy
private stream and no urgent order or fill check. A scheduled full sweep
still runs. Wallet-only reads never postpone the next sweep.

On a Spot-only USDT wallet, `wallet_cash_capped_marks_total` counts
order-backed updates where the REST and WS values of `eq - upl` differ.
Both values must independently lie in the range
`0 <= (eq - upl) - cashBal < 0.00000001` USDT. The anchor stays at the
signed cash balance across successive WS frames. The subset counted by
`wallet_signed_surplus_marks_total` starts with a positive REST residual.
A WS mark can move in either direction within this range.

This requires changed `upl`, unchanged cash, available cash, available
equity and order margin, with positive available cash limiting spending.
The acknowledged orders and committed BUY reservations including fees
must still be verified. The connector retains the signed expiry, discards
the old frozen balance and gives no credit for a surplus or a fill.

For differing values, `wallet_mark_blocker` identifies a shortfall on REST
(`signed_basis`) or WS (`lower_basis`), or a residual at or above the
limit on REST (`signed_gap_limit`) or WS (`gap_limit`). Any of these
requires a signed read. `wallet_mark_gap_band` measures the distance
between the two values, which may be small even when both are far from cash.

With an open maker order or a queued create batch, a managed Spot-only
controller can request one early signed refresh per snapshot. The initial
threshold is 700 ms from the start of the last signed read. After four
samples, the controller subtracts the p90 duration of the last 16 accepted
dated reads plus 25 ms, down to a minimum threshold of 500 ms. If fewer
than two request slots remain, it waits until 700 ms and checks capacity
again. Urgent fill and dispute checks keep their own schedule. If either
preempts a due refresh, the controller rechecks eligibility within 50 ms,
up to the original one-second proof deadline. This schedules a wakeup only.

On `okx_wallet_recheck`, compare `wallet_read_age_ms` with the target
`wallet_prefetch_after_ms`. A zero `wallet_read_p90_ms` during warmup means
the initial threshold applies. `wallet_read_in_flight` means a request is
outstanding. Only accepted evidence can renew a snapshot.

For overlapping wallet disputes, `okx_wallet_recheck` and wallet-triggered
`mm_spot_withdrawal` can include a breakdown of `wallet_episode_ms` from the
first unresolved currency. `wallet_reader_wait_ms` measures the wait for
the first signed read. `wallet_rest_ms` covers time awaiting requests,
including rate limiting and only the overlapping portion of an existing read.
`wallet_followup_wait_ms` covers the remaining time, including gaps between
attempts while proof is missing. `wallet_episode_reads` counts attempts.
These connector-wide timings do not extend an individual order's deadline.

During an ordinary USDT recheck, a managed Spot-only session can keep existing BUYs
for up to 300 ms from the first dispute, with a maximum signed read age of
one second. Each must have an exact committed ACK and an unfilled reservation
for the current account and session. The lowest available USDT cash or
available equity across the original signed row, private updates and lagging
signed reads must cover the entire BUY ladder again, including fees. A pending
BUY requires separate transport evidence below. A shortfall withdraws BUYs while independently
funded Spot SELLs can remain within the original wait.

#### Resting orders during a signed recheck

At the 300 ms deadline, the controller checks whether an independent
reservation still covers each acknowledged, unfilled Spot maker order.
This requires a signed read that overlapped the private update, advanced
account time and corroborated unchanged principal at the same currency
times. If a second private update arrives during the first urgent GET,
use that latest update to check overlap. The first update still fixes the
deadline, and every intermediate balance counts towards the free cash floor.
The first follow-up GET must have started after the latest disputed
frame and before the original deadline, and must still be in flight.
The signed book must still match the owner, account, session, tracker
generation and order terms. Any fill since the original read blocks this path.

The lowest free balances must independently cover the full debits and fees
on their respective sides. Each kept order needs its own committed ACK.
At the next check, a shortfall withdraws the affected side and a missing
individual ACK disqualifies that order. Losing the shared book proof
disqualifies the whole book. Reservations remain charged until settlement.

This proof expires at the earlier of 300 ms from the follow-up GET start
and one second from the original signed read start. Retries cannot renew it.
It cannot authorize a new order, confirm a fill or clear the dispute.
For example, a follow-up starting 90 ms after the conflict can protect existing
orders until at most 390 ms after the conflict. Check `mm_spot_resting_read`
for the BUY and SELL counts kept on the first such decision per read. A later
`mm_spot_withdrawal` can still occur if the read stalls or evidence changes.

The outflow projection includes a BUY reservation and fees as soon as
intent admission reserves them. To assess the other, acknowledged BUYs,
the controller counts that hold once, both before dispatch and while
waiting for the exchange ACK. The active task, session, native order and
hold must match. Before dispatch the task must also own the exact executor
and level. A proposal without an intent still consumes its full budget.
This check cannot turn a pending BUY into a working order or release its
reservation.

After a wallet withdrawal, managed OKX Spot controllers normally restore one
level per side every 200 ms for two seconds from the first replacement batch.
This gives both sides a chance to quote before rebuilding depth. Repeated
withdrawals of the same level at the same price within five seconds delay
that price by 0.5 s, then 1 s, then at most 2 s. A new price can still use
the next available turn. The dashboard reports `wallet_requote_wait` during
these delays. Each turn recomputes the quote and runs the normal admission
checks. Cancellations and fill processing continue throughout.

A completed entry can be handed off in the same cycle as a wallet withdrawal.
The first replacement batch on that side can include proven filled levels
together, even when other levels on the same side were withdrawn. Each
such peer must match a tracked, acknowledged OPEN maker order with no fills.
Only completed levels can skip the remaining 200 ms interval from a previous
batch. In `mm_spot_withdrawal`, `wallet_handoff_levels` counts the price
levels eligible for this priority. Use order history to verify actual sends.
A stale report
requires a match against the current executor, order, session and level.
Missing or ambiguous evidence keeps ordinary pacing. Wallet verification,
position handoff, fee checks and same-price backoff still apply.

Available plus frozen USDT may fall short of total cash by a varying amount.
`wallet_cash_gap_match` reports whether this difference matches the signed row.
The difference contributes nothing to spendable funds. If a gap occurred, even
a return to zero requires a post-dispute signed read before new orders can use
the wallet. A changed cash principal, missing evidence, an overstatement or an
expired deadline still blocks retention under the corresponding safety checks.

During a USDT retry, an equity-only update can be confirmed without a
third request if both signed observations agree on cash, availability
and frozen funds, and the latest signed response matches the full private
row with a strictly newer envelope. The split must have remained unchanged
since before the retry. Any outstanding fill verification blocks this
shortcut. No update extends the original 300 ms dispute deadline.

The same comparison applies to the Spot base asset. If any signed or private
row shows a shortfall in the cash split, the lowest free cash or available
equity seen across the dispute must cover every SELL again, including the
original fee reservations and orders awaiting cancellation. A missing debit
or insufficient funds withdraws the SELLs. Independently funded BUYs can stay.
Returning to a balanced split cannot erase a prior shortfall, extend the
300 ms wait or allow an overlapping REST read to clear the dispute. New
orders still require signed verification and the normal admission checks.

For the Spot base asset, `above_cash_sub_lot` means that available plus frozen
exceeds cash by less than the pair's quantity increment. Compare
`wallet_cash_split` (private update) with `wallet_signed_cash_split` (REST).
The signed classification is `unverified` when no usable split was recorded.
The classification describes the size of the discrepancy, not its cause.

During this recheck, an acknowledged, unfilled SELL can stay only if the
lowest free balance still covers all SELL debits and fees after subtracting
the entire excess from each affected sample. A later balanced row cannot
erase a shortfall. The excess alone cannot extend the ordinary 300 ms wait. A missing lot size
or an excess of one lot or more blocks this exception. This proof cannot
confirm a concurrent read or authorize a new order.

During a base cash discrepancy, a Spot request already in transport can
wait for its ACK within the same deadline. The active task, native order,
session, generation, executor and level must match. Free base after the
deduction must independently cover the entire SELL ladder. A BUY also
requires free USDT to cover the full BUY ladder with its original fees.
An outstanding fill, an unverified task or a send marker alone cannot
use this exception. No reservation is released while waiting.

The same checks continue while the tracker records the correlated create
ACK (`recording_ack`). The original submit task must still own the sent
intent. A private update requiring a status poll rules out this wait.
Only the committed tracker update can publish an OPEN order. An error
or cancellation clears the temporary marker.

A cash SELL already in flight can wait for its ACK during a USDT gap
when the signed base row remains verified, its cash split is exact, and
free base alone covers all SELL debits including fees. The original
deadline still applies. This exception grants no permission to send.

When a delayed USDT valuation overlaps an unchanged cash update, the
controller checks already acknowledged quotes on each side independently.
With no pending fill or handoff, a signed base residual can use the same
conservative cash test described above. A shortfall on one side withdraws
that side while verified peers can stay until the original deadline.
For a controller-wide `collateral_unverified` stop, inspect `retention_detail`.
`base_not_signed`, `base_cash_split_unverified`, `sell_cost_unverified` and
`quote_cover_unverified` distinguish missing evidence from a pending fill.

In `mm_spot_withdrawal`, `reason_code` identifies the trigger for the
evaluation. Read `withdrawal_reasons` in the same order as the executor
references in the message. A controller-wide withdrawal can include
levels that already require refresh or violate the price policy. If
verification fails before individual decisions are available, the log
uses the controller's denial reason for every affected level.
In `withdrawal_stages`, `fill_handoff` marks a completed entry included in
the stop batch. Count actual cancellations using the final order statuses.
`retention_detail=entry_lookup_unverified` indicates that a first-attempt
report could not be matched safely. An executor that retired before any
preparation can be excluded from this check only after the owner confirms
its identity and absence of any order attempt or exposure. All native
orders must still reconcile.

For a slow replacement, inspect `retry_waits` in the submission diagnostics.
The [timing report](../test/e2e/offline/quote_timing.py) separates a rejected
attempt from its retry. A `level_price_occupied_*` suffix identifies a live
order, pending create, pending cancel, queued proposal or active executor.
Only repeated observations measure time waiting for that reason.
`retry_between_observations` measures the gap between samples without
assigning it to an order, the exchange or an engine stall. Compare
`max_retry_cycle_gap_ms` with the first and last cycle of the latest retry.

During a wallet recheck, a Spot level that reaches `executor_refresh_time`
is withdrawn with reason `quote_refresh`. The controller keeps its full
reservation while cancellation is pending and checks the other levels against
the same wallet deadline. A late fill still triggers a check of the entire
affected side. Invalid timestamps or a session mismatch still invalidate the
whole retention plan.

Managed Spot depth uses one window for startup, profile changes, refreshes,
fill replacements and a single side reopening against working quotes. It
targets four outstanding entries across both sides, or two when opening
after a recent wallet recheck. An entry counts before it gets a tracker ID.
An acknowledged OPEN frees one slot, even for a short tail. If all slots
belong to one side, the opposite side can submit one eligible entry.
Withdrawals do not wait for a free slot.

The controller alternates sides under contention and favors the highest
bid and lowest ask within each side, subject to inventory and verified fill
priority. A queued replacement consumes priority only for its own level.
Each turn recomputes deferred levels and checks funds and prices again.
The dashboard reports `proposal_pending_confirmation` while levels wait.

Up to four consecutive prepared Spot makers on the same pair and session
can share a PostgreSQL authority read and reuse an idle connection. A
different writer, a newer outflow projection or evidence older than 50 ms
requires a fresh read. Each order still needs its own admission, durable
send marker and dispatch check. A shared observation requires the marker
to verify the control row version and exact pending order set. If that
conditional update affects zero rows, the writer can repeat admission once
with a fresh read. An unknown commit outcome never allows this retry.

The recorder can group compatible OPEN acknowledgments already waiting
across one contiguous group of up to four final checks and transport writes
with at most one transport receipt. The skipped writes keep their order.
Each send still requires its own final authorization.

An executor may finish before its last running report is replaced. During
that gap, an exact zero-fill cancellation or rejection for the reported order
lets funded peers remain in place. The controller still reserves the retired
order's full budget until the report catches up.

The recorder can commit the final Spot execution while the tracker still
shows an open, partially filled or canceling order. During a wallet recheck,
the controller can retain independently funded opposite quotes if the
executor and tracker reference the same order and committed receipts cover
its entire quantity. This window ends at the earlier of the wallet deadline
and 300 ms after the last execution commits. Duplicate fills cannot extend
it. The affected side stays reserved and terminal verification continues.

A full fill can leave the tracker before the controller receives a new
report. The controller checks the original session, executor, level and
order against the cached terminal order and its complete execution
evidence. It withdraws the affected side and can keep independently
funded quotes on the opposite side until the original wallet deadline.
The fill still consumes its budget through the normal handoff. The
connector broadcasts completions to all executors, but only the owner
checks the completion against its entry. Identical callbacks count once.
A conflicting completion or a late completion on a canceled attempt
prevents the executor from claiming zero exposure. A callback alone
cannot prove a full fill or release a reservation.

For `order_identity`, `retention_detail` identifies the first failed
check. Match `retention_executor` to the hashed executor ID in the
withdrawal list or earlier quote logs. Missing or invalid report IDs
(`entry_ids_missing`, `entry_ids_invalid`)
differ from a reported ID absent from the tracker (`entry_not_tracked`).
Check `entry_scope_mismatch`, `entry_conflict`, `entry_state_unverified`,
`entry_price_mismatch`, `entry_size_unverified` or `entry_data_invalid`
against the matching native order. `entry_fully_executed` indicates a
tracked order with no remainder that failed the bounded handoff checks.
`terminal_fill_unverified` or
`terminal_report_mismatch` means that terminal evidence could not be
reconciled with the report. A withdrawal log records a request. Confirm
the final outcome in order history.

A local Spot create can wait for that same wallet proof before dispatch. It
must still belong to the exact active task, session, executor and price level.
The controller counts its full reservation and honors the original deadline.
For a SELL still waiting to record its first intent, the controller can use
the current maker fee to reserve its full debit. Once the intent exists, a
current fee cannot replace a missing original reservation.
A stop or the start of the send journal write ends this exception. The final
gate rechecks the wallet, limits and order terms before transport.

An unsent OKX Spot maker BUY or SELL can wait up to one second per gate
for a position checkpoint. It keeps the same client order ID and releases
the writer while waiting. A prepared BUY retains its original outflow
reservation. Each wakeup rechecks admission. A timeout retires the attempt
without sending it or retrying the same quote under a new ID.

Intent admission and final authorization each use a single 300 ms budget
for wallet, fill and Spot BUY outflow checks. When the bot already knows
that another BUY needs terminal confirmation, an unsent BUY waits before
joining the database writer queue. A SELL can still proceed if funded.
Every wakeup requires fresh admission, including a check for wallet changes
during reconciliation. A second dispute uses only the time remaining in
that stage. The send marker ends eligibility for this wait.
A signed read that starts after a wallet-only wakeup can satisfy it directly.
A concurrent fill still schedules a separate confirmation.

After two stale signed replies, the final wallet retry normally waits 100 ms.
While Spot quotes are eligible for retention, the retry reserves the last
read's duration before the earlier of the snapshot and dispute deadlines.
It waits up to half the remaining slack, capped at 100 ms. A scheduled retry
grants no trading permission and extends neither deadline.

In submission traces, `recorder_lock_wait_evidence.writers.order_failure`
measures time spent waiting behind another order's failure resolution.
This includes persisting a local rejection before dispatch.
On `order.submit`, `dispatch_state=blocked` identifies a local block before
dispatch. `dispatched` means the request reached the transport boundary.
Only exchange evidence can confirm acceptance. If neither is established,
the field is absent. Compare `blocked_resolution_ms` or `failure_resolution_ms`
with `failure_publication_ms` to separate resolution from tracker publication.

For a local refusal, `blocked_gate` distinguishes initial admission
(`intent`), final authorization (`final`) and the recheck after the durable
send marker (`dispatch`). Check `blocked_reason` first. A positive
`wallet_pending` only counts outstanding currency checks. For example,
`executor_stopping` can coincide with an unresolved balance. A Spot maker
entry blocked by the wallet after the marker can return to the controller
once its unsent rejection is durable and zero execution is proven. The
controller must verify current balances and session authority for a fresh
proposal. The marked identity is never resent.

During the first second of `own_depth_recovering`, a newer Spot book
wakes the controller with a 125 ms polling fallback. Two distinct newer
books must still qualify. A notification alone cannot restore quoting.

`mm_spot_resting_depth` records the BUY and SELL counts kept during a
[single disputed price](life-mm-controls.md#quote-guard-recovery-and-observations).
New sends stay blocked. The hold ends by 250 ms from the first disputed
book or one second from the signed read start, whichever comes first.
A wallet dispute ends eligibility immediately. If an ACK precedes the
executor report, the controller checks the local first attempt against the
session, controller, executor, level and order before counting it. A stop
can still target that attempt if the ACK becomes unverifiable.

For OKX order submissions, `throttle_wait_ms` measures the wait for API
capacity separately from final authorization. A local refusal at that gate
releases only the request's own capacity. A failure after dispatch still
counts against the rate limit.

After a Spot fill, all levels share four 250 ms retry delays and up to eight
one-second delays while confirmation is still needed. In replacement traces,
`base_wait_at_ns` and `quote_wait_at_ns` record when each currency was first
observed blocking the handoff. Checks stop at the first unverified currency.
Ordinary polling continues after that. Both currency clocks must cover the fill.

If a fill races a quote withdrawal, `shutdown_account_wait_at_ns` and
`shutdown_account_ready_at_ns` bound the executor's account recheck.
`report_deferred_at_ns` and `session_deferred_at_ns` mark the first account
notification held for report recovery or session admission, respectively.
These timestamps do not prove when OKX first had usable balances. On recovery
the executor checks current evidence again, even if the account stream is quiet.

MM submissions need more than 250 ms remaining before the step and session
deadlines, including after the send marker commits. The venue deadline is unchanged.

A proven zero-fill rejection can retire individually
while its executor report catches up. A missing order alone proves nothing.

### Automatic recovery of uncertain Spot orders

`MM_AUTO_RECOVERY_ENABLED` defaults to `true` on both Demo and Live. On Live,
the supervisor can stop a session and restart real trading. Set the flag to
`false` to require manual review after escalation. Read-only reconciliation
continues in either case. Replace any previous `MM_DEMO_AUTO_RECOVERY_ENABLED`
setting with the new name before rollout, especially if it was set to `false`.

The supervisor requires `MM_SCOPED_RECOVERY_ENABLED=true` (off by default),
`EXCHANGE_CREDENTIALS_SOURCE=postgres_kms`, an active Basic admin API and
a reviewed checkpoint predating the order. It uses the local admin API for
Stop, Check, Reset and Start. The API process and trading owner must match
the environment and revision selected at startup throughout recovery.
Only continuous Spot sessions with an unchanged profile catalogue qualify.
A timed session, HALT, incomplete scope or unverified owner prevents intervention.

Every 30 seconds the supervisor checks for one to eight unresolved Spot maker
orders after escalation to operator review. The most recent read for each
order must be inconclusive due to absence. A temporary read failure keeps
the batch waiting. Before Stop, the supervisor checks the exact pending set,
each receipt and the time window of every send against the reviewed checkpoint.
An unsupported reply or an unsettled send keeps the whole batch waiting.
Stop withdraws remaining quotes. Check and Reset each verify the entire
checkpoint and exact order set. A late ACK, fill, open
order, changed scope or additional repair blocks the batch. Start restores
the same fixed profile or random selection policy only after confirming
all reviewed orders have been resolved.

An interrupted supervisor can continue from its own recent Stop and operation
receipts for up to 20 minutes on the same revision, environment, session,
configuration and control sequence. A manual Stop, unrelated command, failed
operation or expired review cannot authorize a new Start. Check the latest
operation and the logs for `order_recovery_skipped`, `order_recovery_blocked`
and `order_recovery_interrupted` if the session remains stopped. The
`automatic_recovery.order_ids` and `retry_count` fields show the isolated
scope and scheduled retries. Earlier owners may publish only `order_id`.

Two busy order responses (OKX 50013 or HTTP 503) within two seconds briefly
pace new entries before intent admission. A single order HTTP 403 triggers
the same pacing immediately. Cancellation, cleanup and closing orders remain
available. The original POST is never retried by this mechanism.

A bare HTTP 403 or 504 response carries no confirmed order outcome. Keep
the reservation until exact-order, history, open-order, fill and exposure
checks have all succeeded. If a previous Check already failed and the
session is stopped, use a fresh Check for the complete pending set on the
updated revision. A failed supervisor attempt cannot authorize a restart.

The admin status field `order_recovery_supervisor` identifies an active
Stop-to-Start attempt on the responding API process and the reported session.
It contains the uncertain order ID and original session ID while that attempt
is active. A null value means this process reports no active attempt for the
session.

For an order recorded at a whole-second tick, the first session activation
may be a fraction of a second later. Recovery can use the recorded request
deadline minus the maximum signed request lifetime as a lower bound on signing
time within that same tick. The original creation time remains the start of
order-history coverage. The deadline must still fit the recorded session step.

Run `python scripts/test_e2e_offline.py --trading-env demo --scenario order-recovery-supervisor`
and repeat with `--trading-env live` to exercise the five-minute delay and both
proofs. Both runs use only the isolated exchange simulator.

`intent_admission_busy` is an expected WARNING before any order transport:
the initial recorder ownership lock is busy and its read-only transaction has
rolled back successfully. Local cash/bootstrap reservations are released, while
the native identity waits without consuming executor retries. Queued admissions
share a cooldown outside the send-check slot. The delay starts at 100 ms and
increases to 500 ms until the next successful intent write. Each attempt must
pass current owner, session, native-order, price and budget checks again. The
wait keeps the original order identity. A warning is emitted once per continuing
30-second warning window; successful admission emits recovery INFO. This exception does
not apply to fills, terminal effects, lost commit responses or failed rollback.
A persisted HALT from an earlier incident still needs normal verified recovery.

Public health responses from the API include `X-Hbot-Health-Source: api`.
An engine-proxy failure also returns a `reason_code`: `engine_probe_timeout`,
`engine_probe_connection_error`, `engine_probe_invalid_response`, or
`engine_probe_http_status`. Correlate these with bounded
`engine_health_proxy_unavailable` / `engine_health_proxy_recovered` logs, including
elapsed milliseconds. Health status and the 300 ms proxy deadline are unchanged;
an unavailable engine remains 503. `/live` stays independent of trading readiness.
Capture status, response headers and body at the time of a failure: absence of
the source header alone does not prove a Cloud Run failure. An earlier 503 with
no captured JSON/source evidence cannot be retroactively assigned a cause.

Cold recovery requires migration021 and a verified account/financial baseline.
Empty ledgers can establish it at normal startup; an existing ledger requires
reviewed cutover/recovery. A successor restores only outstanding effects and new
fill work, not all lifetime history. An unsupported scope, inconsistent baseline,
unresolved account-setting mutation or risk latch retains manual protection.
See [automatic status contract](fe-integration.md#automatic-order-reconciliation).

An in-flight runtime that
cannot prove cleanup still exits within its existing deadline. Its replacement
with a retained manual HALT stays in `halted`, serving health/control/recovery without another trading
bootstrap, even if the old YAML/credentials are missing. Existing already-started
reconciliation still drains its known restored orders.

Startup can remain in `starting` while native connectors reconnect. This passive
readiness wait does not consume the30s normal exchange-reconciliation deadline;
new orders remain blocked, startup/live can return200 and ready remains503.
Stop/Switch still cancels the wait, and ownership is rechecked. Once ready,
normal exchange reconciliation retains its30s limit and all financial/intent
checks. This change does not clear a HALT already persisted by an older revision.

For manual HALT, Stop the session, then Check. A `recovery_pending_intents` result requires technical
review of the complete scoped exchange/ledger evidence; this API does not erase
the intent. Do not interpret startup/live200 as readiness: ready remains503 until
an explicitly recovered and separately started strategy is running.

### Cloud Run configuration

Use the same Demo image with the existing
[service template and deployment workflow](cloudrun.md#service-and-configuration).
Replace the template's live credential names with the six dedicated
`HBOT_OKX_DEMO_*` / `HBOT_OKX_PERPETUAL_DEMO_*` names from the environment example,
and inject their values plus `DATABASE_URL` and admin credentials through
versioned secrets. Set `OKX_TRADING_ENV=demo` and `BOT_ID=hummingbot-demo`
explicitly. Cloud Run receives environment values directly; omit
`ENV_FILE`/`HBOT_ENV_FILE` and use its injected `PORT`.

Build/package validation of this preset does not replace release evidence for
its new image digest. The existing deployment review still requires matching
passing full image E2E evidence. No Cloud Run deployment, automatic trading start
or fresh connected OKX run is performed by creating/building this preset.
