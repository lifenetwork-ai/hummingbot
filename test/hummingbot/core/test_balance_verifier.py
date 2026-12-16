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


WALLET_FIELDS = {
    'get_balance', 'get_available_balance', 'get_all_balances', 'account_balance_observations',
    'balance_observation_times', '_account_balances', '_account_available_balances',
    'balance_snapshot', 'balance_faults', 'frozen_quote_observation',
}


def wallet_reads(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in WALLET_FIELDS:
            yield node.lineno, node.attr
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in ('getattr', 'hasattr') and len(node.args) > 1
                and isinstance(node.args[1], ast.Constant) and node.args[1].value in WALLET_FIELDS):
            yield node.lineno, node.args[1].value
        if (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant)
                and node.slice.value in WALLET_FIELDS):
            yield node.lineno, node.slice.value


def suspended_snapshots(tree):
    def snapshot(expr):
        return isinstance(expr, ast.Call) and (
            isinstance(expr.func, ast.Name) and expr.func.id == 'admission_snapshot'
            or isinstance(expr.func, ast.Attribute) and expr.func.attr == 'admission_snapshot')

    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and any(map(snapshot, node.decorator_list)):
            yield node.lineno
        if isinstance(node, ast.With) and any(snapshot(item.context_expr) for item in node.items):
            if any(isinstance(child, (ast.Await, ast.AsyncFor, ast.AsyncWith, ast.Yield, ast.YieldFrom))
                   for child in ast.walk(node)):
                yield node.lineno


def test_managed_admission_uses_shared_wallet_reads_in_synchronous_scopes():
    root = Path(__file__).resolve().parents[3]
    # Discover new modules too. The generic connector facades and raw UI
    # projections can read only the specific fields required by their APIs.
    allowed = {
        'hummingbot/core/balance_verifier.py': WALLET_FIELDS,
        'hummingbot/connector/okx_account_observations.py': WALLET_FIELDS,
        'hummingbot/connector/okx_account_poll.py': {
            'balance_faults', 'account_balance_observations', 'balance_observation_times',
            'balance_snapshot', 'frozen_quote_observation',
        },
        'hummingbot/core/connector_manager.py': {'get_balance', 'get_all_balances'},
        'hummingbot/core/trading_core.py': {'get_balance', 'get_all_balances'},
        'hummingbot/cli/admin_observations.py': {'account_balance_observations'},
        'hummingbot/cli/service_observations.py': {'get_all_balances'},
    }
    layers = ('controllers/market_making', 'hummingbot/core', 'hummingbot/cli', 'hummingbot/model',
              'hummingbot/connector/exchange/okx', 'hummingbot/connector/derivative/okx_perpetual',
              'hummingbot/strategy_v2/controllers', 'hummingbot/strategy_v2/utils',
              'hummingbot/strategy_v2/executors/order_executor')
    violations = []
    suspended = []
    for layer in (*layers, 'hummingbot/connector'):
        assert (root / layer).is_dir()
        pattern = 'okx_*.py' if layer == 'hummingbot/connector' else '**/*.py'
        for path in (root / layer).glob(pattern):
            source = path.read_text(encoding='utf-8')
            if 'admission_snapshot' not in source and not any(field in source for field in WALLET_FIELDS):
                continue
            module = path.relative_to(root).as_posix()
            tree = ast.parse(source, filename=module)
            violations.extend((module, line, field) for line, field in wallet_reads(tree)
                              if field not in allowed.get(module, ()))
            suspended.extend((module, line) for line in suspended_snapshots(tree))
    assert not violations, f'Use shared wallet verification: {violations}'
    assert not suspended, f'Read fresh evidence after suspension: {suspended}'


@pytest.mark.parametrize('source', [
    'connector.get_available_balance("USDT")', 'getattr(connector, "balance_faults")',
    'connector.__dict__["_account_balances"]',
])
def test_wallet_read_guard_detects_direct_and_indirect_access(source):
    assert len(list(wallet_reads(ast.parse(source)))) == 1


@pytest.mark.parametrize('source', [
    'async def check():\n    with admission_snapshot():\n        await persist()',
    '@guard.admission_snapshot()\nasync def check(): pass',
])
def test_snapshot_guard_detects_async_decisions(source):
    assert len(list(suspended_snapshots(ast.parse(source)))) == 1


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


def test_spot_budget_and_inventory_apply_peer_limits_once_per_gate():
    spot, swap = wallet(), wallet()
    swap.name = 'okx_perpetual'
    markets = {'okx': spot, 'okx_perpetual': swap}
    for index, adapter in enumerate(markets.values()):
        adapter.account_uid = 'A'
        adapter.trading_environment = 'demo'
        adapter.get_balance = Mock(return_value=Decimal(100))
        adapter.account_balance_observations['BTC'] = adapter.account_balance_observations.pop('USDT')
        adapter.balance_observation_times = {'BTC': (1000 + index, 1000 + index)}
    row = swap.account_balance_observations['BTC']
    row.update(cash_balance=Decimal(120), available_cash=Decimal(20))
    with admission_snapshot():
        assert admission_balance(spot, 'BTC', connectors=markets).spot_inventory() == 120
        row['available_cash'] = Decimal(200)
        assert admission_balance(spot, 'BTC', connectors=markets).spendable(spot=True) == 20
        swap.get_available_balance.assert_called_once_with('BTC')
    with admission_snapshot(dispatch=True):
        assert admission_balance(spot, 'BTC', connectors=markets).spendable(spot=True) == 60
