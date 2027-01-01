import asyncio
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from bidict import bidict

from hummingbot.connector.exchange.okx import okx_constants as CONSTANTS, okx_utils, okx_web_utils as web_utils
from hummingbot.connector.exchange.okx.okx_api_order_book_data_source import OkxAPIOrderBookDataSource
from hummingbot.connector.exchange.okx.okx_api_user_stream_data_source import OkxAPIUserStreamDataSource
from hummingbot.connector.exchange.okx.okx_auth import OkxAuth
from hummingbot.connector.exchange_base import s_decimal_NaN
from hummingbot.connector.exchange_py_base import ExchangePyBase
from hummingbot.connector.okx_account_observations import (
    apply_balance_detail,
    apply_private_account_update,
    refresh_account_balances,
)
from hummingbot.connector.okx_account_poll import OKXAccountPolling, swap_contract_size
from hummingbot.connector.okx_order_status import (
    OKXFillHistoryIncomplete,
    OKXOrderNotFoundError,
    apply_order_event,
    cancel_status_code,
    check_order_submission,
    fill_timestamp,
    matches_order_market,
    max_limit_order_size,
    order_status_data,
    order_update_evidence,
    validate_cleanup_order,
)
from hummingbot.connector.okx_order_terms import order_payload
from hummingbot.connector.okx_position_evidence import cross_hold_compatible
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.connector.utils import combine_to_hb_trading_pair
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderUpdate, TradeUpdate
from hummingbot.core.data_type.order_book_tracker_data_source import OrderBookTrackerDataSource
from hummingbot.core.data_type.trade_fee import TokenAmount, TradeFeeBase
from hummingbot.core.data_type.user_stream_tracker_data_source import UserStreamTrackerDataSource
from hummingbot.core.order_submission_guard import SubmissionBlocked
from hummingbot.core.utils.estimate_fee import build_trade_fee
from hummingbot.core.web_assistant.connections.data_types import RESTMethod
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory


class OkxExchange(OKXAccountPolling, ExchangePyBase):

    web_utils = web_utils
    requires_explicit_order_not_found = True
    uses_exchange_ack_timestamp = True
    # Currency clocks can lag a fill. All levels share a short burst of
    # retries followed by one-second intervals while proof is outstanding.
    _fill_retry_delays = (.25,) * 4 + (1.0,) * 8
    _cancel_burst_quiet_seconds = 1.0

    def __init__(self,
                 okx_api_key: str,
                 okx_secret_key: str,
                 okx_passphrase: str,
                 balance_asset_limit: Optional[Dict[str, Dict[str, Decimal]]] = None,
                 rate_limits_share_pct: Decimal = Decimal("100"),
                 trading_pairs: Optional[List[str]] = None,
                 trading_required: bool = True,
                 okx_registration_sub_domain: str = None):
        """
        :param okx_registration_sub_domain: The subdomain to use - options are "www" (default), "app" (US users), or "my" (EEA users)
                              See: https://github.com/ccxt/ccxt/issues/24601
        """
        self.okx_api_key = okx_api_key
        self.okx_secret_key = okx_secret_key
        self.okx_passphrase = okx_passphrase
        from hummingbot.connector.okx_environment import OKXEnvironment
        self.okx_environment = OKXEnvironment.load(site=okx_registration_sub_domain or None)
        self.okx_registration_sub_domain = self.okx_environment.site
        self.trading_environment = self.okx_environment.mode
        self._trading_required = trading_required
        self._trading_pairs = trading_pairs
        self.account_balance_update_event = asyncio.Event()
        self._fill_retry = None
        self._remaining_fill_delays = iter(())
        self._pending_fill_checks = set()
        self._reading_fill_checks = frozenset()
        self._resolved_reading_fill_checks = set()
        super().__init__(balance_asset_limit, rate_limits_share_pct)

    async def reconcile_swap_exposure(self, expected):
        """Prove that a Spot runtime has only the recorded retained SWAP exposure."""
        # Load public conversion metadata before the final authenticated read.
        instruments = {instrument for instrument, _ in expected}
        sizes = await self._swap_contract_sizes(instruments) if instruments else {}
        rows = await self._read_account_swap_positions(limit_id=CONSTANTS.OKX_ACCOUNT_CONFIG_PATH)
        actual = {}
        for instrument, size, row in rows:
            if not size:
                continue
            key = instrument, row.get('posSide')
            if key not in expected or key in actual or size < 0 or not cross_hold_compatible(size, row['mgnMode']):
                raise SubmissionBlocked('OKX SWAP positions do not match the retained position holds.')
            actual[key] = size * sizes[instrument]
        if actual != expected:
            raise SubmissionBlocked('OKX SWAP positions do not match the retained position holds.')

    async def _swap_contract_sizes(self, instruments):
        response = await self._api_get(path_url=CONSTANTS.OKX_INSTRUMENTS_PATH, params={'instType': 'SWAP'})
        if (not isinstance(response, dict) or str(response.get('code')) != '0'
                or not isinstance(response.get('data'), list)):
            raise ValueError('OKX SWAP instrument snapshot is invalid.')
        sizes = {}
        for row in response['data']:
            instrument = row.get('instId') if isinstance(row, dict) else None
            if not isinstance(instrument, str) or instrument not in instruments:
                continue
            if instrument in sizes or instrument != f"{row.get('ctValCcy')}-{row.get('settleCcy')}-SWAP":
                raise ValueError('OKX SWAP instrument snapshot is invalid.')
            sizes[instrument] = swap_contract_size(row)
        if sizes.keys() != instruments:
            raise ValueError('OKX SWAP instrument snapshot is incomplete.')
        return sizes

    @property
    def authenticator(self):
        return OkxAuth(
            api_key=self.okx_api_key,
            secret_key=self.okx_secret_key,
            passphrase=self.okx_passphrase,
            time_provider=self._time_synchronizer)

    @property
    def name(self) -> str:
        return "okx"

    @property
    def rate_limits_rules(self):
        return CONSTANTS.RATE_LIMITS

    @property
    def domain(self):
        return CONSTANTS.get_okx_base_url(self.okx_registration_sub_domain)

    @property
    def client_order_id_max_length(self):
        return CONSTANTS.MAX_ID_LEN

    @property
    def client_order_id_prefix(self):
        return CONSTANTS.CLIENT_ID_PREFIX

    @property
    def trading_rules_request_path(self):
        return CONSTANTS.OKX_INSTRUMENTS_PATH

    @property
    def trading_pairs_request_path(self):
        return CONSTANTS.OKX_INSTRUMENTS_PATH

    @property
    def check_network_request_path(self):
        return CONSTANTS.OKX_SERVER_TIME_PATH

    @property
    def trading_pairs(self):
        return self._trading_pairs

    @property
    def is_cancel_request_in_exchange_synchronous(self) -> bool:
        return False

    @property
    def is_trading_required(self) -> bool:
        return self._trading_required

    def supported_order_types(self):
        return [OrderType.LIMIT, OrderType.LIMIT_MAKER, OrderType.MARKET]

    def _is_request_exception_related_to_time_synchronizer(self, request_exception: Exception):
        error_description = str(request_exception)
        is_time_synchronizer_related = '"code":"50113"' in error_description
        return is_time_synchronizer_related

    def _is_order_not_found_during_status_update_error(self, status_update_exception: Exception) -> bool:
        return isinstance(status_update_exception, OKXOrderNotFoundError)

    def _is_order_not_found_during_cancelation_error(self, cancelation_exception: Exception) -> bool:
        # TODO: implement this method correctly for the connector
        # The default implementation was added when the functionality to detect not found orders was introduced in the
        # ExchangePyBase class. Also fix the unit test test_cancel_order_not_found_in_the_exchange when replacing the
        # dummy implementation
        # _place_cancel already takes care of all expected exceptions.
        return False

    def _create_web_assistants_factory(self) -> WebAssistantsFactory:
        return web_utils.build_api_factory(
            throttler=self._throttler,
            time_synchronizer=self._time_synchronizer,
            auth=self._auth,
            environment=self.okx_environment,
            domain=self.domain)

    def _create_order_book_data_source(self) -> OrderBookTrackerDataSource:
        return OkxAPIOrderBookDataSource(
            trading_pairs=self.trading_pairs,
            connector=self,
            api_factory=self._web_assistants_factory)

    def _create_user_stream_data_source(self) -> UserStreamTrackerDataSource:
        return OkxAPIUserStreamDataSource(
            auth=self._auth,
            connector=self,
            api_factory=self._web_assistants_factory)

    def _get_fee(self,
                 base_currency: str,
                 quote_currency: str,
                 order_type: OrderType,
                 order_side: TradeType,
                 amount: Decimal,
                 price: Decimal = s_decimal_NaN,
                 is_maker: Optional[bool] = None) -> TradeFeeBase:

        is_maker = is_maker or (order_type is OrderType.LIMIT_MAKER)
        fee = build_trade_fee(
            self.name,
            is_maker,
            base_currency=base_currency,
            quote_currency=quote_currency,
            order_type=order_type,
            order_side=order_side,
            amount=amount,
            price=price,
        )
        return fee

    async def _initialize_trading_pair_symbol_map(self):
        # This has to be reimplemented because the request requires an extra parameter
        try:
            exchange_info = await self._api_get(
                path_url=self.trading_pairs_request_path,
                params={"instType": "SPOT"},
            )
            self._initialize_trading_pair_symbols_from_exchange_info(exchange_info=exchange_info)
        except Exception:
            self.logger().exception("There was an error requesting exchange info.")

    def _initialize_trading_pair_symbols_from_exchange_info(self, exchange_info: Dict[str, Any]):
        mapping = bidict()
        for symbol_data in filter(okx_utils.is_exchange_information_valid, exchange_info["data"]):
            mapping[symbol_data["instId"]] = combine_to_hb_trading_pair(base=symbol_data["baseCcy"],
                                                                        quote=symbol_data["quoteCcy"])
        self._set_trading_pair_symbol_map(mapping)

    async def _place_order(self,
                           order_id: str,
                           trading_pair: str,
                           amount: Decimal,
                           trade_type: TradeType,
                           order_type: OrderType,
                           price: Decimal,
                           **kwargs) -> Tuple[str, float]:

        instrument = await self.exchange_symbol_associated_to_pair(trading_pair=trading_pair)
        data = order_payload(order_id, instrument, trade_type, order_type, price, amount, perpetual=False)

        response = await self._api_request(
            path_url=CONSTANTS.OKX_PLACE_ORDER_PATH,
            method=RESTMethod.POST,
            data=data,
            is_auth_required=True,
            limit_id=CONSTANTS.OKX_PLACE_ORDER_PATH,
        )
        return check_order_submission(response, order_id)

    async def _place_cancel(self, order_id: str, tracked_order: InFlightOrder):
        """
        This implementation specific function is called by _cancel, and returns True if successful
        """
        params = {
            "clOrdId": order_id,
            "instId": await self.exchange_symbol_associated_to_pair(tracked_order.trading_pair),
        }
        if tracked_order.exchange_order_id:
            params["ordId"] = tracked_order.exchange_order_id
        cancel_result = await self._api_post(
            path_url=CONSTANTS.OKX_ORDER_CANCEL_PATH,
            data=params,
            is_auth_required=True,
        )
        code = cancel_status_code(cancel_result, tracked_order)
        # An asynchronous cancellation still requires terminal readback.
        if code in ("0", "51400", "51401"):
            return True
        raise IOError(f"Error cancelling order {order_id} (sCode={code})")

    async def get_last_traded_prices(self, trading_pairs: List[str] = None) -> Dict[str, float]:
        params = {"instType": "SPOT"}

        if trading_pairs and len(trading_pairs) == 1:
            return {trading_pairs[0]: await self._get_last_traded_price(trading_pairs[0])}
        resp_json = await self._api_get(
            path_url=CONSTANTS.OKX_TICKERS_PATH,
            params=params,
        )
        # some markets have no last traded price, so filter them out
        last_traded_prices = {ticker["instId"]: float(ticker["last"]) for ticker in resp_json["data"] if ticker["last"]}
        return last_traded_prices

    async def _get_last_traded_price(self, trading_pair: str) -> float:
        params = {"instId": await self.exchange_symbol_associated_to_pair(trading_pair=trading_pair)}

        resp_json = await self._api_request(
            path_url=CONSTANTS.OKX_TICKER_PATH,
            params=params,
        )

        ticker_data, *_ = resp_json["data"]
        return float(ticker_data["last"])

    async def _status_polling_loop_fetch_updates(self, *, confirmation_only=False):
        other_reads = () if confirmation_only else (self._update_order_status,)
        await self._read_account_updates(self._update_all_balances, *other_reads)

    def _cancel_fill_retry(self):
        if self._fill_retry is not None:
            self._fill_retry.cancel()
            self._fill_retry = None

    def _retry_fill_confirmation(self, notifier):
        self._fill_retry = None
        if notifier is self._poll_notifier and self._fill_confirmation_pending:
            notifier.request_refresh(active=self._active_poll_notifier is notifier)

    def resolve_fill_confirmation(self, fill_received_ns, *, scope):
        # Only the controller's full two-currency check can retire this waiter.
        # Never clear the shared notifier: a full poll or wallet dispute may own it.
        key = (fill_received_ns, scope)
        # A private frame can cover both currencies while a signed read is
        # in flight. Keep the read batch intact for polling and admission.
        if (key in self._reading_fill_checks and type(fill_received_ns) is int and fill_received_ns > 0
                and isinstance(scope, tuple) and len(scope) == 3 and scope[1] in (TradeType.BUY, TradeType.SELL)):
            self._resolved_reading_fill_checks.add(key)
        if key in self._pending_fill_checks:
            self._pending_fill_checks.remove(key)
            if not self._pending_fill_checks:
                self._cancel_fill_retry()
                self._fill_confirmation_pending = False

    def fill_confirmation_scheduled(self, key):
        """A scheduling hint only. An in-flight read is not balance evidence."""
        return key in self._pending_fill_checks or key in self._reading_fill_checks

    def request_fill_confirmation(self, fill_received_ns, *, scope=None):
        # A fill can reach us before the signed wallet covers both currencies.
        # Share one bounded retry sequence across levels and the serial reader.
        new_fill = fill_received_ns > self._last_confirmation_requested_ns
        pending = self._fill_confirmation_pending
        key = (fill_received_ns, scope)
        self._resolved_reading_fill_checks.discard(key)
        if key not in self._pending_fill_checks:
            self.wallet_evidence.new_fill_request()
            self._pending_fill_checks.add(key)
        super().request_fill_confirmation(fill_received_ns)
        if new_fill:
            self._cancel_fill_retry()
            self._remaining_fill_delays = enumerate(self._fill_retry_delays)
        elif not pending:
            retry = next(self._remaining_fill_delays, None)
            if retry is not None:
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    return  # Synchronous callers retain the ordinary clock poll.
                index, delay = retry
                if (index == 0 and fill_received_ns == self._last_confirmation_requested_ns
                        and isinstance(scope, tuple) and len(scope) == 3 and scope[1] in (TradeType.BUY, TradeType.SELL)
                        and self.throttler.execute_task(CONSTANTS.OKX_BALANCE_PATH).has_capacity_for(2)):
                    delay = self.wallet_evidence.first_fill_retry_delay(self, fill_received_ns, delay)
                self._fill_retry = loop.call_later(delay, self._retry_fill_confirmation, self._poll_notifier)

    def spot_cancel_slots(self) -> Optional[Tuple[int, float]]:
        """Hint for optional depth only. Small rolling refreshes keep their normal cadence."""
        snapshot = self.throttler.execute_task(CONSTANTS.OKX_ORDER_CANCEL_PATH).capacity_snapshot()
        if snapshot is None or snapshot.next_expiry_seconds is None:
            return None
        # Keep half the scaled allowance for an urgent second withdrawal.
        # After a quiet second, reopen up to actual headroom even if earlier
        # cancellations still count against the exchange window.
        ordinary = snapshot.total // 2
        used = snapshot.total - snapshot.free
        if used * 2 < ordinary:
            return None
        quiet_in = self._cancel_burst_quiet_seconds - snapshot.idle_seconds
        if quiet_in > 0:
            return max(0, ordinary - used), min(quiet_in, snapshot.next_expiry_seconds)
        if snapshot.free < ordinary:
            return snapshot.free, snapshot.next_expiry_seconds
        return None

    def can_refresh_spot_quotes(self) -> bool:
        if self.spot_cancel_slots() is not None:
            return False
        # A rolling cancel and its replacement can each trigger a signed
        # balance read. This scheduling hint never delays a wallet read.
        if not self.wallet_refresh_busy() and self.throttler.execute_task(CONSTANTS.OKX_BALANCE_PATH).has_capacity_for(2):
            return True
        self._wallet_read_metrics.refresh_deferrals += 1
        return False

    async def _update_balances(self):
        async with self._balance_read_lock:
            # Each read consumes one batch. Progress listeners register only
            # fills still uncovered; requests during I/O belong to the next batch.
            # Keep the consumed identities until the read finishes. Clearing
            # the poll queue is not evidence that the fills have settled.
            self._reading_fill_checks = frozenset(self._pending_fill_checks)
            self._pending_fill_checks.clear()
            self._cancel_fill_retry()
            self._fill_confirmation_pending = False
            try:
                await refresh_account_balances(self, self._read_spot_wallet())
            finally:
                self._reading_fill_checks = frozenset()
                self._resolved_reading_fill_checks.clear()

    def _update_balance_from_details(self, balance_details: Dict[str, Any]):
        apply_balance_detail(self, balance_details)

    async def _update_trading_rules(self):
        # This has to be reimplemented because the request requires an extra parameter
        # TODO: Normalize the rest requests so they can be used standalone
        exchange_info = await self._api_get(
            path_url=self.trading_rules_request_path,
            params={"instType": "SPOT"},
        )
        trading_rules_list = await self._format_trading_rules(exchange_info)
        self._trading_rules.clear()
        for trading_rule in trading_rules_list:
            self._trading_rules[trading_rule.trading_pair] = trading_rule
        self._initialize_trading_pair_symbols_from_exchange_info(exchange_info=exchange_info)

    async def _format_trading_rules(self, raw_trading_pair_info: List[Dict[str, Any]]) -> List[TradingRule]:
        trading_rules = []

        for info in raw_trading_pair_info.get("data", []):
            try:
                if okx_utils.is_exchange_information_valid(exchange_info=info):
                    trading_rules.append(
                        TradingRule(
                            trading_pair=await self.trading_pair_associated_to_exchange_symbol(symbol=info["instId"]),
                            min_order_size=Decimal(info["minSz"]),
                            max_order_size=max_limit_order_size(info),
                            min_price_increment=Decimal(info["tickSz"]),
                            min_base_amount_increment=Decimal(info["lotSz"]),
                        )
                    )
            except Exception:
                self.logger().exception(f"Error parsing the trading pair rule {info}. Skipping.")
        return trading_rules

    async def _update_trading_fees(self):
        """
        Update fees information from the exchange
        """
        pass

    async def _request_order_update(self, order: InFlightOrder) -> Dict[str, Any]:
        return await self._api_get(
            path_url=CONSTANTS.OKX_ORDER_DETAILS_PATH,
            params={
                "instId": await self.exchange_symbol_associated_to_pair(order.trading_pair),
                "clOrdId": order.client_order_id,
                **({"ordId": order.exchange_order_id} if order.exchange_order_id else {})},
            is_auth_required=True,
            limit_id=CONSTANTS.OKX_ORDER_DETAILS_LIMIT_ID)

    async def _request_recovery_order_history(self, order: InFlightOrder, *, after=None, archive=False) -> Dict[str, Any]:
        symbol = await self.exchange_symbol_associated_to_pair(order.trading_pair)
        return await web_utils.request_recovery_order_history(self._api_get, order, symbol, after=after, archive=archive)

    async def _request_order_fills(self, order: InFlightOrder, *, after=None, limit=None, archive=False) -> Dict[str, Any]:
        return await self._api_get(
            path_url=CONSTANTS.OKX_TRADE_FILLS_HISTORY_PATH if archive else CONSTANTS.OKX_TRADE_FILLS_PATH,
            params={
                "instType": "SPOT",
                "instId": await self.exchange_symbol_associated_to_pair(order.trading_pair),
                "ordId": await order.get_exchange_order_id(),
                **({"after": after} if after is not None else {}),
                **({"limit": str(limit)} if limit is not None else {})},
            is_auth_required=True)

    async def _all_trade_updates_for_order(self, order: InFlightOrder, *, reconcile=False) -> List[TradeUpdate]:
        trade_updates = []
        async for page in self._trade_update_pages(order, reconcile=reconcile):
            trade_updates.extend(page)
        return trade_updates

    async def _trade_update_pages(self, order: InFlightOrder, *, strict=False, reconcile=False, on_invalid=None):
        if order.exchange_order_id is not None:
            async for page in self._fill_pages_for_order(order, reconcile=reconcile):
                updates, invalid = [], 0
                for row in page:
                    try:
                        updates.append(self._trade_update_from_fill(order, row))
                    except (KeyError, ValueError, TypeError, ArithmeticError):
                        if strict:
                            raise OKXFillHistoryIncomplete('OKX spot fill history could not be verified.') from None
                        invalid += 1
                if invalid:
                    if on_invalid is not None:
                        on_invalid()
                    self.logger().warning("Ignored %s invalid OKX fills for %s.", invalid, order.client_order_id)
                yield updates

    def _trade_update_from_fill(self, order: InFlightOrder, fill_data) -> TradeUpdate:
        if (fill_data.get("instId") != order.trading_pair or fill_data.get("side") != order.trade_type.name.lower()
                or fill_data.get("clOrdId") not in (None, "", order.client_order_id)):
            raise ValueError("OKX fill does not match the tracked instrument, side or client order ID")
        amount = Decimal(fill_data["fillSz"])
        price = Decimal(fill_data["fillPx"])
        fee_amount = -Decimal(fill_data["fee"])
        currency = fill_data["feeCcy"]
        timestamp = fill_timestamp(fill_data, 'ts')
        trade_id = fill_data["tradeId"]
        if (not amount.is_finite() or amount <= 0 or not price.is_finite() or price <= 0
                or not fee_amount.is_finite() or not currency or timestamp <= 0 or not trade_id):
            raise ValueError("Invalid OKX fill values")
        fee = TradeFeeBase.new_spot_fee(
            fee_schema=self.trade_fee_schema(), trade_type=order.trade_type,
            percent_token=currency, flat_fees=[TokenAmount(amount=fee_amount, token=currency)])
        return TradeUpdate(
            trade_id=str(trade_id), client_order_id=order.client_order_id,
            exchange_order_id=str(fill_data["ordId"]), trading_pair=order.trading_pair, fee=fee,
            fill_base_amount=amount, fill_quote_amount=amount * price, fill_price=price, fill_timestamp=timestamp)

    async def _request_order_status(self, tracked_order: InFlightOrder) -> OrderUpdate:
        try:
            order_data = order_status_data(await self._request_order_update(order=tracked_order), tracked_order)
        except OKXOrderNotFoundError:
            from hummingbot.connector.markets_recorder import MarketsRecorder
            from hummingbot.core.order_submission_guard import acknowledged_managed_order

            recorder = MarketsRecorder.service_recorder_for(self)
            cleanup_history = (recorder is not None and recorder.cleanup_operation_id is not None
                               and tracked_order.exchange_order_id
                               and tracked_order.exchange_order_id == getattr(tracked_order, '_cleanup_history_exchange_id', None)
                               and tracked_order.order_type.is_limit_type())
            if not cleanup_history and not acknowledged_managed_order(tracked_order):
                raise
            from hummingbot.core.automatic_recovery import decode_order_evidence, read_terminal_order_history
            if self._order_tracker.fetch_tracked_order(tracked_order.client_order_id) is tracked_order:
                # Keep polling promptly even when the history request itself is unavailable.
                await self._order_tracker.process_order_not_found(tracked_order.client_order_id)
            order_data = await read_terminal_order_history(self, tracked_order)
            native_type = CONSTANTS.ORDER_TYPE_MAP[tracked_order.order_type] if cleanup_history else 'post_only'
            decode_order_evidence(self, tracked_order, order_data, native_order_type=native_type)
            update = self._order_update_from_data(tracked_order, order_data)
            return update._replace(misc_updates={**(update.misc_updates or {}), 'venue_order': order_data, 'spot_terminal_history': True})
        validate_cleanup_order(self, tracked_order, order_data)
        if not matches_order_market(order_data, tracked_order):
            raise IOError('OKX Spot order status did not match the requested instrument or side.')
        return self._order_update_from_data(tracked_order, order_data)

    def _order_update_from_data(self, tracked_order: InFlightOrder, order_data) -> OrderUpdate:
        """Convert the same validated native status for polling or terminal proof."""
        new_state = CONSTANTS.ORDER_STATE[order_data["state"]]

        order_update = OrderUpdate(
            client_order_id=tracked_order.client_order_id,
            exchange_order_id=str(order_data["ordId"]),
            trading_pair=tracked_order.trading_pair,
            update_timestamp=int(order_data["uTime"]) * 1e-3,
            new_state=new_state,
            misc_updates=order_update_evidence(tracked_order, order_data),
        )
        return order_update

    async def _user_stream_event_listener(self):
        async for stream_message in self._iter_user_event_queue():
            try:
                args = stream_message.get("arg", {})
                channel = args.get("channel", None)

                if channel == CONSTANTS.OKX_WS_ORDERS_CHANNEL:
                    for data in stream_message.get("data", []):
                        await apply_order_event(self, data, CONSTANTS.ORDER_STATE, self._trade_update_from_fill)

                elif channel == CONSTANTS.OKX_WS_ACCOUNT_CHANNEL:
                    for data in stream_message.get("data", []):
                        apply_private_account_update(self, data)

            except asyncio.CancelledError:
                raise
            except Exception:
                self.logger().exception("Unexpected error in user stream listener loop.")
                await self._sleep(5.0)
