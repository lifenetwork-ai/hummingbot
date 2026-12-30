"""Admin-reviewed recovery receipts and atomic, owner-fenced aggregate repair."""
import hashlib
import hmac
import json
import threading
import uuid
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timedelta

from sqlalchemy import (
    BigInteger,
    DateTime,
    cast,
    column,
    delete,
    exists,
    func,
    or_,
    select,
    text,
    tuple_,
    update,
    values,
)
from sqlalchemy.exc import DBAPIError, IntegrityError, TimeoutError as PoolTimeout

from hummingbot.core import drawdown_rearm
from hummingbot.core.admin_identity import Principal
from hummingbot.core.halt_diagnostics import halt_cause
from hummingbot.core.recovery import (
    MAX_FILLS,
    MAX_ORDERS,
    PROOF_TTL_SECONDS,
    RecoveryBlocked,
    decimal,
    fingerprint,
    recovery_blockers,
    supports_failed_start_order_review,
    supports_halted_order_review,
    uncertain_order_ids,
)
from hummingbot.core.recovery_pending_fills import fill_ids, pending_fill_bootstrap_status
from hummingbot.model.admin_access import AdminAccessStore
from hummingbot.model.admin_command import AdminCommand
from hummingbot.model.bot_state import BotState
from hummingbot.model.bot_state_store import ControlConflict
from hummingbot.model.exchange_credential import ExchangeCredential
from hummingbot.model.observed_state import control_heartbeat
from hummingbot.model.order import Order
from hummingbot.model.order_status import OrderStatus
from hummingbot.model.position import Position
from hummingbot.model.recovery_proof import RecoveryProofFill
from hummingbot.model.runtime_journal import RuntimeCheckpoint, record_spot_fill_time
from hummingbot.model.trade_fill import TradeFill

TECHNICAL_ACTIONS = ('recovery_check', 'recovery_reset')
ACTIONS = (*TECHNICAL_ACTIONS, *drawdown_rearm.ACTIONS)
CHECK_ACTIONS = ('recovery_check', drawdown_rearm.CHECK)


def _conflict(code):
    raise ControlConflict(code, code=code)


class RecoveryFinalReadFailed(RuntimeError):
    """Final verification failed before any financial write."""


class RecoveryStore:
    def __init__(self, store):
        self.state, self.engine, self.bot_id = store, store.engine, store.bot_id
        self.access = AdminAccessStore(self.engine, self.bot_id)
        self._ledger_cache = {}
        self._ledger_lock = threading.Lock()

    def prepare_ledger(self):
        from hummingbot.model import checkpoint_recovery, recovery_ranges
        return recovery_ranges.prepare(self.engine, checkpoint_recovery.LEDGER_MODELS, checkpoint_recovery.MIN_CACHE_PAGES)

    @contextmanager
    def _snapshot_connection(self):
        # xmin alone cannot order overlapping snapshots. Only lend the cache
        # to a fresh, private transaction starting after its previous user.
        # Concurrent readers and caller-owned transactions use a cold read.
        exclusive = self._ledger_lock.acquire(blocking=False)
        try:
            with self.engine.connect().execution_options(
                isolation_level='REPEATABLE READ', postgresql_readonly=True,
                recovery_ledger_cache=self._ledger_cache if exclusive else None,
            ) as db, db.begin():
                yield db
        finally:
            if exclusive:
                self._ledger_lock.release()

    def _state(self, connection, *, lock=False, eligible=None):
        statement = select(BotState).where(BotState.bot_id == self.bot_id)
        if eligible is not None:
            statement = statement.where(eligible)
        if lock:
            # PostgreSQL can evaluate a SELECT expression before FOR UPDATE finishes waiting.
            locked = statement.with_for_update().cte('locked_recovery_state').prefix_with('MATERIALIZED', dialect='postgresql')
            statement = select(locked)
        rows = connection.execute(statement.add_columns(func.clock_timestamp().label('database_now'))).mappings()
        row = rows.one() if eligible is None else rows.one_or_none()
        return control_heartbeat(connection, dict(row)) if row is not None else None

    def snapshot(self, connection=None, *, uncertain_ids=(), checked_snapshot=None):
        if connection is None:
            with self._snapshot_connection() as connection:
                return self.snapshot(connection, uncertain_ids=uncertain_ids, checked_snapshot=checked_snapshot)
        state = self._state(connection)
        from hummingbot.model.checkpoint_recovery import snapshot as checkpoint_snapshot
        positions = [dict(row) for row in connection.execute(select(Position).order_by(Position.id).limit(101)).mappings()]
        bindings = [dict(row) for row in connection.execute(select(
            ExchangeCredential.exchange, ExchangeCredential.connector, ExchangeCredential.environment,
            ExchangeCredential.account_id, ExchangeCredential.version, ExchangeCredential.state).where(
                ExchangeCredential.bot_id == self.bot_id).order_by(ExchangeCredential.exchange, ExchangeCredential.connector, ExchangeCredential.environment)).mappings()]
        if len(positions) <= 100:
            current = checkpoint_snapshot(connection, state, positions, bindings, uncertain_ids=uncertain_ids,
                                          checked_snapshot=checked_snapshot)
            if current is not None:
                return current
        if uncertain_ids:
            raise RecoveryBlocked('recovery_uncertain_order_scope')
        orders = [dict(row) for row in connection.execute(select(Order).order_by(Order.id).limit(MAX_ORDERS + 1)).mappings()]
        sides = defaultdict(set)
        for identity, status in connection.execute(select(OrderStatus.order_id, OrderStatus.status).where(
                OrderStatus.order_id.in_([row['id'] for row in orders]),
                OrderStatus.status.in_(('BuyOrderCreated', 'SellOrderCreated', 'BuyOrderCompleted', 'SellOrderCompleted'))).distinct()):
            sides[identity].add('BUY' if status.startswith('Buy') else 'SELL')
        for row in orders:
            row['side'] = next(iter(sides[row['id']])) if len(sides[row['id']]) == 1 else None
            row['side_ambiguous'] = len(sides[row['id']]) > 1
        fills = [dict(row) for row in connection.execute(select(TradeFill).order_by(
            TradeFill.timestamp, TradeFill.exchange_trade_id, TradeFill.order_id).limit(MAX_FILLS + 1)).mappings()]
        return dict(state=state, orders=orders, fills=fills, positions=positions, bindings=bindings,
                    pending_intents=bool(connection.scalar(select(exists().where(Order.creation_pending.is_(True))))),
                    truncated=len(orders) > MAX_ORDERS or len(fills) > MAX_FILLS or len(positions) > 100)

    def operation_snapshot(self, payload, connection=None, *, checked_snapshot=None):
        if connection is None:
            with self._snapshot_connection() as db:
                return self.operation_snapshot(payload, db, checked_snapshot=checked_snapshot)
        if payload.get('drawdown_rearm') is True:
            state = self._state(connection)
            if reasons := drawdown_rearm.blockers(state):
                raise RecoveryBlocked(reasons[0])
            snapshot = self.snapshot(connection, checked_snapshot=checked_snapshot)
            if snapshot.get('mode') != 'verified_checkpoint':
                raise RecoveryBlocked('drawdown_rearm_checkpoint_required')
            if snapshot.get('terminal_orders') or snapshot.get('pending_fill_transfers'):
                raise RecoveryBlocked('drawdown_rearm_unsettled')
            if change := drawdown_rearm.policy_change(snapshot['state'], payload):
                snapshot['drawdown_policy_change'] = change
            snapshot['drawdown_basis'] = self._drawdown_basis(connection, snapshot)
            return snapshot
        if checked_snapshot is None and (check_id := payload.get('check_id')):
            check = self.get(check_id, connection)
            if check and check['action'] == 'recovery_check' and check['status'] == 'succeeded':
                checked_snapshot = (check['result'].get('_private') or {}).get('checked_fill_coverage')
        identities = uncertain_order_ids(payload)
        return self.snapshot(connection, uncertain_ids=identities, checked_snapshot=checked_snapshot)

    @staticmethod
    def _drawdown_basis(connection, snapshot):
        from hummingbot.core.checkpoint_recovery import position_scope
        from hummingbot.core.startup_history import history_arithmetic
        from hummingbot.model.checkpoint_recovery import _recovery_read_budget
        from hummingbot.model.executors import Executors
        from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator
        from hummingbot.strategy_v2.models.base import RunnableStatus
        from hummingbot.strategy_v2.models.executors import CloseType

        checkpoint = snapshot['state']['recovery_state']['strategy_checkpoints'][drawdown_rearm.CONFIG]
        scope = checkpoint['mm_drawdown_policy']['scope']
        position_scope(snapshot)
        for row in snapshot['positions']:
            if decimal(row['amount']) and decimal(row['breakeven_price']) <= 0:
                raise RecoveryBlocked('recovery_position_scope_ambiguous')
        arithmetic = history_arithmetic()
        totals = dict.fromkeys(scope, decimal(0))
        rows = select(Executors.controller_id, Executors.status, Executors.close_type,
                      Executors.net_pnl_quote, Executors.filled_amount_quote).where(
                          Executors.controller_id.in_(scope),
                          or_(Executors.status != RunnableStatus.TERMINATED.value, Executors.net_pnl_quote != 0,
                              Executors.filled_amount_quote != 0))
        with _recovery_read_budget(connection), connection.execute(rows.execution_options(yield_per=4000)) as records:
            for row in records:
                if row.status != RunnableStatus.TERMINATED.value:
                    raise RecoveryBlocked('drawdown_rearm_unsettled')
                close_type, pnl, _ = ExecutorOrchestrator._executor_performance_values(row)
                if close_type != CloseType.POSITION_HOLD:
                    totals[row.controller_id] = arithmetic.add(totals[row.controller_id], pnl)
        return {identity: str(pnl.normalize()) for identity, pnl in totals.items()}

    def checkpoint_fill_rows(self, keys, watermark, *, pending_ids=()):
        from hummingbot.model.checkpoint_recovery import fill_identity
        from hummingbot.model.recovery_pending_fills import MAX_PENDING_FILLS
        from hummingbot.model.runtime_journal import RuntimeJournal
        if (not keys or len(keys) > 100 or type(watermark) is not int or watermark < 0
                or len(pending_ids) > MAX_PENDING_FILLS or any(type(i) is not int or i <= watermark for i in pending_ids)):
            raise ValueError('Invalid bounded fill proof')
        # Give PostgreSQL the page as a relation so it can join the requested
        # identities before reading the journal. Duplicate keys still match once.
        requested = values(column('market', TradeFill.market.type),
                           column('venue_order_id', Order.exchange_order_id.type),
                           column('trade_id', TradeFill.exchange_trade_id.type), name='requested_fills').data(
            list(dict.fromkeys(tuple(key) for key in keys)))
        fill_fields = ('market', 'exchange_trade_id', 'symbol', 'trade_type', 'position', 'timestamp',
                       'amount', 'price', 'trade_fee', 'trade_fee_in_quote')
        order_fields = ('id', 'exchange_order_id', 'creation_pending', 'order_type', 'price')
        columns = ([TradeFill.__table__.c[field].label('fill_' + field) for field in fill_fields]
                   + [Order.__table__.c[field].label('order_' + field) for field in order_fields]
                   + [RuntimeJournal.payload.label('journal'), RuntimeJournal.id.label('journal_id')])
        statement = (select(*columns).select_from(TradeFill).join(Order, Order.id == TradeFill.order_id)
                     .join(requested, tuple_(TradeFill.market, Order.exchange_order_id, TradeFill.exchange_trade_id)
                           == tuple_(requested.c.market, requested.c.venue_order_id, requested.c.trade_id))
                     .join(RuntimeJournal, fill_identity())
                     .where(RuntimeJournal.id > watermark,
                            or_(RuntimeJournal.applied.is_(True), RuntimeJournal.id.in_(pending_ids))))
        with self.engine.connect() as connection:
            rows = connection.execute(statement).mappings().all()
        return [dict(fill={field: row['fill_' + field] for field in fill_fields},
                     order={field: row['order_' + field] for field in order_fields},
                     journal=row['journal'], journal_id=row['journal_id']) for row in rows]

    @staticmethod
    def _lock_checkpoint_proof(connection, snapshot):
        if snapshot.get('mode') == 'verified_checkpoint':
            # Called on the recovery DB worker, while the old core is drained.
            # Readers remain available; no financial write can race final proof.
            from hummingbot.model.checkpoint_recovery import LEDGER_MODELS
            from hummingbot.model.runtime_journal import RuntimeCheckpoint
            models = (*LEDGER_MODELS, Position, RuntimeCheckpoint, ExchangeCredential)
            if snapshot.get('pending_fill_transfers') or 'drawdown_basis' in snapshot:
                from hummingbot.model.executors import Executors
                models += (Executors,)
            tables = ', '.join(connection.dialect.identifier_preparer.format_table(model.__table__)
                               for model in models)
            connection.execute(text('LOCK TABLE ' + tables + ' IN SHARE MODE'))

    def get(self, operation_id, connection=None):
        if connection is None:
            with self.engine.connect() as connection:
                return self.get(operation_id, connection)
        row = connection.execute(select(AdminCommand).where(AdminCommand.bot_id == self.bot_id,
                                                            AdminCommand.id == operation_id, AdminCommand.action.in_(ACTIONS))).mappings().first()
        return dict(row) if row else None

    def latest(self, *, uncertain_ids=(), drawdown=False, actor=None):
        identity = AdminCommand.payload['uncertain_order_id'].as_string()
        batch = AdminCommand.payload['uncertain_order_ids']
        if len(uncertain_ids) > 1:
            scope = batch == list(uncertain_ids)
        elif uncertain_ids:
            scope = identity == uncertain_ids[0]
        else:
            scope = identity.is_(None) & batch.as_string().is_(None)
        if actor is not None and (uncertain_ids or drawdown):
            scope &= AdminCommand.result['_private']['actor'] == asdict(actor)
        with self.engine.connect() as connection:
            row = connection.execute(select(AdminCommand).where(AdminCommand.bot_id == self.bot_id,
                                                                AdminCommand.action.in_(drawdown_rearm.ACTIONS if drawdown else TECHNICAL_ACTIONS),
                                                                scope).order_by(
                AdminCommand.created_at.desc(), AdminCommand.id.desc()).limit(1)).mappings().first()
            return dict(row) if row else None

    def supervised_continuation(self, session_id, version):
        """Resume only a recent supervisor Stop followed by its own exact receipts."""
        with self.engine.connect() as db:
            rows = db.execute(select(AdminCommand.id, AdminCommand.action, AdminCommand.status, AdminCommand.session_id,
                                     AdminCommand.effective_version, AdminCommand.idempotency_key,
                                     AdminCommand.payload['_supervisor'].label('plan')).where(
                AdminCommand.bot_id == self.bot_id,
                AdminCommand.created_at >= func.now() - timedelta(minutes=20)
            ).order_by(AdminCommand.created_at.desc(), AdminCommand.id.desc()).limit(4)).all()
        receipts = {}
        for row in rows:
            if row.action == 'stop':
                plan = row.plan
                if (not plan or row.status != 'succeeded' or row.session_id != session_id
                        or plan['session_id'] != session_id or plan['version'] != row.effective_version
                        or row.idempotency_key != plan['attempt'] + '-stop'
                        or version != plan['version'] + int('reset' in receipts and receipts['reset'].status == 'succeeded')
                        or ('reset' in receipts and 'check' not in receipts)
                        or any(r.idempotency_key != plan['attempt'] + '-' + k for k, r in receipts.items())):
                    return None
                return plan, {k: r.id for k, r in receipts.items()}
            if row.action not in TECHNICAL_ACTIONS or row.status not in ('accepted', 'applying', 'succeeded'):
                return None
            stage = row.action.removeprefix('recovery_')
            if stage in receipts:
                return None
            receipts[stage] = row
        return None

    def has_reviewed_order_anchor(self, identity):
        """Cheap pre-Stop filter only. Check and Reset still verify the entire account."""
        from sqlalchemy.orm import Session

        from hummingbot.model.checkpoint_recovery import reviewed_anchor
        from hummingbot.model.recovery_uncertain import require_send_window
        from hummingbot.model.runtime_journal import RuntimeCheckpoint, environment_identity

        try:
            identities = (identity,) if isinstance(identity, str) else uncertain_order_ids(dict(uncertain_order_ids=identity))
        except ValueError:
            return False
        if not identities:
            return False
        with self._snapshot_connection() as connection, Session(bind=connection) as session:
            pending = self._pending_attempts(connection, identities)
            if not pending:
                return False
            state = self._state(connection)
            if state['config_type'] != 'mm-session' or not state['config_file_path']:
                return False
            checkpoint = session.get(RuntimeCheckpoint, state['config_file_path'])
            if checkpoint is None or checkpoint.payload.get('environment') != environment_identity():
                return False
            anchor = reviewed_anchor(connection, state, checkpoint)
            if anchor is None:
                return False
            now = int(state['database_now'].timestamp() * 1000)
            try:
                for row in pending:
                    require_send_window(row, row['deadline_ms'], anchor, now)
            except RecoveryBlocked:
                return False
            return True

    def uncertain_orders_pending(self, identities):
        with self.engine.connect() as connection:
            return bool(self._pending_attempts(connection, identities))

    @staticmethod
    def _pending_attempts(connection, identities):
        from hummingbot.model.recovery_uncertain import receipt_kind
        from hummingbot.model.runtime_journal import SubmissionAttempt
        rows = connection.execute(select(
            Order.id, Order.market, Order.last_status, Order.exchange_order_id, Order.creation_timestamp,
            Order.last_update_timestamp, SubmissionAttempt.state, SubmissionAttempt.receipt, SubmissionAttempt.deadline_ms,
        ).outerjoin(SubmissionAttempt, SubmissionAttempt.order_id == Order.id)
            .where(Order.creation_pending.is_(True)).limit(len(identities) + 1)).mappings().all()
        if (len(rows) != len(identities) or {row.id for row in rows} != set(identities)
                or any(row.market != 'okx' or row.exchange_order_id is not None or row.state != 'uncertain'
                       or receipt_kind(row.id, row.last_status, row.receipt) is None for row in rows)):
            return []
        return rows

    @staticmethod
    def _same_owner(state, private):
        return state['owner_uuid'] == private['owner_uuid'] and state['owner_generation'] == private['owner_generation']

    @staticmethod
    def preview_actor_matches(check, actor, uncertain_ids):
        if not uncertain_ids and check['action'] != drawdown_rearm.CHECK:
            return True
        recorded = (check['result'].get('_private') or {}).get('actor')
        return actor is not None and recorded == asdict(actor)

    def _validate_preview(self, check, payload, state, actor, confirmed_at=None):
        expected_check = drawdown_rearm.CHECK if payload.get('drawdown_rearm') is True else 'recovery_check'
        if (not check or check['action'] != expected_check or check['status'] != 'succeeded'
                or not (check['result'] or {}).get('can_recover')):
            _conflict('recovery_check_required')
        report = check['result']
        token = payload.get('confirmation_token')
        if (not isinstance(token, str) or not token.isascii()
                or not hmac.compare_digest(token, str(report['confirmation_token']))):
            _conflict('recovery_confirmation_invalid')
        if datetime.fromisoformat(report['expires_at']) <= (confirmed_at or state['database_now']):
            _conflict('recovery_proof_expired')
        if not self._same_owner(state, report['_private']):
            _conflict('recovery_owner_changed')
        if check['expected_version'] != state['control_version']:
            _conflict('recovery_state_changed')
        if expected_check == drawdown_rearm.CHECK and any(
                check['payload'].get(key) != payload.get(key) for key in ('expected_catalogue_hash', 'deployed_drawdown_policy')):
            _conflict('recovery_state_changed')
        identities = uncertain_order_ids(payload)
        if uncertain_order_ids(check['payload']) != identities:
            _conflict('recovery_state_changed')
        if not self.preview_actor_matches(check, actor, identities):
            _conflict('recovery_actor_changed')
        review = (report.get('proposed_order_changes') or report.get('proposed_uncertain_order') or report.get('proposed_uncertain_orders')
                  or (report.get('verification') or {}).get('pending_fill_ids'))
        if review and payload.get('confirm_order_changes') is not True:
            _conflict('recovery_order_review_required')

    def _checked_preview(self, connection, payload, state, *, current_snapshot=None, actor=None, confirmed_at=None):
        check = self.get(payload['check_id'], connection)
        self._validate_preview(check, payload, state, actor, confirmed_at)
        current_snapshot = self.operation_snapshot(payload, connection) if current_snapshot is None else current_snapshot
        self._validate_preview_fingerprint(check, {**current_snapshot, 'state': state})
        return check

    @staticmethod
    def _validate_preview_fingerprint(check, snapshot):
        if fingerprint(snapshot) != check['result']['_private']['fingerprint']:
            _conflict('recovery_state_changed')

    def validate_reset_snapshot(self, row, snapshot):
        payload = row['payload']
        actor = Principal(**row['result']['_private']['actor'])
        with self.engine.connect() as connection:
            check = self.get(payload['check_id'], connection)
            state = self._state(connection)
        self._validate_preview(check, payload, state, actor, confirmed_at=row['created_at'])
        self._validate_preview_fingerprint(check, {**snapshot, 'state': state})

    def _existing_request(self, connection, key, digest, actor):
        prior = connection.execute(select(AdminCommand).where(
            AdminCommand.bot_id == self.bot_id, AdminCommand.idempotency_key == key)).mappings().first()
        if prior is None:
            return None
        if prior['request_hash'] != digest:
            _conflict('idempotency_key_reused')
        if ((prior['result'] or {}).get('_private') or {}).get('actor') != asdict(actor):
            _conflict('recovery_actor_changed')
        return dict(prior)

    @staticmethod
    def _validate_request_state(action, state, payload, identities):
        if state['control_version'] != payload['expected_version']:
            _conflict('control_version_changed')
        if not isinstance(state['recovery_state'], dict):
            _conflict('recovery_checkpoint_invalid')
        uncertain = bool(identities)
        blockers = (drawdown_rearm.blockers(state) if action in drawdown_rearm.ACTIONS
                    else recovery_blockers(state, uncertain_ids=identities))
        if action == 'recovery_check' and not uncertain:
            blockers = [code for code in blockers if code in ('recovery_stop_required', 'recovery_stop_incomplete',
                                                              'recovery_not_halted', 'credential_operation_in_progress', 'recovery_pending_mutations')]
        if blockers:
            _conflict(blockers[0])
        if action in drawdown_rearm.ACTIONS:
            try:
                drawdown_rearm.policy_change(state, payload)
            except RecoveryBlocked as error:
                _conflict(error.code)
        if (not state['owner_uuid'] or state['heartbeat'] is None
                or not 0 <= (state['database_now'] - state['heartbeat']).total_seconds() <= 5):
            _conflict('owner_unavailable')
        if (state['recovery_state'] or {}).get('recovery_operation'):
            _conflict('recovery_operation_in_progress')

    def request(self, action, key, payload, principal, request_id):
        if action not in ACTIONS or not isinstance(key, str) or not 1 <= len(key) <= 128 or any(not 33 <= ord(c) <= 126 for c in key):
            raise ValueError('Invalid recovery request or Idempotency-Key')
        if type(payload.get('expected_version')) is not int or payload['expected_version'] < 0:
            raise ValueError('Invalid expected control version')
        if 'drawdown_rearm' in payload:
            raise ValueError('Drawdown scope is assigned by the operation')
        identities = uncertain_order_ids(payload)
        if action in drawdown_rearm.ACTIONS:
            if identities:
                raise ValueError('Drawdown re-arm does not accept order repairs')
            payload = {**payload, 'drawdown_rearm': True}
        if len(identities) > 1:
            payload = {**payload, 'uncertain_order_ids': list(identities)}
        digest = hashlib.sha256(json.dumps(dict(action=action, payload=payload), sort_keys=True).encode()).hexdigest()
        with self.engine.begin() as connection:
            actor = self.access.authorize(connection, principal, 'admin')
            prior = self._existing_request(connection, key, digest, actor)
            if prior is not None:
                return prior
            state = self._state(connection, lock=True)
            # Another caller can commit the same key while we wait for authority.
            prior = self._existing_request(connection, key, digest, actor)
            if prior is not None:
                return prior
            self._validate_request_state(action, state, payload, identities)
            if action not in CHECK_ACTIONS:
                preview = self.get(payload['check_id'], connection)
                self._validate_preview(preview, payload, state, actor)
                if (preview['result'].get('verification') or {}).get('scope') != 'verified_checkpoint':
                    snapshot = self.operation_snapshot(payload, connection)
                    self._validate_preview_fingerprint(preview, {**snapshot, 'state': state})
                # The worker checks the checkpoint fingerprint before exchange
                # reads and finalization checks it again under financial locks.
            identity = str(uuid.uuid4())
            private = dict(actor=asdict(actor), request_id=request_id,
                           owner_uuid=state['owner_uuid'], owner_generation=state['owner_generation'])
            values = dict(id=identity, bot_id=self.bot_id, idempotency_key=key, request_hash=digest, action=action,
                          expected_version=state['control_version'], effective_version=state['control_version'], payload=payload,
                          status='accepted', result=dict(stage='queued', can_recover=False, blockers=[], _private=private),
                          created_at=state['database_now'], updated_at=state['database_now'])
            row = dict(connection.execute(AdminCommand.__table__.insert().values(**values).returning(*AdminCommand.__table__.c)).mappings().one())
            recovery = deepcopy(state['recovery_state'])
            recovery['recovery_operation'] = dict(id=identity, action=action)
            connection.execute(update(BotState).where(BotState.bot_id == self.bot_id).values(recovery_state=recovery))
            self.access.audit(connection, actor=actor, action=action + '_requested', outcome='accepted',
                              operation_id=identity, request_id=request_id)
            return row

    def _authorize_actor(self, connection, row):
        original = Principal(**row['result']['_private']['actor'])
        current = self.access.authorize(connection, original, 'admin')
        if original.kind == 'google' and original.account_version != current.account_version:
            _conflict('recovery_actor_changed')
        return current

    def claim(self, owner):
        private = AdminCommand.result['_private']
        retry_at = cast(private['retry_at'].as_string(), DateTime(timezone=True))
        # Check eligibility before locking the control row. A new owner can
        # resolve an inherited request even when its retry is still deferred.
        eligible = (select(AdminCommand.id).where(
            AdminCommand.bot_id == BotState.bot_id,
            AdminCommand.id == BotState.recovery_state['recovery_operation']['id'].as_string(),
            AdminCommand.action.in_(ACTIONS), AdminCommand.status.in_(('accepted', 'applying')),
            or_(retry_at.is_(None), retry_at <= func.clock_timestamp(),
                private['owner_uuid'].as_string().is_distinct_from(BotState.owner_uuid),
                cast(private['owner_generation'].as_string(), BigInteger).is_distinct_from(BotState.owner_generation))
        ).correlate(BotState).exists())
        with self.engine.begin() as connection:
            state = self._state(connection, lock=True, eligible=eligible)
            if state is None:
                return None
            operation = (state['recovery_state'] or {}).get('recovery_operation') or {}
            row = self.get(operation.get('id', ''), connection)
            if not row or row['status'] not in ('accepted', 'applying'):
                return None
            if state['owner_uuid'] != owner.owner_uuid or state['owner_generation'] != owner.generation:
                _conflict('recovery_owner_changed')
            # The row lock may have waited while the owner or task was lost.
            owner.check_owner()
            if not self._same_owner(state, row['result']['_private']):
                return self._fail(connection, state, row, 'recovery_owner_changed')
            self._authorize_actor(connection, row)
            retry_at = (row['result'].get('_private') or {}).get('retry_at')
            if retry_at and datetime.fromisoformat(retry_at) > state['database_now']:
                return None
            result = deepcopy(row['result']); result['stage'] = 'checking_exchange' if row['action'] in CHECK_ACTIONS else 'revalidating'
            return dict(connection.execute(update(AdminCommand).where(AdminCommand.id == row['id']).values(
                status='applying', result=result, updated_at=state['database_now']).returning(*AdminCommand.__table__.c)).mappings().one())

    def save_proof_progress(self, owner, row, snapshot, before, after, entries):
        """Deduplicate a bounded batch and advance its private cursor atomically."""
        from hummingbot.core.segmented_recovery import PAGE_SIZE, PROOF_WRITE_PAGES, public_progress, validate_progress

        pages = after['pages'] - before['pages'] if before else 0
        if (not 0 <= pages <= PROOF_WRITE_PAGES or len(entries) > pages * PAGE_SIZE
                or (pages and (after['scan'] != before['scan'] or after['count'] - before['count'] != len(entries)))
                or len(json.dumps(after, allow_nan=False).encode()) > 16384
                or after.get('verified') is not False or after['fingerprint'] != fingerprint(snapshot)
                or after['seq'] != (before['seq'] + 1 if before else 0)):
            _conflict('recovery_state_changed')
        owner.check_owner()
        try:
            with self.engine.begin() as connection:
                state, _, current = self._operation(connection, owner, row, checking=row['action'] in CHECK_ACTIONS)
                if fingerprint({**snapshot, 'state': state}) != after['fingerprint']:
                    _conflict('recovery_state_changed')
                validate_progress(after, {**snapshot, 'state': state})
                report = deepcopy(current['result'])
                existing = report['_private'].get('proof')
                if existing == after:
                    return True  # An acknowledged-late commit of this exact page.
                if existing != before:
                    _conflict('recovery_state_changed')
                if entries:
                    if after['scan'] != before['scan'] or after['scan'] not in (0, 1):
                        _conflict('recovery_state_changed')
                    connection.execute(RecoveryProofFill.__table__.insert(), [dict(command_id=row['id'], scan=after['scan'],
                                                                                   connector=market, venue_order_id=order, trade_id=trade, bill_id=bill)
                                                                              for market, order, trade, bill in entries])
                report['_private']['proof'] = after
                for key in ('retry_at', 'read_retries'):
                    report['_private'].pop(key, None)
                report.update(stage='checking_exchange_segment', can_recover=False,
                              confirmation_token=None, expires_at=None, verification=public_progress(after))
                connection.execute(update(AdminCommand).where(AdminCommand.id == row['id']).values(
                    result=report, updated_at=state['database_now']))
                owner.check_owner()
            return True
        except IntegrityError:
            _conflict('recovery_unrecorded_or_duplicate_venue_fill')

    def defer_proof(self, owner, row, code, *, stage='waiting_for_exchange', minimum_delay=0):
        """Retry verification from its last durable page, with trading stopped."""
        owner.check_owner()
        with self.engine.begin() as connection:
            state, _, current = self._operation(connection, owner, row, checking=row['action'] in CHECK_ACTIONS)
            result = deepcopy(current['result'])
            private = result['_private']
            attempts = private.get('read_retries', 0) + 1
            age = (state['database_now'] - row['created_at']).total_seconds()
            if attempts > 5 or age + minimum_delay > 1800:
                self._fail(connection, state, current, code)
            else:
                delay = max(min(30, 2 ** attempts), minimum_delay)
                private.update(read_retries=attempts, retry_at=(state['database_now'] + timedelta(seconds=delay)).isoformat())
                result.update(stage=stage, can_recover=False, confirmation_token=None, expires_at=None)
                result['verification'] = {**result.get('verification', {}), 'verified': False,
                                          'retry_count': attempts, 'next_retry_at': private['retry_at']}
                connection.execute(update(AdminCommand).where(AdminCommand.id == row['id']).values(
                    result=result, updated_at=state['database_now']))
            owner.check_owner()
        return True

    def _operation(self, connection, owner, row, *, checking=False):
        actor = self._authorize_actor(connection, row)
        state = self._state(connection, lock=True)
        current = self.get(row['id'], connection)
        if (not current or current['status'] != 'applying' or not self._same_owner(state, row['result']['_private'])
                or state['owner_uuid'] != owner.owner_uuid or state['owner_generation'] != owner.generation
                or (state['recovery_state'].get('recovery_operation') or {}).get('id') != row['id']):
            _conflict('recovery_owner_changed')
        if state['control_version'] != row['expected_version']:
            _conflict('control_version_changed')
        identities = uncertain_order_ids(row['payload'])
        drawdown = row['action'] in drawdown_rearm.ACTIONS
        blockers = drawdown_rearm.blockers(state) if drawdown else recovery_blockers(state, uncertain_ids=identities)
        if checking and not identities and not drawdown:
            blockers = [code for code in blockers if code in ('recovery_stop_required', 'recovery_stop_incomplete',
                                                              'recovery_not_halted', 'credential_operation_in_progress', 'recovery_pending_mutations')]
        if blockers:
            _conflict(blockers[0])
        return state, actor, current

    def _complete_segmented_proof(self, connection, row, snapshot, verification):
        from hummingbot.core.segmented_recovery import validate_progress
        private = (row['result'] or {}).get('_private') or {}
        proof = private.get('proof')
        pending = fill_ids(snapshot)
        if pending != verification.get('pending_fill_ids', []):
            _conflict('recovery_pending_fills_unproven')
        if proof is None and not verification.get('segmented') and not snapshot.get('terminal_orders') and not pending:
            return  # Existing bounded complete-history / one-shot verifier.
        if proof:
            validate_progress(proof, {**snapshot, 'state': self._state(connection)})
        expected = (snapshot.get('checkpoint') or {}).get('expected_fills')
        if (not proof or proof.get('scan') != 2 or proof.get('count') != expected
                or proof.get('fingerprint') != fingerprint(snapshot)
                or (proof.get('first') or {}).get('count') != expected
                or proof.get('first') != dict(digest=proof.get('digest'), heads=proof.get('heads'), count=expected)
                or proof.get('connector_index') != 0 or proof.get('cursor') is not None
                or proof.get('heads') != verification.get('venue_heads')
                or proof.get('digest') != verification.get('proof_digest')
                or verification.get('fills_checked') != expected or not verification.get('segmented')):
            _conflict('recovery_check_unavailable')
        counts = dict(connection.execute(select(RecoveryProofFill.scan, func.count()).where(
            RecoveryProofFill.command_id == row['id']).group_by(RecoveryProofFill.scan)).all())
        if set(counts) - {0, 1} or any(counts.get(scan, 0) != expected for scan in (0, 1)):
            _conflict('recovery_check_unavailable')
        if pending:
            keys = {(item['exchange_order_id'], fill['trade_id']) for item in snapshot['pending_fill_transfers']
                    for fill in item['fills']}
            proved = connection.execute(select(RecoveryProofFill.scan, RecoveryProofFill.venue_order_id, RecoveryProofFill.trade_id)
                                        .where(RecoveryProofFill.command_id == row['id'], RecoveryProofFill.connector == 'okx',
                                               tuple_(RecoveryProofFill.venue_order_id, RecoveryProofFill.trade_id).in_(keys))).all()
            if set(proved) != {(scan, order_id, trade_id) for scan in (0, 1) for order_id, trade_id in keys}:
                _conflict('recovery_pending_fills_unproven')

    @staticmethod
    def _verified_spot_times(receipt, snapshot, verification):
        """Use the locked two-pass receipt for pending transfers, never TradeFill.timestamp."""
        if snapshot.get('mode') != 'verified_checkpoint':
            return verification.pop('_spot_entry_fills', {})
        result = {}
        for item in snapshot.get('pending_fill_transfers', ()):
            clocks = receipt['result']['_private']['proof']['pending_fill_times_ms']
            side = item['executor']['custom_info']['held_position_orders'][0]['trade_type']
            for fill in item['fills']:
                record_spot_fill_time(result, item['pair'], side, clocks[str(fill['journal_id'])] / 1000)
        return result

    @staticmethod
    def _merge_spot_times(checkpoint, times):
        if not times:
            return
        current = deepcopy(checkpoint.payload.get('spot_entry_fills', {}))
        for pair, sides in times.items():
            for side, stamp in sides.items():
                record_spot_fill_time(current, pair, side, stamp)
        checkpoint.payload = {**checkpoint.payload, 'spot_entry_fills': current}

    @contextmanager
    def _read_for_finalization(self, transaction, snapshot):
        # The caller keeps the transaction open after validation. Financial
        # writes and COMMIT run outside this pre-write error boundary.
        try:
            connection = transaction.enter_context(self.engine.begin())
            self._lock_checkpoint_proof(connection, snapshot)
            yield connection
        except (DBAPIError, PoolTimeout) as error:
            raise RecoveryFinalReadFailed() from error

    @staticmethod
    def _read_venue_locked(connection, read):
        # Financial tables stay locked. The heartbeat row remains available.
        idle_limit = f'{drawdown_rearm.FINAL_MARKS_WORKER_TIMEOUT_SECONDS + 2}s'
        connection.execute(select(func.set_config('idle_in_transaction_session_timeout', idle_limit, True)))
        return read()

    def finish_check(self, owner, row, snapshot, plan, verification, read_account=None, *, blockers):
        owner.check_owner()
        with ExitStack() as transaction:
            with self._read_for_finalization(transaction, snapshot) as connection:
                payload = row['payload']
                checkpoint = snapshot.get('mode') == 'verified_checkpoint'
                prepared = self.operation_snapshot(payload, connection, checked_snapshot=snapshot) if checkpoint else None
                if read_account is not None:
                    if fingerprint(prepared) != fingerprint(snapshot):
                        _conflict('recovery_state_changed')
                    self._read_venue_locked(connection, read_account)
                state, actor, receipt = self._operation(connection, owner, row, checking=True)
                if not blockers and (not verification.get('verified')
                                     or checkpoint and (plan != snapshot.get('pending_fill_plan', [])
                                                        or verification.get('scope') != 'verified_checkpoint')):
                    _conflict('recovery_check_unavailable')
                current = self.operation_snapshot(payload, connection) if prepared is None else prepared
                if fingerprint({**current, 'state': state}) != fingerprint(snapshot):
                    _conflict('recovery_state_changed')
                if not blockers:
                    self._complete_segmented_proof(connection, receipt, snapshot, verification)
                    from hummingbot.core.recovery_terminal import validate_changes
                    validate_changes(snapshot, verification.get('terminal_order_changes', []))
                    self._verified_uncertain_change(snapshot, verification)
            private = {**row['result']['_private'], 'fingerprint': fingerprint(snapshot)}
            verification = dict(verification)
            if not blockers:
                private['spot_entry_fills'] = self._verified_spot_times(receipt, snapshot, verification)
            else:
                verification.pop('_spot_entry_fills', None)
            if checkpoint and not blockers:
                coverage = snapshot['checkpoint']
                private['checked_fill_coverage'] = dict(ledger_hash=snapshot['ledger_hash'], checkpoint={
                    key: coverage[key] for key in ('anchor', 'expected_fills', 'prefix_unjournaled_fills')})
            result = dict(stage='blocked' if blockers else 'review_required', can_recover=not blockers,
                          blockers=blockers, proposed_changes=plan, verification=verification,
                          proposed_order_changes=verification.get('terminal_order_changes', []) if not blockers else [],
                          proposed_uncertain_order=verification.get('uncertain_order_change') if not blockers else None,
                          proposed_uncertain_orders=verification.get('uncertain_order_changes', []) if not blockers else [],
                          confirmation_token=None if blockers else uuid.uuid4().hex,
                          expires_at=(state['database_now'] + timedelta(seconds=PROOF_TTL_SECONDS)).isoformat(),
                          _private=private)
            self._finish(connection, state, row, result, actor)
            owner.check_owner()
            return True

    def finish_drawdown(self, owner, row, snapshot, verification, read_marks):
        owner.check_owner()
        with ExitStack() as transaction:
            with self._read_for_finalization(transaction, snapshot) as connection:
                current = self.operation_snapshot(row['payload'], connection, checked_snapshot=snapshot)
                if (not verification.get('verified') or not verification.get('segmented')
                        or fingerprint(current) != fingerprint(snapshot)):
                    _conflict('recovery_state_changed')
                # Drawdown verifies the proof before taking the control lock.
                self._complete_segmented_proof(connection, self.get(row['id'], connection), current, verification)
                # Read the venue again after the ledger scan, while financial
                # rows are stable and the control row is unlocked.
                # Leave the transaction open through the bounded marks read.
                marks = self._read_venue_locked(connection, read_marks)
                state, actor, _ = self._operation(connection, owner, row)
                if fingerprint({**current, 'state': state}) != fingerprint(snapshot):
                    _conflict('recovery_state_changed')
                checking = row['action'] == drawdown_rearm.CHECK
                if not checking:
                    self._checked_preview(connection, row['payload'], state, actor=actor, current_snapshot=current,
                                          confirmed_at=row['created_at'])
            values = drawdown_rearm.valuation({**current, 'state': state}, marks, state['database_now'])
            safe = values['within_limits']
            cause = halt_cause(state['recovery_state'])
            change = current.get('drawdown_policy_change')
            if change is not None:
                verification = {**verification, 'drawdown_policy_change': change}
            if not checking and safe:
                state['recovery_state'] = drawdown_rearm.clear_breach(state['recovery_state'], change=change)
            result = dict(stage=('review_required' if checking else 'rearmed') if safe else 'blocked',
                          can_recover=checking and safe, blockers=[] if safe else ['drawdown_rearm_limit_active'],
                          verification={**verification, 'drawdown': values}, halt_cause=cause,
                          confirmation_token=uuid.uuid4().hex if checking and safe else None,
                          expires_at=(state['database_now'] + timedelta(seconds=PROOF_TTL_SECONDS)).isoformat() if checking and safe else None,
                          _private={**row['result']['_private'], 'fingerprint': fingerprint(snapshot)})
            self._finish(connection, state, row, result, actor,
                         control_version=state['control_version'] + 1 if not checking and safe else None)
            owner.check_owner()
            return safe

    def finish_reset(self, owner, row, snapshot, plan, verification, read_account=None):
        owner.check_owner()
        with ExitStack() as transaction:
            with self._read_for_finalization(transaction, snapshot) as connection:
                payload = row['payload']
                checkpoint = snapshot.get('mode') == 'verified_checkpoint'
                prepared = self.operation_snapshot(payload, connection, checked_snapshot=snapshot) if checkpoint else None
                if read_account is not None:
                    if fingerprint(prepared) != fingerprint(snapshot):
                        _conflict('recovery_state_changed')
                    self._read_venue_locked(connection, read_account)
                state, actor, receipt = self._operation(connection, owner, row)
                # A segmented reset was confirmed when queued. Its separately
                # expiring, fresh exchange proof regulates execution duration.
                confirmed_at = row['created_at'] if prepared is not None and verification.get('segmented') else None
                check = self._checked_preview(connection, payload, state, current_snapshot=prepared, actor=actor,
                                              confirmed_at=confirmed_at)
                # The preview matched the ledger under the state lock.
                if (not verification.get('verified') or check['result']['_private']['fingerprint'] != fingerprint(snapshot)
                        or plan != check['result']['proposed_changes']
                        or fill_ids(snapshot) != (check['result'].get('verification') or {}).get('pending_fill_ids', [])):
                    _conflict('recovery_state_changed')
                self._complete_segmented_proof(connection, receipt, snapshot, verification)
                verification = dict(verification)
                spot_times = self._verified_spot_times(receipt, snapshot, verification)
                if spot_times != check['result']['_private'].get('spot_entry_fills', {}):
                    _conflict('recovery_exchange_changed')
            from sqlalchemy.orm import Session

            if snapshot.get('uncertain_order') or snapshot.get('uncertain_orders'):
                if spot_times:
                    # Preserve the fence without advancing the unapplied journal.
                    with Session(bind=connection) as session:
                        self._merge_spot_times(session.get(RuntimeCheckpoint, state['config_file_path']), spot_times)
                        session.flush()
                self._finish_uncertain_reset(connection, state, row, snapshot, verification, check, actor)
                owner.check_owner()
                return True
            from hummingbot.core.recovery_terminal import PREPARED_NO_TRANSPORT
            from hummingbot.model.recovery_terminal import apply_changes
            order_changes = verification.get('terminal_order_changes', [])
            if order_changes != check['result'].get('proposed_order_changes', []):
                _conflict('recovery_state_changed')
            apply_changes(connection, snapshot, order_changes)
            if order_changes:
                environments = {r['connector']: r['environment'] for r in snapshot['bindings'] if r['state'] == 'active'}
                events = [dict(target_id=change['id'], connector=change['connector'],
                               environment=environments[change['connector']],
                               reason_code=(PREPARED_NO_TRANSPORT if change['evidence'] == PREPARED_NO_TRANSPORT
                                            else 'verified_native_cancellation'),
                               details=dict(order_id=change['id'], pair=change['pair'], amount=change['amount'],
                                            stage='terminal_metadata_repaired')) for change in order_changes]
                self.access.audit_many(connection, events, actor=actor, action='recovery_order_repaired',
                                       outcome='succeeded', exchange='okx', operation_id=row['id'],
                                       request_id=row['result']['_private']['request_id'])
            for change in plan:
                conditions = [Position.id == change['id'], Position.controller_id == change['controller_id'],
                              Position.connector_name == change['connector'], Position.trading_pair == change['pair']]
                for field, before in change['before'].items():
                    conditions.append(getattr(Position, field) == (before if field == 'side' else decimal(before)))
                values = {key: value if key == 'side' else decimal(value) for key, value in change['after'].items()}
                if connection.execute(update(Position).where(*conditions).values(**values)).rowcount != 1:
                    _conflict('recovery_state_changed')
                self.access.audit(connection, actor=actor, action='recovery_position_repaired', outcome='succeeded',
                                  operation_id=row['id'], request_id=row['result']['_private']['request_id'],
                                  details=dict(position_id=change['id'], amount=change['after']['amount'], pair=change['pair']))
            if transfers := snapshot.get('pending_fill_transfers'):
                events = [dict(target_id=item['id'], details=dict(pair=item['pair'], order_id=item['id'],
                                                                  stage='pending_fills_applied')) for item in transfers]
                self.access.audit_many(connection, events, actor=actor, action='recovery_pending_fill_applied',
                                       outcome='succeeded', operation_id=row['id'], request_id=row['result']['_private']['request_id'],
                                       connector='okx', exchange='okx', environment=snapshot['checkpoint']['payload']['environment']['mode'],
                                       reason_code='verified_native_fill')
            # This is an operator-confirmed, complete venue/financial proof. It
            # may establish the first incremental baseline; ordinary Start may
            # never certify a pre-existing ledger in its place.
            if state['config_type'] == 'mm-session' and state['config_file_path']:
                with Session(bind=connection) as session:
                    if snapshot.get('mode') == 'verified_checkpoint':
                        if plan != snapshot.get('pending_fill_plan', []) or verification.get('scope') != 'verified_checkpoint':
                            _conflict('recovery_state_changed')
                        from hummingbot.model.recovery_pending_fills import apply as apply_pending_fills
                        checkpoint = session.get(RuntimeCheckpoint, state['config_file_path'])
                        apply_pending_fills(session, checkpoint, snapshot, row['id'])
                        self._merge_spot_times(checkpoint, spot_times)
                        checkpoint.payload = {**checkpoint.payload, 'recovery_anchor': dict(
                            operation_id=row['id'], journal_watermark=checkpoint.watermark,
                            prefix_unjournaled_fills=snapshot['checkpoint']['prefix_unjournaled_fills'],
                            verified_at_ms=int(snapshot['state']['database_now'].timestamp() * 1000),
                            venue_heads=verification['venue_heads'])}
                        session.flush()
                        anchor = checkpoint.payload['recovery_anchor']
                    else:
                        anchor = self._bind_runtime_baseline(session, state, row, snapshot, verification=verification, spot_times=spot_times)
                    verification = {**verification, 'recovery_anchor': anchor}
            recovered_cause = halt_cause(state['recovery_state'])
            recovery = deepcopy(state['recovery_state'])
            for key in ('halt', 'halt_kind', 'halt_diagnostic', 'reason', 'shutdown_incomplete', 'automatic_recovery'):
                recovery.pop(key, None)
            recovery['runtime_active'] = False
            state['recovery_state'] = recovery
            result = dict(stage='recovered', can_recover=False, blockers=[], repaired_positions=plan,
                          repaired_orders=order_changes,
                          verification=verification, trading_state='stopped', halt_cause=recovered_cause,
                          _private=row['result']['_private'])
            self._finish(connection, state, row, result, actor, control_version=state['control_version'] + 1)
            owner.check_owner()  # Fresh physical authority before committing all writes together.
            return True

    @staticmethod
    def _verified_uncertain_change(snapshot, verification):
        single = snapshot.get('uncertain_order')
        candidates = snapshot.get('uncertain_orders') or ([single] if single else [])
        actual_single = verification.get('uncertain_order_change')
        actual_batch = verification.get('uncertain_order_changes', [])
        if candidates:
            from hummingbot.model.recovery_uncertain import change_for
            expected = [change_for(candidate) for candidate in candidates]
            same_scope = actual_single == expected[0] and not actual_batch if single else actual_single is None and actual_batch == expected
            if not same_scope or not verification.get('segmented'):
                _conflict('recovery_uncertain_order_unproven')
            return candidates, expected
        if actual_single is not None or actual_batch:
            _conflict('recovery_uncertain_order_scope')

    def _finish_uncertain_reset(self, connection, state, row, snapshot, verification, check, actor):
        from hummingbot.model.recovery_uncertain import apply_changes
        candidates, changes = self._verified_uncertain_change(snapshot, verification)
        preview = check['result']
        if changes != (preview.get('proposed_uncertain_orders') or [preview.get('proposed_uncertain_order')]):
            _conflict('recovery_state_changed')
        timestamp = int(state['database_now'].timestamp() * 1000)
        environment = next(r['environment'] for r in snapshot['bindings'] if r['connector'] == 'okx' and r['state'] == 'active')
        identities = uncertain_order_ids(row['payload'])
        halted_order = supports_halted_order_review(state, identities)
        failed_start = supports_failed_start_order_review(state, identities)
        reason = 'operator_reviewed_busy_absence'
        if failed_start:
            reason = 'operator_reviewed_price_rejection'
        elif halted_order:
            reason = 'operator_reviewed_transport_absence'
        apply_changes(connection, candidates, timestamp)
        events = []
        for candidate, change in zip(candidates, changes):
            missing = candidate.get('transport_receipt_missing') or 'receipt_http_status' in candidate
            events.append(dict(target_id=change['id'],
                               reason_code='operator_reviewed_transport_absence' if missing else reason,
                               details=dict(order_id=change['id'], pair=change['pair'], amount=change['amount'],
                                            stage='uncertain_submission_retired')))
        self.access.audit_many(connection, events, actor=actor, action='recovery_order_repaired', outcome='succeeded',
                               operation_id=row['id'], request_id=row['result']['_private']['request_id'],
                               connector='okx', exchange='okx', environment=environment)
        recovery = deepcopy(state['recovery_state'])
        recovery.pop('automatic_recovery', None)
        if snapshot.get('pending_fill_transfers'):
            # The checked fill tail is separate from the zero-fill retirement.
            # Enable the native, fenced projection before the next Start can quote.
            recovery['automatic_recovery'] = pending_fill_bootstrap_status()
        result = dict(stage='recovered', can_recover=False, blockers=[],
                      **({'repaired_uncertain_order': changes[0]} if len(changes) == 1 else {'repaired_uncertain_orders': changes}),
                      verification=verification, trading_state='stopped', _private=row['result']['_private'])
        if halted_order or failed_start:
            result['halt_cause'] = halt_cause(state['recovery_state'])
            for key in ('halt', 'halt_kind', 'halt_diagnostic', 'reason', 'shutdown_incomplete'):
                recovery.pop(key, None)
            recovery['runtime_active'] = False
        state['recovery_state'] = recovery
        self._finish(connection, state, row, result, actor, control_version=state['control_version'] + 1)

    def _bind_runtime_baseline(self, session, state, row, snapshot, *, verification=None, spot_times=None):
        from hummingbot.model.runtime_journal import (
            RuntimeJournal,
            SubmissionAttempt,
            binding_hash,
            bindings,
            environment_identity,
            financial_hash,
        )
        checkpoint = session.get(RuntimeCheckpoint, state['config_file_path'])
        from sqlalchemy import exists

        from hummingbot.model.checkpoint_recovery import fill_identity
        unjournaled = session.scalar(select(func.count()).select_from(TradeFill).where(
            ~exists(select(RuntimeJournal.id).where(fill_identity()))))
        watermark = session.query(func.max(RuntimeJournal.id)).scalar() or 0
        values = dict(financial_hash=financial_hash(session),
                      bindings_hash=binding_hash(session, self.bot_id),
                      watermark=watermark,
                      payload={'baseline': 'reviewed_recovery', 'operation_id': row['id'], 'environment': environment_identity(),
                               'bindings': bindings(session, self.bot_id),
                               'proof_fingerprint': fingerprint(snapshot),
                               'recovery_anchor': dict(operation_id=row['id'], journal_watermark=watermark,
                                                       prefix_unjournaled_fills=unjournaled,
                                                       verified_at_ms=int(snapshot['state']['database_now'].timestamp() * 1000),
                                                       venue_heads=(verification or {}).get('venue_heads'))})
        if spot_times:
            values['payload']['spot_entry_fills'] = spot_times
        if checkpoint is None:
            session.add(RuntimeCheckpoint(config_file_path=state['config_file_path'], **values))
        else:
            for name, value in values.items():
                setattr(checkpoint, name, value)
        session.query(RuntimeJournal).filter(RuntimeJournal.kind == 'fill').update(
            {RuntimeJournal.applied: True}, synchronize_session=False)
        session.query(SubmissionAttempt).update({SubmissionAttempt.state: 'terminal'}, synchronize_session=False)
        session.query(Order).update({Order.position_applied: True}, synchronize_session=False)
        session.flush()
        return values['payload']['recovery_anchor']

    def _finish(self, connection, state, row, result, actor, *, control_version=None):
        result = deepcopy(result)
        for key in ('proof', 'read_retries', 'retry_at'):
            result.get('_private', {}).pop(key, None)
        recovery = deepcopy(state['recovery_state'])
        recovery.pop('recovery_operation', None)
        values = dict(recovery_state=recovery)
        if control_version is not None:
            values.update(control_version=control_version, desired_state='stopped')
        connection.execute(update(BotState).where(BotState.bot_id == self.bot_id).values(**values))
        connection.execute(update(AdminCommand).where(AdminCommand.id == row['id']).values(
            status='succeeded', result=result, updated_at=state['database_now']))
        connection.execute(delete(RecoveryProofFill).where(RecoveryProofFill.command_id == row['id']))
        self.access.audit(connection, actor=actor, action=row['action'] + '_completed',
                          outcome='blocked' if result.get('blockers') else 'succeeded', operation_id=row['id'],
                          reason_code=(result.get('halt_cause') or {}).get('reason_code'),
                          request_id=row['result']['_private']['request_id'])

    def _fail(self, connection, state, row, code):
        recovery = deepcopy(state['recovery_state'])
        if (recovery.get('recovery_operation') or {}).get('id') == row['id']:
            recovery.pop('recovery_operation', None)
            connection.execute(update(BotState).where(BotState.bot_id == self.bot_id).values(recovery_state=recovery))
        result = {**row['result'], 'stage': 'blocked', 'can_recover': False, 'blockers': [code]}
        result = deepcopy(result)
        for key in ('proof', 'read_retries', 'retry_at'):
            result.get('_private', {}).pop(key, None)
        connection.execute(delete(RecoveryProofFill).where(RecoveryProofFill.command_id == row['id']))
        connection.execute(update(AdminCommand).where(AdminCommand.id == row['id']).values(
            status='failed', error=code, result=result, updated_at=state['database_now']))
        self.access.audit(connection, actor=Principal(**row['result']['_private']['actor']), action=row['action'] + '_failed',
                          outcome='failed', reason_code=code, operation_id=row['id'], request_id=row['result']['_private']['request_id'])
        return None

    def fail(self, owner, operation_id, code):
        owner.check_owner()
        with self.engine.begin() as connection:
            row = self.get(operation_id, connection)
            pending = row is not None and row['status'] in ('accepted', 'applying')
            # A terminal receipt only needs owner validation. Lock and reread
            # when the failure might still have to be written.
            state = self._state(connection, lock=pending)
            if state['owner_uuid'] != owner.owner_uuid or state['owner_generation'] != owner.generation:
                _conflict('recovery_owner_changed')
            if pending:
                row = self.get(operation_id, connection)
                if row and row['status'] in ('accepted', 'applying'):
                    self._fail(connection, state, row, code)
            owner.check_owner()
            if row and row['status'] == 'succeeded' and self._same_owner(state, row['result']['_private']):
                return row
