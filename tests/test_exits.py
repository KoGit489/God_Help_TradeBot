from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
import recorded_days as rd

from god_help_tradebot.config import BotConfig, regular_session_strategy
from god_help_tradebot.monitor import LoopSummary, MonitorLoop
from god_help_tradebot.paper import (STOP_LOSS_LEG, TAKE_PROFIT_LEG, OrderSide, OrderStatus, OrderType, PaperBroker,
                                     Quote)
from god_help_tradebot.schedule import EASTERN
from god_help_tradebot.state import EquityPerformanceStore, StateStore


def legs(loop, symbol="TEST"):
    """Working protection split by kind: (take-profit limits, stop-loss stops)."""
    working = loop._protection_orders(symbol)
    return ([order for order in working if order.leg == TAKE_PROFIT_LEG],
            [order for order in working if order.leg != TAKE_PROFIT_LEG])


def assert_bracketed(loop, broker, symbol="TEST"):
    """Every held share sits under one take-profit and one stop-loss of the same pair; no size repeats per kind."""
    targets, stops = legs(loop, symbol)
    held = abs(broker.get_position(symbol).quantity)
    for kind in (targets, stops):
        assert sum(order.quantity for order in kind) == held
        assert len({order.quantity for order in kind}) == len(kind)
        assert all((order.time_in_force, order.trading_session) == ("GTC", "CORE") for order in kind)
    assert all(order.order_type is OrderType.LIMIT for order in targets)
    assert all(order.order_type is OrderType.STOP and order.leg == STOP_LOSS_LEG for order in stops)
    assert sorted((o.combo_id, o.quantity) for o in targets) == sorted((o.combo_id, o.quantity) for o in stops)
    assert all(order.combo_id for order in targets)


@pytest.mark.parametrize("side,price,lower_on_stop", [
    (OrderSide.BUY, "1.74", True), (OrderSide.BUY, "1.74", False), (OrderSide.SHORT, "2.95", False)])
def test_opening_share_refusals_reduce_same_pick_and_protect_actual_fills(tmp_path, side, price, lower_on_stop):
    """Both opening longs and mandatory fallback shorts protect each priced chunk."""
    from god_help_tradebot.recorder import SessionRecorder
    from god_help_tradebot.recorded_history import RecordedStore
    from god_help_tradebot.screen import MarketSnapshot

    clock = [datetime(2026, 12, 15, 9, 30, 5, tzinfo=EASTERN)]
    attempts = []
    broker = PaperBroker(1_009_375)
    broker.get_buying_power = lambda: broker.cash
    submit = broker.submit_order

    def limited(symbol, action, size, kind, **kwargs):
        attempts.append((action, size))
        lower = broker.orders and (lower_on_stop or kind is OrderType.MARKET)
        if size > (25000 if lower else 50000):
            raise RuntimeError("HTTP Status: 417, Code: OPENAPI_ORDER_RISK_RULE_SHARES")
        return submit(symbol, action, size, kind, **kwargs)

    broker.submit_order = limited
    main = side is OrderSide.BUY
    symbol = "SCNX" if main else "UCAR"
    row = rd.snapshot_row(symbol, float(price), 300000, clock[0].date() if main else None)
    if not main:
        clock[0] = clock[0].replace(hour=11, minute=0)
        row["change_percent"] = -3
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "paper")
    loop = MonitorLoop(broker, regular_session_strategy(BotConfig()), performance_store=ledger,
                       now_provider=lambda: clock[0], allow_entries=True, recorder=SessionRecorder(tmp_path / "data"),
                       snapshot_provider=lambda: [MarketSnapshot(**row)],
                       confirmation=lambda _: SimpleNamespace(score=.9, passed=True, signals_present=4,
                                                              threshold=.5, base_threshold=.5))
    for _ in range(5):
        broker.process_quote(Quote(symbol, *[Decimal(price)] * 3, Decimal(300000), Decimal(300000), asof=clock[0]))
        result = loop.run_once()
        assert not any(e.kind in {"error", "entry_blocked", "protection_failure_exit"} for e in result.events)
        if result.entries:
            assert ledger.data["allocation"]["quantity"] == result.entries[0].quantity
        clock[0] += timedelta(seconds=3)
    entries = [size for action, size in attempts if action == side]
    assert entries[:3] == [199999, 99999, 49999] and len(entries) > 3
    if not lower_on_stop:
        # Both tiers avoid repeating working leg sizes.
        assert entries[3:5] == [49998, 24999]
    assert all(0 < size <= 24999 for size in entries[3 if lower_on_stop else 4:])
    assert_bracketed(loop, broker, symbol)
    if not main:
        assert ledger.data["active"][symbol]["fallback"] is True
        assert broker.get_position(symbol).quantity < 0
    assert not ledger.data.get("submission_uncertain") and not loop._entry_blocked
    assert EquityPerformanceStore(tmp_path / "ledger.json", "paper").data["allocation"]["chunk_limit"] == 24999
    store = RecordedStore(tmp_path / "research", tmp_path / "data")
    inventory = store.refresh(rd.after(clock[0].date()).date())
    assert inventory["entry_evidence"]["seeded_decision_days"] == 1
    assert inventory["entry_evidence"]["share_refusal_steps"] == (1 if lower_on_stop else 2)
    steps = list(store.steps("2026-12-15"))
    decisions = [s for s in steps if s.get("snapshots")]
    assert decisions[-1]["rejected_sizes"] == {f"{symbol}:{side.value}": 99999}
    assert len(decisions[-1]["quotes"]) == 1
    if not lower_on_stop:
        check = next(s for s in steps if s.get("allocation_check"))
        assert check["rejected_sizes"] == {f"{symbol}:{side.value}": entries[3]}


@pytest.mark.parametrize("mode", ["timeout", "borrow", "cutoff", "power", "stale", "limit"])
def test_opening_retry_requires_definite_size_error_fresh_funding_and_time(tmp_path, mode):
    clock = [datetime(2026, 12, 15, 9, 32, 59, tzinfo=EASTERN)]
    broker = PaperBroker(1_000_000)
    broker.get_buying_power = lambda: broker.cash
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "paper")
    loop = MonitorLoop(broker, regular_session_strategy(BotConfig()), now_provider=lambda: clock[0],
                       performance_store=ledger)
    attempts = []
    broker.process_quote(Quote("TEST", *[Decimal("2")] * 3, asof=clock[0]))

    def reject(symbol, side, size, kind, **kwargs):
        attempts.append(size)
        if mode == "timeout":
            raise TimeoutError("timed out; earlier HTTP 417 maximum quantity")
        if mode == "borrow":
            raise RuntimeError("HTTP 417, Code: NOT_EASY_TO_BORROW")
        if mode == "cutoff":
            clock[0] = clock[0].replace(minute=35, second=0)
            broker.last_quotes[symbol] = replace(broker.last_quotes[symbol], asof=clock[0])
        if mode == "power":
            broker.cash = Decimal(0)
        if mode == "stale":
            broker.last_quotes[symbol] = replace(broker.last_quotes[symbol], asof=clock[0] - timedelta(seconds=31))
        error = RuntimeError("size refused")
        error.http_status, error.error_code = 417, "OPENAPI_ORDER_RISK_RULE_SHARES"
        raise error

    broker.submit_order = reject
    with pytest.raises((TimeoutError, RuntimeError, ValueError)):
        loop._submit_execution_order("TEST", OrderSide.SHORT, 199999, OrderType.MARKET, LoopSummary(),
                                     trading_session="CORE", entry=True)
    assert attempts == ([199999, 99999, 49999, 24999, 12499, 6249, 3124] if mode == "limit" else [199999])
    assert bool(ledger.data.get("submission_uncertain")) == (mode == "timeout")
    assert not broker.orders


@pytest.mark.parametrize("book_delay", [0, 3])
def test_prepared_open_uses_core_book_and_finishes_chunks_in_first_minute(tmp_path, book_delay):
    from god_help_tradebot.screen import MarketSnapshot
    from god_help_tradebot.recorder import SessionRecorder
    from god_help_tradebot.research import ResearchPipeline
    from god_help_tradebot.paper import WEBULL_DEPTH_BASIS

    clock = [datetime(2026, 12, 14, 9, 29, tzinfo=EASTERN)]
    broker = PaperBroker(1_067_481)
    broker.get_buying_power = lambda: broker.cash
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "paper")
    snapshot = MarketSnapshot(**rd.snapshot_row("TEST", 10, 300000, clock[0].date()))
    loop = MonitorLoop(broker, regular_session_strategy(BotConfig()), performance_store=ledger,
                       now_provider=lambda: clock[0], allow_entries=True, snapshot_provider=lambda: [snapshot],
                       recorder=SessionRecorder(tmp_path / "data"),
                       confirmation=lambda _: SimpleNamespace(score=.9, passed=True, signals_present=4,
                                                              threshold=.5, base_threshold=.5))

    def poll(moment, price):
        clock[0] = moment
        broker.process_quote(Quote("TEST", *[Decimal(price)] * 3, Decimal("500000"), Decimal("500000"),
                                   asof=moment, reference_price_basis=WEBULL_DEPTH_BASIS))
        result = loop.run_once()
        assert not result.exits and not any(event.kind == "error" for event in result.events)
        return result

    armed = poll(clock[0], "10")
    assert not armed.entries and any(event.kind == "prepop_armed" for event in armed.events)
    assert not poll(clock[0].replace(second=35), "10").entries
    loop.snapshot_provider = lambda: pytest.fail("opening pick should not wait for another full discovery")
    bell = clock[0].replace(minute=30, second=0)
    if book_delay:
        clock[0] = bell
        assert not loop.run_once().entries
    first, = poll(bell + timedelta(seconds=book_delay), "2.75").entries
    assert (first.quantity, first.order_type) == (199999, OrderType.MARKET)
    for seconds in range(book_delay + 3, 60, 3):
        poll(bell + timedelta(seconds=seconds), "2.75")
        if ledger.data["allocation"] is None:
            break
    assert ledger.data["allocation"] is None and 0 <= broker.cash < Decimal("2.75")
    assert_bracketed(loop, broker)
    targets, stops = legs(loop)
    assert {o.limit_price for o in targets} == {Decimal("3.58")} and {o.stop_price for o in stops} == {Decimal("2.48")}
    pipeline = ResearchPipeline(tmp_path / "research", tmp_path / "data")
    inventory = pipeline.store.refresh((bell + timedelta(days=1)).date())
    assert inventory["band_eligible_days"] == 1
    replay = pipeline.replay_window([bell.date().isoformat()], loop.config)
    assert replay["fill_events"] > 0 and replay["open_exposure"]
    assert not replay["errors"] and not replay["missing_signals"] and not replay["entry_quote_gaps"]


def test_opening_cutoff_rechecked_after_slow_quote_and_late_restart(tmp_path):
    clock = [datetime(2026, 12, 14, 9, 32, 59, tzinfo=EASTERN)]
    broker = PaperBroker(1000)
    broker.get_buying_power = lambda: broker.cash

    def slow_book(symbol):
        clock[0] += timedelta(seconds=1)
        return Quote(symbol, *[Decimal("10")] * 3, asof=clock[0])

    broker.get_latest_quote = slow_book
    loop = MonitorLoop(broker, regular_session_strategy(BotConfig()), now_provider=lambda: clock[0],
                       allow_entries=True, performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "paper"),
                       snapshot_provider=lambda: [])
    with pytest.raises(ValueError, match="entry window changed"):
        loop._submit_execution_order("TEST", OrderSide.BUY, 1, OrderType.MARKET, LoopSummary(),
                                     trading_session="CORE", entry=True)
    assert not broker.orders
    for minute in (33, 34, 35, 40):
        clock[0] = clock[0].replace(minute=minute)
        assert not loop.run_once().entries
        assert not loop._entry_order_open("TEST", OrderSide.BUY, fallback=False)


def test_small_entry_and_reduced_protection_do_not_extend_the_entry_window(tmp_path):
    from god_help_tradebot.screen import MarketSnapshot

    now = datetime(2026, 12, 14, 9, 32, 59, tzinfo=EASTERN)
    broker = PaperBroker(1000)
    broker.get_buying_power = lambda: broker.cash
    submit = broker.submit_order

    def stop_limit(symbol, side, size, kind, **kwargs):
        if kind is OrderType.STOP and size > 50:
            raise RuntimeError("HTTP Status: 417, Code: OPENAPI_ORDER_RISK_RULE_SHARES")
        return submit(symbol, side, size, kind, **kwargs)

    broker.submit_order = stop_limit
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "paper")
    snapshot = MarketSnapshot(**rd.snapshot_row("TEST", 10, 300000, now.date()))
    loop = MonitorLoop(broker, regular_session_strategy(BotConfig()), now_provider=lambda: now,
                       performance_store=ledger, allow_entries=True, snapshot_provider=lambda: [snapshot],
                       confirmation=lambda _: SimpleNamespace(score=.9, passed=True, signals_present=4))
    quote = Quote("TEST", *(Decimal("10"),) * 3, asof=now)
    broker.process_quote(quote)
    first, = loop.run_once().entries
    assert first.quantity == 98
    now = now.replace(minute=33, second=0)
    broker.process_quote(replace(quote, asof=now))
    result = loop.run_once()
    assert any(e.kind == "share_limit_retry" and "protection" in e.detail for e in result.events)
    assert not result.entries and ledger.data["allocation"] is None
    assert_bracketed(loop, broker)
    # The refused pair left nothing working: a stop-loss refusal never strands its take-profit.
    working = [o for o in broker.orders.values() if o.status is OrderStatus.OPEN]
    assert sorted(o.order_id for o in working) == sorted(o.order_id for o in loop._protection_orders("TEST"))


def test_direct_backtest_uses_recorded_opening_trend_and_allocation_checks(tmp_path):
    from god_help_tradebot.backtest import load_timeline, run_backtest

    day = date(2026, 12, 9)
    recorded_hold(tmp_path, day)
    timeline = load_timeline(tmp_path / f"{day}.jsonl")
    result = run_backtest(timeline)
    assert result.total_trades == 1 and not result.missing_signals and not result.open_exposure
    for row in timeline:
        if "selection_checks" in row:
            row["selection_checks"]["TEST"] = "down"
    assert run_backtest(timeline).total_trades == 0


def test_sparse_replay_does_not_fill_an_opening_market_order_at_0940():
    from god_help_tradebot.backtest import ExecutionStress, ResearchBroker

    broker = ResearchBroker(1000, ExecutionStress())
    broker.opening_only = True
    broker.now = datetime(2026, 12, 14, 9, 30, 58, tzinfo=EASTERN)
    entry = broker.submit_order("TEST", OrderSide.BUY, 10, OrderType.MARKET)
    broker.now = broker.now.replace(minute=40)
    broker.process_quote(Quote("TEST", *[Decimal("10")] * 3, Decimal(100), Decimal(100), asof=broker.now))
    assert entry.status is OrderStatus.CANCELED and not broker.positions


def held(tmp_path, *, short=False, fallback=False, moment=None, broker=None, events=None):
    """A filled 10-share entry at $100 managed by the production monitor (both tiers bracketed)."""
    now = [moment or datetime(2026, 12, 10, 9, 31, tzinfo=EASTERN)]
    broker = broker or PaperBroker(10000)
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "test-account")
    config = regular_session_strategy(BotConfig())
    loop = MonitorLoop(broker, config, performance_store=ledger, state_store=StateStore(tmp_path / "plans.json"),
                       now_provider=lambda: now[0], allow_entries=False)
    order = broker.submit_order("TEST", OrderSide.SHORT if short else OrderSide.BUY, 10, OrderType.MARKET)
    ledger.track_order(order, "ENTRY", fallback=fallback)
    loop._entry_order_ids.add(order.order_id)

    def quote(price, *, age=0):
        value = Decimal(str(price))
        return Quote("TEST", value, value, value, Decimal("10000"), Decimal("10000"),
                     asof=now[0] - timedelta(seconds=age))

    broker.process_quote(quote(100))
    summary = loop.run_once()
    assert not any(event.kind == "error" for event in summary.events)
    if events is not None:
        events.extend(summary.events)
    return loop, broker, ledger, now, quote


@pytest.mark.parametrize("price,trigger", [(7, "take_profit_order"), (11, "broker_stop_exit")])
def test_confirmed_short_beats_weaker_long_and_closes_on_paired_buy(tmp_path, price, trigger):
    from god_help_tradebot.screen import MarketSnapshot
    now = [datetime(2026, 12, 15, 9, 30, 2, tzinfo=EASTERN)]
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "paper")
    broker = PaperBroker(1000)
    broker.get_buying_power = lambda: broker.cash
    down = replace(MarketSnapshot(**rd.snapshot_row("DROP", 10, 1000000, now[0].date())),
                   change_percent=-14, open_price=11, day_low=10, day_high=11)
    up = replace(down, symbol="UP", open_price=9.9, change_percent=6, volume=250000, day_low=9.9, day_high=10)
    loop = MonitorLoop(broker, regular_session_strategy(BotConfig()), performance_store=ledger,
                       now_provider=lambda: now[0], allow_entries=True, snapshot_provider=lambda: [up, down],
                       confirmation=lambda _: SimpleNamespace(score=.9, passed=True, signals_present=4))
    assert {p.profile for p in loop._ranked_profiles([up, down])} >= {"momentum", "loser"}
    def tick(value):
        for symbol in ("DROP", "UP"):
            broker.process_quote(Quote(symbol, *[Decimal(value if symbol == "DROP" else 10)] * 3,
                                       Decimal(10000), Decimal(10000), asof=now[0]))
        result = loop.run_once()
        assert not any(e.kind == "error" for e in result.events)
        now[0] += timedelta(seconds=3)
    for _ in range(4):
        tick(10)
    assert broker.get_position("DROP").quantity < 0
    assert_bracketed(loop, broker, "DROP")
    targets, stops = legs(loop, "DROP")
    assert all(order.side is OrderSide.BUY for order in targets + stops)
    assert targets[0].limit_price == 7 and stops[0].stop_price == 11
    tick(price)
    tick(price)
    trade, = ledger.data["trades"]
    assert trade["direction"] == "short" and not trade.get("fallback") and trade["exit_trigger"] == trigger
    assert not loop._protection_orders("DROP")


def test_failed_cover_check_writes_no_phantom_order_and_retries(tmp_path):
    from god_help_tradebot.broker import CoverCheckFailed
    broker = PaperBroker(10000)
    place = broker.submit_position_bracket
    def unavailable(*args, **kwargs):
        raise CoverCheckFailed("no verified holdings")
    broker.submit_position_bracket = unavailable
    events = []
    loop, _, ledger, _, _ = held(tmp_path, short=True, broker=broker, events=events)
    assert any(event.kind == "protection_wait" for event in events)
    assert not ledger.data.get("submission_uncertain") and not ledger.data["orders"]
    broker.submit_position_bracket = place
    loop.run_once()
    assert_bracketed(loop, broker)


def add_chunk(loop, broker, ledger, quantity, *, short=False):
    chunk = broker.submit_order("TEST", OrderSide.SHORT if short else OrderSide.BUY, quantity, OrderType.MARKET)
    ledger.track_order(chunk, "ENTRY")
    loop._entry_order_ids.add(chunk.order_id)
    return chunk


def closed(broker, ledger):
    position = broker.get_position("TEST")
    return (position is None or position.quantity == 0) and not ledger.data["active"] and not ledger.data["orders"]


@pytest.mark.parametrize("short", [False, True])
def test_main_fill_gets_a_gtc_core_take_profit_and_stop_loss_pair(tmp_path, short):
    events = []
    loop, broker, ledger, now, quote = held(tmp_path, short=short, events=events)
    (target,), (stop,) = legs(loop)
    assert (target.limit_price, stop.stop_price) == ((Decimal("70"), Decimal("110")) if short
                                                     else (Decimal("130"), Decimal("90")))
    assert target.side is stop.side is (OrderSide.BUY if short else OrderSide.SELL)
    assert (target.quantity, stop.quantity) == (10, 10)
    assert_bracketed(loop, broker)
    detail, = [e.detail for e in events if e.kind == "protective_bracket_submitted"]
    assert "take-profit=" in detail and "first execution liquidates the rest" in detail
    assert not any(e.kind == "protective_stop_submitted" for e in events)


@pytest.mark.parametrize("short", [False, True])
def test_a_later_chunk_gets_its_own_bracket_and_never_reprices_the_first(tmp_path, short):
    loop, broker, ledger, now, quote = held(tmp_path, short=short)
    (first_target,), (first_stop,) = legs(loop)
    add_chunk(loop, broker, ledger, 7, short=short)
    now[0] += timedelta(seconds=3)
    broker.process_quote(quote(90 if short else 110))
    summary = loop.run_once()
    assert [e.kind for e in summary.events].count("protective_bracket_submitted") == 1
    targets, stops = legs(loop)
    assert sorted((o.quantity, o.limit_price) for o in targets) == (
        [(7, Decimal("63")), (10, Decimal("70"))] if short else [(7, Decimal("143")), (10, Decimal("130"))])
    assert sorted((o.quantity, o.stop_price) for o in stops) == (
        [(7, Decimal("99")), (10, Decimal("110"))] if short else [(7, Decimal("99")), (10, Decimal("90"))])
    assert (first_target.limit_price, first_stop.stop_price, first_target.status, first_stop.status) == (
        Decimal("70" if short else "130"), Decimal("110" if short else "90"), OrderStatus.OPEN, OrderStatus.OPEN)
    assert_bracketed(loop, broker)
    now[0] += timedelta(seconds=5)
    broker.process_quote(quote(95 if short else 105))
    assert not any(e.kind.startswith("protective_") for e in loop.run_once().events)


@pytest.mark.parametrize("short", [False, True])
def test_take_profit_fill_cancels_its_stop_and_books_a_target_exit(tmp_path, short):
    loop, broker, ledger, now, quote = held(tmp_path, short=short)
    (target,), (stop,) = legs(loop)
    now[0] = now[0].replace(hour=11)
    broker.process_quote(quote(70 if short else 130))
    summary = loop.run_once()
    assert target.status is OrderStatus.FILLED and stop.status is OrderStatus.CANCELED
    assert any(e.kind == "broker_target_fill" for e in summary.events)
    assert closed(broker, ledger)
    trade, = ledger.data["trades"]
    assert trade["exit_trigger"] == "take_profit_order" and trade["outcome"] == "win"
    assert Decimal(trade["exit_average_price"]) == Decimal("70" if short else "130")
    now[0] = now[0].replace(hour=15, minute=59)
    broker.process_quote(quote(100))
    summary = loop.run_once()
    assert not summary.exits and len(ledger.data["trades"]) == 1


@pytest.mark.parametrize("short", [False, True])
def test_stop_loss_fill_cancels_its_take_profit_and_books_a_stop_exit(tmp_path, short):
    loop, broker, ledger, now, quote = held(tmp_path, short=short)
    (target,), (stop,) = legs(loop)
    now[0] = now[0].replace(hour=11)
    broker.process_quote(quote(110 if short else 90))
    summary = loop.run_once()
    assert stop.status is OrderStatus.FILLED and target.status is OrderStatus.CANCELED
    assert any(e.kind == "broker_stop_fill" for e in summary.events)
    assert closed(broker, ledger)
    trade, = ledger.data["trades"]
    assert trade["exit_trigger"] == "broker_stop_exit" and trade["outcome"] == "loss"
    assert Decimal(trade["exit_average_price"]) == Decimal("110" if short else "90")


def test_first_executed_leg_liquidates_the_other_chunks_at_market(tmp_path):
    loop, broker, ledger, now, quote = held(tmp_path)
    add_chunk(loop, broker, ledger, 7)
    now[0] += timedelta(seconds=3)
    broker.process_quote(quote(110))
    loop.run_once()
    targets, _ = legs(loop)
    first = min(targets, key=lambda o: o.limit_price)  # the $100 chunk's $130 target executes first
    assert (first.quantity, first.limit_price) == (10, Decimal("130"))
    exits, kinds = [], []
    now[0] = now[0].replace(hour=11)
    for _ in range(4):
        now[0] += timedelta(seconds=5)
        broker.process_quote(quote(131))
        summary = loop.run_once()
        exits += summary.exits
        kinds += [e.kind for e in summary.events]
    assert first.status is OrderStatus.FILLED and first.filled_quantity == 10
    assert "broker_target_fill" in kinds
    assert [(o.order_type, o.quantity, o.side) for o in exits] == [(OrderType.MARKET, 7, OrderSide.SELL)]
    assert all(o.status is not OrderStatus.OPEN for o in broker.orders.values())
    assert closed(broker, ledger)
    trade, = ledger.data["trades"]
    assert (trade["exit_trigger"], trade["exit_quantity"]) == ("take_profit_order", 17)


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
def test_closing_minute_market_exit_when_no_leg_was_hit(tmp_path, short, fallback):
    loop, broker, ledger, now, quote = held(tmp_path, short=short, fallback=fallback)
    working = loop._protection_orders("TEST")
    assert len(working) == 2
    path = ((10, 101), (11, 99), (15, 100)) if fallback else ((10, 105), (11, 95), (15, 101))
    for hour, price in path:
        now[0] = now[0].replace(hour=hour, minute=0)
        broker.process_quote(quote(price))
        summary = loop.run_once()
        assert not summary.exits and not loop.exit_plans["TEST"].liquidation_requested
        assert len(loop._protection_orders("TEST")) == len(working)
    now[0] = now[0].replace(hour=15, minute=58, second=59)
    broker.process_quote(quote(100.2 if short else 99.8))
    assert not loop.run_once().exits
    now[0] = now[0].replace(minute=59, second=0)
    broker.last_quotes["TEST"] = quote(99 if short else 101)
    summary = loop.run_once()
    assert [(order.side, order.order_type, order.trading_session) for order in summary.exits] == [
        (OrderSide.BUY if short else OrderSide.SELL, OrderType.MARKET, "CORE")]
    assert all(order.status is OrderStatus.CANCELED for order in working)
    assert [event.detail for event in summary.events if event.kind == "eod_flatten"] == [
        "submitted 10 at market; session=CORE; reason=closing_minute"]
    broker.process_quote(quote(99 if short else 101))
    now[0] += timedelta(seconds=2)
    summary = loop.run_once()
    assert not summary.exits and closed(broker, ledger)
    trade = ledger.data["trades"][0]
    assert trade["exit_average_price"] == ("99" if short else "101") and trade["exit_trigger"] == "closing_minute"
    assert bool(trade.get("fallback")) == fallback


def test_closing_exit_uses_the_early_close_minute(tmp_path):
    loop, broker, ledger, now, quote = held(tmp_path, moment=datetime(2026, 11, 27, 9, 31, tzinfo=EASTERN))
    now[0] = now[0].replace(hour=12, minute=58, second=59)
    broker.process_quote(quote(100))
    assert not loop.run_once().exits
    now[0] = now[0].replace(minute=59, second=0)
    broker.process_quote(quote(100))
    summary = loop.run_once()
    assert [order.order_type for order in summary.exits] == [OrderType.MARKET]
    assert any(event.kind == "eod_flatten" and "reason=closing_minute" in event.detail for event in summary.events)


def test_exit_requests_every_leg_cancellation_and_waits_for_the_last_ack(tmp_path, monkeypatch):
    loop, broker, ledger, now, quote = held(tmp_path)
    add_chunk(loop, broker, ledger, 7)
    broker.process_quote(quote(100))
    loop.run_once()
    working = loop._protection_orders("TEST")
    assert len(working) == 4
    stuck = working[0]
    requests = []
    cancel = loop._cancel_confirmed

    def pending(order_id, symbol, summary):
        requests.append(order_id)
        return order_id != stuck.order_id and cancel(order_id, symbol, summary)

    monkeypatch.setattr(loop, "_cancel_confirmed", pending)
    now[0] = now[0].replace(hour=15, minute=59)
    assert not loop.run_once().exits
    assert requests == [order.order_id for order in working]
    assert stuck.status is OrderStatus.OPEN
    assert all(order.status is OrderStatus.CANCELED for order in working[1:])
    monkeypatch.setattr(loop, "_cancel_confirmed", cancel)
    now[0] += timedelta(seconds=5)
    exit_order, = loop.run_once().exits
    assert stuck.status is OrderStatus.CANCELED
    assert exit_order.quantity == 17 and exit_order.order_type is OrderType.MARKET


def test_refused_bracket_degrades_to_a_plain_stop_and_the_software_take_profit(tmp_path):
    broker = PaperBroker(10000)

    def refuse(*args, **kwargs):
        raise RuntimeError("HTTP Status: 417, Code: OPENAPI_COMBO_ORDER_NOT_SUPPORTED")

    broker.submit_position_bracket = refuse
    events = []
    loop, broker, ledger, now, quote = held(tmp_path, broker=broker, events=events)
    assert [e.kind for e in events if e.kind in ("protection_rejected", "bracket_degraded", "protective_stop_submitted")] == [
        "protection_rejected", "bracket_degraded", "protective_stop_submitted"]
    stop, = loop._protection_orders("TEST")
    assert (stop.order_type, stop.stop_price, stop.leg, stop.time_in_force) == (OrderType.STOP, Decimal("90"), None, "GTC")
    assert not ledger.data.get("submission_uncertain")
    # The rest of the day uses the plain stop: a later chunk never retries the refused pair.
    add_chunk(loop, broker, ledger, 7)
    now[0] += timedelta(seconds=3)
    broker.process_quote(quote(100))
    summary = loop.run_once()
    assert not any(e.kind in ("protection_rejected", "protective_bracket_submitted") for e in summary.events)
    assert sorted(o.quantity for o in loop._protection_orders("TEST")) == [7, 10]
    now[0] = now[0].replace(hour=11)
    broker.last_quotes["TEST"] = quote(129.9)
    assert not loop.run_once().exits
    broker.last_quotes["TEST"] = quote(130)
    summary = loop.run_once()
    assert [o.order_type for o in summary.exits] == [OrderType.MARKET]
    assert any(e.kind == "exit_triggered" and e.detail.startswith("take_profit_order") for e in summary.events)
    assert not loop._protection_orders("TEST")
    broker.process_quote(quote(130))
    now[0] += timedelta(seconds=2)
    loop.run_once()
    assert closed(broker, ledger) and ledger.data["trades"][0]["exit_trigger"] == "take_profit_order"


def test_rate_limited_bracket_is_not_uncertain_and_is_placed_next_cycle(tmp_path):
    broker = PaperBroker(10000)
    place = broker.submit_position_bracket
    calls = []

    def throttled(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("HTTP Status: 429, Code: TOO_MANY_REQUESTS")
        return place(*args, **kwargs)

    broker.submit_position_bracket = throttled
    events = []
    loop, broker, ledger, now, quote = held(tmp_path, broker=broker, events=events)
    assert any(e.kind == "rate_limit_backoff" for e in events)
    assert not loop._protection_orders("TEST") and not ledger.data.get("submission_uncertain")
    assert not any(record["role"] == "PROTECTION" for record in ledger.data["orders"].values())
    now[0] += timedelta(seconds=5)
    broker.process_quote(quote(100))
    loop.run_once()
    assert len(calls) == 2
    assert_bracketed(loop, broker)


def test_uncertain_bracket_submission_halts_new_orders_until_reconciled(tmp_path):
    broker = PaperBroker(10000)
    calls = []

    def lost(*args, **kwargs):
        calls.append(args)
        raise TimeoutError("response lost")

    now = [datetime(2026, 12, 10, 9, 31, tzinfo=EASTERN)]
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "test-account")
    loop = MonitorLoop(broker, regular_session_strategy(BotConfig()), performance_store=ledger,
                       state_store=StateStore(tmp_path / "plans.json"), now_provider=lambda: now[0])
    order = broker.submit_order("TEST", OrderSide.BUY, 10, OrderType.MARKET)
    ledger.track_order(order, "ENTRY")
    loop._entry_order_ids.add(order.order_id)
    broker.submit_position_bracket = lost
    broker.process_quote(Quote("TEST", *[Decimal("100")] * 3, Decimal("10000"), Decimal("10000"), asof=now[0]))
    summary = loop.run_once()
    assert any(e.kind == "error" and "response lost" in e.detail for e in summary.events)
    uncertain = EquityPerformanceStore(ledger.path, "test-account").data["submission_uncertain"]
    assert (uncertain["role"], uncertain["symbol"]) == ("PROTECTION", "TEST") and uncertain["combo_id"]
    now[0] += timedelta(seconds=5)
    summary = loop.run_once()
    assert [e.kind for e in summary.events] == ["order_submission_uncertain"] and len(calls) == 1


def test_restart_keeps_the_broker_legs_and_a_missed_close_exits_at_market_next_open(tmp_path):
    loop, broker, ledger, now, quote = held(tmp_path)
    (target,), (stop,) = legs(loop)
    broker.restore_tracked_order = lambda client_id, record: next(
        order for order in broker.orders.values() if order.client_order_id == client_id)

    def restart():
        return MonitorLoop(broker, loop.config, performance_store=EquityPerformanceStore(ledger.path, "test-account"),
                           state_store=loop.state_store, now_provider=lambda: now[0])

    now[0] = now[0].replace(hour=11)
    broker.last_quotes["TEST"] = quote(105)
    restored = restart()
    summary = restored.run_once()
    assert not summary.exits and not restored.exit_plans["TEST"].liquidation_requested
    assert legs(restored) == ([target], [stop])
    assert not any(e.kind.startswith("protective_") for e in summary.events)
    assert (target.limit_price, stop.stop_price) == (Decimal("130"), Decimal("90"))
    now[0] = (now[0] + timedelta(days=1)).replace(hour=9, minute=30)  # the bot was down through the close
    broker.last_quotes["TEST"] = quote(112)
    summary = restart().run_once()
    assert [order.order_type for order in summary.exits] == [OrderType.MARKET]
    assert any(event.kind == "eod_flatten" and "reason=missed_prior_close" in event.detail for event in summary.events)
    assert target.status is stop.status is OrderStatus.CANCELED


def test_market_only_execution_never_falls_back_to_a_limit(tmp_path):
    loop, broker, ledger, now, quote = held(tmp_path)
    def reject(*args, **kwargs):
        raise RuntimeError("OPENAPI_SIM_REJECTION: MARKET NOT SUPPORTED")
    broker.submit_order = reject
    with pytest.raises(RuntimeError, match="MARKET NOT SUPPORTED"):
        loop._submit_execution_order("TEST", OrderSide.SELL, 10, OrderType.MARKET,
                                     LoopSummary(), trading_session="CORE")
    with pytest.raises(ValueError, match="market orders"):
        loop._submit_execution_order("TEST", OrderSide.SELL, 10, OrderType.LIMIT,
                                     LoopSummary(), trading_session="CORE", limit_price=99)
    now[0] = now[0].replace(hour=16)
    assert loop._exit_trading_session() == "CLOSED"


@pytest.mark.parametrize("pending", ["NaN", "-1", "89", "garbage"])
def test_corrupt_pending_amend_refuses_restart(tmp_path, pending):
    loop, broker, ledger, now, quote = held(tmp_path)
    stop = legs(loop)[1][0]
    ledger.data["orders"][ledger.key(stop)]["pending_stop_price"] = pending
    ledger.save()
    with pytest.raises(RuntimeError, match="reconcile before startup"):
        EquityPerformanceStore(ledger.path, "test-account")


PATHS = {"target": (("10:00:00", "11"), ("10:00:05", "14.5"), ("10:00:10", "14.5")),
         "stop": (("10:00:00", "11"), ("10:00:05", "8"), ("10:00:10", "8"))}


def recorded_hold(directory, day, *, outcome="target", end=None, spread=0):
    """Record a main pick through the production serializer: entry reports, then a dense, dated held-price path.

    The pick fills at the open near $10. By default the path rises through its +30% take-profit at 10:00:05;
    `outcome="stop"` falls through the 10% stop-loss instead. With `end`, neither leg is touched: the path holds
    at $11 from 10:00 and is recorded until that clock time, so only the closing-minute exit can end the trade.
    """
    from god_help_tradebot.recorder import SessionRecorder
    from god_help_tradebot.screen import MarketSnapshot

    recorder = SessionRecorder(directory)
    half = Decimal(str(spread)) / 2
    for step in rd.raw_day_lines(day, path=(), closing=(("09:30:05", 10),), spread=spread):
        when = datetime.fromisoformat(step["time"])
        for symbol, directions in step.get("confirmations", {}).items():
            for direction, report in directions.items():
                recorder.record_confirmation(when, symbol, direction, SimpleNamespace(**report))
        quotes = [Quote(row["symbol"], *[Decimal(str(row[key])) for key in ("bid", "ask", "last", "bid_volume", "ask_volume")],
                        asof=datetime.fromisoformat(row["asof"]) if row["asof"] else None)
                  for row in step.get("quotes", [])]
        snapshots = [MarketSnapshot(**{**row, "bid": row["price"] - spread / 2,
                                      "ask": row["price"] + spread / 2}) for row in step.get("snapshots", [])]
        if not snapshots and quotes and quotes[0].asof:
            recorder.record_selection(when, quotes, {"TEST": "up"}, {}, allocation=when > rd.at(day, "09:30:02"))
        else:
            recorder.record_step(when, snapshots, quotes)

    def held_quote(when, price):
        value = Decimal(price)
        recorder.record_step(when, [], [Quote("TEST", value - half, value + half, value, Decimal("100000"),
                                              Decimal("100000"), asof=when)])

    when = rd.at(day, "09:30:10")
    stop = rd.at(day, end or "10:00:00")
    while when < stop:
        price = "11" if when.hour >= 10 else "10"
        if when < rd.at(day, "09:33:00"):
            value = Decimal(price)
            recorder.record_selection(when, [Quote("TEST", value - half, value + half, value, Decimal("100000"),
                                                   Decimal("100000"), asof=when)], {"TEST": "up"}, {}, allocation=True)
        else:
            held_quote(when, price)
        when += timedelta(seconds=30)
    if end is None:
        for clock, price in PATHS[outcome]:
            held_quote(rd.at(day, clock), price)


def test_wide_recorded_books_are_eligible_and_replay_charges_spread_and_slippage(tmp_path):
    from god_help_tradebot.backtest import ExecutionStress
    from god_help_tradebot.research import ResearchPipeline

    day = date(2026, 12, 9)
    config = regular_session_strategy(BotConfig())
    results = []
    for name, spread, stress in (("tight", 0, ExecutionStress()),
                                ("wide", 1, ExecutionStress()),
                                ("slippage", 1, ExecutionStress(slippage_bps=50))):
        data = tmp_path / name / "data"
        recorded_hold(data, day, spread=spread)
        pipeline = ResearchPipeline(tmp_path / name / "research", data)
        pipeline.initialize(config)
        report = pipeline.run(datetime(2026, 12, 10, 8, tzinfo=EASTERN))
        assert report["recorded"]["eligible_days"] == 1 and report["status"] == "blocked_data"
        result = pipeline.replay_window([day.isoformat()], config, stress)
        assert result["trades"] == result["target_exits"] == 1 and result["on_time_exit_rate"] == 1
        assert not any(result[key] for key in ("errors", "missing_signals", "open_exposure", "exit_quote_gaps"))
        results.append(result["net_pnl"])
    assert results[0] > results[1] > results[2] > 0


def test_real_recording_replays_the_bracket_target_and_lab_stresses_without_peak_data(tmp_path):
    import json
    from god_help_tradebot.exits import BRACKET_RULES
    from god_help_tradebot.research import ResearchPipeline, STRESS_SCENARIOS, read_json, write_json
    from god_help_tradebot.strategy_lab import run_strategy_lab

    day = date(2026, 12, 9)
    data, root = tmp_path / "data", tmp_path / "research"
    recorded_hold(data, day)
    config = regular_session_strategy(BotConfig())
    pipeline = ResearchPipeline(root, data)
    pipeline.store.refresh(date(2026, 12, 10))
    result = pipeline.replay_window([day.isoformat()], config)
    assert result["trades"] == 1 and result["net_pnl"] > 0
    assert (result["main_trades"], result["fallback_trades"], result["target_exits"], result["stop_exits"],
            result["target_rate"]) == (1, 0, 1, 0, 1.0)
    assert not any(result[key] for key in ("errors", "missing_signals", "exit_quote_gaps", "truncated_exit_replay",
                                           "open_exposure"))
    assert result["exit_metric"] == "before_entry_session_close" and result["flat_days"] == [day.isoformat()]
    assert result["on_time_exit_rate"] == 1.0 and result["missed_exit_windows"] == 0
    assert result["by_day"][day.isoformat()]["trades"] == 1
    assert result["entry_limits"]["main"]["fully_filled"] >= 1
    assert "peak_inputs" not in (data / f"{day.isoformat()}.jsonl").read_text()
    stale = {"strategy_epoch": "regular-trailing-v1", "rules": "ten-am-trail-close-market-v2", "status": "measured"}
    write_json(root / "strategy-lab.json", stale)
    report = run_strategy_lab(root, replace(config, account_price_priority=True, max_spread_percent=1, spread_cap_enabled=True),
                              data_dir=data, now=datetime(2026, 12, 10, 8, tzinfo=EASTERN))
    assert read_json(root / "reports" / "strategy-lab-before-brackets.json") == stale
    assert (report["entry_policy"]["min_price"], report["entry_policy"]["max_price"],
            report["entry_policy"]["max_spread_percent"]) == (1, 20, None)
    assert report["entry_policy"]["spread_cap_enabled"] is False
    assert report["entry_policy"]["fallback_max_spread_percent"] is None
    assert report["entry_policy"]["fallback"]["target"] == .04
    assert report["entry_policy"]["fallback"]["stop"] == .02
    assert report["entry_policy"]["main_reach_gate"]["min_prior_session_range"] == 25
    assert report["status"] == "incomplete_evidence" and len(report["stress"]) == len(STRESS_SCENARIOS)
    limited = next(item["result"] for item in report["stress"] if item["scenario"]["share_limit"] == 4999)
    assert limited["share_limit_rejections"] == limited["share_limit_retries"] == 1
    assert limited["entry_limits"]["main"]["fully_filled"] >= 2 and not limited["errors"]
    assert limited["target_exits"] == limited["main_trades"] == 1
    refused = next(item["result"] for item in report["stress"] if item["scenario"]["reject_brackets"])
    assert refused["target_exits"] == refused["trades"] == 1 and not refused["errors"] and not refused["open_exposure"]
    assert set(report["blockers"]) == {"review_seed_gaps", "missing_final_boards", "decision_reproduction"}
    throttled = next(item["result"] for item in report["stress"] if item["scenario"]["throttle_brackets"])
    assert throttled["protection_throttles"] == 2 and throttled["protection_gap_alerts"]
    assert throttled["trades"] == 1 and not throttled["open_exposure"]
    assert report["published"] == {} and read_json(root / "lab-findings.json")["parameters"] == {}
    assert report["work"] == {"replays": 1 + len(STRESS_SCENARIOS), "cache_hits": 0, "skipped": 0}
    again = run_strategy_lab(root, config, data_dir=data, now=datetime(2026, 12, 10, 9, tzinfo=EASTERN))
    assert again["work"] == {"replays": 0, "cache_hits": 1 + len(STRESS_SCENARIOS), "skipped": 0}
    assert json.loads((root / "strategy-lab.json").read_text())["rules"] == BRACKET_RULES


def test_replay_books_targets_and_stops_separately(tmp_path):
    from god_help_tradebot.research import ResearchPipeline

    target_day, stop_day = date(2026, 12, 9), date(2026, 12, 10)
    data = tmp_path / "data"
    recorded_hold(data, target_day)
    recorded_hold(data, stop_day, outcome="stop")
    pipeline = ResearchPipeline(tmp_path / "research", data)
    pipeline.store.refresh(date(2026, 12, 11))
    config = regular_session_strategy(BotConfig())
    stopped = pipeline.replay_window([stop_day.isoformat()], config)
    assert (stopped["trades"], stopped["target_exits"], stopped["stop_exits"], stopped["target_rate"]) == (1, 0, 1, 0.0)
    assert stopped["net_pnl"] < 0 and not stopped["open_exposure"] and not stopped["errors"]
    both = pipeline.replay_window([target_day.isoformat(), stop_day.isoformat()], config)
    assert (both["main_trades"], both["target_exits"], both["stop_exits"], both["target_rate"]) == (2, 1, 1, 0.5)
    paths = both["execution_paths"]
    assert not paths["promotion_eligible"] and paths["by_tier"]["main_long"]["observed"] == 2
    assert not (data / "paper_paths").exists()


@pytest.mark.parametrize("end", ["16:00:00", "15:59:11"])
def test_replay_exits_at_the_closing_minute_and_never_carries_overnight(tmp_path, end):
    """The live closing exit is the held symbol's last recorded quote (15:59:10), or the path runs to the bell."""
    from god_help_tradebot.research import ResearchPipeline, acceptable
    from god_help_tradebot.recorder import SessionRecorder

    first, second = date(2026, 12, 9), date(2026, 12, 10)
    data = tmp_path / "data"
    recorded_hold(data, first, end=end)
    recorder = SessionRecorder(data)
    for second_offset in (0, 5):
        when = datetime(2026, 12, 10, 9, 30, second_offset, tzinfo=EASTERN)
        recorder.record_step(when, [], [Quote("TEST", *[Decimal("13")] * 3, Decimal("100000"), Decimal("100000"), asof=when)])
    pipeline = ResearchPipeline(tmp_path / "research", data)
    pipeline.store.refresh(date(2026, 12, 11))
    config = regular_session_strategy(BotConfig())
    for days in ([first.isoformat()], [first.isoformat(), second.isoformat()]):
        result = pipeline.replay_window(days, config)
        assert result["trades"] == 1 and result["by_day"][first.isoformat()]["trades"] == 1
        assert result["target_exits"] == result["stop_exits"] == 0
        assert not any(result[key] for key in ("errors", "open_exposure", "exit_quote_gaps", "truncated_exit_replay"))
        assert result["on_time_exit_rate"] == 1.0 and result["overnight_trades"] == 0
        assert first.isoformat() in result["flat_days"] and result["net_pnl"] > 0
        assert acceptable(result, result, 1, improvement=False)
    assert pipeline.replay_window([second.isoformat()], config)["trades"] == 0


def test_replay_never_fabricates_an_exit_for_a_path_that_ends_without_one(tmp_path):
    from god_help_tradebot.research import ResearchPipeline, acceptable
    from god_help_tradebot.recorder import SessionRecorder

    first, second = date(2026, 12, 9), date(2026, 12, 10)
    data = tmp_path / "data"
    recorded_hold(data, first, end="14:00:00")
    recorder = SessionRecorder(data)
    when = datetime(2026, 12, 10, 9, 30, tzinfo=EASTERN)
    recorder.record_step(when, [], [Quote("TEST", *[Decimal("13")] * 3, Decimal("100000"), Decimal("100000"), asof=when)])
    pipeline = ResearchPipeline(tmp_path / "research", data)
    pipeline.store.refresh(date(2026, 12, 11))
    config = regular_session_strategy(BotConfig())
    partial = pipeline.replay_window([first.isoformat()], config)
    assert partial["trades"] == 0 and partial["open_exposure"] and partial["truncated_exit_replay"]
    assert not acceptable(partial, partial, 0, improvement=False)
    together = pipeline.replay_window([first.isoformat(), second.isoformat()], config)
    assert together["exit_quote_gaps"] and not acceptable(together, together, 0, improvement=False)


def test_continuous_replay_cache_is_invalidated_by_a_bracket_rule_change(tmp_path, monkeypatch):
    from god_help_tradebot import exits
    from god_help_tradebot.research import ResearchPipeline

    day = date(2026, 12, 9)
    recorded_hold(tmp_path / "data", day)
    pipeline = ResearchPipeline(tmp_path / "research", tmp_path / "data")
    pipeline.store.refresh(date(2026, 12, 10))
    config = regular_session_strategy(BotConfig())
    pipeline.replay_window([day.isoformat()], config)
    pipeline.replay_window([day.isoformat()], config)
    assert (pipeline.work["replays"], pipeline.work["cache_hits"]) == (1, 1)
    monkeypatch.setattr(exits, "BRACKET_RULES", "changed-bracket-rules")
    pipeline.replay_window([day.isoformat()], config)
    assert (pipeline.work["replays"], pipeline.work["cache_hits"]) == (2, 1)


def test_new_research_never_promotes_inactive_peak_or_limit_knobs():
    from god_help_tradebot.research import compatible_parameters, execution_grid, research_parameters, research_variants
    config = regular_session_strategy(BotConfig())
    assert execution_grid(config) == (("selection_profile", (0, 1, 2)), ("confirmation_profile", (0, 1, 2)),
                                      ("exit_chase_polls", (1, 2, 4)))
    parameters = research_parameters(config)
    assert len(research_variants(config)) == 26
    assert compatible_parameters(config, {**parameters, "selection_profile": 2, "confirmation_profile": 1})
    assert compatible_parameters(config, {**parameters, "exit_chase_polls": 4})
    assert not compatible_parameters(config, {**parameters, "entry_chase_polls": 1})
    assert not compatible_parameters(config, {**parameters, "max_limit_slippage_percent": 0.1})

def test_both_webull_legs_must_be_confirmed_before_more_exposure(tmp_path):
    from god_help_tradebot.broker import WebullSandboxBroker

    loop, paper, ledger, now, quote = held(tmp_path)
    (target,), (stop,) = legs(loop)
    position = paper.get_position("TEST")
    broker = WebullSandboxBroker()
    broker._orders = paper.orders
    loop.broker = broker
    stop.broker_status = "SUBMITTED"
    target.broker_status = "PENDING"
    summary = LoopSummary()
    assert not loop._ensure_bracket_protection("TEST", position, summary)
    assert summary.events[-1].kind == "protection_wait"
    target.broker_status = "SUBMITTED"
    assert loop._ensure_bracket_protection("TEST", position, summary)
    loop._cancel_requested.add(stop.order_id)
    assert not loop._ensure_bracket_protection("TEST", position, summary)


def test_depth_failure_does_not_block_protection_or_closing_minute_exit(tmp_path, monkeypatch):
    broker = PaperBroker(10000)
    def outage(symbol):
        raise TimeoutError("market data unavailable")
    monkeypatch.setattr(broker, "get_latest_quote", outage)
    events = []
    loop, broker, ledger, now, quote = held(tmp_path, broker=broker, events=events)
    assert any(e.kind == "held_quote_gap" for e in events)
    assert_bracketed(loop, broker)
    now[0] = now[0].replace(hour=15, minute=59)
    exit_order, = loop.run_once().exits
    assert exit_order.order_type is OrderType.MARKET and not loop._protection_orders("TEST")


def test_missing_target_uses_fresh_book_and_missing_stop_liquidates(tmp_path):
    loop, broker, ledger, now, quote = held(tmp_path)
    (target,), (stop,) = legs(loop)
    target.status = OrderStatus.CANCELED
    broker.last_quotes["TEST"] = quote(132, age=31)
    summary = loop.run_once()
    assert not summary.exits
    assert any(e.kind == "bracket_target_lost" for e in summary.events)
    assert stop.status is OrderStatus.OPEN
    stop.status = OrderStatus.CANCELED
    summary = loop.run_once()
    assert any(e.kind == "exit_triggered" and "protection_failure_exit" in e.detail for e in summary.events)
    assert [o.quantity for o in summary.exits] == [10]


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("hit_target", [False, True])
def test_fallback_broker_pair_survives_restart_and_exits_on_first_leg(tmp_path, short, hit_target):
    loop, broker, ledger, now, quote = held(tmp_path, fallback=True, short=short)
    assert_bracketed(loop, broker)
    [target], [stop] = legs(loop)
    assert target.limit_price == (96 if short else 104)
    assert stop.stop_price == (102 if short else 98)
    now[0] = now[0].replace(hour=14)
    broker.restore_tracked_order = lambda client_id, record: next(
        order for order in broker.orders.values() if order.client_order_id == client_id)
    restored = MonitorLoop(broker, loop.config, performance_store=EquityPerformanceStore(ledger.path, "test-account"),
                           state_store=loop.state_store, now_provider=lambda: now[0])
    restored.run_once()
    assert_bracketed(restored, broker)
    assert restored.exit_plans["TEST"].target_price == target.limit_price
    assert restored.exit_plans["TEST"].stop_price == stop.stop_price
    broker.process_quote(quote(target.limit_price if hit_target else (150 if short else 50)))
    summary = restored.run_once()
    assert not summary.exits and not restored._protection_orders()
    assert not any(e.kind == "error" for e in summary.events)
    trade, = restored.performance_store.data["trades"]
    assert trade["exit_trigger"] == ("take_profit_order" if hit_target else "broker_stop_exit")
    assert trade["fallback"] and trade["diagnostic"]["loss_beyond_stop"] == (not hit_target)


def test_lost_target_uses_its_own_basis_not_other_chunks(tmp_path):
    loop, broker, ledger, now, quote = held(tmp_path)
    add_chunk(loop, broker, ledger, 7)
    broker.process_quote(quote(110))
    loop.run_once()
    first, second = legs(loop)[0]
    assert (first.limit_price, second.limit_price) == (Decimal("130"), Decimal("143"))
    second.status = OrderStatus.CANCELED
    broker.last_quotes["TEST"] = quote(140)
    assert not loop.run_once().exits
    broker.last_quotes["TEST"] = quote(143)
    exit_order, = loop.run_once().exits
    assert exit_order.quantity == 17
