"""Deployment-image E2E on an internal Docker network; never loads local .env."""
import argparse
import hashlib
import json
import re
import secrets
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from hummingbot.client.config.defaults import DEFAULT_ENV_CONFIG  # noqa: E402

BASE_SCENARIOS = (
    "schema", "managed-environment", "spot", "v2-spot", "v2-perpetual", "life-mm", "initial-position-restart",
    "until-stopped", "shutdown-proof", "startup-latency", "funding", "availability", "quote-guards", "drawdown",
    "spot-outflow", "listing-bootstrap", "inventory-skew", "spread-policy", "volatility-defense", "rolling-refresh",
    "feed-recovery", "maker-entry", "submission-uncertainty", "automatic-recovery", "scoped-uncertainty",
    "scoped-positive", "pending-terminal-ws",
)
MANAGED_SCENARIOS = (
    'managed-close-ack-crash', 'managed-close-fill-crash', 'managed-rotation', 'managed-cleanup-repair',
    'managed-close-visibility',
)
CLEANUP_FAULT_SCENARIOS = (
    'managed-close-partial-ws', 'managed-close-partial-cancel',
    'managed-close-partial-live-crash', 'managed-close-partial-cancel-crash',
    'managed-cleanup-fill-db-fault', 'managed-cleanup-removal-db-fault',
)
REDUCTION_SCENARIOS = ('perpetual-reduction-long', 'perpetual-reduction-short')
SCOPED_FAULT_SCENARIOS = ('scoped-rollover', 'scoped-disconnect', 'scoped-oom')


def all_scenarios(*, has_previous_image):
    names = BASE_SCENARIOS + MANAGED_SCENARIOS + CLEANUP_FAULT_SCENARIOS + REDUCTION_SCENARIOS + SCOPED_FAULT_SCENARIOS + ('profile-switch',)
    return names + ('upgrade',) if has_previous_image else names


def parse_shard(value):
    try:
        index, count = map(int, value.split('/'))
        if 1 <= index <= count:
            return index, count
    except ValueError:
        pass
    raise argparse.ArgumentTypeError('Expected an E2E shard in INDEX/COUNT format, e.g. 1/3.')


def shard_scenarios(names, shard):
    index, count = shard
    if not 1 <= index <= count <= len(names):
        raise ValueError('Every E2E shard must have at least one scenario.')
    return names[index - 1::count]


def position_exposure(positions):
    """Compare held contracts and entry terms independently of changing marks."""
    return sorted((row["instId"], row["posSide"], Decimal(row["pos"]),
                   Decimal(row["avgPx"]), Decimal(row["lever"])) for row in positions)


def refreshed_inventory_quotes(live, original_ids):
    """Return one settled venue snapshot; cancellation may occur between reads."""
    rows = live()
    if (len(rows) == 4 and not original_ids.intersection(row['clOrdId'] for row in rows)
            and all(sum(row['side'] == side for row in rows) == 2 for side in ('buy', 'sell'))):
        return rows
    return False


def wait_reversed_inventory(live, skew, original_ids):
    def reversed_bias():
        current = skew()
        return current.get('state') == 'active' and Decimal(current['buy_multiplier']) < Decimal(current['sell_multiplier'])

    poll(reversed_bias, description="observed spot cash inventory reverses the size bias")
    # A BUY can be replaced between the two fills using intermediate cash.
    # Require turnover of that generation too, then assert the sizing once.
    prior = original_ids.union(row['clOrdId'] for row in live())
    return poll(lambda: refreshed_inventory_quotes(live, prior), timeout=60,
                description="ordinary refresh replaces old levels with new inventory sizing")


def pin_manifest(reference):
    """Publish only to a temporary loopback registry, then cache immutable ref.

    A Docker image ID is a config digest, not the registry manifest digest. Close
    this registry before test execution; application containers never need it.
    """
    if re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", reference):
        metadata = json.loads(docker("image", "inspect", reference).stdout)[0]
        assert reference in metadata["RepoDigests"], "Explicit digest must already be cached before offline execution."
        return reference
    docker("image", "inspect", "registry:2")
    name = "hbot-e2e-registry-" + uuid.uuid4().hex[:10]
    try:
        # The daemon lives inside Docker Desktop's Linux VM. Its loopback is
        # distinct from the macOS published-port loopback. Host networking plus
        # an explicit 127.0.0.1 bind works on that VM and native Linux without
        # exposing an unauthenticated registry on an external interface.
        docker("run", "-d", "--name", name, "--network", "host", "-e", "REGISTRY_HTTP_ADDR=127.0.0.1:0", "registry:2")

        def listening():
            logs = docker("logs", name, check=False)
            return re.search(r"listening on 127\.0\.0\.1:(\d+)", logs.stdout + logs.stderr)
        port = poll(listening, timeout=10, description="temporary loopback registry listener").group(1)
        repository = f"127.0.0.1:{port}/hummingbot"
        tag = repository + ":offline"
        docker("tag", reference, tag)
        # Large conda/Cython layers can take several minutes to compress on
        # Docker Desktop. This preparation budget does not relax runtime gates.
        print(f"Preparing local immutable image reference for {reference}", flush=True)
        docker("push", tag, timeout=600)
        metadata = json.loads(docker("image", "inspect", tag).stdout)[0]
        pinned = next(digest for digest in metadata["RepoDigests"] if digest.startswith(repository + "@"))
        docker("pull", pinned, timeout=60)
        return pinned
    finally:
        docker("rm", "-f", "-v", name, check=False)


def docker(*args, timeout=60, check=True):
    result = subprocess.run(["docker", *map(str, args)], capture_output=True, text=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f"Docker operation failed: {args[0]}\n{result.stderr[-2000:]}")
    return result


def poll(check, *, timeout=90, description):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.1)
    raise AssertionError(f"Timed out: {description}")


def verify_cold_guard_delay(events, orders, delay):
    # Both clocks come from containers in the same Docker VM. The simulator
    # records integer milliseconds, so round down the boundary once.
    starts = [event['diagnostics']['recovery_started_at'] for event in events
              if event['current'].get('guard_reason') == 'guard_recovering'
              and event.get('diagnostics', {}).get('recovery_started_at')]
    assert starts and orders, 'Missing cold guard transition or resumed orders'
    boundary = int((Decimal(str(max(starts))) + Decimal(str(delay))) * 1000)
    assert min(int(order['cTime']) for order in orders) >= boundary, 'Order accepted before cold guard delay elapsed'


def life_quotes_recorded(harness, count):
    """Wait for the exact live batch and all outstanding creates before disturbing the market."""
    working = [order for order in harness.ledger()['orders'] if order['state'] in ('live', 'partially_filled')]
    if len(working) != count:
        return False
    statuses = {'buy': 'BuyOrderCreated', 'sell': 'SellOrderCreated'}
    expected = {(row['clOrdId'], row['ordId'], row['instId'], statuses[row['side']], False)
                for row in working}
    rows = json.loads(harness.sql(
        "SELECT COALESCE(json_agg(json_build_array(id, exchange_order_id, "
        "CASE market WHEN 'okx' THEN symbol WHEN 'okx_perpetual' THEN symbol || '-SWAP' END, "
        "last_status, creation_pending)), '[]') "
        "FROM orders WHERE creation_pending OR last_status IN ('BuyOrderCreated', 'SellOrderCreated')"))
    return len(expected) == count and expected == set(map(tuple, rows))


def terminal_cancel_batch_recorded(harness, batch):
    """Prove only the admitted batch; replacement intents may still be pending."""
    if not batch or len(batch) > 200:
        return False
    expected, seen = [], set()
    for row in batch:
        identity, exchange_id = row.get('clOrdId'), row.get('ordId')
        market = {'LIFE-USDT': 'okx', 'LIFE-USDT-SWAP': 'okx_perpetual'}.get(row.get('instId'))
        if (not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9]{1,64}', identity)
                or not isinstance(exchange_id, str) or not exchange_id.isdigit() or market is None or identity in seen):
            return False
        seen.add(identity)
        expected.append(f"('{identity}','{exchange_id}','{market}')")
    return harness.sql("WITH expected(id,exchange_order_id,market) AS (VALUES " + ','.join(expected) + ") "
                       "SELECT count(*) FROM expected e JOIN orders o ON o.id=e.id "
                       "AND o.exchange_order_id=e.exchange_order_id AND o.market=e.market "
                       "WHERE o.config_file_path='life_mm_profiles.yaml' AND NOT o.creation_pending "
                       "AND o.last_status='OrderCancelled'") == str(len(batch))


def http(container, path, data=None, headers=None):
    # Docker internal networks intentionally have no published host ports. Keep
    # the HTTP probe/control client inside the target's network namespace too.
    program = """
import json, os, sys
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
data = None if sys.argv[2] == 'null' else sys.argv[2].encode()
request = Request('http://127.0.0.1:' + os.environ.get('PORT', '8080') + sys.argv[1], data=data, headers={'Content-Type':'application/json', **json.loads(sys.argv[3])})
try:
    with urlopen(request, timeout=2) as response:
        body = json.load(response) if response.headers.get_content_type() == 'application/json' else response.read().decode()
        print(json.dumps([response.status, body]))
except HTTPError as error:
    if error.headers.get_content_type() == 'application/json':
        body = json.load(error)
    else:
        body = error.read(512).decode(errors='replace')
    print(json.dumps([error.code, body]))
except (URLError, TimeoutError):
    print('[null,null]')
"""
    try:
        result = docker("exec", container, "python", "-c", program, path, json.dumps(data), json.dumps(headers or {}), timeout=10, check=False)
    except subprocess.TimeoutExpired:
        # Cold emulated imports may delay the probe process itself. Keep the
        # enclosing health deadline. Only the caller knows if a POST is replayable.
        if data is None and path in ("/startup", "/ready", "/live"):
            return None, None
        raise
    return json.loads(result.stdout) if result.returncode == 0 else (None, None)


class Harness:
    def __init__(self, image, assets, report, trading_environment="live"):
        self.prefix = "hbot-e2e-" + uuid.uuid4().hex[:10]
        self.network = self.prefix + "-network"
        self.pg = self.prefix + "-pg"
        self.simulator = self.prefix + "-exchange"
        self.containers = []
        self.image = image
        self.assets = assets
        self.report = report
        self.password = secrets.token_hex(16)
        self.env = {"DATABASE_URL": f"postgresql+psycopg2://postgres:{self.password}@db:5432/hbot_test_offline",
                    "ENABLE_AUTO_MIGRATION": "true", "BOT_ID": "hummingbot", "PORT": "8080",
                    "ADMIN_API_ENABLED": "false",
                    "HBOT_OKX_API_KEY": "offline-key", "HBOT_OKX_SECRET_KEY": "offline-secret",
                    "HBOT_OKX_PASSPHRASE": "offline-pass", "HBOT_OFFLINE_HTTP_ORIGIN": "http://exchange:8080"}
        self.metrics = {}
        self.env["OKX_TRADING_ENV"] = trading_environment
        if trading_environment == "live":
            # Positive dual-market fixtures need the complete reviewed ENV
            # bundle. Negative cases explicitly remove the targeted bundle.
            for field, value in (("API_KEY", "offline-key"), ("SECRET_KEY", "offline-secret"), ("PASSPHRASE", "offline-pass")):
                self.env["HBOT_OKX_PERPETUAL_" + field] = value
        if trading_environment == "demo":
            for prefix in ("HBOT_OKX_DEMO_", "HBOT_OKX_PERPETUAL_DEMO_"):
                for field, value in (("API_KEY", "offline-key"), ("SECRET_KEY", "offline-secret"), ("PASSPHRASE", "offline-pass")):
                    self.env[prefix + field] = value

    def run_container(self, name, args, command=(), env=None, publish=False):
        options = ["run", "-d", "--name", name, "--network", self.network]
        for key, value in (env or {}).items():
            options += ["-e", f"{key}={value}"]
        docker(*options, *args, self.image, *command)
        self.containers.append(name)
        return name

    def port(self, name):
        return name

    def sql(self, statement, *, timeout=60):
        return docker("exec", self.pg, "psql", "-U", "postgres", "-d", "hbot_test_offline", "-At", "-v", "ON_ERROR_STOP=1",
                      "-c", statement, timeout=timeout).stdout.strip()

    def state(self):
        return json.loads(self.sql("SELECT row_to_json(b) FROM public.bot_state b"))

    def observed_state(self):
        """Read projected fields and control in one statement, using the runtime fences."""
        mode = self.env.get('MM_REPORTING_MODE', DEFAULT_ENV_CONFIG['MM_REPORTING_MODE'])
        if mode.strip().lower() not in ('display', 'split', 'outbox'):
            return self.state()

        from datetime import datetime

        from hummingbot.model.observed_state import project, read_extras

        # Fixture seeding and control CAS checks still compare the raw authority row.
        row = json.loads(self.sql(f"""
            SELECT row_to_json(observed) FROM (
                SELECT b.*, extract(epoch FROM clock_timestamp()) AS database_now
                       {read_extras(public=True)}
                FROM public.bot_state b
            ) AS observed
        """))
        if row.get('pulse_at'):
            row['pulse_at'] = datetime.fromisoformat(row['pulse_at'])
        project(row)
        return row

    def ledger(self):
        status, body = http(self.exchange_port, "/ledger")
        assert status == 200
        return body

    def control(self, **data):
        status, body = http(self.exchange_port, "/control", data)
        assert status == 200, f"Simulator /control {list(data)} returned {status} with {body!r}"

    def setup(self):
        docker("network", "create", "--internal", self.network)
        docker("run", "-d", "--name", self.pg, "--network", self.network, "--network-alias", "db", "--memory", "512m",
               "-e", "POSTGRES_DB=hbot_test_offline", "-e", "POSTGRES_PASSWORD=" + self.password, "postgres:14-alpine")
        self.containers.append(self.pg)
        poll(lambda: docker("exec", self.pg, "pg_isready", "-U", "postgres", check=False).returncode == 0,
             timeout=30, description="PostgreSQL readiness")
        self.run_container(self.simulator, ["--platform", "linux/amd64", "--network-alias", "exchange", "--read-only",
                                            "--tmpfs", "/tmp:rw,nosuid,size=128m", "--mount",
                                            f"type=bind,source={self.assets},target=/test-assets,readonly"],
                           command=["python", "/test-assets/exchange.py"], publish=True)
        self.exchange_port = self.port(self.simulator)
        poll(lambda: http(self.exchange_port, "/ledger")[0] == 200, timeout=30, description="simulator readiness")
        assert json.loads(docker("network", "inspect", self.network).stdout)[0]["Internal"]

    def start(self, revision, *, auto_migrate=True, runtime_role=False, expect_failure=False, additive_fixture=False,
              storage_backend="postgres", instrumented=False, trace_directory=None, incident_directory=None, availability=False,
              instrumented_entrypoint='load_entrypoint.py', cpus=1, network_alias=None, memory_mib=None):
        name = self.prefix + "-" + revision
        env = {**self.env, "K_REVISION": revision, "ENABLE_AUTO_MIGRATION": str(auto_migrate).lower(),
               "STORAGE_BACKEND": storage_backend}
        if runtime_role:
            env["DATABASE_URL"] = f"postgresql+psycopg2://hbot_runtime:{self.password}@db:5432/hbot_test_offline"
        mounts = []
        if additive_fixture:
            mounts += ["--mount", f"type=bind,source={self.assets / '999_offline_upgrade.sql'},target=/home/hummingbot/"
                       "hummingbot/model/db_migration/postgres/scripts/999_offline_upgrade.sql,readonly"]
        for directory, filenames in {"strategies": ["pmm.yml", "pmm-revised.yml"], "controllers": ["controller-spot.yml", "controller-perpetual.yml"],
                                     "scripts": ["script-perpetual.yml"]}.items():
            for filename in filenames:
                mounts += ["--mount", f"type=bind,source={self.assets / filename},target=/home/hummingbot/conf/{directory}/{filename},readonly"]
        if (self.assets / "life_mm_profiles.yaml").is_file():
            mounts += ["--mount", f"type=bind,source={self.assets / 'life_mm_profiles.yaml'},target=/home/hummingbot/conf/life_mm_profiles.yaml,readonly"]
        if instrumented or availability:
            mounts += ["--mount", f"type=bind,source={self.assets},target=/test-assets,readonly"]
        if trace_directory is not None:
            assert instrumented
            env["HBOT_LOAD_TRACE_DIRECTORY"] = "/trace-output"
            mounts += ["--mount", f"type=bind,source={trace_directory},target=/trace-output"]
        if incident_directory is not None:
            assert instrumented
            env['HBOT_LOAD_INCIDENT_DIRECTORY'] = '/incident-output'
            mounts += ['--mount', f'type=bind,source={incident_directory},target=/incident-output']
        if memory_mib is not None:
            assert memory_mib in (1024, 1536, 2048)
        memory = '2g' if memory_mib is None else str(memory_mib) + 'm'
        self.run_container(name, ["--platform", "linux/amd64", "--cpus", str(cpus), "--memory", memory,
                                  *(['--memory-swap', memory] if memory_mib is not None else []), "--read-only",
                                  "--tmpfs", "/tmp:rw,nosuid,size=128m",
                                  *(['--network-alias', network_alias or 'bot'] if instrumented or network_alias else []), *mounts],
                           env=env, publish=True, command=(["python", "/test-assets/availability_service.py"] if availability else
                                                           ["python", "/test-assets/" + instrumented_entrypoint] if instrumented else ()))
        port = self.port(name)
        started = time.monotonic()
        if expect_failure:
            poll(lambda: json.loads(docker("inspect", name).stdout)[0]["State"]["Status"] == "exited",
                 timeout=200, description=f"{revision} rejected before trading")
            assert json.loads(docker("inspect", name).stdout)[0]["State"]["ExitCode"] != 0
            assert not self.ledger()["accepted"]
            return name, port

        def startup_ready():
            if http(port, "/startup")[0] == 200:
                return True
            state = json.loads(docker("inspect", name).stdout)[0]["State"]
            assert state["Running"], f"{revision} exited before startup; inspect retained container logs"
            return False

        poll(startup_ready, timeout=200, description=f"{revision} validated startup")
        self.metrics[revision + "_startup_s"] = round(time.monotonic() - started, 3)
        assert http(port, "/live")[0] == 200
        expected = ("b'python\\x00/test-assets/availability_service.py" if availability else
                    f"b'python\\x00/test-assets/{instrumented_entrypoint}" if instrumented else "b'python\\x00-m\\x00hummingbot.cli.service")
        assert docker("exec", name, "python", "-c", "from pathlib import Path; print(Path('/proc/1/cmdline').read_bytes())").stdout.startswith(expected)
        return name, port

    def cli(self, *args, success=True):
        options = ["run", "--rm", "--platform", "linux/amd64", "--network", self.network, "--read-only",
                   "--tmpfs", "/tmp:rw,nosuid,size=128m"]
        for key, value in self.env.items():
            options += ["-e", f"{key}={value}"]
        result = docker(*options, self.image, "hbot", *args, timeout=60, check=False)
        if success:
            assert result.returncode == 0, result.stderr[-2000:] + result.stdout[-2000:]
        else:
            assert result.returncode != 0
        return result.stdout

    def engine_identity(self, name):
        # PID1 is the engine in the previous compatible image. New images keep
        # the supervisor alive while physically replacing a failed engine.
        program = """from pathlib import Path
for pid in Path('/proc/1/task/1/children').read_text().split():
    try:
        args=(Path('/proc')/pid/'cmdline').read_bytes().decode().split(chr(0))
        if '--role' in args and args[args.index('--role')+1]=='engine':
            print(pid)
            break
    except FileNotFoundError:
        pass
else:
    print(1)
"""
        return int(docker('exec', name, 'python', '-c', program).stdout)

    def wait_failed_engine(self, name, identity, *, timeout=15):
        if identity == 1:
            poll(lambda: json.loads(docker('inspect', name).stdout)[0]['State']['Status'] == 'exited',
                 timeout=timeout, description='failed legacy engine exits')
            return
        poll(lambda: docker('exec', name, 'test', '-d', f'/proc/{identity}', check=False).returncode != 0,
             timeout=timeout, description='failed engine is physically reaped')
        assert json.loads(docker('inspect', name).stdout)[0]['State']['Status'] == 'running'
        self.metrics[name + '_failed_engine_reaped'] = identity
        # The next assertion deliberately starts a distinct owner/container.
        # Stop the surviving supervisor so its replacement cannot compete.
        self.terminate(name, success=False)

    def terminate(self, name, *, success=True):
        started, requested_at = time.monotonic(), time.time()
        docker("kill", "--signal", "TERM", name)
        try:
            poll(lambda: json.loads(docker("inspect", name).stdout)[0]["State"]["Status"] == "exited",
                 timeout=9.5, description="PID 1 shutdown")
        finally:
            state = self.record_shutdown_state(name, started, requested_at)
        assert not state['OOMKilled']
        if success:
            assert state["ExitCode"] == 0, docker("logs", name, check=False).stdout[-2000:]
        self.metrics[name.rsplit("-", 1)[-1] + "_shutdown_s"] = round(time.monotonic() - started, 3)

    def record_shutdown_state(self, name, started, requested_at):
        row = dict(container=name, requested_at_utc_seconds=requested_at,
                   elapsed_seconds=round(time.monotonic() - started, 6))
        state = {}
        try:
            inspected = docker("inspect", name, check=False)
            if inspected.returncode == 0:
                source = json.loads(inspected.stdout)[0]["State"]
                state = {key: source[key] for key in (
                    "Status", "Running", "Pid", "OOMKilled", "Dead", "ExitCode", "StartedAt", "FinishedAt") if key in source}
            else:
                row["inspect_exit_code"] = inspected.returncode
        except (OSError, ValueError, KeyError, IndexError) as error:
            row["inspect_error_type"] = type(error).__name__
        row["state"] = state
        self.report.mkdir(parents=True, exist_ok=True)
        self.report.joinpath(name + "-shutdown-state.json").write_text(json.dumps(row, indent=2) + "\n")
        return state

    def wait_orders(self, count):
        ledger = poll(lambda: (value if len((value := self.ledger())["accepted"]) >= count else None),
                      description=f"independent exchange ledger accepted {count} orders")
        assert len(ledger["accepted"]) == count and not ledger["unknown"], "Unexpected order count or unspecified simulator endpoint; inspect retained ledger."
        assert len({order["clOrdId"] for order in ledger["accepted"]}) == count
        return ledger["accepted"]

    def wait_running(self, port):
        poll(lambda: http(port, "/ready")[0] == 200, description="reconciliation then trading readiness")

    def no_runtime_files(self, name):
        program = """from pathlib import Path
paths = [Path('/home/hummingbot') / value for value in ('data', 'logs', 'conf/connectors')]
assert all(not list(path.rglob('*')) for path in paths)
assert not Path('/home/hummingbot/conf/.password_verification').exists()
assert not list(Path('/home/hummingbot').rglob('*.sqlite'))
"""
        docker("exec", name, "python", "-c", program)

    def reviewed_test_recovery(self):
        """Test-only operator maintenance, after independent exposure review.

        The application has no automatic HALT reset. This deliberately demonstrates
        that repeated process restarts alone cannot reopen the risk gate.
        """
        row = self.state()
        assert row["status"]["phase"] == "halted" and not row["status"]["engine"]["strategy_running"]
        assert self.sql("SELECT count(*) FROM public.orders WHERE creation_pending") == "0"
        # HALT intentionally withholds trading bootstrap. A test operator must
        # cancel known remaining quotes independently rather than expecting a
        # halted strategy to be reconstructed just to run cleanup.
        ledger = self.ledger()
        if any(order['state'] in ('live', 'partially_filled') for order in ledger['orders']):
            from scripts.mm_load_ledger import ledger_violations
            rows = json.loads(self.sql("SELECT COALESCE(json_agg(t),'[]') FROM (SELECT market,order_id,exchange_trade_id,"
                                       "amount::text,price::text,trade_fee,trade_fee_in_quote::text FROM trade_fills "
                                       "WHERE config_file_path <> 'load-history.yaml') t"))
            assert not ledger_violations(ledger, rows), 'Operator review has incomplete fill/fee evidence'
            assert self.sql("SELECT count(*) FROM runtime_journal WHERE kind='fill' AND NOT applied") == '0', \
                'Unapplied financial effects require reviewed projection, not a fixture flag reset'
            known = set(json.loads(self.sql("SELECT COALESCE(json_agg(id),'[]') FROM orders WHERE NOT creation_pending")))
            assert {order['clOrdId'] for order in ledger['orders']} <= known
            self.operator_cancel_fixture_orders(ledger)
        assert all(order["state"] in ("filled", "canceled") for order in self.ledger()["orders"])
        assert self.sql("SELECT count(*) FROM runtime_journal WHERE kind='fill' AND NOT applied") == '0'
        self.sql("UPDATE public.bot_state SET recovery_state=(recovery_state - 'halt' - 'halt_kind' - 'reason' "
                 "- 'shutdown_incomplete') || '{\"runtime_active\":false}'::jsonb")

    def operator_cancel_fixture_orders(self, ledger):
        """Explicit test operator, independent of the halted application's keys/tasks."""
        import base64
        import hmac
        from datetime import datetime, timezone
        orders = [dict(clOrdId=order['clOrdId'], instId=order['instId']) for order in ledger['orders']
                  if order['state'] in ('live', 'partially_filled')]
        for offset in range(0, len(orders), 20):
            data = orders[offset:offset + 20]
            path = '/api/v5/trade/cancel-batch-orders'
            stamp = datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
            signature = base64.b64encode(hmac.new(b'offline-secret', (stamp + 'POST' + path + json.dumps(data)).encode(),
                                                  hashlib.sha256).digest()).decode()
            headers = {'OK-ACCESS-KEY': 'offline-key', 'OK-ACCESS-PASSPHRASE': 'offline-pass',
                       'OK-ACCESS-TIMESTAMP': stamp, 'OK-ACCESS-SIGN': signature}
            if self.env['OKX_TRADING_ENV'] == 'demo':
                headers['x-simulated-trading'] = '1'
            code, response = http(self.exchange_port, path, data, headers)
            assert code == 200 and response['code'] == '0' and all(row['sCode'] == '0' for row in response['data'])
        self.metrics['explicit_fixture_operator_cancels'] = self.metrics.get('explicit_fixture_operator_cancels', 0) + len(orders)

    def reviewed_legacy_initialization(self):
        """Test-only reviewed permission for normal startup to reconcile known effects.

        Unlike automatic MM recovery this deliberately requires an operator and a
        separate Start. No intent/fill/tracker is deleted or marked terminal here.
        Startup must prove, persist and cancel the old orders before admitting new ones.
        """
        from test.e2e.offline.scenarios.mm_legacy_recovery_fixture import review

        from hummingbot.connector.okx_environment import OKXEnvironment
        row = self.state()
        assert row['config_type'] == 'v1-strategy' and row['config_file_path'] == 'pmm.yml'
        assert row['status']['phase'] == 'halted' and not row['status']['engine']['strategy_running']
        assert row['recovery_state'].get('halt') and not row['recovery_state'].get('pending_mutations')
        assert not any(value.get('_is_stop_triggered') or value.get('mm_drawdown_breach')
                       for value in (row['recovery_state'].get('strategy_checkpoints') or {}).values())
        orders = json.loads(self.sql("SELECT COALESCE(json_agg(t),'[]') FROM (SELECT o.*, a.context AS attempt_context "
                                     "FROM orders o LEFT JOIN submission_attempts a ON a.order_id=o.id) t"))
        fills = json.loads(self.sql("SELECT COALESCE(json_agg(t),'[]') FROM trade_fills t"))
        environment = OKXEnvironment.load(environ=self.env)
        proof = review(self.ledger(), orders, fills, dict(mode=environment.mode, site=environment.site))
        event = uuid.uuid4().hex
        self.sql("BEGIN; INSERT INTO admin_audit_events "
                 "(bot_id,event_key,request_id,actor_kind,actor_id,actor_role,action,outcome,details,created_at) "
                 f"VALUES ('hummingbot','{event}','{event}','maintenance','offline-fixture-operator','admin',"
                 "'fixture_reviewed_legacy_initialization','succeeded','{}'::jsonb,clock_timestamp()); "
                 "UPDATE bot_state SET recovery_state=recovery_state - 'halt' - 'halt_kind' - 'reason' - 'shutdown_incomplete' "
                 f"WHERE owner_uuid='{row['owner_uuid']}' AND control_version={int(row['control_version'])}; COMMIT")
        assert not self.state()['recovery_state'].get('halt')
        self.metrics.setdefault('explicit_legacy_reviews', []).append(proof)

    def scenario(self):
        print("Offline E2E: bootstrap, standby and deterministic orders", flush=True)
        first, port = self.start("first")
        poll(lambda: self.state()["owner_uuid"], description="first owner")
        assert http(port, "/ready")[0] == 503 and self.state()["desired_state"] == "stopped"
        generation = self.state()["owner_generation"]
        second, second_port = self.start("second", auto_migrate=False)
        assert http(second_port, "/startup")[1]["state"] == "standby"
        self.cli("start", "pmm.yml", "--timeout", "0", "--expected-version", "0", "--json")
        self.wait_running(port)
        orders = self.wait_orders(2)
        self.metrics["local_steady_resources"] = docker(
            "stats", "--no-stream", "--format", "cpu={{.CPUPerc}} memory={{.MemUsage}}", first).stdout.strip()
        latency = """import json,time
from sqlalchemy import text
from hummingbot.client.config.runtime_config import RuntimeSettings
from hummingbot.model.db_migration.postgres.connection import create_postgres_engine
engine=create_postgres_engine(RuntimeSettings.from_environment())
samples=[]
with engine.connect() as connection:
    for _ in range(25):
        started=time.perf_counter()
        assert connection.execute(text('SELECT 1')).scalar()==1
        samples.append((time.perf_counter()-started)*1000)
engine.dispose()
print(json.dumps({'select_one_p95_ms':sorted(samples)[23]}))
"""
        self.metrics["local_database"] = json.loads(docker("exec", first, "python", "-c", latency).stdout)
        assert {(order["side"], Decimal(order["sz"]), Decimal(order["px"])) for order in orders} == {
            ("buy", Decimal("0.1"), Decimal("99")), ("sell", Decimal("0.1"), Decimal("101"))}
        poll(lambda: self.sql("SELECT count(*) FROM public.orders WHERE NOT creation_pending") == "2",
             description="durable creation acknowledgments")
        buy = next(order for order in orders if order["side"] == "buy")
        print("Offline E2E: partial/duplicate fills and separate CLI history", flush=True)
        for number, amount, fee in ((1, "0.04000001", "0.004000000000000001"),
                                    (2, "0.05999999", "0.005999999999999999")):
            if number == 2:
                subscriptions = len(self.ledger()["subscriptions"])
                self.control(drop_ws=True)
                poll(lambda: {"books", "orders", "account"} <= {
                    item["channel"] for item in self.ledger()["subscriptions"][subscriptions:]},
                    description="public/private WebSocket reconnect and subscriptions")
            self.control(fill={"clOrdId": buy["clOrdId"], "amount": amount, "fee": fee}, duplicate=True)
            poll(lambda: self.sql("SELECT count(*) FROM public.trade_fills") == str(number), description="deduplicated partial fill")
        self.control(replay_trade_id="1")
        totals = json.loads(self.sql("SELECT json_build_object('amount',sum(amount)::text,'fees',sum(trade_fee_in_quote)::text,'price',min(price)::text) FROM public.trade_fills"))
        # PostgreSQL recorder decimals use natural units.
        assert Decimal(totals["amount"]) == Decimal("0.1")
        assert Decimal(totals["fees"]) == Decimal("0.01")
        assert Decimal(totals["price"]) == Decimal("99")
        history = self.cli("history", "pmm.yml")
        assert "-0.01" in history and "last recorded fill" in history and "error:" not in history
        self.report.joinpath("history.txt").write_text(history)
        snapshot = json.loads(self.cli("status", "--json"))
        assert snapshot["running"] and snapshot["acknowledged_version"] == 1
        self.cli("stop", "--expected-version", "0", "--timeout", "0", success=False)
        self.cli("stop", "--expected-version", "1", "--timeout", "9", "--json")
        assert self.state()["desired_state"] == "stopped" and http(port, "/ready")[0] == 503
        self.no_runtime_files(first)
        self.terminate(first)
        print("Offline E2E: clean handover and fresh DML-only restart", flush=True)
        poll(lambda: self.state()["owner_generation"] > generation, description="standby ownership handover")
        assert len(self.ledger()["accepted"]) == 2
        self.cli("start", "pmm.yml", "--expected-version", "2", "--timeout", "0", "--json")
        self.wait_running(second_port)
        self.wait_orders(4)
        self.terminate(second)
        assert self.state()["desired_state"] == "running" and self.state()["control_version"] == 3
        # A fresh process with DML-only privileges uses the validated existing schema.
        self.sql(f"CREATE ROLE hbot_runtime LOGIN PASSWORD '{self.password}'; GRANT USAGE ON SCHEMA public TO hbot_runtime; "
                 "GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA public TO hbot_runtime; "
                 "GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA public TO hbot_runtime")
        third, third_port = self.start("third", auto_migrate=False, runtime_role=True)
        self.wait_running(third_port)
        self.wait_orders(6)
        assert self.sql("SELECT count(*) FROM public.trade_fills") == "2"
        self.no_runtime_files(third)
        docker("kill", "--signal", "KILL", third)
        print("Offline E2E: SIGKILL recovery must retain HALT", flush=True)
        fourth, fourth_port = self.start("fourth", auto_migrate=False)
        poll(lambda: self.state()["status"].get("phase") == "halted", description="durable HALT after unclean exit")
        assert self.state()["recovery_state"]["halt"] and http(fourth_port, "/ready")[0] == 503
        assert len(self.ledger()["accepted"]) == 6
        self.no_runtime_files(fourth)
        print("Offline E2E: accepted request loses ACK across paused owner/session loss", flush=True)
        self.reviewed_legacy_initialization()
        self.cli("start", "pmm.yml", "--replace", "--expected-version", "3", "--timeout", "0", "--json")
        self.wait_running(fourth_port)
        self.wait_orders(8)
        assert all(order["state"] in ("filled", "canceled") for order in self.ledger()["orders"][:6])
        self.cli("stop", "--expected-version", "4", "--timeout", "9", "--json")
        self.control(hold_ack=True)
        self.cli("start", "pmm.yml", "--expected-version", "5", "--timeout", "0", "--json")
        self.wait_orders(10)
        assert self.sql("SELECT count(*) FROM public.orders WHERE creation_pending") == "2"
        failed_identity = self.engine_identity(fourth)
        docker("pause", fourth)
        self.sql("SELECT pg_terminate_backend(pid) FROM pg_locks WHERE locktype='advisory' AND granted "
                 "AND classid=1212305236 AND objid=1 AND objsubid=2")
        fifth, fifth_port = self.start("fifth", auto_migrate=False)
        poll(lambda: self.state()["status"].get("phase") == "halted", description="lost-ACK successor HALT")
        assert http(fifth_port, "/ready")[0] == 503
        assert self.state()["recovery_state"]["halt"]
        self.control(hold_ack=False)
        docker("unpause", fourth)
        self.wait_failed_engine(fourth, failed_identity)
        assert len(self.ledger()["accepted"]) == 10 and not self.ledger()["unknown"]
        assert self.sql("SELECT count(*) FROM public.trade_fills") == "2"
        assert self.sql("SELECT count(*) FROM public.orders WHERE creation_pending") == "2"
        self.no_runtime_files(fifth)
        print("Offline E2E: database outage closes the runtime and restart remains HALTed", flush=True)
        self.reviewed_legacy_initialization()
        self.cli("start", "pmm.yml", "--replace", "--expected-version", "6", "--timeout", "0", "--json")
        self.wait_running(fifth_port)
        self.wait_orders(12)
        # The venue ledger records acceptance before delivering the create ACK.
        # Prove all twelve rows are durable before injecting the database outage.
        poll(lambda: self.sql("SELECT count(*) = 12 AND count(*) FILTER (WHERE creation_pending) = 0 "
                              "FROM public.orders") == "t",
             timeout=20, description="durable creation acknowledgments before the PostgreSQL outage")
        assert all(order["state"] in ("filled", "canceled") for order in self.ledger()["orders"][:10])
        failed_identity = self.engine_identity(fifth)
        docker("stop", "--time", "5", self.pg)
        self.wait_failed_engine(fifth, failed_identity)
        assert len(self.ledger()["accepted"]) == 12
        docker("start", self.pg)
        poll(lambda: docker("exec", self.pg, "pg_isready", "-U", "postgres", check=False).returncode == 0,
             timeout=30, description="PostgreSQL restored")
        sixth, sixth_port = self.start("sixth", auto_migrate=False)
        poll(lambda: self.state()["status"].get("phase") == "halted", description="DB outage restart recovery gate")
        assert http(sixth_port, "/live")[0] == 200 and http(sixth_port, "/ready")[0] == 503
        assert len(self.ledger()["accepted"]) == 12
        self.reviewed_legacy_initialization()
        self.cli("start", "pmm.yml", "--replace", "--expected-version", "7", "--timeout", "0", "--json")
        self.wait_running(sixth_port)
        orders = self.wait_orders(14)
        buy = next(order for order in orders[-2:] if order["side"] == "buy")
        self.interrupt_recorder(sixth, buy)
        seventh, seventh_port = self.start("seventh", auto_migrate=False)
        poll(lambda: self.state()["status"].get("phase") == "halted", description="interrupted recorder reconciliation HALT")
        assert http(seventh_port, "/ready")[0] == 503
        assert self.sql("SELECT count(*) FROM trade_fills") == "2", "HALT must not silently start a recorder"
        self.reviewed_legacy_initialization()
        self.cli("start", "pmm.yml", "--replace", "--expected-version", "8", "--timeout", "0", "--json")
        self.wait_running(seventh_port)
        self.wait_orders(16)
        poll(lambda: self.sql("SELECT count(*) FROM public.trade_fills") == "3", description="exchange fill recovered after rolled back transaction")
        assert Decimal(self.sql("SELECT sum(amount) FROM public.trade_fills")) == Decimal("0.14")
        assert Decimal(self.sql("SELECT sum(trade_fee_in_quote) FROM public.trade_fills")) == Decimal("0.014")
        assert "-0.014" in self.cli("history", "pmm.yml")
        assert len(self.ledger()["accepted"]) == 16
        self.cli("stop", "--expected-version", "9", "--timeout", "9", "--json")
        self.metrics["accepted_orders"] = 16
        self.metrics["persisted_fills"] = 3
        self.metrics["websocket_reconnect"] = True
        self.metrics["interrupted_recorder_recovered"] = True

    def interrupt_recorder(self, process, order):
        print("Offline E2E: interrupt a recorder transaction behind a real row-lock barrier", flush=True)
        failed_identity = self.engine_identity(process)
        paused = False
        command = ["docker", "exec", self.pg, "psql", "-U", "postgres", "-d", "hbot_test_offline", "-At", "-v", "ON_ERROR_STOP=1",
                   "-c", "SET application_name='e2e_recorder_barrier'; BEGIN; SELECT id FROM public.market_states FOR UPDATE; SELECT pg_sleep(30)"]
        blocker = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        try:
            poll(lambda: self.sql("SELECT count(*) FROM pg_stat_activity WHERE application_name='e2e_recorder_barrier' AND wait_event='PgSleep'") == "1",
                 timeout=10, description="recorder barrier holds tracking row lock")
            self.control(fill={"clOrdId": order["clOrdId"], "amount": "0.04", "fee": "0.004"}, duplicate=True)
            victim = poll(lambda: self.sql("SELECT a.pid FROM pg_stat_activity a WHERE EXISTS (SELECT 1 FROM pg_stat_activity b "
                                           "WHERE b.application_name='e2e_recorder_barrier' AND b.pid=ANY(pg_blocking_pids(a.pid))) LIMIT 1"),
                          timeout=5, description="actual recorder transaction waiting before commit")
            assert self.sql("SELECT count(*) FROM public.trade_fills") == "2", "Uncommitted fill must remain invisible."
            docker('pause', process)
            paused = True
            assert self.sql(f"SELECT pg_terminate_backend({int(victim)})") == "t"
            assert self.sql("SELECT count(*) FROM public.trade_fills") == "2", "Interrupted transaction must roll back atomically."
        finally:
            self.sql("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name='e2e_recorder_barrier'")
            blocker.communicate(timeout=10)
            if paused:
                docker('unpause', process)
        self.wait_failed_engine(process, failed_identity)

    def cleanup(self):
        if hasattr(self, "exchange_port"):
            try:
                self.report.joinpath("exchange-ledger.json").write_text(json.dumps(self.ledger(), indent=2))
            except Exception:
                pass
        for name in reversed(self.containers):
            result = docker("logs", name, check=False)
            self.report.joinpath(name + ".log").write_text(result.stdout + result.stderr)
            docker("rm", "-f", "-v", name, check=False)
        docker("network", "rm", self.network, check=False)

    def v2_scenario(self, *, perpetual):
        connector = "okx_perpetual" if perpetual else "okx"
        if perpetual:
            for field, dummy in (("API_KEY", "offline-key"), ("SECRET_KEY", "offline-secret"), ("PASSPHRASE", "offline-pass")):
                self.env["HBOT_OKX_PERPETUAL_" + field] = dummy
        config = "script-perpetual.yml" if perpetual else "controller-spot.yml"
        controller_id = "offline-perpetual-controller" if perpetual else "offline-spot-controller"
        print(f"Offline E2E: existing V2 {connector} controller, executor, fills and position holds", flush=True)
        first, port = self.start("v2-first")
        poll(lambda: self.state()["owner_uuid"], description="V2 service owns database")
        self.cli("start", config, "--timeout", "0", "--json")
        self.wait_running(port)
        orders = self.wait_orders(1)
        order = orders[0]
        # Decimal spread calculation preserves exactly 1% below the 100 anchor.
        assert order["side"] == "buy" and Decimal(order["px"]) == Decimal("99")
        assert Decimal(order["sz"]) == (Decimal("10") if perpetual else Decimal("0.1"))
        assert order["instId"] == ("BTC-USDT-SWAP" if perpetual else "BTC-USDT")
        if perpetual:
            poll(lambda: any(item["path"].endswith("set-leverage") for item in self.ledger()["mutations"]),
                 description="existing perpetual account setup mutation acknowledged")
            assert not self.state()["recovery_state"].get("pending_mutations")
        self.control(fill={"clOrdId": order["clOrdId"], "amount": order["sz"], "fee": "0.01"}, duplicate=True)
        poll(lambda: self.sql("SELECT count(*) FROM public.trade_fills") == "1", description="V2 unique fill persisted")
        fill = json.loads(self.sql("SELECT row_to_json(f) FROM public.trade_fills f"), parse_float=Decimal)
        assert Decimal(str(fill["amount"])) == Decimal("0.1")
        assert Decimal(str(fill["price"])) == Decimal("99")
        assert Decimal(str(fill["trade_fee_in_quote"])) == Decimal("0.01")
        assert fill["market"] == connector and fill["config_file_path"] == config
        assert 1700000000000 < fill["timestamp"] < 2000000000000, "Recorder timestamps must remain epoch milliseconds."
        history = self.cli("history", config)
        assert "-0.01" in history and "error:" not in history
        self.report.joinpath("history-v2.txt").write_text(history)
        self.cli("stop", "--expected-version", "1", "--timeout", "9", "--json")
        held = json.loads(self.sql("SELECT row_to_json(p) FROM public.positions p LIMIT 1"), parse_float=Decimal)
        assert held["controller_id"] == controller_id and held["connector_name"] == connector
        assert Decimal(str(held["amount"])) == Decimal("0.1")
        assert Decimal(str(held["breakeven_price"])) == Decimal("99")
        assert Decimal(str(held["cum_fees_quote"])) == Decimal("0.01")
        # Reviewable test-only checkpoint seed while stopped: verify that the
        # existing controller's startup hook cannot erase the persisted risk peak.
        checkpoint = {"_is_stop_triggered": False, "drawdown_exited_controllers": [controller_id],
                      "max_global_pnl": "12.345678", "max_pnl_by_controller": {controller_id: "5.25"}}
        payload = json.dumps({"strategy_checkpoints": {config: checkpoint}})
        self.sql(f"UPDATE public.bot_state SET recovery_state=recovery_state || '{payload}'::jsonb")
        self.terminate(first)
        second, second_port = self.start("v2-second", auto_migrate=False)
        self.cli("start", config, "--expected-version", "2", "--timeout", "0", "--json")
        self.wait_running(second_port)
        self.cli("stop", "--expected-version", "3", "--timeout", "9", "--json")
        restored = self.state()["recovery_state"]["strategy_checkpoints"][config]
        assert restored == checkpoint
        assert len(self.ledger()["accepted"]) == 1, "Drawdown-stopped controller must not restart."
        assert self.sql("SELECT count(*) FROM public.positions") == "1"
        self.no_runtime_files(second)
        self.terminate(second)
        assert not self.ledger()["unknown"]
        self.metrics.update(accepted_orders=1, persisted_fills=1, position_base="0.1", pnl_peak_restored="12.345678")

    def schema_scenario(self):
        print("Offline E2E: disabled migration rejects empty and incompatible schemas", flush=True)
        self.start("file-backend", storage_backend="file", expect_failure=True)
        assert self.sql("SELECT to_regclass('public.bot_state') IS NULL") == "t"
        self.start("empty", auto_migrate=False, expect_failure=True)
        valid, _ = self.start("valid")
        poll(lambda: self.state()["owner_uuid"], description="validated schema owner")
        self.terminate(valid)
        self.sql("ALTER TABLE public.orders RENAME COLUMN price TO incompatible_price")
        self.start("drift", auto_migrate=False, expect_failure=True)
        self.sql("ALTER TABLE public.orders RENAME COLUMN incompatible_price TO price")
        repaired, _ = self.start("repaired", auto_migrate=False)
        self.terminate(repaired)
        assert not self.ledger()["accepted"]
        self.metrics.update(file_backend_rejected=True, empty_rejected=True, drift_rejected=True,
                            repaired_schema_validated=True)

    def admin(self, port, path, data=None, key=None):
        import base64
        headers = {"Authorization": getattr(self, 'admin_authorization', None) or "Basic " + base64.b64encode(b"operator:offline-admin").decode()}
        if key:
            headers["Idempotency-Key"] = key
        return http(port, "/api/v1/admin" + path, data, headers)

    def mm_command(self, port, action, *, wait=True, **fields):
        state = self.state()
        payload = dict(action=action, expected_version=state["control_version"], **fields)
        if action in ("stop", "switch"):
            payload["session_id"] = state["mm_session"]["id"]
        key = str(uuid.uuid4())

        def submit():
            # A lost reply may follow a committed command. Keep the original
            # session, version and idempotency key even if the switch took effect.
            for attempt, delay in enumerate((0.1, 0.2, None), start=1):
                try:
                    status, receipt = self.admin(port, "/commands", payload, key)
                except subprocess.TimeoutExpired:
                    status, receipt = None, "docker exec timed out"
                if status == 202:
                    return receipt
                retryable = status is None or (
                    status == 503 and isinstance(receipt, dict) and receipt.get('retry') == 'same_request')
                if not retryable or delay is None:
                    break
                self.metrics['command_submission_retries'] = self.metrics.get('command_submission_retries', 0) + 1
                time.sleep(delay)
            reason = f"HTTP {status}: {receipt}" if status is not None else receipt or "no transport reply"
            raise AssertionError(f"MM {action} submit failed after {attempt} attempts: {reason}")

        receipt = submit()
        retried = submit()
        assert retried["id"] == receipt["id"], f"MM {action} replay returned a different receipt"
        if not wait:
            return receipt
        latest = {"id": receipt["id"]}

        def completed():
            code, observed = self.admin(port, "/commands/" + receipt["id"])
            if code is None:
                # The mutation was accepted. A missing transport reply on this
                # read-only poll does not mean the command failed; keep its ID
                # and original completion deadline. Actual load reads and HTTP
                # failures retain their unchanged error/latency gates.
                self.metrics['command_receipt_transport_retries'] = self.metrics.get('command_receipt_transport_retries', 0) + 1
                return False
            assert code == 200, f"MM {action} receipt unavailable HTTP {code}"
            latest.update({field: observed.get(field) for field in ("id", "status", "error", "effective_version")})
            if observed["status"] in ("failed", "superseded"):
                raise AssertionError(f"MM {action} {observed['status']}")
            return observed["status"] == "succeeded"

        try:
            poll(completed, timeout=60, description="MM " + action + " actual command completion")
        except AssertionError as error:
            # Retain only operational codes, never dump request/config payloads.
            try:
                code, observed = self.admin(port, "/status")
                runtime = {field: observed.get(field) for field in ("phase", "error")}
                runtime.update(http_status=code, markets=[{field: item.get(field) for field in ("market", "reason")}
                                                          for item in observed.get("markets", [])],
                               incidents=[item.get("reason_code") for item in (observed.get("service") or {}).get("incidents", [])])
            except Exception as diagnostic_error:
                runtime = {"unavailable": type(diagnostic_error).__name__}
            raise AssertionError(f"{error}; command={json.dumps(latest)}; runtime={json.dumps(runtime)}") from error
        return receipt

    def profile_switch_scenario(self):
        print('Offline E2E: a slow public reference leaves current quotes working until Switch', flush=True)
        import yaml

        path = self.assets / 'life_mm_profiles.yaml'
        original = path.read_bytes()
        config = yaml.safe_load(original)
        config['markets']['spot']['quote_guards'] = dict(
            enabled=True, max_deviation_bps='200', resume_deviation_bps='100', recovery_delay_seconds='5')
        config.update(max_global_drawdown_quote='20', spot_outflow=dict(
            window_seconds=3600, max_net_outflow_quote='500', fee_allowance_rate='.01'))
        path.write_text(yaml.safe_dump(config))
        try:
            self._guarded_profile_switch()
        finally:
            path.write_bytes(original)

    def _guarded_profile_switch(self):
        self.env.update(ADMIN_API_ENABLED='true', ADMIN_BASIC_AUTH_ENABLED='true',
                        ADMIN_API_USERNAME='operator', ADMIN_API_PASSWORD='offline-admin')
        self.control(target_updates_per_second=20, include_own_orders=True)
        _, port = self.start('profile-switch')
        self.mm_command(port, 'start', market_mode='both', selection='fixed', profile_id='sideways', duration_seconds=600)

        def live():
            return [order for order in self.ledger()['orders'] if order['state'] == 'live']

        def drawdown_ready():
            risk = (self.admin(port, '/status')[1] or {}).get('drawdown') or {}
            return risk.get('ready') and risk['controllers']['life_perpetual']['pnl_quote'] is not None

        buy = poll(lambda: next((order for order in live() if order['instId'] == 'LIFE-USDT-SWAP'
                                 and order['side'] == 'buy'), None), description='perpetual quote to seed retained exposure')
        self.control(fill=dict(clOrdId=buy['clOrdId'], amount=str(Decimal(buy['sz']) / 2), fee='.001'))
        poll(lambda: self.sql('SELECT count(*) FROM trade_fills') == '1', description='retained perpetual fill')
        held = position_exposure(self.ledger()['positions'])
        assert held
        self.mm_command(port, 'switch', market_mode='spot', selection='fixed', profile_id='sideways', duration_seconds=600)
        self.wait_running(port)
        poll(drawdown_ready, description='spot profile uses a public mark for the retained perpetual position')
        old_quotes = poll(lambda: quotes if len(quotes := live()) == 4 else None, description='original two-sided quotes')
        assert all(order['instId'] == 'LIFE-USDT' for order in old_quotes)
        old_ids = {order['clOrdId'] for order in old_quotes}
        original = self.state()
        self.control(book_snapshot_delays={'AVAX-USDT': 3, 'LIFE-USDT-SWAP': 6}, reject_public_handshakes=True)
        assert http(self.exchange_port, '/ws/v5/public')[0] == 502
        receipt = self.mm_command(port, 'switch', wait=False, market_mode='spot',
                                  selection='fixed', profile_id='follow_token', duration_seconds=600)

        def warm():
            state = self.state()
            if not state['recovery_state'].get('mm_profile_switch'):
                return False
            assert state['control_version'] == original['control_version']
            assert state['mm_session']['id'] == original['mm_session']['id']
            assert old_ids == {order['clOrdId'] for order in live()}
            return True

        poll(warm, timeout=10, description='original quotes remain live under the current authorization during preparation')

        def switched():
            code, command = self.admin(port, '/commands/' + receipt['id'])
            if code != 200:
                return False
            assert command['status'] not in ('failed', 'superseded'), command.get('error')
            quotes = live()
            return quotes if command['status'] == 'succeeded' and len(quotes) == 4 else False

        next_quotes = poll(switched, timeout=60, description='next profile has live quotes after terminal proof of the old profile')
        assert not (old_ids & {order['clOrdId'] for order in next_quotes})
        ledger = self.ledger()
        assert ledger['rejected_public_handshakes'] == 1, 'Cutover attempted a new public connection instead of reusing its feed'
        self.control(reject_public_handshakes=False)
        assert sum(request.get('injected_book_snapshot_delay_s') == 3 for request in ledger['requests']) == 1
        old = [order for order in ledger['orders'] if order['clOrdId'] in old_ids]
        assert len(old) == len(old_ids) and all(order['state'] == 'canceled' for order in old)
        gap_ms = min(int(order['cTime']) for order in next_quotes) - max(int(order['uTime']) for order in old)
        assert gap_ms >= 0
        side_gaps_ms = {
            side: (min(int(order['cTime']) for order in next_quotes if order['side'] == side)
                   - max(int(order['uTime']) for order in old if order['side'] == side))
            for side in ('buy', 'sell')
        }
        state = self.state()
        assert state['owner_uuid'] == original['owner_uuid'] and not state['recovery_state'].get('halt')
        assert state['recovery_state']['spot_outflow'] == original['recovery_state']['spot_outflow']
        poll(drawdown_ready, description='new profile has a fresh drawdown report')
        assert position_exposure(ledger['positions']) == held
        swap_snapshots = sum(request.get('injected_book_snapshot_delay_s') == 6 for request in ledger['requests'])
        print(f'Offline guarded Spot handoff: gap={gap_ms}ms, side gaps={side_gaps_ms}, cold snapshots={swap_snapshots}', flush=True)
        assert swap_snapshots == 0, 'Profile switch restarted the public valuation book'
        self.mm_command(port, 'stop')
        assert not live() and not self.ledger()['unknown']
        self.metrics['profile_switch'] = dict(old_quotes_working_during_preparation=True, terminal_before_new_posts=True,
                                              retained_perpetual_valuation=True, quote_gap_ms=gap_ms,
                                              side_quote_gap_ms=side_gaps_ms, public_handshake_502_probe_only=True, simulated=True)

    def shutdown_proof_scenario(self):
        # The ordinary continuous scenario does not arm Spot outflow. This
        # fault specifically exercises its independent terminal fee proof.
        import yaml
        path = self.assets / 'life_mm_profiles.yaml'
        original = path.read_bytes()
        config = yaml.safe_load(original)
        config['spot_outflow'] = dict(window_seconds=3600, max_net_outflow_quote='500', fee_allowance_rate='.01')
        # Exercise the same opt-in timing path as the deployed service. Timing
        # cannot change the native proof/ownership/financial assertions below.
        self.env['ENGINE_DIAGNOSTICS_ENABLED'] = 'true'
        try:
            path.write_text(yaml.safe_dump(config))
            self.metrics['shutdown_proof_policy_sha256'] = hashlib.sha256(path.read_bytes()).hexdigest()
            self.until_stopped_scenario(slow_terminal_proof=True)
        finally:
            path.write_bytes(original)
            for bot in self.containers:
                if bot not in (self.pg, self.simulator):
                    logs = docker('logs', bot, check=False)
                    target = self.report / (bot + '.log')
                    target.write_text(logs.stdout + logs.stderr)
                    target.chmod(0o600)
        completed = dict.fromkeys(('order.intent', 'order.intent_batch', 'order.created'), 0)
        for target in self.report.glob('*.log'):
            for line in target.read_text().splitlines():
                try:
                    entry = json.loads(line)
                    if entry.get('event') != 'order_submission_stages':
                        continue
                    message = entry.get('message', '')
                    if message.startswith('Engine diagnostic '):
                        stages = json.loads(message.removeprefix('Engine diagnostic ')).get('operations', {})
                        for stage in completed:
                            counts = stages.get(stage, {})
                            completed[stage] = max(completed[stage], counts.get('completed', 0) - counts.get('errors', 0))
                except (ValueError, AttributeError):
                    continue
        assert completed['order.created'] and (completed['order.intent'] or completed['order.intent_batch']), (
            f'Missing completed native intent/ACK timing evidence: {completed}')
        self.metrics['creation_stage_diagnostics'] = dict(enabled=True, completed=completed)

    def until_stopped_scenario(self, *, slow_terminal_proof=False):
        """Use a fresh ledger so this case does not overflow bounded history checks."""
        print("Offline E2E: continuous random rollover, overlapping revision handoff and Stop", flush=True)
        self.env.update(ADMIN_API_ENABLED="true", ADMIN_BASIC_AUTH_ENABLED="true", ADMIN_API_USERNAME="operator", ADMIN_API_PASSWORD="offline-admin")
        for field, value in (("API_KEY", "offline-key"), ("SECRET_KEY", "offline-secret"), ("PASSPHRASE", "offline-pass")):
            self.env["HBOT_OKX_PERPETUAL_" + field] = value
        resources = dict(cpus=2, memory_mib=1024) if slow_terminal_proof else {}
        first, port = self.start("mm-until-first", **resources)
        # Until-stopped random sessions retain finite step authority and survive
        # an actual clean process replacement without inventing a new session.
        self.mm_command(port, 'start', market_mode='both', selection='random', duration_mode='until_stopped')
        continuous = self.state()['mm_session']
        assert continuous['expires_at'] is None and continuous['step_expires_at'] is not None
        poll(lambda: sum(order['state'] == 'live' for order in self.ledger()['orders']) == 8,
             description='continuous quotes before terminal-fill checkpoint race')
        original_owner = self.state()['owner_generation']
        targeted = [next(order for order in self.ledger()['orders'] if order['state'] == 'live'
                         and order['side'] == 'buy' and order['instId'].endswith('-SWAP') == perpetual)
                    for perpetual in (False, True)]
        for order in targeted:
            self.control(fill=dict(clOrdId=order['clOrdId'], amount='.1', fee='.000001'))
        self.control(fill_on_cancel=[dict(clOrdId=order['clOrdId'], amount='.1', fee='.000001') for order in targeted])
        if slow_terminal_proof:
            self.control(terminal_read_delay_seconds=1.25)
        poll(lambda: self.state()['mm_session']['generation'] > continuous['generation'], timeout=35,
             description='until-stopped random rollover')
        self.wait_running(port)
        if slow_terminal_proof:
            assert self.state()['owner_generation'] == original_owner, 'Delayed proof restarted the engine.'
            delayed = [row for row in self.ledger()['requests'] if row.get('injected_terminal_read_delay_s')]
            assert len(delayed) >= 10 and len({row['terminal_read_client_id'] for row in delayed}) >= 2
            self.metrics['shutdown_proof_latency_fault'] = dict(delay_per_request_s=1.25,
                                                                delayed_reads=len(delayed),
                                                                unchanged_owner_generation=True,
                                                                native_shutdown_budget_s=8)
            self.control(terminal_read_delay_seconds=0)
        poll(lambda: sum(order['state'] == 'live' for order in self.ledger()['orders']) == 8
             and self.sql('SELECT count(*) FROM orders WHERE creation_pending') == '0',
             description='continuous random step is established before clean restart')
        assert not self.state()['recovery_state'].get('halt')
        assert self.sql('SELECT count(*) FROM trade_fills') == '4'
        positions = json.loads(self.sql("SELECT json_agg(json_build_object('connector', connector_name, "
                                        "'amount', amount::text, 'fees', cum_fees_quote::text)) "
                                        "FROM positions WHERE amount <> 0"))
        by_connector = {row['connector']: row for row in positions}
        assert Decimal(by_connector['okx']['amount']) == Decimal('.2')
        assert Decimal(by_connector['okx_perpetual']['amount']) == Decimal('.002')
        assert all(Decimal(row['fees']) == Decimal('.000002') for row in positions)
        self.metrics['terminal_fill_checkpoint'] = dict(spot_base='.2', perpetual_base='.002', fills=4,
                                                        duplicate_trade_events=True, positions=positions)

        def recovery_summary():
            row = self.state()
            state = row['recovery_state']
            checkpoint = state.get('strategy_checkpoints', {}).get('life_mm_profiles.yaml', {})
            return dict(halt=state.get('halt'), halt_kind=state.get('halt_kind'), reason=state.get('reason'),
                        runtime_active=state.get('runtime_active'),
                        shutdown_incomplete=state.get('shutdown_incomplete'),
                        pending_mutations=bool(state.get('pending_mutations')),
                        stopped_checkpoint=checkpoint.get('_is_stop_triggered'))
        before_handoff = self.state()
        successor, successor_port = self.start('mm-until-restart', auto_migrate=False, **resources)
        # A Cloud Run rollout starts the new revision before terminating the old
        # one. Startup may be healthy, but standby must not claim trading authority.
        standby = self.state()
        assert http(successor_port, '/startup')[1]['state'] == 'standby'
        assert http(successor_port, '/ready')[0] == 503
        assert standby['owner_uuid'] == before_handoff['owner_uuid']
        assert standby['owner_generation'] == before_handoff['owner_generation']
        assert standby['control_version'] == before_handoff['control_version']
        assert standby['desired_state'] == 'running'
        assert standby['mm_session']['id'] == continuous['id']

        def ready_for_handoff():
            # The first engine can roll over while the standby container boots.
            # Let that shutdown fence clear under the same owner before arming
            # the visibility fault, so it targets the revision handoff's cancels.
            row = self.state()
            assert row['owner_uuid'] == standby['owner_uuid'] and row['owner_generation'] == standby['owner_generation']
            assert row['control_version'] == standby['control_version'] and row['mm_session']['id'] == continuous['id']
            recovery = row['recovery_state']
            if recovery.get('halt'):
                assert (recovery.get('halt_kind') == 'shutdown_pending'
                        and not recovery.get('reason')), recovery_summary()
                return False
            step = row['mm_session']
            return (step['status'] == 'running' and step['step_expires_at'] > time.time() + 3
                    and sum(order['state'] == 'live' for order in self.ledger()['orders']) == 8
                    and self.sql('SELECT count(*) FROM orders WHERE creation_pending') == '0')

        poll(ready_for_handoff, timeout=35, description='same owner has eight admitted quotes after standby boots')
        restart_evidence = dict(before_shutdown=recovery_summary(), overlap_standby=True,
                                previous_owner_generation=before_handoff['owner_generation'],
                                control_version=before_handoff['control_version'])
        # Native cancellation is durable, but the account-wide pending list can
        # lag the individual status/fill views across revision handoff. The
        # successor must prove zero-fill cancellations and wait for disappearance,
        # rather than manufacture an unresolved-effect HALT or ignore the list.
        self.control(cancel_pending_visibility_reads=2)
        self.terminate(first)
        restart_evidence['after_shutdown'] = recovery_summary()
        (self.report / 'until-stopped-restart.json').write_text(json.dumps(restart_evidence, indent=2))
        assert not restart_evidence['after_shutdown']['halt'], restart_evidence
        first, port = successor, successor_port
        self.wait_running(port)
        visibility = self.ledger()
        assert len(visibility['cancel_pending_visibility']) == 8
        assert not any(visibility['cancel_pending_visibility'].values())
        assert visibility['cancel_pending_visibility_served'] == 16
        self.metrics['startup_cancel_visibility'] = dict(pending_projection_reads=2, native_cancel_then_cold_restore=True,
                                                         terminal_status_and_fill_views_unchanged=True,
                                                         no_prior_halt_cleared=True, distinct_canceled_orders=8,
                                                         stale_pending_rows_served=16)
        after_handoff = self.state()
        resumed = after_handoff['mm_session']
        assert after_handoff['owner_uuid'] != before_handoff['owner_uuid']
        assert after_handoff['owner_generation'] == before_handoff['owner_generation'] + 1
        assert after_handoff['control_version'] == before_handoff['control_version']
        assert after_handoff['acknowledged_version'] == before_handoff['control_version']
        assert self.sql('SELECT count(*) FROM trade_fills') == '4'
        assert resumed['id'] == continuous['id'] and resumed['started_at'] == continuous['started_at']
        assert resumed['expires_at'] is None and resumed['request']['duration_mode'] == 'until_stopped'
        assert resumed['step_index'] >= continuous['step_index']
        self.metrics['overlapping_revision_handoff'] = dict(standby_before_exit=True,
                                                            owner_generation_increment=1,
                                                            same_session_and_control=True,
                                                            fills_before_and_after=4,
                                                            no_operator_start_or_stop_during_handoff=True)
        self.mm_command(port, 'stop')
        assert all(order['state'] in ('filled', 'canceled') for order in self.ledger()['orders'])
        stopped = self.state()
        assert (stopped['owner_uuid'], stopped['owner_generation']) == (
            after_handoff['owner_uuid'], after_handoff['owner_generation']), 'Stop restarted the engine.'
        assert not stopped['recovery_state'].get('halt'), recovery_summary()
        self.metrics['until_stopped_random_restart_and_stop'] = True
        assert not self.ledger()["unknown"]
        self.no_runtime_files(first)

    def initial_position_restart_scenario(self):
        """A managed MM seed cannot replace post-fill holds during restart."""
        import yaml

        path = self.assets / 'life_mm_profiles.yaml'
        original = path.read_text()
        profiles = yaml.safe_load(original)
        profiles['markets']['perpetual']['initial_positions'] = [
            dict(connector_name='okx_perpetual', trading_pair='LIFE-USDT', amount='1', side=side)
            for side in (1, 2)]
        path.write_text(yaml.safe_dump(profiles))
        self.control(initial_positions=[dict(instId='LIFE-USDT-SWAP', posSide=side, mgnMode='cross', pos='100',
                                             avgPx='0.1', notionalUsd='10', lever='1', upl='0')
                                        for side in ('long', 'short')])
        self.env.update(ADMIN_API_ENABLED='true', ADMIN_BASIC_AUTH_ENABLED="true", ADMIN_API_USERNAME='operator', ADMIN_API_PASSWORD='offline-admin')
        for field, value in (("API_KEY", "offline-key"), ("SECRET_KEY", "offline-secret"), ("PASSPHRASE", "offline-pass")):
            self.env["HBOT_OKX_PERPETUAL_" + field] = value
        first, port = self.start('initial-seed')
        self.mm_command(port, 'start', market_mode='both', selection='fixed', profile_id='sideways', duration_seconds=600)
        session = self.state()['mm_session']

        def session_cash():
            status, report = self.admin(port, '/balances/changes?period=session')
            if status == 200 and report['session_id'] == session['id']:
                return {row['currency']: row for row in report['rows']}
            return {}

        def opening_cash():
            rows = session_cash()
            return rows if all(rows.get(asset, {}).get('delta_cash') == '0' for asset in ('LIFE', 'USDT')) else None

        opening = poll(opening_cash, description='verified session opening cash for Spot and Perpetual')

        def live_buys():
            orders = [x for x in self.ledger()['orders'] if x['side'] == 'buy' and x['state'] == 'live']
            return orders if {x['instId'] for x in orders} == {'LIFE-USDT', 'LIFE-USDT-SWAP'} else None

        buys = poll(live_buys, description='seeded MM quotes admitted')
        for instrument in ('LIFE-USDT', 'LIFE-USDT-SWAP'):
            order = next(x for x in buys if x['instId'] == instrument)
            self.control(fill=dict(clOrdId=order['clOrdId'], amount=order['sz'], fee='0.001'), duplicate=True)
        poll(lambda: self.sql('SELECT count(*) FROM trade_fills') == '2', description='deduplicated spot/perpetual fills')
        exposure = position_exposure(self.ledger()['positions'])
        expected_cash = {row['ccy']: Decimal(row['cashBal']) for row in self.ledger()['balances']}
        assert all(expected_cash[asset] != Decimal(opening[asset]['opening_cash']) for asset in ('LIFE', 'USDT'))

        def settled_cash():
            rows = session_cash()
            return rows if all(rows.get(asset, {}).get('delta_cash') is not None
                               and Decimal(rows[asset]['closing_cash']) == expected_cash[asset]
                               for asset in ('LIFE', 'USDT')) else None

        poll(settled_cash, description='session cash reflects the simulated fills')
        poll(lambda: life_quotes_recorded(self, 8)
             and self.sql("SELECT count(*) FROM orders WHERE id IN (SELECT order_id FROM trade_fills) "
                          "AND last_status IN ('BuyOrderCompleted','SellOrderCompleted')") == '2'
             and not (self.state().get('recovery_state') or {}).get('pending_mutations'),
             timeout=30, description='settled fill handoffs and replacement ACKs before restart')
        self.terminate(first)
        snapshot_sql = "SELECT controller_id,side,amount,breakeven_price,cum_fees_quote FROM positions ORDER BY controller_id,side"
        stored = self.sql(snapshot_sql)
        assert '0.001' in stored
        second, port = self.start('filled-seed-restart', auto_migrate=False)
        self.wait_running(port)
        restored = self.state()['mm_session']
        assert all(restored[key] == session[key] for key in ('id', 'anchors', 'started_at', 'expires_at', 'generation'))
        after_restart = poll(settled_cash, description='session cash resumes after process restart')
        for asset in ('LIFE', 'USDT'):
            assert after_restart[asset]['opening_observed_at'] == opening[asset]['opening_observed_at']
            assert after_restart[asset]['opening_cash'] == opening[asset]['opening_cash']
            assert Decimal(after_restart[asset]['delta_cash']) == expected_cash[asset] - Decimal(opening[asset]['opening_cash'])
        assert not self.state()['recovery_state'].get('halt')
        assert self.sql(snapshot_sql) == stored
        self.mm_command(port, 'stop')
        assert self.sql(snapshot_sql) == stored and self.sql('SELECT count(*) FROM trade_fills') == '2'
        assert position_exposure(self.ledger()['positions']) == exposure
        assert all(x['state'] in ('filled', 'canceled') for x in self.ledger()['orders'])
        self.terminate(second)
        path.write_text(original)
        self.metrics['managed_initial_position_restart'] = dict(durable_seed_once=True, filled_restart=True,
                                                                exact_quantity_cost_fees=True, unique_fills=2,
                                                                session_pinned=True, session_cash_verified=True,
                                                                clean_stop=True)

    def mm_reconciliation(self, port):
        for attempt in (1, 2):
            key = str(uuid.uuid4())
            status, receipt = self.admin(port, "/reconciliation/check", {"market": "all"}, key)
            if attempt == 2 and status == 409 and receipt.get("code") == "check_cooldown":
                delay = receipt.get("retry_after_seconds")
                assert type(delay) is int and 1 <= delay <= 30, receipt
                time.sleep(delay)
                status, receipt = self.admin(port, "/reconciliation/check", {"market": "all"}, key)
            assert status == 202, receipt

            def completed():
                code, value = self.admin(port, "/reconciliation")
                assert code == 200 and value["check"]["id"] == receipt["id"], value
                return value["check"] if value["check"]["status"] in ("succeeded", "failed") else None

            check = poll(completed, timeout=30, description="MM observational check completion")
            assert check["status"] == "succeeded", check
            report = check["report"]
            markets = report["markets"]
            # A fill handoff can still cross the read window. Take one new
            # snapshot only when neither market reported a discrepancy.
            if not (attempt == 1 and report["state"] == "incomplete" and markets
                    and all(row["state"] == "incomplete" and row["reasons"] == ["local_state_changed_during_check"]
                            and not row["differences"] for row in markets)):
                break
        if any("unresolved_local_order_identity" in row["reasons"] for row in markets):
            # An older local-only intent also counts in the one-hour scope.
            # A later order view can explain the failure, never clear it.
            code, page = self.admin(port, "/orders?limit=500")
            fields = ("id", "market", "status", "creation_pending", "side", "exchange_order_id", "failure_reason")
            unresolved = [{key: row.get(key) for key in fields} for row in page["items"]
                          if not row["side"] or not row["exchange_order_id"]] if code == 200 else None
            raise AssertionError(f"MM unresolved_local_order_identity, follow-up orders={unresolved}, check={check}")
        assert report["state"] == "matched", check
        code, stored = self.admin(port, "/reconciliation/" + check["id"])
        assert code == 200 and stored["id"] == check["id"] and stored["report"] == report
        self.metrics["reconciliation_attempts"] = attempt

    def fill_mm_buys(self):
        markets = ("LIFE-USDT", "LIFE-USDT-SWAP")
        pending = list(markets)

        def fill_live_buys():
            buys = {}
            for order in self.ledger()["orders"]:
                if order["side"] == "buy" and order["state"] == "live":
                    buys.setdefault(order["instId"], order)
            if not set(pending).issubset(buys) or buys.keys() - markets:
                return False
            for instrument in pending.copy():
                order = buys[instrument]
                fill = {"clOrdId": order["clOrdId"], "amount": order["sz"], "fee": "0.01"}
                status, body = http(self.exchange_port, "/control", {"fill": fill, "duplicate": True})
                if status == 409 and isinstance(body, dict) and body.get("error") == "order_not_fillable":
                    # The venue rejected this fill before applying it. Select a fresh quote on the next ledger read.
                    return False
                assert status == 200, (
                    f"Simulator fill for {instrument} {order['clOrdId']} returned {status} with {body!r}")
                pending.remove(instrument)
            return True

        poll(fill_live_buys, description="fill one live BUY on each market after readiness recovery")

    def mm_scenario(self, *, matrix=True):
        print("Offline E2E: LIFE admin three scenarios x spot/perpetual/both", flush=True)
        self.env.update(ADMIN_API_ENABLED="true", ADMIN_BASIC_AUTH_ENABLED="true", ADMIN_API_USERNAME="operator", ADMIN_API_PASSWORD="offline-admin", FUNDING_SYNC_INTERVAL_SECONDS="5")
        for prefix in ("HBOT_OKX_PERPETUAL_",):
            for field, value in (("API_KEY", "offline-key"), ("SECRET_KEY", "offline-secret"), ("PASSPHRASE", "offline-pass")):
                self.env[prefix + field] = value
        first, port = self.start("mm-first")
        poll(lambda: bool(self.state().get("status")), description="MM owner status")
        assert http(port, "/api/v1/admin/status")[0] == 401
        assert self.admin(port, "/docs")[0] == 200
        profiles = self.admin(port, "/profiles")[1]
        assert profiles["configuration_policy"]["profile_settings"] == "yaml_only"
        assert profiles["process_identity"]["trading_environment"] == self.env["OKX_TRADING_ENV"]
        invalid = dict(action="start", expected_version=self.state()["control_version"], market_mode="spot",
                       profile_id="sideways", references=None)
        code, rejected = self.admin(port, "/commands", invalid, str(uuid.uuid4()))
        assert code == 422 and rejected["code"] == "yaml_configuration_read_only"
        assert rejected["request_id"] and rejected["retry"] == "fix_request"
        cases = []
        for mode in (("spot", "perpetual", "both") if matrix else ()):
            for profile in ("follow_market", "sideways", "follow_token"):
                print(f"Offline LIFE: {mode}/{profile}", flush=True)
                before = len(self.ledger()["accepted"])
                fields = dict(market_mode=mode, selection="fixed", profile_id=profile, duration_seconds=600)
                receipt = self.mm_command(port, "start", expected_catalogue_hash=profiles["catalogue_hash"], **fields)
                commands = self.admin(port, "/commands?action=start&limit=1")[1]
                assert commands["items"][0]["id"] == receipt["id"]
                sessions = self.admin(port, "/sessions?limit=1")[1]
                assert sessions["items"][0]["id"] == receipt["session_id"]
                config = self.admin(port, "/sessions/" + receipt["session_id"] + "/configuration")[1]
                assert config["catalogue_hash"] == profiles["catalogue_hash"] and not config["legacy_overrides"]
                count = 8 if mode == "both" else 4
                poll(lambda: len(self.ledger()["accepted"]) >= before + count, description="MM post-only levels")
                orders = self.ledger()["accepted"][before:]
                assert {order["instId"] for order in orders} == ({"LIFE-USDT", "LIFE-USDT-SWAP"} if mode == "both" else
                                                                 {"LIFE-USDT" if mode == "spot" else "LIFE-USDT-SWAP"})
                assert all(order["ordType"] == "post_only" and order["side"] in ("buy", "sell") for order in orders)
                for instrument in {order["instId"] for order in orders}:
                    for side, prices in (("buy", {Decimal("0.099"), Decimal("0.098")}),
                                         ("sell", {Decimal("0.101"), Decimal("0.102")})):
                        assert {Decimal(order["px"]) for order in orders if order["instId"] == instrument and order["side"] == side} == prices
                runtime = self.admin(port, "/status")[1]
                assert len(runtime["markets"]) == (2 if mode == "both" else 1)
                assert all(Decimal(item["reference_price"]) == Decimal("0.1") for item in runtime["markets"])
                cases.append(dict(mode=mode, profile=profile, count=count))
                poll(lambda: life_quotes_recorded(self, count), description=f"durable {mode}/{profile} quotes before Stop")
                self.mm_command(port, "stop")
                assert all(order["state"] in ("filled", "canceled") for order in self.ledger()["orders"])
        # Generic CLI control and the admin MM API must share one stop handshake.
        # A legacy YAML selection then replaces, rather than strands, MM state.
        self.mm_command(port, "start", market_mode="both", selection="fixed", profile_id="sideways", duration_seconds=600)
        poll(lambda: life_quotes_recorded(self, 8),
             description="working MM quotes before generic CLI stop")
        self.cli("stop", "--expected-version", str(self.state()["control_version"]), "--timeout", "9", "--json")
        assert self.state()["mm_session"]["status"] == "stopped"
        assert all(order["state"] in ("filled", "canceled") for order in self.ledger()["orders"])
        self.cli("start", "pmm.yml", "--expected-version", str(self.state()["control_version"]), "--timeout", "0", "--json")
        self.wait_running(port)
        assert self.state()["mm_session"] is None
        poll(lambda: life_quotes_recorded(self, 2),
             description="working legacy quotes after replacing MM selection")
        self.cli("stop", "--expected-version", str(self.state()["control_version"]), "--timeout", "9", "--json")
        # Shared basket reference response, fixed anchors and clean process restart.
        self.mm_command(port, "start", market_mode="both", selection="fixed", profile_id="follow_market", duration_seconds=600)
        session = self.state()["mm_session"]
        # /ready and the reference price can advance before order submission
        # finishes. Interrupting it can leave a local-only intent in the
        # hour of history covered by the later observational check.
        poll(lambda: life_quotes_recorded(self, 8), description="durable LIFE quotes before the reference move")
        self.control(prices={"BTC-USDT": "110"})
        poll(lambda: all(Decimal(item["reference_price"]) == Decimal("0.106") for item in self.admin(port, "/status")[1]["markets"]),
             description="shared weighted basket follows +10 percent BTC with 0.6 weight")
        poll(lambda: life_quotes_recorded(self, 8), description="durable LIFE quotes before handover")
        self.terminate(first)
        second, port = self.start("mm-restart", auto_migrate=False)
        self.wait_running(port)
        restored = self.state()["mm_session"]
        assert restored["id"] == session["id"] and restored["anchors"] == session["anchors"]
        assert restored["started_at"] == session["started_at"] and restored["expires_at"] == session["expires_at"]
        restored_config = self.admin(port, "/sessions/" + session["id"] + "/configuration")[1]
        assert restored_config["catalogue_hash"] == profiles["catalogue_hash"]
        # One stale reference blocks both markets without extending the session.
        poll(lambda: self.state()["status"]["phase"] == "running" and life_quotes_recorded(self, 8),
             description="durable LIFE quotes before reference outage")
        self.control(stale_pairs=["BTC-USDT"], rest_stale_instruments=["BTC-USDT"])
        poll(lambda: self.state()["status"]["phase"] == "waiting_for_mm_readiness" and life_quotes_recorded(self, 0),
             timeout=25, description="joint stale-reference readiness closes quotes")
        self.control(stale_pairs=[], rest_stale_instruments=[])
        self.wait_running(port)
        assert self.state()["mm_session"]["expires_at"] == session["expires_at"]
        # Observe real recorder fees and shared wallet via FE, then both position holds.
        poll(lambda: life_quotes_recorded(self, 8), description="durable LIFE quotes after reference recovery")
        self.fill_mm_buys()
        poll(lambda: self.sql("SELECT count(*) FROM trade_fills") == "2", description="MM separate market deduplicated fills")
        for market in ("spot", "perpetual"):
            fills = self.admin(port, "/fills?market=" + market)[1]["items"]
            assert len(fills) == 1 and fills[0]["market"] == market and Decimal(fills[0]["fee_in_quote"]) == Decimal("0.01")
        daily = self.admin(port, "/statistics/daily")[1]
        assert all(row["days"][0]["fill_count"] == 1 and Decimal(row["days"][0]["fee_in_usdt"]) == Decimal("0.01") for row in daily["markets"])
        balances = self.admin(port, "/balances")[1]
        assert len(balances["accounts"]) == 1 and balances["accounts"][0]["account_id"] == "offline-account-1"
        actual_cash = {row["ccy"]: Decimal(row["cashBal"]) for row in self.ledger()["balances"]}
        poll(lambda: all(Decimal(row["cash_balance"]) == actual_cash[row["currency"]]
                         for row in self.admin(port, "/balances")[1]["accounts"][0]["balances"]), description="observed shared cash matches independent exchange")
        # Filling the recorder rows is earlier than account-confirmed handoff
        # and replacement ACKs. A check spanning those changes correctly returns
        # incomplete; establish a stable fixture before asserting matched.
        poll(lambda: life_quotes_recorded(self, 8)
             and self.sql("SELECT count(*) FROM orders WHERE id IN (SELECT order_id FROM trade_fills) "
                          "AND last_status IN ('BuyOrderCompleted','SellOrderCompleted')") == '2'
             and self.sql("SELECT count(DISTINCT connector_name) FROM positions WHERE trading_pair = 'LIFE-USDT' "
                          "AND amount > 0 AND connector_name IN ('okx', 'okx_perpetual')") == '2'
             and not (self.state().get('recovery_state') or {}).get('pending_mutations'),
             timeout=30, description='full-fill handoffs and replacement ACKs settle before observational check')
        self.mm_reconciliation(port)
        # OKX may cancel a post-only order in the private stream before its
        # positive REST create response. A terminal exchange identity resolves
        # that durable intent without reopening the order or halting the bot.
        # Arm against a stopped runtime so an earlier session cannot consume
        # the selected fault batch while its replacement orders are draining.
        self.mm_command(port, "stop")
        before_cancel_race = len(self.ledger()["accepted"])
        self.control(cancel_before_ack=True, hold_ack=True, cancel_before_ack_limit=8)
        canceled_batch = None
        try:
            self.mm_command(port, "start", market_mode="both", selection="fixed", profile_id="sideways", duration_seconds=600)

            def canceled_admissions():
                batch = self.ledger()["accepted"][before_cancel_race:before_cancel_race + 8]
                return batch if len(batch) == 8 else None
            canceled_batch = poll(canceled_admissions, description="both markets observe canceled orders before REST create ACK")
            assert {row['instId'] for row in canceled_batch} == {'LIFE-USDT', 'LIFE-USDT-SWAP'}, \
                'The controlled cancel-before-ACK batch must cover both markets'
            poll(lambda: terminal_cancel_batch_recorded(self, canceled_batch),
                 description="selected private cancellations durably resolve their create intents")
            canceled_ids = {row["clOrdId"] for row in canceled_batch}
            self.metrics['terminal_create_ack_hold_ms'] = time.time() * 1000 - min(int(row['cTime']) for row in canceled_batch)
        finally:
            # Prove durable cancellation before ACK, then stop the injected fault.
            # Rendering/polling a large FE page while holding ACK can otherwise
            # add a second, unintended five-second transport-timeout/HALT fault.
            self.control(cancel_before_ack=False, hold_ack=False)
            if canceled_batch:
                self.metrics['terminal_ack_release_observed_ms'] = time.time() * 1000 - min(int(row['cTime']) for row in canceled_batch)
        assert self.metrics['terminal_ack_release_observed_ms'] < 5000, \
            'Terminal-before-ACK fixture exceeded the unchanged transport deadline; this is an additional lost-ACK fault'
        self.metrics['terminal_cancel_ack_batch'] = [
            {key: row[key] for key in ('clOrdId', 'ordId', 'instId')} for row in canceled_batch]
        assert not self.state()["recovery_state"].get("halt") and http(port, "/live")[0] == 200
        canceled_views = [row for row in self.admin(port, "/orders?limit=500")[1]["items"] if row["id"] in canceled_ids]
        assert len(canceled_views) >= 8 and all(row["side"] in ("BUY", "SELL") and row["exchange_order_id"]
                                                for row in canceled_views)
        assert all(row["progress_basis"] == "recorded_fills_only" and Decimal(row["recorded_filled_amount"]) == 0
                   for row in canceled_views)
        self.metrics["admin_operations_contract"] = True
        poll(lambda: sum(order["state"] == "live" for order in self.ledger()["orders"]) == 8,
             description="normal maker quotes recover after terminal-before-create race")
        self.metrics["terminal_cancel_ack_before_create"] = True
        self.mm_command(port, "switch", market_mode="both", selection="random", duration_seconds=60)
        first_draw = self.state()["mm_session"]
        first_order_count = len(self.ledger()["accepted"])
        poll(lambda: self.state()["mm_session"]["generation"] > first_draw["generation"], timeout=30, description="persisted random step")
        poll(lambda: self.state()["mm_session"]["status"] == "expired", timeout=70, description="finite random session expiry")
        poll(lambda: all(order["state"] in ("filled", "canceled") for order in self.ledger()["orders"]), description="expiry cancellation")
        deadline_ms = Decimal(str(first_draw["expires_at"])) * 1000
        random_orders = self.ledger()["accepted"][first_order_count:]
        assert all(Decimal(order["cTime"]) < deadline_ms for order in random_orders)
        assert self.admin(port, "/positions")[1]["markets"][1]["items"]
        expired_orders = len(self.ledger()["accepted"])
        bill_time = int(time.time() * 1000) - 1000
        self.control(funding_bills=[dict(billId="8801", type="8", subType="174", instId="LIFE-USDT-SWAP",
                                         ts=str(bill_time), pnl="0.0030000000000000001", ccy="USDT")])
        poll(lambda: self.sql("SELECT count(*) FROM funding_bills") == "1", timeout=40,
             description="expired session keeps funding observation alive")
        assert len(self.ledger()["accepted"]) == expired_orders and self.state()["desired_state"] == "stopped"
        self.mm_command(port, "start", market_mode="both", selection="fixed", profile_id="sideways", duration_seconds=600)
        # Interrupt an established runtime here, not the first create dispatch.
        # The separate lost-ACK cases retain their uncertain-intent/exit scope.
        poll(lambda: sum(order["state"] == "live" for order in self.ledger()["orders"]) == 8
             and self.sql("SELECT count(*) FROM orders WHERE creation_pending") == "0",
             description="all initial maker acknowledgments committed before DB outage")
        accepted = len(self.ledger()["accepted"])
        failed_identity = self.engine_identity(second)
        docker("stop", "--time", "5", self.pg)
        self.wait_failed_engine(second, failed_identity)
        after_outage = len(self.ledger()["accepted"])
        docker("start", self.pg)
        poll(lambda: docker("exec", self.pg, "pg_isready", "-U", "postgres", check=False).returncode == 0,
             timeout=30, description="MM PostgreSQL restored")
        third, third_port = self.start("mm-db-restart", auto_migrate=False)
        poll(lambda: self.state()['status'].get('running') and not self.state()['recovery_state'].get('halt')
             and self.state()['recovery_state'].get('automatic_recovery', {}).get('phase') == 'idle',
             description='verified MM checkpoint resumes after DB restoration without manual edits')
        poll(lambda: sum(order['state'] == 'live' for order in self.ledger()['orders']) == 8,
             description='both markets regain all quote levels after automatic DB recovery')
        assert all(order['state'] in ('filled', 'canceled') for order in self.ledger()['orders'][:after_outage])
        assert len({order['clOrdId'] for order in self.ledger()['accepted']}) == len(self.ledger()['accepted'])
        assert self.sql('SELECT count(*) FROM trade_fills') == '2'
        assert after_outage >= accepted
        assert not self.state()["recovery_state"].get("halt")
        assert not self.ledger()["unknown"]
        self.no_runtime_files(third)
        expected_header = "1" if self.env["OKX_TRADING_ENV"] == "demo" else None
        assert all(row["simulated"] == expected_header for row in self.ledger()["requests"]
                   if row["path"].startswith(("/api/v5/trade/", "/api/v5/account/")))
        self.metrics.update(matrix=cases, cli_mm_stop=True, legacy_replaces_mm=True, exact_quote_levels=matrix,
                            restart_anchors=True, weighted_reference=True, stale_both=True,
                            fills=2, random_steps=True, expiry=True, expiry_funding=True, reconciliation="matched", db_fault_auto_recovery=True)

    def quote_guard_scenario(self):
        print("Offline E2E: strict quote guards, own-only depth, range and delayed joint recovery", flush=True)
        import yaml
        path = self.assets / "life_mm_profiles.yaml"
        original_profiles = path.read_bytes()
        config = yaml.safe_load(path.read_text())
        for market in config["markets"].values():
            market["quote_guards"] = dict(enabled=True, max_deviation_bps="200", resume_deviation_bps="100",
                                          recovery_delay_seconds="3", max_book_levels=10, max_own_orders=200)
        config["profiles"]["sideways"]["sideways_range"] = dict(
            lower_price=".09", upper_price=".11", resume_lower_price=".095", resume_upper_price=".105")
        path.write_text(yaml.safe_dump(config))
        self.report.joinpath("effective-guard-profiles.yaml").write_bytes(path.read_bytes())
        self.env.update(ADMIN_API_ENABLED="true", ADMIN_BASIC_AUTH_ENABLED="true", ADMIN_API_USERNAME="operator", ADMIN_API_PASSWORD="offline-admin")
        for field, value in (("API_KEY", "offline-key"), ("SECRET_KEY", "offline-secret"), ("PASSPHRASE", "offline-pass")):
            self.env["HBOT_OKX_PERPETUAL_" + field] = value
        self.control(target_updates_per_second=20, include_own_orders=True)
        first, port = self.start("guard")
        self.mm_command(port, "start", market_mode="both", selection="fixed", profile_id="sideways", duration_seconds=600)
        poll(lambda: len(self.ledger()["accepted"]) >= 8, description="guard admits both markets with real independent depth")
        session = self.state()["mm_session"]
        started = json.loads(docker("inspect", first).stdout)[0]["State"]["StartedAt"]

        def waiting(reason):
            state = self.observed_state()["status"]
            return state["phase"] == "waiting_for_mm_readiness" and any(
                (row.get("reason") or "").split(":", 1)[0] == reason for row in state.get("mm_markets", []))

        def cancelled():
            return all(order["state"] in ("filled", "canceled") for order in self.ledger()["orders"])

        # A book containing only our acknowledged orders is not a qualified market.
        self.control(book_overrides={"LIFE-USDT-SWAP": {"bids": [], "asks": []}})
        poll(lambda: waiting("market_price_unavailable"), description="own-only perpetual book closes joint admission")
        poll(cancelled, description="both markets cancel while the required market is unavailable")
        assert http(port, "/live")[0] == 200 and http(port, "/ready")[0] == 503
        code, value = self.admin(port, "/status")
        assert code == 200 and any(row["quote_guard"] and row["quote_guard"]["data_quality"] == "unavailable" for row in value["markets"])
        self.control(book_overrides={})
        poll(lambda: waiting("guard_recovering"), description="fresh book waits for recovery observations")
        self.wait_running(port)
        poll(lambda: any(order["state"] == "live" for order in self.ledger()["orders"]), description="quotes after delayed recovery")
        assert self.state()["mm_session"]["anchors"] == session["anchors"]
        assert self.state()["mm_session"]["expires_at"] == session["expires_at"]
        # Deviation is checked against the observed market, not the saved anchor.
        self.control(prices={"LIFE-USDT": ".108"})
        poll(lambda: waiting("reference_deviation"), description="market deviation suspends quotes")
        poll(cancelled, description="deviation cancels both quote sets")
        self.control(prices={"LIFE-USDT": ".12"})
        poll(lambda: waiting("sideways_breakout"), description="manual outer range breakout visible")
        self.control(prices={"LIFE-USDT": ".1"})
        self.wait_running(port)
        # Partial fill cannot turn the old full own book quantity into external depth.
        buy = poll(lambda: next((order for order in self.ledger()["orders"] if order["state"] == "live"
                                 and order["side"] == "buy" and order["instId"] == "LIFE-USDT"), None),
                   description="spot quote available for real partial fill")
        base_before_fill = next(Decimal(row["cashBal"]) for row in self.ledger()["balances"] if row["ccy"] == "LIFE")
        self.control(fill={"clOrdId": buy["clOrdId"], "amount": str(Decimal(buy["sz"]) / 2), "fee": ".001"}, duplicate=True)
        poll(lambda: self.sql("SELECT count(*) FROM trade_fills") == "1", description="partial fill is recorded once")
        self.control(book_overrides={"LIFE-USDT": {"bids": [], "asks": []}})
        poll(lambda: waiting("market_price_unavailable"), description="partial own-only spot depth is rejected")
        poll(cancelled, description="partial-fill remainder cancelled without liquidation")
        self.control(book_overrides={})
        self.wait_running(port)
        assert self.state()["mm_session"]["anchors"] == session["anchors"]
        assert self.state()["mm_session"]["expires_at"] == session["expires_at"]
        assert json.loads(docker("inspect", first).stdout)[0]["State"]["StartedAt"] == started
        assert not self.state()["recovery_state"].get("halt")
        self.terminate(first)
        previous_ids = {row["clOrdId"] for row in self.ledger()["orders"]}
        last_event = int(self.sql("SELECT coalesce(max(id), 0) FROM mm_events"))
        _, port = self.start("guard-restart", auto_migrate=False)
        self.wait_running(port)
        # The startup probe can finish after a transient readiness state.
        # Check its durable transition against actual simulated acceptances.
        resumed = poll(lambda: [row for row in self.ledger()["orders"] if row["clOrdId"] not in previous_ids],
                       description="orders resume after cold guard recovery")
        transitions = self.sql(f"SELECT payload FROM mm_events WHERE id > {last_event} AND event_type='guard_changed' ORDER BY id")
        verify_cold_guard_delay([json.loads(row) for row in transitions.splitlines()], resumed,
                                config["markets"]["spot"]["quote_guards"]["recovery_delay_seconds"])
        assert self.state()["mm_session"]["anchors"] == session["anchors"]
        assert self.state()["mm_session"]["expires_at"] == session["expires_at"]
        self.mm_command(port, "stop")
        assert self.ledger()["positions"] == []  # Only a spot inventory fill occurred.
        assert next(Decimal(row["cashBal"]) for row in self.ledger()["balances"] if row["ccy"] == "LIFE") == base_before_fill + Decimal(buy["sz"]) / 2
        assert self.sql("SELECT count(*) FROM trade_fills") == "1"
        assert not self.ledger()["unknown"]
        self.metrics["quote_guards"] = dict(own_only_rejected=True, joint_cancel=True, range_breakout=True,
                                            deviation=True, delayed_resume=True, partial_fill=True,
                                            preserved_anchor_deadline=True, unexpected_process_restarts=0, intentional_restarts=1,
                                            effective_config_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        path.write_bytes(original_profiles)

    def drawdown_scenario(self):
        print("Offline E2E: durable drawdown, retained-market marks and position-preserving HALT", flush=True)
        import yaml
        path = self.assets / "life_mm_profiles.yaml"
        original_profiles = path.read_bytes()
        config = yaml.safe_load(path.read_text())
        config.update(max_global_drawdown_quote="1", max_controller_drawdown_quote="1")
        path.write_text(yaml.safe_dump(config))
        self.report.joinpath("effective-drawdown-profiles.yaml").write_bytes(path.read_bytes())
        self.env.update(ADMIN_API_ENABLED="true", ADMIN_BASIC_AUTH_ENABLED="true", ADMIN_API_USERNAME="operator", ADMIN_API_PASSWORD="offline-admin")
        for field, value in (("API_KEY", "offline-key"), ("SECRET_KEY", "offline-secret"), ("PASSPHRASE", "offline-pass")):
            self.env["HBOT_OKX_PERPETUAL_" + field] = value
        first, port = self.start("drawdown")
        self.mm_command(port, "start", market_mode="both", selection="fixed", profile_id="sideways", duration_seconds=600)
        buy = poll(lambda: next((row for row in self.ledger()["orders"] if row["state"] == "live"
                                 and row["instId"] == "LIFE-USDT-SWAP" and row["side"] == "buy"), None),
                   description="perpetual quote for partial drawdown fill")
        self.control(fill={"clOrdId": buy["clOrdId"], "amount": str(Decimal(buy["sz"]) / 2), "fee": ".001"}, duplicate=True)
        poll(lambda: self.sql("SELECT count(*) FROM trade_fills") == "1", description="drawdown partial fill recorded once")
        held = position_exposure(self.ledger()["positions"])
        assert held
        self.mm_command(port, "switch", market_mode="spot", selection="fixed", profile_id="sideways", duration_seconds=600)
        self.wait_running(port)
        boundary = len(self.ledger()["accepted"])
        mutation_boundary = len(self.ledger()["mutations"])

        def risk():
            return self.admin(port, "/status")[1].get("drawdown") or {}

        poll(lambda: risk().get("ready") and Decimal(risk()["controllers"]["life_perpetual"]["pnl_quote"]) > 0,
             description="disabled perpetual exposure still has a fresh marked report")
        peak = Decimal(risk()["global_peak_quote"])
        assert peak > 0 and len(risk()["scope"]) == 2
        session = self.state()["mm_session"]
        self.control(stale_instruments=["LIFE-USDT-SWAP"], rest_stale_instruments=["LIFE-USDT-SWAP"])
        poll(lambda: risk().get("stale") and not risk().get("ready"), timeout=25,
             description="stale disabled-market valuation blocks new spot risk")
        poll(lambda: all(row["state"] in ("filled", "canceled") for row in self.ledger()["orders"]),
             description="missing drawdown coverage cancels new quotes without closing held exposure")
        assert risk()["global_pnl_quote"] is None and position_exposure(self.ledger()["positions"]) == held
        assert http(port, "/live")[0] == 200 and not self.state()["recovery_state"].get("halt")
        self.control(stale_instruments=[], rest_stale_instruments=[])
        self.wait_running(port)
        poll(lambda: risk().get("ready"), description="drawdown coverage recovers in the same process")
        assert Decimal(risk()["global_peak_quote"]) >= peak
        assert self.state()["mm_session"]["anchors"] == session["anchors"]
        assert self.state()["mm_session"]["expires_at"] == session["expires_at"]
        self.terminate(first)
        recovery = self.state()["recovery_state"]
        assert not recovery.get("halt"), f"Clean drawdown shutdown retained HALT: {recovery.get('reason')}"
        second, port = self.start("drawdown-clean-restart", auto_migrate=False)
        self.wait_running(port)
        poll(lambda: risk().get("ready"), description="clean restart restores peak and read-only retained feed")
        assert Decimal(risk()["global_peak_quote"]) >= peak
        self.control(prices={"LIFE-USDT": ".08"})
        poll(lambda: self.state()["status"].get("phase") == "halted", description="covered drawdown breach HALTs service trading")
        poll(lambda: all(row["state"] in ("filled", "canceled") for row in self.ledger()["orders"]),
             description="risk HALT cancels remainders and preserves partial fill")
        assert position_exposure(self.ledger()["positions"]) == held
        assert all(row["instId"] == "LIFE-USDT" and row["ordType"] == "post_only" for row in self.ledger()["accepted"][boundary:])
        assert risk()["reason_code"] == "drawdown_global_limit" and risk()["operator_action_required"]
        accepted = len(self.ledger()["accepted"])
        self.terminate(second)
        _, port = self.start("drawdown-halt-restart", auto_migrate=False)
        poll(lambda: self.state()["status"].get("phase") == "halted", description="cold restart preserves drawdown HALT")
        stopped = risk()
        assert stopped["stale"] and stopped["global_pnl_quote"] is None
        assert stopped["reason_code"] == "drawdown_global_limit" and Decimal(stopped["global_peak_quote"]) >= peak
        status, _ = self.admin(port, "/commands", dict(action="start", expected_version=self.state()["control_version"],
                                                       market_mode="both", selection="fixed", profile_id="sideways", duration_seconds=600), str(uuid.uuid4()))
        assert status == 409
        assert len(self.ledger()["accepted"]) == accepted and position_exposure(self.ledger()["positions"]) == held
        assert len(self.ledger()["mutations"]) == mutation_boundary
        assert not self.ledger()["unknown"]
        self.metrics["drawdown"] = dict(retained_disabled_market=True, partial_fill_preserved=True,
                                        stale_coverage_waits=True, coverage_recovers=True, clean_restart_peak=True,
                                        global_breach_halt=True, restart_halt=True, post_halt_start_rejected=True,
                                        retained_feed_has_no_account_mutations=True,
                                        global_peak_quote=str(peak), fresh_stopped_pnl_not_invented=True,
                                        effective_config_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        path.write_bytes(original_profiles)

    def outflow_scenario(self):
        print("Offline E2E: spot outflow BUY-only admission, committed fills and durable binding", flush=True)
        import yaml
        path = self.assets / "life_mm_profiles.yaml"
        original = path.read_bytes()
        profiles = yaml.safe_load(path.read_text())
        profiles["spot_outflow"] = dict(window_seconds=300, max_net_outflow_quote="30", fee_allowance_rate=".01")
        for market in profiles['markets'].values():
            market['spread_policy'] = dict(fee_floor=True)
        path.write_text(yaml.safe_dump(profiles))
        self.report.joinpath("effective-outflow-profiles.yaml").write_bytes(path.read_bytes())
        self.env.update(ADMIN_API_ENABLED="true", ADMIN_BASIC_AUTH_ENABLED="true", ADMIN_API_USERNAME="operator", ADMIN_API_PASSWORD="offline-admin")
        for field, value in (("API_KEY", "offline-key"), ("SECRET_KEY", "offline-secret"), ("PASSPHRASE", "offline-pass")):
            self.env["HBOT_OKX_PERPETUAL_" + field] = value
        first, port = self.start("outflow")
        self.mm_command(port, "start", market_mode="both", selection="fixed", profile_id="sideways", duration_seconds=600)

        def live(instrument, side):
            return [row for row in self.ledger()["orders"] if row["instId"] == instrument and row["side"] == side
                    and row["state"] in ("live", "partially_filled")]

        def flow():
            return self.admin(port, "/status")[1].get("spot_outflow") or {}

        def fitted_bids(count, used):
            bids = sorted(live("LIFE-USDT", "buy"), key=lambda row: Decimal(row["px"]), reverse=True)
            if len(bids) != count:
                return None
            reserved = sum(Decimal(row["px"]) * Decimal(row["sz"]) * Decimal("1.01") for row in bids)
            # The offline Spot instrument trades in lots of 1e-8 LIFE.
            assert 0 <= 30 - used - reserved < Decimal("1e-8") * Decimal(bids[-1]["px"]) * Decimal("1.01"), bids
            status = flow()
            return bids if status.get("ready") and Decimal(status["reserved_quote"]) == reserved else None

        bids = poll(lambda: fitted_bids(2, 0), description="both spot BUYs fit the fee-inclusive outflow cap")
        assert Decimal(bids[0]["sz"]) > Decimal(bids[1]["sz"])
        poll(lambda: len(live("LIFE-USDT", "sell")) == 2, description="both funded sells remain")
        poll(lambda: len(live("LIFE-USDT-SWAP", "buy")) == 2, description="spot cap leaves perpetual admission intact")
        assert flow()["ready"] and Decimal(flow()["reserved_quote"]) <= 30
        # Both proposals can be queued before the first native BUY reserves
        # cash. Any final-gate denial must retire locally instead of spinning.
        time.sleep(2)
        logs = docker('logs', first, check=False)
        lines = (logs.stdout + logs.stderr).splitlines()
        denied = [line for line in lines if 'Order submission blocked by service checks' in line
                  and 'reason=spot_outflow_limit' in line]
        denied_ids = {re.search(r'order_id=([A-Za-z0-9]+)', line).group(1) for line in denied}
        assert len(denied_ids) <= len(profiles['markets']['spot']['buy_spreads']), 'Outflow denial spun through local IDs'
        assert not any('Open order blocked by service checks' in line and 'reason=spot_outflow_limit' in line
                       and 'Retry count' in line for line in lines), 'Executor retried an unchanged outflow cap'
        buy = bids[0]
        amount = Decimal(buy["sz"]) / 2
        self.control(fill={"clOrdId": buy["clOrdId"], "amount": str(amount), "fee": ".001"}, duplicate=True)
        expected = amount * Decimal(buy["px"]) + Decimal(".001")
        poll(lambda: flow().get("recorded_net_outflow_quote") is not None
             and Decimal(flow()["recorded_net_outflow_quote"]) == expected, description="committed partial BUY and original USDT fee")
        self.mm_command(port, "stop")
        assert Decimal(flow()["reserved_quote"]) == 0
        assert self.sql("SELECT count(*) FROM trade_fills") == "1"
        binding = self.state()["recovery_state"]["spot_outflow"]
        self.terminate(first)
        restart, port = self.start("outflow-restart", auto_migrate=False)
        self.mm_command(port, "start", market_mode="perpetual", selection="fixed", profile_id="sideways", duration_seconds=600)
        poll(lambda: flow().get("ready") and Decimal(flow()["recorded_net_outflow_quote"]) == expected,
             description="restarted perpetual-only session still covers prior spot outflow")
        self.control(account_read_delay_seconds=3)
        self.mm_command(port, "switch", market_mode="spot", selection="fixed", profile_id="sideways", duration_seconds=600)
        self.control(account_read_delay_seconds=0)
        sells = poll(lambda: rows if len(rows := live("LIFE-USDT", "sell")) >= 2 else None,
                     description="funded spot sells continue while BUY levels exceed remaining cap")
        assert len(sells) == len({row["px"] for row in sells}) == 2, "Spot opened duplicate SELL levels after switching."
        assert any(row.get("injected_account_read_delay_s") == 3 for row in self.ledger()["requests"])
        logs = docker('logs', restart)
        assert not any('Order submission blocked by service checks' in line and (
            'reason=spot_outflow_identity_unavailable' in line or 'reason=spot_outflow_initializing' in line)
            for line in (logs.stdout + logs.stderr).splitlines()), 'Quotes were submitted before the outflow account was bound.'
        restarted = poll(lambda: fitted_bids(1, expected), description="one smaller BUY fits after restart")
        assert Decimal(restarted[0]["sz"]) < Decimal(buy["sz"])
        assert self.state()["status"]["phase"] == "running" and not self.state()["recovery_state"].get("halt")
        assert self.state()["recovery_state"]["spot_outflow"] == binding
        sell = sells[0]
        sell_amount = Decimal("100")
        self.control(fill={"clOrdId": sell["clOrdId"], "amount": str(sell_amount), "fee": "-.001"}, duplicate=True)
        after_sell = expected - sell_amount * Decimal(sell["px"]) - Decimal(".001")
        poll(lambda: flow().get("recorded_net_outflow_quote") is not None
             and Decimal(flow()["recorded_net_outflow_quote"]) == after_sell, description="only committed SELL proceeds and actual rebate fund new capacity")
        poll(lambda: fitted_bids(2, after_sell), timeout=45, description="second BUY fits only after committed SELL cashflow")
        assert Decimal(flow()["recorded_net_outflow_quote"]) + Decimal(flow()["reserved_quote"]) <= 30
        self.mm_command(port, "stop")
        assert Decimal(flow()["reserved_quote"]) == 0
        assert self.sql("SELECT count(*) FROM trade_fills") == "2" and not self.ledger()["unknown"]
        self.metrics["spot_outflow"] = dict(buy_only_cap=True, perpetual_unaffected=True, funded_sells_continue=True,
                                            queued_denials=len(denied_ids), no_local_outflow_retry=True,
                                            delayed_account_binding_before_quotes=True,
                                            partial_commit=True, original_usdt_fee_and_rebate=True, duplicates=2,
                                            terminal_proof_releases=True, restart_and_mode_switch=True, bound_identity=True,
                                            used_quote=str(after_sell), effective_config_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        path.write_bytes(original)

    def bootstrap_scenario(self):
        print("Offline E2E: bounded empty/own-only listing, expiry, restart and market qualification", flush=True)
        import yaml
        path = self.assets / "life_mm_profiles.yaml"
        original = path.read_bytes()
        profiles = yaml.safe_load(path.read_text())
        profiles.update(max_global_drawdown_quote="20", spot_outflow=dict(
            window_seconds=300, max_net_outflow_quote="100", fee_allowance_rate=".01"))
        for market in profiles["markets"].values():
            market.update(initial_anchor=".1", quote_guards=dict(
                enabled=True, mode="bootstrap_then_market", max_deviation_bps="200", resume_deviation_bps="100",
                recovery_delay_seconds="1", bootstrap=dict(duration_seconds=30, max_anchor_move_bps="500",
                                                           max_quote="50", min_external_depth_quote="100",
                                                           max_market_spread_bps="250", qualification_seconds="2")))
        path.write_text(yaml.safe_dump(profiles))
        self.report.joinpath("effective-bootstrap-profiles.yaml").write_bytes(path.read_bytes())
        self.env.update(ADMIN_API_ENABLED="true", ADMIN_BASIC_AUTH_ENABLED="true", ADMIN_API_USERNAME="operator", ADMIN_API_PASSWORD="offline-admin")
        for field, value in (("API_KEY", "offline-key"), ("SECRET_KEY", "offline-secret"), ("PASSPHRASE", "offline-pass")):
            self.env["HBOT_OKX_PERPETUAL_" + field] = value
        empty = {instrument: dict(bids=[], asks=[]) for instrument in ("LIFE-USDT", "LIFE-USDT-SWAP")}
        self.control(book_overrides=empty, include_own_orders=True)
        first, port = self.start("bootstrap")
        self.mm_command(port, "start", market_mode="both", selection="fixed", profile_id="sideways", duration_seconds=600)

        def live():
            return [row for row in self.ledger()["orders"] if row["state"] in ("live", "partially_filled")]

        def guards():
            return [market.get("quote_guard") or {} for market in self.admin(port, "/status")[1].get("markets", [])]

        def episode():
            return self.state()["recovery_state"].get("listing_bootstrap")

        poll(lambda: len(live()) == 8, timeout=60, description="both empty markets quote bounded post-only levels")
        armed = episode()
        for instrument in empty:
            rows = [row for row in live() if row["instId"] == instrument]
            assert all(Decimal(".095") <= Decimal(row["px"]) <= Decimal(".105") for row in rows)
            # SWAP wire size is contracts; the existing LIFE fixture uses 0.01 base per contract.
            assert sum(Decimal(row["px"]) * Decimal(row["sz"])
                       * (Decimal(".01") if instrument.endswith("-SWAP") else 1) for row in rows) <= 50
        assert len(guards()) == 2 and all(g["bootstrap"]["state"] == "bootstrap" for g in guards())
        assert not any(value["market_qualified"] for value in armed["episodes"].values())
        self.mm_command(port, "stop")
        self.terminate(first)
        _, port = self.start("bootstrap-restart", auto_migrate=False)
        # The original clock can already have expired during a cold start.
        # Accepted intent waits for the independent qualification input below;
        # do not demand trading readiness before supplying that input.
        pending = self.mm_command(port, "start", wait=False, market_mode="both", selection="fixed", profile_id="follow_token", duration_seconds=600)
        poll(lambda: len(live()) == 8 or any(g.get("reason_code") == "bootstrap_expired" for g in guards()),
             description="new session/revision reuses original listing clocks")
        assert episode() == armed
        poll(lambda: not live() and len(guards()) == 2
             and all(g.get("reason_code") == "bootstrap_expired" for g in guards()),
             timeout=60, description="original listing deadline cancels both legs without restarting process")
        assert episode() == armed and not self.ledger()["fills"]
        # A single fresh leg cannot admit the other; no fills are injected to qualify.
        qualified = dict(bids=[[".099", "200000"]], asks=[[".101", "200000"]])
        self.control(book_overrides={"LIFE-USDT": qualified, "LIFE-USDT-SWAP": empty["LIFE-USDT-SWAP"]})
        poll(lambda: episode()["episodes"]["life_spot"]["market_qualified"], description="spot qualification checkpoint")
        assert not live()
        self.control(book_overrides={instrument: qualified for instrument in empty})
        poll(lambda: len(guards()) == 2 and all(g["bootstrap"]["state"] == "market_guarded" for g in guards())
             and len(live()) == 8, description="both independent books qualify and resume original model anchors")
        poll(lambda: self.admin(port, '/commands/' + pending['id'])[1]['status'] == 'succeeded',
             description='same accepted Start completes only after joint qualification')
        final = episode()
        assert all(value["market_qualified"] for value in final["episodes"].values())
        for key in armed["episodes"]:
            assert final["episodes"][key]["expires_at"] == armed["episodes"][key]["expires_at"]
        self.control(book_overrides=empty)
        poll(lambda: not live() and all(g.get("reason_code") == "market_liquidity_unqualified" for g in guards()),
             description="qualified liquidity loss waits rather than rearming bootstrap")
        assert not self.ledger()["fills"] and not self.state()["recovery_state"].get("halt")
        self.mm_command(port, "stop")
        assert http(port, "/startup")[0] == 200  # Missing outside depth cannot kill the service on stop.
        self.metrics["listing_bootstrap"] = dict(empty_and_own_only=True, both_market_budgets=True,
                                                 original_band_and_clock=True, clean_restart_and_new_session=True, expiry_cancels=True,
                                                 partial_market_cannot_admit=True, durable_qualification=True, lost_depth_never_rearms=True,
                                                 forced_fills=0, clean_stop_after_lost_depth=True,
                                                 effective_config_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        path.write_bytes(original)

    def spread_policy_scenario(self):
        print("Offline E2E: fee/NATR spread response, candle outage and recovery", flush=True)
        import yaml
        path = self.assets / "life_mm_profiles.yaml"
        original = path.read_bytes()
        profiles = yaml.safe_load(path.read_text())
        for name, market in profiles["markets"].items():
            market.update(executor_refresh_time=4, cooldown_time=0)
            volatility = dict(enabled=True, interval="1s", length=5, target_natr=".01",
                              min_multiplier=".5", max_multiplier="3", max_age_seconds=2,
                              on_unavailable="static" if name == "spot" else "wait")
            if name == "spot":
                volatility.update(fallback_buy_spreads=[".01", ".02"], fallback_sell_spreads=[".01", ".02"])
            market["spread_policy"] = dict(fee_floor=True, volatility=volatility)
        path.write_text(yaml.safe_dump(profiles))
        self.report.joinpath("effective-spread-profiles.yaml").write_bytes(path.read_bytes())
        self.env.update(ADMIN_API_ENABLED="true", ADMIN_BASIC_AUTH_ENABLED="true", ADMIN_API_USERNAME="operator", ADMIN_API_PASSWORD="offline-admin")
        for field, value in (("API_KEY", "offline-key"), ("SECRET_KEY", "offline-secret"), ("PASSPHRASE", "offline-pass")):
            self.env["HBOT_OKX_PERPETUAL_" + field] = value
        bot, port = self.start("spread-policy")
        receipt = self.mm_command(port, "start", market_mode="both", selection="fixed", profile_id="sideways", duration_seconds=600)

        def states():
            return {row["market"]: row.get("spread_policy") or {} for row in self.observed_state()["status"].get("mm_markets", [])}

        def live():
            return [row for row in self.ledger()["orders"] if row["state"] in ("live", "partially_filled")]

        poll(lambda: len(states()) == 2 and all(value.get("state") == "dynamic" for value in states().values())
             and len(live()) == 8, description="both candle feeds warm up and configured maker levels appear")
        baseline = states()
        self.control(candle_width=".03")
        poll(lambda: all(Decimal(value.get("multiplier") or 0) > 2 for value in states().values()),
             description="completed candle shock widens capped NATR spreads")
        poll(lambda: len(live()) == 8 and all(Decimal(row["px"]) < Decimal(".098") if row["side"] == "buy"
                                              else Decimal(row["px"]) > Decimal(".102") for row in live()),
             description="normal executor refresh applies wider configured prices")
        shock = states()
        self.control(candle_stale=True)
        poll(lambda: states().get("spot", {}).get("state") == "static_fallback"
             and states().get("perpetual", {}).get("state") == "waiting" and not live(),
             description="declared fallback/wait and joint cancellation on candle outage")
        assert http(port, "/live")[0] == 200
        self.control(candle_stale=False, candle_width=".005")
        recovery_started = time.monotonic()
        poll(lambda: len(states()) == 2 and all(value.get("state") == "dynamic" for value in states().values())
             and len(live()) == 8, timeout=30, description="same process/controller resumes after required contiguous candle tail")
        candle_recovery_seconds = time.monotonic() - recovery_started
        assert json.loads(docker("inspect", bot).stdout)[0]["RestartCount"] == 0
        events = self.admin(port, "/sessions/" + receipt["session_id"] + "/events?limit=500")[1]
        assert events["history_complete"] and any(row["event_type"] == "guard_changed" for row in events["items"])
        assert all(row["ordType"] == "post_only" for row in self.ledger()["orders"])
        assert not self.state()["recovery_state"].get("halt") and not self.ledger()["unknown"]
        self.mm_command(port, "stop")
        assert http(port, "/live")[0] == 200
        self.metrics["spread_policy"] = dict(baseline=baseline, shock=shock, outage_recovers_in_place=True,
                                             candle_recovery_seconds=candle_recovery_seconds, service_restarts=0,
                                             fee_floor=True, configured_maker_prices=True, events=len(events["items"]),
                                             effective_config_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        path.write_bytes(original)

    def volatility_defense_scenario(self):
        print('Offline E2E: weighted defense, delayed cancellation, durable pause and recovery', flush=True)
        from test.e2e.offline.build_fixtures import enable_volatility_defense

        import yaml
        path = self.assets / 'life_mm_profiles.yaml'
        original = path.read_bytes()
        profiles = yaml.safe_load(path.read_text())
        enable_volatility_defense(profiles)
        # Accelerate only this functional fixture's ordinary refresh. The
        # separate load fixture keeps its original timers and all gate budgets.
        for market in profiles['markets'].values():
            market['executor_refresh_time'] = 30
        # Leave time for safe cold reduced quotes to reach their ordinary
        # refresh before asserting a full-size -> reduced-size transition.
        profiles['random']['step_duration_seconds'] = 120
        path.write_text(yaml.safe_dump(profiles))
        self.report.joinpath('effective-volatility-defense.yaml').write_bytes(path.read_bytes())
        self.env.update(ADMIN_API_ENABLED='true', ADMIN_BASIC_AUTH_ENABLED="true", ADMIN_API_USERNAME='operator', ADMIN_API_PASSWORD='offline-admin')
        for field, value in [('API_KEY', 'offline-key'), ('SECRET_KEY', 'offline-secret'), ('PASSPHRASE', 'offline-pass')]:
            self.env['HBOT_OKX_PERPETUAL_' + field] = value
        self.control(include_own_orders=True, candle_width='.005')
        bot, port = self.start('volatility-defense')
        self.mm_command(port, 'start', market_mode='both', selection='random', duration_seconds=600)

        def states():
            return {row['market']: (row.get('spread_policy') or {}).get('defense') or {}
                    for row in self.observed_state()['status'].get('mm_markets', [])}

        def live():
            return [row for row in self.ledger()['orders'] if row['state'] in ('live', 'partially_filled')]

        def allocation(rows=None):
            return sum((Decimal(row['px']) * Decimal(row['sz']) * (Decimal('.01') if row['instId'].endswith('-SWAP') else 1)
                        for row in (live() if rows is None else rows)), Decimal('0'))

        poll(lambda: len(states()) == 2 and all(row.get('state') == 'normal' for row in states().values())
             and len(live()) == 12 and allocation() >= Decimal('199'), timeout=115,
             description='three full-size weighted levels after ordinary cold-quote refresh')
        baseline = str(allocation())
        for perpetual in (False, True):
            order = next(row for row in live() if row['instId'].endswith('-SWAP') == perpetual and row['side'] == 'buy')
            self.control(fill=dict(clOrdId=order['clOrdId'], amount='1', fee='.000001'))
        poll(lambda: self.sql('SELECT count(*) FROM trade_fills') == '2', description='exact partial fills recorded before defense')
        old_orders = live()
        prior_ids = {row['clOrdId'] for row in self.ledger()['accepted']}
        self.control(cancel_delay_seconds=2, candle_width='.015')
        poll(lambda: len(states()) == 2 and all(row.get('state') == 'reduced' for row in states().values()),
             description='raw NATR reduces both allocations')
        self.control(cancel_delay_seconds=0)
        reduced_snapshot = {}

        def reduced_ready():
            ledger = self.ledger()
            rows = [row for row in ledger['orders'] if row['state'] in ('live', 'partially_filled')]
            if len(rows) == 12 and allocation(rows) <= Decimal('100'):
                reduced_snapshot.update(ledger=ledger, allocation=str(allocation(rows)))
                return True
            return False
        poll(reduced_ready, timeout=60, description='delayed cancellations settle before reduced replacements')
        reduced = reduced_snapshot['allocation']
        ledger_orders = {row['clOrdId']: row for row in reduced_snapshot['ledger']['orders']}
        for instrument in {row['instId'] for row in old_orders}:
            old = [ledger_orders[row['clOrdId']] for row in old_orders if row['instId'] == instrument]
            replacement = [row for row in reduced_snapshot['ledger']['accepted'] if row['instId'] == instrument and row['clOrdId'] not in prior_ids]
            assert all(row['state'] == 'canceled' for row in old)
            assert min(int(row['cTime']) for row in replacement) >= max(int(row['cancel_terminal_ms']) for row in old)
        self.control(candle_width='.03')
        poll(lambda: len(states()) == 2 and all(row.get('state') == 'paused' for row in states().values()) and not live(),
             timeout=60, description='extreme NATR pauses both markets and cancels remainders')
        poll(lambda: len((self.state()['recovery_state'].get('volatility_defense') or {}).get('pauses', {})) == 2,
             description='both pause latches are durable')
        paused_session = self.state()['mm_session']
        self.control(candle_stale=True)
        accepted = len(self.ledger()['accepted'])
        poll(lambda: len(states()) == 2 and all((row.get('spread_policy') or {}).get('raw_natr') is None
                                                for row in self.observed_state()['status'].get('mm_markets', [])),
             description='paused candle outage becomes explicit')
        assert http(port, '/live')[0] == 200 and not live()
        assert paused_session['step_expires_at'] is not None
        poll(lambda: time.time() >= paused_session['step_expires_at'] + 2,
             timeout=profiles['random']['step_duration_seconds'] + 10,
             description='paused random step reaches its original deadline')
        observed_session = self.state()['mm_session']
        assert observed_session['generation'] == paused_session['generation']
        assert observed_session['step_expires_at'] == paused_session['step_expires_at']
        assert not live()
        docker('stop', '--time', '15', bot)
        bot, port = self.start('volatility-defense-restart', auto_migrate=False)

        def restored_pause():
            row = self.observed_state()
            status = row['status'] or {}
            if (status.get('identity') or {}).get('revision') != 'volatility-defense-restart':
                return False
            assert row['mm_session'] == paused_session and not row['recovery_state'].get('halt'), 'Cold restart lost the paused Random step'
            markets = status.get('mm_markets', [])
            return (status.get('running') and len(markets) == 2 and
                    all(((market.get('spread_policy') or {}).get('defense') or {}).get('state') == 'paused' for market in markets))

        poll(restored_pause, description='new owner restores both pauses on the original expired Random step')
        assert len(self.ledger()['accepted']) == accepted
        self.mm_command(port, 'stop')
        state = self.state()
        code, receipt = self.admin(port, '/commands', dict(action='start', expected_version=state['control_version'],
                                                           market_mode='both', selection='random', duration_mode='until_stopped'), str(uuid.uuid4()))
        assert code == 202, receipt
        poll(lambda: len(states()) == 2 and all(row.get('state') == 'paused' for row in states().values()),
             description='new continuous random session cannot reset pause')
        assert not live() and len(self.ledger()['accepted']) == accepted
        recovery_started = time.monotonic()
        self.control(candle_stale=False, candle_width='.005')
        poll(lambda: len(states()) == 2 and all(row.get('state') == 'normal' for row in states().values()) and len(live()) == 12,
             timeout=90, description='fresh distinct candles recover through reduced to normal sizing')
        recovery_seconds = time.monotonic() - recovery_started
        assert not self.state()['recovery_state']['volatility_defense']['pauses']
        for mode, count in [('spot', 6), ('perpetual', 6), ('both', 12)]:
            self.mm_command(port, 'switch', market_mode=mode, selection='fixed', profile_id='sideways', duration_seconds=600)
            poll(lambda: len(live()) == count, timeout=60, description=f'defense quotes in {mode} mode')
        events = self.admin(port, '/sessions/' + self.state()['mm_session']['id'] + '/events?limit=500')[1]
        assert any(row['event_type'] == 'guard_changed' for row in events['items'])
        positions = self.ledger()['positions']
        self.mm_command(port, 'stop')
        assert not live() and self.ledger()['positions'] == positions
        assert self.sql('SELECT count(*) FROM trade_fills') == '2'
        assert not self.state()['recovery_state'].get('halt') and not self.ledger()['unknown']
        assert http(port, '/live')[0] == 200
        self.metrics['volatility_defense'] = dict(baseline_quote=baseline, reduced_quote=reduced,
                                                  three_levels=True, delayed_cancel_seconds=2, partial_fills=2,
                                                  paused_random_deadline_preserved=True,
                                                  pause_survives_restart_and_start=True, held_positions_preserved=True,
                                                  recovery_seconds=recovery_seconds, market_modes=['spot', 'perpetual', 'both'],
                                                  effective_config_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        path.write_bytes(original)

    def inventory_skew_scenario(self):
        print("Offline E2E: existing PMM inventory interpolation on spot/both with normal post-only executors", flush=True)
        import yaml
        path = self.assets / "life_mm_profiles.yaml"
        original = path.read_bytes()
        profiles = yaml.safe_load(path.read_text())
        profiles.update(max_global_drawdown_quote="20", spot_outflow=dict(
            window_seconds=300, max_net_outflow_quote="10000", fee_allowance_rate=".01"))
        profiles["markets"]["spot"]["inventory_skew"] = dict(enabled=True, target_base_pct=".015", inventory_range_multiplier="1")
        for market in profiles["markets"].values():
            market.update(executor_refresh_time=8, cooldown_time=0)
        path.write_text(yaml.safe_dump(profiles))
        self.report.joinpath("effective-inventory-skew-profiles.yaml").write_bytes(path.read_bytes())
        self.env.update(ADMIN_API_ENABLED="true", ADMIN_BASIC_AUTH_ENABLED="true", ADMIN_API_USERNAME="operator", ADMIN_API_PASSWORD="offline-admin")
        for field, value in (("API_KEY", "offline-key"), ("SECRET_KEY", "offline-secret"), ("PASSPHRASE", "offline-pass")):
            self.env["HBOT_OKX_PERPETUAL_" + field] = value
        first, port = self.start("inventory-skew")
        self.mm_command(port, "start", market_mode="spot", selection="fixed", profile_id="sideways", duration_seconds=600)

        def live(instrument="LIFE-USDT"):
            return [row for row in self.ledger()["orders"] if row["instId"] == instrument
                    and row["state"] in ("live", "partially_filled")]

        def status():
            return self.admin(port, "/status")[1].get("markets", [])

        def skew():
            return next((market.get("inventory_skew") or {} for market in status() if market["market"] == "spot"), {})

        def quotes(rows):
            return {side: sum((Decimal(row["px"]) * Decimal(row["sz"]) for row in rows if row["side"] == side), Decimal("0"))
                    for side in ("buy", "sell")}

        initial = poll(lambda: skew().get("state") == "active" and refreshed_inventory_quotes(live, set()),
                       description="spot inventory-skew quotes")
        before = quotes(initial)
        assert before["buy"] > before["sell"] and sum(before.values()) <= 100
        assert all(row["ordType"] == "post_only" for row in self.ledger()["accepted"])
        original_ids = {row["clOrdId"] for row in initial}
        for order in [row for row in initial if row["side"] == "buy"]:
            self.control(fill=dict(clOrdId=order["clOrdId"], amount=order["sz"], fee="0"), duplicate=True)
        poll(lambda: self.sql("SELECT count(*) FROM trade_fills") == "2", description="two normal BUY fills recorded once")
        refreshed = wait_reversed_inventory(live, skew, original_ids)
        after = quotes(refreshed)
        assert after["sell"] > after["buy"] and sum(after.values()) <= 100
        self.mm_command(port, "switch", market_mode="both", selection="fixed", profile_id="sideways", duration_seconds=600)
        poll(lambda: len(live()) == 4 and len(live("LIFE-USDT-SWAP")) == 4, description="spot skew and unchanged perpetual coexist")
        markets = status()
        assert next(market for market in markets if market["market"] == "perpetual").get("inventory_skew") is None
        current_ratio = Decimal(skew()["base_pct"])
        balances = {row["ccy"]: Decimal(row["cashBal"]) for row in self.ledger()["balances"]}
        assert abs(current_ratio - balances["LIFE"] * Decimal(".1") / (balances["LIFE"] * Decimal(".1") + balances["USDT"])) < Decimal("1e-20")
        assert sum(quotes(live()).values()) <= 100
        self.mm_command(port, "stop")
        self.terminate(first)
        _, port = self.start("inventory-skew-restart", auto_migrate=False)
        self.mm_command(port, "start", market_mode="both", selection="fixed", profile_id="sideways", duration_seconds=600)
        poll(lambda: skew().get("state") == "active" and len(live()) == 4, description="restart derives skew from fresh existing cash observations")
        assert abs(Decimal(skew()["base_pct"]) - current_ratio) < Decimal("1e-20")
        self.mm_command(port, "stop")
        assert len(self.ledger()["fills"]) == 2 and not self.ledger()["unknown"]
        assert not self.state()["recovery_state"].get("halt") and http(port, "/startup")[0] == 200
        self.metrics["inventory_skew"] = dict(spot_and_both=True, post_only=True, existing_refresh=True,
                                              underweight_quote={key: str(value) for key, value in before.items()},
                                              overweight_quote={key: str(value) for key, value in after.items()},
                                              cash_ratio_not_shared_equity=True, perpetual_unchanged=True, restart_fresh_observation=True,
                                              unique_fills=2, no_extra_market_orders=True,
                                              effective_config_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        path.write_bytes(original)

    def availability_scenario(self):
        print("Offline E2E: service availability and automatic read/feed recovery", flush=True)
        self.env.update(ADMIN_API_ENABLED="true", ADMIN_BASIC_AUTH_ENABLED="true", ADMIN_API_USERNAME="operator", ADMIN_API_PASSWORD="offline-admin")
        for field, value in (("API_KEY", "offline-key"), ("SECRET_KEY", "offline-secret"), ("PASSPHRASE", "offline-pass")):
            self.env["HBOT_OKX_PERPETUAL_" + field] = value
        first, port = self.start("availability", availability=True)
        self.control(target_updates_per_second=20)

        def inject(**values):
            docker("exec", first, "python", "-c", "from pathlib import Path; import sys; "
                   "p=Path('/tmp/availability-faults.next'); p.write_text(sys.argv[1]); "
                   "p.replace('/tmp/availability-faults.json')", json.dumps(values))

        def incident(reason):
            code, value = self.admin(port, "/status")
            return code == 200 and any(row["reason_code"] == reason for row in (value.get("service") or {}).get("incidents", []))

        poll(lambda: bool(self.state().get("status")), description="availability owner status")
        inject(metadata_failures=3)
        payload = dict(action="start", expected_version=self.state()["control_version"], market_mode="perpetual",
                       selection="fixed", profile_id="follow_market", duration_seconds=600)
        code, receipt = self.admin(port, "/commands", payload, str(uuid.uuid4()))
        assert code == 202, receipt
        poll(lambda: incident("controller_startup_read_retry"), description="observable startup read retry")
        assert not self.ledger()["accepted"]
        assert http(port, "/live")[0] == 200
        poll(lambda: self.admin(port, "/commands/" + receipt["id"])[1]["status"] == "succeeded",
             description="same controller recovers after metadata reads")
        poll(lambda: len(self.ledger()["accepted"]) >= 4, description="quotes after safe startup recovery")
        session = self.state()["mm_session"]
        deadline = session["expires_at"]
        process_started = json.loads(docker("inspect", first).stdout)[0]["State"]["StartedAt"]
        for flag, reason in (("reporting_error", "reporting_unavailable"),
                             ("daily_error", "daily_snapshot_unavailable"),
                             ("claim_error", "reconciliation_unavailable")):
            inject(**{flag: True})
            if flag == "daily_error":
                poll(lambda: docker("exec", first, "test", "-f", "/tmp/availability-faults.daily-triggered",
                                    check=False).returncode == 0, description="daily capture fault triggered")
            poll(lambda: incident(reason), description=reason)
            assert http(port, "/live")[0] == 200
            assert self.state()["status"]["running"]
            assert not self.state()["recovery_state"].get("halt")
            if flag == "daily_error":
                before = self.sql("SELECT clock_timestamp()")
            inject()
            poll(lambda: not incident(reason), description=reason + " recovery")
            if flag == "daily_error":
                poll(lambda: self.sql(f"SELECT EXISTS (SELECT FROM daily_balance_snapshots "
                                      f"WHERE updated_at > TIMESTAMPTZ '{before}')") == "t",
                     description="daily balance sample committed after capture recovery")
        self.control(stale_pairs=["BTC-USDT"], rest_stale_instruments=["BTC-USDT"])
        poll(lambda: self.state()["status"]["phase"] == "waiting_for_mm_readiness",
             timeout=25, description="stale basket suspends quoting without process exit")
        poll(lambda: all(order["state"] in ("filled", "canceled") for order in self.ledger()["orders"]),
             description="stale quotes cancelled")
        assert http(port, "/live")[0] == 200 and http(port, "/ready")[0] == 503
        self.control(stale_pairs=[], rest_stale_instruments=[])
        poll(lambda: self.state()["status"]["phase"] == "running", description="fresh basket automatically resumes")
        assert self.state()["mm_session"]["expires_at"] == deadline
        assert self.state()["mm_session"]["anchors"] == session["anchors"]
        assert json.loads(docker("inspect", first).stdout)[0]["State"]["StartedAt"] == process_started
        self.mm_command(port, "stop")
        assert http(port, "/live")[0] == 200
        # A real failed trading task is different from an optional observation failure.
        self.mm_command(port, "start", market_mode="spot", selection="fixed", profile_id="sideways", duration_seconds=600)
        inject(controller_error=True)
        poll(lambda: bool(self.state()["recovery_state"].get("halt")), description="dead controller creates durable HALT")
        poll(lambda: incident("controller_task_stopped"), description="failed task reason exposed")
        assert http(port, "/live")[0] == 200
        self.metrics["availability"] = dict(optional_failures_recovered=3, startup_read_recovered=True,
                                            stale_feed_recovered=True, preserved_anchor_deadline=True,
                                            unexpected_process_restarts=0, failed_controller_halted=True)
        inject()
        self.mm_command(port, "stop")
        assert self.state()["recovery_state"].get("halt")

    def funding_scenario(self):
        print("Offline E2E: stopped funding, exact bills, restart and closed-position catch-up", flush=True)
        self.env.update(ADMIN_API_ENABLED="true", ADMIN_BASIC_AUTH_ENABLED="true", ADMIN_API_USERNAME="operator", ADMIN_API_PASSWORD="offline-admin",
                        FUNDING_SYNC_INTERVAL_SECONDS="1")
        for field, value in (("API_KEY", "offline-key"), ("SECRET_KEY", "offline-secret"), ("PASSPHRASE", "offline-pass")):
            self.env["HBOT_OKX_PERPETUAL_" + field] = value
        first, port = self.start("funding-first")
        poll(lambda: bool(self.state().get("owner_uuid")), description="funding service owner")
        self.mm_command(port, "start", market_mode="perpetual", selection="fixed", profile_id="sideways", duration_seconds=600)
        buy = poll(lambda: next((row for row in self.ledger()["orders"] if row["side"] == "buy" and row["state"] == "live"), None),
                   description="perpetual test quote")
        self.control(fill={"clOrdId": buy["clOrdId"], "amount": buy["sz"], "fee": "0.01"}, duplicate=True)
        poll(lambda: self.sql("SELECT count(*) FROM trade_fills") == "1", description="position fill persisted")
        self.mm_command(port, "stop")
        assert self.ledger()["positions"]
        accepted = len(self.ledger()["accepted"])
        mutations = len(self.ledger()["mutations"])
        timestamp = int(time.time() * 1000) - 5000

        def bill(identity, amount, ts=timestamp, pair="LIFE-USDT-SWAP"):
            return dict(billId=str(identity), type="8", subType="173" if Decimal(amount) < 0 else "174",
                        instId=pair, ts=str(ts), pnl=amount, ccy="USDT")
        bills = [bill(1, "-0.1234567890123456789"), bill(2, "0.0234567890123456789")]
        # Account pages also contain unrelated instruments. Force two pages
        # while retaining only this configured market's funding.
        unrelated = [bill(n, "99", pair="ETH-USDT-SWAP") for n in range(100, 201)]
        self.control(funding_bills=bills + unrelated)
        poll(lambda: self.sql("SELECT count(*) FROM funding_bills") == "2", timeout=60, description="idle funding pages persisted once")
        self.sql(f"INSERT INTO funding_payments(timestamp,config_file_path,market,symbol,rate,amount) VALUES ({timestamp},'legacy.yml','okx_perpetual','LIFE-USDT',0.001,-0.12345678901234568)")

        def totals(expected_paid, expected_received):
            daily = self.admin(port, "/statistics/daily?market=perpetual&pair=LIFE-USDT")[1]
            days = daily["markets"][0]["days"]
            return (sum((Decimal(row["funding_paid"]) for row in days), Decimal(0)) == Decimal(expected_paid)
                    and sum((Decimal(row["funding_received"]) for row in days), Decimal(0)) == Decimal(expected_received))
        poll(lambda: totals("0.1234567890123456789", "0.0234567890123456789"), description="exact funding API without legacy double count")
        self.terminate(first)
        self.control(clear_positions=True)
        bills += [bill(3, "-0.0030000000000000001", timestamp - 1000), bill(4, "0.0020000000000000001")]
        self.control(funding_bills=bills + unrelated)
        second, port = self.start("funding-restart", auto_migrate=False)
        poll(lambda: self.sql("SELECT count(*) FROM funding_bills") == "4", timeout=60, description="closed-position restart catches delayed bills")
        poll(lambda: totals("0.1264567890123456790", "0.0254567890123456790"), description="daily backfilled totals")
        self.control(funding_bills=bills + unrelated)
        time.sleep(2)
        assert self.sql("SELECT count(*) FROM funding_bills") == "4"

        def funding_status():
            status, body = self.admin(port, "/status")
            return (body.get("funding_sync") or {}) if status == 200 else {}

        def outage():
            sync = funding_status()
            return sync if sync.get("state") == "unavailable" and sync.get("error") not in (None, "owner_unavailable") else None

        self.control(funding_error=True)
        failed = poll(outage, description="funding outage is visible")
        assert self.state()["desired_state"] == "stopped" and not self.state()["status"]["running"]

        def recovered():
            sync = funding_status()
            return (sync.get("state") == "observed" and not sync.get("error") and not sync.get("backfill_pending")
                    and (sync.get("covered_until_ms") or 0) > (failed.get("covered_until_ms") or 0))

        self.control(funding_error=False)
        poll(recovered, timeout=30, description="funding read recovery")
        config_reads = sum(row["path"] == "/api/v5/account/config" for row in self.ledger()["requests"])
        third, third_port = self.start("funding-standby", auto_migrate=False)
        assert http(third_port, "/startup")[1]["state"] == "standby"
        time.sleep(2)
        assert sum(row["path"] == "/api/v5/account/config" for row in self.ledger()["requests"]) == config_reads
        self.terminate(second)
        bills.append(bill(5, "0.001", int(time.time() * 1000) - 500))
        self.control(funding_bills=bills + unrelated)
        poll(lambda: self.sql("SELECT count(*) FROM funding_bills") == "5", timeout=60, description="new owner continues bill cursor")
        # DB loss while idle must not cause any trading mutation; the next
        # owner resumes the last committed bill window after DB restoration.
        failed_identity = self.engine_identity(third)
        docker("stop", "--time", "5", self.pg)
        self.wait_failed_engine(third, failed_identity)
        bills.append(bill(6, "-0.004", int(time.time() * 1000) - 500))
        self.control(funding_bills=bills + unrelated)
        docker("start", self.pg)
        poll(lambda: docker("exec", self.pg, "pg_isready", "-U", "postgres", check=False).returncode == 0,
             timeout=30, description="funding PostgreSQL restored")
        fourth, port = self.start("funding-db-recovery", auto_migrate=False)
        poll(lambda: self.sql("SELECT count(*) FROM funding_bills") == "6", timeout=60, description="funding catches up after DB failure")
        assert len(self.ledger()["accepted"]) == accepted and len(self.ledger()["mutations"]) == mutations
        assert not self.ledger()["positions"] and not self.ledger()["unknown"]
        assert self.state()["desired_state"] == "stopped"
        self.no_runtime_files(fourth)
        self.metrics.update(identified_bills=6, original_amounts_exact=True, same_timestamp_bills=True,
                            stopped_observation=True, closed_position_backfill=True, repeated_pages_idempotent=True,
                            legacy_not_double_counted=True, owner_handover=True, unavailable_visible=True,
                            db_failure_backfill=True, no_trading_mutations_after_stop=True)

    def upgrade_scenario(self, previous_image):
        print("Offline E2E: distinct compatible images, additive fixture, takeover and rollback", flush=True)
        current_image = self.image
        assert json.loads(docker("image", "inspect", current_image).stdout)[0]["Id"] != json.loads(
            docker("image", "inspect", previous_image).stdout)[0]["Id"], "Upgrade requires distinct image contents."
        # Install required runtime tables with no writer present. This group
        # exercises compatible rolling takeover/rollback; migration021 adds
        # required tables and must not be presented as an online-compatible DDL.
        prepared, _ = self.start('required-schema-preflight')
        self.terminate(prepared)
        self.image = previous_image
        old, old_port = self.start("old")
        self.cli("start", "pmm.yml", "--timeout", "0", "--json")
        self.wait_running(old_port)
        buy = next(order for order in self.wait_orders(2) if order["side"] == "buy")
        self.control(fill={"clOrdId": buy["clOrdId"], "amount": "0.04", "fee": "0.004"}, duplicate=True)
        poll(lambda: self.sql("SELECT count(*) FROM public.trade_fills") == "1", description="old image durable economics")
        self.cli("stop", "--expected-version", "1", "--timeout", "9", "--json")
        self.image = current_image
        new, new_port = self.start("new", additive_fixture=True)
        assert http(new_port, "/startup")[1]["state"] == "standby"
        assert self.sql("SELECT count(*) FROM information_schema.columns WHERE table_name='orders' AND column_name='offline_upgrade_note'") == "0"
        self.terminate(old)
        poll(lambda: self.sql("SELECT count(*) FROM information_schema.columns WHERE table_name='orders' AND column_name='offline_upgrade_note'") == "1",
             description="pending additive migration after old owner exit")
        poll(lambda: self.state().get("revision") == "new", description="new image owns after old exit")
        self.sql("UPDATE public.orders SET offline_upgrade_note='retained' WHERE id='" + buy["clOrdId"] + "'")
        self.cli("start", "pmm-revised.yml", "--expected-version", "2", "--timeout", "0", "--json")
        self.wait_running(new_port)
        revised_orders = self.wait_orders(4)[-2:]
        assert {Decimal(order["px"]) for order in revised_orders} == {Decimal("98"), Decimal("102")}
        assert self.state()["config_file_path"] == "pmm-revised.yml"
        self.cli("stop", "--expected-version", "3", "--timeout", "9", "--json")
        self.terminate(new)
        self.image = previous_image
        rollback, rollback_port = self.start("rollback", auto_migrate=False)
        self.cli("start", "pmm.yml", "--expected-version", "4", "--timeout", "0", "--json")
        self.wait_running(rollback_port)
        self.wait_orders(6)
        self.cli("stop", "--expected-version", "5", "--timeout", "9", "--json")
        assert self.sql("SELECT count(*) FROM public.trade_fills") == "1"
        assert self.sql("SELECT count(*) FROM public.orders WHERE offline_upgrade_note='retained'") == "1"
        assert "-0.004" in self.cli("history", "pmm.yml")
        self.no_runtime_files(rollback)
        self.terminate(rollback)
        self.image = current_image
        self.metrics.update(previous_manifest_digest=previous_image.split("@", 1)[1],
                            required_schema_installed_without_writer=True,
                            additive_fixture="nullable test-only orders.offline_upgrade_note", rollback_preserved_economics=True,
                            migration_deferred_until_owner_exit=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", default="hummingbot-cloudrun:local")
    parser.add_argument(
        "--scenario", choices=("all", "quote-timing", "quote-timing-spaced", "quote-timing-fill", "order-recovery-supervisor",
                               "managed-lifecycle", "managed-cleanup-faults", "life-mm-recovery",
                               *all_scenarios(has_previous_image=True)), default="all")
    parser.add_argument("--previous-image", help="Cached compatible prior image; required for the release upgrade gate.")
    parser.add_argument("--shard", type=parse_shard, metavar="INDEX/COUNT",
                        help="Run part of the all-scenarios suite. A single shard is not complete release evidence.")
    parser.add_argument('--keep-going', action='store_true', help='Collect all independent scenario failures; the final gate still fails.')
    parser.add_argument("--trading-env", choices=("live", "demo"), default="live", help="Local simulator routing mode; never contacts OKX.")
    args = parser.parse_args()
    if args.scenario == "upgrade" and not args.previous_image:
        parser.error("--previous-image is required for upgrade")
    if args.shard is not None and args.scenario != 'all':
        parser.error("--shard applies only to --scenario all")
    if args.scenario == 'all':
        scenarios = all_scenarios(has_previous_image=bool(args.previous_image))
        if args.shard is not None:
            try:
                scenarios = shard_scenarios(scenarios, args.shard)
            except ValueError as error:
                parser.error(str(error))
    elif args.scenario == 'managed-lifecycle':
        scenarios = MANAGED_SCENARIOS
    elif args.scenario == 'managed-cleanup-faults':
        scenarios = CLEANUP_FAULT_SCENARIOS
    else:
        scenarios = (args.scenario,)
    metadata = json.loads(docker("image", "inspect", args.image).stdout)[0]
    assert metadata["Architecture"] == "amd64", "Build the Linux amd64 deployment target first."
    assert metadata["Size"] <= 1536 * 1024 * 1024, "Cloud Run runtime image exceeds the 1.5 GiB size budget."
    docker("image", "inspect", "postgres:14-alpine")
    image = pin_manifest(args.image)
    previous_image = pin_manifest(args.previous_image) if args.previous_image else None
    assert json.loads(docker("image", "inspect", image).stdout)[0]["Id"] == metadata["Id"]
    report = ROOT / "build" / "e2e-offline" / (time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6])
    report.mkdir(parents=True)
    from test.e2e.offline.build_fixtures import write_fixtures
    with tempfile.TemporaryDirectory(prefix="hbot-e2e-assets-") as directory:
        assets = Path(directory)
        assets.chmod(0o755)
        for name in ("exchange.py", "runtime_smoke.py", "availability_service.py", "oom_entrypoint.py", "pmm.yml", "controller-spot.yml", "controller-perpetual.yml", "script-perpetual.yml"):
            assets.joinpath(name).write_bytes((ROOT / "test/e2e/offline" / name).read_bytes())
        scripts = ROOT / "hummingbot/model/db_migration/postgres/scripts"
        assets.joinpath("postgres-migrations.json").write_text(json.dumps({
            path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in sorted(scripts.glob("*.sql"))
        }))
        write_fixtures(assets / "fixtures.json")
        import yaml
        profiles = yaml.safe_load((ROOT / "deploy/cloudrun/conf/life_mm_profiles.yaml").read_text())
        # Test policy belongs to the immutable fixture, just like production YAML.
        profiles["profiles"]["follow_token"]["references"] = [{"pair": "AVAX-USDT", "weight": "1"}]
        profiles["random"] = dict(profile_ids=["sideways"], step_duration_seconds=15)
        for config in profiles["markets"].values():
            config.update(executor_refresh_time=120, cooldown_time=1)
        assets.joinpath("life_mm_profiles.yaml").write_text(yaml.safe_dump(profiles))
        assets.joinpath("999_offline_upgrade.sql").write_text("ALTER TABLE public.orders ADD COLUMN IF NOT EXISTS offline_upgrade_note TEXT;\n")
        assets.joinpath("pmm-revised.yml").write_text((assets / "pmm.yml").read_text().replace("bid_spread: 1", "bid_spread: 2").replace("ask_spread: 1", "ask_spread: 2"))
        result = {"image_id": metadata["Id"], "registry_manifest_digest": image.split("@", 1)[1],
                  "image_size_bytes": metadata["Size"], "image_size_budget_bytes": 1536 * 1024 * 1024,
                  "architecture": "amd64", "config_sha256": hashlib.sha256((assets / "pmm.yml").read_bytes()).hexdigest(),
                  "fixture_sha256": {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in sorted(assets.iterdir())}}
        harness_sources = [Path(__file__), ROOT / 'scripts/test_mm_oom.py',
                           ROOT / 'test/e2e/offline/quote_timing.py',
                           *sorted((ROOT / 'test/e2e/offline/scenarios').glob('*.py'))]
        result['harness_source_sha256'] = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in harness_sources}
        if args.shard is not None:
            result['scenario_shard'] = list(args.shard)
            if previous_image is not None:
                result['predecessor_manifest_digest'] = previous_image.split('@', 1)[1]
            print(f"Offline E2E shard {args.shard[0]}/{args.shard[1]} ({len(scenarios)} scenarios)", flush=True)
        try:
            print("Offline E2E: runtime ABI, JIT, TLS, SDK discovery and size budget", flush=True)
            smoke = docker("run", "--rm", "--platform", "linux/amd64", "--network", "none", "--read-only",
                           "--tmpfs", "/tmp:rw,nosuid,size=128m", "--mount",
                           f"type=bind,source={assets},target=/test-assets,readonly",
                           image, "python", "/test-assets/runtime_smoke.py", timeout=90)
            result["runtime_smoke"] = json.loads(smoke.stdout)
            result["scenarios"] = {}
            for scenario in scenarios:
                started = time.monotonic()
                scenario_report = report / scenario
                scenario_report.mkdir()
                harness = Harness(image, assets, scenario_report, args.trading_env)
                try:
                    harness.setup()
                    if scenario == "spot":
                        harness.scenario()
                    elif scenario == "schema":
                        harness.schema_scenario()
                    elif scenario == "managed-environment":
                        from test.e2e.offline.scenarios.mm_managed_environment import managed_environment_scenario
                        managed_environment_scenario(harness)
                    elif scenario in CLEANUP_FAULT_SCENARIOS:
                        from test.e2e.offline.scenarios.mm_cleanup_faults import database_scenario, partial_scenario
                        from test.e2e.offline.scenarios.mm_managed_lifecycle import safe_logs
                        if scenario.startswith('managed-close-partial-'):
                            partial_scenario(harness, 'canceled' if 'cancel' in scenario else 'live',
                                             crash=scenario.endswith('-crash'))
                        else:
                            database_scenario(harness, 'fill' if scenario == 'managed-cleanup-fill-db-fault' else 'removal')
                        for container in harness.containers:
                            if container not in (harness.pg, harness.simulator):
                                safe_logs(harness, container)
                    elif scenario in MANAGED_SCENARIOS:
                        from test.e2e.offline.scenarios.mm_managed_lifecycle import (
                            crash_scenario,
                            repair_scenario,
                            rotation_scenario,
                            safe_logs,
                            visibility_scenario,
                        )
                        if scenario in ('managed-close-ack-crash', 'managed-close-fill-crash'):
                            crash_scenario(harness, 'accepted' if scenario == 'managed-close-ack-crash' else 'verified_fill')
                        elif scenario == 'managed-rotation':
                            rotation_scenario(harness)
                        elif scenario == 'managed-close-visibility':
                            visibility_scenario(harness)
                        else:
                            repair_scenario(harness)
                        for container in harness.containers:
                            if container not in (harness.pg, harness.simulator):
                                safe_logs(harness, container)
                    elif scenario == "initial-position-restart":
                        harness.initial_position_restart_scenario()
                    elif scenario == "until-stopped":
                        harness.until_stopped_scenario()
                    elif scenario == "shutdown-proof":
                        harness.shutdown_proof_scenario()
                    elif scenario == "funding":
                        harness.funding_scenario()
                    elif scenario == "availability":
                        harness.availability_scenario()
                    elif scenario == "quote-guards":
                        harness.quote_guard_scenario()
                    elif scenario == "drawdown":
                        harness.drawdown_scenario()
                    elif scenario == "startup-latency":
                        from test.e2e.offline.scenarios.mm_startup_checks import scenario as startup_latency
                        startup_latency(harness)
                    elif scenario in SCOPED_FAULT_SCENARIOS:
                        from test.e2e.offline.scenarios.mm_scoped_fault_checks import scenario as scoped_fault
                        scoped_fault(harness, scenario)
                    elif scenario == "scoped-positive":
                        from test.e2e.offline.scenarios.mm_submission_uncertainty_checks import scoped_positive_scenario
                        scoped_positive_scenario(harness)
                    elif scenario == "order-recovery-supervisor":
                        from test.e2e.offline.scenarios.mm_order_recovery_supervisor import (
                            scenario as supervised_recovery,
                        )
                        supervised_recovery(harness)
                    elif scenario == "scoped-uncertainty":
                        from test.e2e.offline.scenarios.mm_submission_uncertainty_checks import scoped_scenario
                        scoped_scenario(harness)
                    elif scenario == "automatic-recovery":
                        from test.e2e.offline.scenarios.mm_submission_uncertainty_checks import positive_scenario
                        positive_scenario(harness)
                    elif scenario == 'pending-terminal-ws':
                        from test.e2e.offline.scenarios.mm_pending_terminal_checks import (
                            scenario as pending_terminal_scenario,
                        )
                        pending_terminal_scenario(harness)
                    elif scenario in REDUCTION_SCENARIOS:
                        from test.e2e.offline.scenarios.mm_reduction_checks import scenario as reduction_scenario
                        reduction_scenario(harness, scenario.rsplit('-', 1)[1], previous_image=previous_image)
                    elif scenario == "submission-uncertainty":
                        from test.e2e.offline.scenarios.mm_submission_uncertainty_checks import (
                            scenario as submission_uncertainty,
                        )
                        submission_uncertainty(harness)
                    elif scenario == "maker-entry":
                        from test.e2e.offline.scenarios.mm_post_only_checks import scenario as maker_entry_scenario
                        maker_entry_scenario(harness)
                    elif scenario == "feed-recovery":
                        from test.e2e.offline.scenarios.mm_feed_recovery_checks import (
                            scenario as feed_recovery_scenario,
                        )
                        feed_recovery_scenario(harness)
                    elif scenario == "spread-policy":
                        harness.spread_policy_scenario()
                    elif scenario == 'volatility-defense':
                        harness.volatility_defense_scenario()
                    elif scenario == 'rolling-refresh':
                        from test.e2e.offline.scenarios.mm_quote_refresh_checks import (
                            scenario as rolling_refresh_scenario,
                        )
                        rolling_refresh_scenario(harness)
                    elif scenario in ('quote-timing', 'quote-timing-spaced', 'quote-timing-fill'):
                        from test.e2e.offline.scenarios.mm_quote_timing import scenario as quote_timing
                        quote_timing(harness, spaced=scenario == 'quote-timing-spaced', fill_tie=scenario == 'quote-timing-fill')
                    elif scenario == 'profile-switch':
                        harness.profile_switch_scenario()
                    elif scenario == "inventory-skew":
                        harness.inventory_skew_scenario()
                    elif scenario == "listing-bootstrap":
                        harness.bootstrap_scenario()
                    elif scenario == "spot-outflow":
                        harness.outflow_scenario()
                    elif scenario == "upgrade":
                        harness.upgrade_scenario(previous_image)
                    elif scenario in ("life-mm", "life-mm-recovery"):
                        harness.mm_scenario(matrix=scenario == "life-mm")
                    else:
                        harness.v2_scenario(perpetual=scenario == "v2-perpetual")
                    result["scenarios"][scenario] = {"passed": True, "metrics": harness.metrics}
                except Exception as error:
                    result['scenarios'][scenario] = dict(passed=False, error=str(error), metrics=harness.metrics)
                    if not args.keep_going:
                        raise
                    traceback.print_exc()
                finally:
                    harness.cleanup()
                    elapsed = round(time.monotonic() - started, 3)
                    if scenario in result['scenarios']:
                        result['scenarios'][scenario]['elapsed_seconds'] = elapsed
                    print(f"Offline E2E {scenario} finished in {elapsed:.3f}s", flush=True)
            result.update(passed=all(row['passed'] for row in result['scenarios'].values()),
                          release_scope_complete=args.scenario == "all" and previous_image is not None and args.shard is None)
            print(json.dumps(result, indent=2))
            return 0 if result['passed'] else 1
        except Exception as error:
            result.update(passed=False, error=str(error))
            traceback.print_exc()
            print(f"Offline E2E failed: {error}\nEvidence: {report}", file=sys.stderr)
            return 1
        finally:
            report.joinpath("result.json").write_text(json.dumps(result, indent=2))


if __name__ == "__main__":
    sys.exit(main())
