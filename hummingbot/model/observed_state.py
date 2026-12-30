"""PostgreSQL read boundary for optional, generation-scoped status publications."""
import json
import time
from functools import partial

from sqlalchemy import text

from hummingbot.model.db_migration.postgres.connection import connect_for_optional_observation

DISPLAY_KEYS = frozenset(('mm_liquidity', 'mm_overview', 'balances', 'reporting', 'funding_sync', 'mm_markets'))
PULSE_KEYS = frozenset(('availability', 'mm_drawdown', 'spot_outflow'))
SPLIT_MODES = ('split', 'outbox')
MODE_KEY = '_reporting_mode'

# Callers use alias b for the authority row. An expired or absent pulse has
# no fallback to the timestamp written by a previous owner.
OWNER_SCOPE = """p.bot_id=b.bot_id AND p.owner_generation=b.owner_generation
    AND p.control_version=b.control_version AND p.revision IS NOT DISTINCT FROM b.revision"""
MATCH = OWNER_SCOPE + " AND p.owner_uuid=b.owner_uuid"
PULSE = f"(SELECT p.observed_at FROM public.bot_owner_pulses p WHERE {MATCH})"
# A same-version profile handoff can change step and phase without changing
# session ID. Compare the precise captured session, excluding the large catalogue.
SESSION = """CASE WHEN jsonb_typeof(b.mm_session)='object'
    THEN b.mm_session - 'catalogue' ELSE 'null'::jsonb END"""
LIFECYCLE = "jsonb_build_object('running', b.status->'running', 'phase', b.status->'phase')"
DISPLAY_SCOPE = f"""
    AND p.session_id IS NOT DISTINCT FROM b.mm_session->>'id'
    AND p.session_generation::text IS NOT DISTINCT FROM b.mm_session->>'generation'
    AND p.display->'_session' = {SESSION} AND p.display->'_lifecycle' = {LIFECYCLE} AND p.payload_version=1"""
DISPLAY_MATCH = MATCH + DISPLAY_SCOPE
FRESH = "p.captured_at BETWEEN statement_timestamp() - interval '5 seconds' AND statement_timestamp()"
# A host clock slightly ahead of PostgreSQL must not suppress every pulse.
# Keep the older bound from both clocks, including time spent queued on the host.
# Never re-date a delayed sample to the time the worker happened to run.
SAMPLE_TIME = "LEAST(to_timestamp(:stamp), statement_timestamp() - :age * interval '1 second')"


def read_extras(public):
    private = '' if public else f""", (SELECT p.checkpoint FROM public.bot_display_snapshots p
        WHERE {DISPLAY_MATCH} AND {FRESH} AND jsonb_typeof(p.display->'mm_liquidity')='object') AS display_checkpoint"""
    return f""", {PULSE} AS pulse_at,
        (SELECT p.details FROM public.bot_owner_pulses p WHERE {MATCH}) AS pulse_details,
        (SELECT p.display FROM public.bot_display_snapshots p WHERE {DISPLAY_MATCH} AND {FRESH}) AS display_data
        {private}"""


def project(row):
    status = row['status']
    mode = status.pop(MODE_KEY, None) if isinstance(status, dict) else None
    if mode not in (*SPLIT_MODES, 'display'):
        row.pop('display_checkpoint', None)
    if mode in SPLIT_MODES:
        row['heartbeat'] = row.get('pulse_at')
        row['heartbeat_age_s'] = (float(row['database_now']) - row['heartbeat'].timestamp()
                                  if row['heartbeat'] is not None else None)
        pulse = row.get('pulse_details') or {}
        status.update({k: v for k, v in pulse.items() if k in PULSE_KEYS})
        if isinstance(status.get('engine'), dict):
            for key in ('uptime', 'connectors'):
                if key in pulse:
                    status['engine'][key] = pulse[key]
    if mode in (*SPLIT_MODES, 'display'):
        display = row.get('display_data')
        if display is None:
            status['reporting_unavailable'] = True
        else:
            status.update({k: v for k, v in display.items() if k in DISPLAY_KEYS})
    for key in ('pulse_at', 'pulse_details', 'display_data'):
        row.pop(key, None)


def control_heartbeat(db, row):
    """Called for rows already locked by a control transaction."""
    if row and isinstance(row['status'], dict) and row['status'].get(MODE_KEY) in SPLIT_MODES:
        row = dict(row)
        row['heartbeat'] = db.scalar(text(f"""
            SELECT {PULSE} FROM public.bot_state b WHERE b.bot_id=:bot_id
            AND b.owner_uuid=:owner_uuid AND b.owner_generation=:owner_generation
            AND b.control_version=:control_version
        """), {key: row[key] for key in ('bot_id', 'owner_uuid', 'owner_generation', 'control_version')})
    return row


def compact(status):
    """Keep control proofs on bot_state, independent of display and pulse data."""
    details = {key: status.pop(key) for key in PULSE_KEYS if key in status}
    if isinstance(status.get('engine'), dict):
        status['engine'] = status['engine'].copy()
        for key in ('uptime', 'connectors'):
            if key in status['engine']:
                details[key] = status['engine'].pop(key)
    # The locked outflow control reads this proof on a stopped session.
    if not status.get('running') and 'spot_outflow' in details:
        status['spot_outflow'] = details['spot_outflow']
    return details


def publish_display(store, frame):
    from hummingbot.model.bot_state_store import _CHECKPOINT_FIELDS, _serialize_checkpoint

    data = {key: value for key, value in frame['display'].items() if key in DISPLAY_KEYS}
    liquidity = data.get('mm_liquidity')
    history = {}
    if isinstance(liquidity, dict):
        history = {key: value for key, value in liquidity.items() if key in _CHECKPOINT_FIELDS}
        data['mm_liquidity'] = {key: value for key, value in liquidity.items() if key not in _CHECKPOINT_FIELDS}
    encode = partial(json.dumps, separators=(',', ':'), allow_nan=False, default=str)
    session = frame['session'] or {}
    data['_lifecycle'] = frame['lifecycle']
    data['_session'] = ({k: v for k, v in session.items() if k != 'catalogue'}
                        if frame['session'] is not None else None)
    params = {key: frame[key] for key in ('owner_uuid', 'owner_generation', 'version', 'revision', 'sequence')}
    params.update(bot=store.bot_id, session=session.get('id'), generation=session.get('generation'),
                  missing_liquidity=liquidity is None,
                  data=encode(data), history=_serialize_checkpoint(history, encode, pack=True) if history else None)
    with connect_for_optional_observation(store.engine) as db, db.begin():
        db.exec_driver_sql("SET LOCAL lock_timeout='50ms'; SET LOCAL statement_timeout='500ms'")
        # A stopped or replaced producer cannot overwrite a new owner's frame.
        # Never hold the authority lock while encoding or waiting on the display.
        params.update(stamp=frame['captured_at'], age=time.time() - frame['captured_at'])
        if not 0 <= params['age'] <= 5:
            return False
        installed = db.scalar(text(f"""
            INSERT INTO public.bot_display_snapshots AS old
              (bot_id, owner_uuid, owner_generation, control_version, revision, session_id, session_generation,
               sequence, captured_at, payload_version, display, checkpoint)
            VALUES (:bot,:owner_uuid,:owner_generation,:version,:revision,:session,:generation,
                    :sequence,{SAMPLE_TIME},1,CAST(:data AS jsonb),CAST(:history AS jsonb))
            ON CONFLICT (bot_id) DO UPDATE SET
              owner_uuid=excluded.owner_uuid, owner_generation=excluded.owner_generation,
              control_version=excluded.control_version, revision=excluded.revision, session_id=excluded.session_id,
              session_generation=excluded.session_generation, sequence=excluded.sequence, captured_at=excluded.captured_at,
              payload_version=1, display=excluded.display,
              -- A cold recovery can publish several times before the observer restores.
              -- Keep the previous frame private, never as current display data.
              checkpoint=CASE WHEN :missing_liquidity AND old.payload_version=1 AND old.session_id=excluded.session_id
                 AND old.session_generation=excluded.session_generation
                THEN CASE WHEN jsonb_typeof(old.display->'mm_liquidity')='object'
                     THEN (old.display->'mm_liquidity') || COALESCE(old.checkpoint,jsonb_build_object())
                     ELSE old.checkpoint END
                ELSE excluded.checkpoint END
            WHERE old.owner_generation < excluded.owner_generation OR
              (old.owner_generation=excluded.owner_generation AND old.owner_uuid=excluded.owner_uuid
               AND old.sequence < excluded.sequence)
            RETURNING captured_at
        """), params)
        if installed is None:
            return False
        if not db.scalar(text(f"""
            SELECT 1 FROM public.bot_state b WHERE bot_id=:bot AND owner_uuid=:owner_uuid
             AND owner_generation=:owner_generation AND control_version=:version
             AND revision IS NOT DISTINCT FROM :revision
             AND {LIFECYCLE} = CAST(:lifecycle AS jsonb)
             AND {SESSION} = CAST(:session_scope AS jsonb)
             AND to_timestamp(:stamp) <= clock_timestamp()+interval '5 seconds'
             AND :installed BETWEEN clock_timestamp()-interval '5 seconds' AND clock_timestamp()
             FOR SHARE SKIP LOCKED
        """), dict(params, installed=installed, session_scope=encode(data['_session']), lifecycle=encode(data['_lifecycle']))):
            db.rollback()
            return False
        return True


def pulse_target(fence, *, bot_id, owner_uuid, owner_generation, version, revision, observed_at, details):
    """Stage the pulse before acquiring the final authority lock, in the same statement."""
    from sqlalchemy import Text, select

    # A slow consumer must not hold up the financial fence. Probe an existing
    # row with SKIP LOCKED. The outer transaction rolls back if authority moved.
    # Compare source timestamps too. Replaying the same capture must not renew
    # an adjusted heartbeat just because a later statement has a different clock.
    stage = text(f"""
        INSERT INTO public.bot_owner_pulses AS old
            (bot_id,owner_uuid,owner_generation,control_version,revision,observed_at,details)
        SELECT :bot,:owner,:generation,:pulse_version,:pulse_revision,sample,CAST(:details AS jsonb)
        FROM (SELECT {SAMPLE_TIME} AS sample) observed
        WHERE :age BETWEEN 0 AND 5 AND sample BETWEEN clock_timestamp()-interval '5 seconds' AND clock_timestamp()
          AND to_timestamp(:stamp) <= clock_timestamp()+interval '5 seconds'
          AND (NOT EXISTS (SELECT FROM public.bot_owner_pulses WHERE bot_id=:bot)
               OR EXISTS (SELECT FROM public.bot_owner_pulses WHERE bot_id=:bot FOR UPDATE SKIP LOCKED))
        ON CONFLICT (bot_id) DO UPDATE SET owner_uuid=excluded.owner_uuid, owner_generation=excluded.owner_generation,
            control_version=excluded.control_version, revision=excluded.revision, observed_at=excluded.observed_at,
            details=excluded.details
        WHERE old.owner_generation < excluded.owner_generation OR
              (old.owner_generation=excluded.owner_generation AND old.owner_uuid=excluded.owner_uuid
               AND old.observed_at < excluded.observed_at
               AND (NOT (old.details ? '_source_time') OR (old.details->>'_source_time')::double precision < :stamp))
        RETURNING bot_id
    """).bindparams(bot=bot_id, owner=owner_uuid, generation=owner_generation,
                    pulse_version=version, pulse_revision=revision, stamp=observed_at, age=time.time() - observed_at,
                    details=json.dumps(dict(details, _source_time=observed_at), allow_nan=False)).columns(bot_id=Text).cte('pulse')
    return fence.where(select(stage.c.bot_id).exists())


def publish_pulse(db, target, value, version, revision):
    """The control update and pulse share a transaction and the original fence."""
    from sqlalchemy import or_, select, update

    from hummingbot.model.bot_state import BotState

    # An unchanged heartbeat may lock but must never rewrite the authority row.
    changed = (update(BotState).where(BotState.bot_id == target.c.bot_id,
                                      or_(BotState.status.is_distinct_from(value),
                                          BotState.acknowledged_version != version,
                                          BotState.revision.is_distinct_from(revision),
                                          BotState.heartbeat.is_not(None)))
               .values(status=value, acknowledged_version=version, revision=revision, heartbeat=None)
               .returning(BotState.bot_id).cte('control_update'))
    return db.execute(select(target.c.bot_id).add_cte(changed)
                      .execution_options(ownership_row_writer='publication')).first()
