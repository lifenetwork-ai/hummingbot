"""Demo risk re-arm exercises the real API, worker and PostgreSQL proof."""
import asyncio
import base64
import json
import time
from decimal import Decimal
from pathlib import Path
from random import Random
from test.hummingbot.core.test_segmented_recovery import Venue
from test.integration.postgres.test_checkpoint_recovery import seed_checkpoint
from test.integration.postgres.test_managed_service import call
from test.integration.postgres.test_recovery_store import ADMIN, recovering as _recovering
from test.integration.postgres.test_segmented_recovery import complete_proof, recovery_host
from test.integration.postgres.test_service import eventually, start_service, terminate, wait_for_startup
from unittest.mock import Mock

import pytest
import yaml
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from hummingbot.cli import recovery_runtime
from hummingbot.client.config.mm_profiles import MMProfilesConfig
from hummingbot.core import drawdown_rearm
from hummingbot.core.mm_session import MMSession, MMSessionRequest
from hummingbot.core.segmented_recovery import verify_segment
from hummingbot.model.bot_state import BotState
from hummingbot.model.bot_state_store import BotStateStore
from hummingbot.model.position import Position
from hummingbot.model.recovery_store import RecoveryStore
from hummingbot.model.runtime_journal import RuntimeCheckpoint, financial_hash

CONFIG = 'life_mm_profiles.yaml'
recovering = _recovering


def drawdown_catalogue(controller_limit='2500'):
    template = Path(__file__).resolve().parents[3] / 'deploy' / 'cloudrun' / 'conf' / CONFIG
    raw = yaml.safe_load(template.read_text())
    for market in raw['markets'].values():
        market['trading_pair'] = 'BTC-USDT'
    raw.update(max_global_drawdown_quote='5000', max_controller_drawdown_quote=controller_limit)
    return MMProfilesConfig.model_validate(raw)


def seed_drawdown(store, *, existing_binding=True):
    catalogue = drawdown_catalogue()
    policy = catalogue.drawdown_policy()
    identity = next(key for key, market in policy['scope'].items() if market['connector_name'] == 'okx')
    request = MMSessionRequest(market_mode='spot', selection='fixed', profile_id='sideways', duration_seconds=600)
    session = MMSession.create(catalogue, request, rng=Random(1))
    session.status = 'stopped'
    checkpoint = dict(mm_drawdown_policy=policy, max_global_pnl='2501',
                      max_pnl_by_controller={key: '2501' if key == identity else '0' for key in policy['scope']},
                      _is_stop_triggered=True, drawdown_exited_controllers=list(policy['scope']),
                      mm_drawdown_breach=dict(reason_code='drawdown_controller_limit', controller_id=identity))
    seed_checkpoint(RecoveryStore(store), orders=1, fills=1, existing_binding=existing_binding)
    with store.engine.begin() as db, Session(bind=db) as sql:
        sql.execute(update(Position).values(controller_id=identity))
        runtime = sql.get(RuntimeCheckpoint, CONFIG)
        runtime.financial_hash = financial_hash(sql)
        sql.flush()
        row = db.execute(select(BotState.recovery_state)).scalar_one()
        row.update(halt=True, halt_kind='manual', reason='drawdown_controller_limit',
                   halt_diagnostic=dict(reason_code='drawdown_controller_limit', revision='offline-test'),
                   strategy_checkpoints={CONFIG: checkpoint})
        db.execute(update(BotState).values(recovery_state=row, mm_session=session.model_dump(mode='json')))
    return checkpoint


@pytest.mark.asyncio
@pytest.mark.parametrize('changed', [False, True])
async def test_drawdown_finalization_reuses_only_an_unchanged_locked_ledger(recovering, monkeypatch, changed):
    from hummingbot.model import checkpoint_recovery
    from hummingbot.model.bot_state_store import ControlConflict
    from hummingbot.model.order import Order

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, owner = recovering
    seed_drawdown(store.state, existing_binding=False)
    assert store.state.publish(owner_uuid=owner.owner_uuid, owner_generation=owner.generation, version=0,
                               status={'phase': 'halted', 'running': False}, save_balances=False)
    store.request(drawdown_rearm.CHECK, 'ledger', {'expected_version': 0}, ADMIN, 'ledger')
    row = store.claim(owner)
    snapshot = store.operation_snapshot(row['payload'])
    proof = await complete_proof(store, owner, row, snapshot, Venue(0))
    hashes = Mock(wraps=checkpoint_recovery._stream_ledger_hash)
    monkeypatch.setattr(checkpoint_recovery, '_stream_ledger_hash', hashes)
    marks = Mock(side_effect=lambda: {key: (Decimal('103'), int(time.time() * 1000))
                                      for key in drawdown_rearm.markets_for_marks(snapshot)})
    if changed:
        with store.engine.begin() as db:
            db.execute(update(Order).values(last_update_timestamp=Order.last_update_timestamp + 1))
        with pytest.raises(ControlConflict) as error:
            store.finish_drawdown(owner, row, snapshot, proof, marks)
        assert error.value.code == 'recovery_state_changed'
        marks.assert_not_called()
        hashes.assert_called_once()
    else:
        assert store.finish_drawdown(owner, row, snapshot, proof, marks)
        marks.assert_called_once()
        hashes.assert_not_called()
    assert store.state.read()['recovery_state']['halt'] and not owner.allow_new_orders


@pytest.mark.asyncio
async def test_slow_valid_drawdown_marks_fit_the_postgres_transaction_deadline(recovering, monkeypatch):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, owner = recovering
    seed_drawdown(store.state, existing_binding=False)
    assert store.state.publish(owner_uuid=owner.owner_uuid, owner_generation=owner.generation, version=0,
                               status={'phase': 'halted', 'running': False}, save_balances=False)
    request = store.request(drawdown_rearm.CHECK, 'slow-marks', {'expected_version': 0}, ADMIN, 'slow-marks')
    row = store.claim(owner)
    snapshot = store.operation_snapshot(row['payload'])
    proof = await complete_proof(store, owner, row, snapshot, Venue(0))

    def read_marks():
        time.sleep(5.25)  # Exceeds the normal PostgreSQL idle-in-transaction limit.
        return {identity: (Decimal('103'), int(time.time() * 1000)) for identity in drawdown_rearm.markets_for_marks(snapshot)}

    assert store.finish_drawdown(owner, row, snapshot, proof, read_marks)
    result = store.get(request['id'])
    assert result['status'] == 'succeeded' and result['result']['stage'] == 'review_required'
    assert store.state.read()['recovery_state']['halt'] and not owner.allow_new_orders
    with store.engine.connect() as connection:
        assert connection.exec_driver_sql('SHOW idle_in_transaction_session_timeout').scalar_one() == '5s'


@pytest.mark.asyncio
async def test_cancelled_drawdown_mark_read_releases_financial_locks(recovering, monkeypatch):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    store, owner = recovering
    seed_drawdown(store.state, existing_binding=False)
    assert store.state.publish(owner_uuid=owner.owner_uuid, owner_generation=owner.generation, version=0,
                               status={'phase': 'halted', 'running': False}, save_balances=False)
    request = store.request(drawdown_rearm.CHECK, 'cancel-marks', {'expected_version': 0}, ADMIN, 'cancel-marks')
    instance, venue = recovery_host(store, owner).recovery_coordinator, Venue(0)
    entered, release, drained = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def proof(snapshot, readers, lookup, progress, save, **kwargs):
        return await verify_segment(snapshot, {'okx': venue}, lookup, progress, save, **kwargs)

    async def marks(snapshot):
        entered.set()
        try:
            await release.wait()
        finally:
            drained.set()

    monkeypatch.setattr(recovery_runtime, 'verify_segment', proof)
    monkeypatch.setattr(instance, '_drawdown_marks', marks)
    task = asyncio.create_task(instance.run(request['id']))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=2)
        assert task in done and drained.is_set()
        with pytest.raises(asyncio.CancelledError):
            await task
        with store.engine.begin() as connection:
            connection.exec_driver_sql('LOCK TABLE orders IN ROW EXCLUSIVE MODE NOWAIT')
        receipt = store.get(request['id'])
        assert receipt['status'] == 'applying' and receipt['result'].get('confirmation_token') is None
        assert store.state.read()['recovery_state']['halt'] and not owner.allow_new_orders
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await instance.close()


@pytest.mark.parametrize('apply_deployed_limit', [False, True])
def test_drawdown_rearm_requires_fresh_safe_review_and_leaves_the_bot_stopped(pg_engine, tmp_path, monkeypatch, apply_deployed_limit):
    monkeypatch.setenv('EXCHANGE_CREDENTIALS_SOURCE', 'postgres_kms')
    monkeypatch.setenv('KMS_PROVIDER', 'local')
    monkeypatch.setenv('KMS_LOCAL_SECRET_KEY', base64.b64encode(b'K' * 32).decode())
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    monkeypatch.setenv('HBOT_OFFLINE_CREDENTIAL_ACCOUNT', 'offline-account')
    monkeypatch.setenv('HBOT_OFFLINE_RECOVERY_EMPTY', 'true')
    book = tmp_path / 'native-book.json'
    monkeypatch.setenv('HBOT_OFFLINE_RECOVERY_BOOK', str(book))

    def price(bid, ask, **extra):
        book.write_text(json.dumps(dict(bids=[[str(bid), '1']], asks=[[str(ask), '1']], **extra)))

    def command(path, key, **body):
        status, result = call(port, '/risk/drawdown/' + path, key=key, body={'expected_version': 1, **body})
        assert status == 202, result

        def finished():
            _, latest = call(port, '/recovery/operations/' + result['id'])
            return latest if latest['status'] in ('succeeded', 'failed') else None
        return eventually(finished)

    store = BotStateStore(pg_engine, 'hummingbot')
    deployed = drawdown_catalogue('2502') if apply_deployed_limit else None
    process, port, log = start_service(tmp_path / 'drawdown-rearm', admin_enabled=True,
                                       mm_profiles=yaml.safe_dump(deployed.model_dump(mode='json')) if deployed else None)
    try:
        wait_for_startup(process, port, log)
        eventually(lambda: store.read()['owner_uuid'])
        credentials = dict(api_key='DEMO-API', secret_key='DEMO-SECRET', passphrase='DEMO-PASS')
        status, receipt = call(port, '/credentials/okx/okx', key='save', body=dict(
            expected_version=0, expected_control_version=0, credentials=credentials))
        assert status == 202, receipt
        eventually(lambda: call(port, '/credentials/operations/' + receipt['id'])[1]['status'] == 'succeeded')
        eventually(lambda: store.read()['acknowledged_version'] == 1)
        checkpoint = seed_drawdown(store)
        with Session(pg_engine) as db:
            ledger = financial_hash(db)
        eventually(lambda: call(port, '/risk/drawdown')[1].get('check_available'))
        technical = call(port, '/recovery')[1]
        assert not technical['reset_available']
        assert 'recovery_risk_stop' in {item['code'] for item in technical['blockers']}

        price(101, 103, ts='1000')
        stale = command('check', 'stale')
        assert [entry['code'] for entry in stale['blockers']] == ['drawdown_rearm_valuation_unavailable']
        price(99, 101)
        breach = command('check', 'breach')
        assert not breach['can_recover'] and breach['verification']['drawdown']['within_limits'] is False
        assert breach['confirmation_token'] is None
        assert store.read()['recovery_state']['halt']

        review_payload = {}
        if apply_deployed_limit:
            review_payload['expected_catalogue_hash'] = deployed.catalogue_hash()
            status, rejected = call(port, '/risk/drawdown/check', key='stale-catalogue', body=dict(
                expected_version=1, expected_catalogue_hash='0' * 64))
            assert status == 409 and rejected['code'] == 'catalogue_changed'
        else:
            deployed_hash = call(port, '/profiles')[1]['catalogue_hash']
            status, rejected = call(port, '/risk/drawdown/check', key='disabled-policy', body=dict(
                expected_version=1, expected_catalogue_hash=deployed_hash))
            assert status == 409 and rejected['code'] == 'drawdown_rearm_policy_scope'
        safe_book = (99, 101) if apply_deployed_limit else (102, 104)
        price(*safe_book)
        preview = command('check', 'safe', **review_payload)
        assert preview['can_recover'] and preview['verification']['drawdown']['within_limits']
        confirm = dict(check_id=preview['id'], confirmation_token=preview['confirmation_token'])
        assert call(port, '/recovery/reset', key='technical', body=dict(expected_version=1, **confirm))[0] == 409
        if apply_deployed_limit:
            change = dict(previous_controller_limit_quote='2500', controller_limit_quote='2502',
                          catalogue_hash=deployed.catalogue_hash())
            assert preview['verification']['drawdown_policy_change'] == change
            assert store.read()['recovery_state']['strategy_checkpoints'][CONFIG] == checkpoint
            status, rejected = call(port, '/risk/drawdown/rearm', key='unreviewed-policy', body=dict(expected_version=1, **confirm))
            assert status == 409 and rejected['code'] == 'recovery_state_changed'
        bad_status, bad = call(port, '/risk/drawdown/rearm', key='wrong-token', body=dict(
            expected_version=1, check_id=preview['id'], confirmation_token='0' * 32, **review_payload))
        assert bad_status == 409 and bad['code'] == 'recovery_confirmation_invalid'

        price(97, 99)
        blocked = command('rearm', 'changed-mark', **confirm, **review_payload)
        assert blocked['stage'] == 'blocked'
        assert store.read()['recovery_state']['halt']
        assert store.read()['recovery_state']['strategy_checkpoints'][CONFIG] == checkpoint
        price(*safe_book)
        preview = command('check', 'safe-again', **review_payload)
        confirm = dict(check_id=preview['id'], confirmation_token=preview['confirmation_token'], **review_payload)
        rearmed = command('rearm', 'confirmed', **confirm)
        assert rearmed['stage'] == 'rearmed'
        assert call(port, '/risk/drawdown/rearm', key='confirmed', body=dict(expected_version=1, **confirm))[1]['id'] == rearmed['id']
        eventually(lambda: store.read()['acknowledged_version'] == 2)
        state = store.read()
        assert state['desired_state'] == 'stopped' and not state['status']['running']
        assert not state['recovery_state'].get('halt')
        assert call(port, '/status')[1]['actions']['start']['allowed']
        expected = {**checkpoint, '_is_stop_triggered': False, 'drawdown_exited_controllers': [], 'mm_drawdown_breach': None}
        if apply_deployed_limit:
            expected['mm_drawdown_policy'] = deployed.drawdown_policy()
            assert rearmed['verification']['drawdown_policy_change'] == change
        assert state['recovery_state']['strategy_checkpoints'][CONFIG] == expected
        with Session(pg_engine) as db:
            assert financial_hash(db) == ledger
        _, audit = call(port, '/audit?operation_id=' + rearmed['id'])
        assert any(row['action'] == 'drawdown_rearm_completed' and row['actor_role'] == 'admin' for row in audit['items'])
        if apply_deployed_limit:
            status, start = call(port, '/commands', key='start-new-policy', body=dict(
                action='start', expected_version=2, expected_catalogue_hash=deployed.catalogue_hash(),
                market_mode='spot', profile_id='sideways'))
            assert status == 202, start
    finally:
        terminate(process)
        log.close()
