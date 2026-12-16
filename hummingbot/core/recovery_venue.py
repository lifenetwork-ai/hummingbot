"""Shared GET-only checks for stopped-account recovery."""
import asyncio

from hummingbot.connector.credential_adapters import OKXCredentialAdapter
from hummingbot.connector.okx_environment import OKXEnvironment
from hummingbot.connector.okx_order_status import valid_execution_price
from hummingbot.connector.okx_order_terms import hedge_leg, instrument_id
from hummingbot.connector.okx_position_evidence import validate_position_rows
from hummingbot.core.bot_ownership import BotOwnership
from hummingbot.core.recovery import RecoveryBlocked, decimal, gather_venue_proof_reads


def venue_id(raw, field):
    value = raw.get(field)
    if (type(value) not in (str, int) or not 1 <= len(str(value)) <= 64
            or not str(value).isascii() or not str(value).isdigit() or int(value) <= 0):
        raise RecoveryBlocked('recovery_exchange_scope_incomplete')
    return str(value)


def verify_fill_terms(name, raw, order, fill):
    """Check venue terms against the local order even if both fill ledgers agree."""
    symbol = instrument_id(fill['symbol'], name == 'okx_perpetual')
    if (raw.get('instId') != symbol or raw.get('side') != fill['trade_type'].lower()
            or raw.get('clOrdId') not in (None, '', order['id']) or order['creation_pending']):
        raise RecoveryBlocked('recovery_order_identity_unproven')
    if name == 'okx_perpetual':
        try:
            leg = hedge_leg(fill['trade_type'], fill['position'])
        except ValueError:
            raise RecoveryBlocked('recovery_position_scope_ambiguous') from None
        if raw.get('posSide') != leg:
            raise RecoveryBlocked('recovery_position_scope_ambiguous')
    price = decimal(raw['fillPx'])
    if order['order_type'] in ('LIMIT', 'LIMIT_MAKER'):
        if not valid_execution_price(fill['trade_type'], decimal(order['price']), price):
            raise RecoveryBlocked('recovery_fill_mismatch')
    elif order['order_type'] != 'MARKET' or price <= 0:
        raise RecoveryBlocked('recovery_fill_mismatch')


def active_bindings(snapshot, readers, *, required=(), missing='exchange_account_mismatch'):
    """Every active market must belong to the same account, site and trading environment."""
    environment = OKXEnvironment.load()
    rows = [row for row in snapshot['bindings'] if row['state'] == 'active']
    active = {row['connector']: row for row in rows}
    if (len(active) != len(rows) or len({row['account_id'] for row in rows}) > 1
            or any(row.get('exchange') != 'okx' or row['environment'] != environment.mode
                   or not row['account_id'].startswith(environment.site + ':') for row in rows)):
        raise RecoveryBlocked('exchange_account_mismatch')
    if (not active or not set(required) <= active.keys() or not active.keys() <= {'okx', 'okx_perpetual'}
            or not active.keys() <= readers.keys()):
        raise RecoveryBlocked(missing)
    return active


class VenueProof:
    """Keep the raw fill head for drift detection and the in-window head for scan coverage."""

    def __init__(self, readers, active, *, route, since, end, max_pages, anchors=None):
        self.readers, self.active = readers, active
        self.names = sorted(active)
        self.route, self.since, self.end = route, since, end
        self.max_pages, self.anchors = max_pages, anchors or {}

    async def get(self, name, path, params=None):
        # Use the registered account bucket for native readers. RecoveryReader
        # applies the shared, endpoint-specific throttle for fill history.
        limit_id = ('' if name == 'okx' else 'GET-') + '/api/v5/account/config'
        result = await asyncio.wait_for(self.readers[name]._api_get(
            path_url=path, params=params or {}, is_auth_required=True, return_err=True, limit_id=limit_id), 10)
        if not isinstance(result, dict) or str(result.get('code')) != '0' or not isinstance(result.get('data'), list):
            raise RecoveryBlocked('recovery_exchange_unavailable')
        return result['data']

    async def _each(self, read):
        return await gather_venue_proof_reads(*(read(name) for name in self.names))

    async def verify_accounts(self):
        async def verify(name):
            account = await self.get(name, '/api/v5/account/config')
            if len(account) != 1 or str(account[0].get('uid')) != self.active[name]['account_id'].split(':', 1)[-1]:
                raise RecoveryBlocked('exchange_account_mismatch')
            if name == 'okx_perpetual':
                if account[0].get('posMode') != 'long_short_mode' or account[0].get('acctLv') not in ('2', '3'):
                    raise RecoveryBlocked('unsupported_cleanup_mode')
                await self.readers[name]._initialize_trading_pair_symbol_map()

        await self._each(verify)

    async def open_orders(self, blocker='recovery_open_orders_present'):
        async def require_empty(name):
            if await BotOwnership._open_orders(self.readers[name], max_pages=self.max_pages):
                raise RecoveryBlocked(blocker)

        await self._each(require_empty)

    async def exposure(self, positions):
        if 'okx_perpetual' in self.active:
            if await OKXCredentialAdapter().cleanup_positions(self.readers['okx_perpetual']) != positions:
                raise RecoveryBlocked('recovery_position_mismatch')
        else:
            rows = await self.get('okx', '/api/v5/account/positions', {'instType': 'SWAP'})
            try:
                validate_position_rows(rows)
            except ValueError:
                raise RecoveryBlocked('recovery_position_mismatch') from None
            if any(decimal(row['pos']) for row in rows):
                raise RecoveryBlocked('recovery_position_mismatch')

    async def _head(self, name):
        # Do not bound by the scan end. A later fill invalidates the snapshot.
        page = await self.get(name, self.route, {'instType': 'SPOT' if name == 'okx' else 'SWAP', 'limit': '1'})
        if len(page) > 1:
            raise RecoveryBlocked('recovery_exchange_scope_incomplete')
        if not page:
            return None, None
        stamp = int(page[0]['ts'])
        if stamp > self.end:
            raise RecoveryBlocked('recovery_exchange_changed')
        identity = venue_id(page[0], 'billId')
        before_window = self.anchors.get(name) is None and stamp < self.since
        return identity, None if before_window else identity

    async def heads(self, scanned=None):
        observed = dict(zip(self.names, await self._each(self._head)))
        if scanned is not None and scanned != {name: pair[1] for name, pair in observed.items()}:
            raise RecoveryBlocked('recovery_exchange_changed')
        return {name: pair[0] for name, pair in observed.items()}

    async def verify_boundary(self, positions, scanned, *, raw_heads=None, blocker='recovery_exchange_changed'):
        await gather_venue_proof_reads(self.open_orders(blocker), self.exposure(positions))
        # A Spot fill during either GET can leave no open order or SWAP position.
        current = await self.heads(scanned)
        if raw_heads is not None and current != raw_heads:
            raise RecoveryBlocked('recovery_exchange_changed')
