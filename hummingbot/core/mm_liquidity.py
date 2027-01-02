"""Sampled own-quote coverage, reusing tracker/status data with no exchange IO."""
import asyncio
import logging
import math
import time
from copy import deepcopy
from decimal import Decimal
from itertools import islice

from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.mm_quote_activity import quote_activity, unavailable_activity
from hummingbot.core.overview_coverage import (
    GROUPS,
    RESTRICTIONS,
    CoverageBucket,
    add_interval,
    eligibility_evidence,
    eligibility_fields,
    project_buckets,
    skew_restricts_side,
)
from hummingbot.core.overview_recovery import copy_recovery_checkpoint

COVERAGE_WINDOW_SECONDS = 1800
COVERAGE_HISTORY_LIMIT = 1800
_BUCKET_NUMBER_TYPES = frozenset((int, float))


def copy_liquidity_checkpoint(frame):
    """Detach the maps, sharing validated immutable rows across snapshots."""
    if not isinstance(frame, dict) or not isinstance(frame.get('_coverage_buckets'), dict):
        return deepcopy(frame)
    result = deepcopy({key: value for key, value in frame.items()
                       if key not in ('_coverage_buckets', '_overview_recovery')})
    if '_overview_recovery' in frame:
        result['_overview_recovery'] = copy_recovery_checkpoint(frame['_overview_recovery'])
    result['_coverage_buckets'] = {
        market: {second: row if type(row) is CoverageBucket else (
            row.copy() if type(row) is list and set(map(type, row)) <= _BUCKET_NUMBER_TYPES else deepcopy(row))
            for second, row in buckets.items()}
        if type(buckets) is dict else deepcopy(buckets)
        for market, buckets in frame['_coverage_buckets'].items()
    }
    return result


def _valid_intervals(history, *, ceiling):
    if not isinstance(history, list) or len(history) > COVERAGE_HISTORY_LIMIT:
        return []
    result = []
    prior_end = None
    for interval in history:
        if not isinstance(interval, dict) or set(interval) != {'start', 'end', 'two_sided'}:
            return []
        start, end, two_sided = interval['start'], interval['end'], interval['two_sided']
        if (type(start) not in (int, float) or type(end) not in (int, float)
                or not math.isfinite(start) or not math.isfinite(end) or end <= start
                or end > ceiling or type(two_sided) is not bool
                or prior_end is not None and start < prior_end):
            return []
        result.append(dict(start=float(start), end=float(end), two_sided=two_sided))
        prior_end = end
    return result


def rolling_coverage(frame, market, *, now, target_fraction=None):
    """Return a bounded, checkpoint-backed rolling window; absent history is unknown."""
    if (not isinstance(frame, dict) or market not in ('spot', 'perpetual')
            or type(now) not in (int, float) or not math.isfinite(now)):
        raise ValueError('invalid_rolling_coverage_input')
    if (target_fraction is not None and (type(target_fraction) not in (int, float)
                                         or not math.isfinite(target_fraction)
                                         or not 0 <= target_fraction <= 1)):
        target_fraction = None

    started = frame.get('started_at')
    ended = frame.get('ended_at')
    if type(started) not in (int, float) or not math.isfinite(started):
        started = now
    if type(ended) not in (int, float) or not math.isfinite(ended):
        ended = None
    window_end = min(float(now), float(ended)) if ended is not None else float(now)
    window_start = max(float(started), window_end - COVERAGE_WINDOW_SECONDS)
    elapsed = max(0.0, window_end - window_start)
    zero = [0.] * (4 + len(GROUPS))
    buckets = frame.get('_coverage_buckets')
    projected = project_buckets(buckets.get(market) if isinstance(buckets, dict) else None,
                                start=window_start, end=window_end)
    if projected is None:
        history = frame.get('_coverage_history')
        intervals = _valid_intervals(history.get(market) if isinstance(history, dict) else None, ceiling=window_end)
        totals, minutes = zero, {}
    else:
        totals, minutes = projected
        intervals = ()

    minute_start = math.floor(window_start / 60) * 60
    per_minute = []
    observed_total = two_sided_total = 0.0
    first_interval = 0
    while minute_start < window_end:
        clip_start, clip_end = max(window_start, minute_start), min(window_end, minute_start + 60)
        duration = max(0.0, clip_end - clip_start)
        values = minutes.get(minute_start, zero)
        observed, two_sided = values[:2]
        if projected is None:
            while first_interval < len(intervals) and intervals[first_interval]['end'] <= clip_start:
                first_interval += 1
            index = first_interval
            while index < len(intervals) and intervals[index]['start'] < clip_end:
                interval = intervals[index]
                overlap = max(0.0, min(clip_end, interval['end']) - max(clip_start, interval['start']))
                if overlap:
                    observed += overlap
                    if interval['two_sided']:
                        two_sided += overlap
                index += 1
            observed = min(observed, duration)
            two_sided = min(two_sided, observed)
        eligibility_seconds = {key: value for key, value in eligibility_fields(values, duration, full_window=False).items()
                               if key.endswith('_seconds')}
        per_minute.append(dict(minute_ts=minute_start, observed_seconds=observed,
                               unknown_seconds=max(0.0, duration - observed), two_sided_seconds=two_sided,
                               **eligibility_seconds))
        observed_total += observed
        two_sided_total += two_sided
        minute_start += 60

    if projected is None:
        observed_total = min(observed_total, elapsed)
        two_sided_total = min(two_sided_total, observed_total)
    else:
        observed_total, two_sided_total = totals[:2]
    full_window = elapsed >= COVERAGE_WINDOW_SECONDS
    return dict(window_seconds=COVERAGE_WINDOW_SECONDS, window_start=window_start, window_end=window_end,
                elapsed_seconds=elapsed, observed_seconds=observed_total,
                unknown_seconds=max(0.0, elapsed - observed_total), two_sided_seconds=two_sided_total,
                rolling_30m_fraction=two_sided_total / elapsed if elapsed > 0 else None,
                target_fraction=target_fraction, full_window=full_window, per_minute=per_minute,
                **eligibility_fields(totals, elapsed, full_window=full_window))


def own_quotes(connector, pair, *, max_orders, include_working_since=False):
    orders = list(islice(connector.in_flight_orders.values(), max_orders + 1))
    if len(orders) > max_orders:
        raise ValueError("liquidity_order_limit")
    sides = {TradeType.BUY: [], TradeType.SELL: []}
    working_since = {}
    working_orders = []
    pending = {side.name: dict(submission_pending=0, cancel_confirmation=0) for side in sides}
    with_fills = 0
    for order in orders:
        if order.trading_pair != pair or not order.order_type.is_limit_type():
            continue
        if order.current_state == OrderState.PENDING_CREATE:
            pending[order.trade_type.name]['submission_pending'] += 1
        elif order.current_state == OrderState.PENDING_CANCEL:
            pending[order.trade_type.name]['cancel_confirmation'] += 1
        if not order.exchange_order_id or order.current_state not in (OrderState.OPEN, OrderState.PARTIALLY_FILLED):
            continue
        price, amount, filled = (Decimal(str(value)) for value in (order.price, order.amount, order.executed_amount_base))
        if any(not value.is_finite() for value in (price, amount, filled)) or price <= 0 or not 0 <= filled <= amount:
            raise ValueError("liquidity_order_unavailable")
        if amount > filled:
            remaining = amount - filled
            sides[order.trade_type].append((price, remaining, order.client_order_id))
            if include_working_since and type(getattr(order, 'working_since_ns', None)) is int:
                working_since[order.client_order_id] = order.working_since_ns
            working_orders.append(dict(side=order.trade_type.name, price=price, remaining_quantity=remaining,
                                       remaining_notional=price * remaining, order_type=order.order_type.name,
                                       state=order.current_state.name))
            with_fills += filled > 0
    bids, asks = sides[TradeType.BUY], sides[TradeType.SELL]
    bid = max((item[0] for item in bids), default=None)
    ask = min((item[0] for item in asks), default=None)
    if bid is not None and ask is not None and bid >= ask:
        raise ValueError("liquidity_own_quotes_crossed")
    result = dict(best_bid=bid, best_ask=ask, bid_notional=sum((p * a for p, a, _ in bids), Decimal('0')),
                  ask_notional=sum((p * a for p, a, _ in asks), Decimal('0')),
                  spread_bps=(ask - bid) / ((ask + bid) / 2) * 10000 if bid is not None and ask is not None else None,
                  two_sided=bool(bids and asks), bid_ids=[item[2] for item in bids], ask_ids=[item[2] for item in asks],
                  buy_order_count=len(bids), sell_order_count=len(asks), working_orders_with_fills=with_fills,
                  working_orders=working_orders, pending_orders=pending)
    if include_working_since:
        result['working_since_ns'] = working_since
    return result


def _two_sided_duration(before, observation, *, now, duration):
    """Only credit the suffix covered by confirmed resting orders on both sides."""
    working_since = observation.get('working_since_ns') or {}
    covered = duration
    for side in ('bid_ids', 'ask_ids'):
        previous_ids = set(before.get(side, ()))
        longest = 0.
        for identity in observation.get(side, ()):
            since = working_since.get(identity)
            if since is None:
                if identity in previous_ids:
                    longest = duration
                    break
            else:
                age = now - since / 1e9
                if age <= duration or identity in previous_ids:
                    longest = max(longest, age)
        covered = min(covered, longest)
    return covered


class LiquidityObserver:
    def __init__(self, checkpoint=None):
        self.frame = copy_liquidity_checkpoint(checkpoint) if isinstance(checkpoint, dict) else None
        self.previous = None
        self.previous_running = False
        self.previous_monotonic = None
        self.previous_owner = None
        self.previous_wall = None
        self._warning_logs = {}
        self._unknown_intervals = {}
        self._depth_intervals = {}
        self._validated_bucket_markets = set()

    def _log_depth(self, market, now, before, after, seconds, two_sided, state, *, gap, flush):
        """Count only corroborated level time. A denied addition may overlap working depth."""
        start, totals = self._depth_intervals.setdefault(market, (now, dict.fromkeys((
            'two_sided_ms', 'restricted_two_sided_ms', 'eligibility_unknown_ms', 'buy_missing_ms', 'sell_missing_ms',
            'buy_add_blocked_ms', 'sell_add_blocked_ms', 'retained_buy_level_ms', 'retained_sell_level_ms'), 0.)))
        if state == 'unknown':
            totals['eligibility_unknown_ms'] += seconds
        if seconds and not gap:
            covered = min(seconds, two_sided)
            totals['two_sided_ms'] += covered
            if state in GROUPS:
                totals['restricted_two_sided_ms'] += covered
            for side, field in (('buy', 'bid_ids'), ('sell', 'ask_ids')):
                old, new = before.get(field, ()), after.get(field, ())
                if not old and not new:
                    totals[side + '_missing_ms'] += seconds
                totals['retained_' + side + '_level_ms'] += seconds * len(set(old).intersection(new))
                if state in GROUPS and all(
                    any(code in RESTRICTIONS for code in row['proposal']['reasons'][side.upper()])
                    or skew_restricts_side(row, side.upper()) for row in (before, after)
                ):
                    totals[side + '_add_blocked_ms'] += seconds
        if flush or now - start >= 60:
            if any(totals.values()):
                logging.getLogger(__name__).info(
                    'Sampled MM working depth market=%s', market,
                    extra=dict(event='mm_working_depth', scope=market, session_id=self.frame['session_id'],
                               **{key: round(value * 1000) for key, value in totals.items()}))
            self._depth_intervals[market] = now, dict.fromkeys(totals, 0.)

    def _log_eligibility(self, market, now, reason, seconds, *, flush=False):
        # Diagnostics only. Never persist counters or attribute gaps between
        # disconnected samples to either endpoint.
        start, totals = self._unknown_intervals.setdefault(market, (now, {}))
        if reason:
            totals[reason] = totals.get(reason, 0.) + seconds
        if flush or now - start >= 60:
            if totals:
                # One aggregate per market per minute, including brief gaps
                # on deployments that discard INFO.
                elapsed = sum(totals.values())
                logging.getLogger(__name__).warning(
                    'Unverified MM eligibility market=%s sampled_seconds=%s', market,
                    {code: round(value, 3) for code, value in totals.items()},
                    extra=dict(event='mm_eligibility_unknown', scope=market, session_id=self.frame['session_id'],
                               elapsed_ms=round(elapsed * 1000), reason_code=max(totals, key=totals.get)))
            self._unknown_intervals[market] = now, {}

    def _log_warning(self, market, activity, monotonic_now):
        prior = self._warning_logs.get(market)
        if activity['warning_active']:
            if prior is None or monotonic_now - prior >= 60:
                stages = {side: (value.get('diagnosis') or {}).get('stage', 'unknown')
                          for side, value in activity['sides'].items()}
                logging.getLogger(__name__).warning('No working MM quotes observed market=%s seconds=%.1f BUY_stage=%s SELL_stage=%s',
                                                    market, activity['no_quote_seconds'],
                                                    stages.get('BUY', 'unknown'), stages.get('SELL', 'unknown'),
                                                    extra={'event': 'mm_no_quotes_warning', 'scope': f'quote_activity:{market}',
                                                           'buy_wait_stage': stages.get('BUY', 'unknown'),
                                                           'sell_wait_stage': stages.get('SELL', 'unknown'),
                                                           'session_id': self.frame.get('session_id'), 'reason_code': 'no_active_quotes'})
                self._warning_logs[market] = monotonic_now
        elif prior is not None:
            logging.getLogger(__name__).info('MM missing-quote warning cleared market=%s state=%s', market, activity['state'],
                                             extra={'event': 'mm_no_quotes_warning_cleared', 'scope': f'quote_activity:{market}',
                                                    'session_id': self.frame.get('session_id'), 'reason_code': activity['state']})
            del self._warning_logs[market]

    def observe(self, session, observations, *, now, monotonic_now, owner_generation, warning_seconds=120):
        if not math.isfinite(now) or not math.isfinite(monotonic_now):
            raise ValueError("liquidity_clock_unavailable")
        started = session.get('started_at')
        ended = (self.frame or {}).get('ended_at') if (self.frame or {}).get('session_id') == session['session_id'] else None
        if session.get('status') in ('stopping', 'stopped', 'expired') and ended is None:
            ended = min(now, session.get('expires_at') or now) if session.get('status') == 'expired' else now
        elapsed = max(0, (ended if ended is not None else now) - started) if started is not None and math.isfinite(started) else 0
        if not self.frame or self.frame.get('session_id') != session['session_id']:
            self.frame = dict(session_id=session['session_id'], coverage_started_at=now, markets={}, _coverage_history={}, _coverage_buckets={})
            self.previous = None
            self.previous_monotonic = None
            self.previous_owner = None
            self.previous_wall = None
            self._validated_bucket_markets.clear()
            self._unknown_intervals.clear()
            self._depth_intervals.clear()
        old = self.frame.get('markets', {})
        if not isinstance(old, dict) or not set(old).union(observations) <= {'spot', 'perpetual'}:
            raise ValueError('liquidity_checkpoint_unavailable')
        current = {}
        delta = monotonic_now - self.previous_monotonic if self.previous_monotonic is not None else 0
        continuous = (self.previous is not None and self.previous_owner == owner_generation
                      and ended is None and self.frame.get('generation') == session['generation'] and 0 < delta <= 5)
        wall_delta = now - self.previous_wall if self.previous_wall is not None else 0
        wall_continuous = self.previous_wall is not None and 0 < wall_delta <= 5
        histories = self.frame.get('_coverage_history')
        if not isinstance(histories, dict):
            histories = {}
        all_buckets = self.frame.get('_coverage_buckets')
        if not isinstance(all_buckets, dict):
            all_buckets = {}
        for market in set(old).union(observations):
            observation = observations.get(market, dict(valid=False, eligible=False, reason_code='liquidity_observation_unavailable',
                                                        best_bid=None, best_ask=None, bid_notional=None, ask_notional=None, spread_bps=None, two_sided=False,
                                                        connector=old.get(market, {}).get('connector'), pair=old.get(market, {}).get('pair'),
                                                        working_orders=None, pending_orders=None))
            prior = old.get(market, {})
            totals = {key: float(prior.get(key, 0)) for key in ('observed_seconds', 'eligible_seconds', 'two_sided_seconds')}
            if any(not math.isfinite(value) or value < 0 or value > elapsed for value in totals.values()):
                raise ValueError("liquidity_checkpoint_unavailable")
            before = self.previous.get(market) if self.previous else None
            two_sided = 0.
            if continuous and before and before.get('valid') and observation.get('valid'):
                totals['observed_seconds'] += delta
                two_sided = _two_sided_duration(before, observation, now=monotonic_now, duration=delta)
                totals['two_sided_seconds'] += two_sided
            history = _valid_intervals(histories.get(market, []), ceiling=now)
            cutoff = now - COVERAGE_WINDOW_SECONDS
            history = [dict(start=max(item['start'], cutoff), end=item['end'], two_sided=item['two_sided'])
                       for item in history if item['end'] > cutoff]
            buckets = all_buckets.get(market)
            if market not in self._validated_bucket_markets:
                if project_buckets(buckets, start=cutoff, end=now) is None:
                    buckets = {}
                else:
                    buckets = {second: CoverageBucket(row) for second, row in buckets.items()}
                self._validated_bucket_markets.add(market)
            buckets = {key: value for key, value in buckets.items() if int(key) + 1 > cutoff}
            unknown_reason = None
            state = 'unknown'
            credited = 0.
            if (continuous and wall_continuous and abs(delta - wall_delta) <= 1
                    and before and before.get('valid') and observation.get('valid')):
                credited = min(delta, wall_delta)
                interval_start = now - credited
                if credited > 0 and (not history or history[-1]['end'] <= interval_start):
                    running = session.get('status') == 'running'
                    old_state, old_reason = eligibility_evidence(before, now=self.previous_wall, running=self.previous_running)
                    new_state, new_reason = eligibility_evidence(observation, now=now, running=running)
                    state = new_state if old_state == new_state else 'unknown'
                    if state == 'eligible':
                        totals['eligible_seconds'] += credited
                    if state == 'unknown':
                        if old_reason == new_reason and new_reason:
                            unknown_reason = new_reason
                        elif bool(old_reason) != bool(new_reason):
                            # One unknown endpoint is evidence of a transition,
                            # not proof the entire interval had that cause.
                            unknown_reason = 'transition_' + (old_reason or new_reason)
                        else:
                            unknown_reason = 'transition'
                    covered_since = max(interval_start, now - two_sided)
                    add_interval(buckets, start=interval_start, end=covered_since, state=state, two_sided=False)
                    add_interval(buckets, start=covered_since, end=now, state=state, two_sided=True)
            totals = {key: min(value, elapsed) for key, value in totals.items()}
            if not credited and before is not None and ended is None and wall_delta > 0:
                # Attribute a discontinuity to sampling, never to either endpoint.
                unknown_reason = 'sampling_gap'
                credited = min(wall_delta, COVERAGE_WINDOW_SECONDS)
            self._log_depth(market, monotonic_now, before, observation, credited, two_sided, state,
                            gap=unknown_reason == 'sampling_gap', flush=ended is not None)
            self._log_eligibility(market, monotonic_now, unknown_reason, credited, flush=ended is not None)
            histories[market] = history
            all_buckets[market] = buckets
            activity = quote_activity(observation, now=now, previous=prior, delta=delta,
                                      continuous=bool(continuous and before and before.get('valid') and observation.get('valid')),
                                      monitoring=started is not None and session.get('status') == 'running' and ended is None,
                                      warning_seconds=warning_seconds)
            self._log_warning(market, activity, monotonic_now)
            current[market] = {**{key: value for key, value in observation.items()
                                  if key not in ('bid_ids', 'ask_ids', 'working_since_ns', 'proposal', 'pending_orders',
                                                 'awaiting_executor_report', 'slo_scope_valid', 'session_admitted')},
                               'working_orders': observation.get('working_orders') if observation.get('valid') else None,
                               'quote_activity': activity,
                               **totals, 'elapsed_seconds': elapsed, 'unknown_seconds': max(0, elapsed - totals['observed_seconds']),
                               'two_sided_fraction_of_elapsed': totals['two_sided_seconds'] / elapsed if elapsed else None}
        self.frame.update(generation=session['generation'], profile_id=session['profile_id'], started_at=started,
                          observed_at=now, ended_at=ended, markets=current, _coverage_history=histories,
                          _coverage_buckets=all_buckets,
                          measurement='sampled_owner_observations')
        self.previous_running = session.get('status') == 'running'
        self.previous = deepcopy(observations)
        self.previous_monotonic = monotonic_now
        self.previous_owner = owner_generation
        self.previous_wall = now if self.previous_wall is None or now > self.previous_wall else None
        return copy_liquidity_checkpoint(self.frame)


def capture_liquidity(host):
    """Optional observer: a broken projection cannot revoke trading intent."""
    session = host.mm_session
    if session is None:
        return None
    observer = getattr(host, 'liquidity_observer', None)
    if not isinstance(observer, LiquidityObserver):
        observer = host.liquidity_observer = LiquidityObserver()
    observations = {}
    for controller in host._mm_controllers():
        name = controller.config.connector_name
        market = 'spot' if name == 'okx' else 'perpetual'
        value = dict(valid=False, eligible=False, reason_code='liquidity_observation_unavailable',
                     best_bid=None, best_ask=None, bid_notional=None, ask_notional=None, spread_bps=None, two_sided=False,
                     connector=name, pair=controller.config.trading_pair, bid_ids=[], ask_ids=[], working_orders=None,
                     pending_orders=None)
        value['proposal'] = getattr(controller, 'quote_diagnostics', None)
        event = getattr(controller, 'executors_update_event', None)
        value['awaiting_executor_report'] = not event.is_set() if isinstance(event, asyncio.Event) else None
        try:
            provider = controller.market_data_provider
            connector = provider.get_connector_with_fallback(name)
            now = provider.time()
            book = provider.get_order_book(name, controller.config.trading_pair)
            book_at = max(book.snapshot_uid, book.last_diff_uid) / (1000 if name == 'okx_perpetual' else 1)
            private_at = connector._user_stream_tracker.last_recv_time
            if (not provider.ready or not -1 <= now - book_at <= float(controller.config.max_data_age_seconds)
                    or not -1 <= now - private_at <= connector.TICK_INTERVAL_LIMIT):
                raise ValueError('liquidity_observation_unavailable')
            value.update(own_quotes(connector, controller.config.trading_pair,
                                    max_orders=controller.config.quote_guards.max_own_orders, include_working_since=True))
            reason = controller.processed_data.get('reason')
            if reason is None and host.phase != 'running':
                reason = (getattr(host, 'mm_readiness_reason', None)
                          if host.phase == 'waiting_for_mm_readiness' else None) or 'session_not_admitted'
            value.update(valid=True, eligible=host.phase == 'running' and bool(controller.processed_data.get('ready')),
                         reason_code=reason)
            value['slo_scope_valid'] = (getattr(controller.config, 'mm_session_id', None) == session.id
                                        and getattr(controller.config, 'mm_generation', None) == session.generation)
            value['session_admitted'] = getattr(controller, '_session_admitted', False) is True
        except Exception:
            pass
        observations[market] = value
    return observer.observe(dict(session_id=session.id, generation=session.generation, profile_id=session.profile_id,
                                 started_at=session.started_at, status=session.status, expires_at=session.expires_at), observations, now=time.time(),
                            monotonic_now=time.monotonic(), owner_generation=host.owner.generation,
                            warning_seconds=getattr(getattr(host, 'admin_settings', None), 'no_quote_warning_seconds', 120))


def _liquidity_view(row, *, session_id=None, market='all'):
    if market not in ('all', 'spot', 'perpetual'):
        raise ValueError('Unknown liquidity market')
    now = float(row['database_now'])
    status = row.get('status') or {}
    snapshot = deepcopy(status.get('mm_liquidity'))
    current = row.get('mm_session') or {}
    if (not snapshot or snapshot.get('session_id') != current.get('id')
            or session_id is not None and session_id != snapshot['session_id']):
        return dict(state='unavailable', session_id=session_id or current.get('id'), markets={}, measurement='sampled_owner_observations')
    observed = snapshot.get('observed_at', 0)
    age = row.get('heartbeat_age_s')
    stale = (status.get('_liquidity_retained') is True or not row.get('owner_uuid') or age is None
             or not 0 <= float(age) <= 5 or not 0 <= now - observed <= 5
             or snapshot.get('generation') != current.get('generation'))
    snapshot.pop('_coverage_history', None)
    snapshot.pop('_coverage_buckets', None)
    snapshot.pop('_overview_recovery', None)
    snapshot['state'] = 'unavailable' if stale else 'observed'
    selected = {}
    for key, value in snapshot['markets'].items():
        if market not in ('all', key):
            continue
        elapsed = max(value['elapsed_seconds'], (snapshot.get('ended_at') or now) - snapshot['started_at']) if snapshot.get('started_at') is not None else 0
        value.update(elapsed_seconds=elapsed, unknown_seconds=max(0, elapsed - value['observed_seconds']))
        value['two_sided_fraction_of_elapsed'] = value['two_sided_seconds'] / elapsed if elapsed else None
        if stale:
            value.update(valid=False, eligible=False, reason_code='owner_observation_unavailable', best_bid=None, best_ask=None,
                         bid_notional=None, ask_notional=None, spread_bps=None, two_sided=False, working_orders=None)
            activity = value.get('quote_activity') or {}
            value.update(buy_order_count=None, sell_order_count=None, working_orders_with_fills=None,
                         quote_activity=unavailable_activity(activity.get('warning_after_seconds', 120),
                                                             observed_at=activity.get('proposal_observed_at')))
        elif (current.get('status') in ('stopping', 'stopped', 'expired') or row.get('desired_state') == 'stopped') and value.get('quote_activity'):
            value['quote_activity'].update(state='idle', label='Session is not placing orders',
                                           detail='Check outstanding orders and positions separately.',
                                           warning_active=False, no_quote_seconds=0)
            for side in value['quote_activity']['sides'].values():
                side['diagnosis'] = None
        selected[key] = value
    snapshot['markets'] = selected
    return snapshot


def liquidity_view(row, *, session_id=None, market='all'):
    if market not in ('all', 'spot', 'perpetual'):
        raise ValueError('Unknown liquidity market')
    if session_id is not None and (not isinstance(session_id, str) or not 1 <= len(session_id) <= 128):
        raise ValueError('Invalid session identity')
    try:
        return _liquidity_view(row, session_id=session_id, market=market)
    except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
        return dict(state='unavailable', session_id=session_id, markets={}, measurement='sampled_owner_observations')
