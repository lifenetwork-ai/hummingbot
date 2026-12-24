"""API host for durable commands and observations, without trading ownership."""
import asyncio
import logging
import os
import secrets
import time

from aiohttp import ClientError, ClientPayloadError, ClientSession, ClientTimeout, ContentTypeError, web

from hummingbot.cli.service_availability import ENGINE_HEALTH_PHASES, ENGINE_HEALTH_REASONS
from hummingbot.core.operational_warnings import OperationalWarnings


class AdminService:
    def __init__(self, settings, *, engine_port, stop):
        self.settings, self.engine_port, self.stop = settings, engine_port, stop
        self.engine = self.store = self.client = None
        self.bootstrapped = False
        self.closed = False
        self.phase = 'api_initializing'
        self.order_recovery_command_token = secrets.token_urlsafe(32)
        self._health_warnings = OperationalWarnings(maximum=2)
        self.revision = os.environ.get('K_REVISION') or os.environ.get('COMMIT_SHA') or 'local'
        self.active_order_recovery = None

    async def submission_page(self, query):
        from hummingbot.cli.submission_stream import INTERNAL_PATH, SubmissionPage

        try:
            async with self.client.get(f'http://127.0.0.1:{self.engine_port}{INTERNAL_PATH}',
                                       params=query.model_dump(exclude_none=True), allow_redirects=False,
                                       timeout=ClientTimeout(total=.5)) as response:
                if response.status != 200 or not 0 < (response.content_length or 0) <= 256 * 1024:
                    return None
                return SubmissionPage.model_validate_json(await response.read())
        except (OSError, TimeoutError, ClientError, ValueError):
            return None

    async def engine_health(self, path):
        started = time.monotonic()
        error_type = None
        try:
            async with self.client.get(f'http://127.0.0.1:{self.engine_port}{path}', allow_redirects=False) as response:
                if 300 <= response.status < 400:
                    status, body = 503, {'state': 'engine_unavailable'}
                else:
                    status, body = response.status, await response.json()
                if not isinstance(body, dict):
                    raise ValueError('Invalid health response')
                reason = 'engine_probe_http_status' if status != 200 else None
        except (OSError, TimeoutError, ClientError, ValueError) as error:
            status, body = 503, {'state': 'engine_unavailable'}
            error_type = type(error).__name__
            if isinstance(error, TimeoutError):
                reason = 'engine_probe_timeout'
            elif isinstance(error, (ValueError, ContentTypeError, ClientPayloadError)):
                reason = 'engine_probe_invalid_response'
            else:
                reason = 'engine_probe_connection_error'
        # Keep readiness fail-closed, without changing its timeout or restarting
        # anything here. Never log upstream bodies, URLs or exception text.
        probe = 'ready' if path == '/ready' else 'startup'
        logger = logging.getLogger(__name__)
        if reason is not None:
            body = {**body, 'reason_code': reason}
            engine_reason = body.pop('engine_reason_code', None)
            if not isinstance(engine_reason, str) or engine_reason not in ENGINE_HEALTH_REASONS:
                engine_reason = None
            else:
                body['engine_reason_code'] = engine_reason
            phase = body.get('state')
            engine_phase = phase if isinstance(phase, str) and phase in ENGINE_HEALTH_PHASES else None
            emit, summary = self._health_warnings.observe(probe)
            if emit:
                logger.warning('Engine health proxy unavailable probe=%s status=%s phase=%s engine_reason=%s elapsed_ms=%.3f summary=%s',
                               probe, status, engine_phase, engine_reason, (time.monotonic() - started) * 1000, summary,
                               extra={'event': 'engine_health_proxy_unavailable', 'scope': 'api',
                                      'reason_code': reason, 'error_type': error_type,
                                      'engine_phase': engine_phase, 'engine_reason_code': engine_reason})
        else:
            summary = self._health_warnings.recover(probe)
            if summary is not None:
                logger.info('Engine health proxy recovered probe=%s elapsed_ms=%.3f summary=%s',
                            probe, (time.monotonic() - started) * 1000, summary,
                            extra={'event': 'engine_health_proxy_recovered', 'scope': 'api',
                                   'reason_code': 'engine_probe_healthy'})
        return status, body

    async def health(self, request):
        headers = {'X-Hbot-Health-Source': 'api'}
        if self.stop.is_set():
            return web.json_response({'state': 'api_stopping'}, status=503, headers=headers)
        if request.path == '/live':
            # The parent supervises the engine independently. DB/engine loss
            # must not terminate an API loop that still serves qualified errors.
            return web.json_response({'state': self.phase}, headers=headers)
        if not self.bootstrapped:
            return web.json_response({'state': self.phase}, status=503, headers=headers)
        status, body = await self.engine_health(request.path)
        return web.json_response(body, status=status, headers=headers)

    def service_status(self):
        return dict(observed_at=time.time(), state_source='process', persisted_state_available=False,
                    phase=self.phase, reason_code='reporting_unavailable', stale=True, incidents=[])

    async def run(self):
        from hummingbot.cli import order_recovery_supervisor
        from hummingbot.cli.service import create_service_app
        from hummingbot.model.bot_state_store import BotStateStore
        from hummingbot.model.db_migration.postgres.connection import create_postgres_engine
        from hummingbot.model.db_migration.postgres.runner import bootstrap_postgres
        runner = web.AppRunner(create_service_app(self), access_log=None, shutdown_timeout=.1)
        self.client = ClientSession(timeout=ClientTimeout(total=.3))
        supervisor = None
        try:
            await runner.setup()
            await web.TCPSite(runner, '0.0.0.0', self.settings.port).start()
            while not self.stop.is_set():
                status, _ = await self.engine_health('/startup')
                if status == 200:
                    break
                try:
                    await asyncio.wait_for(self.stop.wait(), timeout=.1)
                except asyncio.TimeoutError:
                    pass
            if not self.stop.is_set():
                self.engine = create_postgres_engine(self.settings)
                # Only the engine migrates/ensures bot state. API startup is
                # read-only schema validation and never acquires ownership.
                complete = await asyncio.to_thread(bootstrap_postgres, self.engine, auto_migrate=False,
                                                   allow_missing_liquidity_checkpoint=True)
                self.store = BotStateStore(self.engine, self.settings.bot_id, checkpoint_schema_pending=not complete)
                self.bootstrapped, self.phase = True, 'api_running'
                environment = order_recovery_supervisor.supervisor_environment(self)
                if environment is not None:
                    supervisor = asyncio.create_task(order_recovery_supervisor.supervise(self, environment))
                await self.stop.wait()
        finally:
            self.phase = 'api_stopping'
            if supervisor is not None:
                supervisor.cancel()
                await asyncio.gather(supervisor, return_exceptions=True)
            await runner.cleanup()
            if self.engine is not None:
                self.engine.dispose()
            await self.client.close()
            self.closed = True


async def run_admin_service(settings, *, engine_port):
    from hummingbot.cli.api_gc import prepare_api_gc
    from hummingbot.cli.service import ShutdownDeadline
    from hummingbot.cli.service_processes import failure_exit_code, failure_reason
    from hummingbot.logger.service_logging import configure_service_logging
    stop = asyncio.Event()
    deadline = ShutdownDeadline(stop)
    deadline.install()
    host = None
    try:
        configure_service_logging()
        prepare_api_gc()
        host = AdminService(settings, engine_port=engine_port, stop=stop)
        await host.run()
        return 0
    except Exception as error:
        logging.getLogger(__name__).error('API service stopped reason=%s type=%s', failure_reason(error), type(error).__name__,
                                          extra={'event': 'api_service_failed', 'reason_code': failure_reason(error),
                                                 'error_type': type(error).__name__})
        return failure_exit_code(error)
    finally:
        deadline.request()
        if host is None or host.closed:
            deadline.close()
        else:
            # Keep a failed cleanup from hanging asyncio's executor shutdown or
            # leaving a child alive with a healthy-looking API process.
            os._exit(1)
