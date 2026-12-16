import asyncio
import logging
import time
from abc import ABCMeta, abstractmethod
from collections import defaultdict
from contextlib import asynccontextmanager
from typing import Any, Callable, Dict, List, Optional

from hummingbot.core.data_type.order_book import OrderBook
from hummingbot.core.data_type.order_book_message import OrderBookMessage
from hummingbot.core.web_assistant.ws_assistant import WSAssistant
from hummingbot.logger import HummingbotLogger


class OrderBookTrackerDataSource(metaclass=ABCMeta):
    FULL_ORDER_BOOK_RESET_DELTA_SECONDS = 60 * 60

    _logger: Optional[HummingbotLogger] = None

    def __init__(self, trading_pairs: List[str]):
        self._trade_messages_queue_key = "trade"
        self._diff_messages_queue_key = "order_book_diff"
        self._snapshot_messages_queue_key = "order_book_snapshot"

        self._trading_pairs: List[str] = trading_pairs
        self._order_book_create_function = lambda: OrderBook()
        self._message_queue: Dict[str, asyncio.Queue] = defaultdict(asyncio.Queue)
        self._ws_assistant: Optional[WSAssistant] = None
        self._subscriptions_ready = asyncio.Event()
        self._public_reader: Optional[asyncio.Task] = None
        self._closing_subscription: Optional[WSAssistant] = None
        self._subscription_close_task: Optional[asyncio.Task[Optional[Exception]]] = None

    @classmethod
    def logger(cls) -> HummingbotLogger:
        if cls._logger is None:
            cls._logger = logging.getLogger(HummingbotLogger.logger_name_for_class(cls))
        return cls._logger

    @property
    def order_book_create_function(self) -> Callable[[], OrderBook]:
        return self._order_book_create_function

    @order_book_create_function.setter
    def order_book_create_function(self, func: Callable[[], OrderBook]):
        self._order_book_create_function = func

    @abstractmethod
    async def get_last_traded_prices(self, trading_pairs: List[str], domain: Optional[str] = None) -> Dict[str, float]:
        """
        Return a dictionary the trading_pair as key and the current price as value for each trading pair passed as
        parameter.
        This method is required by the order book tracker, to get the last traded prices when no new public trades
        are notified by the exchange.

        :param trading_pairs: list of trading pairs to get the prices for
        :param domain: which domain we are connecting to

        :return: Dictionary of associations between token pair and its latest price
        """
        raise NotImplementedError

    async def get_new_order_book(self, trading_pair: str) -> OrderBook:
        """
        Creates a local instance of the exchange order book for a particular trading pair

        :param trading_pair: the trading pair for which the order book has to be retrieved

        :return: a local copy of the current order book in the exchange
        """
        snapshot_msg: OrderBookMessage = await self._order_book_snapshot(trading_pair=trading_pair)
        return self._create_order_book_from_snapshot(snapshot_msg)

    def _create_order_book_from_snapshot(self, snapshot_msg: OrderBookMessage) -> OrderBook:
        order_book: OrderBook = self.order_book_create_function()
        order_book.apply_snapshot(snapshot_msg.bids, snapshot_msg.asks, snapshot_msg.update_id)
        return order_book

    async def listen_for_subscriptions(self):
        """
        Connects to the trade events and order diffs websocket endpoints and listens to the messages sent by the
        exchange. Each message is stored in its own queue.
        """
        while True:
            try:
                await self.wait_for_subscription_close()
            except Exception as error:
                self.logger().warning("Could not close the previous order book WebSocket (%s). Retrying in 1 second.",
                                      type(error).__name__)
                await self._sleep(1.0)
                continue
            ws: Optional[WSAssistant] = None
            try:
                ws = await self._connected_websocket_assistant()
                self._ws_assistant = ws  # Store reference for incremental subscriptions
                await self._listen_on_connected_websocket(ws)
            except asyncio.CancelledError:
                raise
            except ConnectionError as connection_exception:
                self.logger().warning(f"The websocket connection was closed ({connection_exception})")
            except Exception:
                self._subscriptions_ready.clear()
                self.logger().exception(
                    "Unexpected error occurred when listening to order book streams. Retrying in 5 seconds...",
                )
                await self._sleep(1.0)
            finally:
                self._subscriptions_ready.clear()
                self._ws_assistant = None  # Clear reference on disconnect
                if ws is None:
                    await self._on_order_stream_interruption(websocket_assistant=None)
                else:
                    # Leave the close result for either reconnect or shutdown to consume.
                    await asyncio.shield(self._start_subscription_close(ws))

    def _start_subscription_close(self, websocket_assistant: WSAssistant) -> asyncio.Task[Optional[Exception]]:
        self._closing_subscription = websocket_assistant
        task = asyncio.create_task(self._close_subscription(websocket_assistant))
        self._subscription_close_task = task
        return task

    async def _close_subscription(self, websocket_assistant: WSAssistant) -> Optional[Exception]:
        try:
            await self._on_order_stream_interruption(websocket_assistant=websocket_assistant)
        except Exception as error:
            # Preserve both the failure and its socket past the background listener's exit.
            return error
        self._closing_subscription = None
        return None

    async def wait_for_subscription_close(self):
        task = self._subscription_close_task
        if task is None:
            if self._closing_subscription is None:
                return
            task = self._start_subscription_close(self._closing_subscription)
        try:
            error = await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.cancelled() and self._subscription_close_task is task:
                self._subscription_close_task = None
            raise
        if self._subscription_close_task is task:
            self._subscription_close_task = None
        if error is not None:
            raise error

    async def listen_for_order_book_diffs(self, ev_loop: asyncio.AbstractEventLoop, output: asyncio.Queue):
        """
        Reads the order diffs events queue. For each event creates a diff message instance and adds it to the
        output queue

        :param ev_loop: the event loop the method will run in
        :param output: a queue to add the created diff messages
        """
        message_queue = self._message_queue[self._diff_messages_queue_key]
        while True:
            try:
                diff_event = await message_queue.get()
                await self._parse_order_book_diff_message(raw_message=diff_event, message_queue=output)

            except asyncio.CancelledError:
                raise
            except Exception:
                self.logger().exception("Unexpected error when processing public order book updates from exchange")

    async def listen_for_order_book_snapshots(self, ev_loop: asyncio.AbstractEventLoop, output: asyncio.Queue):
        """
        Reads the order snapshot events queue. For each event it creates a snapshot message instance and adds it to the
        output queue.
        This method also request the full order book content from the exchange using HTTP requests if it does not
        receive events during one hour.

        :param ev_loop: the event loop the method will run in
        :param output: a queue to add the created snapshot messages
        """
        message_queue = self._message_queue[self._snapshot_messages_queue_key]
        while True:
            try:
                try:
                    snapshot_event = await asyncio.wait_for(message_queue.get(),
                                                            timeout=self.FULL_ORDER_BOOK_RESET_DELTA_SECONDS)
                    await self._parse_order_book_snapshot_message(raw_message=snapshot_event, message_queue=output)
                except asyncio.TimeoutError:
                    await self._request_order_book_snapshots(output=output)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.logger().exception("Unexpected error when processing public order book snapshots from exchange")
                await self._sleep(1.0)

    async def listen_for_trades(self, ev_loop: asyncio.AbstractEventLoop, output: asyncio.Queue):
        """
        Reads the trade events queue. For each event creates a trade message instance and adds it to the output queue

        :param ev_loop: the event loop the method will run in
        :param output: a queue to add the created trade messages
        """
        message_queue = self._message_queue[self._trade_messages_queue_key]
        while True:
            try:
                trade_event = await message_queue.get()
                await self._parse_trade_message(raw_message=trade_event, message_queue=output)

            except asyncio.CancelledError:
                raise
            except Exception:
                self.logger().exception("Unexpected error when processing public trade updates from exchange")

    async def _request_order_book_snapshots(self, output: asyncio.Queue):
        for trading_pair in self._trading_pairs:
            try:
                snapshot = await self._order_book_snapshot(trading_pair=trading_pair)
                output.put_nowait(snapshot)
            except Exception:
                self.logger().exception(f"Unexpected error fetching order book snapshot for {trading_pair}.")
                raise

    async def _parse_trade_message(self, raw_message: Dict[str, Any], message_queue: asyncio.Queue):
        """
        Create an instance of OrderBookMessage of type OrderBookMessageType.TRADE

        :param raw_message: the JSON dictionary of the public trade event
        :param message_queue: queue where the parsed messages should be stored in
        """
        raise NotImplementedError

    async def _parse_order_book_diff_message(self, raw_message: Dict[str, Any], message_queue: asyncio.Queue):
        """
        Create an instance of OrderBookMessage of type OrderBookMessageType.DIFF

        :param raw_message: the JSON dictionary of the public trade event
        :param message_queue: queue where the parsed messages should be stored in
        """
        raise NotImplementedError

    async def _parse_order_book_snapshot_message(self, raw_message: Dict[str, Any], message_queue: asyncio.Queue):
        """
        Create an instance of OrderBookMessage of type OrderBookMessageType.SNAPSHOT

        :param raw_message: the JSON dictionary of the public trade event
        :param message_queue: queue where the parsed messages should be stored in
        """
        raise NotImplementedError

    async def _order_book_snapshot(self, trading_pair: str) -> OrderBookMessage:
        raise NotImplementedError

    async def _connected_websocket_assistant(self) -> WSAssistant:
        """
        Creates an instance of WSAssistant connected to the exchange

        :return: an instance of WSAssistant connected to the exchange
        """
        raise NotImplementedError

    async def _subscribe_channels(self, ws: WSAssistant):
        """
        Subscribes to the trade events and diff orders events through the provided websocket connection.

        :param ws: the websocket assistant used to connect to the exchange
        """
        raise NotImplementedError

    def _channel_originating_message(self, event_message: Dict[str, Any]) -> str:
        """
        Identifies the channel for a particular event message. Used to find the correct queue to add the message in

        :param event_message: the event received through the websocket connection

        :return: the message channel
        """
        raise NotImplementedError

    async def _process_message_for_unknown_channel(
        self, event_message: Dict[str, Any], websocket_assistant: WSAssistant
    ):
        """
        Processes a message coming from a not identified channel.
        Does nothing by default but allows subclasses to reimplement

        :param event_message: the event received through the websocket connection
        :param websocket_assistant: the websocket connection to use to interact with the exchange
        """
        pass

    async def _process_websocket_messages(self, websocket_assistant: WSAssistant):
        async for ws_response in websocket_assistant.iter_messages():
            if ws_response.data is not None:
                await self._process_websocket_event(ws_response.data, websocket_assistant)

    async def _process_websocket_event(self, data: Dict[str, Any], websocket_assistant: WSAssistant):
        channel = self._channel_originating_message(event_message=data)
        if channel in self._get_messages_queue_keys():
            self._message_queue[channel].put_nowait(data)
        else:
            await self._process_message_for_unknown_channel(event_message=data, websocket_assistant=websocket_assistant)

    async def _listen_on_connected_websocket(self, ws: WSAssistant):
        await self._subscribe_channels(ws)
        self._subscriptions_ready.set()
        await self._process_websocket_messages(websocket_assistant=ws)

    async def _run_subscription_reader(self, read, subscribe):
        reader = self._public_reader = asyncio.create_task(read)
        try:
            await subscribe
            if not reader.done():
                self._subscriptions_ready.set()
            await reader
        except asyncio.CancelledError:
            if self._public_reader is reader or asyncio.current_task().cancelling():
                raise
        finally:
            if self._public_reader is reader:
                self._public_reader = None
            if not reader.done():
                reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

    def _retire_subscription_reader(self, ws: WSAssistant) -> bool:
        if ws is not self._ws_assistant or self._public_reader is None:
            return False
        # The listener owns the retired socket and retries closing it before reconnect.
        self._subscriptions_ready.clear()
        self._ws_assistant = None
        reader, self._public_reader = self._public_reader, None
        reader.cancel()
        return True

    def _get_messages_queue_keys(self) -> List[str]:
        return [self._snapshot_messages_queue_key, self._diff_messages_queue_key, self._trade_messages_queue_key]

    async def _on_order_stream_interruption(self, websocket_assistant: Optional[WSAssistant] = None):
        websocket_assistant and await websocket_assistant.disconnect()

    async def _sleep(self, delay):
        """
        Function added only to facilitate patching the sleep in unit tests without affecting the asyncio module
        """
        await asyncio.sleep(delay)

    def _time(self):
        return time.time()

    def add_trading_pair(self, trading_pair: str):
        """
        Adds a trading pair to the internal list of tracked pairs.

        :param trading_pair: the trading pair to add
        """
        if trading_pair not in self._trading_pairs:
            self._trading_pairs.append(trading_pair)

    def remove_trading_pair(self, trading_pair: str):
        """
        Removes a trading pair from the internal list of tracked pairs.

        :param trading_pair: the trading pair to remove
        """
        if trading_pair in self._trading_pairs:
            self._trading_pairs.remove(trading_pair)

    def _pair_sockets(self, trading_pair: str):
        return (self._ws_assistant,)

    @asynccontextmanager
    async def _pair_subscription(self, trading_pair: str):
        """Keep a dynamic multi-write subscription on its original sockets."""
        sockets = self._pair_sockets(trading_pair)
        if any(ws is None for ws in sockets):
            raise ConnectionError("Public socket disconnected before subscription")
        configured = trading_pair in self._trading_pairs
        try:
            yield sockets
            if any(original is not current for original, current in
                   zip(sockets, self._pair_sockets(trading_pair), strict=True)):
                raise ConnectionError("Public socket changed during subscription")
        except (Exception, asyncio.CancelledError):
            # Startup pairs belong to the listener, which already owns reconnect.
            # Dynamic pairs are not tracked yet. Even a cancelled write may have
            # reached the venue, so unwind the complete set before returning.
            if not configured:
                await self._rollback_pair_subscription(trading_pair, sockets)
            raise

    async def _rollback_pair_subscription(self, trading_pair, sockets):
        removed = False
        try:
            async with asyncio.timeout(5):
                removed = await self._unsubscribe_pair_channels(trading_pair, *sockets)
        except Exception:
            self.logger().warning("Failed to unwind %s channels", trading_pair, exc_info=True)
        finally:
            # A second cancellation during unsubscribe must still retire the
            # affected connections. Let cancellation propagate to the caller.
            if not removed:
                for ws in sockets:
                    try:
                        async with asyncio.timeout(5):
                            await ws.disconnect()
                    except Exception:
                        self.logger().warning("Could not close the affected public socket", exc_info=True)

    @abstractmethod
    async def subscribe_to_trading_pair(self, trading_pair: str) -> bool:
        """
        Subscribes to order book and trade channels for a single trading pair on an
        existing WebSocket connection.

        :param trading_pair: the trading pair to subscribe to
        :return: True if subscription was successful, False otherwise
        """
        raise NotImplementedError

    async def unsubscribe_from_trading_pair(self, trading_pair: str) -> bool:
        """
        Unsubscribes from order book and trade channels for a single trading pair on an
        existing WebSocket connection.

        :param trading_pair: the trading pair to unsubscribe from
        :return: True if unsubscription was successful, False otherwise
        """
        return await self._unsubscribe_pair_channels(trading_pair, *self._pair_sockets(trading_pair))

    async def _unsubscribe_pair_channels(self, trading_pair: str, *sockets: WSAssistant) -> bool:
        """Multi-channel adapters implement this for normal removal and failed additions."""
        raise NotImplementedError
