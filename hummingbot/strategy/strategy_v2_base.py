import asyncio
import importlib
import inspect
import logging
import os
from contextvars import Context
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional, Set

import numpy as np
import pandas as pd
import yaml
from pydantic import BaseModel, Field, field_validator

from hummingbot.client import settings
from hummingbot.client.config.config_data_types import BaseClientModel
from hummingbot.client.ui.interface_utils import format_df_for_printout
from hummingbot.connector.connector_base import ConnectorBase
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.utils import split_hb_trading_pair
from hummingbot.core.admission_snapshot import admission_snapshot
from hummingbot.core.clock import Clock
from hummingbot.core.data_type.common import MarketDict, PositionMode
from hummingbot.core.data_type.limit_order import LimitOrder
from hummingbot.core.engine_diagnostics import (
    observe_spot_account_deferral,
    observe_spot_quote_handoff,
    observe_spot_quote_report,
    trace_runtime,
)
from hummingbot.core.event.events import OrderType, PositionAction
from hummingbot.data_feed.candles_feed.data_types import CandlesConfig
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.exceptions import InvalidController
from hummingbot.logger import HummingbotLogger
from hummingbot.remote_iface.mqtt import ETopicPublisher
from hummingbot.strategy.market_trading_pair_tuple import MarketTradingPairTuple
from hummingbot.strategy.strategy_py_base import StrategyPyBase
from hummingbot.strategy_v2.controllers.controller_base import ControllerBase, ControllerConfigBase
from hummingbot.strategy_v2.controllers.directional_trading_controller_base import (
    DirectionalTradingControllerConfigBase,
)
from hummingbot.strategy_v2.controllers.market_making_controller_base import MarketMakingControllerConfigBase
from hummingbot.strategy_v2.executors.data_types import PositionSummary
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executor_actions import (
    CreateExecutorAction,
    ExecutorAction,
    StopExecutorAction,
    StoreExecutorAction,
)
from hummingbot.strategy_v2.models.executors_info import ExecutorInfo

lsb_logger = None
s_decimal_nan = Decimal("NaN")

# Lazy-loaded to avoid circular import (strategy_v2_base -> executor_orchestrator -> executors -> strategy_v2_base)
ExecutorOrchestrator = None


def _get_executor_orchestrator_class():
    global ExecutorOrchestrator
    if ExecutorOrchestrator is None:
        from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator as _cls
        ExecutorOrchestrator = _cls
    return ExecutorOrchestrator


class StrategyV2ConfigBase(BaseClientModel):
    """
    Base class for version 2 strategy configurations.
    Every V2 script must have a config class that inherits from this.

    Fields:
    - script_file_name: The script file that this config is for (set via os.path.basename(__file__) in subclass).
    - controllers_config: Optional controller configuration file paths.
    - candles_config: Candles configurations for strategy-level data feeds. Controllers may also define their own candles.

    Markets are defined via the update_markets() method, which subclasses should override to specify their required markets.
    This ensures consistency with controller configurations and allows for programmatic market definition.

    Subclasses can define their own `candles_config` field using the
    static utility method `parse_candles_config_str()`.
    """
    script_file_name: str = ""
    controllers_config: List[str] = Field(
        default=[],
        json_schema_extra={
            "prompt": "Enter controller configurations (comma-separated file paths), leave it empty if none: ",
            "prompt_on_new": True,
        }
    )
    # Typed host-generated effective configs; YAML remains the deployed defaults.
    controller_config_overrides: Optional[List[dict]] = Field(default=None, min_length=1)

    @field_validator("controllers_config", mode="before")
    @classmethod
    def parse_controllers_config(cls, v):
        # Parse string input into a list of file paths
        if isinstance(v, str):
            if v == "":
                return []
            return [item.strip() for item in v.split(',') if item.strip()]
        if v is None:
            return []
        return v

    def load_controller_configs(self):
        from hummingbot.client.config.runtime_config import postgres_requested
        loaded_configs = []
        if self.controller_config_overrides is not None:
            entries = [("effective runtime configuration", data) for data in self.controller_config_overrides]
        else:
            entries = []
            for config_path in self.controllers_config:
                full_path = os.path.join(settings.CONTROLLERS_CONF_DIR_PATH, config_path)
                with open(full_path, 'r') as file:
                    entries.append((config_path, yaml.safe_load(file)))
        for config_path, config_data in entries:

            if postgres_requested() or self.controller_config_overrides is not None:
                controller_id = config_data.get("id")
                if (not isinstance(controller_id, str) or not controller_id.strip()
                        or any(config.id == controller_id for config in loaded_configs)):
                    raise ValueError("PostgreSQL controllers require unique, nonempty stable IDs in deployed YAML.")

            controller_type = config_data.get('controller_type')
            controller_name = config_data.get('controller_name')

            if not controller_type or not controller_name:
                raise ValueError(f"Missing controller_type or controller_name in {config_path}")

            module_path = f"{settings.CONTROLLERS_MODULE}.{controller_type}.{controller_name}"
            module = importlib.import_module(module_path)

            config_class = next((member for member_name, member in inspect.getmembers(module)
                                 if inspect.isclass(member) and member not in [ControllerConfigBase,
                                                                               MarketMakingControllerConfigBase,
                                                                               DirectionalTradingControllerConfigBase]
                                 and (issubclass(member, ControllerConfigBase))), None)
            if not config_class:
                raise InvalidController(f"No configuration class found in the module {controller_name}.")

            loaded_configs.append(config_class(**config_data))

        return loaded_configs

    @staticmethod
    def parse_markets_str(v: str) -> Dict[str, Set[str]]:
        markets_dict = {}
        if v.strip():
            exchanges = v.split(':')
            for exchange in exchanges:
                parts = exchange.split('.')
                if len(parts) != 2 or not parts[1]:
                    raise ValueError(f"Invalid market format in segment '{exchange}'. "
                                     "Expected format: 'exchange.tp1,tp2'")
                exchange_name, trading_pairs = parts
                markets_dict[exchange_name] = set(trading_pairs.split(','))
        return markets_dict

    @staticmethod
    def parse_candles_config_str(v: str) -> List[CandlesConfig]:
        configs = []
        if v.strip():
            entries = v.split(':')
            for entry in entries:
                parts = entry.split('.')
                if len(parts) != 4:
                    raise ValueError(f"Invalid candles config format in segment '{entry}'. "
                                     "Expected format: 'exchange.tradingpair.interval.maxrecords'")
                connector, trading_pair, interval, max_records_str = parts
                try:
                    max_records = int(max_records_str)
                except ValueError:
                    raise ValueError(f"Invalid max_records value '{max_records_str}' in segment '{entry}'. "
                                     "max_records should be an integer.")
                config = CandlesConfig(
                    connector=connector,
                    trading_pair=trading_pair,
                    interval=interval,
                    max_records=max_records
                )
                configs.append(config)
        return configs

    def update_markets(self, markets: MarketDict) -> MarketDict:
        """
        Update the markets dict with strategy-specific markets.
        Subclasses should override this method to add their markets.

        :param markets: Current markets dictionary
        :return: Updated markets dictionary
        """
        return markets


class StrategyV2Base(StrategyPyBase):
    """
    Unified base class for both simple script strategies and V2 strategies using smart components.

    V2 infrastructure (MarketDataProvider, ExecutorOrchestrator, actions_queue) is always initialized.
    When config is a StrategyV2ConfigBase, controllers are loaded and orchestration runs automatically.
    When config is None or a simple BaseModel, simple scripts can still use executors and market data on demand.
    """
    # Class-level markets definition used by both simple scripts and V2 strategies
    markets: Dict[str, Set[str]] = {}

    # V2-specific class attributes
    _last_config_update_ts: float = 0
    closed_executors_buffer: int = 100
    max_executors_close_attempts: int = 10
    config_update_interval: int = 10
    MANAGED_REPORT_COALESCE_SECONDS = .05

    @classmethod
    def logger(cls) -> HummingbotLogger:
        global lsb_logger
        if lsb_logger is None:
            lsb_logger = logging.getLogger(__name__)
        return lsb_logger

    @classmethod
    def update_markets(cls, config: "StrategyV2ConfigBase", markets: MarketDict) -> MarketDict:
        """
        Update the markets dict with strategy-specific markets.
        Subclasses should override this method to add their markets.

        :param config: Strategy configuration
        :param markets: Current markets dictionary
        :return: Updated markets dictionary
        """
        return markets

    @classmethod
    def init_markets(cls, config: BaseModel):
        """
        Initialize the markets that the strategy is going to use. This method is called when the strategy is created in
        the start command. Can be overridden to implement custom behavior.

        Merges markets from controllers and the strategy config via their respective update_markets methods.
        """
        if isinstance(config, StrategyV2ConfigBase):
            markets = MarketDict({})
            # From controllers
            controllers_configs = config.load_controller_configs()
            for controller_config in controllers_configs:
                markets = controller_config.update_markets(markets)
            # From strategy config
            markets = config.update_markets(markets)
            cls.markets = markets
        else:
            raise NotImplementedError

    def initialize_candles(self):
        """
        Initialize candles for the strategy. This method collects candles configurations
        from controllers only.
        """
        # From controllers (after they are initialized)
        for controller in self.controllers.values():
            controller.initialize_candles()

    def get_candles_df(self, connector_name: str, trading_pair: str, interval: str) -> pd.DataFrame:
        """
        Get candles data as DataFrame for the specified parameters.

        :param connector_name: Name of the connector (e.g., 'binance')
        :param trading_pair: Trading pair (e.g., 'BTC-USDT')
        :param interval: Candle interval (e.g., '1m', '5m', '1h')
        :return: DataFrame with candle data (OHLCV)
        """
        return self.market_data_provider.get_candles_df(
            connector_name=connector_name,
            trading_pair=trading_pair,
            interval=interval
        )

    def __init__(self, connectors: Dict[str, ConnectorBase], config: Optional[BaseModel] = None, *, startup_performance=None,
                 market_data_provider=None, controller_config_batch=None):
        """
        Initialize the strategy.

        :param connectors: A dictionary of connector names and their corresponding connector.
        :param config: Optional configuration. If StrategyV2ConfigBase, enables controller orchestration.
        """
        super().__init__()
        self.connectors: Dict[str, ConnectorBase] = connectors
        self.ready_to_trade: bool = False
        self.add_markets(list(connectors.values()))
        self.config = config

        # Always initialize V2 infrastructure
        self.controllers: Dict[str, ControllerBase] = {}
        self.controller_reports: Dict[str, Dict] = {}
        self.controller_reports_error = None
        self._managed_report_handle = None
        self._managed_report_immediate = False
        self._managed_report_pending = {}
        self._entry_account_progress_tasks = []
        self.market_data_provider = market_data_provider if market_data_provider is not None else MarketDataProvider(connectors)
        self._is_stop_triggered = False
        self._stop_triggered_before_cleanup = None
        self.mqtt_enabled = False
        self._pub: Optional[ETopicPublisher] = None

        self.actions_queue = asyncio.Queue()

        controller_configs = None
        if isinstance(config, StrategyV2ConfigBase):
            if controller_config_batch is None:
                # Existing strategies can override the original no-argument hook.
                controller_configs = self.initialize_controllers()
                self.initialize_candles()
            else:
                controller_configs = self.initialize_controllers(controller_config_batch=controller_config_batch)

        history = {} if startup_performance is None else {'startup_performance': startup_performance}
        self.executor_orchestrator = _get_executor_orchestrator_class()(
            strategy=self,
            initial_positions_by_controller=self._collect_initial_positions(controller_configs, **history), **history
        )
        if controller_config_batch is None:
            self._start_controller_tasks()

    def _start_controller_tasks(self):
        self.listen_to_executor_actions_task: asyncio.Task = asyncio.create_task(self.listen_to_executor_actions())
        for name, attribute in (('okx', 'account_balance_update_event'), ('okx_perpetual', 'position_update_event')):
            connector = self.connectors.get(name)
            event = getattr(connector, attribute, None)
            if isinstance(event, asyncio.Event) and any(
                    getattr(controller.config, 'connector_name', None) == name
                    and isinstance(getattr(controller.config, 'mm_session_id', None), str)
                    and controller.config.mm_session_id
                    and type(getattr(controller.config, 'mm_generation', None)) is int
                    for controller in self.controllers.values()):
                self._entry_account_progress_tasks.append(asyncio.create_task(
                    self._watch_entry_account_progress(name, connector, event), context=Context()))

    # -------------------------------------------------------------------------
    # Shared methods (simple + V2 modes)
    # -------------------------------------------------------------------------

    @trace_runtime('strategy.tick')
    def tick(self, timestamp: float):
        """
        Clock tick entry point, is run every second (on normal tick setting).
        Checks if all connectors are ready, if so the strategy is ready to trade.

        :param timestamp: current tick timestamp
        """
        if not self.ready_to_trade:
            self.ready_to_trade = all(ex.ready for ex in self.connectors.values())
            if not self.ready_to_trade:
                for con in [c for c in self.connectors.values() if not c.ready]:
                    self.logger().warning(f"{con.name} is not ready. Please wait...")
                return
            self.executor_orchestrator.initialize_initial_positions()
        else:
            self.on_tick()

    def on_tick(self):
        """
        An event which is called on every tick. When controllers are configured, runs executor orchestration.
        Simple scripts override this method for custom logic.
        """
        if self.controllers:
            self.update_executors_info()
            self.update_controllers_configs()
            if self.market_data_provider.ready and not self._is_stop_triggered:
                executor_actions: List[ExecutorAction] = self.determine_executor_actions()
                for action in executor_actions:
                    self.executor_orchestrator.execute_action(action)

    @trace_runtime('shutdown.strategy')
    async def on_stop(self, *, shutdown_timeout: Optional[float] = None, keep_position: bool = False,
                      before_position_checkpoint: Optional[Callable] = None, keep_market_data: bool = False):
        """
        Called when the strategy is stopped. Shuts down controllers, executors, and market data provider.
        """
        if self._stop_triggered_before_cleanup is None:
            self._stop_triggered_before_cleanup = self._is_stop_triggered
        self._is_stop_triggered = True
        if self._managed_report_handle is not None:
            self._managed_report_handle.cancel()
            self._managed_report_handle = None
        self._managed_report_pending.clear()

        # Stop controllers FIRST to prevent new executor actions
        for controller in self.controllers.values():
            controller.stop()
        tasks = [task for task in (self.listen_to_executor_actions_task,
                                   *getattr(self, '_entry_account_progress_tasks', ())) if task is not None]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._entry_account_progress_tasks = []
        await asyncio.gather(*(controller.wait_closed() for controller in self.controllers.values()))

        # Executors may still need to place position-closing orders during shutdown.
        # A clock/strategy teardown racing with this coroutine can remove StrategyBase's
        # market whitelist first, so restore only missing registrations before asking
        # executors to close. ``add_markets`` also restores the strategy event listeners
        # required to track those final orders.
        active_markets = set(self.active_markets)
        missing_markets = [
            connector for connector in self.connectors.values()
            if connector not in active_markets
        ]
        if missing_markets:
            self.logger().warning(
                "Restoring market registrations required to close active executors during shutdown.")
            self.add_markets(missing_markets)

        if shutdown_timeout is not None or keep_position:
            options = dict(shutdown_timeout=shutdown_timeout, keep_position=keep_position)
            if before_position_checkpoint is not None:
                options['before_position_checkpoint'] = before_position_checkpoint
            await self.executor_orchestrator.stop(
                self.max_executors_close_attempts, **options)
        else:
            await self.executor_orchestrator.stop(self.max_executors_close_attempts)
        if not keep_market_data:
            self.market_data_provider.stop()
            await self.market_data_provider.wait_closed()
        self.executor_orchestrator.store_all_executors()
        if self.mqtt_enabled:
            self._pub({controller_id: {} for controller_id in self.controllers.keys()})
            self._pub = None

    def buy(self,
            connector_name: str,
            trading_pair: str,
            amount: Decimal,
            order_type: OrderType,
            price=s_decimal_nan,
            position_action=PositionAction.OPEN) -> str:
        """
        A wrapper function to buy_with_specific_market.

        :param connector_name: The name of the connector
        :param trading_pair: The market trading pair
        :param amount: An order amount in base token value
        :param order_type: The type of the order
        :param price: An order price
        :param position_action: A position action (for perpetual market only)

        :return: The client assigned id for the new order
        """
        market_pair = self._market_trading_pair_tuple(connector_name, trading_pair)
        self.logger().debug(f"Creating {trading_pair} buy order: price: {price} amount: {amount}.")
        return self.buy_with_specific_market(market_pair, amount, order_type, price, position_action=position_action)

    def sell(self,
             connector_name: str,
             trading_pair: str,
             amount: Decimal,
             order_type: OrderType,
             price=s_decimal_nan,
             position_action=PositionAction.OPEN) -> str:
        """
        A wrapper function to sell_with_specific_market.

        :param connector_name: The name of the connector
        :param trading_pair: The market trading pair
        :param amount: An order amount in base token value
        :param order_type: The type of the order
        :param price: An order price
        :param position_action: A position action (for perpetual market only)

        :return: The client assigned id for the new order
        """
        market_pair = self._market_trading_pair_tuple(connector_name, trading_pair)
        self.logger().debug(f"Creating {trading_pair} sell order: price: {price} amount: {amount}.")
        return self.sell_with_specific_market(market_pair, amount, order_type, price, position_action=position_action)

    def cancel(self,
               connector_name: str,
               trading_pair: str,
               order_id: str):
        """
        A wrapper function to cancel_order.

        :param connector_name: The name of the connector
        :param trading_pair: The market trading pair
        :param order_id: The identifier assigned by the client of the order to be cancelled
        """
        market_pair = self._market_trading_pair_tuple(connector_name, trading_pair)
        self.cancel_order(market_trading_pair_tuple=market_pair, order_id=order_id)

    def get_active_orders(self, connector_name: str) -> List[LimitOrder]:
        """
        Returns a list of active orders for a connector.
        :param connector_name: The name of the connector.
        :return: A list of active orders
        """
        orders = self.order_tracker.active_limit_orders
        connector = self.connectors[connector_name]
        return [o[1] for o in orders if o[0] == connector]

    def get_assets(self, connector_name: str) -> List[str]:
        """
        Returns a unique list of unique of token names sorted alphabetically

        :param connector_name: The name of the connector

        :return: A list of token names
        """
        result: Set = set()
        for trading_pair in self.markets[connector_name]:
            result.update(split_hb_trading_pair(trading_pair))
        return sorted(result)

    def get_market_trading_pair_tuples(self) -> List[MarketTradingPairTuple]:
        """
        Returns a list of MarketTradingPairTuple for all connectors and trading pairs combination.
        """
        result: List[MarketTradingPairTuple] = []
        for name, connector in self.connectors.items():
            for trading_pair in self.markets[name]:
                result.append(self._market_trading_pair_tuple(name, trading_pair))
        return result

    def get_balance_df(self) -> pd.DataFrame:
        """
        Returns a data frame for all asset balances for displaying purpose.
        """
        columns: List[str] = ["Exchange", "Asset", "Total Balance", "Available Balance"]
        data: List[Any] = []
        for connector_name, connector in self.connectors.items():
            for asset in self.get_assets(connector_name):
                data.append([connector_name,
                             asset,
                             float(connector.get_balance(asset)),
                             float(connector.get_available_balance(asset))])
        df = pd.DataFrame(data=data, columns=columns).replace(np.nan, '', regex=True)
        df.sort_values(by=["Exchange", "Asset"], inplace=True)
        return df

    def active_orders_df(self) -> pd.DataFrame:
        """
        Return a data frame of all active orders for displaying purpose.
        """
        columns = ["Exchange", "Market", "Side", "Price", "Amount", "Age"]
        data = []
        for connector_name, connector in self.connectors.items():
            for order in self.get_active_orders(connector_name):
                age_txt = "n/a" if order.age() <= 0. else pd.Timestamp(order.age(), unit='s').strftime('%H:%M:%S')
                data.append([
                    connector_name,
                    order.trading_pair,
                    "buy" if order.is_buy else "sell",
                    float(order.price),
                    float(order.quantity),
                    age_txt
                ])
        if not data:
            raise ValueError
        df = pd.DataFrame(data=data, columns=columns)
        df.sort_values(by=["Exchange", "Market", "Side"], inplace=True)
        return df

    def format_status(self) -> str:
        """
        Returns status of the current strategy on user balances and current active orders.
        In V2 mode, also shows controller reports and performance summary.
        """
        if not self.ready_to_trade:
            return "Market connectors are not ready."
        lines = []
        warning_lines = []
        warning_lines.extend(self.network_warning(self.get_market_trading_pair_tuples()))

        balance_df = self.get_balance_df()
        lines.extend(["", "  Balances:"] + ["    " + line for line in balance_df.to_string(index=False).split("\n")])

        try:
            df = self.active_orders_df()
            lines.extend(["", "  Orders:"] + ["    " + line for line in df.to_string(index=False).split("\n")])
        except ValueError:
            lines.extend(["", "  No active maker orders."])

        if self.controllers:
            # Controller sections
            performance_data = []

            for controller_id, controller in self.controllers.items():
                lines.append(f"\n{'=' * 60}")
                lines.append(f"Controller: {controller_id}")
                lines.append(f"{'=' * 60}")

                # Controller status
                lines.extend(controller.to_format_status())

                # Last 6 executors table
                executors_list = self.get_executors_by_controller(controller_id)
                if executors_list:
                    lines.append("\n  Recent Executors (Last 3):")
                    # Sort by timestamp and take last 6
                    recent_executors = sorted(executors_list, key=lambda x: x.timestamp, reverse=True)[:3]
                    executors_df = self.executors_info_to_df(recent_executors)
                    if not executors_df.empty:
                        executors_df["age"] = self.current_timestamp - executors_df["timestamp"]
                        executor_columns = ["type", "side", "status", "net_pnl_pct", "net_pnl_quote",
                                            "filled_amount_quote", "is_trading", "close_type", "age"]
                        available_columns = [col for col in executor_columns if col in executors_df.columns]
                        lines.append(format_df_for_printout(executors_df[available_columns],
                                                            table_format="psql", index=False))
                else:
                    lines.append("  No executors found.")

                # Positions table
                positions = self.get_positions_by_controller(controller_id)
                if positions:
                    lines.append("\n  Positions Held:")
                    positions_data = []
                    for pos in positions:
                        positions_data.append({
                            "Connector": pos.connector_name,
                            "Trading Pair": pos.trading_pair,
                            "Side": pos.side.name,
                            "Amount": f"{pos.amount:.4f}",
                            "Value (Quote)": f"{pos.amount * pos.breakeven_price:.2f}",
                            "Breakeven Price": f"{pos.breakeven_price:.6f}",
                            "Unrealized PnL": f"{pos.unrealized_pnl_quote:+.2f}",
                            "Realized PnL": f"{pos.realized_pnl_quote:+.2f}",
                            "Fees": f"{pos.cum_fees_quote:.2f}"
                        })
                    positions_df = pd.DataFrame(positions_data)
                    lines.append(format_df_for_printout(positions_df, table_format="psql", index=False))
                else:
                    lines.append("  No positions held.")

                # Collect performance data for summary table
                performance_report = self.get_performance_report(controller_id)
                if performance_report:
                    performance_data.append({
                        "Controller": controller_id,
                        "Realized PnL": f"{performance_report.realized_pnl_quote:.2f}",
                        "Unrealized PnL": f"{performance_report.unrealized_pnl_quote:.2f}",
                        "Global PnL": f"{performance_report.global_pnl_quote:.2f}",
                        "Global PnL %": f"{performance_report.global_pnl_pct:.2f}%",
                        "Volume Traded": f"{performance_report.volume_traded:.2f}"
                    })

            # Performance summary table
            if performance_data:
                lines.append(f"\n{'=' * 80}")
                lines.append("PERFORMANCE SUMMARY")
                lines.append(f"{'=' * 80}")

                # Calculate global totals
                global_realized = sum(Decimal(p["Realized PnL"]) for p in performance_data)
                global_unrealized = sum(Decimal(p["Unrealized PnL"]) for p in performance_data)
                global_total = global_realized + global_unrealized
                global_volume = sum(Decimal(p["Volume Traded"]) for p in performance_data)
                global_pnl_pct = (global_total / global_volume) * 100 if global_volume > 0 else Decimal(0)

                # Add global row
                performance_data.append({
                    "Controller": "GLOBAL TOTAL",
                    "Realized PnL": f"{global_realized:.2f}",
                    "Unrealized PnL": f"{global_unrealized:.2f}",
                    "Global PnL": f"{global_total:.2f}",
                    "Global PnL %": f"{global_pnl_pct:.2f}%",
                    "Volume Traded": f"{global_volume:.2f}"
                })

                performance_df = pd.DataFrame(performance_data)
                lines.append(format_df_for_printout(performance_df, table_format="psql", index=False))
        else:
            # Simple mode: just warnings
            warning_lines.extend(self.balance_warning(self.get_market_trading_pair_tuples()))
            if len(warning_lines) > 0:
                lines.extend(["", "*** WARNINGS ***"] + warning_lines)
            return "\n".join(lines)

        warning_lines.extend(self.balance_warning(self.get_market_trading_pair_tuples()))
        if len(warning_lines) > 0:
            lines.extend(["", "*** WARNINGS ***"] + warning_lines)
        return "\n".join(lines)

    def _market_trading_pair_tuple(self,
                                   connector_name: str,
                                   trading_pair: str) -> MarketTradingPairTuple:
        """
        Creates and returns a new MarketTradingPairTuple

        :param connector_name: The name of the connector
        :param trading_pair: The trading pair
        :return: A new MarketTradingPairTuple object.
        """
        base, quote = split_hb_trading_pair(trading_pair)
        return MarketTradingPairTuple(self.connectors[connector_name], trading_pair, base, quote)

    # -------------------------------------------------------------------------
    # V2-specific methods
    # -------------------------------------------------------------------------

    def start(self, clock: Clock, timestamp: float) -> None:
        """
        Start the strategy.
        :param clock: Clock to use.
        :param timestamp: Current time.
        """
        self._last_timestamp = timestamp
        self.apply_initial_setting()
        # Check if MQTT is enabled at runtime
        from hummingbot.client.hummingbot_application import HummingbotApplication
        if HummingbotApplication.main_application()._mqtt is not None:
            self.mqtt_enabled = True
            self._pub = ETopicPublisher("performance", use_bot_prefix=True)

        # Start controllers
        for controller_id, controller in self.controllers.items():
            if controller_id not in getattr(self, "drawdown_exited_controllers", []):
                controller.start()

    def apply_initial_setting(self):
        """
        Apply initial settings for the strategy, such as setting position mode and leverage for all connectors.
        """
        pass

    def _collect_initial_positions(self, controllers_configs=None, *, startup_performance=None) -> Dict[str, List]:
        """
        Collect initial positions, using managed MM seeds only before durable holds exist.
        Returns a dictionary mapping controller_id -> list of InitialPositionConfig.
        """
        if not self.config:
            return {}

        initial_positions_by_controller = {}
        managed_controller_ids = []
        try:
            if controllers_configs is None:
                controllers_configs = self.config.load_controller_configs()
            for controller_config in controllers_configs:
                if hasattr(controller_config, 'initial_positions') and controller_config.initial_positions:
                    initial_positions_by_controller[controller_config.id] = controller_config.initial_positions
                    session_id = getattr(controller_config, "mm_session_id", None)
                    if isinstance(session_id, str) and session_id.strip():
                        managed_controller_ids.append(controller_config.id)
        except Exception as e:
            if startup_performance is not None:
                raise
            self.logger().error(f"Error collecting initial positions: {e}", exc_info=True)

        # Legacy strategies retain explicit override semantics. Admin-managed MM
        # must restore post-fill holds, including zero/partial snapshots, instead
        # of reviving the deployment's initial exposure on every restart.
        # A failed read must propagate; it is not evidence of an empty database.
        if managed_controller_ids:
            snapshot = startup_performance.positions if startup_performance is not None else None
            if snapshot is not None:
                if not set(managed_controller_ids).issubset(startup_performance.controller_ids):
                    raise ValueError('Initial position controller outside startup scope')
                positions = snapshot.rows
            else:
                positions = MarketsRecorder.get_instance().get_all_positions(controller_ids=managed_controller_ids)
            for position in positions:
                if position.controller_id in managed_controller_ids:
                    initial_positions_by_controller.pop(position.controller_id, None)

        return initial_positions_by_controller

    def initialize_controllers(self, controller_config_batch=None):
        """Use the same validated configs for construction, initial positions and recording."""
        configs = self.config.load_controller_configs()
        for config in configs:
            self.add_controller(config)
        if controller_config_batch is not None:
            controller_config_batch.extend(configs)
        else:
            for config in configs:
                if config.id in self.controllers:
                    MarketsRecorder.get_instance().store_controller_config(config)
        return configs

    def add_controller(self, config: ControllerConfigBase):
        try:
            # Generate unique ID if not set to avoid race conditions
            if not config.id or config.id.strip() == "":
                from hummingbot.strategy_v2.utils.common import generate_unique_id
                config.id = generate_unique_id()
            controller = config.get_controller_class()(config, self.market_data_provider, self.actions_queue)
            bind = getattr(type(controller), 'bind_reduction_runtime', None)
            if bind is not None:
                bind(controller, lambda identity=config.id: self.executor_orchestrator.reduction_runtime(identity))
            bind_entries = getattr(type(controller), 'bind_spot_entries', None)
            if bind_entries is not None:
                bind_entries(
                    controller,
                    lambda ids, identity=config.id: self.executor_orchestrator.spot_entries(identity, ids),
                    lambda entries, identity=config.id: self.executor_orchestrator.spot_retention_entries(identity, entries),
                )
            self.controllers[config.id] = controller
        except Exception as e:
            if (getattr(config, 'runtime_config_managed', False) is True
                    or isinstance(getattr(self.config, 'controller_config_overrides', None), list)):
                raise
            self.logger().error(f"Error adding controller: {e}", exc_info=True)

    def update_controllers_configs(self):
        """
        Update the controllers configurations based on the provided configuration.
        """
        if not isinstance(self.config, StrategyV2ConfigBase):
            return
        if self._last_config_update_ts + self.config_update_interval < self.current_timestamp:
            self._last_config_update_ts = self.current_timestamp
            controllers_configs = self.config.load_controller_configs()
            for controller_config in controllers_configs:
                if controller_config.id in self.controllers:
                    self.controllers[controller_config.id].update_config(controller_config)
                else:
                    self.add_controller(controller_config)

    async def listen_to_executor_actions(self):
        """
        Asynchronously listen to actions from the controllers and execute them.
        """
        while True:
            try:
                actions = await self.actions_queue.get()
                self.executor_orchestrator.execute_actions(actions)
                # Only a successful native report may publish executor state
                # and reopen controller readiness. Re-publishing the previous
                # report here would bypass a failed financial handoff.
                self.update_executors_info()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.logger().error(f"Error executing action: {e}", exc_info=True)

    def notify_executor_terminated(self, executor, *, immediate=False):
        """Coalesce native managed completion; never publish inside an event callback."""
        if executor.is_closed:
            self._queue_managed_executor_report(executor, immediate=immediate)

    def notify_executor_entry_created(self, executor):
        """Coalesce ACKs only while the controller has outstanding depth to propose."""
        controller = self.controllers.get(executor.config.controller_id)
        if getattr(controller, 'spot_depth_waiting', False) is True:
            self._queue_managed_executor_report(executor)

    def notify_executor_entry_filled(self, executor):
        """Expose a proven full entry promptly; the controller still owns handoff."""
        if executor.is_active and getattr(executor, '_is_managed_maker_entry', False):
            fill = executor._completed_entry_fill()
            if fill is not None:
                # The wallet can precede the fill, with no later event to wake us.
                self._queue_managed_executor_report(executor, immediate=executor.config.connector_name == 'okx',
                                                    entry_fill=fill)

    async def _watch_entry_account_progress(self, name, connector, event):
        """A later balance or position update may cover a full fill after its first report.

        Reuse coalesced native reports/commits; an account event neither releases
        an executor level nor supplies any new order/financial authority.
        """
        reported = {}
        while True:
            await event.wait()
            event.clear()
            if self._is_stop_triggered or self.connectors.get(name) is not connector:
                return
            covered_entries = {}
            # No await inside this observation. A later account publication
            # and each controller or dispatch decision take fresh samples.
            with admission_snapshot():
                for identity, controller in self.controllers.items():
                    config = controller.config
                    covers = getattr(controller, '_entry_account_covers_fill', None)
                    if (getattr(config, 'connector_name', None) != name or not callable(covers)
                            or getattr(controller, '_control_error', None) is not None):
                        continue
                    report_pending = self.controller_reports_error is not None
                    session_blocked = getattr(controller, '_session_admitted', False) is not True
                    if report_pending or session_blocked:
                        # Do not retry a failed report here. Revisit the latest
                        # account state on recovery, even if the stream goes quiet.
                        defer = getattr(controller, 'defer_entry_account_progress', None)
                        if callable(defer):
                            defer(event)
                            if name == 'okx':
                                observe_spot_account_deferral(
                                    self.executor_orchestrator.active_executors.get(identity, ()),
                                    report_pending=report_pending, session_blocked=session_blocked)
                        continue
                    progress = getattr(controller, 'notify_entry_account_progress', None)
                    if callable(progress):
                        progress(connector)
                    scope = (getattr(config, 'mm_session_id', None), getattr(config, 'mm_generation', None))
                    queued = False
                    for executor in self.executor_orchestrator.active_executors.get(identity, []):
                        if (getattr(executor, '_waiting_for_entry_balance', False) is True
                                and (executor.config.mm_session_id, executor.config.mm_generation) == scope):
                            executor._shutdown_orders_changed.set()
                        if (not executor.is_active or getattr(executor, '_is_managed_maker_entry', False) is not True
                                or (executor.config.mm_session_id, executor.config.mm_generation) != scope
                                or executor.config.id in getattr(controller, '_stops_requested', ())):
                            continue
                        fill = executor._completed_entry_fill()
                        try:
                            covered = fill is not None and covers(executor, *fill)
                        except (ValueError, ArithmeticError, AttributeError, TypeError):
                            covered = False
                        if covered:
                            native = getattr(executor, '_open_order', None)
                            if name == 'okx' and native is not None:
                                observe_spot_quote_handoff(executor.config, 'account_ready_at_ns', native.order_id)
                            covered_entries[executor] = fill
                            if not queued and reported.get(executor) != fill:
                                # A full entry and account coverage are already proved.
                                # Promote a pending report without waiting another window.
                                self._queue_managed_executor_report(executor, immediate=True)
                                queued = True  # One report publishes the whole current controller.
            # Retain only current covered entries: bounded by native residents,
            # without adding a report on every subsequent account update.
            reported = covered_entries

    def _queue_managed_executor_report(self, executor, *, immediate=False, entry_fill=None):
        config = executor.config
        controller = self.controllers.get(config.controller_id)
        scope = (getattr(config, 'mm_session_id', None), getattr(config, 'mm_generation', None))
        if (self._is_stop_triggered or not isinstance(scope[0], str)
                or not scope[0] or not isinstance(scope[1], int) or controller is None
                or scope != (getattr(controller.config, 'mm_session_id', None),
                             getattr(controller.config, 'mm_generation', None))
                or not any(row is executor for row in self.executor_orchestrator.active_executors.get(config.controller_id, []))):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # Synchronous backtests retain their ordinary clock publication.
        if config.controller_id not in self._managed_report_pending and len(self._managed_report_pending) >= 64:
            return  # Bounded notifications; the regular clock remains the fallback.
        # Start wallet verification alongside the report, including when a
        # peer already queued publication. A notification cannot release a level.
        if entry_fill is not None and config.connector_name == 'okx' and self.controller_reports_error is None:
            prefetch = getattr(controller, 'prefetch_spot_fill', None)
            if callable(prefetch):
                try:
                    prefetch(executor, entry_fill)
                except Exception:
                    # A scheduling hint must never suppress the terminal report.
                    self.logger().warning("Spot fill wallet prefetch failed. The controller will verify the fill.")
        self._managed_report_pending[config.controller_id] = scope
        if self._managed_report_handle is not None:
            if not immediate or self._managed_report_immediate:
                return
            self._managed_report_handle.cancel()
        self._managed_report_immediate = immediate
        if immediate:
            # Preserve the first queued turn across a burst of notifications.
            self._managed_report_handle = loop.call_soon(self._publish_managed_terminal_reports, context=Context())
        else:
            # A one-shot window also batches ACKs arriving on adjacent loop turns;
            # it does not add another periodic reporter or accelerate the clock.
            self._managed_report_handle = loop.call_later(
                self.MANAGED_REPORT_COALESCE_SECONDS, self._publish_managed_terminal_reports,
                context=Context())  # Never carry a retired order/cleanup authority into report work.

    def _publish_managed_terminal_reports(self):
        self._managed_report_handle = None
        pending, self._managed_report_pending = self._managed_report_pending, {}
        if self._is_stop_triggered:
            return
        current = {key: (getattr(c.config, 'mm_session_id', None), getattr(c.config, 'mm_generation', None))
                   for key, c in self.controllers.items()}
        if any(current.get(key) == scope for key, scope in pending.items()):
            # get_all_reports performs the unchanged native financial commit
            # before any controller receives its report/event. Failure leaves
            # capacity reserved and retries on the ordinary clock, not a busy loop.
            self.update_executors_info()

    @trace_runtime('strategy.reports')
    def update_executors_info(self):
        """
        Update the unified controller reports and publish the updates to the active controllers.
        """
        from hummingbot.core.operational_warnings import (
            DrawdownValuationUnavailable,
            OperationalWarnings,
            PositionCheckpointBusy,
            PositionCheckpointPending,
        )
        if self._managed_report_handle is not None:
            self._managed_report_handle.cancel()
            self._managed_report_handle = None
        self._managed_report_pending.clear()
        recovering = getattr(self, 'controller_reports_error', None) is not None
        try:
            # Get all reports in a single call and store them
            self.controller_reports = self.executor_orchestrator.get_all_reports()
            import time
            self.controller_reports_timestamp = time.time()
            self.controller_reports_error = None

            # Update each controller with its specific data
            for controller_id, controller in self.controllers.items():
                controller_report = self.controller_reports.get(controller_id, {})
                controller.executors_info = controller_report.get("executors", [])
                controller.positions_held = controller_report.get("positions", [])
                controller.performance_report = controller_report.get("performance", [])
                if getattr(getattr(controller, 'config', None), 'connector_name', None) == 'okx':
                    observe_spot_quote_report(controller.executors_info,
                                              getattr(self.executor_orchestrator, 'executors_ids_position_held', ()))
                controller.executors_update_event.set()
                if recovering:
                    resume = getattr(controller, 'resume_entry_account_progress', None)
                    if callable(resume):
                        resume()
            warnings = getattr(self, '_valuation_warnings', None)
            if warnings is not None:
                for key in list(warnings.states):
                    self.logger().info('Controller report valuation recovered scope=%s summary=%s', key, warnings.recover(key))
        except PositionCheckpointPending:
            self.controller_reports_error = 'position_checkpoint_pending'
        except PositionCheckpointBusy:
            code = 'position_checkpoint_waiting'
            if getattr(self, 'controller_reports_error', None) != code:
                self.logger().warning('Controller reports waiting for the position checkpoint ownership row',
                                      extra={'event': code, 'reason_code': code, 'scope': 'runtime'})
            self.controller_reports_error = code
        except DrawdownValuationUnavailable as error:
            self.controller_reports_error = type(error).__name__
            warnings = getattr(self, '_valuation_warnings', None)
            if warnings is None:
                warnings = self._valuation_warnings = OperationalWarnings()
            key = (error.connector, error.pair, error.reason)
            emit, summary = warnings.observe(key)
            if emit:
                self.logger().warning('Controller report valuation unavailable connector=%s pair=%s reason=%s age_s=%s summary=%s',
                                      error.connector, error.pair, error.reason, error.age, summary)
        except Exception as e:
            self.controller_reports_error = type(e).__name__
            self.logger().error(f"Error updating controller reports: {e}", exc_info=True)
        finally:
            if self.controller_reports_error is not None:
                # Keep old exposure/report data for observation, but never use
                # a previous readiness publication as fresh admission evidence.
                # Normal clock/report retries restore readiness on success.
                for controller in self.controllers.values():
                    controller.executors_update_event.clear()

    @staticmethod
    def is_perpetual(connector: str) -> bool:
        return "perpetual" in connector

    def determine_executor_actions(self) -> List[ExecutorAction]:
        """
        Determine actions based on the provided executor handler report.
        """
        actions = []
        actions.extend(self.create_actions_proposal())
        actions.extend(self.stop_actions_proposal())
        actions.extend(self.store_actions_proposal())
        return actions

    def create_actions_proposal(self) -> List[CreateExecutorAction]:
        """
        Create actions proposal based on the current state of the executors.
        """
        raise NotImplementedError

    def stop_actions_proposal(self) -> List[StopExecutorAction]:
        """
        Create a list of actions to stop the executors based on order refresh and early stop conditions.
        """
        raise NotImplementedError

    def store_actions_proposal(self) -> List[StoreExecutorAction]:
        """
        Create a list of actions to store the executors that have been stopped.
        """
        # A failed refresh leaves the last report visible, even after its
        # executors have been durably archived and retired.
        if self.controller_reports_error is not None:
            return []
        potential_executors_to_store = self.filter_executors(
            executors=self.get_all_executors(),
            filter_func=lambda x: x.is_done)
        sorted_executors = sorted(potential_executors_to_store, key=lambda x: x.timestamp, reverse=True)
        if len(sorted_executors) > self.closed_executors_buffer:
            return [StoreExecutorAction(executor_id=executor.id, controller_id=executor.controller_id) for executor in
                    sorted_executors[self.closed_executors_buffer:]]
        return []

    def get_executors_by_controller(self, controller_id: str) -> List[ExecutorInfo]:
        """Get executors for a specific controller from the unified reports."""
        return self.controller_reports.get(controller_id, {}).get("executors", [])

    def get_all_executors(self) -> List[ExecutorInfo]:
        """Get all executors from all controllers."""
        return [executor for executors_list in [report.get("executors", []) for report in self.controller_reports.values()] for executor in executors_list]

    def get_positions_by_controller(self, controller_id: str) -> List[PositionSummary]:
        """Get positions for a specific controller from the unified reports."""
        return self.controller_reports.get(controller_id, {}).get("positions", [])

    def get_performance_report(self, controller_id: str):
        """Get performance report for a specific controller."""
        return self.controller_reports.get(controller_id, {}).get("performance")

    def set_leverage(self, connector: str, trading_pair: str, leverage: int):
        self.connectors[connector].set_leverage(trading_pair, leverage)

    def set_position_mode(self, connector: str, position_mode: PositionMode):
        self.connectors[connector].set_position_mode(position_mode)

    def filter_executors(self, executors: List[ExecutorInfo], filter_func: Callable[[ExecutorInfo], bool]) -> List[ExecutorInfo]:
        return [executor for executor in executors if filter_func(executor)]

    @staticmethod
    def executors_info_to_df(executors_info: List[ExecutorInfo]) -> pd.DataFrame:
        """
        Convert a list of executor handler info to a dataframe.
        """
        df = pd.DataFrame([ei.to_dict() for ei in executors_info])
        # Convert the enum values to integers
        df['status'] = df['status'].apply(lambda x: x.value)

        # Sort the DataFrame
        df.sort_values(by='status', ascending=True, inplace=True)

        # Convert back to enums for display
        df['status'] = df['status'].apply(RunnableStatus)
        return df
