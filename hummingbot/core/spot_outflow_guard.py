"""Owner adapter for spot cashflow; recorder rows remain the only fill ledger."""
import asyncio
import logging
from collections import deque
from contextlib import contextmanager
from decimal import Decimal
from functools import partial
from itertools import islice
from time import perf_counter_ns
from types import SimpleNamespace

from aiohttp import ClientError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from hummingbot.connector.okx_order_status import FILL_PAGE_SIZE, fill_pages, order_status_data
from hummingbot.connector.okx_order_terms import OrderTerms
from hummingbot.core.admission_snapshot import spot_maker_fee
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee
from hummingbot.core.engine_diagnostics import observe_spot_buy_outflow
from hummingbot.core.event.events import BuyOrderCreatedEvent, MarketEvent
from hummingbot.core.okx_fill_proof import FillProofError, ProofRegressed, order_evidence
from hummingbot.core.order_submission_guard import (
    SPOT_ACK_STAGES,
    SpotOutflowBlocked,
    SpotOutflowPending,
    SubmissionBlocked,
    acknowledged_managed_order,
    matches_quote_scope,
    spot_create_awaiting_ack,
    spot_create_stage,
    spot_wallet_ack_key,
)
from hummingbot.core.spot_outflow import (
    ADVANCE_BATCH,
    MAX_FILLS,
    MAX_ORDER_FILLS,
    ZERO,
    SpotOutflowConfig,
    SpotOutflowPolicy,
    SpotOutflowProjection,
    checkpoint_buy_limit_enabled,
)
from hummingbot.core.spot_terminal_proof import committed_fill_receipt, committed_full_fill
from hummingbot.core.spot_wallet_policy import BuyObligations, ObligationState
from hummingbot.core.utils.read_retry import shutdown_order_read, transient_read
from hummingbot.model.order import Order
from hummingbot.model.trade_fill import TradeFill

OUTFLOW_AUTHORITY_REFRESH_SECONDS = .25
TERMINAL_BATCH_SIZE = 4
_COMMITTED_FULL_FILL = object()


@contextmanager
def _proof_stage(timing, field):
    started = perf_counter_ns()
    try:
        yield
    finally:
        timing[field] = timing.get(field, 0) + (perf_counter_ns() - started) // 1000


def _observe_status(connector, order, row):
    from hummingbot.core.automatic_recovery import decode_order_evidence

    try:
        state, amount = decode_order_evidence(connector, order, row, require_mode=True)
    except SubmissionBlocked as error:
        raise ValueError("Terminal order identity/terms mismatch") from error
    return order_evidence(order).observe(row, state, amount)


class SpotOutflowGuard:
    def __init__(self, owner, policy, *, on_terminal_pending=None, pacing_slices=1):
        self.pacing_slices = pacing_slices
        self.owner, self.policy = owner, policy
        self.config = SpotOutflowConfig.model_validate({key: value for key, value in policy.items() if key != "trading_pair"})
        self.binding = None
        self.projection = None
        self.pending = []
        self.pending_overflow = False
        self.orders = {}
        self._recorded_creations = {}
        # Insertion order is retry order. Failed proofs rotate behind orders
        # that have not had a turn; repeated observations do not reset it.
        self.terminal_pending = {}
        self._terminal_recheck: asyncio.Event | None = None
        self._terminal_arrival: asyncio.Event | None = None
        self.terminal_stages = {}
        self.terminal_failures = {}
        self._late_fill_commits = set()
        self._on_terminal_pending = on_terminal_pending
        self.initializing = False
        self._advance_lock = asyncio.Lock()
        self._clock_unverified = False
        self.reason_code = "spot_outflow_initializing"
        self.reset_buy_preview()

    def identity(self):
        from hummingbot.connector.okx_account_observations import account_identity
        try:
            return dict(**account_identity(self.owner.connectors), trading_pair=self.policy['trading_pair'])
        except ValueError as error:
            raise ValueError('spot_outflow_' + str(error)) from error

    def can_reuse_for_handoff(self, policy, row):
        projection = self.projection
        saved = (row['recovery_state'] or {}).get('spot_outflow') or {}
        if (projection is None or self.initializing or self._clock_unverified or self.reason_code or self.pending or self.pending_overflow
                or self.orders or self.terminal_pending or projection.reservations or projection.reason()
                or int(row['database_now'] * 1000) < projection.now_ms
                or self.policy != policy or saved.get('policy') != policy
                or self.binding is None or saved.get('binding') != self.binding
                or saved.get('coverage_start_ms') != projection.coverage_start_ms):
            return False
        try:
            return checkpoint_buy_limit_enabled(saved) == projection.config.buy_limit_enabled and self.identity() == self.binding
        except ValueError:
            return False

    def reset_buy_preview(self):
        """A replacement profile keeps the ledger but has different proposed sizes."""
        self.last_buy_denial = None
        self._denied_required = None

    async def initialize(self):
        if self.initializing:
            return False
        self.initializing = True
        self.reset_buy_preview()
        try:
            version = self.owner.version
            row = await self.owner._read_owner_async()
            if row['control_version'] != version:
                return False
            try:
                binding = self.identity()
            except ValueError as error:
                self.reason_code = str(error)
                if self.reason_code == "spot_outflow_binding_mismatch":
                    await self.owner._require_recovery_async(self.reason_code)
                return False
            previous = (row["recovery_state"] or {}).get("spot_outflow")
            if previous is not None and (previous.get("binding") != binding or previous.get("policy") != self.policy):
                self.reason_code = "spot_outflow_binding_mismatch"
                await self.owner._require_recovery_async(self.reason_code)
                return False
            now_ms = int(row["database_now"] * 1000)
            if previous is None:
                # Only the first binding reads the default from the pinned session.
                # A confirmed switch survives later catalogue changes and handoffs.
                catalogue = (row.get("mm_session") or {}).get("catalogue") or {}
                enabled = checkpoint_buy_limit_enabled(catalogue.get("spot_outflow") or {})

                def bind(connection, authority, state):
                    if authority['control_version'] != version:
                        return False, False
                    existing = state.get('spot_outflow')
                    if existing is not None:
                        if existing.get('binding') != binding or existing.get('policy') != self.policy:
                            raise SubmissionBlocked('spot_outflow policy changed during initialization')
                        return False, existing
                    legacy = connection.execute(select(Order.id).where(Order.market == 'okx').limit(1)).first() is not None
                    coverage = now_ms if legacy else now_ms - self.config.window_seconds * 1000
                    state['spot_outflow'] = dict(binding=binding, policy=self.policy, coverage_start_ms=coverage,
                                                 buy_limit_enabled=enabled)
                    return True, state['spot_outflow']

                previous = await self.owner._retry_recovery_write(bind)
                if not previous:
                    return False
            self.binding = binding
            try:
                self.config = self.config.model_copy(update={"buy_limit_enabled": checkpoint_buy_limit_enabled(previous)})
            except ValueError:
                self.reason_code = "spot_outflow_checkpoint_invalid"
                await self.owner._require_recovery_async(self.reason_code)
                return False
            try:
                projection = await asyncio.to_thread(self._load, previous["coverage_start_ms"], now_ms)
            except (SQLAlchemyError, OSError):
                await self.owner._read_owner_async(identity_only=True)
                self.reason_code = "spot_outflow_projection_unavailable"
                return False
            await self.owner._wait_owner_read()
            authority = await self.owner._read_owner_async()
            if authority['control_version'] != version or self.owner.version != version:
                return False
            for fill in self.pending:
                projection.add_fill(fill)
            if self.pending_overflow:
                projection.failure = "spot_outflow_projection_limit"
            self.pending.clear()
            self.projection = projection
            self._clock_unverified = False
            self.reason_code = None
            return True
        finally:
            self.initializing = False

    def _load(self, coverage, now_ms):
        projection = SpotOutflowProjection(self.config, self.policy["trading_pair"], coverage_start_ms=coverage,
                                           pacing_slices=self.pacing_slices)
        projection.advance(now_ms)
        columns = (TradeFill.market, TradeFill.symbol, TradeFill.order_id, TradeFill.exchange_trade_id,
                   TradeFill.timestamp, TradeFill.trade_type, TradeFill.price, TradeFill.amount, TradeFill.trade_fee)
        # Existing market/symbol/timestamp index; streamed once, never per tick/send.
        query = select(*columns).where(
            TradeFill.market == "okx", TradeFill.symbol == self.policy["trading_pair"],
            TradeFill.timestamp >= now_ms - self.config.window_seconds * 1000).limit(MAX_FILLS + 1)
        with self.owner.engine.connect().execution_options(yield_per=1000) as connection:
            for row in connection.execute(query).mappings():
                projection.add_fill(dict(row))
                if projection.failure:
                    break
        return projection

    async def advance_observation(self, row):
        """An order may have advanced the projection while the service handled this row."""
        projection = self.projection
        now_ms = int(row['database_now'] * 1000)
        floor = projection.now_ms
        if now_ms < floor:
            # One new owner proof distinguishes delivery order from a real
            # regression. Never clamp a regressed DB clock to the local clock.
            row = await self.owner.observe_state()
            if self.owner.spot_outflow is not self or self.projection is not projection:
                return row
            now_ms = int(row['database_now'] * 1000)
        if await self.advance(now_ms, observed_from_ms=floor):
            row = await self.owner.observe_state()  # Stop/version may change during catch-up.
        return row

    async def advance(self, now_ms, *, observed_from_ms=None):
        """Catch up on the owner loop; partial projections never authorize BUY."""
        async with self._advance_lock:
            projection, version = self.projection, self.owner.version
            if projection is None:
                return False
            # A second overtaking read must neither rewind time nor clear
            # an existing failure. The next service cycle will sample again.
            if observed_from_ms is not None and observed_from_ms <= now_ms < projection.now_ms:
                return False
            if not isinstance(now_ms, int) or now_ms < projection.now_ms:
                projection.advance(now_ms, max_work=ADVANCE_BATCH)
                return False
            target = projection.now_ms if projection.catching_up() else now_ms
            yielded = False
            next_check = 0
            loop = asyncio.get_running_loop()
            self._clock_unverified = self._catching_up()
            while self.projection is projection:
                projection.advance(target, max_work=ADVANCE_BATCH)
                if projection.clock_failure:
                    break
                complete = not projection.catching_up() and target >= now_ms
                if complete and not self._clock_unverified:
                    break
                self._clock_unverified = yielded = True
                await asyncio.sleep(0)
                if self.projection is not projection or self.owner.version != version or getattr(self.owner, 'shutdown_requested', False):
                    break
                if complete or loop.time() >= next_check:
                    # Check at the first yield, periodically during large catch-ups,
                    # and before releasing BUY admission at the end.
                    if complete:
                        await self.owner._wait_owner_read()
                    row = await self.owner._read_owner_async()
                    if (self.projection is not projection or self.owner.version != version or row['control_version'] != version
                            or (row['recovery_state'] or {}).get('halt') or getattr(self.owner, 'shutdown_requested', False)):
                        break
                    next_check = loop.time() + OUTFLOW_AUTHORITY_REFRESH_SECONDS
                if complete and not projection.catching_up():
                    self._clock_unverified = False
                    break
                # Apply queued arrivals at the previous clock before moving forward.
                target = projection.now_ms if projection.catching_up() else max(now_ms, projection.now_ms)
            return yielded

    def _catching_up(self):
        return self._clock_unverified or (self.projection is not None and self.projection.catching_up())

    def fill_committed(self, row):
        if row["market"] != "okx" or row["symbol"] != self.policy["trading_pair"]:
            return
        if self.projection is None or self.initializing:
            if len(self.pending) >= MAX_FILLS:
                self.reason_code = "spot_outflow_projection_limit"
                self.pending_overflow = True
            else:
                self.pending.append(row)
        else:
            self.projection.add_fill(row)

    def _identity_matches(self):
        try:
            current = self.identity()
        except ValueError as error:
            self.reason_code = str(error)
            return False
        if self.binding is not None and current != self.binding:
            self.reason_code = "spot_outflow_binding_mismatch"
            self.owner.require_recovery(self.reason_code)
            return False
        return True

    def binding_blocker(self, *, spot_order):
        if not self._identity_matches():
            return self.reason_code
        if spot_order and self.binding is None:
            # The first durable Spot intent would otherwise turn this account
            # into legacy history while the coverage baseline is still unset.
            return 'spot_outflow_initializing'
        return None

    def _require_bound_identity(self, *, spot_order):
        blocker = self.binding_blocker(spot_order=spot_order)
        if blocker == 'spot_outflow_initializing':
            raise SpotOutflowPending(blocker)
        if blocker:
            raise SubmissionBlocked(blocker)

    def _flat_fee(self, connector, order):
        base, quote = order.trading_pair.split("-")
        fee = spot_maker_fee(connector, base, quote, order.order_type, order.trade_type, order.amount, order.price)
        percent = Decimal(fee.percent)
        if not percent.is_finite() or abs(percent) > 1:
            raise ValueError("spot_outflow_fee_unavailable")
        token = fee.percent_token or (quote if isinstance(fee, AddedToCostTradeFee) else base)
        if percent and token not in (base, quote):
            raise ValueError("spot_outflow_fee_unavailable")
        if token == quote and percent > self.config.fee_allowance_rate:
            raise ValueError("spot_outflow_fee_allowance_insufficient")
        flat = ZERO
        for item in fee.flat_fees:
            amount = Decimal(item.amount)
            if not item.token or not amount.is_finite():
                raise ValueError("spot_outflow_fee_unavailable")
            if item.token == quote:
                flat += max(ZERO, amount)
        return flat

    def before_order(self, connector, order, row):
        self._check_order(connector, order, row, reserve=True)

    def _terminal_blocks_buy(self, connector=None):
        """A disabled cap can overlap proof of an empty cancel, never release its hold."""
        if not self.terminal_pending:
            return False
        if (self.config.buy_limit_enabled or self.projection is None or self.projection.config.buy_limit_enabled
                or self.terminal_failures or self.initializing or self.pending_overflow or self.pending or self._clock_unverified
                or self.owner.lost or self.owner.shutdown_requested or self.binding is None
                or not self.owner.mm_wallet_scope or self.owner.automatic_recovery.quarantined):
            return True
        from hummingbot.connector.markets_recorder import MarketsRecorder

        market = self.owner.connectors.get('okx')
        recorder = MarketsRecorder._shared_instance
        if (market is None or (connector is not None and market is not connector)
                or recorder is None or recorder.sql_manager.engine is not self.owner.engine
                or not recorder.sql_manager.persistence_healthy):
            return True
        try:
            if self.identity() != self.binding:
                return True
        except ValueError:
            return True
        # Re-evaluate every pending identity at each gate. Late trades, cache
        # eviction or a new proof failure invalidate the exception immediately.
        for key in self.terminal_pending:
            registered, order = self.orders.get(key, (None, None))
            hold = self.projection.reservations.get(key)
            if (registered is not market or order is None or order.client_order_id != key
                    or order.trade_type != TradeType.BUY or order.trading_pair != self.policy['trading_pair']
                    or hold is None or (hold.amount, hold.price) != (order.amount, order.price)
                    or market._order_tracker.order_event_lock(key).locked()
                    or not self._committed_empty_cancel(recorder, market, order, scope=self.owner.mm_wallet_scope)):
                return True
        return False

    def terminal_recheck_for(self, order):
        """A local BUY can wait for a peer's proof, never its own or a failed proof."""
        if (not self.terminal_pending or self.terminal_failures or self.reason_code
                or getattr(order, '_managed_before_transport', False) is not True
                or order.trade_type != TradeType.BUY or order.trading_pair != self.policy['trading_pair']
                or order.order_type != OrderType.LIMIT_MAKER or not order.is_pending_create
                or order.exchange_order_id or order.client_order_id in self.terminal_pending
                or not self._terminal_blocks_buy()):
            return None
        if self._terminal_recheck is None:
            self._terminal_recheck = asyncio.Event()
        return self._terminal_recheck

    def _check_order(self, connector, order, row, *, reserve=False, dispatch=False):
        self._require_bound_identity(spot_order=connector.name == 'okx')
        if connector.name != "okx" or order.trade_type != TradeType.BUY:
            return
        if not dispatch:
            if row.get('_outflow_observation_overtaken'):
                raise SpotOutflowPending('spot_outflow_projection_catching_up')
            now_ms = int(row['database_now'] * 1000)
            if self.projection is not None and (not self._catching_up() or now_ms < self.projection.now_ms):
                self.projection.advance(now_ms, max_work=ADVANCE_BATCH)
        self._mark_terminal_orders()
        try:
            if order.trading_pair != self.policy["trading_pair"] or order.order_type != OrderType.LIMIT_MAKER:
                raise ValueError("spot_outflow_order_scope_unavailable")
            if self.projection is None or self.reason_code:
                raise ValueError(self.reason_code or "spot_outflow_initializing")
            if self._catching_up():
                if self.projection.failure or self.projection.clock_failure:
                    raise ValueError(self.projection.reason())
                self.last_buy_denial = 'spot_outflow_projection_catching_up'
                raise SpotOutflowPending(self.last_buy_denial)
            if order.client_order_id in self.terminal_pending or self._terminal_blocks_buy(connector):
                self.last_buy_denial = 'spot_outflow_reconciling'
                error = SpotOutflowPending(self.last_buy_denial)
                if not dispatch:
                    error.terminal_recheck = self.terminal_recheck_for(order)
                raise error
            flat = self._flat_fee(connector, order)
            amount, price = Decimal(order.amount), Decimal(order.price)
            if any(not value.is_finite() or value <= ZERO for value in (amount, price)):
                raise ValueError("spot_outflow_order_terms_unavailable")
            existing = self.projection.reservations.get(order.client_order_id)
            if not reserve and existing is None:
                raise SubmissionBlocked("spot_outflow reservation is missing")
            if existing is not None and (existing.amount, existing.price, existing.flat_fee) != (amount, price, flat):
                raise ValueError("spot_outflow_order_terms_changed")
            # Only intent admission can create a hold. Both transport checks
            # must find the original terms and count the existing hold once.
            if reserve:
                covered = self.projection.reserve(order, flat)
            else:
                covered = self.projection.reason() is None and self.projection.within_limit()
            if not covered:
                reason = self.projection.reason()
                if reason:
                    raise ValueError(reason)
                if not self.config.buy_limit_enabled:
                    raise ValueError("spot_outflow_projection_limit")
                self._denied_required = (self.projection.required_quote(amount, price, flat)
                                         if existing is None else None)
                self.last_buy_denial = "spot_outflow_limit"
                raise SpotOutflowBlocked(self.last_buy_denial)
        except (ValueError, TypeError, ArithmeticError) as error:
            self.last_buy_denial = str(error)
            raise SubmissionBlocked(self.last_buy_denial) from None
        self.reset_buy_preview()
        if reserve:
            self.orders[order.client_order_id] = (connector, order)

    def _preview_order(self, amount, price):
        return SimpleNamespace(trading_pair=self.policy["trading_pair"], amount=amount, price=price,
                               order_type=OrderType.LIMIT_MAKER, trade_type=TradeType.BUY)

    def _preview_cost(self, connector, order):
        amount, price = Decimal(order.amount), Decimal(order.price)
        if any(not value.is_finite() or value <= ZERO for value in (amount, price)):
            raise ValueError('spot_outflow_order_terms_unavailable')
        flat = self._flat_fee(connector, order)
        return self.projection.required_quote(amount, price, flat), flat

    def unreserved_buy_quote(self, connector, queued):
        """Price earlier BUYs between executor publication and intent reservation, once per preview batch."""
        if self.projection is None or self.reason_code:
            return ZERO  # preview_candidate reports the authoritative denial.
        pair = self.policy['trading_pair']
        total = ZERO
        try:
            tracked = connector.in_flight_orders
            held = self.projection.reservations
            pending = {entry.id: entry for entry, identity in queued
                       if identity is None or identity not in tracked and identity not in held}
            for order in tracked.values():
                if order.trade_type != TradeType.BUY or order.trading_pair != pair:
                    continue
                # A stale initial executor report may already have a native order.
                scope = getattr(order, '_local_quote_scope', None)
                if isinstance(scope, tuple) and len(scope) == 4 and matches_quote_scope(
                        order, pending.get(scope[2]), scope[0]):
                    pending.pop(scope[2])
                if order.current_state == OrderState.PENDING_CREATE and order.client_order_id not in held:
                    total += self._preview_cost(connector, order)[0]
            for entry in pending.values():
                order = self._preview_order(entry.amount, entry.entry_price)
                total += self._preview_cost(connector, order)[0]
            return total
        except (ArithmeticError, ValueError, TypeError, AttributeError, LookupError, SubmissionBlocked):
            return None

    def preview(self, connector, amount, price, quote_scope=None, *, planned_quote=ZERO):
        """Return the cost of a feasible proposal without creating a reservation."""
        cost, _ = self.preview_with_reason(connector, amount, price, quote_scope, planned_quote=planned_quote)
        return cost

    def preview_with_reason(self, connector, amount, price, quote_scope=None, *, planned_quote=ZERO):
        """Return the cost or the exact denial from the same read-only preview."""
        cost, reason, _ = self.preview_candidate(connector, amount, price, quote_scope, planned_quote=planned_quote)
        return cost, reason

    def preview_candidate(self, connector, amount, price, quote_scope=None, *, planned_quote=ZERO, fit=None):
        """Size an unsent proposal once against a single view of the rolling and pacing windows."""
        self._mark_terminal_orders()
        if not self._identity_matches() or self.projection is None or self.reason_code:
            reason = self.reason_code or 'spot_outflow_initializing'
        else:
            reason = self.projection.reason()
            if reason is None:
                if self._clock_unverified:
                    reason = 'spot_outflow_projection_catching_up'
                elif self._terminal_blocks_buy(connector):
                    reason = 'spot_outflow_reconciling'
        if reason is not None:
            self._denied_required = None
            if quote_scope is not None:
                observe_spot_buy_outflow(*quote_scope, reason)
            return None, reason, amount
        order = self._preview_order(amount, price)
        try:
            required, flat = self._preview_cost(connector, order)
            available = self.projection.available_quote()
            if available is not None and fit is not None and planned_quote + required > available > planned_quote + flat:
                smaller = fit(self.projection.funded_notional(available - planned_quote, flat))
                if smaller is not None and ZERO < smaller < amount:
                    order.amount = amount = smaller
                    # Both the flat fee and the percentage estimate may depend on the new size.
                    required, _ = self._preview_cost(connector, order)
            allowed = available is None or planned_quote + required <= available
            # Do not forecast speculative levels which depend on another proposal.
            self._denied_required = required if not allowed and not planned_quote else None
        except (ValueError, TypeError, ArithmeticError):
            self.last_buy_denial = "spot_outflow_fee_unavailable"
            if quote_scope is not None:
                observe_spot_buy_outflow(*quote_scope, self.last_buy_denial)
            return None, self.last_buy_denial, amount
        self.last_buy_denial = None if allowed else "spot_outflow_limit"
        if quote_scope is not None:
            observe_spot_buy_outflow(
                *quote_scope, self.last_buy_denial,
                used=None if available is None else self.config.max_net_outflow_quote - available + planned_quote,
                cap=self.config.max_net_outflow_quote if self.config.buy_limit_enabled else None, required=required,
            )
        return (required if allowed else None), self.last_buy_denial, amount

    def authorize(self, data, row, *, dispatch=False):
        self._require_bound_identity(spot_order=data.get('instId') == self.policy['trading_pair'])
        client_id = data.get("clOrdId")
        if client_id in self.orders:
            connector, order = self.orders[client_id]
            terms = OrderTerms.tracked(order, perpetual=False)
            if (terms.side != "buy" or terms.native_type != "post_only"
                    or not terms.matches_request(connector, order.trading_pair, data)):
                raise SubmissionBlocked("spot_outflow order terms changed after reservation")
            self._check_order(connector, order, row, dispatch=dispatch)
        elif data.get("instId") == self.policy["trading_pair"] and data.get("side") == "buy":
            raise SubmissionBlocked("spot_outflow reservation is missing")

    def release_unsent(self, client_id):
        if self.projection is not None:
            self.projection.release_unsent(client_id)
        self._forget_terminal_order(client_id)

    def creation_committed(self, connector, event):
        retained = self.orders.get(event.order_id)
        if retained is not None and retained[0] is connector:
            # Publish an immutable snapshot of the committed terms. The
            # event itself is also forwarded to connector listeners.
            terms = (event.exchange_order_id, event.trading_pair, event.type,
                     event.amount, event.price, event.creation_timestamp)
            scope = getattr(self.owner, 'intent_scopes', {}).get(event.order_id)
            previous = self._recorded_creations.get(event.order_id)
            if previous is not None:
                # A duplicate after intent pruning cannot erase the original
                # scope. A conflicting callback cannot rebind an existing ACK.
                original, recorded_terms, original_scope = previous
                scope = (original_scope if original is retained[1] and recorded_terms == terms
                         and scope in (None, original_scope) else None)
            self._recorded_creations[event.order_id] = (retained[1], terms, scope)

    def _creation_matches(self, order, scope=None):
        recorded, terms, original_scope = self._recorded_creations.get(order.client_order_id, (None, None, None))
        return (recorded is order and (scope is None or original_scope == scope)
                and terms == (order.exchange_order_id, order.trading_pair, order.order_type,
                              order.amount, order.price, order.creation_timestamp))

    def buy_obligations(self, connector, book):
        """Join the frozen tracker terms to committed holds once, without reserving again."""
        projection = self.projection
        if self.terminal_pending or projection is None:
            return BuyObligations()
        orders = []
        venue_ids = set()
        for key, venue_id, pair, side, _, _ in book.terms:
            if pair != self.policy['trading_pair'] or not venue_id or venue_id in venue_ids:
                return BuyObligations()
            venue_ids.add(venue_id)
            if side == TradeType.BUY:
                orders.append(connector.in_flight_orders[key])
            elif side != TradeType.SELL:
                return BuyObligations()
        keys = {order.client_order_id for order in orders}
        if keys != self.orders.keys() or keys != projection.reservations.keys():
            return BuyObligations()
        if not orders:
            return self._zero_buy_obligations(connector)
        scope = self._recorded_creations.get(orders[0].client_order_id, (None, None, None))[2]
        if not scope or not scope[0] or scope[1] is None or book.scope[2] not in (None, scope):
            return BuyObligations()
        principal = sum((order.amount * order.price for order in orders), ZERO)
        cost = self.retained_buy_cost(connector, orders, scope, principal)
        if cost is None or not ZERO < principal <= cost:
            return BuyObligations()
        return BuyObligations(ObligationState.VERIFIED, principal, cost, None)

    def _zero_buy_obligations(self, connector):
        owner = self.owner
        scope = owner.mm_wallet_scope
        if (not scope or not scope[0] or scope[1] is None or owner.generation is None or not owner.owner_uuid
                or owner.spot_outflow is not self or owner.shutdown_requested or owner.automatic_recovery.quarantined
                or owner.active_intents or owner.sent_intents or owner._unresolved_intent_batch or owner.cleanup_intents
                or owner.submission_tasks or owner.transport_tasks or owner.terminal_tasks or owner._order_receipts
                or self._recorded_creations or self.terminal_failures or self._late_fill_commits
                or self.reason_code or self.initializing or self.pending or self.pending_overflow or self._clock_unverified
                or self.projection.reason() or self.projection.future_costs or self.binding is None or self.identity() != self.binding):
            return BuyObligations()
        for order in connector.in_flight_orders.values():
            ack = getattr(order, '_spot_wallet_ack', None)
            if not ack or ack[2] != scope or ack != spot_wallet_ack_key(owner, order, settled_scope=scope):
                return BuyObligations()
        if any(not connector._settled_cache_entry(order) for order in connector._order_tracker.cached_orders.values()):
            return BuyObligations()
        return BuyObligations(ObligationState.PROVED_ZERO, ZERO, ZERO, None)

    def _reserved_cancellations(self, connector, orders, retired_buys, inventory_headroom):
        """Charge each zero-fill BUY once across the native cancellation commit."""
        if inventory_headroom is None or not inventory_headroom.is_finite():
            return None
        canceled = []
        resident = {order.client_order_id: order for order in orders}
        for key in self.terminal_pending:
            _, order = self.orders.get(key, (None, None))
            if order is None or order.client_order_id != key:
                return None
            if key in connector.in_flight_orders:
                # Prefetch runs under the event lock before the recorder
                # detaches this order. Its executor still charges both caps.
                if (resident.get(key) is not order or connector.in_flight_orders[key] is not order
                        or (retired_buys and key in retired_buys)
                        or order.current_state not in (OrderState.OPEN, OrderState.PENDING_CANCEL)
                        or not self._recording_empty_cancel(connector, order)):
                    return None
                continue
            if order.current_state != OrderState.CANCELED:
                return None
            evidence = getattr(order, '_recovery_evidence', None)
            if evidence is None or not evidence.matches_unfilled(order.exchange_order_id, OrderState.CANCELED):
                return None
            if retired_buys and key in retired_buys:
                if retired_buys[key] is not order:
                    return None
            else:
                inventory_headroom -= order.amount
                if inventory_headroom < 0:
                    return None
            canceled.append(order)
        return canceled

    def _handoff_buy_debit(self, connector, order, scope):
        """Price a full BUY against the wallet even after its hold moves to net outflow."""
        key = order.client_order_id
        projection = self.projection
        hold = projection.reservations.get(key)
        registered, original = self.orders.get(key, (None, None))
        if (order.trade_type != TradeType.BUY or order.order_type != OrderType.LIMIT_MAKER
                or order.trading_pair != projection.pair or order.executed_amount_base != order.amount
                or not 0 < len(order.order_fills) <= MAX_ORDER_FILLS):
            return None
        flat = self._flat_fee(connector, order)
        if registered is not None:
            if (registered is not connector or original is not order or not self._creation_matches(order, scope)
                    or hold is None or (hold.amount, hold.price, hold.flat_fee) != (order.amount, order.price, flat)):
                return None
        elif (order.current_state != OrderState.FILLED or key in self.terminal_pending
              or hold is not None and hold.terminal_amount != order.amount):
            return None

        debit = ZERO
        for identity, trade in order.order_fills.items():
            saved = committed_fill_receipt(projection, connector, order, identity, trade)
            if saved is None:
                return None
            debit += Decimal(saved[2])
        return max(debit, projection.required_quote(order.amount, order.price, flat))

    def retained_buy_cost(self, connector, orders, scope, buy_notional, *, local_entries=None,
                          retired_buys=None, inventory_headroom=None, filled_buys=()):
        """Read-only cost of resident orders. Never admit, acknowledge or reserve an order here."""
        projection = self.projection
        if (not orders or projection is None or self.reason_code or self.initializing or self.terminal_failures
                or self.pending or self.pending_overflow or self._clock_unverified or projection.reason()
                or self.binding is None or self.identity() != self.binding):
            return None
        remaining = buy_notional
        local_cost = ZERO
        seen = set()
        has_live_exposure = False
        # A fill handoff may protect only acknowledged, unfilled peers. Do
        # not mix it with pending creates or independent cancellation proofs.
        wallet_cost = ZERO
        if filled_buys:
            if local_entries or retired_buys or any(o.current_state != OrderState.OPEN for o in orders):
                return None
            for filled in filled_buys:
                debit = self._handoff_buy_debit(connector, filled, scope)
                if debit is None or filled.client_order_id in seen:
                    return None
                seen.add(filled.client_order_id)
                remaining -= filled.amount * filled.price
                wallet_cost += debit
            if not self.terminal_pending.keys() <= seen or not projection.future_costs.keys() <= seen:
                return None
        # Preview and dispatch stay blocked during reconciliation.
        elif self.terminal_pending:
            canceled = self._reserved_cancellations(connector, orders, retired_buys, inventory_headroom)
            if canceled is None:
                return None
            orders = [*orders, *canceled]
        venue_ids = set()
        for order in orders:
            key = order.client_order_id
            if (key in seen or order.trading_pair != self.policy['trading_pair'] or order.trade_type != TradeType.BUY
                    or order.order_type != OrderType.LIMIT_MAKER or order.order_fills
                    or order.executed_amount_base or order.executed_amount_quote):
                return None
            seen.add(key)
            if order.exchange_order_id:
                if order.exchange_order_id in venue_ids:
                    return None
                venue_ids.add(order.exchange_order_id)
            registered, original = self.orders.get(key, (None, None))
            hold = projection.reservations.get(key)
            entry = local_entries.get(key) if local_entries else None
            if entry is not None:
                stage = spot_create_stage(connector, order, *scope, entry=entry)
                if stage in SPOT_ACK_STAGES and matches_quote_scope(order, entry, scope):
                    # The first order on a ladder need not have an OPEN peer.
                    # It must itself have a registered, fee-inclusive hold below.
                    has_live_exposure = True
                elif stage not in ('before_send', 'recording_send'):
                    return None
                if key not in self.owner.active_intents:
                    # No durable hold yet. Replace only this local principal
                    # with its fee-inclusive cost, without mutating the projection.
                    if hold is not None or registered is not None:
                        return None
                    remaining -= order.amount * order.price
                    local_cost += projection.required_quote(order.amount, order.price, self._flat_fee(connector, order))
                    continue
            if (registered is not connector or original is not order
                    or hold is None or hold.committed or hold.seen or hold.terminal_amount is not None
                    or key in projection.future_costs
                    or (hold.amount, hold.price, hold.flat_fee) != (order.amount, order.price, self._flat_fee(connector, order))):
                return None
            if order.current_state == OrderState.OPEN or key in self.terminal_pending:
                if (not isinstance(order.exchange_order_id, str) or not order.exchange_order_id.strip()
                        or not self._creation_matches(order, scope)):
                    return None
                has_live_exposure |= order.current_state == OrderState.OPEN and key not in self.terminal_pending
            elif (order.current_state != OrderState.PENDING_CREATE or key in self._recorded_creations
                  or (entry is None and not spot_create_awaiting_ack(connector, order, *scope))):
                return None
            if order.current_state != OrderState.CANCELED or retired_buys and key in retired_buys:
                remaining -= hold.amount * hold.price
            if filled_buys:
                wallet_cost += projection.required_quote(hold.amount, hold.price, hold.flat_fee)
        if filled_buys:
            # The cap already charges each fill as reserved or spent. The
            # wallet must independently cover every original debit exactly once.
            if (not has_live_exposure or remaining != ZERO or not self.orders.keys() <= seen
                    or not projection.reservations.keys() <= seen or not projection.within_limit()):
                return None
            return wallet_cost
        # The projection already charges fees and all live BUY reservations.
        # Also charge any unmatched proposal budget while it drains.
        return projection.covered_reservation(remaining + local_cost) if has_live_exposure and remaining >= ZERO else None

    def mark_terminal_pending(self, client_id):
        first = not self.terminal_pending
        if client_id in self.terminal_pending:
            return
        self.terminal_pending[client_id] = None
        if self._terminal_arrival is not None:
            self._terminal_arrival.set()
        if first and self._on_terminal_pending is not None:
            self._on_terminal_pending(terminal_guard=self)

    def _recording_empty_cancel(self, connector, order):
        key = order.client_order_id
        registered, retained = self.orders.get(key, (None, None))
        return (registered is connector and retained is order and self._creation_matches(order)
                and not self.owner.lost and not self.owner.shutdown_requested and self.owner.connectors.get('okx') is connector
                and getattr(order, '_managed_recovery_order', False) is True
                and order.is_open and order.exchange_order_id and not order.is_pending_create
                and not (order.order_fills or order.executed_amount_base or order.executed_amount_quote)
                and getattr(order, '_managed_terminal_proved', False) is True
                and order_evidence(order).matches_unfilled(order.exchange_order_id, OrderState.CANCELED)
                and connector._order_tracker.order_event_lock(key).locked())

    def prefetch_cancel(self, connector, order):
        """Wake the normal bounded workers while this order's event lock fences the native write."""
        if (self._on_terminal_pending is not None and self.owner.spot_outflow is self
                and self.owner.allow_new_orders and not self.owner.automatic_recovery.active
                and not self.reason_code and not self.terminal_failures and self._recording_empty_cancel(connector, order)):
            self.mark_terminal_pending(order.client_order_id)

    def terminal_committed(self, connector, order):
        identity = order.client_order_id
        retained = self.orders.get(identity)
        if retained is not None and retained[0] is connector and retained[1] is order and order.is_done:
            # A full execution makes is_done true before the native FILLED
            # transition commits. A running worker may already be reading REST.
            if identity in self.terminal_pending and order.current_state == OrderState.FILLED:
                self._late_fill_commits.add(identity)
                if self._on_terminal_pending is not None and self.has_local_retry():
                    self._on_terminal_pending(terminal_guard=self)
                return
            self.mark_terminal_pending(identity)
            if (self._terminal_recheck is not None and not self.config.buy_limit_enabled
                    and order.current_state == OrderState.CANCELED):
                # Recheck after the tracker releases this order's event lock.
                asyncio.get_running_loop().call_soon(self._wake_if_unblocked)

    def _local_retry(self, identity):
        return self.terminal_failures.get(identity) in (
            ('fill_coverage', 'ValueError'), ('recording', 'not_terminal'))

    def has_local_retry(self):
        return not self.reason_code and any(self._local_retry(key) for key in self._late_fill_commits)

    async def reconcile_late_commits(self, can_recheck):
        """Recheck committed receipts only. Never retry exchange I/O during backoff."""
        # Bound the pass to existing failures, but accept their notifications
        # while another receipt awaits the asynchronous ownership check.
        eligible = {key for key in self.terminal_failures if self._local_retry(key)}
        while can_recheck() and (ready := eligible & self._late_fill_commits):
            identity = ready.pop()
            eligible.remove(identity)
            self._late_fill_commits.remove(identity)
            if await self._confirm_committed_fill(identity):
                self._forget_terminal_order(identity)
        return not self.terminal_pending

    def _mark_terminal_orders(self):
        for client_id, (_, order) in self.orders.items():
            if order.is_done:
                self.mark_terminal_pending(client_id)

    async def _live_proofs(self, candidates, verify, can_join, followup_limit):
        """Reuse idle workers across bounded batches without retrying an identity."""
        from hummingbot.core.automatic_recovery import MAX_RECOVERY_WORKERS, run_recovery_workers

        ready = deque(candidates)
        claimed = set(candidates)
        active = 0
        arrival = self._terminal_arrival = asyncio.Event()
        remaining_turns = len(range(0, followup_limit, TERMINAL_BATCH_SIZE))

        def replenish():
            nonlocal followup_limit, remaining_turns
            if not can_join():
                return False
            # After the original slots, charge every identity to the ladder
            # budget. Only starting a new serial batch costs a turn. Sparse
            # arrivals using idle slots still overlap the outstanding proof.
            spare = max(0, MAX_RECOVERY_WORKERS - len(claimed)) if active else 0
            limit = spare or (min(TERMINAL_BATCH_SIZE, followup_limit) if remaining_turns else 0)
            if not limit:
                return False
            fresh = (key for key in self.terminal_pending if key not in claimed)
            ready.extend(islice(fresh, limit))
            if ready:
                claimed.update(ready)
                if not spare:
                    followup_limit -= len(ready)
                    if not active:
                        remaining_turns -= 1
            return True

        async def worker(_):
            nonlocal active
            while True:
                # A peer may have failed or the owner stopped since these
                # optional reads were queued. Leave them for the next poll.
                if ready and ready[0] not in candidates and not can_join():
                    return
                if not ready:
                    if not replenish():
                        return
                    if not ready:
                        if not active:
                            return
                        arrival.clear()
                        await arrival.wait()
                        continue
                identity = ready.popleft()
                active += 1
                try:
                    await verify(identity)
                finally:
                    active -= 1
                    if not active:
                        arrival.set()

        try:
            await run_recovery_workers(range(MAX_RECOVERY_WORKERS), worker)
        finally:
            self._terminal_arrival = None

    async def reconcile_terminal(self, *, all_orders=False, deferred=(), retry_deadline=None, can_join=None,
                                 followup_limit=0):
        """Reconcile a bounded batch and report when it drains terminal work."""
        from hummingbot.core.automatic_recovery import run_recovery_workers

        for client_id, (_, order) in self.orders.items():
            if order.is_done or all_orders:
                self.mark_terminal_pending(client_id)
        candidates = tuple(islice((identity for identity in self.terminal_pending if identity not in deferred),
                                  MAX_FILLS if all_orders else TERMINAL_BATCH_SIZE))
        confirm = self._confirm if retry_deadline is None else partial(self._confirm, retry_deadline=retry_deadline)

        async def verify(client_id):
            if client_id not in self.terminal_pending:
                return  # An earlier awaited proof may have removed an unsent order.
            # Rotate before awaiting so failures and cancellation retain proof
            # obligations without monopolizing the next bounded polling batch.
            self.terminal_pending.pop(client_id)
            self.terminal_pending[client_id] = None
            try:
                if not await self._confirm_committed_fill(client_id):
                    async with asyncio.timeout(10):
                        confirmed = await confirm(client_id)
                    if not confirmed:
                        self._terminal_failure(client_id, 'not_terminal')
                        return
            except (ValueError, OSError, KeyError, ArithmeticError, ClientError) as error:
                if isinstance(error, ClientError) and not transient_read(error):
                    raise
                self._terminal_failure(client_id, type(error).__name__)
                return  # Retain the reservation and explicit BUY-only wait.
            self._forget_terminal_order(client_id)

        if (can_join is not None and not all_orders and not deferred and retry_deadline is None
                and candidates):
            await self._live_proofs(candidates, verify, can_join, followup_limit)
        elif candidates:
            await run_recovery_workers(candidates, verify)
        if all_orders and set(self.terminal_pending) - set(deferred):
            raise SubmissionBlocked("spot_outflow terminal fill reconciliation is incomplete")
        return bool(candidates and not self.terminal_pending)

    async def _confirm_committed_fill(self, client_id):
        from hummingbot.connector.markets_recorder import MarketsRecorder
        connector, order = self.orders[client_id]
        if order.current_state != OrderState.FILLED:
            return False
        await self.owner._read_owner_async(identity_only=True)
        registered, retained = self.orders.get(client_id, (None, None))
        if (self.owner.spot_outflow is not self or registered is not connector
                or retained is not order or order.client_order_id != client_id):
            return False
        evidence = order_evidence(order)
        if evidence.conflicts:
            return False  # A late local commit cannot resolve contradictory signed evidence.
        try:
            evidence.require_progress(order.exchange_order_id, order.current_state, order.executed_amount_base)
            evidence.require_coverage(order.order_fills)
        except (ProofRegressed, FillProofError):
            return False
        recorder = MarketsRecorder._shared_instance
        if (self.reason_code is not None or recorder is None or recorder.sql_manager.engine is not self.owner.engine
                or not self._identity_matches() or not committed_full_fill(self.projection, connector, order)):
            return False
        recorder.sql_manager.assert_persistence_healthy()
        self.projection.confirm_terminal(client_id, order.amount)
        return True

    async def refresh_canceled_order(self, connector, order, *, retry_deadline=None, limiter=None):
        """One fresh strong proof can serve shutdown and this cash reservation.

        Only an exact retained Spot BUY with a venue ID is supported. A cancel
        ACK may still be queued locally; the fresh venue proof, not that local
        state, establishes termination. No proof crosses checkpoint phases.
        """
        retained = self.orders.get(order.client_order_id)
        if (connector.name != 'okx' or order.trade_type != TradeType.BUY or not order.exchange_order_id
                or order.current_state not in (OrderState.CANCELED, OrderState.PENDING_CANCEL,
                                               OrderState.OPEN, OrderState.PARTIALLY_FILLED)
                or retained is None or retained[0] is not connector or retained[1] is not order):
            return False
        await self._check_terminal_identity(connector, order)
        self.mark_terminal_pending(order.client_order_id)
        try:
            if not await self._confirm(order.client_order_id, apply_terminal=True, retry_deadline=retry_deadline,
                                       limiter=limiter):
                return False
        except ProofRegressed:
            return False  # Stale data retains the native polling path.
        self._forget_terminal_order(order.client_order_id)
        return True

    async def _check_terminal_identity(self, connector, order):
        # Share an in-flight read of the dedicated owner session. A busy
        # recorder pool must not turn a provable cancellation into a HALT.
        await self.owner._read_owner_async(identity_only=True)
        retained = self.orders.get(order.client_order_id, (None, None))
        if not self._identity_matches() or retained[0] is not connector or retained[1] is not order:
            raise SubmissionBlocked('spot_outflow terminal order/account identity changed')

    def _forget_terminal_order(self, client_id):
        # Projection reservations are retired only by confirm_terminal/advance,
        # including committed fills whose exchange timestamp is still future.
        self.terminal_pending.pop(client_id, None)
        self.orders.pop(client_id, None)
        self._recorded_creations.pop(client_id, None)
        self.terminal_stages.pop(client_id, None)
        self.terminal_failures.pop(client_id, None)
        self._late_fill_commits.discard(client_id)
        self._wake_if_unblocked()

    def _wake_if_unblocked(self):
        if self._terminal_recheck is not None and not self._terminal_blocks_buy():
            self._wake_terminal_waiters()

    def _wake_terminal_waiters(self):
        # A later batch gets a new event, even if an earlier waiter is
        # still releasing the writer slot. Only the next gate can authorize.
        if self._terminal_recheck is not None:
            self._terminal_recheck.set()
            self._terminal_recheck = None

    def _terminal_failure(self, client_id, error_type):
        if client_id not in self.terminal_pending:
            self.terminal_stages.pop(client_id, None)
            self.terminal_failures.pop(client_id, None)
            return
        stage = self.terminal_stages.get(client_id, 'unavailable')
        failure = stage, error_type
        if self.terminal_failures.get(client_id) != failure:
            logging.getLogger(__name__).warning(
                'Spot terminal proof waiting order_id=%s stage=%s type=%s', client_id, stage, error_type,
                extra={'event': 'spot_terminal_proof_wait', 'reason_code': 'spot_outflow_terminal_' + stage,
                       'error_type': error_type, 'scope': 'spot_outflow'})
        self.terminal_failures[client_id] = failure
        self._wake_terminal_waiters()

    def terminal_reason_code(self):
        """Return an actual proof failure, not merely unattempted bounded work."""
        for client_id in self.terminal_pending:
            failure = self.terminal_failures.get(client_id)
            if failure:
                return 'spot_outflow_terminal_' + failure[0]
        return None

    async def _read_terminal_proof(self, connector, order, *, apply_terminal, retry_deadline, limiter, timing):
        from hummingbot.core.automatic_recovery import order_fill_request

        client_id = order.client_order_id
        if order.trade_type != TradeType.BUY or order.order_type != OrderType.LIMIT_MAKER or not order.exchange_order_id:
            raise ValueError("Terminal order identity/terms mismatch")
        prefetch = (not apply_terminal and retry_deadline is None and not order.is_done
                    and self._recording_empty_cancel(connector, order))
        if prefetch:
            timing['proof_cancel_prefetch'] = True

        async def read(fetch, *args, **kwargs):
            response = await shutdown_order_read(fetch, *args, deadline=retry_deadline, limiter=limiter, **kwargs)
            if prefetch:
                # Do not apply either speculative response to the live evidence
                # before the tracker publishes its commit. The second status
                # request still follows the complete history and native write.
                from hummingbot.connector.markets_recorder import MarketsRecorder
                async with connector._order_tracker.order_event_lock(client_id):
                    recorder = MarketsRecorder._shared_instance
                    if recorder is None or not self._committed_empty_cancel(recorder, connector, order):
                        raise ValueError('Cancellation changed before terminal verification')
            return response

        request_page = order_fill_request(connector, order)
        evidence = order_evidence(order)
        conflicts = evidence.conflicts
        status_ready = asyncio.Event()

        async def scan():
            with _proof_stage(timing, 'proof_fills_us'):
                return await self._terminal_fills(connector, order, partial(read, request_page), evidence, status_ready)

        self.terminal_stages[client_id] = 'order_read'
        # Validate the first page as it arrives, even if the concurrent status
        # fails. Only a verified terminal status permits reading further pages.
        fetch = asyncio.create_task(scan()) if apply_terminal or order.is_done or prefetch else None
        try:
            with _proof_stage(timing, 'proof_status_us'):
                first = order_status_data(await read(connector._request_order_update, order))
            # A signed partial fill is a lower bound even if the history endpoint still lags.
            self.terminal_stages[client_id] = 'order_identity'
            progress = _observe_status(connector, order, first)
            if progress.state not in (OrderState.FILLED, OrderState.CANCELED):
                self.terminal_stages[client_id] = 'order_terminal'
                return None
            expected_amount = progress.filled
            self.terminal_stages[client_id] = 'fills_read'
            status_ready.set()
            fills, total = await fetch if fetch is not None else await scan()
        finally:
            if fetch is not None:
                fetch.cancel()
                await asyncio.gather(fetch, return_exceptions=True)
        # A full native fill can commit while REST is still reading a short
        # page. Reuse the same receipt proof as at worker entry. A cancellation
        # or a partial execution still requires a fresh, complete REST proof.
        loop = asyncio.get_running_loop()
        full = (not apply_terminal and progress.state == OrderState.FILLED and expected_amount == order.amount)

        async def committed_during_read():
            return (full and self.orders.get(client_id, (None, None))[1] is order
                    and committed_full_fill(self.projection, connector, order)
                    and await self._confirm_committed_fill(client_id))

        # Either stream can lead. Give a lagging fills page one bounded
        # visibility retry on the first live pass, never on every backoff.
        delays = [0, .15] if fetch is not None else [.15]
        if (full and ((order.current_state == OrderState.FILLED and order.executed_amount_base < expected_amount)
                      or (order.is_open and order.executed_amount_base == expected_amount
                          and acknowledged_managed_order(order)))
                and client_id not in self.terminal_failures and retry_deadline is None and self.owner.allow_new_orders
                and not evidence.conflicts and not evidence.unresolved_ids):
            delays.append(.25)
        for delay in (*delays, None):
            if len(fills) >= FILL_PAGE_SIZE or total >= expected_amount:
                break
            self.terminal_stages[client_id] = 'fill_coverage'
            if await committed_during_read():
                return _COMMITTED_FULL_FILL
            if delay is None:
                break
            if delay:
                if retry_deadline is not None and loop.time() + delay >= retry_deadline:
                    break
                await asyncio.sleep(delay)
                if retry_deadline is not None and loop.time() >= retry_deadline:
                    break
                if await committed_during_read():
                    return _COMMITTED_FULL_FILL
            fills, total = await scan()
        self.terminal_stages[client_id] = 'fill_coverage'
        if total != expected_amount or not evidence.covered_by(fills):
            raise ValueError("Terminal cumulative fills are incomplete")
        # A complete REST page can race the same durable native receipt as
        # a lagging page. Reuse it only after validating both concurrent reads.
        # Partial fills, cancellations and cutovers still require the second GET.
        if await committed_during_read():
            return _COMMITTED_FULL_FILL
        self.terminal_stages[client_id] = 'order_recheck'
        with _proof_stage(timing, 'proof_recheck_us'):
            final = order_status_data(await read(connector._request_order_update, order))
        _observe_status(connector, order, final)
        keys = ("ordId", "clOrdId", "instId", "side", "tdMode", "ordType", "sz", "px", "state", "accFillSz", "uTime")
        if any(final.get(key) != first.get(key) for key in keys):
            raise ValueError("Order changed during terminal proof")
        if evidence.conflicts != conflicts:
            raise ProofRegressed("Conflicting fill arrived during terminal proof")
        evidence.require_coverage(fills)
        return first, final, list(fills.values()), total, evidence.snapshot

    async def _confirm(self, client_id, *, apply_terminal=False, retry_deadline=None, limiter=None):
        from hummingbot.connector.markets_recorder import MarketsRecorder

        connector, order = self.orders[client_id]
        timing = {}
        started = perf_counter_ns()
        verified = False
        try:
            async with asyncio.timeout(10 if limiter is not None else None) as budget:
                if retry_deadline is not None and budget.when() is not None:
                    retry_deadline = min(retry_deadline, budget.when())
                proof = await self._read_terminal_proof(connector, order, apply_terminal=apply_terminal,
                                                        retry_deadline=retry_deadline, limiter=limiter, timing=timing)
                if proof is None or client_id not in self.orders:
                    return False
                if proof is _COMMITTED_FULL_FILL:
                    verified = True
                else:
                    verified = await self._record_terminal_proof(
                        MarketsRecorder._shared_instance, connector, order, proof, apply_terminal, timing)
                return verified
        finally:
            # Status and fill reads overlap. Only total is wall time.
            elapsed = (perf_counter_ns() - started) // 1000
            logging.getLogger(__name__).log(
                logging.WARNING if elapsed >= 300_000 else logging.INFO,
                'Spot BUY terminal proof elapsed_us=%d stages=%s', elapsed, timing,
                extra=dict(event='spot_terminal_proof_timing', proof_total_us=elapsed,
                           reason_code='verified' if verified else 'unverified',
                           scope='cutover' if apply_terminal else 'outflow', **timing))

    def _committed_empty_cancel(self, recorder, connector, order, *, scope=None):
        # Only a live, cached cancellation that has already passed the native
        # recorder can finish without a write. Never use this for cutover.
        key = order.client_order_id
        hold = self.projection.reservations.get(key)
        return (getattr(order, '_managed_recovery_order', False) is True
                and order.current_state == OrderState.CANCELED
                and not (order.order_fills or order.executed_amount_base or order.executed_amount_quote)
                and self.owner.spot_outflow is self and self.owner.allow_new_orders
                and not self.owner.automatic_recovery.active and recorder.cleanup_operation_id is None
                and not self.reason_code and not self.projection.reason()
                and hold is not None and not hold.committed and not hold.seen and hold.terminal_amount is None
                and key not in self.projection.future_costs and key in self.terminal_pending
                and self._creation_matches(order, scope) and connector._settled_cache_entry(order) is True
                and connector._order_tracker.fetch_updatable_order(key) is None
                and order_evidence(order).matches_unfilled(order.exchange_order_id, OrderState.CANCELED))

    async def _verify_committed_cancel(self, recorder, connector, order, snapshot):
        # REST status/fills/status is complete. Join any native writer for this
        # order only, then revalidate after the final await. No persistence here.
        with recorder.native_order_activity() as owner:
            async with connector._order_tracker.order_event_lock(order.client_order_id):
                await self._check_terminal_identity(connector, order)
                recorder.require_native_order_owner(connector, self.owner)
                recorder.sql_manager.assert_persistence_healthy()
                return (owner is self.owner and order_evidence(order).snapshot == snapshot
                        and self._committed_empty_cancel(recorder, connector, order))

    async def _persist_terminal_evidence(self, recorder, connector, order, first, proved_fills, snapshot):
        client_id = order.client_order_id
        async with recorder.native_order_write(connector, operation='outflow_terminal_proof'):
            await self._check_terminal_identity(connector, order)
            if order_evidence(order).snapshot != snapshot:
                return False
            if not self._creation_matches(order):
                created = BuyOrderCreatedEvent(
                    timestamp=int(first["uTime"]) / 1000, type=order.order_type, trading_pair=order.trading_pair,
                    amount=order.amount, price=order.price, order_id=client_id, creation_timestamp=order.creation_timestamp,
                    exchange_order_id=order.exchange_order_id,
                )
                cancelled = await recorder.persist_order_update(
                    connector, [(MarketEvent.BuyOrderCreated, created)], dict(connector.tracking_states),
                )
                recorder.finish_recorded_order_creation(connector, created)
                if cancelled is not None:
                    raise cancelled
            pending_fills = []
            for fill in proved_fills:
                native = order.order_fills.get(fill.trade_id)
                # Websocket order updates may carry a different timestamp
                # from REST fills. The recorder deduplicates the execution
                # identity and economics while preserving the committed time.
                if not (native is not None
                        and native._replace(fill_timestamp=fill.fill_timestamp, is_taker=fill.is_taker) == fill
                        and committed_fill_receipt(self.projection, connector, order, fill.trade_id, fill) is not None):
                    pending_fills.append(fill)
            if pending_fills:
                await connector._order_tracker.persist_proved_trades(recorder, order, pending_fills)
            recorder.sql_manager.assert_persistence_healthy()
            return True

    def _can_resume_pending_fill(self, recorder, connector, order, status, total, snapshot):
        """A signed order/fills/order proof can precede the private terminal update."""
        evidence = order_evidence(order)
        return (status.new_state == OrderState.FILLED and order.is_open
                and total == order.amount == order.executed_amount_base
                and not getattr(order, '_terminal_proof_active', False)
                and acknowledged_managed_order(order) and recorder.cleanup_operation_id is None
                and self.owner.spot_outflow is self and self.owner.allow_new_orders
                and not self.owner.shutdown_requested and not self.owner.automatic_recovery.active
                and self.owner.connectors.get('okx') is connector
                and connector._order_tracker.active_orders.get(order.client_order_id) is order
                and not evidence.conflicts and not evidence.unresolved_ids and evidence.snapshot == snapshot)

    async def _record_terminal_proof(self, recorder, connector, order, proof, apply_terminal, timing):
        from hummingbot.core.automatic_recovery import proof_covers_local, require_applied_order_proof

        client_id = order.client_order_id
        first, final, proved_fills, total, snapshot = proof
        self.terminal_stages[client_id] = 'recording'
        with _proof_stage(timing, 'proof_record_us'):
            if (not apply_terminal and not proved_fills and total == ZERO
                    and self._committed_empty_cancel(recorder, connector, order)):
                if not await self._verify_committed_cancel(recorder, connector, order, snapshot):
                    return False
            elif not await self._persist_terminal_evidence(recorder, connector, order, first, proved_fills, snapshot):
                return False
        if apply_terminal or getattr(order, '_managed_recovery_order', False):
            # Keep native fill-before-terminal ordering. The converter is the
            # connector's normal polling converter; it performs no second GET.
            status = connector._order_update_from_data(order, final)
            resume = not apply_terminal and self._can_resume_pending_fill(recorder, connector, order, status, total, snapshot)
            if resume:
                proof_covers_local(order, status, proved_fills)
            if apply_terminal or resume:
                # The tracker rechecks durable fills and serializes the terminal
                # write. Keep the reservation until that write succeeds.
                with _proof_stage(timing, 'proof_apply_us'):
                    await connector._order_tracker.process_order_update(status)
                    await self._check_terminal_identity(connector, order)
            try:
                require_applied_order_proof(order, status, proved_fills)
            except IOError:
                return False  # Keep the reservation until a fresh proof catches up.
            if order.executed_amount_base != total:
                raise ValueError('Native terminal fill quantity does not match the proof')
        if order_evidence(order).snapshot != snapshot:
            return False
        with _proof_stage(timing, 'proof_release_us'):
            self.projection.confirm_terminal(client_id, total)
        return True

    async def _terminal_fills(self, connector, order, request_page, evidence, status_ready):
        client_id = order.client_order_id
        fills, total = {}, ZERO
        async for page in fill_pages(request_page, max_pages=MAX_ORDER_FILLS // FILL_PAGE_SIZE, probe_tail=True):
            if status_ready.is_set():
                self.terminal_stages[client_id] = 'fill_identity'
            for trade in evidence.read_page(connector, order, page, limit=MAX_ORDER_FILLS):
                identity = trade.trade_id
                if identity in fills:
                    raise ValueError("Overlapping fill identities")
                fills[identity] = trade
                total += trade.fill_base_amount
            if len(page) == FILL_PAGE_SIZE:
                await status_ready.wait()
                self.terminal_stages[client_id] = 'fills_read'
        return fills, total

    def status(self):
        self._mark_terminal_orders()
        value = self.projection.status() if self.projection is not None else dict(
            ready=False, recorded_net_outflow_quote=None, reserved_quote=ZERO, remaining_quote=None,
            non_usdt_fees={}, window_start_ms=None, window_end_ms=None, coverage_start_ms=None, fill_count=0)
        reason = self.reason_code or value.get('reason_code')
        if self._clock_unverified:
            value.update(ready=False, recorded_net_outflow_quote=None, remaining_quote=None, non_usdt_fees={})
            reason = reason or 'spot_outflow_projection_catching_up'
        reason = reason or ('spot_outflow_reconciling' if self._terminal_blocks_buy() else None)
        ready = value["ready"] and reason is None and not self.initializing
        required = self._denied_required if ready and self.last_buy_denial == "spot_outflow_limit" else None
        if required is not None and (not self.config.buy_limit_enabled or required <= value["remaining_quote"]):
            required = None
        return {**value, "ready": ready, "reason_code": reason,
                "next_buy_required_quote": required,
                "next_buy_at_ms": self.projection.next_buy_at_ms(required) if required is not None else None,
                "binding": self.binding, "policy": self.policy, "last_buy_denial": self.last_buy_denial,
                "pending_terminal_orders": len(self.terminal_pending),
                "stale": self.projection is None or self._catching_up(),
                "observed_at": self.projection.now_ms / 1000 if self.projection is not None else None,
                "buy_limit_enabled": self.config.buy_limit_enabled,
                "buy_allowed": ready and (not self.config.buy_limit_enabled or (value["remaining_quote"] or ZERO) > 0)}


def checkpoint_outflow_status(checkpoint):
    if checkpoint is None:
        return None
    policy = SpotOutflowPolicy.model_validate(checkpoint["policy"])
    binding, coverage = checkpoint["binding"], checkpoint["coverage_start_ms"]
    if (not isinstance(binding, dict) or set(binding) != {"account_id", "environment", "trading_pair"}
            or not isinstance(binding["account_id"], str) or not binding["account_id"].strip()
            or binding["environment"] not in ("live", "demo") or binding["trading_pair"] != policy.trading_pair
            or not isinstance(coverage, int) or isinstance(coverage, bool) or coverage < 0):
        raise ValueError("Invalid outflow checkpoint observation")
    return dict(ready=False, stale=True, buy_allowed=False, reason_code="spot_outflow_not_running", observed_at=None,
                buy_limit_enabled=checkpoint_buy_limit_enabled(checkpoint),
                binding=binding, policy=policy.model_dump(mode="json"), recorded_net_outflow_quote=None,
                reserved_quote=None, remaining_quote=None, non_usdt_fees={}, window_start_ms=None, window_end_ms=None,
                coverage_start_ms=coverage, fill_count=0, last_buy_denial=None, pending_terminal_orders=0)
