import asyncio
import math
import time
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from hummingbot.connector.derivative.okx_perpetual import (
    okx_perpetual_constants as CONSTANTS,
    okx_perpetual_utils as utils,
    okx_perpetual_web_utils as web_utils,
)
from hummingbot.connector.exchange.okx.okx_public_subscriptions import OkxPublicSubscriptions
from hummingbot.connector.okx_account_observations import optional_decimal
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.funding_info import FundingInfo, FundingInfoUpdate
from hummingbot.core.data_type.order_book import OrderBookMessage
from hummingbot.core.data_type.order_book_message import OrderBookMessageType
from hummingbot.core.data_type.perpetual_api_order_book_data_source import PerpetualAPIOrderBookDataSource
from hummingbot.core.utils.tracking_nonce import NonceCreator
from hummingbot.core.web_assistant.connections.data_types import RESTMethod
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory
from hummingbot.core.web_assistant.ws_assistant import WSAssistant

if TYPE_CHECKING:
    from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative


class OkxPerpetualAPIOrderBookDataSource(OkxPublicSubscriptions, PerpetualAPIOrderBookDataSource):
    _FUNDING_PRICE_MAX_AGE_MS = 15_000
    _FUNDING_RATE_MAX_AGE_MS = 120_000
    _PAIR_CHANNELS = (
        CONSTANTS.WS_TRADES_CHANNEL,
        CONSTANTS.WS_ORDER_BOOK_400_DEPTH_100_MS_EVENTS_CHANNEL,
        CONSTANTS.WS_FUNDING_INFO_CHANNEL,
        CONSTANTS.WS_MARK_PRICE_CHANNEL,
        CONSTANTS.WS_INDEX_TICKERS_CHANNEL,
    )

    def __init__(
        self,
        trading_pairs: List[str],
        connector: 'OkxPerpetualDerivative',
        api_factory: WebAssistantsFactory,
        domain: str = CONSTANTS.DEFAULT_DOMAIN
    ):
        super().__init__(trading_pairs)
        self._connector = connector
        self._api_factory = api_factory
        self._domain = domain
        self._nonce_provider = NonceCreator.for_microseconds()
        self._mark_price_observations = {}
        self._funding_observations = {}
        self._pending_funding_updates = {}
        self._funding_messages_ready = asyncio.Event()
        self._trading_rules = {}

    # 1 - Order Book Snapshot REST
    async def _order_book_snapshot(self, trading_pair: str) -> OrderBookMessage:
        await self._set_trading_rules()
        ex_trading_pair = await self._connector.exchange_symbol_associated_to_pair(trading_pair)
        ct_val = self._trading_rules[ex_trading_pair]
        snapshot_response: Dict[str, Any] = await self._request_order_book_snapshot(trading_pair)
        snapshot_data: Dict[str, Any] = snapshot_response['data'][0]
        snapshot_timestamp: float = int(snapshot_data["ts"])
        update_id: int = int(snapshot_timestamp)

        order_book_message_content = {
            "trading_pair": trading_pair,
            "update_id": update_id,
            "bids": [(bid[0], str(float(bid[1]) * ct_val)) for bid in snapshot_data["bids"]],
            "asks": [(ask[0], str(float(ask[1]) * ct_val)) for ask in snapshot_data["asks"]],
        }
        snapshot_msg: OrderBookMessage = OrderBookMessage(
            OrderBookMessageType.SNAPSHOT,
            order_book_message_content,
            snapshot_timestamp)

        return snapshot_msg

    async def _request_order_book_snapshot(self, trading_pair: str) -> Dict[str, Any]:
        params = {
            "instId": await self._connector.exchange_symbol_associated_to_pair(trading_pair=trading_pair),
            "sz": "400"
        }

        rest_assistant = await self._api_factory.get_rest_assistant()
        endpoint = CONSTANTS.REST_ORDER_BOOK[CONSTANTS.ENDPOINT]
        url = web_utils.get_rest_url_for_endpoint(endpoint=endpoint, domain=self._domain)
        limit_id = web_utils.get_rest_api_limit_id_for_endpoint(
            method=CONSTANTS.REST_ORDER_BOOK[CONSTANTS.METHOD],
            endpoint=endpoint)
        data = await rest_assistant.execute_request(
            url=url,
            throttler_limit_id=limit_id,
            params=params,
            method=RESTMethod.GET,
        )

        return data

    async def _set_trading_rules(self) -> Dict[str, Any]:
        if not bool(self._trading_rules):
            resp = await self._request_trading_rules_info()
            for rule in resp["data"]:
                if not utils.is_exchange_information_valid(rule):
                    continue
                try:
                    contract_value = float(rule.get("ctVal"))
                except (TypeError, ValueError):
                    continue
                if contract_value > 0 and math.isfinite(contract_value):
                    self._trading_rules[rule["instId"]] = contract_value
        return self._trading_rules

    async def _request_trading_rules_info(self) -> Dict[str, Any]:
        params = {
            "instType": "SWAP"
        }
        rest_assistant = await self._api_factory.get_rest_assistant()
        endpoint = CONSTANTS.REST_GET_INSTRUMENTS[CONSTANTS.ENDPOINT]
        url = web_utils.get_rest_url_for_endpoint(endpoint=endpoint, domain=self._domain)
        limit_id = web_utils.get_rest_api_limit_id_for_endpoint(
            method=CONSTANTS.REST_GET_INSTRUMENTS[CONSTANTS.METHOD],
            endpoint=endpoint)
        data = await rest_assistant.execute_request(
            url=url,
            throttler_limit_id=limit_id,
            method=RESTMethod.GET,
            params=params
        )
        return data

    # 2 - Get Last Traded Prices REST
    async def get_last_traded_prices(self, trading_pairs: List[str], domain: Optional[str] = None) -> Dict[str, float]:
        return await self._connector.get_last_traded_prices(trading_pairs=trading_pairs)

    # 3 - Get Funding Info REST
    async def get_funding_info(self, trading_pair: str) -> FundingInfo:
        try:
            return await self._get_rest_funding_info(trading_pair)
        except Exception:
            cached = self._recent_funding_info(trading_pair)
            if cached is None:
                raise
            return cached

    async def _get_rest_funding_info(self, trading_pair: str) -> FundingInfo:
        funding_info_response = await self._request_complete_funding_info(trading_pair)
        index_data, mark_data, funding_data = (response["data"][0] for response in funding_info_response)
        index = FundingInfoUpdate(trading_pair, index_price=Decimal(str(index_data["idxPx"])))
        # The current rate settles at fundingTime. nextFundingTime is the following period.
        funding = FundingInfoUpdate(trading_pair, next_funding_utc_timestamp=int(funding_data["fundingTime"]) // 1_000,
                                    rate=Decimal(str(funding_data["fundingRate"])))
        index_at = self._venue_timestamp(index_data.get("ts"))
        funding_at = self._venue_timestamp(funding_data.get("ts"))
        mark_price = optional_decimal(mark_data.get("markPx"))
        mark_at = self._venue_timestamp(mark_data.get("ts"))
        valid_mark = mark_price is not None and mark_price > 0
        observation = self.mark_price_observation(trading_pair)
        if observation is not None and (not valid_mark or mark_at is None or observation[1] > mark_at):
            mark_price, mark_at = observation
        elif not valid_mark:
            raise ValueError("Invalid OKX mark price in REST funding snapshot")
        if trading_pair in self._trading_pairs:
            index_at, index = self._merge_funding_seed(index, CONSTANTS.WS_INDEX_TICKERS_CHANNEL, index_at)
            funding_at, funding = self._merge_funding_seed(funding, CONSTANTS.WS_FUNDING_INFO_CHANNEL, funding_at)
        return self._funding_info_from_observations(trading_pair, (index_at, index), (mark_price, mark_at), (funding_at, funding))

    def _recent_funding_info(self, trading_pair: str) -> Optional[FundingInfo]:
        observations = self._funding_observations.get(trading_pair, {})
        index = observations.get(CONSTANTS.WS_INDEX_TICKERS_CHANNEL)
        funding = observations.get(CONSTANTS.WS_FUNDING_INFO_CHANNEL)
        mark = self.mark_price_observation(trading_pair)
        if index is None or mark is None or funding is None:
            return None
        now_ms = time.time_ns() // 1_000_000
        if (not 0 <= now_ms - index[0] <= self._FUNDING_PRICE_MAX_AGE_MS
                or not 0 <= now_ms - mark[1] <= self._FUNDING_PRICE_MAX_AGE_MS
                or not 0 <= now_ms - funding[0] <= self._FUNDING_RATE_MAX_AGE_MS
                or funding[1].next_funding_utc_timestamp * 1_000 <= now_ms):
            return None
        return self._funding_info_from_observations(trading_pair, index, mark, funding)

    @staticmethod
    def _funding_info_from_observations(trading_pair, index_observation, mark_observation, rate_observation) -> FundingInfo:
        index_at, index = index_observation
        mark_price, mark_at = mark_observation
        funding_at, funding = rate_observation
        return FundingInfo(
            trading_pair=trading_pair,
            index_price=index.index_price,
            mark_price=mark_price,
            next_funding_utc_timestamp=funding.next_funding_utc_timestamp,
            rate=funding.rate,
            field_timestamps={
                field: stamp for field, stamp in (
                    ("index_price", index_at), ("mark_price", mark_at), ("rate", funding_at),
                    ("next_funding_utc_timestamp", funding_at),
                ) if stamp is not None
            },
        )

    def _merge_funding_seed(self, seed, channel, timestamp_ms):
        trading_pair = seed.trading_pair
        observations = self._funding_observations.setdefault(trading_pair, {})
        previous = observations.get(channel)
        valid = ((seed.index_price.is_finite() and seed.index_price > 0)
                 if seed.index_price is not None else seed.rate.is_finite() and seed.next_funding_utc_timestamp > 0)
        if previous is not None and (not valid or timestamp_ms is None or previous[0] > timestamp_ms):
            return previous
        if not valid:
            raise ValueError("Invalid OKX REST funding snapshot")
        if timestamp_ms is not None:
            observations[channel] = (timestamp_ms, seed)
            pending = self._pending_funding_updates.get(trading_pair)
            if pending is not None:
                pending.pop(channel, None)
                if not pending:
                    self._pending_funding_updates.pop(trading_pair)
        return timestamp_ms, seed

    async def _request_complete_funding_info(self, trading_pair: str):
        tasks = []
        rest_assistant = await self._api_factory.get_rest_assistant()
        inst_id = await self._connector.exchange_symbol_associated_to_pair(trading_pair=trading_pair)

        # TODO: Check what happens with index price in OKX API, only available for spot?
        params_index_price = {
            "instId": trading_pair
        }
        endpoint_index_price = CONSTANTS.REST_INDEX_TICKERS[CONSTANTS.ENDPOINT]
        url_index_price = web_utils.get_rest_url_for_endpoint(endpoint=endpoint_index_price, domain=self._domain)
        limit_id_index_price = web_utils.get_pair_specific_limit_id(
            method=CONSTANTS.REST_INDEX_TICKERS[CONSTANTS.METHOD],
            endpoint=endpoint_index_price,
            trading_pair=trading_pair)
        tasks.append(rest_assistant.execute_request(
            url=url_index_price,
            throttler_limit_id=limit_id_index_price,
            params=params_index_price,
            method=RESTMethod.GET,
        ))

        params_mark_price = {
            "instId": inst_id,
            "instType": "SWAP",
        }
        endpoint_mark_price = CONSTANTS.REST_MARK_PRICE[CONSTANTS.ENDPOINT]
        url_mark_price = web_utils.get_rest_url_for_endpoint(endpoint=endpoint_mark_price, domain=self._domain)
        limit_id_mark_price = web_utils.get_pair_specific_limit_id(
            method=CONSTANTS.REST_MARK_PRICE[CONSTANTS.METHOD],
            endpoint=endpoint_mark_price,
            trading_pair=trading_pair
        )
        tasks.append(rest_assistant.execute_request(
            url=url_mark_price,
            throttler_limit_id=limit_id_mark_price,
            params=params_mark_price,
            method=RESTMethod.GET,
            is_auth_required=True
        ))

        params_funding_data = {
            "instId": inst_id
        }
        endpoint_funding_data = CONSTANTS.REST_FUNDING_RATE_INFO[CONSTANTS.ENDPOINT]
        url_funding_data = web_utils.get_rest_url_for_endpoint(endpoint=endpoint_funding_data, domain=self._domain)
        limit_id_funding_data = web_utils.get_pair_specific_limit_id(
            method=CONSTANTS.REST_FUNDING_RATE_INFO[CONSTANTS.METHOD],
            endpoint=endpoint_funding_data,
            trading_pair=trading_pair
        )
        tasks.append(rest_assistant.execute_request(
            url=url_funding_data,
            throttler_limit_id=limit_id_funding_data,
            params=params_funding_data,
            method=RESTMethod.GET,
        ))

        async with asyncio.timeout(CONSTANTS.FUNDING_SNAPSHOT_TIMEOUT_S):
            async with asyncio.TaskGroup() as group:
                requests = [group.create_task(request) for request in tasks]
        return [request.result() for request in requests]

    # 4 - Websocket Connection
    async def _connected_websocket_assistant(self) -> WSAssistant:
        ws: WSAssistant = await self._api_factory.get_ws_assistant()
        await ws.connect(
            ws_url=web_utils.wss_linear_public_url(self._domain),
            message_timeout=CONSTANTS.SECONDS_TO_WAIT_TO_RECEIVE_MESSAGE
        )
        return ws

    async def _subscribe_channels(self, ws: WSAssistant):
        try:
            async with self._public_subscription_start:
                symbols = [
                    await self._connector.exchange_symbol_associated_to_pair(trading_pair=trading_pair)
                    for trading_pair in tuple(self._trading_pairs)
                ]
                groups = list(zip(*(self._pair_subscription_args(symbol) for symbol in symbols)))
                await self._change_public_subscriptions(ws, "subscribe", [list(args) for args in groups])
            self.logger().info("Subscribed to public order book, trade and funding info channels...")
        except asyncio.CancelledError:
            raise
        except Exception:
            self.logger().exception("Unexpected error occurred subscribing to order book trading and delta streams...")
            raise

    async def _process_message_for_unknown_channel(self, event_message: Dict[str, Any], websocket_assistant: WSAssistant):
        arg = event_message.get("arg")
        if not event_message.get("data") or not isinstance(arg, dict):
            await super()._process_message_for_unknown_channel(event_message, websocket_assistant)
            return
        channel = arg.get("channel")
        if channel not in (CONSTANTS.WS_MARK_PRICE_CHANNEL, CONSTANTS.WS_FUNDING_INFO_CHANNEL, CONSTANTS.WS_INDEX_TICKERS_CHANNEL):
            return
        symbol = arg.get("instId")
        if not isinstance(symbol, str):
            return
        trading_pair = symbol.removesuffix("-SWAP")
        if trading_pair not in self._trading_pairs:
            return
        if channel == CONSTANTS.WS_MARK_PRICE_CHANNEL:
            # Risk checks still get fresh marks even before funding initialization completes.
            try:
                self._record_mark_price(trading_pair, symbol, event_message["data"][0])
            except (KeyError, IndexError, ValueError, TypeError, ArithmeticError):
                pass
            return
        try:
            await self._parse_funding_info_message(event_message, None)
        except (KeyError, IndexError, ValueError, TypeError, ArithmeticError):
            self.logger().warning("Invalid public OKX funding update for %s", trading_pair)

    async def listen_for_funding_info(self, output: asyncio.Queue):
        while True:
            await self._funding_messages_ready.wait()
            self._funding_messages_ready.clear()
            pending, self._pending_funding_updates = self._pending_funding_updates, {}
            for trading_pair, updates in pending.items():
                if trading_pair not in self._trading_pairs:
                    continue
                for update in updates.values():
                    output.put_nowait(update)

    # 6 - Parsers
    async def _parse_order_book_diff_message(self, raw_message: Dict[str, Any], message_queue: asyncio.Queue):
        diff_updates: Dict[str, Any] = raw_message["data"]
        await self._set_trading_rules()

        for diff_data in diff_updates:
            timestamp: float = int(diff_data["ts"])
            update_id: int = int(timestamp)
            ex_trading_pair = raw_message["arg"]["instId"]
            trading_pair = await self._connector.trading_pair_associated_to_exchange_symbol(
                symbol=ex_trading_pair)
            ct_val = self._trading_rules[ex_trading_pair]

            order_book_message_content = {
                "trading_pair": trading_pair,
                "update_id": update_id,
                "bids": [(bid[0], str(float(bid[1]) * ct_val)) for bid in diff_data["bids"]],
                "asks": [(ask[0], str(float(ask[1]) * ct_val)) for ask in diff_data["asks"]],
            }
            diff_message: OrderBookMessage = OrderBookMessage(
                OrderBookMessageType.DIFF,
                order_book_message_content,
                timestamp)

            message_queue.put_nowait(diff_message)

    async def _parse_order_book_snapshot_message(self, raw_message: Dict[str, Any], message_queue: asyncio.Queue):
        await self._set_trading_rules()
        trading_pair = await self._connector.trading_pair_associated_to_exchange_symbol(symbol=raw_message["arg"]["instId"])
        ct_val = self._trading_rules[raw_message["arg"]["instId"]]
        snapshot_data = raw_message["data"][0]
        snapshot_timestamp: float = int(snapshot_data["ts"])
        update_id: int = int(snapshot_timestamp)

        order_book_message_content = {
            "trading_pair": trading_pair,
            "update_id": update_id,
            "bids": [(bid[0], str(float(bid[1]) * ct_val)) for bid in snapshot_data["bids"]],
            "asks": [(ask[0], str(float(ask[1]) * ct_val)) for ask in snapshot_data["asks"]],
        }
        snapshot_msg: OrderBookMessage = OrderBookMessage(
            OrderBookMessageType.SNAPSHOT,
            order_book_message_content,
            snapshot_timestamp)

        message_queue.put_nowait(snapshot_msg)

    async def _parse_trade_message(self, raw_message: Dict[str, Any], message_queue: asyncio.Queue):
        trade_updates = raw_message["data"]

        for trade_data in trade_updates:
            trading_pair = await self._connector.trading_pair_associated_to_exchange_symbol(symbol=trade_data["instId"])
            message_content = {
                "trade_id": trade_data["tradeId"],
                "trading_pair": trading_pair,
                "trade_type": float(TradeType.BUY.value) if trade_data["side"] == "buy" else float(
                    TradeType.SELL.value),
                "amount": trade_data["sz"],
                "price": trade_data["px"]
            }
            trade_message: Optional[OrderBookMessage] = OrderBookMessage(
                message_type=OrderBookMessageType.TRADE,
                content=message_content,
                timestamp=(int(trade_data["ts"])))

            message_queue.put_nowait(trade_message)

    async def _parse_funding_info_message(self, raw_message: Dict[str, Any], message_queue: Optional[asyncio.Queue]):
        arg = raw_message["arg"]
        trading_pair = arg["instId"].removesuffix("-SWAP")
        channel = arg["channel"]
        data = raw_message["data"][0]
        timestamp_ms = self._venue_timestamp(data.get("ts"))
        if timestamp_ms is None or data.get("instId", arg["instId"]) != arg["instId"]:
            raise ValueError("Invalid funding update timestamp or instrument")
        observations = self._funding_observations.setdefault(trading_pair, {})
        previous = observations.get(channel)
        if previous is not None and timestamp_ms < previous[0]:
            return

        update = FundingInfoUpdate(trading_pair=trading_pair)
        if channel == CONSTANTS.WS_INDEX_TICKERS_CHANNEL:
            price = Decimal(str(data["idxPx"]))
            if not price.is_finite() or price <= 0:
                raise ValueError("Invalid index price")
            update.index_price = price
            update.field_timestamps = {"index_price": timestamp_ms}
        else:
            rate = Decimal(str(data["fundingRate"]))
            settlement_ms = int(data["fundingTime"])
            if not rate.is_finite() or not 0 < settlement_ms < 10 ** 16:
                raise ValueError("Invalid funding rate or timestamp")
            update.next_funding_utc_timestamp, update.rate = settlement_ms // 1_000, rate
            update.field_timestamps = {"rate": timestamp_ms, "next_funding_utc_timestamp": timestamp_ms}
        observations[channel] = (timestamp_ms, update)
        if message_queue is not None:
            message_queue.put_nowait(update)
        else:
            self._queue_funding_update(channel, update)

    def _queue_funding_update(self, channel: str, update: FundingInfoUpdate):
        # Keep one validated update per channel and pair until the consumer is ready.
        self._pending_funding_updates.setdefault(update.trading_pair, {})[channel] = update
        self._funding_messages_ready.set()

    def _record_mark_price(self, trading_pair, symbol, mark_price_data):
        price = Decimal(str(mark_price_data["markPx"]))
        timestamp_ms = self._venue_timestamp(mark_price_data.get("ts"))
        if mark_price_data.get("instId") == symbol and timestamp_ms is not None and price.is_finite() and price > 0:
            previous = self._mark_price_observations.get(trading_pair)
            if previous is None or timestamp_ms >= previous[1]:
                self._mark_price_observations[trading_pair] = (price, timestamp_ms)
                self._queue_funding_update(CONSTANTS.WS_MARK_PRICE_CHANNEL, FundingInfoUpdate(
                    trading_pair, mark_price=price, field_timestamps={"mark_price": timestamp_ms},
                ))

    @staticmethod
    def _venue_timestamp(stamp):
        if isinstance(stamp, str) and stamp.isascii() and stamp.isdecimal() and len(stamp) <= 16:
            timestamp_ms = int(stamp)
            if 0 < timestamp_ms <= time.time_ns() // 1_000_000 + 1_000:
                return timestamp_ms
        return None

    def mark_price_observation(self, trading_pair):
        return self._mark_price_observations.get(trading_pair)

    def remove_trading_pair(self, trading_pair):
        super().remove_trading_pair(trading_pair)
        self._pending_funding_updates.pop(trading_pair, None)
        self._funding_observations.pop(trading_pair, None)
        self._mark_price_observations.pop(trading_pair, None)

    def _channel_originating_message(self, event_message: Dict[str, Any]) -> str:
        channel = ""
        if "data" in event_message:
            event_channel = event_message["arg"]["channel"]
            if event_channel == CONSTANTS.WS_TRADES_CHANNEL:
                channel = self._trade_messages_queue_key
            elif (event_channel == CONSTANTS.WS_ORDER_BOOK_400_DEPTH_100_MS_EVENTS_CHANNEL
                  and event_message["action"] == "update"):
                channel = self._diff_messages_queue_key
            elif (event_channel == CONSTANTS.WS_ORDER_BOOK_400_DEPTH_100_MS_EVENTS_CHANNEL
                  and event_message["action"] == "snapshot"):
                channel = self._snapshot_messages_queue_key
        return channel

    def _pair_subscription_args(self, symbol):
        return [{"channel": channel, "instId": symbol.removesuffix("-SWAP") if channel == CONSTANTS.WS_INDEX_TICKERS_CHANNEL else symbol}
                for channel in self._PAIR_CHANNELS]

    async def subscribe_to_trading_pair(self, trading_pair: str) -> bool:
        """
        Subscribes to order book, trade, and funding info channels for a single trading pair
        on the existing WebSocket connection.

        :param trading_pair: the trading pair to subscribe to
        :return: True if subscription was successful, False otherwise
        """
        async with self._public_subscription_start:
            ws = self._ws_assistant
        if ws is None:
            self.logger().warning(
                f"Cannot subscribe to {trading_pair}: WebSocket not connected"
            )
            return False

        attempted = asyncio.Event()
        try:
            ex_trading_pair = await self._connector.exchange_symbol_associated_to_pair(trading_pair=trading_pair)

            args = self._pair_subscription_args(ex_trading_pair)
            await self._change_public_subscriptions(ws, "subscribe", [[arg] for arg in args], mark_attempted=attempted.set)

            if ws is not self._ws_assistant or asyncio.current_task().cancelling():
                return False
            self.add_trading_pair(trading_pair)
            self.logger().info(f"Subscribed to {trading_pair} order book, trade and funding info channels")
            return True

        except asyncio.CancelledError:
            raise
        except Exception:
            self.logger().exception(f"Error subscribing to {trading_pair}")
            return False
        finally:
            if attempted.is_set() and trading_pair not in self._trading_pairs and ws is self._ws_assistant:
                await self._unwind_public_subscription(ws, args, trading_pair)

    async def unsubscribe_from_trading_pair(self, trading_pair: str) -> bool:
        """
        Unsubscribes from order book, trade, and funding info channels for a single trading pair
        on the existing WebSocket connection.

        :param trading_pair: the trading pair to unsubscribe from
        :return: True if unsubscription was successful, False otherwise
        """
        async with self._public_subscription_start:
            ws = self._ws_assistant
        if ws is None:
            self.logger().warning(
                f"Cannot unsubscribe from {trading_pair}: WebSocket not connected"
            )
            return False

        try:
            ex_trading_pair = await self._connector.exchange_symbol_associated_to_pair(trading_pair=trading_pair)

            if not await self._unsubscribe_public_pair(ws, self._pair_subscription_args(ex_trading_pair), trading_pair):
                return False

            self.remove_trading_pair(trading_pair)
            self.logger().info(f"Unsubscribed from {trading_pair} order book, trade and funding info channels")
            return True

        except asyncio.CancelledError:
            raise
        except Exception:
            self.logger().exception(f"Error unsubscribing from {trading_pair}")
            return False
