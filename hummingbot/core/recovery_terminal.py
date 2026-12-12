"""GET-only proofs for cancellation and for intents with no durable send."""
import asyncio

from hummingbot.connector.derivative.okx_perpetual import okx_perpetual_constants, okx_perpetual_web_utils
from hummingbot.connector.exchange.okx.okx_constants import OKX_ORDER_DETAILS_LIMIT_ID, OKX_ORDER_DETAILS_PATH
from hummingbot.core.recovery import RecoveryBlocked, decimal, gather_venue_proof_batches
from hummingbot.model.runtime_journal import credential_fingerprint

EMPTY_CANCEL_RETENTION_MS = 2 * 60 * 60 * 1000
NATIVE_CANCELLATION = 'native_canceled_zero_fill'
RECORDED_CANCELLATION = 'recorded_cancel_zero_fill'
PREPARED_NO_TRANSPORT = 'prepared_no_transport'


def change_for(candidate, timestamp, evidence=NATIVE_CANCELLATION):
    prepared = candidate.get('attempt_state') == 'prepared'
    return dict(id=candidate['id'], connector=candidate['connector'], pair=candidate['pair'],
                side=candidate['side'], position=candidate['position'], amount=candidate['amount'], price=candidate['price'],
                exchange_order_id=candidate['exchange_order_id'], terminal_timestamp=timestamp,
                before=dict(status=candidate['last_status'], attempt_state=candidate.get('attempt_state', 'acknowledged'),
                            tracked=candidate['market_state_id'] is not None),
                after=dict(status='OrderFailure' if prepared else 'OrderCancelled',
                           attempt_state='rejected' if prepared else 'terminal', tracked=False),
                evidence=evidence)


def expired_recorded_cancellation(snapshot, candidate):
    anchor = (snapshot.get('checkpoint') or {}).get('anchor') or {}
    since = anchor.get('verified_at_ms')
    now = int(snapshot['state']['database_now'].timestamp() * 1000)
    return (snapshot.get('mode') == 'verified_checkpoint' and type(since) is int
            and candidate.get('attempt_state') == 'uncertain' and candidate['last_status'] == 'OrderCancelled'
            and since < candidate['creation_timestamp'] <= candidate['last_update_timestamp'] <= now - EMPTY_CANCEL_RETENTION_MS)


def validate_changes(snapshot, changes):
    candidates = snapshot.get('terminal_orders', [])
    if not isinstance(changes, list) or len(changes) != len(candidates):
        raise RecoveryBlocked('recovery_terminal_order_unproven')
    if not candidates:
        return
    now = int(snapshot['state']['database_now'].timestamp() * 1000)
    for candidate, change in zip(candidates, changes):
        stamp = change.get('terminal_timestamp') if isinstance(change, dict) else None
        evidence = change.get('evidence') if isinstance(change, dict) else None
        if candidate.get('attempt_state') == 'prepared':
            if change != change_for(candidate, candidate['last_update_timestamp'], PREPARED_NO_TRANSPORT):
                raise RecoveryBlocked('recovery_terminal_order_unproven')
            continue
        if evidence == RECORDED_CANCELLATION:
            if (not expired_recorded_cancellation(snapshot, candidate) or stamp != candidate['last_update_timestamp']
                    or change != change_for(candidate, stamp, evidence)):
                raise RecoveryBlocked('recovery_terminal_order_unproven')
            continue
        earliest = (candidate['creation_timestamp'] if candidate['last_status'] == 'OrderCancelled'
                    else max(candidate['creation_timestamp'], candidate['last_update_timestamp']))
        if (type(stamp) is not int or not earliest <= stamp <= now
                or change != change_for(candidate, stamp)):
            raise RecoveryBlocked('recovery_terminal_order_unproven')


async def verify_terminal_orders(snapshot, readers, *, account_proof=None):
    candidates = snapshot.get('terminal_orders', [])

    async def check(candidate):
        name, pair = candidate['connector'], candidate['pair']
        reader = readers[name]
        if credential_fingerprint(reader.connector) != candidate['credential_fingerprint']:
            raise RecoveryBlocked('exchange_account_mismatch')
        limit = (OKX_ORDER_DETAILS_LIMIT_ID if name == 'okx' else
                 okx_perpetual_web_utils.get_rest_api_limit_id_for_endpoint(okx_perpetual_constants.GET, OKX_ORDER_DETAILS_PATH))

        async def get(path, params, limit_id, *, allow_missing=False):
            response = await asyncio.wait_for(
                reader._api_get(path_url=path, params=params, is_auth_required=True, return_err=True, limit_id=limit_id), 10)
            if isinstance(response, dict) and response.get('code') not in ('0', '51603'):
                raise RecoveryBlocked('recovery_exchange_unavailable')
            if allow_missing and isinstance(response, dict) and response.get('code') == '51603' and response.get('data') == []:
                return None
            if not isinstance(response, dict) or response.get('code') != '0' or not isinstance(response.get('data'), list):
                raise RecoveryBlocked('recovery_terminal_order_unproven')
            return response['data']

        symbol = pair + ('-SWAP' if name == 'okx_perpetual' else '')
        if candidate.get('attempt_state') == 'prepared':
            # The durable send marker is the primary proof. Also require the
            # stopped account reconciliation and an explicit native not-found.
            if (not account_proof or account_proof.get('verified') is not True
                    or account_proof.get('segmented') is not True or account_proof.get('scope') != 'verified_checkpoint'
                    or account_proof.get('pending_orders') != 0):
                raise RecoveryBlocked('recovery_terminal_order_unproven')
            rows = await get(OKX_ORDER_DETAILS_PATH, dict(instId=symbol, clOrdId=candidate['id']), limit, allow_missing=True)
            if rows is not None:
                raise RecoveryBlocked('recovery_terminal_order_unproven')
            return change_for(candidate, candidate['last_update_timestamp'], PREPARED_NO_TRANSPORT)

        async def status():
            rows = await get(OKX_ORDER_DETAILS_PATH,
                             dict(instId=symbol, clOrdId=candidate['id'], ordId=candidate['exchange_order_id']), limit,
                             allow_missing=True)
            if rows is None:
                # The account proof covers every fill since a reviewed point before this order existed.
                # The caller repeats its current open-order, position and fill-head checks after our reads.
                if (account_proof and account_proof.get('verified') is True and account_proof.get('segmented') is True
                        and account_proof.get('scope') == 'verified_checkpoint' and account_proof.get('pending_orders') == 0
                        and expired_recorded_cancellation(snapshot, candidate)):
                    return change_for(candidate, candidate['last_update_timestamp'], RECORDED_CANCELLATION)
                raise RecoveryBlocked('recovery_terminal_order_unproven')
            if len(rows) != 1:
                raise RecoveryBlocked('recovery_terminal_order_unproven')
            actual = rows[0]
            amount = decimal(actual.get('sz'))
            if name == 'okx_perpetual':
                amount = reader._format_size_to_amount(pair, amount)
            if (actual.get('clOrdId') != candidate['id'] or actual.get('ordId') != candidate['exchange_order_id']
                    or actual.get('instId') != symbol or actual.get('side') != candidate['side'].lower()
                    or actual.get('ordType') != 'post_only' or actual.get('state') != 'canceled'
                    or decimal(actual.get('accFillSz')) != 0 or amount != decimal(candidate['amount'])
                    or decimal(actual.get('px')) != decimal(candidate['price'])):
                raise RecoveryBlocked('recovery_terminal_order_unproven')
            if name == 'okx_perpetual':
                leg = 'long' if (candidate['side'] == 'BUY') == (candidate['position'] == 'OPEN') else 'short'
                if actual.get('posSide') != leg or actual.get('tdMode') != 'cross':
                    raise RecoveryBlocked('recovery_terminal_order_unproven')
            elif actual.get('tdMode') != 'cash':
                raise RecoveryBlocked('recovery_terminal_order_unproven')
            stamp = actual.get('uTime')
            if not isinstance(stamp, str) or not stamp.isdecimal():
                raise RecoveryBlocked('recovery_terminal_order_unproven')
            return change_for(candidate, int(stamp))

        first = await status()
        fills = await get('/api/v5/trade/fills', dict(instType='SPOT' if name == 'okx' else 'SWAP',
                                                      ordId=candidate['exchange_order_id'], limit='100'), '/api/v5/trade/fills')
        if fills or await status() != first:
            raise RecoveryBlocked('recovery_terminal_order_unproven')
        return first

    changes = await gather_venue_proof_batches(candidates, check, concurrency=4)
    validate_changes(snapshot, changes)
    return changes
