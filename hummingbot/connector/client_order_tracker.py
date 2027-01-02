import asyncio
import logging
import math
from collections import defaultdict
from contextlib import nullcontext
from copy import copy
from decimal import Decimal
from itertools import chain
from typing import TYPE_CHECKING, Callable, Dict, NamedTuple, Optional, Union
from weakref import WeakValueDictionary

from cachetools import TTLCache

from hummingbot.connector.okx_order_terms import valid_native_id
from hummingbot.connector.okx_scope import OKX_CONNECTORS, service_recorder_for
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, OrderUpdate, TradeUpdate
from hummingbot.core.data_type.trade_fee import TradeFeeBase
from hummingbot.core.engine_diagnostics import (
    observe_committed_spot_fill,
    observe_spot_quote_open,
    observe_spot_terminal_fill,
    spot_observation_start,
    trace_runtime,
)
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
from hummingbot.core.okx_fill_proof import (
    FillProofError,
    FillQuantityExceeded,
    check_fill_batch,
    matches_fill_order,
    record_spot_fill_receipt,
    spot_fill_write,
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
    publish: Callable[[bool], None]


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
        self._tracking_generation = 0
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

    def order_needs_short_status_poll(self, order) -> bool:
        return order.is_open and (
            getattr(order, '_terminal_proof_pending', False) is True
            or (getattr(self._connector, 'name', None) in OKX_CONNECTORS
                or getattr(order, '_managed_recovery_order', False) is True)
            and (order.is_pending_cancel_confirmation or order.client_order_id in self._order_not_found_records))

    def needs_short_status_poll(self) -> bool:
        return any(self.order_needs_short_status_poll(order) for order in self._in_flight_orders.values())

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

    @property
    def tracking_generation(self) -> int:
        """Fence changes to the active set, including a create and removal between two reads."""
        return self._tracking_generation

    def start_tracking_order(self, order: InFlightOrder):
        self._tracking_generation += 1
        if getattr(self._connector, 'name', None) in OKX_CONNECTORS:
            # A cancel by client ID can race the first native ACK. The
            # recorder must bind that ID without reviving the quote.
            order.preserve_pending_cancel = True
            if getattr(order, '_spot_wallet_ack', None) is not None:
                order._spot_wallet_ack = None
            # OKX allows reuse after settlement. A cached terminal order would
            # otherwise shadow the new ACK in both exact and snapshot lookups.
            self._cached_orders.pop(order.client_order_id, None)
        self._in_flight_orders[order.client_order_id] = order

    def stop_tracking_order(self, client_order_id: str):
        if client_order_id in self._in_flight_orders:
            self._cached_orders[client_order_id] = self._in_flight_orders[client_order_id]
            del self._in_flight_orders[client_order_id]
            self._tracking_generation += 1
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
                          if getattr(self._connector, 'name', None) in OKX_CONNECTORS else None)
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

        if tracked_order is None:
            return False
        if getattr(self._connector, 'name', None) in OKX_CONNECTORS:
            if not matches_fill_order(tracked_order, trade_update):
                return False
            checked = self._checked_fills(None, tracked_order, (trade_update,))
            if checked is None:
                return False
            if not checked.fresh:
                if getattr(tracked_order, '_sqlite_fill_receipts_pending', False):
                    self._restore_sqlite_receipt(tracked_order, trade_update)
                return True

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

        return updated

    def _restore_sqlite_receipt(self, order, update):
        from hummingbot.connector.markets_recorder import MarketsRecorder
        sqlite = MarketsRecorder.sqlite_recorder_for(self._connector)
        if sqlite is not None:
            evt = self._filled_event(order, update.fill_base_amount, update.fill_price, update.fee,
                                     update.trade_id, update.exchange_order_id, update.fill_timestamp)
            sqlite._did_fill_order(MarketEvent.OrderFilled.value, self._connector,
                                   evt._replace(timestamp=update.fill_timestamp))

    def _raise_fill_conflict(self, recorder):
        from hummingbot.core.order_submission_guard import SubmissionBlocked
        if recorder is None:
            raise ValueError('Duplicate fill identity has conflicting economic values.')
        with recorder.native_order_activity() as owner:
            owner.require_recovery('recovery_fill_conflict', component=self._connector.name)
        raise SubmissionBlocked('recovery_fill_conflict')

    def _checked_fills(self, recorder, order, updates, *, strict=False):
        evidence = getattr(order, '_recovery_evidence', None)
        try:
            return check_fill_batch(order, updates, evidence=evidence if evidence and evidence.trades else None)
        except FillQuantityExceeded:
            if strict:
                raise
            self.logger().warning("Ignoring fills exceeding the recorded size of order %s.", order.client_order_id)
            return None
        except FillProofError:
            self._raise_fill_conflict(recorder)

    async def apply_trade_updates(self, order, updates, *, missing_cleanup_receipts=None):
        """Validate a complete OKX read before writing. False keeps the history cursor for retry."""
        if not updates:
            return True

        from hummingbot.connector.okx_order_status import FILL_PAGE_SIZE, valid_fill_price

        if self.fetch_fillable_order(order.client_order_id) is not order:
            return False
        recorder = service_recorder_for(self._connector)
        # Validate the entire read before splitting it into bounded writer turns.
        correlated = [u for u in updates if matches_fill_order(order, u)]
        checked = self._checked_fills(recorder, order, correlated)
        if checked is None:
            return False
        complete = len(correlated) == len(updates)
        verified = [u for u in checked.unique if valid_fill_price(order, u.fill_price)]
        if len(verified) != len(checked.unique):
            complete = False
            self.logger().warning("Ignored OKX execution outside the limit for %s.", order.client_order_id)
            if missing_cleanup_receipts is not None:
                raise ValueError("Cleanup fill exceeds its order limit.")
        # Readback can aggregate several REST pages. Bound each turn on the shared writer.
        for offset in range(0, len(verified), FILL_PAGE_SIZE):
            page = verified[offset:offset + FILL_PAGE_SIZE]
            if recorder is not None and recorder.cleanup_operation_id is None:
                if not await self._apply_recorded_page(recorder, order, page, complete=complete):
                    return False
                continue
            # Cleanup has per-fill transitions. SQLite publishes through the event listener.
            for update in page:
                if self.fetch_fillable_order(order.client_order_id) is not order:
                    return False
                restore = missing_cleanup_receipts is not None and update.trade_id in missing_cleanup_receipts
                if await self.apply_trade_update(update, restore_cleanup_receipt=restore) is False:
                    return False
                if restore:
                    missing_cleanup_receipts.discard(update.trade_id)
        return complete and all(u.trade_id in order.order_fills for u in verified)

    async def apply_trade_update(self, update: TradeUpdate, *, restore_cleanup_receipt=False, venue_order=None):
        if getattr(self._connector, 'name', None) not in OKX_CONNECTORS:
            return self.process_trade_update(update)
        order = self.fetch_fillable_order(update.client_order_id)
        if order is None or not matches_fill_order(order, update):
            return False
        recorder = service_recorder_for(self._connector)
        if recorder is None:
            return self.process_trade_update(update)
        return await self._apply_recorded_page(recorder, order, (update,), restore_cleanup_receipt=restore_cleanup_receipt,
                                               venue_order=venue_order)

    async def _apply_recorded_page(self, recorder, order, page, *, restore_cleanup_receipt=False, venue_order=None,
                                   complete=True):
        """Live pushes and polls share the same lock order and post-wait validation."""
        identity = order.client_order_id

        observed = spot_observation_start() if getattr(self._connector, "name", None) == 'okx' else None

        def still_tracked():
            return self.fetch_fillable_order(identity) is order and matches_fill_order(order, page[0])

        # The public book can lose this order before either lock is acquired.
        visibility = (spot_fill_write(self._connector, order, page, venue_order=venue_order)
                      if complete and recorder.cleanup_operation_id is None else nullcontext())
        with recorder.native_order_activity() as owner, visibility:
            async with self.order_event_lock(identity):
                if not still_tracked():
                    return False
                checked = self._checked_fills(recorder, order, page)
                if checked is None:
                    return False
                replay = restore_cleanup_receipt and recorder.cleanup_operation_id is not None
                if (getattr(order, '_restored_fill_receipts_pending', False)
                        and (len(page) > 1 or not checked.fresh)):
                    if await recorder.restored_fills_are_durable(self._connector, order):
                        order._restored_fill_receipts_pending = False
                    else:
                        replay = True
                if not checked.fresh and not replay:
                    return True
                async with recorder.native_order_lock(self._connector, owner, operation='fill'):
                    # Recovery can change the ledger or replace the order while we wait.
                    if not still_tracked():
                        return False
                    checked = self._checked_fills(recorder, order, page)
                    if checked is None:
                        return False
                    writes = checked.unique if replay else checked.fresh
                    if writes:
                        await self._persist_checked_trades(recorder, order, order, writes, observed=observed)
                    return True

    def fetch_fillable_order(self, identity: str) -> Optional[InFlightOrder]:
        # Same precedence as all_fillable_orders, without copying the three trackers.
        return self._lost_orders.get(identity) or self.fetch_order(client_order_id=identity)

    def fetch_updatable_order(self, identity: str) -> Optional[InFlightOrder]:
        return self._lost_orders.get(identity) or self._in_flight_orders.get(identity)

    def order_event_lock(self, identity):
        """Serialize one order's fills, status changes and read-only settlement checks."""
        lock = self._order_event_locks.get(identity)
        if lock is None:
            lock = self._order_event_locks[identity] = asyncio.Lock()
        return lock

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
        await self.persist_proved_trades(recorder, order, (update,))

    async def persist_proved_trades(self, recorder, order, updates):
        """Commit one order's verified fills together before publishing any of them."""
        if not updates:
            return
        native = self._proof_target(order)
        if not all(matches_fill_order(order, update) for update in updates):
            self._raise_fill_conflict(recorder)
        checked = self._checked_fills(recorder, native or order, updates, strict=True)
        observed = spot_observation_start() if getattr(self._connector, 'name', None) == 'okx' else None
        with spot_fill_write(self._connector, native or order, checked.unique):
            await self._persist_checked_trades(recorder, order, native, checked.unique, observed=observed)

    async def _persist_checked_trades(self, recorder, order, native, updates, *, observed=None):
        """Stage a detached tracker, commit its receipts, then publish only new executions."""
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
        if any(publish) and order.client_order_id in tracking:
            tracking[order.client_order_id] = staged.to_json()

        if len(events) == 1:
            receipt, cancelled = await recorder.persist_fill(self._connector, events[0], tracking)
            committed = (receipt,)
        else:
            committed, cancelled = await recorder.persist_fill_batch(self._connector, events, tracking)
        complete = observed is not None and staged is not None and any(publish) and staged.executed_amount_base == staged.amount
        if complete:
            observe_committed_spot_fill(order.client_order_id, observed)
        for update, evt, recorded, applied in zip(updates, events, committed, publish):
            if applied:
                if native.update_with_trade_update(update) and getattr(self._connector, 'name', None) == 'okx':
                    if cancelled is None:
                        record_spot_fill_receipt(native, update)
                    # An executor may hand off the level before the terminal
                    # status arrives. Time the committed fill before callbacks.
                    if complete and native.executed_amount_base == native.amount:
                        observe_spot_terminal_fill(native)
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
        recorder = service_recorder_for(self._connector)
        if recorder is not None and recorder.cleanup_operation_id is not None:
            # A replacement cleanup owner has no in-memory send intent for a
            # restored order. Negative reads must still leave it in Retry scope.
            return
        # Only concerned with active orders.
        tracked_order: Optional[InFlightOrder] = self.fetch_tracked_order(client_order_id=client_order_id)

        if tracked_order is not None:
            requires_positive_status = (getattr(tracked_order, '_managed_recovery_order', False) is True
                                        or recorder is not None and self._connector.name in OKX_CONNECTORS)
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
            if (getattr(self._connector, 'name', None) in OKX_CONNECTORS
                    and order_update.new_state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED)):
                if order_update.trading_pair != tracked_order.trading_pair:
                    return
                if order_update.exchange_order_id is not None and not valid_native_id(order_update.exchange_order_id):
                    return
            recorder = service_recorder_for(self._connector)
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
                  and getattr(self._connector, 'name', None) in OKX_CONNECTORS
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
            okx_terminal = (getattr(self._connector, 'name', None) in OKX_CONNECTORS
                            and order_update.new_state in (OrderState.CANCELED, OrderState.FILLED))
            if recorder is None and okx_terminal:
                if not self._terminal_fills_complete(tracked_order, order_update):
                    self._wait_for_terminal_fills(tracked_order)
                    return
                from hummingbot.connector.markets_recorder import MarketsRecorder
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
        ack = (spot_observation_start() if getattr(self._connector, 'name', None) == 'okx'
               and update.new_state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED) else None)
        with recorder.native_order_activity() as owner:
            async with self.order_event_lock(order.client_order_id):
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
                retry_open = update.new_state is OrderState.OPEN and self._should_emit_creation(order, update)

                def can_apply():
                    current = self.fetch_order(update.client_order_id, update.exchange_order_id)
                    if (current is not order or self._late_order_update(order, update)
                            or (retry_open and not self._should_emit_creation(order, update))):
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
                                                         cleanup_terminal=cleanup_terminal, acknowledged=ack)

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

                        def publish(advanced):
                            if not cancel_ack:
                                self._finish_tracker_creation(recorder, order, event, acknowledged=ack)
                                if (advanced and self._connector.name == 'okx' and order.current_state == OrderState.OPEN
                                        and getattr(order, '_managed_recovery_order', False)):
                                    from hummingbot.core.order_submission_guard import spot_wallet_ack_key

                                    order._spot_wallet_ack = spot_wallet_ack_key(owner, order)
                            recorder.publish_recorded_order_event(self._connector, tag, event)
                            if cancel_ack:
                                self._finish_tracker_terminal(order, update, tag)

                        return _StagedOrderAcknowledgement(
                            tag, event, staged.to_json(), lambda: order.update_with_order_update(update), publish)

                    if (cancel_ack and terminal_proof is not None and order.trade_type == TradeType.BUY
                            and self._connector.name == 'okx' and getattr(owner, 'spot_outflow', None) is not None):
                        owner.spot_outflow.prefetch_cancel(self._connector, order)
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
        okx = getattr(self._connector, 'name', None) in OKX_CONNECTORS
        terminal = not order.is_open if okx else order.is_done
        if update.new_state == OrderState.PENDING_CANCEL and terminal:
            if order.exchange_order_id is None and update.exchange_order_id is not None:
                order.update_exchange_order_id(update.exchange_order_id)
            return True
        if order.current_state.holds_against(
                update.new_state, protect_terminal=okx or getattr(order, '_managed_terminal_proved', False) is True,
                protect_cancel=okx):
            # A client-only ACK cannot release a pending OKX cancel. Only
            # a correlated venue ID may advance the collateral clock.
            if order.is_open:
                if not order.exchange_order_id and update.exchange_order_id:
                    return False  # Bind the first ACK through the recorder.
                order.observe_venue_update(update)
            return True
        return False

    def _apply_order_update(self, order, update):
        created = self._should_emit_creation(order, update)
        if order.update_with_order_update(update):
            if created:
                self._note_creation(order)
                self._trigger_created_event(order)
            self._trigger_order_completion(order, update)

    @staticmethod
    def _stage_tracker_update(order, update):
        staged = copy(order)
        # The copy must not wake the live waiters before PostgreSQL commits.
        staged.exchange_order_id_update_event = asyncio.Event()
        staged.processed_by_exchange_event = asyncio.Event()
        return staged if staged.update_with_order_update(update) else None

    def _finish_tracker_creation(self, recorder, order, event, *, acknowledged=None):
        recorder.finish_recorded_order_creation(self._connector, event)
        # REST and private stream ACKs converge here after the creation commit.
        if self._connector.name == 'okx' and order.order_type == OrderType.LIMIT_MAKER and order.exchange_order_id:
            from hummingbot.connector.okx_order_status import forget_accepted_price
            forget_accepted_price(self._connector, order.trading_pair, order.trade_type, order.price)
        self._note_creation(order, acknowledged=acknowledged)

    def _finish_tracker_terminal(self, order, update, tag):
        if tag in (MarketEvent.BuyOrderCompleted, MarketEvent.SellOrderCompleted) and self._connector.name == 'okx':
            observe_spot_terminal_fill(order)
        self._note_completion(order, update, tag)
        if (tag in (MarketEvent.BuyOrderCompleted, MarketEvent.OrderCancelled)
                and self._connector.name == 'okx' and order.trade_type is TradeType.BUY):
            from hummingbot.core.order_submission_guard import spot_outflow_terminal_committed
            spot_outflow_terminal_committed(self._connector, order)

    async def _persist_order_update(self, recorder, order, update, *, defer_ack_contention=False, cleanup_terminal=False,
                                    acknowledged=None):
        staged = self._stage_tracker_update(order, update)
        if staged is None:
            return
        if cleanup_terminal:
            staged._managed_terminal_proved = True

        created = self._should_emit_creation(order, update)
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
            self._finish_tracker_creation(recorder, order, events[0][1], acknowledged=acknowledged)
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
    def _should_emit_creation(order, update):
        # A cancel by client ID can precede the first venue acknowledgement.
        # Persist the new binding once, even though the cancel still takes precedence.
        if order.preserve_pending_cancel and order.is_pending_cancel_confirmation:
            return (order.exchange_order_id is None and bool(update.exchange_order_id)
                    and update.client_order_id == order.client_order_id
                    and update.new_state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED))
        return order.is_pending_create and update.new_state not in (
            OrderState.PENDING_CREATE, OrderState.CANCELED, OrderState.FAILED, OrderState.PENDING_CANCEL,
        )

    def _note_creation(self, order, *, acknowledged=None):
        if order.current_state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED):
            observe_spot_quote_open(self._connector, order, acknowledged=acknowledged)
        self.logger().info(order.build_order_created_message())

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
