import asyncio
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from hummingbot.connector.exchange.okx import okx_constants as CONSTANTS, okx_web_utils as web_utils
from hummingbot.connector.exchange.okx.okx_public_subscriptions import OkxPublicSubscriptions
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.order_book import OrderBook
from hummingbot.core.data_type.order_book_message import OrderBookMessage, OrderBookMessageType
from hummingbot.core.data_type.order_book_tracker_data_source import OrderBookTrackerDataSource
from hummingbot.core.web_assistant.connections.data_types import RESTMethod
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory
from hummingbot.core.web_assistant.ws_assistant import WSAssistant
from hummingbot.logger import HummingbotLogger

if TYPE_CHECKING:
    from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange


class OkxSpotOrderBook(OrderBook):
    snapshot_timestamp: Optional[float] = None
    last_applied_timestamp: Optional[float] = None
    _depth_waiters: Optional[dict[asyncio.Event, float]] = None

    @contextmanager
    def wake_on_depth_after(self, stamp: float, progress: asyncio.Event):
        """Coalesce public updates while a controller is waiting for a newer book."""
        if self.last_applied_timestamp is not None and self.last_applied_timestamp > stamp:
            # The update arrived between the observation and the wait.
            progress.set()
            yield
            return
        if self._depth_waiters is None:
            self._depth_waiters = {}
        self._depth_waiters[progress] = stamp
        try:
            yield
        finally:
            del self._depth_waiters[progress]

    def _publish_timestamp(self, stamp):
        self.last_applied_timestamp = stamp
        if self._depth_waiters:
            for progress, after in self._depth_waiters.items():
                if stamp > after:
                    progress.set()

    def apply_diff_message(self, diff: OrderBookMessage):
        self.apply_diffs(diff.bids, diff.asks, diff.update_id)
        # Keep the native millisecond clock separate from the legacy seconds UID.
        self._publish_timestamp(diff.timestamp)

    def restore_from_snapshot_and_diffs(self, snapshot: OrderBookMessage, diffs: List[OrderBookMessage]):
        self.apply_snapshot(snapshot.bids, snapshot.asks, snapshot.update_id)
        self.snapshot_timestamp = snapshot.timestamp
        self._publish_timestamp(snapshot.timestamp)
        for diff in diffs:
            if diff.timestamp > snapshot.timestamp:
                self.apply_diff_message(diff)


class OkxAPIOrderBookDataSource(OkxPublicSubscriptions, OrderBookTrackerDataSource):

    _logger: Optional[HummingbotLogger] = None
    _DYNAMIC_SUBSCRIPTION_READY_TIMEOUT = 20

    def __init__(self,
                 trading_pairs: List[str],
                 connector: 'OkxExchange',
                 api_factory: WebAssistantsFactory):
        super().__init__(trading_pairs)
        self.order_book_create_function = OkxSpotOrderBook
        self._connector = connector
        self._api_factory = api_factory
        self._subscription_quota = None

    def _create_order_book_from_snapshot(self, snapshot_msg: OrderBookMessage) -> OrderBook:
        book = super()._create_order_book_from_snapshot(snapshot_msg)
        if isinstance(book, OkxSpotOrderBook):
            book.last_applied_timestamp = book.snapshot_timestamp = snapshot_msg.timestamp
        return book

    async def get_last_traded_prices(self,
                                     trading_pairs: List[str],
                                     domain: Optional[str] = None) -> Dict[str, float]:
        return await self._connector.get_last_traded_prices(trading_pairs=trading_pairs)

    async def _order_book_snapshot(self, trading_pair: str) -> OrderBookMessage:
        snapshot_response: Dict[str, Any] = await self._request_order_book_snapshot(trading_pair)
        snapshot_data: Dict[str, Any] = snapshot_response['data'][0]
        snapshot_timestamp: float = int(snapshot_data["ts"]) * 1e-3
        update_id: int = int(snapshot_timestamp)

        order_book_message_content = {
            "trading_pair": trading_pair,
            "update_id": update_id,
            "bids": [(bid[0], bid[1]) for bid in snapshot_data["bids"]],
            "asks": [(ask[0], ask[1]) for ask in snapshot_data["asks"]],
        }
        snapshot_msg: OrderBookMessage = OrderBookMessage(
            OrderBookMessageType.SNAPSHOT,
            order_book_message_content,
            snapshot_timestamp)

        return snapshot_msg

    async def _request_order_book_snapshot(self, trading_pair: str) -> Dict[str, Any]:
        """
        Retrieves a copy of the full order book from the exchange, for a particular trading pair.

        :param trading_pair: the trading pair for which the order book will be retrieved

        :return: the response from the exchange (JSON dictionary)
        """
        params = {
            "instId": await self._connector.exchange_symbol_associated_to_pair(trading_pair=trading_pair),
            "sz": "400"
        }

        rest_assistant = await self._api_factory.get_rest_assistant()
        data = await rest_assistant.execute_request(
            url=web_utils.public_rest_url(
                path_url=CONSTANTS.OKX_ORDER_BOOK_PATH,
                domain=self._connector.domain
            ),
            params=params,
            method=RESTMethod.GET,
            throttler_limit_id=CONSTANTS.OKX_ORDER_BOOK_PATH,
        )

        return data

    async def _parse_order_book_snapshot_message(self, raw_message: Dict[str, Any], message_queue: asyncio.Queue):
        trading_pair = await self._connector.trading_pair_associated_to_exchange_symbol(symbol=raw_message["arg"]["instId"])
        snapshot_data = raw_message["data"][0]
        snapshot_timestamp: float = int(snapshot_data["ts"]) * 1e-3
        update_id: int = int(snapshot_timestamp)

        order_book_message_content = {
            "trading_pair": trading_pair,
            "update_id": update_id,
            "bids": [(bid[0], bid[1]) for bid in snapshot_data["bids"]],
            "asks": [(ask[0], ask[1]) for ask in snapshot_data["asks"]],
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
                timestamp=(int(trade_data["ts"]) * 1e-3))

            message_queue.put_nowait(trade_message)

    async def _parse_order_book_diff_message(self, raw_message: Dict[str, Any], message_queue: asyncio.Queue):
        diff_updates: Dict[str, Any] = raw_message["data"]

        for diff_data in diff_updates:
            timestamp: float = int(diff_data["ts"]) * 1e-3
            update_id: int = int(timestamp)
            trading_pair = await self._connector.trading_pair_associated_to_exchange_symbol(
                symbol=raw_message["arg"]["instId"])

            order_book_message_content = {
                "trading_pair": trading_pair,
                "update_id": update_id,
                "bids": [(bid[0], bid[1]) for bid in diff_data["bids"]],
                "asks": [(ask[0], ask[1]) for ask in diff_data["asks"]],
            }
            diff_message: OrderBookMessage = OrderBookMessage(
                OrderBookMessageType.DIFF,
                order_book_message_content,
                timestamp)

            message_queue.put_nowait(diff_message)

    async def _subscribe_channels(self, ws: WSAssistant):
        try:
            async with self._public_subscription_start:
                groups = []
                for trading_pair in tuple(self._trading_pairs):
                    symbol = await self._connector.exchange_symbol_associated_to_pair(trading_pair=trading_pair)
                    groups.extend([arg] for arg in self._pair_subscription_args(symbol))
                await self._change_public_subscriptions(ws, "subscribe", groups)

            self.logger().info("Subscribed to public order book and trade channels...")
        except asyncio.CancelledError:
            raise
        except Exception:
            self.logger().exception("Unexpected error occurred subscribing to order book trading and delta streams...")
            raise

    def _channel_originating_message(self, event_message: Dict[str, Any]) -> str:
        channel = ""
        if "data" in event_message:
            event_channel = event_message["arg"]["channel"]
            if event_channel == CONSTANTS.OKX_WS_PUBLIC_TRADES_CHANNEL:
                channel = self._trade_messages_queue_key
            elif event_channel == CONSTANTS.OKX_WS_PUBLIC_BOOKS_CHANNEL and event_message["action"] == "update":
                channel = self._diff_messages_queue_key
            elif event_channel == CONSTANTS.OKX_WS_PUBLIC_BOOKS_CHANNEL and event_message["action"] == "snapshot":
                channel = self._snapshot_messages_queue_key

        return channel

    async def _connected_websocket_assistant(self) -> WSAssistant:
        ws: WSAssistant = await self._api_factory.get_ws_assistant()
        async with self._api_factory.throttler.execute_task(limit_id=CONSTANTS.WS_CONNECTION_LIMIT_ID):
            await ws.connect(
                ws_url=self._connector.okx_environment.websocket_url("public"),
                message_timeout=CONSTANTS.SECONDS_TO_WAIT_TO_RECEIVE_MESSAGE)
        return ws

    async def wait_for_subscriptions(self):
        while not self._subscriptions_ready.is_set():
            await self._subscriptions_ready.wait()

    @staticmethod
    def _pair_subscription_args(symbol):
        return [{"channel": channel, "instId": symbol} for channel in ("trades", "books")]

    async def _send_public_subscription_request(self, ws, payload, mark_attempted):
        if ws is not self._ws_assistant:
            raise ConnectionError("OKX public WebSocket changed before checking the subscription limit")
        quota = self._subscription_quota
        if quota is None or quota[0] is not ws:
            quota = self._subscription_quota = (ws, web_utils.create_websocket_subscription_throttler())
        async with quota[1].execute_task(limit_id=CONSTANTS.WS_SUBSCRIPTION_LIMIT_ID):
            if ws is not self._ws_assistant:
                raise ConnectionError("OKX public WebSocket changed while waiting for the subscription limit")
            await super()._send_public_subscription_request(ws, payload, mark_attempted)

    async def subscribe_to_trading_pair(self, trading_pair: str) -> bool:
        """
        Subscribes to order book and trade channels for a single trading pair
        on the existing WebSocket connection.

        :param trading_pair: the trading pair to subscribe to
        :return: True if subscription was successful, False otherwise
        """
        try:
            async with asyncio.timeout(self._DYNAMIC_SUBSCRIPTION_READY_TIMEOUT):
                await self.wait_for_subscriptions()
        except asyncio.TimeoutError:
            self.logger().warning(
                f"Cannot subscribe to {trading_pair}: WebSocket not connected"
            )
            return False

        ws = self._ws_assistant
        attempted = asyncio.Event()
        try:
            symbol = await self._connector.exchange_symbol_associated_to_pair(trading_pair=trading_pair)
            args = self._pair_subscription_args(symbol)
            # Keep the two channels under one quota entry and confirmation group.
            await self._change_public_subscriptions(ws, "subscribe", [args], mark_attempted=attempted.set)
            if ws is not self._ws_assistant or not self._subscriptions_ready.is_set():
                return False

            self.add_trading_pair(trading_pair)
            self.logger().info(f"Subscribed to {trading_pair} order book and trade channels")
            return True

        except asyncio.CancelledError:
            raise
        except Exception:
            self.logger().exception(f"Error subscribing to {trading_pair}")
            return False
        finally:
            if (attempted.is_set() and trading_pair not in self._trading_pairs and ws is self._ws_assistant
                    and self._subscriptions_ready.is_set()):
                await self._unwind_public_subscription(ws, args, trading_pair)

    async def unsubscribe_from_trading_pair(self, trading_pair: str) -> bool:
        """
        Unsubscribes from order book and trade channels for a single trading pair
        on the existing WebSocket connection.

        :param trading_pair: the trading pair to unsubscribe from
        :return: True if unsubscription was successful, False otherwise
        """
        # A reconnect may still be sending the second channel for this pair.
        async with self._public_subscription_start:
            ws = self._ws_assistant
        if ws is None:
            self.logger().warning(
                f"Cannot unsubscribe from {trading_pair}: WebSocket not connected"
            )
            return False

        try:
            symbol = await self._connector.exchange_symbol_associated_to_pair(trading_pair=trading_pair)

            if not await self._unsubscribe_public_pair(ws, self._pair_subscription_args(symbol), trading_pair):
                return False
            self.remove_trading_pair(trading_pair)
            self.logger().info(f"Unsubscribed from {trading_pair} order book and trade channels")
            return True

        except asyncio.CancelledError:
            raise
        except Exception:
            self.logger().exception(f"Error unsubscribing from {trading_pair}")
            return False
