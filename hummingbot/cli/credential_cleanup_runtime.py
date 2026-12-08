"""Cleanup adapter over TradingCore/ConnectorManager/tracker/recorder; no strategy loop."""
import asyncio
import time
from decimal import Decimal

from aiohttp import ClientError

from hummingbot.cli.credential_disconnect import DISCONNECT_RETRYABLE_CODES, disconnect_error_code
from hummingbot.connector.credential_adapters import CredentialAdapterError, exchange_dependency_error
from hummingbot.connector.okx_order_status import OKXFillHistoryIncomplete, OKXOrderNotFoundError
from hummingbot.core.cleanup_authority import CleanupOrderScope, cleanup_order_scope
from hummingbot.core.data_type.common import OrderType, PositionAction, PositionMode
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.order_submission_guard import SubmissionBlocked
from hummingbot.core.utils.read_retry import retry_after

CLEANUP_CONFIG = "credentials_cleanup"


class CleanupExchangeRuntime:
    def __init__(self, host, store):
        self.host, self.store, self.owner = host, store, host.owner
        self.core = host.hb.trading_core
        self.initialized = False
        self.orders = {}
        self.operation = None

    async def prepare(self, operation):
        self.operation = operation
        if not await self.host.stop_core():
            raise CredentialAdapterError("cleanup_runtime_stop_incomplete", status=409)
        await self.host.detach_credential_readers()
        snapshot = await asyncio.to_thread(self.store.disconnect_snapshot, operation["id"], self.owner.owner_uuid, self.owner.generation)
        if snapshot is None:
            raise CredentialAdapterError("owner_unavailable", status=503)
        recovery = snapshot["state"]["recovery_state"] or {}
        if ((recovery.get("runtime_active") or recovery.get("shutdown_incomplete")) and not operation.get("checkpoint_frozen")):
            raise CredentialAdapterError("cleanup_checkpoint_unavailable", status=409)

        def freeze(state):
            active = state.get("credential_operation") or {}
            if active.get("id") != operation["id"]:
                raise CredentialAdapterError("owner_unavailable", status=503)
            state["credential_operation"] = {**active, "checkpoint_frozen": True}
        self.owner._mutate_recovery(freeze, expected_version=snapshot["state"]["control_version"])
        versions = await self.host.managed_credentials.reload_cleanup(operation)
        pairs = {name: set() for name in versions}
        for row in snapshot["positions"]:
            if row["connector_name"] not in pairs:
                raise CredentialAdapterError("cleanup_perpetual_credentials_required", status=409)
            pairs[row["connector_name"]].add(row["trading_pair"])
        for row in snapshot["orders"]:
            if row["market"] not in pairs:
                raise CredentialAdapterError("cleanup_credentials_missing", status=409)
            pairs[row["market"]].add(row["symbol"])
        self.owner.allow_new_orders = False
        self.owner.config_file_path = CLEANUP_CONFIG
        self.owner.cleanup_operation_id = operation["id"]
        self.owner.cleanup_versions = versions.copy()
        self.owner.listing_bootstrap = self.owner.spot_outflow = None
        self.owner.volatility_checkpoints = None
        self.owner.mm_quote_check = None
        # Cleanup uses connectors/recorder directly, without a strategy. Keep
        # its configuration identity for recorder attribution and status, but
        # do not send a synthetic strategy name through strategy discovery.
        self.core.strategy_name = None
        self.core.strategy_file_name = CLEANUP_CONFIG
        await self.core.initialize_markets([(name, sorted(values)) for name, values in pairs.items()])
        self.core.markets_recorder.cleanup_operation_id = operation["id"]
        self.owner.connectors = self.core.connector_manager.connectors
        if not await self.core.start_clock():
            raise CredentialAdapterError("cleanup_runtime_unavailable", status=503)
        self.initialized = True
        deadline = time.monotonic() + 20
        while not all(connector.trading_pair_symbol_map_ready() and all(pair in connector.trading_rules for pair in pairs[name])
                      for name, connector in self.core.connector_manager.connectors.items()):
            if time.monotonic() >= deadline:
                raise CredentialAdapterError("cleanup_metadata_unavailable", status=503)
            self.owner.check_owner()
            await asyncio.sleep(.1)
        perpetual = self.core.connector_manager.connectors.get("okx_perpetual")
        if perpetual is not None:
            mode = await asyncio.wait_for(perpetual._fetch_account_position_mode(), 10)
            if mode != PositionMode.HEDGE:
                raise CredentialAdapterError("unsupported_cleanup_mode")
            perpetual._perpetual_trading.set_position_mode(mode)  # Local sync after read; no exchange setting mutation.
        # Restore after metadata/clock setup, preventing start_clock's generic
        # dangling-order cancellation from running before symbol discovery.
        known = {row["id"]: row for row in snapshot["orders"]}
        recovered = set()
        for state in snapshot["tracking_states"]:
            connector = self.core.connector_manager.connectors.get(state["market"])
            if connector is None:
                continue
            states = {identity: data for identity, data in state["saved_state"].items()
                      if identity in known and known[identity]["market"] == state["market"]
                      and known[identity]["config_file_path"] == state["config_file_path"]}
            restored = self.restore_orders(connector, states, known)
            for identity, order in restored.items():
                if order is not None:
                    self.orders[identity] = connector, order
                    recovered.add(identity)
        if set(known) != recovered:
            raise CredentialAdapterError("cleanup_order_tracking_missing", status=409)

    @staticmethod
    def restore_orders(connector, states, known):
        restored = {}
        for identity, data in states.items():
            row = known[identity]
            if data.get("trading_pair") != row["symbol"] or Decimal(data["amount"]) != row["amount"]:
                raise CredentialAdapterError("cleanup_order_tracking_missing", status=409)
            # The durable pending flag takes precedence over a tracker state
            # saved after a lost create ACK. Read back that same order, retaining
            # its native identity and fills if they were already observed.
            if row["creation_pending"]:
                data = {**data, "last_state": str(OrderState.PENDING_CREATE.value)}
            elif native_id := row.get("exchange_order_id"):
                if data.get("exchange_order_id") not in (None, "", native_id):
                    raise CredentialAdapterError("cleanup_order_tracking_missing", status=409)
                data = {**data, "exchange_order_id": native_id}
            restored[identity] = data
        connector.restore_tracking_states(restored)
        tracker = getattr(connector, "_order_tracker", None)
        available = tracker.all_fillable_orders if tracker is not None else connector.in_flight_orders
        orders = {identity: available.get(identity) for identity in states}
        if connector.name == 'okx':
            for identity, order in orders.items():
                row = known[identity]
                native_id = row.get('exchange_order_id')
                if order is not None and not row['creation_pending'] and native_id:
                    order._cleanup_history_exchange_id = native_id
        return orders

    @staticmethod
    async def _read_open_orders_together(reads):
        results = await asyncio.gather(*reads, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException) and not isinstance(result, Exception):
                raise result
        errors = [result for result in results if isinstance(result, Exception)]
        if errors:
            # A transient failure on one market must not hide a blocker that
            # requires operator action on the other.
            blocker = next((error for error in errors if disconnect_error_code(error) not in DISCONNECT_RETRYABLE_CODES), None)
            raise blocker or max(errors, key=retry_after)
        return results

    async def cancel_orders(self):
        async def read_open_orders(connector):
            rows = await self.owner._open_orders(connector)
            for row in rows:
                if not isinstance(row, dict) or any(not isinstance(value, str) or not value or value.strip() != value
                                                    for value in (row.get("instId"), row.get("ordId"))):
                    raise SubmissionBlocked("Open-order reconciliation row lacks a valid instrument or order ID.")
                instrument_type = row.get("instType")
                if instrument_type is not None and (not isinstance(instrument_type, str)
                                                    or (instrument_type == "SWAP") != row["instId"].endswith("-SWAP")):
                    raise CredentialAdapterError("cleanup_order_identity_mismatch", status=409)
            return rows

        async def inspect_and_cancel(connector):
            try:
                remote = await read_open_orders(connector)
            except TimeoutError:
                # The timeout leaves a proof gap, but locally tracked orders
                # can still be cancelled through the normal owner gate.
                await connector.cancel_all(5, ignore_fill_total=True)
                raise
            unknown = False
            for item in remote:
                instrument = item["instId"]
                market = "okx_perpetual" if instrument.endswith("-SWAP") else "okx"
                identity = item.get("clOrdId") or ""
                if market == connector.name and identity not in self.orders and identity.startswith(connector.client_order_id_prefix):
                    unknown = True
            await connector.cancel_all(5, ignore_fill_total=True)
            return unknown

        connectors = tuple(self.core.connector_manager.connectors.values())
        inspections = await self._read_open_orders_together(inspect_and_cancel(connector) for connector in connectors)
        unknown = any(inspections)
        deadline = time.monotonic() + 15
        pending = list(self.orders.values())
        settled_early = []
        while pending:
            # Read every recovered order once, including terminal WS/tracker
            # entries. Only unfinished orders need repeated intermediate polls;
            # keep all identities for remote-order checks.
            await self._refresh_order_batch(pending, deadline)
            # Fill totals can reach the order size before the venue status
            # changes. Keep readback pending until the tracker is terminal.
            unfinished = [(connector, order) for connector, order in pending if order.is_open]
            if not unfinished:
                break
            settled_early.extend((connector, order) for connector, order in pending if not order.is_open)
            pending = unfinished
            if time.monotonic() >= deadline:
                raise CredentialAdapterError("cleanup_orders_pending", status=503)
            await asyncio.sleep(.2)
        # Fills can lag a terminal status. Preserve the old loop's last-pass
        # reconciliation of early terminal orders without rereading them on
        # every intermediate poll of an unrelated slow order.
        await self._refresh_order_batch(settled_early, deadline)
        if any(order.is_open for _, order in settled_early):
            raise CredentialAdapterError("cleanup_orders_pending", status=503)
        native_ids = {(connector.name, order.trading_pair, native_id) for connector, order in self.orders.values()
                      if (native_id := getattr(order, "exchange_order_id", None))}
        untracked_native_ids = set()
        open_orders_by_connector = await self._read_open_orders_together(read_open_orders(connector) for connector in connectors)
        for connector, open_orders in zip(connectors, open_orders_by_connector):
            for item in open_orders:
                instrument, identity = item["instId"], item.get("clOrdId") or ""
                market = "okx_perpetual" if instrument.endswith("-SWAP") else "okx"
                if market != connector.name:
                    continue
                native_id = item["ordId"]
                key = market, instrument.removesuffix("-SWAP"), native_id
                if identity in self.orders or identity.startswith(connector.client_order_id_prefix) or key in native_ids:
                    unknown = True
                else:
                    untracked_native_ids.add(key)
        if untracked_native_ids and not unknown:
            # Retry restores unresolved orders only. An open venue row can
            # still contradict a terminal order saved by a previous attempt.
            unknown = await asyncio.to_thread(self.store.disconnect_matches_native_orders, self.owner.cleanup_operation_id,
                                              self.owner.owner_uuid, self.owner.generation, untracked_native_ids)
            if unknown is None:
                raise CredentialAdapterError("owner_unavailable", status=503)
        self.core.trade_fill_db.assert_persistence_healthy()
        if unknown:
            raise CredentialAdapterError("cleanup_unknown_orders", status=409)

    async def _refresh_order_batch(self, orders, deadline):
        pending = iter(orders)
        retryable_error = action_required_error = None

        async def refresh():
            nonlocal retryable_error, action_required_error
            for connector, order in pending:
                try:
                    await self._refresh_order(connector, order, deadline)
                except (OSError, ClientError, CredentialAdapterError) as error:
                    # Preserve successful proofs from this pass even when a
                    # different order needs another readback on Retry.
                    if disconnect_error_code(error) in DISCONNECT_RETRYABLE_CODES:
                        if retryable_error is None or retry_after(error) > retry_after(retryable_error):
                            retryable_error = error
                    elif action_required_error is None:
                        action_required_error = error

        workers = [asyncio.create_task(refresh()) for _ in range(min(3, len(orders)))]
        try:
            await asyncio.gather(*workers)
        finally:
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
        error = action_required_error or retryable_error
        if isinstance(error, OKXOrderNotFoundError):
            # Absence after an ambiguous create is inconclusive.
            raise CredentialAdapterError('cleanup_orders_pending', status=503) from None
        if error is not None:
            raise error

    async def _refresh_order(self, connector, order, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CredentialAdapterError("cleanup_orders_pending", status=503)
        try:
            await asyncio.wait_for(self.owner._refresh_orders(connector, [order]), min(10, remaining))
        except OKXFillHistoryIncomplete:
            raise CredentialAdapterError("cleanup_orders_pending", status=503) from None
        except asyncio.TimeoutError:
            # A status/fill dependency timeout is not an unexplained cleanup
            # failure. Preserve tracking and let the existing retry fence wait.
            raise CredentialAdapterError("cleanup_orders_pending", status=503) from None

    async def positions(self):
        connectors = self.core.connector_manager.connectors
        connector = connectors.get("okx_perpetual") or connectors.get("okx")
        if connector is None:
            raise CredentialAdapterError("cleanup_credentials_missing", status=409)
        adapter = self.host.managed_credentials.source.adapters.get("okx", connector.name)
        return await adapter.cleanup_positions(connector)

    async def close_position(self, position, operation):
        connector = self.core.connector_manager.connectors.get("okx_perpetual")
        if connector is None:
            raise CredentialAdapterError("cleanup_perpetual_credentials_required", status=409)
        pair, amount = position["trading_pair"], Decimal(position["amount"])
        rule = connector.trading_rules.get(pair)
        quantized = connector.quantize_order_amount(trading_pair=pair, amount=amount)
        if not amount.is_finite() or amount <= 0 or rule is None or quantized != amount or amount < rule.min_order_size:
            raise CredentialAdapterError("cleanup_uncloseable_residual", status=409)
        try:
            # Reuse the native connector's registered ticker endpoint/bucket.
            # A made-up path has no rate limit and fails before transport.
            ticker = await asyncio.wait_for(connector._api_get(path_url="/api/v5/market/tickers", params={"instType": "SWAP"}), 10)
            rows = [row for row in ticker["data"] if row.get("instId") == pair + "-SWAP"]
            if str(ticker.get("code")) != "0" or len(rows) != 1:
                raise ValueError
            price = Decimal(rows[0]["last"])
            if not price.is_finite() or price <= 0 or price * amount < rule.min_notional_size:
                raise ValueError
        except Exception as error:
            raise exchange_dependency_error(error, code="cleanup_price_unavailable") from None
        row = self.owner.check_owner()
        scope = CleanupOrderScope(operation["id"], row["control_version"], self.owner.generation, position["id"], pair,
                                  "LONG" if position["side"] == "BUY" else "SHORT", amount, operation["affected_versions"]["okx_perpetual"],
                                  int(row["database_now"] * 1000) + 5000)
        with cleanup_order_scope(scope):
            place = connector.sell if position["side"] == "BUY" else connector.buy
            identity = place(trading_pair=pair, amount=amount, order_type=OrderType.MARKET, price=price, position_action=PositionAction.CLOSE)
        deadline = time.monotonic() + 20
        order = None
        while order is None:
            tracker = getattr(connector, "_order_tracker", None)
            order = tracker.fetch_order(client_order_id=identity) if tracker is not None else connector.in_flight_orders.get(identity)
            if time.monotonic() >= deadline:
                raise CredentialAdapterError("cleanup_orders_pending", status=503)
            await asyncio.sleep(.01)
        self.orders[identity] = connector, order
        while True:
            try:
                await self._refresh_order(connector, order, deadline)
            except OKXOrderNotFoundError:
                # A newly submitted close can fill on WS before its REST row
                # becomes visible. Absence is not terminal proof: keep reading
                # this identity within the original budget, never place again.
                if time.monotonic() >= deadline:
                    raise CredentialAdapterError("cleanup_orders_pending", status=503) from None
                await asyncio.sleep(.1)
                continue
            if not order.is_open:
                break
            if time.monotonic() >= deadline:
                raise CredentialAdapterError("cleanup_orders_pending", status=503)
            await asyncio.sleep(.1)
        self.core.trade_fill_db.assert_persistence_healthy()
        if order.executed_amount_base != amount:
            raise CredentialAdapterError("cleanup_orders_pending", status=503)

    async def shutdown(self):
        if not await self.host.stop_core():
            raise CredentialAdapterError("cleanup_runtime_stop_incomplete", status=409)
        self.core.before_position_checkpoint = self.core.after_order_cancellation = None
        self.orders.clear()
        self.owner.connectors = {}
        self.owner.listing_bootstrap = self.owner.spot_outflow = None
        self.owner.volatility_checkpoints = None
        self.owner.cleanup_operation_id = None
        self.owner.cleanup_versions = {}
        self.owner.cleanup_intents.clear()
        self.initialized = False

    async def detach(self, connector):
        await self.host.detach_credential_readers()
        self.host.managed_credentials.detach_selected(connector)
