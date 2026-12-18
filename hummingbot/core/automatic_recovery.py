"""Bounded, GET-only resolution of managed order submissions with a lost ACK.

Positive venue evidence may settle an attempt. Not-found, elapsed time and retry
count never prove absence. This worker has no order-submission authority.
"""
import asyncio
import random
import time
from contextlib import nullcontext
from contextvars import copy_context
from copy import deepcopy
from decimal import Decimal
from functools import partial

from aiohttp import ClientError
from sqlalchemy import func, select, update
from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeout

from hummingbot.connector.okx_account_observations import venue_update_ms
from hummingbot.connector.okx_order_status import (
    FILL_ARCHIVE_AGE_SECONDS,
    FILL_PAGE_SIZE,
    OKXFillScopeLimit,
    OKXOrderNotFoundError,
    fill_pages,
    matches_order_creation_time,
    order_rejection_reason,
    order_status_data,
    valid_execution_price,
)
from hummingbot.connector.okx_order_terms import OrderTerms, trading_mode
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, OrderUpdate
from hummingbot.core.engine_diagnostics import trace_runtime
from hummingbot.core.okx_fill_proof import (
    FillProofError,
    ForeignOrderProgress,
    ProofRegressed,
    decode_order_progress,
    order_evidence,
    same_execution,
)
from hummingbot.core.order_submission_guard import (
    MarketDataOrderWait,
    MarketReadinessBlocked,
    SessionSubmissionBlocked,
    SubmissionBlocked,
)
from hummingbot.core.utils.read_retry import retry_after, transient_read
from hummingbot.model.db_migration.postgres.errors import retryable_postgres_error
from hummingbot.model.order import Order
from hummingbot.model.runtime_journal import (
    SubmissionAttempt,
    active_bindings_query,
    credential_fingerprint,
    digest,
    environment_identity,
)

MAX_ATTEMPTS = 64
MAX_RECOVERY_WORKERS = 3
PAGE_SIZE = 100
MAX_ORDER_PROOF_PAGES = 10
FILL_PROOF_BLOCKERS = frozenset({'recovery_fill_fee_invalid', 'recovery_fill_scope_limit',
                                'recovery_fill_values_invalid', 'recovery_fill_conflict'})
MANUAL_PROOFS = frozenset({'recovery_order_identity_mismatch', 'recovery_position_side_mismatch',
                           'recovery_fill_identity_mismatch',
                           'recovery_account_binding_changed', 'recovery_position_application_conflict'}) | FILL_PROOF_BLOCKERS


async def run_recovery_workers(ready, run):
    """Process a bounded cohort and drain any outstanding work on failure."""
    from hummingbot.connector.markets_recorder import MarketsRecorder

    work = iter(ready)

    async def worker():
        for item in work:
            await run(item)

    workers = [asyncio.create_task(worker()) for _ in range(min(MAX_RECOVERY_WORKERS, len(ready)))]
    try:
        await asyncio.gather(*workers)
    except BaseException:
        for worker in workers:
            if not worker.done():
                worker.cancel()
        _, cancelled = await MarketsRecorder._drain_order_job(asyncio.gather(*workers, return_exceptions=True))
        if cancelled is not None:
            raise cancelled
        raise


def eligible(context):
    config, scope = context.get('executor') or {}, context.get('session')
    barriers, order = config.get('triple_barrier_config') or {}, context.get('order') or {}
    side = 'BUY' if config.get('side') in (1, 'BUY') else 'SELL' if config.get('side') in (2, 'SELL') else None
    common = (isinstance(scope, list) and len(scope) == 2
              and scope == [config.get('mm_session_id'), config.get('mm_generation')]
              and config.get('connector_name') in ('okx', 'okx_perpetual') and not context.get('cleanup')
              and order.get('trade_type') == side
              and order.get('order_type') == 'LIMIT_MAKER' and isinstance(context.get('credential_fingerprint'), str))
    opening = (config.get('type') == 'position_executor' and order.get('position') in ('OPEN', 'NIL')
               and not any(barriers.get(key) is not None for key in ('stop_loss', 'take_profit', 'time_limit', 'trailing_stop')))
    closing = (config.get('type') == 'order_executor' and config.get('connector_name') == 'okx_perpetual'
               and config.get('position_action') == order.get('position') == 'CLOSE'
               and config.get('execution_strategy') == 'LIMIT_MAKER' and type(config.get('mm_generation')) is int
               and all(isinstance(config.get(key), str) and config[key] for key in ('id', 'controller_id', 'level_id', 'mm_session_id')))
    return bool(common and (opening or closing))


def _observe_evidence(order, raw, state, filled, *, history_changed=False):
    try:
        latest = order_evidence(order).observe(raw, state, filled)
    except FillProofError as error:
        raise SubmissionBlocked(str(error)) from error
    except ProofRegressed:
        if history_changed:
            raise IOError('recovery_order_history_changed') from None
        raise
    if history_changed:
        raise IOError('recovery_order_history_changed')
    return latest


def proof_covers_local(order, status, trades):
    observed, total = {}, Decimal(0)
    for trade in trades:
        if (trade.trade_id in observed or trade.client_order_id != order.client_order_id
                or trade.exchange_order_id != status.exchange_order_id or trade.trading_pair != order.trading_pair):
            raise SubmissionBlocked('recovery_fill_conflict')
        observed[trade.trade_id] = trade
        total += trade.fill_base_amount
    if not order.order_fills.keys() <= observed.keys():
        raise IOError('Newer native fills are not yet visible in the REST proof')
    if order.current_state in (OrderState.FILLED, OrderState.CANCELED) and status.new_state != order.current_state:
        raise IOError('The REST proof is older than native terminal evidence')
    history = order_evidence(order)
    try:
        history.require_coverage(observed)
    except FillProofError as error:
        raise SubmissionBlocked(str(error)) from error
    latest = history.latest
    if latest is not None:
        evidence = status.misc_updates or {}
        stamp = evidence.get('venue_update_ms') or venue_update_ms(evidence.get('venue_order') or {})
        if (status.exchange_order_id != latest.exchange_id or status.new_state != latest.state
                or stamp is None or stamp < latest.updated_ms
                or total < history.minimum):
            raise IOError('Newer order evidence arrived during verification')
        if total != latest.filled:
            raise SubmissionBlocked('recovery_fill_conflict')
    for identity, local in order.order_fills.items():
        if not same_execution(observed[identity], local):
            raise SubmissionBlocked('recovery_fill_conflict')


def require_applied_order_proof(order, status, trades):
    """A tracker callback may return while a concurrent proof still owns settlement."""
    proof_covers_local(order, status, trades)
    if status.new_state in (OrderState.CANCELED, OrderState.FILLED) and order.current_state != status.new_state:
        raise IOError('Waiting for the tracker to apply the terminal order event')


def order_fill_request(connector, order):
    """Pin the history window across prefetch, retries and cursor pages."""
    archive = time.time() - order.creation_timestamp >= FILL_ARCHIVE_AGE_SECONDS
    return partial(connector._request_order_fills, order, after=None, limit=FILL_PAGE_SIZE, archive=archive)


def decode_order_evidence(connector, order, actual, *, native_order_type='post_only', require_mode=False):
    try:
        return decode_order_progress(connector, order, actual, sparse=False, native_order_type=native_order_type,
                                     require_mode=require_mode)
    except FillProofError as error:
        raise SubmissionBlocked(str(error)) from error


def observe_managed_update(connector, order, update):
    """Retain a private or polled observation even while another proof is in flight."""
    raw = (update.misc_updates or {}).get('venue_order')
    if not isinstance(raw, dict) or 'accFillSz' not in raw:
        return None
    # A sparse push for an already bound order can disprove a stale poll,
    # but cannot by itself authorize a terminal write.
    sparse = 'sz' not in raw or 'px' not in raw
    try:
        state, filled = decode_order_progress(connector, order, raw, sparse=sparse, native_order_type='post_only')
    except FillProofError as error:
        if sparse and isinstance(error, ForeignOrderProgress):
            return None
        raise SubmissionBlocked(str(error)) from error
    except (KeyError, ValueError, TypeError, ArithmeticError):
        return None  # Incomplete pushes still require the signed status and fills read.
    if state != update.new_state or str(raw['ordId']) != update.exchange_order_id:
        raise IOError('Inconsistent venue order update')
    observation = _observe_evidence(order, raw, state, filled)
    return None if sparse else observation


async def read_terminal_order_history(connector, order):
    actual, found_other_order = await _find_history_order(connector, order)
    if actual is None and time.time() - order.creation_timestamp >= 7 * 86400 - 60:
        actual, archive_contains_other = await _find_history_order(connector, order, archive=True)
        found_other_order = found_other_order or archive_contains_other
    if actual is None:
        if found_other_order:
            raise SubmissionBlocked('recovery_order_identity_mismatch')
        raise OKXOrderNotFoundError('No positive order evidence in the bounded OKX history read')
    try:
        created_ms, updated_ms = int(actual['cTime']), int(actual['uTime'])
    except (KeyError, TypeError, ValueError, OverflowError):
        raise SubmissionBlocked('recovery_order_identity_mismatch') from None
    mode = trading_mode(connector.name == 'okx_perpetual')
    if (actual.get('tdMode') != mode or actual.get('state') not in ('filled', 'canceled', 'mmp_canceled')
            or abs(created_ms - int(order.creation_timestamp * 1000)) > 60000 or updated_ms < created_ms
            or not matches_order_creation_time(actual, order)):
        raise SubmissionBlocked('recovery_order_identity_mismatch')
    return actual


async def _find_history_order(connector, order, *, archive=False):
    actual = None
    found_other_order = False
    native_id = order.exchange_order_id
    options = {'archive': True} if archive else {}
    for _ in range(MAX_ORDER_PROOF_PAGES):
        response = await connector._request_recovery_order_history(order, **options)
        rows = response.get('data') if isinstance(response, dict) else None
        if (not isinstance(rows, list) or str(response.get('code')) != '0' or len(rows) > PAGE_SIZE
                or any(not isinstance(row, dict) for row in rows)):
            raise IOError('recovery_order_history_unavailable')
        cursor = int(options['after']) if 'after' in options else None
        for row in rows:
            if cursor is not None or len(rows) == PAGE_SIZE:
                order_id = str(row.get('ordId') or '')
                if not 0 < len(order_id) <= 64 or not order_id.isascii() or not order_id.isdecimal():
                    raise IOError('recovery_order_history_cursor_invalid')
                value = int(order_id)
                if value <= 0 or cursor is not None and value >= cursor:
                    raise IOError('recovery_order_history_cursor_invalid')
                cursor = value
            same_client = row.get('clOrdId') == order.client_order_id
            if native_id:
                if row.get('ordId') != native_id:
                    found_other_order = found_other_order or same_client
                    continue
                if not same_client:
                    raise SubmissionBlocked('recovery_order_identity_mismatch')
            elif not same_client or not matches_order_creation_time(row, order):
                # A previous order can have the same client ID and terms.
                continue
            if actual is not None:
                raise SubmissionBlocked('recovery_order_identity_mismatch')
            actual = row
        if len(rows) < PAGE_SIZE:
            return actual, found_other_order
        options['after'] = str(cursor)
    raise IOError('recovery_order_history_scope_incomplete')


def _pending_order(connector, order, rows):
    """A pending-list hit is only a candidate. Absence cannot prove rejection."""
    matches = [row for row in rows if row.get('clOrdId') == order.client_order_id]
    if not matches:
        raise OKXOrderNotFoundError('No matching open order in the bounded OKX read')
    if len(matches) != 1:
        raise SubmissionBlocked('recovery_order_identity_mismatch')
    row = matches[0]
    created = venue_update_ms(row, 'cTime')
    expected = int(order.creation_timestamp * 1000)
    if (not created or not expected <= created <= expected + 60000 or (venue_update_ms(row) or 0) < created
            or row.get('instType') != ('SWAP' if connector.name == 'okx_perpetual' else 'SPOT')
            or row.get('state') not in ('live', 'partially_filled')):
        raise SubmissionBlocked('recovery_order_identity_mismatch')
    return row


async def read_order_proof(connector, order, *, terminal_history=False, first_terminal_history=None, open_orders=None):
    """Use native authenticated reads/parsers; validate identity and full fills."""
    can_use_history = terminal_history and connector.name in ('okx', 'okx_perpetual')
    history_used = can_use_history and first_terminal_history is not None

    async def status(*, after_fills=False):
        nonlocal history_used
        pending = False
        try:
            actual = order_status_data(await connector._request_order_update(order))
            if not matches_order_creation_time(actual, order):
                raise SubmissionBlocked('recovery_order_identity_mismatch')
        except OKXOrderNotFoundError:
            if not can_use_history:
                raise
            try:
                actual = await read_terminal_order_history(connector, order)
                history_used = True
            except OKXOrderNotFoundError:
                if open_orders is None:
                    raise
                actual = _pending_order(connector, order, await open_orders(after_fills=after_fills))
                pending = True
        state, filled = decode_order_evidence(connector, order, actual, require_mode=pending)
        return actual, state, filled

    if not history_used:
        first, first_state, first_filled = await status()
    else:
        first = first_terminal_history
        first_state, first_filled = decode_order_evidence(connector, order, first)
    _observe_evidence(order, first, first_state, first_filled)
    # The identity is positive evidence; the tracker still receives state only
    # after complete trade proof. This also enables the native fills endpoint.
    order.update_exchange_order_id(str(first['ordId']))
    request_page = order_fill_request(connector, order)
    history = order_evidence(order)
    conflicts = history.conflicts
    observed, observed_amount = {}, Decimal(0)
    try:
        async for page in fill_pages(request_page, max_pages=MAX_ORDER_PROOF_PAGES, probe_tail=True):
            for trade in history.read_page(connector, order, page, position_side=first.get('posSide'),
                                           limit=MAX_ORDER_PROOF_PAGES * FILL_PAGE_SIZE):
                if trade.trade_id not in observed:
                    observed[trade.trade_id] = trade
                    observed_amount += trade.fill_base_amount
    except OKXFillScopeLimit:
        raise SubmissionBlocked('recovery_fill_scope_limit') from None
    except FillProofError as error:
        raise SubmissionBlocked(str(error)) from error
    last, state, filled = await status(after_fills=True)
    history_changed = history_used and (first_state, first_filled) != (state, filled)
    latest = _observe_evidence(order, last, state, filled, history_changed=history_changed)
    if history.conflicts != conflicts or observed_amount != filled or not history.covered_by(observed):
        raise IOError('recovery_fill_coverage_incomplete')
    updated_ms = latest.updated_ms
    update = OrderUpdate(order.trading_pair, updated_ms / 1000, state, order.client_order_id, order.exchange_order_id,
                         {'venue_order': last, 'venue_update_ms': updated_ms})
    return update, list(observed.values())


def durable_fills(connection, identity, trades, *, market, trade_type, missing_ok=False, scope_by_market=False):
    from hummingbot.connector.markets_recorder import MarketsRecorder
    from hummingbot.model.trade_fill import TradeFill
    expected = {trade.trade_id: trade for trade in trades}
    query = select(*TradeFill.__table__.c).where(TradeFill.order_id == identity)
    # A native order ID has a single market. A receipt under another market
    # is conflicting evidence, not a missing receipt that can be reinserted.
    if scope_by_market:
        query = query.where(TradeFill.market == market)
    fills = connection.execute(query.limit(len(expected) + 1)).mappings().all()
    if any(fill['market'] != market or fill['trade_type'] != trade_type for fill in fills):
        raise SubmissionBlocked('recovery_fill_conflict')
    if len(fills) != len(expected) or {fill['exchange_trade_id'] for fill in fills} != expected.keys():
        if missing_ok:
            return False
        raise SubmissionBlocked('recovery_fill_not_durable')
    for fill in fills:
        trade = expected[fill['exchange_trade_id']]
        if (fill['amount'] != trade.fill_base_amount or fill['price'] != trade.fill_price
                or fill['symbol'] != trade.trading_pair
                or not MarketsRecorder._same_trade_fee(fill['trade_fee'], trade.fee.to_json())):
            raise SubmissionBlocked('recovery_fill_conflict')
    return True


async def persist_proved_trades(recorder, connector, order, trades):
    recorder.sql_manager.assert_persistence_healthy()
    await connector._order_tracker.persist_proved_trades(recorder, order, trades)
    recorder.sql_manager.assert_persistence_healthy()


class AutomaticOrderRecovery:
    def __init__(self, owner):
        self.owner = owner
        self.status = self.idle_status()
        self.next_poll = 0
        self.failures = 0
        self.task = None
        self.resume_scope = None
        self.bootstrap_orders = {}
        self.terminal_slots = asyncio.Semaphore(3)
        self.durable_read_slot = asyncio.Semaphore(1)
        self.quarantined = {}
        self.attempt_retry = {}
        self._not_found = set()
        self.venue_retry_at = {}
        self._sell_waits = {}

    @staticmethod
    def idle_status(cold_recovery_supported=False):
        return dict(phase='idle', reason_code=None, operator_required=False, cold_recovery_supported=cold_recovery_supported)

    def accept_committed_idle(self, status):
        self.status = status
        self.quarantined.clear()
        self._sell_waits.clear()
        self.attempt_retry.clear()
        self._not_found.clear()
        self.venue_retry_at.clear()
        self.bootstrap_orders.clear()
        self.resume_scope = None
        self.next_poll = self.failures = 0

    @property
    def isolated(self):
        return bool(getattr(self.owner, 'scoped_recovery_enabled', False) is True and self.active and self.quarantined
                    and self.status.get('cold_recovery_supported') is True)

    def _bound_attempts(self, pending, row, *, retiring=False, bindings=None):
        if not 0 < len(pending) <= MAX_ATTEMPTS or self.status.get('cold_recovery_supported') is not True:
            return None
        if bindings is None:
            bindings = self._bindings()
        current = sorted(bindings, key=digest)
        path = row['config_file_path'] if retiring else self.owner.config_file_path
        environment = environment_identity()
        for attempt in pending:
            context = attempt['context']
            if (not eligible(context) or context['bot_id'] != self.owner.store.bot_id
                    or context['environment'] != environment or context['config_file_path'] != path
                    or sorted(context['bindings'], key=digest) != current
                    or context['credential_fingerprint'] != credential_fingerprint(
                        self.owner.connectors[context['executor']['connector_name']])):
                return None
        return current

    def _isolate(self, pending, *, retiring=False, authority=None):
        """Opt-in eligibility is never proof of an order's terminal outcome."""
        self.quarantined = {}
        self.status.update(isolated=False, quarantined_orders=0, order_ids=[], admission_mode='paused',
                           reserved_base={}, reserved_quote_worst_case='0')
        if getattr(self.owner, 'scoped_recovery_enabled', False) is not True or self.status.get('cold_recovery_supported') is not True:
            return False
        from hummingbot.core.uncertain_order_reservations import cohort
        row = self.owner.check_owner() if authority is None else authority
        if authority is None:
            maximum = (((row.get('recovery_state') or {}).get('spot_outflow') or {}).get('policy') or {}).get('max_net_outflow_quote')
            bindings = None
        else:
            maximum, bindings = row['scoped_outflow_cap'], row['scoped_bindings']
        try:
            current = self._bound_attempts(pending, row, retiring=retiring, bindings=bindings)
            if current is None:
                return False
            normalized = deepcopy(pending)
            for attempt in normalized:
                attempt['context']['bindings'] = sorted(attempt['context']['bindings'], key=digest)
            holds, quote = cohort(normalized, bindings=current, environment=environment_identity(),
                                  config_file_path=row['config_file_path'] if retiring else self.owner.config_file_path, max_quote=maximum)
        except (KeyError, ValueError, ArithmeticError, TypeError, MarketReadinessBlocked):
            return False
        self.quarantined = {attempt['order_id']: attempt for attempt in pending}
        self.attempt_retry = {identity: retry for identity, retry in self.attempt_retry.items() if identity in self.quarantined}
        self.status.update(isolated=True, quarantined_orders=len(self.quarantined), admission_mode='funded_spot_sell',
                           reserved_base={key: str(value) for key, value in holds.items()}, reserved_quote_worst_case=str(quote),
                           order_id=pending[0]['order_id'], order_ids=sorted(self.quarantined))
        return True

    def sell_wait_reason(self, pair):
        wait = self._sell_waits.get(pair)
        if wait is not None:
            reason, until, identities = wait
            if self.isolated and identities == self.quarantined.keys() and time.monotonic() < until:
                return reason
            del self._sell_waits[pair]
        return None

    def authorize_isolated_order(self, connector, order, *, payload=None, authority=None, dispatch=False):
        from hummingbot.core.data_type.common import TradeType
        from hummingbot.core.uncertain_order_reservations import SELL_RECHECK_SECONDS

        try:
            self._authorize_isolated_order(connector, order, payload=payload, authority=authority, dispatch=dispatch)
        except MarketReadinessBlocked as error:
            reason = str(error)
            if (not self.isolated or connector.name != 'okx' or order.trade_type != TradeType.SELL
                    or reason not in SELL_RECHECK_SECONDS):
                raise
            # Throttle new proposals only. Other native orders must still
            # prove their own terms, balance and fees at every boundary.
            self._sell_waits[order.trading_pair] = (
                reason, time.monotonic() + SELL_RECHECK_SECONDS[reason], frozenset(self.quarantined))
            raise MarketDataOrderWait(reason) from error
        if dispatch:
            self._sell_waits.pop(order.trading_pair, None)

    def _authorize_isolated_order(self, connector, order, *, payload, authority, dispatch):
        from hummingbot.connector.markets_recorder import MarketsRecorder
        from hummingbot.core.uncertain_order_reservations import authorize_cash_sell, cohort
        if authority is None:
            authority = self.owner.check_owner(new_risk=True, order_authority=True,
                                               isolated_order_id=order.client_order_id if payload is not None else None)
        self._require_terminal_recorder(MarketsRecorder._shared_instance)
        if dispatch:
            # Never restore a quarantined cohort from the pre-marker read. Recheck
            # live balances and fees below only if that cohort is still current.
            pending = authority.get('scoped_pending') or ()
            if not self.isolated or self.quarantined != {a['order_id']: a for a in pending}:
                raise MarketReadinessBlocked('uncertain_reservation_unavailable')
        elif 'scoped_pending' not in authority or not self._isolate(authority['scoped_pending'], authority=authority):
            self.owner.allow_new_orders = False
            raise MarketReadinessBlocked('uncertain_reservation_unavailable')
        # Other live POSTs may have crossed transport before their callback
        # marks them uncertain. Reserve those effects too, without letting the
        # proof worker race the still-running submission coroutine.
        sends = [attempt for attempt in authority['scoped_sends'] if attempt['order_id'] != order.client_order_id]
        normalized = deepcopy(sends)
        for attempt in normalized:
            current_connector = self.owner.connectors.get(attempt['context']['executor'].get('connector_name'))
            if (current_connector is None or attempt['context'].get('bot_id') != self.owner.store.bot_id
                    or not eligible(attempt['context'])
                    or attempt['context'].get('credential_fingerprint') != credential_fingerprint(current_connector)):
                raise MarketReadinessBlocked('uncertain_reservation_scope')
            attempt['context']['bindings'] = sorted(attempt['context']['bindings'], key=digest)
        holds, _ = cohort(normalized, bindings=sorted(authority['scoped_bindings'], key=digest),
                          environment=environment_identity(), config_file_path=self.owner.config_file_path,
                          max_quote=authority['scoped_outflow_cap'])
        if order.client_order_id in self.quarantined:
            raise MarketReadinessBlocked('uncertain_identity_reserved')
        if payload is not None:
            try:
                original = authority['scoped_original_order']
                terms = OrderTerms.tracked(order, perpetual=False)
                if (terms.side != 'sell' or terms.native_type != 'post_only'
                        or original['trade_type'] != 'SELL' or original['trading_pair'] != order.trading_pair
                        or Decimal(original['amount']) != order.amount or Decimal(original['price']) != order.price
                        or not terms.matches_request(connector, order.trading_pair, payload)):
                    raise ValueError
            except (KeyError, ValueError, ArithmeticError, TypeError):
                raise MarketReadinessBlocked('uncertain_transport_identity_mismatch') from None
        reserved_sells = {}
        for attempt in normalized:
            context = attempt['context']
            original = context['order']
            if original['trade_type'] == 'SELL':
                reserved_sells[attempt['order_id']] = (original['trading_pair'], Decimal(original['amount']),
                                                       Decimal(context['reservation']['cash_sell_base_cost']))
        authorize_cash_sell(connector, order, holds, now=float(authority['database_now']), max_age=5,
                            owner=self.owner, reserved_sells=reserved_sells)
        self.owner._check_shutdown()

    @property
    def active(self):
        return self.status['phase'] in ('reconciling', 'waiting_for_readiness', 'bootstrapping_recovery', 'settled_stopped')

    def _attempt(self, identity):
        with self.owner.engine.connect() as connection:
            row = connection.execute(select(SubmissionAttempt).where(SubmissionAttempt.order_id == identity)).mappings().first()
            return dict(row) if row else None

    def _audit(self, connection, action, identity, outcome, reason):
        from hummingbot.core.admin_identity import Principal
        from hummingbot.model.admin_access import AdminAccessStore
        AdminAccessStore(self.owner.engine, self.owner.store.bot_id).audit(
            connection,
            actor=Principal('owner:' + self.owner.owner_uuid, 'runtime', 'write'),
            action=action, outcome=outcome, request_id='automatic:' + identity, target_id=identity,
            reason_code=reason, details={'version': self.owner.generation, 'order_id': identity})

    def pause(self, identity, *, cancel=False):
        from hummingbot.core.bot_ownership import OwnershipLost

        self.owner.require_owner_connection()
        try:
            result = self.owner._write_recovery_transaction(self._pause_write((identity,), cancel))
        except OwnershipLost as error:
            raise self.owner._lose_ownership(str(error), error.reason_code) from None
        return self._apply_pause(result)

    async def pause_transports(self, identities, *, cancel=False):
        result, cancelled = await self.owner._drain_recovery_write(self._pause_write(identities, cancel))
        handled = self._apply_pause(result)
        if cancelled is not None:
            raise cancelled
        return handled

    def _pause_write(self, identities, cancel):
        identities = tuple(dict.fromkeys(identities))
        active, previous = self.active, dict(self.status)
        cleanup = set(self.owner.cleanup_intents).intersection(identities)
        return partial(self._stage_pause, identities=identities, cancel=cancel, active=active, previous=previous,
                       cleanup=cleanup, scoped=self.owner.scoped_recovery_enabled is True)

    def _stage_pause(self, connection, row, state, *, identities, cancel, active, previous, cleanup, scoped):
        attempts = {item['order_id']: item for item in connection.execute(
            select(SubmissionAttempt.order_id, SubmissionAttempt.state, SubmissionAttempt.context,
                   Order.creation_pending, Order.exchange_order_id).join(Order, Order.id == SubmissionAttempt.order_id)
            .where(SubmissionAttempt.order_id.in_(identities)).with_for_update(of=SubmissionAttempt)).mappings()}
        uncertain = []
        for identity in identities:
            attempt = attempts.get(identity)
            if attempt is None or identity in cleanup or not eligible(attempt['context']):
                return False, False
            acknowledged = not attempt['creation_pending'] and bool(attempt['exchange_order_id'])
            if attempt['state'] == 'terminal':
                if not acknowledged:
                    return False, False
                continue
            if not cancel and attempt['state'] == 'acknowledged' and acknowledged:
                continue  # Durable venue evidence arrived before the transport error.
            if attempt['state'] not in ('possibly_sent', 'uncertain', 'acknowledged'):
                return False, False
            uncertain.append(identity)
        if not uncertain:
            return False, True
        if (state.get('halt') and state.get('halt_kind') != 'shutdown_pending') or state.get('pending_mutations'):
            raise SubmissionBlocked('Manual recovery already owns the safety stop')
        new = [identity for identity in uncertain if attempts[identity]['state'] != 'uncertain']
        changed = bool(new or not active)
        scope = tuple(attempts[uncertain[-1]]['context']['session'])
        status = previous
        if changed:
            now = time.time()
            status = dict(phase='reconciling', reason_code='cancel_outcome_unknown' if cancel else 'order_outcome_unknown',
                          operator_required=False, started_at=previous.get('started_at', now) if active else now,
                          cold_recovery_supported=previous.get('cold_recovery_supported', False),
                          next_retry_at=now, order_id=uncertain[-1])
            state['automatic_recovery'] = status
        if new:
            connection.execute(update(SubmissionAttempt).where(SubmissionAttempt.order_id.in_(new)).values(state='uncertain'))
            for identity in new:
                self._audit(connection, 'automatic_recovery_paused', identity, 'applying', 'order_outcome_unknown')
        authority = dict(row, recovery_state=state)
        pending = []
        if scoped and status.get('cold_recovery_supported') is True:
            pending = self._pending(connection)
            authority = self._cohort_authority(authority, self._bindings(connection=connection))
        return changed, (status, uncertain, scope, changed, authority, pending)

    def _apply_pause(self, result):
        if isinstance(result, bool):
            return result
        status, uncertain, scope, changed, row, pending = result
        self.owner.allow_new_orders = False
        self.owner.sent_intents.update(uncertain)
        if changed:
            self.status = status
            self.resume_scope = scope
            self.next_poll = 0
        if self._isolate(pending, authority=row):
            state = row['recovery_state'] or {}
            self.owner.allow_new_orders = bool(not state.get('halt') and not state.get('pending_mutations')
                                               and not self.owner.shutdown_requested and not self.owner.stopping()
                                               and row['desired_state'] == 'running'
                                               and row['control_version'] == self.owner.version)
        return True

    def _pending(self, connection=None):
        with (self.owner.engine.connect() if connection is None else nullcontext(connection)) as db:
            return [dict(row) for row in db.execute(select(SubmissionAttempt).where(
                SubmissionAttempt.state == 'uncertain')
                .order_by(SubmissionAttempt.order_id).limit(MAX_ATTEMPTS + 1)).mappings()]

    def _bindings(self, *, connection=None):
        from hummingbot.model.exchange_credential import ExchangeCredential
        with (self.owner.engine.connect() if connection is None else nullcontext(connection)) as db:
            return [dict(row) for row in db.execute(select(
                ExchangeCredential.connector, ExchangeCredential.environment, ExchangeCredential.account_id,
                ExchangeCredential.version).where(ExchangeCredential.bot_id == self.owner.store.bot_id,
                                                  ExchangeCredential.state == 'active')).mappings()]

    @staticmethod
    async def _read_recovery_storage(read):
        from hummingbot.connector.markets_recorder import MarketsRecorder

        result, cancelled = await MarketsRecorder._drain_order_write(read)
        if cancelled is not None:
            raise cancelled
        return result

    async def _read_bootstrap_storage(self, read):
        """Retry a read-only operation while the original owner still holds its fence."""
        for delay in (.25, .5, 1, None):
            try:
                return await self._read_recovery_storage(read)
            except DBAPIError as error:
                if asyncio.current_task().cancelling():
                    raise asyncio.CancelledError from None
                if delay is None or not retryable_postgres_error(error):
                    raise
            await asyncio.sleep(delay)
            await self.owner._read_owner_async(identity_only=True)

    def _read_cohort(self, *, retiring_state=None):
        with self.owner.engine.connect() as connection:
            pending = self._pending(connection)
            if not pending:
                return pending, []
            if retiring_state is not None:
                from hummingbot.model.runtime_journal import retiring_bindings
                return pending, retiring_bindings(connection, retiring_state)
            return pending, self._bindings(connection=connection)

    @staticmethod
    def _cohort_authority(row, bindings):
        state = row['recovery_state'] or {}
        cap = ((state.get('spot_outflow') or {}).get('policy') or {}).get('max_net_outflow_quote')
        return dict(row, scoped_bindings=bindings, scoped_outflow_cap=cap)

    def _bootstrap_pending(self, core, *, session=None):
        from hummingbot.model.runtime_journal import RuntimeJournal
        with (core.trade_fill_db.get_new_session() if session is None else nullcontext(session)) as session:
            ids = set(session.execute(select(SubmissionAttempt.order_id).where(SubmissionAttempt.state.in_(
                ('prepared', 'possibly_sent', 'uncertain', 'acknowledged'))).limit(MAX_ATTEMPTS + 1)).scalars())
            ids.update(session.execute(select(Order.id).where(Order.creation_pending.is_(True)).limit(MAX_ATTEMPTS + 1)).scalars())
            ids.update(session.execute(select(RuntimeJournal.order_id).where(RuntimeJournal.kind == 'fill',
                                                                             RuntimeJournal.applied.is_(False)).distinct().limit(MAX_ATTEMPTS + 1)).scalars())
            if len(ids) > MAX_ATTEMPTS:
                raise SubmissionBlocked('automatic_recovery_scope_limit')
            rows = session.execute(select(SubmissionAttempt, Order.exchange_order_id)
                                   .outerjoin(Order, (Order.id == SubmissionAttempt.order_id) & Order.creation_pending.is_(False))
                                   .where(SubmissionAttempt.order_id.in_(ids))).all()
            if {row.order_id for row, _ in rows} != ids or any(not eligible(row.context) for row, _ in rows):
                raise SubmissionBlocked('automatic_recovery_context_missing')
            return [dict(order_id=row.order_id, state=row.state, context=row.context, receipt=row.receipt,
                         exchange_order_id=exchange_id) for row, exchange_id in rows]

    def _read_bootstrap(self, core, config_file_path):
        from hummingbot.model.runtime_journal import RuntimeCheckpoint

        with core.trade_fill_db.get_new_session() as session:
            checkpoint = session.get(RuntimeCheckpoint, config_file_path)
            anchors = (checkpoint.payload if checkpoint else {}).get('credential_fingerprints') or {}
            pending = self._bootstrap_pending(core, session=session)
            bindings = self._bindings(connection=session.connection()) if pending else []
        return anchors, pending, bindings

    def _restore_order(self, connector, attempt):
        from hummingbot.core.data_type.in_flight_order import InFlightOrder
        order = connector._order_tracker.fetch_order(attempt['order_id'])
        if order is None:
            order = InFlightOrder.from_json(attempt['context']['order'])
            connector._order_tracker.start_tracking_order(order)
        exchange_id = attempt.get('exchange_order_id')
        if attempt['state'] in ('acknowledged', 'terminal') and exchange_id:
            if order.exchange_order_id not in (None, exchange_id):
                raise SubmissionBlocked('recovery_order_identity_mismatch')
            order.update_exchange_order_id(exchange_id)
        self.owner.active_intents.add(order.client_order_id)
        self.owner.sent_intents.add(order.client_order_id)
        self.owner.intent_scopes[order.client_order_id] = tuple(attempt['context']['session'])
        order._managed_recovery_order = eligible(attempt['context'])
        cost = (attempt['context'].get('reservation') or {}).get('cash_sell_base_cost')
        if cost is not None:
            order._cash_sell_reserved_base = Decimal(cost)
        return order

    async def _reject_saved_submission(self, core, connector, attempt, order):
        receipt = attempt.get('receipt')
        if not order_rejection_reason(receipt, attempt['order_id']):
            return False
        await self.owner._read_owner_async(identity_only=True)
        context = attempt['context']
        if (context.get('environment') != environment_identity()
                or context['credential_fingerprint'] != credential_fingerprint(connector)
                or context.get('config_file_path') != self.owner.config_file_path
                or sorted(context['bindings'], key=digest) != sorted(await self._read_recovery_storage(self._bindings), key=digest)):
            raise SubmissionBlocked('recovery_account_binding_changed')
        if order.exchange_order_id or order.executed_amount_base or order.order_fills:
            raise SubmissionBlocked('recovery_order_identity_mismatch')
        async with self.owner.order_write_scope():
            if order.exchange_order_id or order.executed_amount_base or order.order_fills:
                raise SubmissionBlocked('recovery_order_identity_mismatch')
            self._require_terminal_recorder(core.markets_recorder)
            cancelled = await core.markets_recorder.reject_exchange_order(connector, order.client_order_id, rejection_receipt=receipt)
        await connector._order_tracker.process_order_update(OrderUpdate(
            order.trading_pair, time.time(), OrderState.FAILED, order.client_order_id))
        self.owner.sent_intents.discard(order.client_order_id)
        self.owner._release_unsent_admission(order.client_order_id)
        if cancelled is not None:
            raise cancelled
        return True

    async def _record_verified(self, core, attempt, status, trades):
        core.trade_fill_db.assert_persistence_healthy()
        from hummingbot.core.event.events import MarketEvent

        identity = attempt['order_id']
        terminal = status.new_state in (OrderState.FILLED, OrderState.CANCELED)
        terminal_states = {
            MarketEvent.OrderCancelled.name: OrderState.CANCELED,
            MarketEvent.BuyOrderCompleted.name: OrderState.FILLED,
            MarketEvent.SellOrderCompleted.name: OrderState.FILLED,
            MarketEvent.OrderExpired.name: OrderState.CANCELED,
            MarketEvent.OrderFailure.name: OrderState.FAILED,
        }
        snapshot = deepcopy(trades)
        expected_bindings = sorted(attempt['context']['bindings'], key=digest)

        def settled(connection, row, state):
            bindings = active_bindings_query(self.owner.store.bot_id).subquery()
            active_bindings = select(func.jsonb_agg(bindings.table_valued())).scalar_subquery()
            order_proof = (select(Order.creation_pending, Order.exchange_order_id, Order.last_status,
                                  SubmissionAttempt.state, SubmissionAttempt.context, active_bindings.label('bindings'))
                           .join(SubmissionAttempt, SubmissionAttempt.order_id == Order.id)
                           .where(Order.id == identity).with_for_update(of=SubmissionAttempt))
            saved = connection.execute(order_proof).mappings().one_or_none()
            if saved is None or saved['creation_pending'] or saved['exchange_order_id'] != status.exchange_order_id:
                raise SubmissionBlocked('recovery_ack_not_durable')
            if sorted(saved['bindings'] or [], key=digest) != expected_bindings:
                raise SubmissionBlocked('recovery_account_binding_changed')
            durable_terminal = terminal_states.get(saved['last_status'])
            if terminal and durable_terminal is None:
                raise IOError('Waiting for the terminal order event to commit')
            if (saved['state'] == 'rejected' or (not terminal and saved['state'] == 'terminal')
                    or durable_terminal is not None and durable_terminal != status.new_state
                    or saved['context'] != attempt['context']):
                raise IOError('The REST proof is older than durable order evidence')
            durable_fills(connection, identity, snapshot, market=attempt['context']['executor']['connector_name'],
                          trade_type=attempt['context']['order']['trade_type'])
            receipt = {'exchange_order_id': status.exchange_order_id, 'state': status.new_state.name,
                       'fill_ids': sorted(trade.trade_id for trade in snapshot)}
            connection.execute(update(SubmissionAttempt).where(SubmissionAttempt.order_id == identity)
                               .values(state='terminal' if terminal else 'acknowledged', receipt=receipt))
            self._audit(connection, 'automatic_recovery_order_verified', identity, 'succeeded', 'positive_order_proof')
            # Write the fenced recovery row transactionally with the journal.
            return True, None

        try:
            _, cancelled = await self.owner._drain_recovery_write(settled)
        except DBAPIError:
            # A lost COMMIT reply on a pooled worker can leave the dedicated
            # owner alive. Close admission until a later probe reads the ledger.
            self.owner.allow_new_orders = False
            raise
        if cancelled is not None:
            raise cancelled

    async def _merge(self, core, connector, attempt, order, *, open_orders=None):
        terminal_history = (attempt['state'] in ('uncertain', 'possibly_sent')
                            or (attempt['state'] in ('acknowledged', 'terminal') and bool(attempt.get('exchange_order_id'))))
        status, trades = await asyncio.wait_for(read_order_proof(
            connector, order, terminal_history=terminal_history, open_orders=open_orders), timeout=10)
        await self.owner._read_owner_async(identity_only=True)
        bindings = await self._read_recovery_storage(self._bindings)
        context = attempt['context']
        async with self.owner.order_write_scope():
            self.owner.require_owner_connection()
            if (context.get('environment') != environment_identity()
                    or context['credential_fingerprint'] != credential_fingerprint(connector)
                    or context.get('config_file_path') != self.owner.config_file_path
                    or sorted(context['bindings'], key=digest) != sorted(bindings, key=digest)):
                raise SubmissionBlocked('recovery_account_binding_changed')
            self._require_terminal_recorder(core.markets_recorder)
            proof_covers_local(order, status, trades)
            await persist_proved_trades(core.markets_recorder, connector, order, trades)
        await connector._order_tracker.process_order_update(status)
        async with self.owner.order_write_scope():
            self._require_terminal_recorder(core.markets_recorder)
            require_applied_order_proof(order, status, trades)
            await self._record_verified(core, attempt, status, trades)
        return status, trades

    @trace_runtime('owner.read')
    async def _terminal_fence(self, recorder):
        await self.owner._read_owner_async(identity_only=True)
        self._require_terminal_recorder(recorder)

    def _require_terminal_recorder(self, recorder):
        from hummingbot.connector.markets_recorder import MarketsRecorder

        if (recorder is None or MarketsRecorder._shared_instance is not recorder
                or recorder.sql_manager.engine is not self.owner.engine):
            raise SubmissionBlocked('Terminal proof has no matching recorder')
        recorder.sql_manager.assert_persistence_healthy()

    async def _read_durable_fills(self, identity, trades, *, market, trade_type, missing_ok=False):
        """One bounded read on a worker-owned connection; no writer/owner access.

        The caller holds terminal_slots until this read and its connection close
        finish, including repeated cancellation. Only immutable input snapshots
        cross threads; native state and physical ownership stay on the loop.
        """
        async with self.durable_read_slot:
            engine, snapshot = self.owner.engine, deepcopy(trades)

            def read():
                with engine.connect() as connection:
                    return durable_fills(connection, identity, snapshot, market=market, trade_type=trade_type,
                                         missing_ok=missing_ok)

            # A bare Future is not canceled by loop-wide Task cancellation.
            # Shield/drain it before returning either slot or the connection.
            job = asyncio.get_running_loop().run_in_executor(None, copy_context().run, read)
            try:
                return await asyncio.shield(job), snapshot
            except PoolTimeout as error:
                raise IOError('Terminal fill proof is waiting for a PostgreSQL connection') from error
            except asyncio.CancelledError:
                while not job.done():
                    try:
                        await asyncio.shield(job)
                    except asyncio.CancelledError:
                        continue
                    except BaseException:
                        break
                if job.done() and not job.cancelled():
                    job.exception()  # Retrieve a late read failure without publishing proof.
                raise

    async def terminal_update(self, connector, order, update):
        """A cancel ACK is not terminal; complete private evidence stays fast."""
        from hummingbot.connector.markets_recorder import MarketsRecorder
        from hummingbot.core.order_submission_guard import acknowledged_managed_order
        recorder = MarketsRecorder._shared_instance
        task = asyncio.current_task()
        self.owner.terminal_tasks.add(task)
        try:
            observation = observe_managed_update(connector, order, update)
            async with self.terminal_slots:
                self.owner.require_owner_connection()
                self._require_terminal_recorder(recorder)
                evidence = update.misc_updates or {}
                from_history = evidence.get('spot_terminal_history') is True
                raw = deepcopy(evidence.get('venue_order'))
                if observation is not None and not from_history and observation.filled == order.executed_amount_base:
                    local = list(order.order_fills.values())
                    if any(not valid_execution_price(order.trade_type.name, order.price, fill.fill_price) for fill in local):
                        raise SubmissionBlocked('recovery_fill_values_invalid')
                    durable, snapshot = await self._read_durable_fills(
                        order.client_order_id, local, market=connector.display_name, trade_type=order.trade_type.name,
                        missing_ok=True)
                    if durable:
                        await self._terminal_fence(recorder)
                        proof_covers_local(order, update, snapshot)
                        state, filled = decode_order_evidence(connector, order, raw)
                        if state != update.new_state or filled != order.executed_amount_base:
                            raise IOError('Native terminal evidence changed during durable read')
                        order._managed_terminal_proved = True
                        return update
                await self._terminal_fence(recorder)
                proof, trades = await asyncio.wait_for(read_order_proof(
                    connector, order, terminal_history=acknowledged_managed_order(order),
                    first_terminal_history=raw if from_history else None), timeout=10)
                if proof.new_state not in (OrderState.CANCELED, OrderState.FILLED):
                    raise IOError('Waiting for terminal venue evidence')
                async with self.owner.order_write_scope():
                    await self._terminal_fence(recorder)
                    proof_covers_local(order, proof, trades)
                    await persist_proved_trades(recorder, connector, order, trades)
                _, snapshot = await self._read_durable_fills(
                    order.client_order_id, trades, market=connector.display_name, trade_type=order.trade_type.name)
                await self._terminal_fence(recorder)
                proof_covers_local(order, proof, snapshot)
                order._managed_terminal_proved = True
                return proof
        finally:
            self.owner.terminal_tasks.discard(task)

    async def note_bootstrap_wait(self, error, delay, *, order_id=None):
        self.status.setdefault('started_at', time.time())
        if isinstance(error, (PoolTimeout, DBAPIError)):
            reason = 'recovery_storage_busy'
        else:
            reason = 'order_not_found_inconclusive' if isinstance(error, OKXOrderNotFoundError) else 'order_proof_pending'
        self.status.update(phase='bootstrapping_recovery', reason_code=reason,
                           operator_required=time.time() - self.status['started_at'] >= 300,
                           next_retry_at=time.time() + delay)
        if order_id is not None:
            self.status['order_id'] = order_id
        await self._publish_recovery_state(nowait=True)

    async def restore(self, core):
        """Before native startup cancellation, restore only journaled live effects."""
        read_bootstrap = partial(self._read_bootstrap, core, self.owner.config_file_path)
        anchors, pending, bindings = await self._read_bootstrap_storage(read_bootstrap)
        for name, connector in self.owner.connectors.items():
            if name in anchors and anchors[name] != credential_fingerprint(connector):
                raise SubmissionBlocked('recovery_account_binding_changed')
        self.bootstrap_orders = {}
        candidates = deepcopy([attempt for attempt in pending if attempt['state'] in ('possibly_sent', 'uncertain')])
        for attempt in candidates:
            attempt['state'] = 'uncertain'
        authority = None
        if self.owner.scoped_recovery_enabled is True and self.status.get('cold_recovery_supported') is True:
            authority = self._cohort_authority(await self.owner.observe_state(), bindings)
        if self._isolate(candidates, authority=authority):
            # A successor owns the physical fence. A prior possibly-sent POST is
            # uncertain, never a new request to replay. Ordinary live sends in
            # this process are not added to the recovery worker's queue.
            identities = list(self.quarantined)

            def quarantine(connection, row, state):
                connection.execute(update(SubmissionAttempt).where(
                    SubmissionAttempt.order_id.in_(identities), SubmissionAttempt.state == 'possibly_sent').values(state='uncertain'))
                return True, None

            async with self.owner.order_write_scope():
                _, cancelled = await self.owner._drain_recovery_write(quarantine)
                if cancelled is not None:
                    raise cancelled
            _, pending, bindings = await self._read_bootstrap_storage(read_bootstrap)
            uncertain = sorted((attempt for attempt in pending if attempt['state'] == 'uncertain'),
                               key=lambda attempt: attempt['order_id'])
            self._isolate(uncertain, authority=self._cohort_authority(await self.owner.observe_state(), bindings))
            self.resume_scope = None  # Quarantine is not the prior session's trading authority.
        binding_identity = sorted(bindings, key=digest)
        for attempt in pending:
            context = attempt['context']
            if (context.get('environment') != environment_identity() or context['config_file_path'] != self.owner.config_file_path
                    or sorted(context['bindings'], key=digest) != binding_identity):
                raise SubmissionBlocked('recovery_account_binding_changed')
            connector = self.owner.connectors[context['executor']['connector_name']]
            if context['credential_fingerprint'] != credential_fingerprint(connector):
                raise SubmissionBlocked('recovery_account_binding_changed')
            order = self._restore_order(connector, attempt)
            if attempt['state'] == 'prepared':
                # Every transport must commit possibly_sent first. A prepared
                # record under a successor fence therefore proves no send.
                async with self.owner.order_write_scope():
                    if binding_identity != sorted(await self._read_recovery_storage(self._bindings), key=digest):
                        raise SubmissionBlocked('recovery_account_binding_changed')
                    self._require_terminal_recorder(core.markets_recorder)
                    cancelled = await core.markets_recorder.reject_prepared_order(connector, attempt['order_id'])
                await connector._order_tracker.process_order_update(OrderUpdate(
                    order.trading_pair, time.time(), OrderState.FAILED, order.client_order_id))
                self.owner.sent_intents.discard(order.client_order_id)
                if cancelled is not None:
                    raise cancelled
                continue
            if await self._reject_saved_submission(core, connector, attempt, order):
                continue
            if self.isolated and attempt['order_id'] in self.quarantined:
                continue  # Restore its reservation now; the existing GET worker resolves it in background.
            self.bootstrap_orders[order.client_order_id] = (attempt, order)
        await self._prove_bootstrap_orders(core)
        if self.isolated:
            pending, bindings = await self._read_bootstrap_storage(self._read_cohort)
            self._isolate(pending, authority=self._cohort_authority(await self.owner.observe_state(), bindings))

    async def _prove_bootstrap_orders(self, core):
        pending = dict(self.bootstrap_orders)
        retries = {}

        async def prove(identity):
            attempt, order = pending[identity]
            connector = self.owner.connectors[attempt['context']['executor']['connector_name']]
            try:
                await self._merge(core, connector, attempt, order)
            except (OSError, ClientError) as error:
                if not transient_read(error):
                    raise
                previous = retries[identity][1] if identity in retries else 0
                failures = min(previous + 1, 5)
                delay = max(min(15, 2 ** (failures - 1)) * random.uniform(.8, 1.2), retry_after(error))
                retries[identity] = (time.monotonic() + delay, failures, error)
            else:
                pending.pop(identity)
                retries.pop(identity, None)

        while pending:
            now = time.monotonic()
            ready = [identity for identity in pending if identity not in retries or retries[identity][0] <= now]
            if ready:
                await self.owner._read_owner_async(identity_only=True)
                await run_recovery_workers(ready, prove)
            if retries:
                identity = min(retries, key=lambda identity: retries[identity][0])
                deadline, _, error = retries[identity]
                await self.note_bootstrap_wait(error, max(0, deadline - time.monotonic()), order_id=identity)
                await asyncio.sleep(max(0, deadline - time.monotonic()))

    def _read_unapplied_fill_attempts(self):
        from hummingbot.model.runtime_journal import RuntimeJournal

        oldest = func.min(RuntimeJournal.id).label('oldest')
        pending = (select(RuntimeJournal.order_id, oldest)
                   .where(RuntimeJournal.kind == 'fill', RuntimeJournal.applied.is_(False))
                   .group_by(RuntimeJournal.order_id).order_by(oldest).limit(MAX_ATTEMPTS + 1).subquery())
        statement = (select(pending.c.order_id.label('journal_order_id'), SubmissionAttempt, Order.exchange_order_id)
                     .outerjoin(SubmissionAttempt, SubmissionAttempt.order_id == pending.c.order_id)
                     .outerjoin(Order, (Order.id == pending.c.order_id) & Order.creation_pending.is_(False))
                     .order_by(pending.c.oldest))
        with self.owner.engine.connect() as connection:
            rows = connection.execute(statement).mappings().all()
        if len(rows) > MAX_ATTEMPTS:
            raise SubmissionBlocked('automatic_recovery_scope_limit')
        return {row['journal_order_id']: dict(row) if row['order_id'] is not None else None for row in rows}

    async def project(self, core):
        """Apply only terminal, fully proved orders missing their native hold transfer."""
        from hummingbot.model.runtime_journal import held_order_snapshot
        from hummingbot.strategy_v2.executors.order_executor.data_types import OrderExecutorConfig
        from hummingbot.strategy_v2.executors.position_executor.data_types import PositionExecutorConfig
        from hummingbot.strategy_v2.models.base import RunnableStatus
        from hummingbot.strategy_v2.models.executors import CloseType
        from hummingbot.strategy_v2.models.executors_info import ExecutorInfo
        proved = {}
        verify = dict(self.bootstrap_orders)

        async def prove(identity):
            attempt, order = verify[identity]
            connector = self.owner.connectors[attempt['context']['executor']['connector_name']]
            status, trades = await self._merge(core, connector, attempt, order)
            if status.new_state not in (OrderState.FILLED, OrderState.CANCELED):
                if identity in self.bootstrap_orders:
                    raise IOError('Recovery is waiting for native startup cancellation to become terminal')
                raise SubmissionBlocked('recovery_terminal_proof_required')
            proved[identity] = status, trades

        await run_recovery_workers(verify, prove)
        # Verification above can commit fills. Take the journal cohort only
        # afterward so those fills can be transferred in this same startup.
        attempts = await self._read_bootstrap_storage(self._read_unapplied_fill_attempts)
        verify.clear()
        ready_to_project = {}
        for identity, attempt in attempts.items():
            if self.isolated and identity in self.quarantined:
                continue  # The original journal work remains unapplied until exact terminal proof.
            if not attempt or not eligible(attempt['context']):
                raise SubmissionBlocked('recovery_fill_context_missing')
            raw = attempt['context']['executor']
            model = OrderExecutorConfig if raw.get('type') == 'order_executor' else PositionExecutorConfig
            config = model.model_validate(raw)
            orchestrator = core.strategy.executor_orchestrator
            # Position durability is also required when optional drawdown
            # limits are disabled. In that case require the actual controller's
            # managed session/market, rather than treating an absent risk
            # policy as a financial conflict or accepting arbitrary journals.
            controller = orchestrator.strategy.controllers.get(config.controller_id)
            current = getattr(controller, 'config', None)
            covered = (orchestrator._mm_contains(config.controller_id, config.connector_name, config.trading_pair)
                       if orchestrator._mm_scope() else current is not None
                       and getattr(current, 'mm_session_id', None) == config.mm_session_id
                       and (getattr(current, 'connector_name', None), getattr(current, 'trading_pair', None))
                       == (config.connector_name, config.trading_pair))
            if not covered:
                raise SubmissionBlocked('recovery_position_application_conflict')
            connector = self.owner.connectors[config.connector_name]
            order = self._restore_order(connector, attempt)
            ready_to_project[identity] = config, order
            if identity not in proved:
                verify[identity] = attempt, order

        executor_ids = list(dict.fromkeys(config.id for config, _ in ready_to_project.values()))
        if executor_ids and await self._read_bootstrap_storage(partial(core.markets_recorder.applied_position_executors, executor_ids)):
            raise SubmissionBlocked('recovery_position_application_conflict')
        await run_recovery_workers(verify, prove)

        # Workers may finish out of order. Build holds in journal order only
        # after every proof has settled, and recheck fills that arrived meanwhile.
        groups = {}
        for identity, (config, order) in ready_to_project.items():
            proof_covers_local(order, *proved[identity])
            saved = held_order_snapshot(order)
            group = groups.setdefault(config.id, {'config': config, 'orders': []})
            group['orders'].append(saved)
        for group in groups.values():
            config, orders = group['config'], group['orders']
            info = ExecutorInfo(id=config.id, timestamp=config.timestamp, type=config.type,
                                status=RunnableStatus.TERMINATED, close_type=CloseType.POSITION_HOLD,
                                close_timestamp=time.time(), config=config, controller_id=config.controller_id,
                                net_pnl_pct=Decimal(0), net_pnl_quote=Decimal(0), is_active=False, is_trading=False,
                                cum_fees_quote=sum((Decimal(o['cumulative_fee_paid_quote']) for o in orders), Decimal(0)),
                                filled_amount_quote=sum((Decimal(o['executed_amount_quote']) for o in orders), Decimal(0)),
                                custom_info={'held_position_orders': orders, 'recovered': True})
            await core.strategy.executor_orchestrator.update_positions_from_done_executors({config.controller_id: [info]})
            core.strategy.executor_orchestrator._update_cached_performance(config.controller_id, info)

    def attach_quarantined_entries(self, core):
        """Restore native lifecycle ownership without constructing another POST."""
        from hummingbot.strategy_v2.executors.position_executor.data_types import PositionExecutorConfig
        from hummingbot.strategy_v2.executors.position_executor.position_executor import PositionExecutor
        orchestrator = core.strategy.executor_orchestrator
        existing = {executor.config.id: executor for rows in orchestrator.active_executors.values() for executor in rows}
        prepared = []
        for identity, attempt in self.quarantined.items():
            config = PositionExecutorConfig.model_validate(attempt['context']['executor'])
            controller = core.strategy.controllers.get(config.controller_id)
            current = getattr(controller, 'config', None)
            if ((getattr(current, 'connector_name', None), getattr(current, 'trading_pair', None))
                    != (config.connector_name, config.trading_pair)):
                raise SubmissionBlocked('recovery_position_application_conflict')
            order = self.owner.connectors[config.connector_name]._order_tracker.fetch_order(identity)
            if order is None:
                raise SubmissionBlocked('recovery_order_identity_mismatch')
            if config.id in existing:
                executor = existing[config.id]
                if not executor._open_order or executor._open_order.order is not order:
                    raise SubmissionBlocked('recovery_position_application_conflict')
                continue
            if any(item.config.id == config.id for item in prepared):
                raise SubmissionBlocked('recovery_position_application_conflict')
            # Native amount/price were quantized before the immutable intent;
            # the proposal may have finer precision than the venue permits.
            config = config.model_copy(update={'amount': order.amount, 'entry_price': order.price})
            executor = PositionExecutor(core.strategy, config)
            executor.bind_pending_entry(order)
            prepared.append(executor)
        for executor in prepared:
            orchestrator.active_executors.setdefault(executor.config.controller_id, []).append(executor)
            executor.start()

    async def defer_shutdown(self, core, *, retiring=False):
        """Detach only journal-owned uncertain entries, never fabricate an order terminal."""
        if not self.active:
            return set()
        # Keep recorder updates serialized with this proof while PostgreSQL
        # runs off-loop. Read-only results can be discarded at the deadline.
        async with self.owner.order_write_scope():
            row = await self.owner.observe_shutdown_state()
            pending, bindings = await asyncio.to_thread(self._read_cohort, retiring_state=row if retiring else None)
            if not pending or bindings is None:
                return set()
            if self._isolate(pending, retiring=retiring, authority=self._cohort_authority(row, bindings)):
                records = self.quarantined
            elif not retiring and await self._can_defer_paused_spot(core, pending, row, bindings):
                records = {attempt['order_id']: attempt for attempt in pending}
            else:
                return set()
            configs = {item['context']['executor']['id'] for item in records.values()}
            applied = await asyncio.to_thread(core.markets_recorder.applied_position_executors, configs)
            self.owner.require_owner_connection()
            if applied or self.owner.has_pending_halt:
                return set()
            return self._detach_shutdown_entries(core, records, configs)

    def _detach_shutdown_entries(self, core, records, configs):
        orchestrator = getattr(getattr(core, 'strategy', None), 'executor_orchestrator', None)
        remove = []
        if orchestrator is not None:
            for controller_id, executors in orchestrator.active_executors.items():
                for executor in executors:
                    if executor.config.id not in configs:
                        continue
                    if executor.config.type != 'position_executor':
                        return set()
                    tracked = [*executor._failed_orders, executor._open_order, executor._close_order, executor._take_profit_limit_order]
                    identities = {item.order_id for item in tracked if item}
                    expected = {identity for identity, item in records.items()
                                if item['context']['executor']['id'] == executor.config.id}
                    if (not expected <= identities or any(item and item.order and item.executed_amount_base
                                                          and item.order_id not in expected for item in tracked)):
                        return set()  # Mixed financial effects still require full native proof.
                    remove.append((controller_id, executor))
            for controller_id, executor in remove:
                orchestrator.active_executors[controller_id].remove(executor)
                executor.stop()  # The native order and durable work stay unresolved.
        self.status.update(phase='settled_stopped', reason_code='uncertain_effects_retained')
        return set(records)

    async def _can_defer_paused_spot(self, core, pending, row, bindings):
        from hummingbot.model.trade_fill import TradeFill

        # Verified Spot intents can survive a drain with the gate closed even
        # when the original fee reservation cannot authorize scoped trading.
        if self.owner.allow_new_orders:
            return False
        try:
            if self._bound_attempts(pending, row, bindings=bindings) is None:
                return False
            directions = {}
            for attempt in pending:
                context = attempt['context']
                if attempt['state'] != 'uncertain' or context['executor']['connector_name'] != 'okx':
                    return False
                identity = attempt['order_id']
                original = InFlightOrder.from_json(context['order'])
                order = self.owner.connectors['okx']._order_tracker.fetch_order(identity)
                if (order is None or identity != original.client_order_id or order.exchange_order_id is not None
                        or order.current_state not in (OrderState.PENDING_CREATE, OrderState.PENDING_CANCEL)
                        or order.trading_pair != original.trading_pair or order.trade_type != original.trade_type
                        or order.order_type != original.order_type or order.position != original.position
                        or order.price != original.price or order.amount != original.amount
                        or order.executed_amount_base or order.executed_amount_quote or order.order_fills):
                    return False
                directions[identity] = order.trade_type.name
        except (KeyError, ValueError, ArithmeticError, TypeError, AttributeError):
            return False

        def read():
            with core.trade_fill_db.get_new_session() as session:
                return dict(session.execute(select(Order.id, Order.last_status).where(
                    Order.id.in_(directions), Order.creation_pending.is_(True), Order.market == 'okx',
                    Order.exchange_order_id.is_(None), Order.position_applied.is_(False),
                    ~select(TradeFill.order_id).where(TradeFill.order_id == Order.id).exists())).all())

        saved = await asyncio.to_thread(read)
        return saved == {identity: f'Pending{side.title()}' for identity, side in directions.items()}

    async def _publish_recovery_state(self, *, nowait=False):
        async with self.owner.order_write_scope():
            snapshot = dict(self.status)

            def publish(connection, row, state):
                state['automatic_recovery'] = snapshot
                return True, None

            _, cancelled = await self.owner._drain_recovery_write(publish, nowait=nowait)
            if cancelled is not None:
                raise cancelled

    def _schedule_retry(self, reason, *, phase='reconciling', minimum_delay=0):
        self.failures = min(self.failures + 1, 10)
        delay = max(minimum_delay, min(15, 2 ** min(self.failures - 1, 4)) * random.uniform(.8, 1.2))
        self.next_poll = time.monotonic() + delay
        now = time.time()
        self.status.update(phase=phase, reason_code=reason, next_retry_at=now + delay,
                           operator_required=now - self.status.get('started_at', now) >= 300)

    def _attempt_ready_at(self, identity, *, force=False, default=0):
        local_retry = self.attempt_retry.get(identity, (default, 0))[0] if self.isolated and not force else default
        return max(local_retry, self.venue_retry_at.get(identity, 0))

    async def _publish_pending_retry(self, remaining):
        now = time.monotonic()
        default = now + 1 if self.isolated else now
        self.next_poll = min(self._attempt_ready_at(attempt['order_id'], default=default) for attempt in remaining)
        wall_time = time.time()
        # A last-finishing 51603 must not turn another order's read outage into absence.
        if self.isolated:
            current = {attempt['order_id'] for attempt in remaining}
            self._not_found.intersection_update(current)
            self.status['reason_code'] = ('order_not_found_inconclusive' if current == self._not_found
                                          else 'order_proof_pending')
        self.status.update(retry_count=self.status.get('retry_count', 0) + 1, next_retry_at=wall_time + max(0, self.next_poll - now),
                           operator_required=wall_time - self.status.get('started_at', wall_time) >= 300)
        await self._publish_recovery_state()

    async def _recover_pending(self, core, pending, bindings, *, force):
        binding_identity = sorted(bindings, key=digest)
        batch_status = self.status
        now = time.monotonic()
        ready = []
        for attempt in pending:
            context = attempt['context']
            if not eligible(context) or sorted(context['bindings'], key=digest) != binding_identity:
                raise SubmissionBlocked('recovery_account_binding_changed')
            if now >= self._attempt_ready_at(attempt['order_id'], force=force):
                ready.append(attempt)
        deferred_errors = []
        scans, locks = {}, {}

        async def open_orders(connector, *, after_fills):
            # Share the discovery read only within this retry and connector.
            # Confirmation must start after this particular order's fills.
            read = partial(self.owner._open_orders, connector, max_pages=MAX_ORDER_PROOF_PAGES)
            if after_fills:
                return await read()
            async with locks.setdefault(connector, asyncio.Lock()):
                if connector not in scans:
                    scans[connector] = await read()
                return scans[connector]

        async def recover(attempt):
            identity = attempt['order_id']
            connector = self.owner.connectors[attempt['context']['executor']['connector_name']]
            order = connector._order_tracker.fetch_order(identity)
            if order is None:
                order = self._restore_order(connector, attempt)
            try:
                if not await self._reject_saved_submission(core, connector, attempt, order):
                    options = {}
                    if self.isolated and identity in self.attempt_retry:
                        options['open_orders'] = partial(open_orders, connector)
                    await asyncio.wait_for(self._merge(core, connector, attempt, order, **options), timeout=10)
            except (OSError, ClientError) as error:
                if isinstance(error, ClientError) and not transient_read(error):
                    raise
                minimum = retry_after(error)
                if minimum > 0:
                    self.venue_retry_at[identity] = time.monotonic() + minimum
                if not self.isolated:
                    deferred_errors.append(error)
                    return  # Settle independent positive proofs before scheduling a global retry.
                previous = self.attempt_retry.get(identity, (0, 0))[1]
                failures = min(previous + 1, 5)
                delay = max(minimum, min(15, 2 ** (failures - 1)) * random.uniform(.8, 1.2))
                self.attempt_retry[identity] = (time.monotonic() + delay, failures)
                if isinstance(error, OKXOrderNotFoundError):
                    self._not_found.add(identity)
                else:
                    self._not_found.discard(identity)
            except SubmissionBlocked as error:
                if str(error) in MANUAL_PROOFS:
                    self.owner.allow_new_orders = False
                raise
            else:
                self._not_found.discard(identity)
                self.attempt_retry.pop(identity, None)
                self.venue_retry_at.pop(identity, None)
                self.status['last_progress_at'] = time.time()

        await run_recovery_workers(ready, recover)
        # A newly uncertain order wakes the next pass. Its pause must not be
        # overwritten by a shared retry for earlier work.
        if deferred_errors and self.status is batch_status:
            raise max(deferred_errors, key=retry_after)

    async def step(self, core, *, force=False):
        if not self.active or not force and time.monotonic() < self.next_poll:
            return
        row = await self.owner.observe_state()
        core.trade_fill_db.assert_persistence_healthy()
        try:
            pending, bindings = await self._read_recovery_storage(self._read_cohort)
            if not self.isolated and self._isolate(pending, authority=self._cohort_authority(row, bindings)):
                row = await self.owner.observe_state()
                recovery = row['recovery_state'] or {}
                self.owner.allow_new_orders = bool(not recovery.get('halt') and not recovery.get('pending_mutations')
                                                   and not self.owner.shutdown_requested and not self.owner.stopping()
                                                   and row['desired_state'] == 'running'
                                                   and row['control_version'] == self.owner.version)
            if len(pending) > MAX_ATTEMPTS:
                async with self.owner.order_write_scope():
                    await self.owner._require_recovery_async('automatic_recovery_scope_limit')
                self.status.update(phase='manual_required', operator_required=True, reason_code='automatic_recovery_scope_limit')
                return
            if self.venue_retry_at:
                pending_ids = {attempt['order_id'] for attempt in pending}
                self.venue_retry_at = {identity: deadline for identity, deadline in self.venue_retry_at.items()
                                       if identity in pending_ids}
            await self._recover_pending(core, pending, bindings, force=force)
            remaining, bindings = await self._read_recovery_storage(self._read_cohort)
            row = await self.owner.observe_state(include_pending=True)
            if self.isolated and remaining:
                if not self._isolate(remaining, authority=self._cohort_authority(row, bindings)):
                    self.owner.allow_new_orders = False
                    raise MarketReadinessBlocked('uncertain_reservation_unavailable')
                recovery = row['recovery_state'] or {}
                self.owner.allow_new_orders = bool(not recovery.get('halt') and not recovery.get('pending_mutations')
                                                   and not self.owner.shutdown_requested and not self.owner.stopping()
                                                   and row['desired_state'] == 'running'
                                                   and row['control_version'] == self.owner.version)
                self.status.update(phase='reconciling' if self.owner.allow_new_orders else 'settled_stopped')
                await self._publish_pending_retry(remaining)
                return
            if not remaining:
                self.quarantined.clear()
                self.attempt_retry.clear()
                self._not_found.clear()
                self.venue_retry_at.clear()
                self.status.update(isolated=False, quarantined_orders=0, order_ids=[], admission_mode='paused',
                                   reserved_base={}, reserved_quote_worst_case='0')
            recovery = row['recovery_state'] or {}
            if (recovery.get('halt') or recovery.get('pending_mutations') or self.owner.shutdown_requested or self.owner.stopping()
                    or row['desired_state'] != 'running' or row['control_version'] != self.owner.version
                    or row['config_file_path'] != self.owner.config_file_path):
                self.status.update(phase='settled_stopped', reason_code='current_control_blocks_resume')
                if remaining:
                    await self._publish_pending_retry(remaining)
                else:
                    await self._publish_recovery_state()
                return
            if remaining:
                self.status.update(phase='reconciling', reason_code='order_proof_pending')
                await self._publish_pending_retry(remaining)
                return
            if self.resume_scope is not None:
                self.owner._check_mm_authority(row, self.resume_scope, submission=False)
            elif self.owner.mm_ready_check is not None and not self.owner.mm_ready_check():
                raise SubmissionBlocked('recovery_readiness_pending')
            self.owner._check_intents(core.markets_recorder, pending=row['pending_intents'])
            reconciling = self.status
            idle = self.idle_status(reconciling.get('cold_recovery_supported', False))
            identity = reconciling.get('order_id') or 'runtime'

            version, config_path = self.owner.version, self.owner.config_file_path

            def resume(connection, locked, state):
                if state.get('halt') or state.get('pending_mutations'):
                    raise SessionSubmissionBlocked('Current safety state blocks resume')
                if (locked['control_version'], locked['config_file_path'], locked['desired_state']) != (version, config_path, 'running'):
                    return False, False
                unresolved = select(SubmissionAttempt.order_id).where(SubmissionAttempt.state == 'uncertain').exists()
                if connection.scalar(select(unresolved)):
                    return False, False
                state.update(automatic_recovery=idle)
                self._audit(connection, 'automatic_recovery_resumed', identity, 'succeeded', 'current_authority_verified')
                return True, True

            # Keep the pause visible until the same proof can safely reopen the
            # gate. A newer cancel/send timeout may supersede it during the wait.
            async with self.owner.order_write_scope():
                if self.status is not reconciling or self.owner.shutdown_requested or self.owner.stopping():
                    return
                resumed, cancelled = await self.owner._drain_recovery_write(resume)
                if resumed:
                    self.accept_committed_idle(idle)
                    self.owner.allow_new_orders = not self.owner.shutdown_requested and not self.owner.stopping()
                if cancelled is not None:
                    raise cancelled
            self.failures = 0
        except asyncio.CancelledError:
            raise
        except PoolTimeout:
            self.owner.allow_new_orders = False
            self.owner.require_owner_connection()
            core.trade_fill_db.assert_persistence_healthy()
            # A missed checkout has no database effects. Retry without entering the same busy pool to publish status.
            self._schedule_retry('recovery_storage_busy')
        except Exception as error:
            await self.owner.observe_halt()  # Never hide loss of the physical fence.
            core.trade_fill_db.assert_persistence_healthy()
            if isinstance(error, SubmissionBlocked) and str(error) in MANUAL_PROOFS:
                reason = (str(error) if str(error) in FILL_PROOF_BLOCKERS else
                          'Automatic recovery evidence conflicts with its durable account/financial scope.')
                async with self.owner.order_write_scope():
                    await self.owner._require_recovery_async(reason)
                self.status.update(phase='manual_required', reason_code=str(error), operator_required=True)
                await self._publish_recovery_state()
                return
            reason = 'order_not_found_inconclusive' if isinstance(error, OKXOrderNotFoundError) else 'order_proof_pending'
            phase = 'reconciling'
            if isinstance(error, MarketReadinessBlocked):
                phase, reason = 'waiting_for_readiness', 'market_readiness_pending'
            elif isinstance(error, SessionSubmissionBlocked):
                phase, reason = 'settled_stopped', 'session_authority_changed'
            self._schedule_retry(reason, phase=phase, minimum_delay=retry_after(error))
            try:
                await self._publish_recovery_state()
            except PoolTimeout:
                self.owner.require_owner_connection()

    def poll(self, core):
        if self.task is not None and self.task.done():
            self.task.result()
            self.task = None
        if self.active and self.task is None and time.monotonic() >= self.next_poll:
            self.task = asyncio.create_task(self.step(core))

    async def close(self, *, deadline=None):
        task = self.task
        if task is not None:
            if not task.done() and not task.cancelling():
                task.cancel()
            timeout = 1 if deadline is None else max(0, deadline - asyncio.get_running_loop().time())
            done, pending = await asyncio.wait({task}, timeout=timeout)
            if pending:
                raise RuntimeError('Automatic reconciliation did not drain; retain ownership until process exit')
            await asyncio.gather(*done, return_exceptions=True)
            if self.task is task:
                self.task = None
