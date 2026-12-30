"""Exercise controller withdrawal and OKX order terms through the durable send gate."""
import time
from dataclasses import replace
from decimal import Decimal
from test.hummingbot.connector.test_okx_account_observations import (
    cash,
    interleave_wallet,
    private_account_update,
    read_wallet,
)
from test.integration.postgres.test_mm_joint_send_readiness import jointly_ready, observe_joint_account
from test.integration.postgres.test_ownership import assistant, owned as _owned
from test.integration.postgres.test_reduction_transport import send
from types import SimpleNamespace

import pytest

from hummingbot.connector import okx_account_observations
from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative
from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
from hummingbot.connector.okx_account_observations import BalanceSnapshot, apply_private_account_update
from hummingbot.connector.okx_order_status import remember_rejected_price
from hummingbot.core.admission_snapshot import admission_observations
from hummingbot.core.data_type.common import OrderType, PositionAction, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee
from hummingbot.core.order_submission_guard import (
    SessionSubmissionBlocked,
    SubmissionBlocked,
    session_order_scope,
    spot_create_before_send,
)
from hummingbot.model.runtime_journal import SubmissionAttempt
from hummingbot.strategy_v2.models.base import RunnableStatus

owned = _owned


def prepare_opening(owned, venue, side):
    host, controllers = jointly_ready(owned, False)
    controller = next(item for item in controllers if item.config.connector_name == venue)
    connector = controller.market_data_provider.get_connector_with_fallback(venue)
    connector.name = connector.display_name = venue
    connector.authenticator = SimpleNamespace(api_key='offline-test-only')
    connector._format_size_to_amount.side_effect = lambda pair, size: Decimal(size)
    connector.in_flight_orders = {}
    connector.get_order_price_quantum.return_value = Decimal('.00000001')
    connector.quantize_order_price.side_effect = lambda pair, value: value
    connector.quantize_order_amount.side_effect = lambda pair, value: value
    owned.recorder._markets = [connector]
    owned.owner.connectors = {venue: connector}
    owned.owner.mm_order_ready_check = host.mm_runtime_order_ready

    entry = next(action.executor_config for action in controller.create_actions_proposal()
                 if action.executor_config.side == side)
    entry.controller_id = controller.config.id
    identity = 'pending-maker'
    order = InFlightOrder(identity, entry.trading_pair, OrderType.LIMIT_MAKER, side, entry.amount,
                          time.time(), entry.entry_price, position=PositionAction.OPEN, leverage=entry.leverage)
    connector.in_flight_orders[identity] = order
    connector.tracking_states = {identity: order.to_json()}
    controller.executors_info = [SimpleNamespace(
        id=entry.id, is_active=True, is_trading=False, status=RunnableStatus.RUNNING,
        config=entry, custom_info={'level_id': entry.level_id, 'order_ids': [identity]})]
    data = dict(clOrdId=identity, instId=order.trading_pair, side=side.name.lower(), sz=str(order.amount),
                px=str(order.price), ordType='post_only', tdMode='cash')
    if venue == 'okx_perpetual':
        data.update(instId=order.trading_pair + '-SWAP', tdMode='cross', posSide='long' if side == TradeType.BUY else 'short')
    return host, controller, connector, entry, order, data


@pytest.mark.parametrize('venue', ['okx', 'okx_perpetual'])
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
def test_readiness_and_quote_share_only_the_current_gate(owned, venue, side):
    host, _, connector, entry, order, data = prepare_opening(owned, venue, side)
    gates, quotes = [], []

    def ready(market, candidate):
        snapshot = admission_observations(candidate)
        assert snapshot.order is candidate
        gates.append(snapshot)
        return host.mm_runtime_order_ready(market, candidate)

    def quote(market, candidate):
        quotes.append(admission_observations(candidate))
        return host.mm_quote_valid(market, candidate)

    owned.owner.mm_order_ready_check = ready
    owned.owner.mm_quote_check = quote
    rest, transport = assistant()
    with session_order_scope('joint-session', 0, level_id=entry.level_id, executor=entry.model_dump(mode='json')):
        owned.owner.before_order(connector, order)
        owned.loop.run_until_complete(send(rest, data))
    transport.call.assert_awaited_once()
    assert [gate.dispatch for gate in gates] == [False, False, True]
    assert len(quotes) == len(gates) and all(a is b for a, b in zip(quotes, gates))
    assert len({id(gate) for gate in gates}) == 3
    assert all(gate.order is None and gate.balances is None and gate.controllers is None for gate in gates)


@pytest.mark.parametrize('venue', ['okx', 'okx_perpetual'])
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('change', [
    'none', 'no_spread', 'revoke', 'stop', 'wrong_mode', 'wrong_mode_no_spread', 'missing_mode',
    'lost_scope', 'extra_algo', 'stop_before_intent', 'revoke_before_intent', 'stop_during_marker', 'revoke_during_marker',
])
def test_opening_authority_after_intent(owned, monkeypatch, venue, side, change):
    _, controller, connector, entry, order, data = prepare_opening(owned, venue, side)
    identity = order.client_order_id
    if change in ('no_spread', 'wrong_mode_no_spread'):
        owned.owner.mm_quote_check = None
    rest, transport = assistant()
    with session_order_scope('joint-session', 0, level_id=entry.level_id, executor=entry.model_dump(mode='json')):
        if change in ('stop_before_intent', 'revoke_before_intent'):
            if change == 'stop_before_intent':
                assert controller.stop_quote_actions()
            else:
                controller.revoke_session()
            with pytest.raises(SubmissionBlocked):
                owned.owner.before_order(connector, order)
            assert identity not in owned.owner.sent_intents
            transport.call.assert_not_awaited()
            return
        owned.owner.before_order(connector, order)
        if change in ('none', 'no_spread'):
            owned.loop.run_until_complete(send(rest, data))
            transport.call.assert_awaited_once()
            return
        if change in ('stop_during_marker', 'revoke_during_marker'):
            commit = owned.owner._record_send_attempt

            async def interrupt(*args, **kwargs):
                await commit(*args, **kwargs)
                if change == 'stop_during_marker':
                    assert controller.stop_quote_actions()
                else:
                    controller.revoke_session()

            monkeypatch.setattr(owned.owner, '_record_send_attempt', interrupt)
            with pytest.raises(SubmissionBlocked):
                owned.loop.run_until_complete(send(rest, data))
            transport.call.assert_not_awaited()
            assert identity in owned.owner.sent_intents
            return
        if change == 'revoke':
            controller.revoke_session()
        elif change == 'stop':
            assert controller.stop_quote_actions()
        elif change in ('wrong_mode', 'wrong_mode_no_spread'):
            if venue == 'okx_perpetual':
                data['posSide'] = 'short' if side == TradeType.BUY else 'long'
            else:
                data['tdMode'] = 'cross'
        elif change == 'missing_mode':
            del data['tdMode']
        elif change == 'extra_algo':
            data['attachAlgoOrds'] = [{'tpTriggerPx': '110', 'tpOrdPx': '-1'}]
        with pytest.raises(SubmissionBlocked):
            if change == 'lost_scope':
                with session_order_scope('joint-session', 0):
                    owned.loop.run_until_complete(send(rest, data))
            else:
                owned.loop.run_until_complete(send(rest, data))
    transport.call.assert_not_awaited()
    assert identity not in owned.owner.sent_intents


@pytest.mark.parametrize('venue', ['okx', 'okx_perpetual'])
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('change,reason', [
    ('checkpoint', 'position_checkpoint_pending'),
    ('peer', 'market_data_unavailable'),
    ('cap', 'exposure_limit'),
    ('collateral', 'insufficient_collateral'),
    ('price', 'exchange_price_limit'),
    ('spread', 'spread_policy_quote_rejected'),
])
def test_risk_change_during_marker(owned, monkeypatch, venue, side, change, reason):
    host, controller, connector, entry, order, data = prepare_opening(owned, venue, side)
    peer = next(item for item in host._mm_controllers() if item is not controller)
    rest, transport = assistant()
    commit = owned.owner._record_send_attempt

    async def interrupt(*args, **kwargs):
        await commit(*args, **kwargs)
        if change == 'checkpoint':
            host.hb.trading_core.strategy = SimpleNamespace(controller_reports_error=reason)
        elif change == 'peer':
            peer.market_data_provider.ready = False
        elif change == 'cap':
            name = peer.config.connector_name
            market = peer.market_data_provider.get_connector_with_fallback(name)
            observe_joint_account(market, name, (1701, 200 if name == 'okx_perpetual' else 0))
        elif change == 'collateral':
            host._mm_available_quote = lambda controllers: Decimal(0)
        elif change == 'price':
            remember_rejected_price(connector, order.trading_pair, side, order.price)
        elif change == 'spread':
            monkeypatch.setattr(controller, 'spread_quote_valid', lambda *args, **kwargs: False)

    monkeypatch.setattr(owned.owner, '_record_send_attempt', interrupt)
    with session_order_scope(entry.mm_session_id, entry.mm_generation, level_id=entry.level_id,
                             executor=entry.model_dump(mode='json')):
        owned.owner.before_order(connector, order)
        if change == 'collateral' and venue == 'okx' and side == TradeType.SELL:
            # A funded Spot sale consumes base, not the shared quote balance.
            owned.loop.run_until_complete(send(rest, data))
            transport.call.assert_awaited_once()
            return
        with pytest.raises(SessionSubmissionBlocked, match=reason):
            owned.loop.run_until_complete(send(rest, data))
    transport.call.assert_not_awaited()
    assert order.client_order_id in owned.owner.sent_intents
    with owned.manager.get_new_session() as db:
        assert db.get(SubmissionAttempt, order.client_order_id).state == 'possibly_sent'


@pytest.mark.parametrize('venue', ['okx', 'okx_perpetual'])
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
def test_native_creator_retires_only_its_own_confirmed_marker_on_handoff(owned, monkeypatch, venue, side):
    _, _, connector, entry, order, data = prepare_opening(owned, venue, side)
    rest, transport = assistant()
    order._local_submission_in_progress = True

    async def handoff():
        owned.owner.allow_new_orders = False

    async def create():
        with session_order_scope(entry.mm_session_id, entry.mm_generation, level_id=entry.level_id,
                                 executor=entry.model_dump(mode='json')):
            await owned.owner.admit_order(connector, order)
            with pytest.raises(SessionSubmissionBlocked, match='authority changed'):
                await send(rest, data)

    monkeypatch.setattr(owned.owner, '_drain_mm_drawdown_checkpoint', handoff)
    owned.loop.run_until_complete(create())
    transport.call.assert_not_awaited()
    assert owned.owner.unsent_rejections[order.client_order_id] is order
    with owned.manager.get_new_session() as db:
        attempt = db.get(SubmissionAttempt, order.client_order_id)
        assert attempt.state == 'rejected' and attempt.receipt is None
        assert attempt.payload_hash and attempt.deadline_ms


@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('change', ['frozen', 'expired', 'invalid', 'fee_increased'])
def test_spot_dispatch_rechecks_free_cash_after_marker_without_scoped_recovery(owned, monkeypatch, side, change):
    _, _, connector, entry, order, data = prepare_opening(owned, 'okx', side)
    rest, transport = assistant()
    asset = 'USDT' if side == TradeType.BUY else order.trading_pair.split('-')[0]
    connector.balance_snapshot = BalanceSnapshot()
    connector.balance_faults = {}
    connector._wallet_frame_ms = {}
    connector.balance_observation_times = {}
    connector._account_equity_version = (0, None)
    connector.account_balance_observations = {
        token: dict(cash_balance=connector.get_balance(token), available_cash=connector.get_available_balance(token),
                    observed_at=time.time()) for token in order.trading_pair.split('-')}
    if change == 'fee_increased':
        principal = order.amount * order.price if side == TradeType.BUY else order.amount
        connector.account_balance_observations[asset]['available_cash'] = principal
    initial = connector.account_balance_observations[asset]['available_cash']
    commit = owned.owner._record_send_attempt

    async def change_wallet(*args, **kwargs):
        await commit(*args, **kwargs)
        if change == 'frozen':
            connector.account_balance_observations[asset]['available_cash'] = Decimal(0)
        elif change == 'fee_increased':
            connector.get_fee.return_value = AddedToCostTradeFee(percent=Decimal('.001'))
        elif change == 'expired':
            connector.account_balance_observations[asset]['observed_at'] -= 3600
        else:
            apply_private_account_update(connector, dict(details=[dict(ccy=asset, cashBal='NaN', uTime='1000')]))

    monkeypatch.setattr(owned.owner, '_record_send_attempt', change_wallet)
    with session_order_scope(entry.mm_session_id, entry.mm_generation, level_id=entry.level_id,
                             executor=entry.model_dump(mode='json')):
        owned.owner.before_order(connector, order)
        with pytest.raises(SessionSubmissionBlocked, match='entry_admission_changed gate=dispatch wallet_pending=0') as rejected:
            owned.loop.run_until_complete(send(rest, data))
        reason = 'account_balance_unavailable'
        if change in ('frozen', 'fee_increased'):
            reason = 'insufficient_quote_balance' if side == TradeType.BUY else 'insufficient_base_balance'
        assert f'entry_denial={reason}' in str(rejected.value)
    transport.call.assert_not_awaited()
    assert connector.account_balance_observations[asset]['available_cash'] == (0 if change == 'frozen' else initial)


@pytest.mark.parametrize('case', [
    'at_cap', 'cash_at_cap', 'signed_zero', 'stale_zero', 'undated_omission', 'reappears',
    'invalid_reappearance', 'undated_high_last', 'undated_low_last', 'reconfirmed_zero', 'undated_rest',
    'omission_before_ws', 'omission_after_ws',
])
def test_spot_buy_requires_verified_inventory_after_send_marker(owned, monkeypatch, case):
    _, controller, connector, entry, order, data = prepare_opening(owned, 'okx', TradeType.BUY)
    rest, transport = assistant()
    commit = owned.owner._record_send_attempt

    async def change_wallet(*args, **kwargs):
        await commit(*args, **kwargs)
        wallet = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
        stamp = int(time.time() * 1000) - 1500
        asset = order.trading_pair.split('-')[0]
        base = cash(asset, controller.config.max_base_inventory, stamp)
        quote = cash('USDT', 10000, stamp)
        if case in ('undated_high_last', 'undated_low_last'):
            await private_account_update(wallet, dict(details=[cash(asset, 500, stamp)]))
            for amount in ([1, 10000] if case == 'undated_high_last' else [10000, 1]):
                await private_account_update(wallet, dict(details=[cash('USDT', amount, '')]))
        elif case == 'undated_rest':
            await read_wallet(wallet, stamp, quote, cash(asset, 500, stamp))
            await read_wallet(wallet, '', cash('USDT', 0, ''), cash(asset, 500, stamp))
        elif case == 'cash_at_cap':
            await read_wallet(wallet, stamp, quote, dict(base, eq='500', availEq='500'))
        elif case in ('omission_before_ws', 'omission_after_ws'):
            if case == 'omission_before_ws':
                await read_wallet(wallet, stamp, quote)
            await private_account_update(wallet, dict(uTime=str(stamp), details=[base]))
            if case == 'omission_after_ws':
                await read_wallet(wallet, stamp, quote)
        elif case in ('at_cap', 'undated_omission'):
            await read_wallet(wallet, stamp, quote, base)
            if case == 'undated_omission':
                await read_wallet(wallet, '', quote)
        else:
            await read_wallet(wallet, stamp, quote)
            if case == 'stale_zero':
                wallet.wallet_evidence.snapshot = replace(wallet.balance_snapshot, observed_at=time.time() - 600)
                await private_account_update(wallet, dict(details=[cash('USDT', 10000, stamp + 500)]))
            if case in ('reappears', 'invalid_reappearance', 'reconfirmed_zero'):
                row = dict(base, uTime='')
                if case == 'invalid_reappearance':
                    row['availBal'] = 'NaN'
                await private_account_update(wallet, dict(uTime=str(stamp + 500), details=[row]))
                if case == 'reconfirmed_zero':
                    await read_wallet(wallet, stamp + 1000, quote)
        use_wallet(connector, wallet)

    monkeypatch.setattr(owned.owner, '_record_send_attempt', change_wallet)
    with session_order_scope(entry.mm_session_id, entry.mm_generation, level_id=entry.level_id,
                             executor=entry.model_dump(mode='json')):
        owned.owner.before_order(connector, order)
        if case in ('signed_zero', 'reconfirmed_zero'):
            owned.loop.run_until_complete(send(rest, data))
            transport.call.assert_awaited_once()
        else:
            with pytest.raises(SessionSubmissionBlocked):
                owned.loop.run_until_complete(send(rest, data))
            transport.call.assert_not_awaited()


@pytest.mark.parametrize("venue", ["okx", "okx_perpetual"])
@pytest.mark.parametrize("side", [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize("change", ["uid", "unknown", "environment", "site", "same",
                                    "both_uid", "both_environment", "both_site"])
def test_shared_identity_at_dispatch_without_optional_risk_guards(owned, monkeypatch, venue, side, change):
    host, _, connector, entry, order, data = prepare_opening(owned, venue, side)
    markets = {c.config.connector_name: c.market_data_provider.get_connector_with_fallback(c.config.connector_name)
               for c in host._mm_controllers()}
    for market in markets.values():
        market.account_uid = "A"
        market.trading_environment = "demo"
        market.okx_environment = SimpleNamespace(site="www")
    owned.owner.connectors = markets
    assert owned.owner.spot_outflow is None and owned.owner.volatility_checkpoints is None
    commit = owned.owner._record_send_attempt
    peer = markets["okx_perpetual" if venue == "okx" else "okx"]

    async def change_peer(*args, **kwargs):
        result = await commit(*args, **kwargs)
        if change == "uid":
            peer.account_uid = "B"
        elif change == "unknown":
            peer.account_uid = None
        elif change == "environment":
            peer.trading_environment = "live"
        elif change == "site":
            peer.okx_environment.site = "my"
        elif change.startswith("both_"):
            for market in markets.values():
                if change == "both_uid":
                    market.account_uid = "B"
                elif change == "both_environment":
                    market.trading_environment = "live"
                else:
                    market.okx_environment.site = "my"
        return result

    monkeypatch.setattr(owned.owner, "_record_send_attempt", change_peer)
    rest, transport = assistant()
    with session_order_scope(entry.mm_session_id, entry.mm_generation, level_id=entry.level_id,
                             executor=entry.model_dump(mode="json")):
        owned.owner.before_order(connector, order)
        if change == "same":
            owned.loop.run_until_complete(send(rest, data))
            transport.call.assert_awaited_once()
        else:
            with pytest.raises(SubmissionBlocked, match="identity_unavailable|binding_mismatch"):
                owned.loop.run_until_complete(send(rest, data))
            transport.call.assert_not_awaited()


@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('arrival', ['before', 'during', 'after', 'newer'])
@pytest.mark.parametrize('proof', ['overlap', 'omission', 'regression', 'missing-envelope', 'undated-rest', 'freeze-return'])
def test_spot_dispatch_respects_signed_wallet_after_marker(owned, monkeypatch, side, arrival, proof):
    _, _, connector, entry, order, data = prepare_opening(owned, 'okx', side)
    rest, transport = assistant()
    commit = owned.owner._record_send_attempt

    async def change_wallet(*args, **kwargs):
        await commit(*args, **kwargs)
        wallet = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
        stamp = int(time.time() * 1000) - 1500
        base = order.trading_pair.split('-')[0]
        asset, other = ('USDT', base) if side == TradeType.BUY else (base, 'USDT')
        amounts = {'USDT': 10000, base: 500}
        tick = stamp + 50 if arrival == 'newer' else stamp if proof == 'omission' else stamp - 100
        frame = dict(uTime=str(tick), details=[cash(asset, amounts[asset], tick)])
        if proof == 'freeze-return':
            # A later WS frame repeats the original freeze while REST reports
            # a temporary release at the same currency tick.
            frozen = dict(cash(asset, amounts[asset], stamp - 100), availBal='0', availEq='0', frozenBal=str(amounts[asset]))
            await read_wallet(wallet, stamp - 50, frozen, cash(other, amounts[other], stamp - 100))
            if arrival != 'newer':
                frame = dict(uTime=str(stamp + 10), details=[frozen])
        if proof == 'missing-envelope':
            del frame['uTime']

        async def request(**kwargs):
            if arrival == 'during':
                await private_account_update(wallet, frame)
            rows = [cash(other, amounts[other], stamp)]
            if proof != 'omission':
                # With a missing clock, even a funded signed row must not
                # reach the transport until the two sources can be ordered.
                if proof == 'freeze-return':
                    rows.append(cash(asset, amounts[asset], stamp - 100))
                elif proof in ('missing-envelope', 'undated-rest'):
                    rows.append(cash(asset, amounts[asset] * 2, '' if proof == 'undated-rest' else stamp - 100))
                else:
                    rows.append(cash(asset, 0, stamp - 200))
            return dict(code='0', data=[dict(uTime=str(stamp), details=rows)])

        if proof == 'regression':
            await read_wallet(wallet, stamp - 100, cash(asset, amounts[asset], stamp - 100))
        if arrival == 'before':
            await private_account_update(wallet, frame)
        wallet._api_get = wallet._api_request = request
        await wallet._update_balances()
        if arrival in ('after', 'newer'):
            await private_account_update(wallet, frame)
        use_wallet(connector, wallet)

    monkeypatch.setattr(owned.owner, '_record_send_attempt', change_wallet)
    with session_order_scope(entry.mm_session_id, entry.mm_generation, level_id=entry.level_id,
                             executor=entry.model_dump(mode='json')):
        owned.owner.before_order(connector, order)
        if arrival != 'newer':
            with pytest.raises(SessionSubmissionBlocked, match='entry_admission_changed'):
                owned.loop.run_until_complete(send(rest, data))
            transport.call.assert_not_awaited()
        else:
            owned.loop.run_until_complete(send(rest, data))
            transport.call.assert_awaited_once()


def use_wallet(connector, wallet):
    # Keep the authenticated fixture's order tracker and use the real OKX wallet evidence.
    for key in ('balance_snapshot', 'balance_faults', 'balance_observation_times', '_wallet_frame_ms',
                'account_balance_observations', 'frozen_quote_observation'):
        setattr(connector, key, getattr(wallet, key))
    connector.get_balance.side_effect = wallet.get_balance
    connector.get_available_balance.side_effect = wallet.get_available_balance


@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('stage,outcome,arrival', [
    (stage, outcome, arrival) for stage in ('intent', 'final')
    for outcome in ('ready', 'insufficient', 'stopped', 'timeout', 'new_conflict', 'repaired', 'repaired_insufficient',
                    'sibling_recheck', 'sibling_insufficient', 'moving_quote', 'moving_quote_insufficient',
                    'queued_again', 'queued_again_insufficient')
    for arrival in (('before', 'during', 'after') if outcome in ('ready', 'insufficient') else ('after',))
] + [
    (stage, outcome, 'in_read') for stage in ('intent', 'final')
    for outcome in ('queued_again', 'queued_again_insufficient')
] + [('final', 'expired', 'after'), ('final', 'ready', 'queued')])
def test_unsent_spot_quote_rechecks_signed_wallet_before_admission(owned, stage, side, outcome, arrival, monkeypatch):
    _, _, connector, entry, order, data = prepare_opening(owned, 'okx', side)
    order._local_submission_in_progress = order._managed_before_transport = True
    rest, transport = assistant()
    wallet = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    base, quote = order.trading_pair.split('-')
    asset = quote if side == TradeType.BUY else base
    amounts = {quote: 10000, base: 500}
    stamp = int(time.time() * 1000) - 1000
    wallet_waits = []
    turns = []
    acquire = owned.recorder.order_writes.acquire
    reads = []
    read_authority = owned.owner._read_order_authority

    def reply_on_wait(event, reply):
        # Deliver the simulated reply when admission reaches this exact proof.
        # A separate driver task can miss the shared wallet deadline and then
        # mask the admission result with its own timeout during teardown.
        wait = event.wait

        async def observe_wait():
            assert not event.is_set()
            assert not owned.owner.submission_admission.locked() and not owned.owner.order_write_scope().locked()
            assert order.client_order_id not in owned.owner.sent_intents
            transport.call.assert_not_awaited()
            wallet_waits.append(event)
            await reply()
            if outcome != 'timeout':
                assert event.is_set()
            return await wait()

        monkeypatch.setattr(event, 'wait', observe_wait)

    async def dispute_again():
        # A second conflict arrives after the first signed reply, either
        # in the writer queue or while the authority query is in progress.
        await private_account_update(wallet, dict(uTime=str(stamp + 130), details=[cash(asset, 1, stamp + 100)]))
        use_wallet(connector, wallet)
        second, = okx_account_observations.pending_wallet_rechecks(wallet, order.trading_pair)

        async def confirm_again():
            assert len(reads) == int(arrival == 'in_read')
            if outcome == 'queued_again_insufficient':
                amounts[asset] = 0
            await read_wallet(wallet, stamp + 200, *(cash(k, v, stamp + 200) for k, v in amounts.items()))
            use_wallet(connector, wallet)

        reply_on_wait(second, confirm_again)

    async def count_read(*args, **kwargs):
        reads.append(kwargs.get('client_id'))
        result = await read_authority(*args, **kwargs)
        if arrival == 'in_read' and len(reads) == 1:
            await dispute_again()
        return result

    async def count_turn(**kwargs):
        turns.append(kwargs.get('operation'))
        if arrival == 'queued' and len(turns) == 1:
            use_wallet(connector, wallet)
        if outcome.startswith('queued_again') and arrival != 'in_read' and len(turns) == 1:
            await dispute_again()
        return await acquire(**kwargs)

    async def expired(request):
        request.headers['expTime'] = str(stamp)
        return request

    if outcome == 'expired':
        rest._auth = SimpleNamespace(rest_authenticate=expired)

    async def confirm():
        assert (order.client_order_id in owned.owner.active_intents) == (stage == 'final')
        assert spot_create_before_send(connector, order, entry)
        if outcome == 'timeout':
            return
        if outcome == 'stopped':
            owned.owner.begin_shutdown()
        if outcome in ('repaired', 'repaired_insufficient'):
            broken = dict(cash(asset, 1, stamp + 50), eq='invalid')
            await private_account_update(wallet, dict(uTime=str(stamp + 50), details=[broken]))
            assert not okx_account_observations.pending_wallet_rechecks(wallet, order.trading_pair)
        if outcome in ('insufficient', 'repaired_insufficient', 'moving_quote_insufficient'):
            amounts[asset] = 0
        await read_wallet(wallet, stamp + 100, *(cash(k, v, stamp + 100) for k, v in amounts.items()))
        if outcome == 'new_conflict':
            await private_account_update(wallet, dict(uTime=str(stamp + 100), details=[cash(asset, 1, stamp + 100)]))
        if outcome.startswith('sibling_'):
            # A different currency becomes disputed before the first waiter runs.
            other = base if asset == quote else quote
            await private_account_update(wallet, dict(uTime=str(stamp + 120), details=[cash(other, 1, stamp + 100)]))
            use_wallet(connector, wallet)
            sibling, = okx_account_observations.pending_wallet_rechecks(wallet, order.trading_pair)

            async def confirm_sibling():
                if outcome == 'sibling_insufficient':
                    amounts[asset] = 0
                await read_wallet(wallet, stamp + 200, *(cash(k, v, stamp + 200) for k, v in amounts.items()))
                use_wallet(connector, wallet)

            reply_on_wait(sibling, confirm_sibling)
        use_wallet(connector, wallet)

    async def submit():
        if stage == 'final':
            await owned.owner.admit_order(connector, order)
        monkeypatch.setattr(owned.owner, '_read_order_authority', count_read)
        monkeypatch.setattr(owned.recorder.order_writes, 'acquire', count_turn)
        signed = dict(uTime=str(stamp), details=[cash(k, v, stamp) for k, v in amounts.items()])
        frame = dict(uTime=str(stamp), details=[cash(asset, 1, stamp)])
        if outcome.startswith('moving_quote'):
            # Existing funded orders may survive these frames. New orders on
            # either side still wait for the later signed account read.
            await read_wallet(wallet, stamp, *signed['details'])
            for offset, frozen in [(10, '10'), (40, '10.1')]:
                row = dict(cash(quote, amounts[quote], stamp), availBal='8000', availEq='8000', frozenBal=frozen)
                await private_account_update(wallet, dict(uTime=str(stamp + offset), details=[row]))
            assert wallet.balance_faults[quote].needs_signed_read
        else:
            await interleave_wallet(wallet, 'after' if arrival in ('queued', 'in_read') else arrival, signed, frame)
            assert wallet.balance_faults[asset].needs_signed_read
        if arrival != 'queued':
            use_wallet(connector, wallet)
        event, = okx_account_observations.pending_wallet_rechecks(wallet, order.trading_pair)
        reply_on_wait(event, confirm)
        if stage == 'intent':
            await owned.owner.admit_order(connector, order)
        await send(rest, data)

    with session_order_scope(entry.mm_session_id, entry.mm_generation, level_id=entry.level_id,
                             executor=entry.model_dump(mode='json')):
        if outcome in ('ready', 'repaired', 'sibling_recheck', 'moving_quote', 'queued_again'):
            owned.loop.run_until_complete(submit())
            transport.call.assert_awaited_once()
            assert not spot_create_before_send(connector, order, entry)
            # A dispute known before queueing must not cost a second writer turn.
            expected_reads = ([None] if stage == 'intent' else []) + [order.client_order_id]
            if arrival == 'in_read':
                expected_reads.insert(0, expected_reads[0])
            assert reads == expected_reads
            queued = arrival == 'queued' or outcome == 'queued_again'
            assert turns.count('final_authority') == 1 + int(queued and stage == 'final')
            assert turns.count('intent') == (1 + int(queued) if stage == 'intent' else 0)
        else:
            reason = {'expired': 'expired during wallet verification', 'stopped': None}.get(outcome, 'entry_admission_changed')
            with pytest.raises(SubmissionBlocked, match=reason) as rejection:
                owned.loop.run_until_complete(submit())
            if reason == 'entry_admission_changed':
                pending = int(outcome in ('timeout', 'new_conflict'))
                assert f'gate={stage} wallet_pending={pending}' in str(rejection.value)
            transport.call.assert_not_awaited()
            assert order.client_order_id not in owned.owner.sent_intents
        expected_waits = 2 if outcome.startswith(('sibling_', 'queued_again')) else 1
        assert len(wallet_waits) == len(set(wallet_waits)) == expected_waits


@pytest.mark.parametrize('venue', ['okx', 'okx_perpetual'])
@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('arrival', ['other-first', 'other-last', 'confirmed'])
def test_dispatch_rechecks_currency_independently_of_account_tick(owned, monkeypatch, venue, side, arrival):
    _, _, connector, entry, order, data = prepare_opening(owned, venue, side)
    rest, transport = assistant()
    commit = owned.owner._record_send_attempt

    async def change_wallet(*args, **kwargs):
        await commit(*args, **kwargs)
        wallet = (OkxExchange('', '', '', trading_pairs=[], trading_required=False) if venue == 'okx'
                  else OkxPerpetualDerivative(trading_pairs=[], trading_required=False))
        base, quote = order.trading_pair.split('-')
        asset, other = (base, quote) if venue == 'okx' and side == TradeType.SELL else (quote, base)
        amounts = {quote: 10000, base: 500}
        stamp = int(time.time() * 1000) - 1500
        await read_wallet(wallet, stamp, *(cash(token, amount, stamp) for token, amount in amounts.items()))
        frames = [dict(uTime=str(stamp + 200), details=[cash(other, amounts[other], stamp + 200)]),
                  dict(uTime=str(stamp + 100), details=[cash(asset, 0, '')])]
        for frame in reversed(frames) if arrival == 'other-last' else frames:
            await private_account_update(wallet, frame)
        if arrival == 'confirmed':
            tick = stamp + 300
            await read_wallet(wallet, tick, *(cash(token, amount, tick) for token, amount in amounts.items()))
        use_wallet(connector, wallet)

    monkeypatch.setattr(owned.owner, '_record_send_attempt', change_wallet)
    with session_order_scope(entry.mm_session_id, entry.mm_generation, level_id=entry.level_id,
                             executor=entry.model_dump(mode='json')):
        owned.owner.before_order(connector, order)
        if arrival == 'confirmed':
            owned.loop.run_until_complete(send(rest, data))
            transport.call.assert_awaited_once()
        else:
            with pytest.raises(SessionSubmissionBlocked, match='entry_admission_changed'):
                owned.loop.run_until_complete(send(rest, data))
            transport.call.assert_not_awaited()


@pytest.mark.parametrize('evidence', [
    'zero', 'omitted', 'tie', 'older', 'other_account', 'fault', 'covered', 'missing-tick', 'after-bound',
])
def test_spot_sell_rechecks_shared_base_after_marker(owned, monkeypatch, evidence):
    host, _, connector, entry, order, data = prepare_opening(owned, 'okx', TradeType.SELL)
    rest, transport = assistant()
    commit = owned.owner._record_send_attempt
    markets = {c.config.connector_name: c.market_data_provider.get_connector_with_fallback(c.config.connector_name)
               for c in host._mm_controllers()}
    owned.owner.connectors = markets
    peer = markets['okx_perpetual']
    for adapter in markets.values():
        adapter.account_uid = 'A'
        adapter.trading_environment = 'demo'
        adapter.okx_environment = SimpleNamespace(site='www')
    if evidence == 'other_account':
        peer.account_uid = 'B'

    async def change_wallet(*args, **kwargs):
        await commit(*args, **kwargs)
        spot = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
        swap = OkxPerpetualDerivative(trading_pairs=[], trading_required=False)
        stamp = int(time.time() * 1000) - 1500
        base = order.trading_pair.split('-')[0]
        private = evidence in ('covered', 'missing-tick', 'after-bound')
        start = stamp - 200 if private else stamp
        await read_wallet(spot, start, cash(base, 500, start), cash('USDT', 10000, start))
        if private:
            await private_account_update(spot, dict(uTime=str(stamp), details=[cash(base, 500, stamp)]))
        tick = stamp + {'older': -50, 'tie': 0, 'fault': -50, 'after-bound': -50}.get(evidence, 50)
        rows = [cash('USDT', 10000, tick)]
        if evidence in ('missing-tick', 'after-bound'):
            rows.append(cash(base, 500 if evidence == 'missing-tick' else 0, ''))
        elif evidence != 'omitted':
            rows.append(cash(base, 0, stamp - 100 if evidence == 'covered' else tick))
        await read_wallet(swap, tick, *rows)
        if evidence == 'fault':
            await private_account_update(swap, dict(uTime=str(stamp + 1), details=[dict(cash(base, 0, stamp + 1), eq='bad')]))
        use_wallet(connector, spot)
        use_wallet(peer, swap)

    monkeypatch.setattr(owned.owner, '_record_send_attempt', change_wallet)
    with session_order_scope(entry.mm_session_id, entry.mm_generation, level_id=entry.level_id,
                             executor=entry.model_dump(mode='json')):
        if evidence == 'other_account':
            with pytest.raises(SubmissionBlocked, match='binding_mismatch'):
                owned.owner.before_order(connector, order)
            transport.call.assert_not_awaited()
            return
        owned.owner.before_order(connector, order)
        if evidence in ('older', 'after-bound'):
            owned.loop.run_until_complete(send(rest, data))
            transport.call.assert_awaited_once()
        else:
            with pytest.raises(SessionSubmissionBlocked, match='entry_admission_changed'):
                owned.loop.run_until_complete(send(rest, data))
            transport.call.assert_not_awaited()


@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('venue', ['okx', 'okx_perpetual'])
@pytest.mark.parametrize('both,evidence', [
    pytest.param(both, evidence, id=f"{evidence}-{'both' if both else 'one-controller'}")
    for evidence in ('empty', 'funded', 'regressed', 'covered-replay', 'new-change',
                     'tie-before', 'tie-during', 'tie-after')
    for both in (False, True)
] + [
    # A second controller would independently block on its own stale engine balance.
    (False, 'peer-replay'), (False, 'peer-private-replay'), (False, 'peer-reconfirmed'),
])
def test_dispatch_respects_newer_shared_balance_after_marker(owned, monkeypatch, side, venue, both, evidence):
    host, controller, connector, entry, order, data = prepare_opening(owned, venue, side)
    rest, transport = assistant()
    commit = owned.owner._record_send_attempt
    markets = {c.config.connector_name: c.market_data_provider.get_connector_with_fallback(c.config.connector_name)
               for c in host._mm_controllers()}
    owned.owner.connectors = markets
    for adapter in markets.values():
        adapter.account_uid = 'A'
        adapter.trading_environment = 'demo'
        adapter.okx_environment = SimpleNamespace(site='www')
    if not both:
        # The peer connector still observes the wallet, but does not contribute
        # a second controller-level collateral check.
        monkeypatch.setattr(host, '_mm_controllers', lambda: [controller])

    async def change_wallet(*args, **kwargs):
        await commit(*args, **kwargs)
        spot = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
        swap = OkxPerpetualDerivative(trading_pairs=[], trading_required=False)
        stamp = int(time.time() * 1000) - 1500
        base, quote = order.trading_pair.split('-')
        local, peer = (spot, swap) if venue == 'okx' else (swap, spot)
        asset = base if venue == 'okx' and side == TradeType.SELL else quote
        amounts = {base: 500, quote: 10000}
        if evidence.startswith('peer-'):
            old = stamp - 1_000_000
            with monkeypatch.context() as clock:
                clock.setattr(okx_account_observations, 'time', SimpleNamespace(time=lambda: old / 1000))
                await read_wallet(local, old - 350, *(cash(k, v, old - 350) for k, v in amounts.items()))
                prior = [cash(k, v, old - 200) for k, v in amounts.items()]
                if evidence == 'peer-private-replay':
                    await private_account_update(peer, dict(uTime=str(old), details=prior))
                else:
                    await read_wallet(peer, old, *prior)
            # Only the other currency changed. A late copy of the
            # peer's row must not refresh the asset needed by this order.
            rows = [cash(k, v, old - 200 if k == asset else stamp) for k, v in amounts.items()]
            await private_account_update(local, dict(uTime=str(stamp), details=rows))
            if evidence == 'peer-reconfirmed':
                await read_wallet(local, stamp + 1, *rows)
            use_wallet(connector, local)
            use_wallet(markets[peer.name], peer)
            return
        if evidence.startswith('tie-') or evidence in ('covered-replay', 'new-change'):
            initial = [cash(k, v, stamp - 350) for k, v in amounts.items()]
            await read_wallet(peer, stamp - 350, *initial)
            rows = [cash(k, 0 if k == asset else v, stamp - 200) for k, v in amounts.items()]
            if evidence.startswith('tie-'):
                # A later funded WS tick cannot settle a same-ms REST/WS dispute.
                await read_wallet(local, stamp - 350, *initial)
                frame = dict(uTime=str(stamp - 200), details=[cash(asset, amounts[asset], stamp - 200)])
                await interleave_wallet(local, evidence.removeprefix('tie-'), dict(uTime=str(stamp), details=rows), frame)
                assert asset in local.balance_faults
            else:
                # After a clockless retry, only a genuinely newer change can fund entry.
                await read_wallet(local, stamp, *rows)
                await read_wallet(local, '', *rows)
            tick = stamp - 100 if evidence == 'covered-replay' else stamp + 1
            await private_account_update(local, dict(uTime=str(tick), details=[cash(asset, amounts[asset], tick)]))
            use_wallet(connector, local)
            use_wallet(markets[peer.name], peer)
            return
        for wallet in (local, peer):
            await read_wallet(wallet, stamp - 200, cash(base, 500, stamp - 200), cash(quote, 10000, stamp - 200))
        await read_wallet(local, stamp, *(cash(token, amount, '' if token == asset else stamp)
                                          for token, amount in amounts.items()))
        if evidence == 'regressed':
            # A newer account read contradicts the last dated currency row.
            await read_wallet(local, stamp + 100, *(cash(token, 0, stamp - 300) if token == asset
                                                    else cash(token, amount, stamp + 100)
                                                    for token, amount in amounts.items()))
        else:
            remaining = amounts[asset] if evidence == 'funded' else 0
            await private_account_update(peer, dict(uTime=str(stamp + 50), details=[cash(asset, remaining, stamp + 50)]))
        use_wallet(connector, local)
        use_wallet(markets[peer.name], peer)

    monkeypatch.setattr(owned.owner, '_record_send_attempt', change_wallet)
    with session_order_scope(entry.mm_session_id, entry.mm_generation, level_id=entry.level_id,
                             executor=entry.model_dump(mode='json')):
        owned.owner.before_order(connector, order)
        if evidence in ('funded', 'new-change', 'peer-reconfirmed'):
            owned.loop.run_until_complete(send(rest, data))
            transport.call.assert_awaited_once()
        else:
            with pytest.raises(SessionSubmissionBlocked, match='entry_admission_changed'):
                owned.loop.run_until_complete(send(rest, data))
            transport.call.assert_not_awaited()


@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize('case', ['unchanged', 'spend_changed', 'expired', 'frozen', 'authority_requires_both'])
def test_spot_maker_uses_only_verified_spending_asset_across_native_gates(owned, side, case, monkeypatch):
    from hummingbot.core.spot_outflow_guard import SpotOutflowGuard

    host, controller, connector, entry, order, data = prepare_opening(owned, 'okx', side)
    host.mm_session.request = SimpleNamespace(market_mode='spot')
    host._mm_controllers = lambda: [controller]
    owner = owned.owner
    owner.mm_wallet_scope = entry.mm_session_id, entry.mm_generation
    connector.account_uid, connector.trading_environment = 'test-account', 'demo'
    connector._last_confirmation_requested_ns = 0
    connector._fill_confirmation_pending = False
    connector._mm_entry_fills = {}
    owner.spot_outflow = SpotOutflowGuard(owner, dict(trading_pair=order.trading_pair, window_seconds=60,
                                                      max_net_outflow_quote='1000', fee_allowance_rate='.01'))
    owned.loop.run_until_complete(owner.spot_outflow.initialize())
    order._local_submission_in_progress = order._managed_before_transport = True
    wallet = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    connector.wallet_evidence = wallet.wallet_evidence
    rest, transport = assistant()
    stamp = int(time.time() * 1000) - 500
    base, quote = order.trading_pair.split('-')
    balances = {base: 500, quote: 10000}
    receiving, spending = (base, quote) if side == TradeType.BUY else (quote, base)
    record = owner._record_send_attempt
    now = time.monotonic_ns()
    monkeypatch.setattr(okx_account_observations, 'monotonic_ns', lambda: now)

    async def dispute(asset, offset):
        free = str(balances[asset] - 1)
        row = dict(cash(asset, balances[asset], stamp), availBal=free, availEq=free)
        await private_account_update(wallet, dict(uTime=str(stamp + offset), details=[row]))
        use_wallet(connector, wallet)

    async def marker(*args, **kwargs):
        nonlocal now
        await record(*args, **kwargs)
        if case == 'spend_changed':
            await dispute(spending, 250)
        elif case == 'frozen':
            free = str(balances[receiving] - 1)
            row = dict(cash(receiving, balances[receiving], stamp), availBal=free, availEq=free, frozenBal='1')
            await private_account_update(wallet, dict(uTime=str(stamp + 250), details=[row]))
            use_wallet(connector, wallet)
        elif case == 'expired':
            now += okx_account_observations.WALLET_RECHECK_WAIT_NS

    async def submit():
        nonlocal now
        await read_wallet(wallet, stamp + 100, *(cash(k, v, stamp) for k, v in balances.items()))
        now = wallet.balance_snapshot.read_started_ns + 20_000_000
        await dispute(receiving, 200)
        event = wallet.balance_faults[receiving].signed_confirmation

        async def confirm():
            nonlocal now
            if case != 'authority_requires_both':
                pytest.fail('The native order waited on the receiving allocation')
            assert not owner.submission_admission.locked() and not owner.order_write_scope().locked()
            transport.call.assert_not_awaited()
            now += 10_000_000
            await read_wallet(wallet, stamp + 300, *(cash(k, v, stamp + 300) for k, v in balances.items()))
            use_wallet(connector, wallet)
            assert event.is_set()

        if case == 'authority_requires_both':
            ready = owner.mm_order_ready_check

            def require_both(*args):
                if not event.is_set():
                    owner.mm_order_readiness_reason = 'account_balance_unavailable'
                    return False
                return ready(*args)

            monkeypatch.setattr(owner, 'mm_order_ready_check', require_both)
        monkeypatch.setattr(event, 'wait', confirm)
        await owner.admit_order(connector, order)
        if case in ('unchanged', 'authority_requires_both'):
            await send(rest, data)
            transport.call.assert_awaited_once()
        else:
            with pytest.raises(SessionSubmissionBlocked):
                await send(rest, data)
            transport.call.assert_not_awaited()
        assert event.is_set() == (case == 'authority_requires_both')
        metrics = wallet.wallet_evidence.metrics.fields(now)
        assert metrics['wallet_principal_buy_dispatch_total'] == int(case == 'unchanged' and side == TradeType.BUY)
        assert metrics['wallet_principal_sell_dispatch_total'] == int(case == 'unchanged' and side == TradeType.SELL)

    monkeypatch.setattr(owner, '_record_send_attempt', marker)
    with session_order_scope(*owner.mm_wallet_scope, level_id=entry.level_id, executor=entry.model_dump(mode='json')):
        owned.loop.run_until_complete(submit())
