import asyncio
import time
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from typing import Awaitable
from unittest.mock import MagicMock, PropertyMock, patch

import numpy as np
from sqlalchemy import create_engine, text

from hummingbot.client.config.client_config_map import ClientConfigMap, MarketDataCollectionConfigMap
from hummingbot.client.config.config_helpers import ClientConfigAdapter
from hummingbot.connector.derivative.okx_perpetual import okx_perpetual_constants as okx_constants
from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.core.data_type.common import OrderType, PositionAction, PriceType, TradeType
from hummingbot.core.data_type.order_book import OrderBook
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee
from hummingbot.core.event.events import (
    BuyOrderCompletedEvent,
    BuyOrderCreatedEvent,
    FundingPaymentCompletedEvent,
    MarketEvent,
    OrderFilledEvent,
    SellOrderCreatedEvent,
)
from hummingbot.logger import HummingbotLogger
from hummingbot.model.executors import Executors
from hummingbot.model.funding_payment import (
    FundingPayment,
    ScopedFundingArchive,
    ScopedFundingBaseline,
    ScopedFundingReceipt,
)
from hummingbot.model.market_data import MarketData
from hummingbot.model.order import Order
from hummingbot.model.position import Position
from hummingbot.model.sql_connection_manager import SQLConnectionManager, SQLConnectionType
from hummingbot.model.trade_fill import TradeFill
from hummingbot.strategy.strategy_v2_base import StrategyV2Base
from hummingbot.strategy_v2.executors.position_executor.data_types import PositionExecutorConfig, TripleBarrierConfig
from hummingbot.strategy_v2.executors.position_executor.position_executor import PositionExecutor
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import CloseType
from hummingbot.strategy_v2.models.executors_info import ExecutorInfo


class MarketsRecorderTests(IsolatedAsyncioWrapperTestCase):
    @staticmethod
    def create_mock_strategy():
        market = MagicMock()
        market_info = MagicMock()
        market_info.market = market

        strategy = MagicMock(spec=StrategyV2Base)
        type(strategy).market_info = PropertyMock(return_value=market_info)
        type(strategy).trading_pair = PropertyMock(return_value="ETH-USDT")
        strategy.buy.side_effect = ["OID-BUY-1", "OID-BUY-2", "OID-BUY-3"]
        strategy.sell.side_effect = ["OID-SELL-1", "OID-SELL-2", "OID-SELL-3"]
        strategy.cancel.return_value = None
        strategy.connectors = {
            "binance_perpetual": MagicMock(),
        }
        return strategy

    @staticmethod
    def async_run_with_timeout(coroutine: Awaitable, timeout: int = 1):
        ret = asyncio.get_event_loop().run_until_complete(asyncio.wait_for(coroutine, timeout))
        return ret

    def get_price_by_type(self, trading_pair, price_type):
        pass

    def get_order_book(self, trading_pair):
        pass

    @patch("hummingbot.model.sql_connection_manager.create_engine")
    def setUp(self, engine_mock) -> None:
        super().setUp()
        self.display_name = "test_market"
        self.config_file_path = "test_config"
        self.strategy_name = "test_strategy"

        self.symbol = "COINALPHAHBOT"
        self.base = "COINALPHA"
        self.quote = "HBOT"
        self.trading_pair = f"{self.base}-{self.quote}"
        self.ready = True
        self.trading_pairs = [self.trading_pair]

        engine_mock.return_value = create_engine("sqlite:///:memory:")
        self.manager = SQLConnectionManager(
            ClientConfigAdapter(ClientConfigMap()), SQLConnectionType.TRADE_FILLS, db_name="test_DB"
        )

        self.tracking_states = dict()

    def add_trade_fills_from_market_recorder(self, current_trade_fills):
        pass

    def add_exchange_order_ids_from_market_recorder(self, current_exchange_order_ids):
        pass

    def test_properties(self):
        recorder = MarketsRecorder(
            sql=self.manager,
            markets=[self],
            config_file_path=self.config_file_path,
            strategy_name=self.strategy_name,
            market_data_collection=MarketDataCollectionConfigMap(
                market_data_collection_enabled=False,
                market_data_collection_interval=60,
                market_data_collection_depth=20,
            ),
        )

        self.assertEqual(self.manager, recorder.sql_manager)
        self.assertEqual(self.config_file_path, recorder.config_file_path)
        self.assertEqual(self.strategy_name, recorder.strategy_name)
        self.assertIsInstance(recorder.logger(), HummingbotLogger)

    def test_funding_correction_replaces_net_and_is_idempotent(self):
        recorder = MarketsRecorder(
            sql=self.manager, markets=[self], config_file_path=self.config_file_path, strategy_name=self.strategy_name,
            market_data_collection=MarketDataCollectionConfigMap(
                market_data_collection_enabled=False, market_data_collection_interval=60, market_data_collection_depth=20,
            ),
        )
        metadata = dict(timestamp=1_700_000_000_000, market=self.display_name, trading_pair=self.trading_pair,
                        funding_rate=Decimal("0.001"))
        first = FundingPaymentCompletedEvent(**metadata, amount=Decimal("-0.10"))
        correction = FundingPaymentCompletedEvent(**metadata, amount=Decimal("0.04"), settlement_total=Decimal("-0.06"))
        for event in (first, correction, correction):
            recorder._did_complete_funding_payment(MarketEvent.FundingPaymentCompleted.value, self, event)
        with self.manager.get_new_session() as session:
            payments = FundingPayment.get_funding_payments(session)
            self.assertEqual(1, len(payments))
            self.assertEqual(-0.06, payments[0].amount)

    def _record_okx_funding(self, pair, *, use_file=True):
        if use_file and self.manager.engine.url.database == ":memory:":
            directory = TemporaryDirectory()
            self.addCleanup(directory.cleanup)
            self.manager = SQLConnectionManager(
                ClientConfigAdapter(ClientConfigMap()), SQLConnectionType.TRADE_FILLS,
                db_path=str(Path(directory.name) / "funding.sqlite"),
            )
            self.addCleanup(self.manager.engine.dispose)
        market = OkxPerpetualDerivative(
            okx_perpetual_api_key="", okx_perpetual_secret_key="", okx_perpetual_passphrase="",
            trading_pairs=[pair], trading_required=False)
        market.account_uid = "101"
        recorder = MarketsRecorder(
            sql=self.manager, markets=[market], config_file_path=self.config_file_path, strategy_name=self.strategy_name,
            market_data_collection=MarketDataCollectionConfigMap(
                market_data_collection_enabled=False, market_data_collection_interval=60, market_data_collection_depth=20,
            ),
        )
        recorder.start()
        self.addCleanup(recorder.stop)
        return market, recorder

    @staticmethod
    def _funding_bills_reply(rows):
        async def reply(*, params, **_):
            return {"data": [row for row in rows if params.get("begin", 0) <= int(row["ts"]) <= params.get("end", 2**63 - 1)]}
        return reply

    async def test_okx_rejects_funding_amount_with_wrong_subtype_sign_before_recording_page(self):
        pair, timestamp = "BTC-USDT", int(time.time() * 1000)
        market, _ = self._record_okx_funding(pair)
        expense = {"instId": f"{pair}-SWAP", "billId": "100", "ts": str(timestamp), "pnl": "-0.10",
                   "type": "8", "subType": "173"}
        income = {**expense, "billId": "101", "pnl": "0.04", "subType": "174"}
        with (patch.object(market, "_api_get", side_effect=[
                {"data": [income, {**expense, "pnl": "0.10"}]},
                {"data": [expense, {**income, "pnl": "-0.04"}]},
                {"data": [income, expense]},
        ]), patch.object(market, "_settled_funding_rate", return_value=Decimal("0.001"))):
            for _ in range(2):
                self.assertFalse(await market._update_funding_payment(pair, fire_event_on_new=True))
                with self.manager.get_new_session() as session:
                    self.assertEqual([], FundingPayment.get_funding_payments(session))
                    self.assertEqual(0, session.query(ScopedFundingReceipt).count())
            self.assertTrue(await market._update_funding_payment(pair, fire_event_on_new=True))
        with self.manager.get_new_session() as session:
            self.assertEqual([-0.06], [row.amount for row in FundingPayment.get_funding_payments(session)])
            self.assertEqual(2, session.query(ScopedFundingReceipt).count())

    async def test_okx_catches_up_after_restart_and_preserves_prior_funding_totals(self):
        pair, timestamp = "BTC-USDT", int(time.time() * 1000) - 3_600_000
        market, recorder = self._record_okx_funding(pair)
        expense = {"instId": f"{pair}-SWAP", "billId": "100", "ts": str(timestamp), "pnl": "-0.10", "type": "8"}
        income = {**expense, "billId": "101", "pnl": "0.04"}
        late_income = {**income, "billId": "102", "pnl": "0.02"}
        missed = {**expense, "billId": "103", "ts": str(timestamp + 3_600_000)}
        legacy = {**expense, "billId": "104", "ts": str(timestamp - 3_600_000)}
        market.trigger_event(MarketEvent.FundingPaymentCompleted, FundingPaymentCompletedEvent(
            int(legacy["ts"]), market.name, pair, Decimal("-0.07"), Decimal("0.001"),
        ))
        with (patch.object(market, "_api_get", return_value={"data": [income, expense]}),
              patch.object(market, "_settled_funding_rate", return_value=Decimal("0.001"))):
            self.assertTrue(await market._update_funding_payment(pair, fire_event_on_new=True))
        recorder.remove_market(market)
        self.assertIsNone(market._file_funding_recorder)

        db_path = self.manager.db_path
        self.manager.engine.dispose()
        self.manager = SQLConnectionManager(ClientConfigAdapter(ClientConfigMap()), SQLConnectionType.TRADE_FILLS, db_path=db_path)
        self.addCleanup(self.manager.engine.dispose)
        restarted, _ = self._record_okx_funding(pair)
        with (
            patch.object(restarted, "_api_get", side_effect=[
                {"data": [missed, expense, legacy]}, {"data": [missed, late_income]}, {"data": [income, late_income, missed]},
            ]),
            patch.object(restarted, "_settled_funding_rate", return_value=Decimal("0.001")) as fetch_rate,
            patch.object(restarted, "trigger_event", wraps=restarted.trigger_event) as emit,
        ):
            self.assertTrue(await restarted._update_funding_payment(pair, fire_event_on_new=False))
            with self.manager.get_new_session() as session:
                self.assertEqual([-0.07, -0.06, -0.10], [row.amount for row in FundingPayment.get_funding_payments(session)])
            self.assertTrue(await restarted._update_funding_payment(pair, fire_event_on_new=False))
            self.assertTrue(await restarted._update_funding_payment(pair, fire_event_on_new=True))
            emit.assert_not_called()
            fetch_rate.assert_awaited_once_with(pair, f"{pair}-SWAP", int(missed["ts"]))
        with self.manager.get_new_session() as session:
            payments = FundingPayment.get_funding_payments(session)
            self.assertEqual([(int(legacy["ts"]), -0.07, 0.001), (timestamp, -0.04, 0.001), (int(missed["ts"]), -0.10, 0.001)],
                             [(row.timestamp, row.amount, row.rate) for row in payments])
            self.assertEqual(4, session.query(ScopedFundingReceipt).count())

    async def test_okx_funding_accepts_a_late_period_after_a_newer_period_across_restart(self):
        pair, timestamp = "BTC-USDT", int(time.time() * 1000) - 3_600_000
        market, recorder = self._record_okx_funding(pair)
        old = {"instId": f"{pair}-SWAP", "billId": "99", "ts": str(timestamp - 1), "pnl": "-0.70", "type": "8"}
        baseline = {**old, "billId": "100", "ts": str(timestamp)}
        late = {**old, "billId": "101", "ts": str(timestamp + 3_600_000), "pnl": "-0.10"}
        newer = {**old, "billId": "102", "ts": str(timestamp + 7_200_000), "pnl": "0.20"}
        baseline_late = {**baseline, "billId": "103", "pnl": "0.30"}
        with patch.object(market, "_api_get", return_value={"data": [old, baseline]}):
            self.assertTrue(await market._update_funding_payment(pair, fire_event_on_new=False))
        with self.manager.get_new_session() as session:
            self.assertEqual([], FundingPayment.get_funding_payments(session))
        with (patch.object(market, "_api_get", return_value={"data": [newer]}),
              patch.object(market, "_settled_funding_rate", return_value=Decimal("0.001"))):
            self.assertTrue(await market._update_funding_payment(pair, fire_event_on_new=True))
        recorder.remove_market(market)

        restarted, _ = self._record_okx_funding(pair)
        with (patch.object(restarted, "_api_get", side_effect=self._funding_bills_reply([newer, late, baseline_late, old])),
              patch.object(restarted, "_settled_funding_rate", return_value=Decimal("0.001")) as fetch_rate):
            self.assertTrue(await restarted._update_funding_payment(pair, fire_event_on_new=False))
            self.assertTrue(await restarted._update_funding_payment(pair, fire_event_on_new=True))
            self.assertEqual([timestamp, int(late["ts"])], [call.args[-1] for call in fetch_rate.await_args_list])
        with self.manager.get_new_session() as session:
            payments = FundingPayment.get_funding_payments(session)
            self.assertEqual([(timestamp, -0.4), (int(late["ts"]), -0.1), (int(newer["ts"]), 0.2)],
                             [(row.timestamp, row.amount) for row in payments])

    async def test_okx_duplicate_poll_skips_writer_lock_and_new_payment_yields_under_contention(self):
        pair, timestamp = "BTC-USDT", int(time.time() * 1000)
        market, _ = self._record_okx_funding(pair)
        receipt = {"instId": f"{pair}-SWAP", "billId": "100", "ts": str(timestamp), "pnl": "-0.10", "type": "8"}
        correction = {**receipt, "billId": "101", "pnl": "0.04"}
        with (patch.object(market, "_api_get", side_effect=[{"data": [receipt]}, {"data": [receipt]}, {"data": [correction]}]),
              patch.object(market, "_settled_funding_rate", return_value=Decimal("0.001")) as fetch_rate):
            self.assertTrue(await market._update_funding_payment(pair, fire_event_on_new=True))
            with self.manager.engine.connect() as db:
                db.execute(text("BEGIN IMMEDIATE"))
                self.assertTrue(await asyncio.wait_for(market._update_funding_payment(pair, fire_event_on_new=True), timeout=1))
                write = asyncio.create_task(market._update_funding_payment(pair, fire_event_on_new=True))
                done, _ = await asyncio.wait({write}, timeout=0.1)
                db.rollback()
                self.assertEqual(set(), done)
                self.assertTrue(await asyncio.wait_for(write, timeout=2))
            fetch_rate.assert_awaited_once()
        with self.manager.get_new_session() as session:
            self.assertEqual([-0.06], [row.amount for row in FundingPayment.get_funding_payments(session)])

    async def test_concurrent_okx_recorders_merge_their_disjoint_funding_bills(self):
        pair, timestamp = "BTC-USDT", int(time.time() * 1000) + 60_000
        first, _ = self._record_okx_funding(pair)
        second, _ = self._record_okx_funding(pair)
        expense = {"instId": f"{pair}-SWAP", "billId": "100", "ts": str(timestamp), "pnl": "-0.10", "type": "8"}
        income = {**expense, "billId": "101", "pnl": "0.04"}
        planned = asyncio.Barrier(2)

        async def rate(*args):
            await planned.wait()
            return Decimal("0.001")

        with (
            patch.object(first, "_api_get", side_effect=[{"data": []}, {"data": [expense]}]),
            patch.object(second, "_api_get", return_value={"data": [income]}),
            patch.object(first, "_settled_funding_rate", side_effect=rate),
            patch.object(second, "_settled_funding_rate", side_effect=rate),
        ):
            self.assertTrue(await first._update_funding_payment(pair, fire_event_on_new=False))
            result = await asyncio.wait_for(asyncio.gather(
                first._update_funding_payment(pair, fire_event_on_new=True),
                second._update_funding_payment(pair, fire_event_on_new=True),
            ), timeout=3)
            self.assertEqual([True, True], result)
        with self.manager.get_new_session() as session:
            self.assertEqual([-0.06], [row.amount for row in FundingPayment.get_funding_payments(session)])
            self.assertEqual(2, session.query(ScopedFundingReceipt).count())

    async def test_okx_funding_pagination_resumes_after_restart_and_reads_new_head_bills(self):
        pair, timestamp = "BTC-USDT", int(time.time() * 1000) + 60_000
        first, recorder = self._record_okx_funding(pair)
        rows = [{"instId": f"{pair}-SWAP", "billId": str(i), "ts": str(timestamp + i), "pnl": "0.10", "type": "8"}
                for i in range(6, 0, -1)]
        visible = rows[1:]
        page_requests = []
        fail_after_head = True

        async def page(*, params, **_):
            after = params.get("after")
            page_requests.append(after)
            if after is not None and fail_after_head:
                raise TimeoutError("older bills page unavailable")
            matches = [row for row in visible if after is None or int(row["billId"]) < int(after)]
            return {"data": matches[:params["limit"]]}

        with patch.object(first, "_api_get", return_value={"data": []}):
            self.assertTrue(await first._update_funding_payment(pair, fire_event_on_new=False))
        with (patch.object(okx_constants, "FUNDING_BILL_PAGE_SIZE", 2),
              patch.object(okx_constants, "FUNDING_BILL_MAX_PAGES", 2)):
            with (patch.object(first, "_api_get", side_effect=page),
                  patch.object(first, "_settled_funding_rate", return_value=Decimal("0.001"))):
                self.assertFalse(await first._update_funding_payment(pair, fire_event_on_new=True))
                with self.manager.get_new_session() as session:
                    self.assertEqual(2, session.query(ScopedFundingReceipt).count())
                fail_after_head = False
                self.assertTrue(await first._update_funding_payment(pair, fire_event_on_new=True))
            with self.manager.get_new_session() as session:
                self.assertEqual(4, session.query(ScopedFundingReceipt).count())
            recorder.remove_market(first)

            visible = rows
            restarted, _ = self._record_okx_funding(pair)
            with (patch.object(restarted, "_api_get", side_effect=page),
                  patch.object(restarted, "_settled_funding_rate", return_value=Decimal("0.001"))):
                self.assertTrue(await restarted._update_funding_payment(pair, fire_event_on_new=False))
        self.assertEqual([None, "4", None, "4", None, "2"], page_requests)
        with self.manager.get_new_session() as session:
            self.assertEqual([timestamp + i for i in range(1, 7)],
                             [row.timestamp for row in FundingPayment.get_funding_payments(session)])
            self.assertEqual(6, session.query(ScopedFundingReceipt).count())

    async def test_okx_recent_funding_skips_completed_pages_and_periodically_checks_unchanged_head(self):
        pair, now = "BTC-USDT", int(time.time() * 1000)
        market, recorder = self._record_okx_funding(pair)
        rows = [{"instId": f"{pair}-SWAP", "billId": str(i), "ts": str(now + 60_000 + i), "pnl": "0.10", "type": "8"}
                for i in (4, 3, 1)]
        requests = []

        async def get(*, params, **_):
            after = params.get("after")
            requests.append(after)
            return {"data": [row for row in rows if after is None or int(row["billId"]) < int(after)][:params["limit"]]}

        with patch.object(market, "_api_get", return_value={"data": []}):
            self.assertTrue(await market._update_funding_payment(pair, fire_event_on_new=False))
        with patch.object(okx_constants, "FUNDING_BILL_PAGE_SIZE", 2):
            with (patch.object(market, "_api_get", side_effect=get),
                  patch.object(market, "_settled_funding_rate", return_value=Decimal("0.001"))):
                self.assertTrue(await market._update_funding_payment(pair, fire_event_on_new=True))
            self.assertEqual([None, "3"], requests)
            recorder.remove_market(market)
            restarted, _ = self._record_okx_funding(pair)
            with (patch.object(restarted, "_api_get", side_effect=get),
                  patch.object(restarted, "_settled_funding_rate", return_value=Decimal("0.001"))):
                self.assertTrue(await restarted._update_funding_payment(pair, fire_event_on_new=False))
                self.assertEqual([None, "3", None], requests)
                rows.insert(2, {**rows[0], "billId": "2", "ts": str(now + 60_002)})
                later = now + 2 * okx_constants.FUNDING_RECHECK_INTERVAL_MS
                with patch("hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative.time.time", return_value=later / 1000):
                    self.assertTrue(await restarted._update_funding_payment(pair, fire_event_on_new=True))
        with self.manager.get_new_session() as session:
            self.assertEqual(4, session.query(ScopedFundingReceipt).count())

    async def test_okx_first_lookup_failure_preserves_the_start_boundary_across_restart(self):
        pair, started = "BTC-USDT", int(time.time() * 1000)
        market, recorder = self._record_okx_funding(pair)
        with patch.object(market, "_api_get", side_effect=OSError("OKX account bills temporarily unavailable")):
            self.assertFalse(await market._update_funding_payment(pair, fire_event_on_new=False))
        recorder.remove_market(market)

        restarted, _ = self._record_okx_funding(pair)
        rows = [{"instId": f"{pair}-SWAP", "billId": str(i), "ts": str(stamp), "pnl": "0.10", "type": "8"}
                for i, stamp in enumerate((started - 3_600_000, started + 3_600_000, started + 7_200_000), start=1)]
        with (patch.object(restarted, "_api_get", side_effect=self._funding_bills_reply(list(reversed(rows)))),
              patch.object(restarted, "_settled_funding_rate", return_value=Decimal("0.001"))):
            self.assertTrue(await restarted._update_funding_payment(pair, fire_event_on_new=False))
        with self.manager.get_new_session() as session:
            self.assertEqual([int(row["ts"]) for row in rows[1:]],
                             [row.timestamp for row in FundingPayment.get_funding_payments(session)])

    async def test_okx_commits_cash_and_emits_before_rate_fetch_and_repairs_rates_on_bill_failure(self):
        pair, timestamp = "BTC-USDT", int(time.time() * 1000) + 60_000
        market, recorder = self._record_okx_funding(pair)
        rows = [{"instId": f"{pair}-SWAP", "billId": str(i), "ts": str(timestamp + i), "pnl": "-0.10", "type": "8"}
                for i in (1, 2)]
        waiting = asyncio.Event()
        requests = []

        async def slow_rate(pair, symbol, stamp):
            requests.append(stamp)
            if len(requests) == 2:
                waiting.set()
            await asyncio.Event().wait()

        with (patch.object(market, "_api_get", side_effect=[{"data": []}, {"data": rows}]),
              patch.object(market, "_settled_funding_rate", side_effect=slow_rate),
              patch.object(market, "trigger_event", wraps=market.trigger_event) as emit):
            self.assertTrue(await market._update_funding_payment(pair, fire_event_on_new=False))
            update = asyncio.create_task(market._update_funding_payment(pair, fire_event_on_new=True))
            try:
                await asyncio.wait_for(waiting.wait(), timeout=2)
                with self.manager.get_new_session() as session:
                    self.assertEqual([(-0.1, -1.0)] * 2,
                                     [(row.amount, row.rate) for row in FundingPayment.get_funding_payments(session)])
                self.assertEqual([MarketEvent.FundingPaymentCompleted] * 2, [call.args[0] for call in emit.call_args_list])
            finally:
                update.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(update, timeout=2)
        recorder.remove_market(market)

        restarted, _ = self._record_okx_funding(pair)
        with (patch.object(restarted, "_api_get", side_effect=TimeoutError("bills endpoint unavailable")),
              patch.object(restarted, "_settled_funding_rate", return_value=Decimal("0.001")),
              patch.object(restarted, "trigger_event", wraps=restarted.trigger_event) as emit):
            self.assertFalse(await restarted._update_funding_payment(pair, fire_event_on_new=True))
            emit.assert_not_called()
        with self.manager.get_new_session() as session:
            self.assertEqual([(-0.1, 0.001)] * 2,
                             [(row.amount, row.rate) for row in FundingPayment.get_funding_payments(session)])
            self.assertEqual(2, session.query(ScopedFundingReceipt).count())

    async def test_okx_empty_initial_bill_page_does_not_import_pre_start_history(self):
        market, _ = self._record_okx_funding("BTC-USDT")
        now = int(time.time() * 1000)
        old = {"instId": "BTC-USDT-SWAP", "billId": "10", "ts": str(now - 60_000), "pnl": "-0.10", "type": "8"}
        new = {**old, "billId": "11", "ts": str(now + 60_000)}
        with patch.object(market, "_api_get", return_value={"data": []}):
            self.assertTrue(await market._update_funding_payment("BTC-USDT", fire_event_on_new=False))
        with (patch.object(market, "_api_get", side_effect=self._funding_bills_reply([new, old])),
              patch.object(market, "_settled_funding_rate", return_value=Decimal("0.001"))):
            self.assertTrue(await market._update_funding_payment("BTC-USDT", fire_event_on_new=True))
        with self.manager.get_new_session() as session:
            self.assertEqual([int(new["ts"])], [row.timestamp for row in FundingPayment.get_funding_payments(session)])

    async def test_okx_repairs_zero_baseline_before_importing_bills(self):
        market, _ = self._record_okx_funding("BTC-USDT")
        now = int(time.time() * 1000)
        with self.manager.get_new_session() as session, session.begin():
            session.add(ScopedFundingBaseline(account_id=market.account_uid, environment=market.trading_environment,
                                              market=market.display_name, symbol="BTC-USDT", timestamp=0))
        old = {"instId": "BTC-USDT-SWAP", "billId": "10", "ts": str(now - 60_000), "pnl": "-0.10", "type": "8"}
        new = {**old, "billId": "11", "ts": str(now + 60_000)}
        with (patch.object(market, "_api_get", side_effect=self._funding_bills_reply([new, old])) as request,
              patch.object(market, "_settled_funding_rate", return_value=Decimal("0.001"))):
            self.assertTrue(await market._update_funding_payment("BTC-USDT", fire_event_on_new=False))
            self.assertTrue(all(call.kwargs["path_url"].endswith("/bills") for call in request.await_args_list))
        with self.manager.get_new_session() as session:
            self.assertEqual([int(new["ts"])], [row.timestamp for row in FundingPayment.get_funding_payments(session)])
            self.assertGreaterEqual(session.query(ScopedFundingBaseline).one().timestamp, now)

    async def test_okx_first_nonempty_response_records_bills_from_after_start(self):
        pair, now = "BTC-USDT", int(time.time() * 1000)
        market, _ = self._record_okx_funding(pair)
        past = {"instId": f"{pair}-SWAP", "billId": "10", "ts": str(now - 60_000), "pnl": "-0.10", "type": "8"}
        due = {**past, "billId": "11", "ts": str(now + 60_000), "pnl": "0.20"}
        with (patch.object(market, "_api_get", side_effect=self._funding_bills_reply([due, past])),
              patch.object(market, "_settled_funding_rate", return_value=Decimal("0.001"))):
            self.assertTrue(await market._update_funding_payment(pair, fire_event_on_new=False))
            self.assertTrue(await market._update_funding_payment(pair, fire_event_on_new=True))
        with self.manager.get_new_session() as session:
            self.assertEqual([(int(due["ts"]), 0.2)],
                             [(row.timestamp, row.amount) for row in FundingPayment.get_funding_payments(session)])

    async def test_okx_recent_window_keeps_bills_available_when_archive_cannot_be_used(self):
        pair, now, day = "BTC-USDT", int(time.time() * 1000), 86_400_000
        market, _ = self._record_okx_funding(pair)
        anchor = {"instId": f"{pair}-SWAP", "billId": "10", "ts": str(now - 8 * day), "pnl": "-0.10", "type": "8"}
        overlap = {**anchor, "billId": "11", "ts": str(now - 6 * day - day // 2)}

        async def get(*, path_url, params, **_):
            if path_url.endswith("/bills-archive"):
                # A malformed reply must not record the out-of-window bill or acknowledge archive coverage.
                return {"data": [{**overlap, "billId": "12", "ts": str(now - day)}]}
            return await self._funding_bills_reply([overlap])(params=params)

        with (patch.object(market, "_api_get", return_value={"data": [anchor]}),
              patch.object(market, "_settled_funding_rate", return_value=Decimal("0.001"))):
            self.assertTrue(await market._update_funding_payment(pair, fire_event_on_new=True))
        with (patch.object(market, "_api_get", side_effect=get),
              patch.object(market, "_settled_funding_rate", return_value=Decimal("0.001"))):
            self.assertFalse(await market._update_funding_payment(pair, fire_event_on_new=True))
        with self.manager.get_new_session() as session:
            self.assertEqual([int(anchor["ts"]), int(overlap["ts"])],
                             [row.timestamp for row in FundingPayment.get_funding_payments(session)])
            self.assertEqual(0, session.query(ScopedFundingArchive).count())

    async def test_okx_funding_rate_repair_resumes_after_restart_even_if_first_rates_are_unavailable(self):
        pair, now = "BTC-USDT", int(time.time() * 1000)
        market, recorder = self._record_okx_funding(pair)
        rows = [{"instId": f"{pair}-SWAP", "billId": str(i), "ts": str(now + 60_000 + i), "pnl": "-0.10", "type": "8"}
                for i in range(5)]
        with patch.object(market, "_api_get", return_value={"data": []}):
            self.assertTrue(await market._update_funding_payment(pair, fire_event_on_new=False))
        with (patch.object(market, "_api_get", return_value={"data": rows}),
              patch.object(market, "_settled_funding_rate", return_value=Decimal("-1")) as fetch):
            self.assertTrue(await market._update_funding_payment(pair, fire_event_on_new=True))
            self.assertEqual(4, fetch.await_count)
        recorder.remove_market(market)
        restarted, _ = self._record_okx_funding(pair)
        with (patch.object(restarted, "_api_get", return_value={"data": []}),
              patch.object(restarted, "_settled_funding_rate", return_value=Decimal("0.001")) as fetch):
            self.assertTrue(await restarted._update_funding_payment(pair, fire_event_on_new=False))
            fetch.assert_awaited_once_with(pair, f"{pair}-SWAP", int(rows[-1]["ts"]))
        with self.manager.get_new_session() as session:
            self.assertEqual([-1.0] * 4 + [0.001], [row.rate for row in FundingPayment.get_funding_payments(session)])

    async def test_okx_archive_backfill_resumes_across_restarts_alongside_recent_bills(self):
        pair, now, day = "BTC-USDT", int(time.time() * 1000), 86_400_000
        rows = [{"instId": f"{pair}-SWAP", "billId": str(i), "ts": str(now - days * day), "pnl": "-0.10", "type": "8"}
                for i, days in enumerate((10, 9, 8, 1), start=10)]
        market, recorder = self._record_okx_funding(pair)
        with (patch.object(market, "_api_get", return_value={"data": rows[:1]}),
              patch.object(market, "_settled_funding_rate", return_value=Decimal("0.001"))):
            self.assertTrue(await market._update_funding_payment(pair, fire_event_on_new=True))
        recorder.remove_market(market)
        # Reopen a pre-upgrade SQLite file so the archive recheck column is added in place.
        with self.manager.engine.begin() as db:
            db.execute(text("ALTER TABLE scoped_funding_archive DROP COLUMN recheck_after_ms"))
        db_path = self.manager.db_path
        self.manager.engine.dispose()
        self.manager = SQLConnectionManager(ClientConfigAdapter(ClientConfigMap()), SQLConnectionType.TRADE_FILLS, db_path=db_path)
        self.addCleanup(self.manager.engine.dispose)

        archive_requests = []
        archived_rows = list(reversed(rows[:-1]))
        recent_down = True

        async def get(*, path_url, params, **_):
            if path_url.endswith("/bills-archive"):
                archive_requests.append(params)
                return {"data": [row for row in archived_rows if params["begin"] <= int(row["ts"]) <= params["end"]
                                 and ("after" not in params or int(row["billId"]) < int(params["after"]))][:params["limit"]]}
            self.assertTrue(path_url.endswith("/bills"))
            if recent_down:
                raise TimeoutError("recent funding endpoint unavailable")
            return {"data": [rows[-1]]}

        with (patch.object(okx_constants, "FUNDING_BILL_PAGE_SIZE", 2),
              patch.object(okx_constants, "FUNDING_ARCHIVE_MAX_PAGES", 1)):
            for recent_down in (True, False):
                restarted, recorder = self._record_okx_funding(pair)
                with (patch.object(restarted, "_api_get", side_effect=get),
                      patch.object(restarted, "_settled_funding_rate", return_value=Decimal("0.001"))):
                    self.assertEqual(not recent_down, await restarted._update_funding_payment(pair, fire_event_on_new=False))
                recorder.remove_market(restarted)
        self.assertEqual([None, "11"], [request.get("after") for request in archive_requests])
        self.assertEqual(archive_requests[0]["end"], archive_requests[1]["end"])
        with self.manager.get_new_session() as session:
            self.assertEqual([int(row["ts"]) for row in rows], [row.timestamp for row in FundingPayment.get_funding_payments(session)])
        late = {**rows[0], "billId": "14", "ts": str(int(rows[2]["ts"]) + 123)}
        archived_rows.insert(0, late)
        restarted, _ = self._record_okx_funding(pair)
        later = now + 3 * okx_constants.FUNDING_RECHECK_INTERVAL_MS
        with (patch("hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative.time.time", return_value=later / 1000),
              patch.object(restarted, "_api_get", side_effect=get),
              patch.object(restarted, "_settled_funding_rate", return_value=Decimal("0.001"))):
            self.assertTrue(await restarted._update_funding_payment(pair, fire_event_on_new=True))
        with self.manager.get_new_session() as session:
            self.assertEqual(sorted(int(row["ts"]) for row in [*rows, late]),
                             [row.timestamp for row in FundingPayment.get_funding_payments(session)])

    async def test_okx_funding_catches_up_all_bills_after_a_rolled_back_write(self):
        pair, timestamp = "BTC-USDT", int(time.time() * 1000) + 60_000
        market, _ = self._record_okx_funding(pair, use_file=False)
        later = timestamp + 3_600_000
        expense = {"instId": f"{pair}-SWAP", "billId": "100", "ts": str(timestamp), "pnl": "-0.10", "type": "8"}
        income = {**expense, "billId": "101", "ts": str(later), "pnl": "0.20"}
        with self.manager.engine.begin() as db:
            db.execute(text("CREATE TRIGGER deny_later_funding BEFORE INSERT ON scoped_funding_payments "
                            f"WHEN NEW.timestamp = {later} BEGIN SELECT RAISE(ABORT, 'test funding fault'); END"))
        with (
            patch.object(market, "_api_get", side_effect=[{"data": []}, *[{"data": [income, expense]}] * 3]),
            patch.object(market, "_settled_funding_rate", return_value=Decimal("0.001")),
            patch.object(market, "trigger_event", wraps=market.trigger_event) as emit,
        ):
            self.assertTrue(await market._update_funding_payment(pair, fire_event_on_new=False))
            self.assertFalse(await market._update_funding_payment(pair, fire_event_on_new=True))
            emit.assert_not_called()
            self.assertEqual(0, market._last_funding_fee_payment_ts[pair])
            with self.manager.get_new_session() as session:
                self.assertEqual([], FundingPayment.get_funding_payments(session))
                self.assertEqual(0, session.query(ScopedFundingReceipt).count())
            with self.manager.engine.begin() as db:
                db.execute(text("DROP TRIGGER deny_later_funding"))
            self.assertTrue(await market._update_funding_payment(pair, fire_event_on_new=True))
            self.assertTrue(await market._update_funding_payment(pair, fire_event_on_new=True))
            self.assertEqual([timestamp, later], [call.args[1].timestamp for call in emit.call_args_list])
        with self.manager.get_new_session() as session:
            payments = FundingPayment.get_funding_payments(session)
            self.assertEqual([(timestamp, -0.1), (later, 0.2)], [(row.timestamp, row.amount) for row in payments])
            self.assertEqual(2, session.query(ScopedFundingReceipt).count())

    def test_okx_funding_isolated_by_verified_account_and_environment_with_old_rows_preserved(self):
        pair, timestamp = "BTC-USDT", 1_700_000_000_000
        scopes = (("101", "live"), ("202", "live"), ("101", "demo"))
        markets = [
            OkxPerpetualDerivative(
                okx_perpetual_api_key="", okx_perpetual_secret_key="", okx_perpetual_passphrase="",
                trading_pairs=[pair], trading_required=False)
            for _ in scopes
        ]
        for market, (uid, environment) in zip(markets, scopes):
            market.account_uid = uid
            market.trading_environment = environment
        name = markets[0].display_name
        with self.manager.get_new_session() as session:
            with session.begin():
                session.add(FundingPayment(timestamp=timestamp, config_file_path=self.config_file_path,
                                           market=name, symbol=pair, amount=-0.9, rate=0.001))

        recorder = MarketsRecorder(
            sql=self.manager, markets=markets, config_file_path=self.config_file_path, strategy_name=self.strategy_name,
            market_data_collection=MarketDataCollectionConfigMap(
                market_data_collection_enabled=False, market_data_collection_interval=60, market_data_collection_depth=20,
            ),
        )
        recorder.start()
        try:
            for market, amount in zip(markets, ("-0.10", "0.40", "0.70")):
                market.trigger_event(MarketEvent.FundingPaymentCompleted, FundingPaymentCompletedEvent(
                    timestamp, name, pair, Decimal(amount), Decimal("0.001"),
                ))
            second = markets[1]
            second.trigger_event(MarketEvent.FundingPaymentCompleted, FundingPaymentCompletedEvent(
                timestamp, name, pair, Decimal("0.03"), Decimal("0.001"), settlement_total=Decimal("0.43"),
            ))
            second.account_uid = None
            second.trigger_event(MarketEvent.FundingPaymentCompleted, FundingPaymentCompletedEvent(
                timestamp, name, pair, Decimal("99"), Decimal("0.001"),
            ))

            with self.manager.get_new_session() as session:
                for (uid, environment), amount in zip(scopes, (-0.10, 0.40, 0.70)):
                    payments = FundingPayment.get_funding_payments(session, account_id=uid, environment=environment)
                    self.assertEqual([(timestamp, amount)], [(row.timestamp, row.amount) for row in payments])
                historical = session.query(FundingPayment).one()
                self.assertEqual(-0.9, historical.amount)
                self.assertEqual(4, len(FundingPayment.get_funding_payments(session)))
        finally:
            recorder.stop()

    def test_get_trade_for_config(self):
        recorder = MarketsRecorder(
            sql=self.manager,
            markets=[self],
            config_file_path=self.config_file_path,
            strategy_name=self.strategy_name,
            market_data_collection=MarketDataCollectionConfigMap(
                market_data_collection_enabled=False,
                market_data_collection_interval=60,
                market_data_collection_depth=20,
            ),
        )

        with self.manager.get_new_session() as session:
            with session.begin():
                trade_fill_record = TradeFill(
                    config_file_path=self.config_file_path,
                    strategy=self.strategy_name,
                    market=self.display_name,
                    symbol=self.symbol,
                    base_asset=self.base,
                    quote_asset=self.quote,
                    timestamp=int(time.time()),
                    order_id="OID1",
                    trade_type=TradeType.BUY.name,
                    order_type=OrderType.LIMIT.name,
                    price=Decimal(1000),
                    amount=Decimal(1),
                    leverage=1,
                    trade_fee=AddedToCostTradeFee().to_json(),
                    exchange_trade_id="EOID1",
                    position=PositionAction.NIL.value)
                session.add(trade_fill_record)

            fill_id = trade_fill_record.exchange_trade_id

        trades = recorder.get_trades_for_config("test_config")
        self.assertEqual(1, len(trades))
        self.assertEqual(fill_id, trades[0].exchange_trade_id)

    def test_buy_order_created_event_creates_order_record(self):
        recorder = MarketsRecorder(
            sql=self.manager,
            markets=[self],
            config_file_path=self.config_file_path,
            strategy_name=self.strategy_name,
            market_data_collection=MarketDataCollectionConfigMap(
                market_data_collection_enabled=False,
                market_data_collection_interval=60,
                market_data_collection_depth=20,
            ),
        )

        event = BuyOrderCreatedEvent(
            timestamp=int(time.time()),
            type=OrderType.LIMIT,
            trading_pair=self.trading_pair,
            amount=Decimal(1),
            price=Decimal(1000),
            order_id="OID1",
            creation_timestamp=1640001112.223,
            exchange_order_id="EOID1",
        )

        recorder._did_create_order(MarketEvent.BuyOrderCreated.value, self, event)

        with self.manager.get_new_session() as session:
            query = session.query(Order)
            orders = query.all()
            order = orders[0]
            order_status = order.status
            trade_fills = order.trade_fills

        self.assertEqual(1, len(orders))
        self.assertEqual(self.config_file_path, orders[0].config_file_path)
        self.assertEqual(event.order_id, orders[0].id)
        self.assertEqual(1640001112223, orders[0].creation_timestamp)
        self.assertEqual(1, len(order_status))
        self.assertEqual(MarketEvent.BuyOrderCreated.name, order_status[0].status)
        self.assertEqual(0, len(trade_fills))

    def test_sell_order_created_event_creates_order_record(self):
        recorder = MarketsRecorder(
            sql=self.manager,
            markets=[self],
            config_file_path=self.config_file_path,
            strategy_name=self.strategy_name,
            market_data_collection=MarketDataCollectionConfigMap(
                market_data_collection_enabled=False,
                market_data_collection_interval=60,
                market_data_collection_depth=20,
            ),
        )

        event = SellOrderCreatedEvent(
            timestamp=int(time.time()),
            type=OrderType.LIMIT,
            trading_pair=self.trading_pair,
            amount=Decimal(1),
            price=Decimal(1000),
            order_id="OID1",
            creation_timestamp=1640001112.223,
            exchange_order_id="EOID1",
        )

        recorder._did_create_order(MarketEvent.SellOrderCreated.value, self, event)

        with self.manager.get_new_session() as session:
            query = session.query(Order)
            orders = query.all()
            order = orders[0]
            order_status = order.status
            trade_fills = order.trade_fills

        self.assertEqual(1, len(orders))
        self.assertEqual(self.config_file_path, orders[0].config_file_path)
        self.assertEqual(event.order_id, orders[0].id)
        self.assertEqual(1640001112223, orders[0].creation_timestamp)
        self.assertEqual(1, len(order_status))
        self.assertEqual(MarketEvent.SellOrderCreated.name, order_status[0].status)
        self.assertEqual(0, len(trade_fills))

    def test_create_order_and_process_fill(self):
        recorder = MarketsRecorder(
            sql=self.manager,
            markets=[self],
            config_file_path=self.config_file_path,
            strategy_name=self.strategy_name,
            market_data_collection=MarketDataCollectionConfigMap(
                market_data_collection_enabled=False,
                market_data_collection_interval=60,
                market_data_collection_depth=20,
            ),
        )

        create_event = BuyOrderCreatedEvent(
            timestamp=1642010000,
            type=OrderType.LIMIT,
            trading_pair=self.trading_pair,
            amount=Decimal(1),
            price=Decimal(1000),
            order_id="OID1-1642010000000000",
            creation_timestamp=1640001112.223,
            exchange_order_id="EOID1",
        )

        recorder._did_create_order(MarketEvent.BuyOrderCreated.value, self, create_event)

        fill_event = OrderFilledEvent(
            timestamp=1642020000,
            order_id=create_event.order_id,
            trading_pair=create_event.trading_pair,
            trade_type=TradeType.BUY,
            order_type=create_event.type,
            price=Decimal(1010),
            amount=create_event.amount,
            trade_fee=AddedToCostTradeFee(),
            exchange_trade_id="TradeId1"
        )

        recorder._did_fill_order(MarketEvent.OrderFilled.value, self, fill_event)

        with self.manager.get_new_session() as session:
            query = session.query(Order)
            orders = query.all()
            order = orders[0]
            order_status = order.status
            trade_fills = order.trade_fills

        self.assertEqual(1, len(orders))
        self.assertEqual(self.config_file_path, orders[0].config_file_path)
        self.assertEqual(create_event.order_id, orders[0].id)
        self.assertEqual(2, len(order_status))
        self.assertEqual(MarketEvent.BuyOrderCreated.name, order_status[0].status)
        self.assertEqual(MarketEvent.OrderFilled.name, order_status[1].status)
        self.assertEqual(1, len(trade_fills))
        self.assertEqual(self.config_file_path, trade_fills[0].config_file_path)
        self.assertEqual(fill_event.order_id, trade_fills[0].order_id)

    def test_trade_fee_in_quote_not_available(self):
        recorder = MarketsRecorder(
            sql=self.manager,
            markets=[self],
            config_file_path=self.config_file_path,
            strategy_name=self.strategy_name,
            market_data_collection=MarketDataCollectionConfigMap(
                market_data_collection_enabled=False,
                market_data_collection_interval=60,
                market_data_collection_depth=20,
            ),
        )

        create_event = BuyOrderCreatedEvent(
            timestamp=1642010000,
            type=OrderType.LIMIT,
            trading_pair=self.trading_pair,
            amount=Decimal(1),
            price=Decimal(1000),
            order_id="OID1-1642010000000000",
            creation_timestamp=1640001112.223,
            exchange_order_id="EOID1",
        )

        recorder._did_create_order(MarketEvent.BuyOrderCreated.value, self, create_event)

        trade_fee = MagicMock()
        trade_fee.fee_amount_in_token = MagicMock(side_effect=[Exception("Fee amount in quote not available")])
        trade_fee.to_json = MagicMock(return_value={"test": "test"})
        fill_event = OrderFilledEvent(
            timestamp=1642020000,
            order_id=create_event.order_id,
            trading_pair=create_event.trading_pair,
            trade_type=TradeType.BUY,
            order_type=create_event.type,
            price=Decimal(1010),
            amount=create_event.amount,
            trade_fee=trade_fee,
            exchange_trade_id="TradeId1"
        )

        recorder._did_fill_order(MarketEvent.OrderFilled.value, self, fill_event)

        with self.manager.get_new_session() as session:
            query = session.query(Order)
            orders = query.all()
            order = orders[0]
            order_status = order.status
            trade_fills = order.trade_fills

        self.assertEqual(1, len(orders))
        self.assertEqual(self.config_file_path, orders[0].config_file_path)
        self.assertEqual(create_event.order_id, orders[0].id)
        self.assertEqual(2, len(order_status))
        self.assertEqual(MarketEvent.BuyOrderCreated.name, order_status[0].status)
        self.assertEqual(MarketEvent.OrderFilled.name, order_status[1].status)
        self.assertEqual(1, len(trade_fills))
        self.assertEqual(self.config_file_path, trade_fills[0].config_file_path)
        self.assertEqual(fill_event.order_id, trade_fills[0].order_id)

    def test_create_order_and_completed(self):
        recorder = MarketsRecorder(
            sql=self.manager,
            markets=[self],
            config_file_path=self.config_file_path,
            strategy_name=self.strategy_name,
            market_data_collection=MarketDataCollectionConfigMap(
                market_data_collection_enabled=False,
                market_data_collection_interval=60,
                market_data_collection_depth=20,
            ),
        )

        create_event = BuyOrderCreatedEvent(
            timestamp=1642010000,
            type=OrderType.LIMIT,
            trading_pair=self.trading_pair,
            amount=Decimal(1),
            price=Decimal(1000),
            order_id="OID1-1642010000000000",
            creation_timestamp=1640001112.223,
            exchange_order_id="EOID1",
        )

        recorder._did_create_order(MarketEvent.BuyOrderCreated.value, self, create_event)

        complete_event = BuyOrderCompletedEvent(
            timestamp=1642020000,
            order_id=create_event.order_id,
            base_asset=self.base,
            quote_asset=self.quote,
            base_asset_amount=create_event.amount,
            quote_asset_amount=create_event.amount * create_event.price,
            order_type=create_event.type)

        recorder._did_complete_order(MarketEvent.BuyOrderCompleted.value, self, complete_event)

        with self.manager.get_new_session() as session:
            query = session.query(Order)
            orders = query.all()
            order = orders[0]
            order_status = order.status
            trade_fills = order.trade_fills

        self.assertEqual(1, len(orders))
        self.assertEqual(self.config_file_path, orders[0].config_file_path)
        self.assertEqual(create_event.order_id, orders[0].id)
        self.assertEqual(2, len(order_status))
        self.assertEqual(MarketEvent.BuyOrderCreated.name, order_status[0].status)
        self.assertEqual(MarketEvent.BuyOrderCompleted.name, order_status[1].status)
        self.assertEqual(0, len(trade_fills))

    @patch("hummingbot.connector.markets_recorder.MarketsRecorder._sleep")
    def test_market_data_collection_enabled(self, sleep_mock):
        sleep_mock.side_effect = [0.1, asyncio.CancelledError]
        recorder = MarketsRecorder(
            sql=self.manager,
            markets=[self],
            config_file_path=self.config_file_path,
            strategy_name=self.strategy_name,
            market_data_collection=MarketDataCollectionConfigMap(
                market_data_collection_enabled=True,
                market_data_collection_interval=1,
                market_data_collection_depth=20,
            ),
        )
        with patch.object(self, "get_price_by_type") as get_price_by_type:
            # Set the side_effect function to determine return values
            def side_effect(trading_pair, price_type):
                if price_type == PriceType.MidPrice:
                    return Decimal("100")
                elif price_type == PriceType.BestBid:
                    return Decimal("99")
                elif price_type == PriceType.BestAsk:
                    return Decimal("101")

            # Assign the side_effect function to the mock method
            get_price_by_type.side_effect = side_effect
            with patch.object(self, "get_order_book") as get_order_book:
                order_book = OrderBook(dex=False)
                bids_array = np.array([[1, 1, 1], [2, 1, 2], [3, 1, 3]], dtype=np.float64)
                asks_array = np.array([[4, 1, 1], [5, 1, 2], [6, 1, 3], [7, 1, 4]], dtype=np.float64)
                order_book.apply_numpy_snapshot(bids_array, asks_array)
                get_order_book.return_value = order_book
                with self.assertRaises(asyncio.CancelledError):
                    self.async_run_with_timeout(recorder._record_market_data())
        with self.manager.get_new_session() as session:
            query = session.query(MarketData)
            market_data = query.all()
        self.assertEqual(market_data[0].best_ask, Decimal("101"))
        self.assertEqual(market_data[0].best_bid, Decimal("99"))
        self.assertEqual(market_data[0].mid_price, Decimal("100"))

    @patch("hummingbot.connector.markets_recorder.MarketsRecorder._sleep")
    def test_market_data_collection_only_consumes_requested_depth(self, sleep_mock):
        # Record real SQL rows while instrumenting iterator consumption, rather
        # than checking the choice of helper used to truncate the book.
        for size in (0, 2, 3, 21, 10000):
            with self.subTest(book_levels=size):
                sleep_mock.side_effect = asyncio.CancelledError
                config = MarketDataCollectionConfigMap(
                    market_data_collection_enabled=True, market_data_collection_interval=1,
                    market_data_collection_depth=2,
                )
                recorder = MarketsRecorder(self.manager, [self], self.config_file_path, self.strategy_name, config)
                consumed = {"bid": 0, "ask": 0}

                def entries(side):
                    for index in range(size):
                        consumed[side] += 1
                        yield [100 - index if side == "bid" else 101 + index, 1, index]

                book = MagicMock()
                book.bid_entries.side_effect = lambda: entries("bid")
                book.ask_entries.side_effect = lambda: entries("ask")
                with patch.object(self, "get_price_by_type", return_value=Decimal("100")), \
                        patch.object(self, "get_order_book", return_value=book), \
                        patch.object(MarketsRecorder, "db_timestamp", new_callable=PropertyMock, return_value=1000 + size):
                    with self.assertRaises(asyncio.CancelledError):
                        self.async_run_with_timeout(recorder._record_market_data())
                expected_count = min(size, 3)  # Keep the original configured depth + 1.
                self.assertEqual(consumed, {"bid": expected_count, "ask": expected_count})
                with self.manager.get_new_session() as session:
                    recorded = session.query(MarketData).order_by(MarketData.timestamp.desc()).first()
                    self.assertEqual(recorded.order_book, {
                        side: [[100 - index if side == "bid" else 101 + index, 1, index]
                               for index in range(expected_count)] for side in ("bid", "ask")})
                    self.assertEqual(recorded.mid_price, Decimal("100"))

    def test_store_position(self):
        recorder = MarketsRecorder(
            sql=self.manager,
            markets=[self],
            config_file_path=self.config_file_path,
            strategy_name=self.strategy_name,
            market_data_collection=MarketDataCollectionConfigMap(
                market_data_collection_enabled=False,
                market_data_collection_interval=60,
                market_data_collection_depth=20,
            ),
        )

        position = Position(id="123", timestamp=123, controller_id="test_controller", connector_name="binance",
                            trading_pair="ETH-USDT", side=TradeType.BUY.name, amount=Decimal("1"), breakeven_price=Decimal("1000"),
                            unrealized_pnl_quote=Decimal("0"), realized_pnl_quote=Decimal("0"), cum_fees_quote=Decimal("0"),
                            volume_traded_quote=Decimal("10"))
        recorder.store_position(position)
        with self.manager.get_new_session() as session:
            query = session.query(Position)
            positions = query.all()
        self.assertEqual(1, len(positions))

    def test_update_or_store_position(self):
        recorder = MarketsRecorder(
            sql=self.manager,
            markets=[self],
            config_file_path=self.config_file_path,
            strategy_name=self.strategy_name,
            market_data_collection=MarketDataCollectionConfigMap(
                market_data_collection_enabled=False,
                market_data_collection_interval=60,
                market_data_collection_depth=20,
            ),
        )

        # Test inserting a new position
        position1 = Position(
            id="123",
            timestamp=123,
            controller_id="test_controller",
            connector_name="binance",
            trading_pair="ETH-USDT",
            side=TradeType.BUY.name,
            amount=Decimal("1"),
            breakeven_price=Decimal("1000"),
            unrealized_pnl_quote=Decimal("0"),
            realized_pnl_quote=Decimal("0"),
            cum_fees_quote=Decimal("0"),
            volume_traded_quote=Decimal("10")
        )
        recorder.update_or_store_position(position1)

        with self.manager.get_new_session() as session:
            query = session.query(Position)
            positions = query.all()
        self.assertEqual(1, len(positions))
        self.assertEqual(Decimal("1"), positions[0].amount)
        self.assertEqual(Decimal("1000"), positions[0].breakeven_price)
        self.assertEqual(Decimal("10"), positions[0].volume_traded_quote)

        # Test updating an existing position with same controller_id, connector, trading_pair, and side
        position2 = Position(
            id="456",  # Different ID (this will be ignored for existing positions)
            timestamp=456,  # New timestamp
            controller_id="test_controller",  # Same controller
            connector_name="binance",  # Same connector
            trading_pair="ETH-USDT",  # Same trading pair
            side=TradeType.BUY.name,  # Same side
            amount=Decimal("2"),  # Updated amount
            breakeven_price=Decimal("1100"),  # Updated price
            unrealized_pnl_quote=Decimal("100"),  # Updated PnL
            realized_pnl_quote=Decimal("50"),  # Updated realized PnL
            cum_fees_quote=Decimal("5"),  # Updated fees
            volume_traded_quote=Decimal("30")  # Updated volume
        )
        recorder.update_or_store_position(position2)

        with self.manager.get_new_session() as session:
            query = session.query(Position)
            positions = query.all()
        # Should still be only 1 position (updated, not inserted)
        self.assertEqual(1, len(positions))
        self.assertEqual(Decimal("2"), positions[0].amount)
        self.assertEqual(Decimal("1100"), positions[0].breakeven_price)
        self.assertEqual(Decimal("100"), positions[0].unrealized_pnl_quote)
        self.assertEqual(Decimal("5"), positions[0].cum_fees_quote)
        self.assertEqual(Decimal("30"), positions[0].volume_traded_quote)
        self.assertEqual(456, positions[0].timestamp)

        # Test inserting a new position with different side
        position3 = Position(
            id="789",
            timestamp=789,
            controller_id="test_controller",
            connector_name="binance",
            trading_pair="ETH-USDT",
            side=TradeType.SELL.name,  # Different side
            amount=Decimal("0.5"),
            breakeven_price=Decimal("1200"),
            unrealized_pnl_quote=Decimal("-50"),
            realized_pnl_quote=Decimal("-20"),
            cum_fees_quote=Decimal("2"),
            volume_traded_quote=Decimal("15")
        )
        recorder.update_or_store_position(position3)

        with self.manager.get_new_session() as session:
            query = session.query(Position)
            positions = query.all()
        # Should now have 2 positions (one BUY, one SELL)
        self.assertEqual(2, len(positions))

        # Test inserting a new position with different trading pair
        position4 = Position(
            id="1011",
            timestamp=1011,
            controller_id="test_controller",
            connector_name="binance",
            trading_pair="BTC-USDT",  # Different trading pair
            side=TradeType.BUY.name,
            amount=Decimal("0.1"),
            breakeven_price=Decimal("50000"),
            unrealized_pnl_quote=Decimal("500"),
            realized_pnl_quote=Decimal("200"),
            cum_fees_quote=Decimal("10"),
            volume_traded_quote=Decimal("5000")
        )
        recorder.update_or_store_position(position4)

        with self.manager.get_new_session() as session:
            query = session.query(Position)
            positions = query.all()
        # Should now have 3 positions
        self.assertEqual(3, len(positions))

    def test_get_positions_methods(self):
        recorder = MarketsRecorder(
            sql=self.manager,
            markets=[self],
            config_file_path=self.config_file_path,
            strategy_name=self.strategy_name,
            market_data_collection=MarketDataCollectionConfigMap(
                market_data_collection_enabled=False,
                market_data_collection_interval=60,
                market_data_collection_depth=20,
            ),
        )

        # Create test positions
        position1 = Position(
            id="pos1",
            timestamp=123,
            controller_id="controller1",
            connector_name="binance",
            trading_pair="ETH-USDT",
            side=TradeType.BUY.name,
            amount=Decimal("1"),
            breakeven_price=Decimal("1000"),
            unrealized_pnl_quote=Decimal("0"),
            realized_pnl_quote=Decimal("0"),
            cum_fees_quote=Decimal("0"),
            volume_traded_quote=Decimal("10")
        )
        position2 = Position(
            id="pos2",
            timestamp=124,
            controller_id="controller1",
            connector_name="binance",
            trading_pair="BTC-USDT",
            side=TradeType.SELL.name,
            amount=Decimal("0.1"),
            breakeven_price=Decimal("50000"),
            unrealized_pnl_quote=Decimal("100"),
            realized_pnl_quote=Decimal("50"),
            cum_fees_quote=Decimal("5"),
            volume_traded_quote=Decimal("5000")
        )
        position3 = Position(
            id="pos3",
            timestamp=125,
            controller_id="controller2",
            connector_name="kucoin",
            trading_pair="ETH-USDT",
            side=TradeType.BUY.name,
            amount=Decimal("2"),
            breakeven_price=Decimal("1100"),
            unrealized_pnl_quote=Decimal("-50"),
            realized_pnl_quote=Decimal("-25"),
            cum_fees_quote=Decimal("2"),
            volume_traded_quote=Decimal("20")
        )

        recorder.store_position(position1)
        recorder.store_position(position2)
        recorder.store_position(position3)

        # Test get_all_positions
        all_positions = recorder.get_all_positions()
        self.assertEqual(3, len(all_positions))
        self.assertIn("pos1", [p.id for p in all_positions])
        self.assertIn("pos2", [p.id for p in all_positions])
        self.assertIn("pos3", [p.id for p in all_positions])

        # Test get_positions_by_controller
        controller1_positions = recorder.get_positions_by_controller("controller1")
        self.assertEqual(2, len(controller1_positions))
        self.assertIn("pos1", [p.id for p in controller1_positions])
        self.assertIn("pos2", [p.id for p in controller1_positions])

        controller2_positions = recorder.get_positions_by_controller("controller2")
        self.assertEqual(1, len(controller2_positions))
        self.assertEqual("pos3", controller2_positions[0].id)

        # Test get_positions_by_ids
        positions_by_ids = recorder.get_positions_by_ids(["pos1", "pos3"])
        self.assertEqual(2, len(positions_by_ids))
        self.assertIn("pos1", [p.id for p in positions_by_ids])
        self.assertIn("pos3", [p.id for p in positions_by_ids])
        self.assertNotIn("pos2", [p.id for p in positions_by_ids])

    def test_store_or_update_executor(self):
        recorder = MarketsRecorder(
            sql=self.manager,
            markets=[self],
            config_file_path=self.config_file_path,
            strategy_name=self.strategy_name,
            market_data_collection=MarketDataCollectionConfigMap(
                market_data_collection_enabled=False,
                market_data_collection_interval=60,
                market_data_collection_depth=20,
            ),
        )
        position_executor_mock = MagicMock(spec=PositionExecutor)
        position_executor_config = PositionExecutorConfig(
            id="123", timestamp=1234, trading_pair="ETH-USDT", connector_name="binance", side=TradeType.BUY,
            entry_price=Decimal("1000"), amount=Decimal("1"), leverage=1,
            triple_barrier_config=TripleBarrierConfig(take_profit=Decimal("0.1"), stop_loss=Decimal("0.2")),
        )
        position_executor_mock.config = position_executor_config
        position_executor_mock.executor_info = ExecutorInfo(
            id="123", timestamp=1234, type="position_executor", close_timestamp=1235, close_type=CloseType.TAKE_PROFIT,
            status=RunnableStatus.TERMINATED, controller_id="test_controller", custom_info={},
            config=position_executor_config, net_pnl_pct=Decimal("0.1"), net_pnl_quote=Decimal("10"),
            cum_fees_quote=Decimal("0.1"), filled_amount_quote=Decimal("1"), is_active=False, is_trading=False)

        recorder.store_or_update_executor(position_executor_mock)
        with self.manager.get_new_session() as session:
            query = session.query(Executors)
            executors = query.all()
        self.assertEqual(1, len(executors))

    def test_add_market(self):
        """Test adding a new market dynamically to the recorder."""
        recorder = MarketsRecorder(
            sql=self.manager,
            markets=[self],
            config_file_path=self.config_file_path,
            strategy_name=self.strategy_name,
            market_data_collection=MarketDataCollectionConfigMap(
                market_data_collection_enabled=False,
                market_data_collection_interval=60,
                market_data_collection_depth=20,
            ),
        )

        # Create a new mock market
        new_market = MagicMock()
        new_market.name = "new_test_market"
        new_market.display_name = "new_test_market"
        new_market.trading_pairs = ["BTC-USDT"]
        new_market.tracking_states = {}  # Empty dict is JSON serializable
        new_market.add_trade_fills_from_market_recorder = MagicMock()
        new_market.add_exchange_order_ids_from_market_recorder = MagicMock()
        new_market.add_listener = MagicMock()

        # Initial state: recorder should have only one market
        self.assertEqual(1, len(recorder._markets))
        self.assertEqual(self, recorder._markets[0])

        # Add the new market
        recorder.add_market(new_market)

        # Verify the new market was added
        self.assertEqual(2, len(recorder._markets))
        self.assertIn(new_market, recorder._markets)

        # Verify trade fills were loaded for the new market
        new_market.add_trade_fills_from_market_recorder.assert_called_once()

        # Verify exchange order IDs were loaded for the new market
        new_market.add_exchange_order_ids_from_market_recorder.assert_called_once()

        # Verify event listeners were added (should be called for each event pair)
        expected_calls = len(recorder._event_pairs)
        self.assertEqual(expected_calls, new_market.add_listener.call_count)

        # Test adding the same market again (should not duplicate)
        recorder.add_market(new_market)
        self.assertEqual(2, len(recorder._markets))  # Should still be 2, not 3

    def test_add_market_with_existing_trade_data(self):
        """Test adding a market when there's existing trade data for that market."""
        recorder = MarketsRecorder(
            sql=self.manager,
            markets=[self],
            config_file_path=self.config_file_path,
            strategy_name=self.strategy_name,
            market_data_collection=MarketDataCollectionConfigMap(
                market_data_collection_enabled=False,
                market_data_collection_interval=60,
                market_data_collection_depth=20,
            ),
        )

        # Create some test trade data in the database
        with self.manager.get_new_session() as session:
            with session.begin():
                trade_fill_record = TradeFill(
                    config_file_path=self.config_file_path,
                    strategy=self.strategy_name,
                    market="specific_market",  # This matches our new market's name
                    symbol="BTC-USDT",
                    base_asset="BTC",
                    quote_asset="USDT",
                    timestamp=int(time.time()),
                    order_id="OID2",
                    trade_type=TradeType.BUY.name,
                    order_type=OrderType.LIMIT.name,
                    price=Decimal(50000),
                    amount=Decimal(0.1),
                    leverage=1,
                    trade_fee=AddedToCostTradeFee().to_json(),
                    exchange_trade_id="EOID2",
                    position=PositionAction.NIL.value
                )
                session.add(trade_fill_record)

                order_record = Order(
                    id="OID2",
                    config_file_path=self.config_file_path,
                    strategy=self.strategy_name,
                    market="specific_market",
                    symbol="BTC-USDT",
                    base_asset="BTC",
                    quote_asset="USDT",
                    creation_timestamp=int(time.time()),
                    order_type=OrderType.LIMIT.name,
                    amount=Decimal(0.1),
                    leverage=1,
                    price=Decimal(50000),
                    position=PositionAction.NIL.value,
                    last_status="CREATED",
                    last_update_timestamp=int(time.time()),
                    exchange_order_id="EOID2"
                )
                session.add(order_record)

        # Create a new mock market
        new_market = MagicMock()
        new_market.name = "specific_market"
        new_market.display_name = "specific_market"
        new_market.trading_pairs = ["BTC-USDT"]
        new_market.tracking_states = {}  # Empty dict is JSON serializable
        new_market.add_trade_fills_from_market_recorder = MagicMock()
        new_market.add_exchange_order_ids_from_market_recorder = MagicMock()
        new_market.add_listener = MagicMock()

        # Add the new market
        recorder.add_market(new_market)

        # Verify the market was added and data loading methods were called
        self.assertIn(new_market, recorder._markets)
        new_market.add_trade_fills_from_market_recorder.assert_called_once()
        new_market.add_exchange_order_ids_from_market_recorder.assert_called_once()

        # Verify the trade fills call included only data for this specific market
        call_args = new_market.add_trade_fills_from_market_recorder.call_args[0][0]
        # The call should have been made with a set of TradeFillOrderDetails
        self.assertIsInstance(call_args, set)

    def test_remove_market(self):
        """Test removing a market dynamically from the recorder."""
        # Create a second mock market
        second_market = MagicMock()
        second_market.name = "second_market"
        second_market.display_name = "second_market"
        second_market.trading_pairs = ["BTC-USDT"]
        second_market.tracking_states = {}  # Empty dict is JSON serializable
        second_market.add_trade_fills_from_market_recorder = MagicMock()
        second_market.add_exchange_order_ids_from_market_recorder = MagicMock()
        second_market.add_listener = MagicMock()
        second_market.remove_listener = MagicMock()

        recorder = MarketsRecorder(
            sql=self.manager,
            markets=[self, second_market],
            config_file_path=self.config_file_path,
            strategy_name=self.strategy_name,
            market_data_collection=MarketDataCollectionConfigMap(
                market_data_collection_enabled=False,
                market_data_collection_interval=60,
                market_data_collection_depth=20,
            ),
        )

        # Initial state: recorder should have two markets
        self.assertEqual(2, len(recorder._markets))
        self.assertIn(self, recorder._markets)
        self.assertIn(second_market, recorder._markets)

        # Remove the second market
        recorder.remove_market(second_market)

        # Verify the market was removed
        self.assertEqual(1, len(recorder._markets))
        self.assertIn(self, recorder._markets)
        self.assertNotIn(second_market, recorder._markets)

        # Verify event listeners were removed (should be called for each event pair)
        expected_calls = len(recorder._event_pairs)
        self.assertEqual(expected_calls, second_market.remove_listener.call_count)

        # Test removing a market that doesn't exist (should not cause error)
        non_existent_market = MagicMock()
        recorder.remove_market(non_existent_market)
        self.assertEqual(1, len(recorder._markets))  # Should still be 1

    def test_add_remove_market_event_listeners(self):
        """Test that event listeners are properly managed when adding/removing markets."""
        recorder = MarketsRecorder(
            sql=self.manager,
            markets=[self],
            config_file_path=self.config_file_path,
            strategy_name=self.strategy_name,
            market_data_collection=MarketDataCollectionConfigMap(
                market_data_collection_enabled=False,
                market_data_collection_interval=60,
                market_data_collection_depth=20,
            ),
        )

        # Create a new mock market with proper listener methods
        new_market = MagicMock()
        new_market.name = "event_test_market"
        new_market.display_name = "event_test_market"
        new_market.trading_pairs = ["BTC-USDT"]
        new_market.tracking_states = {}  # Empty dict is JSON serializable
        new_market.add_trade_fills_from_market_recorder = MagicMock()
        new_market.add_exchange_order_ids_from_market_recorder = MagicMock()
        new_market.add_listener = MagicMock()
        new_market.remove_listener = MagicMock()

        # Add the market
        recorder.add_market(new_market)

        # Verify all event pairs were registered
        expected_event_types = [pair[0] for pair in recorder._event_pairs]
        expected_forwarders = [pair[1] for pair in recorder._event_pairs]

        # Check that add_listener was called for each event pair
        self.assertEqual(len(recorder._event_pairs), new_market.add_listener.call_count)

        # Verify the correct event types and forwarders were registered
        add_listener_calls = new_market.add_listener.call_args_list
        for i, call in enumerate(add_listener_calls):
            event_type, forwarder = call[0]
            self.assertIn(event_type, expected_event_types)
            self.assertIn(forwarder, expected_forwarders)

        # Now remove the market
        recorder.remove_market(new_market)

        # Verify all event pairs were unregistered
        self.assertEqual(len(recorder._event_pairs), new_market.remove_listener.call_count)

        # Verify the correct event types and forwarders were unregistered
        remove_listener_calls = new_market.remove_listener.call_args_list
        for i, call in enumerate(remove_listener_calls):
            event_type, forwarder = call[0]
            self.assertIn(event_type, expected_event_types)
            self.assertIn(forwarder, expected_forwarders)

    def test_add_market_integration_with_event_processing(self):
        """Test that dynamically added markets can process events correctly."""
        recorder = MarketsRecorder(
            sql=self.manager,
            markets=[self],
            config_file_path=self.config_file_path,
            strategy_name=self.strategy_name,
            market_data_collection=MarketDataCollectionConfigMap(
                market_data_collection_enabled=False,
                market_data_collection_interval=60,
                market_data_collection_depth=20,
            ),
        )

        # Create a new mock market
        new_market = MagicMock()
        new_market.name = "integration_test_market"
        new_market.display_name = "integration_test_market"
        new_market.trading_pairs = ["BTC-USDT"]
        new_market.tracking_states = {}  # Empty dict is JSON serializable
        new_market.add_trade_fills_from_market_recorder = MagicMock()
        new_market.add_exchange_order_ids_from_market_recorder = MagicMock()
        new_market.add_listener = MagicMock()
        new_market.remove_listener = MagicMock()

        # Add the market
        recorder.add_market(new_market)

        # Simulate an order creation event on the new market
        create_event = BuyOrderCreatedEvent(
            timestamp=int(time.time()),
            type=OrderType.LIMIT,
            trading_pair="BTC-USDT",
            amount=Decimal(0.1),
            price=Decimal(50000),
            order_id="NEW_MARKET_OID1",
            creation_timestamp=time.time(),
            exchange_order_id="NEW_MARKET_EOID1",
        )

        # Process the event through the recorder
        recorder._did_create_order(MarketEvent.BuyOrderCreated.value, new_market, create_event)

        # Verify the order was recorded in the database
        with self.manager.get_new_session() as session:
            query = session.query(Order).filter(Order.id == "NEW_MARKET_OID1")
            orders = query.all()

        self.assertEqual(1, len(orders))
        self.assertEqual("integration_test_market", orders[0].market)
        self.assertEqual("BTC-USDT", orders[0].symbol)
        self.assertEqual("NEW_MARKET_OID1", orders[0].id)

    def test_did_update_range_position_add_liquidity(self):
        """Test _did_update_range_position records ADD liquidity event"""
        from hummingbot.core.event.events import RangePositionLiquidityAddedEvent

        recorder = MarketsRecorder(
            sql=self.manager,
            markets=[self],
            config_file_path=self.config_file_path,
            strategy_name=self.strategy_name,
            market_data_collection=MarketDataCollectionConfigMap(
                market_data_collection_enabled=False,
                market_data_collection_interval=60,
                market_data_collection_depth=20,
            ),
        )

        event = RangePositionLiquidityAddedEvent(
            timestamp=int(time.time()),
            order_id="range-SOL-USDC-001",
            exchange_order_id="tx_sig_123",
            trading_pair="SOL-USDC",
            lower_price=Decimal("95.0"),
            upper_price=Decimal("105.0"),
            amount=Decimal("10.0"),
            fee_tier="pool123",
            creation_timestamp=int(time.time()),
            trade_fee=AddedToCostTradeFee(),
            position_address="pos_addr_123",
            base_amount=Decimal("5.0"),
            quote_amount=Decimal("500.0"),
            mid_price=Decimal("100.0"),
            position_rent=Decimal("0.002"),
        )

        recorder._did_update_range_position(
            MarketEvent.RangePositionLiquidityAdded.value,
            self,
            event
        )

        from hummingbot.model.range_position_update import RangePositionUpdate
        with self.manager.get_new_session() as session:
            query = session.query(RangePositionUpdate)
            records = query.all()

        self.assertEqual(1, len(records))
        record = records[0]
        self.assertEqual("range-SOL-USDC-001", record.hb_id)
        self.assertEqual("tx_sig_123", record.tx_hash)
        self.assertEqual("ADD", record.order_action)
        self.assertEqual("SOL-USDC", record.trading_pair)
        self.assertEqual("pos_addr_123", record.position_address)
        self.assertEqual(95.0, record.lower_price)
        self.assertEqual(105.0, record.upper_price)
        self.assertEqual(100.0, record.mid_price)
        self.assertEqual(5.0, record.base_amount)
        self.assertEqual(500.0, record.quote_amount)
        self.assertEqual(0.002, record.position_rent)

    def test_did_update_range_position_remove_liquidity(self):
        """Test _did_update_range_position records REMOVE liquidity event"""
        from hummingbot.core.event.events import RangePositionLiquidityRemovedEvent

        recorder = MarketsRecorder(
            sql=self.manager,
            markets=[self],
            config_file_path=self.config_file_path,
            strategy_name=self.strategy_name,
            market_data_collection=MarketDataCollectionConfigMap(
                market_data_collection_enabled=False,
                market_data_collection_interval=60,
                market_data_collection_depth=20,
            ),
        )

        event = RangePositionLiquidityRemovedEvent(
            timestamp=int(time.time()),
            order_id="range-SOL-USDC-002",
            exchange_order_id="tx_sig_456",
            trading_pair="SOL-USDC",
            token_id="0",
            creation_timestamp=int(time.time()),
            trade_fee=AddedToCostTradeFee(),
            position_address="pos_addr_456",
            lower_price=Decimal("95.0"),
            upper_price=Decimal("105.0"),
            mid_price=Decimal("102.0"),
            base_amount=Decimal("4.8"),
            quote_amount=Decimal("520.0"),
            base_fee=Decimal("0.05"),
            quote_fee=Decimal("5.0"),
            position_rent_refunded=Decimal("0.002"),
        )

        recorder._did_update_range_position(
            MarketEvent.RangePositionLiquidityRemoved.value,
            self,
            event
        )

        from hummingbot.model.range_position_update import RangePositionUpdate
        with self.manager.get_new_session() as session:
            query = session.query(RangePositionUpdate)
            records = query.all()

        self.assertEqual(1, len(records))
        record = records[0]
        self.assertEqual("range-SOL-USDC-002", record.hb_id)
        self.assertEqual("tx_sig_456", record.tx_hash)
        self.assertEqual("REMOVE", record.order_action)
        self.assertEqual("pos_addr_456", record.position_address)
        self.assertEqual(4.8, record.base_amount)
        self.assertEqual(520.0, record.quote_amount)
        self.assertEqual(0.05, record.base_fee)
        self.assertEqual(5.0, record.quote_fee)
        self.assertEqual(0.002, record.position_rent_refunded)
