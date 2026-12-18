"""A discrepancy in free base cash alone must not churn funded, acknowledged Spot quotes."""
import asyncio
import time
from decimal import Decimal
from test.hummingbot.cli.test_mm_service import setup_host
from test.hummingbot.connector.test_okx_account_observations import cash, private_account_update, read_wallet
from test.hummingbot.strategy_v2.controllers.test_inventory_cap_lifecycle import seed_lifecycle, setup_lifecycle
from types import SimpleNamespace

import pytest

from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.strategy_v2.models.executor_actions import CreateExecutorAction, StopExecutorAction
from hummingbot.strategy_v2.models.executors import TrackedOrder


async def ladder(monkeypatch, *, mixed=False):
    state = await setup_lifecycle(
        monkeypatch, 'okx', TradeType.SELL, runtime_config_managed=True, mm_session_id='session',
        mm_generation=3, trading_pair='BTC-USDT', max_price='200', initial_anchor='100',
        sell_spreads=[.001 * (i + 1) for i in range(10)])
    controller, connector = state.controller, state.connector
    connector.name = 'okx'
    controller.market_data_provider.connectors = {'okx': connector}
    levels = []
    for i in range(10):
        buy = mixed and i == 0
        config = controller.get_executor_config('buy_0' if buy else f'sell_{i}',
                                                Decimal('99.9') if buy else Decimal(100) + Decimal(i + 1) / 10, Decimal('.1'))
        config.controller_id = controller.config.id
        level = seed_lifecycle(monkeypatch, controller, config)
        order = level.order
        order.client_order_id = f'{config.side.name.lower()}-{i}'
        order.exchange_order_id = f'venue-{i}'
        level.executor._open_order = TrackedOrder(order.client_order_id)
        level.executor._open_order.order = order
        connector.in_flight_orders[order.client_order_id] = order
        levels.append(level)

    wallet = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    stamp = int(time.time() * 1000) - 500
    rows = [cash('BTC', 1000, stamp), cash('USDT', 10000, stamp)]

    def sync():
        for key in ('balance_snapshot', 'balance_faults', 'balance_observation_times',
                    'account_balance_observations', 'frozen_quote_observation'):
            setattr(connector, key, getattr(wallet, key))
        connector.get_balance.side_effect = wallet.get_balance
        connector.get_available_balance.side_effect = wallet.get_available_balance

    async def dispute(frame_offset=50, **change):
        row = dict(rows[0], availBal='950', availEq='950')
        row.update(change)
        await private_account_update(wallet, dict(uTime=str(stamp + frame_offset), details=[row]))
        sync()

    async def run(report=True):
        controller.executors_info = [level.executor.executor_info for level in levels]
        event = controller.executors_update_event
        if report:
            event.set()
        else:
            event.clear()
        await controller.control_task()
        actions = []
        while not controller.actions_queue.empty():
            actions.extend(controller.actions_queue.get_nowait())
        return actions

    await read_wallet(wallet, stamp + 100, *rows)
    sync()
    assert not any(isinstance(a, StopExecutorAction) for a in await run())
    return SimpleNamespace(controller=controller, connector=connector, levels=levels, wallet=wallet,
                           stamp=stamp, rows=rows, dispute=dispute, sync=sync, run=run)


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['ready', 'pending_report', 'cap', 'quote_short', 'partial', 'unconfirmed', 'dual_fault'])
async def test_mixed_ladder_checks_all_buy_exposure_before_waiting_for_base_cash(monkeypatch, case):
    state = await ladder(monkeypatch, mixed=True)
    c = state.controller
    c.config.max_base_inventory = Decimal('1000.09' if case == 'cap' else '1000.1')
    buy = state.levels[0].order
    assert buy.trade_type == TradeType.BUY
    if case == 'quote_short':
        await read_wallet(state.wallet, state.stamp + 120, state.rows[0], cash('USDT', 9, state.stamp))
    elif case == 'unconfirmed':
        buy.exchange_order_id = None
    elif case == 'partial':
        buy.executed_amount_base = Decimal('.01')
    elif case == 'dual_fault':
        await private_account_update(state.wallet, dict(uTime=str(state.stamp + 140),
                                                        details=[dict(state.rows[1], availBal='9000')]))
    await state.dispute(frame_offset=150)
    actions = await state.run(report=case != 'pending_report')
    if case in ('ready', 'pending_report'):
        assert actions == []
        assert not c.exposure_within_caps()
        assert not c.create_actions_proposal()
        assert not c._stops_requested
        await read_wallet(state.wallet, state.stamp + 200, *state.rows)
        state.sync()
        assert c.exposure_within_caps()
    else:
        assert len(actions) == 10 and all(isinstance(a, StopExecutorAction) for a in actions)


@pytest.mark.asyncio
@pytest.mark.parametrize('report', [True, False])
async def test_free_cash_dispute_keeps_ten_sells_but_cannot_admit_an_order(monkeypatch, report):
    state = await ladder(monkeypatch)
    await state.dispute()
    c = state.controller
    assert not c.exposure_within_caps()
    assert await state.run(report) == []
    assert c.create_actions_proposal() == []
    assert not c._stops_requested
    assert 'account_balance_unavailable' in c.quote_diagnostics['reasons']['SELL']
    await read_wallet(state.wallet, state.stamp + 200, *state.rows)
    state.sync()
    assert c.exposure_within_caps()
    actions = await state.run()
    assert actions and all(isinstance(a, CreateExecutorAction) and a.executor_config.side == TradeType.BUY for a in actions)


@pytest.mark.asyncio
@pytest.mark.parametrize('condition', ['total', 'equity', 'expired', 'unacknowledged', 'partial', 'revoked',
                                       'cap', 'stale_book', 'malformed', 'prior_total', 'unknown_order', 'shared',
                                       'duplicate_ack', 'stale_generation', 'expired_quote', 'unfunded', 'bad_available'])
async def test_retention_requires_unambiguous_cash_and_live_scope(monkeypatch, condition):
    state = await ladder(monkeypatch)
    c = state.controller
    if condition == 'prior_total':
        await state.dispute(cashBal='990')
    if condition == 'unfunded':
        state.rows[0] = cash('BTC', '.99', state.stamp)
        await read_wallet(state.wallet, state.stamp + 120, *state.rows)
    changes = {'total': dict(cashBal='990'), 'equity': dict(eq='990'), 'malformed': dict(availBal='NaN'),
               'unfunded': dict(availBal='.5', availEq='.5'), 'bad_available': dict(availBal='1001')}
    await state.dispute(**changes.get(condition, {}))
    order = state.levels[0].order
    if condition == 'expired':
        monkeypatch.setattr(time, 'monotonic_ns', lambda: state.wallet.balance_snapshot.read_started_ns + 1_000_000_000)
    elif condition == 'unacknowledged':
        order.exchange_order_id = None
    elif condition == 'partial':
        order.current_state = OrderState.PARTIALLY_FILLED
        order.executed_amount_base = Decimal('.01')
    elif condition == 'revoked':
        c.revoke_session()
    elif condition == 'cap':
        c.config.max_base_inventory = Decimal('999')
    elif condition == 'stale_book':
        c.market_data_provider.ready = False
    elif condition == 'unknown_order':
        state.connector.in_flight_orders['other'] = order
    elif condition == 'shared':
        c.market_data_provider.connectors['okx_perpetual'] = SimpleNamespace()
    elif condition == 'duplicate_ack':
        order.exchange_order_id = state.levels[1].order.exchange_order_id
    elif condition == 'stale_generation':
        state.levels[0].executor.config.mm_generation += 1
    elif condition == 'expired_quote':
        state.levels[0].executor.config.timestamp -= c.config.executor_refresh_time
    actions = await state.run()
    assert len(actions) == 10 and all(isinstance(a, StopExecutorAction) for a in actions)


@pytest.mark.asyncio
@pytest.mark.parametrize('mixed', [False, True])
async def test_service_keeps_only_an_already_admitted_spot_session_during_recheck(monkeypatch, mixed):
    host, _, _ = await setup_host()
    state = await ladder(monkeypatch, mixed=mixed)
    c = state.controller
    host.mm_session = SimpleNamespace(id='session', generation=3, status='running',
                                      request=SimpleNamespace(market_mode='spot'),
                                      catalogue=SimpleNamespace(drawdown_policy=lambda: None))
    await state.dispute()
    assert not host.mm_runtime_ready(controllers=[c])
    assert host.mm_readiness_reason == 'account_balance_unavailable'
    assert host._retain_quotes_during_admission_wait([c])
    assert not host.mm_runtime_ready(controllers=[c], opening=True)
    assert not host.mm_runtime_ready(controllers=[c])
    state.levels[0].order.exchange_order_id = None
    assert not host._retain_quotes_during_admission_wait([c])


@pytest.mark.asyncio
async def test_wallet_wait_does_not_outlive_original_signed_read(monkeypatch):
    state = await ladder(monkeypatch)
    await state.dispute()
    c = state.controller
    start = state.wallet.balance_snapshot.read_started_ns
    now = start + 250_000_000
    monkeypatch.setattr(time, 'monotonic_ns', lambda: now)
    assert await state.run() == []
    c.update_interval = 10
    waits = []
    original = asyncio.wait

    async def capture_timeout(tasks, *, timeout, return_when):
        waits.append(timeout)
        return await original(tasks, timeout=0, return_when=return_when)

    monkeypatch.setattr(asyncio, 'wait', capture_timeout)
    await c._wait_for_control_tick()
    assert waits == [pytest.approx(.05)]
    now += 50_000_000
    await state.dispute()
    assert len(await state.run()) == 10


@pytest.mark.asyncio
@pytest.mark.parametrize('report', [True, False])
async def test_unproven_base_inventory_withdraws_and_wakes_on_signed_cash(monkeypatch, report):
    state = await ladder(monkeypatch)
    await state.dispute(cashBal='990')
    actions = await state.run(report)
    assert len(actions) == 10 and all(isinstance(a, StopExecutorAction) for a in actions)
    controller = state.controller
    assert controller.quote_diagnostics['reasons']['BUY'] == ['account_balance_unavailable']
    controller.update_interval = 60
    controller._executor_progress.clear()
    waiter = asyncio.create_task(controller._wait_for_control_tick())
    await asyncio.sleep(0)
    assert not waiter.done()
    await read_wallet(state.wallet, state.stamp + 200, *state.rows)
    state.sync()
    await asyncio.wait_for(waiter, 1)
    assert controller.exposure_within_caps()
