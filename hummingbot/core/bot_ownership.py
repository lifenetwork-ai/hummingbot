"""Dedicated PostgreSQL session ownership and conservative exchange recovery."""
import asyncio
import json
import logging
import re
import time
import uuid
import weakref
from collections import deque
from contextlib import aclosing, asynccontextmanager, contextmanager, nullcontext
from copy import deepcopy
from datetime import datetime
from decimal import Decimal
from functools import partial
from urllib.parse import urlparse

from aiohttp import ClientError
from psycopg2 import Error as PostgreSQLError
from sqlalchemy import Text, case, column, func, select, text, update, values
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DBAPIError, OperationalError, SQLAlchemyError, TimeoutError as PoolTimeout

from hummingbot.connector.okx_account_observations import (
    WALLET_RECHECK_WAIT_SECONDS,
    WalletEvidence,
    live_account_identity,
    pending_wallet_rechecks,
    wait_wallet_confirmations,
)
from hummingbot.connector.okx_order_status import (
    OKXPriceLimitOrderRejection,
    price_recently_rejected,
    remember_rejected_price,
    submission_receipt,
)
from hummingbot.connector.okx_order_terms import MAX_SIGNED_ORDER_LIFETIME_MS
from hummingbot.connector.okx_position_evidence import cross_hold_compatible
from hummingbot.core.control_errors import ControlConflict
from hummingbot.core.data_type.common import OrderType, PositionAction, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.engine_diagnostics import (
    active_shutdown_stages,
    observe_spot_intent,
    submission_timing,
    timed_submission_lock,
    trace_runtime,
)
from hummingbot.core.halt_diagnostics import UNSENT_INTENT_HALT, is_risk_halt, record_halt
from hummingbot.core.mm_readiness import MARKET_DATA_WAITS
from hummingbot.core.operational_warnings import OperationalWarnings
from hummingbot.core.order_submission_guard import (
    SUPPORTED_CONNECTORS,
    IntentAdmissionBusy,
    MarketDataOrderWait,
    MarketReadinessBlocked,
    PositionCheckpointOrderWait,
    QuoteRefreshRequired,
    SessionSubmissionBlocked,
    SpotOutflowPending,
    SubmissionBlocked,
    current_executor_scope,
    current_quote_level,
    current_session_scope,
    has_rejection_proof,
    no_ack_or_fill,
    spot_maker_receipt,
)
from hummingbot.core.position_scope import checked_position_key
from hummingbot.core.recovery import gather_venue_proof_reads
from hummingbot.core.startup_order_reconciliation import UntrackedOpenOrders, reconcile_open_order_visibility
from hummingbot.core.submission_admission import MAX_INTENT_BATCH, QueuedIntent, QueuedSendRead, SubmissionAdmission
from hummingbot.core.utils.read_retry import (
    retry_after,
    retryable_order_read_error,
    shutdown_order_read,
    transient_read,
)
from hummingbot.core.web_assistant.connections.data_types import OKX_CANCEL_PATHS as CANCEL_PATHS
from hummingbot.model.bot_state import BOT_STATE_OBSERVATION_COLUMNS, BotState
from hummingbot.model.bot_state_store import BotStateStore
from hummingbot.model.db_migration.postgres.connection import (
    IDLE_SESSION_TIMEOUT_SECONDS,
    checkout_for_observation,
    without_pool_wait,
)
from hummingbot.model.db_migration.postgres.errors import retryable_postgres_error
from hummingbot.model.db_migration.postgres.locks import OWNER_KEY, OWNER_NAMESPACE
from hummingbot.model.order import Order

ORDER_PATH = "/api/v5/trade/order"
ACCOUNT_PATHS = {"/api/v5/account/set-leverage", "/api/v5/account/set-position-mode"}
# Add one early retry for brief row locks, then return to the existing cadence.
# All waiting orders share the same cooldown.
INTENT_ADMISSION_RETRY_DELAYS = (.025, .075, .15, .25, .5)
# Leave transport headroom inside OKX expTime, including after the journal commit.
MM_SEND_HEADROOM_SECONDS = .250
# Drain a full burst of admitted orders when their responses are already ready.
MAX_ORDER_RECEIPT_BATCH = 10
POSITION_CHECKPOINT_ORDER_WAIT_SECONDS = 1.0
POSITION_CHECKPOINT_ORDER_RECHECK_SECONDS = .1
SHUTDOWN_ORDER_PROOF_CONCURRENCY = 6
PROFILE_HANDOFF_ORDER_PROOF_CONCURRENCY = 10
SHUTDOWN_TIMEOUT_SECONDS = 8.0
STARTUP_OPEN_ORDER_PROOF_SECONDS = 90
OPEN_ORDER_PAGE_TIMEOUT_SECONDS = 5
OWNER_SESSION_REFRESH_SECONDS = IDLE_SESSION_TIMEOUT_SECONDS / 3


@contextmanager
def _ownership_autocommit(connection):
    """Use one implicit PostgreSQL transaction on an idle owner session."""
    from psycopg2.extensions import TRANSACTION_STATUS_IDLE

    raw = connection.connection.driver_connection
    autocommit = raw.autocommit
    # Preserve the mode of an already-open transaction, including one opened
    # by a direct DBAPI cursor.
    change_mode = not connection.in_transaction() and raw.get_transaction_status() == TRANSACTION_STATUS_IDLE
    try:
        # Repeated SQLAlchemy isolation execution_options register unbounded
        # pool-reset callbacks on this process-lifetime connection. Change only
        # the documented Psycopg flag; SQLAlchemy's transaction is ended below.
        if change_mode:
            raw.autocommit = True
        yield change_mode
    finally:
        if not connection.closed:
            try:
                if connection.in_transaction():
                    connection.rollback()
                if connection.invalidated:
                    connection.close()
                elif change_mode:
                    raw.autocommit = autocommit
            except Exception:
                # close() alone returns a live DBAPI session to the pool. Discard
                # an uncertain mode before it can reach any later writer.
                connection.invalidate()
                connection.close()
                raise


class OwnershipLost(SubmissionBlocked):
    def __init__(self, message, *, reason_code='ownership_check_failed', diagnostic=None):
        super().__init__(message)
        self.reason_code = reason_code
        self.diagnostic = dict(reason_code=reason_code, **(diagnostic or {}))


class _SharedReadExpired(SessionSubmissionBlocked):
    """The conditional UPDATE positively affected zero rows. No marker was written."""


# Only a read optimization. An aged peer always takes the normal fresh read.
MAX_SEND_READ_AGE_SECONDS = .05


class _SendConnection:
    """One checkout used sequentially by the authority read and marker workers."""

    def __init__(self):
        self.connection = None
        self.confirmed_marker = None
        self.send_read = None
        self.peer_ids = ()
        self.read_at = None
        self.observation = None
        self.successor = None
        self.closed = False

    @contextmanager
    def marker_connection(self, connection):
        # A cohort can pass an idle, validated checkout to the next writer.
        # Never pass an open transaction, an error or a marker receipt.
        try:
            with _ownership_autocommit(connection) as implicit:
                yield
        except BaseException:
            connection.close()
            raise
        if implicit and self.successor is not None and not connection.closed and not connection.invalidated:
            self.connection = connection
        else:
            connection.close()

    def take(self):
        connection, self.connection = self.connection, None
        return connection

    def close(self):
        self.take().close()

    async def __aenter__(self):
        return self

    async def transfer_idle_checkout(self):
        # Resolve cancellation of a queued peer *before* the last dispatch
        # check. No cleanup await may intervene between that check and transport.
        peer = self.successor
        if self.connection is not None and peer is not None and not peer.closed and peer.connection is None:
            peer.connection = self.take()
        else:
            await self.release_checkout()

    async def __aexit__(self, error_type, *_):
        self.closed = True
        self.send_read = None
        if error_type is not None and self.successor is not None:
            self.successor.observation = None
        await self.release_checkout()

    async def release_checkout(self):
        if self.connection is not None:
            from hummingbot.connector.markets_recorder import MarketsRecorder

            _, cancelled = await MarketsRecorder._drain_order_write(self.close)
            if cancelled is not None:
                raise cancelled


class _WalletWait:
    """Wallet, fill and terminal proofs share one deadline per stage, including requeueing."""

    def __init__(self, timing, pending, *, outflow=None):
        self.timing = timing
        self.pending = pending
        self.outflow = outflow
        self.deadline = None

    def available(self):
        return self.deadline is None or asyncio.get_running_loop().time() < self.deadline

    def should_yield_writer(self):
        return self.available() and (bool(self.pending()) or self.outflow is not None and self.outflow() is not None)

    async def wait_before_writer(self):
        # Both proofs progress independently. A wallet change during terminal
        # reconciliation must be seen before joining the writer queue.
        waited = await self.wait(self.pending())
        while self.outflow is not None and self.available():
            progress = self.outflow()
            if progress is None or not await self.wait((), progress=progress, proof='outflow'):
                break
            waited = True
            await self.wait(self.pending())
        return waited

    async def wait_after_block(self, error):
        if isinstance(error, SpotOutflowPending) and error.terminal_recheck is not None:
            return await self.wait((), progress=error.terminal_recheck, proof='outflow')
        if isinstance(error, MarketDataOrderWait) and error.fill_recheck is not None:
            return await self.wait((), progress=error.fill_recheck, proof='fill')
        return await self.wait(error.wallet_rechecks)

    async def wait(self, confirmations, *, progress=None, proof='wallet'):
        # A wakeup never authorizes a send. Reacquire the writer and repeat
        # owner, session, funds, expiry and quote checks on fresh evidence.
        if (not confirmations and progress is None) or not self.available():
            return False
        if self.deadline is None:
            self.deadline = asyncio.get_running_loop().time() + WALLET_RECHECK_WAIT_SECONDS
        try:
            with submission_timing(self.timing.replace('wallet', proof)):
                async with asyncio.timeout_at(self.deadline):
                    if progress is not None:
                        await progress.wait()  # The next turn checks the wallet again.
                    while confirmations:
                        await wait_wallet_confirmations(confirmations)
                        confirmations = tuple(event for event in self.pending() if not event.is_set())
        except TimeoutError:
            return False
        return True


class BotOwnership:
    def __init__(self, engine, bot_id, *, stopping=None, scoped_recovery=False, on_outflow_terminal_pending=None,
                 on_halt_pending=None, spot_buy_pacing_slices=1):
        self._spot_buy_pacing_slices = spot_buy_pacing_slices
        self.engine = engine
        self.store = BotStateStore(engine, bot_id)
        self.owner_uuid = str(uuid.uuid4())
        self.generation = None
        self.connection = None
        self.backend_pid = None
        self._owner_last_read_at = 0.
        self._owner_read_task = None
        self._pending_halt = ((), None)
        self._shutdown_risk_deadlines = []
        self._shutdown_risk_writer = None
        self._core_shutdown_lock = asyncio.Lock()
        self._core_shutdown_task = None
        self._halt_write_lock = asyncio.Lock()
        self._on_halt_pending = on_halt_pending
        self.lost = False
        self._ownership_failure = None
        self.allow_new_orders = False
        self.scoped_recovery_enabled = scoped_recovery
        self.shutdown_requested = False
        self.stopping = stopping or (lambda: False)
        self.reconciling = False
        self.version = None
        self.config_file_path = None
        self.connectors = {}
        self._intent_admission_retry_at = 0.
        self._last_busy_response = None
        self._busy_until = self._next_entry = 0.
        self._intent_admission_retry_index = 0
        self._intent_admission_warnings = OperationalWarnings(maximum=1)
        self.active_intents = set()
        self.sent_intents = set()
        self._unresolved_intent_batch = set()
        # Proof follows the actual rejected order object, including references
        # captured by shutdown, without retaining retired IDs indefinitely.
        self.unsent_rejections = weakref.WeakValueDictionary()
        self.exchange_rejections = weakref.WeakValueDictionary()
        self.submission_tasks = set()
        self._submission_order_tasks = {}
        self.submission_admission = SubmissionAdmission()
        self.position_checkpoint_ready = asyncio.Event()
        self.terminal_tasks = set()
        self.transport_tasks = {}
        self._handled_transport_failures = weakref.WeakKeyDictionary()
        self._handled_cancel_transport_failures = weakref.WeakKeyDictionary()
        self._order_receipts = deque()
        self._order_receipt_writer = None
        self.account_lock = asyncio.Lock()
        self._cancel_proof_lock = asyncio.Lock()
        self._queued_cancel_proof = None
        self._queued_cancel_waiters = 0
        self.account_token = None
        self.mm_wallet_scope = None
        self.mm_ready_check = None
        self.mm_order_ready_check = None
        self.mm_spot_entry_denial = None
        self.mm_order_readiness_reason = None
        self.mm_quote_check = None
        self._drain_mm_drawdown_checkpoint = None
        self.runtime_ready_check = None
        self.intent_scopes = {}
        self.cleanup_operation_id = None
        self.cleanup_versions = {}
        self.cleanup_intents = {}
        self.spot_outflow = None
        self._on_outflow_terminal_pending = on_outflow_terminal_pending
        self._handoff_spot_outflow = None
        self.listing_bootstrap = None
        self.volatility_checkpoints = None
        from hummingbot.core.automatic_recovery import AutomaticOrderRecovery
        self.automatic_recovery = AutomaticOrderRecovery(self)

    def begin_shutdown(self):
        """Process-lifetime fence; cleanup/cancellation still retains ownership."""
        self.shutdown_requested = True
        self.allow_new_orders = False
        self.reconciling = False

    def _check_shutdown(self):
        if self.shutdown_requested or self.stopping():
            raise SessionSubmissionBlocked("Service shutdown requested; new exchange mutations are closed.")

    def try_acquire(self) -> bool:
        if self.lost:
            raise OwnershipLost("Lost ownership cannot be reconnected in place; stop tasks and restart the service.")
        if self.connection is not None:
            self.check_owner()
            return True
        connection = self.engine.connect()
        locked = False
        try:
            locked = connection.execute(text("SELECT pg_try_advisory_lock(:namespace, :key)"),
                                        {"namespace": OWNER_NAMESPACE, "key": OWNER_KEY}).scalar()
            if not locked:
                return False
            row = connection.execute(select(BotState).where(BotState.bot_id == self.store.bot_id).with_for_update()).mappings().one()
            recovery = dict(row["recovery_state"] or {})
            pending = connection.execute(select(Order.id).where(Order.creation_pending.is_(True)).limit(1)).first()
            shutdown_fence = (recovery.get('halt') and recovery.get('halt_kind') == 'shutdown_pending'
                              and not recovery.get('reason'))
            # A second cleanup can drain runtime_active after an earlier timeout
            # while retaining its fence. Recheck the same verified checkpoint on
            # successor acquisition even when no live/pending work remains.
            if pending or recovery.get("pending_mutations") or recovery.get("runtime_active") or shutdown_fence:
                from sqlalchemy.orm import Session

                from hummingbot.model.runtime_journal import can_bootstrap
                with Session(bind=connection) as session:
                    automatic = ((not recovery.get('halt') or shutdown_fence)
                                 and not recovery.get('pending_mutations')
                                 and can_bootstrap(session, row))
                if automatic:
                    if recovery.get('halt_kind') == 'shutdown_pending':
                        recovery.pop('halt', None)
                        recovery.pop('halt_kind', None)
                        recovery.pop('halt_diagnostic', None)
                    if (row['desired_state'] == 'stopped' and not recovery.get('reason')
                            and not recovery.get('credential_operation')):
                        # The successor holds the physical fence with no core
                        # attached. The verified ledger retains every pending
                        # venue effect for a stopped recovery review.
                        recovery.pop('shutdown_incomplete', None)
                        recovery['runtime_active'] = False
                    prior = recovery.get('automatic_recovery') or {}
                    started_at = time.time()
                    if pending and prior.get('phase') in (
                            'reconciling', 'bootstrapping_recovery', 'waiting_for_readiness', 'settled_stopped'):
                        previous_start = prior.get('started_at')
                        if type(previous_start) in (int, float) and 0 < previous_start <= started_at:
                            started_at = previous_start
                    recovery['automatic_recovery'] = dict(phase='bootstrapping_recovery', reason_code='owner_handover',
                                                          operator_required=time.time() - started_at >= 300,
                                                          started_at=started_at, cold_recovery_supported=True)
                elif not recovery.get('halt'):
                    recovery.update(halt=True, reason="A previous process has unresolved exchange effects; reconcile and verify it is stopped.")
            self.generation = row["owner_generation"] + 1
            recovery.update(runtime_journal_version=1, journal_owner_generation=self.generation)
            connection.execute(update(BotState).where(BotState.bot_id == self.store.bot_id).values(
                owner_uuid=self.owner_uuid, owner_generation=self.generation,
                heartbeat=text("clock_timestamp()"), recovery_state=recovery))
            self.backend_pid = connection.execute(text("SELECT pg_backend_pid()")).scalar()
            connection.commit()
            self.connection = connection
            self._owner_last_read_at = time.monotonic()
            self.automatic_recovery.status = dict(recovery.get('automatic_recovery') or self.automatic_recovery.status)
            return True
        finally:
            if self.connection is None:
                try:
                    connection.rollback()
                    if locked:
                        connection.execute(text("SELECT pg_advisory_unlock(:namespace, :key)"),
                                           {"namespace": OWNER_NAMESPACE, "key": OWNER_KEY})
                        connection.commit()
                finally:
                    connection.close()

    async def prepare(self, version, config_file_path):
        self.allow_new_orders = False
        self.reconciling = False
        if self.has_pending_halt:
            await self.flush_pending_halt()
            raise ControlConflict('Trading start is waiting for the HALT checkpoint.')

        def begin(connection, row, state):
            if row['control_version'] != version:
                return False, False
            state['runtime_active'] = True
            return True, True

        started = await self._retry_recovery_write(begin)
        if started is None:
            raise ControlConflict('Trading start is waiting for the recovery fence.')
        if not started:
            raise ControlConflict("Trading start was superseded before its recovery fence was written.")
        self.unsent_rejections.clear()
        self.exchange_rejections.clear()
        self._unresolved_intent_batch.clear()
        self.reconciling = True
        self.version = version
        self.config_file_path = config_file_path

    def require_owner_connection(self):
        connection = self.connection
        if self.lost or connection is None or connection.closed or connection.invalidated:
            code = ('ownership_already_lost' if self.lost else 'ownership_session_unavailable' if connection is None else
                    'ownership_connection_closed' if connection.closed else 'ownership_connection_invalidated')
            raise self._lose_ownership("The bot ownership session is unavailable.", code)
        return connection

    @trace_runtime('owner.read')
    def _read_owner(self, *, identity_only=False, include_pending=False, order_authority=False, isolated_order_id=None,
                    send_order_id=None):
        """Fresh proof on the physical owner session; writes need no state JSON."""
        connection = self.require_owner_connection()
        pooled = self._owner_read_task is not None
        try:
            statement, parameters = self._owner_read_statement(
                identity_only=identity_only, include_pending=include_pending, order_authority=order_authority,
                isolated_order_id=isolated_order_id, send_order_id=send_order_id, pooled=pooled)
            if pooled:
                with without_pool_wait(self.engine):
                    row = self._select_pooled_owner(statement, parameters)
                if row is not None:
                    row['backend_pid'] = self.backend_pid
            else:
                row = self._execute_owner_read(connection, statement, parameters)
            return self._accept_owner_read(row, physical=not pooled)
        except OwnershipLost as error:
            raise self._lose_ownership(str(error), error.reason_code) from None
        except Exception as error:
            if pooled and isinstance(error, SQLAlchemyError):
                raise SubmissionBlocked("Could not verify ownership while the physical owner read is in progress.") from None
            raise self._owner_error(error) from None

    @staticmethod
    def _execute_owner_read(connection, statement, parameters):
        with _ownership_autocommit(connection):
            row = connection.execute(statement, parameters).mappings().first()
            connection.commit()
        return dict(row) if row is not None else None

    def _accept_owner_read(self, row, *, physical):
        if not row or row['backend_pid'] != self.backend_pid:
            raise OwnershipLost("The bot ownership lock/generation no longer matches.", reason_code='ownership_identity_mismatch')
        if physical:
            self._owner_last_read_at = time.monotonic()
        return row

    async def _wait_owner_read(self):
        from hummingbot.connector.markets_recorder import MarketsRecorder

        task = self._owner_read_task
        if task is not None:
            row, cancelled = await MarketsRecorder._drain_order_job(task)
            if cancelled is not None:
                raise cancelled
            return row

    async def _read_owner_async(self, *, identity_only=False, include_pending=False):
        while self._owner_read_task is not None:
            row = await self._wait_owner_read()
            if identity_only or ('recovery_state' in row and (not include_pending or 'pending_intents' in row)):
                return row
        connection = self.require_owner_connection()
        statement, parameters = self._owner_read_statement(identity_only=identity_only, include_pending=include_pending)

        async def read():
            from hummingbot.connector.markets_recorder import MarketsRecorder

            try:
                row, cancelled = await MarketsRecorder._drain_order_write(
                    partial(self._execute_owner_read, connection, statement, parameters))
                if cancelled is not None:
                    raise cancelled
                if self.require_owner_connection() is not connection:
                    raise OwnershipLost("The bot ownership session changed during its read.", reason_code='ownership_identity_mismatch')
                return self._accept_owner_read(row, physical=True)
            except OwnershipLost as error:
                raise self._lose_ownership(str(error), error.reason_code) from None
            except Exception as error:
                raise self._owner_error(error) from None
            finally:
                self._owner_read_task = None

        self._owner_read_task = asyncio.create_task(read())
        return await self._wait_owner_read()

    def _owner_read_statement(self, *, identity_only=False, include_pending=False, order_authority=False,
                              isolated_order_id=None, send_order_id=None, pooled=False, peer_ids=()):
        columns = "pg_backend_pid() AS backend_pid" if identity_only else """
            b.bot_id, b.config_file_path, b.config_type, b.desired_state, b.control_version,
            b.acknowledged_version, b.owner_uuid, b.owner_generation, b.heartbeat, b.revision,
            pg_backend_pid() AS backend_pid,
            EXTRACT(EPOCH FROM clock_timestamp()) AS database_now""".strip()
        if order_authority:
            # Extract all risk fields together. Separate -> expressions each
            # fetch and decompress the whole out-of-line checkpoint. Preserve
            # JSON types and the original fallback for non-object state.
            columns += """,
                CASE WHEN jsonb_typeof(b.recovery_state) = 'object' THEN (
                    SELECT to_jsonb(r) FROM jsonb_to_record(b.recovery_state) AS r(
                        halt jsonb, halt_kind jsonb, reason jsonb, shutdown_incomplete jsonb,
                        pending_mutations jsonb, listing_bootstrap jsonb)
                ) ELSE b.recovery_state END AS recovery_state,
                CASE WHEN jsonb_typeof(b.mm_session->'catalogue') = 'object' THEN (
                    SELECT jsonb_set(b.mm_session - ARRAY['anchors', 'config_hash'], '{catalogue}',
                        jsonb_build_object('allow_until_stopped', c.allow_until_stopped,
                                           'markets', CASE
                              WHEN jsonb_typeof(c.markets) = 'object' THEN (
                                  SELECT COALESCE(jsonb_object_agg(m.key, jsonb_build_object(
                                      'inventory_reduction', CASE WHEN jsonb_typeof(m.value->'inventory_reduction') = 'object'
                                          THEN jsonb_build_object('mode', m.value->'inventory_reduction'->'mode')
                                          ELSE m.value->'inventory_reduction' END)), '{}'::jsonb)
                                  FROM jsonb_each(c.markets) m
                                  WHERE jsonb_typeof(m.value) = 'object')
                              ELSE c.markets END))
                    FROM jsonb_to_record(b.mm_session->'catalogue') AS c(allow_until_stopped jsonb, markets jsonb)
                ) ELSE b.mm_session END AS mm_session"""
        elif not identity_only:
            columns += ", b.recovery_state, b.mm_session"
        parameters = {"bot_id": self.store.bot_id, "owner": self.owner_uuid, "generation": self.generation,
                      "namespace": OWNER_NAMESPACE, "key": OWNER_KEY}
        if include_pending:
            from hummingbot.core.automatic_recovery import MAX_ATTEMPTS

            # Read the bounded unresolved set in the same fresh statement
            # as authority. Admission and final send each take their own read.
            columns += """, (SELECT COALESCE(jsonb_agg(jsonb_build_array(p.id, p.market)), '[]'::jsonb)
                FROM (SELECT id, market FROM public.orders
                      WHERE creation_pending IS true LIMIT :pending_limit) p) AS pending_intents"""
            parameters["pending_limit"] = MAX_ATTEMPTS + 1
        if send_order_id is not None:
            columns += """, (SELECT a.context FROM public.submission_attempts a
                WHERE a.order_id=:send_order_id AND a.state='prepared') AS prepared_send_context"""
            parameters["send_order_id"] = send_order_id
        if peer_ids:
            columns += """, b.xmin::text AS owner_xmin,
                (SELECT jsonb_object_agg(a.order_id, a.context) FROM public.submission_attempts a
                 WHERE a.order_id = ANY(:peer_ids) AND a.state='prepared') AS peer_contexts"""
            parameters["peer_ids"] = list(peer_ids)
        if order_authority and self.scoped_recovery_enabled and self.automatic_recovery.active:
            # The same statement must see the owner, both bounded attempt
            # sets and the active credential basis. Keep receipt evidence
            # on quarantined attempts for the reconciliation worker.
            for states, name in (("'uncertain'", 'scoped_pending'), ("'uncertain', 'possibly_sent'", 'scoped_sends')):
                columns += f""", (SELECT COALESCE(jsonb_agg(to_jsonb(a) ORDER BY a.order_id), '[]'::jsonb)
                    FROM (SELECT * FROM public.submission_attempts WHERE state IN ({states})
                          ORDER BY order_id LIMIT :pending_limit) a) AS {name}"""
            columns += """,
                (SELECT COALESCE(jsonb_agg(jsonb_build_object(
                    'connector', c.connector, 'environment', c.environment,
                    'account_id', c.account_id, 'version', c.version)), '[]'::jsonb)
                    FROM public.exchange_credentials c WHERE c.bot_id=b.bot_id AND c.state='active') AS scoped_bindings,
                b.recovery_state #>> '{spot_outflow,policy,max_net_outflow_quote}' AS scoped_outflow_cap,
                (SELECT context->'order' FROM public.submission_attempts
                    WHERE order_id=:isolated_order_id) AS scoped_original_order"""
            parameters["isolated_order_id"] = isolated_order_id
        predicate = self._advisory_lock_exists().text
        parameters['pid'] = self.backend_pid
        if not pooled:
            predicate += ' AND pg_backend_pid()=:pid'
        return text(f"""
            SELECT {columns} FROM public.bot_state b
            WHERE bot_id=:bot_id AND owner_uuid=:owner AND owner_generation=:generation AND {predicate}
        """), parameters

    def _spot_send_read(self, request, lease):
        """Only ordinary Spot makers in the same live session may share a SELECT."""
        scope = current_session_scope()
        market = self.connectors.get('okx')
        if scope is None or market is None or self.automatic_recovery.active or self.listing_bootstrap is not None:
            return None
        _, _, client_id = self._order_payload(request)
        order = market.in_flight_orders.get(client_id)
        if (order is None or order.order_type != OrderType.LIMIT_MAKER
                or self.intent_scopes.get(client_id) != scope or client_id in self.cleanup_intents):
            return None
        return QueuedSendRead(client_id, (scope, self.version, self.generation, self.connection,
                                          market, order.trading_pair, self.spot_outflow), lease)

    async def _read_send_authority(self, client_id, lease, *, new_risk=True):
        ticket = lease.send_read
        if not new_risk or ticket is None or ticket.client_id != client_id or self.automatic_recovery.active:
            return await self._read_order_authority(new_risk=new_risk, client_id=client_id, lease=lease)
        writer = self._order_recorder().order_writes
        if lease.observation is not None and lease.connection is not None:
            turn, timestamp, authority = lease.observation
            age = time.monotonic() - timestamp
            projection = getattr(self.spot_outflow, 'projection', None)
            # An intervening grant, slow writer or newer outflow projection
            # invalidates the whole optimization. Never borrow a later DB clock.
            if (writer.turn == turn and 0 <= age <= MAX_SEND_READ_AGE_SECONDS
                    and (projection is None or int(authority['database_now'] * 1000) >= projection.now_ms)):
                self.require_owner_connection()
                row = self._validate_owner_row(authority, new_risk=True)
                lease.read_at = timestamp
                return row
        lease.successor = None
        peers = writer.adjacent_reads(ticket)
        lease.peer_ids = tuple(peer.client_id for peer in peers)
        row = await self._read_order_authority(new_risk=True, client_id=client_id, lease=lease)
        if peers:
            contexts = row.pop('peer_contexts') or {}
            version = row.pop('owner_xmin')
            observed = time.monotonic()
            previous = lease
            for offset, peer in enumerate(peers, 1):
                if peer.client_id not in contexts or peer.lease.closed:
                    break
                previous.successor = peer.lease
                previous = peer.lease
                previous.observation = (writer.turn + offset, observed, dict(
                    row, prepared_send_context=contexts[peer.client_id], shared_owner_xmin=version))
        return row

    @trace_runtime('owner.read')
    async def _read_order_authority(self, *, new_risk, client_id=None, lease=None):
        # A service observation can advance the BUY projection while this
        # pooled read is in flight. Refresh the entire proof before any write,
        # never just its timestamp. A clock already behind at read start is
        # a real failure for the guard to handle.
        guard = self.spot_outflow if new_risk else None
        projection = getattr(guard, 'projection', None)
        if projection is None or (client_id is not None and client_id not in guard.orders):
            return await self._read_order_authority_once(new_risk, client_id, lease)
        for _ in range(2):
            floor = projection.now_ms
            row = await self._read_order_authority_once(new_risk, client_id, lease)
            if (guard is not self.spot_outflow or projection is not guard.projection
                    or not floor <= int(row['database_now'] * 1000) < projection.now_ms):
                return row
        # Only affected BUYs wait. A mixed batch can still fund SELLs.
        row['_outflow_observation_overtaken'] = True
        return row

    async def _read_order_authority_once(self, new_risk, client_id, lease):
        from hummingbot.connector.markets_recorder import MarketsRecorder

        if new_risk:
            self._check_shutdown()
        physical = self.require_owner_connection()
        statement, parameters = self._owner_read_statement(
            include_pending=True, order_authority=new_risk, isolated_order_id=client_id, send_order_id=client_id,
            pooled=True, peer_ids=lease.peer_ids if lease is not None else ())

        try:
            row, cancelled = await MarketsRecorder._drain_order_write(
                partial(self._select_pooled_owner, statement, parameters, lease=lease))
        except SQLAlchemyError:
            # A failed pooled read does not establish loss of the physical owner.
            raise SubmissionBlocked('Could not verify ownership for the order.') from None
        if cancelled is not None:
            raise cancelled
        if self.require_owner_connection() is not physical or row is None:
            raise self._lose_ownership("The bot ownership lock/generation no longer matches.", 'ownership_identity_mismatch')
        return self._validate_owner_row(row, new_risk=new_risk)

    def _lose_ownership(self, message, code, **diagnostic):
        self.lost = True
        self.allow_new_orders = False
        if self._ownership_failure is None:
            if self.backend_pid is not None:
                diagnostic['ownership_backend_pid'] = self.backend_pid
            self._ownership_failure = message, code, diagnostic
        message, code, diagnostic = self._ownership_failure
        return OwnershipLost(message, reason_code=code, diagnostic=diagnostic)

    def _owner_error(self, error):
        code = 'ownership_database_error' if isinstance(error, (DBAPIError, PostgreSQLError)) else 'ownership_check_failed'
        sqlstate = getattr(getattr(error, 'orig', error), 'pgcode', None)
        diagnostic = dict(connection_invalidated=getattr(error, 'connection_invalidated', False) is True
                          or (self.connection is not None and self.connection.invalidated))
        if isinstance(sqlstate, str) and re.fullmatch(r'[0-9A-Z]{5}', sqlstate):
            diagnostic['sqlstate'] = sqlstate
        return self._lose_ownership("The bot ownership session failed; submissions are closed.", code, **diagnostic)

    @trace_runtime('owner.read')
    async def observe_state(self, *, halt_only=False, identity_only=False, include_pending=False):
        """Read current control state off-loop while proving the owner's physical lock."""
        physical = self.require_owner_connection()
        # The pool can prove the lock, but only a physical read resets the idle timer.
        if not identity_only and time.monotonic() - self._owner_last_read_at >= OWNER_SESSION_REFRESH_SECONDS:
            await self._read_owner_async(identity_only=True)
        if identity_only:
            columns = (text('1 AS owner_present'),)
        elif halt_only:
            columns = (BotState.recovery_state['halt'].label('halt'),)
        else:
            columns = BOT_STATE_OBSERVATION_COLUMNS
        statement = select(*columns).where(
            BotState.bot_id == self.store.bot_id, BotState.owner_uuid == self.owner_uuid,
            BotState.owner_generation == self.generation, self._advisory_lock_exists())

        parameters = None
        if include_pending:
            statement, parameters = self._owner_read_statement(include_pending=True, pooled=True)
        read = partial(self._select_pooled_owner, statement, parameters)
        try:
            if identity_only:
                from hummingbot.connector.markets_recorder import MarketsRecorder
                row, cancelled = await MarketsRecorder._drain_order_write(read)
                if cancelled is not None:
                    raise cancelled
            else:
                row = await asyncio.to_thread(read)
        except SQLAlchemyError:
            if identity_only:
                raise SubmissionBlocked('Could not verify ownership before cancelling an order.') from None
            # A pool error alone does not prove that the dedicated owner was lost.
            row = await self._read_owner_async(include_pending=include_pending)
            return {'halt': (row['recovery_state'] or {}).get('halt')} if halt_only else row
        if self.require_owner_connection() is not physical or row is None:
            raise self._lose_ownership("The bot ownership lock/generation no longer matches.", 'ownership_identity_mismatch')
        return row

    async def observe_shutdown_state(self):
        """Let Stop honor its deadline while a fallback read drains its physical connection."""
        read = asyncio.create_task(self.observe_state())
        try:
            return await asyncio.shield(read)
        except asyncio.CancelledError:
            # _owner_read_task remains registered until the physical read exits.
            read.cancel()
            read.add_done_callback(lambda finished: None if finished.cancelled() else finished.exception())
            raise

    def _select_pooled_owner(self, statement, parameters=None, *, lease=None):
        def select_state(connection):
            try:
                with _ownership_autocommit(connection):
                    row = connection.execute(statement, parameters).mappings().first()
                    connection.commit()
                if row is None:
                    return None
                row = dict(row)
                if lease is not None and row.get('prepared_send_context') is not None:
                    lease.connection = connection
                return row
            finally:
                if lease is None or lease.connection is not connection:
                    connection.close()

        try:
            # A refreshed proof reuses the checkout held for the send marker.
            connection = lease.take() if lease is not None else None
            return select_state(connection if connection is not None else checkout_for_observation(self.engine))
        except DBAPIError as error:
            if not error.connection_invalidated:
                raise
        # Retry a read once on a validated pooled connection after disconnect.
        return select_state(self.engine.connect())

    async def observe_halt(self):
        return bool((await self.observe_state(halt_only=True))['halt'])

    def check_owner(self, *, new_risk=False, allow_setup=False, include_pending=False, order_authority=False,
                    isolated_order_id=None, send_order_id=None):
        if new_risk:
            self._check_shutdown()
        if order_authority:
            row = self._read_owner(include_pending=True, order_authority=True, isolated_order_id=isolated_order_id,
                                   send_order_id=send_order_id)
        else:
            row = self._read_owner(include_pending=True) if include_pending else self._read_owner()
        return self._validate_owner_row(row, new_risk=new_risk, allow_setup=allow_setup)

    def _validate_owner_row(self, row, *, new_risk=False, allow_setup=False):
        # A signal can arrive while the synchronous database check is in flight.
        if new_risk:
            self._check_shutdown()
            if self.has_pending_halt:
                raise SubmissionBlocked('A HALT checkpoint is waiting for storage.')
        if new_risk and ((not self.allow_new_orders and not allow_setup) or row["desired_state"] != "running"
                         or row["control_version"] != self.version or row["config_file_path"] != self.config_file_path
                         or (row["recovery_state"] or {}).get("halt")
                         or (row["recovery_state"] or {}).get("pending_mutations")):
            recovery = row["recovery_state"] or {}
            if (not self.allow_new_orders and row["config_file_path"] == self.config_file_path
                    and recovery.get('halt') is True and recovery.get('halt_kind') == 'shutdown_pending'
                    and recovery.get('shutdown_incomplete') is True
                    and not recovery.get('reason') and not recovery.get('pending_mutations')):
                # A recoverable profile shutdown persists this fence before its
                # first async drain. Queued entries must retire, not spend their
                # exchange retry budget. The fence itself remains authoritative.
                raise SessionSubmissionBlocked("Strategy shutdown is in progress; new order submissions are closed.")
            if (not recovery.get("halt") and not recovery.get("pending_mutations")
                    and row["config_file_path"] == self.config_file_path):
                if row["desired_state"] != "running":
                    raise SessionSubmissionBlocked("Trading is stopped; new order submissions are closed.")
                if row["control_version"] != self.version:
                    raise SessionSubmissionBlocked("Trading control version changed; this executor can no longer submit.")
            raise SubmissionBlocked("Trading is stopped, unreconciled, superseded or requires recovery.")
        if new_risk:
            from hummingbot.connector.markets_recorder import MarketsRecorder
            recorder = MarketsRecorder._shared_instance
            if recorder is not None and recorder.sql_manager.engine is self.engine:
                recorder.sql_manager.assert_persistence_healthy()
        return dict(row)

    def _mutate_recovery(self, change, *, expected_version=None, nowait=False):
        if self._owner_read_task is not None:
            self.require_owner_connection()

            def pooled(connection, row, state):
                if expected_version is not None and row['control_version'] != expected_version:
                    return False, False
                change(state)
                return True, True

            try:
                return self._write_recovery_transaction(pooled, nowait=nowait)
            except OwnershipLost as error:
                raise self._lose_ownership(str(error), error.reason_code) from None

        self.check_owner()
        with self.connection.begin():
            try:
                row = self.connection.execute(select(BotState.recovery_state, BotState.control_version).where(
                    BotState.bot_id == self.store.bot_id, BotState.owner_uuid == self.owner_uuid,
                    BotState.owner_generation == self.generation).with_for_update(nowait=nowait)
                    .execution_options(ownership_row_writer='owner_recovery')).one()
            except OperationalError as error:
                if (not nowait or error.connection_invalidated or self.connection.invalidated
                        or getattr(error.orig, 'pgcode', None) != '55P03'):
                    raise
                # Only the prewrite lock is retryable, and only after rollback.
                self.connection.rollback()
                return None
            if expected_version is not None and row[1] != expected_version:
                return False
            recovery = dict(row[0] or {})
            change(recovery)
            self.connection.execute(update(BotState).where(BotState.bot_id == self.store.bot_id,
                                                           BotState.owner_uuid == self.owner_uuid,
                                                           BotState.owner_generation == self.generation)
                                    .values(recovery_state=recovery))
        return True

    def _write_recovery_transaction(self, change, *, nowait=False, commit_if=None):
        identity = (BotState.bot_id == self.store.bot_id, BotState.owner_uuid == self.owner_uuid,
                    BotState.owner_generation == self.generation)
        advisory_lock = self._advisory_lock_exists()
        locked = (select(BotState.recovery_state, BotState.control_version, BotState.desired_state, BotState.config_file_path,
                         BotState.config_type, BotState.bot_id, BotState.owner_generation,
                         func.extract('epoch', func.clock_timestamp()).label('database_now'))
                  .where(*identity).with_for_update(nowait=nowait).cte('locked_recovery').prefix_with('MATERIALIZED', dialect='postgresql'))
        proof = select(locked, case((advisory_lock, True), else_=False).label('owns_lock'))
        try:
            with without_pool_wait(self.engine) if nowait else nullcontext():
                connection = self.engine.connect()
        except PoolTimeout:
            if not nowait:
                raise
            return None  # No statement reached PostgreSQL.
        with connection, connection.begin():
            try:
                row = connection.execute(proof.execution_options(ownership_row_writer='owner_recovery')).mappings().first()
            except OperationalError as error:
                if not nowait or error.connection_invalidated or getattr(error.orig, 'pgcode', None) != '55P03':
                    raise
                connection.rollback()
                return None
            if row is None or not row['owns_lock']:
                raise OwnershipLost('Ownership changed before the recovery write.', reason_code='ownership_identity_mismatch')
            state = dict(row['recovery_state'] or {})
            changed, result = change(connection, row, state)
            if changed and connection.execute(update(BotState).where(*identity, advisory_lock)
                                              .values(recovery_state=state)).rowcount != 1:
                raise OwnershipLost('Ownership changed during the recovery write.', reason_code='ownership_identity_mismatch')
            if commit_if is not None and not commit_if():
                connection.rollback()
                return None
            return result

    async def _drain_recovery_write(self, change, *, nowait=False, commit_if=None):
        from hummingbot.connector.markets_recorder import MarketsRecorder

        physical = self.require_owner_connection()
        try:
            result = await MarketsRecorder._drain_order_write(
                partial(self._write_recovery_transaction, change, nowait=nowait, commit_if=commit_if))
        except OwnershipLost as error:
            raise self._lose_ownership(str(error), error.reason_code) from None
        if self.require_owner_connection() is not physical:
            raise self._lose_ownership('Ownership changed after the recovery write.', 'ownership_identity_mismatch')
        return result

    async def _retry_recovery_write(self, change, *, commit_if=None):
        """Retry only confirmed contention before the transaction can write."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5
        while loop.time() < deadline:
            result, cancelled = await self._drain_recovery_write(change, nowait=True, commit_if=commit_if)
            if cancelled is not None:
                raise cancelled
            if result is not None:
                return result
            await asyncio.sleep(.05)
        return None

    @property
    def has_pending_halt(self):
        return bool(self._pending_halt[0])

    @property
    def has_pending_risk(self):
        return self.has_pending_halt or (self.volatility_checkpoints is not None
                                         and bool(self.volatility_checkpoints.pending_pauses()))

    @asynccontextmanager
    async def persist_shutdown_risk(self, deadline):
        """Persist HALTs and market pauses independently of the task draining the runtime."""
        self._shutdown_risk_deadlines.append(deadline)
        try:
            self.schedule_shutdown_risk()
            yield
        finally:
            try:
                # A callback can enqueue a HALT and raise before the writer's first turn.
                # Keep the final scope active until that write has used its remaining budget.
                while len(self._shutdown_risk_deadlines) == 1 and self._shutdown_risk_writer is not None:
                    from hummingbot.connector.markets_recorder import MarketsRecorder

                    _, cancelled = await MarketsRecorder._drain_order_job(self._shutdown_risk_writer)
                    if cancelled is not None:
                        raise cancelled
            finally:
                self._shutdown_risk_deadlines.remove(deadline)

    def schedule_shutdown_risk(self):
        writer = self._shutdown_risk_writer
        if (self._shutdown_risk_deadlines and self.has_pending_risk and (writer is None or writer.done())
                and self.connection is not None and not self.lost):
            self._shutdown_risk_writer = asyncio.create_task(self._persist_shutdown_risk(self.connection))

    async def _persist_shutdown_risk(self, physical):
        loop = asyncio.get_running_loop()
        invalid_pause = False
        try:
            while (self._shutdown_risk_deadlines and self.has_pending_risk and self.connection is physical
                   and not self.lost and loop.time() < max(self._shutdown_risk_deadlines)):
                if self.has_pending_halt:
                    await self.flush_pending_halt()
                elif invalid_pause:
                    return
                else:
                    try:
                        await self.volatility_checkpoints.flush_pending_pauses()
                    except (ValueError, SubmissionBlocked):
                        if self.lost:
                            return
                        # Keep the incompatible checkpoint intact and persist its manual
                        # HALT using the same owner proof and remaining shutdown budget.
                        self._queue_recovery_halt('volatility_checkpoint_invalid')
                        invalid_pause = True
                        continue
                if self.has_pending_risk and self._shutdown_risk_deadlines:
                    remaining = max(self._shutdown_risk_deadlines) - loop.time()
                    await asyncio.sleep(max(0, min(.05, remaining)))
        except Exception as error:
            self._owner_error(error)
        finally:
            self._shutdown_risk_writer = None

    @staticmethod
    def _record_pending_halts(state, pending, startup_evidence):
        if startup_evidence is not None:
            state['startup_untracked_orders'] = startup_evidence
        for reason, details in pending:
            record_halt(state, reason, **details)

    def _queue_recovery_halt(self, reason, *, runtime_reason=None, component=None, task=None, task_state=None,
                             startup_evidence=None):
        self.allow_new_orders = False
        request = (reason, dict(runtime_reason_code=runtime_reason, component=component, task=task, task_state=task_state))
        snapshot = self._pending_halt
        pending, evidence = snapshot
        if not pending:
            pending = (request,)
        else:
            # Keep the first diagnostic and the most recent reason at the highest priority.
            latest = pending[-1]
            if latest != request and (is_risk_halt(reason) or not is_risk_halt(latest[0])):
                pending = (pending[0], request)
        if startup_evidence is not None:
            evidence = deepcopy(startup_evidence)
        if pending is not snapshot[0] or evidence is not snapshot[1]:
            # The DB worker compares a single snapshot identity before committing.
            self._pending_halt = (pending, evidence)
            self.schedule_shutdown_risk()
        if self._on_halt_pending is not None:
            self._on_halt_pending()

    def _acknowledge_pending_halts(self, snapshot):
        if self._pending_halt is snapshot:
            self._pending_halt = ((), None)

    async def _require_recovery_async(self, reason, *, retry=True, **details):
        self._queue_recovery_halt(reason, **details)
        await self.flush_pending_halt(retry=retry)

    async def flush_pending_halt(self, *, retry=False):
        if not retry and self._halt_write_lock.locked():
            return
        async with self._halt_write_lock:
            if not self.has_pending_halt:
                return
            snapshot = self._pending_halt

            def halt(connection, row, state):
                self._record_pending_halts(state, *snapshot)
                return True, True

            try:
                if retry:
                    saved, cancelled = await self._retry_recovery_write(halt), None
                else:
                    saved, cancelled = await self._drain_recovery_write(halt, nowait=True)
            except Exception as error:
                self._owner_error(error)
                return
            if saved:
                self._acknowledge_pending_halts(snapshot)
            if cancelled is not None:
                raise cancelled

    async def _write_shutdown_recovery(self, change, deadline, *, stage):
        loop = asyncio.get_running_loop()
        committed = None
        lock = self._halt_write_lock
        try:
            # Bound the wait for the lock. An already-dispatched DB write still drains.
            await asyncio.wait_for(lock.acquire(), timeout=max(0, deadline - loop.time()))
        except asyncio.TimeoutError:
            pass
        else:
            try:
                while loop.time() < deadline:
                    snapshot = self._pending_halt

                    def checkpoint(connection, row, state, *, may_continue):
                        if loop.time() >= deadline:
                            return False, None
                        self._record_pending_halts(state, *snapshot)
                        if committed is not None:
                            return True, committed
                        changed, result = change(connection, row, state, may_continue=may_continue)
                        return changed or bool(snapshot[0]), result

                    write = partial(checkpoint, may_continue=not self.shutdown_requested and not self.stopping())
                    result, cancelled = await self._drain_recovery_write(write, nowait=True,
                                                                         commit_if=lambda: self._pending_halt is snapshot)
                    if result is not None:
                        self._acknowledge_pending_halts(snapshot)
                        if not self.has_pending_halt or cancelled is not None:
                            return result, committed is not None, cancelled
                        # The queue changed during COMMIT. Persist the new HALT
                        # before proceeding, without replaying the transition.
                        committed = result
                        continue
                    if cancelled is not None:
                        return None, committed is not None, cancelled
                    await asyncio.sleep(max(0, min(.05, deadline - loop.time())))
            finally:
                lock.release()
        logging.getLogger(__name__).warning(
            'Shutdown could not persist its %s recovery checkpoint before the deadline.', stage,
            extra={'event': 'runtime_shutdown_checkpoint_timeout', 'reason_code': 'runtime_shutdown_checkpoint_timeout',
                   'checkpoint_stage': stage})
        return None, committed is not None, None

    async def flush_shutdown_risk(self, deadline):
        writer = self._shutdown_risk_writer
        if writer is not None:
            # The controller or final checkpoint may have acknowledged the same
            # pause while this worker was still using the owner's connection proof.
            done, _ = await asyncio.wait({writer}, timeout=max(0, deadline - asyncio.get_running_loop().time()))
            if not done:
                return False
            writer.result()
        volatility = self.volatility_checkpoints
        pauses = volatility.pending_pauses() if volatility is not None else ()
        if not self.has_pending_halt and not pauses:
            return True

        def save(connection, row, state, *, may_continue):
            if pauses:
                volatility.persist_pending_pauses(state, row['database_now'], pauses)
            return bool(pauses), True

        saved, _, cancelled = await self._write_shutdown_recovery(save, deadline, stage='risk')
        if saved and pauses:
            volatility.pauses_committed(pauses)
        if cancelled is not None:
            raise cancelled
        return bool(saved) and not self.has_pending_halt and (volatility is None or not volatility.pending_pauses())

    def require_recovery(self, reason, *, runtime_reason=None, component=None, task=None, task_state=None):
        if self._on_halt_pending is not None or self._shutdown_risk_deadlines:
            # A callback inside recorder processing must close the gate immediately.
            # The observer or the active shutdown writer persists its evidence.
            self._queue_recovery_halt(reason, runtime_reason=runtime_reason, component=component, task=task, task_state=task_state)
            return
        self.allow_new_orders = False
        try:
            self._mutate_recovery(lambda state: record_halt(state, reason, runtime_reason_code=runtime_reason,
                                                            component=component, task=task, task_state=task_state))
        except Exception as error:
            self._owner_error(error)

    def _check_intents(self, recorder, *, pending, admitting=False, staged=()):
        from hummingbot.core.automatic_recovery import MAX_ATTEMPTS
        recorder.sql_manager.assert_persistence_healthy()
        if len(pending) > MAX_ATTEMPTS:
            self.require_recovery('Pending order recovery exceeds its bounded scope.')
            raise SubmissionBlocked('Pending order recovery exceeds its bounded scope.')
        if admitting and len(pending) + len(staged) >= MAX_ATTEMPTS:
            raise MarketReadinessBlocked('Pending submission admission is at capacity; wait for durable acknowledgments.')
        ids = {order_id for order_id, _ in pending}
        ids.update(staged)
        self.active_intents.intersection_update(ids)
        self.sent_intents.intersection_update(ids)
        self.intent_scopes = {key: value for key, value in self.intent_scopes.items() if key in ids}
        self.cleanup_intents = {key: value for key, value in self.cleanup_intents.items() if key in ids}
        if self.listing_bootstrap is not None:
            self.listing_bootstrap.deadlines = {key: value for key, value in self.listing_bootstrap.deadlines.items() if key in ids}
        for order_id, market in pending:
            connector = next((value for value in self.connectors.values() if value.display_name == market), None)
            tracked = connector.in_flight_orders.get(order_id) if connector is not None else None
            if (self.automatic_recovery.isolated and order_id in self.automatic_recovery.quarantined
                    and tracked is not None and getattr(tracked, '_managed_recovery_order', False)):
                continue  # Durable quarantine still owns this unresolved identity.
            if order_id not in self.active_intents or tracked is None or tracked.is_done:
                self.require_recovery("An order submission has an unresolved outcome; no automatic resubmission is allowed.",
                                      runtime_reason='pending_intent_state_unresolved',
                                      component=connector.name if connector is not None else None)
                raise SubmissionBlocked("Unresolved order submission requires reconciliation.")

    def _track_submission_task(self, order=None):
        try:
            task = asyncio.current_task()
        except RuntimeError:
            return
        if task is None:
            return
        if task not in self.submission_tasks:
            self.submission_tasks.add(task)
            task.add_done_callback(self.submission_tasks.discard)
        if order is not None and self._submission_order_tasks.get(id(order)) is not task:
            self._submission_order_tasks[id(order)] = task
            if getattr(order, '_managed_before_transport', False) is True:
                from hummingbot.core.cleanup_authority import current_cleanup_scope

                # The controller cannot see the create task's contextvars while
                # it waits for admission. Bind its scope before the first await.
                entry = current_executor_scope()
                if (isinstance(entry, dict) and current_cleanup_scope() is None
                        and order.position != PositionAction.CLOSE and entry.get('level_id') == current_quote_level()):
                    order._local_quote_scope = (current_session_scope(), entry.get('controller_id'),
                                                entry.get('id'), current_quote_level())

            def forget(finished):
                if self._submission_order_tasks.get(id(order)) is finished:
                    del self._submission_order_tasks[id(order)]

            task.add_done_callback(forget)

    def _order_recorder(self):
        from hummingbot.connector.markets_recorder import MarketsRecorder
        recorder = MarketsRecorder._shared_instance
        if recorder is not None and recorder.sql_manager.engine is self.engine:
            return recorder

    def order_write_scope(self, *, received_evidence=False, operation=None):
        recorder = self._order_recorder()
        if recorder is None:
            return nullcontext()
        if received_evidence:
            return recorder.order_writes.receipt_write()
        return recorder.order_writes.write(operation) if operation is not None else recorder.order_writes

    def notify_position_checkpoint_ready(self):
        # Waiters keep the event they observed before checking readiness.
        ready = self.position_checkpoint_ready
        self.position_checkpoint_ready = asyncio.Event()
        ready.set()

    @staticmethod
    async def _wait_for_position_checkpoint(deadline, error, ready):
        now = time.monotonic()
        if deadline is None:
            deadline = now + POSITION_CHECKPOINT_ORDER_WAIT_SECONDS
        remaining = deadline - now
        if remaining <= 0:
            raise error from None
        # Keep the bounded poll for paths that recover on an ordinary report tick.
        try:
            await asyncio.wait_for(ready.wait(), min(remaining, POSITION_CHECKPOINT_ORDER_RECHECK_SECONDS))
        except asyncio.TimeoutError:
            pass
        return deadline

    def _quote_wallet_rechecks(self, connector, order, *, admission_denied=False):
        from hummingbot.core.cleanup_authority import current_cleanup_scope

        if (current_session_scope() is None or getattr(connector, 'name', None) != 'okx'
                or getattr(order, 'order_type', None) != OrderType.LIMIT_MAKER
                or order.position == PositionAction.CLOSE or not order.is_pending_create or order.exchange_order_id
                or order.client_order_id in self.sent_intents or current_cleanup_scope() is not None):
            return ()
        pending = pending_wallet_rechecks(connector, order.trading_pair)
        # A receipt only avoids a speculative wait. If authority actually
        # requires both balances, keep its proof and retry outside the writer.
        if pending and not admission_denied and spot_maker_receipt(connector, order) is not None:
            return ()
        return pending

    def _pending_buy_proof(self, *, order=None, request=None):
        guard = self.spot_outflow
        if guard is None or not guard.terminal_pending or current_session_scope() is None:
            return None
        if request is not None:
            # Only an existing reservation can wait at the final gate. The
            # ordinary send checks still verify its payload and live identity.
            _, _, client_id = self._order_payload(request)
            if client_id not in self.active_intents or client_id in self.cleanup_intents:
                return None
            _, order = guard.orders.get(client_id, (None, None))
        if order is None or order.client_order_id in self.sent_intents:
            return None
        return guard.terminal_recheck_for(order)

    def _send_wallet_rechecks(self, request):
        connector = self.connectors.get('okx')
        scope = current_executor_scope()
        if (connector is None or current_session_scope() is None or not isinstance(scope, dict)
                or scope.get('connector_name') != 'okx' or not isinstance(scope.get('trading_pair'), str)):
            return ()
        # The executor scope is a scheduling hint only. The native order and
        # payload must still match, and the actual gate reads them afresh.
        if not pending_wallet_rechecks(connector, scope['trading_pair']):
            return ()
        _, _, client_id = self._order_payload(request)
        if client_id not in self.active_intents or client_id in self.cleanup_intents:
            return ()
        return self._quote_wallet_rechecks(connector, connector.in_flight_orders.get(client_id))

    def _observe_order_pressure(self, receipt):
        # This is pacing only. The original submission still needs durable proof.
        forbidden = receipt.get('http_status') == 403
        if not forbidden and receipt.get('code') != '50013' and receipt.get('http_status') != 503:
            return
        now = time.monotonic()
        if forbidden or (self._last_busy_response is not None and now - self._last_busy_response <= 2):
            if self._busy_until <= now:
                reason = 'okx_http_403' if forbidden else 'okx_busy_burst'
                logging.getLogger(__name__).warning('Spacing new OKX entries after an order response.',
                                                    extra=dict(event='order_entry_backoff', reason_code=reason))
            self._busy_until = now + 2
            self._next_entry = max(self._next_entry, now + .5)
        self._last_busy_response = now

    def _entry_delay(self, connector, order):
        from hummingbot.core.cleanup_authority import current_cleanup_scope
        now = time.monotonic()
        if (now >= self._busy_until or connector.name not in SUPPORTED_CONNECTORS
                or current_cleanup_scope() is not None or getattr(order, 'position', None) == PositionAction.CLOSE):
            return 0.
        scheduled = max(now, self._next_entry)
        self._next_entry = scheduled + .1
        return min(scheduled, self._busy_until) - now

    def _reject_stopped_entry(self, connector, order):
        from hummingbot.core.cleanup_authority import current_cleanup_scope

        if (self.mm_spot_entry_denial is None or connector.name != 'okx' or connector.trading_environment != 'demo'
                or order.order_type != OrderType.LIMIT_MAKER or order.position == PositionAction.CLOSE
                or not order.is_pending_create or order.exchange_order_id or order.client_order_id in self.sent_intents
                or current_cleanup_scope() is not None or current_session_scope() is None):
            return
        scope = current_executor_scope()
        if not isinstance(scope, dict) or not scope.get('mm_session_id'):
            return
        denial = self.mm_spot_entry_denial(scope)
        if denial in ('executor_stopping', 'executor_scope_changed'):
            error = MarketDataOrderWait(f'Obsolete Spot entry before writer admission. entry_denial={denial}')
            error.blocked_gate = 'intent'
            error.blocked_reason = denial
            raise error

    @trace_runtime('order.admission', order_parameter='order')
    async def admit_order(self, connector, order):
        """Serialize native intent writes and yield while waiting for durable admission."""
        # Shutdown must also drain tasks waiting before any durable intent exists.
        self._track_submission_task(order)
        checkpoint_deadline = None
        # No locks or durable intent during the wait. Admission below rechecks the order.
        entry_delay = self._entry_delay(connector, order)
        if entry_delay > 0:
            with submission_timing('entry_pacing_ms'):
                await asyncio.sleep(entry_delay)
        # Don't queue a known disputed quote ahead of ready writes. Even on
        # timeout the real gate decides, with no second wallet wait budget.
        wallet = _WalletWait('admission_wallet_wait_ms', partial(self._quote_wallet_rechecks, connector, order),
                             outflow=partial(self._pending_buy_proof, order=order))
        while True:
            # Wait on the existing native identity before any durable intent or
            # send exists. Release the shared slot: final-send fences and health/
            # shutdown callbacks must remain able to run throughout contention.
            delay = self._intent_admission_retry_at - time.monotonic()
            if delay > 0:
                with submission_timing('ownership_backoff_ms'):
                    await asyncio.sleep(delay)
            self._reject_stopped_entry(connector, order)
            if await wallet.wait_before_writer():
                # A single wallet update can wake both fresh intents and
                # already prepared sends. Let the latter reach the writer
                # first, regardless of who subscribed to the wallet first.
                # No slot is held and the ordinary admission checks still run.
                await asyncio.sleep(0)
                self._reject_stopped_entry(connector, order)
            checkpoint_ready = self.position_checkpoint_ready
            try:
                if not await self._admit_intent_turn(connector, order, wallet):
                    continue
            except IntentAdmissionBusy as error:
                # Only the confirmed prewrite rollback takes this path.
                # Unknown writes/COMMIT/transport outcomes still propagate.
                emit, summary = self._intent_admission_warnings.observe('ownership_row')
                if emit:
                    logging.getLogger(__name__).warning(
                        'Intent admission waiting for ownership row; no order sent summary=%s', summary,
                        extra={'event': 'intent_admission_waiting', 'reason_code': 'intent_admission_busy',
                               **(error.ownership_evidence or {})})
                continue
            except PositionCheckpointOrderWait as error:
                # A new order still has no durable intent. Wait outside both locks.
                checkpoint_deadline = await self._wait_for_position_checkpoint(checkpoint_deadline, error, checkpoint_ready)
                continue
            except MarketReadinessBlocked as error:
                if not await wallet.wait_after_block(error):
                    raise
                continue
            observe_spot_intent(order)
            summary = self._intent_admission_warnings.recover('ownership_row')
            if summary is not None:
                logging.getLogger(__name__).info(
                    'Intent admission resumed after ownership contention summary=%s', summary,
                    extra={'event': 'intent_admission_recovered', 'reason_code': 'intent_admission_ready'})
            return

    async def _admit_intent_turn(self, connector, order, wallet):
        from hummingbot.connector.markets_recorder import MarketsRecorder
        from hummingbot.core.cleanup_authority import current_cleanup_scope
        from hummingbot.core.order_submission_guard import active_guard

        queue = self.submission_admission
        recorder = MarketsRecorder.service_recorder_for(connector)
        intent = (QueuedIntent(connector, order) if recorder is not None and MAX_INTENT_BATCH > 1
                  and order.order_type == OrderType.LIMIT_MAKER and current_cleanup_scope() is None
                  and not self.automatic_recovery.active else None)
        with submission_timing('admission_slot_wait_ms') as finish_wait:
            if intent is not None:
                intent.on_claim = finish_wait
            result = await queue.acquire() if intent is None else await queue.acquire(work=intent)
        if result is False:
            return False  # The leader was cancelled before any batch write.
        if result is not True:
            if result is not None:
                raise result
            return True
        try:
            # Yield even for one immediately available order. Only collect
            # peers already waiting by the time this turn can write.
            await asyncio.sleep(0)
            if active_guard() is not self:
                raise SubmissionBlocked("Trading owner changed before order admission.")
            if time.monotonic() < self._intent_admission_retry_at:
                return False
            recorder = MarketsRecorder.service_recorder_for(connector)
            if recorder is None:
                self.before_order(connector, order)
                return True
            if wallet.should_yield_writer():
                return False
            async with timed_submission_lock(recorder.order_writes.intent_write(), 'recorder_lock_wait_ms'):
                if active_guard() is not self:
                    raise SubmissionBlocked("Trading owner changed before durable order admission.")
                if time.monotonic() < self._intent_admission_retry_at:
                    return False
                # A dispute can start while queued. Leave peers unclaimed so
                # each can resume with its own wallet deadline and authority.
                if wallet.should_yield_writer():
                    return False
                peers = queue.take_work(MAX_INTENT_BATCH - 1) if intent is not None and not self.automatic_recovery.active else []
                if peers:
                    await self._persist_intent_group(recorder, intent, peers)
                    return True
                authority = await self._read_order_authority(new_risk=current_cleanup_scope() is None)
                if active_guard() is not self or MarketsRecorder.service_recorder_for(connector) is not recorder:
                    raise SubmissionBlocked("Owner or recorder changed while reading order admission authority.")
                recorder = self._prepare_order_intent(connector, order, authority=authority)
                try:
                    cancelled = await recorder.persist_order_intent(connector, order)
                except IntentAdmissionBusy as error:
                    self._release_busy_intent(order)
                    if error.cancellation is not None:
                        raise error.cancellation from None
                    raise
                self._intent_admission_retry_index = 0
                if cancelled is not None:
                    raise cancelled
                return True
        finally:
            queue.release()

    async def _persist_intent_group(self, recorder, leader, peers):
        from hummingbot.connector.markets_recorder import MarketsRecorder
        from hummingbot.core.order_submission_guard import active_guard

        requests = [leader, *(intent for intent, _ in peers)]
        results, accepted, staged = {}, [], set()
        failure, cancelled = None, None
        writing = False
        try:
            if len({intent.order.client_order_id for intent in requests}) != len(requests):
                raise SubmissionBlocked('A queued client order identity was duplicated.')
            # No other task can change native state between these checks. Read
            # the durable pending set once and include each staged reservation
            # as we validate the batch. Final send still reads fresh authority.
            authority = await self._read_order_authority(new_risk=True)
            for index, intent in enumerate(requests):
                if intent.cancelled:
                    continue
                if active_guard() is not self or MarketsRecorder.service_recorder_for(intent.connector) is not recorder:
                    raise SubmissionBlocked('Owner or recorder changed during intent batch validation.')
                try:
                    intent.context.run(self._prepare_order_intent, intent.connector, intent.order,
                                       staged=staged, authority=authority)
                except OwnershipLost:
                    raise
                except SubmissionBlocked as error:
                    results[index] = error
                else:
                    staged.add(intent.order.client_order_id)
                    accepted.append(intent)
            if accepted:
                await asyncio.sleep(0)  # Service Stop and cancellation before starting the worker transaction.
                if active_guard() is not self or MarketsRecorder._shared_instance is not recorder:
                    raise SubmissionBlocked('Owner or recorder changed before intent batch persistence.')
                self._check_shutdown()
                if not self.allow_new_orders:
                    raise SubmissionBlocked('Trading authority closed during intent batch validation.')
                writing = True
                cancelled = await recorder.persist_order_intents(accepted)
                self._intent_admission_retry_index = 0
        except IntentAdmissionBusy as error:
            # Same proven prewrite rollback for the entire transaction.
            self._release_busy_intent(accepted[0].order)
            for intent in accepted[1:]:
                self._release_unsent_admission(intent.order.client_order_id)
            failure = IntentAdmissionBusy(str(error), ownership_evidence=error.ownership_evidence)
            cancelled = error.cancellation
        except BaseException as error:
            failure = error
            if writing:
                self._unresolved_intent_batch.update(staged)
                self.require_recovery('An order submission has an unresolved outcome; no automatic resubmission is allowed.',
                                      runtime_reason='intent_batch_write_unconfirmed')
            else:
                for identity in staged:
                    self._release_unsent_admission(identity)
                if isinstance(error, asyncio.CancelledError):
                    failure, cancelled = False, error  # Other callers may rejoin the queue.
        finally:
            for index, (_, future) in enumerate(peers, 1):
                future.set_result(results.get(index, failure))
        if cancelled is not None:
            raise cancelled
        leader_error = results.get(0, failure)
        if leader_error is not None:
            raise leader_error

    def before_order(self, connector, order):
        existing = order.client_order_id in self.active_intents
        order._failed_intent_write = None
        recorder = self._prepare_order_intent(connector, order)
        try:
            recorder.record_order_intent(connector, order)
        except IntentAdmissionBusy:
            self._release_busy_intent(order)
            raise
        except Exception:
            # Only this synchronous create can have failed before its first
            # durable write. The recorder must still prove absence under lock.
            if not existing:
                order._failed_intent_write = (self.owner_uuid, self.generation, order.client_order_id)
            raise
        self._intent_admission_retry_index = 0
        self._track_submission_task()

    def _release_busy_intent(self, order):
        # Only a confirmed prewrite rollback releases this native identity.
        self._release_unsent_admission(order.client_order_id)
        index = self._intent_admission_retry_index
        self._intent_admission_retry_at = time.monotonic() + INTENT_ADMISSION_RETRY_DELAYS[index]
        self._intent_admission_retry_index = min(index + 1, len(INTENT_ADMISSION_RETRY_DELAYS) - 1)

    def _admit_order(self, row, connector, order, scope, cleanup, *, staged=(), data=None, headers=None,
                     dispatch_context=None, expected_identity=None):
        """One synchronous decision per boundary. Never reuse permission across an await."""
        from hummingbot.core.cleanup_authority import validate_close, validate_close_scope, validate_payload
        from hummingbot.core.order_submission_guard import admission_snapshot

        sending = data is not None
        client_id = data['clOrdId'] if sending else order.client_order_id
        context = deadline = identity = None
        dispatch = dispatch_context is not None
        with admission_snapshot(order, dispatch=dispatch) as observation:
            if dispatch and (order is None or order.client_order_id != client_id
                             or not any(market is connector for market in self.connectors.values())
                             or connector.in_flight_orders.get(client_id) is not order
                             or not order.is_pending_create or order.exchange_order_id
                             or client_id not in self.sent_intents):
                raise SessionSubmissionBlocked("Order tracking changed during the send marker commit.")
            if cleanup is not None:
                if sending:
                    # The durable read yielded to the event loop. Recheck its resident inputs.
                    if (self.cleanup_intents.get(client_id) is not cleanup
                            or connector.in_flight_orders.get(client_id) is not order):
                        raise SessionSubmissionBlocked("Disconnect close tracking changed during admission.")
                    validate_close_scope(self, row, connector, order, cleanup)
                    validate_payload(connector, order, cleanup, data)
                else:
                    validate_close(self, row, connector, order, cleanup)
            else:
                if self.runtime_ready_check is not None and not self.runtime_ready_check():
                    raise SubmissionBlocked("A required runtime task is not healthy.")
                gate = 'dispatch' if dispatch else 'final' if sending else 'intent'
                identity = self._check_mm_authority(row, scope, connector=connector, order=order, gate=gate)
                if dispatch and identity != expected_identity:
                    raise SessionSubmissionBlocked('binding_mismatch')
            recorder = self._order_recorder()
            if recorder is None:
                raise SubmissionBlocked("Order submission has no active recorder.")
            if not sending:
                if connector.name not in SUPPORTED_CONNECTORS:
                    raise SubmissionBlocked("This connector has not been verified for the PostgreSQL service.")
                if recorder.config_file_path != self.config_file_path or connector not in recorder._markets:
                    raise SubmissionBlocked("The active recorder/configuration does not match the service owner.")
            if not dispatch:
                self._check_intents(recorder, admitting=not sending, staged=staged, pending=row['pending_intents'])
                if sending and (client_id not in self.active_intents or client_id in self.sent_intents):
                    raise SubmissionBlocked("Order identity is absent or was already sent; reconcile instead of retrying.")
            if cleanup is None and self.scoped_recovery_enabled and self.automatic_recovery.active:
                if order is None:
                    raise MarketReadinessBlocked('uncertain_order_tracking_unavailable')
                self.automatic_recovery.authorize_isolated_order(
                    connector, order, payload=data, authority=row, dispatch=dispatch)
            try:
                if cleanup is None:
                    if self.listing_bootstrap is not None:
                        if sending:
                            deadline = self.listing_bootstrap.authorize(data, row, dispatch=dispatch)
                        else:
                            self.listing_bootstrap.before_order(connector, order, row)
                    if self.spot_outflow is not None:
                        if sending:
                            self.spot_outflow.authorize(data, row, dispatch=dispatch)
                        else:
                            self.spot_outflow.before_order(connector, order, row)
                if sending:
                    context = dispatch_context if dispatch else self._validate_send_context(row, headers)
                if cleanup is None:
                    self._check_mm_quote(connector, order, data, context)
                    # A dispute may start during the authority SELECT, even
                    # when a controller is still reporting its prior readiness.
                    # Only an unsent order can wait and reacquire authority.
                    if (sending and scope and connector.name == 'okx' and order.order_type == OrderType.LIMIT_MAKER
                            and order.position != PositionAction.CLOSE and order.is_pending_create):
                        pending = pending_wallet_rechecks(connector, order.trading_pair)
                        receipt = observation.spot_receipt
                        if receipt is not None and receipt.matches(spot_maker_receipt(connector, order)):
                            evidence = getattr(connector, 'wallet_evidence', None)
                            if dispatch and isinstance(evidence, WalletEvidence):
                                if order.trade_type == TradeType.BUY:
                                    evidence.metrics.principal_buy_dispatch += 1
                                else:
                                    evidence.metrics.principal_sell_dispatch += 1
                        elif pending or receipt is not None:
                            error = MarketDataOrderWait("Spot wallet changed during native admission.")
                            error.blocked_gate = gate
                            error.blocked_reason = 'account_balance_unavailable'
                            error.wallet_pending = len(pending)
                            if not dispatch:
                                error.wallet_rechecks = pending
                            raise error
            except BaseException:
                # Only unwind a new, local identity before any durable write.
                if (not sending and client_id not in self.active_intents and client_id not in self.sent_intents
                        and not order.exchange_order_id):
                    self._release_unsent_admission(client_id)
                raise
        return recorder, context, deadline, identity

    def _check_mm_quote(self, connector, order, data, context):
        if data is not None and (self.mm_quote_check is not None
                                 or (current_executor_scope() or {}).get('mm_session_id') is not None
                                 or (context.get('executor') or {}).get('mm_session_id') is not None):
            if order is None:
                raise SubmissionBlocked("Managed order tracking unavailable")
            self._validate_mm_transport(context, connector, order, data)
        if self.mm_quote_check is not None:
            self.mm_quote_check(connector, order)

    def _prepare_order_intent(self, connector, order, *, staged=(), authority=None):
        from hummingbot.core.cleanup_authority import current_cleanup_scope
        cleanup = current_cleanup_scope()
        row = (self.check_owner(new_risk=cleanup is None, include_pending=True, order_authority=cleanup is None)
               if authority is None else authority)
        if time.monotonic() < self._intent_admission_retry_at:
            raise IntentAdmissionBusy('Intent admission is backing off after ownership-row contention.')
        if (connector.in_flight_orders.get(order.client_order_id) is not order
                or not order.is_pending_create):
            raise SessionSubmissionBlocked("The native order was retired before submission admission.")
        scope = current_session_scope()
        recorder, _, _, _ = self._admit_order(row, connector, order, scope, cleanup, staged=staged)
        # Track the write attempt too: a lost commit acknowledgment still needs
        # a fenced durable rejection before releasing its local reservations.
        self.active_intents.add(order.client_order_id)
        self.intent_scopes[order.client_order_id] = scope
        if cleanup is not None:
            self.cleanup_intents[order.client_order_id] = cleanup
        return recorder

    def pending_local_create(self, connector, order):
        """Check the original create task and tracked order. Rejection proof is separate."""
        return (self._submission_order_tasks.get(id(order)) is asyncio.current_task()
                and getattr(order, '_local_submission_in_progress', False) is True and not self.lost
                and connector.in_flight_orders.get(order.client_order_id) is order and order.is_pending_create
                and no_ack_or_fill(order))

    async def resolve_order_failure(self, connector, order, exception):
        from hummingbot.connector.markets_recorder import MarketsRecorder

        identity = order.client_order_id
        if identity in self._unresolved_intent_batch:
            return True
        if self._is_correlated_rejection(connector, order, exception):
            try:
                recorder = self._order_recorder()
                if recorder is None:
                    raise SubmissionBlocked('Exchange rejection has no matching recorder.')
                cancelled = await recorder.reject_exchange_order(connector, identity, rejection_reason=exception.reason_code)
            except Exception:
                await self._require_recovery_async('An exchange-rejected order could not be resolved durably.')
                return True
            self._finish_exchange_rejection(connector, order, exception)
            if cancelled is not None:
                raise cancelled
            return False
        task = asyncio.current_task()
        if self._handled_transport_failures.get(task) == identity:
            del self._handled_transport_failures[task]
            return True  # This same submit task already settled transport recovery.
        if order.exchange_order_id or identity in self.sent_intents:
            try:
                if await self.automatic_recovery.pause_transports((identity,)):
                    return True
            except Exception:
                await self._require_recovery_async('Automatic order reconciliation could not be recorded durably.')
                return True
            if identity in self.sent_intents:
                await self._require_recovery_async('An order submission did not finish with a durable acknowledgment.')
                return True
            return False
        if identity not in self.active_intents:
            return self.order_failed(connector, order, exception)

        # Prove no transport in the same transaction that fences ownership,
        # regardless of which gate failed or whether the submit task was cancelled.
        # The caller holds the recorder slot until the worker drains.
        try:
            recorder = MarketsRecorder.service_recorder_for(connector)
            if recorder is None or recorder is not self._order_recorder():
                raise SubmissionBlocked('Local rejection has no matching recorder.')
            if not no_ack_or_fill(order):
                raise SubmissionBlocked('Local rejection conflicts with execution evidence.')
            cancelled = await recorder.reject_prepared_order(connector, identity)
        except Exception as error:
            self._log_unsent_rejection_failure(identity, error)
            await self._require_recovery_async(UNSENT_INTENT_HALT)
            return True
        self.unsent_rejections[identity] = order
        self._release_unsent_admission(identity)
        if cancelled is not None:
            raise cancelled
        return False

    def _is_correlated_rejection(self, connector, order, exception):
        from hummingbot.connector.okx_order_status import OKXOrderRejection

        return (isinstance(exception, OKXOrderRejection)
                and exception.client_order_id == order.client_order_id
                and connector is not None and connector.name in SUPPORTED_CONNECTORS
                and order.client_order_id in self.sent_intents and no_ack_or_fill(order))

    def _finish_exchange_rejection(self, connector, order, rejection):
        if order.order_type == OrderType.LIMIT_MAKER and isinstance(rejection, OKXPriceLimitOrderRejection):
            remember_rejected_price(connector, order.trading_pair, order.trade_type, order.price)
        self.exchange_rejections[order.client_order_id] = order
        self.sent_intents.discard(order.client_order_id)
        self._release_unsent_admission(order.client_order_id)

    def order_failed(self, connector, order, exception=None):
        if order.client_order_id in self._unresolved_intent_batch:
            return True
        if self._is_correlated_rejection(connector, order, exception):
            try:
                self.check_owner()
                from hummingbot.connector.markets_recorder import MarketsRecorder
                recorder = MarketsRecorder._shared_instance
                recorder.reject_unsent_order(connector, order.client_order_id, require_existing=True, rejection_reason=exception.reason_code)
                self._finish_exchange_rejection(connector, order, exception)
            except Exception:
                self.require_recovery("An exchange-rejected order could not be resolved durably.")
            return order.client_order_id in self.sent_intents
        if order.exchange_order_id:
            try:
                if self.automatic_recovery.pause(order.client_order_id):
                    return True
            except Exception:
                self.require_recovery('Automatic order reconciliation could not be recorded durably.')
                return True
        if order.client_order_id in self.sent_intents:
            try:
                if self.automatic_recovery.pause(order.client_order_id):
                    return True
            except Exception:
                self.require_recovery('Automatic order reconciliation could not be recorded durably.')
                return True
            self.require_recovery("An order submission did not finish with a durable acknowledgment.")
            # No terminal order outcome has been proved. Leave the native
            # tracker able to consume a late create/fill instead of emitting a
            # false failure event (and prompting an executor retry).
            return True
        if not no_ack_or_fill(order):
            self.require_recovery(UNSENT_INTENT_HALT)
            return True
        if order.client_order_id in self.active_intents:
            # No transport attempt passed the final gate in this process. It is
            # safe to reject that local intent, if this process still owns the DB.
            try:
                self.check_owner()
                from hummingbot.connector.markets_recorder import MarketsRecorder
                recorder = MarketsRecorder._shared_instance
                failed_write = getattr(order, '_failed_intent_write', None) == (
                    self.owner_uuid, self.generation, order.client_order_id)
                recorder.reject_unsent_order(connector, order.client_order_id, require_existing=not failed_write)
                self._release_unsent_admission(order.client_order_id)
            except Exception as error:
                self._log_unsent_rejection_failure(order.client_order_id, error)
                self.require_recovery(UNSENT_INTENT_HALT)
                return True
        # Retain proof only after a durable intent, if any, was retired.
        # A later cancel-not-found can change FAILED to CANCELED.
        self.unsent_rejections[order.client_order_id] = order
        return False

    @staticmethod
    def _log_unsent_rejection_failure(identity, error):
        fields = dict(event='unsent_intent_rejection_failed', reason_code='unsent_intent_not_durable',
                      order_id=identity, error_type=type(error).__name__)
        sqlstate = getattr(getattr(error, 'orig', error), 'pgcode', None)
        if isinstance(sqlstate, str) and re.fullmatch(r'[0-9A-Z]{5}', sqlstate):
            fields['sqlstate'] = sqlstate
        logging.getLogger(__name__).error('Unsent intent rejection failed order_id=%s type=%s', identity, fields['error_type'], extra=fields)

    def _release_unsent_admission(self, client_id):
        if self.spot_outflow is not None:
            self.spot_outflow.release_unsent(client_id)
        self.active_intents.discard(client_id)
        self.intent_scopes.pop(client_id, None)
        self.cleanup_intents.pop(client_id, None)
        if self.listing_bootstrap is not None:
            self.listing_bootstrap.deadlines.pop(client_id, None)

    def transport_started(self):
        task = asyncio.current_task()
        self.transport_tasks[task] = self.transport_tasks.get(task, 0) + 1

    async def mutation_transport_failed(self, request):
        try:
            if urlparse(request.url).path == ORDER_PATH:
                identity = json.loads(request.data)['clOrdId']
                if await self.automatic_recovery.pause_transports((identity,)):
                    self._handled_transport_failures[asyncio.current_task()] = identity
                    return
            elif urlparse(request.url).path in CANCEL_PATHS and self.cleanup_operation_id is None:
                data = json.loads(request.data)
                rows = data if isinstance(data, list) else [data]
                if 0 < len(rows) <= 20 and all(isinstance(row, dict) and row.get('clOrdId') for row in rows):
                    identities = tuple(row['clOrdId'] for row in rows)
                    if await self.automatic_recovery.pause_transports(identities, cancel=True):
                        self._handled_cancel_transport_failures[asyncio.current_task()] = identities
                        return
        except Exception:
            pass
        await self._require_recovery_async('An exchange mutation transport ended without a confirmed outcome.')

    def consume_handled_cancel_failure(self, identity):
        return identity in self._handled_cancel_transport_failures.pop(asyncio.current_task(), ())

    async def cancel_failed(self, connector, order):
        if self.cleanup_operation_id is not None:
            return False
        try:
            return await self.automatic_recovery.pause_transports((order.client_order_id,), cancel=True)
        except Exception:
            await self._require_recovery_async('Automatic order reconciliation could not be recorded durably.')
            return True

    async def record_transport_receipt(self, request, response):
        if urlparse(request.url).path != ORDER_PATH:
            return
        identity = json.loads(request.data)['clOrdId']
        try:
            body = await response.json()
        except (ValueError, TypeError):
            body = {}
        receipt = submission_receipt(response.status, body)
        self._observe_order_pressure(receipt)
        loop = asyncio.get_running_loop()
        stored = loop.create_future()
        self._order_receipts.append((identity, receipt, stored))
        if self._order_receipt_writer is None:
            self._order_receipt_writer = loop.create_task(self._flush_order_receipts())
            self._order_receipt_writer.add_done_callback(self._settle_receipt_writer)

        # Keep the original transport task registered until its received
        # evidence has a known durability outcome, even during shutdown.
        cancelled = None
        with submission_timing('receipt_persistence_ms'):
            while not stored.done():
                try:
                    await asyncio.shield(stored)
                except asyncio.CancelledError as error:
                    cancelled = error
        error = stored.result()
        if error is not None:
            raise error
        if cancelled is not None:
            raise cancelled

    async def _flush_order_receipts(self):
        from hummingbot.connector.markets_recorder import MarketsRecorder

        active = []
        try:
            while self._order_receipts:
                # These orders already reached the venue. Give their evidence
                # bounded priority over queued work without interrupting a writer.
                async with self.order_write_scope(received_evidence=True):
                    receipts = {}
                    # Only group responses already parsed while this writer
                    # was waiting. A single reply never waits to fill a batch.
                    while self._order_receipts and len(active) < MAX_ORDER_RECEIPT_BATCH:
                        identity, receipt, stored = self._order_receipts[0]
                        if identity in receipts:
                            break
                        self._order_receipts.popleft()
                        receipts[identity] = receipt
                        active.append(stored)
                    self.require_owner_connection()
                    written, cancelled = await MarketsRecorder._drain_order_write(
                        partial(self._write_order_receipts, receipts))
                    if written != len(receipts):
                        await self.observe_state(identity_only=True)
                        raise SubmissionBlocked('A transport receipt has no durable submission attempt.')
                for stored in active:
                    stored.set_result(None)
                active.clear()
                if cancelled is not None:
                    raise cancelled
                if self._order_receipts:
                    await asyncio.sleep(0)
        except BaseException as error:
            # Send outcome was already possible. Every affected transport
            # follows its existing recovery path before returning a response.
            for stored in active:
                stored.set_result(error)
            self._fail_pending_receipts(error)
        finally:
            self._order_receipt_writer = None

    def _settle_receipt_writer(self, writer):
        # A task cancelled before its first turn never enters its finally block.
        if writer is self._order_receipt_writer and writer.cancelled():
            self._order_receipt_writer = None
            self._fail_pending_receipts(asyncio.CancelledError())

    def _fail_pending_receipts(self, error):
        while self._order_receipts:
            _, _, stored = self._order_receipts.popleft()
            stored.set_result(error)

    @trace_runtime('order.receipt_write')
    def _write_order_receipts(self, receipts):
        from hummingbot.model.runtime_journal import SubmissionAttempt

        # Receipt evidence belongs to attempts that already crossed the send
        # gate. Lock just those rows so an OPEN retry blocked on bot_state
        # cannot also block an independent HTTP receipt.
        matched = (select(SubmissionAttempt.order_id).where(SubmissionAttempt.order_id.in_(receipts))
                   .order_by(SubmissionAttempt.order_id).with_for_update()
                   .cte('receipt_attempts').prefix_with('MATERIALIZED', dialect='postgresql'))
        complete = select(func.count()).select_from(matched).scalar_subquery() == len(receipts)
        owner = select(BotState.bot_id).where(
            BotState.bot_id == self.store.bot_id, BotState.owner_uuid == self.owner_uuid,
            BotState.owner_generation == self.generation, self._advisory_lock_exists()).exists()
        # Check the live advisory lock after any attempt lock wait. A missing
        # attempt or lost owner leaves the whole batch unchanged.
        authority = case((complete, owner), else_=False)
        received = values(column('identity', Text), column('receipt', JSONB),
                          name='received_orders').data(list(receipts.items()))
        statement = update(SubmissionAttempt).where(
            SubmissionAttempt.order_id == received.c.identity, authority,
        ).values(receipt=received.c.receipt)
        with self.engine.connect() as connection, _ownership_autocommit(connection):
            written = connection.execute(statement).rowcount
            connection.commit()
            return written

    async def _record_send_attempt(self, client_id, data, deadline, context, authority, lease, cleanup=None):
        from hummingbot.connector.markets_recorder import MarketsRecorder
        from hummingbot.core.order_submission_guard import active_guard
        from hummingbot.model.runtime_journal import SubmissionAttempt, digest

        physical = self.require_owner_connection()
        recorder, scope = self._order_recorder(), self.intent_scopes.get(client_id)
        # The marker uses the same control version as its authority read. A
        # concurrent Stop, profile change or cleanup transition must win or
        # lose against the marker on the control row itself.
        owner = select(BotState.bot_id).where(
            BotState.bot_id == self.store.bot_id, BotState.owner_uuid == self.owner_uuid,
            BotState.owner_generation == self.generation, self._advisory_lock_exists(),
            BotState.control_version == authority['control_version'], BotState.desired_state == authority['desired_state'],
            BotState.config_file_path == authority['config_file_path'], BotState.config_type == authority['config_type'],
            func.coalesce(BotState.recovery_state['pending_mutations'].astext, '[]') == '[]',
            func.extract('epoch', func.clock_timestamp()) * 1000 < deadline,
        ).with_for_update(read=True)
        if 'shared_owner_xmin' in authority:
            # Revalidate the exact control row and pending set in the marker
            # itself. A shared read cannot authorize a different DB snapshot.
            owner = owner.where(text("""
                bot_state.xmin::text = :proof_xmin AND
                (SELECT COALESCE(jsonb_object_agg(p.id, p.market), '{}'::jsonb)
                 FROM (SELECT id, market FROM public.orders WHERE creation_pending IS true
                       LIMIT :proof_limit) p) = CAST(:proof_pending AS jsonb)
            """).bindparams(proof_xmin=authority['shared_owner_xmin'],
                            proof_limit=len(authority['pending_intents']) + 1,
                            proof_pending=json.dumps(dict(authority['pending_intents']))))
        if cleanup is not None:
            owner = owner.where(
                func.coalesce(BotState.recovery_state['shutdown_incomplete'].astext, 'false') == 'false',
                BotState.recovery_state['credential_operation'].contains({
                    'id': cleanup.operation_id, 'action': 'credentials_disconnect', 'stage': 'closing_positions',
                    'approved_generation': cleanup.owner_generation,
                    'affected_versions': {'okx_perpetual': cleanup.credential_version},
                }))
        else:
            owner = owner.where(func.coalesce(BotState.recovery_state['halt'].astext, 'false') == 'false')
            if authority['config_type'] == 'mm-session':
                mm = authority['mm_session']
                session = {key: mm[key] for key in ('id', 'generation', 'status', 'started_at', 'expires_at', 'step_expires_at')}
                owner = owner.where(BotState.mm_session.contains(session))
        payload_hash = digest(data)
        transition = update(SubmissionAttempt).where(
            SubmissionAttempt.order_id == client_id, SubmissionAttempt.state == 'prepared',
            SubmissionAttempt.context == context, owner.exists(),
        ).values(state='possibly_sent', payload_hash=payload_hash, deadline_ms=deadline)

        def write():
            try:
                connection = lease.take() or self.engine.connect()
            except SQLAlchemyError:
                return None  # The worker never issued the marker.
            with lease.marker_connection(connection):
                try:
                    changed = connection.execute(transition).rowcount
                except OperationalError as error:
                    # PostgreSQL positively aborted the statement. A client
                    # timeout or disconnect has no such rollback proof.
                    if (not error.connection_invalidated and not connection.invalidated
                            and getattr(error.orig, 'pgcode', None) in ('55P03', '57014')):
                        return None
                    raise
                connection.commit()
                return changed

        # A cancelled wait or missing statement reply must retain the identity
        # until the write settles and the normal recovery path can inspect it.
        self.sent_intents.add(client_id)
        changed, cancelled = await MarketsRecorder._drain_order_write(write)
        if changed is None or changed == 0:
            self.sent_intents.discard(client_id)
            if cancelled is not None:
                raise cancelled
            if changed is None:
                raise MarketReadinessBlocked('final_send_storage_busy')
            if 'shared_owner_xmin' in authority:
                raise _SharedReadExpired('Shared send evidence changed before the send marker.')
            await self.observe_state(identity_only=True)
            raise SessionSubmissionBlocked('Submission authority or its prepared order changed before the send marker.')
        if changed == 1:
            lease.confirmed_marker = (context, payload_hash, deadline)
        if cancelled is not None:
            raise cancelled
        if changed != 1:
            raise SubmissionBlocked('Could not confirm the send marker outcome.')
        if lease.connection is not None:
            await lease.transfer_idle_checkout()
        if cleanup is None and self._drain_mm_drawdown_checkpoint is not None:
            await self._drain_mm_drawdown_checkpoint()
        if (active_guard() is not self or self.require_owner_connection() is not physical
                or self._order_recorder() is not recorder or self.intent_scopes.get(client_id) != scope
                or (cleanup is None and (self.version != authority['control_version']
                                         or self.config_file_path != authority['config_file_path']
                                         or not self.allow_new_orders))
                or (cleanup is not None and (self.cleanup_intents.get(client_id) is not cleanup
                                             or self.cleanup_operation_id != cleanup.operation_id))):
            raise SessionSubmissionBlocked('Submission authority changed while the send marker was committing.')
        self._check_shutdown()

    def _validate_send_context(self, authority, headers):
        from hummingbot.core.automatic_recovery import eligible
        from hummingbot.model.runtime_journal import digest

        context = authority.get('prepared_send_context')
        if context is None:
            raise SessionSubmissionBlocked('The prepared order is no longer available for submission.')
        if context['owner_uuid'] != self.owner_uuid or context['generation'] != self.generation:
            raise SubmissionBlocked('Submission attempt was already sent or belongs to another owner.')
        if eligible(context):
            key = headers.get('OK-ACCESS-KEY')
            expected = digest(['credential_identity', context['environment'], context['executor']['connector_name'], key])
            if not key or expected != context['credential_fingerprint']:
                raise SubmissionBlocked('Authenticated transport identity does not match its recorded account scope.')
        return context

    @staticmethod
    def _validate_mm_transport(context, connector, order, data):
        """Match the native maker request to the tracked order and its original durable intent."""
        from hummingbot.connector.okx_order_terms import OrderTerms

        try:
            original = context['order']
            config = context.get('executor')
            perpetual = connector.name == 'okx_perpetual'
            terms = OrderTerms.tracked(order, perpetual=perpetual)
            if config != current_executor_scope():
                raise ValueError
            if config is not None:
                closing = order.position == PositionAction.CLOSE
                if (config.get('level_id') != current_quote_level()
                        or config['connector_name'] != connector.name or config['trading_pair'] != order.trading_pair
                        or config['side'] not in (order.trade_type.value, order.trade_type.name)
                        or config['type'] != ('order_executor' if closing else 'position_executor')
                        or closing and config.get('position_action') != 'CLOSE'):
                    raise ValueError
            if (not perpetual and order.position == PositionAction.CLOSE
                    or original['client_order_id'] != order.client_order_id
                    or original['trading_pair'] != order.trading_pair or original['position'] != order.position.value
                    or original['trade_type'] != order.trade_type.name
                    or original['order_type'] != 'LIMIT_MAKER' or order.order_type != OrderType.LIMIT_MAKER
                    or order.amount != Decimal(original['amount']) or order.price != Decimal(original['price'])
                    or not terms.matches_request(connector, order.trading_pair, data)):
                raise ValueError
        except (KeyError, ValueError, TypeError, ArithmeticError, AttributeError):
            raise SubmissionBlocked('Managed order payload changed or executor authority unavailable') from None

    def transport_finished(self):
        task = asyncio.current_task()
        count = self.transport_tasks.get(task, 0)
        if count > 1:
            self.transport_tasks[task] = count - 1
        else:
            self.transport_tasks.pop(task, None)

    def fence_session(self, session, *, nowait=False):
        self._read_owner(identity_only=True)
        self.lock_owner_row(session, nowait=nowait)

    def fence_recorder_session(self, session, *, nowait=False, intent_ids=None, evidence=None):
        # The recorder holds this row until it commits. Check the original
        # owner's advisory lock from the same PostgreSQL transaction, without
        # accessing the dedicated owner connection from the worker thread.
        if self.lost:
            raise OwnershipLost('Trading ownership was lost while recording the order.',
                                reason_code='ownership_already_lost')
        transaction = session.get_transaction()
        if nowait and transaction is not None and session.info.get('ownership_fenced_transaction') is not transaction:
            # Take the row lock and prove the advisory lock in one statement.
            # This worker can briefly yield to a local status commit before
            # attempting NOWAIT. External writers still use PostgreSQL arbitration.
            publication = self.store.publication_fence
            held = publication.acquire(timeout=.1)
            try:
                return self.lock_owner_row(session, nowait=True, verify_advisory=True, intent_ids=intent_ids, evidence=evidence)
            finally:
                if held:
                    publication.release()
            return
        self.lock_owner_row(session, nowait=nowait)
        advisory_lock = session.connection().execute(select(self._advisory_lock_exists())).scalar_one()
        if not advisory_lock:
            raise OwnershipLost('The recorder cannot verify the trading owner lock.',
                                reason_code='ownership_identity_mismatch')

    def _advisory_lock_exists(self):
        return text("""
            EXISTS (
                SELECT 1 FROM pg_locks WHERE locktype='advisory' AND granted
                AND pid=:pid AND classid=:namespace AND objid=:key AND objsubid=2
                AND database=(SELECT oid FROM pg_database WHERE datname=current_database())
            )
        """).bindparams(pid=self.backend_pid, namespace=OWNER_NAMESPACE, key=OWNER_KEY)

    def lock_owner_row(self, session, *, nowait=False, verify_advisory=False, intent_ids=None, evidence=None):
        transaction = session.get_transaction()
        if transaction is not None and session.info.get("ownership_fenced_transaction") is transaction:
            return
        statement = select(BotState.owner_generation).where(
            BotState.bot_id == self.store.bot_id, BotState.owner_uuid == self.owner_uuid,
            BotState.owner_generation == self.generation)
        if verify_advisory:
            statement = statement.where(self._advisory_lock_exists())
        locked_owner = statement.with_for_update(read=True, nowait=nowait)
        rows = None
        with submission_timing('ownership_row_check_ms') if nowait else nullcontext():
            connection = session.connection()
            if evidence is not None:
                # ACKs and local rejections need prewrite evidence. Obtain it
                # with the same NOWAIT row lock that would precede flush.
                rows = session.execute(evidence.add_columns(
                    locked_owner.scalar_subquery().label('recorder_owner_generation'))).all()
                generation = rows[0][-1] if rows else None
            elif intent_ids is None:
                generation = connection.execute(locked_owner).scalar_one_or_none()
            else:
                # Evaluate the duplicate proof once, before attempting the row
                # lock. A duplicate must stay fatal even under NOWAIT contention.
                found = select(Order.id).where(Order.id.in_(intent_ids)).exists()
                existing = select(found.label('found')).cte('existing_intent').prefix_with('MATERIALIZED', dialect='postgresql')
                duplicate, generation = connection.execute(select(
                    existing.c.found, case((existing.c.found, None), else_=locked_owner.scalar_subquery())
                )).one()
                if duplicate:
                    raise RuntimeError('Client order identity already exists; reconcile instead of resubmitting.')
        if generation is None:
            raise OwnershipLost("A stale process cannot write trading/recovery state.",
                                reason_code='ownership_identity_mismatch')
        session.info["ownership_fenced_transaction"] = session.get_transaction()
        return rows

    async def authorize_rest(self, request):
        path = urlparse(request.url).path
        if path != ORDER_PATH and path not in CANCEL_PATHS and path not in ACCOUNT_PATHS:
            return await self._authorize_rest(request)
        from hummingbot.core.order_submission_guard import active_guard

        # Let a prepared order queue directly at the writer. An admission
        # waiting on that writer cannot hold up the final check with its own slot.
        task = asyncio.current_task()
        temporary = task is not None and task not in self.submission_tasks
        if temporary:
            self.submission_tasks.add(task)
        checkpoint_deadline = None
        try:
            if path != ORDER_PATH:
                return await self._authorize_rest(request)
            wallet = _WalletWait('final_wallet_wait_ms', partial(self._send_wallet_rechecks, request),
                                 outflow=partial(self._pending_buy_proof, request=request))
            while True:
                await wallet.wait_before_writer()
                checkpoint_ready = self.position_checkpoint_ready
                try:
                    recorder = self._order_recorder()
                    writer = self.submission_admission if recorder is None else recorder.order_writes
                    # Give already runnable tracker updates a turn before
                    # reserving an idle writer. A busy queue already yields.
                    if not writer.locked():
                        await asyncio.sleep(0)
                        # A wallet update and an ACK can arrive on that turn.
                        # Do not queue a known waiter ahead of ready work.
                        if active_guard() is self and self._order_recorder() is recorder and wallet.should_yield_writer():
                            continue
                    lease = _SendConnection()
                    ticket = None
                    if recorder is None:
                        slot = writer.final_send()
                    else:
                        if isinstance(writer, SubmissionAdmission):
                            ticket = self._spot_send_read(request, lease)
                        slot = writer.write(
                            'final_authority', final=True, observe_wait=True, respect_queued_writes=True,
                            **({'send_read': ticket} if ticket is not None else {}))
                    async with lease, timed_submission_lock(slot, 'final_slot_wait_ms'):
                        if active_guard() is not self:
                            raise SubmissionBlocked('Trading owner changed before final send authorization.')
                        if self._order_recorder() is not recorder:
                            raise SubmissionBlocked('Order recorder changed before final send authorization.')
                        # A new dispute may arrive even after a successful wait.
                        # Never hold the writer or read authority while waiting.
                        if wallet.should_yield_writer():
                            continue
                        options = {}
                        if ticket is not None:
                            current = self._spot_send_read(request, lease)
                            if current is not None and current.scope == ticket.scope and current.client_id == ticket.client_id:
                                lease.send_read = ticket
                            options['lease'] = lease
                        if wallet.deadline is not None:
                            options['waited_for'] = 'wallet'
                        elif checkpoint_deadline is not None:
                            options['waited_for'] = 'checkpoint'
                        return await self._authorize_rest(request, **options)
                except PositionCheckpointOrderWait as error:
                    # There is a prepared intent, but no durable send yet.
                    checkpoint_deadline = await self._wait_for_position_checkpoint(checkpoint_deadline, error, checkpoint_ready)
                except MarketReadinessBlocked as error:
                    if not await wallet.wait_after_block(error):
                        raise
        finally:
            # Native create tasks retain their original lifetime tracking.
            # A direct caller is retained until its proof has settled, then
            # transport_started/finished owns the network I/O.
            if temporary:
                self.submission_tasks.discard(task)

    async def _read_cancel_proof(self):
        from hummingbot.core.order_submission_guard import CancelNotDispatched

        # A cohort can join until the read starts. Later requests need a new
        # proof, and only one cohort at a time can use a pooled connection.
        async with self._cancel_proof_lock:
            self._queued_cancel_proof = None
            try:
                await self.observe_state(identity_only=True)
            except OwnershipLost:
                raise
            except SubmissionBlocked as error:
                raise CancelNotDispatched(str(error)) from error

    async def _authorize_cancel(self):
        from hummingbot.connector.markets_recorder import MarketsRecorder
        from hummingbot.core.order_submission_guard import CancelNotDispatched, active_guard

        self._handled_cancel_transport_failures.pop(asyncio.current_task(), None)
        physical = self.require_owner_connection()
        proof = self._queued_cancel_proof
        if proof is None or proof.done():
            self._queued_cancel_proof = proof = asyncio.create_task(self._read_cancel_proof())
            self._queued_cancel_waiters = 0
        self._queued_cancel_waiters += 1
        try:
            await asyncio.shield(proof)
        except asyncio.CancelledError:
            if self._queued_cancel_proof is not proof:
                await MarketsRecorder._drain_order_job(proof)
            raise
        finally:
            if self._queued_cancel_proof is proof:
                self._queued_cancel_waiters -= 1
                if not self._queued_cancel_waiters:
                    self._queued_cancel_proof = None
                    proof.cancel()
        if active_guard() is not self or self.require_owner_connection() is not physical:
            raise CancelNotDispatched('Trading owner changed before cancel authorization.')

    async def _authorize_rest(self, request, *, waited_for=None, lease=None):
        path = urlparse(request.url).path
        if path in CANCEL_PATHS:
            await self._authorize_cancel()
            return None
        if path == ORDER_PATH:
            async with nullcontext(lease) if lease is not None else _SendConnection() as checkout:
                try:
                    return await self._authorize_order(request, checkout, waited_for=waited_for)
                except _SharedReadExpired:
                    # Even a heartbeat changes xmin. Re-run full admission once
                    # on a fresh snapshot, only after a proven zero-row UPDATE.
                    checkout.send_read = checkout.observation = checkout.successor = checkout.read_at = None
                    checkout.peer_ids = ()
                    return await self._authorize_order(request, checkout, waited_for=waited_for)
        if path not in ACCOUNT_PATHS:
            self.check_owner()
            raise SubmissionBlocked("Unreviewed authenticated exchange mutation is blocked.")
        await self.account_lock.acquire()
        try:
            async with self.order_write_scope():
                self._check_account_admission()
                version, config_path = self.version, self.config_file_path
                token = str(uuid.uuid4())

                def record(connection, row, state):
                    if (row['control_version'], row['config_file_path'], row['desired_state']) != (version, config_path, 'running'):
                        raise SessionSubmissionBlocked("Trading control changed before account mutation.")
                    if state.get("pending_mutations") or state.get("halt"):
                        raise SubmissionBlocked("An account mutation is unresolved.")
                    state["pending_mutations"] = [{"token": token, "path": path}]
                    return True, None

                _, cancelled = await self._drain_recovery_write(record)
                try:
                    if cancelled is not None:
                        raise cancelled
                    self._check_account_admission()
                except BaseException:
                    # The marker committed, but this coroutine has not sent
                    # the request. Only its own token may be removed.
                    await self._clear_account_mutation(token)
                    raise
                self.account_token = token
                return token
        except BaseException:
            self.account_lock.release()
            raise

    def _check_account_admission(self):
        self._check_shutdown()
        if not (self.allow_new_orders or self.reconciling):
            raise SubmissionBlocked("Trading is stopped, unreconciled, superseded or requires recovery.")
        recorder = self._order_recorder()
        if recorder is not None:
            recorder.sql_manager.assert_persistence_healthy()

    @staticmethod
    def _order_payload(request):
        payload = getattr(request, "data", None)
        try:
            data = json.loads(payload or "{}")
            if not isinstance(data, dict):
                raise ValueError
        except (TypeError, ValueError):
            raise SubmissionBlocked("Order submission requires a valid object payload.") from None
        client_id = data.get("clOrdId")
        if not isinstance(client_id, str) or not client_id:
            raise SubmissionBlocked("Order submission requires a client order identity.")
        return payload, data, client_id

    async def _authorize_order(self, request, lease, *, waited_for):
        from hummingbot.connector.markets_recorder import MarketsRecorder
        from hummingbot.core.order_submission_guard import active_guard

        payload, data, client_id = self._order_payload(request)
        cleanup = self.cleanup_intents.get(client_id)
        with submission_timing('final_owner_read_ms'):
            row = await self._read_send_authority(client_id, lease, new_risk=cleanup is None)
            observed_at = lease.read_at if lease.read_at is not None else time.monotonic()
            if active_guard() is not self:
                raise SubmissionBlocked('Trading owner changed while reading final send authority.')
        connector, order = next(((connector, connector.in_flight_orders[client_id])
                                 for connector in self.connectors.values() if client_id in connector.in_flight_orders), (None, None))
        if cleanup is not None:
            from hummingbot.core.cleanup_authority import validate_close
            if order is None:
                raise SubmissionBlocked("Disconnect close tracking is unavailable")

            def read_cleanup_scope():
                if lease.connection is None:
                    raise SessionSubmissionBlocked("Disconnect close is no longer prepared")
                with _ownership_autocommit(lease.connection):
                    validate_close(self, row, connector, order, cleanup, final=True, connection=lease.connection)
                    lease.connection.commit()

            _, cancelled = await MarketsRecorder._drain_order_write(read_cleanup_scope)
            if cancelled is not None:
                raise cancelled
            if active_guard() is not self:
                raise SubmissionBlocked('Trading owner changed while reading the Disconnect close scope.')
        if (client_id in self.active_intents and client_id not in self.sent_intents
                and (order is None or not order.is_pending_create and not order.exchange_order_id)):
            # The tracked order can retire during throttle/final admission.
            # This process has not crossed its durable send boundary. Let
            # the native create handler reject that intent before the
            # global unresolved-intent check can misclassify it as sent.
            raise SessionSubmissionBlocked('The native order was retired before final send authorization.')
        if request.data != payload:
            raise SessionSubmissionBlocked("Order payload changed while reading send authority.")
        headers = dict(request.headers or {})
        scope = self.intent_scopes.get(client_id)
        recorder, context, bootstrap_deadline, identity = self._admit_order(
            row, connector, order, scope, cleanup, data=data, headers=headers)
        # OKX's documented expTime deadline also constrains a process paused
        # after this gate but before transport. It does not replace recovery.
        try:
            if cleanup is not None:
                expiry = min(cleanup.deadline_ms, int(headers.get('expTime', cleanup.deadline_ms)))
            else:
                stamp = headers.get("OK-ACCESS-TIMESTAMP")
                now = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp() if stamp else time.time()
                expiry = int(now * 1000) + MAX_SIGNED_ORDER_LIFETIME_MS
                if bootstrap_deadline is not None:
                    expiry = min(expiry, int(bootstrap_deadline * 1000))
                if "expTime" in headers:
                    expiry = min(expiry, int(headers["expTime"]))
                if row["config_type"] == "mm-session":
                    mm = row["mm_session"]
                    for deadline in (mm['expires_at'], mm['step_expires_at']):
                        if deadline is not None:
                            expiry = min(expiry, int(deadline * 1000))
        except (ValueError, TypeError):
            raise SubmissionBlocked("Order request expiration header is invalid.") from None
        if waited_for and expiry <= int(float(row["database_now"]) * 1000):
            if waited_for == 'wallet':
                raise MarketReadinessBlocked("The unsent quote expired during wallet verification.")
            raise PositionCheckpointOrderWait("The unsent quote expired while waiting for its position checkpoint.")
        headers["expTime"] = str(expiry)
        request.headers = headers.copy()
        # Stop granting local-only depth evidence before the journal write.
        # A lost COMMIT reply cannot establish that this order stayed local.
        local_maker = order is not None and getattr(order, '_managed_before_transport', False) is True
        if local_maker:
            order._managed_before_transport = False
        outflow, bootstrap = self.spot_outflow, self.listing_bootstrap
        try:
            with submission_timing('final_journal_ms'):
                # Retention may account for this reservation while the write
                # yields. It must never infer a no-send or a venue ACK from it.
                if local_maker:
                    order._send_marker_task = asyncio.current_task()
                try:
                    await self._record_send_attempt(client_id, data, expiry, context, row, lease, cleanup)
                finally:
                    if local_maker:
                        del order._send_marker_task
            try:
                if request.data != payload:
                    raise SessionSubmissionBlocked("Order payload changed while committing the send marker.")
                if cleanup is None and (self.spot_outflow is not outflow or self.listing_bootstrap is not bootstrap):
                    raise SessionSubmissionBlocked("Order admission policy changed while committing the send marker.")
                if request.headers != headers:
                    raise SessionSubmissionBlocked("Order headers changed while committing the send marker.")
                # Keep one database time base across all dispatch checks, including
                # account observations refreshed while the marker was committing.
                now = float(row['database_now']) + (time.monotonic() - observed_at)
                if int(now * 1000) >= expiry:
                    raise SessionSubmissionBlocked("Order expired while committing the send marker.")
                self._admit_order(dict(row, database_now=now), connector, order, scope, cleanup,
                                  data=data, dispatch_context=context, expected_identity=identity)
            except SubmissionBlocked as exc:
                # Wait/refresh signals are only safe before the marker. Never retry a marked identity.
                blocked = SessionSubmissionBlocked(str(exc))
                blocked.blocked_gate = 'dispatch'
                blocked.blocked_reason = exc.blocked_reason
                blocked.wallet_pending = exc.wallet_pending
                raise blocked from exc
        except _SharedReadExpired:
            if (request.data != payload or request.headers != headers or active_guard() is not self
                    or self._order_recorder() is not recorder or self.intent_scopes.get(client_id) != scope
                    or connector.in_flight_orders.get(client_id) is not order):
                raise SessionSubmissionBlocked('Order changed while rechecking shared evidence.') from None
            if local_maker:
                order._managed_before_transport = True
            raise
        except (SubmissionBlocked, asyncio.CancelledError):
            # We are still inside before_rest, holding the final writer slot.
            # A lost marker reply, another task or a restored attempt cannot
            # supply this invocation's positive no-dispatch evidence.
            if (lease.confirmed_marker is not None and cleanup is None
                    and active_guard() is self and self._order_recorder() is recorder
                    and self.pending_local_create(connector, order)):
                cancelled = await recorder.reject_prepared_order(
                    connector, client_id, undispatched_marker=lease.confirmed_marker)
                self.sent_intents.discard(client_id)
                self.unsent_rejections[client_id] = order
                self._release_unsent_admission(client_id)
                if cancelled is not None:
                    raise cancelled
            raise
        return None

    def _check_mm_authority(self, row, scope, *, connector=None, order=None, submission=True, gate=None):
        """Recovery may check readiness; each actual send still requires its native order."""
        if row["config_type"] != "mm-session":
            if scope is not None:
                raise SessionSubmissionBlocked("A previous MM executor cannot submit in another strategy.")
            return
        from hummingbot.core.mm_session import session_permits
        if scope is None:
            raise SubmissionBlocked("MM order submission has no session authority.")
        if not session_permits(row["mm_session"] or {}, session_id=scope[0], generation=scope[1],
                               now=float(row["database_now"]), headroom=MM_SEND_HEADROOM_SECONDS if submission else 0):
            raise SessionSubmissionBlocked("MM session/step authority expired, changed or too close to expiry.")
        if self.mm_ready_check is None:
            raise SubmissionBlocked("MM market readiness check is unavailable.")
        # Shared collateral requires one account even without an outflow or
        # volatility policy. Re-read the live adapters at each admission gate.
        identity = None
        if submission and getattr(order, "position", None) != PositionAction.CLOSE:
            joint = (row["mm_session"].get("request") or {}).get("market_mode") == "both"
            if all(name in self.connectors for name in SUPPORTED_CONNECTORS):
                try:
                    identity = live_account_identity(self.connectors)
                except ValueError as exc:
                    raise MarketReadinessBlocked(str(exc)) from exc
            elif joint:
                raise MarketReadinessBlocked("identity_unavailable")
        markets = ((row['mm_session'] or {}).get('catalogue') or {}).get('markets') or {}
        reduction = any((market.get('inventory_reduction') or {}).get('mode') == 'close_first'
                        for market in markets.values() if isinstance(market, dict))
        if reduction and (self.mm_order_ready_check is None or self.mm_quote_check is None
                          or submission and (connector is None or order is None)):
            raise SubmissionBlocked('Close-first order authority is unavailable')
        self.mm_order_readiness_reason = None
        self.mm_entry_denial = None
        ready = (self.mm_order_ready_check(connector, order) if self.mm_order_ready_check is not None
                 and connector is not None and order is not None else self.mm_ready_check())
        pending_maker = (submission and getattr(order, 'order_type', None) == OrderType.LIMIT_MAKER
                         and getattr(order, 'is_pending_create', False) and not order.exchange_order_id)
        unsent_maker = pending_maker and order.client_order_id not in self.sent_intents
        if not ready:
            reason = getattr(self, 'mm_order_readiness_reason', None)
            if submission and reason == 'drawdown_checkpoint_pending':
                raise PositionCheckpointOrderWait(reason)
            # Keep the same unsent Spot identity across a position handoff.
            # Both gates recheck authority, price and outflow after waking.
            if (unsent_maker and reason in ('position_checkpoint_pending', 'position_checkpoint_waiting')
                    and getattr(connector, 'name', None) == 'okx' and order.trade_type in (TradeType.BUY, TradeType.SELL)):
                raise PositionCheckpointOrderWait(reason)
            detail = ' reason=' + reason if isinstance(reason, str) and re.fullmatch(r'[a-z0-9_]{1,80}', reason) else ''
            message = "MM markets/data/exposure are not jointly ready." + detail
            pending_count = None
            if gate and pending_maker and reason in ('entry_admission_changed', 'account_balance_unavailable'):
                # A concurrent wallet dispute is evidence, not necessarily the cause.
                pending = pending_wallet_rechecks(connector, order.trading_pair)
                pending_count = len(pending)
                message += f' gate={gate} wallet_pending={pending_count}'
            denial = self.mm_entry_denial
            if reason == 'entry_admission_changed' and isinstance(denial, str) and re.fullmatch(r'[a-z0-9_]{1,80}', denial):
                message += f' entry_denial={denial}'
            entry_wait = reason in ('entry_admission_changed', 'account_balance_unavailable')
            wait = unsent_maker and (entry_wait or isinstance(reason, str) and reason in MARKET_DATA_WAITS)
            error = MarketDataOrderWait(message) if wait else MarketReadinessBlocked(message)
            error.blocked_gate = gate
            error.blocked_reason = denial if reason == 'entry_admission_changed' and denial else reason
            error.wallet_pending = pending_count
            if unsent_maker and entry_wait:
                # Only a concrete outstanding proof can wake this unsent
                # identity. A stale denial string alone cannot grant a retry.
                if denial in (None, 'account_balance_unavailable'):
                    error.wallet_rechecks = self._quote_wallet_rechecks(connector, order, admission_denied=True)
                elif (reason == 'entry_admission_changed' and denial == 'entry_fill_pending'
                      and gate in ('intent', 'final') and order.position != PositionAction.CLOSE):
                    from hummingbot.core.entry_fill_guard import entry_fill_recheck

                    error.fill_recheck = entry_fill_recheck(connector, connector.name, order.trading_pair, order.trade_type)
            raise error
        if pending_maker and price_recently_rejected(connector, order.trading_pair, order.trade_type, order.price):
            # A sibling may have received a rejection while this quote waited
            # between preparation and the post-throttle native send gate.
            raise QuoteRefreshRequired('exchange_price_limit')
        return identity

    async def finish_account_mutation(self, token, response):
        payload = await asyncio.wait_for(response.json(), timeout=5)
        if response.status >= 400 or str(payload.get("code")) != "0":
            raise SubmissionBlocked("Account mutation was not positively acknowledged.")

        async with self.order_write_scope():
            _, cancelled = await self._clear_account_mutation(token)
            self._release_account_token(token)
        if cancelled is not None:
            raise cancelled

    async def _clear_account_mutation(self, token):
        def finish(connection, row, state):
            pending = state.get("pending_mutations") or []
            if [item.get("token") for item in pending] != [token]:
                raise SubmissionBlocked("Account mutation acknowledgment does not match durable state.")
            state.pop("pending_mutations")
            return True, None

        return await self._drain_recovery_write(finish)

    async def account_mutation_failed(self, token):
        if self.account_token != token:
            return
        try:
            await self._require_recovery_async("An account mutation has an unresolved acknowledgment; verify exchange settings before recovery.")
        finally:
            self._release_account_token(token)

    def _release_account_token(self, token):
        if self.account_token == token:
            self.account_token = None
            self.account_lock.release()

    async def bind_mm_drawdown(self, strategy, row):
        """Extend the existing strategy checkpoint; peaks are bot/market scoped."""
        if row["config_type"] != "mm-session" or self.config_file_path != "life_mm_profiles.yaml":
            raise SubmissionBlocked("Managed drawdown requires the MM service identity.")
        if row["control_version"] != self.version:
            return False  # A superseded initialization must not bind old policy.
        checkpoint = (row["recovery_state"] or {}).get("strategy_checkpoints", {}).get(self.config_file_path, {})
        policy = strategy.mm_drawdown_policy()
        bound = checkpoint.get("mm_drawdown_policy")
        if bound is not None and bound != policy:
            await self._require_recovery_async("drawdown_policy_mismatch")
            raise SubmissionBlocked("Drawdown policy/scope changed; operator-reviewed maintenance is required.")
        try:
            peak = Decimal(checkpoint.get("max_global_pnl", "0"))
            peaks = {identity: Decimal(value) for identity, value in checkpoint.get("max_pnl_by_controller", {}).items()}
            if (not peak.is_finite() or peak < 0 or any(not value.is_finite() or value < 0 for value in peaks.values())
                    or (bound is None and (peak != 0 or any(peaks.values())))
                    or any(value != 0 and identity not in policy["scope"] for identity, value in peaks.items())):
                raise ValueError("Invalid or unbound peak scope")
        except (ValueError, ArithmeticError, TypeError):
            await self._require_recovery_async("drawdown_checkpoint_invalid")
            raise SubmissionBlocked("Drawdown checkpoint coverage is invalid; operator review is required.") from None
        strategy.max_global_pnl = peak
        strategy.max_pnl_by_controller = {identity: peaks.get(identity, Decimal("0")) for identity in policy["scope"]}
        strategy._is_stop_triggered = bool(checkpoint.get("_is_stop_triggered", False))
        strategy.drawdown_exited_controllers = list(checkpoint.get("drawdown_exited_controllers", []))
        strategy._mm_drawdown_breach = checkpoint.get("mm_drawdown_breach")
        saved = strategy.mm_drawdown_checkpoint()
        if not await self.checkpoint_mm_drawdown(saved, bind_version=self.version):
            return False
        strategy.mm_drawdown_checkpoint_callback = self.checkpoint_mm_drawdown
        self._drain_mm_drawdown_checkpoint = strategy.drain_mm_drawdown_checkpoint
        strategy._mm_drawdown_last_checkpoint = saved
        strategy._mm_drawdown_bound = True
        return True

    async def checkpoint_mm_drawdown(self, checkpoint, *, bind_version=None):
        config_path = self.config_file_path

        def save(connection, row, state):
            if bind_version is not None and row['control_version'] != bind_version:
                return False, False
            checkpoints = dict(state.get("strategy_checkpoints") or {})
            previous = dict(checkpoints.get(config_path) or {})
            bound = previous.get("mm_drawdown_policy")
            if bound is not None and bound != checkpoint["mm_drawdown_policy"]:
                raise SubmissionBlocked("Drawdown policy changed during checkpoint publication.")
            old = dict(previous)
            previous.update(checkpoint)
            previous["max_global_pnl"] = str(max(Decimal(checkpoint["max_global_pnl"]), Decimal(old.get("max_global_pnl", "0"))))
            previous["max_pnl_by_controller"] = {
                identity: str(max(Decimal(value), Decimal((old.get("max_pnl_by_controller") or {}).get(identity, "0"))))
                for identity, value in checkpoint["max_pnl_by_controller"].items()}
            if old.get("_is_stop_triggered"):
                previous.update(_is_stop_triggered=True, drawdown_exited_controllers=old.get("drawdown_exited_controllers", []),
                                mm_drawdown_breach=old.get("mm_drawdown_breach"))
            checkpoints[config_path] = previous
            state["strategy_checkpoints"] = checkpoints
            return True, True

        saved = await self._retry_recovery_write(save)
        if saved is None:
            raise SubmissionBlocked('Drawdown checkpoint could not acquire storage before its deadline.')
        self.notify_position_checkpoint_ready()
        return saved

    async def _halt_startup_reconciliation(self, stage, error):
        from hummingbot.core.automatic_recovery import MANUAL_PROOFS

        evidence = error.evidence if isinstance(error, UntrackedOpenOrders) else None
        detail = error.args[0] if isinstance(error, SubmissionBlocked) and error.args else None
        sqlstate = getattr(getattr(error, 'orig', None), 'pgcode', None)
        fields = dict(event='startup_reconciliation_failed', reason_code=stage, error_type=type(error).__name__)
        if evidence is not None:
            fields['proof_reason_code'] = evidence['reason_code']
        elif isinstance(detail, str) and detail in MANUAL_PROOFS:
            fields['proof_reason_code'] = detail
        if isinstance(sqlstate, str) and re.fullmatch(r'[0-9A-Z]{5}', sqlstate):
            fields['sqlstate'] = sqlstate
        logging.getLogger(__name__).error('Startup reconciliation failed stage=%s type=%s', stage, fields['error_type'], extra=fields)
        await self._require_recovery_async('Exchange reconciliation did not complete; new risk remains blocked.',
                                           runtime_reason=stage, task_state='failed', startup_evidence=evidence, retry=False)

    @trace_runtime('startup.reconcile')
    async def reconcile(self, core, *, before_admission=None):
        """Reuse connector read APIs and tracker events before adding strategy to clock."""
        from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative
        from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange

        handoff_outflow, self._handoff_spot_outflow = self._handoff_spot_outflow, None
        self.connectors = core.connector_manager.connectors
        self.allow_new_orders = False
        self._drain_mm_drawdown_checkpoint = None
        start_version, start_config = self.version, self.config_file_path
        try:
            row = await self._read_owner_async()
            halted = bool((row["recovery_state"] or {}).get("halt"))
            checkpoint = (row["recovery_state"] or {}).get("strategy_checkpoints", {}).get(self.config_file_path, {})
            for name in ("_is_stop_triggered", "drawdown_exited_controllers"):
                if name in checkpoint and hasattr(core.strategy, name):
                    setattr(core.strategy, name, checkpoint[name])
            if "max_global_pnl" in checkpoint and hasattr(core.strategy, "max_global_pnl"):
                core.strategy.max_global_pnl = Decimal(checkpoint["max_global_pnl"])
            if "max_pnl_by_controller" in checkpoint and hasattr(core.strategy, "max_pnl_by_controller"):
                core.strategy.max_pnl_by_controller = {key: Decimal(value) for key, value in checkpoint["max_pnl_by_controller"].items()}
            scope = getattr(getattr(core.strategy, "config", None), "mm_drawdown_scope", None)
            if isinstance(scope, dict) and scope:
                await self.bind_mm_drawdown(core.strategy, row)
        except BaseException:
            self.reconciling = False
            raise

        may_have_exchange_effects = False
        position_proofs = {}
        managed = row.get('config_type') == 'mm-session'
        automatic_bootstrap = (self.automatic_recovery.status['phase'] == 'bootstrapping_recovery'
                               or self.automatic_recovery.isolated)
        stage = 'startup_connector_readiness_failed'

        async def retry_startup_read(operation, *args, proof=False, venue=True, storage=False, retries=None):
            while True:
                try:
                    return await operation(*args)
                except (PoolTimeout, DBAPIError, OSError, ClientError) as error:
                    storage_busy = isinstance(error, (PoolTimeout, DBAPIError))
                    if isinstance(error, PoolTimeout):
                        retryable = storage or automatic_bootstrap
                    elif storage_busy:
                        retryable = storage and retryable_postgres_error(error)
                    else:
                        retryable = venue and (retryable_order_read_error(error) or automatic_bootstrap and proof and transient_read(error))
                    if not retryable or retries == 0:
                        raise
                    if retries is not None:
                        retries -= 1
                    await self._read_owner_async(identity_only=True)
                    core.trade_fill_db.assert_persistence_healthy()
                    delay = max(.25 if storage_busy else 1, retry_after(error))
                    if automatic_bootstrap:
                        await self.automatic_recovery.note_bootstrap_wait(error, delay)
                await asyncio.sleep(delay)

        async def prove_open_orders():
            nonlocal stage

            # Query the dedicated account's complete open-order set. Unknown client
            # IDs require reconciliation; never cancel another writer's orders blindly.
            known = {identity: (connector, order) for connector in self.connectors.values()
                     for identity, order in connector.in_flight_orders.items()}
            connectors = tuple(self.connectors.values())

            async def read_open_orders(connector):
                orders = await self._open_orders(connector)
                return orders, time.monotonic()

            stage = 'startup_open_orders_failed'
            snapshots = await gather_venue_proof_reads(*(retry_startup_read(read_open_orders, connector)
                                                         for connector in connectors))
            read_visibility = partial(retry_startup_read, retries=5 if managed else 2)
            read_visibility_storage = partial(read_visibility, asyncio.to_thread, storage=True, venue=False)
            refresh = False
            for connector, (open_orders, observed_at) in zip(connectors, snapshots):
                if refresh or time.monotonic() - observed_at >= OPEN_ORDER_PAGE_TIMEOUT_SECONDS:
                    # A prolonged sibling retry or a wait for cancel visibility
                    # can make the earlier account-wide snapshot stale.
                    open_orders = await retry_startup_read(self._open_orders, connector)
                waited = await reconcile_open_order_visibility(
                    self, core.trade_fill_db, connector, open_orders, known, read=read_visibility,
                    read_storage=read_visibility_storage, managed=managed)
                refresh = refresh or waited

        async def perform():
            nonlocal may_have_exchange_effects, stage
            for connector in self.connectors.values():
                restored = [order for order in connector.in_flight_orders.values()
                            if not (self.automatic_recovery.isolated
                                    and order.client_order_id in self.automatic_recovery.quarantined)]
                stage = 'startup_order_readback_failed'
                await retry_startup_read(self._refresh_orders, connector, restored, proof=True)
                if any(order.is_open for order in restored):
                    # Once a cancellation may have reached the exchange, an
                    # interrupted reconciliation still requires recovery.
                    may_have_exchange_effects = True
                    stage = 'startup_cancel_failed'
                    if self.automatic_recovery.isolated:
                        for order in restored:
                            if order.is_open:
                                connector.cancel(order.trading_pair, order.client_order_id)
                    else:
                        await connector.cancel_all(5)
                    stage = 'startup_terminal_proof_failed'
                    while any(order.is_open for order in restored):
                        await self._read_owner_async(identity_only=True)
                        # Retry readback in place so a failed GET never replays
                        # the cancellation batch while terminal evidence settles.
                        await retry_startup_read(self._refresh_orders, connector,
                                                 [order for order in restored if order.is_open], proof=True)
                        if any(order.is_open for order in restored):
                            await asyncio.sleep(0.1)
                if hasattr(connector, "_update_positions") and not isinstance(connector, OkxPerpetualDerivative):
                    stage = 'startup_position_proof_failed'
                    await retry_startup_read(connector._update_positions)
            if automatic_bootstrap:
                stage = 'startup_project_fills_failed'
                await retry_startup_read(self.automatic_recovery.project, core, proof=True)
            stage = 'startup_position_proof_failed'
            for connector in self.connectors.values():
                if isinstance(connector, OkxPerpetualDerivative):
                    position_proofs[connector] = await retry_startup_read(connector.reconcile_position_snapshot)
                if hasattr(connector, '_update_positions'):
                    self._verify_positions(core, connector, publish_initial=connector not in position_proofs)
            stage = 'startup_checkpoint_verification_failed'
            core.trade_fill_db.assert_persistence_healthy()
            # Start a fresh read after the cancellation and projection work.
            await self._wait_owner_read()
            authority = await self._read_owner_async(include_pending=True)
            self._check_intents(core.markets_recorder, pending=authority['pending_intents'])
            return authority

        async def prove_and_reconcile():
            await prove_open_orders()
            return await perform()

        try:
            # Native connector tasks reconnect in the background. Waiting for
            # readiness grants no send authority and attempts no cancellation;
            # it must not consume the deadline for exchange reconciliation.
            # Stop/Switch still cancels this task and ownership is rechecked.
            while not all(connector.ready for connector in self.connectors.values()):
                await self._read_owner_async(identity_only=True)
                await asyncio.sleep(.1)
            if automatic_bootstrap:
                # Each venue request/work unit is bounded. Unknown outcomes may
                # outlast startup's ordinary drain deadline without inventing a
                # terminal order or requiring a process restart.
                stage = 'startup_restore_orders_failed'
                await retry_startup_read(self.automatic_recovery.restore, core, venue=False)
                if self.automatic_recovery.isolated:
                    self.automatic_recovery.attach_quarantined_entries(core)
                final_row = await prove_and_reconcile()
            elif managed:
                # This phase only reads. Keep order admission closed while the
                # pending view catches up, with a fresh budget for any later cancels.
                async with asyncio.timeout(STARTUP_OPEN_ORDER_PROOF_SECONDS):
                    await prove_open_orders()
                final_row = await asyncio.wait_for(perform(), timeout=30)
            else:
                final_row = await asyncio.wait_for(prove_and_reconcile(), timeout=30)
        except asyncio.CancelledError:
            # Stop/Switch may interrupt readiness or GET-only initialization.
            # No send authority has been granted and no exchange mutation was
            # attempted. Preserve prior HALT/intents, but do not invent a new
            # unresolved-effect HALT for a cleanly cancelled read.
            if may_have_exchange_effects and not automatic_bootstrap:
                await self._require_recovery_async("Exchange reconciliation did not complete; new risk remains blocked.", retry=False)
            raise
        except BaseException as error:
            await self._halt_startup_reconciliation(stage, error)
            raise
        finally:
            self.reconciling = False
        if halted or getattr(core.strategy, "_is_stop_triggered", False):
            raise SubmissionBlocked("Reconciliation ran, but prior unresolved effects still require operator recovery.")
        final_state = final_row["recovery_state"] or {}
        if final_state.get("halt") or final_state.get("pending_mutations"):
            raise SubmissionBlocked("Reconciliation has unresolved durable effects.")
        from hummingbot.core.spot_outflow import SpotOutflowPolicy, checkpoint_buy_limit_enabled
        policy = getattr(getattr(core.strategy, "config", None), "mm_spot_outflow_policy", None)
        if isinstance(policy, SpotOutflowPolicy):
            from hummingbot.core.spot_outflow_guard import SpotOutflowGuard
            policy = policy.model_dump(mode="json")
            reuse_outflow = (handoff_outflow is not None and handoff_outflow is self.spot_outflow
                             and not automatic_bootstrap and getattr(core, 'retained_market_data_provider', None) is not None
                             and handoff_outflow.can_reuse_for_handoff(policy, final_row))
            # Controllers may still finish account setup while a large window
            # is reconstructed. Keep setup permission without admitting orders.
            self.reconciling = True
            try:
                if reuse_outflow:
                    self.spot_outflow.reset_buy_preview()
                    await self.spot_outflow.advance(int(final_row['database_now'] * 1000))
                else:
                    self.spot_outflow = SpotOutflowGuard(
                        self, policy, on_terminal_pending=self._on_outflow_terminal_pending,
                        pacing_slices=self._spot_buy_pacing_slices)
                    await self.spot_outflow.initialize()
                policies = getattr(core.strategy.config, "mm_bootstrap_policies", None)
                if policies:
                    from hummingbot.core.listing_bootstrap import ListingBootstrapGuard
                    if not checkpoint_buy_limit_enabled(final_state.get("spot_outflow") or {}):
                        raise SubmissionBlocked("Listing bootstrap requires a Spot BUY limit")
                    self.listing_bootstrap = ListingBootstrapGuard(
                        self, {key: value.model_dump() for key, value in policies.items()}, core.strategy.controllers)
                    await self.listing_bootstrap.bind_if_ready()
                elif final_state.get("listing_bootstrap"):
                    await self._require_recovery_async("bootstrap_policy_unavailable", retry=False)
                    raise SubmissionBlocked("Armed listing_bootstrap requires its original policy")
            finally:
                self.reconciling = False
            await self._wait_owner_read()
            final_row = await self._read_owner_async()
            final_state = final_row["recovery_state"] or {}
            if final_state.get("halt"):
                raise SubmissionBlocked("spot_outflow binding requires recovery before new orders")
        elif final_state.get("spot_outflow"):
            await self._require_recovery_async("spot_outflow_policy_unavailable", retry=False)
            raise SubmissionBlocked("Armed spot_outflow requires its original managed policy")
        controllers = getattr(core.strategy, 'controllers', {})
        if (any(getattr(getattr(controller.config, 'spread_policy', None), 'volatility', None) is not None
                and controller.config.spread_policy.volatility.defense is not None for controller in controllers.values())
                or (final_state.get('volatility_defense') or {}).get('pauses')):
            from hummingbot.core.volatility_defense import VolatilityCheckpoints
            self.volatility_checkpoints = VolatilityCheckpoints(self, controllers)
            await self.volatility_checkpoints.attach(final_row)
        else:
            self.volatility_checkpoints = None
        if self.automatic_recovery.status['phase'] == 'settled_stopped' and not self.automatic_recovery.isolated:
            # A separate explicit Start has just refreshed/cancelled restored
            # orders and verified durable intents and current risk. Retire the
            # previous session's resume scope only after its proof task drains.
            await self.automatic_recovery.close()
            from hummingbot.core.automatic_recovery import AutomaticOrderRecovery
            self.automatic_recovery = AutomaticOrderRecovery(self)
        if before_admission is not None:
            await before_admission()
        if managed or automatic_bootstrap:
            saved = await self._publish_startup_checkpoint(core, start_version, start_config, managed, automatic_bootstrap)
            if (saved is False or self.shutdown_requested or self.stopping()
                    or (self.version, self.config_file_path) != (start_version, start_config)):
                raise asyncio.CancelledError()
            if saved.get('phase') == 'idle':
                self.automatic_recovery.accept_committed_idle(saved)
            else:
                self.automatic_recovery.status.update(saved)
        try:
            async with asyncio.timeout(30):
                spot = self.connectors.get('okx')
                if isinstance(spot, OkxExchange) and not position_proofs:
                    # A Spot connector has no private SWAP feed. The signed
                    # account read must follow the startup/checkpoint waits.
                    await retry_startup_read(self._verify_retained_swap_positions, core.markets_recorder, spot)
                    self.require_owner_connection()
                for connector, proof in position_proofs.items():
                    if not connector.position_snapshot_is_current(proof):
                        position_proofs[connector] = await retry_startup_read(connector.reconcile_position_snapshot)
                        self.require_owner_connection()
            # Nothing below this comparison can yield before admission opens.
            for connector, proof in position_proofs.items():
                if not connector.position_snapshot_is_current(proof):
                    raise SubmissionBlocked('OKX perpetual position evidence changed during startup.')
                self._verify_positions(core, connector)
        except Exception as error:
            await self._halt_startup_reconciliation('startup_position_proof_failed', error)
            raise
        if (self.shutdown_requested or self.stopping() or (self.version, self.config_file_path) != (start_version, start_config)):
            raise asyncio.CancelledError()
        if automatic_bootstrap:
            self.automatic_recovery.bootstrap_orders.clear()
            self.automatic_recovery.resume_scope = None
        self.allow_new_orders = not self.has_pending_halt

    async def _publish_startup_checkpoint(self, core, version, config_path, managed, automatic_bootstrap):
        from hummingbot.core.entry_fill_guard import EntryFillEvidence, retain_entry_fill

        status = dict(self.automatic_recovery.status)
        spot_fills = {}
        if automatic_bootstrap and self.automatic_recovery.isolated:
            status.update(phase='reconciling', reason_code='order_outcome_unknown',
                          operator_required=time.time() - status.get('started_at', time.time()) >= 300)
        elif automatic_bootstrap or status['phase'] == 'idle':
            status = self.automatic_recovery.idle_status(status.get('cold_recovery_supported', False))

        def publish(connection, row, state):
            if (row['control_version'], row['config_file_path'], row['desired_state']) != (version, config_path, 'running'):
                return False, False
            if state.get('halt') or state.get('pending_mutations'):
                raise SubmissionBlocked('Reconciliation has unresolved durable effects.')
            if managed:
                status['cold_recovery_supported'] = core.markets_recorder.checkpoint_for_startup(
                    connection, self, spot_fills=spot_fills)
            if automatic_bootstrap:
                state.pop('shutdown_incomplete', None)
            state['automatic_recovery'] = status
            return True, status

        while not self.shutdown_requested and not self.stopping():
            saved = await self._retry_recovery_write(publish)
            if saved is not None:
                # Restore only on the event loop after commit. A same-ms
                # signed read must start after this process has seen the hold.
                spot = self.connectors.get('okx')
                if saved and spot is not None and spot_fills:
                    received = time.monotonic_ns()
                    for pair, sides in spot_fills.items():
                        for side, stamp in sides.items():
                            retain_entry_fill(spot, pair, TradeType[side], EntryFillEvidence(stamp, received, None))
                return saved
            # A pool/row lock miss precedes every write. Keep waiting while the
            # observer owns this startup instead of latching an incident.
            core.trade_fill_db.assert_persistence_healthy()
        return False

    def fill_committed(self, row):
        if row.get('late_held_fill'):
            self.require_recovery('A new fill arrived after its durable position transfer; financial reconciliation is required.')
        if self.spot_outflow is not None:
            try:
                self.spot_outflow.fill_committed(row)
            except (ValueError, TypeError, KeyError, ArithmeticError):
                self.spot_outflow.reason_code = "spot_outflow_fill_invalid"

    @staticmethod
    async def _refresh_cleanup_fills(connector, order, recorder, limiter):
        loop = asyncio.get_running_loop()
        remaining_read = 5
        # A restored tracker can remember an execution without its ledger row.
        # Only replay those receipts, and only from validated signed history.
        tracked = set(order.order_fills)
        missing = tracked - await recorder.cleanup_fill_ids(connector, order.client_order_id) if tracked else set()
        async with aclosing(connector._trade_update_pages(order, strict=True)) as pages:
            while True:
                async with limiter:
                    started = loop.time()
                    try:
                        page = await asyncio.wait_for(anext(pages), remaining_read)
                    except StopAsyncIteration:
                        return
                    remaining_read -= loop.time() - started
                # Commit each validated page before fetching the next one.
                # A later transport failure leaves these fills available to Retry.
                if not await connector._order_tracker.apply_trade_updates(order, page, missing_cleanup_receipts=missing):
                    raise IOError('Cleanup order changed during fill verification.')

    @staticmethod
    async def _refresh_orders(connector, orders, *, limiter=None, terminal_guard=None, local_rejection=None,
                              wait_for_local_rejection=None, cancellation=None, worker_limit=3, retry_deadline=None,
                              post_checkpoint=False):
        from hummingbot.connector.markets_recorder import MarketsRecorder
        from hummingbot.connector.okx_account_observations import venue_update_ms
        from hummingbot.connector.okx_account_poll import OKXAccountPolling
        from hummingbot.connector.okx_order_status import OKXOrderNotFoundError
        from hummingbot.connector.okx_order_terms import OrderTerms
        from hummingbot.core.okx_fill_proof import matches_empty_cancellation, order_evidence
        from hummingbot.core.spot_outflow import MAX_ORDER_FILLS

        # Failed maker attempts remain part of terminal checkpoint proof. Read
        # every order, but do not serialize their network latency across the
        # unchanged shutdown deadline. A fixed worker bound avoids one task per
        # historical attempt; connector throttling still controls both endpoints.
        pending = iter(orders)
        limiter = limiter if limiter is not None else asyncio.Semaphore(worker_limit)
        rejected = object()

        async def read_status(order):
            if local_rejection is not None and local_rejection(order):
                return rejected
            return await connector._request_order_status(order)

        def check_identity(order):
            if isinstance(connector, OKXAccountPolling):
                current = connector._order_tracker.fetch_updatable_order(order.client_order_id)
                if current is not None and current is not order:
                    raise IOError('Tracked order was replaced during reconciliation.')

        def empty_cancel(order):
            # Already-settled cancels can also be selected before the
            # checkpoint. Keep the live cancellation barrier and independent
            # proofs on both sides of the snapshot.
            if ((cancellation is None and not post_checkpoint)
                    or not isinstance(connector, OKXAccountPolling) or connector.name != 'okx'
                    or order.current_state != OrderState.CANCELED or not order.exchange_order_id
                    or getattr(order, '_managed_recovery_order', False) is not True
                    or order.executed_amount_base or order.executed_amount_quote or order.order_fills
                    or not connector._settled_cache_entry(order)):
                return None
            recorder = MarketsRecorder.service_recorder_for(connector)
            if recorder is None or recorder.cleanup_operation_id is not None:
                return None
            evidence = order_evidence(order)
            if evidence.matches_unfilled(order.exchange_order_id, OrderState.CANCELED):
                return evidence.latest
            return None

        async def first_fill_page(order):
            async with aclosing(connector._fill_pages_for_order(order, reconcile=True)) as pages:
                page = await anext(pages)
            check_identity(order)
            if page:
                # A late execution must veto an empty follow-up, even if
                # the status read fails or history regresses on retry.
                order_evidence(order).read_page(connector, order, page, limit=MAX_ORDER_FILLS)
            return not page

        async def refresh_empty_cancel(order, anchor):
            # Only a routine poll may join this proof. Each checkpoint
            # starts two fresh GETs within the existing shared limits.
            with connector.share_fill_read(order) as publish:
                status, empty = await gather_venue_proof_reads(
                    shutdown_order_read(read_status, order, deadline=retry_deadline, timeout=5, limiter=limiter),
                    shutdown_order_read(first_fill_page, order, deadline=retry_deadline, timeout=5, limiter=limiter))
                check_identity(order)
                raw = (status.misc_updates or {}).get('venue_order') if empty and status is not rejected else None
                if (isinstance(raw, dict) and status.new_state == OrderState.CANCELED and empty_cancel(order) is anchor
                        and status.client_order_id == order.client_order_id and status.exchange_order_id == anchor.exchange_id
                        and venue_update_ms(raw) == anchor.updated_ms
                        and matches_empty_cancellation(raw, OrderTerms.tracked(order, perpetual=False),
                                                       exchange_id=anchor.exchange_id, working_amount=order.amount)):
                    publish()
                    return status, True
                return status, False

        async def refresh_order(order):
            if local_rejection is not None and local_rejection(order):
                return None
            if terminal_guard is not None and await terminal_guard.refresh_canceled_order(
                    connector, order, retry_deadline=retry_deadline, limiter=limiter):
                return None  # Strong status/fills/status proof already applied native fills and terminal state.
            anchor = empty_cancel(order)
            proved_empty = False
            try:
                if anchor is None:
                    status = await shutdown_order_read(read_status, order, deadline=retry_deadline, timeout=5, limiter=limiter)
                else:
                    status, proved_empty = await refresh_empty_cancel(order, anchor)
            except OKXOrderNotFoundError as error:
                return error
            if status is rejected:
                return None  # Proven local rejection while waiting for the read slot.
            check_identity(order)
            if status.exchange_order_id:
                order.update_exchange_order_id(status.exchange_order_id)
            recorder = MarketsRecorder.service_recorder_for(connector)
            # Recorder and tracker work must not occupy a shared REST slot.
            if recorder is not None and recorder.cleanup_operation_id is not None:
                await BotOwnership._refresh_cleanup_fills(connector, order, recorder, limiter)
                check_identity(order)
                await connector._order_tracker.process_order_update(status, cleanup_history_checked=True)
                return None
            read_fills = connector._all_trade_updates_for_order
            if isinstance(connector, OKXAccountPolling):
                read_fills = partial(read_fills, reconcile=True)
            if proved_empty:
                fills = []
            else:
                fills = await shutdown_order_read(read_fills, order, deadline=retry_deadline, timeout=5, limiter=limiter)
                if anchor is not None:
                    order_evidence(order).require_coverage({trade.trade_id: trade for trade in fills})
            check_identity(order)
            recorder = MarketsRecorder.service_recorder_for(connector)
            if recorder is not None:
                if fills and not await connector._order_tracker.apply_trade_updates(order, fills):
                    raise IOError('Order fill evidence is incomplete.')
            else:
                for fill in fills:
                    connector._order_tracker.process_trade_update(fill)
            # Apply fills before terminal state for each individual order.
            check_identity(order)
            await connector._order_tracker.process_order_update(status)
            if (retry_deadline is None and recorder is not None and order.is_open
                    and status.new_state in (OrderState.CANCELED, OrderState.FILLED)):
                # Startup retries this read as a unit. Shutdown already loops
                # over open orders within its deadline, so a proof still in
                # flight on the private stream must not abort that drain.
                raise TimeoutError('OKX terminal fill evidence is incomplete.')
            return None

        async def refresh(next_ready):
            while True:
                order = await next_ready() if next_ready is not None else next(pending, None)
                if order is None:
                    return
                if next_ready is None and cancellation is not None and (order.is_open or not order.exchange_order_id):
                    # Live or unacknowledged orders still need the cancel
                    # barrier. A waiter must not consume a shared read slot.
                    await asyncio.shield(cancellation)
                not_found = await refresh_order(order)
                if not_found is None:
                    continue
                # The send gate may have rejected this order while the venue read
                # was in flight. Wait for durable no-send evidence without a REST slot.
                if local_rejection is not None and local_rejection(order):
                    continue
                if wait_for_local_rejection is not None and await wait_for_local_rejection(order):
                    continue
                raise not_found

        # Only the cancel barrier entails an extra urgent poll on each ACK.
        # Keep both mandatory venue proofs independent of the background loop.
        scope = (connector.shutdown_status_reads(orders, cancellation)
                 if cancellation is not None and isinstance(connector, OKXAccountPolling) else nullcontext())
        with scope as next_ready:
            workers = [asyncio.create_task(refresh(next_ready)) for _ in range(min(worker_limit, len(orders)))]
            try:
                await asyncio.gather(*workers)
            finally:
                # A failed/cancelled read cannot leave sibling network requests
                # mutating the tracker after the checkpoint caller has returned.
                for worker in workers:
                    worker.cancel()
                await asyncio.gather(*workers, return_exceptions=True)

    @staticmethod
    async def _open_orders(connector, max_pages=100):
        from hummingbot.connector.exchange.okx.okx_constants import OKX_OPEN_ORDERS_PATH
        from hummingbot.connector.okx_order_status import OKX_RATE_LIMIT_CODE, OKXRateLimitError

        # OKX documents cursor pagination by ordId and a maximum page size of 100:
        # https://www.okx.com/docs-v5/en/#order-book-trading-trade-get-order-list
        result, after = [], None
        for _ in range(max_pages):
            params = {"limit": "100"}
            if after is not None:
                params["after"] = str(after)
            response = await asyncio.wait_for(connector._api_get(path_url=OKX_OPEN_ORDERS_PATH, params=params,
                                                                 is_auth_required=True), timeout=OPEN_ORDER_PAGE_TIMEOUT_SECONDS)
            code = str(response.get("code")) if isinstance(response, dict) else None
            if code == OKX_RATE_LIMIT_CODE:
                raise OKXRateLimitError("OKX rate limited the open-order reconciliation request.")
            if (code != "0" or not isinstance(response.get("data"), list)
                    or any(not isinstance(row, dict) for row in response["data"])):
                raise SubmissionBlocked("Open-order reconciliation response is invalid.")
            page = response["data"]
            if len(page) > 100:
                raise SubmissionBlocked("Open-order pagination exceeded the requested page size.")
            if after is not None or len(page) == 100:
                ids = set()
                for row in page:
                    order_id = row.get("ordId") if isinstance(row, dict) else None
                    if not isinstance(order_id, str) or not order_id.isascii() or not order_id.isdecimal():
                        raise SubmissionBlocked("Open-order pagination returned an invalid order ID.")
                    native_id = int(order_id)
                    if native_id <= 0 or native_id in ids or (after is not None and native_id >= after):
                        raise SubmissionBlocked("Open-order pagination did not progress.")
                    ids.add(native_id)
            result.extend(page)
            if len(page) < 100:
                return result
            after = min(ids)
        raise SubmissionBlocked("Open-order reconciliation exceeded its bounded page count.")

    @staticmethod
    async def _verify_retained_swap_positions(recorder, spot):
        rows, cancelled = await recorder._drain_order_write(partial(recorder.get_all_positions, connector_name='okx_perpetual'))
        if cancelled is not None:
            raise cancelled
        expected = {}
        for row in rows:
            try:
                amount = Decimal(row.amount)
                checked_position_key('okx_perpetual', row.trading_pair, row.side, amount)
            except (ValueError, ArithmeticError, TypeError):
                raise SubmissionBlocked('Recorded OKX SWAP position holds are invalid.') from None
            if not amount:
                continue
            key = f'{row.trading_pair}-SWAP', 'long' if row.side == 'BUY' else 'short'
            expected[key] = expected.get(key, Decimal(0)) + amount
        await spot.reconcile_swap_exposure(expected)

    @staticmethod
    def _verify_positions(core, connector, *, publish_initial=True):
        from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative

        orchestrator = getattr(core.strategy, "executor_orchestrator", None)
        if getattr(orchestrator, 'initial_positions_by_controller', None):
            verification = orchestrator.position_verification(connector.name, publish=publish_initial)
        else:
            verification = nullcontext(orchestrator.positions_held.values() if orchestrator is not None else ())
        with verification as holdings:
            expected = {}
            for positions in holdings:
                for position in positions:
                    if position.connector_name != connector.name or not position.net_amount_base:
                        continue
                    side = "LONG" if position.net_amount_base > 0 else "SHORT"
                    key = (position.trading_pair, side)
                    expected[key] = expected.get(key, Decimal("0")) + abs(position.net_amount_base)
            actual = {}
            for position_key, position in connector.account_positions.items():
                amount = Decimal(position.amount)
                if isinstance(connector, OkxPerpetualDerivative):
                    observation = connector.position_observations.get(position_key)
                    if not cross_hold_compatible(amount, (observation or {}).get('margin_mode')):
                        raise SubmissionBlocked("Restored OKX positions require verified cross margin.")
                if amount:
                    side = position.position_side.name
                    if side not in ("LONG", "SHORT"):
                        side = "LONG" if amount > 0 else "SHORT"
                    key = (position.trading_pair, side)
                    actual[key] = actual.get(key, Decimal("0")) + abs(amount)
            if actual != expected:
                raise SubmissionBlocked("Exchange positions do not match restored position holds/configured initial positions.")

    def release(self):
        """Caller must stop all order-producing tasks before releasing the session."""
        self.allow_new_orders = False
        if self._owner_read_task is not None:
            raise SubmissionBlocked("Drain the physical ownership read before releasing its session.")
        if self._core_shutdown_lock.locked() or (self._core_shutdown_task is not None and not self._core_shutdown_task.done()):
            raise SubmissionBlocked("Drain runtime shutdown before releasing ownership.")
        if any(not task.done() for task in self.submission_tasks | self.terminal_tasks | set(self.transport_tasks)) or self.account_token:
            raise SubmissionBlocked("Stop all order-producing/transport tasks before releasing ownership.")
        if ((self.has_pending_risk or self._shutdown_risk_writer is not None) and self.connection is not None and not self.lost
                and not self.connection.closed and not self.connection.invalidated):
            raise SubmissionBlocked("Persist pending HALT or volatility pause and drain its writer before releasing ownership.")
        connection, self.connection = self.connection, None
        if connection is not None:
            if connection.closed or connection.invalidated:
                # A new physical connection cannot release the old session's
                # advisory lock. Teardown must not reconnect or mutate through it.
                connection.close()
                return
            try:
                connection.rollback()
                statement = update(BotState).where(
                    BotState.bot_id == self.store.bot_id, BotState.owner_uuid == self.owner_uuid,
                    BotState.owner_generation == self.generation).values(owner_uuid=None)
                connection.execute(statement)
                connection.execute(text("SELECT pg_advisory_unlock(:namespace, :key)"),
                                   {"namespace": OWNER_NAMESPACE, "key": OWNER_KEY})
                connection.commit()
            except Exception:
                connection.invalidate()
            finally:
                connection.close()

    @trace_runtime('shutdown.total')
    async def shutdown_core(self, core, timeout=SHUTDOWN_TIMEOUT_SECONDS, *, deadline=None, keep_market_data=False,
                            after_initial_checkpoint=None, after_executor_checkpoint=None) -> bool:
        """Retain ownership until tasks stop; preserve uncertainty before cleanup.

        False means the host must exit without returning ownership to standby while
        remaining tasks can act. The service host supplies the process hard deadline.
        """
        if self._core_shutdown_lock.locked() or (self._core_shutdown_task is not None and not self._core_shutdown_task.done()):
            return False
        # Only one caller may own the checkpoint callbacks and state transitions.
        async with self._core_shutdown_lock:
            self._handoff_spot_outflow = None
            self.allow_new_orders = False
            self.reconciling = False
            now = asyncio.get_running_loop().time()
            if deadline is None:
                deadline = now + timeout
            else:
                timeout = max(0, deadline - now)
            async with self.persist_shutdown_risk(deadline):
                stopped = await self._shutdown_core(core, timeout, deadline, keep_market_data,
                                                    after_initial_checkpoint, after_executor_checkpoint)
            if stopped and self.has_pending_risk:
                return await self.flush_shutdown_risk(deadline)
            return stopped

    def _core_shutdown_finished(self, task):
        if self._core_shutdown_task is task:
            self._core_shutdown_task = None
        if not task.cancelled():
            task.exception()

    async def _shutdown_core(self, core, timeout, deadline, keep_market_data,
                             after_initial_checkpoint, after_executor_checkpoint):
        strategy = core.strategy
        config_path = self.config_file_path
        scoped_recovery_enabled = self.scoped_recovery_enabled
        checkpoint = {}
        has_drawdown_scope = drawdown_bound = False
        if strategy is not None:
            if hasattr(strategy, '_is_stop_triggered'):
                from hummingbot.core.mm_drawdown import checkpoint_stop_triggered
                checkpoint['_is_stop_triggered'] = checkpoint_stop_triggered(strategy)
            if hasattr(strategy, 'drawdown_exited_controllers'):
                checkpoint['drawdown_exited_controllers'] = list(strategy.drawdown_exited_controllers)
            if hasattr(strategy, 'max_global_pnl'):
                checkpoint['max_global_pnl'] = str(strategy.max_global_pnl)
            if hasattr(strategy, 'max_pnl_by_controller'):
                checkpoint['max_pnl_by_controller'] = {key: str(value) for key, value in strategy.max_pnl_by_controller.items()}
            scope = getattr(getattr(strategy, 'config', None), 'mm_drawdown_scope', None)
            has_drawdown_scope = isinstance(scope, dict) and bool(scope)
            drawdown_bound = has_drawdown_scope and getattr(strategy, '_mm_drawdown_bound', False)
            if drawdown_bound:
                checkpoint.update(strategy.mm_drawdown_checkpoint())

        def begin_shutdown(connection, row, state, *, may_continue):
            from sqlalchemy.orm import Session

            from hummingbot.model.runtime_journal import can_bootstrap

            was_halted = bool(state.get("halt"))
            same_config = row['config_file_path'] == config_path
            retiring = bool(scoped_recovery_enabled and row['desired_state'] == 'stopped'
                            and (state.get('credential_operation') or {}).get('action') == 'credentials_disconnect')
            # Cleanup belongs to the attached runtime. A newer control version
            # may revoke trading, but it cannot make that cleanup obsolete.
            with Session(connection) as session:
                # Disconnect uses its own recorder config, with the retiring
                # receipt still bound to the original trading checkpoint.
                recoverable_shutdown = ((same_config or retiring) and not was_halted and not checkpoint.get('_is_stop_triggered')
                                        and not state.get('pending_mutations')
                                        and can_bootstrap(session, dict(row, recovery_state=state), retiring=retiring))
            state.update(halt=True, shutdown_incomplete=True)
            if recoverable_shutdown and not state.get('reason'):
                state['halt_kind'] = 'shutdown_pending'
            if config_path is not None:
                checkpoints = dict(state.get("strategy_checkpoints") or {})
                previous = dict(checkpoints.get(config_path) or {})
                stopped_since_snapshot = previous.get('_is_stop_triggered') and not checkpoint.get('_is_stop_triggered')
                if not (previous.get("mm_drawdown_policy") is not None
                        and has_drawdown_scope and not drawdown_bound) and not stopped_since_snapshot:
                    previous.update(checkpoint)
                checkpoints[config_path] = previous
                state["strategy_checkpoints"] = checkpoints
            retain_data = may_continue and same_config and row['desired_state'] == 'running' and not was_halted
            return True, (was_halted, recoverable_shutdown, retiring, retain_data)

        begun, late_halt, cancelled = await self._write_shutdown_recovery(begin_shutdown, deadline, stage='initial')
        if cancelled is not None:
            raise cancelled
        if begun is None:
            return False
        if after_initial_checkpoint is not None:
            if not await after_initial_checkpoint(deadline) or asyncio.get_running_loop().time() >= deadline:
                return False
            self.require_owner_connection()
            if self.has_pending_halt:
                # A last native fill can require operator review while draining.
                if not await self.flush_shutdown_risk(deadline):
                    return False
                late_halt = True
            elif not begun[0] and not late_halt:
                # The outflow task can also persist its pending HALT as it exits.
                try:
                    async with asyncio.timeout_at(deadline):
                        recovery = (await self.observe_shutdown_state())['recovery_state'] or {}
                except TimeoutError:
                    return False
                late_halt = recovery.get('halt_kind') == 'manual' or bool(recovery.get('reason'))
            if asyncio.get_running_loop().time() >= deadline:
                return False
        was_halted, recoverable_shutdown, retiring, retain_data = begun
        was_halted = was_halted or late_halt
        recoverable_shutdown = recoverable_shutdown and not late_halt
        keep_market_data = keep_market_data and retain_data and not was_halted and not self.shutdown_requested and not self.stopping()
        deferred = set()
        if recoverable_shutdown:
            try:
                async with asyncio.timeout_at(deadline):
                    deferred = await self.automatic_recovery.defer_shutdown(core, retiring=retiring)
            except TimeoutError:
                return False  # The initial shutdown fence still owns the unresolved work.
        # A cancel acknowledgment alone is not terminal. Read back known orders
        # while connectors/recorder still run, before returning ownership.
        tracked = [(connector, list(connector.in_flight_orders.values())) for connector in self.connectors.values()]
        # V2's terminal-first checkpoint covers live PositionExecutors. Retain
        # the final change guard for older holds and unsupported executors.
        held_snapshot = hasattr(strategy, "executor_orchestrator")
        execution_before_stop = {order.client_order_id: order.executed_amount_base
                                 for _, orders in tracked for order in orders}

        def local_rejection(order):
            return order.is_done and has_rejection_proof(self, order)

        async def wait_for_local_rejection(order):
            if order.exchange_order_id or order.client_order_id in self.sent_intents:
                return False
            task = self._submission_order_tasks.get(id(order))
            if task is not None and not task.done():
                # The outer shutdown deadline bounds this read. Cancelling
                # its waiter must not also cancel an in-flight submit.
                await asyncio.wait({task})
            return local_rejection(order)

        proof_workers = (PROFILE_HANDOFF_ORDER_PROOF_CONCURRENCY if keep_market_data
                         else SHUTDOWN_ORDER_PROOF_CONCURRENCY)

        async def read_terminal_orders(cancellation=None):
            # Share the shutdown budget across connectors. Both checkpoint
            # phases read every tracked order afresh; venue throttling is unchanged.
            limiter = asyncio.Semaphore(proof_workers)

            async def refresh_connector(connector, orders):
                remote_orders = []
                for order in orders:
                    if order.client_order_id in deferred:
                        continue  # Durable quarantined intent survives shutdown; no terminal claim.
                    # A create can be rejected by our final send gate while
                    # shutdown is already awaiting earlier cancels. Such a
                    # failed, never-transported order cannot exist remotely;
                    # asking OKX for it yields an empty not-found response.
                    # Sent/uncertain failures still require exchange readback.
                    if local_rejection(order):
                        continue
                    remote_orders.append(order)
                if remote_orders:
                    if cancellation is not None:
                        remote_orders.sort(key=lambda order: order.is_open or not order.exchange_order_id)
                    await self._refresh_orders(connector, remote_orders, limiter=limiter,
                                               terminal_guard=self.spot_outflow, local_rejection=local_rejection,
                                               wait_for_local_rejection=wait_for_local_rejection, cancellation=cancellation,
                                               worker_limit=proof_workers, retry_deadline=deadline,
                                               post_checkpoint=held_snapshot and keep_market_data and cancellation is None)
                if cancellation is not None:
                    await asyncio.shield(cancellation)
                while any(order.is_open and order.client_order_id not in deferred for order in orders):
                    await self._read_owner_async(identity_only=True)
                    await asyncio.sleep(0.1)
                    await self._refresh_orders(connector, [order for order in orders
                                                           if order.is_open and order.client_order_id not in deferred],
                                               limiter=limiter, local_rejection=local_rejection,
                                               wait_for_local_rejection=wait_for_local_rejection,
                                               worker_limit=proof_workers, retry_deadline=deadline)

            refreshes = [asyncio.create_task(refresh_connector(connector, orders)) for connector, orders in tracked]
            if cancellation is not None:
                refreshes.append(cancellation)
            try:
                await asyncio.gather(*refreshes)
            finally:
                # No sibling may keep mutating the tracker after proof failure
                # or cancellation; each reader also drains its bounded workers.
                for task in refreshes:
                    task.cancel()
                await asyncio.gather(*refreshes, return_exceptions=True)
            core.trade_fill_db.assert_persistence_healthy()
            if self.spot_outflow is not None:
                await self.spot_outflow.reconcile_terminal(all_orders=True, deferred=deferred, retry_deadline=deadline)

        def changed_orders():
            return {order.client_order_id for _, orders in tracked for order in orders
                    if order.client_order_id not in deferred
                    and order.executed_amount_base != execution_before_stop[order.client_order_id]}

        async def reject_checkpoint_change():
            await self._require_recovery_async(
                "A fill arrived during position checkpoint cleanup; operator reconciliation is required.", retry=False)
            raise SubmissionBlocked("Position checkpoint changed during shutdown.")

        @trace_runtime('shutdown.proof_before')
        async def before_position_checkpoint(checkpoint_orders):
            from hummingbot.connector.client_order_tracker import ClientOrderTracker

            # The orchestrator has stopped its PositionExecutor control loops,
            # retaining live order objects but taking no held-position snapshot.
            # An order may have left connector.in_flight_orders while controllers
            # were draining; its retained reference still needs terminal readback.
            by_connector = {id(connector): orders for connector, orders in tracked}
            for order_id, (name, order) in checkpoint_orders.items():
                connector = self.connectors.get(name)
                orders = by_connector.get(id(connector))
                if orders is None or order.client_order_id != order_id:
                    raise SubmissionBlocked('Position checkpoint order identity is unavailable.')
                if any(existing.client_order_id == order_id and existing is not order for existing in orders):
                    raise SubmissionBlocked('Position checkpoint order reference does not match the connector.')
                if all(existing is not order for existing in orders):
                    orders.append(order)
                    execution_before_stop.setdefault(order_id, order.executed_amount_base)
                tracker = connector._order_tracker
                if isinstance(tracker, ClientOrderTracker) and not local_rejection(order):
                    tracker.restore_terminal_checkpoint_order(order)
            # Read already terminal orders while the venue cancels live orders.
            # The full proof still joins cancellation before any snapshot.
            await read_terminal_orders(asyncio.create_task(core.cancel_outstanding_orders()))
            if not changed_orders() <= checkpoint_orders.keys():
                await reject_checkpoint_change()  # An older/already-processed hold is not repairable here.
            proof = {order.client_order_id: order.to_json() for _, orders in tracked for order in orders
                     if order.client_order_id in checkpoint_orders}
            execution_before_stop.update({order.client_order_id: order.executed_amount_base
                                          for _, orders in tracked for order in orders})
            return proof

        @trace_runtime('shutdown.proof_after')
        async def confirm_cancellations():
            await read_terminal_orders()
            if held_snapshot and changed_orders():
                # A change after terminal proof/snapshot is still uncertainty.
                # Unsupported executor types also retain their original guard.
                await reject_checkpoint_change()

        core.before_position_checkpoint = before_position_checkpoint if held_snapshot else None
        core.after_order_cancellation = confirm_cancellations
        core.KILL_TIMEOUT = min(core.KILL_TIMEOUT, max(0.1, timeout / 3))
        market_data = {'keep_market_data': True} if keep_market_data else {}
        if keep_market_data and after_executor_checkpoint is not None:
            market_data['after_executor_checkpoint'] = after_executor_checkpoint
        shutdown = self._core_shutdown_task = asyncio.create_task(
            core.shutdown(keep_positions=True, shutdown_timeout=timeout / 3, **market_data))
        shutdown.add_done_callback(self._core_shutdown_finished)
        loop = asyncio.get_running_loop()
        try:
            _, pending = await asyncio.wait({shutdown}, timeout=max(0, deadline - loop.time()))
        except asyncio.CancelledError:
            if not shutdown.done() and not shutdown.cancelling():
                shutdown.cancel()
            # Drain cooperative cleanup without giving back the owner fence or
            # exceeding the shared process deadline when a dependency stalls.
            while not shutdown.done() and loop.time() < deadline:
                try:
                    await asyncio.wait({shutdown}, timeout=max(0, deadline - loop.time()))
                except asyncio.CancelledError:
                    continue
            raise
        if pending:
            stages = active_shutdown_stages()
            if not shutdown.cancelling():
                shutdown.cancel()
            logging.getLogger(__name__).error(
                "Runtime shutdown exceeded deadline timeout_s=%.3f tracked_orders=%d stages=%s; ownership and recovery fence retained.",
                timeout, sum(len(orders) for _, orders in tracked), stages,
                extra={"event": "runtime_shutdown_timeout", "reason_code": "runtime_shutdown_timeout",
                       "tracked_order_count": sum(len(orders) for _, orders in tracked), "timeout_seconds": timeout,
                       "shutdown_stages": stages})
            return False
        if not shutdown.result():
            return False
        # Stop queued/in-flight create tasks as well as the clock/controllers. Their
        # cancellation handler resolves proven-unsent intents, keeping sent ones pending.
        requests = {task for task in self.submission_tasks | self.terminal_tasks | set(self.transport_tasks) if not task.done()}
        for task in requests:
            task.cancel()
        if requests:
            _, pending = await asyncio.wait(requests, timeout=max(0, deadline - asyncio.get_running_loop().time()))
            if pending:
                return False
        unresolved = select(Order.id).where(Order.creation_pending.is_(True), Order.id.not_in(deferred)).exists()
        recovery_status = dict(self.automatic_recovery.status)
        previous_scope = self.automatic_recovery.resume_scope
        recovery_active = self.automatic_recovery.active
        volatility = self.volatility_checkpoints
        pending_pauses = volatility.pending_pauses() if volatility is not None else ()

        def finish(connection, row, state, *, may_continue):
            # Stop can advance the control version during cleanup. The owner
            # lock still fences this runtime; inspect the new intent in the
            # same transaction that closes its shutdown checkpoint.
            if (state.get('shutdown_incomplete') is not True or state.get('pending_mutations')
                    or connection.scalar(select(unresolved))):
                return False, False
            if pending_pauses:
                volatility.persist_pending_pauses(state, row['database_now'], pending_pauses)
            state.pop("shutdown_incomplete", None)
            state["runtime_active"] = False
            resumed = None
            clear_halt = not was_halted and not state.get('reason') and state.get('halt_kind') != 'manual'
            if clear_halt:
                state.pop("halt", None)
                state.pop('halt_diagnostic', None)
                if state.get('halt_kind') == 'shutdown_pending':
                    state.pop('halt_kind', None)
                if deferred:
                    # A profile rollover can replace the strategy without a new
                    # DB owner. Carry its proved recovery scope into startup too.
                    session = connection.scalar(select(BotState.mm_session).where(BotState.bot_id == self.store.bot_id)) or {}
                    generation = session.get('generation')
                    continuing = (may_continue and row['desired_state'] == 'running'
                                  and session.get('status') == 'preparing' and previous_scope is not None
                                  and session.get('id') == previous_scope[0]
                                  and type(generation) is int and type(previous_scope[1]) is int
                                  and generation > previous_scope[1])
                    resumed = dict(recovery_status, phase='bootstrapping_recovery' if continuing else 'settled_stopped',
                                   reason_code='uncertain_effects_retained')
                elif recovery_active or state.get('automatic_recovery'):
                    resumed = self.automatic_recovery.idle_status(recovery_status.get('cold_recovery_supported', False))
                if resumed is not None:
                    state['automatic_recovery'] = resumed
            reuse = clear_halt and row['desired_state'] == 'running'
            return True, (resumed, reuse)

        result, late_halt, cancelled = await self._write_shutdown_recovery(finish, deadline, stage='final')
        if result:
            if pending_pauses:
                volatility.pauses_committed(pending_pauses)
            self._drain_mm_drawdown_checkpoint = None
            resumed, reuse = result
            if resumed is not None:
                if resumed['phase'] == 'idle':
                    self.automatic_recovery.accept_committed_idle(resumed)
                else:
                    self.automatic_recovery.status.update(resumed)
            if reuse and not late_halt and keep_market_data and recoverable_shutdown and not deferred:
                self._handoff_spot_outflow = self.spot_outflow
        if cancelled is not None:
            raise cancelled
        return bool(result)
