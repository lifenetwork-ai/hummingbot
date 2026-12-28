"""One feed, different obligation proofs. No signed read can be inferred from a recheck log."""
from test.hummingbot.connector.okx_lifecycle_replay import cash, managed_spot_book, signed, wallet_valuation_rows
from unittest.mock import AsyncMock

import pytest

from hummingbot.connector.okx_account_observations import apply_private_account_update
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.order_submission_guard import admission_balance


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['equal', 'rising', 'falling', 'signed_short', 'short', 'limit', 'margin', 'availability'])
@pytest.mark.parametrize('sides,zero_margin', [((TradeType.BUY, TradeType.SELL), False), ((TradeType.BUY,), False),
                                               ((TradeType.SELL,), False), ((TradeType.SELL,), True), ((), True)])
async def test_one_feed_across_books_preserves_spending_limits(case, sides, zero_margin):
    original, frame = wallet_valuation_rows(case, zero_margin=zero_margin)
    with managed_spot_book(sides) as (market, owner):
        await signed(market, 1100, original, cash('BTC', 1000))
        snapshot = market.balance_snapshot
        assert not hasattr(snapshot.spot_mark, 'book')
        held = owner.spot_outflow.projection.reserved()
        proof = market.spot_wallet_obligations(snapshot.spot_book)
        buying = TradeType.BUY in sides
        assert proof.state.name == ('VERIFIED' if buying else 'PROVED_ZERO')
        assert proof.cost == held
        apply_private_account_update(market, dict(uTime='1200', details=[frame]))
        assert market.balance_snapshot is snapshot
        assert admission_balance(market, 'BTC').spendable(spot=True) == 8
        blocked = not buying or case not in ('equal', 'rising', 'falling')
        assert bool(market.balance_faults) == blocked
        assert market._poll_notifier.is_set() == blocked
        market._api_get = AsyncMock(return_value=dict(code='0', data=[dict(uTime='1300', details=[frame, cash('BTC', 1000)])]))
        market._update_order_status = AsyncMock()
        if market._poll_notifier.is_set():
            await market._run_status_poll(market._poll_notifier)
        assert market._api_get.await_count == int(blocked)
        assert owner.spot_outflow.projection.reserved() == held


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['session', 'owner', 'binding', 'tracker', 'lost_ack', 'pending', 'sent', 'cancel',
                                    'terminal', 'fill', 'recovery', 'unbound', 'clock', 'missing_ledger', 'reservation'])
async def test_zero_requires_complete_current_evidence(change):
    with managed_spot_book((TradeType.SELL,)) as (market, owner):
        guard = owner.spot_outflow
        await signed(market, 1100, wallet_valuation_rows('equal')[0], cash('BTC', 1000))
        anchor = market.balance_snapshot.spot_book
        assert market.spot_wallet_obligations(anchor).state.name == 'PROVED_ZERO'
        if change == 'session':
            owner.mm_wallet_scope = ('session', 2)
        elif change == 'owner':
            owner.generation += 1
        elif change == 'binding':
            market.account_uid = 'changed'
        elif change == 'tracker':
            market._order_tracker.stop_tracking_order('sell')
        elif change == 'lost_ack':
            del market.in_flight_orders['sell']._spot_wallet_ack
        elif change == 'pending':
            owner.active_intents.add('new')
        elif change == 'sent':
            owner.sent_intents.add('new')
        elif change == 'cancel':
            market._poll_notifier.pending_cancels['sell'] = market.in_flight_orders['sell']
        elif change == 'terminal':
            guard.terminal_pending['orphan'] = True
        elif change == 'fill':
            guard._late_fill_commits.add('orphan')
        elif change == 'recovery':
            owner.automatic_recovery.active = True
        elif change == 'unbound':
            guard.binding = None
        elif change == 'clock':
            guard._clock_unverified = True
        elif change == 'missing_ledger':
            guard.projection = None
        elif change == 'reservation':
            guard.projection.reservations['orphan'] = object()
        proof = market.spot_wallet_obligations(anchor)
        assert proof.state.name == 'UNKNOWN' and proof.cost is None and proof.principal is None


@pytest.mark.asyncio
async def test_wallet_comparison_cannot_clear_a_hold_or_extend_freshness(monkeypatch):
    from hummingbot.core.spot_wallet_policy import WalletAction
    from hummingbot.logger.service_logging import ServiceFormatter
    from hummingbot.strategy_v2.utils.mm_admission import entry_funds

    with managed_spot_book() as (market, owner):
        original, frame = wallet_valuation_rows('availability')
        await signed(market, 1100, original, cash('BTC', 1000))
        apply_private_account_update(market, dict(uTime='1200', details=[frame]))
        evidence = market.wallet_evidence
        snapshot = evidence.snapshot
        saved = owner.spot_outflow.projection.reserved()
        market._api_get = AsyncMock(side_effect=AssertionError('shadow I/O'))
        shadow = evidence.comparison
        assert not shadow.differences
        with pytest.raises(ValueError, match='account_balance_unavailable'):
            entry_funds(market, 'BTC-USDT', spot=True)
        assert shadow.compared == 2 and not shadow.differences
        from hummingbot.core import spot_wallet_policy

        candidate = spot_wallet_policy.decide_wallet

        def unsafe(*args, **kwargs):
            from dataclasses import replace
            return replace(candidate(*args, **kwargs), blocker=None)

        monkeypatch.setattr(spot_wallet_policy, 'decide_wallet', unsafe)
        for _ in range(12):
            with pytest.raises(ValueError, match='account_balance_unavailable'):
                entry_funds(market, 'BTC-USDT', spot=True, side=TradeType.SELL)
        assert shadow.differences == shadow.unsupported == 12
        assert shadow.last.action is WalletAction.SEND and not shadow.last.buy
        assert shadow.last.missing == ('quote',)
        import json
        import logging
        log = logging.getLogger().makeRecord('wallet', logging.INFO, '', 0, 'sample', (), None,
                                             extra=evidence.diagnostics(snapshot.read_started_ns))
        payload = json.loads(ServiceFormatter('json', {}).format(log))
        assert payload['wallet_shadow_unsupported_total'] == 12
        assert payload['wallet_shadow_last'] == 'send:sell:account_balance_unavailable:allowed:quote'
        assert 'fixture' not in str(payload) and 'venue-' not in str(payload)

        def broken(*args, **kwargs):
            raise ValueError('shadow failure')

        monkeypatch.setattr(spot_wallet_policy, 'decide_wallet', broken)
        with pytest.raises(ValueError, match='account_balance_unavailable'):
            entry_funds(market, 'BTC-USDT', spot=True, side=TradeType.BUY)
        assert shadow.dropped == 1
        assert market.balance_faults and evidence.snapshot is snapshot
        market._api_get.assert_not_called()
        assert owner.spot_outflow.projection.reserved() == saved
