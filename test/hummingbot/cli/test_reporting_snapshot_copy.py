"""Reporting updates copy mutable paths once and retain their JSON boundary."""
import copy
from decimal import Decimal
from types import SimpleNamespace

import pytest

from hummingbot.cli.admin_observations import capture_reporting
from hummingbot.connector.okx_account_observations import account_identity
from hummingbot.core.reporting import reporting_view, verified_account_identity


def core(connectors=None):
    return SimpleNamespace(strategy=None, connector_manager=SimpleNamespace(connectors=connectors or {}))


def balance(value='10', observed_at=1001):
    return dict(cash_balance=Decimal(value), available_cash=Decimal(value), equity=Decimal(value),
                available_equity=Decimal(value), observed_at=observed_at, source='okx_account_balance')


def prior():
    return {
        'accounts': [dict(account_id='account', environment='demo', identity_verified=True, balances=[
            dict(currency='LIFE', connector='okx', present_in_latest_snapshot=True, **balance('20', 1000))])],
        'positions': {'okx_perpetual': dict(items=[dict(pair='LIFE-USDT', amount='1')],
                                            pair_observations={'LIFE-USDT': 1000}, observed_at=1000)},
        'performance': {'old-controller': {'report': {'close_type_counts': {'6': 2}}}},
    }


def account_view(snapshot):
    view = reporting_view(dict(database_now=1002, owner_uuid='owner', heartbeat_age_s=1,
                               status=dict(running=True, reporting=snapshot)))
    return {(row['account_id'], row['environment']): row['balances'][0] for row in view['accounts']}


@pytest.mark.parametrize('difference', ['account_id', 'environment', 'site', 'missing_environment', None])
def test_shared_wallet_identity_agrees_between_runtime_and_reporting(difference):
    connectors = {name: SimpleNamespace(account_uid='uid', trading_environment='demo',
                                        okx_environment=SimpleNamespace(site='www'))
                  for name in ('okx', 'okx_perpetual')}
    peer = connectors['okx_perpetual']
    if difference == 'account_id':
        peer.account_uid = 'other'
    elif difference == 'environment':
        peer.trading_environment = 'live'
    elif difference == 'site':
        peer.okx_environment.site = 'my'
    elif difference == 'missing_environment':
        for connector in connectors.values():
            del connector.trading_environment
    report = capture_reporting(core(connectors), None)
    if difference is None:
        assert account_identity(connectors) == dict(account_id='uid', environment='demo')
        assert verified_account_identity(report) == ('uid', 'demo', 'www')
    else:
        assert verified_account_identity(report) is None
        with pytest.raises(ValueError, match='binding_mismatch|identity_unavailable'):
            account_identity(connectors)


@pytest.mark.parametrize('name', ['okx', 'okx_perpetual'])
@pytest.mark.parametrize('uid,environment', [('replacement', 'demo'), ('account', 'live'), (None, 'demo')])
def test_wallet_rotation_cannot_reactivate_retained_balances(name, uid, environment):
    old = SimpleNamespace(account_uid='account', trading_environment='demo',
                          account_balance_observations={'USDT': balance('100', 1000)})
    new = SimpleNamespace(account_uid=uid, trading_environment=environment,
                          account_balance_observations={'USDT': balance('1', 1001)})
    original = capture_reporting(core({name: old}), None)
    rotated = capture_reporting(core({name: new}), original)
    old_key = ('account', 'demo')
    assert not account_view(original)[old_key]['stale']
    assert rotated['accounts'][0]['balances'][0]['present_in_latest_snapshot'] is False
    assert account_view(rotated)[old_key]['stale']
    assert account_view(rotated)[uid, environment]['cash_balance'] == '1'
    # Old status documents may still claim the prior currency is current.
    rotated['accounts'][0]['balances'][0]['present_in_latest_snapshot'] = True
    assert account_view(rotated)[old_key]['stale']
    assert not account_view(rotated)[uid, environment]['stale']


@pytest.mark.parametrize('active', [['okx', 'okx_perpetual'], ['okx_perpetual'], []])
def test_partial_or_inactive_account_bindings_cannot_verify_shared_cash(active):
    snapshot = capture_reporting(core({'okx': SimpleNamespace(account_uid='17', trading_environment='demo')}), None)
    snapshot['active_connectors'] = active
    assert verified_account_identity(snapshot) is None


@pytest.mark.parametrize('peer', ['inactive', 'omitted', 'rotated'])
def test_current_wallet_wins_over_retained_peer_with_later_timestamp(peer):
    old = SimpleNamespace(account_uid='account', trading_environment='demo',
                          account_balance_observations={'USDT': balance('100', 1001)})
    previous = capture_reporting(core({'okx_perpetual': old}), None)
    spot = SimpleNamespace(account_uid='account', trading_environment='demo',
                           account_balance_observations={'USDT': balance('1', 1000)})
    connectors = {'okx': spot}
    if peer != 'inactive':
        connectors['okx_perpetual'] = SimpleNamespace(
            account_uid='other' if peer == 'rotated' else 'account', trading_environment='demo',
            account_balance_observations={} if peer == 'omitted' else {'USDT': balance('2', 1001)})
    snapshot = capture_reporting(core(connectors), previous)
    current = account_view(snapshot)['account', 'demo']
    assert current['cash_balance'] == '1' and not current['stale']
    assert account_view(previous)['account', 'demo']['cash_balance'] == '100'


def test_retained_position_history_is_traversed_once_for_json_detachment():
    class CountingHistory(list):
        traversals = 0

        def __iter__(self):
            type(self).traversals += 1
            return super().__iter__()

    previous = prior()
    history = CountingHistory(previous['positions']['okx_perpetual']['items'])
    previous['positions']['okx_perpetual']['items'] = history
    snapshot = capture_reporting(core(), previous)
    assert CountingHistory.traversals == 1
    assert snapshot['positions']['okx_perpetual']['items'] == [{'pair': 'LIFE-USDT', 'amount': '1'}]
    history[0]['amount'] = '99'
    assert snapshot['positions']['okx_perpetual']['items'][0]['amount'] == '1'


def test_balance_replacement_and_missing_assets_leave_previous_and_live_data_untouched():
    previous = prior()
    before = copy.deepcopy(previous)
    observations = {'USDT': balance('30')}
    connector = SimpleNamespace(account_uid='account', trading_environment='demo', account_balance_observations=observations)
    snapshot = capture_reporting(core({'okx': connector}), previous)
    assert previous == before
    values = {row['currency']: row for row in snapshot['accounts'][0]['balances']}
    assert values['LIFE']['present_in_latest_snapshot'] is False
    assert values['USDT']['cash_balance'] == '30'
    assert 'currency' not in observations['USDT']
    observations['USDT']['cash_balance'] = Decimal('999')
    assert values['USDT']['cash_balance'] == '30'
    values['LIFE']['cash_balance'] = 'mutated'
    assert previous == before


def test_current_positions_and_retained_performance_are_both_detached():
    previous = prior()
    before = copy.deepcopy(previous)
    times = {'LIFE-USDT': 1001}
    raw = {'position': dict(observed_at=1001, source='okx_account_positions', metadata={'ids': ['one']})}
    position = SimpleNamespace(trading_pair='LIFE-USDT', position_side=SimpleNamespace(name='LONG'),
                               amount=Decimal('2'), entry_price=Decimal('.1'), unrealized_pnl=Decimal('.01'), leverage=2)
    connector = SimpleNamespace(account_uid='account', trading_environment='demo', account_balance_observations={},
                                position_snapshot_times=times, position_observations=raw, account_positions={'position': position})
    snapshot = capture_reporting(core({'okx_perpetual': connector}), previous)
    assert previous == before
    assert snapshot['positions']['okx_perpetual']['items'][0]['amount'] == '2'
    times['LIFE-USDT'] = 9999
    raw['position']['metadata']['ids'].append('two')
    assert snapshot['positions']['okx_perpetual']['pair_observations']['LIFE-USDT'] == 1001
    assert snapshot['positions']['okx_perpetual']['items'][0]['metadata']['ids'] == ['one']
    snapshot['performance']['old-controller']['report']['close_type_counts']['6'] = 999
    assert previous == before


def test_reporting_failure_after_marking_missing_assets_does_not_mutate_previous():
    previous = prior()
    previous_usdt = dict(currency='USDT', connector='okx', present_in_latest_snapshot=True, **balance('10', 1000))
    previous['accounts'][0]['balances'].append(previous_usdt)
    before = copy.deepcopy(previous)
    connector = SimpleNamespace(account_uid='account', trading_environment='demo',
                                account_balance_observations={'USDT': {'missing_timestamp': True}})
    with pytest.raises(KeyError):
        capture_reporting(core({'okx': connector}), previous)
    assert previous == before


@pytest.mark.parametrize('invalid', [float('nan'), float('inf'), -float('inf')])
def test_strict_json_boundary_still_rejects_nonfinite_connector_samples(invalid):
    previous = prior()
    before = copy.deepcopy(previous)
    observation = balance()
    observation['cash_balance'] = invalid
    connector = SimpleNamespace(account_uid='account', trading_environment='demo', account_balance_observations={'USDT': observation})
    with pytest.raises(ValueError):
        capture_reporting(core({'okx': connector}), previous)
    assert previous == before


def test_verified_identity_replacement_does_not_edit_retained_unverified_balances():
    previous = prior()
    previous['accounts'][0].update(account_id=None, identity_verified=False)
    previous['accounts'][0]['balances'].append(dict(currency='USDT', connector='okx_perpetual',
                                                    present_in_latest_snapshot=True, **balance('15', 1000)))
    before = copy.deepcopy(previous)
    connector = SimpleNamespace(account_uid='verified', trading_environment='demo',
                                account_balance_observations={'USDT': balance('30')})
    snapshot = capture_reporting(core({'okx': connector}), previous)
    accounts = {row['account_id']: row for row in snapshot['accounts']}
    assert previous == before
    assert accounts['verified']['identity_verified'] is True
    assert accounts['verified']['balances'][0]['cash_balance'] == '30'
    assert [row['connector'] for row in accounts[None]['balances']] == ['okx_perpetual']
    assert accounts[None]['identity_verified'] is False


@pytest.mark.parametrize('new_uid', ['other', 'account', None])
def test_missing_current_position_and_report_never_reactivate_history(new_uid):
    market = 'okx_perpetual'
    old = SimpleNamespace(account_uid='account', trading_environment='demo', position_snapshot_times={'BTC-USDT': 1001},
                          position_observations={'p': dict(observed_at=1001)}, account_positions={'p': SimpleNamespace(
                              trading_pair='BTC-USDT', position_side=SimpleNamespace(name='LONG'),
                              amount=2, entry_price=1, unrealized_pnl=0, leverage=1)})
    host = core({market: old})
    config = SimpleNamespace(connector_name=market, trading_pair='BTC-USDT')
    controller = SimpleNamespace(config=config, processed_data={'ready': True})
    report = SimpleNamespace(model_dump=lambda **kwargs: {'realized_pnl_quote': '1'})
    host.strategy = SimpleNamespace(controller_reports_timestamp=1001, controllers={'life': controller},
                                    controller_reports={'life': {'performance': report}})

    def stale_flags(snapshot):
        view = reporting_view(dict(database_now=1002, owner_uuid='owner', heartbeat_age_s=1,
                                   status=dict(running=True, reporting=snapshot)))
        position = view['positions'][0]
        return position['stale'], position['items'][0]['stale'], view['performance'][0]['stale']

    original = capture_reporting(host, None)
    host.connector_manager.connectors[market] = SimpleNamespace(account_uid=new_uid, trading_environment='demo')
    host.strategy.controller_reports = {}
    retained = capture_reporting(host, original)
    assert stale_flags(original) == (False, False, False)
    assert stale_flags(retained) == (True, True, True)
    assert stale_flags(capture_reporting(host, retained)) == (True, True, True)


@pytest.mark.parametrize('reverse', [True, False])
def test_shared_cash_tie_marks_only_conflicting_currency_stale(reverse):
    def connector(amount):
        return SimpleNamespace(account_uid='account', trading_environment='demo',
                               account_balance_observations={'USDT': balance(amount), 'BTC': balance('2')})

    pairs = [('okx', connector('100')), ('okx_perpetual', connector('1'))]
    snapshot = capture_reporting(core(dict(reversed(pairs) if reverse else pairs)), None)
    view = reporting_view(dict(database_now=1002, owner_uuid='owner', heartbeat_age_s=1,
                               status=dict(running=True, reporting=snapshot)))
    rows = {row['currency']: row for row in view['accounts'][0]['balances']}
    assert rows['USDT']['stale'] and not rows['USDT']['present_in_latest_snapshot']
    assert not rows['BTC']['stale']


def test_sparse_wallet_observations_still_detect_ties_without_exposing_internal_timestamps():
    def connector(amount):
        fields = dict(cash_balance=amount, observed_at=1001, undated_frame_ms=1000000)
        return SimpleNamespace(account_uid='account', trading_environment='demo',
                               account_balance_observations={'USDT': fields})

    host = core({'okx': connector('10'), 'okx_perpetual': connector('1')})
    snapshot = capture_reporting(host, None)
    row = account_view(snapshot)['account', 'demo']
    assert row['stale'] and 'undated_frame_ms' not in row
    host.connector_manager.connectors['okx'] = connector('1')
    assert not account_view(capture_reporting(host, snapshot))['account', 'demo']['stale']


@pytest.mark.parametrize('swap_stamp', [1000, 1100, None])
def test_reporting_and_admission_share_currency_evidence(swap_stamp):
    def wallet(amount, stamp, arrival):
        return SimpleNamespace(account_uid='account', trading_environment='demo',
                               balance_observation_times={'USDT': (stamp, stamp)},
                               account_balance_observations={'USDT': balance(amount, arrival)})

    host = core({'okx': wallet('1', 1100, 1000), 'okx_perpetual': wallet('100', swap_stamp, 1001)})
    report = capture_reporting(host, None)
    row = account_view(report)['account', 'demo']
    if swap_stamp == 1000:
        assert not row['stale'] and row['cash_balance'] == '1'
    else:
        assert row['stale'] and report['balance_conflict']


def test_same_uid_on_different_okx_sites_cannot_overwrite_a_current_wallet():
    connectors = {name: SimpleNamespace(account_uid='uid', trading_environment='demo',
                                        okx_environment=SimpleNamespace(site=site),
                                        account_balance_observations={'USDT': balance(amount, 1000)})
                  for name, site, amount in [('okx', 'www', '10'), ('okx_perpetual', 'my', '100')]}
    report = capture_reporting(core(connectors), None)
    assert report['balance_conflict']
    assert account_view(report)['uid', 'demo']['stale']
