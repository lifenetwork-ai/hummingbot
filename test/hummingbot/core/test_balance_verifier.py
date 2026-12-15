"""Wallet rules must agree across the controller, service and final send gate."""
import ast
import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hummingbot.connector.okx_account_observations import BalanceSnapshot
from hummingbot.core.order_submission_guard import admission_snapshot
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
    raw = {'get_available_balance', 'account_balance_observations', 'balance_observation_times',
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
    from hummingbot.core.balance_verifier import BalanceVerifier

    exchange = wallet()
    exchange.balance_observation_times = {'USDT': (101000, 101000)}
    exchange.balance_snapshot = BalanceSnapshot(101000, 101, {'USDT'}, read_start, {'USDT': confirmed})
    evidence = BalanceVerifier.capture(exchange, 'USDT')
    assert evidence.covers(101, received_ns=100) is covered
    assert not evidence.covers(101, received_ns=0)
