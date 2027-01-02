import asyncio
import logging
from decimal import Decimal
from typing import Dict, List, Optional, Union

from hummingbot.connector.connector_base import ConnectorBase
from hummingbot.core.data_type.common import OrderType, PositionAction, PositionMode, PriceType, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.data_type.order_candidate import OrderCandidate, PerpetualOrderCandidate
from hummingbot.core.engine_diagnostics import (
    observe_spot_quote_entry_stage,
    observe_spot_quote_executor,
    observe_spot_quote_fill,
)
from hummingbot.core.entry_fill_guard import EntryFillEvidence, retain_entry_fill
from hummingbot.core.event.events import (
    BuyOrderCompletedEvent,
    BuyOrderCreatedEvent,
    MarketOrderFailureEvent,
    OrderCancelledEvent,
    OrderFilledEvent,
    SellOrderCompletedEvent,
    SellOrderCreatedEvent,
)
from hummingbot.core.okx_fill_proof import matches_spot_entry, record_archived_spot_cancel
from hummingbot.logger import HummingbotLogger
from hummingbot.strategy.strategy_v2_base import StrategyV2Base
from hummingbot.strategy_v2.executors.executor_base import ExecutorBase
from hummingbot.strategy_v2.executors.position_executor.data_types import PositionExecutorConfig
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import CloseType, TrackedOrder


class PositionExecutor(ExecutorBase):
    _logger = None

    @classmethod
    def logger(cls) -> HummingbotLogger:
        if cls._logger is None:
            cls._logger = logging.getLogger(__name__)
        return cls._logger

    def __init__(self, strategy: StrategyV2Base, config: PositionExecutorConfig,
                 update_interval: float = 1.0, max_retries: int = 10):
        """
        Initialize the PositionExecutor instance.

        :param strategy: The strategy to be used by the PositionExecutor.
        :param config: The configuration for the PositionExecutor, subclass of PositionExecutoConfig.
        :param update_interval: The interval at which the PositionExecutor should be updated, defaults to 1.0.
        :param max_retries: The maximum number of retries for the PositionExecutor, defaults to 5.
        """
        # The config validates itself on construction, see PositionExecutorConfig.
        super().__init__(strategy=strategy, config=config, connectors=[config.connector_name],
                         update_interval=update_interval, max_retries=max_retries)
        if not config.entry_price:
            open_order_price_type = PriceType.BestBid if config.side == TradeType.BUY else PriceType.BestAsk
            config.entry_price = self.get_price(config.connector_name, config.trading_pair,
                                                price_type=open_order_price_type)
        self.config: PositionExecutorConfig = config
        self.trading_rules = self.get_trading_rules(self.config.connector_name, self.config.trading_pair)

        # Order tracking
        self._open_order: Optional[TrackedOrder] = None
        self._close_order: Optional[TrackedOrder] = None
        self._take_profit_limit_order: Optional[TrackedOrder] = None
        self._failed_orders: List[TrackedOrder] = []
        self._entry_quote_prepared = False
        self._trailing_stop_trigger_pct: Optional[Decimal] = None

        # Completion callbacks are broadcast and can be replayed. Only the
        # native order and its trades prove a fill. A callback can veto a
        # contradictory or supposedly empty entry, never grant credit.
        self._entry_completion = None
        self._entry_completion_conflict = False
        self._shutdown_orders_changed = asyncio.Event()
        self._waiting_for_entry_balance = False
        self._restored_pending_entry = None

    def bind_pending_entry(self, order):
        """Attach an existing durable intent; this executor may never place it again."""
        if (self._open_order is not None or self.config.connector_name != 'okx'
                or self.config.mm_session_id is None or order.order_type != OrderType.LIMIT_MAKER
                or order.trade_type != self.config.side or order.trading_pair != self.config.trading_pair
                or order.amount != self.config.amount or order.price != self.config.entry_price):
            raise ValueError('Restored entry identity mismatch')
        self._restored_pending_entry = order
        self._open_order = TrackedOrder(order_id=order.client_order_id)
        self._open_order.order = order
        self._entry_quote_prepared = True

    @property
    def is_perpetual(self) -> bool:
        """
        Check if the exchange connector is perpetual.

        :return: True if the exchange connector is perpetual, False otherwise.
        """
        return self.is_perpetual_connector(self.config.connector_name)

    @property
    def is_trading(self):
        """
        Check if the position is trading.

        :return: True if the position is trading, False otherwise.
        """
        return self.status == RunnableStatus.RUNNING and self.open_filled_amount > Decimal("0")

    @property
    def open_filled_amount(self) -> Decimal:
        """
        Get the filled amount of the open order.

        :return: The filled amount of the open order if it exists, otherwise 0.
        """
        if self._open_order:
            if self._open_order.fee_asset == self.config.trading_pair.split("-")[0]:
                open_filled_amount = self._open_order.executed_amount_base - self._open_order.cum_fees_base
            else:
                open_filled_amount = self._open_order.executed_amount_base
            return self.connectors[self.config.connector_name].quantize_order_amount(
                trading_pair=self.config.trading_pair,
                amount=open_filled_amount)
        else:
            return Decimal("0")

    @property
    def amount_to_close(self) -> Decimal:
        """
        Get the amount to close the position.

        :return: The amount to close the position.
        """
        return self.open_filled_amount - self.close_filled_amount

    @property
    def open_filled_amount_quote(self) -> Decimal:
        """
        Get the filled amount of the open order in quote currency.

        :return: The filled amount of the open order in quote currency.
        """
        return self.open_filled_amount * self.entry_price if self.open_filled_amount else Decimal("0")

    @property
    def close_filled_amount(self) -> Decimal:
        """
        Get the filled amount of the close order.

        :return: The filled amount of the close order if it exists, otherwise 0.
        """
        return self._close_order.executed_amount_base if self._close_order else Decimal("0")

    @property
    def close_filled_amount_quote(self) -> Decimal:
        """
        Get the filled amount of the close order in quote currency.

        :return: The filled amount of the close order in quote currency.
        """
        return self.close_filled_amount * self.close_price if self.close_filled_amount else Decimal("0")

    @property
    def filled_amount(self) -> Decimal:
        """
        Get the filled amount of the position.
        """
        return self.open_filled_amount + self.close_filled_amount

    @property
    def filled_amount_quote(self) -> Decimal:
        """
        Get the filled amount of the position in quote currency.
        """
        return self.open_filled_amount_quote + self.close_filled_amount_quote if self.close_type != CloseType.POSITION_HOLD else Decimal("0")

    @property
    def is_expired(self) -> bool:
        """
        Check if the position is expired.

        :return: True if the position is expired, False otherwise.
        """
        return self.end_time and self.end_time <= self._strategy.current_timestamp

    @property
    def current_market_price(self) -> Decimal:
        """
        This method is responsible for getting the current market price to be used as a reference for control barriers.

        :return: The current market price.
        """
        price_type = PriceType.BestBid if self.config.side == TradeType.BUY else PriceType.BestAsk
        return self.get_price(self.config.connector_name, self.config.trading_pair, price_type=price_type)

    @property
    def entry_price(self) -> Decimal:
        """
        This method is responsible for getting the entry price. If the open order is done, it returns the average executed price.
        If the entry price is set in the configuration, it returns the entry price from the configuration.
        Otherwise, it returns the best ask price for buy orders and the best bid price for sell orders.

        :return: The entry price.
        """
        if self._open_order and self._open_order.is_done:
            return self._open_order.average_executed_price
        elif self.config.use_configured_entry_price:
            return self.config.entry_price
        elif self.config.triple_barrier_config.open_order_type == OrderType.LIMIT_MAKER:
            if self.config.side == TradeType.BUY:
                best_bid = self.get_price(self.config.connector_name, self.config.trading_pair, PriceType.BestBid)
                return min(self.config.entry_price, best_bid)
            else:
                best_ask = self.get_price(self.config.connector_name, self.config.trading_pair, PriceType.BestAsk)
                return max(self.config.entry_price, best_ask)
        else:
            return self.config.entry_price

    @property
    def close_price(self) -> Decimal:
        """
        This method is responsible for getting the close price. If the close order is done, it returns the average executed price.
        Otherwise, it returns the current market price.

        :return: The close price.
        """
        if self._close_order and self._close_order.is_done:
            return self._close_order.average_executed_price
        else:
            return self.current_market_price

    @property
    def close_order_side(self):
        return TradeType.BUY if self.config.side == TradeType.SELL else TradeType.SELL

    @property
    def close_position_action(self) -> PositionAction:
        """
        Position action used for the close orders (take profit / stop loss / time limit).

        In ONEWAY position mode the account holds a single netted position, so tagging the close as
        ``PositionAction.CLOSE`` — which Binance and Hyperliquid translate into a reduce-only order — is both
        unnecessary and harmful: opposite-side level executors net against the shared position and their
        genuine reducing / round-trip orders get rejected ("reduce-only would increase position" / "ReduceOnly
        Order is rejected.", issues #8269 and #8283). OKX and Gate.io already treat ONEWAY as a plain netting
        account; we mirror that here by sending the close as a normal order (``PositionAction.OPEN`` carries no
        reduce-only flag) so buys and sells net freely. HEDGE mode keeps ``PositionAction.CLOSE`` because long
        and short positions are tracked separately and the close must target the right side.
        """
        if self.is_perpetual:
            connector = self.connectors[self.config.connector_name]
            if connector.position_mode == PositionMode.ONEWAY:
                return PositionAction.OPEN
        return PositionAction.CLOSE

    @property
    def trade_pnl_pct(self) -> Decimal:
        """
        Calculate the trade pnl (Pure pnl without fees)

        :return: The trade pnl percentage.
        """
        if self.open_filled_amount != Decimal("0") and self.close_type not in [CloseType.FAILED, CloseType.POSITION_HOLD]:
            if self.config.side == TradeType.BUY:
                return (self.close_price - self.entry_price) / self.entry_price
            else:
                return (self.entry_price - self.close_price) / self.entry_price
        else:
            return Decimal("0")

    @property
    def trade_pnl_quote(self) -> Decimal:
        """
        Calculate the trade pnl in quote asset

        :return: The trade pnl in quote asset.
        """
        if self.open_filled_amount == 0:
            return Decimal("0")
        return self.trade_pnl_pct * self.open_filled_amount * self.entry_price

    def get_net_pnl_quote(self) -> Decimal:
        """
        Calculate the net pnl in quote asset

        :return: The net pnl in quote asset.
        """
        return self.trade_pnl_quote - self.cum_fees_quote

    def get_cum_fees_quote(self) -> Decimal:
        """
        Calculate the cumulative fees in quote asset

        :return: The cumulative fees in quote asset.
        """
        orders = [self._open_order, self._close_order]
        if self._take_profit_limit_order and self._take_profit_limit_order != self._close_order:
            orders.append(self._take_profit_limit_order)
        return sum([order.cum_fees_quote for order in orders if order])

    def get_net_pnl_pct(self) -> Decimal:
        """
        Calculate the net pnl percentage

        :return: The net pnl percentage.
        """
        return self.net_pnl_quote / self.open_filled_amount_quote if self.open_filled_amount_quote != Decimal("0") else Decimal("0")

    @property
    def end_time(self) -> Optional[float]:
        """
        Calculate the end time of the position based on the time limit

        :return: The end time of the position.
        """
        if not self.config.triple_barrier_config.time_limit:
            return None
        return self.config.timestamp + self.config.triple_barrier_config.time_limit

    @property
    def take_profit_price(self):
        """
        This method is responsible for calculating the take profit price to place the take profit limit order.

        :return: The take profit price.
        """
        if self.config.side == TradeType.BUY:
            take_profit_price = self.entry_price * (1 + self.config.triple_barrier_config.take_profit)
            if self.config.triple_barrier_config.take_profit_order_type == OrderType.LIMIT_MAKER:
                take_profit_price = max(take_profit_price,
                                        self.get_price(self.config.connector_name, self.config.trading_pair,
                                                       PriceType.BestAsk))
        else:
            take_profit_price = self.entry_price * (1 - self.config.triple_barrier_config.take_profit)
            if self.config.triple_barrier_config.take_profit_order_type == OrderType.LIMIT_MAKER:
                take_profit_price = min(take_profit_price,
                                        self.get_price(self.config.connector_name, self.config.trading_pair,
                                                       PriceType.BestBid))
        return take_profit_price

    async def control_task(self):
        """
        This method is responsible for controlling the task based on the status of the executor.

        :return: None
        """
        if self.status == RunnableStatus.RUNNING:
            self.control_open_order()
            self.control_barriers()
        elif self.status == RunnableStatus.SHUTTING_DOWN:
            await self.control_shutdown_process()

    @property
    def _is_managed_maker_entry(self):
        return (self.config.mm_session_id is not None and self.config.use_configured_entry_price
                and self.config.triple_barrier_config.open_order_type == OrderType.LIMIT_MAKER)

    async def _wait_for_control_tick(self):
        if not self._is_managed_maker_entry and not self._waiting_for_entry_balance:
            return await super()._wait_for_control_tick()
        if self.terminated.is_set():
            return
        try:
            await asyncio.wait_for(self._shutdown_orders_changed.wait(), timeout=self.update_interval)
        except asyncio.TimeoutError:
            pass
        finally:
            self._shutdown_orders_changed.clear()

    def all_orders_completed(self):
        """
        This method is responsible for checking if the open orders are completed.

        :return: True if the open orders are completed, False otherwise.
        """
        open_order_condition = not self._open_order or self._open_order.is_done
        take_profit_condition = not self._take_profit_limit_order or self._take_profit_limit_order.is_done
        close_order_condition = not self._close_order or self._close_order.is_done
        return open_order_condition and take_profit_condition and close_order_condition

    async def control_shutdown_process(self):
        """
        This method is responsible for controlling the shutdown process of the executor.

        :return: None
        """
        self.close_timestamp = self._strategy.current_timestamp
        if self.all_orders_completed():
            self._waiting_for_entry_balance = not self._entry_balance_ready_for_shutdown()
            if self._waiting_for_entry_balance:
                return
            if self.close_type == CloseType.POSITION_HOLD:
                self._held_position_orders = self._collect_held_position_orders()
                if len(self._held_position_orders) == 0:
                    self.close_type = CloseType.EARLY_STOP
                # Bring the financial checkpoint forward once the full Spot
                # entry is ready. The report still has to commit before reuse.
                self.stop(immediate_report=bool(self._held_position_orders) and self._is_managed_maker_entry
                          and self.config.connector_name == 'okx' and self._completed_entry_fill() is not None)
            elif self.open_and_close_volume_match():
                self.stop()
            else:
                await self.control_close_order()
                self._current_retries += 1
        else:
            self.cancel_open_orders()
            await self._wait_for_shutdown_orders()
            return
        if self.status != RunnableStatus.TERMINATED:
            await self._sleep(5.0)

    def _entry_balance_ready_for_shutdown(self):
        # Keep a terminal partial reserved until the wallet or hedge leg covers it.
        restored = self._restored_pending_entry
        if restored is not None and restored.executed_amount_base:
            entries = [restored]
        elif (self.config.connector_name in ('okx', 'okx_perpetual') and self.config.mm_session_id
              and self.close_type == CloseType.POSITION_HOLD):
            entries = [tracked.order for tracked in (*self._failed_orders, self._open_order)
                       if tracked and tracked.order and tracked.order.trade_type == self.config.side
                       and tracked.executed_amount_base > 0]
        else:
            return True
        if not entries:
            return True
        evidence = EntryFillEvidence.from_orders(entries)
        if evidence is None:
            return False
        # A temporary withdrawal may be followed by admission of the same
        # session. Transfer the fence before letting Stop drain the executor.
        retain_entry_fill(self.connectors[self.config.connector_name], self.config.trading_pair, self.config.side, evidence)
        controller = getattr(self._strategy, 'controllers', {}).get(self.config.controller_id)
        if restored is None and getattr(controller, '_session_admitted', False) is not True:
            return True
        covers = getattr(controller, '_entry_account_covers_fill', None)
        ready = callable(covers) and covers(self, *evidence) is True
        if self.config.connector_name == 'okx':
            observe_spot_quote_entry_stage(self, 'shutdown_account_ready_at_ns' if ready else 'shutdown_account_wait_at_ns')
        return ready

    async def _wait_for_shutdown_orders(self):
        """Keep the existing retry deadline; terminal callbacks can end idle waiting.

        A single ACK cannot release this barrier while another order is pending.
        An entry without a native order at shutdown still needs its first
        cancel when the ACK arrives. Only terminal evidence ends the wait.
        """
        if self.all_orders_completed():
            return
        entry = self._open_order
        awaiting_entry = entry if self._is_managed_maker_entry and entry and entry.order is None else None
        deadline = asyncio.create_task(self._sleep(5.0), name="position-shutdown-deadline")
        changed = None
        try:
            while not self.all_orders_completed():
                self._shutdown_orders_changed.clear()
                changed = asyncio.create_task(self._shutdown_orders_changed.wait(), name="position-shutdown-notify")
                done, _ = await asyncio.wait((deadline, changed), return_when=asyncio.FIRST_COMPLETED)
                if deadline in done:
                    await deadline
                    break
                await changed
                if awaiting_entry is not None and self._open_order is awaiting_entry:
                    order = awaiting_entry.order
                    if (order is not None and order.client_order_id == awaiting_entry.order_id
                            and order.trading_pair == self.config.trading_pair and order.trade_type == self.config.side
                            and order.exchange_order_id and not order.is_done
                            and order.current_state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED)):
                        awaiting_entry = None
                        self.cancel_open_order()
        finally:
            tasks = [task for task in (deadline, changed) if task is not None]
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def open_and_close_volume_match(self):
        if self.open_filled_amount == Decimal("0"):
            return True
        else:
            return self._close_order and self._close_order.is_filled

    async def control_close_order(self):
        """
        This method is responsible for controlling the close order. If the close order is filled and the open orders are
        completed, it stops the executor. If the close order is not placed, it places the close order. If the close order
        is not filled, it waits for the close order to be filled and requests the order information to the connector.
        """
        if self._close_order:
            in_flight_order = self.get_in_flight_order(self.config.connector_name,
                                                       self._close_order.order_id) if not self._close_order.order else self._close_order.order
            if in_flight_order:
                self._close_order.order = in_flight_order
                connector = self.connectors[self.config.connector_name]
                await connector._update_orders_with_error_handler(
                    orders=[in_flight_order],
                    error_handler=connector._handle_update_error_for_lost_order)
                self.logger().info("Waiting for close order to be filled")
            else:
                self._failed_orders.append(self._close_order)
                self._close_order = None
        else:
            self.place_close_order_and_cancel_open_orders(close_type=self.close_type)

    async def on_start(self):
        """
        This method is responsible for starting the executor and validating if the position is expired. The base method
        validates if there is enough balance to place the open order.

        :return: None
        """
        await super().on_start()
        if self.is_expired:
            self.close_type = CloseType.EXPIRED
            self.stop()

    def control_open_order(self):
        """
        This method is responsible for controlling the open order. It checks if the open order is not placed and if the
        close price is within the activation bounds to place the open order.

        :return: None
        """
        if not self._open_order:
            if self._is_within_activation_bounds(self.config.entry_price, self.config.side,
                                                 self.config.triple_barrier_config.open_order_type):
                self.place_open_order()
        else:
            if self._open_order.order and not self._open_order.is_filled and \
                    not self._is_within_activation_bounds(self.config.entry_price, self.config.side,
                                                          self.config.triple_barrier_config.open_order_type):
                self.cancel_open_order()

    def _is_within_activation_bounds(self, order_price: Decimal, side: TradeType, order_type: OrderType) -> bool:
        """
        This method is responsible for checking if the close price is within the activation bounds to place the open
        order. If the activation bounds are not set, it returns True. This makes the executor more capital efficient.

        :param close_price: The close price to be checked.
        :return: True if the close price is within the activation bounds, False otherwise.
        """
        activation_bounds = self.config.activation_bounds
        if activation_bounds:
            mid_price = self.get_price(self.config.connector_name, self.config.trading_pair, PriceType.MidPrice)
            if order_type.is_limit_type():
                if side == TradeType.BUY:
                    return order_price >= mid_price * (1 - activation_bounds[0])
                else:
                    return order_price <= mid_price * (1 + activation_bounds[0])
            else:
                if side == TradeType.BUY:
                    min_price_to_buy = order_price * (1 - activation_bounds[0])
                    max_price_to_buy = order_price * (1 + activation_bounds[1])
                    return min_price_to_buy <= mid_price <= max_price_to_buy
                else:
                    min_price_to_sell = order_price * (1 - activation_bounds[1])
                    max_price_to_sell = order_price * (1 + activation_bounds[0])
                    return min_price_to_sell <= mid_price <= max_price_to_sell
        else:
            return True

    def place_open_order(self):
        """
        This method is responsible for placing the open order.

        :return: None
        """
        if (self._restored_pending_entry is not None
                or self.config.mm_session_id is not None
                and any(tracked.executed_amount_base > 0 for tracked in self._failed_orders)):
            self.early_stop(keep_position=True)
            return  # A late fill on a retired attempt still belongs to this position.
        if (not self._entry_quote_prepared and self._open_order is None and not self._failed_orders
                and self.config.mm_session_id is not None and self.config.use_configured_entry_price):
            controllers = getattr(self._strategy, 'controllers', {})
            controller = controllers.get(self.config.controller_id) if isinstance(controllers, dict) else None
            prepare = getattr(type(controller), 'prepare_entry_order', None)
            if controller is None:
                self.early_stop(keep_position=True)
                return
            if prepare is not None:
                fresh = prepare(controller, self.config)
                if fresh is None:
                    self.early_stop(keep_position=True)
                    return
                self.config = fresh
            self._entry_quote_prepared = True
        order_id = self.place_order(
            connector_name=self.config.connector_name,
            trading_pair=self.config.trading_pair,
            order_type=self.config.triple_barrier_config.open_order_type,
            amount=self.config.amount,
            price=self.entry_price,
            side=self.config.side,
            position_action=PositionAction.OPEN,
        )
        self._open_order = TrackedOrder(order_id=order_id)
        self.logger().debug(f"Executor ID: {self.config.id} - Placing open order {order_id}")

    def control_barriers(self):
        """
        This method is responsible for controlling the barriers. It controls the stop loss, take profit, time limit and
        trailing stop.

        :return: None
        """
        if self._open_order and self._open_order.is_filled and self.open_filled_amount >= self.trading_rules.min_order_size \
                and self.open_filled_amount_quote >= self.trading_rules.min_notional_size:
            self.control_stop_loss()
            if self.status != RunnableStatus.RUNNING:
                return
            self.control_trailing_stop()
            if self.status != RunnableStatus.RUNNING:
                return
            self.control_take_profit()
            if self.status != RunnableStatus.RUNNING:
                return
        self.control_time_limit()

    def place_close_order_and_cancel_open_orders(self, close_type: CloseType, price: Decimal = Decimal("NaN")):
        """
        This method is responsible for placing the close order and canceling the open orders. If the difference between
        the open filled amount and the close filled amount is greater than the minimum order size, it places the close
        order. It also cancels the open orders.

        :param close_type: The type of the close order.
        :param price: The price to be used in the close order.
        :return: None
        """
        self.cancel_open_orders()
        if self.amount_to_close >= self.trading_rules.min_order_size and close_type != CloseType.POSITION_HOLD:
            order_id = self.place_order(
                connector_name=self.config.connector_name,
                trading_pair=self.config.trading_pair,
                order_type=OrderType.MARKET,
                amount=self.amount_to_close,
                price=price,
                side=self.close_order_side,
                position_action=self.close_position_action,
            )
            self._close_order = TrackedOrder(order_id=order_id)
            self.logger().debug(f"Executor ID: {self.config.id} - Placing close order {order_id} --> Filled amount: {self.open_filled_amount}")
        self.close_type = close_type
        self.close_timestamp = self._strategy.current_timestamp
        self._status = RunnableStatus.SHUTTING_DOWN

    def cancel_open_orders(self):
        """
        This method is responsible for canceling the open orders.

        :return: None
        """
        if self._open_order and self._open_order.order and self._open_order.order.is_open:
            self.cancel_open_order()
        if self._take_profit_limit_order and self._take_profit_limit_order.order and self._take_profit_limit_order.order.is_open:
            self.cancel_take_profit()

    def control_stop_loss(self):
        """
        This method is responsible for controlling the stop loss. If the net pnl percentage is less than the stop loss
        percentage, it places the close order and cancels the open orders.

        :return: None
        """
        if self.config.triple_barrier_config.stop_loss:
            if self.net_pnl_pct <= -self.config.triple_barrier_config.stop_loss:
                self.place_close_order_and_cancel_open_orders(close_type=CloseType.STOP_LOSS)

    def control_take_profit(self):
        """
        This method is responsible for controlling the take profit. If the net pnl percentage is greater than the take
        profit percentage, it places the close order and cancels the open orders. If the take profit order type is limit,
        it places the take profit limit order. If the amount of the take profit order is different than the total amount
        executed in the open order, it renews the take profit order (can happen with partial fills).

        :return: None
        """
        if self.config.triple_barrier_config.take_profit:
            if self.config.triple_barrier_config.take_profit_order_type.is_limit_type():
                is_within_activation_bounds = self._is_within_activation_bounds(
                    self.take_profit_price, self.close_order_side,
                    self.config.triple_barrier_config.take_profit_order_type)
                if not self._take_profit_limit_order:
                    if is_within_activation_bounds:
                        self.place_take_profit_limit_order()
                else:
                    if self._take_profit_limit_order.is_open and not self._take_profit_limit_order.is_filled and \
                            not is_within_activation_bounds:
                        self.cancel_take_profit()
            elif self.net_pnl_pct >= self.config.triple_barrier_config.take_profit:
                self.place_close_order_and_cancel_open_orders(close_type=CloseType.TAKE_PROFIT)

    def control_time_limit(self):
        """
        This method is responsible for controlling the time limit. If the position is expired, it places the close order
        and cancels the open orders.

        :return: None
        """
        if self.is_expired:
            self.place_close_order_and_cancel_open_orders(close_type=CloseType.TIME_LIMIT)

    def place_take_profit_limit_order(self):
        """
        This method is responsible for placing the take profit limit order.

        :return: None
        """
        order_id = self.place_order(
            connector_name=self.config.connector_name,
            trading_pair=self.config.trading_pair,
            amount=self.amount_to_close,
            price=self.take_profit_price,
            order_type=self.config.triple_barrier_config.take_profit_order_type,
            position_action=self.close_position_action,
            side=self.close_order_side,
        )
        self._take_profit_limit_order = TrackedOrder(order_id=order_id)
        self.logger().debug(f"Executor ID: {self.config.id} - Placing take profit order {order_id}")

    def renew_take_profit_order(self):
        """
        This method is responsible for renewing the take profit order.

        :return: None
        """
        self.cancel_take_profit()
        self.place_take_profit_limit_order()
        self.logger().debug("Renewing take profit order")

    def cancel_take_profit(self):
        """
        This method is responsible for canceling the take profit order.

        :return: None
        """
        self._strategy.cancel(
            connector_name=self.config.connector_name,
            trading_pair=self.config.trading_pair,
            order_id=self._take_profit_limit_order.order_id
        )
        self.logger().debug("Removing take profit")

    def cancel_open_order(self):
        """
        This method is responsible for canceling the open order.

        :return: None
        """
        self._strategy.cancel(
            connector_name=self.config.connector_name,
            trading_pair=self.config.trading_pair,
            order_id=self._open_order.order_id
        )
        self.logger().debug("Removing open order")

    def early_stop(self, keep_position: bool = False):
        """
        This method allows strategy to stop the executor early.

        :return: None
        """
        self.close_type = CloseType.POSITION_HOLD if keep_position else CloseType.EARLY_STOP
        self._status = RunnableStatus.SHUTTING_DOWN
        if self._is_managed_maker_entry:
            self._shutdown_orders_changed.set()

    def _collect_held_position_orders(self) -> List[Dict]:
        """Snapshot residual exposure for a forced stop at the shutdown deadline.

        Same fills the POSITION_HOLD branch of control_shutdown_process would retain:
        the entry and any close-side fills, deduped by client order id.
        """
        held = list(self._held_position_orders)
        seen = {order.get("client_order_id") for order in held}
        # Cancel/failure callbacks move tracked orders out of the live slots.
        # Their already executed portion still belongs to the position hold.
        for tracked in (*self._failed_orders, self._open_order, self._close_order, self._take_profit_limit_order):
            if (tracked and tracked.order and (tracked.is_filled or tracked.executed_amount_base > 0)
                    and tracked.order.client_order_id not in seen):
                seen.add(tracked.order.client_order_id)
                from hummingbot.client.config.runtime_config import postgres_requested
                if self.config.mm_session_id is not None and postgres_requested():
                    from hummingbot.model.runtime_journal import held_order_snapshot
                    held.append(held_order_snapshot(tracked.order))
                else:
                    held.append(tracked.order.to_json())
        return held

    def record_spot_archive(self):
        """Pass only a verified retired first leg to the tracker before removal."""
        if self.is_closed and self._failed_orders and self.config.connector_name == 'okx':
            record_archived_spot_cancel(self.spot_retention_entry(), self.config)

    def spot_retention_entry(self):
        """Identify the executor's filled or retired entry. Never release its reservation."""
        from hummingbot.core.order_submission_guard import proved_zero_fill_rejection

        if (self.config.connector_name != 'okx' or not self._is_managed_maker_entry
                or self._close_order or self._take_profit_limit_order or self._restored_pending_entry is not None
                or self._held_position_orders or self._entry_completion_conflict or self._current_retries):
            return None
        if self._open_order:
            if (self.status not in (RunnableStatus.RUNNING, RunnableStatus.SHUTTING_DOWN)
                    or self._failed_orders or self._completed_entry_fill() is None):
                return None
            tracked = self._open_order
        else:
            if (self.status not in (RunnableStatus.SHUTTING_DOWN, RunnableStatus.TERMINATED)
                    or self.close_type not in (CloseType.POSITION_HOLD, CloseType.EARLY_STOP)
                    or self._entry_completion is not None or len(self._failed_orders) != 1):
                return None
            tracked, = self._failed_orders
        order = tracked.order
        if not matches_spot_entry(order, self.config, tracked.order_id):
            return None
        if self._open_order:
            if self._entry_completion is not None and self._entry_completion != (
                    order.client_order_id, order.exchange_order_id, order.executed_amount_base):
                return None
            return order
        if order.order_fills or order.executed_amount_base != 0 or order.executed_amount_quote != 0:
            return None
        if (order.current_state == OrderState.CANCELED and isinstance(order.exchange_order_id, str)
                and order.exchange_order_id.strip()):
            evidence = getattr(order, '_recovery_evidence', None)
            if evidence is not None and not evidence.matches_unfilled(order.exchange_order_id, OrderState.CANCELED):
                return None
            return order
        if order.is_failure and proved_zero_fill_rejection(order):
            return order
        return None

    def _tracked_order(self, order_id: str) -> Optional[TrackedOrder]:
        if order_id:
            for tracked in (self._open_order, self._close_order, self._take_profit_limit_order):
                if tracked is not None and tracked.order_id == order_id:
                    return tracked
        return None

    def update_tracked_orders_with_order_id(self, order_id: str):
        """Resolve the owning leg before touching the shared connector tracker."""
        tracked = self._tracked_order(order_id)
        if tracked is not None:
            tracked.order = self.get_in_flight_order(self.config.connector_name, order_id)
            if tracked is self._open_order and self.status == RunnableStatus.SHUTTING_DOWN and self._is_managed_maker_entry:
                self._shutdown_orders_changed.set()
        return tracked

    def process_order_created_event(self, _, market, event: Union[BuyOrderCreatedEvent, SellOrderCreatedEvent]):
        """
        This method is responsible for processing the order created event. Here we will update the TrackedOrder with the
        order_id.
        """
        tracked = self.update_tracked_orders_with_order_id(event.order_id)
        if (tracked is not None and tracked is self._open_order and tracked.order is not None
                and self.config.connector_name == 'okx' and self.config.mm_session_id):
            notify = getattr(self._strategy, 'notify_executor_entry_created', None)
            if callable(notify):
                notify(self)

    def process_order_filled_event(self, _, market, event: OrderFilledEvent):
        """Retain fills from this executor's entry while it can still be live."""
        tracked = self.update_tracked_orders_with_order_id(event.order_id)
        if (self.config.mm_session_id and self.config.connector_name in ('okx', 'okx_perpetual')
                and tracked is not None and tracked is self._open_order and tracked.order):
            # The tracker has applied this trade before publishing the event.
            # Other levels can reach dispatch before this order becomes terminal.
            order = self._open_order.order
            trade = order.order_fills.get(getattr(event, 'exchange_trade_id', None))
            if trade is not None:
                retain_entry_fill(self.connectors[self.config.connector_name], order.trading_pair, order.trade_type,
                                  EntryFillEvidence.from_trade(trade, order.last_fill_received_ns))

    def process_order_completed_event(self, _, market, event: Union[BuyOrderCompletedEvent, SellOrderCompletedEvent]):
        """Route a completion only to its owner, including a late retired attempt."""
        tracked = self.update_tracked_orders_with_order_id(event.order_id)
        if tracked is None:
            if self._failed_orders and any(order.order_id == event.order_id for order in self._failed_orders):
                self._entry_completion_conflict = True
            return
        self._shutdown_orders_changed.set()

        if self._is_managed_maker_entry and tracked is self._open_order:
            completion = (event.order_id, getattr(event, 'exchange_order_id', None), event.base_asset_amount)
            if self._entry_completion is None:
                self._entry_completion = completion
            elif self._entry_completion != completion:
                self._entry_completion_conflict = True
            observe_spot_quote_fill(self, event.order_id)
            notify = getattr(self._strategy, 'notify_executor_entry_filled', None)
            if callable(notify):
                notify(self)

        if tracked is self._take_profit_limit_order:
            self.close_type = CloseType.TAKE_PROFIT
            self._close_order = self._take_profit_limit_order
            self._status = RunnableStatus.SHUTTING_DOWN

    def process_order_canceled_event(self, _, market: ConnectorBase, event: OrderCancelledEvent):
        """
        This method is responsible for processing the order canceled event
        """
        self._notify_shutdown_order_change(event.order_id)
        if self._close_order and event.order_id == self._close_order.order_id:
            self._retain_managed_terminal_order(self._close_order)
            self._failed_orders.append(self._close_order)
            self._close_order = None
        if self._open_order and event.order_id == self._open_order.order_id:
            managed_maker = self._is_managed_maker_entry
            self._retain_managed_terminal_order(self._open_order)
            order = self._open_order.order
            retire = (self.status == RunnableStatus.RUNNING and order is not None and order.is_cancelled
                      and (managed_maker and order.exchange_order_id
                           or self.config.mm_session_id is not None and order.executed_amount_base > 0))
            self._failed_orders.append(self._open_order)
            self._open_order = None
            if retire:
                self.early_stop(keep_position=True)
                self.logger().debug('Maker entry canceled; retiring executor_id=%s order_id=%s executed_base=%s',
                                    self.config.id, event.order_id, order.executed_amount_base)
            elif self._restored_pending_entry is not None:
                self.early_stop(keep_position=True)
        if self._take_profit_limit_order and event.order_id == self._take_profit_limit_order.order_id:
            self._retain_managed_terminal_order(self._take_profit_limit_order)
            self._failed_orders.append(self._take_profit_limit_order)
            self._take_profit_limit_order = None

    def process_order_failed_event(self, _, market, event: MarketOrderFailureEvent):
        """
        This method is responsible for processing the order failed event. Here we will add the InFlightOrder to the
        failed orders list.
        """
        self._notify_shutdown_order_change(event.order_id)
        if self._open_order and event.order_id == self._open_order.order_id:
            from hummingbot.core.order_submission_guard import MAKER_REPRICE_REASONS, proved_zero_fill_rejection

            rejection = (event.error_message if event.error_type == 'QuoteRefreshRequired'
                         and event.error_message in MAKER_REPRICE_REASONS else event.error_type)
            observe_spot_quote_executor(self.config, 'rejected', event.order_id, reason=rejection)
            managed = getattr(self.config, 'mm_session_id', None) is not None
            session_closed = (event.error_type == 'SessionSubmissionBlocked' and managed
                              and self.config.triple_barrier_config.open_order_type == OrderType.LIMIT_MAKER)
            rejected = self._open_order
            self._retain_managed_terminal_order(rejected)
            self._failed_orders.append(rejected)
            self._open_order = None
            if managed and rejected.executed_amount_base > 0:
                if self.status == RunnableStatus.RUNNING:
                    self.early_stop(keep_position=True)
                self.logger().info('Holding partial entry after order failure: order_id=%s executed_base=%s',
                                   event.order_id, rejected.executed_amount_base)
                return
            # A configured entry cannot fix a fresh spread rejection by retrying
            # its immutable price. Reuse normal shutdown/held-fill bookkeeping;
            # only the controller may build a replacement from current policy.
            managed_reprice = (rejection in MAKER_REPRICE_REASONS and managed
                               and self.config.triple_barrier_config.open_order_type == OrderType.LIMIT_MAKER)
            reprice = (event.error_type == "QuoteRefreshRequired" and (self.config.use_configured_entry_price or managed_reprice)
                       and self.status == RunnableStatus.RUNNING)
            controller_wait = event.error_type in ('PositionCheckpointOrderWait', 'MarketDataOrderWait')
            outflow_wait = (event.error_type in ("SpotOutflowBlocked", "SpotOutflowPending") and managed
                            and self.config.connector_name == 'okx' and self.config.side == TradeType.BUY
                            and self.config.triple_barrier_config.open_order_type == OrderType.LIMIT_MAKER)
            # A proved empty entry can publish immediately. The controller
            # rechecks the wallet and all other gates before proposing again.
            wallet_wait = (event.error_type == 'MarketDataOrderWait' and event.error_message == 'account_balance_unavailable'
                           and self.config.connector_name == 'okx' and self.status == RunnableStatus.RUNNING)
            if ((reprice or wallet_wait) and self._is_managed_maker_entry
                    and self._close_order is None and self._take_profit_limit_order is None
                    and self._restored_pending_entry is None and not self._held_position_orders
                    and all(proved_zero_fill_rejection(tracked.order) for tracked in self._failed_orders)):
                self.close_type = CloseType.EARLY_STOP
                self.stop(immediate_report=True)
            elif reprice or (outflow_wait or session_closed or controller_wait) and self.status == RunnableStatus.RUNNING:
                # An unchanged cap or retired session cannot be repaired with a
                # new local identity. Drain/hold native effects normally; only
                # fresh controller/session admission can authorize a replacement.
                self.early_stop(keep_position=True)
            self._log_order_failure("Open", event, reprice=reprice or controller_wait, outflow_wait=outflow_wait,
                                    session_closed=session_closed)
            if not (outflow_wait or session_closed or controller_wait):
                self._current_retries += 1
        elif self._close_order and event.order_id == self._close_order.order_id:
            self._retain_managed_terminal_order(self._close_order)
            self._failed_orders.append(self._close_order)
            self._close_order = None
            self._log_order_failure("Close", event)
            self._current_retries += 1
        elif self._take_profit_limit_order and event.order_id == self._take_profit_limit_order.order_id:
            self._retain_managed_terminal_order(self._take_profit_limit_order)
            self._failed_orders.append(self._take_profit_limit_order)
            self._take_profit_limit_order = None
            self._log_order_failure("Take profit", event)

    def _notify_shutdown_order_change(self, order_id: str):
        # These synchronous callbacks finish bookkeeping before a waiter can run.
        if self._tracked_order(order_id) is not None:
            self._shutdown_orders_changed.set()

    def _log_order_failure(self, role: str, event: MarketOrderFailureEvent, *, reprice: bool = False,
                           outflow_wait: bool = False, session_closed: bool = False):
        from hummingbot.core.order_submission_guard import submission_block_log_context
        context = submission_block_log_context(event.error_type, event.error_message)
        if context is None:
            self.logger().error(f"{role} order failed {event.order_id}. Retrying {self._current_retries}/{self._max_retries}")
            return
        level, reason = context
        if event.error_type in ('QuoteRefreshRequired', 'SpotOutflowBlocked', 'SpotOutflowPending', 'MarketDataOrderWait'):
            # The connector owns the operational warning; executor
            # retirement and its per-order diagnostic remain intact.
            level = logging.DEBUG
        if session_closed:
            action = "Retiring entry executor for a closed session; no local retry."
        elif outflow_wait:
            action = "Waiting for outflow capacity through the controller; no local retry."
        else:
            action = "Retiring entry executor for a fresh quote." if reprice else f"Retry count {self._current_retries}/{self._max_retries}."
        self.logger().log(
            level, "%s order blocked by service checks: order_id=%s reason=%s. %s",
            role, event.order_id, event.error_message or reason, action,
            extra={"event": "order_submission_blocked", "reason_code": reason,
                   "scope": "executor", "error_type": event.error_type},
        )

    def _completed_entry_fill(self):
        order = self._open_order.order if self._open_order else None
        if (order is None or not order.exchange_order_id
                or not isinstance(order.amount, Decimal) or not isinstance(order.executed_amount_base, Decimal)
                or not order.amount.is_finite() or not order.executed_amount_base.is_finite()
                or not 0 < order.amount == order.executed_amount_base or not order.is_filled):
            return None
        return EntryFillEvidence.from_orders((order,))

    def _completed_entry_fill_timestamp(self):
        fill = self._completed_entry_fill()
        return fill.timestamp if fill is not None else None

    def get_custom_info(self) -> Dict:
        unfilled_managed = not self.filled_amount and (self.config.mm_session_id is not None or self.config.use_configured_entry_price)
        fill = self._completed_entry_fill()
        # An empty order list is also possible after a cancel or failure. Only
        # the initial maker state precedes the prepare/send boundary.
        unsent = (self.config.connector_name == 'okx' and self._is_managed_maker_entry
                  and not self._entry_quote_prepared and not self._failed_orders
                  and self._entry_completion is None and not self._entry_completion_conflict
                  and self._restored_pending_entry is None and self._open_order is None
                  and self._close_order is None and self._take_profit_limit_order is None)
        # Keep a lookup key only on the transient stopping report. A canceled
        # entry must never reappear among working order_ids.
        canceled = None
        if self.status == RunnableStatus.SHUTTING_DOWN and self._open_order is None and self._failed_orders:
            retired = self.spot_retention_entry()
            if (retired is not None and retired.current_state == OrderState.CANCELED
                    and getattr(retired, '_managed_terminal_proved', False) is True):
                canceled = (retired.client_order_id, retired.exchange_order_id)
        return {
            "level_id": self.config.level_id,
            **({"canceled_entry": canceled} if canceled else {}),
            "current_position_average_price": None if unfilled_managed else self.entry_price,
            "side": self.config.side,
            "current_retries": self._current_retries,
            "max_retries": self._max_retries,
            "close_price": None if unfilled_managed else self.close_price,
            "open_order_last_update": self._open_order.last_update_timestamp if self._open_order else None,
            "entry_order_filled": fill is not None,
            **({"entry_not_submitted": True} if unsent else {}),
            "entry_order_last_fill_timestamp": fill.timestamp if fill else None,
            **({"entry_fill_received_ns": fill.received_ns, "entry_fill_trade_id": fill.trade_id} if fill else {}),
            "order_ids": [order.order_id for order in [self._open_order, self._close_order, self._take_profit_limit_order] if order],
            "held_position_orders": self._held_position_orders,
        }

    def to_format_status(self, scale=1.0):
        lines = []
        current_price = self.get_price(self.config.connector_name, self.config.trading_pair)
        amount_in_quote = self.entry_price * (self.open_filled_amount if self.open_filled_amount > Decimal("0") else self.config.amount)
        quote_asset = self.config.trading_pair.split("-")[1]
        if self.is_closed:
            lines.extend([f"""
| Trading Pair: {self.config.trading_pair} | Exchange: {self.config.connector_name} | Side: {self.config.side}
| Entry price: {self.entry_price:.6f} | Close price: {self.close_price:.6f} | Amount: {amount_in_quote:.4f} {quote_asset}
| Realized PNL: {self.trade_pnl_quote:.6f} {quote_asset} | Total Fee: {self.cum_fees_quote:.6f} {quote_asset}
| PNL (%): {self.net_pnl_pct * 100:.2f}% | PNL (abs): {self.net_pnl_quote:.6f} {quote_asset} | Close Type: {self.close_type}
"""])
        else:
            lines.extend([f"""
| Trading Pair: {self.config.trading_pair} | Exchange: {self.config.connector_name} | Side: {self.config.side} |
| Entry price: {self.entry_price:.6f} | Close price: {self.close_price:.6f} | Amount: {amount_in_quote:.4f} {quote_asset}
| Unrealized PNL: {self.trade_pnl_quote:.6f} {quote_asset} | Total Fee: {self.cum_fees_quote:.6f} {quote_asset}
| PNL (%): {self.net_pnl_pct * 100:.2f}% | PNL (abs): {self.net_pnl_quote:.6f} {quote_asset} | Close Type: {self.close_type}
        """])

        if self.is_trading:
            progress = 0
            if self.config.triple_barrier_config.time_limit:
                time_scale = int(scale * 60)
                seconds_remaining = (self.end_time - self._strategy.current_timestamp)
                time_progress = (self.config.triple_barrier_config.time_limit - seconds_remaining) / self.config.triple_barrier_config.time_limit
                time_bar = "".join(['*' if i < time_scale * time_progress else '-' for i in range(time_scale)])
                lines.extend([f"Time limit: {time_bar}"])

            if self.config.triple_barrier_config.take_profit and self.config.triple_barrier_config.stop_loss:
                price_scale = int(scale * 60)
                stop_loss_price = self.entry_price * (1 - self.config.triple_barrier_config.stop_loss) if self.config.side == TradeType.BUY \
                    else self.entry_price * (1 + self.config.triple_barrier_config.stop_loss)
                take_profit_price = self.entry_price * (1 + self.config.triple_barrier_config.take_profit) if self.config.side == TradeType.BUY \
                    else self.entry_price * (1 - self.config.triple_barrier_config.take_profit)
                if self.config.side == TradeType.BUY:
                    price_range = take_profit_price - stop_loss_price
                    progress = (current_price - stop_loss_price) / price_range
                elif self.config.side == TradeType.SELL:
                    price_range = stop_loss_price - take_profit_price
                    progress = (stop_loss_price - current_price) / price_range
                price_bar = [f'--{current_price:.5f}--' if i == int(price_scale * progress) else '-' for i in range(price_scale)]
                price_bar.insert(0, f"SL:{stop_loss_price:.5f}")
                price_bar.append(f"TP:{take_profit_price:.5f}")
                lines.extend(["".join(price_bar)])
            if self.config.triple_barrier_config.trailing_stop:
                lines.extend([f"Trailing stop pnl trigger: {self._trailing_stop_trigger_pct:.5f}"])
            lines.extend(["-----------------------------------------------------------------------------------------------------------"])
        return lines

    def control_trailing_stop(self):
        if self.config.triple_barrier_config.trailing_stop:
            net_pnl_pct = self.get_net_pnl_pct()
            if not self._trailing_stop_trigger_pct:
                if net_pnl_pct > self.config.triple_barrier_config.trailing_stop.activation_price:
                    self._trailing_stop_trigger_pct = net_pnl_pct - self.config.triple_barrier_config.trailing_stop.trailing_delta
            else:
                if net_pnl_pct < self._trailing_stop_trigger_pct:
                    self.place_close_order_and_cancel_open_orders(close_type=CloseType.TRAILING_STOP)
                if net_pnl_pct - self.config.triple_barrier_config.trailing_stop.trailing_delta > self._trailing_stop_trigger_pct:
                    self._trailing_stop_trigger_pct = net_pnl_pct - self.config.triple_barrier_config.trailing_stop.trailing_delta

    async def validate_sufficient_balance(self):
        if self._restored_pending_entry is not None:
            return  # It is an existing reserved effect, not a new budget request.
        if self.is_perpetual:
            order_candidate = PerpetualOrderCandidate(
                trading_pair=self.config.trading_pair,
                is_maker=self.config.triple_barrier_config.open_order_type.is_limit_type(),
                order_type=self.config.triple_barrier_config.open_order_type,
                order_side=self.config.side,
                amount=self.config.amount,
                price=self.entry_price,
                leverage=Decimal(self.config.leverage),
            )
        else:
            order_candidate = OrderCandidate(
                trading_pair=self.config.trading_pair,
                is_maker=self.config.triple_barrier_config.open_order_type.is_limit_type(),
                order_type=self.config.triple_barrier_config.open_order_type,
                order_side=self.config.side,
                amount=self.config.amount,
                price=self.entry_price,
            )
        adjusted_order_candidates = self.adjust_order_candidates(self.config.connector_name, [order_candidate])
        if adjusted_order_candidates[0].amount == Decimal("0"):
            self.close_type = CloseType.INSUFFICIENT_BALANCE
            self.logger().error("Not enough budget to open position.")
            self.stop()

    async def _sleep(self, delay: float):
        """
        This method is responsible for sleeping the executor for a specific time.

        :param delay: The time to sleep.
        :return: None
        """
        await asyncio.sleep(delay)
