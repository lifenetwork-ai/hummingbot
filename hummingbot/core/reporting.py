"""Read-only views of persisted observations, independent of HTTP adapters."""
import copy
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from hummingbot.connector.okx_account_observations import shared_account_identity


def current_balance(reporting, account, balance):
    """A connector name can survive both a credential rotation and a demo/live switch."""
    if not balance.get('present_in_latest_snapshot', True):
        return False
    # Older standalone daily samples predate both connector fields.
    if 'active_account_bindings' not in reporting and 'active_connectors' not in reporting:
        return True
    name = balance.get('connector')
    bindings = reporting.get('active_account_bindings')
    binding = bindings.get(name) if isinstance(bindings, dict) else None
    return (isinstance(binding, dict) and name in reporting.get('active_connectors', ())
            and 'account_id' in binding and binding['account_id'] == account.get('account_id')
            and binding.get('environment') in ('live', 'demo')
            and binding['environment'] == account.get('environment'))


def current_accounts(reporting):
    """Filter retained history before computing the daily write set."""
    for account in reporting.get('accounts', []):
        if account.get('identity_verified') and account.get('account_id'):
            yield dict(account, balances=[item for item in account.get('balances', [])
                                          if current_balance(reporting, account, item)])


def reporting_view(row):
    now = float(row["database_now"])
    status = row.get("status") or {}
    age = row.get("heartbeat_age_s")
    available = bool(row.get("owner_uuid")) and age is not None and 0 <= float(age) <= 5
    reporting = copy.deepcopy(status.get("reporting") or {})
    active = set(reporting.get("active_connectors", [])) if (
        available and status.get("running") and not status.get("reporting_unavailable")) else set()

    def stale(timestamp, connector):
        return connector not in active or timestamp is None or not 0 <= now - timestamp <= 60

    accounts = reporting.get("accounts", [])
    for account in accounts:
        for balance in account["balances"]:
            balance["stale"] = not current_balance(reporting, account, balance) or stale(balance.get("observed_at"), balance["connector"])
    positions = []
    for name, observation in reporting.get("positions", {}).items():
        retained = name not in reporting.get("current_position_connectors", ())
        observation.update(market="perpetual", connector=name, stale=retained or stale(observation["observed_at"], name))
        for item in observation["items"]:
            item["stale"] = retained or stale(item.get("observed_at"), name)
        positions.append(observation)
    performance = list(reporting.get("performance", {}).values())
    for item in performance:
        item["stale"] = item["controller_id"] not in reporting.get("ready_controller_ids", []) or stale(item["observed_at"], item["connector"])
    raw_equities = reporting.get('account_equities')
    equities = [item for item in raw_equities[:2] if isinstance(item, dict)] if isinstance(raw_equities, list) else []
    for item in equities:
        try:
            item['stale'] = stale(item.get('observed_at'), item.get('connector'))
        except (TypeError, ValueError):
            item['stale'] = True
    return dict(server_time=now, owner_available=available, accounts=accounts, positions=positions,
                performance=performance, account_equities=equities)


def verified_account_identity(reporting):
    try:
        return shared_account_identity(reporting.get('active_account_bindings'), active=reporting.get('active_connectors', ()))
    except (ValueError, TypeError):
        return None


def verified_cash_account(reporting, identity):
    """Resolve exactly one verified account for the overview and session cash."""
    if identity is None:
        return None
    uid, environment, _ = identity
    matches = [account for account in reporting.get('accounts', [])
               if account.get('account_id') == uid and account.get('environment') == environment]
    return matches[0] if len(matches) == 1 and matches[0].get('identity_verified') is True else None


def opening_cash_balances(reporting, account, now):
    """A sample needs current wallet evidence and at least one known cash balance."""
    balances = {item["currency"]: dict(cash_balance=item.get("cash_balance"), observed_at=item["observed_at"])
                for item in account["balances"] if current_balance(reporting, account, item)
                and 0 <= now - item["observed_at"] <= 60}
    return balances if any(row["cash_balance"] is not None for row in balances.values()) else {}


def opening_cash_identity(reporting, *, now=None):
    """Only a single agreed wallet can pin the first session cash sample."""
    if reporting.get('balance_conflict'):
        return None
    identity = verified_account_identity(reporting)
    account = verified_cash_account(reporting, identity)
    if account is None or (now is not None and not opening_cash_balances(reporting, account, now)):
        return None
    return identity


@dataclass(frozen=True, slots=True)
class DailyBalanceCoverage:
    """Evidence already offered by a successful daily publication. No amounts or trading authority."""

    session: tuple
    currency_days: frozenset
    fresh_days: frozenset
    cash_days: frozenset
    opening_account: tuple | None

    @classmethod
    def capture(cls, status, *, now):
        zone_name = status.get("reporting_timezone", "Asia/Ho_Chi_Minh")
        zone = ZoneInfo(zone_name)
        session = status.get("mm_session") or {}
        reporting = status.get("reporting") or {}
        days, fresh, cash = set(), set(), set()
        for account in current_accounts(reporting):
            for balance in account["balances"]:
                observed = float(balance["observed_at"])
                key = (account["account_id"], account["environment"], balance["currency"], zone_name,
                       datetime.fromtimestamp(observed, zone).date())
                days.add(key)
                if 0 <= now - observed <= 60:
                    fresh.add(key)
                    if balance.get("cash_balance") is not None:
                        cash.add(key)
        opening = (opening_cash_identity(reporting, now=now) if status.get("running")
                   and session.get("status") == "running" else None)
        return cls((session.get("id"), session.get("started_at")), frozenset(days), frozenset(fresh), frozenset(cash), opening)

    def adds_to(self, previous):
        # A temporary dispute can remove rows or the verified opening identity.
        # Neither the gap nor its reversal adds evidence to an already covered day.
        return (previous is None or self.session != previous.session
                or not self.currency_days <= previous.currency_days
                or not self.fresh_days <= previous.fresh_days
                or not self.cash_days <= previous.cash_days
                or self.opening_account is not None and self.opening_account != previous.opening_account)
