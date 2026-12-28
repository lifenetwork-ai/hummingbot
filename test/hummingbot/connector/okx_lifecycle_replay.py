"""Offline OKX event permutations and Cloud Logging wallet timing replay."""
import argparse
import asyncio
import json
import logging
from collections import Counter
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from random import Random
from types import SimpleNamespace
from unittest.mock import patch

from hummingbot.connector.client_order_tracker import ClientOrderTracker
from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative
from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
from hummingbot.connector.okx_account_observations import apply_private_account_update, refresh_account_balances
from hummingbot.connector.okx_order_status import order_rejection_reason
from hummingbot.core.data_type.common import OrderType, PositionAction, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, OrderUpdate, TradeUpdate
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee
from hummingbot.core.okx_fill_proof import order_evidence
from hummingbot.core.order_submission_guard import admission_balance, admission_snapshot, no_ack_or_fill
from hummingbot.core.recovery import is_unacknowledged_order

PAIR = 'BTC-USDT'
FIELDS = {'available_cash': 'availBal', 'available_equity': 'availEq', 'cash_balance': 'cashBal', 'equity': 'eq'}


def exchange(spot):
    if spot:
        return OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    connector = OkxPerpetualDerivative(trading_pairs=[], trading_required=False)
    connector._contract_sizes[PAIR] = Decimal('.01')
    return connector


def cash(asset, stamp):
    return dict(ccy=asset, cashBal='10', availBal='8', eq='10', availEq='8', frozenBal='2', ordFrozen='2', uTime=str(stamp))


async def signed(connector, stamp, *rows):
    async def response():
        return dict(code='0', data=[dict(uTime=str(stamp), details=list(rows))])

    await refresh_account_balances(connector, response())


def wallet_case(payload):
    """Accept only the observed clock pattern and field names. No IDs, balances or log text."""
    if payload.get('event') != 'okx_wallet_recheck' or payload.get('reason_code') != 'wallet_signed_conflict':
        return None
    asset = payload.get('asset')
    times = [payload.get(k) for k in ('currency_ms', 'account_ms', 'wallet_frame_ms', 'wallet_row_ms')]
    if asset not in ('BTC', 'USDT') or not all(type(t) is int and t > 0 for t in times):
        return None
    row, read, frame, change = times
    fields = str(payload.get('wallet_changed_fields', '')).split(',')
    # A delayed currency change can fall within the signed account interval
    # even when the private envelope arrives after the read.
    if not row <= change <= min(read, frame):
        return None
    if fields == ['balance_projection']:
        if change != row or frame <= read + 1:
            return None
    elif not set(fields) <= FIELDS.keys() | {'frozen'}:
        return None
    return asset, row, read, frame, change, fields


@contextmanager
def managed_spot_book(sides=(TradeType.BUY, TradeType.SELL)):
    """Two independent maker orders and a committed BUY reservation, with no network calls."""
    from hummingbot.core import order_submission_guard
    from hummingbot.core.spot_outflow import SpotOutflowProjection
    from hummingbot.core.spot_outflow_guard import SpotOutflowGuard

    market = exchange(True)
    market.account_uid, market.trading_environment = 'fixture', 'demo'
    owner = SimpleNamespace(connectors={'okx': market}, lost=False, allow_new_orders=True,
                            automatic_recovery=SimpleNamespace(active=False, quarantined=set()),
                            owner_uuid='owner', generation=1, mm_wallet_scope=('session', 1),
                            active_intents=set(), sent_intents=set(), terminal_tasks=set(), submission_tasks=set(),
                            _unresolved_intent_batch=set(), cleanup_intents={}, transport_tasks={}, _order_receipts=[],
                            shutdown_requested=False, intent_scopes={side.name.lower(): ('session', 1) for side in sides})
    guard = owner.spot_outflow = SpotOutflowGuard(owner, dict(
        trading_pair=PAIR, window_seconds=60, max_net_outflow_quote='500', fee_allowance_rate='.01'))
    guard.binding = guard.identity()
    guard.reason_code = None
    guard.projection = SpotOutflowProjection(guard.config, PAIR, coverage_start_ms=0)
    guard.projection.advance(1000000)
    for side in sides:
        key = side.name.lower()
        order = InFlightOrder(key, PAIR, OrderType.LIMIT_MAKER, side, Decimal('.05'), 1, Decimal(100),
                              exchange_order_id='venue-' + key, initial_state=OrderState.OPEN)
        order._managed_recovery_order = True
        market._order_tracker.start_tracking_order(order)
        if TradeType.BUY not in sides:
            order._spot_wallet_ack = order_submission_guard.spot_wallet_ack_key(owner, order)
            owner.intent_scopes.pop(key)
        if side == TradeType.BUY:
            guard.orders[key] = (market, order)
            assert guard.projection.reserve(order)
            guard.creation_committed(market, SimpleNamespace(
                order_id=key, exchange_order_id=order.exchange_order_id, trading_pair=PAIR, type=order.order_type,
                amount=order.amount, price=order.price, creation_timestamp=order.creation_timestamp))
    with (patch.object(order_submission_guard, '_guard', owner),
          patch.object(order_submission_guard, 'postgres_requested', return_value=True),
          patch.object(market, 'get_fee', return_value=AddedToCostTradeFee(percent=Decimal('.001')))):
        yield market, owner


def mark_rows(stamp, reason):
    """Synthetic amounts for two different residuals at identical Spot spending limits."""
    original = dict(cash('USDT', stamp), cashBal='100', availBal='80', availEq='79',
                    eq='88.5', frozenBal='10', ordFrozen='5', upl='-11.5')
    if reason == 'hold_changed':
        original.update(eq='89.5', upl='-10.5')
    return original, dict(original, eq='90', frozenBal='11', upl='-10')


def wallet_valuation_rows(case, *, zero_margin=False):
    signed_row, frame = mark_rows(1000, 'hold_negative')
    signed_row.update(availEq='80', upl='-11.500000000002')
    frame.update(availEq='80', upl='-10.000000000001')
    if zero_margin:
        signed_row['ordFrozen'] = frame['ordFrozen'] = '0'
    if case == 'signed_short':
        signed_row['upl'] = '-11.499999999999'
    frame.update({
        'rising': dict(upl='-10.000000000003'), 'equal': dict(upl='-10.000000000002'),
        'short': dict(upl='-9.999999999999'), 'limit': dict(upl='-10.00000001'),
        'margin': dict(ordFrozen='6'), 'availability': dict(availBal='79'),
    }.get(case, {}))
    return signed_row, frame


async def replay_spot_marks(path):
    """Count recheck decisions, not HTTP requests. Model both stable and changing collateral."""
    counts = Counter()
    for entry in json.loads(path.read_text()):
        payload = entry.get('jsonPayload', {})
        case = wallet_case(payload)
        reason = payload.get('wallet_mark_recheck_reason')
        if not case or case[0] != 'USDT' or case[-1] != ['equity', 'frozen']:
            continue
        pnl = (reason == 'mark_pnl_conflict' and payload.get('wallet_mark_gap_band') == 'below_1e-8'
               and payload.get('wallet_mark_upl_changed') is True)
        if not pnl and reason not in ('hold_changed', 'hold_negative'):
            continue
        age = payload.get('wallet_read_age_ms')
        if type(age) is not int or age < 0:
            continue
        _, stamp, read, frame, change, _ = case
        scenarios = (('cash_cap', 'rising_basis', 'falling_basis', 'signed_short', 'over_limit',
                      'equity_cap', 'debit', 'changed_margin', 'canceling', 'availability_change')
                     if pnl else ('stable', 'changed_margin', 'canceling'))
        for scenario in scenarios:
            original, changed = mark_rows(stamp, reason)
            if pnl:
                # Historical timing and field names cannot establish sign or spending limits.
                if scenario != 'equity_cap':
                    original['availEq'] = changed['availEq'] = '80'
                changed['upl'] = '-9.999999999999' if scenario == 'debit' else '-10.000000000001'
                if scenario in ('rising_basis', 'falling_basis'):
                    original['upl'] = '-11.500000000002'
                    if scenario == 'rising_basis':
                        changed['upl'] = '-10.000000000003'
                elif scenario == 'signed_short':
                    original['upl'] = '-11.499999999999'
                elif scenario == 'over_limit':
                    original['upl'], changed['upl'] = '-11.500000009999', '-10.00000001'
            with managed_spot_book() as (market, _owner):
                await signed(market, read, original)
                if scenario == 'changed_margin':
                    changed['ordFrozen'] = '6'
                elif scenario == 'canceling':
                    market.in_flight_orders['buy'].current_state = OrderState.PENDING_CANCEL
                elif scenario == 'availability_change':
                    changed['availBal'] = '78'
                received_ns = market.balance_snapshot.read_started_ns + age * 1_000_000
                with patch('hummingbot.connector.okx_account_observations.monotonic_ns', return_value=received_ns):
                    apply_private_account_update(market, dict(uTime=str(frame), details=[dict(changed, uTime=str(change))]))
                counts['pnl_' + scenario if pnl else scenario] += int(bool(market.balance_faults))
                assert market.balance_faults or scenario in ('stable', 'cash_cap', 'rising_basis', 'falling_basis')
        counts['pnl_cases' if pnl else 'cases'] += 1
    if not counts:
        raise ValueError('No supported Spot mark conflicts in Cloud Logging export')
    return dict(counts)


async def replay_conflicts(path, spot):
    count = skipped = 0
    for entry in json.loads(path.read_text()):
        payload = entry.get('jsonPayload', {})
        if payload.get('reason_code') != 'wallet_signed_conflict':
            continue
        case = wallet_case(payload)
        if case is None:
            skipped += 1
            continue
        # Each logged dispute is independent. Missing intervening fills and
        # signed reads cannot be inferred from a warning-only export.
        asset, stamp, read, frame, change, fields = case
        connector = exchange(spot)
        original = cash(asset, stamp)
        await signed(connector, read, original)
        changed = dict(original, uTime=str(change))
        projection = fields == ['balance_projection']
        if projection:
            # Returning to the published amounts doesn't settle the intervening
            # dispute. Model a freeze inside the gap with synthetic values.
            locked = dict(original, availBal='7', availEq='7', frozenBal='3', ordFrozen='3')
            apply_private_account_update(connector, dict(uTime=str(frame - 1), details=[locked]))
            assert not admission_balance(connector, asset).trusted, case
            if asset == 'USDT':
                # A fault clears the connector's frozen quote observation.
                changed.pop('frozenBal' if spot else 'ordFrozen')
        else:
            for field in fields:
                if field == 'frozen':
                    changed['frozenBal' if spot else 'ordFrozen'] = '3'
                else:
                    changed[FIELDS[field]] = '9' if field in ('cash_balance', 'equity') else '7'
        message = dict(uTime=str(frame), details=[changed])
        apply_private_account_update(connector, message)
        assert not admission_balance(connector, asset).trusted, case
        fault = connector.balance_faults[asset]
        conflict = fault.private_conflict
        assert (conflict.event_ms, conflict.native_ms) == (frame, change), case
        # Model a duplicate before the scheduled read. It must not move the
        # fence or reset the bounded retention period.
        apply_private_account_update(connector, message)
        assert connector.balance_faults[asset] is fault, case
        if frame > read:
            await signed(connector, frame - 1, original)
            assert not admission_balance(connector, asset).trusted, case
        await signed(connector, max(frame, read) + 1, original if projection else changed)
        assert admission_balance(connector, asset).trusted, case
        # An exact replay after the covering read must not disturb the
        # signed observation or start a second verification cycle.
        confirmed = connector.account_balance_observations[asset]
        apply_private_account_update(connector, message)
        assert not connector.balance_faults and admission_balance(connector, asset).trusted, case
        assert connector.account_balance_observations[asset] is confirmed, case
        count += 1
    if not count:
        raise ValueError('No supported wallet conflicts in Cloud Logging export')
    return count, skipped


def replay_interrupted_proof(seed):
    """A saved rejection cannot erase venue evidence waiting for tracker application."""
    side = TradeType.SELL if seed % 2 else TradeType.BUY
    position = (PositionAction.NIL, PositionAction.OPEN, PositionAction.CLOSE)[seed // 2 % 3]
    order = InFlightOrder('client', PAIR, OrderType.LIMIT_MAKER, side, Decimal(1), 1,
                          price=Decimal(100), position=position)
    # Instantiating an empty verifier during a read is not evidence.
    history = order_evidence(order)
    assert no_ack_or_fill(order) and is_unacknowledged_order(order.to_json())
    for http, code, rejected in ((200, '50037', True), (504, '50037', False), (200, '50013', False)):
        receipt = dict(http_status=http, code='1', order=dict(clOrdId='client', ordId='', sCode=code))
        assert bool(order_rejection_reason(receipt, 'client')) == rejected
    events = ('live', 'partial', 'cancel', 'clock', 'native_id', 'conflict', 'ack')
    event = events[seed // 6 % len(events)]
    if event == 'clock':
        order.last_venue_update_ms = 2000
    elif event == 'native_id':
        order.update_exchange_order_id('venue')
    elif event == 'ack':
        order.current_state = OrderState.OPEN
    elif event == 'conflict':
        history.conflicts = 1
        history.unresolved_ids.add('trade')
    else:
        state = {'live': OrderState.OPEN, 'partial': OrderState.PARTIALLY_FILLED, 'cancel': OrderState.CANCELED}[event]
        history.observe(dict(ordId='venue', uTime='2000'), state, Decimal('.4' if event == 'partial' else '0'))
    for restart in range(2):
        raw = order.to_json()
        assert not is_unacknowledged_order(raw), (seed, event, restart)
        assert not no_ack_or_fill(order), (seed, event, restart)
        order = InFlightOrder.from_json(raw)


async def replay(connector, seed, stamp):
    """An independent model checks every prefix, then requires convergence after fresh proof."""
    spot = connector.name == 'okx'
    side = TradeType.BUY if seed % 2 == 0 else TradeType.SELL
    terminal = OrderState.CANCELED if seed % 8 < 4 else OrderState.FILLED
    events = ['ack', 'partial', 'cancel', 'fill', 'duplicate', 'terminal', 'restart', 'BTC', 'USDT', 'stale', 'read']
    if terminal is OrderState.FILLED:
        events.append('remainder')
    Random(seed).shuffle(events)
    # Cross each side, market and outcome with both sides of the first ACK.
    starts = [('bind',), ('restart', 'bind'), ('cancel', 'bind'), ('cancel', 'restart', 'bind'),
              ('cancel', 'bind', 'restart'), ('restart', 'cancel', 'bind')]
    events[:0] = starts[seed // 8 % len(starts)]
    events.extend(('read', 'terminal', 'ack', 'duplicate'))
    position = PositionAction.CLOSE if seed // (8 * len(starts)) % 2 else PositionAction.OPEN
    order = InFlightOrder('client', PAIR, OrderType.LIMIT_MAKER, side, Decimal(1), 1, price=Decimal(100),
                          position=PositionAction.NIL if spot else position)
    tracker = ClientOrderTracker(connector)
    tracker.start_tracking_order(order)
    rows = {asset: cash(asset, stamp) for asset in PAIR.split('-')}
    await signed(connector, stamp + 1, *rows.values())
    disputed = set()
    fills = {}
    bound = cancelling = settled = False
    assert order.is_pending_create and order.exchange_order_id is None
    expected = Decimal('.4') if terminal is OrderState.CANCELED else Decimal(1)
    for index, event in enumerate(events):
        if event in rows:
            rows[event] = dict(rows[event], availBal='7', availEq='7')
            apply_private_account_update(connector, dict(uTime=str(stamp + 3), details=[rows[event]]))
            disputed.add(event)
        elif event == 'read':
            await signed(connector, stamp + 4, *rows.values())
            disputed.clear()
        elif event == 'stale':
            await signed(connector, stamp + 2, *(cash(asset, stamp) for asset in rows))
        elif event == 'restart':
            tracker = ClientOrderTracker(connector)
            if settled:
                order = InFlightOrder.from_json(order.to_json())
                tracker.restore_terminal_checkpoint_order(order)
            else:
                tracker.restore_tracking_states({'client': order.to_json()})
                order = tracker.fetch_tracked_order('client')
        elif event in ('fill', 'duplicate', 'remainder'):
            identity = '2' if event == 'remainder' else '1'
            amount = Decimal('.6') if identity == '2' else Decimal('.4')
            trade = TradeUpdate(identity, 'client', 'venue', PAIR, 2, Decimal(100), amount, amount * 100, AddedToCostTradeFee())
            tracker.process_trade_update(trade)
            fills[identity] = amount
        elif event in ('cancel', 'ack', 'bind'):
            state = OrderState.PENDING_CANCEL if event == 'cancel' else OrderState.OPEN
            await tracker.process_order_update(OrderUpdate(PAIR, 2, state, 'client', 'venue' if event == 'bind' else None))
            bound |= event == 'bind'
            cancelling |= event == 'cancel'
        else:
            state = OrderState.PARTIALLY_FILLED if event == 'partial' else terminal
            amount = Decimal('.4') if event == 'partial' else expected
            at = 2 if event == 'partial' else 3
            row = dict(ordId='venue', clOrdId='client', state=state.name.lower(), uTime=str(at * 1000),
                       accFillSz=str(amount if spot else amount * 100))
            await tracker.process_order_update(OrderUpdate(PAIR, at, state, 'client', 'venue', dict(venue_order=row)))
            settled |= event == 'terminal' and sum(fills.values()) == expected
        prefix = (seed, events[:index + 1])
        assert order.position == (PositionAction.NIL if spot else position), prefix
        assert order.exchange_order_id == ('venue' if bound else None), prefix
        assert order.executed_amount_base == sum(fills.values()) and order.order_fills.keys() == fills.keys(), prefix
        assert order.executed_amount_quote == order.executed_amount_base * 100, prefix
        if settled:
            assert order.current_state == terminal, prefix
        elif cancelling:
            assert order.is_pending_cancel_confirmation, prefix
            assert order.working_since_ns is None, prefix
        elif not bound:
            assert order.is_pending_create, prefix
        else:
            assert order.current_state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED), prefix
        with admission_snapshot(order):
            for asset in rows:
                balance = admission_balance(connector, asset)
                assert balance.trusted == (asset not in disputed), (prefix, asset)
                if balance.trusted:
                    assert balance.available_cash == Decimal(rows[asset]['availBal']), (prefix, asset)
    assert settled and not disputed, seed


async def exercise(seed, cases, seconds=0):
    connectors = [exchange(True), exchange(False)]
    loop = asyncio.get_running_loop()
    start = loop.time()
    count = 0
    while count < cases or loop.time() - start < seconds:
        current = seed + count
        try:
            replay_interrupted_proof(current)
            await replay(connectors[current // 2 % 2], current, 10000 + count * 10)
        except Exception as error:
            error.add_note(f'Replay with --seed {current} --cases 1')
            raise
        count += 1
    return count


def main():
    if not __debug__:
        raise RuntimeError('Replay requires enabled assertions')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seed', type=int, default=0)
    parser.add_argument('--cases', type=int, default=2048)
    parser.add_argument('--seconds', type=int, default=0)
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--cloud-log', type=Path)
    source.add_argument('--spot-marks', type=Path)
    parser.add_argument('--perpetual', action='store_true')
    args = parser.parse_args()
    logging.disable(logging.WARNING)
    if args.spot_marks:
        if args.perpetual:
            parser.error('Spot marks require the Spot adapter')
        print('Synthetic Spot rechecks', asyncio.run(replay_spot_marks(args.spot_marks)))
    elif args.cloud_log:
        count, skipped = asyncio.run(replay_conflicts(args.cloud_log, not args.perpetual))
        print(f'{count} wallet timing cases passed, {skipped} unsupported conflicts skipped')
    else:
        if args.cases < 1 or args.seconds < 0 or args.seed < 0:
            parser.error('Expected positive cases and nonnegative seed and duration')
        count = asyncio.run(exercise(args.seed, args.cases, args.seconds))
        print(f'{count} order and wallet sequences passed, first seed {args.seed}')


if __name__ == '__main__':
    main()
