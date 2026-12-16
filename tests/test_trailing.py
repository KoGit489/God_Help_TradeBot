from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from god_help_tradebot.config import BotConfig, regular_session_strategy
from god_help_tradebot.monitor import LoopSummary, MonitorLoop
from god_help_tradebot.paper import OrderSide, OrderStatus, OrderType, PaperBroker, Quote
from god_help_tradebot.schedule import EASTERN
from god_help_tradebot.state import EquityPerformanceStore, StateStore


@pytest.mark.parametrize("side,price", [(OrderSide.BUY, "1.74"), (OrderSide.SHORT, "2.95")])
@pytest.mark.parametrize("lower_on_stop", [True, False])
def test_opening_share_refusals_reduce_same_pick_and_protect_actual_fills(tmp_path, side, price, lower_on_stop):
    from types import SimpleNamespace
    import recorded_days as rd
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
    symbol = "SCNX" if side is OrderSide.BUY else "UCAR"
    row = rd.snapshot_row(symbol, float(price), 300000)
    if side is OrderSide.SHORT:
        row.update(change_percent=-5, day_high=float(price) + 2)
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "paper")
    loop = MonitorLoop(broker, regular_session_strategy(BotConfig()), performance_store=ledger,
                       now_provider=lambda: clock[0], allow_entries=True, recorder=SessionRecorder(tmp_path / "data"),
                       snapshot_provider=lambda: [MarketSnapshot(**row)],
                       confirmation=lambda _: SimpleNamespace(score=.9, passed=True, signals_present=4,
                                                              threshold=.5, base_threshold=.5))
    for _ in range(5):
        broker.process_quote(Quote(symbol, *[Decimal(price)] * 3, Decimal(100000), Decimal(100000), asof=clock[0]))
        result = loop.run_once()
        assert not any(e.kind in {"error", "entry_blocked", "protection_failure_exit"} for e in result.events)
        if result.entries:
            assert ledger.data["allocation"]["quantity"] == result.entries[0].quantity
        clock[0] += timedelta(seconds=3)
    entries = [size for action, size in attempts if action == side]
    assert entries[:3] == [199999, 99999, 49999] and len(entries) > 3
    if not lower_on_stop:
        assert entries[3:5] == [49998, 24999]
    assert all(0 < size <= 24999 for size in entries[3 if lower_on_stop else 4:])
    stops = loop._protection_orders(symbol)
    assert len({o.quantity for o in stops}) == len(stops)
    assert sum(o.quantity for o in stops) == abs(broker.get_position(symbol).quantity)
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
        assert check["rejected_sizes"] == {f"{symbol}:{side.value}": 49998}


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
    from types import SimpleNamespace
    import recorded_days as rd
    from god_help_tradebot.screen import MarketSnapshot
    from god_help_tradebot.recorder import SessionRecorder
    from god_help_tradebot.research import ResearchPipeline
    from god_help_tradebot.paper import WEBULL_DEPTH_BASIS

    clock = [datetime(2026, 12, 14, 9, 29, tzinfo=EASTERN)]
    broker = PaperBroker(1_067_481)
    broker.get_buying_power = lambda: broker.cash
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "paper")
    snapshot = MarketSnapshot(**rd.snapshot_row("TEST", 10, 300000))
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
    assert sum(order.quantity for order in loop._protection_orders("TEST")) == broker.get_position("TEST").quantity
    assert all(order.order_type == OrderType.STOP for order in broker.orders.values() if order.side == OrderSide.SELL)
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
                       snapshot_provider=lambda: pytest.fail("late scan"))
    with pytest.raises(ValueError, match="entry window changed"):
        loop._submit_execution_order("TEST", OrderSide.BUY, 1, OrderType.MARKET, LoopSummary(),
                                     trading_session="CORE", entry=True)
    assert not broker.orders
    for minute in (33, 34, 35, 40):
        clock[0] = clock[0].replace(minute=minute)
        assert not loop.run_once().events


def test_small_entry_and_reduced_protection_do_not_extend_the_entry_window(tmp_path):
    from types import SimpleNamespace
    import recorded_days as rd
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
    snapshot = MarketSnapshot(**rd.snapshot_row("TEST", 10, 300000))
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
    assert sum(stop.quantity for stop in loop._protection_orders("TEST")) == 98


def test_direct_backtest_uses_recorded_opening_trend_and_allocation_checks(tmp_path):
    from datetime import date
    from god_help_tradebot.backtest import load_timeline, run_backtest

    day = date(2026, 12, 9)
    recorded_trail(tmp_path, day)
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


def held(tmp_path, *, short=False, fallback=False, moment=None):
    now = [moment or datetime(2026, 12, 10, 9, 31, tzinfo=EASTERN)]
    broker = PaperBroker(10000)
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
    return loop, broker, ledger, now, quote


def test_exit_requests_all_chunk_cancellations_and_waits_for_the_last_ack(tmp_path, monkeypatch):
    loop, broker, ledger, now, quote = held(tmp_path)
    chunk = broker.submit_order("TEST", OrderSide.BUY, 7, OrderType.MARKET)
    ledger.track_order(chunk, "ENTRY")
    loop._entry_order_ids.add(chunk.order_id)
    broker.process_quote(quote(100))
    loop.run_once()
    first, second = loop._protection_orders("TEST")
    requests = []
    cancel = loop._cancel_confirmed

    def pending(order_id, symbol, summary):
        requests.append(order_id)
        return order_id != first.order_id and cancel(order_id, symbol, summary)

    monkeypatch.setattr(loop, "_cancel_confirmed", pending)
    now[0] = now[0].replace(hour=15, minute=59)
    assert not loop.run_once().exits
    assert requests == [first.order_id, second.order_id]
    assert second.status is OrderStatus.CANCELED and first.status is OrderStatus.OPEN
    monkeypatch.setattr(loop, "_cancel_confirmed", cancel)
    now[0] += timedelta(seconds=5)
    exit_order, = loop.run_once().exits
    assert first.status is OrderStatus.CANCELED
    assert exit_order.quantity == 17 and exit_order.order_type is OrderType.MARKET


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
def test_ten_am_trail_uses_activation_price_never_pre_activation_extreme(tmp_path, short, fallback):
    loop, broker, ledger, now, quote = held(tmp_path, short=short, fallback=fallback)
    initial = loop._protection_orders("TEST")[0]
    assert initial.stop_price == Decimal("110" if short else "90")
    now[0] = now[0].replace(hour=9, minute=59, second=59)
    broker.process_quote(quote(80 if short else 120))
    loop.run_once()
    assert not loop.exit_plans["TEST"].trailing_active
    assert initial.stop_price == Decimal("110" if short else "90")
    now[0] = now[0].replace(hour=10, minute=0, second=0)
    broker.process_quote(quote(95 if short else 105))
    summary = loop.run_once()
    expected = Decimal("95.95" if short else "103.95")
    assert loop.exit_plans["TEST"].trailing_active
    assert initial.stop_price == expected
    assert initial.status is OrderStatus.OPEN
    assert len(loop._protection_orders("TEST")) == 1
    assert initial.time_in_force == "GTC"
    assert ledger.data["active"]["TEST"]["trailing"]["stop"] == str(expected)
    assert any(event.kind == "trailing_stop_confirmed" for event in summary.events)
    assert not any("peak" in event.kind for event in summary.events)


@pytest.mark.parametrize("short", [False, True])
def test_trail_ratchets_then_stops_at_market_not_at_target(tmp_path, short):
    loop, broker, ledger, now, quote = held(tmp_path, short=short)
    now[0] = now[0].replace(hour=10, minute=0)
    broker.process_quote(quote(100))
    loop.run_once()
    stop = loop._protection_orders("TEST")[0]
    now[0] += timedelta(seconds=5)
    broker.process_quote(quote(90 if short else 110))
    loop.run_once()
    tight = stop.stop_price
    now[0] = now[0].replace(hour=15, minute=58)
    broker.process_quote(quote(90.1 if short else 109.9))
    summary = loop.run_once()
    assert not summary.exits and not loop.exit_plans["TEST"].liquidation_requested
    assert stop.stop_price == tight
    now[0] += timedelta(seconds=5)
    broker.process_quote(quote(91 if short else 108))
    loop.run_once()
    assert broker.get_position("TEST").quantity == 0
    assert ledger.data["trades"][0]["exit_average_price"] == ("91" if short else "108")
    assert stop.order_type is OrderType.STOP and stop.stop_triggered
    now[0] = now[0].replace(minute=59, second=0)
    broker.process_quote(quote(100))
    summary = loop.run_once()
    assert not summary.exits and len(ledger.data["trades"]) == 1


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
def test_closing_minute_market_exit_when_the_trail_was_not_hit(tmp_path, short, fallback):
    loop, broker, ledger, now, quote = held(tmp_path, short=short, fallback=fallback)
    stop = loop._protection_orders("TEST")[0]
    now[0] = now[0].replace(hour=10, minute=0)
    broker.process_quote(quote(100))
    loop.run_once()
    armed = stop.stop_price
    assert armed == Decimal("101.00" if short else "99.00")
    now[0] = now[0].replace(hour=15, minute=58, second=59)
    broker.process_quote(quote(100.2 if short else 99.8))
    assert not loop.run_once().exits
    now[0] = now[0].replace(minute=59, second=0)
    broker.last_quotes["TEST"] = quote(99 if short else 101)
    summary = loop.run_once()
    assert [(order.side, order.order_type, order.trading_session) for order in summary.exits] == [
        (OrderSide.BUY if short else OrderSide.SELL, OrderType.MARKET, "CORE")]
    assert stop.status is OrderStatus.CANCELED and stop.stop_price == armed
    assert [event.detail for event in summary.events if event.kind == "eod_flatten"] == [
        "submitted 10 at market; session=CORE; reason=closing_minute"]
    assert not any(event.kind.startswith("trailing_stop_") for event in summary.events)
    broker.process_quote(quote(99 if short else 101))
    now[0] += timedelta(seconds=2)
    summary = loop.run_once()
    position = broker.get_position("TEST")
    assert not summary.exits and (position is None or position.quantity == 0)
    assert not ledger.data["active"] and not ledger.data["orders"]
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


@pytest.mark.parametrize("short", [False, True])
def test_ten_percent_stop_loss_is_kept_before_and_after_the_trail_arms(tmp_path, short):
    loop, broker, ledger, now, quote = held(tmp_path, short=short)
    stop = loop._protection_orders("TEST")[0]
    floor = Decimal("110" if short else "90")
    assert (stop.stop_price, stop.order_type, stop.time_in_force) == (floor, OrderType.STOP, "GTC")
    now[0] = now[0].replace(hour=10, minute=0)
    broker.process_quote(quote(108 if short else 92))
    loop.run_once()
    assert loop.exit_plans["TEST"].trailing_active
    assert stop.stop_price == Decimal("109.08" if short else "91.08")
    now[0] += timedelta(seconds=5)
    broker.process_quote(quote(109.9 if short else 90.1))
    loop.run_once()
    assert stop.stop_price == Decimal("109.08" if short else "91.08")


@pytest.mark.parametrize("short", [False, True])
def test_trail_never_loosens_past_the_ten_percent_stop_when_armed_below_it(tmp_path, short):
    loop, broker, ledger, now, quote = held(tmp_path, short=short)
    stop = loop._protection_orders("TEST")[0]
    floor = Decimal("110" if short else "90")
    now[0] = now[0].replace(hour=10, minute=0)
    broker.last_quotes["TEST"] = quote(110.2 if short else 89.8)
    summary = loop.run_once()
    kinds = [event.kind for event in summary.events]
    assert kinds == ["trailing_stop_armed", "exit_triggered", "trailing_stop_exit"]
    assert loop.exit_plans["TEST"].stop_price == floor and stop.stop_price == floor
    broker.process_quote(quote(110.2 if short else 89.8))
    loop.run_once()
    assert broker.get_position("TEST").quantity == 0
    assert ledger.data["trades"][0]["exit_average_price"] == ("110.2" if short else "89.8")


def test_stale_and_future_quotes_do_not_arm_or_loosen_trail(tmp_path):
    loop, broker, ledger, now, quote = held(tmp_path)
    now[0] = now[0].replace(hour=10, minute=0)
    for age in (31, -1, 1):
        broker.last_quotes["TEST"] = quote(110, age=age)
        summary = loop.run_once()
        assert not loop.exit_plans["TEST"].trailing_active
        assert not any(event.kind == "error" for event in summary.events)
    broker.last_quotes["TEST"] = quote(105)
    loop.run_once()
    assert loop.exit_plans["TEST"].stop_price == Decimal("103.95")


def test_depth_only_trail_uses_sellable_bid_not_midpoint(tmp_path):
    from god_help_tradebot.paper import WEBULL_DEPTH_BASIS
    loop, broker, ledger, now, quote = held(tmp_path)
    now[0] = now[0].replace(hour=10, minute=0)
    broker.last_quotes["TEST"] = replace(quote(102), bid=Decimal(100), ask=Decimal(104),
                                        reference_price_basis=WEBULL_DEPTH_BASIS)
    loop.run_once()
    assert loop._protection_orders("TEST")[0].stop_price == Decimal("99.00")


def test_restart_preserves_trail_and_a_missed_close_exits_at_market_next_open(tmp_path):
    loop, broker, ledger, now, quote = held(tmp_path)
    now[0] = now[0].replace(hour=10, minute=0)
    broker.process_quote(quote(110))
    loop.run_once()
    broker.restore_tracked_order = lambda client_id, record: next(
        order for order in broker.orders.values() if order.client_order_id == client_id)

    def restart():
        return MonitorLoop(broker, loop.config, performance_store=EquityPerformanceStore(ledger.path, "test-account"),
                           state_store=loop.state_store, now_provider=lambda: now[0])

    now[0] = now[0].replace(hour=11)
    broker.last_quotes["TEST"] = quote(109.8)
    restored = restart()
    summary = restored.run_once()
    assert not summary.exits and not restored.exit_plans["TEST"].liquidation_requested
    assert restored.exit_plans["TEST"].stop_price == Decimal("108.90")
    assert restored.exit_plans["TEST"].trailing_extreme == Decimal("110")
    stop = restored._protection_orders("TEST")[0]
    now[0] = (now[0] + timedelta(days=1)).replace(hour=9, minute=30)  # the bot was down through the close
    broker.last_quotes["TEST"] = quote(112)
    summary = restart().run_once()
    assert [order.order_type for order in summary.exits] == [OrderType.MARKET]
    assert any(event.kind == "eod_flatten" and "reason=missed_prior_close" in event.detail for event in summary.events)
    assert stop.status is OrderStatus.CANCELED and stop.stop_price == Decimal("108.90")


def test_late_entry_arms_immediately_and_additional_fill_does_not_reset_trail(tmp_path):
    loop, broker, ledger, now, quote = held(tmp_path, moment=datetime(2026, 12, 10, 11, tzinfo=EASTERN))
    assert loop.exit_plans["TEST"].stop_price == Decimal("99.00")
    order = broker.submit_order("TEST", OrderSide.BUY, 1, OrderType.MARKET)
    ledger.track_order(order, "ENTRY")
    loop._entry_order_ids.add(order.order_id)
    now[0] += timedelta(seconds=5)
    broker.process_quote(quote(99.8))
    loop.run_once()
    assert loop.exit_plans["TEST"].stop_price == Decimal("99.00")
    assert sum(o.quantity for o in loop._protection_orders("TEST")) == 11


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


@pytest.mark.parametrize("uncertain", [False, True])
def test_refused_or_uncertain_amend_keeps_stop_and_retries_same_order(tmp_path, uncertain):
    loop, broker, ledger, now, quote = held(tmp_path)
    stop = loop._protection_orders("TEST")[0]
    calls, original = [], broker.replace_stop_order
    def amend(order_id, target):
        calls.append((order_id, target))
        if len(calls) == 1:
            if uncertain:
                raise TimeoutError("response lost")
            raise RuntimeError("OPENAPI_SIM_REJECTION: modification refused")
        return original(order_id, target)
    broker.replace_stop_order = amend
    now[0] = now[0].replace(hour=10, minute=0)
    broker.last_quotes["TEST"] = quote(110)
    summary = loop.run_once()
    assert stop.status is OrderStatus.OPEN and stop.stop_price == Decimal("90")
    assert bool(stop.pending_stop_price) == uncertain
    assert any(event.kind == ("error" if uncertain else "trailing_stop_wait") for event in summary.events)
    restored = EquityPerformanceStore(ledger.path, "test-account")
    assert bool(restored.data["orders"][ledger.key(stop)]["pending_stop_price"]) == uncertain
    now[0] += timedelta(seconds=5)
    broker.last_quotes["TEST"] = quote(110)
    loop.run_once()
    if uncertain:
        assert len(calls) == 1
        now[0] += timedelta(seconds=25)
        broker.last_quotes["TEST"] = quote(110)
        loop.run_once()
    assert calls == [(stop.order_id, Decimal("108.90"))] * 2
    assert len(loop._protection_orders("TEST")) == 1 and stop.stop_price == Decimal("108.90")
    assert stop.pending_stop_price is None


def test_software_trail_exits_at_market_if_broker_will_not_amend(tmp_path):
    loop, broker, ledger, now, quote = held(tmp_path)
    def reject(*args):
        raise RuntimeError("OPENAPI_SIM_REJECTION: modification refused")
    broker.replace_stop_order = reject
    now[0] = now[0].replace(hour=10, minute=0)
    broker.process_quote(quote(110))
    loop.run_once()
    now[0] += timedelta(seconds=5)
    broker.process_quote(quote(108.90))
    summary = loop.run_once()
    assert summary.exits and all(order.order_type is OrderType.MARKET for order in summary.exits)
    assert all(order.status is not OrderStatus.OPEN for order in broker.orders.values() if order.order_type is OrderType.STOP)
    now[0] += timedelta(seconds=5)
    broker.process_quote(quote(108.9))
    loop.run_once()
    assert not ledger.data["active"] and len(ledger.data["trades"]) == 1


@pytest.mark.parametrize("pending", ["NaN", "-1", "89", "garbage"])
def test_corrupt_pending_amend_refuses_restart(tmp_path, pending):
    loop, broker, ledger, now, quote = held(tmp_path)
    stop = loop._protection_orders("TEST")[0]
    ledger.data["orders"][ledger.key(stop)]["pending_stop_price"] = pending
    ledger.save()
    with pytest.raises(RuntimeError, match="reconcile before startup"):
        EquityPerformanceStore(ledger.path, "test-account")


def recorded_trail(directory, day, *, end=None, spread=0):
    """Use the production serializer for entry reports and a dense, dated held-price path.

    Without `end` the price path ends where the live 1% trail exit happened; with `end` a trail that is
    never hit is recorded until that clock time."""
    from types import SimpleNamespace
    import recorded_days as rd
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
    when = rd.at(day, "09:30:10")
    stop = rd.at(day, end or "10:00:00")
    while when < stop:
        price = Decimal("11" if when.hour >= 10 else "10")
        quotes = [Quote("TEST", price - half, price + half, price, Decimal("100000"), Decimal("100000"), asof=when)]
        if when < rd.at(day, "09:33:00"):
            recorder.record_selection(when, quotes, {"TEST": "up"}, {}, allocation=True)
        else:
            recorder.record_step(when, [], quotes)
        when += timedelta(seconds=30)
    if end is None:
        for clock, price in (("10:00:00", "11"), ("10:00:05", "12"), ("10:00:10", "11.9"), ("10:00:15", "11.88")):
            when, value = rd.at(day, clock), Decimal(price)
            recorder.record_step(when, [], [Quote("TEST", value - half, value + half, value, Decimal("100000"), Decimal("100000"), asof=when)])


def test_wide_recorded_books_are_eligible_and_replay_charges_spread_and_slippage(tmp_path):
    from datetime import date
    from god_help_tradebot.backtest import ExecutionStress
    from god_help_tradebot.research import ResearchPipeline

    day = date(2026, 12, 9)
    config = regular_session_strategy(BotConfig())
    results = []
    for name, spread, stress in (("tight", 0, ExecutionStress()),
                                ("wide", 1, ExecutionStress()),
                                ("slippage", 1, ExecutionStress(slippage_bps=50))):
        data = tmp_path / name / "data"
        recorded_trail(data, day, spread=spread)
        pipeline = ResearchPipeline(tmp_path / name / "research", data)
        pipeline.initialize(config)
        report = pipeline.run(datetime(2026, 12, 10, 8, tzinfo=EASTERN))
        assert report["recorded"]["eligible_days"] == 1 and report["status"] == "blocked_data"
        result = pipeline.replay_window([day.isoformat()], config, stress)
        assert result["trades"] == 1 and result["on_time_exit_rate"] == 1
        assert not any(result[key] for key in ("errors", "missing_signals", "open_exposure", "trailing_quote_gaps"))
        results.append(result["net_pnl"])
    assert results[0] > results[1] > results[2]


def test_real_recording_replays_market_trail_and_lab_stresses_without_peak_data(tmp_path):
    import json
    from datetime import date
    from god_help_tradebot.research import ResearchPipeline, STRESS_SCENARIOS, read_json, write_json
    from god_help_tradebot.strategy_lab import run_strategy_lab

    day = date(2026, 12, 9)
    data, root = tmp_path / "data", tmp_path / "research"
    recorded_trail(data, day)
    config = regular_session_strategy(BotConfig())
    pipeline = ResearchPipeline(root, data)
    pipeline.store.refresh(date(2026, 12, 10))
    result = pipeline.replay_window([day.isoformat()], config)
    assert result["trades"] == 1 and result["net_pnl"] > 0
    assert not any(result[key] for key in ("errors", "missing_signals", "trailing_quote_gaps", "open_exposure"))
    assert result["exit_metric"] == "before_entry_session_close" and result["flat_days"] == [day.isoformat()]
    assert result["on_time_exit_rate"] == 1.0 and result["missed_exit_windows"] == 0
    assert result["by_day"][day.isoformat()]["trades"] == 1
    assert result["entry_limits"]["main"]["fully_filled"] >= 1
    assert "peak_inputs" not in (data / f"{day.isoformat()}.jsonl").read_text()
    stale = {"strategy_epoch": "regular-trailing-v1", "rules": "ten-am-trail-close-market-v2", "status": "measured"}
    write_json(root / "strategy-lab.json", stale)
    report = run_strategy_lab(root, replace(config, account_price_priority=True, max_spread_percent=1, spread_cap_enabled=True),
                              data_dir=data, now=datetime(2026, 12, 10, 8, tzinfo=EASTERN))
    assert read_json(root / "reports" / "strategy-lab-before-trailing.json") == stale
    assert (report["entry_policy"]["min_price"], report["entry_policy"]["max_price"],
            report["entry_policy"]["max_spread_percent"]) == (1, 20, None)
    assert report["entry_policy"]["spread_cap_enabled"] is False
    assert report["entry_policy"]["fallback_max_spread_percent"] is None
    assert report["status"] == "incomplete_evidence" and len(report["stress"]) == len(STRESS_SCENARIOS)
    limited = next(item["result"] for item in report["stress"] if item["scenario"]["share_limit"] == 4999)
    assert limited["share_limit_rejections"] == limited["share_limit_retries"] == 1
    assert limited["entry_limits"]["main"]["fully_filled"] >= 2 and not limited["errors"]
    assert set(report["blockers"]) == {"review_seed_gaps", "missing_final_boards"}
    assert report["published"] == {} and read_json(root / "lab-findings.json")["parameters"] == {}
    assert report["work"] == {"replays": 1 + len(STRESS_SCENARIOS), "cache_hits": 0, "skipped": 0}
    again = run_strategy_lab(root, config, data_dir=data, now=datetime(2026, 12, 10, 9, tzinfo=EASTERN))
    assert again["work"] == {"replays": 0, "cache_hits": 1 + len(STRESS_SCENARIOS), "skipped": 0}
    assert json.loads((root / "strategy-lab.json").read_text())["rules"] == "adaptive-open-ten-am-one-percent-v4"


@pytest.mark.parametrize("end", ["16:00:00", "15:59:11"])
def test_replay_exits_at_the_closing_minute_and_never_carries_overnight(tmp_path, end):
    """The live closing exit is the held symbol's last recorded quote (15:59:10), or the path runs to the bell."""
    from datetime import date
    from god_help_tradebot.research import ResearchPipeline, acceptable
    from god_help_tradebot.recorder import SessionRecorder

    first, second = date(2026, 12, 9), date(2026, 12, 10)
    data = tmp_path / "data"
    recorded_trail(data, first, end=end)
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
        assert not any(result[key] for key in ("errors", "open_exposure", "trailing_quote_gaps", "truncated_trailing_replay"))
        assert result["on_time_exit_rate"] == 1.0 and result["overnight_trades"] == 0
        assert first.isoformat() in result["flat_days"] and result["net_pnl"] > 0
        assert acceptable(result, result, 1, improvement=False)
    assert pipeline.replay_window([second.isoformat()], config)["trades"] == 0


def test_replay_never_fabricates_an_exit_for_a_path_that_ends_without_one(tmp_path):
    from datetime import date
    from god_help_tradebot.research import ResearchPipeline, acceptable
    from god_help_tradebot.recorder import SessionRecorder

    first, second = date(2026, 12, 9), date(2026, 12, 10)
    data = tmp_path / "data"
    recorded_trail(data, first, end="14:00:00")
    recorder = SessionRecorder(data)
    when = datetime(2026, 12, 10, 9, 30, tzinfo=EASTERN)
    recorder.record_step(when, [], [Quote("TEST", *[Decimal("13")] * 3, Decimal("100000"), Decimal("100000"), asof=when)])
    pipeline = ResearchPipeline(tmp_path / "research", data)
    pipeline.store.refresh(date(2026, 12, 11))
    config = regular_session_strategy(BotConfig())
    partial = pipeline.replay_window([first.isoformat()], config)
    assert partial["trades"] == 0 and partial["open_exposure"] and partial["truncated_trailing_replay"]
    assert not acceptable(partial, partial, 0, improvement=False)
    together = pipeline.replay_window([first.isoformat(), second.isoformat()], config)
    assert together["trailing_quote_gaps"] and not acceptable(together, together, 0, improvement=False)

def test_continuous_replay_cache_is_invalidated_by_a_trailing_rule_change(tmp_path, monkeypatch):
    from datetime import date
    from god_help_tradebot import trailing
    from god_help_tradebot.research import ResearchPipeline

    day = date(2026, 12, 9)
    recorded_trail(tmp_path / "data", day)
    pipeline = ResearchPipeline(tmp_path / "research", tmp_path / "data")
    pipeline.store.refresh(date(2026, 12, 10))
    config = regular_session_strategy(BotConfig())
    pipeline.replay_window([day.isoformat()], config)
    pipeline.replay_window([day.isoformat()], config)
    assert (pipeline.work["replays"], pipeline.work["cache_hits"]) == (1, 1)
    monkeypatch.setattr(trailing, "TRAILING_RULES", "changed-trail-rules")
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
