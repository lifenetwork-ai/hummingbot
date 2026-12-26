import json
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from scripts import mm_load_faults, test_e2e_offline


def command_harness(status):
    receipt = dict(id='command-1', status=status, error='StrategyStartFailed', effective_version=1,
                   payload={'password': 'private-input'})

    def admin(port, path, data=None, key=None):
        if data is not None:
            return 202, {'id': receipt['id']}
        if path.startswith('/commands/'):
            return 200, receipt
        return 200, dict(phase='waiting_for_mm_readiness', error=None,
                         markets=[dict(market='spot', reason='stale_reference', private='private-input')])
    return SimpleNamespace(state=lambda: {'control_version': 0}, admin=admin)


def poll_once(check, **kwargs):
    if not check():
        raise AssertionError('Timed out: MM start actual command completion')


def test_position_preservation_compares_exposure_instead_of_market_valuation():
    original = dict(instId='LIFE-USDT-SWAP', posSide='long', pos='2', avgPx='.1',
                    lever='2', notionalUsd='.2', upl='0')
    marked = dict(original, notionalUsd='.16', upl='-.04')
    snapshot = test_e2e_offline.position_exposure([original])
    assert test_e2e_offline.position_exposure([marked]) == snapshot
    for field, value in [('pos', '1'), ('posSide', 'short'), ('avgPx', '.09'), ('lever', '3')]:
        assert test_e2e_offline.position_exposure([dict(marked, **{field: value})]) != snapshot
    assert test_e2e_offline.position_exposure([]) != snapshot


def test_cancel_upper_bound_uses_first_terminal_proof_not_later_duplicate_time():
    baseline = [dict(clOrdId='one', instId='LIFE-USDT'), dict(clOrdId='two', instId='LIFE-USDT-SWAP')]
    observed = [dict(row, state='canceled', cancel_terminal_ms=stamp, uTime='99000')
                for row, stamp in zip(baseline, [1100, 1200])]
    assert mm_load_faults.cancel_upper_bound(baseline, observed, 1000) == {'LIFE-USDT': 100, 'LIFE-USDT-SWAP': 200}
    assert mm_load_faults.cancel_upper_bound(baseline, observed, 1300) == {'LIFE-USDT': 0, 'LIFE-USDT-SWAP': 0}
    observed[0].pop('cancel_terminal_ms')
    with pytest.raises(AssertionError, match='terminal proof'):
        mm_load_faults.cancel_upper_bound(baseline, observed, 1000)


def test_docker_startup_probe_timeout_remains_unavailable_without_retrying_mutations(monkeypatch):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired('docker exec', 10)
    monkeypatch.setattr(test_e2e_offline, 'docker', timeout)
    assert test_e2e_offline.http('bot', '/startup') == (None, None)
    for path, payload in [('/control', {'fill': 'one'}), ('/startup', {'mutation': True}), ('/ledger', None)]:
        with pytest.raises(subprocess.TimeoutExpired):
            test_e2e_offline.http('bot', path, payload)


@pytest.mark.parametrize('status', ['failed', 'superseded'])
def test_command_terminal_failure_is_immediate_and_includes_receipt(monkeypatch, status):
    monkeypatch.setattr(test_e2e_offline, 'poll', poll_once)
    with pytest.raises(AssertionError, match=f'MM start {status}') as caught:
        test_e2e_offline.Harness.mm_command(command_harness(status), 8080, 'start')
    assert 'StrategyStartFailed' in str(caught.value)
    assert 'command-1' in str(caught.value)
    assert 'private-input' not in str(caught.value)


def test_command_timeout_retains_readiness_reason_without_dumping_payload(monkeypatch):
    monkeypatch.setattr(test_e2e_offline, 'poll', poll_once)
    with pytest.raises(AssertionError) as caught:
        test_e2e_offline.Harness.mm_command(command_harness('applying'), 8080, 'start')
    message = str(caught.value)
    assert 'command-1' in message and 'applying' in message
    assert 'waiting_for_mm_readiness' in message and 'stale_reference' in message
    assert 'private-input' not in message


@pytest.mark.parametrize('differences', [[], [{'kind': 'position_quantity'}]])
def test_life_reconciliation_rechecks_only_a_pure_snapshot_race(monkeypatch, differences):
    def receipt(identity, state, reasons, differences):
        return dict(id=identity, status='succeeded', report=dict(state=state, markets=[
            dict(market=market, state=state, reasons=reasons, differences=differences)
            for market in ('spot', 'perpetual')
        ]))

    first = receipt('first', 'incomplete', ['local_state_changed_during_check'], differences)
    second = receipt('second', 'matched', [], [])
    admin = MagicMock(side_effect=[
        (202, first), (200, {'check': first, 'report': first['report']}),
        (409, {'code': 'check_cooldown', 'retry_after_seconds': 27}),
        (202, second), (200, {'check': second, 'report': second['report']}), (200, second),
    ])
    harness = SimpleNamespace(admin=admin, metrics={})
    sleep = MagicMock()
    monkeypatch.setattr(test_e2e_offline.time, 'sleep', sleep)
    if differences:
        with pytest.raises(AssertionError, match='position_quantity'):
            test_e2e_offline.Harness.mm_reconciliation(harness, 'bot')
        assert admin.call_count == 2
        sleep.assert_not_called()
    else:
        test_e2e_offline.Harness.mm_reconciliation(harness, 'bot')
        sleep.assert_called_once_with(27)
        keys = [call.args[-1] for call in admin.call_args_list if call.args[1] == '/reconciliation/check']
        assert len(keys) == 3 and keys[0] != keys[1] == keys[2]
        assert admin.call_args_list[-1].args == ('bot', '/reconciliation/second')
        assert harness.metrics['reconciliation_attempts'] == 2


def test_life_unresolved_identity_still_fails_and_reports_local_evidence(monkeypatch):
    monkeypatch.setattr(test_e2e_offline, 'poll', lambda check, **kwargs: check())
    markets = [dict(market='spot', state='incomplete', reasons=['unresolved_local_order_identity'], differences=[]),
               dict(market='perpetual', state='matched', reasons=[], differences=[])]
    check = dict(id='first', status='succeeded', report=dict(state='incomplete', markets=markets))
    missing = dict(id='unresolved-spot', market='spot', side='BUY', exchange_order_id=None,
                   status='OrderFailure', creation_pending=False, failure_reason='prepared_no_transport', extra='private')
    known = dict(missing, id='known', exchange_order_id='123')
    admin = MagicMock(side_effect=[(202, check), (200, {'check': check}), (200, {'items': [known, missing]})])
    with pytest.raises(AssertionError, match='unresolved_local_order_identity') as failure:
        test_e2e_offline.Harness.mm_reconciliation(SimpleNamespace(admin=admin, metrics={}), 'bot')
    assert 'unresolved-spot' in str(failure.value) and 'prepared_no_transport' in str(failure.value)
    assert 'private' not in str(failure.value) and 'known' not in str(failure.value)
    assert [call.args[1] for call in admin.call_args_list] == ['/reconciliation/check', '/reconciliation', '/orders?limit=500']


def test_completed_fault_is_saved_when_a_later_window_fails(monkeypatch, tmp_path):
    from scripts.test_mm_load import save_fault_progress

    timer = SimpleNamespace(start=lambda: None, join=lambda **kwargs: None, is_alive=lambda: False)
    monkeypatch.setattr(mm_load_faults.threading, 'Timer', lambda *args: timer)
    harness = SimpleNamespace(ledger=lambda: {'fills': [{}]}, mm_command=lambda *args, **kwargs: None)
    run = MagicMock(side_effect=[dict(statuses={'200': 900}, errors=[]), RuntimeError('later fault failed')])
    evidence = {'windows': {'soak': {'violations': []}}}
    with pytest.raises(RuntimeError, match='later fault failed'):
        mm_load_faults.fault_windows(harness, 'bot', 8080, 'client', tmp_path, run, lambda *args: None,
                                     on_result=lambda name, data: save_fault_progress(tmp_path, evidence, name, data))
    persisted = json.loads((tmp_path / 'result.json').read_text())
    assert set(persisted['faults']) == {'feed'}
    assert persisted.get('passed') is not True
    assert persisted['windows']['soak']['violations'] == []
    case = json.loads((tmp_path / 'fault-feed.json').read_text())
    assert case['classification'] == 'injected_fault_excluded_from_healthy_latency'


def test_fault_gate_requires_physical_engine_exit_before_stopping_supervisor(monkeypatch):
    calls = []

    def docker(*args, **kwargs):
        calls.append(args)
        if args[0] == 'inspect':
            return SimpleNamespace(stdout=json.dumps([{'State': {'Status': 'running'}}]))
        if args[:2] == ('exec', 'bot'):
            return SimpleNamespace(returncode=0 if len(calls) == 1 else 1)
        return SimpleNamespace(stdout='', returncode=0)
    monkeypatch.setattr(test_e2e_offline, 'docker', docker)
    harness = SimpleNamespace(metrics={}, terminate=lambda name, **kwargs: calls.append(('terminate', name)))
    monkeypatch.setattr(test_e2e_offline, 'poll', poll_once)
    with pytest.raises(AssertionError):
        test_e2e_offline.Harness.wait_failed_engine(harness, 'bot', 42)
    assert ('terminate', 'bot') not in calls
    test_e2e_offline.Harness.wait_failed_engine(harness, 'bot', 42)
    assert calls[-1] == ('terminate', 'bot')
    assert harness.metrics['bot_failed_engine_reaped'] == 42


def test_expected_guard_wait_submits_idempotent_intent_without_waiting_for_running(monkeypatch):
    calls = []

    def admin(port, path, data=None, key=None):
        calls.append(data)
        return 202, dict(id='pending-start', status='accepted')

    poll = MagicMock(side_effect=AssertionError('Cannot complete before the test supplies qualified depth'))
    monkeypatch.setattr(test_e2e_offline, 'poll', poll)
    harness = SimpleNamespace(state=lambda: dict(control_version=2), admin=admin)
    receipt = test_e2e_offline.Harness.mm_command(harness, 'bot', 'start', wait=False,
                                                  market_mode='both', selection='fixed', profile_id='follow_token', duration_seconds=600)
    assert receipt['id'] == 'pending-start'
    assert len(calls) == 2 and calls[0] == calls[1] and 'wait' not in calls[0]
    poll.assert_not_called()


def test_cold_guard_proof_survives_late_observer_and_checks_every_new_order():
    event = dict(current=dict(guard_reason='guard_recovering'), diagnostics=dict(recovery_started_at=1000.123))
    first = dict(clOrdId='first', cTime='1003123')
    verify = test_e2e_offline.verify_cold_guard_delay
    verify([event], [first], 3)
    with pytest.raises(AssertionError):
        verify([], [first], 3)
    with pytest.raises(AssertionError):
        verify([event], [], 3)
    with pytest.raises(AssertionError):
        verify([event], [first, dict(clOrdId='early', cTime='1003122')], 3)
