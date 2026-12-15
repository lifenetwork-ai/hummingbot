"""Narrow GET-only proof for canceled orders omitted by native cold restore."""
import asyncio
import json
import logging
import time
from decimal import Decimal

from sqlalchemy import select

from hummingbot.client.config.mm_profiles import MAX_MM_QUOTE_LEVELS_PER_SIDE
from hummingbot.connector.exchange.okx.okx_constants import OKX_ORDER_DETAILS_LIMIT_ID, OKX_ORDER_DETAILS_PATH
from hummingbot.connector.okx_order_status import (
    OKX_RATE_LIMIT_CODE,
    OKXRateLimitError,
    matches_order_creation_time,
    matches_order_market,
    matches_tracked_order,
    order_status_data,
)
from hummingbot.connector.okx_order_terms import ORDER_TYPE_MAP, OrderTerms, hedge_leg, instrument_id
from hummingbot.core.data_type.common import OrderType
from hummingbot.core.okx_fill_proof import matches_empty_cancellation
from hummingbot.core.order_submission_guard import SUPPORTED_CONNECTORS, SubmissionBlocked
from hummingbot.core.recovery import gather_venue_proof_reads
from hummingbot.model.order import Order
from hummingbot.model.order_status import OrderStatus
from hummingbot.model.trade_fill import TradeFill

# The open-order view is account-wide. Allow both sides of a full ladder on
# every supported connector, including a profile handoff with both markets.
MAX_CANCEL_VISIBILITY_ORDERS = 2 * MAX_MM_QUOTE_LEVELS_PER_SIDE * len(SUPPORTED_CONNECTORS)
MAX_CANCEL_VISIBILITY_EVIDENCE_ORDERS = 10
CANCEL_VISIBILITY_PROOF_WORKERS = 3
CANCEL_VISIBILITY_READS = 5
MANAGED_CANCEL_VISIBILITY_READS = 30
CANCEL_VISIBILITY_INTERVAL = 1.0


class UntrackedOpenOrders(SubmissionBlocked):
    def __init__(self, evidence):
        self.evidence = evidence
        super().__init__('The exchange account has untracked open orders.')


def _canceled_without_local_fills(owner, manager, items):
    """A database history row is evidence, never permission to ignore an order."""
    ids = [item.get('clOrdId') for item in items]
    if not ids or len(ids) > MAX_CANCEL_VISIBILITY_ORDERS or any(not isinstance(x, str) or not x for x in ids):
        return None
    if len(set(ids)) != len(ids):
        return None
    statuses = select(OrderStatus.id).where(OrderStatus.order_id == Order.id)
    buy = statuses.where(OrderStatus.status.in_(('PendingBuy', 'BuyOrderCreated'))).exists()
    sell = statuses.where(OrderStatus.status.in_(('PendingSell', 'SellOrderCreated'))).exists()
    fills = select(TradeFill.order_id).where(TradeFill.order_id == Order.id).exists()
    result = {}
    with manager.get_new_session() as session:
        for row, has_buy, has_sell, has_fills in session.execute(select(Order, buy, sell, fills).where(Order.id.in_(ids))):
            if (row.config_file_path != owner.config_file_path or row.market not in ('okx', 'okx_perpetual') or row.creation_pending
                    or row.last_status != 'OrderCancelled' or not row.exchange_order_id
                    or row.order_type not in ('LIMIT', 'LIMIT_MAKER') or has_fills or has_buy == has_sell):
                return None
            if any(not value.is_finite() or value <= 0 for value in (Decimal(row.amount), Decimal(row.price))):
                return None
            side = 'BUY' if has_buy else 'SELL'
            leg = None
            # Legacy cancellations may predate position tracking. Never discard a known effect.
            if row.market == 'okx_perpetual' and row.position not in (None, 'NIL'):
                try:
                    leg = hedge_leg(side, row.position)
                except ValueError:
                    return None
            result[row.id] = dict(id=row.id, exchange_id=row.exchange_order_id, market=row.market, leg=leg,
                                  symbol=row.symbol, instrument=instrument_id(row.symbol, row.market == 'okx_perpetual'),
                                  side=side.lower(), amount=Decimal(row.amount),
                                  price=Decimal(row.price), order_type=row.order_type)
    if set(result) != set(ids):
        return None
    for item in items:
        local = result[item['clOrdId']]
        if (item.get('ordId') != local['exchange_id'] or item.get('instId') != local['instrument']
                or local['leg'] is not None and 'posSide' in item and item['posSide'] != local['leg']):
            return None
    return result


async def _venue_canceled_without_fills(owner, connector, proof, read):
    # Query using the SAME authenticated client that listed the pending orders.
    # Its account-wide list can include the other instrument type.
    if connector.name == 'okx':
        status_limit = OKX_ORDER_DETAILS_LIMIT_ID
    else:
        from hummingbot.connector.derivative.okx_perpetual.okx_perpetual_web_utils import (
            get_rest_api_limit_id_for_endpoint,
        )
        status_limit = get_rest_api_limit_id_for_endpoint('GET', OKX_ORDER_DETAILS_PATH)

    perpetual = owner.connectors.get('okx_perpetual')
    swaps = {local['instrument'] for local in proof.values() if local['market'] == 'okx_perpetual'}
    # A Spot-only successor can still see the previous SWAP orders on its account.
    # Use the Spot client's validated instrument metadata without starting a trading connector.
    sizes = await read(connector._swap_contract_sizes, swaps) if swaps and perpetual is None else {}

    async def status(params):
        return order_status_data(await connector._api_get(
            path_url=OKX_ORDER_DETAILS_PATH, params=params, is_auth_required=True, limit_id=status_limit))

    async def fills(params):
        response = await connector._api_get(path_url='/api/v5/trade/fills', params=params, is_auth_required=True)
        if isinstance(response, dict) and str(response.get('code')) == OKX_RATE_LIMIT_CODE:
            raise OKXRateLimitError('OKX rate limited the startup cancellation fill proof.')
        return response

    async def verify(local):
        actual = await read(status, dict(instId=local['instrument'], clOrdId=local['id'], ordId=local['exchange_id']))
        size = Decimal(str(actual.get('sz')))
        if local['market'] == 'okx_perpetual':
            size = (perpetual._format_size_to_amount(local['symbol'], size) if perpetual is not None
                    else size * sizes[local['instrument']])
        terms = OrderTerms(local['id'], local['instrument'], local['side'], ORDER_TYPE_MAP[OrderType[local['order_type']]],
                           local['amount'], local['price'], local['market'] == 'okx_perpetual', local['leg'])
        if not matches_empty_cancellation(actual, terms, exchange_id=local['exchange_id'], working_amount=size,
                                          require_mode=False):
            return False
        # Empty cumulative size alone is not sufficient if fill and status views
        # disagree. Any fill or invalid response requires recovery.
        response = await read(fills, {
            'instType': 'SWAP' if local['market'] == 'okx_perpetual' else 'SPOT',
            'instId': local['instrument'], 'ordId': local['exchange_id'], 'limit': '100'})
        return isinstance(response, dict) and str(response.get('code')) == '0' and response.get('data') == []

    orders = tuple(proof.values())
    for offset in range(0, len(orders), CANCEL_VISIBILITY_PROOF_WORKERS):
        await owner._read_owner_async(identity_only=True)
        batch = orders[offset:offset + CANCEL_VISIBILITY_PROOF_WORKERS]
        if not all(await gather_venue_proof_reads(*(verify(local) for local in batch))):
            return False
    await owner._read_owner_async(identity_only=True)
    return True


async def reconcile_open_order_visibility(owner, manager, connector, open_orders, known, *, read, read_storage, managed=False) -> bool:
    """Never restore/cancel/resubmit an untracked identity or clear a prior HALT.

    Only locally acknowledged zero-fill cancellations get a bounded visibility wait;
    both their status and fill views must agree before AND after they disappear.
    Return whether that visibility wait occurred.
    """
    def unknown_orders(items):
        unknown = []
        for item in items:
            tracked = known.get(item.get('clOrdId'))
            if tracked is not None:
                market, order = tracked
                suffix = '-SWAP' if market.name == 'okx_perpetual' else ''
                if (matches_tracked_order(item, order) and matches_order_creation_time(item, order)
                        and matches_order_market(item, order, instrument_suffix=suffix,
                                                 position_mode=getattr(market, 'order_position_mode', None))):
                    continue
            unknown.append(item)
        return unknown

    unknown = unknown_orders(open_orders)
    if not unknown:
        return False
    original = unknown

    def observation(code):
        # Bounded identifiers only: no raw response, key, account payload or
        # arbitrary exception message. JSON encoding keeps log lines intact.
        return {
            'observed_at': time.time(), 'connector': connector.name, 'config_file_path': owner.config_file_path,
            'control_version': owner.version, 'owner_generation': owner.generation, 'reason_code': code,
            'untracked_count': len(unknown), 'orders': [{
                key: str(item.get(source, ''))[:128]
                for key, source in (('client_order_id', 'clOrdId'), ('exchange_order_id', 'ordId'),
                                    ('instrument', 'instId'))} for item in unknown[:MAX_CANCEL_VISIBILITY_EVIDENCE_ORDERS]],
        }

    def reject(code):
        evidence = observation(code)
        logging.getLogger(__name__).error('Startup untracked-order evidence=%s', json.dumps(evidence, sort_keys=True))
        raise UntrackedOpenOrders(evidence)

    logging.getLogger(__name__).warning('Startup untracked-order observation=%s',
                                        json.dumps(observation('untracked_order_observed'), sort_keys=True))
    if len(unknown) > MAX_CANCEL_VISIBILITY_ORDERS:
        reject('untracked_order_scope_limit')

    async def read_local(items):
        return await read_storage(_canceled_without_local_fills, owner, manager, items)

    try:
        proof = await read_local(unknown)
        if proof is None:
            reject('untracked_order_identity_unproven')
        if not await _venue_canceled_without_fills(owner, connector, proof, read):
            reject('untracked_order_terminal_proof_mismatch')
        reads = MANAGED_CANCEL_VISIBILITY_READS if managed else CANCEL_VISIBILITY_READS
        for attempt in range(reads):
            await owner._read_owner_async(identity_only=True)
            await asyncio.sleep(CANCEL_VISIBILITY_INTERVAL)
            open_orders = await read(owner._open_orders, connector)
            unknown = unknown_orders(open_orders)
            if not unknown:
                if (await read_local(original) != proof
                        or not await _venue_canceled_without_fills(owner, connector, proof, read)):
                    unknown = original
                    reject('untracked_order_terminal_proof_changed')
                logging.getLogger(__name__).warning('Startup canceled-order visibility resolved; verified=%s reads=%s',
                                                    len(proof), attempt + 1)
                return True
            # A new or conflicting identity never inherits the earlier proof.
            current = await read_local(unknown)
            if current != {item['clOrdId']: proof.get(item['clOrdId']) for item in unknown}:
                reject('untracked_order_identity_changed')
            if managed and attempt + 1 == CANCEL_VISIBILITY_READS:
                logging.getLogger(__name__).warning(
                    'Startup waiting for OKX pending-order visibility; verified_canceled=%s still_listed=%s',
                    len(proof), len(unknown),
                    extra={'event': 'startup_cancel_visibility_wait', 'reason_code': 'venue_pending_view_delayed'})
        reject('untracked_order_visibility_unconfirmed')
    except UntrackedOpenOrders:
        raise
    except Exception:
        if owner.lost:
            raise
        unknown = unknown or original
        reject('untracked_order_read_unavailable')
