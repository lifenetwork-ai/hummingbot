"""Offline OKX event permutations and Cloud Logging wallet timing replay."""
import argparse
import asyncio
import json
import logging
from decimal import Decimal
from pathlib import Path
from random import Random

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
    parser.add_argument('--cloud-log', type=Path)
    parser.add_argument('--perpetual', action='store_true')
    args = parser.parse_args()
    logging.disable(logging.WARNING)
    if args.cloud_log:
        count, skipped = asyncio.run(replay_conflicts(args.cloud_log, not args.perpetual))
        print(f'{count} wallet timing cases passed, {skipped} unsupported conflicts skipped')
    else:
        if args.cases < 1 or args.seconds < 0 or args.seed < 0:
            parser.error('Expected positive cases and nonnegative seed and duration')
        count = asyncio.run(exercise(args.seed, args.cases, args.seconds))
        print(f'{count} order and wallet sequences passed, first seed {args.seed}')


if __name__ == '__main__':
    main()
