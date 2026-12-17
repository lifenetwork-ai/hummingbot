import asyncio
import json
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase

import aiohttp
import pytest
from aioresponses import aioresponses

from hummingbot.core.web_assistant.connections.data_types import RESTMethod, RESTRequest, RESTResponse
from hummingbot.core.web_assistant.connections.rest_connection import RESTConnection


class RESTConnectionTest(IsolatedAsyncioWrapperTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.ev_loop = asyncio.get_event_loop()

    @aioresponses()
    async def test_rest_connection_call(self, mocked_api):
        url = "https://www.test.com/url"
        resp = {"one": 1}
        mocked_api.get(url, body=json.dumps(resp).encode())

        client_session = aiohttp.ClientSession()
        connection = RESTConnection(client_session)
        request = RESTRequest(method=RESTMethod.GET, url=url)

        ret = await (connection.call(request))

        self.assertIsInstance(ret, RESTResponse)
        self.assertEqual(url, ret.url)
        self.assertEqual(200, ret.status)

        j = await (ret.json())

        self.assertEqual(resp, j)
        await (client_session.close())


@pytest.mark.asyncio
async def test_order_connection_reuse_and_reset(caplog, monkeypatch):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from hummingbot.core.web_assistant.connections.connections_factory import ConnectionsFactory

    monkeypatch.setattr(ConnectionsFactory, '_instance', None)
    transports = []

    async def handle(request):
        transports.append(request.transport)
        if len(transports) == 4:
            request.transport.abort()
        return web.json_response({'code': '0'})

    app = web.Application()
    app.router.add_route('*', '/api/v5/trade/order', handle)
    async with TestServer(app) as server, ConnectionsFactory() as factory:
        connection = await factory.get_rest_connection()
        url = str(server.make_url('/api/v5/trade/order'))
        for method in (RESTMethod.GET, RESTMethod.POST, RESTMethod.POST):
            await (await connection.call(RESTRequest(method, url=url, is_auth_required=True))).json()
        assert transports[0] is not transports[1]
        assert transports[1] is transports[2]
        try:
            await connection.call(RESTRequest(RESTMethod.POST, url=url, is_auth_required=True))
        except aiohttp.ClientError:
            pass
        else:
            raise AssertionError('lost response was replayed')
        assert len(transports) == 4
        client = factory._order_client
    assert client.closed
    assert any(getattr(r, 'event', '') == 'okx_order_transport_error' and r.connection_reused for r in caplog.records)
