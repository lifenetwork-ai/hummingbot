import json
from test.e2e.offline.quote_timing import summarize
from test.hummingbot.cli.test_admin_api import client
from types import SimpleNamespace

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from hummingbot.cli.admin_api import ADMIN_PERMISSIONS, ADMIN_PREFIX
from hummingbot.cli.admin_service import AdminService
from hummingbot.cli.submission_stream import INTERNAL_PATH, SubmissionStream, install_submission_stream
from hummingbot.core.engine_diagnostics import EngineDiagnostics

PATH = ADMIN_PREFIX + '/diagnostics/submissions'


def engine():
    return SimpleNamespace(settings=SimpleNamespace(engine_diagnostics_enabled=True),
                           revision='test-1', owner=SimpleNamespace(owner_uuid='owner', generation=7),
                           mm_session=SimpleNamespace(id='session'), runtime_diagnostics=EngineDiagnostics())


def submit(diagnostic):
    with diagnostic.span('order.submit', order='must-stay-hashed'):
        pass
    diagnostic._publish_submissions(diagnostic.clock(), flush=True)


def test_pages_are_bounded_replayable_and_detect_lost_history_and_engine_changes():
    host = engine()
    stream = SubmissionStream(host)
    host.runtime_diagnostics.submission_observer = stream.append
    start = stream.page('tail')['next_cursor']
    for _ in range(10):
        submit(host.runtime_diagnostics)
    first = stream.page(start)
    assert first == stream.page(start)
    assert first['has_more'] and not first['discontinuity']
    last = stream.page(first['next_cursor'])
    assert not last['has_more'] and not last['discontinuity']
    assert not stream.page(last['next_cursor'])['items']
    assert summarize(first['items'] + last['items'])['submission_batches'] == 10
    for _ in range(128):
        submit(host.runtime_diagnostics)
    assert stream.page(start)['discontinuity']
    assert not stream.page(last['next_cursor'])['discontinuity']
    assert SubmissionStream(host).page(last['next_cursor'])['discontinuity']


@pytest.mark.asyncio
async def test_demo_admin_reads_real_diagnostic_batches_through_loopback_without_database(monkeypatch):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    host = engine()
    app = web.Application()
    install_submission_stream(app, host, '127.0.0.1')
    host.runtime_diagnostics.submission_observer = host.submission_stream.append
    submit(host.runtime_diagnostics)
    assert ADMIN_PERMISSIONS['GET', PATH] == 'admin'
    async with TestServer(app) as server, ClientSession() as session:
        api = AdminService(host.settings, engine_port=server.port, stop=None)
        api.client = session
        async with client(submission_page=api.submission_page, settings=host.settings) as (http, storage):
            assert (await http.get(INTERNAL_PATH)).status == 404
            assert (await http.get(PATH, headers={'Authorization': 'Bearer invalid'})).status == 401
            for query in ('?cursor=bad', '?cursor=tail&cursor=tail', '?extra=true'):
                assert (await http.get(PATH + query)).status == 422
            response = await http.get(PATH)
            assert response.status == 200 and response.headers['Cache-Control'] == 'no-store'
            page = await response.json()
            assert not page['discontinuity'] and not page['has_more']
            record, = page['items']
            assert record['owner_generation'] == 7 and record['session_id'] == 'session'
            assert record['revision'] == 'test-1' and 'must-stay-hashed' not in json.dumps(record)
            assert summarize([record])['submission_batches'] == 1
            assert not storage.mock_calls
            monkeypatch.setenv('OKX_TRADING_ENV', 'live')
            assert (await http.get(PATH)).status == 404


@pytest.mark.parametrize('mode,enabled,bind', [('live', True, '127.0.0.1'), ('demo', False, '127.0.0.1'),
                                               ('demo', True, '0.0.0.0')])
def test_internal_route_requires_demo_diagnostics_and_private_bind(monkeypatch, mode, enabled, bind):
    monkeypatch.setenv('OKX_TRADING_ENV', mode)
    host = engine()
    host.settings.engine_diagnostics_enabled = enabled
    app = web.Application()
    install_submission_stream(app, host, bind)
    assert not list(app.router.routes())
    assert not getattr(host, 'submission_stream', None)


def test_capture_errors_leave_a_gap_without_republishing_or_exposing_credentials(monkeypatch):
    monkeypatch.setenv('ADMIN_API_PASSWORD', 'fixture-password')
    host = engine()
    stream = SubmissionStream(host)
    stream.append({'event': 'order_submission_stages', 'extra': 'fixture-password'})
    assert stream.page(None)['discontinuity'] and not stream.page(None)['items']
    start = stream.page('tail')['next_cursor']
    emitted = []
    host.runtime_diagnostics.emit = emitted.append
    host.runtime_diagnostics.submission_observer = stream.append
    host.owner.generation = None
    submit(host.runtime_diagnostics)
    assert stream.page(start)['discontinuity'] and not stream.page(start)['items']
    assert host.runtime_diagnostics.sink_errors == 1
    host.owner.generation = 8
    submit(host.runtime_diagnostics)
    assert [batch['from_sequence'] for batch in emitted] == [1, 2]
    assert stream.page(start)['items'][0]['owner_generation'] == 8


@pytest.mark.asyncio
@pytest.mark.parametrize('code', [200, 302, 503])
async def test_proxy_fails_closed_for_invalid_responses_and_never_passes_auth(monkeypatch, code):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    seen = []

    async def upstream(request):
        seen.append(request.headers.get('Authorization'))
        return web.json_response({'private': 'private-diagnostic-error'}, status=code, headers={'Location': INTERNAL_PATH})

    app = web.Application()
    app.router.add_get(INTERNAL_PATH, upstream)
    async with TestServer(app) as server, ClientSession() as session:
        api = AdminService(engine().settings, engine_port=server.port, stop=None)
        api.client = session
        async with client(submission_page=api.submission_page, settings=api.settings) as (http, _):
            response = await http.get(PATH)
            assert response.status == 503 and 'private-diagnostic-error' not in await response.text()
            assert seen == [None]
