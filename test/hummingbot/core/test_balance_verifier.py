"""Wallet rules must agree across the controller, service and final send gate."""
import ast
import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hummingbot.connector.okx_account_observations import BalanceSnapshot
from hummingbot.core.balance_verifier import BalanceState, BalanceVerifier
from hummingbot.core.order_submission_guard import admission_balance, admission_snapshot
from hummingbot.strategy_v2.utils.mm_admission import available_quote


def wallet():
    return SimpleNamespace(name='okx', get_available_balance=Mock(return_value=Decimal(80)),
                           balance_snapshot=BalanceSnapshot(), account_balance_observations={
                               'USDT': dict(cash_balance=Decimal(100), available_cash=Decimal(60), observed_at=time.time())})


def test_one_wallet_observation_per_gate_and_connector_then_fresh_dispatch():
    spot, peer = wallet(), wallet()
    order = object()
    with admission_snapshot(order):
        assert available_quote(spot) == 60
        spot.account_balance_observations['USDT']['available_cash'] = Decimal(20)
        spot.get_available_balance.return_value = Decimal(10)
        assert available_quote(spot) == 60
        assert available_quote(peer) == 60
        spot.get_available_balance.assert_called_once_with('USDT')
    with admission_snapshot(order, dispatch=True):
        assert available_quote(spot) == 10
    spot.get_available_balance.return_value = Decimal(80)
    assert available_quote(spot) == 20
    spot.name = 'okx_perpetual'
    assert available_quote(spot) == 80


@pytest.mark.parametrize('snapshot', [
    BalanceSnapshot(), BalanceSnapshot(1000, None, (), 10), BalanceSnapshot(0, 100, (), 10),
    BalanceSnapshot(1000, 100, (), 0), BalanceSnapshot(1000, 100, {'BTC'}, 10),
    BalanceSnapshot(1000, 101, (), 10), BalanceSnapshot(1000, 94, (), 10),
])
def test_absence_requires_fresh_signed_omission(snapshot):
    spot = wallet()
    spot.balance_snapshot = snapshot
    spot.get_available_balance.return_value = Decimal(0)
    with pytest.raises(ValueError, match='account_balance_unavailable'):
        admission_balance(spot, 'BTC').spendable(spot=True, now=100, max_age=5)


def test_confirmed_zero_cannot_hide_a_nonzero_engine_inventory():
    spot = wallet()
    spot.balance_snapshot = BalanceSnapshot(1000, time.time(), {'USDT'}, 10)
    spot.get_available_balance.return_value = Decimal(0)
    spot.get_balance = Mock(return_value=Decimal(0))
    evidence = admission_balance(spot, 'BTC')
    assert evidence.state() is BalanceState.VERIFIED_ZERO
    assert evidence.spot_inventory() == 0
    spot.get_balance.return_value = Decimal(20)
    with pytest.raises(ValueError, match='account_balance_unavailable'):
        admission_balance(spot, 'BTC').spot_inventory()


def test_invalid_frozen_amount_and_execution_time_cannot_prove_collateral_or_fills():
    exchange = wallet()
    exchange.frozen_quote_observation = (Decimal('NaN'), 1000)
    evidence = admission_balance(exchange, 'USDT')
    assert evidence.frozen_collateral() is None
    assert not evidence.covers(float('nan'))


def test_perpetual_fill_requires_unique_cross_leg_and_matching_trade_progress():
    from hummingbot.connector.okx_account_observations import PositionConfirmation
    from hummingbot.core.data_type.common import PositionSide

    leg = SimpleNamespace(trading_pair='BTC-USDT', position_side=PositionSide.LONG)
    exchange = SimpleNamespace(account_positions={'one': leg, 'two': leg},
                               position_observations={k: dict(margin_mode='cross', observed_at=2) for k in ('one', 'two')},
                               position_update_ms={'one': 2000},
                               position_fill_confirmations={'one': PositionConfirmation(2000, 50, 100)})

    def covers(trade_id):
        return BalanceVerifier.position_covers_fill(exchange, 'BTC-USDT', PositionSide.LONG, 2, 1, trade_id, 2, 5)

    assert not covers(50)
    exchange.position_observations['two']['margin_mode'] = 'isolated'
    assert covers(50)
    assert not covers(51)


def test_spot_inventory_and_spending_share_one_sample_per_gate():
    spot = wallet()
    spot.get_balance = Mock(return_value=Decimal(50))
    spot.account_balance_observations['BTC'] = spot.account_balance_observations.pop('USDT')
    order = object()
    with admission_snapshot(order):
        evidence = admission_balance(spot, 'BTC')
        spot.get_balance.return_value = Decimal(200)
        assert evidence.spot_inventory() == 100
        assert admission_balance(spot, 'BTC').spendable(spot=True) == 60
        spot.get_balance.assert_called_once_with('BTC')
    with admission_snapshot(order, dispatch=True):
        assert admission_balance(spot, 'BTC').spot_inventory() == 200


def test_inventory_skew_and_fill_handoff_use_the_same_evidence_as_the_proposal():
    from hummingbot.core.balance_verifier import inventory_cash
    from hummingbot.core.data_type.common import TradeType

    exchange = wallet()
    exchange.get_balance = Mock(return_value=Decimal(100))
    exchange.account_balance_observations['BTC'] = exchange.account_balance_observations['USDT'].copy()
    exchange.balance_observation_times = {asset: (2000, 2000) for asset in ('BTC', 'USDT')}
    now = time.time()
    with admission_snapshot():
        assert admission_balance(exchange, 'BTC').spot_inventory() == 100
        assert available_quote(exchange) == 60
        exchange.balance_faults = {'BTC': object()}
        with admission_snapshot():
            assert inventory_cash(exchange, ('BTC', 'USDT'), now)[0] == (100, 100)
            assert BalanceVerifier.spot_covers_fill(exchange, 'BTC-USDT', TradeType.BUY, 1, 1, now, 5)
        with admission_snapshot(object(), dispatch=True):
            assert not BalanceVerifier.spot_covers_fill(exchange, 'BTC-USDT', TradeType.BUY, 1, 1, now, 5)
    with pytest.raises(ValueError, match='account_balance_unavailable'):
        inventory_cash(exchange, ('BTC', 'USDT'), now)


@pytest.mark.parametrize('invalid', [None, 'NaN', '-1', 'Infinity', True])
def test_native_spot_never_falls_back_to_equity_for_invalid_free_cash(invalid):
    exchange = wallet()
    exchange.account_balance_observations['USDT']['available_cash'] = invalid
    with pytest.raises(ValueError, match='account_balance_unavailable'):
        available_quote(exchange)


@pytest.mark.parametrize('module', [
    'controllers/market_making/life_mm.py',
    'hummingbot/strategy_v2/utils/mm_admission.py',
    'hummingbot/strategy_v2/utils/perpetual_reduction_runtime.py',
    'hummingbot/cli/service.py',
    'hummingbot/core/automatic_recovery.py',
    'hummingbot/core/bot_ownership.py',
    'hummingbot/core/uncertain_order_reservations.py',
])
def test_managed_admission_does_not_reimplement_wallet_reads(module):
    path = Path(__file__).resolve().parents[3] / module
    tree = ast.parse(path.read_text())
    raw = {'get_balance', 'get_available_balance', 'account_balance_observations', 'balance_observation_times',
           '_account_available_balances', 'balance_snapshot', 'balance_faults', 'frozen_quote_observation'}
    violations = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in raw:
            violations.append((node.lineno, node.attr))
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'getattr'
                and len(node.args) > 1 and isinstance(node.args[1], ast.Constant) and node.args[1].value in raw):
            violations.append((node.lineno, node.args[1].value))
    assert not violations, f'Use shared wallet verification in {module}: {violations}'


@pytest.mark.parametrize('read_start,confirmed,covered', [
    (99, 101000, False), (100, 101000, False), (101, 100000, False), (101, 101000, True),
])
def test_equal_ms_requires_a_matching_signed_read_started_after_fill(read_start, confirmed, covered):
    exchange = wallet()
    exchange.balance_observation_times = {'USDT': (101000, 101000)}
    exchange.balance_snapshot = BalanceSnapshot(101000, 101, {'USDT'}, read_start, {'USDT': confirmed})
    evidence = BalanceVerifier.capture(exchange, 'USDT')
    assert evidence.covers(101, received_ns=100) is covered
    assert not evidence.covers(101, received_ns=0)
