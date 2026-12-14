"""An empty detail lookup alone cannot authorize an operator repair."""
import asyncio
from collections import Counter
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from aiohttp import ClientResponseError

from hummingbot.cli.recovery_runtime import RecoveryReader
from hummingbot.connector.exchange.okx.okx_constants import OKX_ORDER_DETAILS_LIMIT_ID, OKX_ORDER_HISTORY_PATH
from hummingbot.core.automatic_recovery import MAX_RECOVERY_WORKERS
from hummingbot.core.recovery import RecoveryBlocked
from hummingbot.core.recovery_uncertain import verify_uncertain_order, verify_uncertain_orders
from hummingbot.model.recovery_uncertain import change_for
from hummingbot.model.runtime_journal import credential_fingerprint


@pytest.mark.asyncio
@pytest.mark.parametrize('fault,code', [(None, None),
                                        ('found_first', 'recovery_uncertain_order_found'), ('found_last', 'recovery_uncertain_order_found'),
                                        ('history_match', 'recovery_uncertain_order_found'), ('busy', 'recovery_exchange_unavailable'),
                                        ('partial', 'recovery_exchange_scope_incomplete'), ('duplicate', 'recovery_exchange_scope_incomplete'),
                                        ('bad_client_id', 'recovery_exchange_scope_incomplete'),
                                        ('key_changed', 'exchange_account_mismatch')])
async def test_expired_order_requires_two_exact_reads_and_complete_history(monkeypatch, fault, code):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    connector = SimpleNamespace(name='okx', authenticator=SimpleNamespace(api_key='fixture'))
    order = dict(id='order', pair='BTC-USDT', side='BUY', amount='1', price='100', created_ms=100000,
                 deadline_ms=105000, credential_fingerprint=credential_fingerprint(connector))
    if fault == 'key_changed':
        connector.authenticator.api_key = 'different'
    calls = []

    async def get(*, path_url, params, is_auth_required, limit_id, **kwargs):
        assert is_auth_required
        assert limit_id == (OKX_ORDER_DETAILS_LIMIT_ID if path_url.endswith('/order') else OKX_ORDER_HISTORY_PATH)
        calls.append((path_url, dict(params)))
        if path_url.endswith('/order'):
            if (len(calls) == 1 and fault == 'found_first') or (len(calls) > 1 and fault == 'found_last'):
                return dict(code='0', data=[{'clOrdId': order['id']}])
            return dict(code='51603', data=[])
        assert path_url.endswith('/orders-history')
        if fault == 'busy':
            return dict(code='50013', data=[])
        if fault == 'history_match':
            return dict(code='0', data=[dict(clOrdId=order['id'], instId=order['pair'])])
        if fault == 'partial':
            return dict(code='0', data=[dict(instId='ETH-USDT')])
        if fault == 'bad_client_id':
            return dict(code='0', data=[dict(ordId='12', instId=order['pair'], cTime='100000', clOrdId=[])])
        page = [dict(ordId=str(i + 1), instId=order['pair'], cTime='100000') for i in range(100)]
        return dict(code='0', data=page if 'after' not in params or fault == 'duplicate' else [])

    readers = {'okx': SimpleNamespace(connector=connector, _api_get=get)}
    if code:
        with pytest.raises(RecoveryBlocked, match=code):
            await verify_uncertain_order(order, readers)
    else:
        assert await verify_uncertain_order(order, readers) == change_for(order)
        assert calls[2][1]['after'] == '100'
        assert calls[0] == calls[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize('found', ['none', 'history', 'late'])
async def test_shared_history_is_bracketed_by_exact_reads_for_every_order(monkeypatch, found):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    connector = SimpleNamespace(name='okx', authenticator=SimpleNamespace(api_key='fixture'))
    candidates = [dict(id=f'order-{i}', pair='BTC-USDT', side='BUY', amount='1', price='100', created_ms=100000,
                       deadline_ms=105000, credential_fingerprint=credential_fingerprint(connector)) for i in range(8)]
    details, pages = Counter(), []
    last = candidates[-1]['id']

    async def get(*, path_url, params, **kwargs):
        if path_url != OKX_ORDER_HISTORY_PATH:
            identity = params['clOrdId']
            details[identity] += 1
            if details[identity] == 2:
                assert pages == [None, '100']
                if found == 'late' and identity == last:
                    return dict(code='0', data=[dict(clOrdId=identity)])
            return dict(code='51603', data=[])
        assert details == Counter(item['id'] for item in candidates)
        pages.append(params.get('after'))
        if 'after' not in params:
            return dict(code='0', data=[dict(ordId=str(i), instId='BTC-USDT', cTime='100000') for i in range(1, 101)])
        match = dict(ordId='101', clOrdId=last, instId='BTC-USDT', cTime='100001')
        return dict(code='0', data=[match] if found == 'history' else [])

    readers = {'okx': SimpleNamespace(connector=connector, _api_get=get)}
    if found == 'none':
        assert await verify_uncertain_orders(candidates, readers) == [change_for(item) for item in candidates]
        assert details == Counter({item['id']: 2 for item in candidates})
    else:
        with pytest.raises(RecoveryBlocked, match='recovery_uncertain_order_found'):
            await verify_uncertain_orders(candidates, readers)
    assert pages == [None, '100']


@pytest.mark.asyncio
async def test_history_never_crosses_pairs_windows_or_reviews(monkeypatch):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    connector = SimpleNamespace(name='okx', authenticator=SimpleNamespace(api_key='fixture'))
    base = dict(pair='BTC-USDT', side='BUY', amount='1', price='100', created_ms=100000,
                deadline_ms=105000, credential_fingerprint=credential_fingerprint(connector))
    orders = [dict(base, id=str(i), **change) for i, change in enumerate(
        [{}, {}, {'pair': 'ETH-USDT'}, {'created_ms': 100001}, {'deadline_ms': 105001}])]
    calls = Counter()

    async def get(*, path_url, params, **kwargs):
        if path_url == OKX_ORDER_HISTORY_PATH:
            calls[params['instId'], params['begin'], params['end']] += 1
            return dict(code='0', data=[])
        return dict(code='51603', data=[])

    for _ in range(2):
        await verify_uncertain_orders(orders, {'okx': SimpleNamespace(connector=connector, _api_get=get)})
    assert len(calls) == 4 and set(calls.values()) == {2}


@pytest.mark.asyncio
@pytest.mark.parametrize('found', [False, True])
async def test_uncertain_batch_bounds_concurrency_and_commits_no_partial_proof(monkeypatch, found):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    connector = SimpleNamespace(name='okx', authenticator=SimpleNamespace(api_key='fixture'))
    candidates = [dict(id=f'order-{i}', pair='BTC-USDT', side='BUY', amount='1', price='100', created_ms=100000,
                       deadline_ms=105000, credential_fingerprint=credential_fingerprint(connector))
                  for i in range(MAX_RECOVERY_WORKERS + 2)]
    last_in_first_batch = candidates[MAX_RECOVERY_WORKERS - 1]['id']
    active, seen = set(), set()
    saturated, release = asyncio.Event(), asyncio.Event()

    async def get(*, path_url, params, **kwargs):
        identity = params.get('clOrdId')
        if path_url == OKX_ORDER_HISTORY_PATH:
            return dict(code='0', data=[])
        if identity not in seen:
            seen.add(identity)
            active.add(identity)
            assert len(active) <= MAX_RECOVERY_WORKERS
            if len(active) == MAX_RECOVERY_WORKERS:
                saturated.set()
            try:
                if not found or identity == last_in_first_batch:
                    await release.wait()
                else:
                    await asyncio.Future()
            finally:
                active.remove(identity)
            if found:
                return dict(code='0', data=[{'clOrdId': identity}])
        return dict(code='51603', data=[])

    readers = {'okx': SimpleNamespace(connector=connector, _api_get=get)}
    task = asyncio.create_task(verify_uncertain_orders(candidates, readers))
    try:
        await asyncio.wait_for(saturated.wait(), 2)
        release.set()
        if found:
            with pytest.raises(RecoveryBlocked, match='recovery_uncertain_order_found'):
                await asyncio.wait_for(task, 2)
            assert len(seen) == MAX_RECOVERY_WORKERS
        else:
            assert await asyncio.wait_for(task, 2) == [change_for(candidate) for candidate in candidates]
        assert not active
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_uncertain_batch_reports_order_found_after_a_rate_limit(monkeypatch):
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    venue = SimpleNamespace(name='okx', authenticator=SimpleNamespace(api_key='fixture'), throttler=Mock())
    candidates = [dict(id=identity, pair='BTC-USDT', side='BUY', amount='1', price='100', created_ms=100000,
                       deadline_ms=105000, credential_fingerprint=credential_fingerprint(venue))
                  for identity in ('busy', 'live')]
    first_result = asyncio.Event()

    async def get(**kwargs):
        identity = kwargs['params']['clOrdId']
        if identity == 'busy':
            first_result.set()
            raise ClientResponseError(None, (), status=429, headers={'Retry-After': '2'})
        await first_result.wait()
        await asyncio.sleep(.01)
        return {'code': '0', 'data': [{'clOrdId': identity, 'state': 'live'}]}

    venue._api_get = get
    with pytest.raises(RecoveryBlocked, match='recovery_uncertain_order_found'):
        await verify_uncertain_orders(candidates, {'okx': RecoveryReader(venue)})
