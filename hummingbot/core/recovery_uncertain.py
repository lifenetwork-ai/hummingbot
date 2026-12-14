"""GET-only checks for an expired request, independent of the fill proof."""
import asyncio
from collections import defaultdict

from hummingbot.connector.exchange.okx.okx_constants import (
    OKX_ORDER_DETAILS_LIMIT_ID,
    OKX_ORDER_DETAILS_PATH,
    OKX_ORDER_HISTORY_PATH,
)
from hummingbot.core.automatic_recovery import MAX_RECOVERY_WORKERS
from hummingbot.core.recovery import RecoveryBlocked, gather_venue_proof_batches
from hummingbot.core.recovery_venue import venue_id
from hummingbot.model.recovery_uncertain import SETTLEMENT_GRACE_MS, change_for
from hummingbot.model.runtime_journal import credential_fingerprint

PAGE_SIZE = 100
MAX_PAGES = 20


async def verify_uncertain_order(candidate, readers):
    return (await verify_uncertain_orders([candidate], readers))[0]


async def verify_uncertain_orders(candidates, readers):
    if not candidates:
        return []
    reader = readers['okx']
    credential = credential_fingerprint(reader.connector)
    if any(credential != item['credential_fingerprint'] for item in candidates):
        raise RecoveryBlocked('exchange_account_mismatch')

    async def get(route, params):
        try:
            result = await asyncio.wait_for(reader._api_get(
                path_url=route, params=params, is_auth_required=True, return_err=True,
                limit_id=OKX_ORDER_DETAILS_LIMIT_ID if route == OKX_ORDER_DETAILS_PATH else route), 10)
        except OSError as error:
            raise RecoveryBlocked('recovery_exchange_unavailable') from error
        if not isinstance(result, dict) or not isinstance(result.get('data'), list):
            raise RecoveryBlocked('recovery_exchange_unavailable')
        return result

    async def require_missing(item):
        result = await get(OKX_ORDER_DETAILS_PATH, {'instId': item['pair'], 'clOrdId': item['id']})
        if result.get('code') == '51603' and not result['data']:
            return
        if result.get('code') == '0':
            raise RecoveryBlocked('recovery_uncertain_order_found')
        raise RecoveryBlocked('recovery_exchange_unavailable')

    # Every order's two detail reads must bracket the entire shared history scan.
    # Rebuild the evidence on each review, including the final Reset.
    await gather_venue_proof_batches(candidates, require_missing, concurrency=MAX_RECOVERY_WORKERS)
    windows = defaultdict(set)
    for candidate in candidates:
        start = max(0, candidate['created_ms'] - SETTLEMENT_GRACE_MS)
        end = candidate['deadline_ms'] + SETTLEMENT_GRACE_MS
        windows[candidate['pair'], start, end].add(candidate['id'])

    async def check_window(window):
        pair, start, end = window
        await _verify_history(get, pair, start, end, windows[window])

    await gather_venue_proof_batches(list(windows), check_window, concurrency=MAX_RECOVERY_WORKERS)
    await gather_venue_proof_batches(candidates, require_missing, concurrency=MAX_RECOVERY_WORKERS)
    return [change_for(item) for item in candidates]


async def _verify_history(get, pair, start, end, identities):
    params = dict(instType='SPOT', instId=pair, begin=str(start), end=str(end), limit=str(PAGE_SIZE))
    seen = set()
    for _ in range(MAX_PAGES):
        result = await get(OKX_ORDER_HISTORY_PATH, params)
        if result.get('code') != '0':
            raise RecoveryBlocked('recovery_exchange_unavailable')
        page = result['data']
        if len(page) > PAGE_SIZE:
            raise RecoveryBlocked('recovery_exchange_scope_incomplete')
        for row in page:
            if not isinstance(row, dict) or row.get('instId') != pair:
                raise RecoveryBlocked('recovery_exchange_scope_incomplete')
            client_id = row.get('clOrdId')
            if client_id is not None and not isinstance(client_id, str):
                raise RecoveryBlocked('recovery_exchange_scope_incomplete')
            if client_id in identities:
                raise RecoveryBlocked('recovery_uncertain_order_found')
            order_id = venue_id(row, 'ordId')
            stamp = row.get('cTime')
            if order_id in seen or not isinstance(stamp, str) or not stamp.isdecimal() or not start <= int(stamp) <= end:
                raise RecoveryBlocked('recovery_exchange_scope_incomplete')
            seen.add(order_id)
        if len(page) < PAGE_SIZE:
            return
        params['after'] = order_id
    raise RecoveryBlocked('recovery_exchange_scope_incomplete')
