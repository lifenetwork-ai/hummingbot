import json
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from typing import Optional
from unittest.mock import patch

import aiohttp
from aioresponses import aioresponses

from hummingbot.core.api_throttler.async_throttler import AsyncThrottler
from hummingbot.core.api_throttler.data_types import RateLimit
from hummingbot.core.web_assistant.auth import AuthBase
from hummingbot.core.web_assistant.connections.data_types import RESTMethod, RESTRequest, RESTResponse, WSRequest
from hummingbot.core.web_assistant.connections.rest_connection import RESTConnection
from hummingbot.core.web_assistant.rest_assistant import RESTAssistant
from hummingbot.core.web_assistant.rest_post_processors import RESTPostProcessorBase
from hummingbot.core.web_assistant.rest_pre_processors import RESTPreProcessorBase


class RESTAssistantTest(IsolatedAsyncioWrapperTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()

    @aioresponses()
    async def test_rest_assistant_call_with_pre_and_post_processing(self, mocked_api):
        url = "https://www.test.com/url"
        resp = {"one": 1}
        pre_processor_ran = False
        post_processor_ran = False
        mocked_api.get(url, body=json.dumps(resp).encode())

        class PreProcessor(RESTPreProcessorBase):
            async def pre_process(self, request: RESTRequest) -> RESTRequest:
                nonlocal pre_processor_ran
                pre_processor_ran = True
                return request

        class PostProcessor(RESTPostProcessorBase):
            async def post_process(self, response: RESTResponse) -> RESTResponse:
                nonlocal post_processor_ran
                post_processor_ran = True
                return response

        pre_processors = [PreProcessor()]
        post_processors = [PostProcessor()]
        aiohttp_client_session = aiohttp.ClientSession()
        connection = RESTConnection(aiohttp_client_session)
        assistant = RESTAssistant(
            connection=connection,
            throttler=AsyncThrottler(rate_limits=[]),
            rest_pre_processors=pre_processors,
            rest_post_processors=post_processors)
        req = RESTRequest(method=RESTMethod.GET, url=url)

        ret = await (assistant.call(req))
        ret_json = await (ret.json())

        self.assertEqual(resp, ret_json)
        self.assertTrue(pre_processor_ran)
        self.assertTrue(post_processor_ran)
        await aiohttp_client_session.close()

    @aioresponses()
    async def test_retry_after_is_available_on_rate_limited_reads(self, mocked_api):
        url = "https://www.test.com/url"
        limit = RateLimit("order-status", limit=1, time_interval=1)
        mocked_api.get(url, status=429, headers={"Retry-After": "10"}, body="rate limited")
        async with aiohttp.ClientSession() as session:
            assistant = RESTAssistant(RESTConnection(session), throttler=AsyncThrottler(rate_limits=[limit]))
            with self.assertRaisesRegex(OSError, "HTTP status is 429") as caught:
                await assistant.execute_request(url=url, throttler_limit_id="order-status")
        self.assertEqual(caught.exception.headers, {"Retry-After": "10"})

    @patch("hummingbot.core.web_assistant.connections.rest_connection.RESTConnection.call")
    async def test_rest_assistant_authenticates(self, mocked_call):
        url = "https://www.test.com/url"
        resp = {"one": 1}
        call_request: Optional[RESTRequest] = None
        auth_header = {"authenticated": True}

        async def register_request_and_return(request: RESTRequest):
            nonlocal call_request
            call_request = request
            return resp

        mocked_call.side_effect = register_request_and_return

        class AuthDummy(AuthBase):
            async def rest_authenticate(self, request: RESTRequest) -> RESTRequest:
                request.headers = auth_header
                return request

            async def ws_authenticate(self, request: WSRequest) -> WSRequest:
                pass

        aiohttp_client_session = aiohttp.ClientSession()
        connection = RESTConnection(aiohttp_client_session)
        assistant = RESTAssistant(connection, throttler=AsyncThrottler(rate_limits=[]), auth=AuthDummy())
        req = RESTRequest(method=RESTMethod.GET, url=url)
        auth_req = RESTRequest(method=RESTMethod.GET, url=url, is_auth_required=True)

        await (assistant.call(req))

        self.assertIsNotNone(call_request)
        self.assertIsNone(call_request.headers)

        await (assistant.call(auth_req))

        self.assertIsNotNone(call_request)
        self.assertIsNotNone(call_request.headers)
        self.assertEqual(call_request.headers, auth_header)
        await aiohttp_client_session.close()


class SpotSubmissionThrottleTest(IsolatedAsyncioWrapperTestCase):
    async def test_blocked_spot_orders_release_only_their_own_capacity(self):
        from unittest.mock import AsyncMock

        from hummingbot.core.api_throttler.data_types import LinkedLimitWeightPair
        from hummingbot.core.order_submission_guard import MarketDataOrderWait

        path = '/api/v5/trade/order'
        throttle = AsyncThrottler([RateLimit(path, 20, 2, linked_limits=[LinkedLimitWeightPair('pool', 2)]),
                                   RateLimit('pool', 40, 2)])
        connection = AsyncMock()
        assistant = RESTAssistant(connection, throttle)
        async with throttle.execute_task(path):
            pass
        original = list(throttle._task_logs)
        with patch('hummingbot.core.order_submission_guard.before_rest', side_effect=MarketDataOrderWait('stopping')):
            for _ in range(20):
                with self.assertRaises(MarketDataOrderWait):
                    await assistant.execute_request('https://example.invalid' + path, path, method=RESTMethod.POST,
                                                    is_auth_required=True, data={})
                self.assertEqual([id(entry) for entry in original], [id(entry) for entry in throttle._task_logs])
        connection.call.assert_not_awaited()

    async def test_spot_transport_failure_still_consumes_capacity(self):
        from unittest.mock import AsyncMock

        from hummingbot.core.order_submission_guard import SubmissionBlocked

        path = '/api/v5/trade/order'
        throttle = AsyncThrottler([RateLimit(path, 20, 2)])
        connection = AsyncMock()
        connection.call.side_effect = SubmissionBlocked('after dispatch')
        assistant = RESTAssistant(connection, throttle)
        with patch('hummingbot.core.order_submission_guard.before_rest', return_value=None):
            with self.assertRaises(SubmissionBlocked):
                await assistant.execute_request('https://example.invalid' + path, path, method=RESTMethod.POST,
                                                is_auth_required=True, data={})
        connection.call.assert_awaited_once()
        self.assertEqual(1, len(throttle._task_logs))
