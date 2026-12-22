"""Keep managed trading decisions on the shared position evidence path."""
import ast
from pathlib import Path

import pytest

FIELDS = {'account_positions', 'position_observations', 'position_fill_confirmations',
          'position_update_ms', 'position_absence_times', 'position_snapshot_times', 'pTime'}


def raw_reads(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in FIELDS:
            yield node.lineno, node.attr
        elif isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value == 'pTime':
            yield node.lineno, 'pTime'
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'get'
              and node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == 'pTime'):
            yield node.lineno, 'pTime'
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
              and node.func.id == 'getattr' and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant)
              and node.args[1].value in FIELDS):
            yield node.lineno, node.args[1].value


@pytest.mark.parametrize('source', ['total = connector.account_positions.values()',
                                    'push = position["pTime"]',
                                    'push = row.get("pTime")',
                                    'observations = getattr(venue, "position_observations", {})'])
def test_position_boundary_detects_direct_and_dynamic_reads(source):
    assert list(raw_reads(ast.parse(source)))


def test_managed_quotes_do_not_reconstruct_position_evidence():
    root = Path(__file__).resolve().parents[5]
    layers = ('controllers/market_making', 'hummingbot/strategy_v2/controllers', 'hummingbot/strategy_v2/utils',
              'hummingbot/strategy_v2/executors/order_executor', 'hummingbot/strategy_v2/executors/position_executor')
    allowed = {
        # Changing hedge mode is forbidden while the connector tracks any position.
        ('controllers/market_making/life_mm.py', 'on_start', 'account_positions'),
        ('hummingbot/strategy_v2/utils/perpetual_reduction_runtime.py',
         'request_reduction_position_refresh', 'position_snapshot_times'),
    }
    violations = []
    for layer in layers:
        assert (root / layer).is_dir()
        for path in (root / layer).rglob('*.py'):
            source = path.read_text(encoding='utf-8')
            if not any(field in source for field in FIELDS):
                continue
            tree = ast.parse(source)
            functions = [node for node in ast.walk(tree)
                         if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
            for line, field in raw_reads(tree):
                owner = next((f.name for f in functions if f.lineno <= line <= f.end_lineno), None)
                key = path.relative_to(root).as_posix(), owner, field
                if key not in allowed:
                    violations.append((key, line))
    assert not violations, f'Use verified hedge amounts for managed orders: {violations}'
