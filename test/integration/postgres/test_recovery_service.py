"""Shipping API, supervisor and engine against disposable PG/local KMS/fake venue."""
import base64
import json
import time
from test.integration.postgres.test_managed_service import call
from test.integration.postgres.test_service import eventually, start_service, terminate, wait_for_startup

import pytest
from sqlalchemy import select, text, update

from hummingbot.core.halt_diagnostics import UNSENT_INTENT_HALT
from hummingbot.model.bot_state_store import BotStateStore
from hummingbot.model.order import Order
from hummingbot.model.runtime_journal import SubmissionAttempt


@pytest.mark.parametrize(
    'checkpoint_history,terminal_metadata,uncertain_count,pending_fills,sell_last,rollover_terminal,price_rejected,failed_start,'
    'lost_buy_receipt,transport_status',
    [
        (False, False, 0, False, False, False, False, False, False, False),
        (True, False, 0, False, False, False, False, False, False, False),
        (True, True, 0, False, False, False, False, False, False, False),
        pytest.param(True, 'prepared', 0, False, False, False, False, False, False, False,
                     id='unsent-intent-halt-with-canceled-orders'),
        (True, False, 1, False, False, False, False, False, False, False),
        (True, True, 0, True, False, False, False, False, False, False),
        pytest.param(True, 'recorded_cancel', 0, True, False, False, False, False, False, False,
                     id='recorded-cancellation-with-pending-fills'),
        (True, False, 2, False, False, False, False, False, False, False),
        (True, False, 1, False, True, False, False, False, False, False),
        (True, False, 2, False, True, False, False, False, False, False),
        pytest.param(True, False, 1, False, True, 'stopped', False, False, False, False, id='halted-spot-sell-rollover'),
        pytest.param(True, False, 2, False, True, 'stopped', False, False, False, False, id='halted-spot-sell-batch'),
        pytest.param(True, False, 1, False, True, 'expired', False, False, False, False, id='halted-expired-spot-sell'),
        pytest.param(True, False, 1, False, True, False, True, False, False, False, id='spot-sell-price-limit'),
        pytest.param(True, False, 1, False, True, False, True, True, False, False, id='halted-price-limit-after-failed-start'),
        pytest.param(True, False, 1, False, False, False, False, False, True, False, id='spot-buy-lost-receipt'),
        pytest.param(True, False, 1, False, False, False, False, False, False, 504, id='spot-buy-gateway-timeout'),
        pytest.param(True, False, 1, False, True, False, False, False, False, 504, id='spot-sell-gateway-timeout'),
        pytest.param(True, False, 1, True, True, False, False, False, False, 504, id='spot-sell-gateway-timeout-with-recovered-buy-fill'),
        pytest.param(True, False, 3, False, True, False, False, False, False, 403, id='spot-three-sells-http-403'),
        pytest.param(True, False, 1, False, False, False, False, False, False, 403, id='spot-buy-http-403'),
    ],
)
def test_supervised_review_confirm_retry_and_restart_stay_stopped(
        pg_engine, tmp_path, monkeypatch, checkpoint_history, terminal_metadata, uncertain_count, pending_fills, sell_last,
        rollover_terminal, price_rejected, failed_start, lost_buy_receipt, transport_status):
    uncertain = bool(uncertain_count)
    batch = uncertain_count > 1
    buy_without_response = lost_buy_receipt or (transport_status and not sell_last)
    deferred_fills = pending_fills and uncertain
    rollover_halt = bool(rollover_terminal)
    halted_batch = rollover_halt and batch
    all_sells = halted_batch or (batch and sell_last and bool(transport_status))
    halted_review = rollover_halt or failed_start
    prepared = terminal_metadata == 'prepared'
    terminal_count = (1 if pending_fills else 5) if terminal_metadata else 0
    native_orders, native_fills = {}, []
    monkeypatch.setenv('EXCHANGE_CREDENTIALS_SOURCE', 'postgres_kms')
    monkeypatch.setenv('KMS_PROVIDER', 'local')
    monkeypatch.setenv('KMS_LOCAL_SECRET_KEY', base64.b64encode(b'K' * 32).decode())
    monkeypatch.setenv('OKX_TRADING_ENV', 'demo')
    monkeypatch.setenv('OKX_SITE', 'www')
    monkeypatch.setenv('HBOT_OFFLINE_CREDENTIAL_ACCOUNT', 'offline-account')
    monkeypatch.setenv('HBOT_OFFLINE_RECOVERY_EMPTY', 'true')
    if terminal_metadata or uncertain:
        orders_path = tmp_path / 'native-terminal-orders.json'
        orders_path.write_text('{}')
        monkeypatch.setenv('HBOT_OFFLINE_RECOVERY_ORDERS', str(orders_path))
    if pending_fills or sell_last or buy_without_response:
        fills_path = tmp_path / 'native-fills.json'
        fills_path.write_text('[]')
        monkeypatch.setenv('HBOT_OFFLINE_RECOVERY_FILLS', str(fills_path))
    processes = []
    state = BotStateStore(pg_engine, 'hummingbot')
    try:
        process, port, log = start_service(tmp_path / 'recovery-first', admin_enabled=True)
        processes.append((process, log))
        wait_for_startup(process, port, log)
        eventually(lambda: state.read() and state.read()['owner_uuid'])
        code, saved = call(port, '/credentials/okx/okx', key='save', body=dict(expected_version=0,
                                                                               expected_control_version=0, credentials=dict(api_key='RECOVERY-CANARY-API', secret_key='RECOVERY-CANARY-SECRET',
                                                                                                                            passphrase='RECOVERY-CANARY-PASS')))
        assert code == 202, saved
        eventually(lambda: call(port, '/credentials/operations/' + saved['id'])[1].get('status') == 'succeeded')
        eventually(lambda: state.read()['acknowledged_version'] == 1)
        # Inject the incident latch on this disposable account; no runtime or
        # venue effects exist. Preserve all other checkpoint/credential fields.
        reason = UNSENT_INTENT_HALT if prepared else 'Strategy initialization/reconciliation failed; inspect sanitized logs.'
        with pg_engine.begin() as db:
            db.execute(text("UPDATE bot_state SET recovery_state=recovery_state || CAST(:incident AS jsonb)"),
                       {'incident': json.dumps(dict(halt=True, reason=reason))})
        if checkpoint_history:
            from test.integration.postgres.test_checkpoint_recovery import seed_checkpoint

            from hummingbot.model.recovery_store import RecoveryStore
            if uncertain:
                from test.integration.postgres.test_recovery_uncertain import seed_failed_replacement, seed_uncertain
                seeded = seed_uncertain(RecoveryStore(state), existing_binding=True, api_key='RECOVERY-CANARY-API',
                                        count=uncertain_count, sell_last=sell_last,
                                        lost_receipt=lost_buy_receipt or sell_last and (not batch or halted_batch),
                                        pending_fills=pending_fills, all_sells=all_sells)
                if pending_fills:
                    seeded, filled = seeded
                    identities = [seeded, *filled]
                    store = RecoveryStore(state)
                reviewed_ids = seeded if batch else [seeded]
                if failed_start:
                    seed_failed_replacement(RecoveryStore(state), seeded)
                elif price_rejected:
                    with pg_engine.begin() as db:
                        db.execute(update(SubmissionAttempt).where(SubmissionAttempt.order_id == seeded).values(
                            receipt=dict(http_status=200, code='1', order=dict(clOrdId=seeded, ordId='', sCode='51138'))))
                elif transport_status:
                    with pg_engine.begin() as db:
                        db.execute(update(SubmissionAttempt).where(SubmissionAttempt.order_id.in_(reviewed_ids)).values(
                            receipt=dict(http_status=transport_status, code='')))
                if pending_fills:
                    from test.integration.postgres.test_recovery_pending_fills import pending_native_fills
                    with pg_engine.connect() as db:
                        created = db.scalar(select(Order.creation_timestamp).where(Order.id == seeded))
                    snapshot = store.snapshot(uncertain_ids=(seeded,))
                    native_fills = pending_native_fills(snapshot, timestamp=created)
                    for item in snapshot['pending_fill_transfers']:
                        native_orders[item['id']] = dict(
                            clOrdId=item['id'], ordId=item['exchange_order_id'], instId=item['pair'], side='buy',
                            ordType='post_only', state='filled', tdMode='cash', sz='1', px='100', accFillSz='1')
                    fills_path.write_text(json.dumps(native_fills))
                    orders_path.write_text(json.dumps(native_orders))
                if rollover_halt:
                    if rollover_terminal == 'expired':
                        from test.integration.postgres.test_recovery_uncertain import expire_uncertain_session
                        expire_uncertain_session(RecoveryStore(state), seeded, remaining=10)
                    incident = dict(halt=True, halt_kind='manual', runtime_active=True, shutdown_incomplete=True,
                                    reason='Strategy initialization/reconciliation failed; inspect sanitized logs.',
                                    halt_diagnostic={'reason_code': 'exchange_reconciliation_incomplete'},
                                    automatic_recovery=dict(phase='bootstrapping_recovery' if halted_batch else 'settled_stopped',
                                                            reason_code='uncertain_effects_retained',
                                                            cold_recovery_supported=True, order_id=reviewed_ids[0]))
                    if halted_batch:
                        incident['automatic_recovery'].update(isolated=True, quarantined_orders=len(reviewed_ids))
                    with pg_engine.begin() as db:
                        db.execute(text('UPDATE bot_state SET recovery_state=recovery_state || CAST(:value AS jsonb)'),
                                   {'value': json.dumps(incident)})
            elif terminal_metadata:
                from test.integration.postgres.test_recovery_pending_fills import pending_native_fills, seed_pending
                from test.integration.postgres.test_recovery_terminal_metadata import (
                    record_uncertain_cancellation,
                    seed_terminal_work,
                )
                store = RecoveryStore(state)
                options = dict(existing_binding=True, api_key='RECOVERY-CANARY-API')
                identities = (seed_pending(store, **options) if pending_fills else seed_terminal_work(store, prepared=prepared, **options))
                if terminal_metadata == 'recorded_cancel':
                    record_uncertain_cancellation(store, identities[0], tracked=False)
                snapshot = store.snapshot()
                candidates = snapshot['terminal_orders']
                native_orders = {r['id']: dict(clOrdId=r['id'], ordId=r['exchange_order_id'],
                                               instId=r['pair'], side=r['side'].lower(), ordType='post_only', state='canceled', tdMode='cash',
                                               sz=r['amount'], px=r['price'], accFillSz='0', uTime=str(r['last_update_timestamp'] + 1))
                                 for r in candidates if r['exchange_order_id'] is not None}
                if pending_fills:
                    native_fills = pending_native_fills(snapshot, timestamp=candidates[0]['creation_timestamp'])
                    for item in snapshot['pending_fill_transfers']:
                        native_orders[item['id']] = dict(
                            clOrdId=item['id'], ordId=item['exchange_order_id'], instId=item['pair'], side='buy',
                            ordType='post_only', state='filled', tdMode='cash', sz='1', px='100', accFillSz='1')
                orders_path.write_text(json.dumps(native_orders))
            else:
                seed_checkpoint(RecoveryStore(state), fills=0, existing_binding=True)
        if pending_fills:
            # The recorder clock, bill timestamp and execution time need not agree.
            for index, native in enumerate(native_fills):
                native['ts'] = str(int(native['ts']) + 900)
                native['fillTime'] = str(int(native['ts']) - 100 - index)
            expected_stamp = max(int(native['fillTime']) for native in native_fills) / 1000
            fills_path.write_text(json.dumps(native_fills))
        stopped_version = 1
        if prepared:
            import asyncio
            from random import Random
            from test.hummingbot.client.config.test_mm_profiles import CATALOGUE

            from hummingbot.client.config.mm_profiles import MMProfilesConfig
            from hummingbot.core.mm_session import MMSession, MMSessionRequest
            from hummingbot.model.bot_state import BotState

            session = MMSession.create(asyncio.run(MMProfilesConfig.load(CATALOGUE)),
                                       MMSessionRequest(market_mode='spot', profile_id='follow_market', duration_seconds=600),
                                       rng=Random(1), session_id='old-session')
            configs = session.catalogue.controller_configs(session.profile_id, 'spot', None)
            anchors = {config.id: dict(life='0.1', sources={ref.pair: '100' for ref in config.references}) for config in configs}
            session.ready(now=time.time() - 5, anchors=anchors)
            with pg_engine.begin() as db:
                db.execute(update(BotState).where(BotState.bot_id == state.bot_id).values(
                    desired_state='running', mm_session=session.model_dump(mode='json')))
            code, stopped = call(port, '/commands', key='stop-unsent-halt',
                                 body=dict(action='stop', session_id=session.id, expected_version=stopped_version))
            assert code == 202, stopped
            stopped_version += 1
            eventually(lambda: state.read()['acknowledged_version'] == stopped_version
                       and state.read()['mm_session']['status'] == 'stopped')
        expected = {'expected_version': stopped_version}
        if uncertain:
            scope_key = 'uncertain_order_ids' if batch else 'uncertain_order_id'
            path = '/recovery?' + scope_key + '=' + ','.join(reversed(reviewed_ids))
            if halted_review:
                def observed_stopped_halt():
                    row = state.read()
                    status = row.get('status') or {}
                    observed = status.get('mm_session') or {}
                    session = row['mm_session']
                    return (status.get('phase') == 'halted' and status.get('running') is False
                            and observed.get('status') == (rollover_terminal or 'stopped')
                            and (observed.get('id'), observed.get('generation')) == (session['id'], session['generation']))

                eventually(observed_stopped_halt)
            assert call(port, '/recovery')[1]['check_available'] is halted_review
            assert call(port, path)[1]['check_available']
            if rollover_halt:
                import typer

                from hummingbot.cli import bot, strategy_configs
                from hummingbot.cli.commands.import_cmd import import_config
                from hummingbot.cli.output import ExitCode
                with monkeypatch.context() as cli:
                    cli.setattr(bot, 'postgres_mode', lambda: True)
                    cli.setattr(bot, 'state_store', lambda: state)
                    cli.setitem(strategy_configs.TYPE_DIRS, 'v2-script', tmp_path)
                    (tmp_path / 'other.yml').write_text('script_file_name: v2_with_controllers.py\n')
                    before = state.read()
                    with pytest.raises(typer.Exit) as rejected:
                        import_config('other.yml', False, True, False)
                    assert rejected.value.exit_code == ExitCode.CONFIG_ERROR
                    after = state.read()
                    for key in ('control_version', 'config_file_path', 'mm_session', 'desired_state'):
                        assert after[key] == before[key]
            if batch:
                assert not call(port, '/recovery?uncertain_order_id=' + reviewed_ids[0])[1]['check_available']
                status, _ = call(port, '/recovery/check', key='duplicate', body={
                    **expected, scope_key: [reviewed_ids[0]] * 2})
                assert status == 422
            expected[scope_key] = list(reversed(reviewed_ids)) if batch else reviewed_ids[0]
        else:
            eventually(lambda: call(port, '/status')[1].get('recovery', {}).get('halted'))
        code, check = call(port, '/recovery/check', key='check', body=expected)
        assert code == 202, check
        check = eventually(lambda: (item if (item := call(port, '/recovery/operations/' + check['id'])[1]).get('status') in ('succeeded', 'failed') else None))
        assert check['can_recover'], check
        if checkpoint_history:
            assert check['verification']['scope'] == 'verified_checkpoint'
            assert len(check['proposed_changes']) == int(pending_fills and not deferred_fills)
            assert len(check['proposed_order_changes']) == terminal_count
        if terminal_metadata == 'recorded_cancel':
            change, = check['proposed_order_changes']
            assert change['before'] == dict(status='OrderCancelled', attempt_state='uncertain', tracked=False)
        if pending_fills:
            assert len(check['verification']['pending_fill_ids']) == 2
            assert {item['id'] for item in check['verification']['pending_fill_orders']} == set(identities[1:])
            if deferred_fills:
                assert check['verification']['pending_fill_application'] == 'startup'
            else:
                assert check['proposed_changes'][0]['after']['amount'] == '1'
        assert bool(state.read()['recovery_state'].get('halt')) is (halted_review or not uncertain)
        if uncertain:
            preview = check['proposed_uncertain_orders'] if batch else [check['proposed_uncertain_order']]
            assert [item['id'] for item in preview] == reviewed_ids
            sell_count = uncertain_count if all_sells else int(sell_last)
            expected_statuses = ['PendingBuy'] * (uncertain_count - sell_count) + ['PendingSell'] * sell_count
            assert [item['before'] for item in preview] == expected_statuses
            assert [item['side'] for item in preview] == [value.removeprefix('Pending').upper() for value in expected_statuses]
            assert check['verification']['orders_checked'] == uncertain_count + 2 * int(pending_fills)
            assert call(port, path)[1]['reset_available']
            assert all(call(port, '/orders/' + identity)[1]['order']['creation_pending'] for identity in reviewed_ids)
            if sell_last and not halted_review:
                original = state.read()
                code, status = call(port, '/status')
                assert code == 200
                assert status['actions']['start']['reason_code'] == 'recovery_required'
                assert status['operator']['next_action'] == 'contact_support'
                code, rejected = call(port, '/commands', key='start-before-reset', body=dict(
                    action='start', expected_version=original['control_version'], market_mode='spot',
                    selection='fixed', profile_id='sideways', duration_seconds=60))
                assert code == 409 and rejected['code'] == 'recovery_required', rejected
                after = state.read()
                assert (after['control_version'], after['mm_session']) == (original['control_version'], original['mm_session'])
                assert call(port, path)[1]['reset_available']
        payload = dict(**expected, check_id=check['id'], confirmation_token='0' * 32)
        code, rejected = call(port, '/recovery/reset', key='tampered', body=payload)
        assert code == 409 and rejected['code'] == 'recovery_confirmation_invalid'
        payload['confirmation_token'] = check['confirmation_token']
        if terminal_metadata or uncertain:
            code, rejected = call(port, '/recovery/reset', key='missing-order-review', body=payload)
            assert code == 409 and rejected['code'] == 'recovery_order_review_required'
            payload['confirm_order_changes'] = True
        if uncertain:
            code, rejected = call(port, '/recovery/reset', key='different-order',
                                  body={**payload, scope_key: [reviewed_ids[0], 'different'] if batch else 'different'})
            assert code == 409
            assert rejected['code'] == ('recovery_stop_incomplete' if rollover_halt and not batch else 'recovery_state_changed')
            identity = reviewed_ids[-1]  # Finding one exchange record must block the entire batch.
            orders_path.write_text(json.dumps({**native_orders, identity: {'clOrdId': identity, 'ordId': '1', 'state': 'live'}}))
            code, late = call(port, '/recovery/reset', key='late-ack', body=payload)
            assert code == 202, late
            late = eventually(lambda: (item if (item := call(port, '/recovery/operations/' + late['id'])[1]).get('status') == 'failed' else None))
            assert late['blockers'][0]['code'] == 'recovery_uncertain_order_found'
            assert all(call(port, '/orders/' + identity)[1]['order']['creation_pending'] for identity in reviewed_ids)
            if halted_review:
                assert state.read()['recovery_state']['halt']
            orders_path.write_text(json.dumps(native_orders))
            if sell_last or buy_without_response:
                fill = dict(billId='1', tradeId='2', ordId='3', clOrdId=identity, instId='BTC-USDT',
                            side='sell' if sell_last else 'buy', ts=str(int(time.time() * 1000) - 1000))
                if buy_without_response:
                    fill.pop('clOrdId')  # The account scan must detect even unattributed fills.
                fills_path.write_text(json.dumps([fill, *native_fills]))
                code, late_fill = call(port, '/recovery/reset', key='late-fill', body=payload)
                assert code == 202, late_fill
                late_fill = eventually(lambda: (item if (item := call(port, '/recovery/operations/' + late_fill['id'])[1]).get('status') == 'failed' else None))
                assert late_fill['blockers'][0]['code'] == 'recovery_unrecorded_or_duplicate_venue_fill'
                assert all(call(port, '/orders/' + identity)[1]['order']['creation_pending'] for identity in reviewed_ids)
                fills_path.write_text(json.dumps(native_fills))
        if pending_fills:
            changed = identities[-1]
            orders_path.write_text(json.dumps({**native_orders, changed: {**native_orders[changed], 'state': 'live'}}))
            code, failed = call(port, '/recovery/reset', key='unproven-native-order', body=payload)
            assert code == 202, failed
            failed = eventually(lambda: (item if (item := call(port, '/recovery/operations/' + failed['id'])[1]).get('status') == 'failed' else None))
            assert failed['blockers'][0]['code'] == 'recovery_pending_fills_unproven'
            with pg_engine.connect() as db:
                assert db.scalar(text('SELECT count(*) FROM runtime_journal WHERE NOT applied')) == 2
                assert not db.scalar(text("SELECT payload -> 'spot_entry_fills' FROM runtime_checkpoints"))
                assert db.scalar(text("SELECT amount FROM positions WHERE id = 'spot'")) == 3
            assert bool(state.read()['recovery_state'].get('halt')) is (halted_review or not uncertain)
            orders_path.write_text(json.dumps(native_orders))
        code, reset = call(port, '/recovery/reset', key='reset', body=payload)
        assert code == 202, reset
        reset = eventually(lambda: (item if (item := call(port, '/recovery/operations/' + reset['id'])[1]).get('status') in ('succeeded', 'failed') else None))
        assert reset['stage'] == 'recovered', reset
        assert len(reset['repaired_orders']) == terminal_count
        if prepared:
            order = call(port, '/orders/' + identities[0])[1]['order']
            assert order['status'] == 'OrderFailure' and not order['creation_pending'] and order['exchange_order_id'] is None
            assert reset['repaired_orders'][0]['evidence'] == 'prepared_no_transport'
        if pending_fills:
            from test.integration.postgres.test_recovery_pending_fills import assert_pending_applied
            assert reset['repaired_positions'] == check['proposed_changes']
            assert reset['verification']['pending_fill_ids'] == check['verification']['pending_fill_ids']
            assert reset['verification']['pending_fill_orders'] == check['verification']['pending_fill_orders']
            if deferred_fills:
                assert reset['verification']['pending_fill_application'] == 'startup'
            else:
                assert_pending_applied(store, identities)
                audit_code, audit = call(port, '/audit?operation_id=' + reset['id'])
                assert audit_code == 200, audit
                fill_repairs = [item for item in audit['items'] if item['action'] == 'recovery_pending_fill_applied']
                assert {item['target_id'] for item in fill_repairs} == set(identities[1:])
                assert all(item['actor_role'] == 'admin' for item in fill_repairs)
        if uncertain:
            repaired = reset['repaired_uncertain_orders'] if batch else [reset['repaired_uncertain_order']]
            assert repaired == preview
            for identity in reviewed_ids:
                result = call(port, '/orders/' + identity)[1]['order']
                assert not result['creation_pending'] and result['status'] == 'OrderFailure'
                assert not result['exchange_order_id'] and result['recorded_filled_amount'] == '0'
            assert not call(port, path)[1]['check_available']
            if batch:
                payload[scope_key] = reviewed_ids
        replay_code, replay = call(port, '/recovery/reset', key='reset', body=payload)
        assert replay_code == 202 and replay['id'] == reset['id'], replay
        if uncertain:
            audit_code, audit = call(port, '/audit?operation_id=' + reset['id'])
            assert audit_code == 200, audit
            repairs = [event for event in audit['items'] if event['action'] == 'recovery_order_repaired']
            assert sorted(event['target_id'] for event in repairs) == reviewed_ids
            assert all(event['actor_role'] == 'admin' for event in repairs)
            if rollover_halt or lost_buy_receipt or transport_status:
                assert all(event['reason_code'] == 'operator_reviewed_transport_absence' for event in repairs)
            if rollover_halt:
                assert any(event['action'] == 'recovery_reset_completed'
                           and event['reason_code'] == 'exchange_reconciliation_incomplete' for event in audit['items'])
            if failed_start:
                assert repairs[0]['reason_code'] == 'operator_reviewed_price_rejection'
        eventually(lambda: state.read()['acknowledged_version'] == stopped_version + 1)
        assert state.read()['desired_state'] == 'stopped' and not state.read()['status']['running']
        assert not state.read()['recovery_state'].get('halt')
        terminate(process)
        process, port, log = start_service(tmp_path / 'recovery-restart', admin_enabled=True, auto_migrate=False)
        processes.append((process, log))
        wait_for_startup(process, port, log)
        eventually(lambda: state.read()['owner_uuid'] and state.read()['status'].get('phase') == 'stopped')
        assert state.read()['control_version'] == stopped_version + 1 and state.read()['desired_state'] == 'stopped'
        assert not state.read()['recovery_state'].get('halt') and not state.read()['status']['running']
        if buy_without_response or prepared:
            status_code, status = call(port, '/status')
            assert status_code == 200 and status['actions']['start']['allowed'], status
        if pending_fills:
            with pg_engine.connect() as db:
                assert db.scalar(text("SELECT payload -> 'spot_entry_fills' FROM runtime_checkpoints")) == {
                    'BTC-USDT': {'BUY': expected_stamp}}
            assert 'spot_entry_fills' not in reset['verification']
        if deferred_fills:
            status_code, status = call(port, '/status')
            assert status_code == 200 and status['actions']['start']['allowed'], status
            assert state.read()['recovery_state']['automatic_recovery']['phase'] == 'bootstrapping_recovery'
            with pg_engine.connect() as db:
                assert db.scalar(text('SELECT count(*) FROM runtime_journal WHERE NOT applied')) == 2
                assert db.scalar(text("SELECT amount FROM positions WHERE id = 'spot'")) == 3
        elif pending_fills:
            assert_pending_applied(store, identities)
    finally:
        for process, log in processes:
            terminate(process)
            log.seek(0)
            assert 'RECOVERY-CANARY' not in log.read()
            log.close()
