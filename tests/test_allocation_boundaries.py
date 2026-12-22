"""Paper order races, depth sizing and actual per-leg prices for both entry tiers."""
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal as D
import json

import pytest
from test_exits import assert_bracketed, legs

from god_help_tradebot.config import BotConfig, regular_session_strategy
from god_help_tradebot.monitor import LoopSummary, MonitorLoop
from god_help_tradebot.paper import WEBULL_DEPTH_BASIS, OrderSide, OrderStatus, OrderType, PaperBroker, PaperOrder, Quote
from god_help_tradebot.recorder import SessionRecorder
from god_help_tradebot.schedule import EASTERN
from god_help_tradebot.state import EquityPerformanceStore

SYMBOL = "TEST"
BUDGET = D("900000")


def book(when, bid="1.31", ask="1.32", size=1819):
    return Quote(SYMBOL, D(bid), D(ask), (D(bid) + D(ask)) / 2, D(200), D(size),
                 asof=when, reference_price_basis=WEBULL_DEPTH_BASIS)


def poll(loop):
    result = loop.run_once()
    assert not [e for e in result.events if e.kind == "error"]
    return result


def campaign(tmp_path, *, fallback=True, short=False):
    # Use the production submission, order sizing, fill accounting and protective legs.
    now = [datetime(2026, 12, 21, 9, 45 if fallback else 31, 37, tzinfo=EASTERN)]
    broker = PaperBroker(BUDGET)
    broker.get_buying_power = lambda: broker.cash
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "paper")
    loop = MonitorLoop(broker, regular_session_strategy(BotConfig()), performance_store=ledger,
                       allow_entries=True, allow_shorts=True, now_provider=lambda: now[0])
    first = book(now[0] - timedelta(seconds=22), size=1530)
    broker.process_quote(first)
    summary = LoopSummary()
    side = OrderSide.SHORT if short else OrderSide.BUY
    with loop._record_selection():
        order = loop._submit_execution_order(SYMBOL, side, 199999, OrderType.MARKET, summary,
                                             trading_session="CORE", entry=True, fallback=fallback,
                                             campaign_value=float(BUDGET))
    assert order.quantity == 199_999
    assert any(e.kind == "entry_order_accepted" and "requested=199999" in e.detail for e in summary.events)
    ledger.track_order(order, "ENTRY", fallback=fallback)
    loop._entry_order_ids.add(order.order_id)
    loop._begin_allocation(order, fallback, float(BUDGET), summary)
    now[0] += timedelta(seconds=5)
    broker.process_quote(first)
    assert not poll(loop).entries
    assert_bracketed(loop, broker, SYMBOL)
    assert ledger.data["active"][SYMBOL]["entry_chunks"] == 1
    now[0] += timedelta(seconds=7)
    return loop, broker, ledger, now


def test_prior_stop_blocks_second_buy_even_before_broker_confirms(tmp_path):
    loop, broker, ledger, now = campaign(tmp_path)
    (target,), (stop,) = legs(loop, SYMBOL)
    assert (stop.stop_price, target.limit_price) == (D("1.30"), D("1.38"))
    # This is the actual next book. No stop fill notification has arrived yet.
    broker.last_quotes[SYMBOL] = book(now[0] - timedelta(seconds=6), "1.30", "1.31")
    result = poll(loop)
    assert not result.entries and not result.exits
    assert ledger.data["allocation"] is None
    assert not [e for e in result.events if e.kind == "allocation_wait"]
    assert_bracketed(loop, broker, SYMBOL)
    restored = EquityPerformanceStore(ledger.path, "paper")
    trade = restored.data["active"][SYMBOL]
    assert restored.data["allocation"] is None
    assert "existing broker stop" in trade["allocation_stop_reason"]
    assert trade["entry_quantity"] == 199_999 and not trade["exit_quantity"]
    assert D(trade["entry_notional"]) == D("263998.68")
    assert D(trade["allocation_budget_usd"]) == BUDGET
    now[0] += timedelta(seconds=3)
    broker.process_quote(book(now[0]))
    assert not poll(loop).entries
    assert_bracketed(loop, broker, SYMBOL)


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("boundary", ["stop", "target"])
@pytest.mark.parametrize("stage", ["held", "allocation", "submit"])
def test_touch_at_any_stage_stops_additions_and_keeps_broker_legs(
        tmp_path, short, fallback, boundary, stage):
    loop, broker, ledger, now = campaign(tmp_path, fallback=fallback, short=short)
    (target,), (stop,) = legs(loop, SYMBOL)
    price = stop.stop_price if boundary == "stop" else target.limit_price
    safe = book(now[0])
    touch = book(now[0], price, price)
    # Exercise an actual held quote or an independently fetched later decision book.
    broker.last_quotes[SYMBOL] = touch if stage == "held" else safe
    original = loop._stage_quote

    def stage_quote(symbol, current, cohort_quote):
        return original(symbol, current, touch if current == stage else cohort_quote)

    loop._stage_quote = stage_quote
    result = poll(loop)
    assert not result.entries and not result.exits
    assert ledger.data["allocation"] is None
    assert boundary in ledger.data["active"][SYMBOL]["allocation_stop_reason"]
    assert [e.kind for e in result.events if e.kind.startswith("allocation_")] == ["allocation_stopped"]
    assert_bracketed(loop, broker, SYMBOL)


def test_late_buy_and_stop_in_same_poll_report_full_totals(tmp_path):
    loop, broker, ledger, now = campaign(tmp_path)
    broker.last_quotes[SYMBOL] = book(now[0])
    add, = poll(loop).entries
    assert add.quantity == 199_998  # avoid an identical working protective leg
    # A price move *after* a safe second submission can still race the older stop.
    now[0] += timedelta(seconds=3)
    broker.process_quote(book(now[0], "1.29", "1.30"))
    result = poll(loop)
    stopped, = [e.detail for e in result.events if e.kind == "allocation_stopped"]
    assert "priced fills=$523996.08" in stopped and "shares=399997" in stopped
    assert "filled orders=2" in stopped and "used=58.2218%" in stopped
    assert ledger.data["allocation"] is None
    now[0] += timedelta(seconds=6)
    broker.process_quote(book(now[0], "1.29", "1.30"))
    completed = poll(loop)
    trade, = ledger.data["trades"]
    assert trade["entry_quantity"] == trade["exit_quantity"] == 399_997
    assert trade["entry_chunks"] == 2 and trade["realized_pnl_usd"] == "-7999.95"
    totals, = [e.detail for e in completed.events if e.kind == "allocation_summary"]
    assert totals == stopped.split("; campaign age=")[0]
    assert not ledger.data["paused"] and not ledger.data["orders"]
    recorder = SessionRecorder(tmp_path / "history")
    recorder.record_review_seed(now[0], ledger, 0.5)
    seed = json.loads(next(recorder.data_dir.glob("*.jsonl")).read_text())["review_seed"]["ledger"]
    assert "allocation_budget_usd" not in seed["trades"][0]
    assert str(BUDGET) not in json.dumps(seed)
    assert D(trade["allocation_budget_usd"]) == BUDGET


@pytest.mark.parametrize("partial", [0, 5])
def test_open_add_is_canceled_on_touch_without_canceling_bracket(tmp_path, partial):
    loop, broker, ledger, now = campaign(tmp_path)
    broker.last_quotes[SYMBOL] = book(now[0])
    add, = poll(loop).entries
    assert add.status is OrderStatus.OPEN
    if partial:
        add.filled_quantity, add.fill_price = partial, D("1.32")
        broker.positions[SYMBOL].quantity += partial
        broker.cash -= partial * add.fill_price
    now[0] += timedelta(seconds=1)
    broker.last_quotes[SYMBOL] = book(now[0], "1.30", "1.31")
    result = poll(loop)
    assert add.status is OrderStatus.CANCELED and not result.entries
    assert ledger.data["allocation"] is None and loop._pending_limit is None
    assert ledger.data["active"][SYMBOL]["entry_quantity"] == 199_999 + partial
    assert sum(e.kind == "entry_filled" for e in result.events) == int(bool(partial))
    assert_bracketed(loop, broker, SYMBOL)


@pytest.mark.parametrize("basis,age,veto", [
    ("observed_trade", 0, True), (WEBULL_DEPTH_BASIS, 0, False),
    ("observed_trade", 31, False), ("observed_trade", -1, False),
])
def test_real_trade_but_no_synthetic_or_stale_trigger(tmp_path, basis, age, veto):
    loop, broker, ledger, now = campaign(tmp_path)
    broker.last_quotes[SYMBOL] = replace(book(now[0] - timedelta(seconds=age)),
                                          last=D("1.30"), reference_price_basis=basis)
    result = poll(loop)
    assert (ledger.data["allocation"] is None) is veto
    assert bool(result.entries) == (not veto and age == 0)


def test_partial_fill_and_repeated_poll_count_one_order(tmp_path):
    loop, broker, ledger, now = campaign(tmp_path)
    broker.last_quotes[SYMBOL] = book(now[0])
    add, = poll(loop).entries
    add.fill_price = D("1.32")
    for qty in (5, 5, 100, 1819):
        add.filled_quantity = qty
        ledger.record_fill(add, "ENTRY", now[0])
        active = ledger.data["active"][SYMBOL]
        assert active["entry_chunks"] == 2 and active["entry_quantity"] == 199_999 + qty


def test_recovered_submission_cannot_reopen_stopped_campaign(tmp_path):
    loop, broker, ledger, now = campaign(tmp_path)
    order = PaperOrder(99, SYMBOL, OrderSide.BUY, 1819, OrderType.MARKET, client_order_id="second")
    next_chunk = dict(ledger.data["allocation"], key="second", quantity=1819)
    ledger.begin_submission([order], "ENTRY", now[0], fallback=True, campaign=next_chunk)
    ledger.submission_result("uncertain", now[0], TimeoutError())
    assert loop._stop_at_protection(book(now[0], "1.30", "1.31"), LoopSummary())
    restored = EquityPerformanceStore(ledger.path, "paper")
    restored.submission_result("recovered", now[0])
    assert restored.data["allocation"] is None and "second" in restored.data["orders"]
    order.status, order.filled_quantity, order.fill_price = OrderStatus.FILLED, 1819, D("1.30")
    restored.record_fill(order, "ENTRY", now[0])
    trade = restored.data["active"][SYMBOL]
    assert trade["entry_quantity"] == 201_818 and trade["entry_chunks"] == 2
    assert "existing broker stop" in trade["allocation_stop_reason"]


@pytest.mark.parametrize("field,value", [
    ("entry_chunks", True), ("entry_chunks", 200_000), ("entry_chunks", 0),
    ("allocation_budget_usd", "NaN"), ("allocation_budget_usd", "0"),
    ("allocation_stop_reason", False), ("allocation_stop_reason", ""),
])
def test_invalid_campaign_metadata_cannot_restart(tmp_path, field, value):
    _, _, ledger, _ = campaign(tmp_path)
    ledger.data["active"][SYMBOL][field] = value
    ledger.save()
    with pytest.raises(RuntimeError, match="reconcile before startup"):
        EquityPerformanceStore(ledger.path, "paper")
