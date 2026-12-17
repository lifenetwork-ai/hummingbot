import aiohttp

from hummingbot.core.web_assistant.connections.data_types import RESTRequest, RESTResponse
from hummingbot.core.web_assistant.connections.offline_endpoint import endpoint


class RESTConnection:
    def __init__(self, aiohttp_client_session: aiohttp.ClientSession, *, order_client=None):
        self._client_session = aiohttp_client_session
        self._order_client = order_client

    async def call(self, request: RESTRequest) -> RESTResponse:
        order = request.is_okx_order_submission
        client = self._order_client() if order and self._order_client else self._client_session
        aiohttp_resp = await client.request(
            method=request.method.value,
            url=endpoint(request.url),
            params=request.params,
            data=request.data,
            headers=request.headers,
            **({'allow_redirects': False} if order else {}),
        )

        resp = await self._build_resp(aiohttp_resp)
        return resp

    @staticmethod
    async def _build_resp(aiohttp_resp: aiohttp.ClientResponse) -> RESTResponse:
        resp = RESTResponse(aiohttp_resp)
        return resp
