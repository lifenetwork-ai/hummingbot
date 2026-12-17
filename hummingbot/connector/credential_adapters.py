"""Small exchange boundary; shared lifecycle/storage never selects a venue implicitly."""
import asyncio
from decimal import Decimal

from aiohttp import ClientSSLError
from pydantic import ValidationError

from hummingbot.client.config.config_helpers import (
    ClientConfigAdapter,
    api_keys_from_connector_config_map,
    get_connector_class,
)
from hummingbot.client.config.environment_credentials import connector_environment_fields
from hummingbot.connector.okx_environment import OKXEnvironment
from hummingbot.connector.okx_position_evidence import cross_hold_compatible, validate_position_rows
from hummingbot.core.data_type.common import PositionMode
from hummingbot.core.utils.read_retry import http_status, retry_after

OKX_CREDENTIAL_REJECTION_CODES = frozenset({
    "50101", "50103", "50104", "50105", "50106", "50107", "50108", "50109",
    "50110", "50111", "50112", "50113", "50114", "50119", "50120",
})


class CredentialAdapterError(RuntimeError):
    def __init__(self, code, *, status=422, retry_after_seconds=None):
        super().__init__(code)
        self.code, self.status = code, status
        self.retry_after_seconds = retry_after_seconds


def exchange_dependency_error(error, *, code="exchange_unavailable"):
    if isinstance(error, ClientSSLError):
        return CredentialAdapterError("exchange_tls_verification_failed")
    return CredentialAdapterError(code, status=503, retry_after_seconds=retry_after(error))


def read_only_connector(connector, config):
    from hummingbot.client.settings import AllConnectorSettings
    setting = AllConnectorSettings.get_connector_settings()[connector]
    parameters = setting.conn_init_parameters(trading_pairs=[], trading_required=False,
                                              api_keys=api_keys_from_connector_config_map(config))
    return get_connector_class(connector)(**parameters)


class OKXCredentialAdapter:
    exchange = "okx"
    disconnect_available = True
    connectors = ("okx", "okx_perpetual")
    fields = ("api_key", "secret_key", "passphrase")

    def __init__(self, *, environ=None):
        self.deployment = OKXEnvironment.load(environ=environ)
        self.environment = self.deployment.mode

    def descriptor(self):
        return dict(exchange=self.exchange, environment=self.environment, site=self.deployment.site,
                    fields=[dict(name=name, label={"api_key": "API key", "secret_key": "Secret key", "passphrase": "Passphrase"}[name],
                                 secret=True, required=True) for name in self.fields],
                    cleanup_mode="bot_orders_and_managed_hedge_cross_positions")

    def config(self, connector, values):
        if connector not in self.connectors:
            raise CredentialAdapterError("unsupported_connector")
        if (not isinstance(values, dict) or set(values) != set(self.fields)
                or any(not isinstance(value, str) or not 1 <= len(value) <= 4096 for value in values.values())):
            raise CredentialAdapterError("validation_failed")
        model, _ = connector_environment_fields(connector)
        payload = {"connector": connector, **{connector + "_" + name: value for name, value in values.items()}}
        if connector == "okx":
            payload["okx_registration_sub_domain"] = self.deployment.site
        try:
            return ClientConfigAdapter(model.model_validate(payload))
        except ValidationError:
            raise CredentialAdapterError("validation_failed") from None

    def reader(self, connector, config):
        return read_only_connector(connector, config)

    async def preflight(self, connector, values):
        from hummingbot.core.credential_redaction import redact_candidate
        with redact_candidate(values.values()):
            return await self._preflight(connector, values)

    async def _preflight(self, connector, values):
        config = self.config(connector, values)

        async def read_rejection(response):
            # Keep native API-key rejection codes, while surfacing Retry-After
            # from rate limits and service unavailability as transport errors.
            return response.status not in (429, 503)

        try:
            reader = self.reader(connector, config)
            response = await asyncio.wait_for(reader._api_get(
                path_url="/api/v5/account/config", is_auth_required=True, return_err=read_rejection), 10)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            raise exchange_dependency_error(error) from None
        if not isinstance(response, dict):
            raise CredentialAdapterError("exchange_unavailable", status=503)
        code = str(response.get("code"))
        if code != "0":
            if code in OKX_CREDENTIAL_REJECTION_CODES:
                raise CredentialAdapterError("exchange_credentials_rejected")
            raise CredentialAdapterError("exchange_unavailable", status=503)
        data = response.get("data")
        if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
            raise CredentialAdapterError("exchange_identity_unavailable", status=503)
        account = data[0]
        uid = account.get("uid")
        if not isinstance(uid, str) or not 1 <= len(uid) <= 128 or not uid.isascii() or not uid.replace("-", "").isalnum():
            raise CredentialAdapterError("exchange_identity_unavailable", status=503)
        permissions = set(str(account.get("perm", "")).split(","))
        if not {"read_only", "trade"} <= permissions or "withdraw" in permissions:
            raise CredentialAdapterError("exchange_permissions_required")
        if connector == "okx_perpetual" and (account.get("acctLv") not in ("2", "3") or account.get("posMode") != "long_short_mode"):
            raise CredentialAdapterError("unsupported_cleanup_mode")
        # Site belongs to deployment, and request UID distinguishes subaccounts.
        # Keep this binding after removal so site/account changes cannot adopt a ledger.
        return self.deployment.site + ":" + uid

    async def cleanup_positions(self, connector):
        try:
            # Query the whole account scope, including formerly configured pairs;
            # a cached/per-pair position dictionary cannot prove flat exposure.
            response = await asyncio.wait_for(connector._api_get(
                path_url="/api/v5/account/positions", params={"instType": "SWAP"}, is_auth_required=True,
                **({"limit_id": "/api/v5/account/config"} if connector.name == "okx" else {})), 10)
            if isinstance(response, dict) and str(response.get("code")) in OKX_CREDENTIAL_REJECTION_CODES:
                raise CredentialAdapterError("exchange_credentials_rejected")
            if not isinstance(response, dict) or str(response.get("code")) != "0" or not isinstance(response.get("data"), list):
                raise CredentialAdapterError("exchange_unavailable", status=503)
            if len(response["data"]) > 1000:
                raise CredentialAdapterError("cleanup_scope_limit", status=409)
            try:
                # Perpetual cleanup and Recovery require a signed long_short_mode
                # account. A read-only connector may still have its default mode.
                mode = PositionMode.HEDGE if connector.name == "okx_perpetual" else None
                rows = validate_position_rows(response["data"], position_mode=mode)
            except ValueError:
                raise CredentialAdapterError("cleanup_position_invalid", status=409) from None
            positions = {}
            for row in rows:
                size = Decimal(str(row["pos"]))
                if size < 0:
                    raise CredentialAdapterError("cleanup_position_invalid", status=409)
                if not size:
                    continue
                instrument = row.get("instId", "")
                if (row.get("posSide") not in ("long", "short") or not cross_hold_compatible(size, row["mgnMode"])
                        or not instrument.endswith("-USDT-SWAP") or instrument.count("-") != 2):
                    raise CredentialAdapterError("unsupported_cleanup_mode")
                if connector.name != "okx_perpetual":
                    raise CredentialAdapterError("cleanup_perpetual_credentials_required", status=409)
                pair, side = instrument.removesuffix("-SWAP"), row["posSide"].upper()
                amount = Decimal(connector._format_size_to_amount(pair, size))
                if not amount.is_finite() or amount <= 0 or (pair, side) in positions:
                    raise CredentialAdapterError("cleanup_position_invalid", status=409)
                positions[pair, side] = amount
            return positions
        except asyncio.CancelledError:
            raise
        except CredentialAdapterError:
            raise
        except Exception as error:
            if http_status(error) in (401, 403):
                raise CredentialAdapterError("exchange_credentials_rejected") from None
            raise exchange_dependency_error(error) from None


class CredentialAdapters:
    def __init__(self, adapters, *, enabled_connectors):
        self.adapters = {adapter.exchange: adapter for adapter in adapters}
        self.enabled_connectors = frozenset(enabled_connectors)

    def get(self, exchange, connector=None):
        adapter = self.adapters.get(exchange)
        if adapter is None:
            raise CredentialAdapterError("unsupported_exchange")
        if connector is not None and (connector not in self.enabled_connectors or connector not in adapter.connectors):
            raise CredentialAdapterError("unsupported_connector")
        return adapter
