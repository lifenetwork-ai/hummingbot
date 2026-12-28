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
    exchange.position_update_ms['one'] = 2001
    assert not covers(50)
    assert not covers(None)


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
    'account_equity_observation', 'account_equity_conflict', 'account_equity_gap', 'confirmed_currency_ms', 'balance_trusted',
    'bounded_private_ms', 'cashBal', 'availBal', 'availEq', 'totalEq', 'frozenBal', 'ordFrozen',
}


# Attribute-only: reporting can still read serialized fields from a published view.
EVIDENCE_FIELDS = {
    'cash', 'available_cash', 'engine_limit', 'engine_total', 'confirmed_times', 'frozen_quote', 'trusted',
    'selected_peer', 'private_bound_ms', 'signed_through_ms', 'retained_guards', 'currency_guard', 'replay_bound',
}


def symbol_names(tree):
    """Follow direct imports and assignment chains, including a bound snapshot context."""
    aliases = {}
    assignments = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.asname:
                    aliases.setdefault(alias.asname, set()).add(alias.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            assignments.extend((t.id, node.value) for t in targets if isinstance(t, ast.Name))

    def names(expr):
        if isinstance(expr, ast.Name):
            return {expr.id, *aliases.get(expr.id, ())}
        if isinstance(expr, ast.Attribute):
            return {expr.attr}
        if isinstance(expr, ast.Call) and 'admission_snapshot' in names(expr.func):
            return {'admission_snapshot()'}
        return set()

    # Conservatively include every possible binding, even across branches.
    tracked = {'BalanceVerifier', 'admission_snapshot', 'admission_snapshot()', 'getattr', 'hasattr', 'setattr'}
    changed = True
    while changed:
        changed = False
        for target, value in assignments:
            values = names(value) & tracked
            if values and not values.issubset(aliases.get(target, ())):
                aliases.setdefault(target, set()).update(values)
                changed = True
    return names


def wallet_reads(tree):
    names = symbol_names(tree)
    methods = {'capture', '_read', 'for_account'}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in WALLET_FIELDS:
                    yield node.lineno, alias.name
        if isinstance(node, ast.Attribute):
            if node.attr in WALLET_FIELDS or node.attr in EVIDENCE_FIELDS:
                yield node.lineno, node.attr
            if node.attr in methods and 'BalanceVerifier' in names(node.value):
                yield node.lineno, 'BalanceVerifier.' + node.attr
        key = None
        if isinstance(node, ast.Subscript):
            key = node.slice
        elif isinstance(node, ast.Call):
            if len(node.args) > 1 and names(node.func) & {'getattr', 'hasattr', 'setattr'}:
                key = node.args[1]
                if isinstance(key, ast.Constant):
                    if key.value in EVIDENCE_FIELDS:
                        yield node.lineno, key.value
                    if key.value in methods and 'BalanceVerifier' in names(node.args[0]):
                        yield node.lineno, 'BalanceVerifier.' + key.value
            elif isinstance(node.func, ast.Attribute) and node.func.attr in ('get', 'pop', 'setdefault', '__getitem__') and node.args:
                key = node.args[0]
        if isinstance(key, ast.Constant) and key.value in WALLET_FIELDS:
            yield node.lineno, key.value


def suspended_snapshots(tree):
    names = symbol_names(tree)

    def snapshot(expr):
        return 'admission_snapshot()' in names(expr)

    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and any(map(snapshot, node.decorator_list)):
            yield node.lineno
        if isinstance(node, ast.With) and any(snapshot(item.context_expr) for item in node.items):
            if any(isinstance(child, (ast.Await, ast.AsyncFor, ast.AsyncWith, ast.Yield, ast.YieldFrom))
                   for child in ast.walk(node)):
                yield node.lineno


def managed_sources():
    root = Path(__file__).resolve().parents[3]
    layers = ('controllers/market_making', 'hummingbot/core', 'hummingbot/cli', 'hummingbot/model',
              'hummingbot/connector/exchange/okx', 'hummingbot/connector/derivative/okx_perpetual',
              'hummingbot/strategy_v2/controllers', 'hummingbot/strategy_v2/utils',
              'hummingbot/strategy_v2/executors/order_executor')
    for layer in layers:
        assert (root / layer).is_dir()
        for path in (root / layer).rglob('*.py'):
            yield path.relative_to(root).as_posix(), path.read_text(encoding='utf-8')
    for path in (root / 'hummingbot/connector').glob('okx_*.py'):
        yield path.relative_to(root).as_posix(), path.read_text(encoding='utf-8')
    tracker = 'hummingbot/connector/client_order_tracker.py'
    yield tracker, (root / tracker).read_text(encoding='utf-8')


ORDER_FIELDS = {'current_state', 'executed_amount_base', 'executed_amount_quote', '_recovery_evidence'}


def order_writes(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)) and node.attr in ORDER_FIELDS:
            yield node.lineno, node.attr
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ('setattr', 'delattr')
                and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and node.args[1].value in ORDER_FIELDS):
            yield node.lineno, node.args[1].value


def test_managed_order_changes_use_tracker_and_fill_proof():
    violations = []
    for module, source in managed_sources():
        if module == 'hummingbot/core/data_type/in_flight_order.py' or not any(key in source for key in ORDER_FIELDS):
            continue
        for line, field in order_writes(ast.parse(source, filename=module)):
            if module == 'hummingbot/core/okx_fill_proof.py' and field == '_recovery_evidence':
                continue
            violations.append((module, line, field))
    assert not violations, f'Use order transitions and verified fills: {violations}'


@pytest.mark.parametrize('source', [
    'order.current_state = OrderState.OPEN', 'tracked.executed_amount_base += amount',
    'del order._recovery_evidence', 'setattr(tracked, "executed_amount_quote", 0)',
])
def test_order_write_guard_detects_bypasses(source):
    assert len(list(order_writes(ast.parse(source)))) == 1


def test_managed_admission_uses_shared_wallet_reads_in_synchronous_scopes():
    # Discover new modules too. The generic connector facades and raw UI
    # projections can read only the specific fields required by their APIs.
    allowed = {
        'hummingbot/core/balance_verifier.py': WALLET_FIELDS | EVIDENCE_FIELDS | {'BalanceVerifier.capture', 'BalanceVerifier.for_account'},
        'hummingbot/connector/okx_account_observations.py': WALLET_FIELDS | {
            'confirmed_times', 'retained_guards', 'currency_guard', 'replay_bound'},
        'hummingbot/core/order_submission_guard.py': {'BalanceVerifier.for_account'},
        'hummingbot/connector/okx_account_poll.py': {
            'balance_faults', 'account_balance_observations', 'balance_observation_times',
            'balance_snapshot', 'frozen_quote_observation', 'account_equity_conflict', 'account_equity_gap',
        },
        'hummingbot/core/connector_manager.py': {'get_balance', 'get_all_balances'},
        'hummingbot/core/trading_core.py': {'get_balance', 'get_all_balances'},
        'hummingbot/cli/service_observations.py': {'get_all_balances'},
    }
    violations = []
    suspended = []
    for module, source in managed_sources():
        if not any(field in source for field in WALLET_FIELDS | EVIDENCE_FIELDS | {'admission_snapshot', 'BalanceVerifier'}):
            continue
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
    'from x import admission_snapshot as snap\nasync def check():\n    with snap():\n        await persist()',
    'scope = guard.admission_snapshot\nrun = scope\n@run()\nasync def check(): pass',
    'scope = admission_snapshot()\nasync def check():\n    with scope:\n        await persist()',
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


@pytest.mark.parametrize('source', [
    'row.get("cashBal")', 'data["availEq"]', 'getattr(c, "account_equity_observation")',
    'vars(c).get("balance_faults")', 'from x import BalanceVerifier as B\nB.capture(c, asset)',
    'from x import BalanceVerifier as B\nC = B\nC.capture(c, asset)',
    'read = getattr\nread(c, "get_available_balance")(asset)',
    'cls: type = x.BalanceVerifier\ngetattr(cls, "for_account")(c, asset, None)',
    'read = getattr\nread(sample, "engine_limit")',
    'from x import confirmed_currency_ms as check\ncheck(c, asset)',
    'from x import bounded_private_ms as bound\nbound(c, asset)', 'sample.selected_peer', 'sample.private_bound_ms',
    'getattr(c, "get_balance")(asset)', 'payload.pop("totalEq")',
])
def test_managed_wallet_boundary_includes_aliases_and_native_fields(source):
    assert list(wallet_reads(ast.parse(source)))


@pytest.mark.parametrize('field', ['cash_balance', 'available_cash', 'equity', 'available_equity'])
@pytest.mark.parametrize('stamp', [None, 999, 1000, 1001])
@pytest.mark.parametrize('reverse', [False, True])
def test_shared_resolution_is_symmetric_for_each_wallet_field(field, stamp, reverse):
    from hummingbot.cli.admin_observations import capture_reporting
    from hummingbot.core.balance_verifier import inventory_cash

    spot, swap = wallet(), wallet()
    swap.name = 'okx_perpetual'
    markets = {c.name: c for c in ((swap, spot) if reverse else (spot, swap))}
    for source, tick in ((spot, 1000), (swap, stamp)):
        source.account_uid = 'A'
        source.trading_environment = 'demo'
        source.get_balance = Mock(return_value=Decimal(100))
        source.balance_observation_times = {'USDT': (tick, tick)}
        source.account_balance_observations['USDT'].update(equity=Decimal(100), available_equity=Decimal(80))
    swap.account_balance_observations['USDT'][field] = Decimal(5)
    host = SimpleNamespace(connector_manager=SimpleNamespace(connectors=markets), strategy=None)
    with admission_snapshot():
        balances = {name: admission_balance(c, 'USDT', connectors=markets) for name, c in markets.items()}
        report = capture_reporting(host, None)
        row = report['accounts'][0]['balances'][0]
        conflict = stamp is None or stamp == 1000
        assert report['balance_conflict'] is conflict
        assert row['present_in_latest_snapshot'] is not conflict
        if conflict:
            for name, sample in balances.items():
                with pytest.raises(ValueError):
                    sample.spendable(spot=name == 'okx')
            with pytest.raises(ValueError):
                inventory_cash(spot, ['USDT'], time.time(), connectors=markets)
        else:
            assert row['connector'] == ('okx' if stamp < 1000 else 'okx_perpetual')
            cash = inventory_cash(spot, ['USDT'], time.time(), connectors=markets)
            assert cash[0][0] == Decimal(row['cash_balance'])
            for sample in balances.values():
                assert sample.shared().cash == cash[0][0]
            assert balances['okx'].spendable(spot=True) == min(60, cash[0][0], Decimal(row['available_cash']))


@pytest.mark.parametrize('snapshot', [
    BalanceSnapshot(), BalanceSnapshot(1200, None, (), 1), BalanceSnapshot(1200, 100, {'USDT'}, 1),
])
def test_missing_unverified_native_peer_is_never_spendable_or_a_reported_zero(snapshot):
    from hummingbot.cli.admin_observations import capture_reporting

    spot, swap = wallet(), wallet()
    swap.name = 'okx_perpetual'
    markets = {'okx': spot, 'okx_perpetual': swap}
    for c in markets.values():
        c.account_uid = 'A'
        c.trading_environment = 'demo'
    spot.balance_observation_times = {'USDT': (1000, 1000)}
    swap.account_balance_observations = {}
    swap.balance_snapshot = snapshot
    host = SimpleNamespace(connector_manager=SimpleNamespace(connectors=markets), strategy=None)
    report = capture_reporting(host, None)
    row, = report['accounts'][0]['balances']
    assert not row['present_in_latest_snapshot'] and row['cash_balance'] == '100'
    with pytest.raises(ValueError):
        admission_balance(spot, 'USDT', connectors=markets).spendable(spot=True)


@pytest.mark.parametrize('source', [
    'sample.engine_limit', 'sample.available_cash', 'sample.cash', 'snapshot.confirmed_times',
    'snapshot.retained_guards', 'snapshot.currency_guard("BTC")', 'snapshot.replay_bound("BTC", 1000, 1100)',
    'from x import BalanceVerifier as B\nB.for_account(c, token, None)',
])
def test_business_rules_cannot_reconstruct_a_local_spending_limit(source):
    assert list(wallet_reads(ast.parse(source)))


@pytest.mark.parametrize('buy', [False, True])
@pytest.mark.parametrize('quote,base', [(None, None), (Decimal(0), None), (None, Decimal(2)), (Decimal(1), Decimal(0))])
def test_wallet_action_evidence_does_not_turn_sizing_or_retention_into_send_authority(buy, quote, base):
    from hummingbot.core.spot_wallet_policy import SpotFunds, WalletAction, decide_wallet

    funds = SpotFunds(quote, base, (100, 101))
    sized = decide_wallet(WalletAction.SIZE, buy=buy, funds=funds, independent_sell=True)
    shared = decide_wallet(WalletAction.SIZE, buy=buy, funds=funds)
    send = decide_wallet(WalletAction.SEND, buy=buy, funds=funds, independent_sell=True)
    assert sized.allowed == (base is not None and (not buy or quote is not None))
    assert shared.allowed == send.allowed == (quote is not None and base is not None)
    assert send.versions == (100, 101)
    assert send.missing == tuple(key for key, value in [('quote', quote), ('base', base)] if value is None)
    assert not decide_wallet(WalletAction.KEEP, buy=buy, funds=funds).allowed


def test_disputed_quote_preserves_base_evidence_without_authorizing_a_new_sell():
    from hummingbot.strategy_v2.utils.mm_admission import WalletUnavailable, entry_funds, spot_funds

    spot = wallet()
    spot.account_balance_observations['BTC'] = spot.account_balance_observations['USDT'].copy()
    spot.balance_faults = {'USDT': object()}
    with admission_snapshot():
        funds = spot_funds(spot, 'BTC-USDT')
        assert funds.base == 60 and funds.quote is None
        with pytest.raises(WalletUnavailable) as rejected:
            entry_funds(spot, 'BTC-USDT', spot=True)
        assert rejected.value.missing == {'BUY': ('quote',), 'SELL': ('quote',)}
        assert spot.get_available_balance.call_count == 2
