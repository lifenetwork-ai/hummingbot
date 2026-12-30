"""Bounded observational comparison using existing connector readers and sizing.

This module never calls tracker updates, cancellation, startup recovery, control
transitions or exchange mutations. Its only persistence is the caller's report.
"""
import asyncio
import copy
from datetime import datetime, timezone
from decimal import Decimal
from functools import partial
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from hummingbot.connector.okx_account_observations import venue_update_ms
from hummingbot.connector.okx_account_poll import read_swap_position_scope
from hummingbot.connector.okx_order_status import FILL_PAGE_SIZE, OKXFillPageInvalid, OKXFillScopeLimit, fill_pages
from hummingbot.connector.okx_order_terms import OrderTerms, base_quantity
from hummingbot.connector.okx_position_evidence import cross_hold_compatible, swap_position_rows
from hummingbot.core.bot_ownership import BotOwnership
from hummingbot.core.data_type.common import OrderType, PositionAction, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder
from hummingbot.core.okx_fill_proof import (
    FillLimitViolation,
    FillProofError,
    recorded_order_state,
    valid_order_state,
    validate_fill,
)
from hummingbot.model.runtime_journal import PREPARED_NO_TRANSPORT


class ReconciliationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    market: Literal["spot", "perpetual", "all"] = "all"
    pair: Optional[str] = Field(default=None, max_length=120, pattern=r"^[A-Z0-9][A-Z0-9._]*-USDT$")
    lookback_seconds: int = Field(default=3600, ge=60, le=86400, strict=True)
    max_orders: int = Field(default=100, ge=1, le=200, strict=True)
    max_pages: int = Field(default=5, ge=1, le=10, strict=True)


def expected_positions(core, pair=None):
    expected, unsettled = {}, False
    held, reductions = {}, {}
    orchestrator = getattr(core.strategy, "executor_orchestrator", None) if core.strategy else None
    if orchestrator is None:
        return None, False

    def add(trading_pair, side, amount):
        if (pair is None or pair == trading_pair) and amount:
            key = trading_pair, side
            expected[key] = expected.get(key, Decimal(0)) + abs(Decimal(amount))

    for controller_id, holds in orchestrator.positions_held.items():
        for hold in holds:
            if hold.connector_name == "okx_perpetual":
                side = "LONG" if hold.net_amount_base > 0 else "SHORT"
                add(hold.trading_pair, side, hold.net_amount_base)
                key = controller_id, hold.trading_pair, side
                held[key] = held.get(key, Decimal(0)) + abs(Decimal(hold.net_amount_base))
    for controller_id, executors in orchestrator.active_executors.items():
        for executor in executors:
            config = executor.config
            if config.connector_name != "okx_perpetual" or (pair and config.trading_pair != pair):
                continue
            if executor.is_closed:
                # A completed hold can be in transit to the existing hold cache.
                if (getattr(getattr(executor, "close_type", None), "name", None) == "POSITION_HOLD"
                        and config.id not in orchestrator.executors_ids_position_held):
                    unsettled = True
                continue
            if getattr(config, 'type', None) == 'order_executor':
                if (getattr(config, 'position_action', None) != PositionAction.CLOSE
                        or getattr(config, 'mm_session_id', None) is None
                        or type(getattr(config, 'mm_generation', None)) is not int
                        or config.controller_id != controller_id or config.side not in (TradeType.BUY, TradeType.SELL)):
                    return None, False
                if config.id in orchestrator.executors_ids_position_held:
                    continue
                try:
                    amount = Decimal(executor.executed_amount_base)
                except (AttributeError, ValueError, TypeError, ArithmeticError):
                    return None, False
                if not amount.is_finite() or amount < 0:
                    return None, False
                # Executed CLOSE fills reduce the opposite owned hedge leg.
                # Queued/working unfilled quantity remains a reservation only.
                if amount:
                    key = controller_id, config.trading_pair, 'LONG' if config.side == TradeType.SELL else 'SHORT'
                    reductions[key] = reductions.get(key, Decimal(0)) + amount
                continue
            if not hasattr(executor, "amount_to_close"):
                return None, False
            add(config.trading_pair, "LONG" if config.side == TradeType.BUY else "SHORT", executor.amount_to_close)
    for key, amount in reductions.items():
        if amount > held.get(key, Decimal(0)):
            return None, False
        bucket = key[1:]
        expected[bucket] -= amount
        if not expected[bucket]:
            del expected[bucket]
    return expected, unsettled


def _difference(kind, local, exchange, **identity):
    return dict(kind=kind, local=None if local is None else str(local),
                exchange=None if exchange is None else str(exchange), **identity)


def _matches_pending(pending, detail):
    """A client ID can be reused. Require the same physical, still-working order."""
    if pending is None:
        return detail.get("state") not in ("live", "partially_filled")
    if detail.get("state") not in ("live", "partially_filled"):
        return False
    if any(pending.get(key) != detail.get(key) for key in ("ordId", "instId", "side", "state")):
        return False
    if any(key in pending and pending[key] != detail.get(key) for key in ("tdMode", "posSide", "ordType", "tgtCcy", "uTime")):
        return False
    quantities = ("sz", "accFillSz") if detail.get("ordType") == "market" else ("sz", "accFillSz", "px")
    try:
        for key in quantities:
            value = Decimal(str(pending.get(key)))
            if not value.is_finite() or value != Decimal(str(detail.get(key))):
                return False
    except ArithmeticError:
        return False
    return True


async def check_market(connector, market, snapshot, request, expected, started_at):
    name = "okx" if market == "spot" else "okx_perpetual"
    result = dict(market=market, state="unavailable", local_observed_at=started_at, exchange_observed_at=None,
                  orders_checked=0, fills_checked=0, positions_checked=0, complete=False, reasons=[], differences=[])
    if connector is None:
        result["reasons"].append("authenticated_connector_unavailable")
        return result
    result["state"] = "matched"
    if snapshot["truncated"]:
        result["reasons"].append("local_scope_limit")
    started_ms = int(started_at.timestamp() * 1000)
    local_orders = [row for row in snapshot["orders"] if row["connector"] == name]
    try:
        pending = await BotOwnership._open_orders(connector, max_pages=request.max_pages)
        known = {row["id"] for row in local_orders}
        pending_by_id = {}
        prefix = connector.client_order_id_prefix
        for row in pending:
            instrument_type = row.get("instType") or ("SWAP" if row.get("instId", "").endswith("-SWAP") else "SPOT")
            if instrument_type != ("SPOT" if market == "spot" else "SWAP"):
                continue
            client_id = row.get("clOrdId") or ""
            if client_id in known:
                if client_id in pending_by_id:
                    result["reasons"].append("duplicate_open_order_identity")
                pending_by_id[client_id] = row
            elif client_id.startswith(prefix) and (not request.pair or row.get("instId", "").removesuffix("-SWAP") == request.pair):
                result["reasons"].append("exchange_open_order_outside_local_scope")
        filled_ids = {row["order_id"] for row in snapshot["fills"]}
        for local in local_orders:
            identity = dict(order_id=local["id"], pair=local["pair"])
            if local["side"] is None or local["exchange_order_id"] is None:
                # Keep proven local failures in scope and in the fingerprint,
                # but never count them as orders verified on the exchange.
                if (local["side"] in ("BUY", "SELL") and local["exchange_order_id"] is None
                        and local["status"] == "OrderFailure" and local.get("creation_pending") is False
                        and local.get("failure_reason") == PREPARED_NO_TRANSPORT
                        and local["id"] not in pending_by_id and local["id"] not in filled_ids):
                    continue
                result["reasons"].append("unresolved_local_order_identity")
                continue
            order = InFlightOrder(client_order_id=local["id"], exchange_order_id=local["exchange_order_id"],
                                  trading_pair=local["pair"], order_type=OrderType[local["order_type"]], trade_type=TradeType[local["side"]],
                                  amount=local["amount"], price=local["price"], creation_timestamp=local["created_at"].timestamp(),
                                  position=PositionAction(local.get("position") or PositionAction.NIL.value))
            response = await connector._request_order_update(order)
            if str(response.get("code")) != "0" or len(response.get("data", [])) != 1:
                result["reasons"].append("order_read_unavailable")
                continue
            actual = response["data"][0]
            perpetual = market == "perpetual"
            symbol = await connector.exchange_symbol_associated_to_pair(trading_pair=local["pair"])
            terms = OrderTerms.tracked(order, perpetual=perpetual, symbol=symbol)
            if not terms.matches_identity(actual, local["exchange_order_id"]):
                result["differences"].append(_difference("order_identity", local["exchange_order_id"], actual.get("ordId"), **identity))
                continue
            working = pending_by_id.get(local["id"])
            if not _matches_pending(working, actual):
                result["reasons"].append("exchange_open_order_conflict")
            required = terms.required_terms()
            updated_ms = venue_update_ms(actual)
            try:
                quantity = Decimal(str(actual.get("accFillSz")))
            except ArithmeticError:
                quantity = Decimal("NaN")
            if (updated_ms is None or not quantity.is_finite() or quantity < 0
                    or any(actual.get(key) in (None, "") for key in required)):
                result["reasons"].append("order_details_incomplete")
                continue
            working_amount = base_quantity(connector, local["pair"], actual["sz"], perpetual=perpetual)
            discrepancies = terms.differences(actual, working_amount,
                                              position_mode=getattr(connector, "order_position_mode", None),
                                              require_leg=order.position != PositionAction.NIL)
            if "posSide" in discrepancies:
                result["reasons"].append("order_position_side_conflict")
            if "tdMode" in discrepancies:
                result["reasons"].append("order_mode_conflict")
            for field, kind in (("instId", "order_instrument"), ("side", "order_side"), ("ordType", "order_type"),
                                ("sz", "order_quantity"), ("px", "order_price"), ("tgtCcy", "order_size_currency")):
                if field in discrepancies:
                    result["differences"].append(_difference(kind, *discrepancies[field], **identity))
            if updated_ms > started_ms:
                result["reasons"].append("exchange_changed_during_check")
            result["orders_checked"] += 1
            local_fills = {row["id"]: row for row in snapshot["fills"] if row["connector"] == name and row["order_id"] == local["id"]}
            cumulative = sum((Decimal(row["amount"]) for row in local_fills.values()), Decimal(0))
            quantity = base_quantity(connector, local["pair"], quantity, perpetual=perpetual)
            if valid_order_state(actual.get("state"), working_amount, quantity) is None:
                result["reasons"].append("order_progress_invalid")
            if cumulative != quantity:
                result["differences"].append(_difference("order_cumulative", cumulative, quantity, **identity))
            local_status = recorded_order_state(local["status"], order.trade_type.name, order.amount, cumulative)
            if local_status and valid_order_state(local_status, order.amount, cumulative) is None:
                result["reasons"].append("local_order_progress_invalid")
            if local_status is None:
                result["reasons"].append("unknown_local_order_status")
            elif local_status != actual.get("state"):
                result["differences"].append(_difference("order_status", local_status, actual.get("state"), **identity))
            exchange_fills = {}
            request_page = partial(connector._request_order_fills, order, after=None, limit=FILL_PAGE_SIZE)
            try:
                async for page in fill_pages(request_page, max_pages=request.max_pages):
                    for fill in page:
                        try:
                            stamp = validate_fill(order, fill, perpetual=market == "perpetual",
                                                  position_side=actual.get("posSide"))
                        except FillLimitViolation:
                            # Retain comparable fields so the report still shows the price difference.
                            result["reasons"].append("fill_price_outside_limit")
                        except FillProofError as error:
                            result["reasons"].append(str(error))
                            continue
                        else:
                            if stamp > started_ms or (venue_update_ms(fill, "ts") or 0) > started_ms:
                                result["reasons"].append("exchange_changed_during_check")
                        trade_id = str(fill["tradeId"])
                        if trade_id in exchange_fills:
                            result["reasons"].append("fill_identity_or_pagination_overlap")
                            continue
                        exchange_fills[trade_id] = fill
            except (OKXFillScopeLimit, OKXFillPageInvalid):
                result["reasons"].append("fill_page_limit_or_gap")
            exchange_total = sum((Decimal(fill["fillSz"]) for fill in exchange_fills.values()), Decimal(0))
            if market == "perpetual":
                exchange_total = connector._format_size_to_amount(local["pair"], exchange_total)
            if exchange_total != quantity:
                result["reasons"].append("exchange_fill_coverage_incomplete")
            if local["created_at"].timestamp() < started_at.timestamp() - 3 * 86400 and cumulative:
                result["reasons"].append("fills_endpoint_history_window")
            for trade_id in sorted(set(local_fills) | set(exchange_fills)):
                local_fill, actual_fill = local_fills.get(trade_id), exchange_fills.get(trade_id)
                fill_identity = {**identity, "fill_id": trade_id}
                if local_fill is None or actual_fill is None:
                    result["differences"].append(_difference("fill_identity", local_fill is not None, actual_fill is not None, **fill_identity))
                    continue
                amount = Decimal(actual_fill["fillSz"])
                if market == "perpetual":
                    amount = abs(connector._format_size_to_amount(local["pair"], amount))
                for kind, recorded, observed in (("fill_quantity", Decimal(local_fill["amount"]), amount),
                                                 ("fill_price", Decimal(local_fill["price"]), Decimal(actual_fill["fillPx"]))):
                    if recorded != observed:
                        result["differences"].append(_difference(kind, recorded, observed, **fill_identity))
                fee = local_fill["fee"]
                flat = {}
                for item in fee.get("flat_fees", []):
                    flat[item["token"]] = flat.get(item["token"], Decimal(0)) + Decimal(item["amount"])
                actual_fee = {actual_fill["feeCcy"]: -Decimal(actual_fill["fee"])}
                flat = {key: value for key, value in flat.items() if value}
                actual_fee = {key: value for key, value in actual_fee.items() if value}
                if Decimal(str(fee.get("percent", "0"))):
                    result["reasons"].append("original_fee_percentage_not_actual_amount")
                elif flat != actual_fee:
                    result["differences"].append(_difference("fill_fee", sorted(flat.items()), sorted(actual_fee.items()), **fill_identity))
                result["fills_checked"] += 1
            final_response = await connector._request_order_update(order)
            final_rows = final_response.get("data", [])
            if str(final_response.get("code")) != "0" or len(final_rows) != 1:
                result["reasons"].append("final_order_read_unavailable")
            elif any(final_rows[0].get(key) != actual.get(key) for key in
                     ("ordId", "clOrdId", "instId", "side", "posSide", "tdMode", "ordType", "sz", "px", "tgtCcy", "state", "accFillSz", "uTime")):
                result["reasons"].append("exchange_changed_during_check")
        if market == "perpetual":
            positions, unsettled = expected
            if positions is None or unsettled:
                result["reasons"].append("local_exposure_unavailable_or_unsettled")
            else:
                pairs = sorted({key[0] for key in positions} | {row["pair"] for row in local_orders}
                               | set(connector.trading_pairs or []))
                actual_positions = {}
                if request.pair:
                    symbol = await connector.exchange_symbol_associated_to_pair(request.pair)
                    response = await connector._api_get(path_url="/api/v5/account/positions", params={"instId": symbol},
                                                        is_auth_required=True, trading_pair=request.pair)
                    symbols = {request.pair: symbol}
                    rows = {symbol: swap_position_rows(response, position_mode=connector.position_mode)}
                else:
                    symbols = {pair: await connector.exchange_symbol_associated_to_pair(pair) for pair in pairs}
                    scope = await read_swap_position_scope(connector, set(symbols.values()))
                    if scope.outside_open:
                        result["reasons"].append("unexpected_position_instrument")
                    rows = scope.configured
                for pair, symbol in symbols.items():
                    for row in rows[symbol]:
                        if row.get("instId") != symbol:
                            raise ValueError("Position scope mismatch")
                        amount = connector.get_position_amount(row, pair)
                        if not cross_hold_compatible(amount, row['mgnMode']):
                            result["reasons"].append("unsupported_position_margin_mode")
                            continue
                        if int(row.get("uTime", "0")) > int(started_at.timestamp() * 1000):
                            result["reasons"].append("exchange_changed_during_check")
                        if amount:
                            key = pair, connector.get_position_side(row).name
                            actual_positions[key] = actual_positions.get(key, Decimal(0)) + amount
                for key in sorted(set(positions) | set(actual_positions)):
                    if positions.get(key, Decimal(0)) != actual_positions.get(key, Decimal(0)):
                        result["differences"].append(_difference("position_quantity", positions.get(key, Decimal(0)), actual_positions.get(key, Decimal(0)), pair=key[0], side=key[1]))
                    result["positions_checked"] += 1
        result["exchange_observed_at"] = datetime.now(timezone.utc)
        result["complete"] = not result["reasons"]
        result["state"] = "incomplete" if result["reasons"] else ("mismatch" if result["differences"] else "matched")
    except Exception as error:
        result["state"] = "unavailable"
        result["reasons"].append("exchange_read_failed_" + type(error).__name__)
    result["reasons"] = sorted(set(result["reasons"]))
    return result


async def perform_check(store, core, request, *, timeout=20):
    started = datetime.now(timezone.utc)
    cutoff = int((started.timestamp() - request.lookback_seconds) * 1000)
    selected = ("spot", "perpetual") if request.market == "all" else (request.market,)
    snapshot = await asyncio.to_thread(store.reconciliation_scope, request, cutoff)
    expected = copy.deepcopy(expected_positions(core, request.pair))

    async def read(market):
        try:
            return await asyncio.wait_for(check_market(core.connector_manager.connectors.get(
                "okx" if market == "spot" else "okx_perpetual"), market, snapshot, request, expected, started), timeout=timeout)
        except asyncio.TimeoutError:
            return dict(market=market, state="unavailable", complete=False, reasons=["check_timeout"], differences=[],
                        local_observed_at=started, exchange_observed_at=None, orders_checked=0, fills_checked=0, positions_checked=0)

    markets = await asyncio.gather(*(read(market) for market in selected))
    after = await asyncio.to_thread(store.reconciliation_scope, request, cutoff)
    if after["fingerprint"] != snapshot["fingerprint"] or expected_positions(core, request.pair) != expected:
        for market in markets:
            if market["state"] != "unavailable":
                market.update(state="incomplete", complete=False)
                market["reasons"].append("local_state_changed_during_check")
    state = next((value for value in ("unavailable", "incomplete", "mismatch") if any(row["state"] == value for row in markets)), "matched")
    return dict(state=state, markets=markets, started_at=started, finished_at=datetime.now(timezone.utc))
