import copy
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from hummingbot.core.funding_sync import BILL_RECHECK_MS, DAY_MS, HISTORY_MS, OVERLAP_MS, FundingSync, public_status


class Memory:
    def __init__(self):
        self.state, self.rows = {}, {}

    def load(self):
        return copy.deepcopy(self.state)

    def commit(self, owner, generation, rows, checkpoint):
        for row in rows:
            self.rows[row['bill_id']] = row
        self.state = copy.deepcopy(checkpoint)
        return checkpoint


def raw(identity, timestamp, **changes):
    return dict(billId=str(identity), ts=str(timestamp), instId="BTC-USDT-SWAP", type="8", subType="174",
                pnl="0.0000001234567890123456789", ccy="USDT", **changes)


@pytest.mark.asyncio
async def test_backfill_pages_overlap_late_bills_and_closed_position_without_mutations():
    now = 1800000000000
    store = Memory()
    rows = [raw(n, now - 1000) for n in range(102, 2, -1)]
    getter = AsyncMock(side_effect=[{'code': '0', 'data': [{'uid': 'account'}]},
                                    {'code': '0', 'data': rows}, {'code': '0', 'data': [raw(2, now - 1000)]}])
    worker = FundingSync(store, getter, environment="demo")
    await worker.sync("owner", 1, now_ms=now, pairs={'BTC-USDT'}, earliest_ms=now - 2000)
    assert len(store.rows) == 101 and store.state['covered_until_ms'] == now
    assert store.state['pending'] is None
    assert store.rows['2']['amount'] == Decimal('0.0000001234567890123456789')
    assert getter.call_args_list[-1].args[1]['after'] == '3'
    getter.side_effect = None
    getter.return_value = {'code': '0', 'data': [raw(103, now - 1500), raw(2, now - 1000)]}
    await worker.sync("owner", 1, now_ms=now + 120000, pairs={'BTC-USDT'})
    assert len(store.rows) == 102
    assert all(c.args[0] in ('/api/v5/account/config', '/api/v5/account/bills') for c in getter.call_args_list)
    assert getter.call_args.args[1]['begin'] <= now - 1500


@pytest.mark.asyncio
async def test_full_page_checkpoint_survives_restart_and_api_failure():
    now = 1800000000000
    store = Memory()
    getter = AsyncMock(side_effect=[{'code': '0', 'data': [{'uid': 'account'}]},
                                    {'code': '0', 'data': [raw(n, now - 1000) for n in range(101, 1, -1)]}])
    worker = FundingSync(store, getter, environment='demo', max_pages=1)
    await worker.sync('owner', 1, now_ms=now, pairs={'BTC-USDT'}, earliest_ms=now - 2000)
    assert store.state['pending']['after'] == '2' and store.state['covered_until_ms'] == now - 2000
    before = copy.deepcopy(store.state)
    getter = AsyncMock(side_effect=[{'code': '0', 'data': [{'uid': 'account'}]}, RuntimeError('offline')])
    resumed = FundingSync(store, getter, environment='demo')
    with pytest.raises(RuntimeError):
        await resumed.sync('owner', 2, now_ms=now + 120000, pairs={'BTC-USDT'})
    assert store.state == before and len(store.rows) == 100
    getter.side_effect = None
    getter.return_value = {'code': '0', 'data': []}
    await resumed.sync('owner', 2, now_ms=now + 120000, pairs={'BTC-USDT'})
    assert getter.call_args.args[1]['after'] == '2' and store.state['covered_until_ms'] == now


@pytest.mark.asyncio
async def test_old_gap_uses_history_and_exposes_retention_limit():
    now = 1800000000000
    store = Memory()
    empty = {'code': '0', 'data': []}
    getter = AsyncMock(side_effect=[{'code': '0', 'data': [{'uid': 'account'}]}, empty, empty])
    worker = FundingSync(store, getter, environment='live', max_pages=1)
    await worker.sync('owner', 1, now_ms=now, pairs={'BTC-USDT'}, earliest_ms=now - 200 * DAY_MS)
    assert [call.args[0] for call in getter.call_args_list[-2:]] == ['/api/v5/account/bills-archive', '/api/v5/account/bills']
    assert store.state['history_gap_until_ms'] > store.state['history_gap_from_ms']
    assert store.state['covered_until_ms'] < now


@pytest.mark.asyncio
@pytest.mark.parametrize('changes', [{'pnl': 'NaN'}, {'ccy': 'BTC'}, {'billId': ''},
                                     {'subType': 173}, {'subType': 174, 'pnl': '-0.01'}])
async def test_invalid_funding_never_advances_coverage(changes):
    now = 1800000000000
    store = Memory()
    row = raw(1, now - 1000)
    row.update(changes)
    getter = AsyncMock(side_effect=[{'code': '0', 'data': [{'uid': 'account'}]}, {'code': '0', 'data': [row]}])
    with pytest.raises(ValueError):
        await FundingSync(store, getter, environment='demo').sync('owner', 1, now_ms=now, pairs={'BTC-USDT'}, earliest_ms=now - 2000)
    assert store.state == {} and not store.rows


@pytest.mark.asyncio
async def test_read_only_reader_reuses_get_and_rejects_mutating_endpoints():
    from types import SimpleNamespace

    from hummingbot.core.funding_sync import FundingReader
    connector = SimpleNamespace(_api_get=AsyncMock(return_value={'code': '0', 'data': []}))
    reader = FundingReader(connector)
    await reader('/api/v5/account/bills', {'type': '8'})
    connector._api_get.assert_awaited_once()
    assert connector._api_get.call_args.kwargs['is_auth_required'] is True
    with pytest.raises(ValueError):
        await reader('/api/v5/trade/order', {})
    assert connector._api_get.await_count == 1


@pytest.mark.asyncio
async def test_downtime_beyond_history_limit_marks_gap_and_does_not_loop_expired_cursor():
    now = 1800000000000
    store = Memory()
    store.state = dict(account_id='account', environment='demo', pairs=['BTC-USDT'],
                       covered_from_ms=now - 200 * DAY_MS, covered_until_ms=now - 190 * DAY_MS,
                       pending=dict(begin=now - 190 * DAY_MS, end=now - 189 * DAY_MS, after='3'))
    empty = {'code': '0', 'data': []}
    getter = AsyncMock(side_effect=[{'code': '0', 'data': [{'uid': 'account'}]}, empty, empty])
    await FundingSync(store, getter, environment='demo', max_pages=1).sync('owner', 1, now_ms=now, pairs={'BTC-USDT'})
    assert store.state['history_gap_from_ms'] == now - 190 * DAY_MS
    assert getter.call_args_list[1].args[1]['begin'] >= now - 89 * DAY_MS
    assert 'after' not in getter.call_args_list[1].args[1]


@pytest.mark.asyncio
async def test_continuously_observed_history_does_not_become_a_retention_gap():
    now = 1800000000000
    start = now - 200 * DAY_MS
    store = Memory()
    store.state = dict(account_id='account', environment='demo', pairs=['BTC-USDT'],
                       covered_from_ms=start, covered_until_ms=now - 120000, pending=None)
    getter = AsyncMock(side_effect=[{'code': '0', 'data': [{'uid': 'account'}]}, {'code': '0', 'data': []}])
    await FundingSync(store, getter, environment='demo').sync('owner', 1, now_ms=now,
                                                              pairs={'BTC-USDT'}, earliest_ms=start)
    assert store.state['covered_from_ms'] == start
    assert store.state['covered_until_ms'] == now
    assert store.state.get('history_gap_from_ms') is None
    assert store.state.get('history_gap_until_ms') is None


@pytest.mark.asyncio
async def test_expired_overlap_does_not_invent_an_inverted_history_gap():
    now = 1800000000000
    cutoff = now - HISTORY_MS
    covered = cutoff + OVERLAP_MS // 2
    store = Memory()
    store.state = dict(account_id='account', environment='demo', pairs=['BTC-USDT'],
                       covered_from_ms=now - 100 * DAY_MS, covered_until_ms=covered,
                       pending=dict(begin=covered - OVERLAP_MS, end=covered + DAY_MS, after='3'))
    empty = {'code': '0', 'data': []}
    getter = AsyncMock(side_effect=[{'code': '0', 'data': [{'uid': 'account'}]}, empty, empty])
    await FundingSync(store, getter, environment='demo').sync('owner', 1, now_ms=now, pairs={'BTC-USDT'})
    assert getter.call_args_list[1].args[1]['begin'] == cutoff
    assert getter.call_args_list[1].args[1]['after'] == '3'
    assert store.state.get('history_gap_from_ms') is None
    assert store.state.get('history_gap_until_ms') is None
    assert store.state['covered_from_ms'] == now - 100 * DAY_MS


@pytest.mark.asyncio
async def test_retention_gap_begins_at_last_coverage_not_the_first_old_order():
    now = 1800000000000
    start, covered = now - 200 * DAY_MS, now - 100 * DAY_MS
    store = Memory()
    store.state = dict(account_id='account', environment='demo', pairs=['BTC-USDT'],
                       covered_from_ms=start, covered_until_ms=covered, pending=None)
    empty = {'code': '0', 'data': []}
    getter = AsyncMock(side_effect=[{'code': '0', 'data': [{'uid': 'account'}]}, empty, empty])
    await FundingSync(store, getter, environment='demo').sync('owner', 1, now_ms=now,
                                                              pairs={'BTC-USDT'}, earliest_ms=start)
    assert store.state['history_gap_from_ms'] == covered
    assert store.state['history_gap_until_ms'] == now - HISTORY_MS


@pytest.mark.asyncio
@pytest.mark.parametrize('expired', [False, True])
async def test_recheck_resumes_pagination_or_restarts_an_expired_sweep(expired):
    now = 1800000000000
    cutoff = now - HISTORY_MS
    store = Memory()
    end = cutoff if expired else cutoff + DAY_MS
    store.state = dict(account_id='account', environment='demo', pairs=['BTC-USDT'],
                       covered_from_ms=cutoff - DAY_MS, covered_until_ms=now - 120000, pending=None,
                       recheck_after_ms=now, recheck=dict(until_ms=end, pending=dict(begin=cutoff - 1, end=end, after='3')))
    empty = {'code': '0', 'data': []}
    getter = AsyncMock(side_effect=[{'code': '0', 'data': [{'uid': 'account'}]}, empty, empty])
    await FundingSync(store, getter, environment='demo').sync('owner', 1, now_ms=now, pairs={'BTC-USDT'})
    path, params = getter.call_args.args
    assert path.endswith('/bills-archive')
    assert params['begin'] == cutoff and params['end'] == cutoff + DAY_MS - 1
    assert params.get('after') == (None if expired else '3')
    if expired:
        assert store.state['recheck']['until_ms'] == now
    else:
        assert 'recheck' not in store.state
        assert store.state['recheck_after_ms'] == now + BILL_RECHECK_MS


def test_hourly_funding_cadence_is_not_reported_overdue_after_ten_minutes():
    now = 1800000000000
    state = dict(covered_until_ms=now - 600000, last_success_ms=now - 600000,
                 poll_interval_seconds=3600)
    status = public_status(state, now_ms=now)
    assert status['state'] == 'observed'
    assert status['backfill_pending'] is False
    assert status['stale'] is False
    delayed = public_status(state, now_ms=now + 7200000)
    assert delayed['backfill_pending'] is True and delayed['stale'] is True


@pytest.mark.asyncio
async def test_sync_persists_configured_cadence_and_repairs_gap_inside_complete_coverage():
    now = 1800000000000
    start = now - 200 * DAY_MS
    store = Memory()
    # Older versions marked already-observed history as missing once the first
    # order aged beyond retention. The contiguous checkpoint proves this false.
    store.state = dict(account_id='account', environment='demo', pairs=['BTC-USDT'],
                       covered_from_ms=start, covered_until_ms=now - 120000,
                       history_gap_from_ms=start, history_gap_until_ms=now - HISTORY_MS)
    getter = AsyncMock(side_effect=[{'code': '0', 'data': [{'uid': 'account'}]}, {'code': '0', 'data': []}])
    worker = FundingSync(store, getter, environment='demo', poll_interval_seconds=3600)
    await worker.sync('owner', 1, now_ms=now, pairs={'BTC-USDT'}, earliest_ms=start)
    assert store.state['poll_interval_seconds'] == 3600
    assert store.state.get('history_gap_from_ms') is None
    assert store.state.get('history_gap_until_ms') is None
    assert public_status(store.state, now_ms=now + 600000)['state'] == 'observed'


@pytest.mark.asyncio
async def test_funding_stops_all_lanes_on_owner_conflict():
    from hummingbot.core.control_errors import ControlConflict

    store = Memory()
    now = 1800000000000
    calls = []

    def changed(*args):
        calls.append(args)
        raise ControlConflict('Funding observation owner changed')

    store.commit = changed
    getter = AsyncMock(return_value={'code': '0', 'data': []})
    sync = FundingSync(store, getter, environment='demo')
    sync.account_id = 'account'
    with pytest.raises(ControlConflict, match='owner changed'):
        await sync.sync('owner', 1, now_ms=now, pairs={'BTC-USDT'}, earliest_ms=now - 10 * DAY_MS)
    assert len(calls) == getter.await_count == 1
    assert not store.state
