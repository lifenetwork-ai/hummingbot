import asyncio
from decimal import Decimal
from test.integration.postgres.test_ownership import owned as _owned
from test.integration.postgres.test_spot_outflow import historical_fill, setup

import pytest
from sqlalchemy import text

from hummingbot.core.admin_identity import Principal
from hummingbot.core.spot_outflow_guard import SpotOutflowGuard
from hummingbot.model.admin_store import AdminStore, IdempotencyConflict
from hummingbot.model.bot_state_store import ControlConflict

owned = _owned
ADMIN = Principal('operator', 'basic', 'admin')


def stopped(owned, monkeypatch, limit='1000'):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    monkeypatch.delenv('K_REVISION', raising=False)
    session, catalogue = setup(owned, window_seconds=3600, max_net_outflow_quote='500')
    with owned.engine.begin() as db:
        db.execute(text("""UPDATE bot_state SET desired_state='stopped', heartbeat=clock_timestamp(),
            recovery_state=jsonb_set(recovery_state,'{runtime_active}','false'), acknowledged_version=control_version,
            mm_session=jsonb_set(mm_session,'{status}','"stopped"'),
            status='{"running": false,"phase":"stopped"}'"""))
    policy = catalogue.spot_outflow.model_copy(update=dict(max_net_outflow_quote=Decimal(limit)))
    return AdminStore(owned.store), session, catalogue.model_copy(update={'spot_outflow': policy})


def confirm(store, catalogue, review, *, key='limit', actor=ADMIN, **changes):
    return store.confirm_outflow_limit(key, {**review, 'confirm': True, **changes}, catalogue, actor, 'request')


def active_credential(owned, connector, account_id, environment='demo'):
    with owned.engine.begin() as db:
        db.execute(text("""INSERT INTO exchange_credentials
            (bot_id,exchange,connector,environment,version,account_id,state,envelope,changed_by,changed_at)
            VALUES ('hummingbot','okx',:connector,:env,1,:account,'active','{}','operator',clock_timestamp())"""),
                   dict(connector=connector, env=environment, account=account_id))


@pytest.mark.parametrize('site', ['www', 'app', 'my'])
def test_managed_outflow_review_matches_account_on_deployed_site_and_rechecks_both_connectors(owned, monkeypatch, site):
    store, _, catalogue = stopped(owned, monkeypatch)
    monkeypatch.setenv('EXCHANGE_CREDENTIALS_SOURCE', 'postgres_kms')
    monkeypatch.setenv('OKX_SITE', site)
    for connector in ('okx', 'okx_perpetual'):
        active_credential(owned, connector, site + ':account-A')
    review = store.review_outflow_limit(catalogue, ADMIN)
    assert review['previous_limit_quote'] == '500' and review['limit_quote'] == '1000'
    with owned.engine.begin() as db:
        db.execute(text("UPDATE exchange_credentials SET account_id=:other WHERE connector='okx_perpetual'"),
                   dict(other=site + ':account-B'))
    with pytest.raises(ControlConflict) as error:
        confirm(store, catalogue, review)
    assert error.value.code == 'environment_mismatch'
    assert owned.store.read()['control_version'] == 1


@pytest.mark.parametrize('account,environment', [
    ('app:account-A', 'demo'), ('www:account-B', 'demo'), ('account-A', 'demo'),
    ('www:www:account-A', 'demo'), ('www:account-A', 'live'), (None, 'demo'),
])
def test_managed_outflow_requires_matching_scoped_credential(owned, monkeypatch, account, environment):
    store, _, catalogue = stopped(owned, monkeypatch)
    monkeypatch.setenv('EXCHANGE_CREDENTIALS_SOURCE', 'postgres_kms')
    if account:
        active_credential(owned, 'okx', account, environment)
    with pytest.raises(ControlConflict) as error:
        store.review_outflow_limit(catalogue, ADMIN)
    assert error.value.code == 'environment_mismatch'
    assert owned.store.read()['control_version'] == 1


def test_managed_outflow_review_expires_on_same_account_credential_rotation(owned, monkeypatch):
    store, _, catalogue = stopped(owned, monkeypatch)
    monkeypatch.setenv('EXCHANGE_CREDENTIALS_SOURCE', 'postgres_kms')
    active_credential(owned, 'okx', 'www:account-A')
    review = store.review_outflow_limit(catalogue, ADMIN)
    with owned.engine.begin() as db:
        db.execute(text("UPDATE exchange_credentials SET version=version+1 WHERE connector='okx'"))
    with pytest.raises(ControlConflict) as error:
        confirm(store, catalogue, review)
    assert error.value.code == 'outflow_review_changed'
    assert owned.store.read()['control_version'] == 1


@pytest.mark.parametrize('limit', ['1000', '5'])
def test_reviewed_change_keeps_history_binding_and_stopped_session_across_start(owned, monkeypatch, limit):
    store, session, catalogue = stopped(owned, monkeypatch, limit)
    historical_fill(owned)
    before = owned.store.read()
    with pytest.raises(ControlConflict, match='already bound'):
        owned.store.request_mm_session(action='start', expected_version=1, catalogue=catalogue, request=session.request)
    review = store.review_outflow_limit(catalogue, ADMIN)
    assert review['previous_limit_quote'] == '500' and review['limit_quote'] == limit
    receipt = confirm(store, catalogue, review)
    assert receipt['effective_version'] == 2
    after = owned.store.read()
    assert after['desired_state'] == 'stopped' and after['mm_session'] == before['mm_session']
    assert after['acknowledged_version'] == 1 and after['control_version'] == 2
    before['recovery_state']['spot_outflow']['policy']['max_net_outflow_quote'] = limit
    assert after['recovery_state'] == before['recovery_state']
    with owned.engine.connect() as db:
        details = db.scalar(text("SELECT details FROM admin_audit_events WHERE action='spot_outflow_limit_changed'"))
        assert details['previous_amount'] == '500' and details['amount'] == limit
    started = owned.store.request_mm_session(action='start', expected_version=2, catalogue=catalogue, request=session.request)
    assert confirm(store, catalogue, review) == receipt
    with pytest.raises(IdempotencyConflict):
        confirm(store, catalogue, review, limit_quote='900')
    asyncio.run(owned.owner.prepare(started['control_version'], 'life_mm_profiles.yaml'))
    guard = SpotOutflowGuard(owned.owner, catalogue.outflow_policy(), pacing_slices=4)
    owned.owner.spot_outflow = guard
    asyncio.run(guard.initialize())
    assert guard.status()['recorded_net_outflow_quote'] == Decimal('10.1')
    assert guard.status()['remaining_quote'] == max(Decimal(0), Decimal(limit) / 4 - Decimal('10.1'))


def test_review_cannot_be_repurposed_or_bypass_policy_scope(owned, monkeypatch):
    store, _, catalogue = stopped(owned, monkeypatch)
    review = store.review_outflow_limit(catalogue, ADMIN)
    for changes in [dict(confirm=False), dict(limit_quote='5000'), dict(expected_version=0),
                    dict(actor=Principal('other', 'basic', 'admin'))]:
        with pytest.raises(ControlConflict):
            confirm(store, catalogue, review, **changes)
    for field, value in [('window_seconds', 60), ('fee_allowance_rate', Decimal('.02')),
                         ('max_net_outflow_quote', Decimal('500'))]:
        changed = catalogue.model_copy(update={'spot_outflow': catalogue.spot_outflow.model_copy(update={field: value})})
        with pytest.raises(ControlConflict) as error:
            store.review_outflow_limit(changed, ADMIN)
        assert error.value.code == ('outflow_limit_unchanged' if field == 'max_net_outflow_quote' else 'outflow_policy_bound')
    with owned.engine.begin() as db:
        db.execute(text("UPDATE bot_state SET recovery_state=jsonb_set(recovery_state,'{spot_outflow,binding,account_id}', '\"other\"')"))
    with pytest.raises(ControlConflict):
        confirm(store, catalogue, review)
    assert owned.store.read()['control_version'] == 1


@pytest.mark.parametrize('condition', ['halt', 'pending_mutations', 'running', 'unacknowledged', 'order', 'environment',
                                       'reserved', 'unsettled', 'fill'])
def test_confirm_rechecks_stop_and_reservations(owned, monkeypatch, condition):
    store, _, catalogue = stopped(owned, monkeypatch)
    review = store.review_outflow_limit(catalogue, ADMIN)
    if condition == 'order':
        historical_fill(owned)
    if condition == 'environment':
        monkeypatch.setenv('OKX_TRADING_ENV', 'live')
    else:
        with owned.engine.begin() as db:
            db.execute(text({
                'order': "UPDATE orders SET last_status='PendingBuy', creation_pending=true",
                'reserved': "UPDATE bot_state SET status=status || jsonb_build_object('spot_outflow', jsonb_build_object('reserved_quote','1'))",
                'unsettled': "INSERT INTO submission_attempts(order_id,state,context) VALUES('unknown','uncertain','{}')",
                'fill': "INSERT INTO runtime_journal(event_key,kind,applied,payload) VALUES('fill','fill',false,'{}')",
                'running': "UPDATE bot_state SET desired_state='running'",
                'unacknowledged': 'UPDATE bot_state SET acknowledged_version=0',
                'halt': "UPDATE bot_state SET recovery_state=jsonb_set(recovery_state,'{halt}','true')",
                'pending_mutations': "UPDATE bot_state SET recovery_state=jsonb_set(recovery_state,'{pending_mutations}','[1]')",
            }[condition]))
    with pytest.raises(ControlConflict):
        confirm(store, catalogue, review)
    assert owned.store.read()['recovery_state']['spot_outflow']['policy']['max_net_outflow_quote'] == '500'


def test_same_request_is_committed_once_under_contention(owned, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    store, _, catalogue = stopped(owned, monkeypatch)
    review = store.review_outflow_limit(catalogue, ADMIN)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = executor.map(lambda _: confirm(store, catalogue, review), range(2))
    assert first == second
    with owned.engine.connect() as db:
        assert db.scalar(text("SELECT count(*) FROM admin_audit_events WHERE action='spot_outflow_limit_changed'")) == 1


def test_review_is_fenced_by_owner_revision_and_deployed_catalogue(owned, monkeypatch):
    store, _, catalogue = stopped(owned, monkeypatch)
    review = store.review_outflow_limit(catalogue, ADMIN)
    changed = catalogue.model_copy(update={'default_duration_seconds': catalogue.default_duration_seconds + 1})
    with pytest.raises(ControlConflict):
        confirm(store, changed, review)
    monkeypatch.setenv('K_REVISION', 'other-revision')
    with pytest.raises(ControlConflict):
        confirm(store, catalogue, review)
    assert owned.store.read()['control_version'] == 1


def test_http_confirmation_replays_without_loading_unavailable_yaml(owned, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from aiohttp import BasicAuth, web
    from aiohttp.test_utils import TestClient, TestServer

    from hummingbot.cli.admin_api import ADMIN_PREFIX, AdminAPI, admin_middleware
    from hummingbot.client.config.admin_config import AdminSettings

    _, _, catalogue = stopped(owned, monkeypatch)
    monkeypatch.setenv('EXCHANGE_CREDENTIALS_SOURCE', 'postgres_kms')
    for connector in ('okx', 'okx_perpetual'):
        active_credential(owned, connector, 'www:account-A')

    async def workflow():
        settings = AdminSettings(True, 'operator', 'test-password', basic_auth_enabled=True)
        app = web.Application(middlewares=[admin_middleware(settings)])
        api = AdminAPI(SimpleNamespace(store=owned.store), settings, catalogue=catalogue)
        api.register(app)
        path = ADMIN_PREFIX + '/risk/spot-outflow'
        async with TestClient(TestServer(app), headers={'Authorization': BasicAuth('operator', 'test-password').encode()}) as http:
            response = await http.get(path)
            assert response.status == 200, await response.text()
            review = await response.json()
            headers = {'Idempotency-Key': 'http-confirm'}
            payload = dict(review, confirm=True)
            changed = await http.post(path + '/confirm', headers=headers, json=dict(payload, limit_quote='6000'))
            assert changed.status == 409 and (await changed.json())['code'] == 'outflow_review_changed'
            confirmed = await http.post(path + '/confirm', headers=headers, json=payload)
            assert confirmed.status == 200, await confirmed.text()
            api.catalogue = None
            load = AsyncMock(side_effect=OSError())
            monkeypatch.setattr('hummingbot.cli.admin_api.load_deployed_mm_profiles', load)
            replay = await http.post(path + '/confirm', headers=headers, json=payload)
            assert replay.status == 200 and await replay.json() == await confirmed.json()
            load.assert_not_awaited()

    asyncio.run(workflow())


def test_live_limit_rechecks_account_and_rolls_back_on_audit_failure(owned, monkeypatch):
    from hummingbot.model.admin_access import AdminAccessStore

    store, _, catalogue = stopped(owned, monkeypatch)
    monkeypatch.setenv('OKX_TRADING_ENV', 'live')
    with owned.engine.begin() as db:
        db.execute(text("""UPDATE bot_state SET recovery_state=jsonb_set(
            recovery_state,'{spot_outflow,binding,environment}','"live"')"""))
    active_credential(owned, 'okx', 'www:account-A', 'live')
    review = store.review_outflow_limit(catalogue, ADMIN)
    assert review['environment'] == 'live'

    def unavailable(*args, **kwargs):
        raise RuntimeError('audit unavailable')

    with monkeypatch.context() as patch:
        patch.setattr(AdminAccessStore, 'audit', unavailable)
        with pytest.raises(RuntimeError, match='audit unavailable'):
            confirm(store, catalogue, review)
    assert owned.store.read()['control_version'] == 1
    with owned.engine.begin() as db:
        assert db.scalar(text("SELECT count(*) FROM admin_commands WHERE idempotency_key='limit'")) == 0
        db.execute(text("UPDATE exchange_credentials SET account_id='other'"))
    with pytest.raises(ControlConflict, match='Account binding changed'):
        confirm(store, catalogue, review)
    assert owned.store.read()['recovery_state']['spot_outflow']['policy']['max_net_outflow_quote'] == '500'
