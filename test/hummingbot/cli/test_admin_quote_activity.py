from random import Random
from test.hummingbot.cli.test_admin_configuration import api, state
from test.hummingbot.client.config.test_mm_profiles import CATALOGUE
from test.hummingbot.core.test_mm_quote_activity import observation

import pytest

from hummingbot.cli.admin_api import ADMIN_PREFIX
from hummingbot.client.config.mm_profiles import MMProfilesConfig
from hummingbot.core.mm_liquidity import LiquidityObserver
from hummingbot.core.mm_session import MMSession, MMSessionRequest


async def quote_state():
    catalogue = await MMProfilesConfig.load(CATALOGUE)
    session = MMSession.create(catalogue, MMSessionRequest(market_mode='spot', profile_id='sideways', duration_seconds=600), rng=Random(1))
    session.status, session.started_at, session.expires_at = 'running', 1000, 1600
    raw = session.model_dump(mode='json', exclude={'catalogue'})
    row = state()
    row.update(database_now=1007, desired_state='running', mm_session=raw)
    row['status'].update(phase='running', running=True, identity=None, mm_session=raw)
    observer = LiquidityObserver()
    for at in (1000, 1003, 1006):
        row['status']['mm_liquidity'] = observer.observe(
            dict(session_id=session.id, generation=session.generation, profile_id='sideways', started_at=1000, status='running'),
            {'spot': observation(empty=True, at=at, reasons={'BUY': ['insufficient_quote_balance'], 'SELL': ['insufficient_base_balance']})},
            now=at, monotonic_now=at, owner_generation=1, warning_seconds=5)
    return catalogue, row


@pytest.mark.asyncio
async def test_status_and_liquidity_publish_same_quote_warning_and_safe_english_reasons():
    catalogue, row = await quote_state()
    async with api(catalogue, row) as http:
        status = await (await http.get(ADMIN_PREFIX + '/status')).json()
        response = await http.get(ADMIN_PREFIX + '/statistics/liquidity')
        assert response.status == 200
        liquidity = (await response.json())['markets']['spot']['quote_activity']
        assert status['quote_activity']['spot'] == liquidity
        assert liquidity['warning_active'] and liquidity['no_quote_seconds'] == 6
        assert liquidity['sides']['BUY']['reason_codes'] == ['insufficient_quote_balance']
        assert liquidity['proposal_observed_at'] == '1970-01-01T00:16:46Z'
        assert status['operator']['label'] == 'No working orders observed'
        assert status['phase'] == 'running' and status['running']
        assert status['actions']['stop']['allowed']


@pytest.mark.asyncio
async def test_stale_owner_and_stop_never_keep_a_current_no_quote_alarm():
    catalogue, row = await quote_state()
    row['heartbeat_age_s'] = 20
    async with api(catalogue, row) as http:
        status = await (await http.get(ADMIN_PREFIX + '/status')).json()
        assert status['quote_activity']['spot']['state'] == 'unavailable'
        assert not status['quote_activity']['spot']['warning_active']
        assert status['operator']['state'] == 'unavailable'
        row['heartbeat_age_s'] = 1
        row['desired_state'] = 'stopped'
        row['mm_session']['status'] = 'stopping'
        status = await (await http.get(ADMIN_PREFIX + '/status')).json()
        assert not status['quote_activity']['spot']['warning_active']
        assert status['operator']['state'] == 'stopping'


async def wait_state():
    catalogue, row = await quote_state()
    observer = LiquidityObserver()
    for at in (1000, 1003, 1006):
        value = observation(empty=True)
        value['pending_orders'] = {'BUY': dict(submission_pending=1), 'SELL': dict(cancel_confirmation=1)}
        row['status']['mm_liquidity'] = observer.observe(
            dict(session_id=row['mm_session']['id'], generation=row['mm_session']['generation'],
                 profile_id='sideways', started_at=1000, status='running'), {'spot': value},
            now=at, monotonic_now=at, owner_generation=1, warning_seconds=5)
    return catalogue, row


@pytest.mark.asyncio
async def test_wait_diagnosis_is_identical_in_status_and_liquidity_and_reads_do_not_advance_age():
    catalogue, row = await wait_state()
    async with api(catalogue, row) as http:
        first = await (await http.get(ADMIN_PREFIX + '/status')).json()
        second = await (await http.get(ADMIN_PREFIX + '/status')).json()
        liquidity = await (await http.get(ADMIN_PREFIX + '/statistics/liquidity')).json()
        assert first['quote_activity'] == second['quote_activity']
        assert first['quote_activity']['spot'] == liquidity['markets']['spot']['quote_activity']
        sides = first['quote_activity']['spot']['sides']
        assert sides['BUY']['diagnosis']['stage'] == 'submission_pending'
        assert sides['SELL']['diagnosis']['stage'] == 'cancel_confirmation'
        assert sides['BUY']['diagnosis']['observed_seconds'] == 6
        assert 'support' in sides['BUY']['diagnosis']['next_action'].lower()


@pytest.mark.asyncio
async def test_liquidity_api_serializes_live_order_rows_and_pending_counts_and_keeps_legacy_unknown():
    catalogue, row = await quote_state()
    live = observation(at=1006)
    live['pending_orders']['BUY']['submission_pending'] = 1
    live['pending_orders']['SELL']['cancel_confirmation'] = 2
    session = row['mm_session']
    row['status']['mm_liquidity'] = LiquidityObserver().observe(
        dict(session_id=session['id'], generation=session['generation'], profile_id=session['profile_id'],
             started_at=session['started_at'], status='running'), {'spot': live},
        now=1006, monotonic_now=1006, owner_generation=1, warning_seconds=5)

    async with api(catalogue, row) as http:
        body = await (await http.get(ADMIN_PREFIX + '/statistics/liquidity')).json()
        current = body['markets']['spot']
        assert current['working_orders'] == [
            {'side': 'BUY', 'price': '0.099', 'remaining_quantity': '8', 'remaining_notional': '0.792',
             'order_type': 'LIMIT_MAKER', 'state': 'PARTIALLY_FILLED'},
            {'side': 'SELL', 'price': '0.101', 'remaining_quantity': '20', 'remaining_notional': '2.020',
             'order_type': 'LIMIT_MAKER', 'state': 'OPEN'},
        ]
        assert current['quote_activity']['sides']['BUY']['pending_create_count'] == 1
        assert current['quote_activity']['sides']['SELL']['pending_cancel_count'] == 2

        persisted = row['status']['mm_liquidity']['markets']['spot']
        persisted.pop('working_orders')
        for side in persisted['quote_activity']['sides'].values():
            side.pop('pending_create_count')
            side.pop('pending_cancel_count')
        legacy = await (await http.get(ADMIN_PREFIX + '/statistics/liquidity')).json()
        legacy_market = legacy['markets']['spot']
        assert legacy_market['working_orders'] is None
        assert legacy_market['quote_activity']['sides']['BUY']['pending_create_count'] is None
        assert legacy_market['quote_activity']['sides']['SELL']['pending_cancel_count'] is None


@pytest.mark.asyncio
async def test_legacy_stored_activity_without_diagnosis_remains_readable():
    catalogue, row = await quote_state()
    for side in row['status']['mm_liquidity']['markets']['spot']['quote_activity']['sides'].values():
        side.pop('diagnosis', None)
    async with api(catalogue, row) as http:
        response = await http.get(ADMIN_PREFIX + '/status')
        assert response.status == 200
        body = await response.json()
        assert body['quote_activity']['spot']['sides']['BUY']['diagnosis'] is None


@pytest.mark.asyncio
@pytest.mark.parametrize('side', ['BUY', 'SELL'])
async def test_spot_skew_sizing_uses_proposal_snapshot_in_both_reads(side):
    catalogue, row = await quote_state()
    reasons = {'BUY': [], 'SELL': []}
    reasons[side] = [f'inventory_skew_{side.lower()}_below_minimum']
    value = observation(empty=True, at=1006, reasons=reasons)
    sizing = dict(budget_quote='0.35004', minimum_quote='0.9344', minimum_base='9.344', price='0.1')
    value['proposal']['skew_sizing'] = {side: sizing}
    row['status']['mm_liquidity'] = LiquidityObserver().observe(
        dict(session_id=row['mm_session']['id'], generation=row['mm_session']['generation'],
             profile_id='sideways', started_at=1000, status='running'), {'spot': value},
        now=1006, monotonic_now=1006, owner_generation=1)
    async with api(catalogue, row) as http:
        status = await (await http.get(ADMIN_PREFIX + '/status')).json()
        liquidity = await (await http.get(ADMIN_PREFIX + '/statistics/liquidity')).json()
        activity = status['quote_activity']['spot']
        assert activity == liquidity['markets']['spot']['quote_activity']
        assert activity['sides'][side]['diagnosis']['skew_sizing'] == sizing
        other = 'SELL' if side == 'BUY' else 'BUY'
        assert activity['sides'][other]['diagnosis'].get('skew_sizing') is None
