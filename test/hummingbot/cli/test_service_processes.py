"""Shipping role separation must retain startup, pool and shutdown contracts."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from hummingbot.client.config.runtime_config import RuntimeSettings


@pytest.mark.parametrize('case,reason,status', [('healthy', 'healthy', 200), ('http', 'http_status', 503),
                                                ('timeout', 'timeout', None), ('connection', 'connection_error', None),
                                                ('bad_status_line', 'invalid_http_response', None)])
def test_health_probe_distinguishes_status_and_transport_failure_without_body_or_exception_text(monkeypatch, case, reason, status):
    from unittest.mock import MagicMock

    from aiohttp import ClientResponseError, ClientTimeout

    from hummingbot.cli import service_processes
    response = MagicMock()
    response.status = 503 if case == 'http' else 200
    error = {'timeout': TimeoutError('secret text'),
             'connection': ConnectionRefusedError('secret text'),
             'bad_status_line': ClientResponseError(None, (), message='private status line')}.get(case)
    request = MagicMock()
    request.__aenter__.return_value = response
    request.__aenter__.side_effect = error
    client = MagicMock()
    client.__aenter__.return_value = client
    client.get.return_value = request
    call = MagicMock(return_value=client)
    monkeypatch.setattr(service_processes, 'ClientSession', call)
    times = iter([10., 10.125])
    wall_times = iter([1_700_000_000_000_000_000, 1_700_000_000_125_000_000])
    monkeypatch.setattr(service_processes, 'time', SimpleNamespace(monotonic=lambda: next(times),
                                                                   time_ns=lambda: next(wall_times)))
    healthy, details = service_processes.probe_health(8081, '/live')
    assert healthy is (case == 'healthy')
    assert details == dict(reason=reason, status=status, elapsed_ms=125,
                           started_at_ns=1_700_000_000_000_000_000, finished_at_ns=1_700_000_000_125_000_000)
    call.assert_called_once_with(timeout=ClientTimeout(total=.3), trust_env=False)
    client.get.assert_called_once_with('http://127.0.0.1:8081/live', allow_redirects=False, headers={'Connection': 'close'})
    client.__aexit__.assert_awaited_once()
    response.read.assert_not_called()


def test_probe_log_survives_json_formatter_without_response_body(caplog):
    import json
    import logging

    from hummingbot.cli.service_processes import log_child
    from hummingbot.logger.service_logging import ServiceFormatter
    with caplog.at_level(logging.WARNING):
        log_child(dict(severity='WARNING', event='child_probe_failed', role='engine', reason_code='http_status',
                       first_reason='http_status', failed_probes=2, failure_seconds=1.5, max_probe_gap_seconds=1.5,
                       probe_elapsed_ms=12.5, max_probe_elapsed_ms=300.5, probe_status=503,
                       probe_started_at_ns=123, probe_finished_at_ns=456, child_pid=14))
    row = json.loads(ServiceFormatter('json', {}).format(caplog.records[-1]))
    assert row['reason_code'] == 'http_status' and row['scope'] == 'engine'
    assert (row['probe_started_at_ns'], row['probe_finished_at_ns'], row['child_pid']) == (123, 456, 14)
    for text in ('failed_probes=2', 'failure_seconds=1.5', 'max_probe_gap_seconds=1.5', 'probe_status=503',
                 'probe_elapsed_ms=12.5', 'max_probe_elapsed_ms=300.5'):
        assert text in row['message']


def test_health_probe_rejects_redirects_and_bounds_the_entire_http_response():
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from hummingbot.cli.service_processes import probe_health
    release = threading.Event()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            if self.path == '/slow':
                release.wait(2)
                return
            if self.path == '/malformed':
                self.wfile.write(b'not an HTTP status line\r\n')
                return
            if self.path == '/trickle':
                try:
                    pieces = [b'HTTP/1.1 ', b'2', b'0', b'0 ', b'OK', b'\r\n', b'Content-Length: 0\r\n\r\n']
                    for piece in pieces:
                        self.wfile.write(piece)
                        if release.wait(.1):
                            return
                except OSError:
                    pass  # The client can close before the headers are complete.
                return
            if self.path == '/startup':
                self.send_response(302)
                self.send_header('Location', '/unrelated')
                self.end_headers()
                return
            self.send_response(503 if self.path == '/unhealthy' else 200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        healthy, details = probe_health(port, '/startup')
        assert not healthy and details['reason'] == 'http_status' and details['status'] == 302
        assert requests == ['/startup']
        healthy, details = probe_health(port, '/malformed')
        assert not healthy and details['reason'] == 'invalid_http_response' and details['status'] is None
        assert probe_health(port, '/live')[0]
        healthy, details = probe_health(port, '/unhealthy')
        assert not healthy and details['reason'] == 'http_status' and details['status'] == 503
        for path in ('/slow', '/trickle'):
            healthy, details = probe_health(port, path)
            assert not healthy and details['reason'] == 'timeout' and details['status'] is None
            assert details['elapsed_ms'] >= 250
        assert probe_health(port, '/live')[0]
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
    assert not thread.is_alive()


def test_health_probe_close_error_cannot_be_reported_as_healthy(monkeypatch):
    from unittest.mock import MagicMock

    from hummingbot.cli import service_processes
    response = MagicMock()
    response.status = 200
    request = MagicMock()
    request.__aenter__.return_value = response
    request.__aexit__.side_effect = OSError('private transport detail')
    client = MagicMock()
    client.__aenter__.return_value = client
    client.get.return_value = request
    monkeypatch.setattr(service_processes, 'ClientSession', lambda *a, **k: client)
    healthy, details = service_processes.probe_health(8081, '/live')
    assert not healthy and details['status'] is None and details['reason'] == 'connection_error'


@pytest.mark.parametrize('port,private', [(8080, 8081), (8090, 8091), (65535, 65534)])
@pytest.mark.parametrize('total', [5, 12, 50])
@pytest.mark.parametrize('migrate', [False, True])
def test_roles_share_configured_pool_ceiling_and_do_not_expose_engine(port, private, total, migrate):
    from hummingbot.cli.service_processes import ProcessLayout
    settings = replace(RuntimeSettings.from_environment({'DATABASE_URL': 'postgresql://unused/test'}),
                       port=port, database_pool_size=total, enable_auto_migration=migrate)
    layout = ProcessLayout(settings)
    assert layout.api.port == port and layout.engine.port == private
    assert layout.api.database_pool_size == 2
    assert layout.engine.database_pool_size == total - 2
    assert layout.engine.database_pool_size + layout.api.database_pool_size == total
    assert layout.engine.enable_auto_migration is migrate and layout.api.enable_auto_migration is False


def test_api_child_has_no_connector_credentials_or_dotenv_reload_path():
    from hummingbot.cli.service_processes import child_environment
    source = dict(DATABASE_URL='postgresql://operator:database-secret@db/test',
                  ADMIN_API_PASSWORD='admin-secret', HBOT_OKX_DEMO_API_KEY='exchange-secret',
                  HBOT_BINANCE_API_KEY='another-exchange-secret', HBOT_PASSWORD='wallet-secret',
                  ENV_FILE='/private/env', HBOT_ENV_FILE='/other/private/env',
                  HBOT_OFFLINE_HTTP_ORIGIN='http://exchange:8080', OKX_TRADING_ENV='demo')
    api = child_environment('api', source)
    assert api['DATABASE_URL'] == source['DATABASE_URL'] and api['ADMIN_API_PASSWORD'] == 'admin-secret'
    assert api['HBOT_OFFLINE_HTTP_ORIGIN'] == 'http://exchange:8080'
    assert not {'ENV_FILE', 'HBOT_ENV_FILE', 'HBOT_OKX_DEMO_API_KEY', 'HBOT_BINANCE_API_KEY', 'HBOT_PASSWORD'} & api.keys()
    assert source['HBOT_OKX_DEMO_API_KEY'] == 'exchange-secret'
    engine = child_environment('engine', source)
    assert engine['HBOT_OKX_DEMO_API_KEY'] == 'exchange-secret' and engine['ADMIN_API_ENABLED'] == 'false'
    assert 'ENV_FILE' not in engine and 'HBOT_ENV_FILE' not in engine
    with pytest.raises(ValueError):
        child_environment('unknown', source)


@pytest.mark.parametrize('explicit,expected', [(None, 'app'), ('', 'app'), ('my', 'my')])
def test_removing_legacy_credentials_preserves_public_okx_site(explicit, expected):
    from hummingbot.cli.service_processes import child_environment
    from hummingbot.connector.okx_environment import OKXEnvironment
    source = dict(HBOT_OKX_REGISTRATION_SUB_DOMAIN='app', OKX_TRADING_ENV='demo')
    if explicit is not None:
        source['OKX_SITE'] = explicit
    api = child_environment('api', source)
    assert 'HBOT_OKX_REGISTRATION_SUB_DOMAIN' not in api
    assert OKXEnvironment.load(environ=api).site == expected


def test_default_entrypoint_supervises_and_child_roles_do_not_reload_dotenv(monkeypatch):
    from hummingbot.cli import service
    calls = []
    monkeypatch.setattr('hummingbot.client.config.runtime_config.load_environment', lambda: calls.append('dotenv'))
    monkeypatch.setattr(service, 'serve', lambda: calls.append('supervisor'))
    monkeypatch.setattr(service, 'serve_role', lambda role: calls.append(role))
    service.main([])
    service.main(['--role', 'api'])
    service.main(['--role', 'engine'])
    assert calls == ['dotenv', 'supervisor', 'api', 'engine']


def test_probe_uses_startup_until_bootstrapped_then_independent_liveness():
    from hummingbot.cli.service_processes import probe_path
    child = object()
    owner = SimpleNamespace(children={'api': child})
    watchdog = SimpleNamespace(supervisor=owner, observations={})
    assert probe_path(watchdog, 'api') == '/startup'
    watchdog.observations['api'] = dict(child=child, healthy_once=True)
    assert probe_path(watchdog, 'api') == '/live'
    owner.children['api'] = object()
    assert probe_path(watchdog, 'api') == '/startup'


@pytest.mark.asyncio
async def test_api_liveness_does_not_depend_on_engine_or_database():
    import asyncio

    from hummingbot.cli.admin_service import AdminService
    settings = RuntimeSettings.from_environment({'DATABASE_URL': 'postgresql://unused/test'})
    host = AdminService(settings, engine_port=8081, stop=asyncio.Event())
    assert (await host.health(SimpleNamespace(path='/live'))).status == 200
    assert (await host.health(SimpleNamespace(path='/startup'))).status == 503
    assert (await host.health(SimpleNamespace(path='/ready'))).status == 503
    host.stop.set()
    assert (await host.health(SimpleNamespace(path='/live'))).status == 503


@pytest.mark.asyncio
async def test_api_startup_and_trading_readiness_proxy_engine_independently():
    import asyncio
    from unittest.mock import AsyncMock

    from hummingbot.cli.admin_service import AdminService
    host = AdminService(RuntimeSettings.from_environment({'DATABASE_URL': 'postgresql://unused/test'}),
                        engine_port=8081, stop=asyncio.Event())
    host.bootstrapped = True
    host.engine_health = AsyncMock(side_effect=[(200, {'state': 'halted'}), (503, {'state': 'halted'})])
    assert (await host.health(SimpleNamespace(path='/startup'))).status == 200
    assert (await host.health(SimpleNamespace(path='/ready'))).status == 503
    assert (await host.health(SimpleNamespace(path='/live'))).status == 200
    assert host.service_status()['persisted_state_available'] is False


def test_fatal_bootstrap_and_transient_database_failure_are_distinct():
    from sqlalchemy.exc import OperationalError

    from hummingbot.cli.service_processes import failure_exit_code
    from hummingbot.model.db_migration.postgres.runner import PostgreSQLBootstrapError
    assert failure_exit_code(PostgreSQLBootstrapError('schema drift')) == 78
    assert failure_exit_code(PostgreSQLBootstrapError('read temporarily unavailable', retryable=True)) == 1
    assert failure_exit_code(OperationalError('hidden', {}, ConnectionError())) == 1


def test_bot_identity_mismatch_is_permanent_but_ordinary_control_conflicts_retry():
    from hummingbot.cli.service_processes import failure_exit_code, failure_reason
    from hummingbot.core.control_errors import ControlConflict

    identity = ControlConflict('private database details', code='bot_identity_mismatch')
    assert failure_exit_code(identity) == 78
    assert failure_reason(identity) == 'bot_identity_mismatch'
    for code in ['control_conflict', 'control_version_changed', 'session_changed']:
        transient = ControlConflict('private input', code=code)
        assert failure_exit_code(transient) == 1
        assert failure_reason(transient) == 'service_internal_failure'


def test_address_in_use_has_a_sanitized_retryable_reason():
    import errno

    from hummingbot.cli.service_processes import failure_exit_code, failure_reason

    error = OSError(errno.EADDRINUSE, 'private listener information')
    assert failure_reason(error) == 'service_address_in_use'
    assert failure_exit_code(error) == 1


@pytest.mark.parametrize('cleanup_failed', [False, True])
def test_parent_stop_during_popen_never_launches_api(monkeypatch, cleanup_failed):
    import signal
    from test.hummingbot.cli.test_process_supervision import Child

    from hummingbot.cli import service_processes
    launched = []
    monkeypatch.setenv('DATABASE_URL', 'postgresql://unused/test')
    monkeypatch.setenv('STORAGE_BACKEND', 'postgres')
    monkeypatch.setenv('ADMIN_API_ENABLED', 'false')
    monkeypatch.setattr('hummingbot.logger.service_logging.configure_service_logging', lambda *a, **k: None)

    def launch(command, *, env):
        role = command[-1]
        child = Child(role)
        launched.append(child)
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        return child

    monkeypatch.setattr(service_processes.subprocess, 'Popen', launch)
    if cleanup_failed:
        original = service_processes.ChildSupervisor.shutdown

        def shutdown(owner, **kwargs):
            original(owner, **kwargs)
            owner.exit_code = 1

        monkeypatch.setattr(service_processes.ChildSupervisor, 'shutdown', shutdown)
    assert service_processes.run_supervisor() == int(cleanup_failed)
    assert [child.role for child in launched] == ['engine']
    assert launched[0].waited


@pytest.mark.parametrize('sqlstate,retryable', [('08006', True), ('53300', True), ('57014', True),
                                                ('42501', False), ('42P01', False), ('28P01', False)])
def test_bootstrap_wrap_preserves_retry_classification_without_driver_text(sqlstate, retryable):
    from unittest.mock import MagicMock

    from sqlalchemy.exc import OperationalError

    from hummingbot.model.db_migration.postgres.runner import PostgreSQLBootstrapError, bootstrap_postgres
    original = ConnectionError('private driver credential text')
    original.pgcode = sqlstate
    engine = MagicMock()
    engine.connect.side_effect = OperationalError('hidden query', {}, original)
    with pytest.raises(PostgreSQLBootstrapError) as raised:
        bootstrap_postgres(engine, auto_migrate=False)
    assert raised.value.retryable is retryable
    assert 'private driver' not in str(raised.value)


@pytest.mark.asyncio
async def test_api_initialization_stop_never_connects_or_acquires_ownership(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from hummingbot.cli.admin_service import AdminService
    monkeypatch.setenv('ADMIN_API_ENABLED', 'false')
    connect = MagicMock(side_effect=AssertionError('API must not initialize DB after stop'))
    monkeypatch.setattr('hummingbot.model.db_migration.postgres.connection.create_postgres_engine', connect)
    settings = replace(RuntimeSettings.from_environment({'DATABASE_URL': 'postgresql://unused/test'}), port=0)
    host = AdminService(settings, engine_port=8081, stop=asyncio.Event())
    host.engine_health = AsyncMock(return_value=(503, {}))
    task = asyncio.create_task(host.run())
    try:
        async with asyncio.timeout(5):
            while not host.engine_health.await_count:
                await asyncio.sleep(.01)
        host.stop.set()
        await asyncio.wait_for(task, timeout=2)
    finally:
        host.stop.set()
        await asyncio.gather(task, return_exceptions=True)
    assert host.closed and host.store is None
    connect.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('schema_complete', [True, False])
async def test_api_bootstrap_only_validates_and_never_ensures_bot_state(monkeypatch, schema_complete):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from hummingbot.cli.admin_service import AdminService
    monkeypatch.setenv('ADMIN_API_ENABLED', 'false')
    engine, ensure = MagicMock(), MagicMock()
    monkeypatch.setattr('hummingbot.model.db_migration.postgres.connection.create_postgres_engine', lambda settings: engine)
    monkeypatch.setattr('hummingbot.model.bot_state_store.BotStateStore.ensure', ensure)
    stop, loop = asyncio.Event(), asyncio.get_running_loop()

    def validate(value, *, auto_migrate, allow_missing_liquidity_checkpoint):
        assert value is engine and auto_migrate is False
        assert allow_missing_liquidity_checkpoint is True
        loop.call_soon_threadsafe(stop.set)
        return schema_complete

    monkeypatch.setattr('hummingbot.model.db_migration.postgres.runner.bootstrap_postgres', validate)
    settings = replace(RuntimeSettings.from_environment({'DATABASE_URL': 'postgresql://unused/test'}), port=0)
    host = AdminService(settings, engine_port=8081, stop=stop)
    host.engine_health = AsyncMock(return_value=(200, {}))
    await asyncio.wait_for(host.run(), timeout=5)
    assert host.closed and host.store is not None
    assert host.store.checkpoint_schema_pending is not schema_complete
    ensure.assert_not_called()
    engine.dispose.assert_called_once()


@pytest.mark.asyncio
async def test_failed_http_cleanup_cannot_be_marked_clean(monkeypatch):
    import asyncio

    from hummingbot.cli import admin_service
    monkeypatch.setenv('ADMIN_API_ENABLED', 'false')

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            await self.close()

        async def close(self):
            raise OSError('HTTP cleanup failed')

    monkeypatch.setattr(admin_service, 'ClientSession', lambda **kwargs: Client())
    settings = replace(RuntimeSettings.from_environment({'DATABASE_URL': 'postgresql://unused/test'}), port=0)
    stop = asyncio.Event()
    stop.set()
    host = admin_service.AdminService(settings, engine_port=8081, stop=stop)
    with pytest.raises(OSError, match='HTTP cleanup failed'):
        await host.run()
    assert host.closed is False


def test_supervisor_boot_does_not_import_dataframe_or_trading_application():
    import subprocess
    import sys

    subprocess.run([sys.executable, '-c', '''
import sys
from hummingbot.cli.service import main
from hummingbot.cli.service_processes import run_supervisor
from hummingbot.client.config.admin_config import AdminSettings
from hummingbot.logger.service_logging import configure_service_logging
assert 'pandas' not in sys.modules
assert 'hummingbot.client.hummingbot_application' not in sys.modules
'''], check=True)
