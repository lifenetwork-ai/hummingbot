from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from hummingbot.cli.admin_models import OrderView
from hummingbot.model.admin_store import AdminStore
from hummingbot.model.order import Order
from hummingbot.model.order_status import OrderStatus
from hummingbot.model.runtime_journal import RuntimeJournal, SubmissionAttempt
from hummingbot.model.trade_fill import TradeFill


@pytest.fixture
def history():
    engine = create_engine("sqlite://")
    for model in (Order, OrderStatus, SubmissionAttempt, RuntimeJournal, TradeFill):
        model.__table__.create(engine)
    yield AdminStore(SimpleNamespace(engine=engine, bot_id="test"))
    engine.dispose()


def seed(history, identity, *, state="rejected", receipt=None, transport=True, fill=False,
         status="OrderFailure", creation_pending=False, exchange_order_id=None):
    with Session(history.engine) as session, session.begin():
        order = Order(id=identity, config_file_path="life_mm_profiles.yaml", strategy="v2_with_controllers",
                      market="okx", symbol="LIFE-USDT", base_asset="LIFE", quote_asset="USDT",
                      creation_timestamp=1700000000000, order_type="LIMIT_MAKER", amount=Decimal("100"),
                      price=Decimal("0.1"), leverage=1, last_status=status, last_update_timestamp=1700000000100,
                      exchange_order_id=exchange_order_id, creation_pending=creation_pending)
        session.add(order)
        if state is not None:
            session.add(SubmissionAttempt(order_id=identity, state=state, context={},
                                          receipt=receipt, payload_hash="sent" if transport else None,
                                          deadline_ms=1700000000050 if transport else None))
        if fill:
            session.add(TradeFill(order=order, config_file_path=order.config_file_path, strategy=order.strategy,
                                  market=order.market, symbol=order.symbol, base_asset=order.base_asset,
                                  quote_asset=order.quote_asset, timestamp=1700000000000, trade_type="BUY",
                                  order_type="LIMIT_MAKER", price=order.price, amount=Decimal("1.5"), leverage=1,
                                  trade_fee={}, exchange_trade_id="fill-" + identity))


def receipt(identity, code="51008"):
    return dict(http_status=200, code="1", order=dict(clOrdId=identity, ordId="", sCode=code))


@pytest.mark.parametrize("code,reason", [
    ("51008", "exchange_insufficient_funds"),
    ("51006", "exchange_price_limit"),
    ("50036", "exchange_expired_request"),
])
def test_correlated_rejection_is_consistent_in_list_and_detail(history, code, reason):
    seed(history, "correct", receipt=receipt("correct", code))
    item, = history.orders()["items"]
    assert item["failure_reason"] == reason
    assert item["exchange_error_code"] == code
    assert history.order("correct")["order"] == item
    serialized = OrderView.model_validate(item).model_dump(mode="json")
    assert serialized["failure_reason"] == reason
    assert serialized["exchange_error_code"] == code
    assert "rejection_receipt" not in serialized


@pytest.mark.parametrize("kwargs", [
    {"receipt": receipt("foreign")},
    {"receipt": receipt("order", "unknown")},
    {"receipt": dict(receipt("order"), http_status=504)},
    {"receipt": receipt("order"), "state": "uncertain"},
    {"receipt": receipt("order"), "creation_pending": True},
    {"receipt": receipt("order"), "exchange_order_id": "venue"},
    {"receipt": receipt("order"), "status": "OrderCancelled"},
    {"receipt": receipt("order"), "fill": True},
    {"receipt": None},
    {"state": None},
])
def test_no_failure_reason_without_consistent_rejection_evidence(history, kwargs):
    seed(history, "order", **kwargs)
    item, = history.orders()["items"]
    assert item["failure_reason"] is None
    assert item["exchange_error_code"] is None
    assert item["recorded_filled_amount"] == Decimal("1.5" if kwargs.get("fill") else "0")
    assert history.order("order")["order"] == item


def test_rejected_prepared_order_without_transport_has_local_reason(history):
    seed(history, "order", transport=False)
    assert history.order("order")["order"]["failure_reason"] == "prepared_no_transport"
    assert history.order("order")["order"]["exchange_error_code"] is None


@pytest.mark.parametrize("conflict", [
    None, "pending", "uncertain", "missing_attempt", "late_ack", "fill", "side", "marker", "receipt", "venue_id",
])
def test_terminal_failure_requires_consistent_no_send_evidence(history, conflict):
    seed(history, "order", state={"uncertain": "uncertain", "missing_attempt": None}.get(conflict, "terminal"),
         transport=conflict == "marker", receipt={"http_status": 504} if conflict == "receipt" else None,
         creation_pending=conflict == "pending", fill=conflict == "fill",
         exchange_order_id="123" if conflict == "venue_id" else None)
    statuses = ["PendingBuy", "OrderFailure"]
    if conflict in ("side", "late_ack"):
        statuses.append("PendingSell" if conflict == "side" else "BuyOrderCreated")
    with Session(history.engine) as session, session.begin():
        session.add_all(OrderStatus(order_id="order", timestamp=i, status=status) for i, status in enumerate(statuses))
    item, = history.orders()["items"]
    assert item["failure_reason"] == ("prepared_no_transport" if conflict is None else None)
    assert item["exchange_error_code"] is None
    assert history.order("order")["order"] == item


@pytest.mark.parametrize("change", [
    {}, {"market": "okx_perpetual"}, {"side": "BUY"}, {"payload_hash": "b" * 64}, {"deadline_ms": 1700000000051},
])
def test_marked_order_requires_proof_for_that_dispatch_only(history, change):
    seed(history, "order", state="terminal")
    payload = dict(market="okx", side="SELL", payload_hash="a" * 64, deadline_ms=1700000000050)
    with Session(history.engine) as session, session.begin():
        session.get(SubmissionAttempt, "order").payload_hash = payload["payload_hash"]
        session.add(OrderStatus(order_id="order", timestamp=1, status="PendingSell"))
        session.add(RuntimeJournal(id=1, order_id="order", event_key="undispatched:order",
                                   kind="undispatched", applied=True, payload={**payload, **change}))
    assert history.order("order")["order"]["failure_reason"] == (None if change else "prepared_no_transport")


@pytest.mark.parametrize("conflict", [
    "BuyOrderCreated", "SellOrderCreated", "OrderFilled", "ACK", "unknown_status",
    "BuyOrderCompleted", "SellOrderCompleted", "OrderExpired", "OrderCancelled",
])
@pytest.mark.parametrize("transport", [True, False])
def test_conflicting_history_suppresses_failure_reason_even_outside_timeline_page(history, conflict, transport):
    seed(history, "conflict", receipt=receipt("conflict") if transport else None, transport=transport)
    seed(history, "unrelated", receipt=receipt("unrelated"))
    with Session(history.engine) as session, session.begin():
        session.add_all([
            OrderStatus(order_id="conflict", timestamp=1700000000001, status=conflict),
            OrderStatus(order_id="conflict", timestamp=1700000000100, status="OrderFailure"),
        ])

    rows = {item["id"]: item for item in history.orders()["items"]}
    assert rows["conflict"]["failure_reason"] is None
    assert rows["conflict"]["exchange_error_code"] is None
    assert rows["unrelated"]["failure_reason"] == "exchange_insufficient_funds"
    detail = history.order("conflict", timeline_limit=1)
    assert detail["timeline_truncated"]
    assert [item["status"] for item in detail["timeline"]] == ["OrderFailure"]
    assert detail["order"] == rows["conflict"]


@pytest.mark.parametrize("transport", [True, False])
def test_pending_and_failure_history_allow_consistent_rejection_evidence(history, transport):
    seed(history, "order", receipt=receipt("order") if transport else None, transport=transport)
    with Session(history.engine) as session, session.begin():
        session.add_all([
            OrderStatus(order_id="order", timestamp=1700000000001, status="PendingBuy"),
            OrderStatus(order_id="order", timestamp=1700000000100, status="OrderFailure"),
        ])
    item, = history.orders()["items"]
    assert item["side"] == "BUY"
    assert item["failure_reason"] == ("exchange_insufficient_funds" if transport else "prepared_no_transport")
    assert item["exchange_error_code"] == ("51008" if transport else None)
    assert history.order("order", timeline_limit=1)["order"] == item


def test_order_page_query_count_is_bounded(history):
    for index in range(5):
        identity = f"order-{index}"
        seed(history, identity, receipt=receipt(identity))
    counts = []

    def count(*args):
        counts.append(1)

    event.listen(history.engine, "before_cursor_execute", count)
    try:
        first = history.orders(limit=1)
        small = len(counts)
        counts.clear()
        rest = history.orders(limit=100, cursor=first["next_cursor"])
        assert len(counts) == small <= 3
        assert len(rest["items"]) == 4
        assert all(row["failure_reason"] == "exchange_insufficient_funds" for row in rest["items"])
    finally:
        event.remove(history.engine, "before_cursor_execute", count)
