"""Small operational-state adapter for the existing bot_state table."""
import base64
import json
import time
import zlib
from contextlib import ExitStack, nullcontext
from functools import partial
from threading import Lock
from typing import Optional
from uuid import uuid4

from sqlalchemy import LargeBinary, bindparam, case, cast, func, literal, select, text, update
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

from hummingbot.core.control_errors import ControlConflict
from hummingbot.core.engine_diagnostics import trace_runtime
from hummingbot.core.spot_outflow import checkpoint_buy_limit_enabled
from hummingbot.model import observed_state
from hummingbot.model.bot_state import BOT_STATE_OBSERVATION_COLUMNS, BotLiquidityCheckpoint, BotState

_COVERAGE_BUCKETS = '_coverage_buckets'
_CHECKPOINT_FIELDS = frozenset((_COVERAGE_BUCKETS, '_coverage_history', '_overview_recovery'))
_CHECKPOINT_REF = '_liquidity_checkpoint_ref'
_PACKED_HISTORY = 'history_zlib_v1'

# A new session would invalidate the stopped session's order review. Only a
# pending BUY with supported cold recovery can keep its reserved exposure across Start.
_MM_START_REQUIRES_ORDER_REVIEW = """CASE WHEN b.desired_state = 'stopped' AND b.mm_session->>'status' IN ('stopped', 'expired')
    THEN EXISTS (SELECT 1 FROM public.orders o JOIN public.submission_attempts a ON a.order_id = o.id
                 WHERE o.config_file_path = b.config_file_path AND o.market = 'okx' AND o.creation_pending
                   AND o.exchange_order_id IS NULL AND a.state = 'uncertain' AND (o.last_status = 'PendingSell' OR
                       (o.last_status = 'PendingBuy' AND NOT COALESCE(
                           b.recovery_state #> '{automatic_recovery,cold_recovery_supported}' = 'true'::jsonb AND
                           b.recovery_state #>> '{automatic_recovery,phase}' IN ('bootstrapping_recovery', 'settled_stopped'),
                           false))))
    ELSE false END"""


def normalize_publication_status(status):
    """Normalize the worker's detached public fields without decoding private history."""
    frame = status.get('mm_liquidity')
    if not isinstance(frame, dict):
        return json.loads(json.dumps(status, default=str))
    history = {key: value for key, value in frame.items() if key in _CHECKPOINT_FIELDS}
    public = {key: value for key, value in frame.items() if key not in _CHECKPOINT_FIELDS}
    normalized = json.loads(json.dumps({**status, 'mm_liquidity': public}, default=str))
    normalized['mm_liquidity'].update(history)
    return normalized


def _serialize_checkpoint(checkpoint, serialize, *, pack):
    if not pack:
        # Preserve the normalized input expected by custom dialect serializers.
        return serialize(json.loads(json.dumps(checkpoint, default=str)))
    payload = serialize(checkpoint, default=str)
    raw = payload.encode('utf-8')
    packed = base64.b64encode(zlib.compress(raw, level=1)).decode('ascii')
    encoded = serialize({_PACKED_HISTORY: packed})
    return encoded if len(encoded) < len(raw) else payload


def _restore_liquidity_checkpoint(frame, checkpoint):
    if checkpoint:
        encoded = checkpoint.pop(_PACKED_HISTORY, None)
        if encoded is not None:
            checkpoint.update(json.loads(zlib.decompress(base64.b64decode(encoded, validate=True))))
        frame.update(checkpoint)
    return frame


def _optional_statement_timeout(error):
    # These failures leave the physical session usable after SAVEPOINT rollback.
    # A lost/invalidated connection or another operational failure stays fatal.
    return (not error.connection_invalidated
            and getattr(error.orig, "pgcode", None) in {"55P03", "57014"})


def _publication_session_matches(observed, current):
    if observed is None or current is None:
        return observed is current
    defaults = dict(id=None, generation=0, status='preparing', profile_id=None, step_index=0,
                    started_at=None, expires_at=None, step_expires_at=None)
    return isinstance(observed, dict) and isinstance(current, dict) and all(
        observed.get(key, default) == current.get(key, default) for key, default in defaults.items())


def _overview_policy_projection():
    """Bounded pinned fields for reporting; never transfer the archived catalogue."""
    markets = []
    for name in ('spot', 'perpetual'):
        config = f"mm_session->'catalogue'->'markets'->'{name}'"
        guard = f"{config}->'quote_guards'"
        markets.append(
            f"'{name}', CASE WHEN jsonb_typeof({config})='object' THEN jsonb_build_object("
            f"'id', {config}->'id', 'total_amount_quote', {config}->'total_amount_quote', "
            f"'quote_guards', jsonb_build_object('enabled', {guard}->'enabled', "
            f"'mode', {guard}->'mode', 'max_deviation_bps', {guard}->'max_deviation_bps')) ELSE NULL END")
    return ("jsonb_build_object('session_id', mm_session->'id', 'generation', mm_session->'generation', "
            "'markets', jsonb_strip_nulls(jsonb_build_object(" + ', '.join(markets)
            + "))) AS overview_session_policy")


class BotStateStore:
    def __init__(self, engine: Engine, bot_id: str, *, checkpoint_schema_pending=False):
        self.engine = engine
        self.bot_id = bot_id
        self.checkpoint_schema_pending = checkpoint_schema_pending
        self._published_checkpoint = None
        self.publication_fence = Lock()
        # Standalone writers have no display or outbox worker. ServiceHost sets the owner mode at bootstrap.
        self.reporting_mode = 'legacy'
        self._split_reader = False

    def publish_display(self, frame):
        try:
            return observed_state.publish_display(self, frame)
        except OperationalError as error:
            if _optional_statement_timeout(error):
                return False
            raise

    def read(self, *, publication: bool = False) -> Optional[dict]:
        # Public reads can skip the checkpoint table. Strip inlined histories
        # too, since a database can still hold a legacy publication.
        from hummingbot.core.halt_diagnostics import publication_halt_fields
        source = 'public.bot_state b'
        columns = ("bot_id, desired_state, control_version, acknowledged_version, owner_uuid, owner_generation, "
                   "heartbeat, CASE WHEN jsonb_typeof(status->'mm_liquidity')='object' THEN "
                   f"jsonb_set(status - '{_CHECKPOINT_REF}', '{{mm_liquidity}}', (status->'mm_liquidity') - "
                   "ARRAY['_coverage_history', '_coverage_buckets', '_overview_recovery']) ELSE status END AS status, "
                   "revision, jsonb_build_object('halted', recovery_state->'halt' = 'true'::jsonb, "
                   + publication_halt_fields() +
                   "'shutdown_pending', COALESCE(recovery_state->'halt' = 'true'::jsonb "
                   "AND recovery_state->>'halt_kind'='shutdown_pending' "
                   "AND COALESCE(recovery_state->>'reason', '')='', false), "
                   "'credential_operation_pending', COALESCE(jsonb_typeof(recovery_state->'credential_operation')='object', false), "
                   "'recovery_operation_pending', COALESCE(jsonb_typeof(recovery_state->'recovery_operation')='object', false), "
                   "'pending_mutations', COALESCE(recovery_state->'pending_mutations', '[]'::jsonb) "
                   "NOT IN ('[]'::jsonb, '{}'::jsonb, 'null'::jsonb), "
                   f"'start_requires_order_review', {_MM_START_REQUIRES_ORDER_REVIEW}, "
                   "'automatic_recovery', recovery_state->'automatic_recovery', "
                   "'profile_switch_pending', jsonb_typeof(recovery_state->'mm_profile_switch')='object') AS recovery_summary, "
                   "CASE WHEN jsonb_typeof(mm_session)='object' "
                   "THEN mm_session - 'catalogue' ELSE mm_session END AS mm_session, "
                   + _overview_policy_projection())
        checkpoint_join = (" LEFT JOIN public.bot_liquidity_checkpoints p ON p.bot_id=b.bot_id "
                           f"AND p.token=b.status->>'{_CHECKPOINT_REF}'")
        with self.engine.connect() as connection:
            def read_row(projection, tables, *, split=None):
                if split is None:
                    split = self._split_reader
                extra = observed_state.read_extras(publication) if split else ''
                record = connection.execute(text(f"""
                    SELECT {projection}{extra}, EXTRACT(EPOCH FROM (clock_timestamp() - b.heartbeat)) AS heartbeat_age_s,
                        EXTRACT(EPOCH FROM clock_timestamp()) AS database_now
                    FROM {tables} WHERE b.bot_id=:bot_id
                """), {"bot_id": self.bot_id}).mappings().first()

                # The migration standby and legacy schemas need no access to
                # candidate tables. On a split owner repeat the complete SELECT
                # so authority, reporting and heartbeat share a single snapshot.
                if not split and record and isinstance(record["status"], dict) and record["status"].get(observed_state.MODE_KEY):
                    self._split_reader = True
                    return read_row(projection, tables, split=True)
                return record

            if publication:
                row = read_row(columns, source)
            else:
                # The pending schema can only publish inline snapshots. If an
                # owner starts publishing references, the table is now visible.
                row = read_row('b.*', source) if self.checkpoint_schema_pending else None
                status = row['status'] if row else None
                if not self.checkpoint_schema_pending or (isinstance(status, dict) and status.get(_CHECKPOINT_REF)):
                    row = read_row('b.*, p.payload AS checkpoint_payload', source + checkpoint_join)
                    self.checkpoint_schema_pending = False
        if row is None:
            return None
        result = dict(row)
        checkpoint = result.pop('checkpoint_payload', None)
        if 'pulse_at' in result:
            observed_state.project(result)
            checkpoint = result.pop('display_checkpoint', None) or checkpoint
        if not publication and isinstance(result['status'], dict):
            status = result['status']
            status.pop(_CHECKPOINT_REF, None)
            if checkpoint:
                _restore_liquidity_checkpoint(status['mm_liquidity'], checkpoint)
        return result

    def read_reporting_history(self, environment):
        """Seed only stale observations at bootstrap, including after a clean owner release."""
        if environment not in ('demo', 'live'):
            return {}
        params = dict(bot=self.bot_id, environment=environment)
        scope = "b.bot_id=:bot AND b.status->'identity'->>'trading_environment'=:environment"
        with self.engine.connect() as db:
            # Migration standby and legacy installations may not have the display table.
            row = db.execute(text(f"""
                SELECT b.status->>'{observed_state.MODE_KEY}', b.status->'reporting'
                FROM public.bot_state b WHERE {scope}
            """), params).first()
            if not row:
                return {}
            mode, history = row
            if mode in (*observed_state.SPLIT_MODES, 'display'):
                history = db.scalar(text(f"""
                    SELECT p.display->'reporting' FROM public.bot_state b
                    JOIN public.bot_display_snapshots p ON {observed_state.OWNER_SCOPE}
                      AND (b.owner_uuid IS NULL OR p.owner_uuid=b.owner_uuid) {observed_state.DISPLAY_SCOPE}
                    WHERE {scope} AND b.status->>'{observed_state.MODE_KEY}'=:mode
                """), dict(params, mode=mode))
        if (not isinstance(history, dict) or not isinstance(history.get('accounts', []), list)
                or not all(isinstance(history.get(key, {}), dict) for key in ('positions', 'performance'))):
            return {}
        return dict(accounts=[a for a in history.get('accounts', [])
                              if isinstance(a, dict) and a.get('environment') == environment],
                    positions=history.get('positions', {}), performance=history.get('performance', {}),
                    active_connectors=[], active_account_bindings={}, current_position_connectors=[], ready_controller_ids=[])

    @trace_runtime('service.liquidity_restore')
    def read_liquidity_checkpoint(self):
        """Restore the published liquidity frame without decoding unrelated status or session data."""
        from hummingbot.model.db_migration.postgres.connection import connect_for_optional_observation

        statement = select(BotState.status['mm_liquidity'], BotLiquidityCheckpoint.payload,
                           BotState.status[observed_state.MODE_KEY].astext).outerjoin(
            BotLiquidityCheckpoint, (BotLiquidityCheckpoint.bot_id == BotState.bot_id)
            & (BotLiquidityCheckpoint.token == BotState.status[_CHECKPOINT_REF].astext),
        ).where(BotState.bot_id == self.bot_id)
        with connect_for_optional_observation(self.engine) as connection:
            row = connection.execute(statement).first()
            if row is None:
                return None
            if row[2] in (*observed_state.SPLIT_MODES, 'display'):
                # Only the private observer can import an older owner's
                # checkpoint. Public reads require the exact current owner.
                row = connection.execute(text("""
                    SELECT p.display->'mm_liquidity', p.checkpoint FROM public.bot_display_snapshots p
                    JOIN public.bot_state b ON b.bot_id=p.bot_id WHERE p.bot_id=:bot AND p.payload_version=1
                      AND p.session_id IS NOT DISTINCT FROM b.mm_session->>'id'
                      AND p.session_generation::text IS NOT DISTINCT FROM b.mm_session->>'generation'
                """), {'bot': self.bot_id}).first()
                if not row or not (row[0] or row[1]):
                    return None
                return _restore_liquidity_checkpoint(row[0] or {}, row[1])
        return _restore_liquidity_checkpoint(row[0], row[1])

    def ensure(self) -> None:
        with self.engine.begin() as connection:
            # Serialize identity creation as well as checking it; otherwise two
            # cold starts with different BOT_IDs could both observe an empty DB.
            connection.execute(text("SELECT pg_advisory_xact_lock(5215808413150596171)"))
            other = connection.execute(select(BotState.bot_id).where(BotState.bot_id != self.bot_id).limit(1)).first()
            if other:
                raise ControlConflict("This database already belongs to another BOT_ID; use its configured identity.",
                                      code="bot_identity_mismatch")
            connection.execute(insert(BotState).values(bot_id=self.bot_id).on_conflict_do_nothing())

    def control(self, *, expected_version: int, desired_state: Optional[str] = None,
                config_file_path: Optional[str] = None, config_type: Optional[str] = None) -> int:
        if not isinstance(expected_version, int) or expected_version < 0:
            raise ValueError("Control version must be a non-negative integer.")
        values = {"control_version": expected_version + 1}
        if desired_state is not None:
            if desired_state not in ("running", "stopped"):
                raise ValueError("Invalid desired state.")
            values["desired_state"] = desired_state
        if config_file_path is not None:
            if not config_file_path or config_type not in ("v1-strategy", "v2-script", "controller"):
                raise ValueError("A configuration requires a valid file identity and type.")
            values.update(config_file_path=config_file_path, config_type=config_type)
        if desired_state == "stopped" and config_file_path is None:
            # A cold CLI can spend seconds importing model dependencies. Load
            # them before locking the row needed by the owner's heartbeat.
            from hummingbot.core.mm_session import MMSession
        with self.engine.begin() as connection:
            conditions = [BotState.bot_id == self.bot_id, BotState.control_version == expected_version]
            row = connection.execute(select(BotState.mm_session, BotState.recovery_state, BotState.config_file_path).where(*conditions)
                                     .with_for_update()).mappings().first()
            if row is None:
                raise ControlConflict("Control version changed; read status and submit the intended command again.")
            recovery = row['recovery_state'] or {}
            if recovery.get("credential_operation"):
                raise ControlConflict("Wait for the connection operation to complete", code="credential_operation_in_progress")
            if recovery.get("recovery_operation"):
                raise ControlConflict("Wait for the recovery operation", code="recovery_operation_in_progress")
            reconciling = (recovery.get('automatic_recovery') or {}).get('phase') in (
                'reconciling', 'bootstrapping_recovery', 'waiting_for_readiness')
            if desired_state == 'running' and reconciling:
                raise ControlConflict('Wait for exchange order reconciliation', code='automatic_recovery_in_progress')
            if config_file_path is not None and row['mm_session']:
                # Scoped recovery needs the original session. Read pending intents
                # after locking its control row, including on a cold CLI process.
                pending = text("SELECT EXISTS (SELECT 1 FROM orders WHERE creation_pending AND config_file_path = :config)")
                if (reconciling or any(recovery.get(key) for key in ('halt', 'shutdown_incomplete', 'pending_mutations'))
                        or connection.scalar(pending, {'config': row['config_file_path']})):
                    raise ControlConflict('Wait for pending orders or complete Recovery before replacing the current MM configuration.',
                                          code='recovery_required')
            if desired_state == "running" and config_file_path is None:
                if row["config_file_path"] is None:
                    raise ControlConflict("A deployed configuration must be selected before starting.")
            bound = recovery.get("strategy_checkpoints", {}).get("life_mm_profiles.yaml", {}).get("mm_drawdown_policy")
            if bound is not None and desired_state != "stopped":
                raise ControlConflict("Armed MM drawdown requires admin MM commands; policy/scope changes need operator review.")
            if any(recovery.get(key) for key in ("spot_outflow", "listing_bootstrap")) and desired_state != "stopped":
                raise ControlConflict("Armed spot_outflow requires admin MM commands and its bound policy.")
            if (recovery.get('volatility_defense') or {}).get('pauses') and desired_state != 'stopped':
                raise ControlConflict('Active volatility pauses require admin MM commands and their bound YAML policy.',
                                      code='volatility_pause_policy_bound')
            if recovery.get('mm_profile_switch'):
                values["recovery_state"] = self._discard_profile_switch(connection, recovery)
            if config_file_path is not None:
                # An explicit legacy YAML selection replaces the MM intent.
                # Its former session must not keep future admin starts blocked.
                values["mm_session"] = None
            elif desired_state == "stopped" and row["mm_session"]:
                session = MMSession.model_validate(row["mm_session"])
                if session.status in ("preparing", "running"):
                    # The CLI and admin API share the same stop handshake:
                    # revoke this generation now; the owner confirms cleanup.
                    session.status = "stopping"
                    session.generation += 1
                    values["mm_session"] = session.model_dump(mode="json")
            from hummingbot.model.mm_event import record_transition
            record_transition(connection, self.bot_id, row["mm_session"], values.get("mm_session", row["mm_session"]),
                              expected_version + 1, source="cli")
            result = connection.execute(update(BotState).where(*conditions).values(**values)
                                        .returning(BotState.control_version)).scalar()
            if result is None:
                raise ControlConflict("Control version changed; read status and submit the intended command again.")
            return result

    @trace_runtime('service.checkpoint_write')
    def _write_liquidity_checkpoint(self, connection, token, payload, *, expected_token, basis=None):
        value = cast(bindparam('liquidity_checkpoint_payload', payload), JSONB)
        existing = select(BotLiquidityCheckpoint.bot_id).where(BotLiquidityCheckpoint.bot_id == self.bot_id)
        if expected_token is not None:
            target = existing.where(BotLiquidityCheckpoint.token == expected_token)
            if basis is not None:
                # Read authority without locking bot_state. Stage the common
                # update only for our previous reference and idle receipts.
                basis = basis.cte('publication_basis')
                target = target.where(select(basis.c.checkpoint_ref).where(
                    basis.c.checkpoint_ref == expected_token, ~basis.c.observation_pending).exists())
            statement = update(BotLiquidityCheckpoint).where(
                BotLiquidityCheckpoint.bot_id.in_(target.with_for_update(skip_locked=True)),
                BotLiquidityCheckpoint.token == expected_token,
            ).values(token=token, payload=value).returning(BotLiquidityCheckpoint.bot_id)
            if basis is not None:
                staged = statement.cte('staged_checkpoint')
                return connection.execute(select(
                    basis, select(staged.c.bot_id).exists().label('checkpoint_staged'))).mappings().first()
            return connection.execute(statement).first() is not None
        unlocked = existing.with_for_update(skip_locked=True).cte('liquidity_checkpoint_target')
        # The MVCC read distinguishes a missing row from a locked row. The
        # latter must not reach ON CONFLICT, which would wait for its writer.
        writable = select(literal(self.bot_id), literal(token), value).where(
            select(unlocked.c.bot_id).exists() | ~existing.exists())
        insert_checkpoint = insert(BotLiquidityCheckpoint).from_select(['bot_id', 'token', 'payload'], writable)
        statement = insert_checkpoint.on_conflict_do_update(
            index_elements=[BotLiquidityCheckpoint.bot_id],
            set_=dict(token=token, payload=insert_checkpoint.excluded.payload))
        return connection.execute(statement.returning(BotLiquidityCheckpoint.bot_id)).first() is not None

    @trace_runtime('service.publication')
    def publish(self, *, owner_uuid: str, owner_generation: int, version: int, status: dict,
                revision: Optional[str] = None, save_balances: bool = True, require_snapshot_session: bool = False,
                preserve_liquidity: bool = False, observed_at=None) -> bool:
        """Atomically publish only fresh authority; yield to financial writers.

        Optional projections run before the authority row is locked. Their
        writes remain speculative until a fresh, nonwaiting fence commits the
        status and receipt together. False also means contention: keep the old
        heartbeat and let the existing observer retry on its next cycle.
        """
        from sqlalchemy.exc import DataError, IntegrityError

        from hummingbot.core.reporting import current_accounts
        from hummingbot.model.account_balance_changes import save_session_cash_baseline
        from hummingbot.model.admin_reporting import save_daily_balances
        from hummingbot.model.admin_store import AdminStore
        from hummingbot.model.mm_event import record_guards

        split = self.reporting_mode in observed_state.SPLIT_MODES
        sampled = split or self.reporting_mode == 'display'
        if observed_at is None:
            observed_at = time.time()
        status.pop("daily_snapshot_error", None)
        status.pop("mm_history_error", None)
        # JSON adaptation may be expensive for a complete restart checkpoint.
        # Do it before taking the authority row lock used by financial writers
        # and Stop. Guard/error metadata is validated under the final row lock.
        custom_serializer = self.engine.dialect._json_serializer
        serialize = custom_serializer or partial(json.dumps, separators=(',', ':'), allow_nan=False)
        cached = self._published_checkpoint
        frame = None if sampled else status.get('mm_liquidity')
        checkpoint = ({key: value for key, value in frame.items() if key in _CHECKPOINT_FIELDS}
                      if isinstance(frame, dict) else {})
        payload = _serialize_checkpoint(checkpoint, serialize, pack=custom_serializer is None) if checkpoint else None
        unchanged = cached is not None and cached[1] == payload
        token = None
        base_status = {key: value for key, value in status.items() if key != _CHECKPOINT_REF}
        if checkpoint:
            base_status['mm_liquidity'] = {key: value for key, value in frame.items() if key not in _CHECKPOINT_FIELDS}
        if sampled:
            base_status = {key: value for key, value in base_status.items() if key not in observed_state.DISPLAY_KEYS}
            base_status[observed_state.MODE_KEY] = self.reporting_mode
            preserve_liquidity = False
        if split:
            details = observed_state.compact(base_status)
        prepared_status = serialize(base_status)
        with ExitStack() as fence_scope, self.engine.connect() as connection, connection.begin() as transaction:
            # Guard history needs its previous observation and session metadata.
            # Keep the archived catalogue on PostgreSQL and fence the complete
            # session with its digest, including changes to unprojected keys.
            guard_status = case((func.jsonb_typeof(BotState.status) == 'object',
                                 func.jsonb_build_object('mm_guard_observation',
                                                         BotState.status['mm_guard_observation'])),
                                else_=BotState.status).label('status')
            session = BotState.mm_session
            session_status = case((func.jsonb_typeof(session) == 'object', session.op('-')(text("'catalogue'"))),
                                  else_=session).label('mm_session')
            session_basis = func.sha256(func.jsonb_send(func.nullif(session, cast(text("'null'"), JSONB))),
                                        type_=LargeBinary)
            authority = (
                BotState.bot_id == self.bot_id, BotState.owner_uuid == owner_uuid,
                BotState.owner_generation == owner_generation, BotState.control_version == version,
                BotState.acknowledged_version <= version)
            halt_basis = BotState.recovery_state['halt']
            reference = BotState.status[_CHECKPOINT_REF].astext
            # Probe pending receipts in the same snapshot as authority. A new
            # command changing the version still invalidates the final fence.
            statement = select(guard_status, session_status, session_basis.label('session_basis'), BotState.desired_state,
                               halt_basis.label('halt_basis'), reference.label('checkpoint_ref'),
                               AdminStore.observation_pending(self.bot_id, version).label('observation_pending')).where(*authority)
            if payload is not None:
                checkpoint_exists = select(BotLiquidityCheckpoint.bot_id).where(
                    BotLiquidityCheckpoint.bot_id == BotState.bot_id, BotLiquidityCheckpoint.token == reference).exists()
                statement = statement.add_columns(checkpoint_exists.label('checkpoint_exists'))
            # On steady ticks the private checkpoint changes every second.
            # Combine the speculative write and probe, keeping the final
            # ownership fence separate from compression and checkpoint I/O.
            if payload is not None and cached and not unchanged and not save_balances:
                token = uuid4().hex
                try:
                    previous = self._write_liquidity_checkpoint(
                        connection, token, payload, expected_token=cached[0], basis=statement)
                except OperationalError as error:
                    if not _optional_statement_timeout(error):
                        raise
                    transaction.rollback()
                    return False
                if previous is not None and not previous['checkpoint_staged']:
                    if previous['checkpoint_ref'] == cached[0] and not previous['observation_pending']:
                        # Locked, missing or replaced. Never upsert through a
                        # failed compare-and-swap. Reprobe on the next tick.
                        self._published_checkpoint = None
                        transaction.rollback()
                        return False
                    token = None
            else:
                previous = connection.execute(statement).mappings().first()
            if previous is None or (previous['halt_basis'] is True and status.get('running') is True):
                transaction.rollback()
                return False
            if require_snapshot_session and not _publication_session_matches(status.get('mm_session'), previous['mm_session']):
                # A scheduled snapshot can predate a same-version rollover,
                # even when the database worker starts after the transition.
                transaction.rollback()
                return False

            def same_json(column, value, name):
                # Driver None represents both SQL NULL and JSON null. The
                # optimistic basis treats those like the detached Python read.
                if value is None:
                    return column.is_(None) | (column == cast(text("'null'"), JSONB))
                return column.is_not_distinct_from(cast(bindparam(name, serialize(value)), JSONB))

            # Encode comparisons before history can acquire an implicit FK lock.
            # The final fence returns no large JSON while holding authority.
            fence = select(BotState.bot_id).where(
                *authority,
                BotState.desired_state == previous['desired_state'],
                same_json(halt_basis, previous['halt_basis'], 'publication_halt_basis'),
                session_basis.is_not_distinct_from(previous['session_basis']),
                same_json(guard_status, previous['status'], 'publication_guard_basis'))
            previous_token = previous['checkpoint_ref']
            fence = fence.where(reference.is_not_distinct_from(previous_token))
            # Receipt and balance SQL may wait on their own tables. Never hold
            # the row needed by the recorder's FOR SHARE while doing that work.
            AdminStore.record_observation(connection, self.bot_id, version, status, previous)
            try:
                if save_balances and not status.get("reporting_unavailable"):
                    with connection.begin_nested():
                        if self.reporting_mode != 'outbox':
                            save_daily_balances(connection, current_accounts(status.get("reporting") or {}),
                                                status.get("reporting_timezone", "Asia/Ho_Chi_Minh"))
                        save_session_cash_baseline(connection, self.bot_id, previous["mm_session"], status)
            except (ValueError, TypeError, KeyError, OverflowError, DataError, IntegrityError, OperationalError) as error:
                if isinstance(error, OperationalError) and not _optional_statement_timeout(error):
                    raise
                status["daily_snapshot_error"] = type(error).__name__

            # Write and TOAST private history on its own row before the
            # ownership fence. If the fence loses, roll back both publications.
            if unchanged and cached[0] == previous_token and previous['checkpoint_exists']:
                token = previous_token
            elif payload is not None and token is None:
                token = uuid4().hex
                try:
                    written = self._write_liquidity_checkpoint(
                        connection, token, payload, expected_token=previous_token if previous['checkpoint_exists'] else None)
                except OperationalError as error:
                    if not _optional_statement_timeout(error):
                        raise
                    written = False
                if not written:
                    transaction.rollback()
                    return False

            # Guard history inserts may take an implicit FK KEY SHARE on
            # BotState even before the final write. Keep those after the checkpoint.
            try:
                record_guards(connection, self.bot_id, previous["mm_session"], previous["status"] or {}, status, version)
            except (ValueError, TypeError, KeyError, AttributeError, OverflowError, DataError, IntegrityError, OperationalError) as error:
                if isinstance(error, OperationalError) and not _optional_statement_timeout(error):
                    raise
                status["mm_guard_observation"] = (previous["status"] or {}).get("mm_guard_observation")
                status["mm_history_error"] = "guard_history_unavailable"

            # SKIP LOCKED avoids joining an exclusive-lock wait queue in front
            # of compatible financial readers. Recheck both authority and the
            # optimistic guard/session basis after all speculative work.
            # Update in the same statement so the row lock does not span a
            # separate client round trip before writing the heartbeat.
            metadata = {key: status[key] for key in
                        ("mm_guard_observation", "mm_history_error", "daily_snapshot_error") if key in status}
            if token is not None:
                metadata[_CHECKPOINT_REF] = token
            value = cast(bindparam("prepared_status_json", prepared_status), JSONB).op("||")(
                cast(bindparam("publication_status_metadata", serialize(metadata)), JSONB))
            if preserve_liquidity and frame is None:
                # Publication can precede a successful observer restore.
                # Retain the frame and its token together for the same session.
                liquidity = BotState.status['mm_liquidity']
                retained = func.jsonb_build_object('mm_liquidity', liquidity, '_liquidity_retained', True)
                if previous_token is not None:
                    retained = retained.op('||')(func.jsonb_build_object(_CHECKPOINT_REF, previous_token))
                value = case((liquidity['session_id'].astext == session['id'].astext,
                              value.op('||')(retained)), else_=value)
            if split:
                fence = observed_state.pulse_target(
                    fence, bot_id=self.bot_id, owner_uuid=owner_uuid, owner_generation=owner_generation,
                    version=version, revision=revision, observed_at=observed_at, details=details)
            target = fence.with_for_update(skip_locked=True).cte('publication_target')
            # A local recorder can obtain the financial fence first. Hold
            # this slot through COMMIT, with optional SQL already completed.
            if not self.publication_fence.acquire(blocking=False):
                transaction.rollback()
                return False
            fence_scope.callback(self.publication_fence.release)
            if split:
                result = observed_state.publish_pulse(connection, target, value, version, revision)
            else:
                result = connection.execute(update(BotState).where(
                    BotState.bot_id == target.c.bot_id,
                ).values(acknowledged_version=version, heartbeat=text("clock_timestamp()"), status=value,
                         revision=revision).returning(BotState.bot_id)
                    .execution_options(ownership_row_writer='publication')).first()
            if not result:
                transaction.rollback()
                return False
        # Reuse only a payload whose reference was durably published by us.
        self._published_checkpoint = (token, payload) if token is not None else None
        if (self.reporting_mode == 'outbox' and save_balances
                and not status.get('reporting_unavailable') and not status.get('daily_snapshot_error')):
            from hummingbot.model.reporting_outbox import accept
            try:
                if not accept(self, owner_uuid=owner_uuid, owner_generation=owner_generation,
                              version=version, status=status):
                    status['daily_snapshot_error'] = 'capture_deferred'
            except Exception as error:
                # Control has already committed. Retry just the optional sample.
                status['daily_snapshot_error'] = type(error).__name__
        return True

    def request_mm_session(self, *, action, expected_version, catalogue=None, request=None,
                           current_session_id=None, rng=None, connection=None, principal=None, source="control",
                           prepare_switch=False):
        from random import SystemRandom

        from hummingbot.core.mm_session import MMSession, MMSessionRequest
        if action not in ("start", "switch", "stop") or type(expected_version) is not int or expected_version < 0:
            raise ValueError("Invalid MM action or control version")
        if action != "stop" and (catalogue is None or request is None):
            raise ValueError("Start/switch require a catalogue and session request")
        with (self.engine.begin() if connection is None else nullcontext(connection)) as connection:
            row = connection.execute(select(BotState).where(BotState.bot_id == self.bot_id).with_for_update()).mappings().first()
            if row is None or row["control_version"] != expected_version:
                raise ControlConflict("Control version changed", code="control_version_changed")
            recovery = row["recovery_state"] or {}
            if recovery.get("credential_operation"):
                raise ControlConflict("Wait for the connection operation to complete", code="credential_operation_in_progress")
            if recovery.get("recovery_operation"):
                raise ControlConflict("Wait for the recovery operation", code="recovery_operation_in_progress")
            if action != 'stop' and recovery.get("halt"):
                raise ControlConflict("Recovery HALT must be resolved before starting another session", code="recovery_required")
            if action != 'stop' and recovery.get('pending_mutations'):
                raise ControlConflict('Wait for the pending account change before starting or switching sessions.',
                                      code='recovery_required')
            if action == 'start' and row['desired_state'] == 'stopped' and row['mm_session'] and connection.scalar(text(
                    f'SELECT {_MM_START_REQUIRES_ORDER_REVIEW} FROM public.bot_state b WHERE b.bot_id=:bot_id'),
                    {'bot_id': self.bot_id}):
                raise ControlConflict('Review the uncertain order in its original session before starting another.',
                                      code='recovery_required')
            automatic_phase = (recovery.get('automatic_recovery') or {}).get('phase')
            if (action != 'stop' and automatic_phase in ('reconciling', 'bootstrapping_recovery', 'waiting_for_readiness')
                    and not (action == 'start' and row['desired_state'] == 'stopped' and automatic_phase == 'bootstrapping_recovery')):
                raise ControlConflict('Wait for exchange order reconciliation', code='automatic_recovery_in_progress')
            current = MMSession.model_validate(row["mm_session"]) if row["mm_session"] else None
            if action != 'stop' and recovery.get('mm_profile_switch'):
                raise ControlConflict('Wait for the requested profile to finish preparing', code='profile_switch_in_progress')
            if action == "start":
                if row["desired_state"] == "running" or (current and current.status in ("preparing", "running", "stopping")):
                    raise ControlConflict("An active strategy/session must be stopped or explicitly switched", code="session_active")
            elif current is None or current.id != current_session_id:
                raise ControlConflict("Current MM session identity changed", code="session_changed")
            bound = recovery.get("strategy_checkpoints", {}).get("life_mm_profiles.yaml", {}).get("mm_drawdown_policy")
            if action != "stop" and bound is not None and bound != catalogue.drawdown_policy():
                raise ControlConflict("Drawdown policy/scope is already bound; operator-reviewed maintenance is required to change it", code="drawdown_policy_bound")
            bootstrap = recovery.get("listing_bootstrap")
            if action != "stop" and bootstrap is not None and bootstrap.get("policies") != catalogue.bootstrap_policies():
                raise ControlConflict("listing_bootstrap policy is already bound; operator-reviewed maintenance is required", code="bootstrap_policy_bound")
            outflow = recovery.get("spot_outflow")
            if action != "stop" and outflow is not None:
                if outflow.get("policy") != catalogue.outflow_policy():
                    raise ControlConflict("spot_outflow policy is already bound; operator-reviewed maintenance is required to change it", code="outflow_policy_bound")
                try:
                    limit_enabled = checkpoint_buy_limit_enabled(outflow)
                except ValueError:
                    raise ControlConflict("Invalid Spot BUY limit switch", code="outflow_policy_bound") from None
                if not limit_enabled and catalogue.bootstrap_policies():
                    raise ControlConflict("Listing bootstrap requires a Spot BUY limit", code="outflow_limit_required")
            if action == "stop":
                current.status = "stopping"
                current.generation += 1
                effective = current
            else:
                if action == "switch" and current.status not in ("preparing", "running"):
                    raise ControlConflict("Only an active MM session can be switched", code="session_not_active")
                effective = MMSession.create(catalogue, MMSessionRequest.model_validate(request),
                                             rng=rng or SystemRandom(), volatility_checkpoint=recovery.get('volatility_defense'))
            values = {"control_version": expected_version + 1, "mm_session": effective.model_dump(mode="json"),
                      "desired_state": "stopped" if action == "stop" else "running"}
            if action != "stop":
                values.update(config_type="mm-session", config_file_path="life_mm_profiles.yaml")
            if (action == 'switch' and prepare_switch and current.status == 'running'
                    and row['desired_state'] == 'running' and current.request.market_mode == effective.request.market_mode
                    and current.catalogue == effective.catalogue):
                # The pending receipt reserves the next version. The current
                # session and version continue to authorize its native orders.
                pending = dict(version=expected_version, session_id=current.id, generation=current.generation,
                               target=effective.model_dump(mode='json', exclude={'catalogue'}), principal=principal,
                               source=source, queued_at=float(connection.scalar(select(func.extract('epoch', func.clock_timestamp())))))
                connection.execute(update(BotState).where(BotState.bot_id == self.bot_id).values(
                    recovery_state={**recovery, 'mm_profile_switch': pending}))
                return {"control_version": expected_version + 1, "session_id": effective.id, "generation": effective.generation}
            if recovery.get('mm_profile_switch'):
                values['recovery_state'] = self._discard_profile_switch(connection, recovery)
            from hummingbot.model.mm_event import record_transition
            record_transition(connection, self.bot_id, row["mm_session"], values["mm_session"], expected_version + 1,
                              source=source, principal=principal)
            connection.execute(update(BotState).where(BotState.bot_id == self.bot_id).values(**values))
            return {"control_version": expected_version + 1, "session_id": effective.id, "generation": effective.generation}

    def _discard_profile_switch(self, connection, recovery, *, error=None):
        from hummingbot.model.admin_command import AdminCommand

        remaining = dict(recovery)
        pending = remaining.pop('mm_profile_switch')
        connection.execute(update(AdminCommand).where(
            AdminCommand.bot_id == self.bot_id, AdminCommand.action == 'switch',
            AdminCommand.session_id == pending['target']['id'], AdminCommand.effective_version == pending['version'] + 1,
            AdminCommand.status.in_(('accepted', 'applying'))).values(
                status='failed' if error else 'superseded', error=error or 'newer_control_version',
                updated_at=func.clock_timestamp()))
        return remaining

    def finish_profile_switch(self, *, owner_uuid, owner_generation, target_id, error=None, advisory_lock=None,
                              halt_pending=None, candle_deadline=None, guards_ready=None, return_observation=False):
        """Settle a switch. The observer can request the state written by a successful promotion."""
        from hummingbot.core.mm_session import PROFILE_SWITCH_PREPARE_SECONDS, MMSession
        from hummingbot.model.mm_event import record_transition

        with self.engine.begin() as connection:
            condition = (BotState.bot_id == self.bot_id, BotState.owner_uuid == owner_uuid,
                         BotState.owner_generation == owner_generation)
            locked = select(BotState.control_version, BotState.desired_state, BotState.mm_session,
                            BotState.recovery_state).where(*condition).with_for_update().cte('locked_switch').prefix_with(
                                'MATERIALIZED', dialect='postgresql')
            # Take the timestamp only after taking the row lock. The worker
            # proves the dedicated owner's advisory lock from its own session.
            database_clock = func.extract('epoch', func.clock_timestamp())
            statement = select(locked, database_clock.label('database_now'))
            if advisory_lock is not None:
                statement = statement.add_columns(case((advisory_lock, True), else_=False).label('owns_lock'))
            row = connection.execute(statement.execution_options(ownership_row_writer='profile_switch')).mappings().first()
            if row is not None and advisory_lock is not None and not row['owns_lock']:
                return False
            recovery = (row['recovery_state'] or {}) if row is not None else {}
            pending = recovery.get('mm_profile_switch')
            if not owner_uuid or not pending or pending['target']['id'] != target_id:
                return False
            session = row['mm_session'] or {}
            if (row['control_version'], session.get('id'), session.get('generation')) != (
                    pending['version'], pending['session_id'], pending['generation']) or row['desired_state'] != 'running' or session.get('status') != 'running':
                error = error or 'session_changed'
            automatic = (recovery.get('automatic_recovery') or {}).get('phase')
            if (any(recovery.get(key) for key in ('halt', 'pending_mutations', 'credential_operation', 'recovery_operation'))
                    or automatic in ('reconciling', 'bootstrapping_recovery', 'waiting_for_readiness')
                    or (halt_pending is not None and halt_pending())):
                error = error or 'recovery_required'
            now = float(row['database_now'])
            prepare_deadline = pending['queued_at'] + PROFILE_SWITCH_PREPARE_SECONDS
            session_deadline = min((session[key] for key in ('expires_at', 'step_expires_at') if session.get(key) is not None),
                                   default=float('inf'))
            if now >= session_deadline:
                error = error or 'session_changed'
            elif now >= prepare_deadline:
                error = error or 'profile_preparation_unavailable'
            if not error:
                if ((candle_deadline is not None and now >= candle_deadline)
                        or (guards_ready is not None and not guards_ready())):
                    return None  # A fresh sample can still promote the same pending request.
                target = {**pending['target'], 'catalogue': session['catalogue']}
                if recovery.get('volatility_defense') is not None:
                    from hummingbot.core.volatility_defense import VolatilityCheckpoint

                    # A pause can be committed after the API accepted the switch.
                    checkpoint = VolatilityCheckpoint.model_validate(recovery['volatility_defense'])
                    if checkpoint.pauses:
                        prepared = MMSession.model_validate(target)
                        try:
                            checkpoint.compatible_profiles(prepared.catalogue, prepared.request.market_mode, [prepared.profile_id])
                        except ControlConflict as conflict:
                            error = conflict.code
            if error:
                values = {'recovery_state': self._discard_profile_switch(connection, recovery, error=error)}
            else:
                version = row['control_version'] + 1
                record_transition(connection, self.bot_id, session, target, version,
                                  source=pending['source'], principal=pending['principal'])
                values = dict(control_version=version, mm_session=target,
                              recovery_state={key: value for key, value in recovery.items() if key != 'mm_profile_switch'})
            write = update(BotState).where(*condition).values(**values)
            if advisory_lock is not None:
                write = write.where(advisory_lock)
            if not error:
                # History writes can also wait. Enforce each deadline on the
                # update so a late promotion rolls back with its history.
                promotion_deadline = min(prepare_deadline, session_deadline)
                if candle_deadline is not None:
                    promotion_deadline = min(promotion_deadline, candle_deadline)
                write = write.where(database_clock < promotion_deadline)
            observation = None
            if return_observation and not error:
                observation = connection.execute(write.returning(*BOT_STATE_OBSERVATION_COLUMNS)).mappings().first()
                updated = observation is not None
            else:
                updated = connection.execute(write).rowcount == 1
            if not updated or (not error and halt_pending is not None and halt_pending()):
                # Roll back the command status or session history along with the switch.
                stale_candles = (not updated and not error and candle_deadline is not None
                                 and connection.scalar(select(database_clock)) >= candle_deadline)
                connection.rollback()
                return None if stale_candles else False
            if not error and guards_ready is not None and not guards_ready():
                connection.rollback()
                return None
            return dict(observation) if observation is not None else not error

    def update_mm_session(self, *, owner_uuid, owner_generation, version, session_id, generation, change,
                          risk_change=None, advisory_lock=None, halt_pending=None, rollover_pending=None,
                          return_observation=False, review_order_id=None):
        """Apply the session update, optionally returning the committed observer row with it."""
        from hummingbot.core.mm_session import MMSession
        with self.engine.begin() as connection:
            locked = select(BotState.mm_session, BotState.recovery_state, BotState.config_file_path, BotState.desired_state).where(
                BotState.bot_id == self.bot_id, BotState.owner_uuid == owner_uuid,
                BotState.owner_generation == owner_generation, BotState.control_version == version,
            ).with_for_update().cte("locked_session").prefix_with("MATERIALIZED", dialect="postgresql")
            # Evaluate the clock only after the CTE produces the locked row.
            statement = select(locked, func.extract("epoch", func.clock_timestamp()).label("database_now"))
            if advisory_lock is not None:
                statement = statement.add_columns(case((advisory_lock, True), else_=False).label("owns_lock"))
            row = connection.execute(statement.execution_options(ownership_row_writer="session_update")).mappings().first()
            if row is None or not owner_uuid or not row["mm_session"]:
                raise ControlConflict("MM session owner/control version changed")
            if advisory_lock is not None and not row["owns_lock"]:
                raise ControlConflict("MM session advisory lock was lost")
            session = MMSession.model_validate(row["mm_session"])
            if session.id != session_id or session.generation != generation:
                raise ControlConflict("MM session or random step changed")
            now = float(row["database_now"])
            if review_order_id is not None:
                from hummingbot.core.recovery import bootstrap_order_review
                from hummingbot.model.order import Order
                from hummingbot.model.runtime_journal import SubmissionAttempt

                if (session.status != 'preparing' or row['desired_state'] != 'running'
                        or (halt_pending is not None and halt_pending())
                        or bootstrap_order_review(row['recovery_state'] or {}) != review_order_id):
                    raise ControlConflict('Startup no longer requires the reviewed order stop.')
                pending = select(Order.id).join(SubmissionAttempt, SubmissionAttempt.order_id == Order.id).where(
                    Order.id == review_order_id, Order.config_file_path == row['config_file_path'], Order.market == 'okx',
                    Order.creation_pending.is_(True), Order.exchange_order_id.is_(None),
                    Order.last_status.in_(('PendingBuy', 'PendingSell')),
                    SubmissionAttempt.state == 'uncertain', SubmissionAttempt.deadline_ms < int(now * 1000),
                    SubmissionAttempt.context['session'][0].astext == session.id)
                if connection.scalar(pending) is None:
                    raise ControlConflict('The order no longer needs an expired Spot order review.')
            change(session, now)
            activating = session.status in ("preparing", "running")
            if activating and ((row["recovery_state"] or {}).get("halt") or (halt_pending is not None and halt_pending())):
                raise ControlConflict("Recovery HALT blocks session activation or a new draw")
            rolling = activating and session.step_index != row['mm_session'].get('step_index', 0)
            if rolling and (row['recovery_state'] or {}).get('pending_mutations'):
                raise ControlConflict('Wait for the pending account change before advancing the Random step.',
                                      code='recovery_required')
            if rolling and session.has_volatility_pause(row['recovery_state'] or {}):
                raise ControlConflict('Wait for volatility recovery before advancing the Random step.', code='volatility_pause_active')
            values = {"mm_session": session.model_dump(mode="json")}
            if risk_change is not None:
                from copy import deepcopy
                recovery = deepcopy(row["recovery_state"] or {})
                risk_change(recovery, session, now)
                values["recovery_state"] = recovery
            if session.status in ("stopping", "stopped", "expired"):
                values["desired_state"] = "stopped"
            from hummingbot.model.mm_event import record_transition
            record_transition(connection, self.bot_id, row["mm_session"], values["mm_session"], version)
            write = update(BotState).where(BotState.bot_id == self.bot_id).values(**values)
            if advisory_lock is not None:
                write = write.where(advisory_lock)
            observation = None
            if return_observation:
                observation = connection.execute(write.returning(*BOT_STATE_OBSERVATION_COLUMNS)).mappings().first()
                updated = observation is not None
            else:
                updated = connection.execute(write).rowcount == 1
            if not updated:
                raise ControlConflict("MM session advisory lock was lost")
            if activating and halt_pending is not None and halt_pending():
                raise ControlConflict("Recovery HALT blocks session activation or a new draw")
            if rolling and rollover_pending is not None and rollover_pending():
                # A controller may have observed the breach while this transaction held the row.
                raise ControlConflict('The current controller is still initializing or recovering.')
            return (session, dict(observation)) if observation is not None else session
