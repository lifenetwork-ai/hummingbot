"""Positive terminal order proof for a committed but unapplied fill tail."""
import asyncio

from hummingbot.connector.exchange.okx.okx_constants import OKX_ORDER_DETAILS_LIMIT_ID, OKX_ORDER_DETAILS_PATH
from hummingbot.connector.okx_order_status import OKXOrderNotFoundError, order_status_data
from hummingbot.core.automatic_recovery import MAX_RECOVERY_WORKERS, decode_order_evidence, read_terminal_order_history
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
from hummingbot.core.order_submission_guard import SubmissionBlocked
from hummingbot.core.recovery import RecoveryBlocked, gather_venue_proof_batches
from hummingbot.model.runtime_journal import credential_fingerprint


def fill_ids(snapshot):
    return sorted(fill['journal_id'] for item in snapshot.get('pending_fill_transfers', []) for fill in item['fills'])


def pending_fill_bootstrap_status():
    return dict(phase='bootstrapping_recovery', reason_code='verified_fill_projection_pending',
                operator_required=False, cold_recovery_supported=True)


async def verify_pending_fills(snapshot, readers):
    items = snapshot.get('pending_fill_transfers', [])
    if not items:
        return []
    reader = readers['okx']
    credential = credential_fingerprint(reader.connector)
    if any(credential != item['credential_fingerprint'] for item in items):
        raise RecoveryBlocked('exchange_account_mismatch')

    async def verify(item):
        order = InFlightOrder.from_json(item['executor']['custom_info']['held_position_orders'][0])
        response = await asyncio.wait_for(reader._api_get(
            path_url=OKX_ORDER_DETAILS_PATH,
            params=dict(instId=item['pair'], clOrdId=item['id'], ordId=order.exchange_order_id),
            is_auth_required=True, return_err=True, limit_id=OKX_ORDER_DETAILS_LIMIT_ID), 10)
        if isinstance(response, dict) and response.get('code') not in ('0', '51603'):
            raise RecoveryBlocked('recovery_exchange_unavailable')
        try:
            try:
                actual = order_status_data(response, order)
            except OKXOrderNotFoundError:
                actual = await read_terminal_order_history(reader, order)
            except IOError:
                raise RecoveryBlocked('recovery_pending_fills_unproven') from None
            state, filled = decode_order_evidence(reader.connector, order, actual)
        except (OKXOrderNotFoundError, SubmissionBlocked, ValueError, TypeError, KeyError, ArithmeticError):
            raise RecoveryBlocked('recovery_pending_fills_unproven') from None
        except IOError as error:
            raise RecoveryBlocked('recovery_exchange_unavailable') from error
        if state != OrderState.FILLED or filled != order.executed_amount_base or actual.get('tdMode') != 'cash':
            raise RecoveryBlocked('recovery_pending_fills_unproven')

    await gather_venue_proof_batches(items, verify, concurrency=MAX_RECOVERY_WORKERS)
    return fill_ids(snapshot)
