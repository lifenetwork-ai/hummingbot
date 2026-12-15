"""Initial-exposure bootstrap must yield to durable post-fill PostgreSQL holds."""
import asyncio
import threading
from decimal import Decimal
from test.hummingbot.strategy.test_mm_initial_position_bootstrap import held, restore, setup
from test.integration.postgres.test_ownership import owned as _owned
from types import SimpleNamespace

import pytest
from sqlalchemy import event

from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.core.bot_ownership import BotOwnership
from hummingbot.core.data_type.common import PositionSide
from hummingbot.core.order_submission_guard import SubmissionBlocked

owned = _owned


@pytest.mark.parametrize('fault', ['mismatch', 'second_price', 'zero', 'nan', 'changed_after_preview'])
def test_unverified_initial_legs_never_become_a_restart_checkpoint(owned, monkeypatch, fault):
    strategy, connector, config, _ = setup(monkeypatch, [])
    monkeypatch.setattr(MarketsRecorder, 'get_instance', lambda: owned.recorder)
    runtime = restore(strategy)
    core = SimpleNamespace(strategy=strategy)
    price = strategy.market_data_provider.get_price_by_type
    connector.account_positions[PositionSide.LONG].amount = Decimal('.0081')
    connector.account_positions[PositionSide.SHORT].amount = Decimal('.0022')
    if fault == 'changed_after_preview':
        BotOwnership._verify_positions(core, connector, publish_initial=False)
        assert not runtime.positions_held['maker']
    if fault in ('mismatch', 'changed_after_preview'):
        connector.account_positions[PositionSide.LONG].amount = Decimal('.0099')
    elif fault == 'second_price':
        price.side_effect = [Decimal('100'), ValueError('second mark unavailable')]
    else:
        price.return_value = Decimal('NaN' if fault == 'nan' else '0')
    with pytest.raises((SubmissionBlocked, ValueError)):
        BotOwnership._verify_positions(core, connector)
    price.side_effect = None
    price.return_value = Decimal('100')
    runtime.initialize_initial_positions()  # A clock tick cannot bypass the failed proof.
    assert runtime.positions_held['maker'] == []
    owned.loop.run_until_complete(runtime.stop(keep_position=True))
    assert owned.recorder.get_all_positions(controller_ids=['maker']) == []
    second = restore(strategy)
    assert second.initial_positions_by_controller == {'maker': config.initial_positions}
    connector.account_positions[PositionSide.LONG].amount = Decimal('.0081')
    BotOwnership._verify_positions(core, connector)
    BotOwnership._verify_positions(core, connector)
    assert [p.net_amount_base for p in second.positions_held['maker']] == [Decimal('.0081'), Decimal('-.0022')]


@pytest.mark.parametrize('outcome', ['commit', 'cancel', 'rollback'])
def test_shutdown_position_write_drains_off_loop_before_releasing_holds(owned, monkeypatch, outcome):
    strategy, _, _, _ = setup(monkeypatch, [])
    monkeypatch.setattr(MarketsRecorder, 'get_instance', lambda: owned.recorder)
    owned.recorder.update_or_store_position(held('BUY', '.0084'))
    runtime = restore(strategy)
    runtime.positions_held['maker'][0].net_amount_base = Decimal('.009')
    main = threading.get_ident()
    entered, release = asyncio.Event(), threading.Event()

    def block(connection, cursor, sql, *args):
        if 'UPDATE positions' in sql:
            owned.loop.call_soon_threadsafe(entered.set)
            assert threading.get_ident() != main
            assert release.wait(4)
            if outcome == 'rollback':
                raise RuntimeError('injected position rollback')

    async def run():
        task = asyncio.create_task(runtime.stop(keep_position=True))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            if outcome == 'cancel':
                task.cancel()
                await asyncio.sleep(0)
            assert not task.done() and runtime.positions_held['maker']
        finally:
            release.set()
            if outcome == 'commit':
                await task
            else:
                with pytest.raises(asyncio.CancelledError if outcome == 'cancel' else RuntimeError):
                    await task

    event.listen(owned.engine, 'before_cursor_execute', block)
    try:
        owned.loop.run_until_complete(run())
    finally:
        event.remove(owned.engine, 'before_cursor_execute', block)
    assert bool(runtime.positions_held) is (outcome == 'rollback')
    row, = owned.recorder.get_all_positions(controller_ids=['maker'])
    assert row.amount == Decimal('.0084' if outcome == 'rollback' else '.009')


@pytest.mark.parametrize('broker_matches', [True, False])
def test_filled_restart_and_failed_cleanup_preserve_postgres_holds(owned, monkeypatch, broker_matches):
    strategy, connector, _, _ = setup(monkeypatch, [])
    monkeypatch.setattr(MarketsRecorder, 'get_instance', lambda: owned.recorder)
    for row in (held('BUY', '.0084', '.0047181294'), held('SELL', '.0027', '.00786827')):
        owned.recorder.update_or_store_position(row)
    if not broker_matches:
        connector.account_positions[PositionSide.LONG].amount = Decimal('.0099')
    first = restore(strategy)
    if broker_matches:
        BotOwnership._verify_positions(type('Owner', (), {'strategy': strategy})(), connector)
    else:
        with pytest.raises(SubmissionBlocked, match='positions do not match'):
            BotOwnership._verify_positions(type('Owner', (), {'strategy': strategy})(), connector)
    owned.loop.run_until_complete(first.stop(keep_position=True))
    # Read through the real recorder and rebuild a second orchestrator: neither
    # successful nor failed reconciliation may replace quantity/cost/fees by YAML.
    second = restore(strategy)
    positions = second.positions_held['maker']
    assert {p.side.name: abs(p.net_amount_base) for p in positions} == {
        'BUY': Decimal('.0084'), 'SELL': Decimal('.0027')}
    assert sum((p.cum_fees_quote for p in positions), Decimal(0)) == Decimal('.0125863994')
    assert all(p.avg_entry_price == Decimal('78686.5') for p in positions)
    rows = owned.recorder.get_all_positions(controller_ids=['maker'])
    assert len(rows) == 2
    assert {p.side: p.amount for p in rows} == {'BUY': Decimal('.0084'), 'SELL': Decimal('.0027')}
