"""Read-only projections of connector observations and existing V2 report caches."""
import json

from hummingbot.connector.okx_account_observations import account_bindings, balance_trusted, confirmed_currency_ms

# Preserve the existing import while storage uses the neutral projection directly.
from hummingbot.core.reporting import reporting_view  # noqa: F401

_BALANCE_FIELDS = ("cash_balance", "available_cash", "equity", "available_equity")


def _merge_wallet_sample(balances, sampled, key, currency, connector, name, fields):
    """Return False when two current adapters disagree without ordered evidence."""
    stamp = confirmed_currency_ms(connector, currency)
    trusted = balance_trusted(connector, currency)
    observed_at = fields["observed_at"]
    if (key, currency) in sampled:
        prior = sampled[key, currency]
        peer = balances[currency]
        if stamp is not None and prior is not None and stamp != prior:
            if stamp < prior:
                return True
        else:
            if (not peer["present_in_latest_snapshot"] or not trusted
                    or any(peer[k] != fields.get(k) for k in _BALANCE_FIELDS)):
                peer["present_in_latest_snapshot"] = False
                return False
            # Local receipt time measures freshness only after amounts agree.
            if observed_at <= peer["observed_at"]:
                return True
    sampled[key, currency] = stamp
    balances[currency] = dict(
        currency=currency, connector=name, observed_at=observed_at,
        source=fields.get("source", "okx_account_balance"), present_in_latest_snapshot=trusted,
        **{field: fields.get(field) for field in _BALANCE_FIELDS},
    )
    return True


def capture_reporting(core, previous):
    # Only these containers are mutated below. Retained history is read-only;
    # the existing strict JSON round trip detaches every branch at the end.
    result = dict(previous or {})
    result.setdefault("accounts", [])
    result.setdefault("positions", {})
    result.setdefault("performance", {})
    for key in ("positions", "performance"):
        if isinstance(result[key], dict):
            result[key] = result[key].copy()
    connectors = core.connector_manager.connectors
    result["active_connectors"] = sorted(connectors)
    bindings = result["active_account_bindings"] = account_bindings(connectors)
    result['account_equities'] = [dict(observation, connector=name) for name in bindings
                                  if isinstance(observation := getattr(connectors[name], 'account_equity_observation', None), dict)]
    result["ready_controller_ids"] = []
    result["current_position_connectors"] = []
    result["balance_conflict"] = False
    accounts = {(row["account_id"], row["environment"]):
                {**row, "balances": [dict(balance) for balance in row["balances"]]}
                for row in result["accounts"]}
    # History can fill gaps but must never win a timestamp comparison with a
    # current observation. Only compare peers sampled in this publication.
    for account in accounts.values():
        for balance in account["balances"]:
            if balance["connector"] in bindings:
                balance["present_in_latest_snapshot"] = False
    sampled = {}
    # A tied sample has a stable display source regardless of adapter startup order.
    for name in sorted(bindings):
        binding = bindings[name]
        connector = connectors[name]
        uid, environment = binding['account_id'], binding['environment'] or 'unknown'
        observations = getattr(connector, "account_balance_observations", {})
        if isinstance(observations, dict) and observations:
            if uid is not None and (None, environment) in accounts:
                unverified = accounts[(None, environment)]
                unverified["balances"] = [row for row in unverified["balances"] if row["connector"] != name]
                if not unverified["balances"]:
                    del accounts[(None, environment)]
            key = (uid, environment)
            account = accounts.setdefault(key, dict(account_id=uid, environment=environment,
                                                    identity_verified=bool(uid) and environment in ('live', 'demo'), balances=[]))
            balances = {row["currency"]: row for row in account["balances"]}
            for currency, fields in observations.items():
                if not _merge_wallet_sample(balances, sampled, key, currency, connector, name, fields):
                    result["balance_conflict"] = True
            account["balances"] = [balances[key] for key in sorted(balances)]
        times = getattr(connector, "position_snapshot_times", {})
        if name == "okx_perpetual" and isinstance(times, dict) and times:
            result["current_position_connectors"].append(name)
            raw = getattr(connector, "position_observations", {})
            items = []
            for key, position in connector.account_positions.items():
                fields = raw.get(key, {})
                items.append(dict(pair=position.trading_pair, side=position.position_side.name,
                                  amount=position.amount, entry_price=position.entry_price,
                                  unrealized_pnl=position.unrealized_pnl, leverage=position.leverage, **fields))
            result["positions"][name] = dict(pair_observations=times, items=items,
                                             observed_at=max(times.values()), source="okx_account_positions")
    result["accounts"] = list(accounts.values())
    strategy = core.strategy
    if strategy is not None:
        timestamp = getattr(strategy, "controller_reports_timestamp", None)
        if isinstance(timestamp, (float, int)) and not isinstance(getattr(strategy, "controller_reports_error", None), str):
            for controller_id, controller in strategy.controllers.items():
                if not controller.processed_data.get("ready"):
                    continue
                report = strategy.controller_reports.get(controller_id, {}).get("performance")
                if report is not None:
                    result["ready_controller_ids"].append(controller_id)
                    config = controller.config
                    result["performance"][controller_id] = dict(
                        controller_id=controller_id, connector=config.connector_name, pair=config.trading_pair,
                        market="spot" if config.connector_name == "okx" else "perpetual",
                        observed_at=timestamp, source="v2_controller_report_cache",
                        valuation_basis="executor_and_position_hold_reports", report=report.model_dump(mode="json"))
    # These observations become part of the existing JSONB status publication.
    return json.loads(json.dumps(result, default=str, allow_nan=False))
