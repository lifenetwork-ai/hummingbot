import asyncio
import hashlib
import json
import math
import time
from collections import defaultdict
from decimal import Decimal
from time import monotonic_ns
from typing import Any, Dict, List, NamedTuple, Optional, Tuple, Union

from bidict import bidict

import hummingbot.connector.derivative.okx_perpetual.okx_perpetual_constants as CONSTANTS
import hummingbot.connector.derivative.okx_perpetual.okx_perpetual_utils as okx_utils
from hummingbot.connector.derivative.okx_perpetual import okx_perpetual_web_utils as web_utils
from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_api_order_book_data_source import (
    OkxPerpetualAPIOrderBookDataSource,
)
from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_auth import OkxPerpetualAuth
from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_user_stream_data_source import (
    OkxPerpetualUserStreamDataSource,
)
from hummingbot.connector.derivative.position import Position
from hummingbot.connector.exchange.okx.okx_web_utils import request_recovery_order_history
from hummingbot.connector.okx_account_observations import (
    PositionConfirmation,
    apply_balance_detail,
    apply_private_account_update,
    observe_account_identity,
    optional_decimal,
    record_account_uid,
    refresh_account_balances,
    valid_account_time,
    venue_update_ms,
)
from hummingbot.connector.okx_account_poll import OKXAccountPolling, swap_contract_size, swap_position_rows
from hummingbot.connector.okx_order_status import (
    FILL_PAGE_SIZE,
    OKX_RATE_LIMIT_CODE,
    OKXFillHistoryIncomplete,
    OKXOrderNotFoundError,
    OKXRateLimitError,
    apply_order_event,
    cancel_status_code,
    check_order_submission,
    fill_pages,
    fill_timestamp,
    matches_order_market,
    matches_tracked_order,
    max_limit_order_size,
    order_status_data,
    order_update_evidence,
    validate_cleanup_order,
)
from hummingbot.connector.okx_order_terms import order_payload
from hummingbot.connector.perpetual_derivative_py_base import PerpetualDerivativePyBase
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.connector.utils import combine_to_hb_trading_pair
from hummingbot.core.api_throttler.data_types import RateLimit
from hummingbot.core.data_type.common import OrderType, PositionAction, PositionMode, PositionSide, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderUpdate, TradeUpdate
from hummingbot.core.data_type.order_book_tracker_data_source import OrderBookTrackerDataSource
from hummingbot.core.data_type.trade_fee import TokenAmount, TradeFeeBase
from hummingbot.core.data_type.user_stream_tracker_data_source import UserStreamTrackerDataSource
from hummingbot.core.funding_sync import HISTORY_MS, OVERLAP_MS, RECENT_HISTORY_MS, RECENT_MS
from hummingbot.core.order_submission_guard import SubmissionBlocked
from hummingbot.core.utils.async_utils import safe_gather
from hummingbot.core.utils.estimate_fee import build_perpetual_trade_fee
from hummingbot.core.web_assistant.connections.data_types import RESTMethod
from hummingbot.core.web_assistant.rest_assistant import RESTErrorPolicy
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory

s_decimal_NaN = Decimal("nan")
s_decimal_0 = Decimal(0)


class HedgeModeObservation(NamedTuple):
    """Fence reads crossing a mode conflict and pushes older than the conflicting update."""
    venue_ms: int
    awaiting_snapshot: bool
    conflict: tuple


class HedgeQuantityConflict(NamedTuple):
    """The largest observed trade ID at this venue timestamp survives unnumbered pushes."""

    amount: Decimal
    trade_id: Optional[int]
    confirmed_absent: bool = False


class LegacyFundingSettlement(NamedTuple):
    bills: Dict[str, Decimal]
    rate: Decimal


class OkxPerpetualDerivative(OKXAccountPolling, PerpetualDerivativePyBase):

    web_utils = web_utils
    requires_explicit_order_not_found = True
    uses_exchange_ack_timestamp = True
    # OKX seeds merge cached, timestamped observations for pairs still initializing.
    _listen_for_funding_during_seed = True

    def __init__(
        self,
        balance_asset_limit: Optional[Dict[str, Dict[str, Decimal]]] = None,
        rate_limits_share_pct: Decimal = Decimal("100"),
        okx_perpetual_api_key: str = None,
        okx_perpetual_secret_key: str = None,
        okx_perpetual_passphrase: str = None,
        trading_pairs: Optional[List[str]] = None,
        trading_required: bool = True,
        domain: str = CONSTANTS.DEFAULT_DOMAIN,
    ):

        self.okx_perpetual_api_key = okx_perpetual_api_key
        self.okx_perpetual_secret_key = okx_perpetual_secret_key
        self.okx_perpetual_passphrase = okx_perpetual_passphrase
        self._trading_required = trading_required
        self._trading_pairs = trading_pairs
        from hummingbot.connector.okx_environment import OKXEnvironment
        if domain not in CONSTANTS.REST_URLS:
            raise ValueError("Unsupported OKX perpetual domain")
        self.okx_environment = OKXEnvironment.load(legacy_demo=domain == CONSTANTS.DEMO_DOMAIN)
        if domain == CONSTANTS.AWS_DOMAIN and (self.okx_environment.mode != "live" or self.okx_environment.site != "www"):
            raise ValueError("AWS domain supports only the global live environment")
        self._domain = domain if domain == CONSTANTS.AWS_DOMAIN else self.okx_environment.perpetual_domain
        self.trading_environment = self.okx_environment.mode
        self._last_trade_history_ms: Dict[str, int] = {}
        self._legacy_funding_settlements: Dict[str, LegacyFundingSettlement] = {}
        self._legacy_funding_identity_lock = asyncio.Lock()
        self._legacy_funding_poll_locks = defaultdict(asyncio.Lock)
        self._file_funding_recorder = None
        self._file_funding_started_ms: Dict[str, int] = {}
        self._contract_sizes = {}
        self.position_observations = {}
        self._confirmed_position_mode = None
        self.position_snapshot_times = {}
        self.position_absence_times = {}
        self._position_event_versions = {}
        # Pair-wide invalidation requires a complete signed read. Remember only
        # the latest private change per key while that read is outstanding.
        self._position_rechecks = {}
        self._position_mode_versions = {}
        self._position_key_versions = {}
        self.position_update_ms = {}
        self._position_trade_ids = {}
        self.position_fill_confirmations = {}
        self._post_only_close_cancel_ms = {}
        self._position_read_lock = asyncio.Lock()

        super().__init__(balance_asset_limit, rate_limits_share_pct)

    @property
    def authenticator(self) -> OkxPerpetualAuth:
        return OkxPerpetualAuth(self.okx_perpetual_api_key,
                                self.okx_perpetual_secret_key,
                                self.okx_perpetual_passphrase,
                                self._time_synchronizer)

    @property
    def name(self) -> str:
        return CONSTANTS.EXCHANGE_NAME

    @property
    def rate_limits_rules(self) -> List[RateLimit]:
        return web_utils.build_rate_limits(self.trading_pairs, domain=self._domain)

    @property
    def domain(self) -> str:
        return self._domain

    @property
    def client_order_id_max_length(self) -> int:
        return CONSTANTS.MAX_ID_LEN

    @property
    def client_order_id_prefix(self) -> str:
        return CONSTANTS.CLIENT_ID_PREFIX

    @property
    def trading_rules_request_path(self) -> str:
        return CONSTANTS.REST_GET_INSTRUMENTS[CONSTANTS.ENDPOINT]

    @property
    def trading_pairs_request_path(self) -> str:
        return CONSTANTS.REST_GET_INSTRUMENTS[CONSTANTS.ENDPOINT]

    @property
    def check_network_request_path(self) -> str:
        return CONSTANTS.REST_SERVER_TIME[CONSTANTS.ENDPOINT]

    @property
    def trading_pairs(self):
        return self._trading_pairs

    @property
    def is_cancel_request_in_exchange_synchronous(self) -> bool:
        return False

    @property
    def is_trading_required(self) -> bool:
        return self._trading_required

    @property
    def funding_fee_poll_interval(self) -> int:
        return 120

    @property
    def order_position_mode(self):
        # One-way is also the default before the first signed account read.
        return self._confirmed_position_mode or (PositionMode.HEDGE if self.position_mode == PositionMode.HEDGE else None)

    def _format_amount_to_size(self, trading_pair, amount: Decimal) -> Decimal:
        return amount / self._contract_sizes[trading_pair]

    def _format_size_to_amount(self, trading_pair, size: Decimal) -> Decimal:
        return size * self._contract_sizes[trading_pair]

    def supported_order_types(self) -> List[OrderType]:
        """
        :return a list of OrderType supported by this connector
        """
        # TODO: Check if it's market or limit_maker
        return [OrderType.LIMIT, OrderType.MARKET, OrderType.LIMIT_MAKER]

    def supported_position_modes(self) -> List[PositionMode]:
        return [PositionMode.ONEWAY, PositionMode.HEDGE]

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
        return False

    async def _make_trading_pairs_request(self) -> Any:
        params = {"instType": "SWAP"}
        exchange_info = await self._api_get(path_url=self.trading_pairs_request_path, params=params)
        return exchange_info

    def _create_web_assistants_factory(self) -> WebAssistantsFactory:
        return web_utils.build_api_factory(
            throttler=self._throttler,
            time_synchronizer=self._time_synchronizer,
            auth=self._auth,
            domain=self._domain,
            environment=self.okx_environment,
        )

    def _create_order_book_data_source(self) -> OrderBookTrackerDataSource:
        return OkxPerpetualAPIOrderBookDataSource(
            self.trading_pairs,
            connector=self,
            api_factory=self._web_assistants_factory,
            domain=self._domain,
        )

    def mark_price_observation(self, trading_pair):
        return self._orderbook_ds.mark_price_observation(trading_pair)

    def _create_user_stream_data_source(self) -> UserStreamTrackerDataSource:
        return OkxPerpetualUserStreamDataSource(
            auth=self._auth,
            api_factory=self._web_assistants_factory,
            domain=self._domain,
        )

    def get_buy_collateral_token(self, trading_pair: str) -> str:
        trading_rule: TradingRule = self._trading_rules[trading_pair]
        return trading_rule.buy_order_collateral_token

    def get_sell_collateral_token(self, trading_pair: str) -> str:
        trading_rule: TradingRule = self._trading_rules[trading_pair]
        return trading_rule.sell_order_collateral_token

    async def start_network(self):
        """
        Override to ensure pair-specific rate limits are registered before starting network.
        This handles the case where trading pairs are added to _trading_pairs directly
        (e.g., by market_data_provider) without going through add_trading_pair.
        """
        # Register rate limits for all current trading pairs before network starts
        if self._trading_pairs:
            pair_rate_limits = web_utils._build_private_pair_specific_rate_limits(self._trading_pairs)
            self._throttler.add_rate_limits(pair_rate_limits)

        await super().start_network()

    async def stop_network(self):
        try:
            await super().stop_network()
        finally:
            self._legacy_funding_settlements.clear()
            self._file_funding_started_ms.clear()

    async def add_trading_pair(self, trading_pair: str) -> bool:
        """
        Dynamically adds a trading pair to the OKX perpetual connector.
        Overrides base method to register pair-specific rate limits before adding the pair.

        :param trading_pair: the trading pair to add (e.g., "BTC-USDT")
        :return: True if the pair was added successfully, False otherwise
        """
        # Register pair-specific rate limits for the new trading pair
        pair_rate_limits = web_utils._build_private_pair_specific_rate_limits([trading_pair])
        self._throttler.add_rate_limits(pair_rate_limits)

        # Call the parent implementation
        return await super().add_trading_pair(trading_pair)

    def _get_fee(self,
                 base_currency: str,
                 quote_currency: str,
                 order_type: OrderType,
                 order_side: TradeType,
                 position_action: PositionAction,
                 amount: Decimal,
                 price: Decimal = s_decimal_NaN,
                 is_maker: Optional[bool] = None) -> TradeFeeBase:
        is_maker = is_maker or False
        # TODO: Check if replacing build_trade_fee by build_perpetual_trade_fee is correct. ExchangePyBase has
        # different signature from PerpetualDerivativePyBase
        fee = build_perpetual_trade_fee(
            self.name,
            is_maker,
            base_currency=base_currency,
            quote_currency=quote_currency,
            order_type=order_type,
            order_side=order_side,
            position_action=position_action,
            amount=amount,
            price=price,
        )
        return fee

    async def _initialize_trading_pair_symbol_map(self):
        # This has to be reimplemented because the request requires an extra parameter
        try:
            exchange_info = await self._api_get(
                path_url=self.trading_pairs_request_path,
                params={"instType": "SWAP"},
            )
            self._initialize_trading_pair_symbols_from_exchange_info(exchange_info=exchange_info)
        except Exception:
            self.logger().exception("There was an error requesting exchange info.")

    async def _place_order(
        self,
        order_id: str,
        trading_pair: str,
        amount: Decimal,
        trade_type: TradeType,
        order_type: OrderType,
        price: Decimal,
        position_action: PositionAction = PositionAction.NIL,
        **kwargs,
    ) -> Tuple[str, float]:
        if position_action == PositionAction.NIL:
            raise NotImplementedError
        ex_trading_pair = await self.exchange_symbol_associated_to_pair(trading_pair)
        data = order_payload(order_id, ex_trading_pair, trade_type, order_type, price,
                             self._format_amount_to_size(trading_pair, amount), perpetual=True,
                             position_action=position_action, position_mode=self.position_mode)

        response = await self._api_post(
            path_url=CONSTANTS.REST_PLACE_ACTIVE_ORDER[CONSTANTS.ENDPOINT],
            data=data,
            is_auth_required=True,
            trading_pair=ex_trading_pair,
            headers={"referer": CONSTANTS.HBOT_BROKER_ID},
            **kwargs,
        )

        return check_order_submission(response, order_id)

    async def _place_cancel(self, order_id: str, tracked_order: InFlightOrder):
        data = {"instId": await self.exchange_symbol_associated_to_pair(tracked_order.trading_pair)}
        if tracked_order.exchange_order_id:
            data["ordId"] = tracked_order.exchange_order_id
        if tracked_order.client_order_id:
            data["clOrdId"] = tracked_order.client_order_id
        cancel_result = await self._api_post(
            path_url=CONSTANTS.REST_CANCEL_ACTIVE_ORDER[CONSTANTS.ENDPOINT],
            data=data,
            is_auth_required=True,
            trading_pair=tracked_order.trading_pair,
        )
        code = cancel_status_code(cancel_result, tracked_order)
        # The asynchronous tracker still requires WS/REST terminal-state readback.
        if code in (
            CONSTANTS.RET_CODE_OK,
            CONSTANTS.RET_CODE_CANCEL_FAILED_BECAUSE_ORDER_NOT_EXISTS,
            CONSTANTS.RET_CODE_CANCEL_FAILED_BECAUSE_ORDER_NOT_ACTIVE,
            CONSTANTS.RET_CODE_ORDER_ALREADY_CANCELLED,
        ):
            return True
        raise IOError(f"Error cancelling order {order_id} (sCode={code})")

    async def _get_last_traded_price(self, trading_pair: str) -> float:
        params = {"uly": trading_pair, "instType": "SWAP"}

        resp_json = await self._api_get(
            path_url=CONSTANTS.REST_LATEST_SYMBOL_INFORMATION[CONSTANTS.ENDPOINT],
            params=params,
        )

        return self._parse_last_traded_prices(resp_json.get("data"), [trading_pair])[trading_pair]

    async def get_last_traded_prices(self, trading_pairs: List[str] = None) -> Dict[str, float]:
        if trading_pairs is not None and not trading_pairs:
            return {}
        params = {"instType": "SWAP"}

        resp_json = await self._api_get(
            path_url=CONSTANTS.REST_LATEST_SYMBOL_INFORMATION[CONSTANTS.ENDPOINT],
            params=params,
        )

        return self._parse_last_traded_prices(resp_json.get("data"), trading_pairs)

    @staticmethod
    def _parse_last_traded_prices(tickers, trading_pairs=None) -> Dict[str, float]:
        if not isinstance(tickers, list):
            raise IOError("Invalid OKX perpetual ticker response: expected a data list.")
        requested = set(trading_pairs) if trading_pairs is not None else None
        prices = {}
        for ticker in tickers:
            if not isinstance(ticker, dict):
                continue
            symbol = ticker.get("instId")
            if not isinstance(symbol, str) or not symbol.endswith("-SWAP"):
                continue
            pair = symbol.removesuffix("-SWAP")
            if not pair or (requested is not None and pair not in requested):
                continue
            raw_price = ticker.get("last")
            if isinstance(raw_price, bool):
                continue
            try:
                price = float(raw_price)
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(price) and price > 0:
                prices[pair] = price
        if not prices:
            # An empty result would leave requested books stale and hot-loop
            # the REST fallback. Preserve its existing unavailable/backoff path.
            raise IOError("No usable OKX perpetual last trade prices in response.")
        return prices

    async def _update_balances(self):
        async with self._balance_read_lock:
            await refresh_account_balances(self, self._api_get(
                path_url=CONSTANTS.REST_GET_WALLET_BALANCE[CONSTANTS.ENDPOINT], is_auth_required=True))

    def _update_balance_from_details(self, balance_details: Dict[str, Any]):
        apply_balance_detail(self, balance_details)

    async def _update_trading_rules(self):
        # This has to be reimplemented because the request requires an extra parameter
        exchange_info = await self._api_get(
            path_url=self.trading_rules_request_path,
            is_auth_required=False,
            params={"instType": "SWAP"},
        )
        trading_rules_list = await self._format_trading_rules(exchange_info)
        self._trading_rules.clear()
        for trading_rule in trading_rules_list:
            self._trading_rules[trading_rule.trading_pair] = trading_rule
        self._initialize_trading_pair_symbols_from_exchange_info(exchange_info=exchange_info)

    async def _format_trading_rules(self, instrument_info_dict: Dict[str, Any]) -> List[TradingRule]:
        """
        Converts JSON API response into a local dictionary of trading rules.
        :param instrument_info_dict: The JSON API response.
        :returns: A dictionary of trading pair to its respective TradingRule.
        """
        trading_rules = {}
        for rule in instrument_info_dict["data"]:
            try:
                if okx_utils.is_exchange_information_valid(rule):
                    trading_pair = combine_to_hb_trading_pair(rule['ctValCcy'], rule['settleCcy'])
                    contract_size = swap_contract_size(rule)
                    self._contract_sizes[trading_pair] = contract_size
                    minimum_order_quantity = Decimal(rule["minSz"])
                    min_order_size = minimum_order_quantity * contract_size

                    min_price_increment = Decimal(rule["tickSz"])

                    lot_size = Decimal(rule["lotSz"])
                    min_base_amount_increment = lot_size * contract_size

                    collateral_token = rule["settleCcy"]
                    trading_rules[trading_pair] = TradingRule(
                        trading_pair=trading_pair,
                        min_order_size=Decimal(str(min_order_size)),
                        max_order_size=max_limit_order_size(rule, contract_size),
                        min_price_increment=Decimal(str(min_price_increment)),
                        min_base_amount_increment=Decimal(str(min_base_amount_increment)),
                        buy_order_collateral_token=collateral_token,
                        sell_order_collateral_token=collateral_token,
                    )
            except Exception:
                self.logger().exception(f"Error parsing the trading pair rule: {rule}. Skipping...")
        return list(trading_rules.values())

    async def _update_trading_fees(self):
        pass

    async def _request_recovery_order_history(self, order: InFlightOrder, *, after=None, archive=False) -> Dict[str, Any]:
        symbol = await self.exchange_symbol_associated_to_pair(order.trading_pair)
        return await request_recovery_order_history(self._api_get, order, symbol, inst_type='SWAP', after=after, archive=archive)

    async def _request_order_fills(self, order: InFlightOrder, *, after=None, limit=None, archive=False) -> Dict[str, Any]:
        exchange_symbol = await self.exchange_symbol_associated_to_pair(trading_pair=order.trading_pair)
        body_params = {
            "instType": "SWAP",
            "ordId": order.exchange_order_id,
            "instId": exchange_symbol,
            **({"after": after} if after is not None else {}),
            **({"limit": str(limit)} if limit is not None else {}),
        }
        if not archive:
            body_params["clOrdId"] = order.client_order_id
        return await self._api_get(
            path_url=CONSTANTS.REST_USER_TRADE_HISTORY if archive else CONSTANTS.REST_USER_TRADE_RECORDS[CONSTANTS.ENDPOINT],
            params=body_params,
            is_auth_required=True,
            trading_pair=order.trading_pair,
        )

    async def _all_trade_updates_for_order(self, order: InFlightOrder, *, reconcile=False) -> List[TradeUpdate]:
        trade_updates = []
        async for page in self._trade_update_pages(order, reconcile=reconcile):
            trade_updates.extend(page)
        return trade_updates

    async def _trade_update_pages(self, order: InFlightOrder, *, strict=False, reconcile=False, on_invalid=None):
        if order.exchange_order_id is not None:
            async for page in self._fill_pages_for_order(order, reconcile=reconcile):
                updates = []
                for row in page:
                    try:
                        updates.append(self._parse_trade_update(row, order))
                    except (KeyError, ValueError, TypeError, ArithmeticError):
                        if strict:
                            raise OKXFillHistoryIncomplete('OKX perpetual fill history could not be verified.') from None
                        if on_invalid is not None:
                            on_invalid()
                        self.logger().warning("Ignored invalid OKX perpetual fill for %s.", order.client_order_id)
                yield updates

    def _parse_trade_update(self, trade_msg: Dict, tracked_order: InFlightOrder) -> TradeUpdate:
        position_side = trade_msg["posSide"]
        if (not matches_tracked_order(trade_msg, tracked_order)
                or not matches_order_market(trade_msg, tracked_order, instrument_suffix='-SWAP',
                                            position_mode=self.order_position_mode)):
            raise ValueError("OKX perpetual fill does not match the tracked order")
        position_action = tracked_order.position
        if position_side != 'net':
            opens = (tracked_order.trade_type is TradeType.BUY) == (position_side == 'long')
            action = PositionAction.OPEN if opens else PositionAction.CLOSE
            if position_action not in (PositionAction.NIL, action):
                raise ValueError("OKX perpetual fill conflicts with the tracked hedge leg")
            position_action = action
        elif position_action == PositionAction.NIL:
            position_action = PositionAction.CLOSE

        trade_id, currency = trade_msg['tradeId'], trade_msg['feeCcy']
        size, price, fee_amount = (Decimal(trade_msg[key]) for key in ('fillSz', 'fillPx', 'fee'))
        stamp = fill_timestamp(trade_msg, 'ts')
        if (not size.is_finite() or size <= 0 or not price.is_finite() or price <= 0
                or not fee_amount.is_finite() or not currency or not trade_id or stamp <= 0):
            raise ValueError("Invalid OKX perpetual fill values")
        fill_base_amount = self._format_size_to_amount(tracked_order.trading_pair, size)

        fee = TradeFeeBase.new_perpetual_fee(
            fee_schema=self.trade_fee_schema(),
            position_action=position_action,
            percent_token=currency,
            flat_fees=[TokenAmount(amount=-fee_amount, token=currency)]
        )

        trade_update: TradeUpdate = TradeUpdate(
            trade_id=str(trade_id),
            client_order_id=tracked_order.client_order_id,
            exchange_order_id=str(trade_msg["ordId"]),
            trading_pair=tracked_order.trading_pair,
            fee=fee,
            fill_base_amount=fill_base_amount,
            fill_quote_amount=price * fill_base_amount,
            fill_price=price,
            fill_timestamp=stamp,
        )
        return trade_update

    async def _request_order_status(self, tracked_order: InFlightOrder) -> OrderUpdate:
        updated_order_data = await self._request_order_update(order=tracked_order)

        order_data = order_status_data(updated_order_data, tracked_order)
        validate_cleanup_order(self, tracked_order, order_data)
        if not matches_order_market(order_data, tracked_order, instrument_suffix='-SWAP',
                                    position_mode=self.order_position_mode):
            raise IOError('OKX perpetual order status did not match the requested instrument, side or position leg.')
        new_state = CONSTANTS.ORDER_STATE[order_data["state"]]

        order_update = OrderUpdate(
            client_order_id=tracked_order.client_order_id,
            exchange_order_id=str(order_data["ordId"]),
            trading_pair=tracked_order.trading_pair,
            update_timestamp=int(order_data["uTime"]) / 1000,
            new_state=new_state,
            misc_updates=order_update_evidence(tracked_order, order_data),
        )
        return order_update

    async def _request_order_update(self, order: InFlightOrder) -> Dict[str, Any]:
        response = await self._api_get(
            path_url=CONSTANTS.REST_QUERY_ACTIVE_ORDER[CONSTANTS.ENDPOINT],
            params={
                "instId": await self.exchange_symbol_associated_to_pair(order.trading_pair),
                "clOrdId": order.client_order_id,
                **({"ordId": order.exchange_order_id} if order.exchange_order_id else {})},
            is_auth_required=True)
        if getattr(order, '_managed_recovery_order', False) is True:
            try:
                order_data = order_status_data(response, order)
            except OSError:
                # Callers of the raw endpoint interpret the response themselves.
                return response
            self._observe_post_only_close_cancel(order, order_data)
        return response

    def post_only_close_cancel_ms(self, trading_pair: str, side: TradeType) -> Optional[int]:
        return self._post_only_close_cancel_ms.get((trading_pair, side))

    def _observe_post_only_close_cancel(self, order: InFlightOrder, data: Dict[str, Any]):
        from hummingbot.core.okx_fill_proof import matches_close_book_cancel

        if getattr(order, '_managed_recovery_order', False) is not True or not matches_close_book_cancel(self, order, data):
            return
        rejected_at = venue_update_ms(data)
        if rejected_at is None:
            return
        key = (order.trading_pair, order.trade_type)
        if rejected_at > self._post_only_close_cancel_ms.get(key, 0):
            self._post_only_close_cancel_ms[key] = rejected_at

    async def _user_stream_event_listener(self):
        """
        Listens to message in _user_stream_tracker.user_stream queue.
        """
        async for event_message in self._iter_user_event_queue():
            try:
                endpoint = web_utils.endpoint_from_message(event_message)
                payload = web_utils.payload_from_message(event_message)
                if endpoint == "subscribe":
                    continue
                if endpoint == "error":
                    self.logger().error(f"Error message received from user stream: {payload}.")
                    continue
                if endpoint == CONSTANTS.WS_POSITIONS_CHANNEL:
                    for position_msg in payload:
                        if not isinstance(position_msg, dict):
                            continue
                        try:
                            await self._process_account_position_event(position_msg)
                        except (KeyError, TypeError, ValueError, ArithmeticError, OSError) as error:
                            self.logger().warning(f"Invalid position update for {position_msg.get('instId')}: {error}")
                elif endpoint == CONSTANTS.WS_ORDERS_CHANNEL:
                    for order_msg in payload:
                        await self._process_order_event_message(order_msg)
                elif endpoint == CONSTANTS.WS_ACCOUNT_CHANNEL:
                    for wallet_msg in payload:
                        self._process_wallet_event_message(wallet_msg)
                elif endpoint is None:
                    self.logger().error(f"Could not extract endpoint from {event_message}.")
                    raise ValueError
            except asyncio.CancelledError:
                raise
            except Exception:
                self.logger().exception("Unexpected error in user stream listener loop.")
                await self._sleep(5.0)

    def request_position_refresh(self):
        """Coalesce a signed position read on the native poll worker."""
        return self._poll_notifier.request_refresh(active=self._active_poll_notifier is self._poll_notifier)

    async def _status_polling_loop_fetch_updates(self, *, confirmation_only=False):
        other_reads = () if confirmation_only else (self._update_trade_history, self._update_order_status, self._update_balances)
        await self._read_account_updates(self._update_positions, *other_reads)

    async def _update_trade_history(self):
        results = await safe_gather(*(self._update_pair_trade_history(pair) for pair in tuple(self._trading_pairs)),
                                    return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result

    async def _update_pair_trade_history(self, trading_pair):
        symbol = await self.exchange_symbol_associated_to_pair(trading_pair)
        params = {"instId": symbol, "limit": FILL_PAGE_SIZE}
        if trading_pair in self._last_trade_history_ms:
            # Keep the same overlap on every page of this read.
            params["begin"] = self._last_trade_history_ms[trading_pair] // 1000 * 1000

        def request_page(**cursor):
            return self._api_get(path_url=CONSTANTS.REST_USER_TRADE_RECORDS[CONSTANTS.ENDPOINT],
                                 params={**params, **cursor}, is_auth_required=True, trading_pair=trading_pair)

        pages = fill_pages(request_page)
        latest = 0
        complete = True
        while True:
            try:
                page = await anext(pages, None)
            except Exception as error:
                self.logger().network(
                    f"Error fetching fill history for {trading_pair}: {error}.",
                    app_warning_msg=f"Failed to fetch fill history for {trading_pair}."
                )
                return
            if page is None:
                break
            batches = {}
            for trade in page:
                try:
                    stamp = int(trade['ts'])
                except (KeyError, ValueError, TypeError, ArithmeticError):
                    complete = False
                    continue
                if await self._process_trade_event_message(trade, batches=batches) is False:
                    complete = False
                latest = max(latest, stamp)
            for order, updates in batches.values():
                if not await self._order_tracker.apply_trade_updates(order, updates):
                    complete = False
        if complete and latest:
            self._last_trade_history_ms[trading_pair] = max(latest, self._last_trade_history_ms.get(trading_pair, 0))

    async def reconcile_position_snapshot(self):
        """Require a fresh, complete signed read before comparing restored exposure."""
        async with self._set_position_mode_lock:
            async with self._position_read_lock:
                if self._confirmed_position_mode is None and not self._position_mode_versions:
                    mode = await self._fetch_account_position_mode()
                    if mode is None:
                        raise SubmissionBlocked('OKX perpetual account position mode is unavailable.')
                    if mode != self.position_mode:
                        if self._position_mode_versions:
                            raise TimeoutError('OKX perpetual position mode observations changed during reconciliation.')
                        # Quantities read before mode confirmation are provisional.
                        # Keep them visible until a complete signed snapshot replaces them.
                        for pair in self.trading_pairs:
                            self._invalidate_position_evidence(pair)
                        self._perpetual_trading.set_position_mode(mode)
                self._fill_confirmation_pending = False
                await self._read_positions(require_snapshot=True)
            return self.position_mode, frozenset(self.trading_pairs), self._position_mode_versions.copy()

    def position_snapshot_is_current(self, proof):
        mode, pairs, observations = proof
        return (self.position_mode == mode == self._confirmed_position_mode and pairs == set(self.trading_pairs)
                and pairs <= self.position_snapshot_times.keys() and self._position_mode_versions == observations)

    async def _update_positions(self, *, require_snapshot=False):
        # Startup/recovery callers share the same native reader as polling.
        # An older REST response must not arrive after a newer one and renew
        # its obsolete absence evidence.
        async with self._position_read_lock:
            self._fill_confirmation_pending = False
            await self._read_positions(require_snapshot=require_snapshot)

    async def _account_position_snapshot(self, symbols):
        if not symbols:
            raise ValueError("OKX perpetual position snapshot has no configured instruments.")
        # A pair-filtered response cannot rule out untracked account exposure.
        rows = {symbol: [] for symbol in symbols}
        for instrument, amount, row in await self._read_account_swap_positions():
            if instrument in rows:
                rows[instrument].append(row)
            elif amount:
                raise SubmissionBlocked("OKX perpetual account has an open position outside the configured instruments.")
        return rows

    async def _read_positions(self, *, require_snapshot=False):
        """
        Retrieves all positions using the REST API.
        """
        pairs = tuple(self._trading_pairs)
        versions = {pair: self._position_event_versions.get(pair, 0) for pair in pairs}
        mode = self.position_mode
        mode_versions = self._position_mode_versions.copy()
        key_versions = self._position_key_versions.copy()
        started_ns = monotonic_ns()
        symbols = {pair: await self.exchange_symbol_associated_to_pair(pair) for pair in pairs}
        if require_snapshot:
            # An empty position response cannot resolve a conflicting account
            # mode, even if an ordinary position poll already refreshed it.
            if (mode_versions or self._confirmed_position_mode != mode) and await self._fetch_account_position_mode() != mode:
                raise SubmissionBlocked('OKX perpetual account position mode does not match the configured mode.')
            try:
                rows = await self._account_position_snapshot(symbols.values())
            except ValueError:
                for pair in pairs:
                    self._invalidate_position_evidence(pair, key_versions)
                raise
            responses = [{"code": CONSTANTS.RET_CODE_OK, "data": rows[symbol]} for symbol in symbols.values()]
        else:
            responses = await safe_gather(*(self._api_get(
                path_url=CONSTANTS.REST_GET_POSITIONS[CONSTANTS.ENDPOINT], params={"instId": symbol},
                is_auth_required=True, trading_pair=pair) for pair, symbol in symbols.items()), return_exceptions=True)

        active_pairs = set(self._trading_pairs)
        if require_snapshot:
            if active_pairs != set(pairs):
                raise TimeoutError("OKX perpetual position scope changed during reconciliation.")
            if self.position_mode != mode or self._position_mode_versions != mode_versions:
                raise TimeoutError("OKX perpetual position mode changed during reconciliation.")

        for (trading_pair, symbol), resp in zip(symbols.items(), responses):
            raced = self._position_event_versions.get(trading_pair, 0) != versions[trading_pair]
            if (trading_pair not in active_pairs
                    or (trading_pair in self._position_rechecks and raced)
                    or self._position_mode_versions.get(trading_pair) is not mode_versions.get(trading_pair)):
                if require_snapshot:
                    raise TimeoutError("OKX perpetual position snapshot was superseded.")
                continue
            if isinstance(resp, BaseException):
                self.logger().error(f"Error fetching positions for {trading_pair}")
                continue
            mode_observation = mode_versions.get(trading_pair)
            try:
                positions = []
                for row in swap_position_rows(resp):
                    if not isinstance(row, dict) or row.get('instId') != symbol:
                        raise ValueError("Unexpected instrument in position snapshot")
                    if self.position_mode == PositionMode.HEDGE and row.get('posSide') == 'net':
                        self._invalidate_position_mode(trading_pair, row)
                        raise ValueError("Net position in hedge mode")
                    side, position = self._parse_position(trading_pair, row)
                    positions.append((row, side, self._position_key(trading_pair, side, row), position))
                observed_keys = {key for _, _, key, _ in positions}
                if len(observed_keys) != len(positions):
                    raise ValueError("Duplicate positions in snapshot")
                # Decide once, before either absence or quantity can change the evidence.
                changed = {key for key in observed_keys
                           if self._position_key_versions.get(key) is not key_versions.get(key)}
                rejected = set()
                for row, side, key, _ in positions:
                    if not self._accept_position_time(key, row, raced=key in changed, complete=True):
                        rejected.add(key)
                        if key in changed and mode == PositionMode.HEDGE:
                            self._recheck_unordered_hedge_quantity(trading_pair, side, key, row, from_read=True)
                if require_snapshot and (raced or rejected):
                    raise TimeoutError("OKX perpetual position snapshot was superseded.")
                if trading_pair in self._position_rechecks and rejected:
                    continue
                if self.position_mode == PositionMode.HEDGE:
                    self._observe_position_absence(trading_pair, positions, key_versions, rejected)
            except (KeyError, ValueError, TypeError, ArithmeticError) as error:
                # Quantities and absence must come from the same complete pair response.
                self._invalidate_position_evidence(trading_pair, key_versions)
                self.logger().warning(f"Invalid position snapshot for {trading_pair}: {error}")
                if require_snapshot:
                    raise ValueError("OKX perpetual position snapshot is invalid.") from None
                continue
            for row, side, key, position in positions:
                if key not in rejected:
                    self._apply_position(trading_pair, side, key, row, position,
                                         0 if key in changed else started_ns)

            # A pair-wide snapshot requires an uninterrupted full read.
            if raced or rejected:
                continue
            # A pending private open might never have reached account_positions.
            # Its omission must still fence a replay of that same native trade.
            known = {key for key, position in self.account_positions.items() if position.trading_pair == trading_pair}
            known.update(self._position_rechecks.get(trading_pair, ()))
            for key in known - observed_keys:
                self._confirm_position_omission(key)
            if mode_observation and mode_observation.awaiting_snapshot:
                self._position_mode_versions[trading_pair] = mode_observation._replace(awaiting_snapshot=False)
            self._position_rechecks.pop(trading_pair, None)
            self.position_snapshot_times[trading_pair] = time.time()

    def _invalidate_position_mode(self, pair, row, *, from_stream=False):
        previous = self._position_mode_versions.get(pair)
        stamp = venue_update_ms(row) or 0
        conflict = tuple(row.get(field) for field in ('posSide', 'posId', 'mgnMode', 'ccy', 'pos', 'tradeId'))
        if previous and stamp < previous.venue_ms:
            if from_stream and stamp:
                return
            stamp, conflict = previous.venue_ms, previous.conflict
        elif from_stream and previous and stamp and stamp == previous.venue_ms and conflict == previous.conflict:
            return
        self._position_mode_versions[pair] = HedgeModeObservation(stamp, True, conflict)
        self._invalidate_position_evidence(pair)
        if from_stream:
            self.request_position_refresh()

    def _invalidate_position_evidence(self, pair, versions=None):
        if versions is None:
            # A local or stream fault supersedes requests already in flight.
            self._position_event_versions[pair] = self._position_event_versions.get(pair, 0) + 1
        self.position_snapshot_times.pop(pair, None)
        self._position_rechecks.setdefault(pair, {})
        keys = {key for key, position in self.account_positions.items() if position.trading_pair == pair}
        for side in (PositionSide.LONG, PositionSide.SHORT):
            key = self._perpetual_trading.position_key(pair, side)
            keys.add(key)
            if versions is None or self._position_key_versions.get(key) is versions.get(key):
                self.position_absence_times.pop((pair, side), None)
        for key in keys:
            if versions is None or self._position_key_versions.get(key) is versions.get(key):
                self.position_observations.pop(key, None)
                self.position_fill_confirmations.pop(key, None)
                previous = self._position_key_versions.get(key)
                # Invalidate freshness and in-flight reads while retaining the
                # ordering of the last close or unresolved quantity change.
                self._position_key_versions[key] = previous._replace() if isinstance(previous, HedgeQuantityConflict) else object()

    def _retain_pending_position(self, pair, keys, row):
        """Order private changes during revalidation without publishing them as proof."""
        pending = self._position_rechecks[pair]
        identity = (venue_update_ms(row), self._position_trade_id(row), row.get('pos'))
        if all(pending.get(key) == identity for key in keys):
            return
        if not all(self._accept_position_time(key, row, complete=True) for key in keys):
            return
        for key in keys:
            pending[key] = identity
            if identity[0] is not None and identity[0] > self.position_update_ms.get(key, 0):
                # A close/conflict on a previous tick cannot order this tick.
                self._position_key_versions[key] = object()
            self._record_position_time(key, row)
        self._position_event_versions[pair] = self._position_event_versions.get(pair, 0) + 1
        self.request_position_refresh()

    def _position_key(self, pair, side, row):
        key = self._perpetual_trading.position_key(pair, side)
        if row.get('mgnMode') == 'isolated':
            return f"{key}:isolated:{row.get('posId') or row.get('ccy') or ''}"
        return key

    @staticmethod
    def _position_trade_id(row):
        identity = str(row.get('tradeId', ''))
        return (int(identity) or None) if identity.isascii() and identity.isdecimal() else None

    def _accept_position_time(self, key, row, *, raced=False, complete=False):
        stamp = venue_update_ms(row)
        previous = self.position_update_ms.get(key)
        if previous is None:
            return not raced
        if stamp == previous:
            trade_id, previous_id = self._position_trade_id(row), self._position_trade_ids.get(key)
            if trade_id is not None and previous_id is not None and trade_id < previous_id:
                return False
            conflict = self._position_key_versions.get(key)
            if isinstance(conflict, HedgeQuantityConflict):
                if conflict.confirmed_absent:
                    if trade_id is not None and conflict.trade_id is not None and trade_id > conflict.trade_id:
                        return True
                    # An equal or unordered update can reaffirm zero but cannot reopen the leg.
                    return complete and not raced and Decimal(str(row['pos'])) == 0
                return complete and not raced and (
                    conflict.trade_id is None or trade_id is not None and trade_id >= conflict.trade_id)
            if trade_id is not None and previous_id is not None and trade_id != previous_id:
                return trade_id > previous_id
            if raced:
                return False
            if complete:
                return True
            # A periodic push can renew an unchanged leg. A quantity change
            # in the same millisecond needs trade order or a fresh full read.
            current = self.account_positions.get(key)
            return (current is not None and current.position_side == self.get_position_side(row)
                    and abs(current.amount) == self.get_position_amount(row, current.trading_pair))
        return stamp is not None and stamp > previous

    def _recheck_unordered_hedge_quantity(self, pair, leg, key, row, *, from_read=False):
        stamp = venue_update_ms(row)
        if not stamp or stamp != self.position_update_ms.get(key):
            return
        previous = self._position_key_versions.get(key)
        native_id, last_id = self._position_trade_id(row), self._position_trade_ids.get(key)
        pending = isinstance(previous, HedgeQuantityConflict)
        if native_id is not None and last_id is not None and native_id < last_id:
            return  # Native execution IDs already establish that this observation is older.
        if pending:
            if previous.confirmed_absent or from_read:
                return  # An in-flight read cannot supersede an unresolved push or a signed absence.
            if previous.trade_id is not None:
                if native_id is not None and native_id < previous.trade_id:
                    return
                if native_id is None:
                    native_id = previous.trade_id
        conflict = HedgeQuantityConflict(self.get_position_amount(row, pair), native_id)
        if previous == conflict:
            return  # Duplicate pending push.
        if not pending:
            current = self.account_positions.get(key)
            if conflict.amount == (abs(current.amount) if current is not None else s_decimal_0):
                return
        # Fence any read initiated before this conflict. Preserve exposure, while
        # withdrawing the evidence that would authorize a new reduction.
        self._position_event_versions[pair] = self._position_event_versions.get(pair, 0) + 1
        self._position_key_versions[key] = conflict
        self.position_observations.pop(key, None)
        self.position_fill_confirmations.pop(key, None)
        self.position_snapshot_times.pop(pair, None)
        if row.get('mgnMode') != 'isolated':
            self.position_absence_times.pop((pair, leg), None)
        self.request_position_refresh()

    def _record_position_time(self, key, data):
        stamp = venue_update_ms(data)
        if stamp is not None:
            if self.position_update_ms.get(key) != stamp:
                self._position_trade_ids.pop(key, None)
            self.position_update_ms[key] = stamp
        trade_id = self._position_trade_id(data)
        if trade_id is not None:
            self._position_trade_ids[key] = trade_id

    def _parse_position(self, pair, data):
        native_side = data.get('posSide')
        if (native_side not in ('long', 'short', 'net')
                or native_side == 'net' and self.position_mode == PositionMode.HEDGE):
            raise ValueError("Position side conflicts with the configured mode")
        side = self.get_position_side(data)
        amount = self.get_position_amount(data, pair)
        pnl = Decimal(data['upl'] or '0')
        price = Decimal(data['avgPx'] or '0')
        leverage = Decimal(data['lever'] or '0')
        if not all(value.is_finite() for value in (pnl, price, leverage)):
            raise ValueError("Non-finite position values")
        if not amount:
            return side, None
        return side, Position(trading_pair=pair, position_side=side, unrealized_pnl=pnl, entry_price=price,
                              amount=-amount if side == PositionSide.SHORT else amount, leverage=leverage)

    def _apply_position(self, pair, side, key, data, position, read_started_ns=0):
        if position is not None:
            stamp, trade_id = venue_update_ms(data), self._position_trade_id(data)
            previous = self.position_fill_confirmations.get(key)
            current = self.account_positions.get(key)
            if (not read_started_ns and previous is not None and (stamp, trade_id) == (previous.venue_ms, previous.trade_id)
                    and current is not None and (side, position.amount) == (current.position_side, current.amount)):
                read_started_ns = previous.read_started_ns  # Identical private refresh of a signed quantity.
            self.position_fill_confirmations[key] = PositionConfirmation(stamp, trade_id, read_started_ns)
            self._perpetual_trading.set_position(key, position)
            if data.get('mgnMode') != 'isolated':
                self.position_absence_times.pop((pair, side), None)
            self.position_observations[key] = {
                "observed_at": time.time(), "margin_mode": data.get("mgnMode") or None,
                "margin": optional_decimal(data.get("margin")), "liquidation_price": optional_decimal(data.get("liqPx")),
            }
        else:
            self._perpetual_trading.remove_position(key)
            self.position_observations.pop(key, None)
            self.position_fill_confirmations.pop(key, None)
        previous_stamp = self.position_update_ms.get(key)
        self._record_position_time(key, data)  # Retain the native close even after removing the quantity.
        if position is None and self.position_mode == PositionMode.HEDGE:
            prior = self._position_key_versions.get(key)
            close_id = self._position_trade_ids.get(key)
            remains_absent = (isinstance(prior, HedgeQuantityConflict) and prior.confirmed_absent
                              and previous_stamp == self.position_update_ms.get(key))
            if remains_absent:
                close_id = max(close_id or 0, prior.trade_id or 0) or None
            if close_id is not None or remains_absent:
                self._position_key_versions[key] = HedgeQuantityConflict(s_decimal_0, close_id, True)
                return
        self._position_key_versions[key] = object()

    def _confirm_position_omission(self, key):
        """A signed omission supersedes replays of the last cross or isolated leg."""
        previous = self._position_key_versions.get(key)
        prior = self.account_positions.get(key)
        last_id = self._position_trade_ids.get(key)
        if isinstance(previous, HedgeQuantityConflict):
            latest_id = max(previous.trade_id or 0, last_id or 0) or None
            previous = previous._replace(trade_id=latest_id, confirmed_absent=True)
        elif self.position_mode == PositionMode.HEDGE and (prior is not None or key in self.position_update_ms):
            previous = HedgeQuantityConflict(abs(prior.amount) if prior is not None else s_decimal_0, last_id, True)
        else:
            previous = object()
        self._position_key_versions[key] = previous
        if prior is not None:
            self._perpetual_trading.remove_position(key)
        self.position_observations.pop(key, None)
        self.position_fill_confirmations.pop(key, None)

    def _observe_position_absence(self, pair, positions, versions, rejected):
        """Full REST proof for an unchanged absent hedge leg only.

        A LONG WS update cannot invalidate independent proof of absent SHORT.
        Only the full-read caller can advance the whole pair's snapshot time.
        """
        present, seen, stale = set(), set(), set()
        for row, side, key, position in positions:
            if row.get('mgnMode') == 'isolated' and row.get('posId'):
                continue  # An identified isolated position says nothing about either cross leg.
            if row.get('mgnMode') != 'cross' or side in seen:
                raise ValueError("Ambiguous hedge legs in position snapshot")
            seen.add(side)
            if key in rejected:
                stale.add(side)
            if position is not None:
                present.add(side)
        now = time.time()
        for side in (PositionSide.LONG, PositionSide.SHORT):
            key = (pair, side)
            position_key = self._perpetual_trading.position_key(pair, side)
            if side in stale or self._position_key_versions.get(position_key) is not versions.get(position_key):
                continue
            if side in present:
                self.position_absence_times.pop(key, None)
            else:
                self.position_absence_times[key] = now
                if side not in seen:
                    self._confirm_position_omission(position_key)

    @staticmethod
    def get_position_side(position_msg: Dict[str, Any]) -> PositionSide:
        if position_msg.get("posSide") == "net":
            position_side = PositionSide.LONG if Decimal(position_msg["pos"]) > 0 else PositionSide.SHORT
        else:
            position_side = PositionSide.LONG if position_msg.get("posSide") == "long" else PositionSide.SHORT
        return position_side

    def get_position_amount(self, position_msg: Dict[str, Any], trading_pair: str) -> Decimal:
        """Convert linear SWAP contracts to base units, just as order/fill sizing does.

        Notional changes with valuation and avgPx can be zero/empty, neither is a
        quantity source. Missing instrument metadata must not invent exposure.
        """
        contracts = Decimal(position_msg["pos"])
        if not contracts.is_finite():
            raise ValueError(f"Invalid position contracts for {trading_pair}")
        if contracts == 0:
            return s_decimal_0
        contract_size = self._contract_sizes.get(trading_pair)
        if contract_size is None or not contract_size.is_finite() or contract_size <= 0:
            raise ValueError(f"Missing or invalid contract size for {trading_pair}")
        return abs(self._format_size_to_amount(trading_pair, contracts))

    async def _process_account_position_event(self, position_msg: Dict[str, Any]):
        """
        Updates position
        :param position_msg: The position event message payload
        """
        if bool(position_msg.get("instId")):
            ex_trading_pair = position_msg["instId"]
            trading_pair = await self.trading_pair_associated_to_exchange_symbol(symbol=ex_trading_pair)
            side = position_msg.get('posSide')
            stamp = venue_update_ms(position_msg)
            if not valid_account_time(position_msg, stamp):
                # An unorderable push cannot advance a leg or mode clock. Only a read
                # started after the fault may restore the pair's signed evidence.
                self._invalidate_position_evidence(trading_pair)
                self.request_position_refresh()
                raise ValueError("Invalid OKX position timestamp")
            mode_observation = self._position_mode_versions.get(trading_pair)
            if self.position_mode == PositionMode.HEDGE:
                if side not in ('long', 'short'):
                    self._invalidate_position_mode(trading_pair, position_msg, from_stream=True)
                    return
                if mode_observation:
                    if mode_observation.venue_ms and (stamp is None or stamp <= mode_observation.venue_ms):
                        return  # A pre-conflict push cannot reopen an absent leg after revalidation.
            changed = ((PositionSide.LONG if side == 'long' else PositionSide.SHORT,)
                       if self.position_mode == PositionMode.HEDGE
                       else (PositionSide.LONG, PositionSide.SHORT))
            keys = {leg: self._position_key(trading_pair, leg, position_msg) for leg in changed}
            try:
                if trading_pair in self._position_rechecks:
                    self._retain_pending_position(trading_pair, keys.values(), position_msg)
                    return
                for leg, key in keys.items():
                    if not self._accept_position_time(key, position_msg):
                        if self.position_mode == PositionMode.HEDGE:
                            self._recheck_unordered_hedge_quantity(trading_pair, leg, key, position_msg)
                        return
            except (KeyError, TypeError, ValueError, ArithmeticError):
                self._invalidate_position_evidence(trading_pair)
                self.request_position_refresh()
                raise
            self._position_event_versions[trading_pair] = self._position_event_versions.get(trading_pair, 0) + 1
            version = object()
            for leg, pos_key in keys.items():
                self._position_key_versions[pos_key] = version
                if position_msg.get('mgnMode') != 'isolated':
                    self.position_absence_times.pop((trading_pair, leg), None)
                # Failed/cancelled parsing must not leave old metadata looking
                # current after this leg's version has changed. Retain exposure;
                # only a valid application below can publish a fresh observation.
                self.position_observations.pop(pos_key, None)
                self._record_position_time(pos_key, position_msg)
            # OKX's symbol shortcut does not initialize instrument metadata.
            # Retain this event on the existing await/lock until cold metadata
            # is available. Record its version first to fence older REST reads.
            try:
                if trading_pair not in self._contract_sizes and Decimal(position_msg["pos"]) != 0:
                    self.position_snapshot_times.pop(trading_pair, None)
                    mode_version = self._position_mode_versions.get(trading_pair)
                    await self.trading_pair_symbol_map()
                    if (self._position_mode_versions.get(trading_pair) is not mode_version
                            or any(self._position_key_versions[key] is not version for key in keys.values())):
                        return
                position_side, position = self._parse_position(trading_pair, position_msg)
            except (KeyError, TypeError, ValueError, ArithmeticError):
                self.position_snapshot_times.pop(trading_pair, None)
                for key in keys.values():
                    self.position_fill_confirmations.pop(key, None)
                self.request_position_refresh()
                raise
            self._apply_position(trading_pair, position_side, keys[position_side], position_msg, position)

    async def _process_trade_event_message(self, trade_msg: Dict[str, Any], *, batches=None):
        """Group by acknowledged order, preserving venue order within each page."""
        client_order_id = str(trade_msg.get("clOrdId") or '')
        fillable_order = self._order_tracker.fetch_fillable_order(client_order_id)

        # Pair history includes retired orders. Per-order polling reconciles fills
        # received before the tracker has a confirmed native order ID.
        if (fillable_order is None or not fillable_order.exchange_order_id
                or not matches_tracked_order(trade_msg, fillable_order)):
            return
        try:
            trade_update = self._parse_trade_update(trade_msg=trade_msg, tracked_order=fillable_order)
        except (KeyError, ValueError, TypeError, ArithmeticError):
            self.logger().warning("Ignored invalid OKX perpetual fill for %s.", client_order_id)
            return False
        if batches is None:
            return await self._order_tracker.apply_trade_updates(fillable_order, [trade_update])
        batches.setdefault(client_order_id, (fillable_order, []))[1].append(trade_update)

    async def _process_order_event_message(self, order_msg: Dict[str, Any]):
        await apply_order_event(self, order_msg, CONSTANTS.ORDER_STATE, lambda order, fill: self._parse_trade_update(fill, order),
                                self._observe_post_only_close_cancel, instrument_suffix='-SWAP',
                                position_mode=self.order_position_mode)

    def _process_wallet_event_message(self, wallet_msg: Dict[str, Any]):
        """
        Updates account balances.
        :param wallet_msg: The account balance update message payload
        """
        apply_private_account_update(self, wallet_msg)

    async def _make_trading_rules_request(self) -> Any:
        params = {"instType": "SWAP"}
        exchange_info = await self._api_get(path_url=self.trading_rules_request_path, params=params)
        return exchange_info

    def _initialize_trading_pair_symbols_from_exchange_info(self, exchange_info: Dict[str, Any]):
        mapping, contract_sizes = bidict(), {}
        for symbol_data in filter(okx_utils.is_exchange_information_valid, exchange_info["data"]):
            try:
                size = swap_contract_size(symbol_data)
            except (ValueError, ArithmeticError, KeyError, TypeError):
                self.logger().error("Invalid contract size for instrument %s; symbol was not published.",
                                    symbol_data.get("instId"))
                continue
            pair = combine_to_hb_trading_pair(base=symbol_data["ctValCcy"], quote=symbol_data["settleCcy"])
            mapping[symbol_data["instId"]] = pair
            contract_sizes[pair] = size
        # No await between publication: resolving a symbol also makes its
        # quantity conversion available, including the lazy/public-data path.
        self._contract_sizes = contract_sizes
        self._set_trading_pair_symbol_map(mapping)

    async def _fetch_account_position_mode(self) -> Optional[PositionMode]:
        self._confirmed_position_mode = None
        response = await self._api_get(
            path_url=CONSTANTS.REST_GET_ACCOUNT_CONFIG[CONSTANTS.ENDPOINT],
            is_auth_required=True,
        )
        if isinstance(response, dict) and str(response.get('code')) == OKX_RATE_LIMIT_CODE:
            raise OKXRateLimitError('OKX rate limited the account position mode read.')
        if response.get("code") == CONSTANTS.RET_CODE_OK and response.get("data"):
            record_account_uid(self, response["data"][0].get("uid"))
            pos_mode = response["data"][0].get("posMode")
            reverse_map = {v: k for k, v in CONSTANTS.POSITION_MODE_MAP.items()}
            self._confirmed_position_mode = reverse_map.get(pos_mode)
        return self._confirmed_position_mode

    async def _trading_pair_position_mode_set(self, mode: PositionMode, trading_pair: str) -> Tuple[bool, str]:
        msg = ""
        success = True

        api_mode = CONSTANTS.POSITION_MODE_MAP[mode]

        data = {"posMode": api_mode}

        response = await self._api_post(
            path_url=CONSTANTS.REST_SET_POSITION_MODE[CONSTANTS.ENDPOINT],
            data=data,
            is_auth_required=True,
        )

        response_code = response["code"]

        if response_code != CONSTANTS.RET_CODE_OK:
            msg = response['msg']
            success = False

        return success, msg

    async def _set_trading_pair_leverage(self, trading_pair: str, leverage: int) -> Tuple[bool, str]:
        exchange_symbol = await self.exchange_symbol_associated_to_pair(trading_pair)
        success = False
        msg = ""

        data = {
            "instId": exchange_symbol,
            "lever": leverage,
            "mgnMode": "cross"
        }
        resp: Dict[str, Any] = await self._api_post(
            path_url=CONSTANTS.REST_SET_LEVERAGE[CONSTANTS.ENDPOINT],
            data=data,
            is_auth_required=True,
            trading_pair=trading_pair,
        )

        if resp["code"] == CONSTANTS.RET_CODE_OK:
            success = True
        else:
            formatted_ret_code = self._format_ret_code_for_print(resp['code'])
            msg = f"{formatted_ret_code} - {resp['msg']}"

        return success, msg

    async def trading_pair_associated_to_exchange_symbol(self, symbol: str):
        return symbol.removesuffix("-SWAP")

    async def exchange_symbol_associated_to_pair(self, trading_pair: str):
        return f"{trading_pair}-SWAP"

    async def _fetch_last_fee_payment(self, trading_pair: str) -> Tuple[int, Decimal, Decimal]:
        symbol = await self.exchange_symbol_associated_to_pair(trading_pair)
        settlements = await self._funding_bills_by_timestamp(trading_pair, symbol)
        if not settlements:
            return 0, Decimal("-1"), Decimal("-1")
        timestamp = max(settlements)
        rate = Decimal("-1")
        if timestamp > self._last_funding_fee_payment_ts.get(trading_pair, 0):
            rate = await self._settled_funding_rate(trading_pair, symbol, timestamp)
        return timestamp, rate, sum(settlements[timestamp].values(), s_decimal_0)

    async def _update_funding_payment(self, trading_pair: str, fire_event_on_new: bool) -> bool:
        try:
            async with self._legacy_funding_poll_locks[trading_pair]:
                await self._update_legacy_funding_settlement(trading_pair, fire_event_on_new)
        except Exception:
            self.logger().network(
                f"Unexpected error while fetching last fee payment for {trading_pair}.",
                exc_info=True,
                app_warning_msg=f"Could not fetch last fee payment for {trading_pair}. Check network connection."
            )
            return False
        return True

    async def _update_legacy_funding_settlement(self, trading_pair: str, fire_event_on_new: bool):
        recorder = self._file_funding_recorder
        if recorder is not None and not fire_event_on_new:
            self._file_funding_started_ms.setdefault(trading_pair, int(time.time() * 1000))
        if not getattr(self, "account_uid", None):
            async with self._legacy_funding_identity_lock:
                async with asyncio.timeout(CONSTANTS.FUNDING_SNAPSHOT_TIMEOUT_S):
                    await observe_account_identity(self)
        uid = getattr(self, "account_uid", None)
        if not uid:
            raise ValueError("OKX account identity unavailable for legacy funding settlement")
        environment = self.trading_environment
        symbol = await self.exchange_symbol_associated_to_pair(trading_pair)
        if recorder is not None:
            await self._update_file_funding_settlement(recorder, trading_pair, symbol, fire_event_on_new)
            return

        settlements = await self._funding_bills_by_timestamp(trading_pair, symbol)
        if self.account_uid != uid or self.trading_environment != environment or self._file_funding_recorder is not None:
            raise ValueError("OKX funding account or recorder changed during polling")
        await self._publish_unrecorded_funding(trading_pair, symbol, settlements, fire_event_on_new)

    async def _update_file_funding_settlement(self, recorder, trading_pair, symbol, fire_event_on_new):
        now = int(time.time() * 1000)
        started = self._file_funding_started_ms.get(trading_pair)
        scope, baseline, recent, archive = await recorder.okx_funding_checkpoint(
            self, trading_pair, started_ms=started if started is not None else now,
        )
        if not self._owns_file_funding_scope(recorder, scope):
            return
        previous_timestamp = self._last_funding_fee_payment_ts.get(trading_pair)
        observed_timestamp = previous_timestamp if previous_timestamp is not None else (started if fire_event_on_new else None)
        lower = baseline if baseline is not None else observed_timestamp
        # Use a fixed hourly boundary within the recent endpoint's retention window.
        archive_end = (now - RECENT_MS) // OVERLAP_MS * OVERLAP_MS

        async def record_page(settlements, *, page_progress=None, archive_progress=None):
            first_observation = observed_timestamp
            if baseline is None and first_observation is None:
                if not settlements:
                    first_observation = started if started is not None else now
                elif started is not None and max(settlements) >= started:
                    # A bill posted while the first GET was in flight belongs to this run.
                    first_observation = started

            def committed(changes):
                if not self._owns_file_funding_scope(recorder, scope):
                    return
                self._file_funding_started_ms.pop(trading_pair, None)
                previous = self._last_funding_fee_payment_ts.get(trading_pair, 0)
                self._last_funding_fee_payment_ts[trading_pair] = max(previous, max(settlements, default=0))
                if fire_event_on_new:
                    for timestamp, (added, total, rate) in sorted(changes.items()):
                        self._publish_funding_payment(trading_pair, timestamp, rate, sum(added.values(), s_decimal_0),
                                                      settlement_total=total, already_recorded=True)

            await recorder.record_okx_funding_bills(
                self, scope, settlements, first_observation, live=fire_event_on_new, page_progress=page_progress,
                archive_progress=archive_progress, on_commit=committed,
            )

        failures = []
        try:
            async for settlements, progress in self._file_funding_bill_pages(trading_pair, symbol, lower, recent, now):
                await record_page(settlements, page_progress=progress)
        except Exception as error:
            failures.append(error)
            if baseline is None and previous_timestamp is None and started is not None:
                # Keep the start boundary even if the first OKX response never arrives.
                try:
                    await recorder.record_okx_funding_bills(self, scope, {}, started, live=False)
                except Exception as checkpoint_error:
                    failures.append(checkpoint_error)
        if lower is not None and self._owns_file_funding_scope(recorder, scope):
            try:
                async for settlements, progress in self._file_funding_archive_pages(trading_pair, symbol, lower, now, archive_end, archive):
                    await record_page(settlements, archive_progress=progress)
            except Exception as error:
                failures.append(error)
        await self._recover_file_funding_rates(recorder, scope, trading_pair, symbol)
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise ExceptionGroup("OKX funding poll had multiple failures", failures)

    def _owns_file_funding_scope(self, recorder, scope):
        return (self._file_funding_recorder is recorder and self.account_uid == scope["account_id"]
                and self.trading_environment == scope["environment"])

    async def _recover_file_funding_rates(self, recorder, scope, trading_pair, symbol):
        if not self._owns_file_funding_scope(recorder, scope):
            return
        try:
            pending, after = await recorder.pending_okx_funding_rates(scope, CONSTANTS.FUNDING_RATE_BATCH_SIZE)
            if pending and self._owns_file_funding_scope(recorder, scope):
                fetched = await safe_gather(*(self._settled_funding_rate(trading_pair, symbol, stamp) for stamp in pending))
                rates = {stamp: rate for stamp, rate in zip(pending, fetched) if rate != Decimal("-1")}
                await recorder.record_okx_funding_rates(self, scope, rates, after=after, through=pending[-1])
        except Exception:
            # Funding amounts are committed. A later poll can retry the rate metadata.
            self.logger().warning("Unable to update recorded OKX funding rates for %s.", trading_pair, exc_info=True)

    async def _publish_unrecorded_funding(self, trading_pair, symbol, settlements, fire_event_on_new):
        uid, environment = self.account_uid, self.trading_environment
        if not settlements:
            self._last_funding_fee_payment_ts.setdefault(trading_pair, 0)
            return
        latest = max(settlements)
        initialized = trading_pair in self._last_funding_fee_payment_ts
        previous_timestamp = self._last_funding_fee_payment_ts.get(trading_pair, 0)
        previous = self._legacy_funding_settlements.get(trading_pair, LegacyFundingSettlement({}, Decimal("-1")))
        current = settlements.get(previous_timestamp, {})
        if any(previous.bills.get(identity, amount) != amount for identity, amount in current.items()):
            raise ValueError("Conflicting amounts for one OKX funding bill")
        new_rates = {}
        if fire_event_on_new:
            if current.keys() - previous.bills.keys() and previous.bills:
                settlements[previous_timestamp] = {**previous.bills, **current}
                new_rates[previous_timestamp] = previous.rate
            for timestamp in sorted(settlements):
                if timestamp > previous_timestamp and (initialized or timestamp == latest):
                    new_rates[timestamp] = await self._settled_funding_rate(trading_pair, symbol, timestamp)

        if self.account_uid != uid or self.trading_environment != environment or self._file_funding_recorder is not None:
            raise ValueError("OKX funding account or recorder changed during polling")
        if latest >= previous_timestamp:
            seen = {**previous.bills, **settlements[latest]} if latest == previous_timestamp else settlements[latest]
            rate = new_rates.get(latest, previous.rate if latest == previous_timestamp else Decimal("-1"))
            self._legacy_funding_settlements[trading_pair] = LegacyFundingSettlement(seen, rate)
            self._last_funding_fee_payment_ts[trading_pair] = latest
        for timestamp, rate in new_rates.items():
            bills = settlements[timestamp]
            added = bills.keys() - previous.bills.keys() if timestamp == previous_timestamp else bills.keys()
            self._publish_funding_payment(trading_pair, timestamp, rate,
                                          sum((bills[identity] for identity in added), s_decimal_0),
                                          settlement_total=sum(bills.values(), s_decimal_0))

    async def _funding_bills_by_timestamp(self, trading_pair: str, symbol: str) -> Dict[int, Dict[str, Decimal]]:
        page = await self._get_funding_bill_page(trading_pair, symbol)
        return self._group_funding_bills(page, symbol)

    async def _file_funding_bill_pages(self, trading_pair, symbol, baseline, progress, now):
        size = CONSTANTS.FUNDING_BILL_PAGE_SIZE
        params = {"limit": size}
        if baseline is not None:
            params["begin"] = max(baseline, now - RECENT_HISTORY_MS + OVERLAP_MS)
        head = await self._get_funding_bill_page(trading_pair, symbol, **params)
        updated = progress
        if progress.after_bill_id is None and baseline is not None and len(head) == size:
            digest = hashlib.sha256(json.dumps(head, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
            complete = progress.head_digest == digest and progress.completed_ms is not None
            if not complete or now - progress.completed_ms >= CONSTANTS.FUNDING_RECHECK_INTERVAL_MS:
                updated = progress._replace(after_bill_id=self._next_funding_cursor(head), head_digest=digest, completed_ms=None)
        yield self._group_funding_bills(head, symbol), (progress, updated)
        progress = updated
        for _ in range(CONSTANTS.FUNDING_BILL_MAX_PAGES - 1):
            if progress.after_bill_id is None:
                return
            page = await self._get_funding_bill_page(trading_pair, symbol, after=progress.after_bill_id, **params)
            following = self._next_funding_cursor(page, progress.after_bill_id)
            # Keep the original digest during a resume. A changed head starts a new sweep after this one.
            updated = progress._replace(after_bill_id=following, completed_ms=now if following is None else None)
            yield self._group_funding_bills(page, symbol), (progress, updated)
            progress = updated

    async def _file_funding_archive_pages(self, trading_pair, symbol, baseline, now, archive_end, progress):
        covered = progress.covered_before_ms or 0
        floor = max(baseline, now - HISTORY_MS)
        resume = progress.end_ms is not None and progress.end_ms > floor
        if resume:
            end = progress.end_ms
            recheck = end <= covered
        else:
            recheck = covered > floor and now >= (progress.recheck_after_ms or 0)
            end = covered if recheck else archive_end
        begin = floor if recheck else max(floor, covered - OVERLAP_MS)
        cursor = progress.after_bill_id if resume else None
        if begin >= end or (not recheck and end <= covered):
            return

        for _ in range(CONSTANTS.FUNDING_ARCHIVE_MAX_PAGES):
            params = {"begin": begin, "end": end - 1, "limit": CONSTANTS.FUNDING_BILL_PAGE_SIZE}
            if cursor is not None:
                params["after"] = cursor
            page = await self._get_funding_bill_page(trading_pair, symbol, archived=True, **params)
            following = self._next_funding_cursor(page, cursor)
            if following is not None:
                updated = progress._replace(end_ms=end, after_bill_id=following)
            else:
                recheck_after = progress.recheck_after_ms
                if recheck or recheck_after is None:
                    recheck_after = now + CONSTANTS.FUNDING_RECHECK_INTERVAL_MS
                updated = progress._replace(covered_before_ms=max(covered, end), end_ms=None, after_bill_id=None,
                                            recheck_after_ms=recheck_after)
            yield self._group_funding_bills(page, symbol), (progress, updated)
            if following is None:
                return
            progress, cursor = updated, following

    @staticmethod
    def _next_funding_cursor(page, after=None):
        if not page:
            return None
        identities = [str(bill.get("billId", "")) for bill in page]
        if any(not identity.isascii() or not identity.isdecimal() for identity in identities):
            raise ValueError("OKX funding page is missing a bill ID")
        following = min(identities, key=int)
        if after is not None and int(following) >= int(after):
            raise ValueError("OKX funding bill cursor did not move backwards")
        return following if len(page) == CONSTANTS.FUNDING_BILL_PAGE_SIZE else None

    async def _get_funding_bill_page(self, trading_pair, symbol, *, archived=False, **pagination):
        params = {
            "instType": "SWAP",
            "instId": symbol,
            "type": 8,
            **pagination,
        }
        endpoint = CONSTANTS.REST_BILLS_ARCHIVE if archived else CONSTANTS.REST_BILLS_DETAILS
        async with asyncio.timeout(CONSTANTS.FUNDING_SNAPSHOT_TIMEOUT_S):
            raw_response: Dict[str, Any] = await self._api_get(
                path_url=endpoint[CONSTANTS.ENDPOINT],
                params=params,
                is_auth_required=True,
                trading_pair=trading_pair,
            )
        if str(raw_response.get("code", "0")) != "0" or not isinstance(raw_response.get("data"), list):
            raise ValueError("Invalid OKX funding bills response")
        page = raw_response["data"]
        if "limit" in pagination and len(page) > pagination["limit"]:
            raise ValueError("OKX funding bill page exceeds its limit")
        if "begin" in pagination or "end" in pagination:
            for bill in page:
                stamp = venue_update_ms(bill, field="ts") if isinstance(bill, dict) else None
                if stamp is None or stamp < pagination.get("begin", stamp) or stamp > pagination.get("end", stamp):
                    raise ValueError("OKX funding bill timestamp outside requested range")
        return page

    @staticmethod
    def _group_funding_bills(rows, symbol):
        settlements = {}
        identities = {}
        for bill in rows:
            if bill.get("instId") != symbol or bill.get("type") != CONSTANTS.FUNDING_PAYMENT_TYPE:
                continue
            timestamp = venue_update_ms(bill, field="ts")
            identity = str(bill.get("billId", ""))
            amount = optional_decimal(bill.get("pnl"))
            if timestamp is None or not identity.isascii() or not identity.isdecimal() or amount is None:
                raise ValueError("Invalid OKX funding bill identity, timestamp or amount")
            subtype = str(bill.get("subType", ""))
            if ((subtype == CONSTANTS.FUNDING_PAYMENT_EXPENSE_SUBTYPE and amount > 0)
                    or (subtype == CONSTANTS.FUNDING_PAYMENT_INCOME_SUBTYPE and amount < 0)):
                raise ValueError("OKX funding bill amount contradicts its subtype")
            if identities.setdefault(identity, (timestamp, amount)) != (timestamp, amount):
                raise ValueError("Conflicting data for one OKX funding bill")
            settlements.setdefault(timestamp, {})[identity] = amount
        return settlements

    async def _settled_funding_rate(self, trading_pair: str, symbol: str, bill_timestamp: int) -> Decimal:
        endpoint = CONSTANTS.REST_FUNDING_RATE_HISTORY
        limit_id = web_utils.get_pair_specific_limit_id(CONSTANTS.GET, endpoint, trading_pair)
        try:
            async with asyncio.timeout(CONSTANTS.FUNDING_RATE_HISTORY_TIMEOUT_S):
                history = await self._api_get(
                    path_url=endpoint,
                    params={"instId": symbol, "after": str(bill_timestamp + 1), "limit": "2"},
                    limit_id=limit_id,
                )
        except Exception:
            # The bill is authoritative even when rate history is unavailable.
            self.logger().warning("Unable to retrieve OKX settled funding rate for %s.", trading_pair)
            return Decimal("-1")
        if not isinstance(history, dict) or str(history.get("code")) != "0" or not isinstance(history.get("data"), list):
            return Decimal("-1")

        # OKX can post the bill within one minute of the scheduled settlement.
        rates = set()
        for item in history["data"]:
            if not isinstance(item, dict) or item.get("instId") != symbol:
                continue
            settlement = venue_update_ms(item, field="fundingTime")
            if settlement is None or not 0 <= bill_timestamp - settlement <= CONSTANTS.FUNDING_SETTLEMENT_WINDOW_MS:
                continue
            rate = optional_decimal(item.get("realizedRate"))
            if rate is not None:
                rates.add(rate)
        return rates.pop() if len(rates) == 1 else Decimal("-1")

    async def _api_request(self,
                           path_url,
                           method: RESTMethod = RESTMethod.GET,
                           params: Optional[Dict[str, Any]] = None,
                           data: Optional[Dict[str, Any]] = None,
                           is_auth_required: bool = False,
                           return_err: RESTErrorPolicy = False,
                           limit_id: Optional[str] = None,
                           trading_pair: Optional[str] = None,
                           **kwargs) -> Dict[str, Any]:

        rest_assistant = await self._web_assistants_factory.get_rest_assistant()
        if limit_id is None:
            limit_id = web_utils.get_rest_api_limit_id_for_endpoint(
                method=method.value,
                endpoint=path_url,
            )
        url = web_utils.get_rest_url_for_endpoint(endpoint=path_url, domain=self._domain)

        resp = await rest_assistant.execute_request(
            url=url,
            params=params,
            data=data,
            method=method,
            is_auth_required=is_auth_required,
            return_err=return_err,
            throttler_limit_id=limit_id if limit_id else path_url,
        )
        return resp

    @staticmethod
    def _format_ret_code_for_print(ret_code: Union[str, int]) -> str:
        return f"ret_code <{ret_code}>"
