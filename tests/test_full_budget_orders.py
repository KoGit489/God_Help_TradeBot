"""Full-budget paper sizing, verified at the Webull payload and fill boundaries."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from god_help_tradebot.monitor import LoopSummary
from god_help_tradebot.paper import OrderSide, OrderStatus, OrderType
from god_help_tradebot.recorder import SessionRecorder
from god_help_tradebot.state import EquityPerformanceStore
from test_allocation_boundaries import BUDGET, SYMBOL, book, campaign, poll
from test_execution_guard import events, fixture
from test_exits import assert_bracketed
from test_paper import _FakeResponse


def connected(tmp_path, fallback, side, displayed=1530):
    loop, _, api, clock = fixture(tmp_path)
    if fallback:
        clock[0] = clock[0].replace(minute=45)
    loop.recorder = SessionRecorder(tmp_path / "data")
    loop.broker.get_buying_power = lambda: BUDGET

    def quote(symbol):
        current = book(clock[0], size=displayed)
        return replace(current, bid_volume=Decimal(displayed)) if side is OrderSide.SHORT else current

    loop.broker.get_execution_quote = quote
    return loop, api, clock


def submit(loop, side, fallback, summary, *, original=BUDGET):
    with loop._record_selection():
        assert loop._spread_ok_at_entry(SYMBOL, summary, stage="validate")
        return loop._submit_execution_order(SYMBOL, side, 199_999, OrderType.MARKET, summary,
                                            entry=True, trading_session="CORE", fallback=fallback,
                                            campaign_value=float(original))


@pytest.mark.parametrize("fallback", [True, False])
@pytest.mark.parametrize("side", [OrderSide.BUY, OrderSide.SHORT])
@pytest.mark.parametrize("denials", [0, 1, 2, 6])
def test_actual_sdk_request_ignores_displayed_quantity_and_halves_on_size_refusal_only(
        tmp_path, fallback, side, denials):
    loop, api, clock = connected(tmp_path, fallback, side)
    attempts = []
    place = api.place_order

    def place_order(account_id, orders):
        payload, = orders
        attempts.append(payload)
        if len(attempts) <= denials:
            clock[0] += timedelta(seconds=1)
            code = "OPENAPI_ORDER_QUANTITY_EXCEED_LIMIT" if len(attempts) % 2 else "OPENAPI_ORDER_RISK_RULE_SHARES"
            return _FakeResponse({"error_code": code}, 417)
        return place(account_id, orders)

    api.place_order = place_order
    summary = LoopSummary()
    order = submit(loop, side, fallback, summary)
    expected = [199_999, 99_999, 49_999, 24_999, 12_499, 6_249, 3_124][:denials+1]
    assert [int(p["quantity"]) for p in attempts] == expected
    assert all(p["side"] == side.value and p["support_trading_session"] == "CORE" for p in attempts)
    assert len({p["client_order_id"] for p in attempts}) == len(expected)
    assert [r["event"] for r in events(tmp_path)] == ["intent", "rejected"] * denials + ["intent", "accepted"]
    assert order.quantity == expected[-1] and order.status is OrderStatus.OPEN
    assert sum(e.kind == "share_limit_retry" for e in summary.events) == denials
    sizing = loop._entry_sizing
    assert sizing["depth_capped"] is False and sizing["displayed"] == 1530 and sizing["sent"] == expected[-1]
    assert sizing["headroom_ok"] and sizing["full_allocation"]
    saved = EquityPerformanceStore(loop.performance_store.path, "cfg-1").data
    assert not saved["active"] and not saved["fills"]  # accepted is not filled
    assert saved["allocation"]["chunk_limit"] == expected[-1]
    assert saved["allocation"]["entry_reduced"] is bool(denials)


@pytest.mark.parametrize("status,code,uncertain", [
    (417, "OPENAPI_NO_BORROW", False),
    (417, "OPENAPI_INSUFFICIENT_BUYING_POWER", False),
    (417, "INSUFFICIENT_FUNDS", False),
    (417, "NO_BORROW", False),
    (417, "", False),
    (429, "OPENAPI_ORDER_RISK_RULE_SHARES", False),
    (503, "OPENAPI_ORDER_RISK_RULE_SHARES", True),
    (200, "OPENAPI_ORDER_RISK_RULE_SHARES", True),
])
def test_no_halving_on_other_refusals_or_uncertain_receipts(tmp_path, status, code, uncertain):
    loop, api, _ = connected(tmp_path, True, OrderSide.SHORT, displayed=1)
    attempts = []

    def failed(account, orders):
        attempts.extend(orders)
        message = "maximum quantity available to borrow is zero" if "BORROW" in code else "maximum quantity for available balance 99"
        return _FakeResponse({"error_code": code, "message": message}, status)

    api.place_order = failed
    summary = LoopSummary()
    with pytest.raises((RuntimeError, ValueError)):
        submit(loop, OrderSide.SHORT, True, summary)
    assert [p["quantity"] for p in attempts] == ["199999"]
    assert not any(e.kind == "share_limit_retry" for e in summary.events)
    assert loop._chunk_limit(SYMBOL) == 199_999
    assert bool(loop.performance_store.data.get("submission_uncertain")) is uncertain


def test_only_explicit_per_order_wording_can_replace_a_missing_code(tmp_path):
    loop, api, _ = connected(tmp_path, True, OrderSide.BUY)
    accepted = api.place_order
    sizes = []

    def place(account, orders):
        sizes.append(int(orders[0]["quantity"]))
        if len(sizes) == 1:
            return _FakeResponse({"message": "maximum quantity value allowed per order: 100000"}, 417)
        return accepted(account, orders)

    api.place_order = place
    submit(loop, OrderSide.BUY, True, LoopSummary())
    assert sizes == [199_999, 99_999]


@pytest.mark.parametrize("side", [OrderSide.BUY, OrderSide.SHORT])
@pytest.mark.parametrize("power,original,expected", [
    (1320, 1320, 980), (900000, 1320, 1000), (900000, 900000, 199_999)
])
def test_affordability_and_frozen_budget_still_bind_with_one_displayed_share(
        tmp_path, side, power, original, expected):
    loop, api, _ = connected(tmp_path, False, side, displayed=1)
    loop.broker.get_buying_power = lambda: power
    order = submit(loop, side, False, LoopSummary(), original=original)
    assert order.quantity == expected == int(api.placed[0][1][0]["quantity"])
    assert loop._chunk_limit(SYMBOL) == 199_999


@pytest.mark.parametrize("size", [0, "0.9", "-1", "NaN", "Infinity"])
def test_unusable_execution_book_still_blocks_orders(tmp_path, size):
    loop, api, _ = connected(tmp_path, False, OrderSide.BUY, displayed=size)
    with pytest.raises(ValueError):
        loop._submit_execution_order(SYMBOL, OrderSide.BUY, 199_999, OrderType.MARKET, LoopSummary(),
                                     entry=True, trading_session="CORE", campaign_value=float(BUDGET))
    assert not api.placed and not loop.performance_store.data["orders"]


@pytest.mark.parametrize("fallback", [True, False])
@pytest.mark.parametrize("short", [True, False])
def test_full_campaign_uses_original_budget_and_protects_partial_remainders(tmp_path, short, fallback):
    loop, broker, ledger, now = campaign(tmp_path, short=short, fallback=fallback)
    sizes = [199_999]
    for _ in range(12):
        now[0] += timedelta(seconds=1)
        current = book(now[0], size=1)
        broker.process_quote(current)
        result = poll(loop)
        assert_bracketed(loop, broker, SYMBOL)
        trade = ledger.data["active"][SYMBOL]
        used = Decimal(trade["entry_notional"])
        assert used <= BUDGET and not trade["exit_quantity"]
        if not ledger.data["allocation"]:
            break
        entry, = result.entries
        assert not any(e.kind == "share_limit_retry" for e in result.events)
        sizes.append(entry.quantity)
    assert not ledger.data["allocation"] and not ledger.data["paused"]
    assert sizes[:3] == [199_999, 199_998, 199_997]
    assert sum(sizes) == trade["entry_quantity"] == abs(broker.get_position(SYMBOL).quantity)
    assert len(sizes) == trade["entry_chunks"]
    assert BUDGET - used < 2
    assert "remainder" in trade["allocation_stop_reason"]


@pytest.mark.parametrize("side", [OrderSide.BUY, OrderSide.SHORT])
@pytest.mark.parametrize("fallback", [True, False])
def test_initial_partial_is_protected_and_remainder_canceled_at_exit_price(tmp_path, side, fallback):
    loop, api, clock = connected(tmp_path, fallback, side)
    loop.allow_entries = True
    broker = loop.broker
    broker.get_latest_quote = broker.get_execution_quote
    entry = submit(loop, side, fallback, LoopSummary())
    item, = api.placed[0][1]
    assert item["quantity"] == "199999"
    partial = 1530
    short = side is OrderSide.SHORT
    price = "1.31" if short else "1.32"
    api.details[entry.client_order_id] = dict(item, status="PARTIAL_FILLED", filled_quantity=partial,
                                              filled_avg_price=price, total_quantity=item["quantity"])
    broker.session.trade_client.account_v2._positions = [
        dict(symbol=SYMBOL, quantity=-partial if short else partial, average_price=price)]
    clock[0] += timedelta(seconds=2)
    first = poll(loop)
    assert not first.entries and not api.canceled
    assert_bracketed(loop, broker, SYMBOL)
    assert len(api.placed) == 2
    target, stop = api.placed[1][1]
    for leg in (target, stop):
        assert int(leg["quantity"]) == partial
        api.details[leg["client_order_id"]] = dict(leg, status="SUBMITTED", filled_quantity="0",
                                                   total_quantity=leg["quantity"])
    clock[0] += timedelta(seconds=3)
    broker.get_latest_quote = lambda _: book(clock[0], stop["stop_price"], stop["stop_price"])
    result = poll(loop)
    assert not result.entries and len(api.placed) == 2
    assert [key for _, key in api.canceled] == [entry.client_order_id]
    assert entry.status is OrderStatus.OPEN  # a request isn't a terminal receipt
    assert not loop.performance_store.data["allocation"]
    api.details[entry.client_order_id]["status"] = "CANCELED"
    clock[0] += timedelta(seconds=3)
    broker.get_latest_quote = broker.get_execution_quote
    assert not poll(loop).entries and entry.status is OrderStatus.CANCELED
    assert len(api.placed) == 2
    assert_bracketed(loop, broker, SYMBOL)
    trade = loop.performance_store.data["active"][SYMBOL]
    assert trade["entry_quantity"] == partial and trade["entry_chunks"] == 1
    assert not trade["exit_quantity"] and "broker stop" in trade["allocation_stop_reason"]
