import asyncio
import logging
from datetime import datetime, timezone
from itertools import islice
from math import ceil
from typing import List, Optional

from dateutil.parser import parse as dateparse

from hummingbot.core.network_iterator import NetworkStatus
from hummingbot.data_feed.candles_feed.btc_markets_spot_candles import constants as CONSTANTS
from hummingbot.data_feed.candles_feed.candles_base import CandlesBase
from hummingbot.logger import HummingbotLogger


class _HeartbeatCandle(list[float]):
    """A locally generated candle carrying forward the preceding close."""


class BtcMarketsSpotCandles(CandlesBase):
    """
    BTC Markets implementation for fetching candlestick data.

    Note: BTC Markets doesn't support WebSocket for candles, so we use constant polling.
    This implementation maintains a constant polling rate to capture real-time updates
    and fills gaps with heartbeat candles to maintain equidistant intervals.
    """

    _logger: Optional[HummingbotLogger] = None

    @classmethod
    def logger(cls) -> HummingbotLogger:
        if cls._logger is None:
            cls._logger = logging.getLogger(__name__)
        return cls._logger

    def __init__(self, trading_pair: str, interval: str = "1m", max_records: int = 150):
        super().__init__(trading_pair, interval, max_records)

        self._consecutive_empty_responses = 0
        self._historical_fill_in_progress = False

        # Task management for polling
        self._polling_task: Optional[asyncio.Task] = None
        self._shutdown_event = asyncio.Event()
        self._is_running = False

    @property
    def name(self):
        return f"btc_markets_{self._trading_pair}"

    @property
    def rest_url(self):
        return CONSTANTS.REST_URL

    @property
    def wss_url(self):
        # BTC Markets doesn't support WebSocket for candles
        return CONSTANTS.WSS_URL

    @property
    def health_check_url(self):
        return self.rest_url + CONSTANTS.HEALTH_CHECK_ENDPOINT

    @property
    def candles_url(self):
        market_id = self.get_exchange_trading_pair(self._trading_pair)
        return self.rest_url + CONSTANTS.CANDLES_ENDPOINT.format(market_id=market_id)

    @property
    def candles_endpoint(self):
        return CONSTANTS.CANDLES_ENDPOINT

    @property
    def candles_max_result_per_rest_request(self):
        return CONSTANTS.MAX_RESULTS_PER_CANDLESTICK_REST_REQUEST

    @property
    def rate_limits(self):
        return CONSTANTS.RATE_LIMITS

    @property
    def intervals(self):
        return CONSTANTS.INTERVALS

    @property
    def _last_real_candle(self):
        """Get the last candle, filtering out heartbeats if needed."""
        if not self._candles:
            return None
        for candle in reversed(self._candles):
            if not isinstance(candle, _HeartbeatCandle):
                return candle
        return self._candles[-1]

    @property
    def _current_candle_timestamp(self):
        return self._candles[-1][0] if self._candles else None

    async def start_network(self):
        """
        Start the network and begin polling.
        """
        await self.stop_network()
        await self.initialize_exchange_data()
        self._is_running = True
        self._shutdown_event.clear()
        self._polling_task = asyncio.create_task(self._polling_loop())

    async def stop_network(self):
        """Stop polling and drain any historical request before returning."""
        self._is_running = False
        self._shutdown_event.set()
        polling_task = self._polling_task
        historical_task = self._fill_candles_task
        if historical_task is not None:
            historical_task.cancel()
        try:
            if polling_task is not None and not polling_task.done():
                try:
                    await asyncio.wait_for(polling_task, timeout=10.0)
                except asyncio.TimeoutError:
                    self.logger().warning("Polling task didn't stop gracefully, cancelling...")
                    polling_task.cancel()
                    await asyncio.gather(polling_task, return_exceptions=True)
        finally:
            self._polling_task = None
            if historical_task is not None:
                await asyncio.gather(historical_task, return_exceptions=True)
            self._fill_candles_task = None

    async def check_network(self) -> NetworkStatus:
        rest_assistant = await self._api_factory.get_rest_assistant()
        await rest_assistant.execute_request(
            url=self.health_check_url, throttler_limit_id=CONSTANTS.HEALTH_CHECK_ENDPOINT
        )
        return NetworkStatus.CONNECTED

    def get_exchange_trading_pair(self, trading_pair):
        """
        Converts from the Hummingbot trading pair format to the exchange's trading pair format.
        BTC Markets uses the same format so no conversion is needed.
        """
        return trading_pair

    @property
    def _is_first_candle_not_included_in_rest_request(self):
        return False

    @property
    def _is_last_candle_not_included_in_rest_request(self):
        return False

    def _get_rest_candles_params(
        self, start_time: Optional[int] = None, end_time: Optional[int] = None, limit: Optional[int] = None
    ) -> dict:
        """
        Generates parameters for the REST API request to fetch candles.
        """
        params = {
            "timeWindow": self.intervals[self.interval],
        }

        if start_time is None and end_time is None:
            # For real-time polling, fetch a small number of recent candles
            params["limit"] = limit if limit is not None else 3
        else:
            # Use timestamp parameters for historical data
            params["limit"] = min(limit if limit is not None else 1000, 1000)

            if start_time:
                start_iso = datetime.fromtimestamp(start_time, tz=timezone.utc).isoformat().replace("+00:00", "Z")
                params["from"] = start_iso

            if end_time:
                end_iso = datetime.fromtimestamp(end_time, tz=timezone.utc).isoformat().replace("+00:00", "Z")
                params["to"] = end_iso

        return params

    def _parse_rest_candles(self, data: List[List[str]], end_time: Optional[int] = None) -> List[List[float]]:
        """
        Parse the REST API response into the standard candle format.
        """
        if not isinstance(data, list) or len(data) == 0:
            return []

        new_hb_candles = []
        for i, candle in enumerate(data):
            try:
                if not isinstance(candle, list) or len(candle) < 6:
                    self.logger().warning(f"Invalid candle format at index {i}: {candle}")
                    continue

                timestamp = self.ensure_timestamp_in_seconds(dateparse(candle[0]).timestamp())
                open_price = float(candle[1])
                high = float(candle[2])
                low = float(candle[3])
                close = float(candle[4])
                volume = float(candle[5])

                # BTC Markets doesn't provide these values
                quote_asset_volume = 0.0
                n_trades = 0.0
                taker_buy_base_volume = 0.0
                taker_buy_quote_volume = 0.0

                new_hb_candles.append(
                    [
                        timestamp,
                        open_price,
                        high,
                        low,
                        close,
                        volume,
                        quote_asset_volume,
                        n_trades,
                        taker_buy_base_volume,
                        taker_buy_quote_volume,
                    ]
                )

            except Exception as e:
                self.logger().error(f"Error parsing candle {candle}: {e}")

        # Sort by timestamp (oldest first)
        new_hb_candles.sort(key=lambda x: x[0])
        return new_hb_candles

    def _create_heartbeat_candle(self, timestamp: float, *, close_price: Optional[float] = None) -> List[float]:
        """
        Create a "heartbeat" candle for periods with no trading activity.
        Uses the close price from the last real candle.
        """
        if close_price is None:
            last_real = self._last_real_candle
            close_price = last_real[4] if last_real is not None else 0.0

        return _HeartbeatCandle([timestamp, close_price, close_price, close_price, close_price, 0.0, 0.0, 0.0, 0.0, 0.0])

    def _fill_gaps_and_append(self, new_candle: List[float]):
        """
        Fill any gaps between last candle and new candle, then append the new candle.
        """
        if not self._candles:
            self._candles.append(new_candle)
            return

        new_timestamp = new_candle[0]
        self._append_heartbeats_before(new_timestamp)
        self._candles.append(new_candle)
        self.logger().debug(f"Added new candle at {new_timestamp}")

    def _ensure_heartbeats_to_current_time(self):
        """
        Ensure we have heartbeat candles up to the current time interval.
        Only creates heartbeats for complete intervals (not the current incomplete one).
        """
        if not self._candles:
            return

        self._append_heartbeats_before(self._round_timestamp_to_interval_multiple(self._time()))

    def _append_heartbeats_before(self, end_timestamp: float):
        interval = self.interval_in_seconds
        timestamp = self._candles[-1][0] + interval
        if end_timestamp - timestamp > self._candles.maxlen * interval:
            # Older heartbeats would all be evicted from the retained window.
            missing = ceil((end_timestamp - timestamp) / interval)
            timestamp += (missing - self._candles.maxlen) * interval

        close_price = self._candles[-1][4]
        while timestamp < end_timestamp:
            self._candles.append(self._create_heartbeat_candle(timestamp, close_price=close_price))
            self.logger().debug(f"Added heartbeat candle at {timestamp}")
            timestamp += interval

    def _start_historical_fill(self):
        if self.ready or self._shutdown_event.is_set():
            return
        if self._fill_candles_task is None or self._fill_candles_task.done():
            self._fill_candles_task = asyncio.create_task(self.fill_historical_candles())

    async def fill_historical_candles(self):
        """
        Fill historical candles with heartbeats to maintain equidistant intervals.
        """
        if self._historical_fill_in_progress:
            return

        self._historical_fill_in_progress = True

        try:
            iteration = 0
            max_iterations = 20

            while not self._shutdown_event.is_set() and not self.ready and self._candles and iteration < max_iterations:
                iteration += 1

                try:
                    oldest_timestamp = self._candles[0][0]
                    missing_records = min(self._candles.maxlen - len(self._candles),
                                          self.candles_max_result_per_rest_request - 1)

                    end_timestamp = oldest_timestamp - self.interval_in_seconds
                    start_timestamp = end_timestamp - (missing_records * self.interval_in_seconds)

                    # Fetch real candles for this time range
                    real_candles = await self.fetch_candles(
                        start_time=start_timestamp, end_time=end_timestamp + self.interval_in_seconds
                    )
                    # The live poll can append candles while the request is in flight.
                    if self._shutdown_event.is_set() or self.ready:
                        break
                    if not self._candles or self._candles[0][0] != oldest_timestamp:
                        continue
                    available = self._candles.maxlen - len(self._candles)

                    complete_candles = self._fill_historical_gaps_with_heartbeats(
                        real_candles, start_timestamp, end_timestamp
                    )
                    if not complete_candles:
                        break

                    self._candles.extendleft(reversed(complete_candles[-available:]))
                    await self._sleep(0.1)

                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self.logger().exception(f"Error during historical fill iteration {iteration}: {e}")
                    await self._sleep(1.0)

        finally:
            self._historical_fill_in_progress = False

    def _fill_historical_gaps_with_heartbeats(
        self, candles: List[List[float]], start_timestamp: float, end_timestamp: float
    ) -> List[List[float]]:
        """
        Fill gaps after a historical close is available.
        """
        candle_map = {self._round_timestamp_to_interval_multiple(c[0]): c for c in candles}
        current_timestamp = self._round_timestamp_to_interval_multiple(start_timestamp)
        predecessor = max((timestamp for timestamp in candle_map if timestamp < current_timestamp), default=None)
        last_close = candle_map[predecessor][4] if predecessor is not None else None
        result = []

        for _ in range(self.candles_max_result_per_rest_request):
            if current_timestamp > end_timestamp:
                break
            candle = candle_map.get(current_timestamp)
            if candle is not None:
                result.append(candle)
                last_close = candle[4]
            elif last_close is not None:
                result.append(self._create_heartbeat_candle(current_timestamp, close_price=last_close))

            current_timestamp += self.interval_in_seconds

        return result

    async def fetch_recent_candles(self, limit: int = 3) -> List[List[float]]:
        """Fetch recent candles from the API."""
        try:
            params = {"timeWindow": self.intervals[self.interval], "limit": limit}

            rest_assistant = await self._api_factory.get_rest_assistant()
            response = await rest_assistant.execute_request(
                url=self.candles_url,
                throttler_limit_id=self._rest_throttler_limit_id,
                params=params,
                method=self._rest_method,
            )

            return self._parse_rest_candles(response)

        except Exception as e:
            self.logger().error(f"Error fetching recent candles: {e}")
            return []

    async def _polling_loop(self):
        """
        Main polling loop - separated from listen_for_subscriptions for better testability.
        This method can be cancelled cleanly and tested independently.
        """
        try:
            self.logger().info(f"Starting constant polling for {self._trading_pair} candles")

            # Initial setup
            await self._initialize_candles()

            while self._is_running and not self._shutdown_event.is_set():
                try:
                    # Poll for updates
                    await self._poll_and_update_candles()

                    # Ensure heartbeats up to current time
                    self._ensure_heartbeats_to_current_time()

                    # Wait for either shutdown signal or polling interval
                    try:
                        await asyncio.wait_for(
                            self._shutdown_event.wait(),
                            timeout=CONSTANTS.POLL_INTERVAL
                        )
                        # If we reach here, shutdown was requested
                        break
                    except asyncio.TimeoutError:
                        # Normal case - polling interval elapsed
                        continue

                except asyncio.CancelledError:
                    self.logger().info("Polling loop cancelled")
                    raise
                except Exception as e:
                    self.logger().exception(f"Unexpected error during polling: {e}")

                    # Wait before retrying, but also listen for shutdown
                    try:
                        await asyncio.wait_for(
                            self._shutdown_event.wait(),
                            timeout=5.0
                        )
                        break
                    except asyncio.TimeoutError:
                        continue

        finally:
            self.logger().info("Polling loop stopped")
            self._is_running = False

    async def listen_for_subscriptions(self):
        """
        Legacy method for compatibility with base class.
        Now just delegates to the task-based approach.
        """
        if not self._is_running:
            await self.start_network()

        # Wait for the polling task to complete
        if self._polling_task:
            try:
                await self._polling_task
            except asyncio.CancelledError:
                self.logger().info("Listen for subscriptions cancelled")
                raise

    async def _poll_and_update_candles(self):
        """
        Fetch recent candles and update data structure.
        This method is now easily testable in isolation.
        """
        try:
            # Always fetch recent candles to get current candle updates
            recent_candles = await self.fetch_recent_candles(limit=3)

            if not recent_candles:
                self._consecutive_empty_responses += 1
                return

            # Reset empty response counter
            self._consecutive_empty_responses = 0
            starting = not self._candles
            self._merge_recent_candles(recent_candles)
            if starting:
                self._ws_candle_available.set()
            # If startup returned no data, the first successful poll can resume a partial window.
            if starting or (self._is_running and self._fill_candles_task is None):
                self._start_historical_fill()

        except Exception as e:
            self.logger().error(f"Error during polling: {e}")
            self._consecutive_empty_responses += 1

    def _merge_recent_candles(self, recent_candles: List[List[float]]):
        # The REST parser supplies candles in chronological order.
        for candle in recent_candles:
            timestamp = candle[0]
            if not self._candles or timestamp > self._candles[-1][0]:
                self._fill_gaps_and_append(candle)
                continue
            if timestamp < self._candles[0][0]:
                continue

            for offset, previous in enumerate(reversed(self._candles), start=1):
                if previous[0] < timestamp:
                    break
                if previous[0] == timestamp:
                    self._candles[-offset] = candle
                    if offset > 1 and previous[4] != candle[4]:
                        self._refresh_following_heartbeats(len(self._candles) - offset + 1, candle[4])
                    if abs(previous[4] - candle[4]) > 0.0001 or abs(previous[5] - candle[5]) > 0.0001:
                        self.logger().debug(
                            "Updated candle at %s: close %.4f -> %.4f, volume %.4f -> %.4f",
                            timestamp, previous[4], candle[4], previous[5], candle[5],
                        )
                    break

    def _refresh_following_heartbeats(self, start: int, close_price: float):
        for candle in islice(self._candles, start, None):
            if not isinstance(candle, _HeartbeatCandle):
                break
            candle[1:5] = [close_price] * 4

    async def _initialize_candles(self):
        """Initialize with recent candle data and start constant polling."""
        try:
            self.logger().info("Initializing candles with recent data...")

            candles = await self.fetch_recent_candles(limit=2)

            if candles:
                self._merge_recent_candles(candles)
                self._ws_candle_available.set()
                self._start_historical_fill()
                self.logger().info(f"Initialized with candle at {self._candles[-1][0]}")
            else:
                self.logger().warning("No recent candles found during initialization")

        except Exception as e:
            self.logger().error(f"Failed to initialize candles: {e}")

    def ws_subscription_payload(self):
        """Not used for BTC Markets since WebSocket is not supported for candles."""
        raise NotImplementedError("WebSocket not supported for BTC Markets candles")

    def _parse_websocket_message(self, data):
        """Not used for BTC Markets since WebSocket is not supported for candles."""
        raise NotImplementedError("WebSocket not supported for BTC Markets candles")
