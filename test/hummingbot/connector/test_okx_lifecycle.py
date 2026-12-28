"""Regression checks at the boundaries between order tracking, REST and restart."""
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hummingbot.connector.client_order_tracker import ClientOrderTracker
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, OrderUpdate
from hummingbot.core.okx_fill_proof import ProofRegressed, order_evidence


@pytest.mark.parametrize('seed', [0, 1, 2, 3, 4, 5, 6, 12, 18, 24, 30, 36])
def test_interrupted_proof_regression_seeds(seed):
    from test.hummingbot.connector.okx_lifecycle_replay import replay_interrupted_proof

    replay_interrupted_proof(seed)


def working_order():
    return InFlightOrder('client', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal(1), 1,
                         price=Decimal(100), exchange_order_id='venue', initial_state=OrderState.OPEN)


@pytest.mark.parametrize('state', [OrderState.OPEN, OrderState.CANCELED])
def test_restart_retains_zero_fill_evidence_without_settling_the_order(state):
    order = working_order()
    order_evidence(order).observe(dict(ordId='venue', uTime='2000'), state, Decimal(0))
    restored = InFlightOrder.from_json(order.to_json())
    assert restored.is_open and not restored.order_fills
    with pytest.raises(ProofRegressed):
        order_evidence(restored).require_progress('venue', OrderState.OPEN, Decimal(0),
                                                  updated_ms=3000 if state == OrderState.CANCELED else 1500)


@pytest.mark.parametrize('terminal', [OrderState.CANCELED, OrderState.FILLED])
def test_restored_proved_order_rejects_delayed_ack_before_advancing_its_clock(terminal):
    order = working_order()
    order.current_state = terminal
    order._managed_terminal_proved = True
    restored = InFlightOrder.from_json(order.to_json())
    before = restored.to_json()
    assert not restored.update_with_order_update(OrderUpdate(
        order.trading_pair, 2, OrderState.OPEN, 'client', 'venue', dict(venue_update_ms=2000)))
    assert restored.to_json() == before


@pytest.mark.parametrize('venue', ['okx', 'okx_perpetual'])
@pytest.mark.parametrize('cancel_id,ack_id', [('venue', None), (None, 'venue'), (None, None)])
@pytest.mark.asyncio
async def test_pending_cancel_survives_late_ack(venue, cancel_id, ack_id, monkeypatch):
    opened = Mock()
    monkeypatch.setattr('hummingbot.connector.client_order_tracker.observe_spot_quote_open', opened)
    created = Mock()
    tracker = ClientOrderTracker(SimpleNamespace(name=venue, trigger_event=created, current_timestamp=1))
    order = working_order()
    if cancel_id is None:
        order = InFlightOrder('client', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal(1), 1, price=Decimal(100))
    tracker.start_tracking_order(order)
    await tracker.process_order_update(OrderUpdate(order.trading_pair, 2, OrderState.PENDING_CANCEL, 'client', cancel_id))
    if cancel_id is None:
        await tracker.process_order_update(OrderUpdate('ETH-USDT', 2, OrderState.OPEN, 'client', 'other'))
        await tracker.process_order_update(OrderUpdate(order.trading_pair, 2, OrderState.OPEN, 'client', ' '))
        assert order.exchange_order_id is None
    ack = OrderUpdate(order.trading_pair, 3, OrderState.OPEN, 'client', ack_id)
    await tracker.process_order_update(ack)
    await tracker.process_order_update(ack)
    assert created.call_count == int(cancel_id is None and ack_id is not None)
    opened.assert_not_called()
    assert order.exchange_order_id == (cancel_id or ack_id)
    assert order.is_pending_cancel_confirmation
    assert tracker.needs_short_status_poll()


@pytest.mark.asyncio
@pytest.mark.parametrize('venue', ['okx', 'okx_perpetual'])
async def test_regressed_read_uses_same_single_fast_retry_as_a_lagging_frame(venue):
    from test.hummingbot.connector.test_okx_account_observations import cash, private_account_update, read_wallet

    from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative
    from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
    from hummingbot.connector.okx_account_observations import pending_wallet_rechecks

    wallet = (OkxExchange('', '', '', trading_pairs=[], trading_required=False) if venue == 'okx'
              else OkxPerpetualDerivative(trading_pairs=[], trading_required=False))
    row = cash('BTC', 10, 1000)
    await read_wallet(wallet, 1200, row)
    await private_account_update(wallet, dict(uTime='1400', details=[dict(row, availBal='7', availEq='7')]))
    confirmation, = pending_wallet_rechecks(wallet, 'BTC-USDT')
    reads = iter([1100, 1300])
    notifier = wallet._active_poll_notifier = wallet._poll_notifier

    async def read():
        await read_wallet(wallet, next(reads), row)

    await notifier.read(read)
    assert list(reads) == []
    assert not confirmation.is_set()
    await read_wallet(wallet, 1400, row)
    assert confirmation.is_set()


def test_legacy_partial_does_not_lose_its_veto_on_the_second_restart():
    order = working_order()
    order.current_state = OrderState.PARTIALLY_FILLED
    legacy = InFlightOrder.from_json(order.to_json())
    order_evidence(legacy)
    again = InFlightOrder.from_json(legacy.to_json())
    with pytest.raises(ProofRegressed):
        order_evidence(again).require_progress('venue', OrderState.CANCELED, Decimal(0), updated_ms=3000)


@pytest.mark.asyncio
async def test_generated_order_and_wallet_sequences(caplog):
    import logging
    from test.hummingbot.connector.okx_lifecycle_replay import exercise

    caplog.set_level(logging.ERROR)
    # Cover every side, venue and terminal outcome here. CI also runs the
    # larger permutation set without tracing every repeated Python call.
    assert await exercise(0, 96) == 96


@pytest.mark.asyncio
@pytest.mark.parametrize('spot', [True, False])
async def test_cloud_log_projection_skips_unusable_clocks_and_private_context(tmp_path, spot):
    from test.hummingbot.connector.okx_lifecycle_replay import replay_conflicts, wallet_case

    payload = dict(event='okx_wallet_recheck', reason_code='wallet_signed_conflict', currency_ms=1000,
                   account_ms=1100, wallet_frame_ms=1200, wallet_row_ms=1000, asset='BTC',
                   wallet_changed_fields='available_cash,available_equity', message='untrusted input')
    assert wallet_case(payload) == ('BTC', 1000, 1100, 1200, 1000, ['available_cash', 'available_equity'])
    path = tmp_path / 'export.json'
    projection = dict(payload, wallet_changed_fields='balance_projection')
    late = dict(payload, wallet_row_ms=1050, wallet_changed_fields='cash_balance,available_cash,equity,available_equity')
    path.write_text(json.dumps([dict(jsonPayload=item) for item in (
        late, dict(late, asset='USDT', wallet_changed_fields=late['wallet_changed_fields'] + ',frozen'),
        dict(late, wallet_row_ms=999), dict(late, wallet_row_ms=1101), dict(late, wallet_frame_ms=1049),
        payload, dict(payload, asset='USDT', wallet_changed_fields='equity,frozen'),
        projection, dict(projection, asset='USDT'), dict(projection, wallet_frame_ms=1100),
        dict(payload, wallet_row_ms=None), dict(payload, wallet_changed_fields='unknown'), {})]))
    assert await replay_conflicts(path, spot) == (6, 6)


@pytest.mark.asyncio
async def test_spot_mark_replay_uses_logged_read_age_but_synthetic_amounts(tmp_path):
    from test.hummingbot.connector.okx_lifecycle_replay import replay_spot_marks

    row = dict(event='okx_wallet_recheck', reason_code='wallet_signed_conflict', asset='USDT',
               currency_ms=1000, account_ms=1100, wallet_frame_ms=1200, wallet_row_ms=1000,
               wallet_changed_fields='equity,frozen', wallet_mark_recheck_reason='hold_negative')
    path = tmp_path / 'marks.json'
    path.write_text(json.dumps([dict(jsonPayload=dict(row, wallet_read_age_ms=age, ordFrozen='bogus'))
                                for age in (120, 1000, None, -1)]))
    assert await replay_spot_marks(path) == dict(cases=2, stable=1, changed_margin=2, canceling=2)


@pytest.mark.asyncio
async def test_spot_mark_replay_never_infers_the_residual_or_cash_cap_from_the_log(tmp_path):
    from test.hummingbot.connector.okx_lifecycle_replay import replay_spot_marks

    row = dict(event='okx_wallet_recheck', reason_code='wallet_signed_conflict', asset='USDT',
               currency_ms=1000, account_ms=1100, wallet_frame_ms=1200, wallet_row_ms=1000,
               wallet_changed_fields='equity,frozen', wallet_mark_recheck_reason='mark_pnl_conflict',
               wallet_mark_gap_band='below_1e-8', wallet_mark_upl_changed=True, wallet_read_age_ms=120)
    path = tmp_path / 'conflicts.json'
    path.write_text(json.dumps([dict(jsonPayload=item) for item in (
        row, dict(row, wallet_read_age_ms=1000), dict(row, wallet_mark_gap_band='below_cent'),
        dict(row, wallet_mark_upl_changed=False))]))
    assert await replay_spot_marks(path) == dict(
        pnl_cases=2, pnl_cash_cap=1, pnl_rising_basis=1, pnl_falling_basis=1, pnl_signed_short=2, pnl_over_limit=2,
        pnl_equity_cap=2, pnl_debit=2, pnl_changed_margin=2, pnl_canceling=2, pnl_availability_change=2)
