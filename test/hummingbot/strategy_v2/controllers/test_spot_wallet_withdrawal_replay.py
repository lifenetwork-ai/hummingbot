"""Demo 00658 withdrawal replay. Counts and delays are observed. Wallet amounts and ACKs are controlled."""
from collections import Counter
from test.hummingbot.connector.test_okx_account_observations import private_account_update, read_wallet
from test.hummingbot.strategy_v2.controllers.test_spot_wallet_evidence import acknowledged_book
from test.hummingbot.strategy_v2.controllers.test_spot_wallet_retention import pending_wallet_order, use_wallet_clock

import pytest

from hummingbot.connector.okx_account_observations import balance_trusted
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.strategy_v2.models.executor_actions import StopExecutorAction

# UTC on Jan 2, requested levels, elapsed ms, book symptom and diagnostic.
# No wallet balances, principal identities or client order IDs are logged.
EPISODES = [
    ('18:34:39', 0, 10, 181, 'pending_create', 'fill_pending'),
    ('18:35:43', 9, 10, 57, 'queued_fill', 'unmatched_orders'),
    ('18:39:45', 9, 9, 314, 'pending_create', 'dispute_timeout'),
    ('18:40:52', 10, 10, 25, 'pending_cancel', 'signed_evidence_changed'),
    ('18:40:56', 6, 6, 82, 'missing_ack', 'signed_evidence_changed'),
    ('18:46:24', 10, 10, 35, 'requeued_fill', 'base_cash_split_unverified'),
    ('18:47:25', 10, 10, 64, None, 'frame_not_newer'),
    ('18:48:31', 10, 10, 15, 'missing_ack', 'signed_evidence_changed'),
    ('18:52:35', 9, 10, 81, 'dispute_ineligible', 'signed_evidence_changed'),
    ('19:01:39', 9, 10, 53, 'pending_create', 'frame_not_newer'),
]


async def replay(monkeypatch, buys, sells, elapsed, book, reason, *, case='funded', pair='BTC-USDT'):
    state, guard = await acknowledged_book(monkeypatch, depth=sells, full_ladder=True, pair=pair, limit_enabled=False)
    wallet, connector, stamp = state.wallet, state.connector, state.stamp
    if buys != sells:
        for level in state.levels[buys:sells]:
            wallet._order_tracker.stop_tracking_order(level.order.client_order_id)
            connector.in_flight_orders.pop(level.order.client_order_id)
            guard.projection.release_unsent(level.order.client_order_id)
            guard.orders.pop(level.order.client_order_id)
        del state.levels[buys:sells]
    now = wallet.balance_snapshot.read_started_ns + 10_000_000
    use_wallet_clock(monkeypatch, lambda: now)
    index = 0 if case == 'pending_buy' else -1
    order = state.levels[index].order
    if book == 'pending_create':
        pending_wallet_order(state, guard, index)
        order._spot_wallet_ack = None
    if book == 'pending_cancel':
        order.current_state = OrderState.PENDING_CANCEL
        wallet._poll_notifier.pending_cancels[order.client_order_id] = order
    if book == 'missing_ack':
        order._spot_wallet_ack = None
    if case == 'live':
        wallet.trading_environment = connector.trading_environment = 'live'
    if case == 'shadow':
        wallet.wallet_evidence.fill_read_mode = 'shadow'
    base = dict(state.rows[0], availBal='998', availEq='998', frozenBal='2')
    quote = dict(state.rows[1], availBal='9900', availEq='9899', eq='9990', frozenBal='90')
    if case == 'signed_short':
        quote.update(availBal='0', availEq='0', frozenBal='9980')
    if case == 'base_short':
        base.update(availBal='0', availEq='0', frozenBal='1000')
    if reason == 'base_cash_split_unverified':
        base.pop('frozenBal')
    with monkeypatch.context() as patch:
        patch.setattr(guard.owner, 'connectors', {'okx': wallet})
        if book == 'missing_ack':
            wallet.request_fill_confirmation(now - 1_000_000, scope=(pair, order.trade_type, (stamp - 1) / 1000))
        if case in ('private_during_read', 'requeue_during_read'):
            async def read(**kwargs):
                if case == 'private_during_read':
                    await private_account_update(wallet, dict(uTime=str(stamp + 10), details=[base]))
                else:
                    wallet.wallet_evidence.new_fill_request()
                return dict(code='0', data=[dict(uTime=str(stamp + 110), details=[base, quote])])
            wallet._api_get = read
            await wallet._update_balances()
        else:
            await read_wallet(wallet, stamp + 110, base, quote)
        if book in ('pending_cancel', 'pending_create'):
            assert wallet.spot_wallet_book() is None and wallet.balance_snapshot.spot_book is None
    if case == 'requeue_after':
        wallet.wallet_evidence.new_fill_request()
    now += 125_000_000
    quote = dict(quote, uTime=str(stamp + 120))
    await private_account_update(wallet, dict(uTime=str(stamp + 125), details=[quote]))
    row = dict(quote, availBal='9800', availEq='9799', eq='9991', frozenBal='180')
    if case in ('quote_short', 'transient_short'):
        row.update(availBal='0', availEq='0', frozenBal='9980')
    if case == 'principal' or book == 'dispute_ineligible':
        row.update(cashBal='9999')
    frame = stamp + (125 if reason == 'frame_not_newer' else 140)
    if case == 'stale':
        frame = stamp + 123
    await private_account_update(wallet, dict(uTime=str(frame), details=[row]))
    if case == 'transient_short':
        row.update(availBal='9700', availEq='9699', frozenBal='280')
        await private_account_update(wallet, dict(uTime=str(frame + 1), details=[row]))
    state.sync()
    assert not balance_trusted(wallet, 'USDT')
    if case == 'stop':
        guard.owner.allow_new_orders = False
    if case == 'changed_owner':
        connector.account_uid = 'another-account'
    if case == 'orphan_cancel':
        connector._poll_notifier.pending_cancels['another'] = order
    if case == 'generation':
        guard.owner.generation += 1
    if case == 'lost':
        guard.owner.lost = True
    if case == 'churn':
        wallet._order_tracker.stop_tracking_order(order.client_order_id)
        wallet._order_tracker.start_tracking_order(order)
    if case == 'partial':
        order.executed_amount_base = order.amount / 2
    if case == 'fill' or book in ('queued_fill', 'requeued_fill') or reason == 'fill_pending':
        connector._fill_confirmation_pending = True
    if reason == 'unmatched_orders':
        connector.in_flight_orders['unmatched'] = order
    now += elapsed * 1_000_000
    before = guard.projection.status()
    actions = await state.run()
    assert all(isinstance(a, StopExecutorAction) for a in actions)
    assert not state.controller.create_actions_proposal()
    assert before == guard.projection.status()
    assert not balance_trusted(wallet, 'USDT')
    ids = {a.executor_id for a in actions}
    result = Counter(level.order.trade_type.name for level in state.levels if level.executor.config.id in ids)
    assert sum(result.values()) == len(actions)
    return result['BUY'], result['SELL']


@pytest.mark.asyncio
@pytest.mark.parametrize('at,buys,sells,elapsed,book,reason', EPISODES)
async def test_withdrawal_replay(monkeypatch, at, buys, sells, elapsed, book, reason):
    stopped = await replay(monkeypatch, buys, sells, elapsed, book, reason)
    print('withdrawal', at, *stopped)
    if book == 'pending_cancel' or reason == 'frame_not_newer':
        assert stopped == (0, int(book is not None))
    else:
        assert stopped == (buys, sells)


@pytest.mark.asyncio
@pytest.mark.parametrize('book', ['pending_create', 'pending_cancel'])
@pytest.mark.parametrize('pair', ['BTC-USDT', 'LIFE-USDT'])
@pytest.mark.parametrize('case,expected', [
    ('funded', (0, 1)), ('base_short', (0, 10)), ('quote_short', (10, 1)), ('transient_short', (10, 1)),
    ('signed_short', (10, 1)), ('stale', (10, 10)),
    ('stop', (10, 10)), ('changed_owner', (10, 10)), ('orphan_cancel', (10, 10)),
    ('private_during_read', (10, 10)), ('requeue_during_read', (10, 10)), ('requeue_after', (10, 10)),
    ('principal', (10, 10)), ('generation', (10, 10)), ('lost', (10, 10)), ('churn', (10, 10)),
    ('partial', (10, 10)), ('fill', (10, 10)), ('live', (10, 10)), ('shadow', (10, 10)), ('deadline', (10, 10)),
])
async def test_only_independently_funded_acknowledged_peers_wait(monkeypatch, book, pair, case, expected):
    assert await replay(monkeypatch, 10, 10, 300 if case == 'deadline' else 80,
                        book, 'signed_evidence_changed', case=case, pair=pair) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize('case,expected', [
    ('funded', (0, 0)), ('base_short', (0, 10)), ('quote_short', (10, 0)), ('generation', (10, 10)),
    ('signed_short', (10, 0)), ('stale', (10, 10)), ('requeue_after', (10, 10)),
    ('principal', (10, 10)), ('live', (10, 10)), ('shadow', (10, 10)), ('fill', (10, 10)), ('deadline', (10, 10)),
])
async def test_equal_timestamp_uses_both_floors_or_denies(monkeypatch, case, expected):
    assert await replay(monkeypatch, 10, 10, 300 if case == 'deadline' else 80, None, 'frame_not_newer', case=case) == expected


@pytest.mark.asyncio
async def test_pending_buy_never_releases_its_hold(monkeypatch):
    assert await replay(monkeypatch, 10, 10, 80, 'pending_create', 'signed_evidence_changed', case='pending_buy') == (1, 0)
