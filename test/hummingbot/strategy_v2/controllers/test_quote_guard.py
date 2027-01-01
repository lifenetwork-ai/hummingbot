from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
from hummingbot.core.data_type.order_book import OrderBook
from hummingbot.core.data_type.order_book_row import OrderBookRow
from hummingbot.core.order_submission_guard import admission_snapshot
from hummingbot.strategy_v2.utils.quote_guard import QuoteGuard, QuoteGuardConfig, SidewaysRange, observe_market


def policy(**updates):
    return QuoteGuardConfig(enabled=True, max_deviation_bps="200", resume_deviation_bps="100",
                            recovery_delay_seconds="2", **updates)


def book(bids=((99, 20),), asks=((101, 20),), timestamp=1000):
    result = OrderBook()
    result.apply_snapshot([OrderBookRow(p, q, timestamp) for p, q in bids], [OrderBookRow(p, q, timestamp) for p, q in asks], timestamp)
    return result


def order(identity="own", side=TradeType.BUY, price="99", amount="10", state=OrderState.OPEN,
          filled="0", exchange_id="exchange", updated_at=998):
    result = InFlightOrder(identity, "LIFE-USDT", OrderType.LIMIT_MAKER, side, Decimal(amount), 997,
                           Decimal(price), exchange_id, state)
    result.executed_amount_base = Decimal(filled)
    result.last_update_timestamp = updated_at
    return result


def observation(orders=(), bids=((99, 20),), asks=((101, 20),), timestamp=1000, now=1000, **limits):
    connector = SimpleNamespace(name="okx", in_flight_orders={o.client_order_id: o for o in orders},
                                _order_tracker=SimpleNamespace(cached_orders={}, lost_orders={}))
    return observe_market(connector, book(bids, asks, timestamp), "LIFE-USDT", now=now,
                          max_age_seconds=10, max_levels=limits.get("max_levels", 5), max_orders=limits.get("max_orders", 20))


def ready_guard(reference="100"):
    guard = QuoteGuard(policy())
    guard.evaluate(observation(), Decimal(reference), 0, sample=True)
    result = guard.evaluate(observation(timestamp=1002, now=1002), Decimal(reference), 2, sample=True)
    assert result["ready"]
    return guard


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-1", "0"])
def test_invalid_deviation_threshold_rejected(value):
    with pytest.raises(ValidationError):
        QuoteGuardConfig(enabled=True, max_deviation_bps=value, resume_deviation_bps="0")


@pytest.mark.parametrize("values", [{}, {"max_deviation_bps": "100"},
                                    {"max_deviation_bps": "100", "resume_deviation_bps": "100"},
                                    {"max_deviation_bps": "100", "resume_deviation_bps": "200"}])
def test_enabled_guard_requires_explicit_ordered_thresholds(values):
    with pytest.raises(ValidationError):
        QuoteGuardConfig(enabled=True, **values)


@pytest.mark.parametrize("reference,ready", [("102", True), ("102.0000001", False), ("98", True), ("97.9999999", False)])
def test_deviation_equality_is_allowed_exceedance_blocks(reference, ready):
    result = ready_guard().evaluate(observation(timestamp=1003, now=1003), Decimal(reference), 3)
    assert result["ready"] is ready
    if not ready:
        assert result["reason_code"] == "reference_deviation"


@pytest.mark.parametrize("bids,asks,detail", [([], [], "empty_or_filtered_depth"),
                                              ([(99, 10)], [], "empty_or_filtered_depth"),
                                              ([(99, 10)], [(101, 10)], "empty_or_filtered_depth"),
                                              ([(99, 9)], [(101, 10)], "inconsistent_own_depth")])
def test_empty_own_only_and_insufficient_own_depth_are_unavailable(bids, asks, detail):
    value = observation([order()], bids=bids, asks=asks)
    assert value.market_mid is None and value.detail == detail


def test_known_remainder_is_removed_and_traversal_is_bounded():
    value = observation([order()], bids=[(99, 10), (98, 20)])
    assert value.market_mid == Decimal("99.5")
    assert value.quality == "known_order_filtered"
    assert observation([order()], bids=[(99, 10), (98, 20)], max_levels=1).market_mid is None


@pytest.mark.parametrize("state,filled,exchange_id", [(OrderState.PENDING_CREATE, "0", None),
                                                      (OrderState.PENDING_CANCEL, "0", "exchange"), (OrderState.PARTIALLY_FILLED, "2", "exchange")])
def test_transition_or_partial_fill_uses_full_original_quantity_not_smaller_private_remainder(state, filled, exchange_id):
    own = order(state=state, filled=filled, exchange_id=exchange_id)
    assert observation([own], bids=[(99, 10)]).market_mid is None
    assert observation([own], bids=[(99, 10), (98, 20)]).market_mid == Decimal("99.5")
    assert observation([own], bids=[(99, 100)]).market_mid == Decimal("100")


@pytest.mark.parametrize('state', [OrderState.PENDING_CREATE, OrderState.FAILED])
def test_proven_local_sell_cannot_mask_external_depth_or_restart_guard_recovery(state):
    own = order(side=TradeType.SELL, price='101', amount='20', state=state, exchange_id=None)
    own._managed_before_transport = True
    guard = ready_guard()
    local = observation([own], timestamp=1003, now=1003)
    assert guard.evaluate(local, Decimal('100'), 3, sample=True)['ready']
    own._managed_before_transport = False
    possibly_sent = observation([own], timestamp=1004, now=1004)
    assert not guard.evaluate(possibly_sent, Decimal('100'), 4, sample=True)['ready']


def test_dispatch_depth_excludes_only_the_current_unsent_object_until_the_gate_exits():
    from contextvars import copy_context

    local = order(state=OrderState.PENDING_CREATE, exchange_id=None)
    other = order(state=OrderState.PENDING_CREATE, exchange_id=None)
    local._managed_before_transport = False

    def midpoint(item):
        return observation([item], bids=[(99, 10)]).market_mid

    assert midpoint(local) is None
    with admission_snapshot(local, dispatch=True):
        assert midpoint(local) == Decimal('100')
        assert midpoint(other) is None  # Same client ID can have separate tracker evidence.
        local.executed_amount_base = Decimal('1')
        assert midpoint(local) is None
        local.executed_amount_base = Decimal('0')
        inherited = copy_context()
    assert midpoint(local) is None
    assert inherited.run(midpoint, local) is None
    assert local._managed_before_transport is False


def test_proven_local_quote_cannot_hide_uncertain_tracker_evidence():
    local = order(state=OrderState.PENDING_CREATE, exchange_id=None)
    local._managed_before_transport = True
    uncertain = order(state=OrderState.FAILED, exchange_id=None)
    connector = SimpleNamespace(name='okx', in_flight_orders={'own': local},
                                _order_tracker=SimpleNamespace(cached_orders={}, lost_orders={'own': uncertain}))
    value = observe_market(connector, book(bids=[(99, 10)]), 'LIFE-USDT', now=1000, max_age_seconds=10,
                           max_levels=5, max_orders=1)
    assert value.market_mid is None
    assert observation([local, order('second')], max_orders=1).market_mid == Decimal('100')


def test_proven_unsent_failures_do_not_exhaust_the_venue_order_budget():
    limit = QuoteGuardConfig().max_own_orders
    cached = {}
    for index in range(limit + 1):
        local = order(str(index), state=OrderState.FAILED, exchange_id=None)
        local._managed_before_transport = True
        cached[local.client_order_id] = local
    connector = SimpleNamespace(name='okx', in_flight_orders={},
                                _order_tracker=SimpleNamespace(cached_orders=cached, lost_orders={}))
    value = observe_market(connector, book(), 'LIFE-USDT', now=1000, max_age_seconds=10,
                           max_levels=5, max_orders=limit)
    assert value.market_mid == Decimal('100') and value.detail is None


def test_book_before_private_ack_masks_ambiguous_price_and_missing_competitive_own_level_blocks():
    assert observation([order(updated_at=1000)], bids=[(99, 10)]).market_mid is None
    assert observation([order(price="100")], bids=[(99, 100)]).detail == "inconsistent_own_depth"


def test_ready_guard_recovers_from_own_depth_skew_on_two_newer_public_books():
    guard = ready_guard()
    own = order(price='100')
    inconsistent = observation([own], bids=[(99, 100)], timestamp=1003, now=1003)
    blocked = guard.evaluate(inconsistent, Decimal('100'), 3)
    assert not blocked['ready'] and blocked['detail'] == 'inconsistent_own_depth'
    # A private fill can make the same public book look consistent.
    own.current_state = OrderState.PARTIALLY_FILLED
    own.executed_amount_base = Decimal('1')
    corrected = observation([own], bids=[(99, 100)], timestamp=1003, now=1003)
    assert guard.evaluate(corrected, Decimal('100'), 3.1, sample=True)['recovery_valid_samples'] == 0

    first = observation([own], bids=[(99, 100)], timestamp=1004, now=1004)
    assert not guard.evaluate(first, Decimal('100'), 4, sample=True)['ready']
    same_version = observation([own], bids=[(99, 101)], timestamp=1004, now=1004)
    assert guard.evaluate(same_version, Decimal('100'), 4.1, sample=True)['recovery_valid_samples'] == 1
    second = observation([own], bids=[(99, 100)], timestamp=1005, now=1005)
    assert not guard.evaluate(second, Decimal('100'), 5)['ready']
    assert guard.evaluate(second, Decimal('100'), 5, sample=True)['ready']


@pytest.mark.parametrize('interruption', ['cold_start', 'stale_book', 'deviation', 'outside_resume_band'])
def test_own_depth_skew_does_not_shorten_other_guard_recoveries(interruption):
    guard = QuoteGuard(policy()) if interruption == 'cold_start' else ready_guard()
    inconsistent = observation([order(price='100')], bids=[(99, 100)], timestamp=1003, now=1003)
    assert not guard.evaluate(inconsistent, Decimal('100'), 3)['ready']
    if interruption == 'stale_book':
        guard.evaluate(observation(timestamp=980), Decimal('100'), 4)
    elif interruption in ('deviation', 'outside_resume_band'):
        reference = Decimal('110' if interruption == 'deviation' else '101.5')
        assert not guard.evaluate(observation(timestamp=1004, now=1004), reference, 4)['ready']
    assert not guard.evaluate(observation(timestamp=1005, now=1005), Decimal('100'), 5, sample=True)['ready']
    assert not guard.evaluate(observation(timestamp=1006, now=1006), Decimal('100'), 6, sample=True)['ready']
    assert guard.evaluate(observation(timestamp=1007, now=1007), Decimal('100'), 7, sample=True)['ready']


def test_cached_fill_and_lost_orders_are_included_in_own_price_uncertainty():
    connector = SimpleNamespace(name="okx", in_flight_orders={}, _order_tracker=SimpleNamespace(
        cached_orders={"filled": order(state=OrderState.FILLED, filled="10")}, lost_orders={}))
    assert observe_market(connector, book(bids=[(99, 10)]), "LIFE-USDT", now=1000, max_age_seconds=10,
                          max_levels=5, max_orders=20).market_mid is None
    connector._order_tracker.cached_orders = {}
    connector._order_tracker.lost_orders = {"lost": order(state=OrderState.FAILED)}
    assert observe_market(connector, book(bids=[(99, 10)]), "LIFE-USDT", now=1000, max_age_seconds=10,
                          max_levels=5, max_orders=20).market_mid is None


def test_stale_book_and_own_order_limit_block_without_unbounded_scan():
    assert observation(timestamp=980).detail == "stale_book"
    assert observation([order(str(i)) for i in range(3)], max_orders=2).detail == "own_order_limit"


def test_recovery_uses_elapsed_time_and_new_public_observations_not_readiness_call_count():
    guard = ready_guard()
    assert not guard.evaluate(observation(), Decimal("110"), 3)["ready"]
    good = observation(timestamp=1004, now=1004)
    for _ in range(100):
        assert not guard.evaluate(good, Decimal("100"), 100)["ready"]
    assert not guard.evaluate(good, Decimal("100"), 4, sample=True)["ready"]
    assert not guard.evaluate(good, Decimal("100"), 10, sample=True)["ready"]
    assert guard.evaluate(observation(timestamp=1011, now=1011), Decimal("100"), 11, sample=True)["ready"]


@pytest.mark.parametrize('book_age, ready', [(1, True), (11, False)])
def test_recovery_deadline_checks_the_latest_book_without_requiring_a_third_sample(book_age, ready):
    guard = QuoteGuard(policy())
    reference = Decimal('100')
    guard.evaluate(observation(), reference, 0, sample=True)
    second = observation(timestamp=1001, now=1001)
    assert guard.evaluate(second, reference, 1, sample=True)['recovery_valid_samples'] == 2
    assert guard.blocked
    latest = observation(timestamp=1001, now=1001 + book_age)
    assert not guard.evaluate(latest, reference, 2)['ready']
    assert guard.evaluate(latest, reference, 2, sample=True)['ready'] is ready


def test_recovery_requires_tighter_threshold_and_invalid_sample_resets_delay():
    guard = ready_guard()
    guard.evaluate(observation(), Decimal("110"), 3)
    assert not guard.evaluate(observation(timestamp=1004, now=1004), Decimal("101.5"), 4, sample=True)["ready"]
    guard.evaluate(observation(timestamp=1005, now=1005), Decimal("100"), 5, sample=True)
    guard.evaluate(observation(timestamp=989), Decimal("100"), 6)
    assert not guard.evaluate(observation(timestamp=1007, now=1007), Decimal("100"), 7, sample=True)["ready"]
    assert guard.evaluate(observation(timestamp=1009, now=1009), Decimal("100"), 9, sample=True)["ready"]


def test_manual_range_checks_observed_market_with_tighter_resume_band():
    limits = SidewaysRange(lower_price="90", upper_price="110", resume_lower_price="95", resume_upper_price="105")
    guard = QuoteGuard(policy(), limits)
    guard.evaluate(observation(), Decimal("100"), 0, sample=True)
    guard.evaluate(observation(timestamp=1002, now=1002), Decimal("100"), 2, sample=True)
    result = guard.evaluate(observation(bids=[(110, 10)], asks=[(112, 10)]), Decimal("111"), 3)
    assert result["reason_code"] == "sideways_breakout"
    assert not guard.evaluate(observation(bids=[(108, 10)], asks=[(110, 10)], timestamp=1004, now=1004),
                              Decimal("109"), 4, sample=True)["ready"]


@pytest.mark.parametrize("values", [dict(lower_price="100", upper_price="90", resume_lower_price="95", resume_upper_price="99"),
                                    dict(lower_price="90", upper_price="110", resume_lower_price="89", resume_upper_price="105"),
                                    dict(lower_price="90", upper_price="110", resume_lower_price="95", resume_upper_price="110"),
                                    dict(lower_price="NaN", upper_price="110", resume_lower_price="95", resume_upper_price="105")])
def test_manual_range_rejects_invalid_or_non_tighter_bounds(values):
    with pytest.raises(ValidationError):
        SidewaysRange(**values)


@pytest.mark.parametrize("mid", [90, 110])
def test_manual_outer_range_equality_is_permitted_after_admission(mid):
    guard = ready_guard()
    guard.sideways_range = SidewaysRange(lower_price="90", upper_price="110", resume_lower_price="95", resume_upper_price="105")
    assert guard.evaluate(observation(bids=[(mid - 1, 10)], asks=[(mid + 1, 10)]), Decimal(mid), 3)["ready"]


def test_rounding_noise_is_not_external_liquidity():
    value = observation([order(amount="999999999999999999")], bids=[(99, 10**18)])
    assert value.market_mid is None


@pytest.mark.parametrize('side', [TradeType.BUY, TradeType.SELL])
def test_downward_double_rounding_of_own_quantity_keeps_real_outside_depth(side):
    # Actual observed 5,091.6496 contracts at ctVal=.01: native book rows
    # contain 50.916495999999995 while the order ledger retains 50.916496.
    amount = Decimal('50.916496')
    projected = float('5091.6496') * .01
    own = order(side=side, price='99' if side == TradeType.BUY else '101', amount=str(amount))
    bids = [(99, projected), (98, 20)] if side == TradeType.BUY else [(99, 20)]
    asks = [(101, projected), (102, 20)] if side == TradeType.SELL else [(101, 20)]
    value = observation([own], bids=bids, asks=asks)
    assert value.market_mid == Decimal('99.5' if side == TradeType.BUY else '100.5')
    own_only = observation([own], bids=bids[:1], asks=asks[:1])
    assert own_only.market_mid is None
    # A real deficit outside floating-point noise remains inconsistent.
    if side == TradeType.BUY:
        bids[0] = (99, float(amount - Decimal('.0001')))
    else:
        asks[0] = (101, float(amount - Decimal('.0001')))
    assert observation([own], bids=bids, asks=asks).detail == 'inconsistent_own_depth'


def test_crossed_and_mutating_book_are_unavailable():
    connector = SimpleNamespace(name="okx", in_flight_orders={})
    crossed = SimpleNamespace(snapshot_uid=1000, last_diff_uid=1000,
                              bid_entries=lambda: iter([SimpleNamespace(price=102, amount=10)]),
                              ask_entries=lambda: iter([SimpleNamespace(price=101, amount=10)]))
    assert observe_market(connector, crossed, "LIFE-USDT", now=1000, max_age_seconds=10,
                          max_levels=5, max_orders=20).detail == "crossed_book"

    def changing():
        crossed.last_diff_uid += 1
        return iter([SimpleNamespace(price=99, amount=10)])
    crossed.bid_entries = changing
    assert observe_market(connector, crossed, "LIFE-USDT", now=1000, max_age_seconds=10,
                          max_levels=5, max_orders=20).detail == "inconsistent_observation"


def test_restart_does_not_inherit_a_previously_recovered_gate():
    ready_guard()
    new = QuoteGuard(policy())
    for _ in range(100):
        assert not new.evaluate(observation(), Decimal("100"), 100)["ready"]
    assert not new.evaluate(observation(), Decimal("100"), 100, sample=True)["ready"]


def test_same_public_book_with_private_changes_is_not_a_second_recovery_sample():
    guard = QuoteGuard(policy())
    guard.evaluate(observation(), Decimal("100"), 0, sample=True)
    # Private acknowledgements alone cannot satisfy two independent book samples.
    assert not guard.evaluate(observation([order(amount="1")]), Decimal("100"), 100, sample=True)["ready"]


def test_guard_http_contract_uses_decimal_strings_and_utc_timestamps():
    from hummingbot.cli.admin_models import QuoteGuardStatus
    result = ready_guard().evaluate(observation(timestamp=1003, now=1003), Decimal("100"), 3)
    body = QuoteGuardStatus.model_validate(result).model_dump(mode="json")
    assert body["market_mid"] == "100.0" or body["market_mid"] == "100"
    assert body["book_observed_at"].endswith("Z")
    assert body["evaluated_at"].endswith("Z")


@pytest.mark.parametrize('persistent', [True, False])
def test_recheck_torn_observation_once_without_bypassing_a_persistent_conflict(monkeypatch, persistent):
    from hummingbot.strategy_v2.utils import quote_guard

    reads = 0
    original = quote_guard._orders

    def changing_orders(*args):
        nonlocal reads
        reads += 1
        if reads % 2 == 0 and (persistent or reads == 2):
            return (object(),)
        return original(*args)

    monkeypatch.setattr(quote_guard, '_orders', changing_orders)
    result = observation()
    assert reads == 4
    if persistent:
        assert result.detail == 'inconsistent_observation' and result.market_mid is None
    else:
        assert result.market_mid == Decimal('100')


def test_own_depth_recovery_uses_two_distinct_okx_updates_within_one_second():
    from hummingbot.connector.exchange.okx.okx_api_order_book_data_source import OkxSpotOrderBook
    from hummingbot.core.data_type.order_book_message import OrderBookMessage, OrderBookMessageType

    guard = ready_guard()
    connector = SimpleNamespace(name='okx', in_flight_orders={'own': order(price='100')})
    market = OkxSpotOrderBook()
    levels = dict(trading_pair='LIFE-USDT', update_id=1003, bids=[(99, 20)], asks=[(101, 20)])
    market.restore_from_snapshot_and_diffs(OrderBookMessage(OrderBookMessageType.SNAPSHOT, levels, 1003.1), [])

    def evaluate(now):
        observed = observe_market(connector, market, 'LIFE-USDT', now=now, max_age_seconds=1, max_levels=5, max_orders=20)
        return guard.evaluate(observed, Decimal('100'), now, sample=True)

    assert evaluate(1003.1)['detail'] == 'inconsistent_own_depth'
    connector.in_flight_orders.clear()
    assert evaluate(1003.15)['recovery_valid_samples'] == 0
    for stamp in (1003.2, 1003.2):
        market.apply_diff_message(OrderBookMessage(OrderBookMessageType.DIFF, levels, stamp))
        assert evaluate(stamp)['recovery_valid_samples'] == 1
    market.apply_diff_message(OrderBookMessage(OrderBookMessageType.DIFF, levels, 1003.3))
    assert evaluate(1003.3)['ready']


@pytest.mark.parametrize('change', ['book', 'tracker', 'none', 'keeps_moving'])
@pytest.mark.parametrize('bid', [98, 99])
def test_recheck_own_depth_only_if_snapshot_moved_during_scan(change, bid):
    # A missing competitive price and a smaller public quantity both require a stable snapshot.
    own = order()
    connector = SimpleNamespace(name='okx', in_flight_orders={'own': own})
    calls = []

    def bids():
        calls.append(True)
        if change == 'keeps_moving' or change == 'book' and len(calls) == 1:
            sample.last_diff_uid += 1
        if change == 'tracker':
            connector.in_flight_orders.clear()
        return [OrderBookRow(99 if len(calls) > 1 else bid, 20 if len(calls) > 1 else 9, 1000)]

    sample = SimpleNamespace(snapshot_uid=1000, last_diff_uid=1000, bid_entries=bids,
                             ask_entries=lambda: [OrderBookRow(101, 20, 1000)])
    result = observe_market(connector, sample, 'LIFE-USDT', now=1002, max_age_seconds=10, max_levels=5, max_orders=10)
    assert len(calls) == (1 if change == 'none' else 2)
    if change == 'none':
        assert result.detail == 'inconsistent_own_depth' and result.market_mid is None
    elif change == 'keeps_moving':
        assert result.detail == 'inconsistent_observation' and result.market_mid is None
    else:
        assert result.market_mid == 100


@pytest.mark.parametrize("side", [TradeType.BUY, TradeType.SELL])
@pytest.mark.parametrize("phase", ["active", "pending"])
def test_native_full_fill_in_proof_masks_only_its_own_quantity(side, phase):
    from hummingbot.core.automatic_recovery import observe_managed_update
    from hummingbot.core.data_type.in_flight_order import OrderUpdate

    buy = side == TradeType.BUY
    own = order(side=side, price="100")
    setattr(own, f"_terminal_proof_{phase}", True)
    row = dict(clOrdId=own.client_order_id, ordId=own.exchange_order_id, instId=own.trading_pair,
               side=side.name.lower(), ordType="post_only", tdMode="cash", sz="10", px="100",
               state="filled", accFillSz="10", uTime="999900")
    update = OrderUpdate(own.trading_pair, 999.9, OrderState.FILLED, own.client_order_id, own.exchange_order_id,
                         misc_updates={"venue_order": row})
    observe_managed_update(SimpleNamespace(name="okx"), own, update)
    for quantity in (0, 4, 10):
        rows = [(100, quantity)] if quantity else []
        view = observation([own], **({"bids": rows + [(99, 20)]} if buy else {"asks": rows + [(101, 20)]}))
        assert view.market_mid == 100 and view.detail == "conservative_own_quantity_bound"
        assert (view.external_bid_quote, view.external_ask_quote) == (1980, 2020)
    assert own.current_state == OrderState.OPEN and own.executed_amount_base == 0
    alone = observation([own], **({"bids": [(100, 10)]} if buy else {"asks": [(100, 10)]}))
    assert alone.market_mid is None and not alone.bootstrap_eligible
    peer = order(identity="peer", side=side, price="100", exchange_id="other", amount="3")
    for qty in (0, 2, 3):
        rows = [(100, qty)] if qty else []
        view = observation([own, peer], **({"bids": rows + [(99, 20)]} if buy else {"asks": rows + [(101, 20)]}))
        if qty < 3:
            assert view.detail == "inconsistent_own_depth"
        else:
            assert view.market_mid == 100


@pytest.mark.parametrize("case", ["no_proof", "no_observation", "wrong_id", "partial", "short", "conflict",
                                  "unresolved", "expired", "regressed", "future"])
def test_missing_stable_depth_still_blocks_without_current_correlated_full_fill(case):
    from hummingbot.core.okx_fill_proof import order_evidence

    own = order(price="100")
    own._terminal_proof_pending = case != "no_proof"
    evidence = order_evidence(own)
    if case != "no_observation":
        evidence.observe({"ordId": "other" if case == "wrong_id" else "exchange",
                          "uTime": "1010000" if case == "future" else "999900"},
                         OrderState.PARTIALLY_FILLED if case == "partial" else OrderState.FILLED,
                         Decimal(9) if case == "short" else own.amount)
    if case == "conflict":
        evidence.conflicts += 1
    if case == "unresolved":
        evidence.unresolved_ids.add("unknown")
    if case == "regressed":
        own.last_venue_update_ms = 999950
    now = 1011 if case == "expired" else 1000
    assert observation([own], now=now, timestamp=now).detail == "inconsistent_own_depth"


def test_full_fill_conflict_during_book_scan_invalidates_the_visibility_hint():
    from hummingbot.core.okx_fill_proof import order_evidence

    own = order(price="100")
    own._terminal_proof_active = True
    evidence = order_evidence(own)
    evidence.observe({"ordId": "exchange", "uTime": "999900"}, OrderState.FILLED, own.amount)
    connector = SimpleNamespace(name="okx", in_flight_orders={"own": own})

    def bids():
        evidence.conflicts += 1
        return [OrderBookRow(99, 20, 1000)]

    sample = SimpleNamespace(snapshot_uid=1000, last_diff_uid=1000, bid_entries=bids,
                             ask_entries=lambda: [OrderBookRow(101, 20, 1000)])
    view = observe_market(connector, sample, own.trading_pair, now=1000, max_age_seconds=10, max_levels=5, max_orders=10)
    assert view.market_mid is None and view.detail == "inconsistent_own_depth"


@pytest.mark.parametrize('own_depth', [True, False])
def test_admitted_book_gap_in_outer_band_requires_fresh_samples_and_full_delay(own_depth):
    guard = ready_guard()
    ref = Decimal('101.42574')
    gap = (observation([order(price='100')], bids=[(99, 100)], timestamp=1003, now=1003)
           if own_depth else observation(bids=[], timestamp=1003, now=1003))
    assert not guard.evaluate(gap, ref, 3)['ready']
    assert not guard.evaluate(gap, ref, 3.1, sample=True)['ready']
    for ts, now, samples in [(1003, 3.2, 0), (1004, 4, 1), (1004, 4.5, 1), (1005, 5, 2)]:
        state = guard.evaluate(observation(timestamp=ts, now=ts), ref, now, sample=True)
        assert not state['ready'] and state['recovery_valid_samples'] == samples
    fresh = observation(timestamp=1006, now=1006)
    assert not guard.evaluate(fresh, ref, 6)['ready']
    assert guard.evaluate(fresh, ref, 6, sample=True)['ready']


@pytest.mark.parametrize('interruption', ['cold', 'price', 'price_after_gap', 'stale', 'explicit_reset'])
def test_book_gap_cannot_clear_strict_recovery(interruption):
    guard = QuoteGuard(policy()) if interruption == 'cold' else ready_guard()
    if interruption == 'price':
        guard.evaluate(observation(), Decimal('103'), 2.5)
    guard.evaluate(observation(bids=[], timestamp=1003, now=1003), Decimal('100'), 3)
    if interruption == 'price_after_gap':
        guard.evaluate(observation(timestamp=1004, now=1004), Decimal('103'), 4)
    if interruption == 'stale':
        guard.evaluate(observation(timestamp=980), Decimal('100'), 4)
    if interruption == 'explicit_reset':
        guard.invalidate()
    for ts in range(1005, 1010):
        assert not guard.evaluate(observation(timestamp=ts, now=ts), Decimal('101.5'), ts - 1000, sample=True)['ready']


@pytest.mark.parametrize('qualified_first', [False, True])
def test_long_gap_requires_inner_band_even_after_one_good_book(qualified_first):
    guard = QuoteGuard(policy(), max_gap_seconds=3)
    ref = Decimal('100')
    guard.evaluate(observation(), ref, 0, sample=True)
    assert guard.evaluate(observation(timestamp=1002, now=1002), ref, 2, sample=True)['ready']
    assert not guard.evaluate(observation(bids=[], timestamp=1003, now=1003), ref, 3)['ready']
    if qualified_first:
        guard.evaluate(observation(timestamp=1004, now=1004), ref, 4, sample=True)
    for now in range(8, 12):
        fresh = observation(timestamp=1000 + now, now=1000 + now)
        assert not guard.evaluate(fresh, Decimal('101.5'), now, sample=True)['ready']
