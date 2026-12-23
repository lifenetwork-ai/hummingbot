"""Large native-history proof must resume without partial recovery authority."""
import asyncio
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from hummingbot.connector.exchange.okx.okx_exchange import OkxExchange
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.recovery import RecoveryBlocked


class Evidence:
    def __init__(self):
        self.progress = None
        self.identities = set()
        self.bills = set()

    async def save(self, before, after, entries):
        assert before == self.progress
        for market, order, trade, bill in entries:
            key = after['scan'], market, order, trade
            bill_key = after['scan'], market, bill
            if key in self.identities or bill_key in self.bills:
                raise RecoveryBlocked('recovery_unrecorded_or_duplicate_venue_fill')
            self.identities.add(key)
            self.bills.add(bill_key)
        self.progress = deepcopy(after)


class Venue:
    name = 'okx'

    def __init__(self, size):
        self.connector = OkxExchange(okx_api_key='offline', okx_secret_key='offline', okx_passphrase='offline', trading_required=False)
        self.size, self.calls, self.extra = size, [], None

    def fill(self, identity):
        return dict(ordId=str(identity), clOrdId='o' + str(identity), tradeId=str(identity), billId=str(identity),
                    ts='2000', fillTime='2000', fillSz='1', fillPx='100', feeCcy='USDT', fee='-.1',
                    instId='BTC-USDT', side='buy')

    async def _api_get(self, *, path_url, params=None, **kwargs):
        params = params or {}
        self.calls.append((path_url, deepcopy(params)))
        if path_url.endswith('/config'):
            data = [dict(uid='42')]
        elif path_url.endswith(('/orders-pending', '/positions')):
            data = []
        elif path_url.endswith(('/fills', '/fills-history')):
            highest = min(self.size, int(params.get('after', self.size + 1)) - 1)
            data = [self.fill(i) for i in range(highest, max(0, highest - int(params.get('limit', 100))), -1)]
            if self.extra is not None and 'end' not in params:
                data = [self.extra]
        else:
            raise AssertionError(path_url)
        return {'code': '0', 'data': data}

    async def lookup(self, keys, watermark):
        result = []
        for name, order_id, trade_id in keys:
            raw = self.fill(int(trade_id))
            tracked = SimpleNamespace(client_order_id=raw['clOrdId'], trading_pair='BTC-USDT', trade_type=TradeType.BUY)
            fee = self.connector._trade_update_from_fill(tracked, raw).fee.to_json()
            fill = dict(market=name, order_id=raw['clOrdId'], exchange_trade_id=trade_id, symbol='BTC-USDT',
                        trade_type='BUY', position='NIL', amount=Decimal(1), price=Decimal(100), timestamp=2000,
                        trade_fee=fee, trade_fee_in_quote=Decimal('.1'))
            order = dict(id=raw['clOrdId'], exchange_order_id=order_id, creation_pending=False,
                         order_type='LIMIT_MAKER', price=Decimal(100))
            result.append(dict(fill=fill, order=order, journal=deepcopy(fill)))
        return result


def snapshot(size):
    return dict(mode='verified_checkpoint', state=dict(database_now=datetime.fromtimestamp(3, timezone.utc),
                desired_state='stopped', control_version=1, acknowledged_version=1, owner_uuid='owner', owner_generation=1),
                positions=[dict(connector_name='okx', trading_pair='BTC-USDT', side='BUY', amount=str(size), controller_id='spot')],
                orders=[], fills=[], ledger_hash='fixed-ledger',
                bindings=[dict(exchange='okx', connector='okx', state='active', version=1, environment='demo', account_id='www:42')],
                checkpoint=dict(expected_fills=size, anchor=dict(verified_at_ms=1000, journal_watermark=0, venue_heads=None)))


@pytest.mark.asyncio
async def test_completed_proof_reuses_only_contract_metadata_within_one_reader(monkeypatch):
    from hummingbot.cli.recovery_runtime import RecoveryReader
    from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_derivative import OkxPerpetualDerivative
    from hummingbot.core.segmented_recovery import verify_segment

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    data, evidence, calls = snapshot(0), Evidence(), []
    data['bindings'].append({**data['bindings'][0], 'connector': 'okx_perpetual'})
    data['positions'].append(dict(connector_name='okx_perpetual', trading_pair='BTC-USDT',
                                  side='BUY', amount='.02', controller_id='perp'))
    spot = Venue(0)

    def reader():
        connector = OkxPerpetualDerivative(trading_pairs=[], trading_required=False)

        async def get(*, path_url, **kwargs):
            calls.append(path_url.split('/')[-1])
            rows = []
            if path_url == connector.trading_pairs_request_path:
                rows = [dict(instType='SWAP', ctType='linear', state='live', instId='BTC-USDT-SWAP',
                             ctValCcy='BTC', settleCcy='USDT', ctVal='.01')]
            elif path_url.endswith('/config'):
                rows = [dict(uid='42', posMode='long_short_mode', acctLv='2')]
            elif path_url.endswith('/positions'):
                rows = [dict(instId='BTC-USDT-SWAP', posSide='long', mgnMode='cross', pos='2')]
            return dict(code='0', data=rows)

        monkeypatch.setattr(connector, '_api_get', get)
        return RecoveryReader(connector)

    readers = {'okx': spot, 'okx_perpetual': reader()}
    proof = await verify_segment(data, readers, None, None, evidence.save)
    for restarted in (False, True):
        calls.clear()
        if restarted:
            readers['okx_perpetual'] = reader()
        assert await verify_segment(data, readers, None, evidence.progress, None) == proof
        expected = ['config', 'fills', 'orders-pending', 'positions']
        assert sorted(calls) == sorted(expected + (['instruments'] if restarted else []))


@pytest.mark.asyncio
@pytest.mark.parametrize('open_order', [False, True])
async def test_parallel_market_reads_still_require_both_markets_to_be_clear(monkeypatch, open_order):
    from hummingbot.core.segmented_recovery import verify_segment

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    data, evidence = snapshot(0), Evidence()
    data['bindings'].append({**data['bindings'][0], 'connector': 'okx_perpetual'})
    started = {'okx': asyncio.Event(), 'okx_perpetual': asyncio.Event()}

    async def get(name, *, path_url, **kwargs):
        if path_url.endswith('/config'):
            started[name].set()
            other = 'okx_perpetual' if name == 'okx' else 'okx'
            await asyncio.wait_for(started[other].wait(), 2)
            rows = [dict(uid='42', posMode='long_short_mode', acctLv='2')]
        elif path_url.endswith('/orders-pending') and name == 'okx_perpetual' and open_order:
            rows = [dict(ordId='1')]
        else:
            rows = []
        return dict(code='0', data=rows)

    async def initialize():
        pass

    async def unexpected_lookup(*_):
        pytest.fail('Empty exchange history needs no fill lookup')

    readers = {name: SimpleNamespace(name=name, _api_get=lambda n=name, **kw: get(n, **kw),
                                     _initialize_trading_pair_symbol_map=initialize) for name in started}
    if open_order:
        with pytest.raises(RecoveryBlocked, match='recovery_open_orders_present'):
            await verify_segment(data, readers, unexpected_lookup, None, evidence.save)
        assert evidence.progress is None
    else:
        proof = await verify_segment(data, readers, unexpected_lookup, None, evidence.save)
        assert proof['verified'] and proof['fills_checked'] == 0 and evidence.progress['scan'] == 2


@pytest.mark.asyncio
async def test_next_venue_page_overlaps_local_verification_without_advancing_progress(monkeypatch):
    from hummingbot.core.segmented_recovery import verify_segment

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    venue, evidence = Venue(101), Evidence()
    original = venue._api_get
    next_page = asyncio.Event()

    async def get(**kwargs):
        if kwargs.get('params', {}).get('after') == '2':
            next_page.set()
        return await original(**kwargs)

    async def lookup(keys, watermark):
        if len(keys) == 100 and evidence.progress['scan'] == 0:
            await asyncio.wait_for(next_page.wait(), 1)
            assert evidence.progress['pages'] == 0
        return await venue.lookup(keys, watermark)

    monkeypatch.setattr(venue, '_api_get', get)
    result = await verify_segment(snapshot(101), {'okx': venue}, lookup, None, evidence.save)
    assert result['verified'] and result['fills_checked'] == 101
    assert len(evidence.identities) == 202


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [TimeoutError, asyncio.CancelledError, ValueError])
async def test_transient_page_loss_saves_only_checked_prefix_and_cancellation_replays(monkeypatch, failure):
    from hummingbot.core.segmented_recovery import verify_segment

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    venue, evidence, data = Venue(201), Evidence(), snapshot(201)
    original = venue._api_get

    async def interrupt(**kwargs):
        if kwargs.get('params', {}).get('after') == '102':
            raise failure('second page reply lost')
        return await original(**kwargs)

    monkeypatch.setattr(venue, '_api_get', interrupt)
    with pytest.raises(failure):
        await verify_segment(data, {'okx': venue}, venue.lookup, None, evidence.save, write_pages=4)
    saved = int(failure is TimeoutError)
    assert evidence.progress['pages'] == saved and len(evidence.identities) == 100 * saved
    assert evidence.progress['verified'] is False
    monkeypatch.setattr(venue, '_api_get', original)
    result = await verify_segment(data, {'okx': venue}, venue.lookup, evidence.progress, evidence.save, write_pages=4)
    assert result['verified'] and len(evidence.identities) == 402


@pytest.mark.asyncio
async def test_10001_fills_resume_across_jobs_and_two_scans_without_partial_permission(monkeypatch):
    from hummingbot.core.segmented_recovery import verify_segment
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    venue, evidence, data = Venue(10001), Evidence(), snapshot(10001)
    result = None
    jobs = 0
    while result is None and jobs < 5:
        before = sum('end' in params for _, params in venue.calls)
        result = await verify_segment(data, {'okx': venue}, venue.lookup, evidence.progress, evidence.save)
        assert sum('end' in params for _, params in venue.calls) - before <= 100
        jobs += 1
        if result is None:
            assert evidence.progress and evidence.progress['verified'] is False
            assert 'confirmation_token' not in evidence.progress
            # A recreated coordinator resumes solely from durable progress.
            data = deepcopy(data)
            data['state']['database_now'] = datetime.fromtimestamp(4, timezone.utc)
    assert jobs >= 3 and result['verified'] is True
    assert result['fills_checked'] == 10001 and result['orders_checked'] == 0
    assert len(evidence.identities) == 20002


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['ledger', 'control', 'owner', 'account', 'late_fill'])
async def test_changed_scope_or_venue_head_cannot_resume(monkeypatch, change):
    from hummingbot.core.segmented_recovery import verify_segment
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    venue, evidence, data = Venue(101), Evidence(), snapshot(101)
    assert await verify_segment(data, {'okx': venue}, venue.lookup, None, evidence.save, page_budget=1) is None
    if change == 'ledger':
        data['ledger_hash'] = 'edited'
    elif change == 'control':
        data['state']['control_version'] = 2
    elif change == 'owner':
        data['state']['owner_generation'] = 2
    elif change == 'account':
        data['bindings'][0]['account_id'] = 'www:other'
    else:
        venue.extra = dict(venue.fill(102), ts='4000')
    with pytest.raises(RecoveryBlocked):
        await verify_segment(data, {'okx': venue}, venue.lookup, evidence.progress, evidence.save)


@pytest.mark.asyncio
@pytest.mark.parametrize('scan', [0, 1, 2])
async def test_restart_after_committed_last_page_or_pass_transition(monkeypatch, scan):
    from hummingbot.core.segmented_recovery import verify_segment
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    venue, evidence, data = Venue(3), Evidence(), snapshot(3)

    async def interrupted(before, after, entries):
        await evidence.save(before, after, entries)
        if (scan < 2 and after['scan'] == scan and after['connector_index'] == 1
                or scan == 2 and after['scan'] == 2):
            raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await verify_segment(data, {'okx': venue}, venue.lookup, None, interrupted)
    result = await verify_segment(data, {'okx': venue}, venue.lookup, evidence.progress, evidence.save)
    assert result['verified'] and len(evidence.identities) == 6


@pytest.mark.asyncio
async def test_timeout_resumes_last_page_without_duplicate_evidence(monkeypatch):
    from hummingbot.core.segmented_recovery import verify_segment
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    venue, evidence, data = Venue(101), Evidence(), snapshot(101)
    original = venue._api_get

    async def timeout(**kwargs):
        if kwargs.get('params', {}).get('after'):
            raise TimeoutError()
        return await original(**kwargs)

    monkeypatch.setattr(venue, '_api_get', timeout)
    with pytest.raises(TimeoutError):
        await verify_segment(data, {'okx': venue}, venue.lookup, None, evidence.save)
    assert evidence.progress['count'] == 100
    monkeypatch.setattr(venue, '_api_get', original)
    result = await verify_segment(data, {'okx': venue}, venue.lookup, evidence.progress, evidence.save)
    assert result['verified'] and len(evidence.identities) == 202


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['duplicate', 'bill_duplicate', 'economics', 'expired', 'second_scan'])
async def test_incomplete_or_mutated_evidence_never_verifies(monkeypatch, fault):
    from hummingbot.core.segmented_recovery import verify_segment
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    venue, evidence, data = Venue(101), Evidence(), snapshot(101)
    await verify_segment(data, {'okx': venue}, venue.lookup, None, evidence.save, page_budget=1)
    original = venue._api_get

    async def changed(**kwargs):
        result = await original(**kwargs)
        params = kwargs.get('params', {})
        if 'end' in params and result['data']:
            if fault == 'duplicate' and params.get('after'):
                result['data'][0] = venue.fill(101)
            elif fault == 'bill_duplicate' and params.get('after'):
                result['data'][0]['billId'] = '101'
            elif fault == 'economics':
                result['data'][0]['fillPx'] = '999'
            elif fault == 'second_scan' and evidence.progress['scan'] == 1:
                result['data'][0]['fee'] = '-.2'
        return result

    monkeypatch.setattr(venue, '_api_get', changed)
    if fault == 'expired':
        data['state']['database_now'] = datetime.fromtimestamp(2000, timezone.utc)
    with pytest.raises(RecoveryBlocked):
        await verify_segment(data, {'okx': venue}, venue.lookup, evidence.progress, evidence.save)


@pytest.mark.asyncio
@pytest.mark.parametrize('field,value', [('connector_index', -1), ('connector_index', 99), ('scan', True),
                                         ('count', 999), ('cursor', 'bad'), ('digest', 'bad'), ('now_ms', 'bad')])
async def test_corrupted_saved_progress_is_rejected(monkeypatch, field, value):
    from hummingbot.core.segmented_recovery import verify_segment
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    venue, evidence, data = Venue(101), Evidence(), snapshot(101)
    await verify_segment(data, {'okx': venue}, venue.lookup, None, evidence.save, page_budget=1)
    evidence.progress[field] = value
    with pytest.raises(RecoveryBlocked):
        await verify_segment(data, {'okx': venue}, venue.lookup, evidence.progress, evidence.save)


@pytest.mark.asyncio
async def test_time_budget_yields_without_promoting_partial_evidence(monkeypatch):
    from hummingbot.core import segmented_recovery as module
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    venue, evidence, data = Venue(101), Evidence(), snapshot(101)
    await module.verify_segment(data, {'okx': venue}, venue.lookup, None, evidence.save, page_budget=1)
    before = deepcopy(evidence.progress)
    monkeypatch.setattr(module, 'SEGMENT_SECONDS', 0)
    assert await module.verify_segment(data, {'okx': venue}, venue.lookup, before, evidence.save) is None
    assert evidence.progress == before


@pytest.mark.asyncio
async def test_completed_passes_still_recheck_venue_after_worker_restart(monkeypatch):
    from hummingbot.core.segmented_recovery import verify_segment
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    venue, evidence, data = Venue(3), Evidence(), snapshot(3)

    async def interrupted(before, after, entries):
        await evidence.save(before, after, entries)
        if after['scan'] == 2:
            raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await verify_segment(data, {'okx': venue}, venue.lookup, None, interrupted)
    original = venue._api_get

    async def open_order(**kwargs):
        result = await original(**kwargs)
        if kwargs['path_url'].endswith('/orders-pending'):
            result['data'] = [dict(ordId='99')]
        return result

    monkeypatch.setattr(venue, '_api_get', open_order)
    with pytest.raises(RecoveryBlocked, match='recovery_open_orders_present'):
        await verify_segment(data, {'okx': venue}, venue.lookup, evidence.progress, evidence.save)


@pytest.mark.asyncio
@pytest.mark.parametrize('size,stamp,blocked', [(1, '2000', True), (0, '1000', True), (0, '999', False)])
async def test_scan_must_include_latest_fill_inside_window(monkeypatch, size, stamp, blocked):
    from hummingbot.core.segmented_recovery import verify_segment

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    venue, evidence, data = Venue(size), Evidence(), snapshot(size)
    venue.extra = dict(venue.fill(size + 1), ts=stamp)
    if blocked:
        with pytest.raises(RecoveryBlocked, match='recovery_exchange_changed'):
            await verify_segment(data, {'okx': venue}, venue.lookup, None, evidence.save)
    else:
        proof = await verify_segment(data, {'okx': venue}, venue.lookup, None, evidence.save)
        assert proof['verified'] and proof['fills_checked'] == 0


@pytest.mark.asyncio
async def test_pre_window_head_changes_still_block_resume(monkeypatch):
    from hummingbot.core.segmented_recovery import verify_segment

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    venue, evidence, data = Venue(0), Evidence(), snapshot(0)
    venue.extra = dict(venue.fill(1), ts='998')
    assert await verify_segment(data, {'okx': venue}, venue.lookup, None, evidence.save, page_budget=1) is None
    venue.extra = dict(venue.fill(2), ts='999')
    with pytest.raises(RecoveryBlocked, match='recovery_exchange_changed'):
        await verify_segment(data, {'okx': venue}, venue.lookup, evidence.progress, evidence.save)


@pytest.mark.asyncio
@pytest.mark.parametrize('late_fill', [False, True])
async def test_completed_proof_overlaps_independent_reads_then_rechecks_heads(monkeypatch, late_fill):
    from hummingbot.core.segmented_recovery import verify_segment

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    venue, evidence, data = Venue(1), Evidence(), snapshot(1)
    proof = await verify_segment(data, {'okx': venue}, venue.lookup, None, evidence.save)
    venue.calls.clear()
    original = venue._api_get
    positions_started = asyncio.Event()
    orders_started = asyncio.Event()

    async def read(**kwargs):
        path = kwargs['path_url']
        if path.endswith('/positions'):
            positions_started.set()
            await orders_started.wait()
            if late_fill:
                venue.extra = venue.fill(2)
        elif path.endswith('/orders-pending'):
            orders_started.set()
            await positions_started.wait()
        return await original(**kwargs)

    monkeypatch.setattr(venue, '_api_get', read)
    async with asyncio.timeout(2):
        if late_fill:
            with pytest.raises(RecoveryBlocked, match='recovery_exchange_changed'):
                await verify_segment(data, {'okx': venue}, None, evidence.progress, None)
        else:
            assert await verify_segment(data, {'okx': venue}, None, evidence.progress, None) == proof
            assert venue.calls[-1][0].endswith('/fills')
            assert orders_started.is_set() and positions_started.is_set()
            assert sorted(path.split('/')[-1] for path, _ in venue.calls) == [
                'config', 'fills', 'orders-pending', 'positions']


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['none', 'missing', 'changed', 'future'])
async def test_pending_fill_clocks_survive_page_retry_and_require_two_scans(monkeypatch, fault):
    from hummingbot.core.segmented_recovery import verify_segment

    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    venue, evidence, data = Venue(101), Evidence(), snapshot(101)
    data['pending_fill_transfers'] = [
        dict(exchange_order_id=str(i), fills=[dict(trade_id=str(i), journal_id=i)]) for i in (101, 1)]
    original = venue.fill

    def fill(identity):
        row = original(identity)
        if identity == 101:
            row['fillTime'] = '1900'
        return row

    venue.fill = fill
    assert await verify_segment(data, {'okx': venue}, venue.lookup, None, evidence.save, page_budget=1) is None
    assert evidence.progress['pending_fill_times_ms'] == {'101': 1900}
    if fault == 'missing':
        evidence.progress['pending_fill_times_ms'].clear()
    elif fault == 'changed':
        evidence.progress['pending_fill_times_ms']['101'] = 1999
    elif fault == 'future':
        venue.fill = lambda identity: {**fill(identity), 'fillTime': '3001'}
    if fault != 'none':
        with pytest.raises(RecoveryBlocked):
            await verify_segment(data, {'okx': venue}, venue.lookup, evidence.progress, evidence.save)
        return
    result = await verify_segment(data, {'okx': venue}, venue.lookup, evidence.progress, evidence.save)
    assert result['verified'] and 'pending_fill_times_ms' not in result
    assert evidence.progress['pending_fill_times_ms'] == {'101': 1900, '1': 2000}
