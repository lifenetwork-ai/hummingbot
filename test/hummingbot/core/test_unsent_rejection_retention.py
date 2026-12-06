"""No-transport proof must live exactly as long as the rejected order object."""
import gc
import weakref
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hummingbot.core.bot_ownership import BotOwnership
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
from hummingbot.core.halt_diagnostics import halt_cause
from hummingbot.core.order_submission_guard import SubmissionBlocked


def rejected(identity):
    order = InFlightOrder(client_order_id=identity, trading_pair="BTC-USDT", order_type=OrderType.LIMIT,
                          trade_type=TradeType.BUY, amount=Decimal(".1"), price=Decimal("100"),
                          creation_timestamp=1700000000)
    order.current_state = OrderState.FAILED
    return order


def test_rejection_churn_retires_only_unreferenced_orders():
    owner = BotOwnership(MagicMock(), "test")
    retained = [rejected(f"retained-{index}") for index in range(3)]
    for order in retained:
        owner.order_failed(None, order)
    for index in range(10000):
        order = rejected(f"retired-{index}")
        owner.order_failed(None, order)
    retired = weakref.ref(order)
    del order
    gc.collect()
    recorder = MagicMock()
    recorder.sql_manager.assert_persistence_healthy = MagicMock()
    owner._check_intents(recorder, pending=[])
    assert retired() is None
    assert len(owner.unsent_rejections) == len(retained)
    assert all(order.client_order_id in owner.unsent_rejections for order in retained)
    retained.clear()
    gc.collect()
    assert len(owner.unsent_rejections) == 0


def test_retained_cancelled_order_keeps_proof_until_shutdown_releases_it():
    owner = BotOwnership(MagicMock(), "test")
    order = rejected("captured-by-shutdown")
    owner.order_failed(None, order)
    captured = [order]
    order.current_state = OrderState.CANCELED
    del order
    gc.collect()
    assert "captured-by-shutdown" in owner.unsent_rejections
    captured.clear()
    gc.collect()
    assert len(owner.unsent_rejections) == 0


def test_pending_intent_halt_preserves_its_runtime_cause():
    owner = BotOwnership(MagicMock(), "test")
    owner.connectors = {"okx": SimpleNamespace(name="okx", display_name="okx", in_flight_orders={})}
    state = {}
    owner._mutate_recovery = lambda update: update(state)
    recorder = SimpleNamespace(sql_manager=SimpleNamespace(assert_persistence_healthy=MagicMock()))

    with pytest.raises(SubmissionBlocked, match="Unresolved order submission"):
        owner._check_intents(recorder, pending=[("unknown", "okx")])

    cause = halt_cause(state)
    assert cause["reason_code"] == "order_outcome_unknown"
    assert cause["runtime_reason_code"] == "pending_intent_state_unresolved"
    assert cause["component"] == "okx"
