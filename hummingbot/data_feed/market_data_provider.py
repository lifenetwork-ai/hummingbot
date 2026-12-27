import asyncio
import logging
import time
from contextlib import contextmanager
from decimal import Decimal
from typing import Dict, List, Optional, Tuple

import pandas as pd

from hummingbot.client.config.config_helpers import (
    ClientConfigAdapter,
    api_keys_from_connector_config_map,
    get_connector_class,
)
from hummingbot.client.settings import AllConnectorSettings
from hummingbot.connector.connector_base import ConnectorBase
from hummingbot.connector.gateway.common_types import Chain
from hummingbot.core.data_type.common import GroupedSetDict, LazyDict, PriceType, TradeType
from hummingbot.core.data_type.order_book_query_result import OrderBookQueryResult
from hummingbot.core.data_type.order_book_tracker import OrderBookTracker
from hummingbot.core.gateway.gateway_http_client import GatewayHttpClient
from hummingbot.core.rate_oracle.rate_oracle import RateOracle
from hummingbot.core.utils.async_utils import safe_ensure_future
from hummingbot.data_feed.candles_feed.candles_factory import CandlesFactory
from hummingbot.data_feed.candles_feed.data_types import CandlesConfig
from hummingbot.logger import HummingbotLogger
from hummingbot.strategy_v2.executors.data_types import ConnectorPair


class MarketDataProvider:
    _logger: Optional[HummingbotLogger] = None

    @classmethod
    def logger(cls) -> HummingbotLogger:
        if cls._logger is None:
            cls._logger = logging.getLogger(__name__)
        return cls._logger

    def __init__(self,
                 connectors: Dict[str, ConnectorBase],
                 rates_update_interval: int = 60):
        self.candles_feeds = {}  # Stores instances of candle feeds
        self._prepared_candles = {}
        self._candle_stop_failures = []
        self._candle_users = {}
        self._owned_candles = set()
        self._optional_candles = set()
        self.connectors = connectors  # Stores instances of connectors
        self._rates_update_task = None
        self._staged_rate_sources = None
        self._stopping_tasks = set()
        self._book_recovery = None
        self._rates_update_interval = rates_update_interval
        self._rates = {}
        self._non_trading_connectors = LazyDict[str, ConnectorBase](self._create_non_trading_connector)
        self._non_trading_connectors_started: Dict[str, bool] = {}  # Track which connectors have been started
        self._non_trading_connector_starts: dict[str, tuple[ConnectorBase, str, asyncio.Task[bool]]] = {}
        self._non_trading_connector_stops = {}
        self._rates_required = GroupedSetDict[str, ConnectorPair]()
        self._reference_book_users = {}
        self._reference_book_owned = set()
        self._reference_book_locks = {}
        self._reference_release_tasks = {}
        self._reference_protected_pairs = {name: set(connector.trading_pairs or [])
                                           for name, connector in connectors.items()}
        self.conn_settings = AllConnectorSettings.get_connector_settings()

    def stop(self):
        if self._book_recovery is not None:
            self._book_recovery.stop()
        retry = [feed for feed, _ in self._candle_stop_failures]
        self._candle_stop_failures = []
        for candle_feed in (*retry, *self.candles_feeds.values(), *self._prepared_candles.values()):
            try:
                self._stop_candle(candle_feed)
            except Exception as error:
                # Preserve the failed feed for another stop attempt and let
                # the remaining public I/O drain before surfacing the error.
                self._candle_stop_failures.append((candle_feed, error))
        if self._rates_update_task:
            self._rates_update_task.cancel()
            self._retain_stopping_task(self._rates_update_task)
            self._rates_update_task = None
        self.candles_feeds.clear()
        self._prepared_candles.clear()
        self._candle_users.clear()
        self._owned_candles.clear()
        self._optional_candles.clear()
        self._rates_required.clear()
        self._stop_non_trading_connectors()
        for task in self._reference_release_tasks.values():
            task.cancel()
            self._retain_stopping_task(task)
        self._reference_release_tasks.clear()
        self._reference_book_users.clear()
        self._reference_book_owned.clear()
        self._reference_book_locks.clear()

    def _stop_non_trading_connectors(self):
        pending = {id(connector): connector for connector in self._non_trading_connectors.values()}
        starting = {}
        for connector, _, task in self._non_trading_connector_starts.values():
            pending[id(connector)] = connector
            starting[id(connector)] = task
        self._non_trading_connector_starts.clear()
        stopping = self._non_trading_connector_stops
        for identity, (connector, task) in tuple(stopping.items()):
            if task.done():
                del stopping[identity]
                if task.cancelled() or task.exception() is not None:
                    pending[identity] = connector
        for identity, connector in pending.items():
            if identity not in stopping:
                # Keep the original task result and connector for a possible retry.
                task = asyncio.create_task(self._stop_non_trading_connector(connector, starting.get(identity)))
                stopping[identity] = (connector, task)
                self._retain_stopping_task(task)
        self._non_trading_connectors.clear()
        self._non_trading_connectors_started.clear()

    @staticmethod
    async def _stop_non_trading_connector(connector, startup):
        if startup is not None and not startup.done():
            startup.cancel()
            await asyncio.gather(startup, return_exceptions=True)
        await connector.stop_network()

    def _retain_stopping_task(self, task):
        self._stopping_tasks.add(task)
        task.add_done_callback(self._stopping_tasks.discard)

    def _stop_candle(self, feed):
        task = feed.stop()
        if isinstance(task, asyncio.Task):
            self._retain_stopping_task(task)
            return task
        return None

    async def wait_closed(self):
        """Drain public-network shutdown before the strategy drops this provider."""
        while self._stopping_tasks:
            tasks = tuple(self._stopping_tasks)
            # A cancelled waiter leaves any startup rollback and socket close in progress.
            await asyncio.shield(asyncio.gather(*tasks, return_exceptions=True))
            self._stopping_tasks.difference_update(tasks)
        failure = self._candle_stop_failures[0][1] if self._candle_stop_failures else None
        for identity, (_, task) in tuple(self._non_trading_connector_stops.items()):
            error = RuntimeError("Public connector shutdown was cancelled.") if task.cancelled() else task.exception()
            if error is None:
                del self._non_trading_connector_stops[identity]
            elif failure is None:
                failure = error
        if failure is not None:
            raise failure

    def acquire_book_recovery(self, connector_name, trading_pairs, consumer, max_age):
        from hummingbot.data_feed.order_book_recovery import OrderBookRecovery
        if self._book_recovery is None:
            self._book_recovery = OrderBookRecovery(self)
        for pair in dict.fromkeys(trading_pairs):
            self._book_recovery.acquire(connector_name, pair, consumer, max_age)

    def release_book_recovery(self, consumer):
        if self._book_recovery is not None:
            self._book_recovery.release(consumer)

    @property
    def ready(self) -> bool:
        all_connectors_running = all(connector.ready for connector in self.connectors.values())
        all_candles_feeds_running = all(feed.ready for key, feed in self.candles_feeds.items() if key not in self._optional_candles)
        return all_connectors_running and all_candles_feeds_running

    def time(self):
        return time.time()

    @contextmanager
    def stage_rate_sources(self):
        """Collect subscriptions during synchronous construction without starting network tasks."""
        if self._staged_rate_sources is not None:
            raise RuntimeError("Rate sources are already being staged")
        self._staged_rate_sources = []
        try:
            yield self._staged_rate_sources
        finally:
            self._staged_rate_sources = None

    def initialize_rate_sources(self, connector_pairs: List[ConnectorPair]):
        """
        Initializes a rate source based on the given connector pair.
        :param connector_pairs: List[ConnectorPair]
        """
        if self._staged_rate_sources is not None:
            self._staged_rate_sources.extend(connector_pairs)
            return
        for connector_pair in connector_pairs:
            self._rates_required.add_or_update(connector_pair.connector_name, connector_pair)
        if not self._rates_update_task:
            self._rates_update_task = safe_ensure_future(self.update_rates_task())

    def remove_rate_sources(self, connector_pairs: List[ConnectorPair]):
        """
        Removes rate sources for the given connector pairs.
        :param connector_pairs: List[ConnectorPair]
        """
        for connector_pair in connector_pairs:
            self._rates_required.remove(connector_pair.connector_name, connector_pair)

        # Stop the rates update task if no more rates are required
        if len(self._rates_required) == 0 and self._rates_update_task:
            self._rates_update_task.cancel()
            self._rates_update_task = None

    async def update_rates_task(self):
        """
        Updates the rates for all rate sources.
        """
        try:
            while True:
                # Exit if no more rates to update
                if len(self._rates_required) == 0:
                    break

                rate_oracle = RateOracle.get_instance()

                # Separate gateway and non-gateway connectors
                gateway_tasks = []
                gateway_task_metadata = []  # Store (connector_pair, trading_pair) for each task
                non_gateway_connectors = {}

                for connector, connector_pairs in self._rates_required.items():
                    # Gateway connectors use network format: "chain-network" (e.g., "solana-mainnet-beta")
                    # Only query Gateway for connectors that start with known chain names
                    known_chains = tuple(c.chain for c in Chain)
                    is_gateway_network = connector.startswith(known_chains)

                    swap_provider = None
                    if is_gateway_network:
                        gateway_client = GatewayHttpClient.get_instance()
                        swap_provider = await gateway_client.get_default_swap_provider(connector)

                    if swap_provider:
                        # Gateway connector - get_price will auto-fetch dex/trading_type from network config
                        for connector_pair in connector_pairs:
                            try:
                                base, quote = connector_pair.trading_pair.split("-")

                                task = gateway_client.get_price(
                                    network=connector,
                                    base_asset=base,
                                    quote_asset=quote,
                                    amount=Decimal("1"),
                                    side=TradeType.SELL
                                )
                                gateway_tasks.append(task)
                                gateway_task_metadata.append((connector_pair, connector_pair.trading_pair))

                            except Exception as e:
                                self.logger().warning(f"Error preparing price request for {connector_pair.trading_pair}: {e}")
                                continue
                    else:
                        # Non-gateway connector
                        non_gateway_connectors[connector] = connector_pairs

                # Gather ALL gateway tasks at once for maximum parallelization
                if gateway_tasks:
                    try:
                        results = await asyncio.gather(*gateway_tasks, return_exceptions=True)
                        for (connector_pair, trading_pair), rate in zip(gateway_task_metadata, results):
                            if isinstance(rate, Exception):
                                self.logger().error(f"Error fetching price for {trading_pair}: {rate}")
                            elif rate and "price" in rate:
                                rate_oracle.set_price(trading_pair, Decimal(rate["price"]))
                    except Exception as e:
                        self.logger().error(f"Error fetching gateway prices: {e}", exc_info=True)

                # Process non-gateway connectors
                for connector, connector_pairs in non_gateway_connectors.items():
                    try:
                        connector_instance = self._non_trading_connectors[connector]
                        prices = await self._safe_get_last_traded_prices(
                            connector=connector_instance,
                            trading_pairs=[pair.trading_pair for pair in connector_pairs])
                        for pair, rate in prices.items():
                            rate_oracle.set_price(pair, rate)
                    except Exception as e:
                        self.logger().error(f"Error fetching prices from {connector}: {e}", exc_info=True)

                await asyncio.sleep(self._rates_update_interval)
        except asyncio.CancelledError:
            raise
        finally:
            self._rates_update_task = None

    def initialize_candles_feed(self, config: CandlesConfig):
        """
        Initializes a candle feed based on the given configuration.
        :param config: CandlesConfig
        """
        key = self._generate_candle_feed_key(config)
        self._owned_candles.discard(key)
        self._optional_candles.discard(key)
        self.get_candles_feed(config)

    def acquire_candle_feed(self, config, owner, *, prepare=False):
        """Optional controller-owned feed; share upstream transport and throttler."""
        key = self._generate_candle_feed_key(config)
        if prepare:
            current = self.candles_feeds.get(key)
            if current is None or current.max_records < config.max_records:
                # The running controller reads the published feed directly.
                # Keep the replacement private until its profile starts.
                feed = self._start_candle_feed(config)
                self._prepared_candles[owner, key] = feed
                return feed
        owned = key not in self.candles_feeds
        feed = self.get_candles_feed(config)
        if owned:
            self._owned_candles.add(key)
            self._optional_candles.add(key)
        self._candle_users.setdefault(key, set()).add(owner)
        return feed

    def activate_prepared_candles(self, owner):
        for (consumer, key), feed in tuple(self._prepared_candles.items()):
            if consumer is not owner:
                continue
            current = self.candles_feeds.get(key)
            if current is not None and (current.max_records > feed.max_records
                                        or current.max_records == feed.max_records and current.ready):
                self._stop_candle(feed)
            else:
                if current is not None:
                    self._stop_candle(current)
                else:
                    self._owned_candles.add(key)
                    self._optional_candles.add(key)
                self.candles_feeds[key] = feed
            self._candle_users.setdefault(key, set()).add(owner)
            del self._prepared_candles[consumer, key]

    def release_candle_feed(self, config, owner):
        key = self._generate_candle_feed_key(config)
        prepared = self._prepared_candles.get((owner, key))
        if prepared is not None:
            task = self._stop_candle(prepared)
            del self._prepared_candles[owner, key]
            return task
        users = self._candle_users.get(key, set())
        users.discard(owner)
        if not users:
            self._candle_users.pop(key, None)
            if key in self._owned_candles:
                task = self.stop_candle_feed(config)
                self._owned_candles.discard(key)
                self._optional_candles.discard(key)
                return task
        return None

    def initialize_candles_feed_list(self, config_list: List[CandlesConfig]):
        """
        Initializes a list of candle feeds based on the given configurations.
        :param config_list: List[CandlesConfig]
        """
        for config in config_list:
            self.initialize_candles_feed(config)

    def get_candles_feed(self, config: CandlesConfig):
        """
        Retrieves or creates and starts a candle feed based on the given configuration.
        If an existing feed has a higher or equal max_records, it is reused.
        :param config: CandlesConfig
        :return: Candle feed instance.
        """
        key = self._generate_candle_feed_key(config)
        existing_feed = self.candles_feeds.get(key)

        if existing_feed and existing_feed.max_records >= config.max_records:
            # Existing feed is sufficient, return it
            return existing_feed

        candle_feed = self._start_candle_feed(config)
        try:
            if existing_feed and hasattr(existing_feed, 'stop'):
                self._stop_candle(existing_feed)
        except Exception:
            self._discard_failed_candle_feed(candle_feed)
            raise
        self.candles_feeds[key] = candle_feed
        return candle_feed

    def _start_candle_feed(self, config):
        # Share an existing connector's throttler and instrument metadata.
        feed = CandlesFactory.get_candle(config, connector=self._get_shared_connector(config.connector))
        try:
            if hasattr(feed, 'start'):
                feed.start()
        except Exception:
            self._discard_failed_candle_feed(feed)
            raise
        return feed

    def _discard_failed_candle_feed(self, feed):
        try:
            if hasattr(feed, 'stop'):
                self._stop_candle(feed)
        except Exception as error:
            self.logger().warning("Could not stop a failed candle feed replacement (%s).", type(error).__name__)

    def _get_shared_connector(self, connector_name: str) -> Optional[ConnectorBase]:
        """
        Returns an already-existing connector for ``connector_name`` so a candles feed can reuse it
        (its throttler for a shared rate-limit budget, and its symbol map / cached exchange-data to
        avoid redundant fetches), or ``None`` when no such connector exists (in which case the feed
        keeps its standalone behaviour — identical to the previous behaviour).

        It does NOT force-create a connector: ``self.connectors`` is a plain dict, and
        ``_non_trading_connectors`` is a LazyDict whose ``.get``/``d[absent]`` would materialise the
        connector via its factory. Only membership (``in``) is checked before indexing an
        already-present key, so a non-trading connector is reused only if it was created elsewhere.

        :param connector_name: Name of the connector/exchange.
        :return: A ConnectorBase instance to reuse, or None.
        """
        connector = self.connectors.get(connector_name)
        if connector is None and connector_name in self._non_trading_connectors:
            connector = self._non_trading_connectors[connector_name]
        return connector

    @staticmethod
    def _generate_candle_feed_key(config: CandlesConfig) -> str:
        """
        Generates a unique key for a candle feed based on its configuration.
        :param config: CandlesConfig
        :return: Unique key as a string.
        """
        return f"{config.connector}_{config.trading_pair}_{config.interval}"

    def stop_candle_feed(self, config: CandlesConfig):
        """
        Stops a candle feed based on the given configuration.
        :param config: CandlesConfig
        """
        key = self._generate_candle_feed_key(config)
        candle_feed = self.candles_feeds.get(key)
        if candle_feed and hasattr(candle_feed, 'stop'):
            task = self._stop_candle(candle_feed)
            del self.candles_feeds[key]
            return task
        return None

    def get_connector(self, connector_name: str) -> ConnectorBase:
        """
        Retrieves a connector instance based on the given name.
        :param connector_name: str
        :return: ConnectorBase
        """
        connector = self.connectors.get(connector_name)
        if not connector:
            raise ValueError(f"Connector {connector_name} not found.")
        return connector

    def get_connector_with_fallback(self, connector_name: str) -> ConnectorBase:
        """
        Retrieves a connector instance with fallback to non-trading connector.
        Prefers existing connected connector with API keys if available,
        otherwise creates a non-trading connector for public data access.
        :param connector_name: str
        :return: ConnectorBase
        """
        # Try to get existing connector first (has API keys)
        connector = self.connectors.get(connector_name)
        if connector:
            return connector

        # Fallback to non-trading connector for public data
        return self.get_non_trading_connector(connector_name)

    def get_non_trading_connector(self, connector_name: str):
        """
        Retrieves a non-trading connector from cache or creates one if not exists.
        Uses the _non_trading_connectors cache to avoid creating multiple instances.
        :param connector_name: str
        :return: ConnectorBase
        """
        return self._non_trading_connectors[connector_name]

    def _create_non_trading_connector(self, connector_name: str):
        """
        Creates a new non-trading connector instance.
        This is the factory method used by the LazyDict cache.
        Note: The connector is NOT started automatically. Call _ensure_non_trading_connector_started()
        to start it with at least one trading pair.
        :param connector_name: str
        :return: ConnectorBase
        """
        conn_setting = self.conn_settings.get(connector_name)
        if conn_setting is None:
            self.logger().error(f"Connector {connector_name} not found")
            raise ValueError(f"Connector {connector_name} not found")

        init_params = conn_setting.conn_init_parameters(
            trading_pairs=[],
            trading_required=False,
            api_keys=self.get_connector_config_map(connector_name),
        )
        connector_class = get_connector_class(connector_name)
        connector = connector_class(**init_params)
        return connector

    async def _ensure_non_trading_connector_started(
        self, connector: ConnectorBase, connector_name: str, trading_pair: str
    ) -> bool:
        """
        Ensures a non-trading connector is started with at least one trading pair.
        This is needed because exchanges like Binance close WebSocket connections
        that have no subscriptions.

        :param connector: ConnectorBase
        :param connector_name: str
        :param trading_pair: str - The first trading pair to subscribe to
        :return: True if connector was started or already running, False on error
        """
        try:
            # Add the trading pair to the connector BEFORE starting the network
            # This ensures the WebSocket has something to subscribe to
            if trading_pair not in connector._trading_pairs:
                connector._trading_pairs.append(trading_pair)

            # Start the network - this will initialize order book tracker with the trading pair
            await connector.start_network()
            tracker = connector.order_book_tracker
            max_wait = 30
            use_ready_events = connector_name == "okx"
            if use_ready_events:
                async with asyncio.timeout(max_wait):
                    await tracker.wait_ready()
                    await tracker.data_source.wait_for_subscriptions()
            if use_ready_events:
                return True

            # Wait for order book tracker to be ready
            waited = 0
            while waited < max_wait:
                if tracker._order_book_stream_listener_task is not None:
                    # Give WebSocket time to establish connection
                    await asyncio.sleep(2.0)
                    break
                await asyncio.sleep(0.5)
                waited += 0.5

            return True
        except Exception as e:
            self.logger().error(f"Error starting non-trading connector {connector_name}: {e}")
            return False

    @staticmethod
    def get_connector_config_map(connector_name: str):
        connector_config = AllConnectorSettings.get_connector_config_keys(connector_name)
        if getattr(connector_config, "use_auth_for_public_endpoints", False):
            # Use real API keys for connectors that require auth for public endpoints
            api_keys = api_keys_from_connector_config_map(ClientConfigAdapter(connector_config))
        elif connector_config is not None:
            # Provide empty strings for all config keys (for public data access without auth)
            api_keys = {key: "" for key in connector_config.__class__.model_fields.keys() if key != "connector"}
        else:
            # No config found, return empty dict
            api_keys = {}
        return api_keys

    def get_balance(self, connector_name: str, asset: str):
        connector = self.get_connector(connector_name)
        return connector.get_balance(asset)

    def get_available_balance(self, connector_name: str, asset: str):
        connector = self.get_connector(connector_name)
        return connector.get_available_balance(asset)

    def get_order_book(self, connector_name: str, trading_pair: str):
        """
        Retrieves the order book for a trading pair from the specified connector.
        :param connector_name: str
        :param trading_pair: str
        :return: Order book instance.
        """
        connector = self.get_connector_with_fallback(connector_name)
        return connector.get_order_book(trading_pair)

    async def initialize_order_book(self, connector_name: str, trading_pair: str) -> bool:
        """
        Dynamically initializes order book for a trading pair on the specified connector.
        This subscribes to the order book WebSocket channel and starts tracking the pair.

        For perpetual connectors, this also initializes funding info and other perpetual-specific data.

        :param connector_name: str
        :param trading_pair: str
        :return: True if successful, False otherwise
        """
        connector = self.get_connector_with_fallback(connector_name)
        if not hasattr(connector, 'order_book_tracker'):
            self.logger().warning(f"Connector {connector_name} does not have order_book_tracker")
            return False

        if connector_name not in self.connectors and not self._non_trading_connectors_started.get(connector_name, False):
            starts = self._non_trading_connector_starts
            startup = starts.get(connector_name)
            if startup is None:
                task = asyncio.create_task(self._ensure_non_trading_connector_started(connector, connector_name, trading_pair))
                startup = starts[connector_name] = (connector, trading_pair, task)
            _, initial_pair, task = startup
            # Requests share the cold start. Provider shutdown owns its cancellation.
            success = await asyncio.shield(task)
            if starts.get(connector_name) is not startup:
                return False
            if not success:
                del starts[connector_name]
                return False
            if not self._non_trading_connectors_started.get(connector_name, False):
                self._non_trading_connectors_started[connector_name] = True
                self.logger().info(f"Started non-trading connector: {connector_name} with initial pair {initial_pair}")
            # A cancelled waiter can release the initial pair before the next request joins this start.
            if trading_pair == initial_pair and trading_pair in (connector.trading_pairs or ()):
                return await self._wait_for_order_book_initialized(connector, trading_pair)

        # A benchmark can also be the connector's trading target. Borrow that
        # tracked book; the upstream add operation rejects duplicate pairs.
        tracker = connector.order_book_tracker
        if isinstance(tracker, OrderBookTracker):
            if not await tracker.wait_for_initial_order_book(trading_pair):
                return False
            if not await tracker.wait_for_pair_removal(trading_pair):
                return False
        if trading_pair in tracker.order_books:
            return True

        # Add trading pair dynamically via connector method
        return await connector.add_trading_pair(trading_pair)

    async def _wait_for_order_book_initialized(
        self, connector: ConnectorBase, trading_pair: str, timeout: float = 30.0
    ) -> bool:
        """
        Waits for an order book to be initialized for a trading pair.

        :param connector: ConnectorBase
        :param trading_pair: str
        :param timeout: Maximum time to wait in seconds
        :return: True if initialized, False if timeout
        """
        tracker = connector.order_book_tracker
        waited = 0
        interval = 0.5
        while waited < timeout:
            if trading_pair in tracker.order_books:
                ob = tracker.order_books[trading_pair]
                bids, asks = ob.snapshot
                if len(bids) > 0 and len(asks) > 0:
                    self.logger().info(f"Order book for {trading_pair} initialized successfully")
                    return True
            await asyncio.sleep(interval)
            waited += interval
        self.logger().warning(f"Timeout waiting for {trading_pair} order book to initialize")
        return False

    async def initialize_order_books(self, connector_name: str, trading_pairs: List[str]) -> Dict[str, bool]:
        """
        Dynamically initializes order books for multiple trading pairs in parallel.

        :param connector_name: str
        :param trading_pairs: List[str]
        :return: Dict mapping trading pair to success status
        """
        tasks = [self.initialize_order_book(connector_name, tp) for tp in trading_pairs]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        return {
            tp: (result is True) if not isinstance(result, Exception) else False
            for tp, result in zip(trading_pairs, results)
        }

    def _reference_book_lock(self, connector_name, pair):
        # The active OKX Spot connector can request distinct snapshots in
        # parallel. Fallback connectors still serialize their first start.
        scope = pair if connector_name == "okx" and connector_name in self.connectors else None
        return self._reference_book_locks.setdefault((connector_name, scope), asyncio.Lock())

    async def acquire_order_books(self, connector_name: str, trading_pairs: List[str], consumer: object,
                                  *, recovery_max_age: Optional[Decimal] = None):
        """Lease reference books and optional quiet-book recovery for the same lifetime."""
        async def acquire(pair):
            key = (connector_name, pair)
            async with self._reference_book_lock(connector_name, pair):
                users = self._reference_book_users.setdefault(key, set())
                try:
                    if not users:
                        connector = self.get_connector_with_fallback(connector_name)
                        protected = self._reference_protected_pairs.setdefault(
                            connector_name, set(connector.trading_pairs or []))
                        if pair not in protected:
                            self._reference_book_owned.add(key)
                        if not await self.initialize_order_book(connector_name, pair):
                            return False
                    if recovery_max_age is not None:
                        self.acquire_book_recovery(connector_name, [pair], consumer, recovery_max_age)
                    users.add(consumer)
                    return True
                finally:
                    if not users:
                        # A subscription can succeed before its initial snapshot fails.
                        self._schedule_reference_release(key)
        pairs = list(dict.fromkeys(trading_pairs))
        tasks = [asyncio.create_task(acquire(pair)) for pair in pairs]
        try:
            results = await asyncio.gather(*tasks)
        except BaseException:
            # A failed pair must not leave its peers holding reference locks.
            for task in tasks:
                if not task.done() and not task.cancelling():
                    task.cancel()
            await asyncio.wait(tasks)
            raise
        return dict(zip(pairs, results))

    async def release_order_books(self, connector_name: str, trading_pairs: List[str], consumer: object):
        """Release reference books owned by the given controller."""
        async def release(pair):
            key = (connector_name, pair)
            async with self._reference_book_lock(connector_name, pair):
                users = self._reference_book_users.get(key, set())
                if consumer in users and self._book_recovery is not None:
                    self._book_recovery.release_pair(key, consumer)
                users.discard(consumer)
                if not users and key in self._reference_book_owned:
                    try:
                        await self._remove_unused_reference_book(key)
                    finally:
                        self._schedule_reference_release(key)
        results = await asyncio.gather(*(release(pair) for pair in dict.fromkeys(trading_pairs)), return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                raise result

    def _schedule_reference_release(self, key):
        if key in self._reference_book_owned and key not in self._reference_release_tasks:
            self._reference_release_tasks[key] = asyncio.create_task(self._retry_reference_release(key))

    async def _remove_unused_reference_book(self, key):
        name, pair = key
        try:
            if not await self.remove_order_book(name, pair, require_unsubscribe=True):
                # A failed acquisition may never have registered the pair.
                connector = self.get_connector_with_fallback(name)
                tracker = getattr(connector, 'order_book_tracker', None)
                if pair in (connector.trading_pairs or ()) or (tracker is not None and pair in tracker.order_books):
                    return
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            # The tracker retired its network session. Keep the book owned so cleanup can retry.
            return
        except Exception:
            self.logger().warning("Will retry releasing the %s reference book on %s", pair, name, exc_info=True)
            return
        self._reference_book_owned.discard(key)
        self._reference_book_users.pop(key, None)
        retry = self._reference_release_tasks.pop(key, None)
        if retry is not None and retry is not asyncio.current_task():
            retry.cancel()
            self._retain_stopping_task(retry)

    async def _retry_reference_release(self, key):
        delay = 1
        try:
            while key in self._reference_book_owned:
                await asyncio.sleep(delay)
                async with self._reference_book_lock(*key):
                    if self._reference_book_users.get(key) or key not in self._reference_book_owned:
                        return
                    await self._remove_unused_reference_book(key)
                delay = min(2 * delay, 30)
        finally:
            if self._reference_release_tasks.get(key) is asyncio.current_task():
                del self._reference_release_tasks[key]

    async def release_reference_books_for(self, consumer):
        for (name, pair), users in tuple(self._reference_book_users.items()):
            if consumer in users:
                await self.release_order_books(name, [pair], consumer)

    def retain_reference_books_for(self, current_consumer, next_consumer):
        """Add a consumer to initialized subscriptions before the current consumer stops."""
        retained = []
        for key, users in self._reference_book_users.items():
            if current_consumer in users:
                users.add(next_consumer)
                if self._book_recovery is not None:
                    self._book_recovery.retain(key, current_consumer, next_consumer)
                retained.append(key)
        return retained

    async def remove_order_book(self, connector_name: str, trading_pair: str, *, require_unsubscribe: bool = False) -> bool:
        """
        Removes order book tracking for a trading pair from the specified connector.
        This unsubscribes from the WebSocket channel and stops tracking the pair.

        For perpetual connectors, this also cleans up funding info and other perpetual-specific data.

        :param connector_name: str
        :param trading_pair: str
        :return: True if successful, False otherwise
        """
        connector = self.get_connector_with_fallback(connector_name)
        if not hasattr(connector, 'order_book_tracker'):
            self.logger().warning(f"Connector {connector_name} does not have order_book_tracker")
            return False

        if require_unsubscribe:
            from hummingbot.connector.exchange_py_base import ExchangePyBase
            if isinstance(connector, ExchangePyBase):
                return await connector.remove_trading_pair(trading_pair, require_unsubscribe=True)
        return await connector.remove_trading_pair(trading_pair)

    async def remove_order_books(self, connector_name: str, trading_pairs: List[str]) -> Dict[str, bool]:
        """
        Removes order book tracking for multiple trading pairs in parallel.

        :param connector_name: str
        :param trading_pairs: List[str]
        :return: Dict mapping trading pair to success status
        """
        tasks = [self.remove_order_book(connector_name, tp) for tp in trading_pairs]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        return {
            tp: (result is True) if not isinstance(result, Exception) else False
            for tp, result in zip(trading_pairs, results)
        }

    def get_price_by_type(self, connector_name: str, trading_pair: str, price_type: PriceType = PriceType.MidPrice):
        """
        Retrieves the price for a trading pair from the specified connector.
        :param connector_name: str
        :param trading_pair: str
        :param price_type: str
        :return: Price instance.
        """
        connector = self.get_connector_with_fallback(connector_name)
        return connector.get_price_by_type(trading_pair, price_type)

    def get_funding_info(self, connector_name: str, trading_pair: str):
        """
        Retrieves the funding rate for a trading pair from the specified connector.
        :param connector_name: str
        :param trading_pair: str
        :return: Funding rate.
        """
        connector = self.get_connector_with_fallback(connector_name)
        return connector.get_funding_info(trading_pair)

    def get_candles_df(self, connector_name: str, trading_pair: str, interval: str, max_records: int = 500):
        """
        Retrieves the candles for a trading pair from the specified connector.
        :param connector_name: str
        :param trading_pair: str
        :param interval: str
        :param max_records: int
        :return: Candles dataframe.
        """
        candles = self.get_candles_feed(CandlesConfig(
            connector=connector_name,
            trading_pair=trading_pair,
            interval=interval,
            max_records=max_records,
        ))
        return candles.candles_df.iloc[-max_records:]

    async def get_historical_candles_df(self, connector_name: str, trading_pair: str, interval: str,
                                        start_time: Optional[int] = None, end_time: Optional[int] = None,
                                        max_records: Optional[int] = None, max_cache_records: int = 10000):
        """
        Retrieves historical candles with intelligent caching and partial fetch optimization.

        :param connector_name: str
        :param trading_pair: str
        :param interval: str
        :param start_time: Start timestamp in seconds (optional)
        :param end_time: End timestamp in seconds (optional)
        :param max_records: Maximum number of records to return (optional)
        :param max_cache_records: Maximum records to keep in cache for efficiency
        :return: Candles dataframe for the requested range
        """
        import time

        from hummingbot.data_feed.candles_feed.data_types import HistoricalCandlesConfig

        # Set default end_time to current time if not provided
        if end_time is None:
            end_time = int(time.time())

        # Calculate start_time based on max_records if not provided
        if start_time is None and max_records is not None:
            # Get interval in seconds to calculate approximate start time
            candles_feed = self.get_candles_feed(CandlesConfig(
                connector=connector_name,
                trading_pair=trading_pair,
                interval=interval,
                max_records=min(100, max_records)  # Small initial fetch to get interval info
            ))
            interval_seconds = candles_feed.interval_in_seconds
            start_time = end_time - (max_records * interval_seconds)

        if start_time is None:
            # Fallback to regular method if no time range specified
            return self.get_candles_df(connector_name, trading_pair, interval, max_records or 500)

        # Get or create candles feed with extended cache
        candles_feed = self.get_candles_feed(CandlesConfig(
            connector=connector_name,
            trading_pair=trading_pair,
            interval=interval,
            max_records=max_cache_records
        ))

        # Check if we have cached data and what range it covers
        current_df = candles_feed.candles_df

        if len(current_df) > 0:
            cached_start = int(current_df['timestamp'].iloc[0])
            cached_end = int(current_df['timestamp'].iloc[-1])

            # Check if requested range is completely covered by cache
            if start_time >= cached_start and end_time <= cached_end:
                # Filter existing data for requested range
                filtered_df = current_df[
                    (current_df['timestamp'] >= start_time) &
                    (current_df['timestamp'] <= end_time)
                ]
                return filtered_df.iloc[-max_records:] if max_records else filtered_df

            # Partial cache hit - determine what additional data we need
            fetch_start = min(start_time, cached_start)
            fetch_end = max(end_time, cached_end)

            # If the extended range is too large, limit it
            max_fetch_range = max_cache_records * candles_feed.interval_in_seconds
            if (fetch_end - fetch_start) > max_fetch_range:
                # Prioritize the requested range
                if start_time < cached_start:
                    fetch_start = max(start_time, fetch_end - max_fetch_range)
                else:
                    fetch_end = min(end_time, fetch_start + max_fetch_range)
        else:
            # No cached data - fetch requested range with some buffer
            buffer_records = min(max_cache_records // 4, 1000)  # 25% buffer or 1000 records max
            interval_seconds = candles_feed.interval_in_seconds
            buffer_time = buffer_records * interval_seconds

            fetch_start = start_time - buffer_time
            fetch_end = end_time

        # Fetch historical data
        try:
            historical_config = HistoricalCandlesConfig(
                connector_name=connector_name,
                trading_pair=trading_pair,
                interval=interval,
                start_time=fetch_start,
                end_time=fetch_end
            )

            new_df = await candles_feed.get_historical_candles(historical_config)

            if len(new_df) > 0:
                # Merge with existing data if any
                if len(current_df) > 0:
                    combined_df = pd.concat([current_df, new_df], ignore_index=True)
                    # Remove duplicates and sort
                    combined_df = combined_df.drop_duplicates(subset=['timestamp'])
                    combined_df = combined_df.sort_values('timestamp')

                    # Limit cache size
                    if len(combined_df) > max_cache_records:
                        # Keep most recent records
                        combined_df = combined_df.iloc[-max_cache_records:]

                    # Update the candles feed cache
                    candles_feed._candles.clear()
                    for _, row in combined_df.iterrows():
                        candles_feed._candles.append(row.values)
                else:
                    # Update the candles feed cache with new data
                    candles_feed._candles.clear()
                    for _, row in new_df.iloc[-max_cache_records:].iterrows():
                        candles_feed._candles.append(row.values)

                # Return filtered data for requested range
                final_df = candles_feed.candles_df
                filtered_df = final_df[
                    (final_df['timestamp'] >= start_time) &
                    (final_df['timestamp'] <= end_time)
                ]
                return filtered_df.iloc[-max_records:] if max_records else filtered_df

        except Exception as e:
            self.logger().warning(f"Error fetching historical candles: {e}. Falling back to regular method.")

        # Fallback to existing method if historical fetch fails
        return self.get_candles_df(connector_name, trading_pair, interval, max_records or 500)

    def get_trading_pairs(self, connector_name: str):
        """
        Retrieves the trading pairs from the specified connector.
        :param connector_name: str
        :return: List of trading pairs.
        """
        connector = self.get_connector_with_fallback(connector_name)
        return connector.trading_pairs

    def get_trading_rules(self, connector_name: str, trading_pair: str):
        """
        Retrieves the trading rules from the specified connector.
        :param connector_name: str
        :return: Trading rules.
        """
        connector = self.get_connector_with_fallback(connector_name)
        return connector.trading_rules[trading_pair]

    def quantize_order_price(self, connector_name: str, trading_pair: str, price: Decimal):
        connector = self.get_connector_with_fallback(connector_name)
        return connector.quantize_order_price(trading_pair, price)

    def quantize_order_amount(self, connector_name: str, trading_pair: str, amount: Decimal):
        connector = self.get_connector_with_fallback(connector_name)
        return connector.quantize_order_amount(trading_pair, amount)

    def get_price_for_volume(self, connector_name: str, trading_pair: str, volume: float,
                             is_buy: bool) -> OrderBookQueryResult:
        """
        Gets the price for a specified volume on the order book.

        :param connector_name: The name of the connector.
        :param trading_pair: The trading pair for which to retrieve the data.
        :param volume: The volume for which to find the price.
        :param is_buy: True if buying, False if selling.
        :return: OrderBookQueryResult containing the result of the query.
        """
        connector = self.get_connector_with_fallback(connector_name)
        order_book = connector.get_order_book(trading_pair)
        return order_book.get_price_for_volume(is_buy, volume)

    def get_order_book_snapshot(self, connector_name, trading_pair) -> Tuple[pd.DataFrame, pd.DataFrame]:
        """
        Retrieves the order book snapshot for a trading pair from the specified connector, as a tuple of bid and ask in
        DataFrame format.
        :param connector_name: str
        :param trading_pair: str
        :return: Tuple of bid and ask in DataFrame format.
        """
        connector = self.get_connector_with_fallback(connector_name)
        order_book = connector.get_order_book(trading_pair)
        return order_book.snapshot

    def get_price_for_quote_volume(self, connector_name: str, trading_pair: str, quote_volume: float,
                                   is_buy: bool) -> OrderBookQueryResult:
        """
        Gets the price for a specified quote volume on the order book.

        :param connector_name: The name of the connector.
        :param trading_pair: The trading pair for which to retrieve the data.
        :param quote_volume: The quote volume for which to find the price.
        :param is_buy: True if buying, False if selling.
        :return: OrderBookQueryResult containing the result of the query.
        """
        connector = self.get_connector_with_fallback(connector_name)
        order_book = connector.get_order_book(trading_pair)
        return order_book.get_price_for_quote_volume(is_buy, quote_volume)

    def get_volume_for_price(self, connector_name: str, trading_pair: str, price: float,
                             is_buy: bool) -> OrderBookQueryResult:
        """
        Gets the volume for a specified price on the order book.

        :param connector_name: The name of the connector.
        :param trading_pair: The trading pair for which to retrieve the data.
        :param price: The price for which to find the volume.
        :param is_buy: True if buying, False if selling.
        :return: OrderBookQueryResult containing the result of the query.
        """
        connector = self.get_connector_with_fallback(connector_name)
        order_book = connector.get_order_book(trading_pair)
        return order_book.get_volume_for_price(is_buy, price)

    def get_quote_volume_for_price(self, connector_name: str, trading_pair: str, price: float,
                                   is_buy: bool) -> OrderBookQueryResult:
        """
        Gets the quote volume for a specified price on the order book.

        :param connector_name: The name of the connector.
        :param trading_pair: The trading pair for which to retrieve the data.
        :param price: The price for which to find the quote volume.
        :param is_buy: True if buying, False if selling.
        :return: OrderBookQueryResult containing the result of the query.
        """
        connector = self.get_connector_with_fallback(connector_name)
        order_book = connector.get_order_book(trading_pair)
        return order_book.get_quote_volume_for_price(is_buy, price)

    def get_vwap_for_volume(self, connector_name: str, trading_pair: str, volume: float,
                            is_buy: bool) -> OrderBookQueryResult:
        """
        Gets the VWAP (Volume Weighted Average Price) for a specified volume on the order book.

        :param connector_name: The name of the connector.
        :param trading_pair: The trading pair for which to retrieve the data.
        :param volume: The volume for which to calculate the VWAP.
        :param is_buy: True if buying, False if selling.
        :return: OrderBookQueryResult containing the result of the query.
        """
        connector = self.get_connector_with_fallback(connector_name)
        order_book = connector.get_order_book(trading_pair)
        return order_book.get_vwap_for_volume(is_buy, volume)

    def get_rate(self, pair: str) -> Decimal:
        """
        Finds a conversion rate for a given trading pair, this can be direct or indirect prices as
        long as it can find a route to achieve this.

        :param pair: A trading pair, e.g. BTC-USDT
        :return A conversion rate
        """
        return RateOracle.get_instance().get_pair_rate(pair)

    async def _safe_get_last_traded_prices(self, connector, trading_pairs, timeout=5):
        try:
            tasks = [self._safe_get_last_traded_price(connector, trading_pair) for trading_pair in trading_pairs]
            prices = await asyncio.wait_for(asyncio.gather(*tasks), timeout=timeout)
            # Filter out None values (failed price fetches) to avoid setting invalid prices
            return {pair: rate for pair, rate in zip(trading_pairs, prices) if rate is not None}
        except Exception as e:
            logging.error(f"Error getting last traded prices in connector {connector} for trading pairs {trading_pairs}: {e}")
            return {}

    async def _safe_get_last_traded_price(self, connector, trading_pair):
        try:
            last_traded = await connector._get_last_traded_price(trading_pair=trading_pair)
            price = Decimal(last_traded)
            # Return None for zero or negative prices - these are invalid
            return price if price > Decimal("0") else None
        except Exception:
            logging.exception(
                f"Error getting last traded price in connector {connector} for trading pair {trading_pair}."
            )
            return None
