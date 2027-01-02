# Cloud Run operations

Build, configuration, release verification, deployment and logging for the
foreground PostgreSQL service. Start with [service configuration](#service-and-configuration),
then [runtime images](#runtime-image), [offline release verification](#image-and-offline-verification)
and [cloud configuration](#cloud-configuration). Operational diagnostics are in
[logs/severity](#logs-and-severity) and [memory verification](#long-running-memory).
Use the [first deployment checklist](#first-deployment-checklist) for the project
worksheet, stopped-service verification and FE handoff.

Use [PostgreSQL operations](postgres-runtime.md) for DB/ownership/recovery and
[FE integration](fe-integration.md) for control/reporting/authentication. Local
checks do not provision cloud resources or establish real exchange connectivity;
measured release results remain in [reports](../reports/README.md).

## Service and configuration

For a complete BTC-USDT Demo preset with explicit policy settings, see
[OKX Demo configuration](okx-operations.md#demo-preset).
`make build-cloudrun-demo` adds that catalogue and Demo environment defaults to
an existing runtime image; it does not deploy or start a trading session.

Run `hbot serve`, or the equivalent production command
`python -m hummingbot.cli.service`. Set `STORAGE_BACKEND=postgres`; `DATABASE_URL`
is required. Cloud Run rejects file mode. Local invocation
uses the shared dotenv loader; Cloud Run uses injected environment values and
ignores `.env` and rejects `ENV_FILE`/`HBOT_ENV_FILE`. Supply exchange credentials through the environment field names
documented in [runtime operations](postgres-runtime.md).

`BOT_ID` must match the identity already stored in the target database's
`bot_state`. A local restored Demo ledger and a newly initialized cloud database
can have different IDs. Check the target identity before copying environment
settings; do not rename/delete the DB row or clear its history to bypass the
identity fence. Current source reports `bot_identity_mismatch` with permanent
configuration exit78; older images may emit generic `ControlConflict` and retry.
See the [first cloud identity incident](../reports/platform/cloudrun-demo-bot-identity-incident.md).

The ordinary entrypoint is one supervisor with independent API and engine
children inside the same container/service. API ingress binds `0.0.0.0:$PORT`;
engine health binds only to loopback at the adjacent port. Child processes do
not reload dotenv. API replacement preserves the engine/owner; engine replacement
retains the existing recovery/HALT gates. Permanent configuration/schema errors
exit the service; retryable child failures use bounded backoff. Current adoption
evidence and open gates are in [supervision verification](../reports/README.md#historical-records) (Git: `reports/release/mm-service-supervision.md`).

The initial database desired state is stopped. In another process, select a
packaged configuration with `hbot start CONFIG.yml`; `hbot stop` persists user
intent. A platform SIGTERM preserves desired state. The same service remains
alive while stopped, and a non-owner revision remains in standby without
constructing connectors/strategies. Status and versioned acknowledgments come
from PostgreSQL. Unclean exits/unknown external effects retain HALT; process
restart does not reset that state.

The service exposes GET `/startup`, `/live`, and `/ready`. With
`ADMIN_API_ENABLED=true`, it also exposes Basic Auth control/reporting endpoints
and development-only Swagger; see the [FE/API guide](fe-integration.md). Startup becomes
successful after migrations/schema/configuration/credential bootstrap, including
valid stopped or standby states. Public liveness checks the API loop; startup
and readiness proxy the engine after API initialization. The supervisor checks
engine liveness independently. Liveness does not query the DB/exchange.
Readiness describes active trading; do not use it as a deployment startup probe,
because the previous revision may still own the bot.

Copy reviewed non-secret client/strategy/controller YAML into `deploy/cloudrun/conf`
before building. It mirrors the original `conf` layout. The provided client file
disables anonymized metrics; no local `conf`, keystore, `.env`, data or logs are
copied into the cloud image. Strategy/controller modules already come from the
source tree. Configuration hashes and the Cloud Run revision are published in
status. Changing packaged YAML requires rebuilding/retesting the intended image.

## Runtime image

The Demo trigger publishes a native runtime when its inputs change and deploys
each application build by manifest digest. See the [Cloud Build configuration and registry retention guide](../deploy/cloudrun/README.md#demo-cloud-build).

Build the service artifact with `make build-cloudrun`; `CLOUDRUN_IMAGE` selects
its local tag. The upstream `release` / `legacy` targets retain their original
development/interactive packaging.

The `cloudrun` target reuses the builder's compiled Cython extensions and Python
environment at `/opt/conda/envs/hummingbot`. A packaging stage removes compiler,
Conda manager and test tooling using installed package manifests, then copies
the prepared environment and application into the pinned Debian slim runtime.
Runtime dependency versions remain those resolved by the builder. Native
libraries and connector SDKs required by discovery and strategies are retained.
The installed package inventory is `/home/hummingbot/cloudrun-runtime-packages.json`.

The service runs as UID 10001 with packaged SQL and non-secret configuration.
Runtime roots can be read-only; temporary state and Numba cache use `/tmp`.
Valid installed Python bytecode caches are retained, while orphan caches of
removed modules are discarded. Rebuilding dependencies belongs in the builder.

### Images and containers

Images are stored artifacts; containers are processes started from them.
`docker image ls` lists images and `docker ps` lists running containers. Docker's
uncompressed image size, registry download size and process RAM are different
measurements. Multiple tags with the same image ID share stored layers.

`hummingbot-cloudrun:local` is the ordinary local build tag. Offline E2E briefly
uses a loopback registry and a `127.0.0.1:PORT/hummingbot:offline` tag to resolve
an immutable manifest, then removes that registry. Verification creates temporary
database/exchange/client containers, including overlapping old/new bot revisions
for ownership takeover tests. Normal operation needs one service container per
logical bot, connected to PostgreSQL. A local database may use its own container;
Cloud SQL is an external database service.

Builder cache does not ship as part of the runtime image. Keep image selection
separate from cache cleanup; avoid broad prune commands affecting other projects.

### Artifact verification

The offline harness enforces its image-size budget and checks native imports,
Numba JIT, TA-Lib, TLS trust, connector discovery, CLI and packaged migrations in
a network-disabled, read-only container. Release evidence must match the chosen
image/manifest. Packaging changes require fresh image verification.

Historical sizes, package inventories and startup measurements are in the
[image optimization report](../reports/README.md#historical-records) (Git: `reports/platform/cloudrun-image-optimization.md`) and
[PostgreSQL verification report](../reports/README.md#historical-records) (Git: `reports/platform/postgres-verification.md`).

### Long-running memory

The headless service retains at most 1,000 recent connector fill events for
diagnostics; durable fills, fees and history remain in PostgreSQL. Legacy
interactive/file mode keeps full history. When connector balance limits or
snapshot adjustment require full fill history, the service preserves it and logs
`connector_history_unbounded` at WARNING. Do not disable a balance limit simply
to hide memory growth; this special mode requires a separate capacity decision.

The offline memory check reuses the simulator and PostgreSQL harness, injects
fills and UI reads, and rotates/replaces sessions. It records RSS plus task,
strategy/provider and retained-ID counts. A diagnostic GC is requested only
after the measured window and Stop to check collectability; production GC policy
is unchanged. After building the image, run:

```sh
python scripts/test_mm_memory.py --image hummingbot-cloudrun:local --seconds 600 --check-position-startup
```

See [retention review](../reports/performance/mm-memory-retention-review.md) for measured
scope and limitations. A bounded probe is not proof of unlimited uptime.
The supervised load harness records cgroup memory including page cache and
separate RSS/thread/descriptor/PID samples for all three processes; its hour gate
rejects missing/stale role metrics, unexpected restarts and sustained growth.
Maximum per-role timing quantiles are conservative bounds, not pooled percentiles.

`--check-position-startup` also checks the entire runtime log for the resolved
private-position contract-size startup error. It does not change service logging
or relax position/readiness validation.

## Logs and severity

`hbot serve` writes console logs to stdout. It defaults to one JSON object per
line with `severity`, `message`, UTC `timestamp`, logger name, bot ID, config,
owner UUID/generation and revision. The current MM session ID is included when
available. Event, reason, scope, error type and command ID are included when
the logging call supplies them. Multiline messages and tracebacks stay in one
physical JSON line.

Cloud Run collects console output. Its structured-log ingestion recognizes
`severity` and `message`; no sidecar or Google logging dependency is required.
See [Google's service logging guide](https://docs.cloud.google.com/run/docs/logging).

```dotenv
LOG_FORMAT=json
LOG_LEVEL=INFO
```

Local `.env` uses the existing environment loader. On Cloud Run inject these
settings into the revision environment. A settings change requires a process
whole-service restart/new revision; child replacement inherits the original
environment. There is no runtime log-level admin endpoint.

| Level | Meaning / use |
|---|---|
| `DEBUG` | Detailed connector/executor diagnostics; temporarily enable for investigation |
| `INFO` | Normal startup, lifecycle, successful recovery and shutdown |
| `WARNING` | Degradation or transient failure that can recover/retry |
| `ERROR` | Failed operation or incident requiring operator intervention |
| `CRITICAL` | Available for an unrecoverable process-wide failure; ordinary waiting/retry is not critical |

`LOG_LEVEL` is a minimum threshold: `INFO` emits INFO through CRITICAL; `DEBUG`
emits all five. Existing call sites keep their explicit levels. The service
promotes Hummingbot's `network()` calls to WARNING before filtering, so they are
visible at INFO. Custom EVENT/METRIC records remain diagnostic verbosity and
render as DEBUG when admitted. Legacy interactive/file YAML logging keeps its
original NETWORK level and configuration.

SQLAlchemy keeps its WARNING threshold even when the service uses DEBUG, so
routine queries and bound row values do not flood console output. SQLAlchemy
warnings/errors remain visible according to the service threshold. Python
warnings, including Pydantic serializer warnings, go through the same JSON
formatter as WARNING instead of writing multiline text directly to stderr.

`LOG_FORMAT=text` provides readable local output with the same level threshold,
UTC time and context; use JSON for Cloud Logging severity extraction. The service
reinstalls its console formatter after the shared application bootstrap resets
logging. No runtime log files are opened by console-only initialization.

Availability incidents emit WARNING or ERROR consistently with their API
severity. A changed reason or operator-action flag logs immediately; repeated
unchanged incidents remain limited to once per 60 seconds per scope. Recovery
emits INFO. This limits retry noise without hiding escalation.

Order-submission logs distinguish control/admission blocks from transport errors:

| Condition | Severity | `reason_code` |
| --- | --- | --- |
| Stop/shutdown, superseded control version, or expired/changed session authority | INFO | `session_submission_closed` |
| Required markets/data/exposure are not jointly ready | WARNING | `market_not_ready` |
| Other submission safety blocks, unresolved recovery, or missing authority/readiness wiring | ERROR | `submission_safety_blocked` |
| Ownership lost | ERROR | `ownership_lost` |

Both connector and position executor emit `event=order_submission_blocked`,
`scope=connector|executor`, the failure type and an English reason with the order
ID. These messages do not advise checking API keys/network for a local service
block or promise that retry will succeed. A stopped request with HALT, pending
mutations or mismatched recorder configuration retains ERROR priority. Ordinary
transport/exchange failures keep their existing diagnostics. Failed-order state,
retry counts, admission, cleanup and recovery behavior are unchanged; these log
levels do not permit trading or automatically clear a HALT. Unknown guard
failures are not downgraded by guessing from their message text.

Known configured secret values are replaced with `[REDACTED]` in messages,
context and exception output: environment keys containing PASSWORD, PASSPHRASE,
SECRET, API_KEY or DATABASE_URL, plus the encoded/decoded DSN password. Values
shorter than four characters are excluded to avoid corrupting routine text.
This is defense in depth, not detection of every possible secret: avoid logging
credentials, headers, raw requests or arbitrary private payloads, including at
DEBUG. The outer service failure boundary continues to log only sanitized reason
and exception type rather than raw driver/Pydantic exceptions.

Example Cloud Logging filters, with the actual service name substituted:

```text
resource.type="cloud_run_revision"
resource.labels.service_name="YOUR_SERVICE"
severity>=ERROR
```

```text
resource.type="cloud_run_revision"
jsonPayload.event="service_incident"
jsonPayload.reason_code="reporting_unavailable"
```

Use the revision label, `jsonPayload.bot_id`, `owner_generation` and `session_id`
to distinguish restarts, ownership handoffs and sessions. These application logs
do not yet propagate HTTP trace context; Cloud Run request logs remain separate.
The existing application access logger stays disabled, and no Authorization
header or Basic Auth credential is added to these context fields.

### Opt-in engine timing diagnostics

Set `ENGINE_DIAGNOSTICS_ENABLED=true` on the next deployment to enable bounded
engine observations. Default is false. The API child does not start this probe;
engine health remains on its real event loop and keeps its existing timeout.
This setting does not change trading/risk decisions or reset recovery state.

The engine emits WARNING events `engine_loop_stall`, `engine_loop_recovered` and
`engine_stage_slow`. WARNING allows evidence to survive a project sink that drops
INFO. Payload JSON follows `Engine diagnostic ` inside the normal structured
message. Stage times and heartbeat samples use `monotonic_ns`, with a wall-clock
anchor for correlation with supervisor logs. `heartbeat_gap_ms` measures progress
of the diagnostic heartbeat, not an exact strategy-tick or quote-gap duration.
`heartbeat_advanced_during_capture=true` means the stack raced loop recovery;
do not attribute the entire delay to that sampled frame.

Captured stages include strategy ticks/reports, controller cycles, submission,
cancellation, native terminal proof/callbacks, executor termination, financial
checkpoint and fresh ownership reads. SQL cursor round trips exclude checkout
and COMMIT; the enclosing checkpoint/owner stage retains that additional time.
Network waits can emit a slow-stage record with a healthy heartbeat. There is
one WARNING loop capture per30s plus its recovery, and one slow-stage capture per30s.
Each packet is capped at24KB, with96 recent events,32 active spans,8 slow spans
and at most4 thread stacks of12 frames. Active-span overflow is counted;
the recent-event ring overwrites its oldest entries.

Additional INFO `engine_loop_sample` / `engine_loop_sample_recovered` events
retain stacks from separate stalls suppressed by the WARNING budget. Sampling
is limited to once per5s and once per sampled heartbeat; it does not change the
heartbeat or supervisor deadline. Samples are still observations, not proof of
one blocking operation or complete coverage of every probe.

Late heartbeat and loop recovery records can include `full_gc_pauses` for
overlapping generation-two collections lasting at least 100ms. Each record
includes the elapsed interval and CPU time used by the collector thread.

INFO `order_submission_stages` batches retain completed submission phases in a
separate64-entry ring, published by the watchdog at most once per2s. SQL churn
cannot evict these entries. Completion sequence and `dropped_since_previous`
make overflow/retry visible, including parents that finish after their children.
`order.admission` includes queueing, scheduling and native pre-intent checks;
`order.intent` covers the durable intent; `order.place` includes preparation,
final authority/receipt work and HTTP through ACK dispatch; `order.created`
covers recorder publication. These nested/overlapping stages are not additive
or pure wire latency. A placement return alone does not prove Created was
published; private WS can publish before a REST return. IDs remain hashed and
no batch is logged from the trading writer or while holding its diagnostic lock.

For an authenticated OKX order, `order.place` records separate durations for
final send authorization (`final_authority_ms`), dispatch through receipt of
HTTP headers (`wire_headers_ms`), body read and durable receipt storage
(`transport_receipt_ms`), and tracker ACK processing (`tracker_ack_ms`). The
`tracker_recorder_wait_ms` field measures lock acquisition within the tracker
ACK interval. A native OPEN acknowledgement releases the shared recorder lock
during backoff after a confirmed prewrite rollback. Tracker events for the same
order remain serialized, and each retry rebuilds the write from current tracking
state. The HTTP interval includes local scheduling. A receipt transaction
may combine up to four responses already waiting for the recorder. `order.receipt_write`
measures that shared write once, including commit.

`admission_ms` on `order.submit` retains the total admission time on the parent
span, including lock waits and contention retries. On each `order.admission`
span, `admission_slot_wait_ms`,
`recorder_lock_wait_ms` and `ownership_backoff_ms` accumulate the actual time
spent acquiring each local lock or sleeping between retries. The trace lists
only phases that the order entered. Each `order.intent` attempt records
`ownership_row_check_ms` for its PostgreSQL NOWAIT row check, including a
failed check. The rest of the intent span includes preparation, writer
scheduling, database work and rollback or commit. Join the spans by the
hashed order and parent span ID, then use the probe timestamps and the Spot
SELL replacement markers to compare latency with quote activity.

When cumulative recorder contention reaches 50 ms within admission or
placement, the stage and its matching `order.submit` carry
`recorder_lock_wait_evidence` or `final_slot_wait_evidence`. The threshold
for a slow-stage warning due to contention remains 250 ms. The writer totals
include overlapping portions of each hold across retries. Count them once.
`final_slot_wait_ms` is part of `final_authority_ms`. A prepared send queued
behind a tracker update must wait for that update. Once the update finishes,
one such send can precede a later intent, which then gets the next turn.

With engine diagnostics enabled, the existing `intent_admission_waiting`
warning includes the check interval and `ownership_writer_overlap`. This field
names any observed engine writer whose transaction overlapped the check
(`publication`, `funding`, `session_update` or `owner_recovery`).
`ownership_writer_observed_us` measures the longest observed interval from
the writer's lock-statement response to the end of the check or transaction,
whichever came first. Overlap is a candidate for attribution. `unobserved`
means this engine had no matching interval. A writer in another process or a
lock acquired before its SQL response can be outside the observation.
`ownership_writer_in_flight` lists observed writer statements that were still
awaiting a response when the ownership check failed. These statements are
candidates. The engine records confirmed statement responses separately.
The `service.publication` span measures snapshot publication on the worker,
including PostgreSQL work and commit. Its `service.checkpoint_write` child
measures the private liquidity history write before the ownership row is locked.
The existing publication fence commits that checkpoint together with the
public snapshot and heartbeat.

A linked `quote.sell_open` can also carry the first controller report showing
the fill, the account-evidence wait and readiness timestamps, the handoff
request, checkpoint start and commit, the report releasing the level, and the
first replacement proposal that passes the controller checks. These optional timestamps use
the same monotonic clock as the submission trace. Proposal evidence refers to
the same strategy level and generation. The emitted order and level identities
are hashed. Compare the linked timestamps with the controller's quote reason
and side coverage when evaluating an interruption.

`spot_sell_replacement_slow` is a WARNING for a fill-linked Spot SELL replacement
when the first proposal on that level precedes the working replacement's submit
by at least one second. It records hashed executor identities, the successful
executor's proposal, creation and submit times, and any observed prior rejection.
The watchdog keeps up to eight cases per batch and publishes at most once every
30 seconds. This event uses the existing engine diagnostics flag.

Project sink exclusions can discard these INFO events and correlated successful
`Admin status read` records after the service emits them. Check Log Router when
headers carry timing but successful server logs are missing. For Demo, use
the [submission timing API](#demo-submission-timing-retention) below without
changing the project filter, log severity or trading configuration.

Shutdown additionally uses fixed stages `shutdown.total`, `shutdown.core`,
`shutdown.strategy`, `shutdown.hold`, `shutdown.cancel`, `shutdown.proof_before`
and `shutdown.proof_after`. An actual shutdown deadline ERROR includes up to8
active stage names and elapsed milliseconds. It captures neither order IDs nor
arguments; diagnostics unavailable/disabled produces an empty stage list.
The8-second deadline, fresh before/after terminal proof and ownership fence are
unchanged. The proof reader shares three slots across connectors and cancels
and drains sibling readers on failure, rather than waiting for one connector's
whole tail before allowing another connector to start.

Only source filenames, function names and line numbers are sampled. No locals,
source lines, SQL text/parameters, exception messages or raw arguments are
captured. Controller/executor/order identifiers are SHA-256 prefixes (16 hex
characters); hash a known ID the same way to correlate its records. Counters and
maxima are lifetime observations, not proof that a prior maximum caused this
particular timeout. Diagnostic failure cannot grant authority or change a
business return/exception. Clean teardown drains the engine before removing SQL
hooks; incomplete shutdown leaves inert weak hooks until process exit.

For a new candidate, first inspect the bounded packets around the same probe
timestamp, then reproduce a confirmed blocker with TDD. Retain stale/unknown
quote observations and the original quote target. Enabling this diagnostic alone
does not establish production readiness or remove the need for connected tests.

### Demo submission timing retention

The supervised Demo service exposes `GET /api/v1/admin/diagnostics/submissions`
to admins when `ENGINE_DIAGNOSTICS_ENABLED=true`. The API child reads the
local engine over loopback. Live and disabled diagnostics return 404 to an
authenticated admin. An unavailable engine returns 503. There is no DB write
or exchange request for the timing stream. Normal admin authentication applies.

The watchdog retains at most 128 submission batches in memory. Each page
returns at most eight records with the same hashed order IDs and timing
message as the engine log. Omit `cursor` to read from the oldest retained
batch, or start with `cursor=tail` for a new window. Keep polling with
`next_cursor` even on empty pages. Drain immediately while `has_more` is true.
A restart, instance change, evicted cursor or rejected record sets
`discontinuity`. Stop the comparison and collect a new window in that case.

In the local Python environment, supply the trusted Demo HTTPS origin in
`DEMO_ORIGIN` and an admin `ADMIN_ID_TOKEN`, or use `ADMIN_API_USERNAME` and
`ADMIN_API_PASSWORD` when Basic auth is enabled. Keep credentials out of
command arguments. Use a fresh output path for each run.

```sh
mkdir -p build
python -m deploy.cloudrun.collect_demo_submissions "$DEMO_ORIGIN" build/submissions.jsonl --seconds 1800
python -m test.e2e.offline.quote_timing build/submissions.jsonl
```

The [collector](../deploy/cloudrun/collect_demo_submissions.py) starts at
the tail, polls every five seconds and leaves interrupted captures in a
private `.partial` file. Never use a partial file as acceptance evidence.
A continuous sequence alone cannot prove complete order coverage. Capture
before and after the target interval, check batch wall times and match
`--orders` and `--fills` against the same time range. Check session changes
and profile switches separately. Never combine monotonic times from different
processes. The buffer cannot recover old batches removed by Cloud Logging.
Keep raw exports out of Git.

## Image and offline verification

```sh
make build-cloudrun PYTHON=/path/to/hummingbot/python
# Pull test infrastructure before isolated execution:
docker pull postgres:14-alpine
docker pull registry:2
make test-postgres PYTHON=/path/to/hummingbot/python
make test-cloudrun-regression PYTHON=/path/to/hummingbot/python
make test-e2e-offline PYTHON=/path/to/hummingbot/python \
  CLOUDRUN_PREVIOUS_IMAGE=REGISTRY/COMPATIBLE_PREVIOUS_IMAGE@sha256:PREVIOUS_MANIFEST
```

The cloud target compiles Linux amd64 extensions using the existing build,
contains packaged SQL, runs as UID 10001, and executes Python as PID 1. It sets
`PYTHONDONTWRITEBYTECODE` and sends logs to stdout/stderr with bot/config/owner/
generation/revision context. Engine cleanup retains its existing coroutine
deadline. The parent allows a shared 7.5s child shutdown budget with a separate
9s process watchdog; forced/failed child cleanup propagates a nonzero exit.
Google documents a normal 10s SIGTERM grace period.
[Container contract](https://docs.cloud.google.com/run/docs/container-contract)

Offline verification enforces a **1.5 GiB** current-image budget and first checks
native imports, Numba JIT, TA-Lib, TLS trust, SDK discovery, CLI and SQL assets in
a network-disabled read-only container. The previous compatible image may exceed
the new budget because it is used only to exercise upgrade/rollback compatibility.

The E2E harness uses real PostgreSQL 14, the deployment image, read-only roots,
temporary `/tmp`, separate CLI containers, and an independent HTTP/WebSocket
exchange ledger on a Docker internal network. It mounts only immutable test YAML
and simulator assets. The narrow transport override accepts public dummy fixture
credentials and rejects `K_SERVICE`; it cannot be enabled on Cloud Run. No test
queries a real exchange. Its simulator is deliberately limited to named scenarios.

The default all-scenarios suite covers schema, V1/V2 spot/perpetual, MM sessions,
funding/recovery and the optional policy scenarios.
For complete release evidence, prefetch a distinct compatible previous ported
image and supply `CLOUDRUN_PREVIOUS_IMAGE`. The upgrade case runs both images,
replays a mounted test-only additive SQL script through the production migration
runner, changes the selected immutable strategy configuration, hands over ownership,
and rolls back the application while retaining new nullable data and old economics.
The fixture column is never added to the production SQL package. This tests the
specified compatible change; every future release must supply its own compatible
predecessor and review its actual SQL changes. Legacy pre-port images are unsupported.
CI accepts the pinned predecessor in repository variable `HBOT_PREVIOUS_COMPATIBLE_IMAGE`.
Without a compatible predecessor, `release_scope_complete=false`. A passing
scoped/smoke run cannot approve deployment. Regression runs isolate legacy event-loop-dependent
configuration/performance tests from CLI tests that use `asyncio.run()`.

Backend CI runs unit tests and PostgreSQL integration alongside the Cloud Run
image build. The build job pulls `postgres:14-alpine` and `registry:2` once
for the three offline E2E jobs and includes them with the application image in
a single Actions artifact. Each shard verifies all three image IDs after loading.
The optional previous image is pulled separately to preserve its manifest digest.
Each pull has up to three attempts with delays of 5 and 15 seconds.
Each job runs its own scenario list and records the duration of each case. The
required `Hummingbot build + stable tests` check verifies all jobs and combines
the E2E reports only if their image digests, fixture hashes, and scenario results
agree. The `postgres-cloudrun-offline-evidence` artifact contains the combined
`e2e-offline/result.json` and per-shard logs. To reproduce a shard locally, run
`make test-e2e-offline OFFLINE_E2E_SHARD=1/3` after building the image.
If the image artifact has expired before retrying a failed shard, rerun all jobs
to rebuild the shared image.

Before isolation, the harness briefly publishes the image to a disposable
loopback-only registry, resolves/pulls its manifest digest, then removes that
registry. Containers run by that immutable reference. A Docker image/config ID
is not a registry manifest digest. Results, configuration hash, sanitized logs,
ledger and local resource/startup/shutdown/DB measurements remain under
`build/e2e-offline/RUN_ID`. Only that run's containers/network are removed.

## Cloud configuration

Use [service.example.yaml](../deploy/cloudrun/service.example.yaml) as an operator-filled template.
The proposed region is `asia-southeast1`; it is not a verified exchange region or
an already selected cloud project. Configure a dedicated PostgreSQL database,
service account, explicit numeric Secret Manager versions and the tested image's
registry manifest digest. For perpetual credentials, use the corresponding
`HBOT_OKX_PERPETUAL_` variables. No application secret belongs in ordinary YAML.
[Secret injection](https://docs.cloud.google.com/run/docs/configuring/services/secrets)

The example uses the Cloud SQL Unix-socket integration. Grant the service account
Cloud SQL Client access and access to the referenced secrets. A placeholder DSN
shape for psycopg2 is:

```text
postgresql+psycopg2://BOT_USER:URL_ENCODED_PASSWORD@/BOT_DB?host=/cloudsql/PROJECT:asia-southeast1:INSTANCE
```

Match the instance connection name in the annotation and DSN. PostgreSQL table
permissions are separate from cloud IAM. Presets use `ENABLE_AUTO_MIGRATION=false`:
apply SQL separately with all writers stopped and the required DDL privileges,
then run with the tested DML/sequence privileges. Images with the guarded runner
also support explicit `true`: tracked migrations wait for exclusive trading
ownership, with compatible standby before handoff. Incompatible schema changes
still require maintenance. Override older images that bake in unsafe `true`
explicitly during the first upgrade; see the
[migration policy](postgres-runtime.md#migration-policy).

Migration 025 adds `bot_liquidity_checkpoints` for the private rolling coverage
and fill-recovery reporting histories. The new reader restores older snapshots
with inline histories. Older images read the public status from `bot_state`;
they start a new private reporting history after rollback.
With automatic migration enabled, a replacement can serve standby status
from the inline snapshot while the predecessor owns the database. Migration
025 runs after the predecessor releases ownership.

Migration `034_index_reconciliation_orders.sql` adds the ordered market and
update-time index for reconciliation. Allow time for the initial index build
during handoff, since a regular index build blocks writes to `orders`.
The partial index from migration 027 still covers older open orders.

Managed PostgreSQL defaults to `MM_REPORTING_MODE=outbox` when the variable
is absent. An explicit service environment value takes precedence. On Cloud
Run, set it on the service or in [the service manifest](../deploy/cloudrun/service.example.yaml).
Local processes can use [the example environment file](../.env.example).

Apply migration `033_split_reporting.sql` and upgrade all readers before
the first outbox writer takes ownership. Use `legacy` explicitly during a
staged upgrade of an older database. Outbox mode separates owner pulses
and sampled display snapshots from control state. A worker projects accepted
daily balance samples. Orders, fills, risk checks and opening cash remain
on their existing commit paths. For rollback, switch to `drain`, verify a
fresh inline heartbeat and checkpoint, then wait for pending and failed
deliveries to reach zero before choosing `legacy`. See the
[reporting modes and rollout checks](plans/MM_TRADING_STATE_REPORTING_TDD_PLAN.md#implementation-and-gates).

For an upgrade whose required schema cannot validate beside the old owner, use
a stopped-writer maintenance window. API Stop preserves the engine process and
its ownership lock. Save the exact service configuration and verify Stop is
acknowledged; temporarily disable this service with manual scaling0, then verify
the physical owner lock has actually been released. Run the packaged guarded
migration runner, validate the schema and unchanged financial/risk data, then
restore the original scaling while rolling out the verified immutable image.
Keep trading stopped through startup validation; any technical HALT still needs
the normal Check/review/Reset flow and a separate Start. If migration fails,
restore the prior service configuration and retain HALT; do not bypass owner or
schema guards. Check tagged revisions and other writers separately before DDL.
Cloud Run documents disabling a service with manual scaling0 and restoring
automatic scaling [here](https://docs.cloud.google.com/run/docs/configuring/services/manual-scaling#disable-service).
Do not use a transaction-pooling proxy for the advisory
owner session. The tested major is PostgreSQL 14; run the same suite against a
different selected major before claiming support for it.
[Cloud SQL connection](https://docs.cloud.google.com/sql/docs/postgres/connect-run)

The template enables continuous CPU, min/max instances 1 and a 240s HTTP startup
budget for runtime bootstrap. It starts at 2 CPU/2Gi;
local measurements do not establish Cloud Run scheduling or Cloud SQL latency.
The advisory owner still controls overlap. Internal ingress is intentional; use
an appropriate authenticated operations path for health access.
[Cloud Run YAML](https://docs.cloud.google.com/run/docs/reference/yaml/v1)

If exchange keys require IP allowlisting, provision Direct VPC egress and Cloud
NAT with a reserved address. Add these revision annotations using the selected
regional network/subnet; Direct VPC alone does not reserve the outbound address:

```yaml
run.googleapis.com/network-interfaces: '[{"network":"NETWORK","subnetwork":"SUBNET"}]'
run.googleapis.com/vpc-access-egress: all-traffic
```

Allow the configured OKX REST and public/private WebSocket destinations (including
the registration subdomain), DNS/TLS, the chosen DB path and the configured rate
oracle source. The default source also uses public Gate.IO endpoints. Exchange
connectivity and the actual allowlist remain deployment checks, not offline-test
claims. [Static egress](https://docs.cloud.google.com/run/docs/configuring/static-outbound-ip)

Review without deploying:

```sh
python scripts/review_cloudrun.py deploy/cloudrun/service.example.yaml --template
make review-cloudrun-config CLOUDRUN_CONFIG=/path/to/filled-service.yaml \
  CLOUDRUN_EVIDENCE=build/e2e-offline/RUN_ID/result.json
```

The concrete review rejects placeholders, tags, incompatible lifecycle settings,
plaintext credentials, unpinned secrets and a digest differing from the passing
E2E artifact. It also rejects partial smoke reports without the image rollback
gate. It does not call cloud APIs. After the required release gates pass,
an operator may explicitly run `make deploy-cloudrun` with the same configuration,
evidence and selected region. This implementation has not run that target, pushed
an image to an external registry, or performed a Cloud Run staging deployment.

## First deployment checklist

Use this on the selected service; a separate staging service is not required.
Cloud-only items stay open until someone checks the actual deployment. The latest
local release evidence is in the [availability remediation report](../reports/README.md#historical-records) (Git: `reports/implementation/life-mm-availability-remediation.md`).
A passed local gate does not validate IAM, regional exchange access or Cloud SQL.

### Deployment worksheet

Fill these non-secret values before producing a concrete service YAML. Secret
**names and numeric versions** belong here; secret values remain in Secret Manager.

| Input | Decision needed |
|---|---|
| GCP project / region / service | Explicit project; region with verified OKX access |
| Runtime service account | Dedicated account; Cloud SQL Client and access to only the referenced secrets |
| Artifact Registry image | Accessible registry, immutable tested manifest digest, compatible predecessor |
| PostgreSQL | Instance connection name, database/user, tested major, backup/recovery policy and available connections |
| Bot identity | Stable `BOT_ID`, dedicated DB; never reuse the local Demo DB for first production launch |
| Exchange | Explicit `OKX_TRADING_ENV=live` or `demo`, `OKX_SITE`, matching credential secret trio per used connector |
| Admin API | Username/password secret references, FE access route, callers' IAM and CORS origins |
| Egress | Exchange registration region, DNS/TLS/REST/WS destinations; reserved NAT IP if keys use an IP allowlist |
| Trading catalogue | Spot/perpetual/both availability, target pair, balances, budgets, limits and enabled policies |
| Release record | Source, image manifest, offline E2E/load evidence, YAML catalogue hash and secret versions |

The existing template explicitly enables admin API, selects Live exchange routing
and closes development docs with `ENV=production`. **Review that Live choice**;
it is not permission to trade. Demo uses `OKX_TRADING_ENV=demo` and
`HBOT_OKX_DEMO_*` / `HBOT_OKX_PERPETUAL_DEMO_*` names. Do not copy live credentials
into Demo names. Spot-only operation can omit the perpetual secret trio; select
`market_mode=spot` and ensure maintainers/FE do not offer an unprovisioned market.
Keeping a perpetual template in YAML alone does not provision its credentials or
make an unlisted perpetual instrument available. The bundled LIFE catalogue is
an example with disabled optional policies, not approved listing parameters.

### OKX Demo Spot order checks

The following environment variables default to `demo` when omitted.
The connector must also be trading on Demo. Neither switch changes Live
order decisions or selects the exchange environment.

- `MM_SPOT_FILL_RETENTION_MODE=demo` allows already acknowledged, fully
  funded Spot quotes to remain during a verified balance dispute after a
  fill. Fresh orders still require ordinary authorization. Set `shadow` to
  compare decisions without applying retention, or `off` to skip capture.
- `MM_SPOT_EARLY_STOP_CHECK=demo` rejects stopped or superseded Spot
  executor proposals before queuing the intent write in Spot-only sessions.
  Set `off` to revert to the original queue checks.

To restore the earlier Demo behavior, explicitly set `shadow` and `off`
respectively on the revision. Removing both overrides enables both again.

### Before deployment

- [ ] Fill the worksheet and `REPLACE_*` values in a private, reviewed service YAML.
- [ ] Select the packaged YAML. Changing `deploy/cloudrun/conf/` requires a new
  image and matching verification; API cannot override it. Verify that its
  deployed hash and policies are the ones the operator expects.
- [ ] Publish/mirror the tested image to the chosen registry and verify its
  manifest digest against the E2E evidence. Tags and Docker config/image IDs are
  not manifest digests. If copying changes the manifest, verify that exact new
  manifest again; do not edit a result JSON to manufacture a match.
- [ ] Check Cloud SQL connection path, secret access, DDL/DML permissions and
  explicit `ENABLE_AUTO_MIGRATION`. Default false requires migrations with writers
  stopped before rollout; true requires a tested image containing the guarded
  runner and standby/handoff coverage. Budget for overlapping revisions, each with its own
  ceiling. `DB_POOL_SIZE` is the per-instance total: API two, engine the remainder
  (default total five). It is not a database-wide connection ceiling. Only the
  engine acquires trading ownership; API always validates without startup DDL.
- [ ] Keep continuous CPU, min/max one, tested startup `/startup` and liveness
  `/live`. Do not replace startup with `/ready`. Verify ingress/IAM separately
  from application Basic Auth; service YAML does not grant invoker permissions.
- [ ] Keep the initial desired state stopped. A fresh DB initializes stopped;
  **an existing DB can resume its saved running session**, even with no new API
  Start. For a reused DB, persist Stop through the current API/CLI and confirm its
  acknowledgment and absence of working orders before rollout. SIGTERM, changing
  traffic or rebuilding YAML does not erase desired state, positions or HALT.
- [ ] Review rollout/rollback compatibility and DB backups. Stop removes quotes
  while retaining positions; do not advertise Stop as closing exposure.
- [ ] Run template/concrete checks below; retain the reviewed config/evidence pair.

```sh
# Local check only; placeholders are intentionally allowed here.
python scripts/review_cloudrun.py deploy/cloudrun/service.example.yaml --template

# Concrete check: placeholders forbidden, complete E2E scope and digest required.
make review-cloudrun-config \
  CLOUDRUN_CONFIG=/path/to/filled-service.yaml \
  CLOUDRUN_EVIDENCE=build/e2e-offline/RUN_ID/result.json
```

The review now requires explicit PostgreSQL, production docs mode, exchange
routing and enabled admin API; checks pinned admin/Live/Demo secret references;
rejects duplicate environment names and incomplete supplied credential trios.
It checks references, not secret contents, account permissions, packaged market
availability or cloud resources. Keep the default project out of deployment
selection: after the concrete result is reviewed, the existing deployment target
requires `CLOUDRUN_PROJECT` explicitly.

```sh
# Applies an actual revision; run only for the selected reviewed deployment.
make deploy-cloudrun \
  CLOUDRUN_PROJECT=YOUR_PROJECT \
  CLOUDRUN_REGION=YOUR_REGION \
  CLOUDRUN_CONFIG=/path/to/filled-service.yaml \
  CLOUDRUN_EVIDENCE=build/e2e-offline/RUN_ID/result.json
```

### Verify the stopped service

- [ ] Confirm project, region, runtime service account, image digest, CPU/memory,
  ingress, secret versions and effective revision environment in Cloud Run.
- [ ] Verify `/startup` and `/live` succeed through an authorized operations path.
  Stopped/standby can be healthy while `/ready` is unavailable; no trades or fills
  are expected. Startup success does not prove exchange credentials can trade.
- [ ] From the real FE gateway/network, verify `/api/v1/admin/status` and `/profiles`
  with Basic Auth. Compare process/owner revision, fresh heartbeat, `BOT_ID`,
  desired state, acknowledged version and catalogue hash. Wait for ownership
  handoff if needed; traffic reaching a revision does not itself grant ownership.
- [ ] Confirm one effective owner, `desired_state=stopped`, no active session and
  no bot working orders. Investigate stale/unknown observations; do not mark them
  as a confirmed zero balance/zero order count.
- [ ] Verify authenticated production docs/schema/assets return 404; build FE
  types from checked `docs/api/openapi.json`. Verify missing/wrong Basic Auth is
  rejected at the application after passing platform/network access.
- [ ] Check structured JSON severity/context, startup/migration events, unexpected
  ERRORs and restarts. Configure alerts for repeated incidents, stale owner/API,
  restart loops, memory pressure and DB connection pressure. A deliberate stopped
  session is not an incident; no fills alone does not mean no working quotes.
- [ ] Observe that the stopped service stays available without dashboard polling.
  This is a cloud check, not something a Docker test establishes.

Cloud Run minimum instances can still restart, and maximum limits can briefly be
exceeded. Ownership/recovery remains authoritative rather than instance count.
See [minimum instances](https://docs.cloud.google.com/run/docs/configuring/min-instances),
[maximum instances](https://docs.cloud.google.com/run/docs/configuring/max-instances)
and [CPU/billing behavior](https://docs.cloud.google.com/run/docs/configuring/billing-settings).

Measure cold starts and ownership transfer separately. The supervisor defers
dataframe imports and the API can initialize without loading the terminal UI.
For overlapping instances, record when the new instance reports standby,
when the previous owner stops and when the next owner generation appears.
For a running session also measure the gap between the last verified two-sided
quotes and the first verified pair under the new owner. A successful startup
probe alone cannot establish quoting readiness. With only one instance,
replacement may include the full cold start. Before keeping a standby warm,
allow for its CPU, memory and PostgreSQL connections and verify API routing
during overlap. Keep the database ownership fence in place.

### FE and first session

- [ ] Complete the [FE browser acceptance](fe-integration.md#browser-acceptance-checklist)
  on the actual access path: freshness, pending receipts, conflict handling,
  blocked reasons, read-only YAML settings and Stop confirmation.
- [ ] Verify instrument rules, account identity, available LIFE/USDT and approved
  budgets before Live Start. Demo compatibility uses an existing listed pair;
  it cannot prove LIFE liquidity before listing. Do not Start the LIFE example
  merely to make `/ready` green before its instrument exists.
- [ ] For the separately approved first trading session, select provisioned markets,
  a deployed profile and bounded duration/budget through the existing command
  workflow. Verify real working orders, final tick/min-size behavior, fee/balance
  reporting and position-preserving Stop. Record actual scope under `reports/`.
- [ ] During a controlled rollout, verify the new owner/configuration and retained
  stopped intent. An old revision can remain standby/owner during overlap; review
  old traffic, tags and revision minimums if handoff does not finish. Do not bypass
  the DB ownership lock or clear recovery state to force progress.

For an incident, use [OKX blocked-quote handling](okx-operations.md) and
[PostgreSQL recovery](postgres-runtime.md). Retrying a command uses the original
idempotency key/body; a restart or automatic Start must not become a way to clear
HALT. Keep failed cloud checks and actual recovery evidence alongside successes.
