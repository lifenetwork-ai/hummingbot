"""Bounded GET-only funding backfill; scheduling/ownership belong to ServiceHost."""
import asyncio
import copy
import re

from hummingbot.core.control_errors import ControlConflict
from hummingbot.model.decimal_type_decorator import SqliteDecimal

DAY_MS = 86400000
RECENT_HISTORY_MS = 7 * DAY_MS
RECENT_MS = 6 * DAY_MS  # Leave margin at the recent endpoint's seven-day boundary.
HISTORY_MS = 89 * DAY_MS
OVERLAP_MS = 3600000
BILL_RECHECK_MS = OVERLAP_MS


def _resume_window(window, floor):
    if not window or window["end"] <= floor:
        return None
    # OKX filters by time before applying the bill ID cursor. A newer lower
    # bound can remove expired rows without revisiting the pages already read.
    return {**window, "begin": floor} if window["begin"] < floor else window


async def commit_funding_checkpoint(store, owner_uuid, generation, bills, checkpoint):
    try:
        await _commit_page(store, owner_uuid, generation, bills, checkpoint)
    except ControlConflict as error:
        if error.code != 'funding_checkpoint_deferred':
            raise
        # SKIP LOCKED rolled back the entire page. Yield outside the
        # transaction, then recheck the same owner without another OKX GET.
        await asyncio.sleep(.05)
        await _commit_page(store, owner_uuid, generation, bills, checkpoint)


async def _commit_page(store, owner_uuid, generation, bills, checkpoint):
    job = asyncio.create_task(asyncio.to_thread(store.commit, owner_uuid, generation, bills, checkpoint))
    try:
        await asyncio.shield(job)
    except asyncio.CancelledError:
        # Credential changes must wait for the actual writer to finish, even
        # if its caller was cancelled while PostgreSQL still owned the work.
        from hummingbot.connector.markets_recorder import MarketsRecorder

        try:
            await MarketsRecorder._drain_order_job(job)
        except Exception:
            pass  # After cancellation, a failed write must not trigger another funding update.
        raise


def public_status(state, *, now_ms=None, error=None):
    until = state.get("covered_until_ms")
    interval_ms = state.get("poll_interval_seconds", 120) * 1000
    error = error or state.get("last_error")
    return dict(state="unavailable" if error else ("backfilling" if state.get("pending") or
                (now_ms is not None and until is not None and until < now_ms - interval_ms) else
                "observed" if until is not None else "waiting"),
                account_id=state.get("account_id"), environment=state.get("environment"),
                pairs=state.get("pairs", []), covered_from_ms=state.get("covered_from_ms"),
                covered_until_ms=until, last_success_ms=state.get("last_success_ms"),
                backfill_pending=bool(state.get("pending")) or bool(now_ms and until and until < now_ms - interval_ms),
                history_gap_from_ms=state.get("history_gap_from_ms"), history_gap_until_ms=state.get("history_gap_until_ms"),
                stale=state.get("last_success_ms") is None or bool(now_ms and now_ms - state["last_success_ms"] > max(300000, 2 * interval_ms)),
                error=error, source="okx_account_bills")


class FundingSync:
    def __init__(self, store, getter, *, environment, max_pages=2, poll_interval_seconds=120):
        if environment not in ("demo", "live") or not 1 <= max_pages <= 5 or not 1 <= poll_interval_seconds <= 3600:
            raise ValueError("Invalid funding observer bounds")
        self.store, self.getter, self.environment = store, getter, environment
        self.max_pages, self.account_id = max_pages, None
        self.poll_interval_seconds = poll_interval_seconds

    async def get(self, path, params):
        response = await asyncio.wait_for(self.getter(path, params), timeout=10)
        if str(response.get("code")) != "0" or not isinstance(response.get("data"), list):
            raise ValueError("Funding read unavailable")
        return response["data"]

    async def sync(self, owner_uuid, generation, *, now_ms, pairs, earliest_ms=None):
        pairs = sorted(p for p in pairs if re.fullmatch(r"[A-Z0-9][A-Z0-9._]*-USDT", p))
        if not pairs:
            return {}
        if self.account_id is None:
            rows = await self.get("/api/v5/account/config", {})
            if len(rows) != 1 or not rows[0].get("uid"):
                raise ValueError("Funding account identity unavailable")
            self.account_id = str(rows[0]["uid"])
        state = await asyncio.to_thread(self.store.load)
        if (state.get("account_id"), state.get("environment")) != (self.account_id, self.environment):
            state = {}
        state = copy.deepcopy(state)
        cutoff = now_ms - HISTORY_MS
        archive_boundary = now_ms - RECENT_MS
        gap_from, gap_until = state.get("history_gap_from_ms"), state.get("history_gap_until_ms")
        if gap_from is not None and gap_until is not None and (
                gap_from >= gap_until or
                state.get("covered_from_ms", now_ms) <= gap_from < gap_until <= state.get("covered_until_ms", 0)):
            # Repair earlier checkpoints that mistook retained, already-observed
            # history (or an expired overlap) for missing settlements.
            state.pop("history_gap_from_ms", None)
            state.pop("history_gap_until_ms", None)

        def history_gap(begin, end):
            state["history_gap_from_ms"] = min(begin, state.get("history_gap_from_ms", begin))
            state["history_gap_until_ms"] = max(end, state.get("history_gap_until_ms", end))

        requested = min(earliest_ms if earliest_ms is not None else now_ms - RECENT_HISTORY_MS, now_ms)
        lower = max(requested, cutoff)
        # A newly introduced pair needs its own bounded historical sweep. Replay
        # existing pairs through the same account pages instead of N pair calls.
        if not set(pairs) <= set(state.get("pairs", [])):
            state.update(pending=None, covered_from_ms=lower, covered_until_ms=lower)
            for key in ("recent", "recheck", "recheck_after_ms"):
                state.pop(key, None)
            if requested < lower:
                history_gap(requested, lower)
        elif state.get("covered_until_ms", cutoff) < cutoff:
            # A downtime gap starts where successful coverage ended, not at the
            # first historical order. Persisted old coverage does not expire.
            history_gap(state["covered_until_ms"], cutoff)
            state.update(covered_from_ms=cutoff, covered_until_ms=cutoff)
        if earliest_ms is not None and lower < state.get("covered_from_ms", lower):
            # Earlier orders on an existing pair expand the range just like a new pair.
            state.update(pending=None, covered_from_ms=lower, covered_until_ms=lower)
            state.pop("recheck", None)
            state.pop("recheck_after_ms", None)
            if requested < lower:
                history_gap(requested, lower)
        state.update(account_id=self.account_id, environment=self.environment,
                     poll_interval_seconds=self.poll_interval_seconds,
                     pairs=sorted(set(pairs) | set(state.get("pairs", []))))
        state.setdefault("covered_from_ms", lower)
        state.setdefault("covered_until_ms", lower)
        pending = _resume_window(state.get("pending"), cutoff)
        if not pending:
            begin = max(state["covered_from_ms"], state["covered_until_ms"] - OVERLAP_MS, cutoff)
            pending = dict(begin=begin, end=min(now_ms, begin + DAY_MS), after=None)
        failures = []
        archive_failed = False
        if pending["begin"] < pending["end"]:
            try:
                await self._scan(owner_uuid, generation, state, pending, now_ms, self.max_pages)
            except ControlConflict:
                # Every lane needs the same checkpoint authority. Only
                # independent exchange failures can use the recent lane.
                raise
            except Exception as error:
                failures.append(error)
                archive_failed = pending["begin"] < archive_boundary

        # Keep recent money visible while the contiguous archive cursor catches up.
        # Separate progress avoids claiming that the gap between the two reads is covered.
        recent = state.get("recent", {})
        recent_floor = now_ms - RECENT_HISTORY_MS
        window = _resume_window(recent.get("pending"), recent_floor)
        recent_due = recent.get("covered_until_ms", 0) <= now_ms - self.poll_interval_seconds * 1000
        if window or (recent_due and (archive_failed or state["covered_until_ms"] < archive_boundary)):
            if not window:
                floor = max(lower, recent_floor + OVERLAP_MS)
                begin = max(floor, recent.get("covered_until_ms", floor) - OVERLAP_MS)
                window = dict(begin=begin, end=now_ms, after=None)
            try:
                await self._scan(owner_uuid, generation, state, window, now_ms, 1, lane="recent")
            except ControlConflict:
                raise
            except Exception as error:
                failures.append(error)

        if now_ms >= state.get("recheck_after_ms", now_ms + 1):
            recheck = state.get("recheck", {})
            floor = max(cutoff, state["covered_from_ms"])
            if recheck.get("until_ms", state["covered_until_ms"]) <= floor:
                recheck = {}
            limit = recheck.get("until_ms", state["covered_until_ms"])
            window = _resume_window(recheck.get("pending"), floor)
            if not window:
                begin = max(floor, recheck.get("covered_until_ms", floor))
                window = dict(begin=begin, end=min(begin + DAY_MS, limit), after=None)
            if window["begin"] < window["end"]:
                try:
                    await self._scan(owner_uuid, generation, state, window, now_ms, 1, lane="recheck", recheck_until=limit)
                except ControlConflict:
                    raise
                except Exception as error:
                    failures.append(error)
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise ExceptionGroup("Funding reads failed", failures)
        return state

    async def _scan(self, owner_uuid, generation, state, pending, now_ms, budget, *, lane=None, recheck_until=None):
        archived = lane != "recent" and pending["begin"] < now_ms - RECENT_MS
        path = "/api/v5/account/bills-archive" if archived else "/api/v5/account/bills"
        for _ in range(budget):
            params = dict(instType="SWAP", type="8", begin=pending["begin"], end=pending["end"] - 1, limit=100)
            if pending.get("after"):
                params["after"] = pending["after"]
            page = await self.get(path, params)
            if len(page) > 100:
                raise ValueError("Funding page exceeds its limit")
            ids, bills = [], []
            for raw in page:
                identity = str(raw.get("billId", ""))
                if not identity.isdigit() or len(identity) > 120:
                    raise ValueError("Funding bill identity unavailable")
                ids.append(identity)
                symbol = str(raw.get("instId", "")).removesuffix("-SWAP")
                if (str(raw.get("type")) != "8"
                        or raw.get("instId") != symbol + "-SWAP" or symbol not in state["pairs"]):
                    continue
                subtype = str(raw.get("subType"))
                if subtype not in ("173", "174"):
                    raise ValueError("Invalid funding bill subtype")
                timestamp = int(raw["ts"])
                amount = SqliteDecimal._finite_decimal(raw["pnl"])
                if (not pending["begin"] <= timestamp < pending["end"] or raw.get("ccy") != "USDT"
                        or amount is None or (subtype == "173" and amount > 0)
                        or (subtype == "174" and amount < 0)):
                    raise ValueError("Invalid funding bill economics or scope")
                bills.append(dict(account_id=self.account_id, environment=self.environment, bill_id=identity,
                                  symbol=symbol, timestamp=timestamp, currency=raw["ccy"], amount=amount, rate=None))
            if pending.get("after") and ids and max(map(int, ids)) >= int(pending["after"]):
                # Identical boundary rows are allowed; the cursor itself still
                # must move backwards. Economic duplicates are DB-idempotent.
                if min(map(int, ids)) >= int(pending["after"]):
                    raise ValueError("Funding pagination did not progress")
            checkpoint = copy.deepcopy(state)
            progress = checkpoint if lane is None else checkpoint.setdefault(lane, {})
            if recheck_until is not None:
                progress["until_ms"] = recheck_until
            if len(page) < 100:
                progress["covered_until_ms"] = max(progress.get("covered_until_ms", 0), pending["end"])
                progress["pending"] = None
                if recheck_until is not None and pending["end"] >= recheck_until:
                    checkpoint.pop("recheck")
                    checkpoint["recheck_after_ms"] = now_ms + BILL_RECHECK_MS
            else:
                after = ids[-1]
                if pending.get("after") and int(after) >= int(pending["after"]):
                    raise ValueError("Funding pagination did not progress")
                pending = {**pending, "after": after}
                progress["pending"] = pending
            checkpoint.setdefault("recheck_after_ms", now_ms + BILL_RECHECK_MS)
            checkpoint.update(last_success_ms=now_ms, last_error=None)
            await commit_funding_checkpoint(self.store, owner_uuid, generation, bills, checkpoint)
            state.clear()
            state.update(checkpoint)
            if len(page) < 100:
                break


class FundingReader:
    """Reuse connector authentication/transport without starting any network tasks."""
    PATHS = {"/api/v5/account/config", "/api/v5/account/bills", "/api/v5/account/bills-archive"}

    def __init__(self, connector):
        self.connector = connector

    @classmethod
    def from_environment(cls):
        from hummingbot.client.config.environment_credentials import load_connector_credentials
        config = load_connector_credentials("okx_perpetual")
        return cls.from_config(config)

    @classmethod
    def from_config(cls, config):
        from hummingbot.connector.credential_adapters import read_only_connector
        return cls(read_only_connector("okx_perpetual", config))

    @classmethod
    def from_current_source(cls):
        from hummingbot.client.config.credential_config import credential_source_mode
        from hummingbot.client.config.runtime_config import RuntimeConfigurationError
        from hummingbot.client.config.security import Security
        if credential_source_mode() == "postgres_kms":
            config = Security.decrypted_value("okx_perpetual") if Security._managed_mode else None
            if config is None:
                raise RuntimeConfigurationError("credentials_not_configured")
            return cls.from_config(config)
        return cls.from_environment()

    async def __call__(self, path, params):
        if path not in self.PATHS:
            raise ValueError("Funding observer only permits account GET readers")
        return await self.connector._api_get(path_url=path, params=params, is_auth_required=True)
