"""Retain OKX account fields already fetched by the connector's normal loop.

Engine balances may represent equity. Keep exchange cash fields for reporting
without changing the connector's trading balance semantics or valuing positions.
"""
import asyncio
import time
from decimal import Decimal, InvalidOperation


def account_identity(connectors):
    """Read the already-observed common OKX account; never make another request."""
    identities = {(getattr(connector, 'account_uid', None), getattr(connector, 'trading_environment', None))
                  for name, connector in connectors.items() if name in ('okx', 'okx_perpetual')}
    if not identities or any(not isinstance(uid, str) or not uid or environment not in ('live', 'demo')
                             for uid, environment in identities):
        raise ValueError('identity_unavailable')
    if len(identities) != 1:
        raise ValueError('binding_mismatch')
    uid, environment = identities.pop()
    return dict(account_id=uid, environment=environment)


async def observe_account_identity(connector):
    """One authenticated read per connector, retried conservatively on failure."""
    if getattr(connector, "account_uid", None) or time.time() < getattr(connector, "_account_identity_retry_at", 0):
        return
    connector._account_identity_retry_at = time.time() + 60
    try:
        response = await connector._api_get(path_url="/api/v5/account/config", is_auth_required=True)
        if str(response.get("code")) == "0" and response.get("data") and response["data"][0].get("uid"):
            connector.account_uid = str(response["data"][0]["uid"])
    except Exception:
        # Identity is reporting metadata, never a reason to invent an account
        # or discard a successfully fetched balance snapshot.
        pass


def optional_decimal(value):
    if value is None or value == "":
        return None
    try:
        amount = Decimal(str(value))
        return amount if amount.is_finite() else None
    except InvalidOperation:
        return None


def balance_update_ms(details):
    value = str(details.get('uTime', ''))
    if value.isascii() and value.isdigit():
        return int(value) or None
    return None


async def refresh_account_balances(connector, request):
    """Merge a full REST response with any private updates received during the read."""
    requested_ms = time.time_ns() // 1_000_000
    observations = connector.account_balance_observations
    before = {asset: observations.get(asset) for asset in observations.keys() | connector._account_balances.keys()
              | connector._account_available_balances.keys()}
    equity_version = connector._account_equity_version
    response = await request
    if response['code'] != '0':
        raise IOError(response['msg'])
    account = response['data'][0]
    snapshot_ms = balance_update_ms(account)
    if snapshot_ms is None or snapshot_ms >= connector._account_update_ms:
        _merge_balance_snapshot(connector, account['details'], before, requested_ms, snapshot_ms)
    if connector._trading_required:
        await observe_account_identity(connector)
    if connector._account_equity_version == equity_version:
        record_account_equity(connector, account)


def _merge_balance_snapshot(connector, details, before, requested_ms, snapshot_ms):
    observations = connector.account_balance_observations
    present = set()
    for detail in details:
        asset = detail['ccy']
        present.add(asset)
        if observations.get(asset) is not before.get(asset):
            native_ms = balance_update_ms(detail)
            current_ms, confirmed_ms = connector.balance_observation_times[asset]
            if native_ms is None or current_ms is None or confirmed_ms is None or native_ms <= current_ms:
                continue
        connector._update_balance_from_details(detail, requested_ms=requested_ms)
    for asset in before.keys() - present:
        asset_ms, _ = connector.balance_observation_times.get(asset, (None, None))
        if observations.get(asset) is before[asset] and (snapshot_ms is None or asset_ms is None or asset_ms <= snapshot_ms):
            connector._account_balances.pop(asset, None)
            connector._account_available_balances.pop(asset, None)
            observations.pop(asset, None)
            connector.balance_observation_times.pop(asset, None)
            if asset == 'USDT':
                connector.frozen_quote_observation = None
    connector._balance_snapshot_ms = requested_ms


def apply_balance_detail(connector, details, requested_ms):
    if details['eq'] and details['availEq']:
        total, available = Decimal(details['eq']), Decimal(details['availEq'])
    else:
        available = Decimal(details['availBal'])
        total = available + Decimal(details['frozenBal'])
    if record_balance_details(connector, details, requested_ms=requested_ms):
        connector._account_balances[details['ccy']] = total
        connector._account_available_balances[details['ccy']] = available


def record_balance_details(connector, details, *, requested_ms=None):
    """Record cash and its confirmation time only when this update is current."""
    asset = details['ccy']
    native_ms = balance_update_ms(details)
    previous_ms, previous_confirmation = connector.balance_observation_times.get(asset, (None, None))
    if native_ms is not None:
        if previous_ms is not None and native_ms < previous_ms:
            return False
        if (requested_ms is None and asset not in connector.account_balance_observations
                and native_ms < connector._balance_snapshot_ms):
            return False  # A later full snapshot already confirmed this asset was absent.
    observation = {
        "cash_balance": optional_decimal(details.get("cashBal")),
        "available_cash": optional_decimal(details.get("availBal")),
        "equity": optional_decimal(details.get("eq")),
        "available_equity": optional_decimal(details.get("availEq")),
    }
    frozen_field = 'ordFrozen' if connector.name == 'okx_perpetual' else 'frozenBal'
    frozen = optional_decimal(details.get(frozen_field)) if asset == 'USDT' else None
    prior_frozen = connector.frozen_quote_observation
    same_freeze = (prior_frozen[0] if prior_frozen else None) == frozen
    prior = connector.account_balance_observations.get(asset, {})
    confirmed_ms = max(native_ms or 0, requested_ms or 0) or None
    if (native_ms is not None and native_ms == previous_ms and previous_confirmation
            and all(prior.get(key) == value for key, value in observation.items())
            and (asset != 'USDT' or same_freeze)):
        # An unchanged private heartbeat cannot undo a later REST confirmation.
        confirmed_ms = max(confirmed_ms, previous_confirmation)
    connector.balance_observation_times[asset] = (native_ms or previous_ms, confirmed_ms)
    if asset == 'USDT':
        connector.frozen_quote_observation = (frozen, confirmed_ms) if frozen is not None and confirmed_ms else None
    connector.account_balance_observations[asset] = dict(observation, observed_at=time.time(), source='okx_account_balance')
    event = getattr(connector, 'account_balance_update_event', None)
    if isinstance(event, asyncio.Event):
        event.set()  # Progress only; consumers must independently validate cash/freshness.
    return True


def record_account_equity(connector, payload):
    """Read totalEq from the existing REST/WS payload; no requests or balance changes."""
    native_ms = balance_update_ms(payload)
    if native_ms is not None:
        if native_ms < getattr(connector, '_account_update_ms', 0):
            return
        connector._account_update_ms = native_ms
    value = optional_decimal(payload.get('totalEq'))
    connector._account_equity_version = getattr(connector, '_account_equity_version', 0) + 1
    connector.account_equity_observation = None if value is None else dict(
        total_equity_usd=value, observed_at=time.time(), account_id=getattr(connector, 'account_uid', None),
        environment=getattr(connector, 'trading_environment', None),
        site=getattr(getattr(connector, 'okx_environment', None), 'site', None), source='okx_account_balance_total_eq')
