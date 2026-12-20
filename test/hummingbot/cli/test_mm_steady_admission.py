"""Steady admission uses one fresh strict check; state transitions retain both."""
import asyncio
from test.hummingbot.cli.test_mm_service import setup_host
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest


async def ready_host():
    item, controllers, provider = await setup_host()
    item.owner.listing_bootstrap = item.owner.volatility_checkpoints = None

    def persist(**fields):
        fields['change'](item.mm_session, 1000)
        return item.mm_session

    item.store.update_mm_session.side_effect = persist
    assert await item.admit_mm_session()
    item.store.update_mm_session.reset_mock()
    return item, controllers, provider


@pytest.mark.asyncio
async def test_preparation_and_final_admission_each_sample_the_wallet_once():
    item, _, _ = await setup_host()
    wallets = [connector.get_available_balance for connector in item.hb.trading_core.connector_manager.connectors.values()]
    for wallet in wallets:
        wallet.reset_mock()
    samples = []

    def persist(**fields):
        samples.extend(wallet.call_args_list.count(call('USDT')) for wallet in wallets)
        fields['change'](item.mm_session, 1000)
        return item.mm_session

    item.store.update_mm_session.side_effect = persist
    assert await item.admit_mm_session()
    assert samples == [1, 1]
    assert [wallet.call_args_list.count(call('USDT')) for wallet in wallets] == [2, 2]


@pytest.mark.asyncio
async def test_controller_replacement_during_session_commit_cannot_admit_retired_instances():
    item, controllers, _ = await setup_host()
    _, replacements, _ = await setup_host()
    for key, controller in replacements.items():
        controller.config.mm_session_id = controllers[key].config.mm_session_id

    async def persist(**fields):
        fields['change'](item.mm_session, 1000)
        item.hb.trading_core.strategy.controllers = replacements
        return item.mm_session

    item._update_mm_session = persist
    assert not await item.admit_mm_session()
    assert all(not controller.session_admitted for controller in controllers.values())
    assert all(not controller.session_admitted for controller in replacements.values())
    assert await item.admit_mm_session()
    assert all(controller.session_admitted for controller in replacements.values())


@pytest.mark.asyncio
async def test_steady_running_admission_does_one_reference_and_exposure_pass():
    item, controllers, _ = await ready_host()
    for controller in controllers.values():
        controller.update_reference = MagicMock(wraps=controller.update_reference)
        controller.exposure_within_caps = MagicMock(wraps=controller.exposure_within_caps)
    assert await item.admit_mm_session()
    assert all(controller.update_reference.call_count == 1 for controller in controllers.values())
    assert all(controller.exposure_within_caps.call_count == 1 for controller in controllers.values())
    item.store.update_mm_session.assert_not_called()


@pytest.mark.asyncio
async def test_steady_path_retains_strict_readiness_without_bootstrap_permission():
    item, controllers, _ = await ready_host()
    for controller in controllers.values():
        controller.revoke_session()
    item.mm_runtime_ready = MagicMock(side_effect=lambda **kwargs: kwargs.get('allow_bootstrap_start', False))
    assert not await item.admit_mm_session()
    assert item.mm_runtime_ready.call_args_list == [call()]
    assert all(not controller._session_admitted for controller in controllers.values())


@pytest.mark.asyncio
async def test_next_admission_reads_current_provider_and_recovers_without_caching():
    item, controllers, provider = await ready_host()
    assert await item.admit_mm_session()
    provider.ready = False
    assert not await item.admit_mm_session()
    provider.ready = True
    assert await item.admit_mm_session()
    item.store.update_mm_session.assert_not_called()


@pytest.mark.asyncio
async def test_order_readiness_does_not_load_volatility_checkpoint_when_identity_arrives_late():
    item, _, _ = await ready_host()
    defense = SimpleNamespace(ready=MagicMock(return_value=False), attach=AsyncMock())

    async def attach():
        defense.ready.return_value = True
        return True

    defense.attach.side_effect = attach
    item.owner.volatility_checkpoints = defense
    assert not item.mm_runtime_ready()
    assert item.mm_readiness_reason == 'volatility_checkpoint_pending'
    defense.attach.assert_not_called()
    assert await item.admit_mm_session()
    defense.attach.assert_awaited_once()
    assert item.mm_runtime_ready()
    assert await item.admit_mm_session()
    defense.attach.assert_awaited_once()


@pytest.mark.asyncio
async def test_losing_ownership_while_attaching_volatility_checkpoint_stops_admission():
    from hummingbot.core.bot_ownership import OwnershipLost

    item, _, _ = await ready_host()
    item.owner.volatility_checkpoints = SimpleNamespace(
        ready=lambda: False, attach=AsyncMock(side_effect=OwnershipLost('physical session lost')))
    with pytest.raises(OwnershipLost):
        await item.admit_mm_session()


@pytest.mark.asyncio
async def test_preparing_keeps_both_checks_and_cannot_admit_after_data_changes_during_commit():
    item, controllers, provider = await setup_host()
    item.owner.listing_bootstrap = item.owner.volatility_checkpoints = None
    item.mm_runtime_ready = MagicMock(wraps=item.mm_runtime_ready)

    def persist(**fields):
        fields['change'](item.mm_session, 1000)
        provider.ready = False
        return item.mm_session

    item.store.update_mm_session.side_effect = persist
    assert not await item.admit_mm_session()
    assert item.mm_runtime_ready.call_args_list == [call(allow_bootstrap_start=True), call()]
    assert item.mm_session.status == 'running'
    assert all(not controller._session_admitted for controller in controllers.values())


@pytest.mark.parametrize('qualified', [False, True])
@pytest.mark.asyncio
async def test_bootstrap_path_keeps_qualification_and_both_readiness_checks(qualified):
    item, _, _ = await ready_host()
    item.owner.listing_bootstrap = SimpleNamespace(sync_qualification=AsyncMock(return_value=qualified),
                                                   needs_start=lambda: False)
    item.mm_runtime_ready = MagicMock(wraps=item.mm_runtime_ready)
    assert await item.admit_mm_session() is qualified
    assert item.mm_runtime_ready.call_args_list == ([call(allow_bootstrap_start=True), call()] if qualified else [])
    item.store.update_mm_session.assert_not_called()


@pytest.mark.parametrize('status', ['stopped', 'expired', 'stopping'])
@pytest.mark.asyncio
async def test_inactive_sessions_cannot_use_steady_admission(status):
    item, _, _ = await ready_host()
    item.mm_session.status = status
    item.mm_runtime_ready = MagicMock(return_value=True)
    assert not await item.admit_mm_session()
    item.mm_runtime_ready.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('asset', ['LIFE', 'USDT'])
@pytest.mark.parametrize('outcome', ['ready', 'provider_down', 'shutdown'])
async def test_wallet_confirmation_wakes_fresh_session_check_without_poll_timer(monkeypatch, asset, outcome):
    from test.hummingbot.connector.test_okx_account_observations import cash, private_account_update, read_wallet

    from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange

    host, controllers, provider = await ready_host()
    host.bootstrap = AsyncMock()
    spot = next(c for c in controllers.values() if c.config.connector_name == 'okx')
    base = spot.config.trading_pair.split('-')[0]
    asset = base if asset == 'LIFE' else asset
    wallet = OkxExchange('', '', '', trading_pairs=[], trading_required=False)
    rows = [cash(currency, 1000, 1000) for currency in (base, 'USDT')]
    await read_wallet(wallet, 1100, *rows)
    mock = provider.get_connector_with_fallback('okx')
    mock.balance_faults = wallet.balance_faults
    await private_account_update(wallet, dict(uTime='1200', details=[dict(cash(asset, 1000, 1000), availBal='900')]))
    waiting = asyncio.Event()
    checks = []
    monkeypatch.setattr('hummingbot.cli.service.OBSERVER_INTERVAL_SECONDS', 60)

    async def observe():
        admitted = await host.admit_mm_session()
        checks.append(admitted)
        if len(checks) == 1:
            assert not admitted
            spot.revoke_session(host.mm_readiness_reason)
            waiting.set()
        else:
            host.stop.set()

    host.observe_once = observe
    task = asyncio.create_task(host.run())
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        if outcome == 'shutdown':
            host.stop.set()
        else:
            provider.ready = outcome != 'provider_down'
            await read_wallet(wallet, 1300, *rows)
            assert not spot.session_admitted
        await asyncio.wait_for(task, 1)
        assert checks == ([False] if outcome == 'shutdown' else [False, outcome == 'ready'])
        assert spot.session_admitted is (outcome == 'ready')
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', ['position_checkpoint_pending', 'position_checkpoint_waiting'])
@pytest.mark.parametrize('provider_ready', [True, False])
async def test_checkpoint_release_wakes_fresh_session_admission(monkeypatch, reason, provider_ready):
    from hummingbot.core.bot_ownership import BotOwnership

    host, controllers, provider = await ready_host()
    host.bootstrap = AsyncMock()
    host.owner.position_checkpoint_ready = asyncio.Event()
    strategy = host.hb.trading_core.strategy
    strategy.controller_reports_error = reason
    monkeypatch.setattr('hummingbot.cli.service.OBSERVER_INTERVAL_SECONDS', 60)
    checks = []

    async def observe():
        checks.append(await host.admit_mm_session())
        if len(checks) == 1:
            assert not checks[0] and host.mm_readiness_reason == reason
            for controller in controllers.values():
                controller.revoke_session(reason)
            provider.ready = provider_ready
            strategy.controller_reports_error = None
            # Report arrives during publication, before the observer starts waiting.
            BotOwnership.notify_position_checkpoint_ready(host.owner)
        else:
            host.stop.set()

    host.observe_once = observe
    await asyncio.wait_for(host.run(), 1)
    assert checks == [False, provider_ready]
    assert all(c.session_admitted is provider_ready for c in controllers.values())
