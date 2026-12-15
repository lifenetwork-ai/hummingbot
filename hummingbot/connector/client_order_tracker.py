import asyncio
import logging
import math
from collections import defaultdict
from copy import copy
from decimal import Decimal
from itertools import chain
from typing import TYPE_CHECKING, Callable, Dict, NamedTuple, Optional, Union
from weakref import WeakValueDictionary

from cachetools import TTLCache

from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, OrderUpdate, TradeUpdate
from hummingbot.core.data_type.trade_fee import TradeFeeBase
from hummingbot.core.engine_diagnostics import observe_spot_quote_open, trace_runtime
from hummingbot.core.event.events import (
    BuyOrderCompletedEvent,
    BuyOrderCreatedEvent,
    MarketEvent,
    MarketOrderFailureEvent,
    OrderCancelledEvent,
    OrderFilledEvent,
    SellOrderCompletedEvent,
    SellOrderCreatedEvent,
)
from hummingbot.core.utils.async_utils import safe_ensure_future
from hummingbot.logger.logger import HummingbotLogger

if TYPE_CHECKING:
    from hummingbot.connector.connector_base import ConnectorBase

cot_logger = None


class _StagedOrderAcknowledgement(NamedTuple):
    tag: MarketEvent
    event: Union[BuyOrderCreatedEvent, SellOrderCreatedEvent, OrderCancelledEvent]
    tracking_state: dict
    apply: Callable
    publish: Callable


class ClientOrderTracker:

    MAX_CACHE_SIZE = 1000
    CACHED_ORDER_TTL = 30.0  # seconds
    TRADE_FILLS_WAIT_TIMEOUT = 5  # seconds

    @classmethod
    def logger(cls) -> HummingbotLogger:
        global cot_logger
        if cot_logger is None:
            cot_logger = logging.getLogger(__name__)
        return cot_logger

    def __init__(self, connector: "ConnectorBase", lost_order_count_limit: int = 3) -> None:
        """
        Provides utilities for connectors to update in-flight orders and also handle order errors.
        Also it maintains cached orders to allow for additional updates to occur after the original order
        is determined to no longer be active.
        An error constitutes, but is not limited to, the following:
        (1) Order not found on exchange.
        (2) Cannot retrieve exchange_order_id of an order
        (3) Error thrown by exchange when fetching order status
        """
        self._connector: ConnectorBase = connector
        self._lost_order_count_limit = lost_order_count_limit
        self._in_flight_orders: Dict[str, InFlightOrder] = {}
        self._cached_orders: TTLCache = TTLCache(maxsize=self.MAX_CACHE_SIZE, ttl=self.CACHED_ORDER_TTL)
        self._lost_orders: Dict[str, InFlightOrder] = {}
        # Only in-flight event tasks retain the per-order locks.
        self._order_event_locks = WeakValueDictionary()

        self._order_tracking_task: Optional[asyncio.Task] = None
        self._last_poll_timestamp: int = -1
        self._order_not_found_records: Dict[str, int] = defaultdict(lambda: 0)

    @property
    def active_orders(self) -> Dict[str, InFlightOrder]:
        """
        Returns orders that are actively tracked
        """
        return self._in_flight_orders

    def needs_short_status_poll(self) -> bool:
        okx = getattr(self._connector, 'name', None) in ('okx', 'okx_perpetual')
        return any(order.is_open and (getattr(order, '_terminal_proof_pending', False) is True
                   or (okx or getattr(order, '_managed_recovery_order', False) is True)
                   and (order.is_pending_cancel_confirmation or order.client_order_id in self._order_not_found_records))
                   for order in self._in_flight_orders.values())

    @property
    def cached_orders(self) -> Dict[str, InFlightOrder]:
        """
        Returns orders that are no longer actively tracked.
        """
        return {client_order_id: order for client_order_id, order in self._cached_orders.items()}

    @property
    def all_orders(self) -> Dict[str, InFlightOrder]:
        """
        Returns both active and cached order.
        """
        return {**self.active_orders, **self.cached_orders}

    @property
    def all_fillable_orders(self) -> Dict[str, InFlightOrder]:
        """
        Returns all orders that could still be impacted by trades: active orders, cached orders and lost orders
        """
        return {**self.active_orders, **self.cached_orders, **self.lost_orders}

    @property
    def all_fillable_orders_by_exchange_order_id(self) -> Dict[str, InFlightOrder]:
        """
        Same as `all_fillable_orders`, but the orders are mapped by exchange order ID.
        """
        orders_map = {
            order.exchange_order_id: order
            for order in chain(self.active_orders.values(), self.cached_orders.values(), self.lost_orders.values())
        }
        return orders_map

    @property
    def all_updatable_orders(self) -> Dict[str, InFlightOrder]:
        """
        Returns all orders that could receive status updates
        """
        return {**self.active_orders, **self.lost_orders}

    @property
    def all_updatable_orders_by_exchange_order_id(self) -> Dict[str, InFlightOrder]:
        """
        Same as `all_updatable_orders`, but the orders are mapped by exchange order ID.
        """
        orders_map = {
            order.exchange_order_id: order for order in chain(self.active_orders.values(), self.lost_orders.values())
        }
        return orders_map

    @property
    def current_timestamp(self) -> int:
        """
        Returns current timestamp in seconds.
        """
        return self._connector.current_timestamp

    @property
    def lost_orders(self) -> Dict[str, InFlightOrder]:
        """
        Returns a dictionary of all orders marked as failed after not being found more times than the configured limit
        """
        return {client_order_id: order for client_order_id, order in self._lost_orders.items()}

    @property
    def lost_order_count_limit(self) -> int:
        return self._lost_order_count_limit

    @lost_order_count_limit.setter
    def lost_order_count_limit(self, value: int):
        self._lost_order_count_limit = value

    def start_tracking_order(self, order: InFlightOrder):
        if getattr(self._connector, 'name', None) in ('okx', 'okx_perpetual'):
            # OKX allows reuse after settlement. A cached terminal order would
            # otherwise shadow the new ACK in both exact and snapshot lookups.
            self._cached_orders.pop(order.client_order_id, None)
        self._in_flight_orders[order.client_order_id] = order

    def stop_tracking_order(self, client_order_id: str):
        if client_order_id in self._in_flight_orders:
            self._cached_orders[client_order_id] = self._in_flight_orders[client_order_id]
            del self._in_flight_orders[client_order_id]
            if client_order_id in self._order_not_found_records:
                del self._order_not_found_records[client_order_id]

    def restore_tracking_states(self, tracking_states: Dict[str, any]):
        """
        Restore in-flight orders from saved tracking states.
        :param tracking_states: a dictionary associating order ids with the serialized order (JSON format).
        """
        for serialized_order in tracking_states.values():
            order = self._restore_order_from_json(serialized_order=serialized_order)
            if order.is_open:
                if order.order_fills:
                    order._restored_fill_receipts_pending = True
                self.start_tracking_order(order)
            elif order.is_failure:
                # If the order is marked as failed but is still in the tracking states, it was a lost order
                self._lost_orders[order.client_order_id] = order

    def fetch_tracked_order(self, client_order_id: str) -> Optional[InFlightOrder]:
        return self._in_flight_orders.get(client_order_id, None)

    def fetch_cached_order(self, client_order_id: str) -> Optional[InFlightOrder]:
        return self._cached_orders.get(client_order_id, None)

    def restore_terminal_checkpoint_order(self, order: InFlightOrder) -> None:
        """Make the executor's retained order visible to native proof updates."""
        identity = order.client_order_id
        current = self._in_flight_orders.get(identity) or self._cached_orders.get(identity)
        if current is order:
            return
        if (current is not None or identity in self._lost_orders
                or order.current_state not in (OrderState.CANCELED, OrderState.FILLED, OrderState.FAILED)):
            raise ValueError("Terminal checkpoint order conflicts with native tracking")
        self._cached_orders[identity] = order

    def fetch_order(
        self, client_order_id: Optional[str] = None, exchange_order_id: Optional[str] = None
    ) -> Optional[InFlightOrder]:
        # Match the snapshot's precedence without building it for an exact ID.
        found_order = self._cached_orders.get(client_order_id, self._in_flight_orders.get(client_order_id))
        if found_order is None and exchange_order_id is not None:
            return next(
                (order for order in self.all_orders.values() if order.exchange_order_id == exchange_order_id), None
            )
        return found_order

    def fetch_lost_order(
        self, client_order_id: Optional[str] = None, exchange_order_id: Optional[str] = None
    ) -> Optional[InFlightOrder]:
        found_order = None

        if client_order_id in self._lost_orders:
            found_order = self._lost_orders[client_order_id]
        elif exchange_order_id is not None:
            found_order = next(
                (order for order in self._lost_orders.values() if order.exchange_order_id == exchange_order_id),
                None)

        return found_order

    def process_order_update(self, order_update: OrderUpdate, *, cleanup_history_checked=False):
        identity = order_update.client_order_id
        # The OKX response was correlated before scheduling. A replacement
        # may reuse its client ID before the coroutine gets an event-loop turn.
        expected_order = (self.fetch_fillable_order(identity)
                          if getattr(self._connector, 'name', None) in ('okx', 'okx_perpetual') else None)
        if (identity in self._order_not_found_records
                and order_update.new_state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED)):
            order = self._in_flight_orders.get(identity)
            exchange_id = order_update.exchange_order_id
            if (order is not None and order.trading_pair == order_update.trading_pair and exchange_id
                    and order.exchange_order_id in (None, exchange_id)):
                # Record the positive read before the next poll can count another absence.
                self._order_not_found_records.pop(identity, None)
        return safe_ensure_future(self._process_order_update(
            order_update, cleanup_history_checked=cleanup_history_checked, expected_order=expected_order))

    def process_trade_update(self, trade_update: TradeUpdate):
        client_order_id: str = trade_update.client_order_id
        tracked_order: Optional[InFlightOrder] = self.fetch_fillable_order(client_order_id)

        if tracked_order:
            if getattr(self._connector, 'name', None) in ('okx', 'okx_perpetual'):
                self._check_observed_fills(None, tracked_order, (trade_update,))
                if (trade_update.trade_id not in tracked_order.order_fills
                        and trade_update.fill_base_amount.is_finite()
                        and tracked_order.executed_amount_base + trade_update.fill_base_amount > tracked_order.amount):
                    self.logger().warning("Ignoring fill that exceeds the recorded size of order %s.", client_order_id)
                    return
            previous_executed_amount_base: Decimal = tracked_order.executed_amount_base
            updated: bool = tracked_order.update_with_trade_update(trade_update)
            if updated:
                self._trigger_order_fills(
                    tracked_order=tracked_order,
                    prev_executed_amount_base=previous_executed_amount_base,
                    fill_amount=trade_update.fill_base_amount,
                    fill_price=trade_update.fill_price,
                    fill_fee=trade_update.fee,
                    trade_id=trade_update.trade_id,
                    exchange_order_id=trade_update.exchange_order_id,
                    fill_timestamp=trade_update.fill_timestamp,
                )

    def _raise_fill_conflict(self, recorder):
        from hummingbot.core.order_submission_guard import SubmissionBlocked
        if recorder is None:
            raise ValueError('Duplicate fill identity has conflicting economic values.')
        with recorder.native_order_activity() as owner:
            owner.require_recovery('recovery_fill_conflict', component=self._connector.name)
        raise SubmissionBlocked('recovery_fill_conflict')

    def _check_observed_fills(self, recorder, order, updates):
        """Check signed receipts even if the final status read failed before publication."""
        evidence = getattr(order, '_recovery_evidence', None)
        if evidence is None or not evidence.trades:
            return
        from hummingbot.core.okx_fill_proof import FillProofError
        try:
            evidence.check_incoming(order, updates)
        except FillProofError:
            self._raise_fill_conflict(recorder)

    async def apply_trade_updates(self, order, updates, *, missing_cleanup_receipts=None):
        """Validate a complete OKX read before writing. False keeps the history cursor for retry."""
        if not updates:
            return True

        from hummingbot.connector.markets_recorder import MarketsRecorder
        from hummingbot.connector.okx_order_status import FILL_PAGE_SIZE, valid_fill_price

        if self.fetch_fillable_order(order.client_order_id) is not order:
            return False
        recorder = MarketsRecorder.service_recorder_for(self._connector)
        # Check conflicts before any fallback to single writes, including on restored orders.
        seen = {}
        complete = True
        for update in updates:
            if update.client_order_id != order.client_order_id or update.exchange_order_id != order.exchange_order_id:
                complete = False
                continue
            previous = order.order_fills.get(update.trade_id) or seen.get(update.trade_id)
            if previous is not None and not previous.same_economics(update):
                self._raise_fill_conflict(recorder)
            seen.setdefault(update.trade_id, update)
        self._check_observed_fills(recorder, order, seen.values())
        verified = [update for update in seen.values() if valid_fill_price(order, update.fill_price)]
        if len(verified) != len(seen):
            complete = False
            self.logger().warning("Ignored OKX execution outside the limit for %s.", order.client_order_id)
            if missing_cleanup_receipts is not None:
                raise ValueError("Cleanup fill exceeds its order limit.")
        # Readback can aggregate several REST pages. Bound each turn on the shared writer.
        for offset in range(0, len(verified), FILL_PAGE_SIZE):
            page = verified[offset:offset + FILL_PAGE_SIZE]
            if (recorder is not None and recorder.cleanup_operation_id is None and len(page) > 1
                    and await self._apply_recorded_page(recorder, order, page)):
                continue
            for update in page:
                if self.fetch_fillable_order(order.client_order_id) is not order:
                    return False
                if missing_cleanup_receipts is not None and update.trade_id in missing_cleanup_receipts:
                    await self.apply_trade_update(update, restore_cleanup_receipt=True)
                    missing_cleanup_receipts.discard(update.trade_id)
                else:
                    await self.apply_trade_update(update)
        return complete and seen.keys() <= order.order_fills.keys()

    async def _apply_recorded_page(self, recorder, order, page):
        identity = order.client_order_id
        with recorder.native_order_activity() as owner:
            async with self._order_event_lock(identity):
                if self.fetch_fillable_order(identity) is not order:
                    return True  # A stale GET must not write against a reused client ID.
                if getattr(order, '_restored_fill_receipts_pending', False):
                    if not await recorder.restored_fills_are_durable(self._connector, order):
                        return False
                    order._restored_fill_receipts_pending = False
                fresh = self._new_page_fills(recorder, order, page)
                if not fresh:
                    return fresh is not None
                async with recorder.native_order_lock(self._connector, owner, operation='fill'):
                    # Recovery may have persisted fills while we waited for the writer.
                    if self.fetch_fillable_order(identity) is not order:
                        return True
                    fresh = self._new_page_fills(recorder, order, page)
                    if fresh:
                        await self.persist_proved_trades(recorder, order, fresh)
                    return fresh is not None

    def _new_page_fills(self, recorder, order, page):
        """Recheck an already deduplicated page after waiting for the order or writer lock."""
        if not order.exchange_order_id:
            return None
        fresh = []
        amount = order.executed_amount_base
        for update in page:
            if update.exchange_order_id != order.exchange_order_id:
                return None
            previous = order.order_fills.get(update.trade_id)
            if previous is not None:
                if previous.exchange_order_id != update.exchange_order_id or not previous.same_economics(update):
                    self._raise_fill_conflict(recorder)
                continue
            if not update.fill_base_amount.is_finite() or update.fill_base_amount <= 0:
                return None
            amount += update.fill_base_amount
            if amount > order.amount:
                return None
            fresh.append(update)
        return fresh

    async def apply_trade_update(self, update: TradeUpdate, *, restore_cleanup_receipt=False):
        from hummingbot.connector.markets_recorder import MarketsRecorder
        from hummingbot.core.order_submission_guard import SubmissionBlocked
        order = self.fetch_fillable_order(update.client_order_id)
        if order is None:
            return
        if (getattr(self._connector, 'name', None) in ('okx', 'okx_perpetual')
                and (not order.exchange_order_id or order.exchange_order_id != update.exchange_order_id)):
            return
        recorder = MarketsRecorder.service_recorder_for(self._connector)
        self._check_observed_fills(recorder, order, (update,))
        if recorder is None:
            if getattr(order, '_sqlite_fill_receipts_pending', False):
                previous = order.order_fills.get(update.trade_id)
                if previous is not None and previous.exchange_order_id == update.exchange_order_id:
                    if not previous.same_economics(update):
                        raise ValueError('Duplicate fill identity has conflicting economic values.')
                    sqlite = MarketsRecorder.sqlite_recorder_for(self._connector)
                    if sqlite is not None:
                        evt = self._filled_event(order, update.fill_base_amount, update.fill_price, update.fee,
                                                 update.trade_id, update.exchange_order_id, update.fill_timestamp)
                        sqlite._did_fill_order(MarketEvent.OrderFilled.value, self._connector,
                                               evt._replace(timestamp=update.fill_timestamp))
            self.process_trade_update(update)
            return
        with recorder.native_order_activity() as owner:
            async with self._order_event_lock(update.client_order_id):
                if self.fetch_fillable_order(update.client_order_id) is not order:
                    return
                previous = order.order_fills.get(update.trade_id)
                if previous is not None:
                    if previous.exchange_order_id != update.exchange_order_id:
                        return
                    # WS and REST can report different timestamps for the same
                    # execution. Conflicting economic values need reconciliation.
                    if not previous.same_economics(update):
                        owner.require_recovery('recovery_fill_conflict', component=self._connector.name)
                        raise SubmissionBlocked('recovery_fill_conflict')
                    restored = getattr(order, '_restored_fill_receipts_pending', False)
                    if restored and await recorder.restored_fills_are_durable(self._connector, order):
                        order._restored_fill_receipts_pending = restored = False
                    if ((restored or restore_cleanup_receipt and recorder.cleanup_operation_id is not None)
                            and order.exchange_order_id == update.exchange_order_id):
                        async with recorder.native_order_lock(self._connector, owner, operation='fill'):
                            await self.persist_proved_trade(recorder, order, update)
                    return
                async with recorder.native_order_lock(self._connector, owner, operation='fill'):
                    if self.fetch_fillable_order(update.client_order_id) is order:
                        await self._apply_recorded_trade_update(recorder, update)

    def fetch_fillable_order(self, identity: str) -> Optional[InFlightOrder]:
        # Same precedence as all_fillable_orders, without copying the three trackers.
        return self._lost_orders.get(identity) or self.fetch_order(client_order_id=identity)

    def fetch_updatable_order(self, identity: str) -> Optional[InFlightOrder]:
        return self._lost_orders.get(identity) or self._in_flight_orders.get(identity)

    def _order_event_lock(self, identity):
        lock = self._order_event_locks.get(identity)
        if lock is None:
            lock = self._order_event_locks[identity] = asyncio.Lock()
        return lock

    async def _apply_recorded_trade_update(self, recorder, update):
        order = self.fetch_fillable_order(update.client_order_id)
        if order is None or update.trade_id in order.order_fills:
            return False
        # A fill can wait on the recorder lock while its client ID is reused.
        if (order.exchange_order_id and update.exchange_order_id
                and order.exchange_order_id != update.exchange_order_id):
            return False
        self._check_observed_fills(recorder, order, (update,))
        # Stage a copy without changing execution totals or notifying live
        # waiters until the matching fill and tracker checkpoint commit.
        staged = copy(order)
        staged.order_fills = dict(order.order_fills)
        staged.completely_filled_event = asyncio.Event()
        if not staged.update_with_trade_update(update):
            return False
        if staged.executed_amount_base <= order.executed_amount_base:
            return False
        if staged.executed_amount_base > order.amount:
            self.logger().warning("Ignoring fill that exceeds the recorded size of order %s.", order.client_order_id)
            return False
        evt = self._filled_event(order, update.fill_base_amount, update.fill_price, update.fee,
                                 update.trade_id, update.exchange_order_id, update.fill_timestamp)
        tracking = dict(self._connector.tracking_states)
        if order.client_order_id in tracking:
            tracking[order.client_order_id] = staged.to_json()
        committed, cancelled = await recorder.persist_fill(self._connector, evt, tracking)
        order.update_with_trade_update(update)
        self._publish_recorded_trade(recorder, order, evt, committed)
        if cancelled is not None:
            raise cancelled
        return True

    def _publish_recorded_trade(self, recorder, order, evt, committed):
        self.logger().info(
            f"The {order.trade_type.name.upper()} order {order.client_order_id} "
            f"amounting to {order.executed_amount_base}/{order.amount} {order.base_asset} "
            f"has been filled at {evt.price} {order.quote_asset}."
        )
        recorder.finish_recorded_fill(self._connector, evt, committed)
        recorder.publish_recorded_order_event(self._connector, MarketEvent.OrderFilled, evt)

    def _proof_target(self, order):
        native = self.fetch_fillable_order(order.client_order_id)
        if native is not None and native is not order:
            # Restoration can reconstruct the very same venue order. The
            # client ID alone (especially before a new ACK) is insufficient.
            if (not order.exchange_order_id or native.exchange_order_id != order.exchange_order_id
                    or native.trading_pair != order.trading_pair or native.trade_type != order.trade_type
                    or native.order_type != order.order_type or native.position != order.position
                    or native.price != order.price or native.amount != order.amount
                    or native.creation_timestamp != order.creation_timestamp):
                raise IOError("Order was replaced during fill verification")
        return native

    async def persist_proved_trade(self, recorder, order, update):
        """Record complete venue evidence while the caller holds the recorder lock."""
        native = self._proof_target(order)
        self._check_observed_fills(recorder, native or order, (update,))
        if await self._apply_recorded_trade_update(recorder, update):
            return
        # A retired order may lack a live tracker entry, or its existing local
        # fill may still need a durable receipt. The recorder verifies deduplication.
        evt = self._filled_event(order, update.fill_base_amount, update.fill_price, update.fee,
                                 update.trade_id, update.exchange_order_id, update.fill_timestamp)
        evt = evt._replace(timestamp=update.fill_timestamp)
        committed, cancelled = await recorder.persist_fill(self._connector, evt, dict(self._connector.tracking_states))
        recorder.finish_recorded_fill(self._connector, evt, committed)
        if cancelled is not None:
            raise cancelled

    async def persist_proved_trades(self, recorder, order, updates):
        """Commit one order's verified fills together before publishing any of them."""
        if not updates:
            return
        if len(updates) == 1:
            await self.persist_proved_trade(recorder, order, updates[0])
            return

        native = self._proof_target(order)
        self._check_observed_fills(recorder, native or order, updates)
        staged = None
        if native is not None:
            staged = copy(native)
            staged.order_fills = dict(native.order_fills)
            staged.completely_filled_event = asyncio.Event()
        events, publish = [], []
        for update in updates:
            applied = False
            if staged is not None:
                previous_amount = staged.executed_amount_base
                applied = staged.update_with_trade_update(update) and staged.executed_amount_base > previous_amount
            evt = self._filled_event(native if applied else order, update.fill_base_amount, update.fill_price, update.fee,
                                     update.trade_id, update.exchange_order_id, update.fill_timestamp)
            events.append(evt if applied else evt._replace(timestamp=update.fill_timestamp))
            publish.append(applied)
        tracking = dict(self._connector.tracking_states)
        if staged is not None and order.client_order_id in tracking:
            tracking[order.client_order_id] = staged.to_json()

        committed, cancelled = await recorder.persist_fill_batch(self._connector, events, tracking)
        for update, evt, recorded, applied in zip(updates, events, committed, publish):
            if native is not None:
                native.update_with_trade_update(update)
            if applied:
                self._publish_recorded_trade(recorder, native, evt, recorded)
            else:
                recorder.finish_recorded_fill(self._connector, evt, recorded)
        if cancelled is not None:
            raise cancelled

    async def process_order_not_found(self, client_order_id: str):
        """
        Increments and checks if the order specified has exceeded the order_not_found_count_limit.
        A failed event is triggered if necessary.

        :param client_order_id: Client order id of an order.
        :type client_order_id: str
        """
        from hummingbot.core.order_submission_guard import unresolved_submission
        if unresolved_submission(client_order_id):
            return
        from hummingbot.connector.markets_recorder import MarketsRecorder
        recorder = MarketsRecorder.service_recorder_for(self._connector)
        if recorder is not None and recorder.cleanup_operation_id is not None:
            # A replacement cleanup owner has no in-memory send intent for a
            # restored order. Negative reads must still leave it in Retry scope.
            return
        # Only concerned with active orders.
        tracked_order: Optional[InFlightOrder] = self.fetch_tracked_order(client_order_id=client_order_id)

        if tracked_order is not None:
            requires_positive_status = (getattr(tracked_order, '_managed_recovery_order', False) is True
                                        or recorder is not None and self._connector.name in ('okx', 'okx_perpetual'))
            if tracked_order.exchange_order_id and requires_positive_status:
                # OKX can return 51603 for an acknowledged order while its fills
                # remain visible. Keep its reservation until a positive status arrives.
                self._order_not_found_records[client_order_id] = 1
                return
            self._order_not_found_records[client_order_id] += 1
            if self._order_not_found_records[client_order_id] > self._lost_order_count_limit:
                # Only mark the order as failed if it has not been marked as done already asynchronously
                if tracked_order.current_state not in [OrderState.CANCELED, OrderState.FILLED, OrderState.FAILED]:
                    self.logger().warning(
                        f"The order {client_order_id}({tracked_order.exchange_order_id}) will be "
                        f"considered lost. Please check its status in the exchange."
                    )
                    order_update: OrderUpdate = OrderUpdate(
                        client_order_id=client_order_id,
                        trading_pair=tracked_order.trading_pair,
                        update_timestamp=self.current_timestamp,
                        new_state=OrderState.FAILED,
                    )
                    await self._process_order_update(order_update)
                    del self._cached_orders[client_order_id]
                    self._lost_orders[tracked_order.client_order_id] = tracked_order
        else:
            lost_order = self._lost_orders.get(client_order_id)
            if lost_order is not None:
                self.logger().info(
                    f"The lost order {client_order_id}({lost_order.exchange_order_id}) was not found "
                    f"and will be removed"
                )
                order_update: OrderUpdate = OrderUpdate(
                    client_order_id=client_order_id,
                    trading_pair=lost_order.trading_pair,
                    update_timestamp=self.current_timestamp,
                    new_state=OrderState.FAILED,
                )
                await self._process_order_update(order_update)
            else:
                self.logger().debug(f"Order is not/no longer being tracked ({client_order_id})")

    async def _process_order_update(self, order_update: OrderUpdate, *, cleanup_history_checked=False, expected_order=None):
        if not order_update.client_order_id and not order_update.exchange_order_id:
            self.logger().error("OrderUpdate does not contain any client_order_id or exchange_order_id", exc_info=True)
            return

        tracked_order: Optional[InFlightOrder] = self.fetch_order(
            order_update.client_order_id, order_update.exchange_order_id
        )
        if (expected_order is not None
                and (tracked_order or self.fetch_lost_order(order_update.client_order_id)) is not expected_order):
            return

        if tracked_order:
            from hummingbot.connector.markets_recorder import MarketsRecorder
            recorder = MarketsRecorder.service_recorder_for(self._connector)
            if (recorder is not None and recorder.cleanup_operation_id is not None and not cleanup_history_checked
                    and order_update.new_state in (OrderState.CANCELED, OrderState.FILLED)):
                # Private pushes and background polls cannot prove that the
                # complete signed fill history was readable during Cleanup.
                return
            terminal_proof = None
            from hummingbot.core.order_submission_guard import (
                SubmissionBlocked,
                managed_terminal_order,
                terminal_proof_conflict,
                verify_terminal_update,
            )
            terminal = order_update.new_state in (OrderState.CANCELED, OrderState.FILLED)
            managed = ((terminal or order_update.new_state == OrderState.PARTIALLY_FILLED)
                       and tracked_order.is_open and managed_terminal_order(tracked_order))
            if managed and (not terminal or getattr(tracked_order, '_terminal_proof_active', False)):
                # A pending cancel or an in-flight proof may suppress the state
                # transition, but it must still account for the reported fills.
                from hummingbot.core.automatic_recovery import observe_managed_update
                try:
                    observe_managed_update(self._connector, tracked_order, order_update)
                except IOError:
                    return
                except SubmissionBlocked as error:
                    terminal_proof_conflict(str(error))
                    return
                if terminal:
                    return
            elif (not managed and order_update.new_state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED)
                  and getattr(self._connector, 'name', None) in ('okx', 'okx_perpetual')
                  and 'accFillSz' in ((order_update.misc_updates or {}).get('venue_order') or {})):
                from hummingbot.core.okx_fill_proof import observe_native_progress
                try:
                    observe_native_progress(self._connector, tracked_order, order_update)
                except (KeyError, ValueError, TypeError, ArithmeticError, IOError):
                    return
            if (recorder is None or not recorder.order_writes.locked()) and self._late_order_update(tracked_order, order_update):
                return
            if terminal and managed:
                tracked_order._terminal_proof_active = True
                try:
                    order_update = await verify_terminal_update(self._connector, tracked_order, order_update)
                except (IOError, asyncio.TimeoutError):
                    if not getattr(tracked_order, '_terminal_proof_pending', False):
                        self.logger().warning(f"Terminal order evidence pending: order_id={tracked_order.client_order_id}")
                    tracked_order._terminal_proof_pending = True
                    return
                except SubmissionBlocked as error:
                    terminal_proof_conflict(str(error))
                    return
                finally:
                    tracked_order._terminal_proof_active = False
                if getattr(tracked_order, '_terminal_proof_pending', False):
                    self.logger().info(f"Terminal order evidence verified: order_id={tracked_order.client_order_id}")
                    tracked_order._terminal_proof_pending = False
                terminal_proof = self._terminal_proof_snapshot(tracked_order)
            okx_terminal = (getattr(self._connector, 'name', None) in ('okx', 'okx_perpetual')
                            and order_update.new_state in (OrderState.CANCELED, OrderState.FILLED))
            if recorder is None and okx_terminal:
                if not self._terminal_fills_complete(tracked_order, order_update):
                    self._wait_for_terminal_fills(tracked_order)
                    return
                sqlite = MarketsRecorder.sqlite_recorder_for(self._connector)
                if sqlite is not None and not sqlite.order_fills_are_durable(
                        self._connector, tracked_order.client_order_id, tracked_order.trade_type.name,
                        tuple(tracked_order.order_fills.values())):
                    tracked_order._sqlite_fill_receipts_pending = True
                    self._wait_for_terminal_fills(tracked_order)
                    return
                tracked_order._sqlite_fill_receipts_pending = False
                tracked_order._terminal_proof_pending = False
            elif recorder is None and order_update.new_state == OrderState.FILLED and not tracked_order.is_done:
                try:
                    await asyncio.wait_for(
                        tracked_order.wait_until_completely_filled(), timeout=self.TRADE_FILLS_WAIT_TIMEOUT
                    )
                except asyncio.TimeoutError:
                    self.logger().warning(
                        f"The order fill updates did not arrive on time for {tracked_order.client_order_id}. "
                        f"The complete update will be processed with incomplete information."
                    )

            if recorder is None:
                self._apply_order_update(tracked_order, order_update)
            else:
                await self._apply_native_order_update(recorder, tracked_order, order_update, terminal_proof)
        else:
            lost_order = self.fetch_lost_order(
                client_order_id=order_update.client_order_id, exchange_order_id=order_update.exchange_order_id
            )
            if lost_order:
                if order_update.new_state in [OrderState.CANCELED, OrderState.FILLED, OrderState.FAILED]:
                    # If the order officially reaches a final state after being lost it should be removed from the lost list
                    del self._lost_orders[lost_order.client_order_id]
            else:
                self.logger().debug(f"Order is not/no longer being tracked ({order_update})")

    @staticmethod
    def _terminal_proof_snapshot(order):
        evidence = getattr(order, '_recovery_evidence', None)
        return tuple(order.order_fills), evidence.snapshot if evidence is not None else None

    async def _apply_native_order_update(self, recorder, order, update, terminal_proof):
        with recorder.native_order_activity() as owner:
            async with self._order_event_lock(order.client_order_id):
                terminal = update.new_state in (OrderState.CANCELED, OrderState.FILLED)
                cleanup_terminal = terminal and recorder.cleanup_operation_id is not None
                venue_order = (update.misc_updates or {}).get('venue_order')
                native_terminal = terminal and (venue_order is not None or update.new_state == OrderState.FILLED)
                if cleanup_terminal or native_terminal and terminal_proof is None:
                    # The tracker publishes updated totals only after the fill
                    # transaction commits. Keep polling while signed fills lag.
                    if (not self._terminal_fills_complete(order, update)
                            or getattr(order, '_restored_fill_receipts_pending', False)
                            and not await recorder.restored_fills_are_durable(self._connector, order)):
                        self._wait_for_terminal_fills(order)
                        return
                    order._restored_fill_receipts_pending = False
                    order._terminal_proof_pending = False
                # An unchanged observation needs neither a recorder turn nor
                # a staged copy. A new venue ID and terminal proofs still
                # follow the normal ordered path.
                if (terminal_proof is None and order.current_state is update.new_state
                        and (update.exchange_order_id is None or update.exchange_order_id == order.exchange_order_id)):
                    order.observe_venue_update(update)
                    return
                retry_open = update.new_state is OrderState.OPEN and order.is_pending_create

                def can_apply():
                    current = self.fetch_order(update.client_order_id, update.exchange_order_id)
                    if (current is not order or self._late_order_update(order, update)
                            or (retry_open and not order.is_pending_create)):
                        return False
                    if terminal_proof is not None and self._terminal_proof_snapshot(order) != terminal_proof:
                        # Evidence can change while waiting for the recorder lock.
                        order._managed_terminal_proved = False
                        order._terminal_proof_pending = True
                        return False
                    return True

                async def apply():
                    if can_apply():
                        await self._persist_order_update(recorder, order, update, defer_ack_contention=retry_open,
                                                         cleanup_terminal=cleanup_terminal)

                cancel_ack = (update.new_state is OrderState.CANCELED and order.is_open and not order.is_pending_create
                              and update.exchange_order_id == order.exchange_order_id)
                if (update.exchange_order_id and recorder.cleanup_operation_id is None
                        and (cancel_ack or retry_open and order.client_order_id in owner.sent_intents)):
                    def prepare():
                        if not can_apply():
                            return None
                        staged = self._stage_tracker_update(order, update)
                        if staged is None:
                            return None
                        tag, event = self._cancellation_event(staged) if cancel_ack else self._creation_event(staged)

                        def publish():
                            if not cancel_ack:
                                self._finish_tracker_creation(recorder, order, update.new_state, event)
                            recorder.publish_recorded_order_event(self._connector, tag, event)
                            if cancel_ack:
                                self._finish_tracker_terminal(order, update, tag)

                        return _StagedOrderAcknowledgement(
                            tag, event, staged.to_json(), lambda: order.update_with_order_update(update), publish)

                    await recorder.record_order_acknowledgement(self._connector, owner, prepare, cancellation=cancel_ack)
                elif retry_open:
                    await recorder.retry_order_acknowledgement(self._connector, owner, apply)
                else:
                    async with recorder.native_order_lock(self._connector, owner):
                        await apply()

    def _wait_for_terminal_fills(self, order):
        if not getattr(order, '_terminal_proof_pending', False):
            self.logger().warning(f"Terminal order evidence pending: order_id={order.client_order_id}")
        order._terminal_proof_pending = True

    def _terminal_fills_complete(self, order, update):
        from hummingbot.core.okx_fill_proof import observe_native_progress, order_evidence

        try:
            filled = observe_native_progress(self._connector, order, update)
            if order.executed_amount_base != filled:
                return False
            order_evidence(order).require_coverage(order.order_fills)
            return (all(key == fill.trade_id and fill.exchange_order_id == update.exchange_order_id
                        for key, fill in order.order_fills.items())
                    and sum(fill.fill_base_amount for fill in order.order_fills.values()) == filled)
        except (KeyError, ValueError, TypeError, ArithmeticError, IOError):
            return False

    def _late_order_update(self, order, update):
        # A local cancel ACK can carry the initial exchange ID, but a late
        # REST or cancel ACK cannot reopen a proved terminal identity.
        okx = getattr(self._connector, 'name', None) in ('okx', 'okx_perpetual')
        if (okx and order.is_pending_cancel_confirmation and order.exchange_order_id
                and update.exchange_order_id == order.exchange_order_id
                and update.new_state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED)):
            # A status GET can still see the resting order just after a
            # cancel ACK. Keep the short poll until settlement is visible.
            order.observe_venue_update(update)
            return True
        terminal = not order.is_open if okx else order.is_done
        if update.new_state == OrderState.PENDING_CANCEL and terminal:
            if order.exchange_order_id is None and update.exchange_order_id is not None:
                order.update_exchange_order_id(update.exchange_order_id)
            return True
        return ((getattr(order, '_managed_terminal_proved', False) is True or okx)
                and order.current_state in (OrderState.CANCELED, OrderState.FILLED)
                and update.new_state != order.current_state)

    def _apply_order_update(self, order, update):
        previous_state = order.current_state
        if order.update_with_order_update(update):
            self._trigger_order_creation(order, previous_state, update.new_state)
            self._trigger_order_completion(order, update)

    @staticmethod
    def _stage_tracker_update(order, update):
        staged = copy(order)
        # The copy must not wake the live waiters before PostgreSQL commits.
        staged.exchange_order_id_update_event = asyncio.Event()
        staged.processed_by_exchange_event = asyncio.Event()
        return staged if staged.update_with_order_update(update) else None

    def _finish_tracker_creation(self, recorder, order, state, event):
        recorder.finish_recorded_order_creation(self._connector, event)
        self._note_creation(order, state)

    def _finish_tracker_terminal(self, order, update, tag):
        self._note_completion(order, update, tag)
        if (tag in (MarketEvent.BuyOrderCompleted, MarketEvent.OrderCancelled)
                and self._connector.name == 'okx' and order.trade_type is TradeType.BUY):
            from hummingbot.core.order_submission_guard import spot_outflow_terminal_committed
            spot_outflow_terminal_committed(self._connector, order)

    async def _persist_order_update(self, recorder, order, update, *, defer_ack_contention=False, cleanup_terminal=False):
        staged = self._stage_tracker_update(order, update)
        if staged is None:
            return
        if cleanup_terminal:
            staged._managed_terminal_proved = True

        created = self._should_emit_creation(order.current_state, update.new_state)
        events = [self._creation_event(staged)] if created else []
        terminal = self._terminal_event(staged, update) if not staged.is_open else None
        if terminal is not None:
            events.append(terminal)
        cancelled = None
        if events:
            tracking = dict(self._connector.tracking_states)
            if order.client_order_id in tracking:
                tracking[order.client_order_id] = staged.to_json()
            if cleanup_terminal:
                recorded, cancelled = await recorder.persist_cleanup_terminal(self._connector, order, events, tracking)
                if not recorded:
                    if cancelled is not None:
                        raise cancelled
                    return
            else:
                local_cancel = (terminal is not None and terminal[0] is MarketEvent.OrderCancelled
                                and not staged.exchange_order_id and getattr(order, '_local_submission_in_progress', False))
                cancelled = await recorder.persist_order_update(
                    self._connector, events, tracking, defer_ack_contention=defer_ack_contention, retire_unsent_cancel=local_cancel)

        order.update_with_order_update(update)
        if cleanup_terminal:
            order._managed_terminal_proved = True
        if created:
            self._finish_tracker_creation(recorder, order, update.new_state, events[0][1])
        for tag, payload in events:
            recorder.publish_recorded_order_event(self._connector, tag, payload)
        if not staged.is_open:
            self._finish_tracker_terminal(order, update, terminal[0] if terminal else None)
        if cancelled is not None:
            raise cancelled

    def _trigger_created_event(self, order: InFlightOrder):
        self._connector.trigger_event(*self._creation_event(order))

    def _creation_event(self, order):
        event_tag = MarketEvent.BuyOrderCreated if order.trade_type is TradeType.BUY else MarketEvent.SellOrderCreated
        event_class: Callable = BuyOrderCreatedEvent if order.trade_type is TradeType.BUY else SellOrderCreatedEvent
        return (
            event_tag,
            event_class(
                self.current_timestamp,
                order.order_type,
                order.trading_pair,
                order.amount,
                order.price,
                order.client_order_id,
                order.creation_timestamp,
                exchange_order_id=order.exchange_order_id,
                leverage=order.leverage,
                position=order.position.value,
            ),
        )

    @trace_runtime('order.terminal', order_parameter='order')
    def _trigger_cancelled_event(self, order: InFlightOrder):
        self._connector.trigger_event(*self._cancellation_event(order))

    def _cancellation_event(self, order):
        return MarketEvent.OrderCancelled, OrderCancelledEvent(
            timestamp=self.current_timestamp,
            order_id=order.client_order_id,
            exchange_order_id=order.exchange_order_id,
        )

    def _trigger_filled_event(
        self,
        order: InFlightOrder,
        fill_amount: Decimal,
        fill_price: Decimal,
        fill_fee: TradeFeeBase,
        trade_id: str,
        exchange_order_id: str,
        fill_timestamp: Optional[float] = None,
    ):
        self._connector.trigger_event(MarketEvent.OrderFilled, self._filled_event(
            order, fill_amount, fill_price, fill_fee, trade_id, exchange_order_id, fill_timestamp))

    def _filled_event(self, order, fill_amount, fill_price, fill_fee, trade_id, exchange_order_id, fill_timestamp):
        return OrderFilledEvent(
            timestamp=self.current_timestamp if math.isfinite(self.current_timestamp) else fill_timestamp,
            order_id=order.client_order_id,
            trading_pair=order.trading_pair,
            trade_type=order.trade_type,
            order_type=order.order_type,
            price=fill_price,
            amount=fill_amount,
            trade_fee=fill_fee,
            exchange_trade_id=trade_id,
            leverage=int(order.leverage),
            position=order.position.value,
            exchange_order_id=exchange_order_id,
        )

    @trace_runtime('order.terminal', order_parameter='order')
    def _trigger_completed_event(self, order: InFlightOrder):
        self._connector.trigger_event(*self._completion_event(order))

    def _completion_event(self, order):
        event_tag = (
            MarketEvent.BuyOrderCompleted if order.trade_type is TradeType.BUY else MarketEvent.SellOrderCompleted
        )
        event_class = BuyOrderCompletedEvent if order.trade_type is TradeType.BUY else SellOrderCompletedEvent
        return (
            event_tag,
            event_class(
                self.current_timestamp,
                order.client_order_id,
                order.base_asset,
                order.quote_asset,
                order.executed_amount_base,
                order.executed_amount_quote,
                order.order_type,
                order.exchange_order_id,
            ),
        )

    @trace_runtime('order.terminal', order_parameter='order')
    def _trigger_failure_event(self, order: InFlightOrder, order_update: OrderUpdate):
        self._connector.trigger_event(*self._failure_event(order, order_update))

    def _failure_event(self, order, order_update):
        misc_updates = order_update.misc_updates or {}
        return (
            MarketEvent.OrderFailure,
            MarketOrderFailureEvent(
                timestamp=self.current_timestamp,
                order_id=order.client_order_id,
                order_type=order.order_type,
                error_type=misc_updates.get("error_type"),
                error_message=misc_updates.get("error_message")
            ),
        )

    @staticmethod
    def _should_emit_creation(previous_state, new_state):
        return previous_state is OrderState.PENDING_CREATE and new_state not in (
            OrderState.PENDING_CREATE, OrderState.CANCELED, OrderState.FAILED, OrderState.PENDING_CANCEL,
        )

    def _note_creation(self, order, new_state):
        if new_state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED):
            observe_spot_quote_open(self._connector, order)
        self.logger().info(order.build_order_created_message())

    def _trigger_order_creation(self, tracked_order: InFlightOrder, previous_state: OrderState, new_state: OrderState):
        if self._should_emit_creation(previous_state, new_state):
            self._note_creation(tracked_order, new_state)
            self._trigger_created_event(tracked_order)

    def _trigger_order_fills(self,
                             tracked_order: InFlightOrder,
                             prev_executed_amount_base: Decimal,
                             fill_amount: Decimal,
                             fill_price: Decimal,
                             fill_fee: TradeFeeBase,
                             trade_id: str,
                             exchange_order_id: str, fill_timestamp: Optional[float] = None):
        if prev_executed_amount_base < tracked_order.executed_amount_base:
            self.logger().info(
                f"The {tracked_order.trade_type.name.upper()} order {tracked_order.client_order_id} "
                f"amounting to {tracked_order.executed_amount_base}/{tracked_order.amount} {tracked_order.base_asset} "
                f"has been filled at {fill_price} {tracked_order.quote_asset}."
            )
            self._trigger_filled_event(
                order=tracked_order,
                fill_amount=fill_amount,
                fill_price=fill_price,
                fill_fee=fill_fee,
                trade_id=trade_id,
                exchange_order_id=exchange_order_id,
                fill_timestamp=fill_timestamp,
            )

    def _terminal_event(self, order, update):
        if order.is_cancelled:
            return self._cancellation_event(order)
        if order.is_filled:
            return self._completion_event(order)
        if order.is_failure:
            return self._failure_event(order, update)

    def _trigger_order_completion(self, tracked_order: InFlightOrder, order_update: Optional[OrderUpdate] = None):
        if tracked_order.is_open:
            return

        tag = None
        if tracked_order.is_cancelled:
            tag = MarketEvent.OrderCancelled
            self._trigger_cancelled_event(tracked_order)
        elif tracked_order.is_filled:
            tag = MarketEvent.BuyOrderCompleted if tracked_order.trade_type is TradeType.BUY else MarketEvent.SellOrderCompleted
            self._trigger_completed_event(tracked_order)
        elif tracked_order.is_failure:
            tag = MarketEvent.OrderFailure
            self._trigger_failure_event(tracked_order, order_update)
        self._note_completion(tracked_order, order_update, tag)

    def _note_completion(self, order, update, tag):
        if tag is MarketEvent.OrderCancelled:
            self.logger().info(f"Successfully canceled order {order.client_order_id}.")
        elif tag in (MarketEvent.BuyOrderCompleted, MarketEvent.SellOrderCompleted):
            self.logger().info(f"{order.trade_type.name.upper()} order {order.client_order_id} completely filled.")
        elif tag is MarketEvent.OrderFailure:
            self.logger().info(f"Order {order.client_order_id} has failed. Order Update: {update}")
        self.stop_tracking_order(order.client_order_id)

    @staticmethod
    def _restore_order_from_json(serialized_order: Dict):
        order = InFlightOrder.from_json(serialized_order)
        return order
