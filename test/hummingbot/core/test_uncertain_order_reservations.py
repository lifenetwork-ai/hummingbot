"""Unknown executions never become free cash or permission for another POST."""
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, DeductedFromReturnsTradeFee, TokenAmount
from hummingbot.core.order_submission_guard import MarketReadinessBlocked
from hummingbot.core.uncertain_order_reservations import authorize_cash_sell, buy_fee_envelope, cohort


def attempt(identity='unknown'):
    return {'order_id': identity, 'state': 'uncertain', 'context': {
        'environment': {'mode': 'demo'}, 'config_file_path': 'mm.yml', 'bindings': [{'account_id': 'same'}],
        'reservation': {'cash_buy_fee': {'version': 1, 'percent': '.001', 'percent_token': 'BTC',
                                         'base_hold': '.1', 'quote_hold': '10'}},
        'executor': {'connector_name': 'okx', 'trading_pair': 'BTC-USDT', 'type': 'position_executor', 'amount': '.1'},
        'order': {'client_order_id': identity, 'trading_pair': 'BTC-USDT', 'trade_type': 'BUY', 'position': 'NIL',
                  'order_type': 'LIMIT_MAKER', 'amount': '.1', 'price': '100'}}}


def reserve(items):
    return cohort(items, bindings=[{'account_id': 'same'}], environment={'mode': 'demo'},
                  config_file_path='mm.yml', max_quote='50')


def native(amount='.2', identity='new'):
    return SimpleNamespace(name='okx', client_order_id=identity, trading_pair='BTC-USDT', amount=D(amount),
                           price=D('100'), trade_type=TradeType.SELL, order_type=OrderType.LIMIT_MAKER, is_done=False,
                           _cash_sell_reserved_base=D(amount))


def connector(cash='.5'):
    wallet = dict(observed_at=100, cash_balance=D(cash), available_cash=D(cash))
    return SimpleNamespace(name='okx', account_balance_observations={'BTC': wallet},
                           balance_observation_times={'BTC': (100000, 100000)},
                           get_available_balance=lambda _: D(cash), in_flight_orders={},
                           get_fee=Mock(return_value=DeductedFromReturnsTradeFee(percent=D('.001'))))


def test_all_unknowns_reserve_full_quote_and_unproved_acquired_base():
    holds, quote = reserve([attempt('one'), attempt('two')])
    assert holds == {'BTC': D('.2')} and quote == D('20')
    exchange = connector()
    authorize_cash_sell(exchange, native(), holds, now=101, max_age=5)
    with pytest.raises(MarketReadinessBlocked, match='uncertain_base_reserved'):
        authorize_cash_sell(exchange, native('.4'), holds, now=101, max_age=5)


def sell_attempt(identity='unknown-sell', *, cost='.101'):
    row = attempt(identity)
    row['context']['order']['trade_type'] = 'SELL'
    row['context']['reservation'] = dict(base='.1', quote='10', side='SELL', cash_sell_base_cost=cost)
    return row


def test_uncertain_sell_reserves_its_original_base_debit_and_never_credits_proceeds():
    holds, quote = reserve([attempt(), sell_attempt()])
    assert (holds, quote) == ({'BTC': D('.201')}, D('10'))
    authorize_cash_sell(connector('.31'), native('.1'), holds, now=101, max_age=5)
    with pytest.raises(MarketReadinessBlocked, match='uncertain_base_reserved'):
        authorize_cash_sell(connector('.3'), native('.1'), holds, now=101, max_age=5)
    with pytest.raises(MarketReadinessBlocked, match='uncertain_reservation_limit'):
        reserve([sell_attempt(str(i)) for i in range(5)])


@pytest.mark.parametrize('cost', [None, 'NaN', '.099'])
def test_uncertain_sell_requires_a_valid_original_base_debit(cost):
    with pytest.raises(MarketReadinessBlocked):
        reserve([sell_attempt(cost=cost)])


def test_resident_uncertain_sell_only_adds_a_fee_increase_to_the_durable_debit():
    holds, _ = reserve([sell_attempt()])
    exchange = connector('.201')
    resident = native('.1', 'unknown-sell')
    resident._cash_sell_reserved_base = D('.101')
    exchange.in_flight_orders[resident.client_order_id] = resident
    reserved_sells = {resident.client_order_id: ('BTC-USDT', D('.1'), D('.101'))}
    authorize_cash_sell(exchange, native('.1'), holds, now=101, max_age=5, reserved_sells=reserved_sells)
    exchange.get_fee.return_value = AddedToCostTradeFee(percent=D('.02'), percent_token='BTC')
    with pytest.raises(MarketReadinessBlocked, match='uncertain_base_reserved'):
        authorize_cash_sell(exchange, native('.1'), holds, now=101, max_age=5, reserved_sells=reserved_sells)


def test_reservation_uses_immutable_native_units_after_proposal_quantization():
    row = attempt()
    row['context']['executor']['amount'] = '.100000009'
    assert reserve([row]) == ({'BTC': D('.1')}, D('10'))
    row['context']['executor']['amount'] = '.099'
    with pytest.raises(MarketReadinessBlocked):
        reserve([row])


@pytest.mark.parametrize('field,value', [('state', 'prepared'), ('state', 'rejected')])
def test_only_uncertain_cohort_is_eligible(field, value):
    row = attempt()
    row[field] = value
    with pytest.raises(MarketReadinessBlocked):
        reserve([row])


@pytest.mark.parametrize('change', ['duplicate', 'count', 'notional', 'binding', 'environment', 'pair', 'perpetual', 'sell', 'nan'])
def test_unbounded_or_foreign_cohort_cannot_relax_admission(change):
    row = attempt()
    items = [row]
    if change == 'duplicate':
        items *= 2
    elif change == 'count':
        items = [attempt(str(i)) for i in range(65)]
    elif change == 'notional':
        items = [attempt(str(i)) for i in range(6)]
    elif change == 'binding':
        row['context']['bindings'] = []
    elif change == 'environment':
        row['context']['environment'] = {'mode': 'live'}
    elif change == 'pair':
        row['context']['order']['trading_pair'] = 'BTC-ETH'
    elif change == 'perpetual':
        row['context']['executor']['connector_name'] = 'okx_perpetual'
    elif change == 'sell':
        row['context']['order']['trade_type'] = 'SELL'
    else:
        row['context']['order']['amount'] = 'NaN'
    with pytest.raises(MarketReadinessBlocked):
        reserve(items)


def test_resident_pending_sell_and_base_fee_cannot_spend_reserved_cash_twice():
    exchange = connector()
    exchange.in_flight_orders['resident'] = native('.2', 'resident')
    exchange.get_fee.return_value = AddedToCostTradeFee(percent=D('.01'))
    holds, _ = reserve([attempt()])
    with pytest.raises(MarketReadinessBlocked, match='uncertain_base_reserved'):
        authorize_cash_sell(exchange, native(), holds, now=101, max_age=5)
    authorize_cash_sell(exchange, native('.1'), holds, now=101, max_age=5)


@pytest.mark.parametrize('change', ['stale', 'future', 'nan_cash', 'buy', 'perpetual', 'flat_fee', 'third_fee', 'fee_one'])
def test_missing_balance_or_unsupported_order_fee_fails_closed(change):
    exchange, order = connector(), native()
    if change == 'stale':
        exchange.account_balance_observations['BTC']['observed_at'] = 90
    elif change == 'future':
        exchange.account_balance_observations['BTC']['observed_at'] = 102
    elif change == 'nan_cash':
        exchange.account_balance_observations['BTC']['cash_balance'] = D('NaN')
    elif change == 'buy':
        order.trade_type = TradeType.BUY
    elif change == 'perpetual':
        exchange.name = 'okx_perpetual'
    elif change == 'flat_fee':
        exchange.get_fee.return_value = AddedToCostTradeFee(flat_fees=[TokenAmount('BTC', D('1'))])
    elif change == 'third_fee':
        exchange.get_fee.return_value = AddedToCostTradeFee(percent=D('.01'), percent_token='ETH')
    else:
        exchange.get_fee.return_value = AddedToCostTradeFee(percent=D('1'))
    with pytest.raises(MarketReadinessBlocked):
        authorize_cash_sell(exchange, order, reserve([attempt()])[0], now=101, max_age=5)


@pytest.mark.parametrize('percent,token,base_hold,quote_hold', [
    ('.01', 'USDT', '.1', '10.1'), ('-.01', 'BTC', '.101', '10'),
    ('-.01', 'USDT', '.1', '10'), ('.01', 'BTC', '.1', '10')])
def test_original_fee_envelope_includes_debits_and_possible_base_rebate(percent, token, base_hold, quote_hold):
    exchange, order = connector(), native('.1')
    order.trade_type = TradeType.BUY
    exchange.get_fee.return_value = AddedToCostTradeFee(percent=D(percent), percent_token=token)
    envelope = buy_fee_envelope(exchange, order)
    row = attempt()
    row['context']['reservation']['cash_buy_fee'] = envelope
    assert reserve([row]) == ({'BTC': D(base_hold)}, D(quote_hold))
    exchange.get_fee.return_value = AddedToCostTradeFee(percent=D('.9'))
    assert reserve([row]) == ({'BTC': D(base_hold)}, D(quote_hold))


@pytest.mark.parametrize('change', ['missing', 'invalid', 'tampered', 'third_token'])
def test_legacy_or_unverifiable_original_fee_never_grants_admission(change):
    row = attempt()
    envelope = row['context']['reservation']['cash_buy_fee']
    if change == 'missing':
        row['context']['reservation'].clear()
    elif change == 'invalid':
        envelope['percent'] = 'NaN'
    elif change == 'tampered':
        envelope['base_hold'] = '.01'
    else:
        envelope['percent_token'] = 'ETH'
    with pytest.raises(MarketReadinessBlocked, match='uncertain_fee_unavailable'):
        reserve([row])


def test_terminal_sell_debit_remains_reserved_until_balance_covers_it():
    exchange, resident = connector('.35'), native('.2', 'resident')
    resident.is_done = True
    resident.last_update_timestamp = 101
    exchange._order_tracker = SimpleNamespace(all_fillable_orders={'resident': resident})
    with pytest.raises(MarketReadinessBlocked, match='uncertain_base_reserved'):
        authorize_cash_sell(exchange, native('.1'), {'BTC': D('.1')}, now=102, max_age=5)
    exchange.account_balance_observations['BTC']['observed_at'] = 102
    for venue_ms in (None, 100000, 101000):
        exchange.balance_observation_times['BTC'] = (100000, venue_ms)
        with pytest.raises(MarketReadinessBlocked, match='uncertain_base_reserved'):
            authorize_cash_sell(exchange, native('.1'), {'BTC': D('.1')}, now=102, max_age=5)
    exchange.balance_observation_times['BTC'] = (102000, 102000)
    authorize_cash_sell(exchange, native('.1'), {'BTC': D('.1')}, now=102, max_age=5)


def test_original_resident_sell_base_fee_does_not_shrink_when_current_fee_changes():
    exchange, resident = connector('.405'), native('.2', 'resident')
    resident._cash_sell_reserved_base = D('.21')
    exchange.in_flight_orders['resident'] = resident
    with pytest.raises(MarketReadinessBlocked, match='uncertain_base_reserved'):
        authorize_cash_sell(exchange, native('.1'), {'BTC': D('.1')}, now=101, max_age=5)
    del resident._cash_sell_reserved_base
    with pytest.raises(MarketReadinessBlocked, match='uncertain_fee_unavailable'):
        authorize_cash_sell(exchange, native('.1'), {'BTC': D('.1')}, now=101, max_age=5)


def proof_owner(**proofs):
    owner = SimpleNamespace(unsent_rejections={}, exchange_rejections={}, sent_intents=set(),
                            active_intents=set(), lost=False)
    vars(owner).update(proofs)
    return owner


@pytest.mark.parametrize('source', ['unsent_rejections', 'exchange_rejections'])
def test_only_exact_zero_fill_rejection_is_exempt_from_cash_debit(source):
    exchange, rejected = connector('.35'), native('.2', 'rejected')
    rejected.is_done, rejected.last_update_timestamp = True, 101
    rejected.exchange_order_id, rejected.order_fills = None, {}
    rejected.executed_amount_base = rejected.executed_amount_quote = D(0)
    del rejected._cash_sell_reserved_base
    exchange._order_tracker = SimpleNamespace(all_fillable_orders={'rejected': rejected})
    owner = proof_owner(**{source: {'rejected': rejected}})

    def authorize(current):
        authorize_cash_sell(exchange, native('.1'), {'BTC': D('.1')}, now=102, max_age=5, owner=current)

    authorize(owner)
    for unproved in ({}, {'rejected': native('.2', 'rejected')}):
        with pytest.raises(MarketReadinessBlocked):
            authorize(proof_owner(**{source: unproved}))
    for obj, field, value in (
            (rejected, 'exchange_order_id', 'late-ack'), (rejected, 'executed_amount_base', D('.01')),
            (rejected, 'executed_amount_quote', D('1')), (rejected, 'order_fills', {'late': object()}),
            (owner, 'lost', True), (owner, 'active_intents', {'rejected'}), (owner, 'sent_intents', {'rejected'})):
        previous = getattr(obj, field)
        setattr(obj, field, value)
        with pytest.raises(MarketReadinessBlocked):
            authorize(owner)
        setattr(obj, field, previous)


def test_exact_cohort_limit_keeps_every_reservation_and_rejects_the_next_order():
    items = [attempt(str(i)) for i in range(64)]
    args = dict(bindings=[{'account_id': 'same'}], environment={'mode': 'demo'},
                config_file_path='mm.yml', max_quote='640')
    assert cohort(items, **args) == ({'BTC': D('6.4')}, D('640'))
    with pytest.raises(MarketReadinessBlocked, match='uncertain_reservation_limit'):
        cohort([*items, attempt('overflow')], **args)
    args['max_quote'] = '639.9999999999999999999999999'
    with pytest.raises(MarketReadinessBlocked, match='uncertain_reservation_limit'):
        cohort(items, **args)


def test_resident_limit_counts_all_orders_even_other_pairs_and_rejected_cache():
    exchange = connector('10')
    exchange.in_flight_orders = {str(i): native('.001', str(i)) for i in range(64)}
    authorize_cash_sell(exchange, native('.1'), {'BTC': D('.1')}, now=101, max_age=5)
    overflow = native('.001', 'overflow')
    overflow.trading_pair = 'ETH-USDT'
    exchange.in_flight_orders['overflow'] = overflow
    with pytest.raises(MarketReadinessBlocked, match='uncertain_reservation_limit'):
        authorize_cash_sell(exchange, native('.1'), {'BTC': D('.1')}, now=101, max_age=5)


@pytest.mark.parametrize('source', ['unsent_rejections', 'exchange_rejections'])
def test_proven_rejections_cannot_fill_resident_budget_or_mask_late_evidence(source):
    from hummingbot.connector.client_order_tracker import ClientOrderTracker

    exchange = connector('10')
    tracker = exchange._order_tracker = ClientOrderTracker(exchange)
    rejected = {}
    for i in range(100):
        item = native('.001', str(i))
        item.is_done, item.last_update_timestamp = True, 101
        item.exchange_order_id, item.order_fills = None, {}
        item.executed_amount_base = item.executed_amount_quote = D(0)
        tracker.start_tracking_order(item)
        tracker.stop_tracking_order(item.client_order_id)
        rejected[item.client_order_id] = item
    for i in range(64):
        tracker.start_tracking_order(native('.001', f'open-{i}'))
    owner = proof_owner(**{source: rejected})
    authorize_cash_sell(exchange, native('.1'), {'BTC': D('.1')}, now=102, max_age=5, owner=owner)
    assert len(tracker.all_fillable_orders) == 164
    rejected['0'].exchange_order_id = 'late'
    with pytest.raises(MarketReadinessBlocked, match='uncertain_reservation_limit'):
        authorize_cash_sell(exchange, native('.1'), {'BTC': D('.1')}, now=102, max_age=5, owner=owner)


@pytest.mark.parametrize('available', [None, 'NaN', '-1', '.01'])
def test_scoped_sell_cannot_spend_frozen_or_unverified_cash(available):
    exchange = connector()
    exchange.account_balance_observations['BTC']['available_cash'] = available
    with pytest.raises(MarketReadinessBlocked):
        authorize_cash_sell(exchange, native(), {'BTC': D('.1')}, now=101, max_age=5)


def test_scoped_sell_uses_the_shared_base_limit_during_recovery():
    spot, swap = connector(), connector('.1')
    swap.name = 'okx_perpetual'
    for adapter in (spot, swap):
        adapter.account_uid = 'A'
        adapter.trading_environment = 'demo'
    swap.balance_observation_times['BTC'] = (100500, 100500)
    owner = proof_owner(connectors={'okx': spot, 'okx_perpetual': swap})
    with pytest.raises(MarketReadinessBlocked, match='uncertain_base_reserved'):
        authorize_cash_sell(spot, native('.2'), {}, now=101, max_age=5, owner=owner)
    authorize_cash_sell(spot, native('.1'), {}, now=101, max_age=5, owner=owner)


def test_scoped_sell_rejects_a_fault_even_when_last_good_peer_cash_is_older():
    spot, swap = connector(), connector()
    swap.name = 'okx_perpetual'
    for adapter in (spot, swap):
        adapter.account_uid = 'A'
        adapter.trading_environment = 'demo'
    swap.balance_observation_times['BTC'] = (99000, 99000)
    swap.balance_faults = {'BTC': object()}
    owner = proof_owner(connectors={'okx': spot, 'okx_perpetual': swap})
    with pytest.raises(MarketReadinessBlocked, match='uncertain_balance_unavailable'):
        authorize_cash_sell(spot, native('.1'), {}, now=101, max_age=5, owner=owner)


@pytest.mark.parametrize('cash,reason', [('.41', None), ('.40', 'uncertain_base_reserved')])
def test_local_sell_siblings_reserve_current_cost_until_prepared(cash, reason):
    exchange, peer = connector(cash), native('.2', 'other')
    del peer._cash_sell_reserved_base
    peer._managed_before_transport = peer._local_submission_in_progress = peer.is_pending_create = True
    peer.exchange_order_id, peer.order_fills = None, {}
    peer.executed_amount_base = peer.executed_amount_quote = D(0)
    exchange.in_flight_orders['other'] = peer
    exchange.get_fee.return_value = AddedToCostTradeFee(percent=D('.01'), percent_token='BTC')
    owner = proof_owner(_submission_order_tasks={id(peer): Mock(done=Mock(return_value=False))})

    def check():
        authorize_cash_sell(exchange, native('.1'), {'BTC': D('.1')}, now=101, max_age=5, owner=owner)

    if reason:
        with pytest.raises(MarketReadinessBlocked, match=reason):
            check()
    else:
        check()
    assert not hasattr(peer, '_cash_sell_reserved_base')
    for field, value in [('exchange_order_id', '123'), ('executed_amount_base', D('.01')),
                         ('_managed_before_transport', False), ('_local_submission_in_progress', False)]:
        previous = getattr(peer, field)
        setattr(peer, field, value)
        with pytest.raises(MarketReadinessBlocked, match='uncertain_fee_unavailable'):
            check()
        setattr(peer, field, previous)
    owner.sent_intents.add('other')
    with pytest.raises(MarketReadinessBlocked, match='uncertain_fee_unavailable'):
        check()


@pytest.mark.asyncio
@pytest.mark.parametrize('reverse', [False, True])
async def test_only_consistent_not_found_across_the_whole_cohort_allows_review(reverse):
    from unittest.mock import AsyncMock

    from hummingbot.core.automatic_recovery import AutomaticOrderRecovery, OKXOrderNotFoundError

    connector = SimpleNamespace(_order_tracker=Mock())
    recovery = AutomaticOrderRecovery(SimpleNamespace(scoped_recovery_enabled=True, connectors={'okx': connector}))
    recovery.status.update(phase='reconciling', cold_recovery_supported=True, started_at=1)
    pending = [attempt('a'), attempt('b')]
    if reverse:
        pending.reverse()
    for item in pending:
        context = item['context']
        context.update(session=['session', 1], credential_fingerprint='fingerprint')
        context['executor'].update(side='BUY', mm_generation=1, mm_session_id='session')
    recovery.quarantined = {item['order_id']: item for item in pending}
    recovery._publish_recovery_state = AsyncMock()
    recovery._reject_saved_submission = AsyncMock(return_value=False)

    async def merge(core, connector, item, order, **kwargs):
        if item['order_id'] == 'a' and unavailable:
            raise OSError('temporary outage')
        raise OKXOrderNotFoundError('51603')

    recovery._merge = merge
    for unavailable in (True, False):
        await recovery._recover_pending(None, pending, pending[0]['context']['bindings'], force=True)
        await recovery._publish_pending_retry(pending)
        assert recovery.status['reason_code'] == ('order_proof_pending' if unavailable else 'order_not_found_inconclusive')
