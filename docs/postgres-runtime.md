# PostgreSQL runtime operations

Implementation is tracked in [the port plan](plans/POSTGRES_CLOUD_RUN_PORT_PLAN.md).
Do not deploy until the required phases and offline verification gates pass.

## Local environment

Install the declared environment dependencies (`psycopg2` and `python-dotenv`), then
copy `.env.example` to `.env` and supply local settings. Process environment takes
precedence, including empty values; literal secret values are not interpolated.
`ENV_FILE` selects an explicit local file; a missing/empty explicit file fails.
`HBOT_ENV_FILE` remains a compatibility alias; `ENV_FILE` takes precedence.
Cloud Run (`K_SERVICE` present) ignores local `.env` and rejects either explicit file selector.
Use injected environment values and explicit Secret Manager versions there.

Non-secret defaults live in
[defaults.py](../hummingbot/client/config/defaults.py), following the centralized
defaults/process-environment pattern reviewed in `life-wallet-backend/conf`.
New env names use descriptive uppercase keys without a `LIFE_` prefix. Secrets,
the PostgreSQL URL and live trading limits have no fabricated default values.
Old local LIFE migration settings are renamed without the prefix (`AUTO_MIGRATE`,
`MIGRATION_DSN`, `MIGRATION_DIRECTORY`, `MIGRATION_SSL_CA_FILE`,
`MIGRATION_LOCAL_INSECURE`, `MIGRATION_LOCK_TIMEOUT_SECONDS`,
`MIGRATION_STATEMENT_TIMEOUT_MS`, `MIGRATION_DDL_LOCK_TIMEOUT_MS`). They belonged
to the previous LIFE tooling and are not aliases consumed by the current runtime.
Use `DATABASE_URL` (a supported PostgreSQL URL) and `ENABLE_AUTO_MIGRATION` for
the implemented runner. Its packaged script directory and bounded timeout/TLS
policy remain as documented below; renaming an old key does not activate it.

| Variable | Default / behavior |
|---|---|
| `ENV_FILE` | Repository-root `.env` when omitted; explicit relative paths use the working directory |
| `STORAGE_BACKEND` | `file` when neither `DATABASE_URL` nor `K_SERVICE` exists; otherwise `postgres` for compatibility. Explicit `file`/`postgres` wins locally. |
| `ENABLE_AUTO_MIGRATION` | `false` in the current centralized defaults; applies to PostgreSQL service startup |
| `BOT_ID` | `hummingbot` |
| `PORT` | `8080` locally; Cloud Run injects it |
| `LOG_FORMAT` | `json` for the foreground service; optional `text` for local reading |
| `LOG_LEVEL` | `INFO`; supports `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` |

Service logging and severity conventions are described in
[Cloud Run logging](cloudrun.md#logs-and-severity).

Choose the backend before starting a process:

```dotenv
# PostgreSQL service: hbot serve
STORAGE_BACKEND=postgres
DATABASE_URL=postgresql+psycopg2://hummingbot:replace_me@127.0.0.1:5432/hummingbot
DB_POOL_SIZE=5
ENABLE_AUTO_MIGRATION=true
```

For the original local runtime, set `STORAGE_BACKEND=file` and use `hbot start`.
It uses the existing SQLite recorder, local JSON/PID state and original credential
flow; an otherwise present `DATABASE_URL` is ignored by that runtime. PostgreSQL
selection with a missing/bad/unavailable URL fails without falling back to files.
Cloud Run and `hbot serve` require PostgreSQL. Changing backends requires stopping
and restarting the process; it does not import or synchronize existing data.
The explicit operator command `make migrate` still targets PostgreSQL regardless
of the selected trading backend or automatic-migration flag.

`DATABASE_URL` accepts `postgresql://` or `postgresql+psycopg2://`. Percent-encode
special characters in URL credentials; SSL query settings such as `sslmode=require`
are passed to the driver. Only the synchronous psycopg2 driver is supported.
Connections use `public`, connect timeout 5s, runtime statement timeout 2s, lock timeout 1s,
pool checkout timeout 2s and no overflow. `DB_POOL_SIZE` sets the total ceiling
per service instance (integer 5–50, default 5). The API has a separate two-slot
pool; the trading engine uses the remainder, including its retained ownership
connection. The supervisor has no DB pool. Restart the whole service after an
environment change; child restarts inherit the original environment and do not
reload dotenv. Invalid values fail without echoing the supplied value. Admin
DB work remains capped at two workers, including after request cancellation.
Only the engine runs configured startup migrations. API initialization waits for
engine startup, then validates the schema without DDL or trading ownership.
At most 32 API DB jobs are admitted, including running work; reporting can occupy
at most 12. Commands and individual command receipts take priority over pending
reports. Running queries are not preempted. Excess requests receive the existing
HTTP 503 contract; retry commands with the same idempotency key.

Managed psycopg2 connections also bound an established operation's response wait
to 3s on the client, including commit, rollback and streamed fetches. Partial
response progress does not renew that deadline. A lost response discards the
physical session; loss of the owner session fences trading and requires recovery.
The synchronous call can still delay the event loop within this bound; this is
not a promise of uninterrupted health responses during a DB failure. Connection
establishment retains its 5s budget, and bootstrap keeps its existing total budget.
The driver wait callback is process-wide; another coroutine integration cannot
replace it. COPY and large-object operations are not supported on managed engines.

A new order intent checks its ownership row with `FOR SHARE NOWAIT` before
staging writes. A PostgreSQL `55P03` from that initial fence is temporary only
when the identity was absent and the same transaction's DBAPI rollback is
confirmed, with no connection invalidation and a previously healthy recorder.
It releases only that unsent local admission and waits on the same native order
identity. New admissions share a cooldown of 100, 150, 250 and then 500 ms
outside the admission slot. A successful intent write resets the delay to 100 ms.
Ready final-send checks, health callbacks and cancellation can still progress.
Every resumed attempt rechecks authority, native order state, session, price and
risk before writing an intent. Expected contention does not emit an order-failure
event, consume executor retries or allocate replacement identities. One bounded
`intent_admission_busy` warning summarizes a continuing wait, with recovery INFO
after successful admission. It does not retry an old POST, clear an existing HALT
or change any risk limit. Errors
after that fence, unconfirmed rollback/COMMIT outcomes and ownership loss retain
the persistence latch and normal recovery requirement. An already-unhealthy
recorder cannot be reopened by this exception. No new environment setting is used.

Ordinary managed maker intents can share a PostgreSQL transaction with up to
three already queued intents. Risk checks run in queue order, including earlier
reservations, and each connector gets one tracking snapshot in that transaction.
A single available intent proceeds immediately. Each order still needs its own
final send authorization. An uncertain batch commit closes admission and retains
the affected intents for reconciliation. `order.intent_batch` traces the
transaction path.

Pool connections open on demand; the setting is a ceiling, not a preallocation.
Size the database budget for the sum of all process/engine ceilings, including
separate migration engines and old/new revisions during deployment overlap, and
leave capacity for operations. Increasing the pool does not repair slow queries
or main-loop CPU stalls. Keep the default until measurements justify a change;
load acceptance continues to use five connections.
Session advisory locks require direct/session-pooled PostgreSQL connections;
transaction-pooling proxies are unsupported.

Separate heavy bulk imports/restores from a running bot service. Independent
API/engine pools still share PostgreSQL WAL and storage. In a controlled offline
test, a bulk history seed plus an 8 MiB/s PG write limit makes the fenced status
publication exceed its unchanged deadline and triggers engine recovery.
Stopping only an MM session leaves heartbeats and observational writes running;
stop the full service for an offline import and retain normal startup/recovery
checks afterwards. Measure WAL/commit latency before changing database settings;
the tested `wal_init_zero=off` intervention did not remedy the imposed fault.
[Investigation and limits](../reports/README.md#historical-records) (Git: `reports/investigations/mm-owner-publication-timeout.md`).

PostgreSQL runtime connections use UTC and bound idle open transactions to five
seconds. This releases a paused process's uncommitted row locks after its owner
session is lost. The separate committed advisory owner session is unaffected;
loss of either required DB authority keeps new submissions closed.

## Migration policy

`ENABLE_AUTO_MIGRATION=true` applies only pending packaged SQL, in filename
order. `public.hbot_schema_migrations` records each filename, SHA-256 checksum
and application timestamp. Each SQL file and its history row commit in the same
transaction; failed files roll back together. Applied files are skipped, and
changed checksums fail startup: add a forward script instead of editing history.
The existing session migration lock serializes runners; pending files are read
again after acquiring it. Lock wait is bounded to 60s and total DB bootstrap to 180s.

Before **any DDL**, including creation of the history table, the runner must
also acquire the same database-wide physical-session advisory lock as the trading
engine. It never queues table DDL behind an active owner. With an active owner
and an already compatible schema, the foreground service boots read-only in
standby (`reason_code=migration_pending`). `/startup` can succeed while `/ready`
remains503; trading ownership/connector admission waits until the old owner
exits and migration completes. Retry work stays outside the trading hot path.
The waiting service polls with one short advisory-lock transaction rather than
repeating full schema inspection; the actual runner still reacquires its own
physical lock and revalidates before admission.
API Stop alone does not release process ownership: a stopped service still
observes funding/recovery. Pending DDL waits for process shutdown or normal
revision handoff; never edit owner identity or force-unlock a live process.
If the old schema is incompatible with the new binary, startup fails before
admission: use a stopped-writer maintenance window for that upgrade.

An existing untracked database treats packaged files as pending. After the old
owner releases its lock, the runner executes the pending SQL and records history.
If a restored database already contains the objects from migration 024, the
runner verifies the schema before recording that migration's packaged checksum.
Migrations must remain transactional (no manual COMMIT or session-lock changes).
This coordination covers cooperating native engines, not external SQL writers.
Stop external writers before schema changes. Large backfills/long DDL still
belong in maintenance; automatic migration does not guarantee uninterrupted trading.
SQL scripts use unqualified table/index/sequence references during migration.
Trigger functions qualify runtime tables with `public.` because they run in the writer's session.
The shared runner sets `SET LOCAL search_path = public` for each script, including
legacy cutover, and connections/validation continue to target the canonical schema.

`ENABLE_AUTO_MIGRATION=false` (the current code default) performs read-only schema validation without DDL.
Cloud Run presets remain explicitly `false` by default. New images containing
the guarded runner also support explicit `true`; qualify that exact image and
its rollout before enabling it. Older images replay SQL before ownership and
must keep an explicit `ENABLE_AUTO_MIGRATION=false` override. Do not rely on an
old image's baked default during the first rollout of this fix.
A role with schema usage, table DML and sequence usage/select can run an existing
compatible schema. Missing objects or incompatible definitions fail before trading.
Migrations require object ownership/appropriate DDL privileges in the dedicated
database, not superuser privileges.
Migration 027 adds the partial index for open-order history. A DML-only
deployment can serve reads on the prior schema, and gains the faster paging
plan after the migration is applied.

### Managed executor history at startup

Migration 029 installs two derived tables and change capture on `executors`. There
is no migration-time history scan. On an older schema the new image still reads
the executor archive. After applying 029, grant the runtime role table DML on
`executor_history_checkpoints` and `executor_history_changes` and sequence access
as above if default privileges do not already cover them.

Migration 030 adds an indexed executor ID to outstanding changes and replaces
the capture function. It does not backfill the executor archive. This image
also reads schema 029. After applying 030, use a rollback image that validates
030 because a 029-only image rejects the changed columns and trigger body.

The first managed start for a controller computes realized PnL, volume and close
counts from the archive. Each subsequent insert records a narrow contribution in
the same transaction. Outstanding changes are retained until that controller is
read. With 030, a correction, reassignment or deletion before first consumption
replaces or removes the pending contribution. If the prior contribution is
already included in the baseline or lacks an executor ID, the old controller
is rebuilt. Truncation clears all derived history. A
missing or invalid checkpoint is rebuilt from the source. Never restore the
derived tables separately from the archive or bypass the capture triggers.

Startup and profile handoff use one repeatable-read transaction to read the
checkpoint, apply visible changes and publish totals while consuming those
changes. A late commit remains pending for the next read, even if its sequence
number is lower. PnL and volume retain the exact binary64 contributions as
decimals until the report is produced. The first read of an older, rounded
checkpoint rebuilds it once. This checkpoint does not authorize trading or
reset drawdown.

After handoff, a separate worker reads position coverage, scoped positions and
any perpetual cost basis from one fresh repeatable-read snapshot. Transient
failures retry twice using the normal runtime limits. Check
`startup_positions_retry` and `startup_positions_exhausted` for failures.
The strategy is constructed only after these reads succeed.

The compact attempt has a 20-second budget. Transient database failures allow
two streaming attempts with 30 seconds each and short, cancellable backoffs.
Each attempt has a fresh accumulator and transaction with a maximum 12-second
statement timeout. Runtime query limits are unchanged. Look for
`startup_history_ready`, `startup_history_stream_retry` and
`startup_history_exhausted`. Invalid financial inputs and operator cancellation
do not trigger retries. Startup still requires a verified result.

Explicitly apply SQL regardless of the automatic flag or local trading backend:

```sh
make migrate
# Or with a selected environment's interpreter:
make migrate PYTHON=/path/to/python
```

Connection errors expose safe error types/SQLSTATE, not driver messages or DSNs.
SQL names/checksums are logged. Correct the reported configuration/privileges/schema
issue and restart; do not delete/reset the DB or alter recorded checksums to
bypass a mismatch. Once recorded, deployed scripts are immutable. The older
`public.` formatting normalization predates tracked history. Use
compatible forward scripts for future schema changes; large backfills/index builds belong
in an explicit maintenance path.

Performance review script `008_add_recovery_lookup_indexes.sql` adds pending-order
and controller-history indexes. With automatic migration disabled, run `make migrate`
before deploying this revision. For a large active database, stop trading and
schedule the index build in a maintenance window: ordinary `CREATE INDEX` can
wait on/block writers, and the existing bootstrap deadline still applies.
See [the performance review](../reports/README.md#historical-records) (Git: `reports/platform/postgres-performance-review.md`) for measurements,
query budgets and the decision to retain the existing in-memory caches.

### Decimal storage

PostgreSQL stores the existing `SqliteDecimal` fields as unscaled `NUMERIC`:
order/fill quantities and prices, converted fill fees, position amounts/PnL and
market-data values. Python reads/writes `Decimal`; there is no fixed database
scale to round away BTC satoshis or derived fee digits. The upstream SQLite
format retains its scaled-integer behavior. Funding and executor summary FLOAT
columns are outside this quantity-storage change.

`013_preserve_decimal_precision.sql` converts the 15 previous BIGINT fields by
dividing their values by 1,000,000 exactly once. It checks the column type before
conversion, so replay preserves already-unscaled values. Millisecond event
timestamps stay BIGINT; the market-data collector's decimal-seconds timestamp
is converted with its original scale. Previously truncated digits are not
reconstructed. Daily reporting now sums natural units, and observational
reconciliation reports any quantity/price difference instead of ignoring up to
0.000001 BTC.

For an existing scaled schema, stop all writers before applying this revision.
An older scaled-integer revision is incompatible with the converted schema;
schema validation must reject it. With auto migration disabled, apply migrations
explicitly first. No existing Demo database is changed merely by editing or
building this source. At the original precision-correction checkpoint, Demo
retained its old image/schema. Its later P7 upgrade and preserved logical-history
hashes are recorded in [Demo acceptance](../reports/demo/okx-demo-acceptance.md).

Recorded image/test/precision measurements are in the
[verification report](../reports/README.md#historical-records) (Git: `reports/platform/postgres-verification.md`) and
[portable precision evidence](../reports/README.md#historical-records) (Git: `reports/platform/postgres-decimal-precision.json`).

## Existing databases

Normal startup refuses mixed-case legacy tables even if canonical tables also
exist. For a legacy PostgreSQL database, stop **all** old writers and revisions,
take an operator-managed backup, and run the explicit maintenance operation:

```sh
python -m hummingbot.model.db_migration.postgres --legacy-cutover --writers-stopped
```

The operator flag records the prerequisite; the tool cannot discover every
potential external legacy writer. The SQL runner uses the same migration lock and
executes normalization, canonical SQL and validation in one transaction. It renames
known tables/indexes/constraints/sequences without copying business rows. Both
names present, unexpected definitions, orphan FKs or duplicate market-state keys
fail and roll back for explicit reconciliation. Replay preserves sequence values.
Only compatible canonical-name application images can be rolled back afterward.
No automatic down migration/rename reversal is provided. Removing SQL text's
`public.` qualifiers does not move any existing table to another schema.

SQLite import is optional and has not been implemented; keep any original DB
read-only and do not point the PostgreSQL runtime at a SQLite file. Existing local
file mode is an explicit local backend; it is never an automatic fallback after a
PostgreSQL connection or validation failure.

## Disposable PostgreSQL verification

```sh
make test-postgres PYTHON=/path/to/hummingbot/python
```

The target starts PostgreSQL 14 on an ephemeral loopback port with a random test
password and no host volume, runs production migrations/tests, and removes only
its own container. It never loads `.env`. Docker/image availability is required;
failure to provide test infrastructure fails the command instead of skipping tests.
Direct integration invocation requires `HBOT_TEST_POSTGRES_URL` and a database
name starting `hbot_test_`; **that test database's public schema is erased**.

CI runs four PostgreSQL integration shards in parallel, each with its own
disposable database. All four must pass before the main backend job runs.
Reproduce the third shard locally with
`python scripts/test_postgres.py --postgres-shard 3/4 --durations=20`.

Each shard prints test names as they run. The normal timeout is 120 seconds,
or 240 seconds for the million-row plan test. A separate native watchdog dumps
thread stacks and terminates pytest if a test exceeds 270 seconds, including
setup and teardown even after a failed assertion.
The parent runner limits the pytest process to 30 minutes, including collection
and shutdown. On POSIX it runs pytest in a separate process group and stops
remaining services in that group even after a hard watchdog exit. The runner
always attempts to remove the disposable database. Cleanup failures identify
the container and fail the run while preserving any existing test failure code.
Test-side waits and probes use a separate pool so they cannot occupy the SQL
worker needed to release their barrier. GitHub Actions
limits the whole job to 35 minutes including installation. These shard limits
do not apply to a local unsharded `make test-postgres` run.

`test_commit_outcome_unknown.py` uses a separate recorder process and a TCP proxy
to cut traffic exactly when the real transaction is about to COMMIT. Each row is
tested twice: COMMIT never reaches PostgreSQL, or COMMIT reaches it but its reply
is discarded. The production three-second I/O deadline is unchanged.

| Boundary | Required result after the client reports failure |
| --- | --- |
| Order intent before exchange transport | The failed manager cannot send; a successor preserves HALT until reconciliation. A durable pending intent is retained when COMMIT succeeded. |
| Fill/status/tracking transaction | An independent process reads either the complete committed records or none. Replaying the same trade converges to one fill and its exact original fee. |
| Cleanup fill and position checkpoint | Fill and position reduction commit together; replay cannot close the position or charge its fee twice. |

The failing process must remain closed to writes even after network connectivity
returns and must not acknowledge an uncertain fill. These are six component
integration cases against disposable PostgreSQL, not actual exchange fills or a
new full-image release qualification. Run just these cases with:

```sh
/path/to/hummingbot/python scripts/test_postgres.py -k network_loss_at_commit
```

The opt-in `make test-mm-oom CLOUDRUN_IMAGE=<immutable-image>` uses the shipping
supervisor and real child processes on the existing internal-network exchange
simulator/PostgreSQL harness. Fault-stage limits are 2 CPU/1 GiB with swap disabled;
the existing harness starts at2 GiB before applying the fault limit, so this does
not qualify cold startup at1 GiB.
It allocates and touches pages inside the selected process until the kernel kills
it; no SIGKILL is substituted for memory exhaustion. API/engine cases require an
increase in cgroup `memory.events.oom_kill`; whole-container failure
requires Docker `OOMKilled=true` and a physical exit137.

- API OOM must replace the API while preserving engine PID, owner and session.
- Engine OOM is triggered after a real simulator order response but before the
  connector acknowledges it. Replacement must preserve HALT, retain committed
  fills/fees and never automatically resubmit the uncertain order.
- Whole-container OOM targets PID1 while the recorder is paused after fill flush
  and before COMMIT. Restart must reconcile the one venue fill exactly once and
  retain the unresolved-effect HALT.

Only the selected test process raises its own `oom_score_adj` to1000 so the victim
is reproducible; production victim selection is unchanged. API and engine share
one memory cgroup in production, so these tests do not promise memory isolation
or uninterrupted quotes during pressure. They are finite fault diagnostics on the
chosen image, separate from healthy soak/retention and actual OKX acceptance.
The test wrapper is mounted only from `test/e2e/offline/oom_entrypoint.py`; no
fault trigger or allocator is added to a production entrypoint or API.

## Environment connector credentials and YAML

With PostgreSQL selected, exchange secrets come only from process variables (or
local dotenv input). Names are `HBOT_` plus each existing connector field in
uppercase: OKX spot uses `HBOT_OKX_API_KEY`, `HBOT_OKX_SECRET_KEY`,
`HBOT_OKX_PASSPHRASE`; perpetual uses the `HBOT_OKX_PERPETUAL_` equivalents.
`HBOT_OKX_REGISTRATION_SUB_DOMAIN` retains the existing `www`/`app`/`my` validation.
Only selected connectors require complete credentials; an unconfigured/stopped bot
can bootstrap without exchange secrets. Environment mode requires neither
`HBOT_PASSWORD` nor `.password_verification` nor encrypted connector YAML. It never
writes environment credentials back to files or PostgreSQL.

`hbot connect okx` checks configured environment values through the existing
balance/connection APIs; `hbot connect --fields okx` lists field declarations.
`hbot balance okx --units-only` skips rate-oracle pricing. These commands contact
the selected exchange; unit tests mock that external boundary. `--keys-stdin`,
`--replace` and password input do not update environment credentials. Set values
in the local environment or Secret Manager and restart/deploy the intended version.

Client/strategy/controller/fee YAML formats remain unchanged. Service bootstrap
reads deployed YAML without refreshing templates or writing defaults back. The
controller runner uses a reproducible in-memory wrapper. Existing local YAML
editing remains available; packaging/deploying a new YAML version is the durable
cloud update mechanism. The service publishes active configuration hashes and revision in PostgreSQL.
PostgreSQL controller configurations require unique, nonempty stable `id` values
so restarts select the same persisted position and risk state.
See the [deployment instructions](cloudrun.md#service-and-configuration) for packaging and the release contract.

## PostgreSQL CLI control

CLI commands bootstrap the same environment settings once at the CLI entrypoint.
DB-dependent commands validate schema with **no automatic DDL**, even when
`ENABLE_AUTO_MIGRATION=true`; service-start migration and explicit `make migrate`
are separate operations.

`hbot start <deployed-config.yml>` and `hbot stop` change PostgreSQL desired state.
They never spawn a detached process or signal a PID in PostgreSQL mode. Use
`--timeout 0 --json` to receive a persisted **requested** receipt immediately, or a
positive timeout to await the service's matching control-version acknowledgment.
A timeout does not undo the persisted request. Automation should read
`hbot status --json`, pass its `control_version` through `--expected-version`, and
reuse that expected version on retries; a superseded version fails instead of
overwriting another command. `--replace` requests a controlled restart/replacement;
`--force` is rejected because local PIDs cannot control another service instance.
Run `hbot serve` for the foreground service host; it observes and acknowledges versioned control state.

Status uses a PostgreSQL-computed heartbeat age; age >=15s, a missing heartbeat or
missing owner means stale/unknown, even if a prior snapshot said running. Config,
control/ack versions and revision remain visible for diagnosis. Config paths are
stable YAML identities. Selecting an imported file is not proof that it was deployed;
start checks an available service catalogue, and the service must validate its own
configuration before acknowledgment/trading.

History uses exact configuration filters and the existing PerformanceMetrics
accounting formulas with last recorded fill prices and recorded quote fees. It
prints that valuation basis and does not fetch live prices. Missing recorded quote
fees cause an explicit performance error rather than fabricated fee conversion.
Local YAML editing stays local; on Cloud Run, create/config mutation and software
self-update require a new versioned deployment. PostgreSQL `deploy` selects an
already packaged configuration instead of silently editing an ephemeral file.


## Ownership and unresolved exchange effects

The service uses a dedicated PostgreSQL session advisory lock plus owner UUID and
generation. Use direct/session-pooled connections, not transaction pooling. All
order creation requires the installed service owner; calling the old detached
engine directly with PostgreSQL cannot submit orders. Only OKX spot/perpetual
have reviewed mutation paths. Pending client IDs are committed before placement;
a transport failure is never automatically retried as a new logical order.

Startup reconciles restored order IDs, fills and complete account open-order
lists before strategy ticks. Unknown orders or unmatched perpetual positions
block new risk. An unclean runtime exit, unresolved submission/account mutation,
or failed reconciliation persists HALT in `bot_state.recovery_state`. Restarting,
clearing a pending flag, or successfully reconnecting the DB does not clear it.
Admin recovery uses a stopped session and an explicit review/confirm flow:
`POST /api/v1/admin/recovery/check`, poll its operation, review the verified plan,
then `POST /api/v1/admin/recovery/reset` with the check ID and confirmation token.
Both steps require admin authorization and an Idempotency-Key. Confirmation
rechecks the exchange and local ledger, atomically repairs only proven position
aggregates, records actor/audit/receipt and clears the technical HALT. Success
leaves trading stopped; Start is separate. See [FE recovery contract](fe-integration.md#admin-recovery).

Experimental scoped recovery (`MM_SCOPED_RECOVERY_ENABLED=false` by default)
can keep funded Spot cash SELLs available during bounded, supported managed Spot
order uncertainty. It requires a verified cold checkpoint, unchanged account and
credentials, and the immutable original fee reservation recorded before send.
An uncertain cash SELL reserves its full possible base debit, including fees,
without making its potential quote proceeds available.
All new BUY and Perpetual mutations remain paused. Unknown client IDs survive
Stop and owner handoff. Neither 50013 nor 51603 releases their reservations.

With scoped recovery enabled, `MM_AUTO_RECOVERY_ENABLED=true` (the default
on Demo and Live) allows the admin service to stop, verify and restart a
qualifying continuous Spot session. See the [eligibility and manual review
settings](okx-operations.md#automatic-recovery-of-an-uncertain-spot-order).

Each synchronous proposal or admission check captures one immutable balance
per connector and currency. Inventory, fill handoff and spending checks in
the same decision share that evidence and the same controller instances.
Session preparation discards its snapshot before persisting anchors. After
the write, readiness is checked again. If a controller was replaced, even
under the same ID, admission waits for another pass. Each native order gate
starts fresh, including dispatch after the send marker commits.
For OKX Spot, the spending ceiling is the lowest of the engine limit, cash
balance and available cash.
The inventory cap uses the greater of the base asset's engine total and cash
balance, plus outstanding BUY reservations. Perpetual orders use the margin
limit. Admission and frozen
collateral require a balance observed within two normal long poll intervals
(currently 240 seconds). Scoped SELL admission retains its stricter five-second
limit against the owner clock.

Wallet evidence has three states. A fresh trusted row is `VERIFIED` and its
amounts still have to satisfy the operation's checks. `VERIFIED_ZERO` requires
a fresh, dated, signed full wallet read that omitted the currency. A missing
row without that proof is `UNKNOWN` and blocks new quotes requiring it.
An undated private row cannot establish spending power. A conflict with a
signed omission is reported even if there is no balance row to display.
When both timestamps are missing, the last ordered amount or first sample
is for display only. Verification requires a signed read begun after the fault.

When one currency timestamp is missing, the account timestamp bounds that
change. A dated change strictly after the other message's bound wins. For
a signed change, the signed snapshot must also cover that change. The same
rule applies before, during and after the REST request. An ambiguous overlap
suspends use of that currency and requests a fresh read. Missing account
time does not excuse conflicting amounts at the same currency timestamp.
Ordering is per currency. A BTC-only tick cannot suppress a delayed USDT
change or prevent a signed USDT recheck from resolving a conflict.
While a currency remains in the wallet, an undated row preserves the last
signed currency timestamp as a lower bound for subsequent reads. An older
currency timestamp in a newer account snapshot blocks spending and requests
verification. The retained timestamp cannot confirm a fill.

When a signed wallet read at time T reports a currency last changed at C,
it covers private updates to that currency in (C, T], including updates
received by the other adapter for the same account. A matching replay
cannot refresh the signed sample or confirm a later fill. Different amounts
mark the currency stale. If the signed row lacks C, only a private currency
tick strictly after T can supersede it. An earlier or equal private tick is
ambiguous even when the amounts agree.

If a private row lacks its currency tick, a signed change for that currency
strictly after the private frame can settle the shared view on either adapter.
The private adapter remains unverified in isolation. The peer cannot confirm
its fills or increase its engine spending limit. Perpetual orders use the
selected peer's available equity as a cap even when the local signed row
lacks a currency tick. Spot orders remain constrained by available cash.

The active Spot and Perpetual adapters check for these conflicts when a
wallet update arrives and when the shared identity becomes known. Conflicting
amounts at the same currency tick also require a signed read from each
adapter, including a nonzero change at the exact time of a signed omission.
Both reads must begin after detection and cover the disputed tick and any
signed interval attesting to it. A later private update cannot clear the
dispute between order decisions. Dashboard reads never trigger these polls.

On a single adapter a nonzero update at the exact time of a signed omission
also requires a fresh signed read. Until then the omission cannot establish
zero inventory or confirm a fill. An explicit zero agrees with the omission.
Conflicting signed reads with missing currency times trigger verification
on both adapters. If a dated read ends before an undated read, the peer may
still be catching up. Admission blocks and requests both reads if the
disagreement persists when the balance is needed.

Once an account has dated equity evidence, a clockless `totalEq` cannot
overwrite it or renew its freshness. A later account tick without a usable
total invalidates older totals across Spot and Perpetual for that UID,
environment and site, even if a clockless total arrived during the read.
The dashboard waits for a valid total at that tick or later. A missing,
malformed or non-finite total at the same tick cannot erase a valid total
or refresh its age. Conflicting valid totals at the same tick still require
verification.

Runtime and reporting require the active OKX connectors to agree on UID,
environment and site to verify a shared account. For an opening order using
shared collateral, this identity must also stay unchanged while the send
marker commits. Reporting and order admission use the same native currency
timestamp. A later local receipt can refresh an agreeing sample but cannot
resolve contradictory amounts. Historical balances remain visible
as stale after a credential or market change. Daily and session opening
snapshots exclude retained balances from inactive or replaced accounts.
If the adapters disagree and the currency updates are tied or cannot be
ordered, the affected currency is stale and
the immutable session opening snapshot waits for agreement. Positions and
controller performance retained without a current sample remain stale even
if the connector name or controller ID is reused.

Tests for managed OKX order admission cover four separate guarantees.

| Guarantee | Implementation | Regression tests |
| --- | --- | --- |
| A spending decision uses a single wallet policy. | `BalanceVerifier` checks spendable amounts and fill evidence. | [Direct wallet reads and freshness](../test/hummingbot/core/test_balance_verifier.py) |
| Opening BUYs and SELLs pass the same three gates on Spot and Perpetual. | `_admit_order` checks intent, send preparation and dispatch. | [Order authority and changes during commit](../test/integration/postgres/test_mm_order_authority.py) |
| Both transports apply the same ordering rules. | `_merge_balance_detail` checks REST and private WebSocket updates. | [Missing timestamps, conflicts and signed reads](../test/hummingbot/connector/test_okx_account_observations.py) |
| A decision shares observations only within a synchronous scope. | `admission_snapshot` expires before the next gate. | [Controller replacement and session readiness](../test/hummingbot/cli/test_mm_steady_admission.py) |

Invalid private rows and conflicting amounts at the same venue timestamp
trigger a signed balance read. The affected currency remains visible as
stale in reporting and cannot fund orders, prove collateral or confirm a
fill. Repeating a private update cannot refresh the age of an identical
balance or account equity. A signed wallet read may cover a later instant
than the last change of an individual currency. A delayed private update
inside that interval cannot override the signed balance. If the amounts
disagree, only a new signed read can restore that currency's authority.

A strictly newer valid currency update can resolve a dated fault. Resolving
a tie at the same timestamp, proving a currency absent or resolving a fault
with no timestamps requires a signed read begun after the fault. A REST read
that conflicts with a concurrent private update cannot resolve that conflict.
A malformed full REST wallet or an unidentified private currency blocks the
whole connector wallet until a fresh signed read. The connector uses its
short poll interval while verification is pending, even when position
confirmation is already active.

A late local receipt cannot release a cached SELL reservation on its own.
The currency update must cover the execution on OKX. For an equal millisecond, the signed read
must confirm that currency timestamp and have started after the fill arrived.

The 64-order resident limit still counts active, lost and cached orders
across pairs. The owner can exclude the exact terminal order if it proved
the request never left the process or committed a matching OKX rejection.
An active intent, outstanding send, exchange ID, fill or nonzero execution
in either asset disqualifies the order. The tracker keeps the object so
late evidence restores its place in the count. A reservation
limit pauses new Spot SELL proposals for that pair for three seconds.
Missing fees, stale balances and insufficient unreserved base trigger a
one-second wait. The dashboard reports the blocking reason. Each retry
requires fresh admission, and a new recovery cohort discards the wait.

Legacy/unsupported effects retain the ordinary shared-account pause. This mode
keeps startup/live available while readiness stays degraded503 and exact native
proof runs in background. It does not change risk stops or allow unchecked
financial repair. See the [qualification plan](plans/MM_AUTOMATIC_RECOVERY_AVAILABILITY_TDD_PLAN.md#scoped-uncertain-outcome-follow-up--2026-11-13)
and [status contract](fe-integration.md#automatic-order-reconciliation) before
considering a rollout. No deployment env is enabled by this local change.

Managed Spot and Perpetual orders can be reconciled from authenticated terminal
history when order details return `51603`, including when scoped admission is
disabled. Recovery requires an exact order match and complete fills before
updating the ledger. Empty history leaves the submission unresolved.

For a clean financial checkpoint with a reviewed audit/receipt anchor, recovery
verifies the complete venue/journal suffix rather than loading lifetime history
into the 5,000-order/2,000-fill repair window. It preserves financial rows and
remaining cost basis. Reset advances the anchor atomically with its audit/receipt;
additive migration023 supplies temporary per-operation fill identities for
resumable verification. No deployment env change is required.

Each Check and Reset reads a fresh REPEATABLE READ snapshot. Migration 032
adds a disposable `recovery_ledger_ranges` table and an AFTER ROW trigger on
each of the six ledger tables. Grant the runtime role SELECT, INSERT, UPDATE
and DELETE on the new table if default privileges do not cover it. No backfill
runs during migration. The previous schema remains readable with the new
image. After migration use a rollback image that recognizes the new triggers.
Do not restore derived proofs separately or disable change capture.

Once trading has stopped, the recovery worker prepares missing proofs for
relations of at least 1,024 heap pages. Each range covers 1,024 pages.
PostgreSQL hashes the same binary rows in primary-key order inside each
range. A group of up to four ranges commits under a short SHARE lock on
one relation. The worker takes the lock with NOWAIT before reading rows.
A timeout rolls back the current group. Completed groups survive restart.
After 30 seconds the worker yields between groups and resumes on the next
observer tick. A slice that commits progress does not spend a failed-read
retry. Repeated partial slices are bounded by the 30-minute proof age.
Ordinary inserts, edits and deletes invalidate affected proofs in the same
transaction as the change, including both ranges of a moved row.

The reader enumerates the physical ranges independently. It checks the
publishing transaction, relation, column versions and trigger identity.
Incomplete coverage falls back to the original reader for that table. On
small tables and older schemas the reader checks tuple versions and counts
before reusing in-memory digests. A rewrite can change the physical grouping
and require a new review. Finalization checks the ledger again under
financial-table SHARE locks. A matching ledger alone cannot authorize a
reset. Account, owner, control and exchange evidence remain mandatory.

Use `recovery_ranges_prepared` and `recovery_range_group_interrupted` to
track preparation time and the first range in an interrupted group.
The `recovery_ledger_read_completed` log reports `rows_hashed`, `rows_reused`
and `elapsed_ms` for the snapshot fingerprint. These counts exclude the
preparation pass and exchange requests. Rejected attempts are checked in
pages of at most 4,096 IDs. The verified result can be reused only for the
same anchor and ledger fingerprint.

The worker rechecks the exchange account, open orders, exposure and latest
fill IDs after validating the locked ledger. Each scan must start at the
latest fill inside its window. A fill older than a timestamp-based window
is excluded from the scan but its ID must remain stable. Heartbeat publication
can continue until the short final control-row lock, where the worker
rechecks ownership, control version and risk state before applying any repair.

The initial snapshot and its retry share a bounded extension of at most
120 seconds. After the snapshot, each exchange segment has its own 120-second
deadline and yields after 90 seconds or 100 pages of 100 fills. The final
locked validation has a separate time allowance. All stages remain subject
to proof expiry.
Cursor, fixed venue cutoff/heads and digest advance atomically with per-pass
identity deduplication. The same owner can resume a canceled worker from its last
committed page; owner/control/account/ledger/risk changes invalidate the proof.
Both complete scans must agree, with fresh open-order and exposure checks before
finalization. Partial progress never authorizes Reset. Limits are250,000 suffix
fills per scan and30 minutes for each Check or Reset proof. GET/DB-evidence read
failures retry at most five consecutive times, with2–30s backoff; financial Reset
finalization is never automatically repeated. Scratch identities are removed in
the success/failure transaction. The existing five-minute review-token expiry is
unchanged, including its final Reset check; an expired review requires a new Check.

This is bounded recovery for a dedicated managed OKX account, not a generic
force reset. Risk stops, unknown baselines, missing evidence and unsupported
history remain blocked. Those cases still require an explicit operator-reviewed
database maintenance change after independent reconciliation. Do not change only
`halt`, delete history or reset risk checkpoints to make startup pass.

The checkpoint route can preview up to64 acknowledged, fully identified maker
orders with stale zero-fill trackers. Every unsettled attempt/live tracker must
be covered by immutable receipt/account/credential scope. Check verifies native
status/fills/status cancellation evidence after its complete two-pass suffix
proof; it writes only its recovery receipt/progress. API `proposed_order_changes`
lists the exact metadata changes. Reset requires explicit
`confirm_order_changes=true` in addition to the existing reviewed token, repeats
the independent venue proof and applies only that same list under fresh
owner/control/actor/risk/ledger fences. OrderCancelled metadata, terminal attempt
state, exact tracker removal, cancel history and per-order audit commit atomically
with technical HALT removal. Receipts/context, financial fills/positions/costs,
credentials, risk limits and peaks remain unchanged; success stays stopped.
The generic terminal-metadata route requires a venue order ID and positive
cancellation evidence. For a stopped, non-halted session, an admin may review
an expired Spot order with `uncertain_order_id` or the complete batch of
two to eight orders with `uncertain_order_ids` on Check and Reset. The bound
order intent, original OKX deadline and any 50013 receipt must agree with
the current tracker and account. A BUY or SELL may also qualify with a missing
receipt or bare HTTP 403 or 504 without a venue code or order data. A malformed
order envelope blocks review. The reviewed checkpoint must precede every send.
Two full checkpoint fill scans plus open-order and position checks cover
exchange effects. Exact-order and bounded order-history reads are repeated
around the final proof. Any order record or conflicting financial evidence
blocks retirement.

Preview and Reset use the same owner, control version, actor, ledger and
confirmation token. Reset repeats venue verification and writes the order
failure metadata, terminal submission attempt, tracker removal and audit in
one transaction. The original receipt, risk state and financial checkpoint are
retained. The engine keeps its ownership lock and the session remains stopped.
The same single-order path may clear a technical reconciliation HALT after Stop
if automatic recovery retained exactly that expired Spot SELL without a
transport receipt. The owner must confirm the execution runtime is idle before
either operation, and the HALT stays latched until Reset commits the verified
order changes.
For two to eight outstanding orders, supply the complete set of client IDs as
`uncertain_order_ids`. The same proofs apply to every order and all rows
and per-order audit entries commit together. Any missing or conflicting
evidence blocks the batch. See the [scoped API flow](fe-integration.md#review-uncertain-spot-orders).

With scoped recovery enabled, a managed runtime can drain at a profile change
or Stop while a journaled Spot SELL still has an uncertain outcome. This
requires verified checkpoint and account binding, matching pending order and
tracker state, and zero recorded fills for the deferred orders. The durable
intent and its reservation survive the drain. All order admission remains
paused while startup reconciliation verifies the prior SELL. Credential
disconnect keeps its existing cleanup requirements.

Migration021 adds immutable submission attempts, a fill/application journal and
verified runtime checkpoints, plus `orders.position_applied`. Apply it through
the existing controlled migration/handover procedure. It does not backfill an
opening position or certify old fills. Existing financial data needs a reviewed
baseline; normal Start cannot manufacture one. A successful fully verified admin
Recover can bind that baseline in its atomic repair transaction; histories beyond
that API's review limits still need reviewed maintenance. No live cutover is
performed by installing the source change.

Supported MM maker orders may pause in automatic reconciliation instead of manual
HALT. Native held-position rows, executor receipt and consumed fill work commit
together; after process death a verified checkpoint plus outstanding journal work
avoids lifetime replay. Missing/changed account keys, environment, financial basis
or an older non-journaling writer blocks automatic cold recovery. Do not roll back
by dropping the additive schema or editing application markers. Stop/Switch,
owner fencing, DB-commit uncertainty and risk checkpoints retain their authority.

Runtime connections also set `idle_session_timeout=30000` on PostgreSQL14+.
This bounds an idle upstream session that a broken intermediary can retain after
the client discards its socket; the session can otherwise keep the advisory lock.
Regular owner reads keep an active owner alive, and `pool_pre_ping` replaces
expired idle readers. This is an idle-session limit, not a change to active SQL,
the existing2-second statement budget or3-second response deadline. Takeover
still retains unresolved-effect HALT and requires normal recovery review.

Opt-in engine diagnostics now include `db.ping`: native pool validation runs
before SQLAlchemy cursor events, so its time is distinct from `db.sql`.
Instrumentation preserves the native ping/reconnect result and exports no SQL,
parameters or connection credentials. It does not disable `pool_pre_ping`, relax
the owner/write fence or change SQL/I/O budgets.

The authenticated admin status handler bounds its queue/read/recovery lookup
to5 s. Expiry returns503 `unavailable` with qualified process diagnostics; a
running DB call keeps its physical worker slot until actual completion, and
expired work still in the admission queue is skipped. Optional `Server-Timing`
and safe request correlation distinguish primary queue/run time from HTTP
header/body wait. Authentication and transit are outside the handler budget.
These are reporting observations, not proof that the trading owner stopped.
The operator collector can opt into `read_observed_json` with
`collect_quote_observation(..., read_with_timing=True)`; keep the existing10 s
client budget, unknown-as-failure classification and original failed evidence.

A recorder rollback latches that manager unhealthy and blocks subsequent ORM
flushes/bulk writes, including tracking snapshots. A failed fill cannot be followed
by a committed snapshot claiming it was recorded. Exit and reconcile from durable
state and exchange fill truth in a fresh service; do not retry/reset that manager.

### OKX order admission and verification

The managed PostgreSQL service uses `BotOwnership._admit_order` at intent
preparation, after REST throttling and authentication, and immediately
after the send marker commits. Each gate gets its own `AdmissionSnapshot`
for controller membership and reduction state. The snapshot expires on
exit, including when a callback raises.

For opening orders sharing Spot and Perpetual collateral, each gate checks
the active account identities independently of optional outflow and
volatility policies. A session trading both markets requires both adapters.

After the marker commits, the same synchronous checks cover joint market
readiness, checkpoints, exposure, collateral, rejected prices and quote
terms. A Spot BUY must still have its original reservation. Scoped SELL
orders recheck available cash and fees against the current cohort. Listing
orders recheck the opposite book. At dispatch, advance the time sampled
from PostgreSQL by the monotonic time elapsed since the authority read.
Use it for both request expiry and balance freshness, with no extra SQL.

Only the exact pending order being dispatched is excluded from its own
depth calculation during that check. A tracker entry with the same ID
still counts if it is a different object. The exclusion expires on exit.
If a native create is blocked or cancelled before REST dispatch, only
that same task can retire its own confirmed marker while it still holds
the final writer slot. The recorder fences ownership, matches the context,
payload hash and deadline, and checks for conflicting order, receipt and
fill evidence before recording a local failure. A lost commit reply, lost
ownership or conflicting evidence still requires reconciliation. A restart
cannot reconstruct local no-send proof from a missing order on OKX.
Never retry a marked identity.

If cancellation interrupts a rejection, the original create task waits for
the recorder to finish. It can wait again for the recorder slot if interrupted,
but writes the rejection only once. For a proven local failure or a committed
OKX rejection matching the exact request, the tracker publishes one failure
and removes the order from active polling before cancellation propagates.
The executor retains the exchange rejection reason, including price refresh
instructions. When the outcome after dispatch is unknown, the order stays
pending for a late acknowledgement or reconciliation.

Disconnect closes require the stopped owner's durable cleanup scope.
After reading that scope, the service rechecks the resident order and
credential version. A request that changes before the send marker is
rejected. A change detected after the marker leaves the attempt in
`possibly_sent` for reconciliation. Never resubmit that identity.

Use `hummingbot/connector/okx_order_terms.py` for native order fields,
contract conversion and hedge direction. Add new order terms to the
request builder and verifier together. The evidence available to each
caller determines which fields it must supply.

| Boundary | Required evidence |
| --- | --- |
| Managed send | Exact request fields matching the tracked order and authorized scope. |
| Private update | Correlated identity and consistent supplied fields. A sparse update alone cannot authorize terminal recovery. |
| Restart | A zero-fill cancellation also needs an independent empty fill read. |
| Recovery and Admin | Compare full order terms, state and cumulative fills. Admin reports differences without granting permission to trade. |

Exercise both Spot and Perpetual changes in `test_recovery_exchange.py`,
`test_automatic_recovery_proof.py` and the PostgreSQL admission tests.

### OKX fill verification across retries

Spot and Perpetual convert venue rows into `TradeUpdate` values in base units.
Route live pushes and history reads through `ClientOrderTracker`. Use
`OrderEvidence.read_page` for signed Recovery and shutdown reads. Both paths
use `check_fill_batch` in `hummingbot/core/okx_fill_proof.py` to compare trade
identities, amounts, prices and fees. The same execution can have different
timestamps on the private stream and in REST history.

The tracker checks a complete input before splitting it into writer batches.
If the combined quantity exceeds the order size, the tracker rejects the read
without committing its first few fills. A conflicting signed page retains
previously verified receipts and records new IDs in the optional checkpoint
field `okx_order_evidence.unresolved_ids`. Those IDs contribute zero quantity
and block completion until a fresh signed read verifies them. Older checkpoints
without this field load with an empty set.

The PostgreSQL writer rechecks the order after waiting for locks, stages a
detached tracker and publishes new fills only after commit. The database
still checks the durable total in case the tracker is missing a receipt.

### Service availability and automatic read recovery

Optional reporting errors are isolated from required control/receipt publication.
Daily checkpoint attempts are scheduled once per minute, with immediate attempts
for a new reporting day, verified account/environment or currency. Live balance
observations and required control publication keep their existing cadence. Failed
optional checkpoints back off instead of retrying every observer tick.
Invalid daily balance observations roll back to a savepoint; the healthy owner
can still commit its heartbeat and truthful command outcome. Connection errors,
recorder failures and critical commit errors remain fail-closed. Prior reporting
observations lose freshness if their projection fails. Reconciliation claiming
runs as one background task so an optional read cannot occupy the owner loop.

Status publication prepares receipt, daily-balance and guard-history changes
speculatively in one transaction before taking its final BotState row lock.
The final statement locks the row with `FOR UPDATE SKIP LOCKED` and writes the
heartbeat in one round trip. It checks owner, generation, control version,
session, desired state, HALT and the previous guard observation. A busy row or
changed basis rolls back the speculative writes and the observer can retry on
its next cycle. Guard inserts run after receipt and balance work. Their foreign
key locks are compatible with the financial recorder's row lock.

This shortens publication's exclusive critical section; it does not make the
database lock-free. The final update/commit still holds the row, and
[`SKIP LOCKED` applies to row locks, not all table locks](https://www.postgresql.org/docs/14/sql-select.html#SQL-FOR-UPDATE-SHARE).
Critical connection/commit failures and financial rollbacks remain fatal.

Background funding pages also stage bill IO before the final nonwaiting owner
fence. Bill identity is checked after concurrent insert conflicts resolve. The
final fence rechecks the physical owner session/generation; contention or lost
authority rolls back both bills and cursor. Only the `funding_sync` JSON branch
is replaced in SQL, preserving concurrently committed risk state without
decoding/rewriting the full checkpoint in Python while holding its lock.

LIFE controller initialization retries explicitly read-only mode discovery,
reference metadata and book acquisition. Attempts have a 30-second deadline;
backoff starts around one second and doubles up to a thirty-second delay with
jitter. Available Retry-After instructions take precedence. Each attempt runs on
the same controller and the retry is cancellable by stop/switch. Mode/leverage
mutations and their uncertain outcomes are never retried by this helper. HTTP
401/403/404 and invalid configuration are not treated as transient read failures.
Existing connector WS reconnects and feed freshness checks continue to handle
temporary feed outages; recovered feeds do not extend session/step deadlines.

The service checks retained controller tasks, clock and connector polling/user
stream task handles. Completed/failed required tasks close order admission at
both intent and final transport authorization. Controller progress has a deadline
of max(5 seconds, three update intervals); declared read/backoff waits carry their
own deadline. Unknown failed/stalled trading tasks require recovery rather than
blind task/executor restart. File-mode controller restart behavior is preserved.

| Status reason / incident | Recovery |
|---|---|
| `reporting_unavailable`, `engine_reporting_unavailable`, `daily_snapshot_unavailable` | Observation retries automatically; quoting continues while required owner/recorder checks pass |
| `reconciliation_unavailable`, `reconciliation_read_unavailable` | Claim retries with backoff, or read result reports unavailable; no trading mutations |
| `controller_startup_read_retry` | Inspect retry count/next retry; the existing task resumes on successful read |
| `market_data_unavailable` | Inspect per-market freshness/reason; quoting resumes with valid required feeds |
| `controller_task_failed/stopped/stalled`, `clock_task_stopped`, `connector_task_stopped` | Durable HALT; inspect runtime/connector state and reconcile before operator recovery |
| `controller_<startup-stage>_failed` | Verify the named mode/leverage/reference stage and configuration; do not replay an uncertain mutation |
| `operator_stopped`, `session_expired` | Expected idle state; requires explicit new trading intent |

Admin `/status.service` exposes bounded incident diagnostics and observation time.
When PostgreSQL is unavailable it can return HTTP 503 with local process details;
this is not a fresh database/owner observation. Public `/live` checks the API
process and remains healthy through engine replacement. `/startup` requires API
initialization and proxies engine startup; `/ready` proxies trading readiness
and must not be configured as liveness. The supervisor independently probes
engine startup, then engine liveness after initialization; normal stop, feed wait
and HALT do not restart a healthy engine. Core exits emit a stable reason and
exception class without raw driver/credential details. Ownership/persistence
uncertainty retains the controlled exit and recovery gates. Replacing a process
does not clear HALT or authorize trading. Definitive configuration/schema errors
stop the entire service with exit 78; retryable failures use bounded backoff.

Clean shutdown checkpoints known controller drawdown/PnL peaks, preserves existing
V2 position holds, cancels working orders and confirms terminal status before
closing the runtime marker. A false/incomplete cleanup result must terminate the
host while retaining ownership until process death. The service adds a separate 9s process watchdog. Actual SIGTERM/standby behavior
has been verified by the spot/V1 deployment-image harness; V2 spot/perpetual
position/risk restoration uses existing controllers and position holds. A fill
arriving while V2 cleanup snapshots positions retains HALT and requires operator
position reconciliation. Arbitrary custom strategies/executor timers
are not automatically reconstructed after a crash; the persistent HALT prevents
silently resetting their risk state.

## Funding while trading is stopped

The same owner service observes configured and historically traded OKX USDT
perpetual instruments using authenticated account-bill GETs. It continues while
the strategy is stopped, expired, HALTed or spot-only. It never starts a strategy
or sends trading/account mutations. `FUNDING_SYNC_INTERVAL_SECONDS` defaults to
120 (allowed 1–3600); pending catch-up uses bounded batches of two pages with a
one-second scheduling delay. Standby instances do not ingest bills.
The checkpoint records that cadence: coverage is overdue after one configured
interval, and the stale threshold is the greater of five minutes or two intervals.

`funding_bills` stores exact NUMERIC amounts and exchange bill identity scoped by
account/environment. The existing `funding_payments` event table is preserved;
identified bills take precedence over overlapping legacy event groups in daily
reports. The native last-payment poller/recorder is suppressed only on managed
PostgreSQL perpetual connectors. Original file mode remains unchanged.

Bill pages and their checkpoint in `bot_state.recovery_state.funding_sync` commit
atomically under owner fencing. Restart replays an overlapping one-hour window,
including bills for positions already closed. A conservative 89-day history limit
applies to missing reads, while already-observed history remains valid. A downtime
gap starts at the last committed coverage, and an expired overlap is trimmed
without labelling already-covered history missing. The recent/archive readers preserve their
existing authentication, time synchronization and throttling. Historical rates
are null when unavailable; current rates never substitute for settlement rates.

The service must be running to poll. An absent container collects nothing until
restart backfill; no separate watcher container or scheduler is required. The
Cloud Run service needs its configured always-allocated CPU and a retained owner
instance for continuous observation.
