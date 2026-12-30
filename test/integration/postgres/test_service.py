"""Real service processes and HTTP/PG lifecycle; full trading image E2E is separate."""
import errno
import json
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from http.client import HTTPException
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

import pytest

from hummingbot.model.bot_state_store import BotStateStore


@contextmanager
def reserve_service_listeners():
    while True:
        with socket.socket() as api, socket.socket() as engine:
            api.bind(("127.0.0.1", 0))
            port = api.getsockname()[1]
            try:
                engine.bind(("127.0.0.1", port + 1 if port < 65535 else 65534))
            except OSError as error:
                if error.errno != errno.EADDRINUSE:
                    raise
                continue
            yield api, engine
            return


def eventually(check, timeout=25):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    pytest.fail("Service lifecycle condition did not complete before its bounded deadline.")


def health(port, path):
    try:
        with urlopen(f"http://127.0.0.1:{port}{path}", timeout=1) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        return error.code, json.load(error)
    except (URLError, TimeoutError, HTTPException):
        return None, None


def wait_for_startup(process, port, log):
    try:
        eventually(lambda: process.poll() is not None or health(port, '/startup')[0] == 200)
    except pytest.fail.Exception as error:
        reason = str(error)
    else:
        if process.poll() is None:
            return
        reason = f'Service exited during startup (code {process.returncode}).'
    output = Path(log.name).read_text(errors='replace')[-4000:]
    pytest.fail(f'{reason}\nLast service logs\n{output}')


def start_service(tmp_path, *, auto_migrate=True, admin_enabled=False, basic_enabled=None, mm_profiles=None):
    tmp_path.mkdir()
    conf = tmp_path / "conf"
    for name in ("strategies", "scripts", "controllers", "connectors"):
        (conf / name).mkdir(parents=True, exist_ok=True)
    (conf / "conf_client.yml").write_text("anonymized_metrics_mode: anonymized_metrics_disabled\n")
    if mm_profiles is not None:
        (conf / 'life_mm_profiles.yaml').write_text(mm_profiles)
    for path in conf.rglob("*"):
        path.chmod(0o555 if path.is_dir() else 0o444)
    conf.chmod(0o555)
    env = {**os.environ, "DATABASE_URL": os.environ["HBOT_TEST_POSTGRES_URL"], "K_SERVICE": "offline-test",
           "K_REVISION": tmp_path.name, "BOT_ID": "hummingbot",
           "ENABLE_AUTO_MIGRATION": str(auto_migrate).lower(), "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONPATH": str(Path(__file__).resolve().parents[3])}
    env.update(ADMIN_API_ENABLED=str(admin_enabled).lower(),
               ADMIN_BASIC_AUTH_ENABLED=str(admin_enabled if basic_enabled is None else basic_enabled).lower(),
               ADMIN_API_USERNAME="operator", ADMIN_API_PASSWORD="offline-admin")
    for key in list(env):
        if key == "HBOT_ENV_FILE" or key.startswith("HBOT_OKX"):
            env.pop(key)
    # Use isolated configuration and sockets. Run the real bootstrap,
    # migrations, schema checks, advisory owner, observer and signal handlers.
    program = """
import pathlib, socket, sys
from hummingbot.client import settings
conf = pathlib.Path(sys.argv[1])
settings.CONF_DIR_PATH = conf
settings.CLIENT_CONFIG_PATH = conf / 'conf_client.yml'
settings.TRADE_FEES_CONFIG_PATH = conf / 'conf_fee_overrides.yml'
settings.GATEWAY_SSL_CONF_FILE = conf / 'ssl.yml'
for constant, name in [('STRATEGIES_CONF_DIR_PATH', 'strategies'), ('SCRIPT_STRATEGY_CONF_DIR_PATH', 'scripts'),
                       ('CONTROLLERS_CONF_DIR_PATH', 'controllers'), ('CONNECTORS_CONF_DIR_PATH', 'connectors')]:
    setattr(settings, constant, conf / name)
original = socket.socket.connect
def offline(self, address):
    if isinstance(address, tuple) and address[0] not in ('127.0.0.1', '::1'):
        raise RuntimeError('External network is disabled')
    return original(self, address)
socket.socket.connect = offline
import os, json
certificate_path = os.environ.get('HBOT_OFFLINE_GOOGLE_CERTIFICATES')
if certificate_path:
    # Test-only public-certificate injection; the real verifier still checks
    # signatures/issuer/audience/expiry. Shipping modules read no such switch.
    from hummingbot.cli.admin_identity import AdminIdentityService, GoogleTokenVerifier
    original_identity_init = AdminIdentityService.__init__
    def identity_init(self, api, **kwargs):
        verifier = GoogleTokenVerifier(api.settings.google_client_id,
                                       certificates=json.loads(pathlib.Path(certificate_path).read_text()))
        return original_identity_init(self, api, verifier=verifier)
    AdminIdentityService.__init__ = identity_init
candidate_account = os.environ.get('HBOT_OFFLINE_CREDENTIAL_ACCOUNT')
if candidate_account:
    # Only this test wrapper replaces the exchange network response. Production
    # code has no environment switch for bypassing candidate account validation.
    from hummingbot.connector.credential_adapters import OKXCredentialAdapter
    async def preflight(self, connector, values):
        self.config(connector, values)
        return self.deployment.site + ':' + candidate_account
    OKXCredentialAdapter.preflight = preflight
if os.environ.get('HBOT_OFFLINE_KMS_DELAY') or os.environ.get('HBOT_OFFLINE_KMS_DENIED'):
    # Inject provider behavior only in this process test wrapper. Shipping
    # provider selection/authorization contains no such environment switches.
    from hummingbot.core.credential_encryption import LocalKeyProvider, CredentialCryptoError
    original_unwrap = LocalKeyProvider.unwrap
    def delayed_unwrap(self, *args, **kwargs):
        if os.environ.get('HBOT_OFFLINE_KMS_DENIED') == 'true':
            raise CredentialCryptoError('kms_permission_denied')
        import time
        time.sleep(float(os.environ.get('HBOT_OFFLINE_KMS_DELAY', '0')))
        return original_unwrap(self, *args, **kwargs)
    LocalKeyProvider.unwrap = delayed_unwrap
if os.environ.get('HBOT_OFFLINE_CLEANUP_EMPTY') == 'true':
    # Empty-account lifecycle fixture only. Keep TradingCore, recorder, clock,
    # owner, coordinator and real connector construction; replace exchange I/O.
    from bidict import bidict
    from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
    from hummingbot.connector.trading_rule import TradingRule
    async def start_empty(self):
        self._set_trading_pair_symbol_map(bidict({'BTC-USDT': 'BTC-USDT'}))
        self._trading_rules = {'BTC-USDT': TradingRule('BTC-USDT')}
    async def empty_get(self, path_url, **kwargs):
        if path_url not in ('/api/v5/trade/orders-pending', '/api/v5/account/positions'):
            raise RuntimeError('Unexpected exchange read in empty-account fixture')
        return {'code': '0', 'data': []}
    async def offline_ready(self):
        from hummingbot.core.network_iterator import NetworkStatus
        return NetworkStatus.CONNECTED
    OkxExchange.start_network = start_empty
    OkxExchange._api_get = empty_get
    OkxExchange.check_network = offline_ready
if os.environ.get('HBOT_OFFLINE_RECOVERY_EMPTY') == 'true':
    # Keep the actual coordinator/verifier; replace only GET transport in this
    # subprocess fixture. Any exchange write is a hard failure.
    from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
    async def recovery_get(self, path_url, **kwargs):
        if path_url == '/api/v5/market/books' and (book_path := os.environ.get('HBOT_OFFLINE_RECOVERY_BOOK')):
            import time
            book = json.loads(pathlib.Path(book_path).read_text())
            book.setdefault('ts', str(int(time.time() * 1000)))
            return {'code': '0', 'data': [book]}
        if path_url == '/api/v5/account/config':
            return {'code': '0', 'data': [{'uid': candidate_account}]}
        if path_url == '/api/v5/trade/order' and os.environ.get('HBOT_OFFLINE_RECOVERY_ORDERS'):
            orders = json.loads(pathlib.Path(os.environ['HBOT_OFFLINE_RECOVERY_ORDERS']).read_text())
            identity = (kwargs.get('params') or {}).get('clOrdId')
            return {'code': '0', 'data': [orders[identity]]} if identity in orders else {'code': '51603', 'data': []}
        if path_url in ('/api/v5/trade/fills', '/api/v5/trade/fills-history') and os.environ.get('HBOT_OFFLINE_RECOVERY_FILLS'):
            fills = json.loads(pathlib.Path(os.environ['HBOT_OFFLINE_RECOVERY_FILLS']).read_text())
            params = kwargs.get('params') or {}
            if 'ordId' in params:
                fills = [row for row in fills if row['ordId'] == params['ordId']]
            if 'after' in params:
                fills = [row for row in fills if int(row['billId']) < int(params['after'])]
            return {'code': '0', 'data': fills[:int(params.get('limit', 100))]}
        if path_url in ('/api/v5/trade/orders-pending', '/api/v5/trade/orders-history', '/api/v5/trade/fills', '/api/v5/account/positions'):
            return {'code': '0', 'data': []}
        raise RuntimeError('Unexpected recovery exchange read')
    async def forbidden_write(self, *args, **kwargs):
        raise RuntimeError('Recovery must never send an exchange write')
    OkxExchange._api_get = recovery_get
    OkxExchange._api_post = forbidden_write
from hummingbot.cli import service_processes
from hummingbot.cli.service import main
listeners = dict(zip(('api', 'engine'), map(int, sys.argv[2:4])))
args = sys.argv[4:]
if args:
    from aiohttp import web
    listener = socket.socket(fileno=listeners[args[-1]])
    def reserved_site(runner, host, port):
        if listener.getsockname()[1] != port:
            raise ValueError('Inherited listener does not match the service role')
        return web.SockSite(runner, listener)
    web.TCPSite = reserved_site
else:
    import subprocess
    from types import SimpleNamespace
    # The supervisor holds both reservations across child restarts. Each
    # child inherits only its own socket and repeats the offline fixtures.
    service_processes.child_command = lambda role: [sys.executable, '-c', sys.orig_argv[2], *sys.argv[1:4], '--role', role]
    def launch_child(command, *, env):
        return subprocess.Popen(command, env=env, pass_fds=(listeners[command[-1]],))
    service_processes.subprocess = SimpleNamespace(Popen=launch_child)
main(args)
"""
    log = (tmp_path / "captured-test.log").open("w+")
    try:
        with reserve_service_listeners() as (api, engine):
            port = api.getsockname()[1]
            fds = (api.fileno(), engine.fileno())
            process = subprocess.Popen([sys.executable, "-c", program, str(conf), *map(str, fds)], cwd=tmp_path,
                                       env={**env, "PORT": str(port)}, stdout=log, stderr=subprocess.STDOUT, pass_fds=fds)
    except BaseException:
        log.close()
        raise
    return process, port, log


def terminate(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=9.5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)
            pytest.fail("Service did not exit within the process shutdown budget.")


def test_service_keeps_both_ports_reserved_during_process_launch(pg_engine, tmp_path):
    claims = []
    launch = subprocess.Popen

    with socket.socket() as competing_api, socket.socket() as competing_engine:
        def launch_while_another_process_claims_ports(*args, **kwargs):
            port = int(kwargs['env']['PORT'])
            engine_port = port + 1 if port < 65535 else 65534
            for listener, candidate in ((competing_api, port), (competing_engine, engine_port)):
                try:
                    listener.bind(('127.0.0.1', candidate))
                    listener.listen()
                except OSError as error:
                    assert error.errno == errno.EADDRINUSE
                else:
                    claims.append(candidate)
            return launch(*args, **kwargs)

        with patch.object(subprocess, 'Popen', side_effect=launch_while_another_process_claims_ports):
            process, port, log = start_service(tmp_path / 'reserved-ports')
        try:
            assert not claims, f'Another process could take service ports during launch: {claims}'
            wait_for_startup(process, port, log)
        finally:
            terminate(process)
            log.close()


def test_stopped_service_bootstrap_standby_handover_and_durable_control(pg_engine, tmp_path, monkeypatch):
    from sqlalchemy import text

    monkeypatch.delenv('MM_REPORTING_MODE', raising=False)
    processes = []
    try:
        first, port, log = start_service(tmp_path / "revision-one")
        processes.append((first, log))
        wait_for_startup(first, port, log)
        store = BotStateStore(pg_engine, "hummingbot")

        def published_owner():
            row = store.read()
            if row and row["owner_uuid"] and row["status"] is not None:
                return row

        owner = eventually(published_owner)
        with pg_engine.connect() as db:
            assert db.scalar(text("SELECT status->>'_reporting_mode' FROM bot_state WHERE bot_id='hummingbot'")) == "outbox"
        assert owner["heartbeat"] is not None and "_reporting_mode" not in owner["status"]
        assert owner["desired_state"] == "stopped" and not owner["status"]["running"]
        assert health(port, "/live")[0] == 200 and health(port, "/ready")[0] == 503
        second, second_port, second_log = start_service(tmp_path / "revision-two", auto_migrate=False)
        processes.append((second, second_log))
        eventually(lambda: health(second_port, "/startup")[0] == 200)
        eventually(lambda: health(second_port, "/startup")[1] == {"state": "standby"})
        assert store.read()["owner_uuid"] == owner["owner_uuid"]
        started = time.monotonic()
        terminate(first)
        assert first.returncode == 0 and time.monotonic() - started < 9
        replacement = eventually(lambda: (row if (row := store.read())["owner_generation"] > owner["owner_generation"] else None))
        assert replacement["owner_uuid"] != owner["owner_uuid"]
        version = store.control(expected_version=0, desired_state="stopped")
        eventually(lambda: store.read()["acknowledged_version"] == version)
        terminate(second)
        assert second.returncode == 0
        row = store.read()
        assert row["desired_state"] == "stopped" and row["control_version"] == version
        assert row["owner_uuid"] is None
        for path in tmp_path.iterdir():
            assert sorted(item.name for item in path.iterdir()) == ["captured-test.log", "conf"]
    finally:
        for process, log in processes:
            terminate(process)
            log.close()


def test_service_auto_migration_false_refuses_empty_schema_without_creating_objects(pg_engine, tmp_path):
    process, port, log = start_service(tmp_path / "invalid-schema", auto_migrate=False)
    try:
        process.wait(timeout=25)
        assert process.returncode != 0
        from sqlalchemy import inspect
        assert inspect(pg_engine).get_table_names() == []
        assert health(port, "/startup")[0] != 200
    finally:
        terminate(process)
        log.close()
