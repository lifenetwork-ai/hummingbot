"""Durable native financial work and immutable exchange submission attempts.

No historical backfill is inferred by creating these tables. Existing position
rows remain the baseline accepted by the normal, fenced startup reconciliation.
"""
import hashlib
import json
import math
from decimal import Decimal

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    Index,
    Sequence,
    Text,
    UniqueConstraint,
    and_,
    func,
    or_,
    select,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB

from hummingbot.model import HummingbotBase

PREPARED_NO_TRANSPORT = 'prepared_no_transport'
UNDISPATCHED = 'undispatched'
_MAX_CHECKPOINT_POSITIONS = 100


class RuntimeJournal(HummingbotBase):
    __tablename__ = 'runtime_journal'
    __table_args__ = (UniqueConstraint('event_key'),
                      Index('idx_runtime_journal_kind_applied_id', 'kind', 'applied', 'id'),
                      Index('idx_runtime_journal_order_id_id', 'order_id', 'id'))

    id = Column(BigInteger, Sequence('seq_runtime_journal_id'), primary_key=True, nullable=False)
    event_key = Column(Text, nullable=False)
    kind = Column(Text, nullable=False)
    order_id = Column(Text)
    applied = Column(Boolean, nullable=False)
    payload = Column(JSONB().with_variant(JSON(), 'sqlite'), nullable=False)


class SubmissionAttempt(HummingbotBase):
    __tablename__ = 'submission_attempts'
    __table_args__ = (Index('idx_submission_attempts_state_order_id', 'state', 'order_id'),)

    order_id = Column(Text, primary_key=True, nullable=False)
    state = Column(Text, nullable=False)
    context = Column(JSONB().with_variant(JSON(), 'sqlite'), nullable=False)
    payload_hash = Column(Text)
    deadline_ms = Column(BigInteger)
    receipt = Column(JSONB().with_variant(JSON(), 'sqlite'))


def undispatched_payload(market, side, payload_hash, deadline_ms):
    """Bind the originating before-REST callback's proof to the exact send marker."""
    return dict(market=market, side=side, payload_hash=payload_hash, deadline_ms=deadline_ms)


def unsettled_attempt_state():
    # Indexable equivalent of NOT IN ('rejected', 'terminal'). Unknown states
    # also block recovery, without scanning the settled submission history.
    state = SubmissionAttempt.state
    return or_(state < 'rejected', and_(state > 'rejected', state < 'terminal'), state > 'terminal')


class RuntimeCheckpoint(HummingbotBase):
    __tablename__ = 'runtime_checkpoints'
    config_file_path = Column(Text, primary_key=True, nullable=False)
    financial_hash = Column(Text, nullable=False)
    bindings_hash = Column(Text, nullable=False)
    watermark = Column(BigInteger, nullable=False)
    payload = Column(JSONB().with_variant(JSON(), 'sqlite'), nullable=False)


def financial_hash(session):
    from hummingbot.model.position import Position
    rows = session.execute(select(Position).order_by(Position.id).limit(_MAX_CHECKPOINT_POSITIONS + 1)).scalars().all()
    return _financial_hash(rows)


def _financial_hash(rows):
    names = ('controller_id', 'connector_name', 'trading_pair', 'side', 'amount',
             'breakeven_price', 'realized_pnl_quote', 'volume_traded_quote', 'cum_fees_quote')

    def numeric(value):
        if not value.is_finite():
            raise ValueError('Non-finite position cannot be a recovery baseline')
        text = format(value, 'f')
        return text.rstrip('0').rstrip('.') if '.' in text else text
    if len(rows) > _MAX_CHECKPOINT_POSITIONS:
        raise ValueError('Position recovery exceeds its bounded scope')
    values = [[numeric(getattr(row, name)) if name not in names[:4] else getattr(row, name)
               for name in names] for row in rows]
    return digest(sorted(values))


def active_bindings_query(bot_id):
    from hummingbot.model.exchange_credential import ExchangeCredential
    return select(
        ExchangeCredential.connector, ExchangeCredential.environment, ExchangeCredential.account_id,
        ExchangeCredential.version).where(ExchangeCredential.bot_id == bot_id,
                                          ExchangeCredential.state == 'active')


def bindings(session, bot_id):
    return [dict(row) for row in session.execute(active_bindings_query(bot_id)).mappings()]


def retiring_bindings(session, state):
    """Original bindings for a verified Disconnect handoff, never send authority.

    A selected key transitions to revoking before its trading runtime drains.
    Only that exact current receipt may retain its original checkpoint identity.
    """
    from hummingbot.model.admin_command import AdminCommand
    from hummingbot.model.exchange_credential import ExchangeCredential
    operation = (state.get('recovery_state') or {}).get('credential_operation') or {}
    if (state.get('desired_state') != 'stopped' or operation.get('action') != 'credentials_disconnect'
            or operation.get('environment') != environment_identity()['mode']):
        return None
    receipt = session.execute(select(AdminCommand.id).where(
        AdminCommand.bot_id == state['bot_id'], AdminCommand.id == operation.get('id'),
        AdminCommand.action == 'credentials_disconnect', AdminCommand.effective_version == state['control_version'],
        AdminCommand.status.in_(('accepted', 'applying')))).first()
    if receipt is None:
        return None
    rows = session.execute(select(ExchangeCredential.connector, ExchangeCredential.environment, ExchangeCredential.account_id,
                                  ExchangeCredential.version, ExchangeCredential.state, ExchangeCredential.exchange,
                                  ExchangeCredential.operation_id, ExchangeCredential.envelope.is_not(None).label('configured')).where(
        ExchangeCredential.bot_id == state['bot_id'], ExchangeCredential.state.in_(('active', 'revoking')))).mappings().all()
    selected = [row for row in rows if row['connector'] == operation.get('connector')]
    if (len(selected) != 1 or selected[0]['state'] != 'revoking' or selected[0]['operation_id'] != operation.get('id')
            or selected[0]['version'] != operation.get('version')
            or {row['connector']: row['version'] for row in rows} != operation.get('affected_versions')
            or any(not row['configured'] or row['exchange'] != operation.get('exchange')
                   or row['environment'] != operation.get('environment') or row['account_id'] != selected[0]['account_id']
                   or row['connector'] != operation['connector'] and row['state'] != 'active' for row in rows)):
        return None
    return [{key: row[key] for key in ('connector', 'environment', 'account_id', 'version')} for row in rows]


def advance_checkpoints(session, checkpoints):
    """Advance verified financial work on the caller's existing transaction."""
    if not checkpoints:
        return
    from hummingbot.model.position import Position

    session.flush()
    # Keep both index probes and the bounded position read in one statement
    # snapshot. The watermark row survives even after the last position closes.
    first_pending = select(RuntimeJournal.id - 1).where(
        RuntimeJournal.kind == 'fill', RuntimeJournal.applied.is_(False)
    ).order_by(RuntimeJournal.id).limit(1).scalar_subquery()
    latest = select(func.max(RuntimeJournal.id)).scalar_subquery()
    progress = select(func.coalesce(first_pending, latest, 0).label('watermark')).subquery()
    rows = session.execute(select(progress.c.watermark, Position).select_from(progress)
                           .outerjoin(Position, true()).order_by(Position.id).limit(_MAX_CHECKPOINT_POSITIONS + 1)).all()
    watermark = rows[0][0]
    current = _financial_hash([position for _, position in rows if position is not None])
    for checkpoint in checkpoints:
        checkpoint.financial_hash = current
        checkpoint.watermark = watermark


def environment_identity():
    from hummingbot.connector.okx_environment import OKXEnvironment
    environment = OKXEnvironment.load()
    return {'mode': environment.mode, 'site': environment.site}


def binding_hash(session, bot_id):
    return digest({'environment': environment_identity(), 'bindings': sorted(bindings(session, bot_id), key=digest)})


def credential_fingerprint(connector):
    auth = connector.authenticator
    key = getattr(auth, 'api_key', None) or getattr(auth, '_api_key', None)
    return digest(['credential_identity', environment_identity(), connector.name, key]) if isinstance(key, str) and key else None


def can_bootstrap(session, state, *, retiring=False):
    """Check outstanding work and its verified checkpoint, never lifetime history."""
    from hummingbot.core.automatic_recovery import MAX_ATTEMPTS, eligible
    from hummingbot.model.order import Order
    if state['config_type'] != 'mm-session' or not state['config_file_path']:
        return False
    recovery = state.get('recovery_state') or {}
    if recovery.get('runtime_journal_version') != 1 or recovery.get('journal_owner_generation') != state['owner_generation']:
        return False
    checkpoint = session.get(RuntimeCheckpoint, state['config_file_path'])
    risk = recovery.get('strategy_checkpoints') or {}
    if not isinstance(risk, dict):
        return False
    try:
        current_financial_hash = financial_hash(session) if checkpoint else None
    except ValueError:
        return False
    if retiring:
        original = retiring_bindings(session, state)
        if original is None:
            return False
        current_binding_hash = digest({'environment': environment_identity(), 'bindings': sorted(original, key=digest)})
    else:
        current_binding_hash = binding_hash(session, state['bot_id'])
    if (any(value.get('_is_stop_triggered') or value.get('drawdown_exited_controllers') or value.get('mm_drawdown_breach')
            for value in risk.values() if isinstance(value, dict))
            or state['config_type'] != 'mm-session' or not checkpoint
            or checkpoint.financial_hash != current_financial_hash
            or checkpoint.bindings_hash != current_binding_hash):
        return False
    attempts = session.execute(select(SubmissionAttempt).where(SubmissionAttempt.state.in_(
        ('prepared', 'possibly_sent', 'uncertain', 'acknowledged'))).limit(MAX_ATTEMPTS + 1)).scalars().all()
    pending = session.execute(select(Order.id).where(Order.creation_pending.is_(True)).limit(MAX_ATTEMPTS + 1)).scalars().all()
    fills = session.execute(select(RuntimeJournal.order_id).where(RuntimeJournal.kind == 'fill',
                                                                  RuntimeJournal.applied.is_(False)).distinct().limit(MAX_ATTEMPTS + 1)).scalars().all()
    ids = {row.order_id for row in attempts}
    if fills or pending:
        attempts += session.execute(select(SubmissionAttempt).where(SubmissionAttempt.order_id.in_((set(fills) | set(pending)) - ids))).scalars().all()
        ids.update(row.order_id for row in attempts)
    if (len(attempts) > MAX_ATTEMPTS or not (set(pending) | set(fills)) <= ids
            or any(not eligible(row.context) or row.context['bot_id'] != state['bot_id']
                   or row.context['config_file_path'] != state['config_file_path'] for row in attempts)):
        return False
    return True


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def held_order_snapshot(order):
    """Exact native held-order payload; unavailable quote fees cannot become zero."""
    if (sum((trade.fill_base_amount for trade in order.order_fills.values()), Decimal(0)) != order.executed_amount_base
            or sum((trade.fill_quote_amount for trade in order.order_fills.values()), Decimal(0)) != order.executed_amount_quote):
        raise ValueError('Held position execution coverage is unavailable')
    value = order.to_json(include_fee_totals=False)
    fee = sum((trade.fee.fee_amount_in_token(trading_pair=order.trading_pair, price=trade.fill_price,
                                             order_amount=trade.fill_base_amount, token=order.quote_asset)
               for trade in order.order_fills.values()), Decimal(0))
    if not fee.is_finite():
        raise ValueError('Held position fee valuation is unavailable')
    value['cumulative_fee_paid_quote'] = str(fee)
    return value


def record_spot_entry_fill(fills, pair, order):
    # The recorder timestamp can be local. Only the native TradeUpdate
    # timestamps in the verified held order fence the next wallet read.
    trades = order.get('order_fills')
    if not trades:
        return  # Legacy holds have no native timestamp.
    stamps = [trade.get('fill_timestamp') if isinstance(trade, dict) else None for trade in trades.values()]
    for stamp in stamps:
        record_spot_fill_time(fills, pair, order['trade_type'], stamp)


def record_spot_fill_time(fills, pair, side, stamp):
    """Merge only venue execution clocks, in seconds, into the wallet boundary."""
    if type(stamp) not in (int, float) or not math.isfinite(stamp) or stamp <= 0:
        raise ValueError('Invalid held Spot fill timestamp')
    sides = fills.setdefault(pair, {})
    sides[side] = max(sides.get(side, 0), stamp)


def journal_fill(session, fill):
    """Same transaction as the immutable fill; duplication stays with its PK."""
    identity = fill.order_id or fill.order.id
    key = digest([fill.market, identity, fill.exchange_trade_id])
    payload = {name: str(getattr(fill, name)) for name in ('price', 'amount')}
    payload.update(market=fill.market, symbol=fill.symbol, trade_type=fill.trade_type,
                   timestamp=fill.timestamp, exchange_trade_id=fill.exchange_trade_id,
                   trade_fee=fill.trade_fee,
                   trade_fee_in_quote=None if fill.trade_fee_in_quote is None else str(fill.trade_fee_in_quote))
    # Persist a late financial effect before escalating; never discard its fill
    # behind an already-consumed executor identity.
    late = bool(fill.order.position_applied)
    payload['late_application'] = late
    session.add(RuntimeJournal(event_key='fill:' + key, kind='fill', order_id=identity,
                               applied=fill.order.cleanup_operation_id is not None, payload=payload))
    return late


def _applied_holds(identities):
    keys = ['hold:' + identity for identity in identities]
    return select(RuntimeJournal.event_key).where(
        RuntimeJournal.event_key.in_(keys), RuntimeJournal.kind == 'hold', RuntimeJournal.applied.is_(True))


def applied_executors(session, identities):
    if not identities:
        return set()
    return {key.removeprefix('hold:') for key in session.execute(_applied_holds(identities)).scalars()}


def held_checkpoint_baseline(session, config_file_path, identities):
    """Read the replay guard and checkpoint together, including first use with no checkpoint row."""
    guard = select(_applied_holds(identities).exists().label('applied')).subquery()
    applied, checkpoint = session.execute(
        select(guard.c.applied, RuntimeCheckpoint).select_from(guard)
        .outerjoin(RuntimeCheckpoint, RuntimeCheckpoint.config_file_path == config_file_path)
    ).one()
    if applied:
        raise ValueError('Position application changed; reload its durable checkpoint')
    return checkpoint


def capture_attempt_context(order, owner, connector):
    from hummingbot.core.order_submission_guard import current_executor_scope, current_session_scope
    scope = current_session_scope()
    config = current_executor_scope()
    context = dict(bot_id=owner.store.bot_id, owner_uuid=owner.owner_uuid, generation=owner.generation,
                   control_version=owner.version, config_file_path=owner.config_file_path,
                   session=list(scope) if scope else None, executor=config,
                   environment=environment_identity(),
                   credential_fingerprint=credential_fingerprint(connector),
                   cleanup=order.client_order_id in owner.cleanup_intents,
                   order=order.to_json(),
                   reservation=dict(base=str(order.amount),
                                    quote=str(order.amount * order.price) if order.price is not None and order.price.is_finite() else None,
                                    side=order.trade_type.name))
    if getattr(owner, 'scoped_recovery_enabled', False) is True:
        from hummingbot.core.order_submission_guard import MarketReadinessBlocked
        from hummingbot.core.uncertain_order_reservations import buy_fee_envelope, sell_cost
        envelope = buy_fee_envelope(connector, order)
        if envelope is not None:
            context['reservation']['cash_buy_fee'] = envelope
        if connector.name == 'okx' and order.trade_type.name == 'SELL':
            try:
                cost = sell_cost(connector, order)
            except MarketReadinessBlocked:
                pass  # Unsupported original fees cannot later qualify a resident reservation.
            else:
                context['reservation']['cash_sell_base_cost'] = str(cost)
    return context


def _prepared_rows(order_id, context, current_bindings):
    context = {**context, 'bindings': current_bindings}
    # Financial history contains no keys, passphrases or authenticated HTTP headers.
    if len(json.dumps(context, allow_nan=False).encode()) > 65536:
        raise ValueError('Submission context exceeds the bounded record size')
    attempt = dict(order_id=order_id, state='prepared', context=context)
    config = context['executor']
    journal = dict(event_key='intent:' + order_id, kind='intent', order_id=order_id, applied=True,
                   payload={'executor_id': config.get('id') if config else None})
    return attempt, journal


def prepare_attempt(session, order_id, context, *, current_bindings=None):
    if current_bindings is None:
        current_bindings = bindings(session, context['bot_id'])
    attempt, journal = _prepared_rows(order_id, context, current_bindings)
    session.add(SubmissionAttempt(**attempt))
    session.add(RuntimeJournal(**journal))


def write_prepared_attempts(session, records, current_bindings):
    """Write the bounded PostgreSQL intent batch after its Order rows exist."""
    from hummingbot.model.order_status import OrderStatus

    attempts, journal, statuses = [], [], []
    for record, context in records:
        attempt, event = _prepared_rows(record.id, context, current_bindings)
        attempts.append(attempt)
        journal.append(event)
        statuses.append(dict(order_id=record.id, timestamp=record.creation_timestamp, status=record.last_status))
    # No conflict suppression. A duplicate event or attempt must roll back
    # the entire transaction, including the checkpoint and all new orders.
    session.flush()
    session.execute(OrderStatus.__table__.insert().values(statuses).add_cte(
        RuntimeJournal.__table__.insert().values(journal).cte('intent_events'),
        SubmissionAttempt.__table__.insert().values(attempts).cte('prepared_attempts')))


def mark_prepared_order(order, context):
    from hummingbot.core.automatic_recovery import eligible
    order._managed_recovery_order = eligible(context)
    cost = context['reservation'].get('cash_sell_base_cost')
    if cost is not None:
        order._cash_sell_reserved_base = Decimal(cost)
