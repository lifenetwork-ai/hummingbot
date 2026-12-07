import asyncio
import json
import re
import time
from decimal import Decimal
from functools import partial
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from test.mock.okx_public_websocket import acknowledge_public_request
from types import SimpleNamespace
from typing import Dict, List
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlencode

from aioresponses import aioresponses
from bidict import bidict

import hummingbot.connector.derivative.okx_perpetual.okx_perpetual_web_utils as web_utils
from hummingbot.client.config.client_config_map import ClientConfigMap
from hummingbot.client.config.config_helpers import ClientConfigAdapter
from hummingbot.connector.derivative.okx_perpetual import okx_perpetual_constants as CONSTANTS
from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_api_order_book_data_source import (
    OkxPerpetualAPIOrderBookDataSource,
)
from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative
from hummingbot.connector.test_support.network_mocking_assistant import NetworkMockingAssistant
from hummingbot.core.data_type.funding_info import FundingInfo, FundingInfoUpdate
from hummingbot.core.data_type.order_book_message import OrderBookMessage, OrderBookMessageType

BASE_ASSET = "COINALPHA"
QUOTE_ASSET = "HBOT"


class OKXPerpetualAPIOrderBookDataSourceTests(IsolatedAsyncioWrapperTestCase):
    # logging.Level required to receive logs from the data source logger
    level = 0

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.base_asset = BASE_ASSET
        cls.quote_asset = QUOTE_ASSET
        cls.trading_pair = f"{BASE_ASSET}-{QUOTE_ASSET}"
        cls.ex_trading_pair = f"{BASE_ASSET}-{QUOTE_ASSET}-SWAP"
        cls.domain = "okx_perpetual"

    def setUp(self) -> None:
        super().setUp()
        self.log_records = []
        self.listening_task = None

        client_config_map = ClientConfigAdapter(ClientConfigMap())
        self.connector = OkxPerpetualDerivative(
            client_config_map,
            okx_perpetual_api_key="",
            okx_perpetual_secret_key="",
            okx_perpetual_passphrase="",
            trading_pairs=[self.trading_pair],
            trading_required=False,
            domain=self.domain,
        )
        self.data_source = OkxPerpetualAPIOrderBookDataSource(
            trading_pairs=[self.trading_pair],
            connector=self.connector,
            api_factory=self.connector._web_assistants_factory,
            domain=self.domain,
        )

        self._original_full_order_book_reset_time = self.data_source.FULL_ORDER_BOOK_RESET_DELTA_SECONDS
        self.data_source.FULL_ORDER_BOOK_RESET_DELTA_SECONDS = -1

        self.data_source.logger().setLevel(1)
        self.data_source.logger().addHandler(self)

        self.connector._set_trading_pair_symbol_map(
            bidict({f"{self.base_asset}{self.quote_asset}": self.trading_pair}))

    async def asyncSetUp(self) -> None:
        self.mocking_assistant = NetworkMockingAssistant()
        self.resume_test_event = asyncio.Event()

    def tearDown(self) -> None:
        self.listening_task and self.listening_task.cancel()
        self.data_source.FULL_ORDER_BOOK_RESET_DELTA_SECONDS = self._original_full_order_book_reset_time
        super().tearDown()

    def handle(self, record):
        self.log_records.append(record)

    def _is_logged(self, log_level: str, message: str) -> bool:
        return any(record.levelname == log_level and record.getMessage() == message
                   for record in self.log_records)

    def _create_exception_and_unlock_test_with_event(self, exception):
        self.resume_test_event.set()
        raise exception

    @staticmethod
    def get_rest_snapshot_msg() -> Dict:
        return {
            "code": "0",
            "msg": "",
            "data": [
                {
                    "asks": [
                        ["41006.8", "0.60038921", "0", "1"]
                    ],
                    "bids": [
                        ["41006.3", "0.30178218", "0", "2"]
                    ],
                    "ts": "1629966436396",
                }
            ]
        }

    def get_ws_trade_msg(self) -> Dict:
        return {
            "arg": {
                "channel": "trades",
                "instId": self.trading_pair
            },
            "data": [
                {
                    "instId": self.trading_pair,
                    "tradeId": "130639474",
                    "px": "42219.9",
                    "sz": "0.12060306",
                    "side": "buy",
                    "ts": "1630048897897"
                }
            ]
        }

    def get_ws_order_book_snapshot_msg(self) -> Dict:
        return {
            "arg": {
                "channel": "books",
                "instId": self.ex_trading_pair
            },
            "action": "snapshot",
            "data": [
                {
                    "asks": [
                        ["8476.98", "415", "0", "13"],
                        ["8477", "7", "0", "2"],
                        ["8477.34", "85", "0", "1"],
                        ["8477.56", "1", "0", "1"],
                        ["8505.84", "8", "0", "1"],
                        ["8506.37", "85", "0", "1"],
                        ["8506.49", "2", "0", "1"],
                        ["8506.96", "100", "0", "2"]
                    ],
                    "bids": [
                        ["8476.97", "256", "0", "12"],
                        ["8475.55", "101", "0", "1"],
                        ["8475.54", "100", "0", "1"],
                        ["8475.3", "1", "0", "1"],
                        ["8447.32", "6", "0", "1"],
                        ["8447.02", "246", "0", "1"],
                        ["8446.83", "24", "0", "1"],
                        ["8446", "95", "0", "3"]
                    ],
                    "ts": "1597026383085",
                    "checksum": -855196043,
                    "prevSeqId": -1,
                    "seqId": 123456
                }
            ]
        }

    def get_ws_order_book_diff_msg(self) -> Dict:
        return {
            "arg": {
                "channel": "books",
                "instId": self.ex_trading_pair
            },
            "action": "update",
            "data": [
                {
                    "asks": [
                        ["8476.98", "415", "0", "13"],
                        ["8477", "7", "0", "2"],
                        ["8477.34", "85", "0", "1"],
                    ],
                    "bids": [
                        ["8476.97", "256", "0", "12"],
                        ["8475.55", "101", "0", "1"],
                    ],
                    "ts": "1597026383085",
                    "checksum": -855196043
                }
            ]
        }

    def get_ws_funding_info_msg(self) -> Dict:
        return {
            "arg": {
                "channel": "funding-rate",
                "instId": self.ex_trading_pair
            },
            "data": [
                {
                    "fundingRate": "0.0000691810863830",
                    "fundingTime": "1706169600000",
                    "instId": self.ex_trading_pair,
                    "instType": "SWAP",
                    "maxFundingRate": "0.00375",
                    "method": "next_period",
                    "minFundingRate": "-0.00375",
                    "nextFundingRate": "0.0000188847902064",
                    "nextFundingTime": "1706198400000",
                    "settFundingRate": "-0.0000126482926462",
                    "settState": "settled",
                    "ts": "1706148300320"
                }
            ]
        }

    def get_ws_mark_price_info_msg(self) -> Dict:
        return {
            "arg": {
                "channel": "mark-price",
                "instId": self.ex_trading_pair
            },
            "data": [
                {
                    "instType": "SWAP",
                    "instId": self.ex_trading_pair,
                    "markPx": "0.1",
                    "ts": "1597026383085"
                }
            ]
        }

    def get_ws_index_price_info_msg(self) -> Dict:
        return {
            "arg": {
                "channel": "index-tickers",
                "instId": self.ex_trading_pair
            },
            "data": [
                {
                    "instId": self.ex_trading_pair,
                    "idxPx": "0.1",
                    "high24h": "0.5",
                    "low24h": "0.1",
                    "open24h": "0.1",
                    "sodUtc0": "0.1",
                    "sodUtc8": "0.1",
                    "ts": "1597026383085"
                }
            ]
        }

    def get_index_price_info_rest_msg(self):
        return {
            "code": "0",
            "msg": "",
            "data": [
                {
                    "instId": self.ex_trading_pair,
                    "idxPx": "43350",
                    "high24h": "43649.7",
                    "sodUtc0": "43444.1",
                    "open24h": "43640.8",
                    "low24h": "43261.9",
                    "sodUtc8": "43328.7",
                    "ts": "1649419644492"
                }
            ]
        }

    def get_mark_price_info_rest_msg(self):
        return {
            "code": "0",
            "msg": "",
            "data": [
                {
                    "instType": "SWAP",
                    "instId": self.ex_trading_pair,
                    "markPx": "200",
                    "ts": "1597026383085"
                }
            ]
        }

    def get_funding_info_rest_msg(self):
        return {
            "code": "0",
            "data": [
                {
                    "fundingRate": "0.0000792386885340",
                    "fundingTime": "1703088000000",
                    "instId": self.ex_trading_pair,
                    "instType": "SWAP",
                    "method": "next_period",
                    "maxFundingRate": "0.00375",
                    "minFundingRate": "-0.00375",
                    "nextFundingRate": "0.0002061194322149",
                    "nextFundingTime": "1703116800000",
                    "settFundingRate": "0.0001418433662153",
                    "settState": "settled",
                    "ts": "1703070685309"
                }
            ],
            "msg": ""
        }

    def get_last_traded_prices_rest_msg(self):
        return {
            "code": "0",
            "msg": "",
            "data": [
                {
                    "instType": "SWAP",
                    "instId": self.ex_trading_pair,
                    "last": "9999.99",
                    "lastSz": "1",
                    "askPx": "9999.99",
                    "askSz": "11",
                    "bidPx": "8888.88",
                    "bidSz": "5",
                    "open24h": "9000",
                    "high24h": "10000",
                    "low24h": "8888.88",
                    "volCcy24h": "2222",
                    "vol24h": "2222",
                    "sodUtc0": "0.1",
                    "sodUtc8": "0.1",
                    "ts": "1597026383085"
                },
                {
                    "instType": "SWAP",
                    "instId": "BTC-USD-SWAP",
                    "last": "9999.99",
                    "lastSz": "1",
                    "askPx": "9999.99",
                    "askSz": "11",
                    "bidPx": "8888.88",
                    "bidSz": "5",
                    "open24h": "9000",
                    "high24h": "10000",
                    "low24h": "8888.88",
                    "volCcy24h": "2222",
                    "vol24h": "2222",
                    "sodUtc0": "0.1",
                    "sodUtc8": "0.1",
                    "ts": "1597026383085"
                }
            ]
        }

    @property
    def trading_rules_request_mock_response(self):
        response = {
            "code": "0",
            "data": [
                {
                    "alias": "",
                    "baseCcy": "",
                    "category": "1",
                    "ctMult": "1",
                    "ctType": "linear",
                    "ctVal": "1",
                    "ctValCcy": self.base_asset,
                    "expTime": "",
                    "instFamily": "LTC-USDT",
                    "instId": self.ex_trading_pair,
                    "instType": "SWAP",
                    "lever": "50",
                    "listTime": "1611916828000",
                    "lotSz": "1",
                    "maxIcebergSz": "100000000.0000000000000000",
                    "maxLmtAmt": "20000000",
                    "maxLmtSz": "100000000",
                    "maxMktAmt": "",
                    "maxMktSz": "10000",
                    "maxStopSz": "10000",
                    "maxTriggerSz": "100000000.0000000000000000",
                    "maxTwapSz": "100000000.0000000000000000",
                    "minSz": "1",
                    "optType": "",
                    "quoteCcy": "",
                    "settleCcy": self.quote_asset,
                    "state": "live",
                    "stk": "",
                    "tickSz": "0.01",
                    "uly": self.ex_trading_pair,
                }
            ],
            "msg": ""
        }
        return response

    def configure_trading_rules_response(
            self,
            mock_api: aioresponses,
    ) -> List[str]:
        base_url = web_utils.get_rest_url_for_endpoint(endpoint=CONSTANTS.REST_GET_INSTRUMENTS[CONSTANTS.ENDPOINT],
                                                       domain=CONSTANTS.DEFAULT_DOMAIN)
        params = {
            "instType": "SWAP"
        }
        encoded_params = urlencode(params)
        full_url = f"{base_url}?{encoded_params}"
        regex_url = re.compile(f"^{full_url}".replace(".", r"\.").replace("?", r"\?") + ".*")
        response = self.trading_rules_request_mock_response
        mock_api.get(regex_url, body=json.dumps(response))
        return [base_url]

    # TODO: Check if unclosed client session should remain after test run
    async def test_snapshot_ignores_unusable_unrelated_contract_metadata(self):
        response = self.trading_rules_request_mock_response
        selected = response["data"][0]
        selected["ctVal"] = "0.01"
        for index, value in enumerate(["", None, "invalid", "NaN", "Infinity", "0", "-1"]):
            response["data"].append({**selected, "instId": f"UNRELATED{index}-USDT-SWAP", "ctVal": value})
        response["data"].append({**selected, "instId": "PREOPEN-USDT-SWAP", "state": "preopen"})
        self.data_source._request_trading_rules_info = AsyncMock(return_value=response)
        self.data_source._request_order_book_snapshot = AsyncMock(return_value=self.get_rest_snapshot_msg())

        order_book = await self.data_source.get_new_order_book(self.trading_pair)

        self.assertEqual({self.ex_trading_pair: 0.01}, self.data_source._trading_rules)
        self.assertAlmostEqual(0.30178218 * 0.01, next(order_book.bid_entries()).amount)
        self.assertAlmostEqual(0.60038921 * 0.01, next(order_book.ask_entries()).amount)
        self.assertEqual(1629966436396, order_book.snapshot_uid)

    async def test_snapshot_rejects_unusable_selected_contract_without_requesting_depth(self):
        for value in ["", None, "invalid", "NaN", "Infinity", "0", "-1"]:
            with self.subTest(contract_value=value):
                response = self.trading_rules_request_mock_response
                response["data"][0]["ctVal"] = value
                self.data_source._trading_rules.clear()
                self.data_source._request_trading_rules_info = AsyncMock(return_value=response)
                self.data_source._request_order_book_snapshot = AsyncMock(return_value=self.get_rest_snapshot_msg())

                with self.assertRaises(KeyError):
                    await self.data_source.get_new_order_book(self.trading_pair)

                self.data_source._request_order_book_snapshot.assert_not_awaited()
                self.assertFalse(self.data_source._trading_rules)

    @aioresponses()
    async def test_get_new_order_book_successful(self, mock_api):
        self.configure_trading_rules_response(mock_api)
        endpoint = CONSTANTS.REST_ORDER_BOOK[CONSTANTS.ENDPOINT]
        url = web_utils.get_rest_url_for_endpoint(endpoint, self.domain)
        regex_url = re.compile(f"^{url}".replace(".", r"\.").replace("?", r"\?"))
        resp = self.get_rest_snapshot_msg()
        mock_api.get(regex_url, body=json.dumps(resp))

        order_book = await self.data_source.get_new_order_book(self.trading_pair)

        expected_update_id = int(float(resp["data"][0]["ts"]))

        self.assertEqual(expected_update_id, order_book.snapshot_uid)
        bids = list(order_book.bid_entries())
        asks = list(order_book.ask_entries())
        self.assertEqual(1, len(bids))
        self.assertEqual(41006.3, bids[0].price)
        self.assertEqual(0.30178218, bids[0].amount)
        self.assertEqual(expected_update_id, bids[0].update_id)
        self.assertEqual(1, len(asks))
        self.assertEqual(41006.8, asks[0].price)
        self.assertEqual(0.60038921, asks[0].amount)
        self.assertEqual(expected_update_id, asks[0].update_id)

    @aioresponses()
    async def test_get_new_order_book_raises_exception(self, mock_api):
        self.configure_trading_rules_response(mock_api)
        endpoint = CONSTANTS.REST_ORDER_BOOK[CONSTANTS.ENDPOINT]
        url = web_utils.get_rest_url_for_endpoint(endpoint, self.domain)
        regex_url = re.compile(f"^{url}".replace(".", r"\.").replace("?", r"\?"))

        mock_api.get(regex_url, status=400)
        with self.assertRaises(IOError):
            await self.data_source.get_new_order_book(self.trading_pair)

    @aioresponses()
    async def test_get_last_traded_prices(self, mock_api):
        url = web_utils.get_rest_url_for_endpoint(CONSTANTS.REST_LATEST_SYMBOL_INFORMATION[CONSTANTS.ENDPOINT], self.domain)
        url_regex = re.compile(f"^{url}".replace(".", r"\.").replace("?", r"\?"))
        mock_api.get(url_regex, body=json.dumps(self.get_last_traded_prices_rest_msg()))
        last_traded_prices = await self.data_source.get_last_traded_prices([self.trading_pair])
        self.assertEqual(1, len(last_traded_prices))
        self.assertEqual(9999.99, last_traded_prices[self.trading_pair])

    @aioresponses()
    async def test_get_funding_info(self, mock_api):
        funding_endpoint = CONSTANTS.REST_FUNDING_RATE_INFO[CONSTANTS.ENDPOINT]
        funding_url = web_utils.get_rest_url_for_endpoint(funding_endpoint, self.domain)
        funding_regex_url = re.compile(f"^{funding_url}".replace(".", r"\.").replace("?", r"\?"))
        funding_info_resp = self.get_funding_info_rest_msg()
        mock_api.get(funding_regex_url, body=json.dumps(funding_info_resp))

        index_price_endpoint = CONSTANTS.REST_INDEX_TICKERS[CONSTANTS.ENDPOINT]
        index_price_url = web_utils.get_rest_url_for_endpoint(index_price_endpoint, self.domain)
        index_price_regex_url = re.compile(f"^{index_price_url}".replace(".", r"\.").replace("?", r"\?"))
        index_price_resp = self.get_index_price_info_rest_msg()
        mock_api.get(index_price_regex_url, body=json.dumps(index_price_resp))

        mark_price_endpoint = CONSTANTS.REST_MARK_PRICE[CONSTANTS.ENDPOINT]
        mark_price_url = web_utils.get_rest_url_for_endpoint(mark_price_endpoint, self.domain)
        mark_price_regex_url = re.compile(f"^{mark_price_url}".replace(".", r"\.").replace("?", r"\?"))
        mark_price_resp = self.get_mark_price_info_rest_msg()
        mock_api.get(mark_price_regex_url, body=json.dumps(mark_price_resp))

        funding_info: FundingInfo = await self.data_source.get_funding_info(self.trading_pair)

        self.assertEqual(self.trading_pair, funding_info.trading_pair)
        self.assertEqual(Decimal(index_price_resp["data"][0]["idxPx"]), funding_info.index_price)
        self.assertEqual(Decimal(mark_price_resp["data"][0]["markPx"]), funding_info.mark_price)
        self.assertEqual(int(funding_info_resp["data"][0]["fundingTime"]) // 1_000, funding_info.next_funding_utc_timestamp)
        self.assertEqual(Decimal(funding_info_resp["data"][0]["fundingRate"]), funding_info.rate)

    @patch("aiohttp.ClientSession.ws_connect", new_callable=AsyncMock)
    async def test_subscribe_channels_successful(self, ws_connect_mock):
        ws_connect_mock.return_value = self.mocking_assistant.create_websocket_mock()

        result_subscribe_trade = self.get_ws_trade_msg()
        result_subscribe_order_book_snapshot = self.get_ws_order_book_snapshot_msg()
        result_subscribe_index_price_info = self.get_ws_index_price_info_msg()
        result_subscribe_mark_price_info = self.get_ws_mark_price_info_msg()
        result_subscribe_funding_info = self.get_ws_funding_info_msg()

        self.mocking_assistant.add_websocket_aiohttp_message(
            websocket_mock=ws_connect_mock.return_value,
            message=json.dumps(result_subscribe_trade),
        )
        self.mocking_assistant.add_websocket_aiohttp_message(
            websocket_mock=ws_connect_mock.return_value,
            message=json.dumps(result_subscribe_order_book_snapshot),
        )
        self.mocking_assistant.add_websocket_aiohttp_message(
            websocket_mock=ws_connect_mock.return_value,
            message=json.dumps(result_subscribe_index_price_info),
        )
        self.mocking_assistant.add_websocket_aiohttp_message(
            websocket_mock=ws_connect_mock.return_value,
            message=json.dumps(result_subscribe_mark_price_info),
        )
        self.mocking_assistant.add_websocket_aiohttp_message(
            websocket_mock=ws_connect_mock.return_value,
            message=json.dumps(result_subscribe_funding_info),
        )

        for request_id, arg in enumerate(self.data_source._pair_subscription_args(self.ex_trading_pair), 1):
            self.mocking_assistant.add_websocket_aiohttp_message(
                websocket_mock=ws_connect_mock.return_value,
                message=json.dumps({"id": str(request_id), "event": "subscribe", "arg": arg}),
            )

        self.listening_task = self.local_event_loop.create_task(self.data_source.listen_for_subscriptions())

        await asyncio.wait_for(self.data_source._subscriptions_ready.wait(), 2)

        mark = result_subscribe_mark_price_info['data'][0]
        self.assertEqual((Decimal(mark['markPx']), int(mark['ts'])), self.data_source.mark_price_observation(self.trading_pair))
        sent_subscription_messages = self.mocking_assistant.json_messages_sent_through_websocket(
            websocket_mock=ws_connect_mock.return_value
        )

        self.assertEqual(5, len(sent_subscription_messages))

        expected_trade_subscription = {
            "id": "1",
            "op": "subscribe",
            "args": [
                {
                    "channel": "trades",
                    "instId": self.ex_trading_pair
                }
            ],
        }
        self.assertEqual(expected_trade_subscription, sent_subscription_messages[0])

        expected_order_book_subscription = {
            "id": "2",
            "op": "subscribe",
            "args": [
                {
                    "channel": "books",
                    "instId": self.ex_trading_pair
                }
            ],
        }
        self.assertEqual(expected_order_book_subscription, sent_subscription_messages[1])

        expected_funding_info_subscription = {
            "id": "3",
            "op": "subscribe",
            "args": [
                {
                    "channel": "funding-rate",
                    "instId": self.ex_trading_pair
                }
            ],
        }
        self.assertEqual(expected_funding_info_subscription, sent_subscription_messages[2])

        expected_mark_price_subscription = {
            "id": "4",
            "op": "subscribe",
            "args": [
                {
                    "channel": "mark-price",
                    "instId": self.ex_trading_pair
                }
            ],
        }
        self.assertEqual(expected_mark_price_subscription, sent_subscription_messages[3])

        expected_index_price_subscription = {
            "id": "5",
            "op": "subscribe",
            "args": [
                {
                    "channel": "index-tickers",
                    "instId": self.ex_trading_pair.removesuffix("-SWAP")
                }
            ],
        }
        self.assertEqual(expected_index_price_subscription, sent_subscription_messages[4])

        self.assertTrue(
            self._is_logged("INFO", "Subscribed to public order book, trade and funding info channels...")
        )

    async def test_subscribe_channels_raises_cancel_exception(self):
        mock_ws = AsyncMock()
        self.data_source._ws_assistant = mock_ws
        mock_ws.send.side_effect = asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            await self.data_source._subscribe_channels(mock_ws)

    async def test_subscribe_channels_raises_exception_and_logs_error(self):
        mock_ws = AsyncMock()
        self.data_source._ws_assistant = mock_ws
        mock_ws.send.side_effect = Exception("Test Error")

        with self.assertRaises(Exception):
            await self.data_source._subscribe_channels(mock_ws)

        self.assertTrue(
            self._is_logged("ERROR", "Unexpected error occurred subscribing to order book trading and delta streams...")
        )

    async def test_listen_for_trades_cancelled_when_listening(self):
        mock_queue = MagicMock()
        mock_queue.get.side_effect = asyncio.CancelledError()
        self.data_source._message_queue[self.data_source._trade_messages_queue_key] = mock_queue

        msg_queue: asyncio.Queue = asyncio.Queue()

        with self.assertRaises(asyncio.CancelledError):
            await self.data_source.listen_for_trades(self.local_event_loop, msg_queue)

    # TODO: Check if raises tests should print exceptions during test run
    async def test_listen_for_trades_logs_exception(self):
        incomplete_resp = self.get_ws_trade_msg()
        del incomplete_resp["data"][0]["tradeId"]

        mock_queue = AsyncMock()
        mock_queue.get.side_effect = [incomplete_resp, asyncio.CancelledError()]
        self.data_source._message_queue[self.data_source._trade_messages_queue_key] = mock_queue

        msg_queue: asyncio.Queue = asyncio.Queue()

        try:
            await self.data_source.listen_for_trades(self.local_event_loop, msg_queue)
        except asyncio.CancelledError:
            pass

        self.assertTrue(
            self._is_logged("ERROR", "Unexpected error when processing public trade updates from exchange"))

    async def test_listen_for_trades_successful(self):
        mock_queue = AsyncMock()
        trade_event = {
            "arg": {
                "channel": "trades",
                "instId": self.trading_pair
            },
            "data": [
                {
                    "instId": self.trading_pair,
                    "tradeId": "130639474",
                    "px": "42219.9",
                    "sz": "0.12060306",
                    "side": "buy",
                    "ts": "1630048897897"
                }
            ]
        }
        mock_queue.get.side_effect = [trade_event, asyncio.CancelledError()]
        self.data_source._message_queue[self.data_source._trade_messages_queue_key] = mock_queue

        msg_queue: asyncio.Queue = asyncio.Queue()

        self.listening_task = self.local_event_loop.create_task(
            self.data_source.listen_for_trades(self.local_event_loop, msg_queue))

        msg: OrderBookMessage = await msg_queue.get()

        self.assertEqual(OrderBookMessageType.TRADE, msg.type)
        self.assertEqual(trade_event["data"][0]["tradeId"], msg.trade_id)
        self.assertEqual(int(trade_event["data"][0]["ts"]), msg.timestamp)

    async def test_listen_for_order_book_diffs_cancelled(self):
        mock_queue = AsyncMock()
        mock_queue.get.side_effect = asyncio.CancelledError()
        self.data_source._message_queue[self.data_source._diff_messages_queue_key] = mock_queue

        msg_queue: asyncio.Queue = asyncio.Queue()

        with self.assertRaises(asyncio.CancelledError):
            await self.data_source.listen_for_order_book_diffs(self.local_event_loop, msg_queue)

    async def test_listen_for_order_book_diffs_logs_exception(self):
        incomplete_resp = {
            "arg": {
                "channel": "books",
                "instId": self.trading_pair
            },
            "action": "update",
        }

        mock_queue = AsyncMock()
        mock_queue.get.side_effect = [incomplete_resp, asyncio.CancelledError()]
        self.data_source._message_queue[self.data_source._diff_messages_queue_key] = mock_queue

        msg_queue: asyncio.Queue = asyncio.Queue()

        try:
            await self.data_source.listen_for_order_book_diffs(self.local_event_loop, msg_queue)
        except asyncio.CancelledError:
            pass

        self.assertTrue(
            self._is_logged("ERROR", "Unexpected error when processing public order book updates from exchange"))

    @aioresponses()
    async def test_listen_for_order_book_diffs_successful(self, mock_api):
        self.configure_trading_rules_response(mock_api)
        mock_queue = AsyncMock()
        diff_event = self.get_ws_order_book_diff_msg()
        mock_queue.get.side_effect = [diff_event, asyncio.CancelledError()]
        self.data_source._message_queue[self.data_source._diff_messages_queue_key] = mock_queue

        msg_queue: asyncio.Queue = asyncio.Queue()

        self.listening_task = self.local_event_loop.create_task(
            self.data_source.listen_for_order_book_diffs(self.local_event_loop, msg_queue))

        msg: OrderBookMessage = await msg_queue.get()

        self.assertEqual(OrderBookMessageType.DIFF, msg.type)
        self.assertEqual(-1, msg.trade_id)
        self.assertEqual(int(diff_event["data"][0]["ts"]), msg.timestamp)
        expected_update_id = int(int(diff_event["data"][0]["ts"]))
        self.assertEqual(expected_update_id, msg.update_id)

        bids = msg.bids
        asks = msg.asks
        self.assertEqual(2, len(bids))
        self.assertEqual(8476.97, bids[0].price)
        self.assertEqual(256, bids[0].amount)
        self.assertEqual(expected_update_id, bids[0].update_id)
        self.assertEqual(3, len(asks))
        self.assertEqual(8476.98, asks[0].price)
        self.assertEqual(415, asks[0].amount)
        self.assertEqual(expected_update_id, asks[0].update_id)

    @aioresponses()
    async def test_listen_for_order_book_snapshots_cancelled_when_fetching_snapshot(self, mock_api):
        self.configure_trading_rules_response(mock_api)
        endpoint = CONSTANTS.REST_ORDER_BOOK[CONSTANTS.ENDPOINT]
        url = web_utils.get_rest_url_for_endpoint(endpoint=endpoint, domain=self.domain)
        regex_url = re.compile(f"^{url}".replace(".", r"\.").replace("?", r"\?"))

        mock_api.get(regex_url, exception=asyncio.CancelledError)

        with self.assertRaises(asyncio.CancelledError):
            await self.data_source.listen_for_order_book_snapshots(self.local_event_loop, asyncio.Queue())

    # TODO: Check if unclosed client session should remain after test run
    @aioresponses()
    @patch("hummingbot.core.data_type.order_book_tracker_data_source.OrderBookTrackerDataSource._sleep")
    async def test_listen_for_order_book_snapshots_log_exception(self, mock_api, sleep_mock):
        msg_queue: asyncio.Queue = asyncio.Queue()
        sleep_mock.side_effect = lambda _: self._create_exception_and_unlock_test_with_event(asyncio.CancelledError())

        endpoint = CONSTANTS.REST_ORDER_BOOK[CONSTANTS.ENDPOINT]
        url = web_utils.get_rest_url_for_endpoint(endpoint=endpoint, domain=self.domain)
        regex_url = re.compile(f"^{url}".replace(".", r"\.").replace("?", r"\?"))

        mock_api.get(regex_url, exception=Exception)

        self.listening_task = self.local_event_loop.create_task(
            self.data_source.listen_for_order_book_snapshots(self.local_event_loop, msg_queue)
        )
        await self.resume_test_event.wait()

        self.assertTrue(
            self._is_logged("ERROR", f"Unexpected error fetching order book snapshot for {self.trading_pair}.")
        )

    # TODO
    @aioresponses()
    async def test_listen_for_order_book_snapshots_successful(self, mock_api):
        self.data_source._trading_rules[self.trading_pair] = 1
        self.data_source.FULL_ORDER_BOOK_RESET_DELTA_SECONDS = 1
        mock_queue = AsyncMock()
        snapshot_event = {
            "arg": {
                "channel": "books",
                "instId": self.trading_pair
            },
            "action": "snapshot",
            "data": [
                {
                    "asks": [
                        ["8476.98", "415", "0", "13"],
                        ["8477", "7", "0", "2"],
                        ["8477.34", "85", "0", "1"],
                    ],
                    "bids": [
                        ["8476.97", "256", "0", "12"],
                        ["8475.55", "101", "0", "1"],
                    ],
                    "ts": "1597026383085",
                    "checksum": -855196043
                }
            ]
        }
        mock_queue.get.side_effect = [snapshot_event, asyncio.CancelledError()]
        self.data_source._message_queue[self.data_source._snapshot_messages_queue_key] = mock_queue

        msg_queue: asyncio.Queue = asyncio.Queue()

        self.listening_task = self.local_event_loop.create_task(
            self.data_source.listen_for_order_book_snapshots(self.local_event_loop, msg_queue))

        msg: OrderBookMessage = await msg_queue.get()

        self.assertEqual(OrderBookMessageType.SNAPSHOT, msg.type)
        self.assertEqual(-1, msg.trade_id)
        self.assertEqual(int(snapshot_event["data"][0]["ts"]), msg.timestamp)
        expected_update_id = int(int(snapshot_event["data"][0]["ts"]))
        self.assertEqual(expected_update_id, msg.update_id)

        bids = msg.bids
        asks = msg.asks
        self.assertEqual(2, len(bids))
        self.assertEqual(8476.97, bids[0].price)
        self.assertEqual(256, bids[0].amount)
        self.assertEqual(expected_update_id, bids[0].update_id)
        self.assertEqual(3, len(asks))
        self.assertEqual(8476.98, asks[0].price)
        self.assertEqual(415, asks[0].amount)
        self.assertEqual(expected_update_id, asks[0].update_id)

    async def test_ws_snapshot_and_diffs_use_same_base_quantity_for_nonunit_contracts(self):
        self.connector._set_trading_pair_symbol_map(bidict({self.ex_trading_pair: self.trading_pair}))
        self.data_source._trading_rules[self.ex_trading_pair] = 0.01
        message = {"arg": {"instId": self.ex_trading_pair}, "data": [{
            "bids": [["100", "20", "0", "1"]], "asks": [["101", "30", "0", "1"]], "ts": "1700000000000"}]}
        queue = asyncio.Queue()
        await self.data_source._parse_order_book_snapshot_message(message, queue)
        snapshot = queue.get_nowait()
        await self.data_source._parse_order_book_diff_message(message, queue)
        diff = queue.get_nowait()
        self.assertEqual(0.2, snapshot.bids[0].amount)
        self.assertEqual(0.3, snapshot.asks[0].amount)
        self.assertEqual(snapshot.bids[0].amount, diff.bids[0].amount)

    async def test_public_mark_observation_ignores_older_and_invalid_frames(self):
        event = self.get_ws_mark_price_info_msg()
        stamp = time.time_ns() // 1_000_000
        event["data"][0]["ts"] = str(stamp)
        price = Decimal(event["data"][0]["markPx"])
        socket = MagicMock()

        await self.data_source._process_message_for_unknown_channel(event, socket)
        self.assertEqual((price, stamp), self.data_source.mark_price_observation(self.trading_pair))
        event["data"][0].update(markPx="999", ts=str(stamp - 1))
        await self.data_source._process_message_for_unknown_channel(event, socket)
        event["data"][0].update(markPx="NaN", ts=str(stamp + 1))
        await self.data_source._process_message_for_unknown_channel(event, socket)
        self.assertEqual((price, stamp), self.data_source.mark_price_observation(self.trading_pair))
        event["data"][0].update(markPx="0.1001", ts=str(stamp))
        await self.data_source._process_message_for_unknown_channel(event, socket)
        self.assertEqual((Decimal("0.1001"), stamp), self.data_source.mark_price_observation(self.trading_pair))

    async def test_public_funding_feed_coalesces_updates_and_keeps_pairs_separate(self):
        other_pair = "ETH-USDT"
        self.data_source.add_trading_pair(other_pair)
        funding = self.get_ws_funding_info_msg()
        other_funding = {
            "arg": {"instId": f"{other_pair}-SWAP", "channel": "funding-rate"},
            "data": [{**funding["data"][0], "instId": f"{other_pair}-SWAP", "fundingRate": "-0.001"}],
        }

        async def messages():
            yield SimpleNamespace(data=funding)
            yield SimpleNamespace(data=other_funding)
            for price in range(1, 2_001):
                yield SimpleNamespace(data={
                    "arg": {"instId": self.trading_pair, "channel": "index-tickers"},
                    "data": [{"idxPx": str(price), "ts": str(1_700_000_000_000 + price)}],
                })

        await self.data_source._process_websocket_messages(MagicMock(iter_messages=messages))

        output = asyncio.Queue()
        self.listening_task = asyncio.create_task(self.data_source.listen_for_funding_info(output))
        updates: list[FundingInfoUpdate] = [await asyncio.wait_for(output.get(), 2) for _ in range(3)]
        self.assertTrue(output.empty())
        rate, index, other_rate = updates
        self.assertEqual(self.trading_pair, rate.trading_pair)
        self.assertEqual(Decimal(funding["data"][0]["fundingRate"]), rate.rate)
        self.assertEqual(int(funding["data"][0]["fundingTime"]) // 1_000, rate.next_funding_utc_timestamp)
        self.assertEqual(self.trading_pair, index.trading_pair)
        self.assertEqual(Decimal("2000"), index.index_price)
        self.assertIsNone(index.rate)
        self.assertEqual(other_pair, other_rate.trading_pair)
        self.assertEqual(Decimal("-0.001"), other_rate.rate)
        self.assertIsNone(other_rate.index_price)
        self.data_source.remove_trading_pair(other_pair)
        self.assertNotIn(other_pair, self.data_source._funding_observations)

    async def test_funding_and_index_preserve_freshest_valid_frame(self):
        for channel, field, valid, older in (
            ("funding-rate", "rate", "0.002", "0.001"),
            ("index-tickers", "index_price", "200", "100"),
        ):
            with self.subTest(channel=channel):
                await self._assert_freshest_funding_frame(channel, field, valid, older)

    async def test_invalid_rest_mark_uses_valid_websocket_mark_or_rejects_seed(self):
        source = self.data_source
        timestamp = 1_700_000_000_000
        for mark_price in ("NaN", "0", "-1", "", None):
            with self.subTest(mark_price=mark_price):
                snapshot = [
                    {"data": [{"idxPx": "102", "ts": str(timestamp + 1)}]},
                    {"data": [{"markPx": mark_price, "ts": str(timestamp + 1)}]},
                    {"data": [{"fundingRate": "0.001", "fundingTime": str(timestamp + 3_600_000),
                               "ts": str(timestamp + 1)}]},
                ]
                with patch.object(source, "_request_complete_funding_info", return_value=snapshot):
                    source.remove_trading_pair(self.trading_pair)
                    source.add_trading_pair(self.trading_pair)
                    with self.assertRaisesRegex(ValueError, "Invalid OKX mark price"):
                        await source.get_funding_info(self.trading_pair)
                    await source._process_message_for_unknown_channel(
                        {"arg": {"channel": "mark-price", "instId": self.ex_trading_pair},
                         "data": [{"instId": self.ex_trading_pair, "markPx": "108", "ts": str(timestamp)}]},
                        None,
                    )
                    funding = await source.get_funding_info(self.trading_pair)
                    self.assertEqual(Decimal("108"), funding.mark_price)

    async def test_funding_rest_failure_requires_a_complete_fresh_cache(self):
        source = self.data_source
        timestamp = time.time_ns() // 1_000_000
        funding_frame = {"fundingRate": "0.001", "fundingTime": str(timestamp + 3_600_000)}

        async def receive(channel, instrument, fields, stamp=timestamp):
            await source._process_message_for_unknown_channel(
                {"arg": {"channel": channel, "instId": instrument},
                 "data": [{"instId": instrument, "ts": str(stamp), **fields}]},
                None,
            )

        with patch.object(source, "_request_complete_funding_info", side_effect=OSError("REST unavailable")):
            await receive("index-tickers", self.trading_pair, {"idxPx": "100"})
            await receive("funding-rate", self.ex_trading_pair, funding_frame)
            await receive("mark-price", self.ex_trading_pair, {"markPx": "101"}, timestamp - 30_000)
            with self.assertRaises(OSError):
                await source.get_funding_info(self.trading_pair)
            await receive("mark-price", self.ex_trading_pair, {"markPx": "102"})
            cached = await source.get_funding_info(self.trading_pair)
            self.assertEqual((Decimal("100"), Decimal("102"), Decimal("0.001")),
                             (cached.index_price, cached.mark_price, cached.rate))
            await receive("funding-rate", self.ex_trading_pair, {**funding_frame, "fundingTime": str(timestamp - 1)})
            with self.assertRaises(OSError):
                await source.get_funding_info(self.trading_pair)

    async def test_mark_updates_funding_info_without_a_funding_or_index_frame(self):
        timestamp = 1_700_000_000_000
        for price, stamp in (("101", timestamp - 1), ("108", timestamp), ("99", timestamp - 1),
                             ("NaN", timestamp + 1)):
            await self.data_source._process_message_for_unknown_channel(
                {"arg": {"channel": "mark-price", "instId": self.ex_trading_pair},
                 "data": [{"instId": self.ex_trading_pair, "markPx": price, "ts": str(stamp)}]},
                None,
            )
        output = asyncio.Queue()
        self.listening_task = asyncio.create_task(self.data_source.listen_for_funding_info(output))
        update = await asyncio.wait_for(output.get(), 2)
        self.assertEqual(Decimal("108"), update.mark_price)
        self.assertEqual({"mark_price": timestamp}, update.field_timestamps)
        self.assertTrue(output.empty())

    async def test_rest_funding_seed_supersedes_older_buffered_websocket_updates(self):
        source = self.data_source
        timestamp = time.time_ns() // 1_000_000
        pending = [
            ("index-tickers", self.trading_pair, {"idxPx": "100"}),
            ("funding-rate", self.ex_trading_pair, {"fundingRate": "0.001", "fundingTime": str(timestamp + 3_600_000)}),
            ("mark-price", self.ex_trading_pair, {"markPx": "101"}),
        ]

        async def websocket_event(channel, symbol, values, stamp):
            await source._process_message_for_unknown_channel(
                {"arg": {"channel": channel, "instId": symbol},
                 "data": [{"instId": symbol, "ts": str(stamp), **values}]},
                None,
            )

        for channel, symbol, values in pending:
            await websocket_event(channel, symbol, values, timestamp - 1_000)

        delayed = asyncio.Queue()
        listener = asyncio.create_task(source.listen_for_funding_info(delayed))
        try:
            queued_before_seed = [await asyncio.wait_for(delayed.get(), 2) for _ in pending]
        finally:
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)
        for channel, symbol, values in pending:
            await websocket_event(channel, symbol, values, timestamp - 500)

        seed_data = [
            {"data": [{"idxPx": "200", "ts": str(timestamp)}]},
            {"data": [{"markPx": "201", "ts": str(timestamp)}]},
            {"data": [{"fundingRate": "0.002", "fundingTime": str(timestamp + 7_200_000), "ts": str(timestamp)}]},
        ]
        with patch.object(source, "_request_complete_funding_info", return_value=seed_data):
            seed = await source.get_funding_info(self.trading_pair)
        self.assertEqual((Decimal("200"), Decimal("201"), Decimal("0.002")),
                         (seed.index_price, seed.mark_price, seed.rate))
        for update in queued_before_seed:
            seed.update(update)
        self.assertEqual((Decimal("200"), Decimal("201"), Decimal("0.002")),
                         (seed.index_price, seed.mark_price, seed.rate))

        output = asyncio.Queue()
        self.listening_task = asyncio.create_task(source.listen_for_funding_info(output))
        for channel, symbol, values in pending:
            await websocket_event(channel, symbol, values, timestamp - 1)
        seed.update(await asyncio.wait_for(output.get(), 2))
        self.assertEqual(Decimal("201"), seed.mark_price)
        self.assertTrue(output.empty())

        await websocket_event("index-tickers", self.trading_pair, {"idxPx": "202"}, timestamp + 1)
        update = await asyncio.wait_for(output.get(), 2)
        self.assertEqual(Decimal("202"), update.index_price)
        seed.update(update)
        self.assertEqual(Decimal("201"), seed.mark_price)
        self.assertEqual((Decimal("101"), timestamp - 1), source.mark_price_observation(self.trading_pair))

        with patch.object(source, "_request_complete_funding_info", return_value=seed_data):
            reseed = await source.get_funding_info(self.trading_pair)
        self.assertEqual(Decimal("202"), reseed.index_price)

    async def _assert_freshest_funding_frame(self, channel, field, valid, older):
        is_funding = channel == "funding-rate"
        symbol = self.ex_trading_pair if is_funding else self.trading_pair
        venue_field = "fundingRate" if is_funding else "idxPx"
        timestamp = 1_700_000_000_000

        def frame(value, stamp):
            return {"arg": {"instId": symbol, "channel": channel},
                    "data": [{"instId": symbol, venue_field: value, "ts": str(stamp),
                              "fundingTime": str(timestamp + 3_600_000)}]}

        socket = MagicMock()
        source = self.data_source
        for event in (
            frame(valid, timestamp), frame(older, timestamp - 1), frame("NaN", timestamp + 2),
            frame(older, time.time_ns() // 1_000_000 + 60_000),
        ):
            await source._process_message_for_unknown_channel(event, socket)

        output = asyncio.Queue()
        listener = asyncio.create_task(source.listen_for_funding_info(output))
        try:
            update = await asyncio.wait_for(output.get(), 1)
            self.assertEqual(Decimal(valid), getattr(update, field))

            await source._process_message_for_unknown_channel(frame(older, timestamp - 1), socket)
            await asyncio.sleep(0)
            self.assertTrue(output.empty())
            await source._process_message_for_unknown_channel(frame(older, timestamp + 1), socket)
            update = await asyncio.wait_for(output.get(), 1)
            self.assertEqual(Decimal(older), getattr(update, field))
        finally:
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)

    async def test_channel_originating_message_snapshot_queue(self):
        event_message = self.get_ws_order_book_snapshot_msg()
        channel_result = self.data_source._channel_originating_message(event_message)
        self.assertEqual(channel_result, self.data_source._snapshot_messages_queue_key)

    async def test_channel_originating_message_diff_queue(self):
        event_message = self.get_ws_order_book_diff_msg()
        channel_result = self.data_source._channel_originating_message(event_message)
        self.assertEqual(channel_result, self.data_source._diff_messages_queue_key)

    async def test_channel_originating_message_trade_queue(self):
        event_message = self.get_ws_trade_msg()
        channel_result = self.data_source._channel_originating_message(event_message)
        self.assertEqual(channel_result, self.data_source._trade_messages_queue_key)

    # Dynamic subscription tests for subscribe_to_trading_pair and unsubscribe_from_trading_pair

    async def test_closed_public_iterator_returns_to_reconnect_loop(self):
        async def closed_messages():
            for message in ():
                yield message

        socket = MagicMock()
        socket.iter_messages.side_effect = [closed_messages(), AssertionError("Retired socket read again")]
        await self.data_source._process_websocket_messages(socket)
        socket.iter_messages.assert_called_once()

    async def test_remove_during_public_resubscribe_leaves_only_retained_channels(self):
        removed, retained = self.trading_pair, "ETH-USDT"
        self.data_source._trading_pairs[:] = [removed, retained]
        entered, release = asyncio.Event(), asyncio.Event()
        channels = set()

        async def send(request):
            payload = request.payload
            args = {(arg["instId"], arg["channel"]) for arg in payload["args"]}
            if payload["op"] == "subscribe":
                channels.update(args)
                if not entered.is_set():
                    entered.set()
                    await release.wait()
            else:
                channels.difference_update(args)
            await acknowledge_public_request(self.data_source, socket, request)

        socket = AsyncMock()
        socket.send.side_effect = send
        self.data_source._ws_assistant = socket
        subscribing = asyncio.create_task(self.data_source._subscribe_channels(socket))
        removing = None
        try:
            await asyncio.wait_for(entered.wait(), 2)
            removing = asyncio.create_task(self.data_source.unsubscribe_from_trading_pair(removed))
            await asyncio.sleep(0)
            self.assertFalse(removing.done())
            release.set()
            await asyncio.wait_for(subscribing, 2)
            self.assertTrue(await asyncio.wait_for(removing, 2))
            self.assertEqual([retained], self.data_source._trading_pairs)
            self.assertEqual(5, len(channels))
            self.assertEqual({retained, f"{retained}-SWAP"}, {symbol for symbol, _ in channels})
        finally:
            release.set()
            if removing is not None:
                removing.cancel()
                await asyncio.gather(removing, return_exceptions=True)
            await asyncio.gather(subscribing, return_exceptions=True)

    async def test_cancelled_dynamic_subscription_unwinds_started_channels(self):
        added = "ETH-USDT"
        entered = asyncio.Event()
        channels = set()

        async def send(request):
            payload = request.payload
            args = {arg["channel"] for arg in payload["args"]}
            if payload["op"] == "subscribe":
                channels.update(args)
                entered.set()
                await asyncio.Event().wait()
            else:
                channels.difference_update(args)
            await acknowledge_public_request(self.data_source, socket, request)

        socket = AsyncMock()
        socket.send.side_effect = send
        self.data_source._ws_assistant = socket
        adding = asyncio.create_task(self.data_source.subscribe_to_trading_pair(added))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            adding.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(adding, 2)
            self.assertFalse(channels)
            self.assertNotIn(added, self.data_source._trading_pairs)
        finally:
            adding.cancel()
            await asyncio.gather(adding, return_exceptions=True)

    async def test_late_unsubscribe_on_retired_socket_preserves_configured_pair(self):
        pair = self.trading_pair
        entered, release = asyncio.Event(), asyncio.Event()

        async def send(_):
            entered.set()
            await release.wait()

        old, current = AsyncMock(), AsyncMock()
        old.send.side_effect = send
        self.data_source._ws_assistant = old
        removing = asyncio.create_task(self.data_source.unsubscribe_from_trading_pair(pair))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            self.data_source._ws_assistant = current
            release.set()
            self.assertFalse(await asyncio.wait_for(removing, 2))
            self.assertIn(pair, self.data_source._trading_pairs)
            current.send.assert_not_awaited()
        finally:
            release.set()
            await asyncio.gather(removing, return_exceptions=True)

    async def test_failed_cleanup_retires_reader_and_retries_socket_close_before_reconnecting(self):
        pair = "ETH-USDT"
        reading, old_close_failed, new_reading = (asyncio.Event() for _ in range(3))
        close_retry = asyncio.Event()

        async def initial_messages():
            reading.set()
            await asyncio.Event().wait()
            for item in ():
                yield item

        async def replacement_messages():
            new_reading.set()
            await asyncio.Event().wait()
            for item in ():
                yield item

        async def send(request):
            args = request.payload["args"]
            if any(arg["instId"] == f"{pair}-SWAP" for arg in args):
                if request.payload["op"] == "unsubscribe" or args[0]["channel"] != "trades":
                    raise OSError("partial subscription failed")
            await acknowledge_public_request(source, old, request)

        async def close_old():
            if not old_close_failed.is_set():
                old_close_failed.set()
                raise OSError("first close attempt failed")
            await close_retry.wait()

        old = MagicMock(send=AsyncMock(side_effect=send), disconnect=AsyncMock(side_effect=close_old))
        new = MagicMock(send=AsyncMock(), disconnect=AsyncMock())
        old.iter_messages.side_effect = initial_messages
        new.iter_messages.side_effect = replacement_messages
        source = self.data_source
        new.send.side_effect = partial(acknowledge_public_request, source, new)
        with (
            patch.object(source, "_connected_websocket_assistant", side_effect=[old, new]) as connect,
            patch.object(source, "_sleep", return_value=None),
        ):
            listener = asyncio.create_task(source.listen_for_subscriptions())
            try:
                await asyncio.wait_for(source._subscriptions_ready.wait(), 2)
                self.assertFalse(await asyncio.wait_for(source.subscribe_to_trading_pair(pair), 2))
                await asyncio.wait_for(old_close_failed.wait(), 2)
                self.assertFalse(source._subscriptions_ready.is_set())
                connect.assert_awaited_once()
                close_retry.set()
                await asyncio.wait_for(new_reading.wait(), 2)
                await asyncio.wait_for(source._subscriptions_ready.wait(), 2)
                self.assertEqual(2, old.disconnect.await_count)
                self.assertTrue(source._subscriptions_ready.is_set())
                self.assertNotIn(pair, source._trading_pairs)
            finally:
                close_retry.set()
                listener.cancel()
                await asyncio.gather(listener, return_exceptions=True)
                await source.wait_for_subscription_close()

    async def test_subscribe_to_trading_pair_successful(self):
        """Test successful subscription to a new trading pair."""
        new_pair = "ETH-USDT"
        ex_new_pair = "ETHUSDT"

        self.connector._set_trading_pair_symbol_map(
            bidict({f"{self.base_asset}{self.quote_asset}": self.trading_pair, ex_new_pair: new_pair})
        )

        mock_ws = AsyncMock()
        mock_ws.send.side_effect = partial(acknowledge_public_request, self.data_source, mock_ws)
        self.data_source._ws_assistant = mock_ws

        result = await self.data_source.subscribe_to_trading_pair(new_pair)

        self.assertTrue(result)
        self.assertIn(new_pair, self.data_source._trading_pairs)
        self.assertTrue(
            self._is_logged("INFO", f"Subscribed to {new_pair} order book, trade and funding info channels")
        )

    async def test_subscribe_to_trading_pair_websocket_not_connected(self):
        """Test subscription fails when WebSocket is not connected."""
        new_pair = "ETH-USDT"
        self.data_source._ws_assistant = None

        result = await self.data_source.subscribe_to_trading_pair(new_pair)

        self.assertFalse(result)
        self.assertTrue(
            self._is_logged("WARNING", f"Cannot subscribe to {new_pair}: WebSocket not connected")
        )

    async def test_subscribe_to_trading_pair_raises_cancel_exception(self):
        """Test that CancelledError is properly raised during subscription."""
        new_pair = "ETH-USDT"
        ex_new_pair = "ETHUSDT"

        self.connector._set_trading_pair_symbol_map(
            bidict({f"{self.base_asset}{self.quote_asset}": self.trading_pair, ex_new_pair: new_pair})
        )

        mock_ws = AsyncMock()
        mock_ws.send.side_effect = asyncio.CancelledError
        self.data_source._ws_assistant = mock_ws

        with self.assertRaises(asyncio.CancelledError):
            await self.data_source.subscribe_to_trading_pair(new_pair)

    async def test_subscribe_to_trading_pair_raises_exception_and_logs_error(self):
        """Test that exceptions during subscription are logged and return False."""
        new_pair = "ETH-USDT"
        ex_new_pair = "ETHUSDT"

        self.connector._set_trading_pair_symbol_map(
            bidict({f"{self.base_asset}{self.quote_asset}": self.trading_pair, ex_new_pair: new_pair})
        )

        mock_ws = AsyncMock()
        mock_ws.send.side_effect = Exception("Test Error")
        self.data_source._ws_assistant = mock_ws

        result = await self.data_source.subscribe_to_trading_pair(new_pair)

        self.assertFalse(result)

    async def test_unsubscribe_from_trading_pair_successful(self):
        """Test successful unsubscription from a trading pair."""
        self.assertIn(self.trading_pair, self.data_source._trading_pairs)

        mock_ws = AsyncMock()
        mock_ws.send.side_effect = partial(acknowledge_public_request, self.data_source, mock_ws)
        self.data_source._ws_assistant = mock_ws

        result = await self.data_source.unsubscribe_from_trading_pair(self.trading_pair)

        self.assertTrue(result)
        self.assertNotIn(self.trading_pair, self.data_source._trading_pairs)
        self.assertTrue(
            self._is_logged("INFO", f"Unsubscribed from {self.trading_pair} order book, trade and funding info channels")
        )

    async def test_unsubscribe_from_trading_pair_websocket_not_connected(self):
        """Test unsubscription fails when WebSocket is not connected."""
        self.data_source._ws_assistant = None

        result = await self.data_source.unsubscribe_from_trading_pair(self.trading_pair)

        self.assertFalse(result)
        self.assertTrue(
            self._is_logged("WARNING", f"Cannot unsubscribe from {self.trading_pair}: WebSocket not connected")
        )

    async def test_unsubscribe_from_trading_pair_raises_cancel_exception(self):
        """Test that CancelledError is properly raised during unsubscription."""
        mock_ws = AsyncMock()
        mock_ws.send.side_effect = asyncio.CancelledError
        self.data_source._ws_assistant = mock_ws

        with self.assertRaises(asyncio.CancelledError):
            await self.data_source.unsubscribe_from_trading_pair(self.trading_pair)

    async def test_unsubscribe_from_trading_pair_raises_exception_and_logs_error(self):
        """Test that exceptions during unsubscription are logged and return False."""
        mock_ws = AsyncMock()
        mock_ws.send.side_effect = Exception("Test Error")
        self.data_source._ws_assistant = mock_ws

        result = await self.data_source.unsubscribe_from_trading_pair(self.trading_pair)

        self.assertFalse(result)
