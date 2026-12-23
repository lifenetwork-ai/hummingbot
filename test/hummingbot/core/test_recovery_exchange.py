"""Venue evidence must be complete and GET-only before any recovery write."""
import asyncio
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import ClientResponseError

from hummingbot.cli.recovery_runtime import RecoveryReader
from hummingbot.connector.credential_adapters import CredentialAdapterError
from hummingbot.connector.okx_environment import OKXEnvironment
from hummingbot.core.recovery import RecoveryBlocked
from hummingbot.core.recovery_exchange import verify_exchange


class Reader:
    def __init__(self, name='okx'):
        self.name = name
        self.calls = []
        self.order = dict(clOrdId='a', ordId='10', instId='BTC-USDT', state='filled',
                          accFillSz='1', sz='1', side='buy', px='100', ordType='post_only', tdMode='cash')
        self.fills = [dict(ordId='10', tradeId='1', ts='2000', fillSz='1', fillPx='100', feeCcy='USDT', fee='-.1',
                           instId='BTC-USDT', side='buy', billId='1')]
        self.pending = []
        self.positions = []
        self._initialize_trading_pair_symbol_map = AsyncMock()

    def _format_size_to_amount(self, pair, size):
        return Decimal(size)

    async def _api_get(self, *, path_url, **kwargs):
        self.calls.append((path_url, deepcopy(kwargs.get('params', {}))))
        if path_url.endswith('/config'):
            data = [dict(uid='42', posMode='long_short_mode', acctLv='2')]
        elif path_url.endswith('/orders-pending'):
            data = self.pending
        elif path_url.endswith('/order'):
            data = [self.order]
        elif path_url.endswith('/fills'):
            data = self.fills[:int(kwargs['params']['limit'])]
        elif path_url.endswith('/positions'):
            data = self.positions
        else:
            pytest.fail('Unexpected exchange endpoint')
        return dict(code='0', data=deepcopy(data))


def snapshot():
    return dict(state={'database_now': datetime.fromtimestamp(3, timezone.utc)},
                orders=[dict(id='a', market='okx', symbol='BTC-USDT', creation_pending=False,
                             creation_timestamp=1000, exchange_order_id='10', last_status='BuyOrderCompleted',
                             amount='1', price='100', order_type='LIMIT_MAKER', side='BUY')],
                fills=[dict(order_id='a', exchange_trade_id='1', market='okx', symbol='BTC-USDT', trade_type='BUY',
                            position='NIL', price='100', amount='1', timestamp=2000,
                            trade_fee={'percent': '0', 'flat_fees': [{'token': 'USDT', 'amount': '.1'}]})],
                positions=[], bindings=[dict(exchange='okx', connector='okx', state='active', environment=OKXEnvironment.load().mode,
                                             account_id=OKXEnvironment.load().site + ':42')])


@pytest.mark.asyncio
async def test_complete_order_and_original_fee_proof_uses_reads_only():
    reader = Reader()
    result = await verify_exchange(snapshot(), [], {'okx': reader})
    assert result['verified'] and result['fills_checked'] == 1
    assert [params['limit'] for path, params in reader.calls if path.endswith('/fills')] == ['100', '100', '1']
    assert all(path in {'/api/v5/account/config', '/api/v5/trade/orders-pending', '/api/v5/trade/order',
                        '/api/v5/trade/fills', '/api/v5/account/positions'} for path, _ in reader.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize('fault,code', [
    ('client', 'recovery_order_identity_unproven'), ('margin', 'recovery_order_identity_unproven'),
    ('duplicate', 'recovery_unrecorded_or_duplicate_venue_fill'), ('missing', 'recovery_exchange_scope_incomplete'),
    ('drift', 'recovery_exchange_changed'), ('price', 'recovery_fill_mismatch'),
])
async def test_bounded_proof_validates_every_fill_even_when_head_is_stable(fault, code):
    reader, data = Reader(), snapshot()
    data['orders'][0]['amount'] = '2'
    data['fills'].append(dict(data['fills'][0], exchange_trade_id='2'))
    reader.order.update(accFillSz='2', sz='2')
    reader.fills.insert(0, dict(reader.fills[0], tradeId='2', billId='2'))
    older = reader.fills[1]
    if fault == 'client':
        older['clOrdId'] = 'different'
    elif fault == 'margin':
        reader.order['tdMode'] = 'cross'
    elif fault == 'duplicate':
        older['billId'] = '2'
    elif fault == 'missing':
        del older['billId']
    elif fault == 'price':
        older['fillPx'] = data['fills'][0]['price'] = '101'
    else:
        get = reader._api_get

        async def drift(**kwargs):
            result = await get(**kwargs)
            if kwargs['path_url'].endswith('/fills'):
                older['billId'] = '9'
            return result
        reader._api_get = drift
    with pytest.raises(RecoveryBlocked, match=code):
        await verify_exchange(data, [], {'okx': reader})


@pytest.mark.asyncio
@pytest.mark.parametrize('duplicate', [False, True])
async def test_bill_identity_spans_pages_even_when_trade_ids_differ(monkeypatch, duplicate):
    from hummingbot.core import recovery_exchange

    monkeypatch.setattr(recovery_exchange, 'PAGE_LIMIT', 2)
    reader, data = Reader(), snapshot()
    data['orders'][0]['amount'] = '3'
    reader.order.update(accFillSz='3', sz='3')
    for identity in ('2', '3'):
        data['fills'].append(dict(data['fills'][0], exchange_trade_id=identity))
        reader.fills.insert(0, dict(reader.fills[0], tradeId=identity, billId=identity))
    if duplicate:
        reader.fills[-1]['billId'] = '3'
    get = reader._api_get

    async def paged(**kwargs):
        if kwargs['path_url'].endswith('/fills') and kwargs['params'].get('after') == '2':
            return dict(code='0', data=reader.fills[2:])
        return await get(**kwargs)

    reader._api_get = paged
    if duplicate:
        with pytest.raises(RecoveryBlocked, match='recovery_unrecorded_or_duplicate_venue_fill'):
            await verify_exchange(data, [], {'okx': reader})
    else:
        assert (await verify_exchange(data, [], {'okx': reader}))['fills_checked'] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize('reject_credentials', [True, False])
async def test_order_read_batch_keeps_blocker_or_longest_retry_after(reject_credentials):
    native, data = Reader(), snapshot()
    native.throttler = Mock()
    data['orders'].append(dict(data['orders'][0], id='b', exchange_order_id='20'))
    get = native._api_get
    second_read = asyncio.Event()

    async def response(**kwargs):
        if not kwargs['path_url'].endswith('/order'):
            return await get(**kwargs)
        if kwargs['params']['clOrdId'] == 'a':
            await second_read.wait()
            raise ClientResponseError(None, (), status=429, headers={'Retry-After': '2'})
        second_read.set()
        await asyncio.sleep(.01)
        if reject_credentials:
            return {'code': '50113', 'data': []}
        raise ClientResponseError(None, (), status=429, headers={'Retry-After': '9'})

    native._api_get = response
    with pytest.raises(CredentialAdapterError) as error:
        await asyncio.wait_for(verify_exchange(data, [], {'okx': RecoveryReader(native)}), 2)
    if reject_credentials:
        assert error.value.code == 'exchange_credentials_rejected'
    else:
        assert error.value.retry_after_seconds == 9


@pytest.mark.asyncio
@pytest.mark.parametrize('mutation,code', [
    ('quantity', 'recovery_fill_mismatch'), ('fee', 'recovery_original_fee_mismatch'),
    ('missing', 'recovery_fill_coverage_incomplete'), ('extra', 'recovery_unrecorded_or_duplicate_venue_fill'),
    ('duplicate', 'recovery_unrecorded_or_duplicate_venue_fill'), ('identity', 'recovery_order_identity_unproven'),
    ('pending', 'recovery_open_orders_present'), ('position', 'recovery_position_mismatch'),
    ('account', 'exchange_account_mismatch'), ('old', 'recovery_history_window_exceeded'),
    ('order_pending', 'recovery_pending_intents'),
])
async def test_partial_or_inconsistent_evidence_blocks_recovery(mutation, code):
    reader, data = Reader(), snapshot()
    if mutation == 'quantity':
        reader.fills[0]['fillSz'] = '2'
    elif mutation == 'fee':
        reader.fills[0]['fee'] = '-.2'
    elif mutation == 'missing':
        reader.fills = []
    elif mutation == 'extra':
        reader.fills.append({**reader.fills[0], 'tradeId': 'other'})
    elif mutation == 'duplicate':
        reader.fills.append(deepcopy(reader.fills[0]))
    elif mutation == 'identity':
        reader.order['ordId'] = 'different'
    elif mutation == 'pending':
        reader.pending = [{'ordId': 'unexpected'}]
    elif mutation == 'position':
        reader.positions = [{'pos': '1'}]
    elif mutation == 'account':
        data['bindings'][0]['account_id'] = 'global:wrong'
    elif mutation == 'old':
        data['state']['database_now'] = datetime.fromtimestamp(4 * 86400, timezone.utc)
    elif mutation == 'order_pending':
        data['orders'][0]['creation_pending'] = True
    with pytest.raises(RecoveryBlocked, match=code):
        await verify_exchange(data, [], {'okx': reader})


@pytest.mark.asyncio
@pytest.mark.parametrize('stamp', ['bad', '9999999999999999'])
async def test_spot_recovery_cannot_prove_flat_from_an_invalid_position_clock(stamp):
    reader = Reader()
    reader.positions = [dict(instId='BTC-USDT-SWAP', pos='0', posSide='long', mgnMode='cross', uTime=stamp)]
    with pytest.raises(RecoveryBlocked, match='recovery_position_mismatch'):
        await verify_exchange(snapshot(), [], {'okx': reader})


@pytest.mark.asyncio
async def test_perpetual_contract_conversion_and_final_exposure_are_verified():
    reader, data = Reader('okx_perpetual'), snapshot()
    data['orders'][0]['market'] = data['fills'][0]['market'] = 'okx_perpetual'
    data['fills'][0]['position'] = 'OPEN'
    data['bindings'][0]['connector'] = 'okx_perpetual'
    data['positions'] = [dict(id='p', connector_name='okx_perpetual', trading_pair='BTC-USDT', side='BUY', amount='1')]
    reader.order.update(instId='BTC-USDT-SWAP', posSide='long', tdMode='cross')
    reader.fills[0].update(instId='BTC-USDT-SWAP', posSide='long')
    reader.positions = [dict(instId='BTC-USDT-SWAP', pos='1', posSide='long', mgnMode='cross')]
    result = await verify_exchange(data, [], {reader.name: reader})
    assert result['position_legs_checked'] == 1
    reader._initialize_trading_pair_symbol_map.assert_awaited_once()
    reader.positions[0]['pos'] = '2'
    with pytest.raises(RecoveryBlocked, match='recovery_position_mismatch'):
        await verify_exchange(data, [], {reader.name: reader})


@pytest.mark.asyncio
async def test_final_check_rejects_exchange_change_during_proof():
    reader = Reader()
    original = reader._api_get
    reads = 0

    async def changing(**kwargs):
        nonlocal reads
        if kwargs['path_url'].endswith('/fills'):
            reads += 1
            if reads == 2:
                reader.fills[0]['fee'] = '-.2'
        return await original(**kwargs)

    reader._api_get = changing
    with pytest.raises(RecoveryBlocked, match='recovery_original_fee_mismatch'):
        await verify_exchange(snapshot(), [], {'okx': reader})


@pytest.mark.asyncio
@pytest.mark.parametrize('field,value', [('environment', 'other-environment'), ('account_id', 'other-site:42')])
async def test_same_uid_cannot_reuse_proof_across_environment_or_site(field, value):
    reader, data = Reader(), snapshot()
    data['bindings'][0][field] = value
    with pytest.raises(RecoveryBlocked, match='exchange_account_mismatch'):
        await verify_exchange(data, [], {'okx': reader})
    assert reader.calls == []


@pytest.mark.asyncio
async def test_page_budget_cannot_turn_a_full_page_into_complete_evidence(monkeypatch):
    from hummingbot.core import recovery_exchange
    monkeypatch.setattr(recovery_exchange, 'PAGE_LIMIT', 1)
    monkeypatch.setattr(recovery_exchange, 'MAX_PAGES', 1)
    with pytest.raises(RecoveryBlocked, match='recovery_exchange_scope_incomplete'):
        await verify_exchange(snapshot(), [], {'okx': Reader()})


@pytest.mark.asyncio
@pytest.mark.parametrize('name', ['okx', 'okx_perpetual'])
async def test_verified_canceled_zero_fill_order_does_not_require_missing_create_event_side(name):
    reader, data = Reader(name), snapshot()
    data['fills'] = []
    data['orders'][0].update(market=name, side=None, last_status='OrderCancelled')
    data['bindings'][0]['connector'] = name
    reader.fills = []
    reader.order.update(state='canceled', accFillSz='0', side='sell')
    if name == 'okx_perpetual':
        reader.order.update(instId='BTC-USDT-SWAP', tdMode='cross', posSide='short')
    result = await verify_exchange(data, [], {name: reader})
    assert result['verified'] and result['fills_checked'] == 0
    assert result['unfilled_terminal_orders_without_local_side'] == 1
    assert data['orders'][0]['side'] is None  # No fabricated local side.


@pytest.mark.asyncio
async def test_conflicting_local_sides_remain_blocked_even_when_canceled_without_fills():
    reader, data = Reader(), snapshot()
    data['fills'] = []
    data['orders'][0].update(side=None, side_ambiguous=True, last_status='OrderCancelled')
    reader.fills = []
    reader.order.update(state='canceled', accFillSz='0')
    with pytest.raises(RecoveryBlocked, match='recovery_order_identity_unproven'):
        await verify_exchange(data, [], {'okx': reader})


@pytest.mark.asyncio
async def test_missing_side_canceled_order_with_unrecorded_venue_fill_remains_blocked():
    reader, data = Reader(), snapshot()
    data['fills'] = []
    data['orders'][0].update(side=None, last_status='OrderCancelled')
    reader.order.update(state='canceled', accFillSz='0')
    with pytest.raises(RecoveryBlocked, match='recovery_unrecorded_or_duplicate_venue_fill'):
        await verify_exchange(data, [], {'okx': reader})


@pytest.mark.asyncio
async def test_known_local_side_mismatch_cannot_use_zero_fill_exception():
    reader, data = Reader(), snapshot()
    data['fills'] = []
    data['orders'][0].update(side='BUY', last_status='OrderCancelled')
    reader.fills = []
    reader.order.update(state='canceled', accFillSz='0', side='sell')
    with pytest.raises(RecoveryBlocked, match='recovery_order_identity_unproven'):
        await verify_exchange(data, [], {'okx': reader})


@pytest.mark.asyncio
@pytest.mark.parametrize('delta', [-39, 234, 925])
async def test_whole_second_event_clock_is_not_rest_millisecond_execution_time(delta):
    reader, data = Reader(), snapshot()
    reader.fills[0]['ts'] = str(data['fills'][0]['timestamp'] + delta)
    result = await verify_exchange(data, [], {'okx': reader})
    assert result['verified']
    assert data['fills'][0]['timestamp'] == 2000


@pytest.mark.asyncio
@pytest.mark.parametrize('delta', [-1000, 1000])
async def test_timestamp_difference_outside_event_clock_precision_stays_blocked(delta):
    reader, data = Reader(), snapshot()
    reader.fills[0]['ts'] = str(data['fills'][0]['timestamp'] + delta)
    with pytest.raises(RecoveryBlocked, match='recovery_exchange_changed'):
        await verify_exchange(data, [], {'okx': reader})


@pytest.mark.asyncio
async def test_rest_timestamp_must_stay_stable_between_complete_scans():
    reader = Reader()
    original = reader._api_get
    scans = 0

    async def changing(**kwargs):
        nonlocal scans
        if kwargs['path_url'].endswith('/fills'):
            scans += 1
            reader.fills[0]['ts'] = '2200' if scans == 1 else '2201'
        return await original(**kwargs)

    reader._api_get = changing
    with pytest.raises(RecoveryBlocked, match='recovery_exchange_changed'):
        await verify_exchange(snapshot(), [], {'okx': reader})


@pytest.mark.asyncio
async def test_final_exchange_proof_includes_spot_fills_arriving_during_last_position_read():
    reader = Reader()
    original = reader._api_get

    async def late_fill(**kwargs):
        result = await original(**kwargs)
        if kwargs['path_url'].endswith('/positions') and sum(p.endswith('/positions') for p, _ in reader.calls) == 2:
            reader.fills.insert(0, dict(reader.fills[0], tradeId='2', billId='2', ts='3001'))
        return result

    reader._api_get = late_fill
    with pytest.raises(RecoveryBlocked, match='recovery_exchange_changed'):
        await verify_exchange(snapshot(), [], {'okx': reader})


@pytest.mark.asyncio
@pytest.mark.parametrize('execution,recorded,accepted', [
    ('2134', '2135', True), ('2133', '2134', False), ('2134', '3001', False),
    ('0', '2134', True), ('', '2135', False),
])
async def test_recovery_uses_execution_time_and_still_fences_record_time(execution, recorded, accepted):
    reader, data = Reader(), snapshot()
    data['fills'][0]['timestamp'] = 2134
    reader.fills[0].update(fillTime=execution, ts=recorded)
    if accepted:
        assert (await verify_exchange(data, [], {'okx': reader}))['verified']
    else:
        with pytest.raises(RecoveryBlocked, match='recovery_exchange_changed'):
            await verify_exchange(data, [], {'okx': reader})


@pytest.mark.asyncio
@pytest.mark.parametrize('state,status', [('canceled', 'OrderCancelled'), ('filled', 'SellOrderCompleted'),
                                          ('filled', 'BuyOrderCompleted')])
async def test_recovery_checks_terminal_quantity_and_direction(state, status):
    reader, data = Reader(), snapshot()
    reader.order['state'] = state
    data['orders'][0]['last_status'] = status
    if status == 'BuyOrderCompleted':
        reader.order['sz'] = data['orders'][0]['amount'] = '2'
    with pytest.raises(RecoveryBlocked, match='recovery_order_state_mismatch'):
        await verify_exchange(data, [], {'okx': reader})


@pytest.mark.asyncio
@pytest.mark.parametrize('currency', ['base_ccy', 'quote_ccy', None])
async def test_stopped_recovery_requires_spot_market_size_in_base_currency(currency):
    data, reader = snapshot(), Reader()
    data['orders'][0]['order_type'] = 'MARKET'
    reader.order.update(ordType='market', px='')
    if currency:
        reader.order['tgtCcy'] = currency
    if currency == 'base_ccy':
        assert (await verify_exchange(data, [], {'okx': reader}))['verified']
    else:
        with pytest.raises(RecoveryBlocked, match='recovery_order_state_mismatch'):
            await verify_exchange(data, [], {'okx': reader})


@pytest.mark.asyncio
@pytest.mark.parametrize('change', [
    {}, {'clOrdId': 'other'}, {'ordId': 10}, {'ordId': '20'}, {'instId': 'ETH-USDT'}, {'side': 'sell'}, {'ordType': 'market'},
    {'sz': '2'}, {'px': '101'}, {'tdMode': 'cross'}, {'accFillSz': '.5'}, {'state': 'live'},
])
async def test_full_spot_order_terms_agree_across_live_admin_and_stopped_recovery(change):
    from test.hummingbot.core.test_admin_reconciliation import fixture

    from hummingbot.core.admin_reconciliation import ReconciliationRequest, check_market
    from hummingbot.core.automatic_recovery import decode_order_evidence, observe_managed_update
    from hummingbot.core.data_type.common import OrderType, TradeType
    from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, OrderUpdate
    from hummingbot.core.okx_fill_proof import FillProofError, observe_native_progress
    from hummingbot.core.order_submission_guard import SubmissionBlocked

    reader = Reader()
    reader.order.update(uTime='2000', **change)
    failed = bool(change)
    order = InFlightOrder('a', 'BTC-USDT', OrderType.LIMIT_MAKER, TradeType.BUY, Decimal(1), 1, Decimal(100),
                          exchange_order_id='10')
    event = OrderUpdate('BTC-USDT', 2, OrderState.FILLED, 'a', '10', {'venue_order': reader.order})
    if failed:
        with pytest.raises(FillProofError):
            observe_native_progress(reader, order, event)
    else:
        assert observe_native_progress(reader, order, event) == Decimal(1)
    for check in (lambda: decode_order_evidence(reader, order, reader.order),
                  lambda: observe_managed_update(reader, order, event)):
        if failed:
            with pytest.raises(SubmissionBlocked):
                check()
        else:
            assert check() is not None

    now, ledger, admin = fixture()
    ledger['orders'][0].update(id='a', exchange_order_id='10', pair='BTC-USDT', price=Decimal(100), amount=Decimal(1))
    ledger['fills'][0].update(order_id='a', id='1', price='100', amount='1',
                              fee={'percent': '0', 'flat_fees': [{'token': 'USDT', 'amount': '.1'}]})
    admin.exchange_symbol_associated_to_pair.return_value = 'BTC-USDT'
    admin._request_order_update.return_value['data'] = [reader.order]
    admin._request_order_fills.return_value['data'] = reader.fills
    report = await check_market(admin, 'spot', ledger, ReconciliationRequest(market='spot'), (None, False), now)
    assert (report['state'] == 'matched') == (not failed), report
    if failed:
        with pytest.raises(RecoveryBlocked):
            await verify_exchange(snapshot(), [], {'okx': reader})
    else:
        assert (await verify_exchange(snapshot(), [], {'okx': reader}))['verified']


@pytest.mark.asyncio
@pytest.mark.parametrize('side', ['buy', 'sell'])
async def test_full_history_verification_keeps_native_spot_clock_for_restart(side):
    data, reader = snapshot(), Reader()
    data['fills'][0]['trade_type'] = data['orders'][0]['side'] = side.upper()
    data['orders'][0]['last_status'] = side.title() + 'OrderCompleted'
    reader.order['side'] = side
    reader.fills[0].update(side=side, fillTime='1999')
    proof = await verify_exchange(data, [], {'okx': reader})
    assert proof['_spot_entry_fills'] == {'BTC-USDT': {side.upper(): 1.999}}
