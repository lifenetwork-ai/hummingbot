"""Read-only projections of connector observations and existing V2 report caches."""
import json

from hummingbot.connector.okx_account_observations import account_bindings, wallet_has_unreported_fault
from hummingbot.core.balance_verifier import reporting_equities, reporting_wallets

# Preserve the existing import while storage uses the neutral projection directly.
from hummingbot.core.reporting import reporting_view  # noqa: F401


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
    result['account_equities'] = list(reporting_equities(connectors, bindings))
    result["ready_controller_ids"] = []
    result["current_position_connectors"] = []
    result["balance_conflict"] = any(wallet_has_unreported_fault(connectors[name]) for name in bindings)
    accounts = {(row["account_id"], row["environment"]):
                {**row, "balances": [dict(balance) for balance in row["balances"]]}
                for row in result["accounts"]}
    # History can fill gaps but must never win a timestamp comparison with a
    # current observation. Only compare peers sampled in this publication.
    for account in accounts.values():
        for balance in account["balances"]:
            if balance["connector"] in bindings:
                balance["present_in_latest_snapshot"] = False
    for uid, environment, names, current in reporting_wallets(connectors, bindings):
        if uid is not None and (None, environment) in accounts:
            unverified = accounts[(None, environment)]
            unverified["balances"] = [row for row in unverified["balances"] if row["connector"] not in names]
            if not unverified["balances"]:
                del accounts[(None, environment)]
        key = (uid, environment)
        account = accounts.setdefault(key, dict(account_id=uid, environment=environment,
                                                identity_verified=bool(uid) and environment in ('live', 'demo'), balances=[]))
        balances = {row["currency"]: row for row in account["balances"]}
        balances.update((row["currency"], row) for row in current)
        if any(not row["present_in_latest_snapshot"] for row in current):
            result["balance_conflict"] = True
        account["balances"] = [balances[key] for key in sorted(balances)]
    for name in sorted(bindings):
        connector = connectors[name]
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
