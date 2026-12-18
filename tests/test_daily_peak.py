from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from god_help_tradebot.schedule import EASTERN, equity_order_session
from god_help_tradebot import BotConfig, MonitorLoop, PaperBroker, Quote
from god_help_tradebot.monitor import PEAK_REVIEW_RETRY_SECONDS, ExitPlan, LoopSummary
from god_help_tradebot.paper import OrderSide, OrderType, OrderStatus, PaperOrder, Position
from god_help_tradebot.state import EquityPerformanceStore, StateStore
from god_help_tradebot.orderflow import orderflow_score, full_day_extremes
from god_help_tradebot.peak import NewsSignal
from peak_scenarios import ENTRY_INDEX, fading_top, mirror, momentum, rollover


@pytest.mark.parametrize("timestamp, expected", [
    ("2026-11-24T00:00", "NIGHT"),   # Monday 11-23 overnight session into Tuesday
    ("2026-11-24T03:59", "NIGHT"),
    ("2026-11-30T03:59", "CLOSED"),  # Sunday night belongs to no market day's period
    ("2026-11-30T04:00", "ALL"),
    ("2026-11-24T04:00", "ALL"),
    ("2026-11-24T09:30", "CORE"),
    ("2026-11-24T16:00", "ALL"),
    ("2026-11-24T20:00", "NIGHT"),
    ("2026-11-24T23:59", "NIGHT"),
    ("2026-11-25T20:00", "CLOSED"),  # Thanksgiving eve: no overnight into the holiday
    ("2026-11-26T03:59", "CLOSED"),
    ("2026-11-27T12:59", "CORE"),
    ("2026-11-27T13:00", "ALL"),
    ("2026-11-27T20:00", "CLOSED"),
    ("2026-11-28T00:00", "CLOSED"),
    ("2026-11-20T19:59", "ALL"),
    ("2026-11-20T20:00", "CLOSED"),  # Friday night
    ("2026-11-29T19:59", "CLOSED"),
    ("2026-11-29T20:00", "CLOSED"),
    ("2027-01-17T20:00", "CLOSED"),  # Monday is MLK Day
    ("2027-01-15T20:00", "CLOSED"),  # Friday before MLK Day
])
def test_full_day_session_boundaries(timestamp, expected):
    assert equity_order_session(datetime.fromisoformat(timestamp).replace(tzinfo=EASTERN)) == expected


@pytest.mark.parametrize("timestamp", ["2026-11-30T04:00", "2026-11-30T09:29", "2026-11-30T16:00", "2026-11-30T19:59"])
def test_scheduler_extended_session_builds_valid_broker_limit_payload(timestamp):
    from god_help_tradebot.broker import WebullSandboxBroker

    session = equity_order_session(datetime.fromisoformat(timestamp).replace(tzinfo=EASTERN))
    broker = WebullSandboxBroker.__new__(WebullSandboxBroker)
    payload = broker._build_order_payload("TEST", OrderSide.BUY, 1, OrderType.LIMIT,
                                          limit_price=100, trading_session=session)
    assert payload["support_trading_session"] == "ALL"
    assert payload["order_type"] == "LIMIT"


def test_overnight_orders_are_limit_only_at_the_broker():
    from god_help_tradebot.broker import WebullSandboxBroker

    session = equity_order_session(datetime(2026, 11, 24, 21, tzinfo=EASTERN))
    broker = WebullSandboxBroker.__new__(WebullSandboxBroker)
    payload = broker._build_order_payload("TEST", OrderSide.BUY, 1, OrderType.LIMIT,
                                          limit_price=100, trading_session=session)
    assert (payload["support_trading_session"], payload["order_type"]) == ("NIGHT", "LIMIT")
    with pytest.raises(ValueError, match="LIMIT"):
        broker._build_order_payload("TEST", OrderSide.SELL, 1, OrderType.MARKET, trading_session=session)


def test_allocation_quantity_caps_orders_and_buys_exact_remainder():
    from god_help_tradebot.risk import allocation_quantity

    assert allocation_quantity(Decimal("500000"), Decimal("1"), Decimal("490000")) == 199999
    assert allocation_quantity(Decimal("2000"), Decimal("1"), Decimal("1245")) == 1245
    assert allocation_quantity(Decimal("2000"), Decimal("3"), Decimal("2.99")) == 0
    with pytest.raises(ValueError):
        allocation_quantity(Decimal("NaN"), Decimal("1"), Decimal("100"))


def test_full_allocation_spends_all_power_in_capped_limit_chunks(tmp_path):
    from god_help_tradebot.screen import MarketSnapshot, RankedCandidate, ProfiledCandidate

    target = Decimal(199999 * 2 + 1245)
    broker = PaperBroker(target)
    broker.get_buying_power = lambda: broker.cash
    quote = Quote("TEST", Decimal("1"), Decimal("1"), Decimal("1"))
    broker.last_quotes["TEST"] = quote
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    config = BotConfig(daily_peak_mode=True, account_price_priority=True, full_account_allocation=True)
    loop = MonitorLoop(broker, config, now_provider=_now, performance_store=ledger, allow_entries=True,
                       snapshot_provider=lambda: [])
    snapshot = MarketSnapshot("TEST", 1, 2, 100000, 100000, 1, 1, 1, 1)
    summary = LoopSummary()
    loop._enter((ProfiledCandidate(RankedCandidate(snapshot, 0.9), "momentum"), False), summary)
    assert summary.entries[0].quantity == 199999
    loop.run_once(summary)
    assert len(summary.entries) == 1  # the next chunk waits for the first fill
    broker.process_quote(quote)
    loop.run_once(summary)
    assert len(summary.entries) == 2
    for _ in range(8):
        broker.process_quote(quote)
        loop.run_once(summary)
    assert all(0 < order.quantity <= 199999 and order.order_type is OrderType.LIMIT for order in summary.entries)
    assert summary.entries[-1].limit_price == Decimal("1.00")
    assert {order.trading_session for order in summary.entries} == {"CORE"}
    assert sum(order.quantity for order in summary.entries) == int(target)
    assert broker.cash == 0
    assert ledger.data["allocation"] is None
    assert ledger.data["active"]["TEST"]["entry_quantity"] == int(target)
    assert ledger.data["trades"] == []
    assert loop._entry_fills["TEST"] == Decimal("1")
    assert loop.exit_plans["TEST"].quantity == int(target)
    quote = Quote("TEST", Decimal("0.90"), Decimal("0.90"), Decimal("0.90"))
    broker.last_quotes["TEST"] = quote
    for _ in range(4):
        loop.run_once(summary)
        broker.process_quote(quote)
    loop.run_once(summary)
    assert [order.quantity for order in summary.exits] == [199999, 199999, 1245]
    assert len(ledger.data["trades"]) == 1
    assert ledger.data["trades"][0]["entry_quantity"] == int(target)
    assert not ledger.data["active"]


def test_short_allocation_chunks_stop_at_starting_budget_despite_short_proceeds(tmp_path):
    from god_help_tradebot.screen import MarketSnapshot, RankedCandidate, ProfiledCandidate

    budget = Decimal(199999 * 2 + 1245)
    broker = PaperBroker(budget)
    broker.get_buying_power = lambda: broker.cash  # short fills credit proceeds, like Webull cash_balance
    quote = Quote("TEST", Decimal("1"), Decimal("1"), Decimal("1"))
    broker.last_quotes["TEST"] = quote
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    config = BotConfig(daily_peak_mode=True, account_price_priority=True, full_account_allocation=True)
    loop = MonitorLoop(broker, config, now_provider=_now, performance_store=ledger, allow_entries=True,
                       allow_shorts=True, snapshot_provider=lambda: [])
    snapshot = MarketSnapshot("TEST", 1, 2, 100000, 100000, 1, 1, 1, 1)
    summary = LoopSummary()
    loop._enter((ProfiledCandidate(RankedCandidate(snapshot, 0.9), "loser"), False), summary)
    for _ in range(6):
        broker.process_quote(quote)
        loop.run_once(summary)
    assert [(order.side, order.quantity) for order in summary.entries] == [
        (OrderSide.SHORT, 199999), (OrderSide.SHORT, 199999), (OrderSide.SHORT, 1245)]
    assert broker.positions["TEST"].quantity == -int(budget)
    assert ledger.data["allocation"] is None


def test_allocation_resumes_after_priced_fill_without_tracked_order(tmp_path):
    from god_help_tradebot.screen import MarketSnapshot, RankedCandidate, ProfiledCandidate

    broker = PaperBroker(500000)
    broker.get_buying_power = lambda: broker.cash
    quote = Quote("TEST", Decimal("1"), Decimal("1"), Decimal("1"))
    broker.last_quotes["TEST"] = quote
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    config = BotConfig(daily_peak_mode=True, account_price_priority=True, full_account_allocation=True)
    loop = MonitorLoop(broker, config, now_provider=_now, performance_store=ledger, allow_entries=True)
    snapshot = MarketSnapshot("TEST", 1, 2, 100000, 100000, 1, 1, 1, 1)
    summary = LoopSummary()
    loop._enter((ProfiledCandidate(RankedCandidate(snapshot, 0.9), "momentum"), False), summary)
    broker.process_quote(quote)
    loop._log_fills(summary)
    restored = MonitorLoop(broker, config, now_provider=_now, performance_store=EquityPerformanceStore(ledger.path, "account"),
                           allow_entries=True, snapshot_provider=lambda: [])
    restored.run_once(summary)
    assert [order.quantity for order in summary.entries] == [199999, 199999]


def _now():
    return datetime(2026, 11, 24, 11, tzinfo=EASTERN)


def _open():
    return _now().replace(hour=9, minute=31)


@pytest.mark.parametrize("short", [False, True])
def test_main_ignores_reversals_and_profit_targets_until_closing_minute(tmp_path, short, monkeypatch):
    now = [_now()]
    broker = PaperBroker(1000)
    position = Position(-10 if short else 10, Decimal("100"))
    broker.positions["TEST"] = position
    plan = ExitPlan("TEST", 10, Decimal("70" if short else "130"), Decimal("110" if short else "90"),
                    "short" if short else "long", opened_day="2026-11-24")
    store = StateStore(tmp_path / "state.json")
    reads = []

    def confirmation(symbol, direction):
        reads.append((symbol, direction))
        return SimpleNamespace(passed=True, signals_present=3)

    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), exit_plans={"TEST": plan},
                       now_provider=lambda: now[0], state_store=store, confirmation=lambda _: None)
    monkeypatch.setattr(loop, "_confirm", confirmation)
    summary = LoopSummary()
    for price in (70, 71, 72) if short else (130, 129, 128):
        assert not summary.exits
        quote = Quote("TEST", Decimal(price), Decimal(price), Decimal(price))
        broker.last_quotes["TEST"] = quote
        loop._maybe_exit("TEST", position, summary)
        now[0] += timedelta(seconds=5)
    assert not summary.exits and not reads
    # Quotes alone are too little evidence: with no bars or book the peak detector abstains instead of guessing.
    watch = [event.detail for event in summary.events if event.kind == "peak_watch"]
    assert watch and all("abstain" in detail for detail in watch)
    assert not any(event.kind == "exit_triggered" for event in summary.events)
    now[0] = now[0].replace(hour=15, minute=58, second=59)
    loop.run_once(summary)
    assert not summary.exits
    now[0] += timedelta(seconds=1)
    loop.run_once(summary)
    assert len(summary.exits) == 1
    assert summary.exits[0].side is (OrderSide.BUY if short else OrderSide.SELL)
    assert summary.exits[0].order_type is OrderType.LIMIT
    assert summary.exits[0].limit_price == (Decimal("73.44") if short else Decimal("125.44"))  # last 72 / 128, 2% collar
    assert summary.exits[0].status is OrderStatus.OPEN
    assert broker.positions["TEST"].quantity == (-10 if short else 10)
    assert reads == []
    assert any(event.kind == "eod_flatten" for event in summary.events)
    assert not any(event.kind in ("stop_loss_order", "take_profit_order") for event in summary.events)
    assert store.load()["TEST"].liquidation_requested


@pytest.mark.parametrize("short", [False, True], ids=["long", "short"])
@pytest.mark.parametrize("past_boundary", [False, True], ids=["exactly-10pct", "past-10pct"])
def test_stop_uses_fill_and_executable_side(tmp_path, short, past_boundary):
    broker = PaperBroker(1000)
    broker.positions["TEST"] = Position(-2 if short else 2, Decimal("100"))
    # The plan's quoted stop is not the cost basis. Last-trade prices
    # can cross the stop while the executable bid (long) or ask (short) has not.
    plan = ExitPlan("TEST", 2, Decimal(70 if short else 130), Decimal(120 if short else 80),
                    "short" if short else "long", opened_day="2026-11-24")
    store = StateStore(tmp_path / "state.json")
    store.save({"TEST": plan})
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), state_store=store, now_provider=_now)
    last = Decimal(120 if short else 80)
    bid, ask = ("109.80", "109.99") if short else ("90.01", "90.20")
    broker.last_quotes["TEST"] = Quote("TEST", Decimal(bid), Decimal(ask), last)
    assert not loop.run_once().exits
    if short:
        bid, ask = "109.80", ("111" if past_boundary else "110")
    else:
        bid, ask = ("89" if past_boundary else "90"), "90.20"
    broker.last_quotes["TEST"] = Quote("TEST", Decimal(bid), Decimal(ask), Decimal("100"))
    # Stop protection cannot wait for the next five-second peak sample.
    summary = loop.run_once()
    order, = summary.exits
    assert (order.side, order.order_type, order.status, order.trading_session) == (
        OrderSide.BUY if short else OrderSide.SELL, OrderType.LIMIT, OrderStatus.OPEN, "CORE")
    # A stop is a forced exit: the limit sits 2% through the executable touch so it fills at once.
    touch = Decimal(ask if short else bid)
    assert order.limit_price == touch * (Decimal("1.02") if short else Decimal("0.98"))
    assert [event.kind for event in summary.events].count("stop_loss_order") == 1
    assert store.load()["TEST"].liquidation_requested


@pytest.mark.parametrize("sunday", ["2026-11-29", "2027-01-17"])
def test_sunday_never_scans(sunday):
    now = [datetime.fromisoformat(f"{sunday}T19:59").replace(tzinfo=EASTERN)]
    scans = []
    loop = MonitorLoop(PaperBroker(1000), BotConfig(daily_peak_mode=True),
                       now_provider=lambda: now[0], allow_entries=True,
                       snapshot_provider=lambda: scans.append(now[0]) or [])
    loop.run_once()
    assert scans == []
    for clock in ("20:00", "23:59"):
        now[0] = datetime.fromisoformat(f"{sunday}T{clock}").replace(tzinfo=EASTERN)
        loop.run_once()
    assert scans == []


def test_partial_entry_at_stop_cancels_remainder_before_any_entry_chase(tmp_path):
    broker = PaperBroker(1000)
    broker.get_buying_power = lambda: broker.cash
    store = EquityPerformanceStore(tmp_path / "ledger.json", "sandbox")
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True, entry_chase_polls=1),
                       now_provider=_open, allow_entries=True, performance_store=store)
    order = broker.submit_order("TEST", OrderSide.BUY, 4, OrderType.LIMIT, limit_price=100)
    order.filled_quantity, order.fill_price = 2, Decimal("100")
    store.track_order(order, "ENTRY")
    loop._entry_order_ids.add(order.order_id)
    loop._pending_entry = "TEST"
    loop._pending_limit = {"symbol": "TEST", "polls": 0, "order_id": order.order_id}
    broker.positions["TEST"] = Position(2, Decimal("100"))
    broker.last_quotes["TEST"] = Quote("TEST", Decimal("89"), Decimal("89.1"), Decimal("89"))
    summary = loop.run_once()
    exit_order, = summary.exits
    assert not summary.entries and order.status is OrderStatus.CANCELED
    assert (exit_order.side, exit_order.quantity) == (OrderSide.SELL, 2)
    assert any(event.kind == "stop_loss_order" for event in summary.events)


def test_partial_fallback_cannot_chase_more_shares_without_confirmed_stop_coverage(tmp_path, monkeypatch):
    broker = PaperBroker(1000)
    store = EquityPerformanceStore(tmp_path / "ledger.json", "sandbox")
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True, native_stop_orders=True, entry_chase_polls=1),
                       now_provider=_now, allow_entries=True, performance_store=store)
    order = broker.submit_order("TEST", OrderSide.BUY, 4, OrderType.LIMIT, limit_price=100)
    order.filled_quantity, order.fill_price = 2, Decimal("100")
    store.track_order(order, "ENTRY", fallback=True)
    loop._entry_order_ids.add(order.order_id)
    loop._pending_entry = "TEST"
    loop._pending_limit = {"symbol": "TEST", "polls": 0, "order_id": order.order_id,
                           "side": OrderSide.BUY, "quantity": 4, "anchor": Decimal("100")}
    broker.positions["TEST"] = Position(2, Decimal("100"))
    broker.last_quotes["TEST"] = Quote("TEST", Decimal("100"), Decimal("100"), Decimal("100"))
    monkeypatch.setattr(loop, "_ensure_protection", lambda *args: False)
    summary = loop.run_once()
    assert order.status is OrderStatus.CANCELED
    assert loop._pending_limit is None and not summary.entries and not summary.exits
    assert store.data["active"]["TEST"]["entry_quantity"] == 2
    assert any(event.kind == "entry_protection_wait" for event in summary.events)
    assert not any(event.kind == "error" for event in summary.events)


def test_early_close_after_hours_ends_at_5pm():
    assert equity_order_session(datetime(2026, 11, 27, 16, 59, tzinfo=EASTERN)) == "ALL"
    assert equity_order_session(datetime(2026, 11, 27, 17, 0, tzinfo=EASTERN)) == "CLOSED"


def _close(ledger, number, profit, *, fallback=False, now=None, exit_at=None, short=False, config=None):
    now = now or _open()
    exit_at = exit_at or now
    entry = PaperOrder(number * 2, "TEST", OrderSide.SHORT if short else OrderSide.BUY, 1, OrderType.MARKET,
                       status=OrderStatus.FILLED, fill_price=Decimal("100"))
    ledger.track_order(entry, "ENTRY", fallback=fallback)
    ledger.record_fill(entry, "ENTRY", now)
    exit_order = PaperOrder(number * 2 + 1, "TEST", OrderSide.BUY if short else OrderSide.SELL, 1, OrderType.MARKET,
                            status=OrderStatus.FILLED, fill_price=Decimal(100 - profit if short else 100 + profit))
    ledger.record_fill(exit_order, "EXIT", exit_at)
    return ledger.finalize({}, exit_at, config or BotConfig(daily_peak_mode=True), 0.5)[0][0]


def test_loss_reviews_cannot_restore_spread_cap_after_restart(tmp_path):
    import recorded_days as rd
    from god_help_tradebot.config import regular_session_strategy

    config = regular_session_strategy(BotConfig())
    store = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    days = rd.trading_days(15)
    store.start_daily_reviews(rd.at(days[0], "09:30:00"))
    for n, day in enumerate(days, 1):
        _close(store, n, -1, config=config, now=rd.at(day, "09:31:00"))
    assert "max_spread_percent" not in store.data["loss_adaptive"]
    assert all("max_spread_percent" not in review["changes"] for review in store.data["reviews"])
    assert all("max_spread_percent" not in review["changes"]
               for review in store.data["daily_reviews"]["main_entry_reviews"])
    store.data["adaptive"]["max_spread_percent"] = 0.3
    store.data["loss_adaptive"]["max_spread_percent"] = 0.3
    store.save()
    restored = EquityPerformanceStore(store.path, "account")
    effective = restored.effective_config(config)
    assert effective.accepts_spread(150) and effective.max_spread_percent == config.max_spread_percent
    assert effective.min_signals_present > config.min_signals_present


def test_each_loss_tightens_and_persists_entry_gates_across_days_and_restarts(tmp_path):
    path = tmp_path / "ledger.json"
    ledger = EquityPerformanceStore(path, "account")
    ledger.start_daily_reviews(_open())
    _close(ledger, 1, -1)
    assert ledger.data["loss_adaptive"]["min_relative_volume"] == 2.25
    assert ledger.data["loss_adaptive"]["min_signals_present"] == 3
    assert ledger.data["loss_adaptive"]["max_spread_percent"] == 0.9
    assert ledger.data["loss_adaptive"]["min_confirmation_score"] == 0.53
    _close(ledger, 2, -1)
    assert ledger.data["loss_adaptive"]["min_relative_volume"] == 2.5

    ledger.start_daily_reviews(_now() + timedelta(days=1))  # a later day of the same strategy
    restored = EquityPerformanceStore(path, "account")
    assert restored.data["loss_adaptive"]["min_relative_volume"] == 2.5
    assert restored.data["loss_adaptive"]["min_signals_present"] == 4
    assert restored.data["loss_adaptive"]["max_spread_percent"] == 0.8
    assert restored.data["loss_adaptive"]["min_confirmation_score"] == 0.56
    assert len(restored.data["loss_refinement_history"]) == 2
    effective = restored.effective_config(BotConfig(daily_peak_mode=True))
    assert (effective.min_relative_volume, effective.min_signals_present, effective.max_spread_percent) == (2.5, 4, 0.8)


def test_a_fallback_loss_never_tightens_the_main_gates(tmp_path):
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    ledger.start_daily_reviews(_open())
    loss = _close(ledger, 1, -5, fallback=True)
    assert loss["outcome"] == "loss" and "loss_refinement" not in loss
    assert ledger.data["loss_adaptive"] == {} and ledger.data["loss_refinement_history"] == []


def test_band_epoch_archives_even_a_verified_legacy_rank_without_rewriting_history(tmp_path):
    import json
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    ledger.start_daily_reviews(_open())
    ledger.data["daily_reviews"]["strategy"] = "regular-v1"
    hiho = _close(ledger, 1, 10, exit_at=_open().replace(hour=16, minute=0))
    hiho["symbol"] = "HIHO"
    ledger.ensure_top_movers(_open())
    placement = {"status": "graded", "best_rank": 22, "best_list": "DAY_1", "on_list": True, "top3": False}
    ledger.record_top_mover(hiho, placement, _now())
    _close(ledger, 2, -5)
    prior = json.loads(json.dumps(ledger.data["trades"]))
    ledger.data["daily_reviews"].update(main=[], fallback=[], peak_results={
        hiho["trade_id"]: {"strategy": "main", "win": False, "on_time": False}})
    ledger.save()
    ledger = EquityPerformanceStore(ledger.path, "account")
    ledger.start_daily_reviews(_now() + timedelta(days=1))
    assert ledger.data["trades"] == prior
    assert ledger.review_trades() == []
    ledger.ensure_top_movers(_now())
    assert not ledger.top_mover_trades() and not ledger.top_mover_pending()
    assert not ledger.data["reviews"] and not ledger.data["loss_adaptive"]
    assert ledger.data["daily_reviews"]["peak_results"] == {}
    assert ledger.data["review_archives"][-1]["daily_reviews"]["peak_results"][hiho["trade_id"]]["win"] is False
    archived = len(ledger.data["review_archives"])
    for number in range(3, 8):
        trade = _close(ledger, number, 1)
        ledger.record_top_mover(trade, dict(placement, best_rank=1, top3=True), _now())
    restored = EquityPerformanceStore(ledger.path, "account")
    restored.start_daily_reviews(_now() + timedelta(days=2))
    assert len(restored.data["review_archives"]) == archived
    assert restored.data["trades"][:2] == prior
    assert restored.data["reviews"][0]["wins"] == 5
    assert restored.data["reviews"][0]["cumulative_pnl_usd"] == "5.00"
    assert restored.data["top_movers"]["list"][0]["wins"] == 5
    assert restored.data["top_movers"]["top3"][0]["wins"] == 5
    assert restored.data["review_archives"][-1]["top_movers"]["results"][hiho["trade_id"]]["best_rank"] == 22


def test_close_epoch_never_invents_a_hiho_rank_or_carries_other_old_trades(tmp_path):
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    ledger.start_daily_reviews(_open())
    ledger.data["daily_reviews"]["strategy"] = "regular-v1"
    trade = _close(ledger, 1, 10)
    trade["symbol"] = "HIHO"
    ledger.ensure_top_movers(_open())
    ledger.start_daily_reviews(_now())
    assert ledger.data["daily_reviews"]["carried_trade_ids"] == []
    assert ledger.data["trades"] == [trade]
    assert not ledger.review_trades()


def test_exhausted_loss_tightening_keeps_the_daily_strategy_trading(tmp_path):
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    ledger.start_daily_reviews(_open())
    for number in range(1, 16):
        _close(ledger, number, -1)
    assert not ledger.data["paused"]
    assert ledger.data["loss_adaptive"] == {
        "min_relative_volume": 5.0, "min_signals_present": 4, "max_spread_percent": 0.3, "min_confirmation_score": 0.9}
    assert ledger.data["loss_refinement_history"][-1]["at_limits"] is True
    assert ledger.data["loss_refinement_history"][-1]["paused"] is False


def _batch(ledger, kinds):
    """Close one five-trade batch: W/L are main wins/losses and w/l are fallback wins/losses."""
    first = len(ledger.data["trades"]) + 1
    for number, kind in enumerate(kinds, first):
        _close(ledger, number, 5 if kind in "Ww" else -5, fallback=kind in "wl")
    return ledger.data["reviews"][-1]


TIGHTENED = {"min_relative_volume": 2.25, "min_signals_present": 3, "max_spread_percent": 0.9, "min_confirmation_score": 0.53}


@pytest.mark.parametrize("kinds, wins, main, fallback, changes, fallback_level", [
    ("WWWLl", 3, (3, 4), (0, 1), TIGHTENED, 1),  # both tiers lost: each answers for its own losses
    ("WWWll", 3, (3, 3), (0, 2), {}, 1),         # only the fallback lost: the main gates stay put
    ("WWLLW", 3, (3, 5), (0, 0), TIGHTENED, 0),  # only main lost: the fallback floors stay put
    ("WWWWl", 4, (4, 4), (0, 1), {}, 0),         # 4/5 meets the target: nothing changes
])
def test_a_missed_win_rate_review_adjusts_only_the_tier_that_lost_and_persists(
        tmp_path, kinds, wins, main, fallback, changes, fallback_level):
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    ledger.start_daily_reviews(_open())
    review = _batch(ledger, kinds)
    assert (review["wins"], review["trades"], review["target_wins"]) == (wins, 5, 4)
    assert ((review["main_wins"], review["main_trades"]), (review["fallback_wins"], review["fallback_trades"])) == (main, fallback)
    assert review["changes"] == changes and ledger.data["adaptive"] == changes
    assert review["fallback_miss"] is (fallback_level == 1) and review["at_limits"] is False
    assert review["fallback_level"] == ledger.fallback_tightening_level == fallback_level
    assert review["paused"] is False and not ledger.data["paused"]
    restored = EquityPerformanceStore(ledger.path, "account")
    assert restored.data["adaptive"] == changes and restored.fallback_tightening_level == fallback_level


def test_a_missed_win_rate_review_at_the_tightening_limits_is_flagged_but_never_pauses(tmp_path):
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    ledger.start_daily_reviews(_open())
    limits = {"min_relative_volume": 5.0, "min_signals_present": 4, "max_spread_percent": 0.3, "min_confirmation_score": 0.9}
    ledger.data["adaptive"] = dict(limits)
    review = _batch(ledger, "WWLLW")
    assert review["changes"] == {} and review["at_limits"] is True
    assert review["paused"] is False and not ledger.data["paused"]
    assert ledger.data["adaptive"] == limits


def test_the_win_rate_review_event_names_each_tier_and_the_adjustment(tmp_path):
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    ledger.start_daily_reviews(_open())
    for number, (profit, fallback) in enumerate([(5, False)] * 3 + [(-5, True)], 1):
        _close(ledger, number, profit, fallback=fallback)
    entry = PaperOrder(20, "LAST", OrderSide.BUY, 1, OrderType.MARKET, status=OrderStatus.FILLED, fill_price=Decimal("100"))
    ledger.track_order(entry, "ENTRY")
    ledger.record_fill(entry, "ENTRY", _open())
    ledger.record_fill(PaperOrder(21, "LAST", OrderSide.SELL, 1, OrderType.MARKET, status=OrderStatus.FILLED,
                                  fill_price=Decimal("95")), "EXIT", _open())
    loop = MonitorLoop(PaperBroker(1000), BotConfig(daily_peak_mode=True), performance_store=ledger, now_provider=_now,
                       allow_entries=False)
    events = {event.kind: event.detail for event in loop.run_once().events}
    assert events["trade_completed"] == "P&L $-5.00 [loss]"
    assert "tightened=" in events["loss_refinement"] and "paused=False" in events["loss_refinement"]
    assert events["trade_performance_review"].startswith(
        f"3/5 winners; target 4/5; tightened={TIGHTENED}; paused=False; main 3/4, fallback 0/1; fallback level 1/4 (persistent)")


@pytest.mark.parametrize("old_epoch", [None, "premarket-v1"])
def test_upgrading_reviews_preserves_trades_and_restarts_new_strategy_batches_once(tmp_path, old_epoch):
    from god_help_tradebot.config import STRATEGY_EPOCH

    assert old_epoch != STRATEGY_EPOCH
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    ledger.start_daily_reviews(_open())
    if old_epoch is None:
        ledger.data["daily_reviews"].pop("strategy")  # pre-upgrade format
    else:
        ledger.data["daily_reviews"]["strategy"] = old_epoch
    old = _close(ledger, 1, 10)
    ledger.data["adaptive"] = {"min_relative_volume": 3}
    ledger.data["loss_adaptive"] = {"min_signals_present": 4}
    ledger.data["loss_refinement_history"] = [{"symbol": "OLD"}]
    ledger.data["profit_reserve_usd"] = "35.00"  # migrated reserve must not limit new buys
    ledger.save()
    ledger = EquityPerformanceStore(ledger.path, "account")
    ledger.start_daily_reviews(_now())
    assert ledger.data["trades"] == [old]
    assert ledger.data["adaptive"] == {}
    assert ledger.data["loss_adaptive"] == {} and ledger.data["loss_refinement_history"] == []
    archive = ledger.data["review_archives"][-1]
    assert archive["adaptive"] == {"min_relative_volume": 3}
    assert archive["loss_adaptive"] == {"min_signals_present": 4}
    assert archive["loss_refinement_history"] == [{"symbol": "OLD"}]
    daily = ledger.data["daily_reviews"]
    assert daily["strategy"] == STRATEGY_EPOCH
    assert daily["trade_offset"] == 1
    assert daily["peak_results"] == {} and not daily["carried_trade_ids"]
    first = _close(ledger, 2, 20, fallback=True)
    assert first["daily_peak"] and first["fallback"]
    assert "reserve_added_usd" not in first
    assert first["strategy"] == STRATEGY_EPOCH
    assert ledger.data["profit_reserve_usd"] == "0.00"
    archives = list(ledger.data["review_archives"])
    ledger = EquityPerformanceStore(ledger.path, "account")
    ledger.start_daily_reviews(_now())
    assert ledger.data["review_archives"] == archives
    assert ledger.data["daily_reviews"]["trade_offset"] == 1
    broker = PaperBroker(1000)
    broker.get_buying_power = lambda: Decimal("1000")
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), performance_store=ledger)
    assert loop._account_value() == 1000


@pytest.mark.parametrize("reason, cleared", [
    ("Four-of-five trade target missed at all tightening limits", True),
    ("Loss refinement reached all tightening limits; manual review required", True),
    ("Position disappeared without matching exit fills; manual reconciliation required", False),
])
def test_the_epoch_reset_keeps_an_open_position_and_its_orders_and_clears_only_limit_pauses(tmp_path, reason, cleared):
    import json

    from god_help_tradebot.config import STRATEGY_EPOCH

    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    ledger.start_daily_reviews(_open())
    ledger.data["daily_reviews"]["strategy"] = "premarket-v1"  # what the previous deployment left behind
    entry = PaperOrder(1, "HELD", OrderSide.BUY, 5, OrderType.MARKET, status=OrderStatus.FILLED, fill_price=Decimal("10"))
    ledger.track_order(entry, "ENTRY")
    ledger.record_fill(entry, "ENTRY", _open())
    stop = PaperOrder(2, "HELD", OrderSide.SELL, 5, OrderType.STOP, stop_price=Decimal("9"), time_in_force="GTC")
    ledger.track_order(stop, "PROTECTION")
    ledger.data["allocation"] = {"side": "BUY", "symbol": "HELD", "key": "1", "quantity": 5, "budget": "50"}
    ledger.data["paused"], ledger.data["pause_reason"] = True, reason
    ledger.save()
    held = {name: json.loads(json.dumps(ledger.data[name])) for name in ("active", "orders", "fills", "allocation")}
    assert held["active"]["HELD"]["entry_quantity"] == 5 and len(held["orders"]) == 1

    ledger = EquityPerformanceStore(ledger.path, "account")
    ledger.start_daily_reviews(_now())
    ledger = EquityPerformanceStore(ledger.path, "account")  # what reached the disk
    assert ledger.data["daily_reviews"]["strategy"] == STRATEGY_EPOCH
    assert {name: ledger.data[name] for name in held} == held
    assert ledger.data["paused"] is (not cleared)
    assert ledger.data.get("pause_reason") == (None if cleared else reason)


def test_orderflow_uses_only_recent_known_side_prints():
    now = _now()
    class Response:
        status_code = 200
        def __init__(self, payload):
            self.payload = payload
        def json(self):
            return self.payload
    rows = [
        {"time": now.isoformat(), "side": "BUY", "volume": 30},
        {"time": now.isoformat(), "side": "SELL", "volume": 10},
        {"time": (now - timedelta(minutes=2)).isoformat(), "side": "SELL", "volume": 999},
        {"time": now.isoformat(), "side": "UNKNOWN", "volume": 999},
    ]
    market = SimpleNamespace(get_tick=lambda *args, **kwargs: Response({"result": rows}))
    broker = SimpleNamespace(session=SimpleNamespace(data_client=SimpleNamespace(market_data=market)))
    assert orderflow_score(broker, "TEST", now) == 0.75


def test_sparse_full_day_bars_can_be_graded_when_query_covers_day_boundary():
    from datetime import time

    day = _now().date()
    start = datetime.combine(day, time(), EASTERN)
    rows = [dict(time=(start + timedelta(hours=11)).isoformat(), open=100, high=120, low=90, close=110, volume=10),
            dict(time=(start - timedelta(minutes=5)).isoformat(), open=80, high=85, low=75, close=80, volume=10)]
    market = SimpleNamespace(get_batch_history_bar=lambda *args, **kwargs:
                             SimpleNamespace(status_code=200, json=lambda: {"result": [{"symbol": "TEST", "result": rows}]}))
    broker = SimpleNamespace(session=SimpleNamespace(data_client=SimpleNamespace(market_data=market)))
    assert full_day_extremes(broker, "TEST", day) == (Decimal("120"), Decimal("90"))


def test_monday_peak_range_excludes_sunday_and_pre_4am():
    sunday = datetime(2026, 11, 29, 20, tzinfo=EASTERN)
    rows = [
        dict(time=(sunday + timedelta(hours=15)).isoformat(), high=120, low=90, volume=10),
        dict(time=sunday.isoformat(), high=150, low=80, volume=10),
        dict(time=(sunday - timedelta(minutes=5)).isoformat(), high=999, low=1, volume=10),
    ]
    market = SimpleNamespace(get_batch_history_bar=lambda *args, **kwargs:
                             SimpleNamespace(status_code=200, json=lambda: {"result": [{"symbol": "TEST", "result": rows}]}))
    broker = SimpleNamespace(session=SimpleNamespace(data_client=SimpleNamespace(market_data=market)))
    assert full_day_extremes(broker, "TEST", sunday.date()) is None
    assert full_day_extremes(broker, "TEST", (sunday + timedelta(days=1)).date()) == (Decimal("120"), Decimal("90"))


def test_full_day_review_rejects_endpoint_that_ignores_backward_cursor():
    row = dict(time=_now().isoformat(), high=120, low=90, volume=10)
    market = SimpleNamespace(get_batch_history_bar=lambda *args, **kwargs:
                             SimpleNamespace(status_code=200, json=lambda: {"result": [{"result": [row]}]}))
    broker = SimpleNamespace(session=SimpleNamespace(data_client=SimpleNamespace(market_data=market)))
    assert full_day_extremes(broker, "TEST", _now().date()) is None


def test_overnight_quotes_require_matching_symbol_and_fresh_timestamp(monkeypatch):
    from god_help_tradebot.broker import WebullSandboxBroker
    import god_help_tradebot.schedule as schedule

    monkeypatch.setattr(schedule, "equity_order_session", lambda now: "NIGHT")
    payload = {"basic": {"symbol": "TEST", "timestamp": datetime.now(EASTERN).isoformat()},
               "bids": [{"price": "99", "size": "10"}], "asks": [{"price": "100", "size": "20"}]}
    calls = []
    market = SimpleNamespace(get_quotes=lambda *args, **kwargs: (
        calls.append(kwargs) or SimpleNamespace(status_code=200, json=lambda: {"data": payload})))
    broker = WebullSandboxBroker.__new__(WebullSandboxBroker)
    broker.session = SimpleNamespace(data_client=SimpleNamespace(market_data=market))
    assert broker._get_session_quote("TEST").ask == Decimal("100")
    assert calls[0]["overnight_required"] is True
    payload["basic"]["timestamp"] = (datetime.now(EASTERN) - timedelta(minutes=1)).isoformat()
    assert broker._get_session_quote("TEST") is None
    payload["basic"]["timestamp"] = datetime.now(EASTERN).isoformat()
    payload["basic"]["symbol"] = "OTHER"
    assert broker._get_session_quote("TEST") is None


def test_extended_discovery_and_limit_use_webull_snapshot_and_depth_fields(monkeypatch):
    from god_help_tradebot.autoscreen import enrich_with_quotes
    from god_help_tradebot.broker import WebullSandboxBroker, WebullSessionConfig
    from god_help_tradebot.screen import MarketSnapshot
    import god_help_tradebot.schedule as schedule

    monkeypatch.setattr(schedule, "equity_order_session", lambda now: "ALL")
    now_ms = int(datetime.now(EASTERN).timestamp() * 1000)
    row = {"symbol": "TEST", "price": "95", "bid": "99", "ask": "100",
           "extend_hour_last_price": "99.5", "extend_hour_change_ratio": "0.025", "extend_hour_volume": "12000"}
    depth = {"symbol": "TEST", "quote_time": str(now_ms), "bids": [{"price": "99", "size": "50"}],
             "asks": [{"price": "100", "size": "25"}]}

    def snapshot_rows(*args, **kwargs):
        # The ALL session must not request the overnight book.
        if kwargs.get("overnight_required"):
            return SimpleNamespace(status_code=200, json=lambda: [{"symbol": "TEST", "price": "95", "ovn_price": "99"}])
        return SimpleNamespace(status_code=200, json=lambda: [row])

    market = SimpleNamespace(get_snapshot=snapshot_rows,
                             get_quotes=lambda *a, **kw: SimpleNamespace(status_code=200, json=lambda: depth))
    broker = WebullSandboxBroker(session=SimpleNamespace(data_client=SimpleNamespace(market_data=market)),
                                 config=WebullSessionConfig())
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), now_provider=_now)
    snapshot = MarketSnapshot("TEST", 95, 1, 1000, 1000, 95, 95, 94, 96)
    enriched, = enrich_with_quotes(broker, [snapshot])
    assert (enriched.price, enriched.change_percent, enriched.volume) == (99.5, 2.5, 12000)
    assert loop._execution_terms("TEST", OrderSide.BUY, "ALL") == (OrderType.LIMIT, 100.5)
    depth.update(quote_time=str(now_ms - 60_000), timestamp=now_ms)
    with pytest.raises(ValueError, match="valid executable quote"):
        loop._execution_terms("TEST", OrderSide.BUY, "ALL")
    del row["ask"]
    assert not enrich_with_quotes(broker, [snapshot])


def test_night_snapshots_price_from_the_overnight_book(monkeypatch):
    from god_help_tradebot.broker import WebullSandboxBroker, WebullSessionConfig
    import god_help_tradebot.schedule as schedule

    monkeypatch.setattr(schedule, "equity_order_session", lambda now: "NIGHT")
    # Shape returned live with extend_hour_required + overnight_required: the regular bid/ask is
    # the stale after-hours book; ovn_bid/ovn_ask carry the overnight book.
    rows = [{"symbol": "OVN", "price": "13.69", "bid": "13.63", "ask": "13.74", "bid_size": "351", "ask_size": "350",
             "ovn_bid": "13.15", "ovn_ask": "14.04", "ovn_bid_size": "180", "ovn_ask_size": "1",
             "ovn_price": "13.69", "ovn_change_ratio": "-0.011552", "ovn_volume": "177024"},
            {"symbol": "OLD", "price": "5", "bid": "4.9", "ask": "5.1", "ovn_price": "5"}]
    calls = []
    market = SimpleNamespace(get_snapshot=lambda *args, **kwargs: (
        calls.append(kwargs) or SimpleNamespace(status_code=200, json=lambda: rows)))
    broker = WebullSandboxBroker(session=SimpleNamespace(data_client=SimpleNamespace(market_data=market)),
                                 config=WebullSessionConfig())
    broker.daily_peak_mode = True
    quotes = broker.get_latest_quotes(["OVN", "OLD"])
    assert calls == [{"extend_hour_required": True, "overnight_required": True}]
    assert (quotes["OVN"].bid, quotes["OVN"].ask, quotes["OVN"].bid_volume) == (Decimal("13.15"), Decimal("14.04"), Decimal("180"))
    assert (quotes["OVN"].overnight_price, quotes["OVN"].overnight_volume) == (Decimal("13.69"), Decimal("177024"))
    assert (quotes["OLD"].bid, quotes["OLD"].ask) == (Decimal("4.9"), Decimal("5.1"))  # no overnight book: unchanged
    monkeypatch.setattr(schedule, "equity_order_session", lambda now: "ALL")
    assert broker.get_latest_quotes(["OVN"])["OVN"].ask == Decimal("13.74")
    assert calls[-1] == {"extend_hour_required": True}


def test_night_discovery_uses_overnight_quote_fields(monkeypatch):
    from god_help_tradebot.autoscreen import enrich_with_quotes
    from god_help_tradebot.screen import MarketSnapshot
    import god_help_tradebot.schedule as schedule

    monkeypatch.setattr(schedule, "equity_order_session", lambda now: "NIGHT")
    quote = Quote("TEST", Decimal("104"), Decimal("106"), Decimal("100"),
                  overnight_price=Decimal("105"), overnight_change_ratio=Decimal("5"),
                  overnight_volume=Decimal("123"), extended_price=Decimal("99"))
    broker = SimpleNamespace(daily_peak_mode=True, get_latest_quotes=lambda symbols: {"TEST": quote})
    snapshot = MarketSnapshot(symbol="TEST", price=100, change_percent=1, volume=1000,
                              average_volume=1000, bid=99, ask=101, day_low=90, day_high=110)
    enriched, = enrich_with_quotes(broker, [snapshot])
    assert enriched.price == 105
    assert enriched.change_percent == 5
    assert enriched.volume == 123


def test_limit_chase_never_duplicates_cancel_raced_fill(monkeypatch):
    broker = PaperBroker(1000)
    broker.get_buying_power = lambda: Decimal("1000")
    broker.last_quotes["TEST"] = Quote("TEST", Decimal("101"), Decimal("101.05"), Decimal("101"))
    now = _open()
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), now_provider=lambda: now)
    order = broker.submit_order("TEST", OrderSide.BUY, 2, OrderType.LIMIT, limit_price=100.5)
    summary = LoopSummary()
    calls = []
    monkeypatch.setattr(loop, "_cancel_confirmed", lambda *args: calls.append(args[0]) or False)
    loop._chase_limit_entry({"anchor": Decimal("100.5")}, order, summary)
    assert not summary.entries
    assert len(broker.orders) == 1 and calls == [order.order_id]


def test_limit_chase_reprices_past_original_anchor_and_only_replaces_unfilled_quantity(tmp_path):
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    broker = PaperBroker(1000)
    broker.get_buying_power = lambda: Decimal("1000")
    broker.last_quotes["TEST"] = Quote("TEST", Decimal("101"), Decimal("101.05"), Decimal("101"))
    now = _open()
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), now_provider=lambda: now, performance_store=ledger)
    order = broker.submit_order("TEST", OrderSide.BUY, 3, OrderType.LIMIT, limit_price=100.5)
    order.filled_quantity = 1
    order.fill_price = Decimal("100")
    broker.positions["TEST"] = Position(1, Decimal("100"))
    ledger.track_order(order, "ENTRY", fallback=True)
    loop._entry_order_ids.add(order.order_id)
    summary = LoopSummary()
    loop._chase_limit_entry({"anchor": Decimal("100.5")}, order, summary)
    assert summary.entries[0].quantity == 2
    assert ledger.data["active"]["TEST"]["fallback"]
    assert ledger.data["orders"][ledger.key(summary.entries[0])]["chase_anchor"] == "100.5"
    broker.last_quotes["TEST"] = Quote("TEST", Decimal("120"), Decimal("121"), Decimal("120"))
    loop._chase_limit_entry({"anchor": Decimal("100.5")}, summary.entries[0], summary)
    assert len(summary.entries) == 2
    assert summary.entries[-1].quantity == 2
    assert summary.entries[-1].limit_price == Decimal("121.61")
    assert summary.entries[0].status is OrderStatus.CANCELED


@pytest.mark.parametrize("short", [False, True])
def test_available_buying_power_caps_fixed_dollar_sizing(short):
    from god_help_tradebot.risk import build_trade_plan, build_short_plan
    builder = build_short_plan if short else build_trade_plan
    config = BotConfig(daily_peak_mode=True)
    plan = builder(10, 11 if short else 9, config, account_value=15)
    assert plan.quantity == 1
    with pytest.raises(ValueError, match="buying power"):
        builder(10, 11 if short else 9, config, account_value=None)


def test_orderflow_scores_are_mirrored_without_fabricating_missing_data(monkeypatch):
    import god_help_tradebot.confirm as confirm
    import god_help_tradebot.orderflow as flow
    monkeypatch.setattr(confirm, "capital_flow_score", lambda *args: (0.5, None, 0))
    monkeypatch.setattr(confirm, "analyst_rating_score", lambda *args: (0.5, None))
    monkeypatch.setattr(flow, "orderflow_score", lambda *args: 0.8)
    kwargs = dict(include_news=False, include_patterns=False, include_orderflow=True)
    bullish = confirm.confirm_candidate(None, "TEST", **kwargs)
    bearish = confirm.confirm_candidate_bearish(None, "TEST", **kwargs)
    assert bullish.orderflow_score == 0.8
    assert bearish.orderflow_score == pytest.approx(0.2)
    assert bullish.score > bearish.score
    assert bullish.signals_present == 1
    monkeypatch.setattr(flow, "orderflow_score", lambda *args: None)
    assert confirm.confirm_candidate(None, "TEST", **kwargs).signals_present == 0


def test_cli_pins_regular_session_contract_over_old_runtime_flags(monkeypatch):
    import god_help_tradebot.cli as cli
    calls = []
    monkeypatch.setattr(cli, "load_bot_config", lambda *args: BotConfig(stop_pct=0.25, trade_review_enabled=False,
                                                                        paradox_fallback=False, max_trades_per_day=5))
    monkeypatch.setattr(cli, "run_bot", lambda **kwargs: calls.append(kwargs))
    assert cli.main(["--max-polls", "1"]) == 0
    config = calls[0]["config"]
    assert config.daily_peak_mode
    assert config.highest_score_priority
    assert config.full_account_allocation
    assert config.research_enabled
    assert config.trade_review_enabled
    assert config.allow_shorts
    assert config.allow_fallback
    assert not config.paradox_fallback and config.fallback_after_minutes == 15
    assert config.native_stop_orders
    assert config.stop_pct == 0.10
    assert config.max_trades_per_day == 1


def test_corrupt_daily_review_state_blocks_startup(tmp_path):
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    ledger.start_daily_reviews(_now())
    ledger.data["daily_reviews"]["trade_offset"] = -1
    ledger.save()
    with pytest.raises(RuntimeError, match="reconcile"):
        EquityPerformanceStore(ledger.path, "account")


def test_prior_latched_short_liquidation_retries_in_the_next_regular_session(tmp_path):
    broker = PaperBroker(1000)
    broker.positions["TEST"] = Position(-2, Decimal("100"))
    broker.last_quotes["TEST"] = Quote("TEST", Decimal("99.90"), Decimal("100"), Decimal("100"))
    now = [datetime(2026, 11, 27, 23, 59, tzinfo=EASTERN)]
    store = StateStore(tmp_path / "state.json")
    store.save({"TEST": ExitPlan("TEST", 2, Decimal("70"), Decimal("110"), "short",
                                 liquidation_requested=True, opened_day="2026-11-27")})
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), state_store=store, now_provider=lambda: now[0])
    summary = loop.run_once()
    assert not summary.exits  # overnight is closed: nothing may be sent
    assert store.load()["TEST"].liquidation_requested
    now[0] = datetime(2026, 11, 30, 9, 45, tzinfo=EASTERN)
    restored = MonitorLoop(broker, BotConfig(daily_peak_mode=True), state_store=store, now_provider=lambda: now[0])
    restored.run_once(summary)
    exit_order, = summary.exits
    assert (exit_order.side, exit_order.order_type, exit_order.trading_session) == (OrderSide.BUY, OrderType.LIMIT, "CORE")
    assert exit_order.limit_price == Decimal("102.00")  # a carried liquidation is forced: ask 100 + 2%


@pytest.mark.parametrize("clock, session", [
    ("2026-11-30T09:45", "CORE"),
    ("2026-11-30T05:00", "ALL"),
])
def test_position_carried_from_an_earlier_day_is_flattened_at_the_first_tradable_minute(tmp_path, clock, session):
    broker = PaperBroker(1000)
    broker.positions["TEST"] = Position(3, Decimal("100"))
    broker.last_quotes["TEST"] = Quote("TEST", Decimal("99.90"), Decimal("100"), Decimal("100"))
    now = datetime.fromisoformat(clock).replace(tzinfo=EASTERN)
    scans = []
    store = StateStore(tmp_path / "state.json")
    store.save({"TEST": ExitPlan("TEST", 3, Decimal("130"), Decimal("90"), "long", opened_day="2026-11-27")})
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), state_store=store, now_provider=lambda: now,
                       allow_entries=True, snapshot_provider=lambda: scans.append(now) or [])
    summary = loop.run_once()
    exit_order, = summary.exits
    assert (exit_order.side, exit_order.order_type, exit_order.trading_session) == (OrderSide.SELL, OrderType.LIMIT, session)
    assert exit_order.limit_price == Decimal("97.90")  # bid 99.90 less the 2% forced collar
    assert any(event.kind == "eod_flatten" for event in summary.events)
    assert not scans  # no new entry is scanned while a stale position is still open


def test_missing_extended_quote_keeps_latched_intent_without_loop_error(tmp_path):
    broker = PaperBroker(1000)
    broker.positions["TEST"] = Position(2, Decimal("100"))
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), state_store=StateStore(tmp_path / "state.json"),
                       exit_plans={"TEST": ExitPlan("TEST", 2, Decimal("130"), Decimal("90"), liquidation_requested=True)},
                       now_provider=lambda: datetime(2026, 11, 24, 19, 59, tzinfo=EASTERN))
    summary = LoopSummary()
    loop._maybe_flatten(broker.positions, summary)
    assert not summary.exits
    assert loop.exit_plans["TEST"].liquidation_requested
    assert summary.events[0].kind == "exit_quote_wait"
    assert loop._consecutive_errors == 0


def test_prior_day_recovery_does_not_flatten_an_unrelated_todays_position():
    now = datetime(2026, 12, 7, 10, 30, tzinfo=EASTERN)
    broker = PaperBroker(1000)
    plans = {}
    for symbol, day in (("CARRY", "2026-12-04"), ("TODAY", "2026-12-07")):
        broker.positions[symbol] = Position(1, Decimal("10"))
        broker.last_quotes[symbol] = Quote(symbol, Decimal("10"), Decimal("10.01"), Decimal("10"))
        plans[symbol] = ExitPlan(symbol, 1, Decimal("13"), Decimal("9"), opened_day=day)
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), exit_plans=plans, now_provider=lambda: now)
    summary = loop.run_once()
    assert [order.symbol for order in summary.exits] == ["CARRY"]
    assert not loop.exit_plans["TODAY"].liquidation_requested
    assert any("reason=missed_prior_close" in event.detail for event in summary.events)


def test_review_loggers_route_only_their_own_events():
    import logging
    from io import StringIO
    from god_help_tradebot.runner import _log_events
    from god_help_tradebot.monitor import LoopEvent

    streams = {channel: StringIO() for channel in ("win", "peak", "top_mover", "top3")}
    loggers = {}
    for channel, stream in streams.items():
        logger = logging.Logger(channel)
        logger.addHandler(logging.StreamHandler(stream))
        loggers[channel] = logger
    summary = LoopSummary(events=[LoopEvent("trade_completed", "TEST", "profit"),
                                  LoopEvent("fallback_trade_completed", "TEST", "profit"),
                                  LoopEvent("loss_refinement", "TEST", "tightened"),
                                  LoopEvent("trade_performance_review", "account", "4/5"),
                                  LoopEvent("fallback_performance_review", "account", "3/5"),
                                  LoopEvent("peak_watch", "TEST", "watching"),
                                  LoopEvent("exit_triggered", "TEST", "peak_exit_order: extreme=12"),
                                  LoopEvent("exit_triggered", "TEST", "stop_loss_order: touch=9"),
                                  LoopEvent("peak_window_missed", "TEST", "open at the cutoff"),
                                  LoopEvent("main_peak_result", "TEST", "peak=hit"),
                                  LoopEvent("main_peak_review", "account", "main"),
                                  LoopEvent("main_peak_investigation", "TEST", "exited early"),
                                  LoopEvent("fallback_entry", "TEST", "entered"),
                                  LoopEvent("fallback_no_pick", "scan", "nothing"),
                                  LoopEvent("entry", "TEST", "bought")])
    _log_events(logging.Logger("application"), summary, 0, loggers)
    assert streams["win"].getvalue().splitlines() == [
        "[trade_completed] TEST: profit", "[fallback_trade_completed] TEST: profit", "[loss_refinement] TEST: tightened",
        "[trade_performance_review] account: 4/5", "[fallback_performance_review] account: 3/5"]
    assert streams["peak"].getvalue().splitlines() == [
        "[peak_watch] TEST: watching", "[exit_triggered] TEST: peak_exit_order: extreme=12",
        "[peak_window_missed] TEST: open at the cutoff", "[main_peak_result] TEST: peak=hit",
        "[main_peak_review] account: main", "[main_peak_investigation] TEST: exited early"]
    assert not streams["top_mover"].getvalue() and not streams["top3"].getvalue()


@pytest.mark.parametrize("fallback", [False, True])
def test_one_trade_per_market_day_still_reviews_close_and_survives_restart(tmp_path, fallback):
    from god_help_tradebot.config import STRATEGY_EPOCH

    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    ledger.data["active"]["DONE"] = {
        "trade_id": "t1", "symbol": "DONE", "direction": "long", "opened_at": _open().isoformat(),
        "entry_quantity": 10, "entry_notional": "100", "exit_quantity": 10, "exit_notional": "90",
        "daily_peak": True, "fallback": fallback, "strategy": STRATEGY_EPOCH,
    }
    clock = {"now": _open() + timedelta(minutes=5)}
    scans = []
    loop = MonitorLoop(PaperBroker(100000), BotConfig(daily_peak_mode=True), now_provider=lambda: clock["now"],
                       performance_store=ledger, allow_entries=True, snapshot_provider=lambda: scans.append(clock["now"]) or [])
    summary = LoopSummary()
    loop.run_once(summary)
    loop.run_once(summary)
    kinds = [event.kind for event in summary.events]
    assert kinds.count("trade_completed") == 1
    assert kinds.count("fallback_trade_completed") == fallback
    assert kinds.count("loss_refinement") == (not fallback)  # a fallback holds to the close, so it never tightens the main gates
    assert kinds.count("daily_trade_limit") == 1
    assert scans == []
    loop = MonitorLoop(loop.broker, BotConfig(daily_peak_mode=True), now_provider=lambda: clock["now"],
                       performance_store=EquityPerformanceStore(ledger.path, "account"), allow_entries=True,
                       snapshot_provider=lambda: scans.append(clock["now"]) or [])
    loop.run_once()
    assert scans == []
    clock["now"] = _open().replace(hour=9, minute=25) + timedelta(days=1)
    loop.run_once(summary)
    assert scans == [clock["now"]]


def test_scanning_starts_at_0900_and_not_a_second_before(tmp_path):
    now = [datetime(2026, 11, 30, 8, 59, 59, tzinfo=EASTERN)]
    scans = []
    loop = MonitorLoop(PaperBroker(1000), BotConfig(daily_peak_mode=True),
                       now_provider=lambda: now[0], allow_entries=True,
                       performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "account"),
                       snapshot_provider=lambda: scans.append(now[0]) or [])
    loop.run_once()
    assert not scans
    now[0] += timedelta(seconds=1)
    loop.run_once()
    assert scans == [datetime(2026, 11, 30, 9, 0, tzinfo=EASTERN)]


@pytest.mark.parametrize("side", [OrderSide.BUY, OrderSide.SELL])
def test_explicit_market_exit_rejection_falls_back_to_limit_and_remembers_session(side, tmp_path):
    class LimitOnly(PaperBroker):
        def submit_order(self, symbol, side, quantity, order_type, **kwargs):
            attempts.append(order_type)
            if order_type is OrderType.MARKET:
                raise RuntimeError("HTTP Status: 417, Code: OPENAPI_ORDER_TYPE_NOT_SUPPORT")
            return super().submit_order(symbol, side, quantity, order_type, **kwargs)

    attempts = []
    broker = LimitOnly(1000)
    broker.get_buying_power = lambda: broker.cash
    broker.last_quotes["TEST"] = Quote("TEST", Decimal("9.99"), Decimal("10"), Decimal("10"))
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True, full_account_allocation=True),
                       now_provider=_now, performance_store=ledger)
    summary = LoopSummary()
    order = loop._submit_execution_order("TEST", side, 100, OrderType.MARKET, summary,
                                         trading_session="CORE")
    assert attempts == [OrderType.MARKET, OrderType.LIMIT]
    assert order.order_type is OrderType.LIMIT
    assert loop._execution_terms("TEST", side, "CORE")[0] is OrderType.LIMIT
    assert any(event.kind == "market_limit_fallback" for event in summary.events)


def test_broker_http_rejection_preserves_reason_for_market_fallback():
    from god_help_tradebot.broker import WebullSandboxBroker

    calls = []

    def place(account, payloads):
        payload = payloads[0]
        calls.append(payload)
        if payload["order_type"] == "MARKET":
            return SimpleNamespace(status_code=417, json=lambda: {
                "error_code": "OPENAPI_ORDER_TYPE_NOT_SUPPORT", "message": "Market orders not supported",
            })
        return SimpleNamespace(status_code=200)

    broker = WebullSandboxBroker.__new__(WebullSandboxBroker)
    broker.live_mode = False
    broker._next_order_id = 1
    broker._orders = {}
    broker._resolve_account_id = lambda: "test"
    broker.session = SimpleNamespace(trade_client=SimpleNamespace(order_v3=SimpleNamespace(place_order=place)))
    broker.get_latest_quote = lambda symbol: Quote(symbol, Decimal("99"), Decimal("100"), Decimal("100"))
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), now_provider=_now)
    order = loop._submit_execution_order("TEST", OrderSide.BUY, 1, OrderType.MARKET,
                                         LoopSummary(), trading_session="CORE")
    assert [payload["order_type"] for payload in calls] == ["MARKET", "LIMIT"]
    assert len(broker._orders) == 1
    assert order.limit_price == Decimal("100.50")


@pytest.mark.parametrize("failure", [
    TimeoutError("response lost"),
    RuntimeError("HTTP Status: 503"),
    RuntimeError("HTTP Status: 503, Code: OPENAPI_SERVICE_UNAVAILABLE"),
    RuntimeError("HTTP Status: 417, Code: OPENAPI_NO_BORROW"),
])
def test_uncertain_or_unrelated_rejection_never_creates_fallback_order(failure):
    class Failing(PaperBroker):
        def submit_order(self, *args, **kwargs):
            attempts.append(args)
            raise failure

    attempts = []
    loop = MonitorLoop(Failing(1000), BotConfig(daily_peak_mode=True), now_provider=_now)
    with pytest.raises(type(failure)):
        loop._submit_execution_order("TEST", OrderSide.BUY, 1, OrderType.MARKET,
                                     LoopSummary(), trading_session="CORE")
    assert len(attempts) == 1


def test_uncertain_submission_blocks_later_cycles_and_restart(tmp_path):
    class LostResponse(PaperBroker):
        def submit_order(self, *args, **kwargs):
            raise TimeoutError("acceptance unknown")

    broker = LostResponse(1000)
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    config = BotConfig(daily_peak_mode=True)
    loop = MonitorLoop(broker, config, performance_store=ledger, now_provider=_now)
    with pytest.raises(TimeoutError):
        loop._submit_execution_order("TEST", OrderSide.BUY, 1, OrderType.MARKET,
                                     LoopSummary(), trading_session="CORE")
    scans = []
    restored = MonitorLoop(broker, config, now_provider=_now, allow_entries=True,
                           performance_store=EquityPerformanceStore(ledger.path, "account"),
                           snapshot_provider=lambda: scans.append(True) or [])
    summary = restored.run_once()
    assert not scans
    assert not summary.entries
    assert summary.events[-1].kind == "order_submission_uncertain"


def test_allocation_uses_current_power_not_original_budget(tmp_path):
    from god_help_tradebot.screen import MarketSnapshot, RankedCandidate, ProfiledCandidate

    broker = PaperBroker(1000)
    broker.get_buying_power = lambda: broker.cash
    quote = Quote("TEST", Decimal("10"), Decimal("10"), Decimal("10"))
    broker.last_quotes["TEST"] = quote
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True, full_account_allocation=True),
                       performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "account"),
                       now_provider=_open, allow_entries=True,
                       snapshot_provider=lambda: [])
    summary = LoopSummary()
    snapshot = MarketSnapshot("TEST", 10, 2, 100000, 100000, 10, 10, 10, 10)
    loop._enter((ProfiledCandidate(RankedCandidate(snapshot, 0.9), "momentum"), False), summary)
    first, = summary.entries
    assert (first.order_type, first.trading_session, first.limit_price) == (OrderType.LIMIT, "CORE", Decimal("10.05"))
    assert first.quantity == 99
    broker.process_quote(quote)
    broker.cash += Decimal("50")  # newly available broker buying power
    for _ in range(4):
        loop.run_once(summary)
        broker.process_quote(quote)
    loop.run_once(summary)
    assert broker.cash == 0  # every whole share of the current power is deployed, ending with a limit tail
    assert broker.positions["TEST"].quantity == 105
    assert summary.entries[-1].order_type is OrderType.LIMIT and summary.entries[-1].quantity == 1
    assert len(loop.performance_store.data["active"]) == 1


def test_limit_cancel_partial_fill_race_only_replaces_remaining(tmp_path, monkeypatch):
    broker = PaperBroker(1000)
    broker.get_buying_power = lambda: broker.cash
    broker.last_quotes["TEST"] = Quote("TEST", Decimal("101"), Decimal("101.05"), Decimal("101"))
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), performance_store=ledger, now_provider=_open)
    order = broker.submit_order("TEST", OrderSide.BUY, 3, OrderType.LIMIT, limit_price=100)
    ledger.track_order(order, "ENTRY")
    loop._entry_order_ids.add(order.order_id)
    cancel = broker.cancel_order

    def partial_then_cancel(order_id):
        order.filled_quantity = 1
        order.fill_price = Decimal("100")
        broker.positions["TEST"] = Position(1, Decimal("100"))
        broker.cash -= 100
        broker.last_quotes["TEST"] = Quote("TEST", Decimal("104"), Decimal("105"), Decimal("105"))
        return cancel(order_id)

    monkeypatch.setattr(broker, "cancel_order", partial_then_cancel)
    summary = LoopSummary()
    loop._chase_limit_entry({}, order, summary)
    assert summary.entries[0].quantity == 2
    assert summary.entries[0].limit_price == Decimal("105.53")
    assert ledger.data["active"]["TEST"]["entry_quantity"] == 1
    assert order.status is OrderStatus.CANCELED


def test_stopped_limit_exit_retries_partial_remainder_and_defers_when_closed(tmp_path):
    broker = PaperBroker(1000)
    broker.positions["TEST"] = Position(10, Decimal("100"))
    broker.last_quotes["TEST"] = Quote("TEST", Decimal("80"), Decimal("80"), Decimal("80"))
    now = [datetime(2026, 11, 27, 16, 59, tzinfo=EASTERN)]  # early close; no session at 17:00
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True, exit_chase_polls=1),
                       exit_plans={"TEST": ExitPlan("TEST", 10, Decimal("130"), Decimal("90"), opened_day="2026-11-27")},
                       now_provider=lambda: now[0], state_store=StateStore(tmp_path / "state.json"))
    summary = LoopSummary()
    loop.run_once(summary)
    old = summary.exits[0]
    old.filled_quantity = 3
    old.fill_price = Decimal("80")
    broker.positions["TEST"].quantity = 7
    broker.last_quotes["TEST"] = Quote("TEST", Decimal("79"), Decimal("79"), Decimal("79"))
    loop._watchdog_pending_exits(summary, broker.positions)
    assert old.status is OrderStatus.CANCELED
    assert summary.exits[-1].quantity == 7
    assert summary.exits[-1].order_type is OrderType.LIMIT
    assert summary.exits[-1].limit_price == Decimal("75.84")  # the first re-price widens the forced collar to 4% below 79
    now[0] += timedelta(minutes=1)
    loop._watchdog_pending_exits(summary, broker.positions)
    assert len(summary.exits) == 2
    assert summary.exits[-1].status is OrderStatus.CANCELED
    assert loop.exit_plans["TEST"].liquidation_requested


def _record_sessions(broker):
    sessions = []
    submit = broker.submit_order
    broker.submit_order = lambda *args, **kwargs: sessions.append(kwargs["trading_session"]) or submit(*args, **kwargs)
    return sessions


@pytest.mark.parametrize("cutoff", [
    "2026-11-30T15:59", "2026-11-27T12:59",
])
def test_reversal_confirmed_at_cutoff_is_left_to_the_closing_flatten_not_a_peak_exit(cutoff):
    cutoff = datetime.fromisoformat(cutoff).replace(tzinfo=EASTERN)
    now = [cutoff - timedelta(seconds=10)]
    broker = PaperBroker(1000)
    broker.positions["TEST"] = Position(2, Decimal("100"))
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), now_provider=lambda: now[0],
                       confirmation=lambda _: SimpleNamespace(passed=True, signals_present=3),
                       exit_plans={"TEST": ExitPlan("TEST", 2, Decimal("130"), Decimal("90"),
                                                    opened_day=cutoff.date().isoformat())})
    summary = LoopSummary()
    for price in (130, 129, 128, 127):
        broker.last_quotes["TEST"] = Quote("TEST", Decimal(price), Decimal(price), Decimal(price))
        loop.run_once(summary)
        now[0] += timedelta(seconds=5)
    exit_order, = summary.exits  # the reversal only confirms at the cutoff: the closing-minute flatten is the exit
    assert (exit_order.side, exit_order.order_type, exit_order.trading_session) == (OrderSide.SELL, OrderType.LIMIT, "CORE")
    assert exit_order.limit_price == Decimal("125.44")  # the poll at the cutoff sees 128; the forced collar is 2%
    kinds = [event.kind for event in summary.events]
    assert kinds.count("eod_flatten") == 1 and "peak_exit_order" not in kinds and "error" not in kinds
    now[0] = cutoff + timedelta(hours=4)
    loop.run_once(summary)
    # The unfilled closing exit is chased with a wider marketable limit instead of being abandoned.
    assert [(order.order_type, order.trading_session) for order in summary.exits] == [
        (OrderType.LIMIT, "CORE"), (OrderType.LIMIT, "ALL")]
    assert summary.exits[1].limit_price < summary.exits[0].limit_price
    assert [event.kind for event in summary.events].count("peak_exit_order") == 0


@pytest.mark.parametrize("side,clock,entries,paused", [
    (OrderSide.BUY, "04:15", False, False),
    (OrderSide.BUY, "04:15", True, True),
    (OrderSide.SHORT, "09:29:59", True, False),
    (OrderSide.BUY, "09:29:59", True, False),
    (OrderSide.BUY, "09:30", False, False),
    (OrderSide.SHORT, "09:30", True, True),
    (OrderSide.BUY, "15:59", True, False),
    (OrderSide.SHORT, "15:59", True, False),
])
def test_restored_entry_canceled_without_replacement(tmp_path, side, clock, entries, paused):
    from god_help_tradebot.broker import WebullSandboxBroker

    now = datetime.fromisoformat(f"2026-11-30T{clock}").replace(tzinfo=EASTERN)
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    ledger.data["paused"] = paused
    ledger.track_order(PaperOrder(1, "TEST", side, 5, OrderType.LIMIT,
                                  limit_price=Decimal("10"), client_order_id="pending"), "ENTRY")
    broker = WebullSandboxBroker.__new__(WebullSandboxBroker)
    broker._next_order_id, broker._orders, broker.session = 1, {}, None
    status = {"status": "SUBMITTED"}
    broker.get_order_status = lambda client_id: status
    broker.cancel_order = lambda order_id: status.update(status="CANCELLED")
    broker.get_positions = lambda: {}
    broker.get_latest_quote = lambda symbol: Quote(symbol, Decimal("10"), Decimal("10"), Decimal("10"))
    broker.get_buying_power = lambda: Decimal("100")
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True, entry_chase_polls=10),
                       performance_store=EquityPerformanceStore(ledger.path, "account"),
                       now_provider=lambda: now, allow_entries=entries, snapshot_provider=lambda: [])
    result = loop.run_once()
    assert any(event.kind == "entry_canceled" for event in result.events)
    assert not result.entries and not any(e.kind == "error" for e in result.events)
    assert not EquityPerformanceStore(ledger.path, "account").recovery_ids


@pytest.mark.parametrize("side", [OrderSide.BUY, OrderSide.SHORT])
def test_restored_entry_is_kept_while_the_regular_entry_window_is_open(tmp_path, side):
    from god_help_tradebot.broker import WebullSandboxBroker

    now = datetime(2026, 11, 30, 9, 30, tzinfo=EASTERN)
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    ledger.track_order(PaperOrder(1, "TEST", side, 5, OrderType.LIMIT,
                                  limit_price=Decimal("10"), client_order_id="pending"), "ENTRY")
    broker = WebullSandboxBroker.__new__(WebullSandboxBroker)
    broker._next_order_id, broker._orders, broker.session = 1, {}, None
    status = {"status": "SUBMITTED"}
    canceled = []
    broker.get_order_status = lambda client_id: status
    broker.cancel_order = lambda order_id: canceled.append(order_id)
    broker.get_positions = lambda: {}
    broker.get_latest_quote = lambda symbol: Quote(symbol, Decimal("10"), Decimal("10"), Decimal("10"))
    broker.get_buying_power = lambda: Decimal("100")
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True, entry_chase_polls=10),
                       performance_store=EquityPerformanceStore(ledger.path, "account"),
                       now_provider=lambda: now, allow_entries=True, snapshot_provider=lambda: [])
    result = loop.run_once()
    assert not canceled and status["status"] == "SUBMITTED"
    assert not any(event.kind in ("entry_canceled", "error") for event in result.events)


@pytest.mark.parametrize("entry_side", [OrderSide.BUY, OrderSide.SHORT])
def test_exit_chase_with_stale_position_and_cancel_fill(tmp_path, entry_side, monkeypatch):
    broker = PaperBroker(1000)
    broker.positions["TEST"] = Position(10 if entry_side is OrderSide.BUY else -10, Decimal("10"))
    broker.last_quotes["TEST"] = Quote("TEST", Decimal("10"), Decimal("10"), Decimal("10"))
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    ledger.record_fill(PaperOrder(0, "TEST", entry_side, 10, OrderType.MARKET, status=OrderStatus.FILLED,
                                  fill_price=Decimal("10")), "ENTRY", _now())
    now = _now().replace(hour=19, minute=59)
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True, exit_chase_polls=1),
                       exit_plans={"TEST": ExitPlan("TEST", 10, Decimal("13"), Decimal("9"),
                                                    "long" if entry_side is OrderSide.BUY else "short",
                                                    liquidation_requested=True)},
                       now_provider=lambda: now, performance_store=ledger)
    summary = loop.run_once()
    old, = summary.exits
    cancel = broker.cancel_order

    def cancel_after_partial(order_id):
        assert order_id == old.order_id
        old.filled_quantity, old.fill_price = 3, Decimal("10")
        return cancel(order_id)

    monkeypatch.setattr(broker, "cancel_order", cancel_after_partial)
    loop.run_once(summary)
    replacement = summary.exits[-1]
    assert replacement.order_id != old.order_id and replacement.quantity == 7
    loop._log_fills(summary)
    assert loop._pending_exits["TEST"]["order_id"] == replacement.order_id
    assert EquityPerformanceStore(ledger.path, "account").recovery_ids == {ledger.key(replacement)}
    replacement.status, replacement.fill_price = OrderStatus.FILLED, Decimal("10")
    loop.run_once(summary)  # positions endpoint still reports the original ten
    assert len(summary.exits) == 2 and not any(e.kind == "error" for e in summary.events)
    broker.positions.clear()
    loop.run_once(summary)
    assert ledger.data["trades"][0]["exit_quantity"] == 10 and not ledger.data["paused"]


def _regular_loop(tmp_path, now, snapshots, broker=None, *, passed=True):
    from peak_scenarios import legacy_peak_config as regular_session_strategy
    from god_help_tradebot.screen import MarketSnapshot

    broker = broker or PaperBroker(10_000)
    broker.get_buying_power = lambda: broker.cash
    for symbol, price, change, low, high in snapshots:
        broker.last_quotes[symbol] = Quote(symbol, Decimal(str(price)) - Decimal("0.01"), Decimal(str(price)), Decimal(str(price)))
    provided = [MarketSnapshot(symbol=symbol, price=price, change_percent=change, volume=500_000, average_volume=100_000,
                               bid=price - 0.01, ask=price, day_low=low, day_high=high)
                for symbol, price, change, low, high in snapshots]
    config = regular_session_strategy(BotConfig(paradox_fallback=True))
    return broker, MonitorLoop(broker, config, now_provider=lambda: now[0], allow_entries=True,
                               performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "account"),
                               snapshot_provider=lambda: provided,
                               confirmation=lambda *args, **kwargs: SimpleNamespace(score=0.9, passed=passed, signals_present=3))


@pytest.mark.parametrize("row, side", [
    (("BDAI", 2.85, 40.0, 2.80, 3.50), OrderSide.SHORT),
    (("BULL", 5.0, 10.0, 4.5, 5.1), OrderSide.BUY),
])
def test_main_arms_before_the_open_then_orders_at_0930_in_the_confirmed_direction(tmp_path, row, side):
    now = [datetime(2026, 11, 30, 9, 0, tzinfo=EASTERN)]
    broker, loop = _regular_loop(tmp_path, now, [row])
    sessions = _record_sessions(broker)
    summary = loop.run_once()
    assert not summary.entries  # main entries need two consecutive confirmation passes
    now[0] += timedelta(seconds=30)
    loop.run_once(summary)
    assert [event.kind for event in summary.events].count("prepop_armed") == 1
    now[0] = datetime(2026, 11, 30, 9, 29, 59, tzinfo=EASTERN)
    loop.run_once(summary)
    assert not summary.entries and not sessions  # the broker takes no regular-session order before 09:30:00
    now[0] = datetime(2026, 11, 30, 9, 30, tzinfo=EASTERN)
    loop.run_once(summary)
    entry, = summary.entries
    assert (entry.side, entry.order_type, entry.time_in_force, sessions) == (side, OrderType.LIMIT, "DAY", ["CORE"])
    assert entry.limit_price == (Decimal("5.03") if side is OrderSide.BUY else Decimal("2.82"))
    assert entry.quantity == int(10_000 / max(entry.limit_price, Decimal(str(row[1]))))
    assert any(event.kind == "entry" for event in summary.events)


@pytest.mark.parametrize("row, side, stop_side, stop_price", [
    (("BULL", 5.0, 10.0, 4.5, 5.1), OrderSide.BUY, OrderSide.SELL, Decimal("4.50")),
    (("BDAI", 2.85, 40.0, 2.80, 3.50), OrderSide.SHORT, OrderSide.BUY, Decimal("3.12")),
])
def test_main_entry_gets_a_broker_held_ten_percent_stop_as_soon_as_it_fills(tmp_path, row, side, stop_side, stop_price):
    now = [datetime(2026, 11, 30, 9, 30, tzinfo=EASTERN)]
    broker, loop = _regular_loop(tmp_path, now, [row])
    summary = loop.run_once()
    now[0] += timedelta(seconds=5)
    loop.run_once(summary)
    entry, = summary.entries
    assert entry.side is side
    assert not loop._protection_orders(row[0])  # nothing to protect until the entry fills
    broker.process_quote(broker.last_quotes[row[0]])
    now[0] += timedelta(seconds=5)
    loop.run_once(summary)
    stop, = loop._protection_orders(row[0])
    assert (stop.side, stop.order_type, stop.trading_session, stop.time_in_force) == (stop_side, OrderType.STOP, "CORE", "GTC")
    assert stop.stop_price == stop_price and stop.quantity == abs(broker.positions[row[0]].quantity)
    assert any(event.kind == "protective_stop_submitted" for event in summary.events)


def test_unaffordable_limit_replacement_does_not_leave_a_phantom_plan_or_allocation(tmp_path):
    now = [datetime(2026, 12, 7, 9, 30, tzinfo=EASTERN)]
    broker, loop = _regular_loop(tmp_path, now, [("BULL", 5.0, 10.0, 4.5, 5.1)])
    summary = loop.run_once()
    loop.run_once(summary)
    entry, = summary.entries
    broker.cash = Decimal("1")
    broker.last_quotes["BULL"] = Quote("BULL", Decimal("5.09"), Decimal("5.10"), Decimal("5.10"))
    for _ in range(loop.config.entry_chase_polls):
        now[0] += timedelta(seconds=5)
        loop.run_once(summary)
    assert entry.status is OrderStatus.CANCELED and len(summary.entries) == 1
    assert not loop.exit_plans and loop.performance_store.data["allocation"] is None
    assert not loop.performance_store.data["orders"] and not loop.performance_store.data["paused"]


@pytest.mark.parametrize("row", [("BULL", 5.0, 10.0, 4.5, 5.1), ("BEAR", 5.0, -10.0, 4.95, 5.6)])
def test_failed_main_confirmation_cannot_start_fallback_before_the_open(tmp_path, row):
    now = [datetime(2026, 11, 30, 9, 0, tzinfo=EASTERN)]
    broker, loop = _regular_loop(tmp_path, now, [row], passed=False)
    sessions = _record_sessions(broker)
    summary = LoopSummary()
    while now[0] < datetime(2026, 11, 30, 9, 30, tzinfo=EASTERN):
        loop.run_once(summary)
        now[0] += timedelta(seconds=30)
    assert not summary.entries and not sessions
    assert not any(e.kind in ("entry", "prepop_armed", "paradox_fallback", "fallback_entry") for e in summary.events)


@pytest.mark.parametrize("days_later,side", [(0, OrderSide.SHORT), (1, OrderSide.BUY)])
def test_fallback_keeps_scanning_after_open_and_restart_until_a_pick_clears_its_gates(tmp_path, days_later, side):
    row = ("BULL", 5.0, 10.0, 4.5, 5.1)
    now = [datetime(2026, 12, 7, 9, 29, 59, tzinfo=EASTERN)]
    broker, loop = _regular_loop(tmp_path, now, [row], passed=False)
    broker.last_quotes["BULL"] = Quote("BULL", Decimal("4"), Decimal("5"), Decimal("5"))
    assert not loop.run_once().entries
    now[0] += timedelta(seconds=1)
    opened = loop.run_once()
    assert not opened.entries and any(event.kind == "fallback_scan_started" for event in opened.events)
    now[0] += timedelta(days=days_later, minutes=45)
    _, restarted = _regular_loop(tmp_path, now, [row], broker=broker, passed=True)
    if not days_later:
        restarted.confirmation = lambda *args: pytest.fail("completed opening main review was repeated")
    result = restarted.run_once()
    if days_later:
        assert not result.entries  # new day, main requires a second confirmation
        restarted.run_once(result)
    pick, = result.entries
    assert pick.symbol == "BULL" and pick.side is side
    record = restarted.performance_store.data["orders"][restarted.performance_store.key(pick)]
    assert record.get("fallback", False) is (not days_later)


def test_premarket_book_at_bell_does_not_hand_main_to_fallback(tmp_path):
    now = [datetime(2026, 12, 7, 9, 30, tzinfo=EASTERN)]
    broker, loop = _regular_loop(tmp_path, now, [("BULL", 5.0, 10.0, 4.5, 5.1)])
    broker.last_quotes["BULL"] = Quote("BULL", Decimal("4.99"), Decimal("5"), Decimal("5"),
                                       asof=now[0] - timedelta(seconds=1))
    result = loop.run_once()
    assert not result.entries and any(event.kind == "quote_rejected" for event in result.events)
    assert loop.performance_store.data["fallback_scan_day"] is None
    broker.last_quotes["BULL"] = Quote("BULL", Decimal("4.99"), Decimal("5"), Decimal("5"), asof=now[0])
    loop.run_once(result)
    loop.run_once(result)
    entry, = result.entries
    assert entry.side is OrderSide.BUY


@pytest.mark.parametrize("side,limit", [(OrderSide.BUY, "100.50"), (OrderSide.SHORT, "99.40")])
def test_marketable_working_entry_keeps_its_queue_position(side, limit):
    broker = PaperBroker(1000)
    broker.last_quotes["TEST"] = Quote("TEST", Decimal("99.90"), Decimal("100"), Decimal("100"))
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), now_provider=_open)
    order = broker.submit_order("TEST", side, 2, OrderType.LIMIT, limit_price=float(limit))
    summary = LoopSummary()
    loop._chase_limit_entry({}, order, summary)
    assert order.status is OrderStatus.OPEN and not summary.entries and len(broker.orders) == 1


@pytest.mark.parametrize("entries_enabled", [True, False])
def test_fallback_chase_reconciles_a_later_cancel_ack_and_partial_fill(tmp_path, monkeypatch, entries_enabled):
    now = [datetime(2026, 12, 7, 9, 30, tzinfo=EASTERN)]
    broker, loop = _regular_loop(tmp_path, now, [("BEAR", 5.0, -10.0, 4.95, 5.6)], passed=False)
    entry, = loop.run_once().entries
    broker.last_quotes["BEAR"] = Quote("BEAR", Decimal("5.09"), Decimal("5.10"), Decimal("5.10"))
    def pending_cancel(order_id, symbol, summary):
        assert order_id == entry.order_id
        loop._cancel_requested.add(order_id)
        return False
    monkeypatch.setattr(loop, "_cancel_confirmed", pending_cancel)
    for _ in range(loop.config.entry_chase_polls):
        assert not loop.run_once().entries
    entry.status, entry.broker_status = OrderStatus.CANCELED, "CANCELLED"
    entry.filled_quantity, entry.fill_price = 2, Decimal("5.00")
    broker.positions["BEAR"] = Position(2, Decimal("5"))
    loop.allow_entries = entries_enabled
    summary = loop.run_once()
    assert loop.performance_store.data["active"]["BEAR"]["entry_quantity"] == 2
    assert loop._protection_orders("BEAR")
    if entries_enabled:
        replacement, = summary.entries
        assert replacement.side is OrderSide.BUY and replacement.limit_price == Decimal("5.13")
        assert 0 < replacement.quantity <= entry.quantity - 2
        assert loop.performance_store.data["orders"][loop.performance_store.key(replacement)]["fallback"]
    else:
        assert not summary.entries


@pytest.mark.parametrize("row, side, exit_side", [
    (("BULL", 5.0, 10.0, 4.5, 5.1), OrderSide.SHORT, OrderSide.BUY),   # a weak bullish read is shorted
    (("BEAR", 5.0, -10.0, 4.95, 5.6), OrderSide.BUY, OrderSide.SELL),  # a weak bearish read is bought
])
def test_fallback_trades_the_inverse_with_broker_stop_and_no_target_until_closing_minute(
        tmp_path, row, side, exit_side):
    symbol = row[0]
    now = [datetime(2026, 11, 30, 9, 30, tzinfo=EASTERN)]
    broker, loop = _regular_loop(tmp_path, now, [row], passed=False)  # the main tier finds nothing
    ledger = loop.performance_store
    summary = loop.run_once()
    entry = summary.entries[0]
    assert (entry.symbol, entry.side, entry.order_type, entry.trading_session) == (symbol, side, OrderType.LIMIT, "CORE")
    assert ledger.data["orders"][ledger.key(entry)]["fallback"] is True
    assert [e.detail for e in summary.events if e.kind == "fallback_entry"] == [
        "loose fallback: broker-held 10% stop, no target; exits in the closing minute"]

    def poll(step, price=None):
        now[0] += step
        if price is not None:
            broker.last_quotes[symbol] = Quote(symbol, Decimal(price) - Decimal("0.01"), Decimal(price), Decimal(price))
        broker.process_quote(broker.last_quotes[symbol])
        loop.run_once(summary)

    for _ in range(20):  # settle the full-account allocation at the entry price before the price moves
        poll(timedelta(seconds=5))
    assert not ledger.data["allocation"]
    for price in (("3.00", "3.50", "5.00") if side is OrderSide.SHORT else ("9.00", "8.00", "5.00")):
        poll(timedelta(minutes=45), price)
        assert broker.positions[symbol].quantity and loop._protection_orders(symbol) and not summary.exits
    assert "protective_stop_submitted" in {e.kind for e in summary.events}

    now[0] = datetime(2026, 11, 30, 15, 58, 59, tzinfo=EASTERN)
    loop.run_once(summary)
    assert not summary.exits
    held = abs(broker.positions[symbol].quantity)
    now[0] = datetime(2026, 11, 30, 15, 59, tzinfo=EASTERN)
    loop.run_once(summary)
    exit_order, = summary.exits
    assert (exit_order.side, exit_order.quantity, exit_order.order_type, exit_order.trading_session) == (
        exit_side, held, OrderType.LIMIT, "CORE")
    # Both tiers close with the forced collar through the touch: 2% below a bid of 4.99, 2% above an ask of 5.00.
    assert exit_order.limit_price == (Decimal("5.10") if exit_side is OrderSide.BUY else Decimal("4.89"))
    assert any(e.kind == "eod_flatten" for e in summary.events)
    poll(timedelta(seconds=5))
    kinds = [e.kind for e in summary.events]
    assert broker.positions[symbol].quantity == 0 and kinds.count("fallback_trade_completed") == 1
    assert ledger.data["trades"][-1]["fallback"] is True


def test_a_short_the_broker_refuses_to_borrow_is_skipped_for_the_day_and_never_jams_entries(tmp_path):
    class NoBorrow(PaperBroker):
        def submit_order(self, symbol, side, quantity, order_type, **kwargs):
            if side is OrderSide.SHORT and symbol in ("AAA", "BBB"):
                raise RuntimeError("HTTP Status: 417, Code: OPENAPI_SIM_REJECTION, Message: no longer easy to borrow")
            return super().submit_order(symbol, side, quantity, order_type, **kwargs)

    now = [datetime(2026, 11, 30, 9, 30, tzinfo=EASTERN)]
    fades = [(symbol, 2.85, 40.0, 2.80, 3.50) for symbol in ("AAA", "BBB", "CCC", "DDD")]
    broker, loop = _regular_loop(tmp_path, now, fades, NoBorrow(10_000))
    events, entries = [], []
    for _ in range(8):
        summary = loop.run_once()
        events += summary.events
        entries += summary.entries
        for order in summary.entries:
            broker.process_quote(broker.last_quotes[order.symbol])
        now[0] += timedelta(seconds=30)
    assert sorted(event.symbol for event in events if event.kind == "entry_blocked") == ["AAA", "BBB"]
    ticker, = loop.performance_store.data["active"]
    assert ticker in ("CCC", "DDD")  # one trade, even if it takes multiple limit chunks
    assert {(order.symbol, order.side) for order in entries} == {(ticker, OrderSide.SHORT)}
    assert not loop.performance_store.data.get("submission_uncertain")


@pytest.mark.parametrize("clock, scanning, ordering", [
    ("2026-11-30T04:00", False, False),
    ("2026-11-30T08:59:59", False, False),
    ("2026-11-30T09:00", True, False),
    ("2026-11-30T09:29:59", True, False),
    ("2026-11-30T09:30", True, True),
    ("2026-11-30T15:58:59", True, True),
    ("2026-11-30T15:59", False, False),   # the closing minute belongs to the flatten
    ("2026-11-30T16:00", False, False),
    ("2026-11-30T19:59", False, False),
    ("2026-11-26T09:30", False, False),   # Thanksgiving
    ("2026-11-27T09:25", True, False),    # early close day: same open
    ("2026-11-27T12:58:59", True, True),
    ("2026-11-27T12:59", False, False),   # the early-close closing minute
    ("2026-11-27T15:00", False, False),
    ("2026-11-28T10:00", False, False),   # Saturday
    ("2026-11-29T10:00", False, False),   # Sunday
])
def test_scan_and_order_windows_follow_the_trading_calendar(clock, scanning, ordering):
    now = datetime.fromisoformat(clock).replace(tzinfo=EASTERN)
    loop = MonitorLoop(PaperBroker(1000), BotConfig(daily_peak_mode=True), now_provider=lambda: now)
    assert loop._scan_open() is scanning
    assert loop._market_open() is ordering
    assert loop._short_entry_open() is ordering


@pytest.mark.parametrize("side, row", [
    (OrderSide.BUY, ("BULL", 5.0, 10.0, 4.5, 5.1)),
    (OrderSide.SHORT, ("BEAR", 5.0, -10.0, 4.95, 5.6)),
])
def test_allocation_stops_at_the_closing_minute_and_the_flatten_exits_only_filled_shares(tmp_path, side, row):
    now = [datetime(2026, 11, 30, 15, 58, 40, tzinfo=EASTERN)]
    broker, loop = _regular_loop(tmp_path, now, [row], broker=PaperBroker(2_000_000))
    result = loop.run_once()
    now[0] += timedelta(seconds=10)
    loop.run_once(result)
    first, = result.entries
    assert first.side is side and first.quantity == 199999
    assert loop.performance_store.data["allocation"]
    broker.process_quote(broker.last_quotes[row[0]])
    now[0] = datetime(2026, 11, 30, 15, 58, 55, tzinfo=EASTERN)
    loop.run_once(result)
    assert len(result.entries) == 2 and loop._protection_orders(row[0])  # next chunk goes out under the stop
    now[0] = datetime(2026, 11, 30, 15, 59, tzinfo=EASTERN)
    loop.run_once(result)
    kinds = [event.kind for event in result.events]
    assert len(result.entries) == 2  # no chunk is sent in the closing minute
    assert kinds.count("allocation_stopped") == 1 and kinds.count("entry_canceled") == 1
    exit_order, = result.exits
    assert (exit_order.quantity, exit_order.order_type, exit_order.trading_session) == (199999, OrderType.LIMIT, "CORE")
    assert exit_order.side is (OrderSide.SELL if side is OrderSide.BUY else OrderSide.BUY)
    touch = broker.last_quotes[row[0]]
    assert exit_order.limit_price < touch.bid if exit_order.side is OrderSide.SELL else exit_order.limit_price > touch.ask
    assert not loop._protection_orders(row[0])  # the stop is cancelled before the exit so it cannot double-sell
    restored = EquityPerformanceStore(loop.performance_store.path, "account")
    assert restored.data["allocation"] is None
    assert restored.data["active"][row[0]]["entry_quantity"] == first.quantity


def _native_position(tmp_path, side=OrderSide.BUY, quantity=10, now=None, fallback=False):
    from god_help_tradebot.backtest import ExecutionStress, ResearchBroker
    from peak_scenarios import legacy_peak_config as regular_session_strategy

    broker = ResearchBroker(1000, ExecutionStress(slippage_bps=0, fee_per_share=0))
    broker.now = now or datetime(2026, 11, 24, 10, tzinfo=EASTERN)
    broker.positions["TEST"] = Position(quantity if side is OrderSide.BUY else -quantity, Decimal("10"))
    broker.process_quote(Quote("TEST", Decimal("10"), Decimal("10"), Decimal("10"),
                               Decimal("100"), Decimal("100"), asof=broker.now))
    store = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    store.start_daily_reviews(broker.now)
    store.record_fill(PaperOrder(100, "TEST", side, quantity, OrderType.MARKET,
                                status=OrderStatus.FILLED, fill_price=Decimal("10")), "ENTRY", broker.now)
    if fallback:
        store.data["active"]["TEST"]["fallback"] = True
        store.save()
    loop = MonitorLoop(broker, regular_session_strategy(BotConfig()), now_provider=lambda: broker.now,
                       performance_store=store, state_store=StateStore(tmp_path / "plans.json"))
    return broker, store, loop


def _requote(broker, price="10"):
    """The replay broker treats a quote older than 30 seconds as missing, so a test that moves its clock re-quotes."""
    value = Decimal(price)
    broker.process_quote(Quote("TEST", value, value, value, Decimal("100"), Decimal("100"), asof=broker.now))


@pytest.mark.parametrize("side, stop_side, stop_price", [
    (OrderSide.BUY, OrderSide.SELL, Decimal("9")),
    (OrderSide.SHORT, OrderSide.BUY, Decimal("11")),
])
@pytest.mark.parametrize("fallback", [False, True])
def test_native_stops_are_persisted_not_chased_and_cancel_before_close_exit(tmp_path, side, stop_side, stop_price, fallback):
    broker, store, loop = _native_position(tmp_path, side, fallback=fallback)
    summary = loop.run_once()
    stop, = loop._protection_orders("TEST")
    assert (stop.side, stop.stop_price, stop.trading_session, stop.time_in_force) == (stop_side, stop_price, "CORE", "GTC")
    record, = EquityPerformanceStore(store.path, "account").data["orders"].values()
    assert record["role"] == "PROTECTION" and Decimal(record["stop_price"]) == stop.stop_price
    for _ in range(10):
        loop.run_once(summary)
    assert not summary.exits and not loop._pending_exits and loop._protection_orders() == [stop]
    assert not any(e.kind == "protection_session_warning" for e in summary.events)
    broker.now = broker.now.replace(hour=15, minute=59)
    _requote(broker)
    loop.run_once(summary)
    assert stop.status is OrderStatus.CANCELED
    exit_order, = summary.exits
    assert exit_order.side is stop_side and exit_order.quantity == 10
    assert (exit_order.order_type, exit_order.trading_session) == (OrderType.LIMIT, "CORE")
    assert exit_order.limit_price == (Decimal("9.80") if stop_side is OrderSide.SELL else Decimal("10.20"))
    assert not any(e.kind == "error" for e in summary.events)


@pytest.mark.parametrize("side", [OrderSide.BUY, OrderSide.SHORT])
@pytest.mark.parametrize("quantity, chunks", [(400001, [199999, 199998, 4]), (599997, [199999, 199998, 199997, 3])])
def test_native_stops_cover_large_positions_in_distinct_broker_sized_chunks(tmp_path, side, quantity, chunks):
    # HUHU: 599,997 shares became three identical 199,999-share stops; Webull rejected the
    # second as a duplicate and the bot exited the whole position before 11:00.
    broker, store, loop = _native_position(tmp_path, side, quantity=quantity)
    summary = loop.run_once()
    stops = loop._protection_orders()
    assert [stop.quantity for stop in stops] == chunks
    assert sum(stop.quantity for stop in stops) == abs(broker.positions["TEST"].quantity)
    assert all(stop.broker_status == "SUBMITTED" for stop in stops)
    loop.run_once(summary)
    assert loop._protection_orders() == stops and not summary.exits and not loop._pending_exits
    assert not any(e.kind in ("protection_rejected", "exit_triggered") for e in summary.events)


def test_duplicate_stop_rejection_retries_with_a_distinct_quantity_instead_of_exiting(tmp_path):
    broker, store, loop = _native_position(tmp_path, quantity=10)
    duplicate = RuntimeError("OPENAPI_SIM_REJECTION: Duplicate Order. You already have an existing order "
                             "with the exact same order details.")
    submit = broker.submit_order
    calls = []

    def first_rejected(*args, **kwargs):
        calls.append(args[2])
        if len(calls) == 1:
            raise duplicate
        return submit(*args, **kwargs)

    broker.submit_order = first_rejected
    summary = loop.run_once()
    assert calls == [10, 9, 1]
    assert [order.quantity for order in loop._protection_orders()] == [9, 1]
    assert any(e.kind == "protection_retry" for e in summary.events)
    assert not summary.exits and not loop._pending_exits
    loop.run_once(summary)
    assert [order.quantity for order in loop._protection_orders()] == [9, 1] and len(calls) == 3
    assert not summary.exits and not loop._pending_exits
    assert sorted(record["quantity"] for record in store.data["orders"].values()) == [1, 9]


def test_repeated_duplicate_stop_rejections_still_end_in_the_emergency_exit(tmp_path):
    from god_help_tradebot.backtest import ResearchBroker
    broker, store, loop = _native_position(tmp_path, quantity=10)

    def always_duplicate(*args, **kwargs):
        if (args[3] if len(args) > 3 else kwargs.get("order_type")) is OrderType.STOP:
            raise RuntimeError("OPENAPI_SIM_REJECTION: Duplicate Order.")
        return ResearchBroker.submit_order(broker, *args, **kwargs)

    broker.submit_order = always_duplicate
    summary = loop.run_once()
    assert sum(e.kind == "protection_retry" for e in summary.events) == 3
    assert any(e.kind == "exit_triggered" and "protection_failure_exit" in e.detail for e in summary.events)
    assert not loop._protection_orders()


@pytest.mark.parametrize("side, gap", [(OrderSide.BUY, "8"), (OrderSide.SHORT, "12")])
@pytest.mark.parametrize("fallback", [False, True])
def test_native_stop_executes_without_the_bot_only_in_regular_hours(tmp_path, side, gap, fallback):
    broker, store, loop = _native_position(tmp_path, side, now=datetime(2026, 11, 24, 9, 29, tzinfo=EASTERN), fallback=fallback)
    summary = loop.run_once()
    stop, = loop._protection_orders()
    quote = Quote("TEST", Decimal(gap), Decimal(gap), Decimal(gap),
                  bid_volume=Decimal("100"), ask_volume=Decimal("100"), asof=broker.now)
    broker.outage = True
    broker.process_quote(quote)
    assert stop.status is OrderStatus.OPEN and abs(broker.positions["TEST"].quantity) == 10
    broker.now = broker.now.replace(minute=30)
    broker.process_quote(replace(quote, asof=broker.now))
    assert stop.status is OrderStatus.FILLED and broker.positions["TEST"].quantity == 0
    broker.outage = False
    loop.run_once(summary)
    assert not summary.exits and not store.data["orders"] and not store.data["active"]
    assert Decimal(store.data["trades"][0]["realized_pnl_usd"]) == -20
    assert any(e.kind == "broker_stop_fill" for e in summary.events)


def test_native_stop_reanchors_added_fills_and_partial_stop_cannot_oversell(tmp_path):
    broker, store, loop = _native_position(tmp_path)
    summary = loop.run_once()
    old, = loop._protection_orders()
    store.record_fill(PaperOrder(101, "TEST", OrderSide.BUY, 5, OrderType.MARKET,
                                status=OrderStatus.FILLED, fill_price=Decimal("12")), "ENTRY", broker.now)
    broker.positions["TEST"] = Position(15, Decimal("160") / 15)
    loop.run_once(summary)
    stop, = loop._protection_orders()
    assert old.status is OrderStatus.CANCELED and stop.quantity == 15 and stop.stop_price == Decimal("9.60")
    broker.now += timedelta(seconds=1)
    broker.process_quote(Quote("TEST", Decimal("8"), Decimal("8"), Decimal("8"),
                               bid_volume=Decimal("3"), ask_volume=Decimal("10"), asof=broker.now))
    assert stop.filled_quantity == 3 and stop.status is OrderStatus.OPEN
    loop.run_once(summary)
    assert stop.status is OrderStatus.CANCELED
    assert summary.exits[-1].quantity == 12
    assert store.data["active"]["TEST"]["exit_quantity"] == 3
    assert not any(e.kind == "error" for e in summary.events)


def test_stop_fill_in_submission_response_is_managed_before_any_allocation(tmp_path, monkeypatch):
    from dataclasses import replace
    broker, store, loop = _native_position(tmp_path)
    submit = broker.submit_order

    def immediate_fill(*args, **kwargs):
        order = submit(*args, **kwargs)
        if order.order_type is OrderType.STOP:
            broker._apply_fill(replace(order, quantity=3), Decimal("8"))
            order.filled_quantity, order.fill_price = 3, Decimal("8")
        return order

    monkeypatch.setattr(broker, "submit_order", immediate_fill)
    summary = loop.run_once()
    assert not loop._protection_orders() and not summary.entries
    assert summary.exits[0].quantity == 7 and store.data["active"]["TEST"]["exit_quantity"] == 3


def test_stop_cancel_racing_fill_blocks_a_competing_peak_exit(tmp_path, monkeypatch):
    broker, store, loop = _native_position(tmp_path)
    summary = loop.run_once()
    stop, = loop._protection_orders()
    _requote(broker)

    def raced_cancel(order_id):
        broker._apply_fill(stop, Decimal("8"))
        stop.filled_quantity = 10
        return stop

    monkeypatch.setattr(broker, "cancel_order", raced_cancel)
    loop._request_signal_exit("TEST", broker.positions["TEST"], loop.exit_plans["TEST"], "peak_exit_order", "reversal", summary)
    assert not summary.exits and broker.positions["TEST"].quantity == 0
    loop.run_once(summary)
    assert not summary.exits and store.data["trades"][0]["exit_quantity"] == 10


@pytest.mark.parametrize("side, moved_price, expected_limit", [
    (OrderSide.BUY, "8", Decimal("7.84")),
    (OrderSide.SHORT, "12", Decimal("12.24")),
])
def test_native_stop_cancellation_refreshes_emergency_exit_price(tmp_path, monkeypatch, side, moved_price, expected_limit):
    broker, store, loop = _native_position(tmp_path, side)
    summary = loop.run_once()
    cancel = broker.cancel_order

    def cancel_after_price_move(order_id):
        order = cancel(order_id)
        broker.now += timedelta(seconds=1)
        price = Decimal(moved_price)
        broker.process_quote(Quote("TEST", price, price, price, bid_volume=Decimal("100"),
                                   ask_volume=Decimal("100"), asof=broker.now))
        return order

    monkeypatch.setattr(broker, "cancel_order", cancel_after_price_move)
    loop._request_signal_exit("TEST", broker.positions["TEST"], loop.exit_plans["TEST"], "stop_loss_order", "threshold crossed", summary)
    exit_order, = summary.exits
    # The exit is re-priced from the quote that exists after the stop is gone: 2% through the moved touch.
    assert exit_order.order_type is OrderType.LIMIT and exit_order.limit_price == expected_limit
    broker.now += timedelta(seconds=1)
    broker.process_quote(replace(broker.last_quotes["TEST"], asof=broker.now))
    loop.run_once(summary)
    assert broker.positions["TEST"].quantity == 0 and len(store.data["trades"]) == 1
    assert Decimal(store.data["trades"][0]["realized_pnl_usd"]) == -20  # filled at the refreshed price


def test_exit_cancellation_rechecks_session_before_dispatch(tmp_path, monkeypatch):
    broker, store, loop = _native_position(tmp_path)
    summary = loop.run_once()
    broker.now = broker.now.replace(hour=15, minute=59, second=59)
    broker.process_quote(Quote("TEST", Decimal("10"), Decimal("10"), Decimal("10"),
                               Decimal("100"), Decimal("100"), asof=broker.now))
    cancel = broker.cancel_order

    def cancel_at_close(order_id):
        order = cancel(order_id)
        broker.now += timedelta(seconds=1)
        broker.process_quote(Quote("TEST", Decimal("10"), Decimal("10"), Decimal("10"),
                                   Decimal("100"), Decimal("100"), asof=broker.now))
        return order

    monkeypatch.setattr(broker, "cancel_order", cancel_at_close)
    loop._request_signal_exit("TEST", broker.positions["TEST"], loop.exit_plans["TEST"], "stop_loss_order", "threshold crossed", summary)
    exit_order, = summary.exits
    assert exit_order.order_type is OrderType.LIMIT and exit_order.trading_session == "ALL"
    assert not any(e.kind == "exit_blocked" for e in summary.events)


def test_uncertain_stop_submission_blocks_duplicates_and_survives_reload(tmp_path, monkeypatch):
    broker, store, loop = _native_position(tmp_path)
    attempts = []

    def uncertain(*args, **kwargs):
        attempts.append(kwargs["client_order_id"])
        raise TimeoutError("unknown broker acceptance")

    monkeypatch.setattr(broker, "submit_order", uncertain)
    summary = loop.run_once()
    loop.run_once(summary)
    assert len(attempts) == 1
    restored = EquityPerformanceStore(store.path, "account")
    assert restored.recovery_ids == set(attempts)
    assert restored.data["submission_uncertain"]["client_order_id"] == attempts[0]
    assert any(e.kind == "order_submission_uncertain" for e in summary.events)


def test_native_stop_rejection_aborts_allocation_and_requests_exit(tmp_path):
    from dataclasses import replace
    broker, store, loop = _native_position(tmp_path)
    broker.stress = replace(broker.stress, reject_stops=True)
    summary = loop.run_once()
    assert not loop._protection_orders()
    assert loop.exit_plans["TEST"].liquidation_requested
    assert loop.exit_plans["TEST"].exit_trigger == "protection_failure_exit"
    assert len(summary.exits) == 1 and summary.exits[0].quantity == 10
    assert not store.data.get("submission_uncertain")
    assert any(e.kind == "protection_rejected" for e in summary.events)


@pytest.mark.parametrize("status", ["SUBMITTED", "PENDING", "FAILED"])
def test_restored_stop_requires_broker_ack_and_is_never_an_exit_watchdog_order(tmp_path, status):
    from god_help_tradebot.broker import WebullSandboxBroker
    from peak_scenarios import legacy_peak_config as regular_session_strategy
    paper, store, initial = _native_position(tmp_path)
    initial.run_once()
    stop, = initial._protection_orders()
    adapter = WebullSandboxBroker.__new__(WebullSandboxBroker)
    adapter._orders, adapter._next_order_id, adapter.session = {}, 1, None
    adapter.get_positions = paper.get_positions
    adapter.get_position = paper.get_position
    adapter.get_latest_quote = paper.get_latest_quote
    adapter.get_order_status = lambda client_id: {"status": status}
    adapter.submit_order = paper.submit_order
    restored = MonitorLoop(adapter, regular_session_strategy(BotConfig()), now_provider=lambda: paper.now,
                           performance_store=EquityPerformanceStore(store.path, "account"),
                           state_store=StateStore(tmp_path / "plans.json"))
    assert not restored._pending_exits
    restored_stop, = restored._protection_orders()
    assert restored_stop.client_order_id == stop.client_order_id and restored_stop.stop_price == stop.stop_price
    assert restored_stop.time_in_force == "GTC" and restored_stop.trading_session == "CORE"
    summary = restored.run_once()
    if status == "FAILED":
        assert restored.exit_plans["TEST"].liquidation_requested and len(summary.exits) == 1
    else:
        assert not summary.exits and not restored._pending_exits
        assert ("TEST" in restored._protected_symbols) is (status == "SUBMITTED")
        if status == "SUBMITTED":
            adapter.cancel_order = lambda order_id: None
            restored._request_signal_exit("TEST", paper.positions["TEST"], restored.exit_plans["TEST"],
                                          "peak_exit", "reversal", summary)
            assert not summary.exits and restored_stop.status is OrderStatus.OPEN
            assert any(e.kind == "cancel_pending" for e in summary.events)
    assert not any(e.kind == "error" for e in summary.events)


def test_closing_exit_without_quote_waits_for_a_price_and_keeps_the_stop(tmp_path):
    broker, store, loop = _native_position(tmp_path)
    loop.run_once()
    stop, = loop._protection_orders()
    broker.now = broker.now.replace(hour=15, minute=59)
    broker.last_quotes.clear()
    broker.quote_times.clear()
    summary = loop.run_once()
    loop.run_once(summary)
    # No price means no order: never a blind one, and the broker-held stop keeps protecting the position meanwhile.
    assert not summary.exits and stop.status is OrderStatus.OPEN
    assert [e.kind for e in summary.events].count("exit_quote_wait") >= 1
    assert not EquityPerformanceStore(store.path, "account").data["daily_reviews"]["peak_results"]
    assert not store.data["trades"]
    _requote(broker)
    loop.run_once(summary)
    flatten, = summary.exits
    assert (flatten.side, flatten.order_type, flatten.trading_session) == (OrderSide.SELL, OrderType.LIMIT, "CORE")
    assert flatten.limit_price == Decimal("9.80") and stop.status is OrderStatus.CANCELED
    assert [e.kind for e in summary.events].count("eod_flatten") == 1
    assert not store.data["trades"]  # nothing is booked until the exit actually fills


@pytest.mark.parametrize("confirmed_at", ["15:59:05", "15:59:40"])
@pytest.mark.parametrize("fallback", [False, True])
def test_close_exit_reconciles_ongoing_cancel_in_core_without_duplicate_sell(tmp_path, confirmed_at, fallback):
    from god_help_tradebot.broker import WebullSandboxBroker
    from peak_scenarios import legacy_peak_config as regular_session_strategy

    start = datetime(2026, 12, 4, 15, 59, tzinfo=EASTERN)
    paper, store, initial = _native_position(tmp_path, now=start - timedelta(minutes=1), fallback=fallback)
    initial.run_once()
    stop, = initial._protection_orders()
    paper.now = start
    _requote(paper)
    adapter = WebullSandboxBroker.__new__(WebullSandboxBroker)
    adapter._orders, adapter._next_order_id, adapter.session = {}, 1, None
    adapter.get_position = paper.get_position
    adapter.get_positions = paper.get_positions
    adapter.get_latest_quote = paper.get_latest_quote
    confirmed = datetime.fromisoformat("2026-12-04T" + confirmed_at).replace(tzinfo=EASTERN)
    cancels = []
    def cancel(order_id):
        cancels.append(order_id)
        raise RuntimeError("HTTP Status: 417, Code: OPENAPI_SIM_REJECTION, Message: Your order has an ongoing cancellation. Please try again later.")
    adapter.cancel_order = cancel
    def status(key):
        assert key == stop.client_order_id
        if paper.now < confirmed:
            return {"status": "SUBMITTED"}
        return {"status": "CANCELLED", "filled_quantity": 3, "filled_avg_price": "9"}
    adapter.get_order_status = status
    adapter.submit_order = paper.submit_order
    loop = MonitorLoop(adapter, regular_session_strategy(BotConfig()), now_provider=lambda: paper.now,
                       performance_store=EquityPerformanceStore(store.path, "account"), state_store=initial.state_store)
    summary = LoopSummary()
    loop._maybe_flatten(paper.positions, summary)
    loop._maybe_flatten(paper.positions, summary)
    assert not loop._exit_blocked and not summary.exits
    assert loop.state_store.load()["TEST"].exit_requested_at == start.isoformat()
    if confirmed_at.endswith("40"):
        adapter._orders.clear()
        loop = MonitorLoop(adapter, regular_session_strategy(BotConfig()), now_provider=lambda: paper.now,
                           performance_store=EquityPerformanceStore(store.path, "account"), state_store=initial.state_store)
    for clock in ("15:59:05", "15:59:30", "15:59:40"):
        paper.now = datetime.fromisoformat("2026-12-04T" + clock).replace(tzinfo=EASTERN)
        _requote(paper)
        if paper.now < confirmed:
            loop._maybe_flatten(paper.positions, summary)
            assert not summary.exits
        elif not summary.exits:
            paper.positions["TEST"].quantity = 7
            loop.run_once(summary)  # sync sees the three-share stop fill; only seven remain
    exit_order, = summary.exits
    assert (exit_order.side, exit_order.quantity, exit_order.trading_session) == (OrderSide.SELL, 7, "CORE")
    assert exit_order.order_type is OrderType.LIMIT
    assert len(cancels) == 1 and not any(e.kind in {"error", "exit_blocked"} for e in summary.events)
    if confirmed_at.endswith("40"):
        assert any(e.kind == "exit_delayed" and "pending 30s" in e.detail for e in summary.events)


@pytest.mark.parametrize("fallback", [False, True])
def test_regular_selection_skips_unexecutable_first_pick_then_addons_stay_on_selected_symbol(tmp_path, fallback):
    now = [datetime(2026, 12, 4, 11, 0, tzinfo=EASTERN)]
    rows = ([(s, 5, -1, 4, 6) for s in ("AAA", "BBB", "CCC")] if fallback else
            [(s, 5, 10, 4.5, 5.1) for s in ("AAA", "BBB", "CCC")])
    broker, loop = _regular_loop(tmp_path, now, rows, broker=PaperBroker(2_000_000), passed=not fallback)
    del broker.last_quotes["AAA"]
    summary = LoopSummary()
    for _ in range(4):
        loop.run_once(summary)
        if summary.entries:
            break
        now[0] += timedelta(seconds=5)
    first, = summary.entries
    assert first.symbol == "BBB" and first.quantity == 199999
    assert any(e.kind == "quote_rejected" and e.symbol == "AAA" for e in summary.events)
    broker.process_quote(broker.last_quotes.pop("BBB"))
    broker.last_quotes.pop("BBB")
    for _ in range(3):
        now[0] += timedelta(seconds=5)
        loop.run_once(summary)
    assert summary.entries == [first] and broker.positions["BBB"].quantity == first.quantity
    assert any(e.kind == "allocation_wait" and "quote_rejected" in e.detail
               and "starting buying power=$2000000.00" in e.detail and "priced fills=$999995.00" in e.detail
               and "unused starting budget=$1000005.00" in e.detail for e in summary.events)


@pytest.mark.parametrize("date_stamp, close_hour", [("2026-11-30", 16), ("2026-11-27", 13)])
def test_peak_review_uses_m1_pre_rth_and_excludes_close_minute_and_overnight(date_stamp, close_hour):
    from god_help_tradebot.orderflow import minute_extremes
    day = datetime.fromisoformat(date_stamp).replace(tzinfo=EASTERN)
    cutoff = day.replace(hour=close_hour) - timedelta(minutes=1)
    start = day.replace(hour=4)
    rows = [dict(time=stamp.isoformat(), high=high, low=low, volume=10) for stamp, high, low in [
        (start - timedelta(minutes=1), 99, 1), (start, 12, 8),
        (cutoff - timedelta(minutes=1), 15, 10), (cutoff, 77, 3), (day.replace(hour=23), 50, 2),
    ]]
    calls = []

    def bars(*args, **kwargs):
        calls.append((args, kwargs))
        visible = [row for row in rows if datetime.fromisoformat(row["time"]).timestamp() * 1000 <= kwargs["end_time"]]
        return SimpleNamespace(status_code=200, json=lambda: {"result": [{"symbol": "TEST", "result": visible}]})

    broker = SimpleNamespace(session=SimpleNamespace(data_client=SimpleNamespace(
        market_data=SimpleNamespace(get_batch_history_bar=bars))))
    assert full_day_extremes(broker, "TEST", day.date()) == (Decimal("15"), Decimal("8"))
    assert calls[0][0][2] == "M1"
    assert calls[0][1]["trading_sessions"] == ["PRE", "RTH"]
    assert calls[0][1]["end_time"] == int(cutoff.timestamp() * 1000) - 1
    observed = minute_extremes(broker, "TEST", day.date())
    assert observed.high_at == cutoff - timedelta(minutes=1) and observed.low_at == start


# --- Peak study logger: every daily trade is graded against the extreme reached after entry ---------------------

AFTER_CLOSE = datetime(2026, 11, 24, 16, 5, tzinfo=EASTERN)
EXTREME_AT = datetime(2026, 11, 24, 10, 30, tzinfo=EASTERN)


def _peak_trade(ledger, number, exit_price, *, fallback=False, short=False, exit_at=None, triggers=()):
    """Complete one daily trade entered at 100; `triggers` are (trigger, detail) pairs noted while it is open."""
    opened = _open() + timedelta(minutes=number)
    exit_at = exit_at or opened + timedelta(minutes=2)
    entry = PaperOrder(number * 2, "TEST", OrderSide.SHORT if short else OrderSide.BUY, 1, OrderType.MARKET,
                       status=OrderStatus.FILLED, fill_price=Decimal("100"))
    ledger.track_order(entry, "ENTRY", fallback=fallback)
    ledger.record_fill(entry, "ENTRY", opened)
    for trigger, detail in triggers:
        ledger.note_exit_trigger("TEST", trigger, detail)
    exit_order = PaperOrder(number * 2 + 1, "TEST", OrderSide.BUY if short else OrderSide.SELL, 1, OrderType.MARKET,
                            status=OrderStatus.FILLED, fill_price=Decimal(exit_price))
    ledger.record_fill(exit_order, "EXIT", exit_at)
    return ledger.finalize({}, exit_at, BotConfig(daily_peak_mode=True), 0.5)[0][0]


def _grade(ledger, trade, high="105.00", low="99.00", *, now=AFTER_CLOSE, range_fraction=0.0, extreme_at=EXTREME_AT):
    return ledger.grade_peak(trade, now, Decimal(high), Decimal(low), 0.5, range_fraction, extreme_at=extreme_at)


def _graded_batch(ledger, kinds, *, fallback=False):
    """Complete and grade one trade per letter: W sells at the high, e sells early (before it), l sells late (after it)."""
    reviews = []
    for kind in kinds:
        number = len(ledger.data["trades"]) + 1
        late = _open().replace(hour=15, minute=0, second=number)
        trade = _peak_trade(ledger, number, "105.00" if kind == "W" else "102.00", fallback=fallback,
                            exit_at=late if kind == "l" else None)
        reviews = _grade(ledger, trade)
    return reviews


def _peak_ledger(tmp_path):
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    ledger.start_daily_reviews(_open())
    return ledger


def test_peak_grade_is_a_win_only_when_the_exit_sits_near_the_post_entry_extreme(tmp_path):
    ledger = _peak_ledger(tmp_path)
    results = ledger.data["daily_reviews"]["peak_results"]
    at_high = _peak_trade(ledger, 1, "105.00")
    assert _grade(ledger, at_high, "105.30") == []
    grade = results[at_high["trade_id"]]
    assert (grade["strategy"], grade["win"], grade["on_time"], grade["timing"]) == ("main", True, True, "peak")
    assert (grade["distance_percent"], grade["allowed_percent"], grade["exit_trigger"]) == ("0.2849", "0.5000", "unknown")
    assert grade["extreme_at"] == EXTREME_AT.isoformat() and grade["graded_at"] == AFTER_CLOSE.isoformat()

    early = _peak_trade(ledger, 2, "102.00")  # sold at 09:33; the high came at 10:30, so price kept going
    _grade(ledger, early)
    assert (results[early["trade_id"]]["win"], results[early["trade_id"]]["timing"]) == (False, "early")
    assert results[early["trade_id"]]["distance_percent"] == "2.8571"

    late = _peak_trade(ledger, 3, "102.00", exit_at=_open().replace(hour=15))  # the high had passed hours before
    _grade(ledger, late)
    assert results[late["trade_id"]]["timing"] == "late"

    unknown = _peak_trade(ledger, 4, "102.00")
    _grade(ledger, unknown, extreme_at=None)
    assert results[unknown["trade_id"]]["timing"] == "unknown" and results[unknown["trade_id"]]["extreme_at"] is None


def test_peak_grade_mirrors_for_shorts_against_the_post_entry_low(tmp_path):
    ledger = _peak_ledger(tmp_path)
    results = ledger.data["daily_reviews"]["peak_results"]
    covered_low = _peak_trade(ledger, 1, "95.00", short=True)
    _grade(ledger, covered_low, "101.00", "94.80")
    assert (results[covered_low["trade_id"]]["win"], results[covered_low["trade_id"]]["distance_percent"]) == (True, "0.2110")
    covered_early = _peak_trade(ledger, 2, "99.00", short=True)
    _grade(ledger, covered_early, "101.00", "94.80")
    assert (results[covered_early["trade_id"]]["win"], results[covered_early["trade_id"]]["timing"]) == (False, "early")
    assert results[covered_early["trade_id"]]["distance_percent"] == "4.4304"


def test_the_peak_band_widens_with_the_post_entry_range(tmp_path):
    from god_help_tradebot.state import peak_allowed_percent

    assert peak_allowed_percent(Decimal("105"), Decimal("105"), Decimal("99"), 0.5, 0.0) == Decimal("0.5")
    assert float(peak_allowed_percent(Decimal("105"), Decimal("105"), Decimal("99"), 0.5, 0.2)) == pytest.approx(1.142857, rel=1e-5)
    ledger = _peak_ledger(tmp_path)
    results = ledger.data["daily_reviews"]["peak_results"]
    narrow, wide = _peak_trade(ledger, 1, "104.00"), _peak_trade(ledger, 2, "104.00")
    _grade(ledger, narrow)  # 0.95% from the high with a 0.5% band: a miss
    _grade(ledger, wide, range_fraction=0.2)  # 20% of the 6-point range is a 1.14% band: a win
    assert (results[narrow["trade_id"]]["win"], results[wide["trade_id"]]["win"]) == (False, True)


def test_peak_grading_waits_for_the_close_skips_unusable_data_and_never_grades_twice(tmp_path):
    ledger = _peak_ledger(tmp_path)
    results = ledger.data["daily_reviews"]["peak_results"]
    trade = _peak_trade(ledger, 1, "105.00")
    assert _grade(ledger, trade, now=_open().replace(hour=15)) == [] and not results  # before the closing bell
    for high, low in (("NaN", "99"), ("105", "-1"), ("98", "99"), ("0", "0")):
        assert _grade(ledger, trade, high, low) == [] and not results
    assert _grade(ledger, trade, "104.00", "99.00") == [] and not results  # on-time exit outside the bar range: no guess
    _grade(ledger, trade)
    first = dict(results[trade["trade_id"]])
    _grade(ledger, trade, "130.00", "90.00")
    assert results[trade["trade_id"]] == first and len(results) == 1


def test_a_closing_minute_exit_is_graded_without_the_on_time_range_check(tmp_path):
    ledger = _peak_ledger(tmp_path)
    results = ledger.data["daily_reviews"]["peak_results"]
    closing = _peak_trade(ledger, 1, "98.00", exit_at=_open().replace(hour=15, minute=59, second=30))
    _grade(ledger, closing)  # 98 is below the bar low of 99: only legitimate because the exit was not a peak call
    grade = results[closing["trade_id"]]
    assert (grade["win"], grade["on_time"], grade["timing"]) == (False, False, "late")


def test_trades_that_cannot_be_graded_against_their_own_session_count_as_misses(tmp_path):
    ledger = _peak_ledger(tmp_path)
    results = ledger.data["daily_reviews"]["peak_results"]
    carried = _peak_trade(ledger, 1, "105.00", exit_at=_open() + timedelta(days=1))
    _grade(ledger, carried, now=AFTER_CLOSE + timedelta(days=1))
    assert results[carried["trade_id"]]["reason"] == "closed_on_a_later_day" and results[carried["trade_id"]]["win"] is False
    assert carried["peak_window_missed"] is True and results[carried["trade_id"]]["timing"] == "unknown"

    entry = PaperOrder(50, "OPEN", OrderSide.BUY, 1, OrderType.MARKET, status=OrderStatus.FILLED, fill_price=Decimal("100"))
    ledger.track_order(entry, "ENTRY")
    ledger.record_fill(entry, "ENTRY", _open())
    still_open = ledger.data["active"]["OPEN"]
    assert ledger.record_missed_peak(still_open, _open().replace(hour=15), 0.5) == []  # the window is still open
    assert still_open["trade_id"] not in results
    ledger.record_missed_peak(still_open, AFTER_CLOSE, 0.5)
    assert results[still_open["trade_id"]]["reason"] == "unclosed_at_close" and still_open["peak_window_missed"] is True
    done = _peak_trade(ledger, 2, "105.00")
    ledger.record_missed_peak(done, AFTER_CLOSE, 0.5)  # a fully exited trade is not "unclosed"
    assert done["trade_id"] not in results


def _result(win, timing, distance="1.0"):
    return {"win": win, "timing": timing, "distance_percent": distance}


@pytest.mark.parametrize("results, step", [
    ([_result(False, "late")] * 2 + [_result(True, "peak")] * 3, 1),
    ([_result(False, "late")] * 3 + [_result(True, "peak")] * 2, 2),
    ([_result(False, "early")] * 2 + [_result(True, "peak")] * 3, -1),
    ([_result(False, "early")] * 3 + [_result(True, "peak")] * 2, -2),
    ([_result(False, "late", "3.0"), _result(False, "early", "1.0")] + [_result(True, "peak")] * 3, 1),
    ([_result(False, "late", "1.0"), _result(False, "early", "3.0")] + [_result(True, "peak")] * 3, -1),
    ([_result(False, "late", "2.0"), _result(False, "early", "2.0")] + [_result(True, "peak")] * 3, 0),
    ([_result(False, "unknown")] * 2 + [_result(True, "peak")] * 3, 0),
    ([_result(True, "peak")] * 5, 0),
])
def test_sensitivity_step_follows_the_misses_timing(results, step):
    from god_help_tradebot.state import _sensitivity_step

    assert _sensitivity_step(results) == step


def test_a_missed_peak_batch_moves_only_its_own_tiers_sensitivity_and_it_persists(tmp_path):
    ledger = _peak_ledger(tmp_path)
    daily = ledger.data["daily_reviews"]
    assert _graded_batch(ledger, "WWWl") == []  # four of five graded trades are not a batch yet
    review, = _graded_batch(ledger, "W")
    assert (review["wins"], review["trades"], review["target_wins"], review["through_trade"]) == (4, 5, 4, 5)
    assert (review["sensitivity_before"], review["sensitivity"], review["at_limit"]) == (0, 0, False)  # 4/5 meets the target
    assert review["misses"] == [{"symbol": "TEST", "direction": "long", "timing": "late", "distance_percent": "2.8571",
                                 "allowed_percent": "0.5000", "exit_trigger": "unknown", "reason": None}]
    late_batch, = _graded_batch(ledger, "WWlll")
    assert (late_batch["wins"], late_batch["late"], late_batch["early"]) == (2, 3, 0)
    assert (late_batch["sensitivity_before"], late_batch["sensitivity"]) == (0, 2)  # three late misses: exit earlier
    assert ledger.peak_sensitivity("main") == 2 and ledger.peak_sensitivity("fallback") == 0
    assert len(daily["main"]) == 2 and daily["fallback"] == []
    fallback_review, = _graded_batch(ledger, "WWWWe", fallback=True)
    assert fallback_review["strategy"] == "fallback" and fallback_review["wins"] == 4
    assert ledger.peak_sensitivity("fallback") == 0 and ledger.peak_sensitivity("main") == 2
    early_batch, = _graded_batch(ledger, "Weeee")
    assert (early_batch["sensitivity_before"], early_batch["sensitivity"]) == (2, 0)  # four early misses pull it back
    restored = EquityPerformanceStore(ledger.path, "account")
    assert restored.peak_sensitivity("main") == 0 and len(restored.data["daily_reviews"]["main"]) == 3


def test_peak_sensitivity_is_bounded_and_flags_a_batch_that_cannot_adjust_further(tmp_path):
    ledger = _peak_ledger(tmp_path)
    steps = [(_graded_batch(ledger, "WWlll")[0]["sensitivity"]) for _ in range(2)]
    assert steps == [2, 4]
    capped, = _graded_batch(ledger, "WWlll")
    assert (capped["sensitivity_before"], capped["sensitivity"], capped["at_limit"]) == (4, 4, True)
    assert ledger.peak_sensitivity("main") == 4


def test_peak_params_combine_the_configured_base_with_each_tiers_learned_sensitivity(tmp_path):
    config = BotConfig(daily_peak_mode=True, peak_exit_score=58.0, peak_min_run_percent=2.5, peak_confirm_polls=3,
                       peak_news_weight=0.5, peak_reversal_percent=1.5)
    ledger = _peak_ledger(tmp_path)
    _graded_batch(ledger, "WWlll")
    main, fallback = ledger.peak_params("main", config), ledger.peak_params("fallback", config)
    assert (main.exit_score, main.min_run_percent, main.confirm_polls, main.news_weight, main.reversal_percent) == (
        58.0, 2.5, 3, 0.5, 1.5)
    assert (main.sensitivity, fallback.sensitivity) == (2, 0)
    assert main.threshold() == 52.0 and fallback.threshold() == 58.0


def test_the_first_exit_trigger_wins_and_reaches_the_peak_result_and_review(tmp_path):
    ledger = _peak_ledger(tmp_path)
    ledger.note_exit_trigger("TEST", "peak_exit_order", "no trade is open")  # nothing to attach it to
    assert not ledger.data["active"]
    triggered = _peak_trade(ledger, 1, "102.00", triggers=[("peak_exit_order", "x" * 900), ("stop_loss_order", "later")])
    assert triggered["exit_trigger"] == "peak_exit_order" and len(triggered["exit_detail"]) == 600
    _grade(ledger, triggered)
    grade = ledger.data["daily_reviews"]["peak_results"][triggered["trade_id"]]
    assert grade["exit_trigger"] == "peak_exit_order" and grade["exit_detail"] == "x" * 600
    reviews = _graded_batch(ledger, "WWWW")
    assert reviews[0]["misses"][0]["exit_trigger"] == "peak_exit_order"


@pytest.mark.parametrize("corrupt", [
    lambda daily, trade_id: daily["peak_results"][trade_id].update(timing="sideways"),
    lambda daily, trade_id: daily["peak_results"][trade_id].update(win="yes"),
    lambda daily, trade_id: daily["peak_results"][trade_id].update(strategy="other"),
    lambda daily, trade_id: daily["peak_results"].update(ghost={"strategy": "main", "win": True}),
    lambda daily, trade_id: daily["main"][0].update(sensitivity=9),
    lambda daily, trade_id: daily["main"][0].update(sensitivity=1.5),
    lambda daily, trade_id: daily["main"][0].update(through_trade=7),
    lambda daily, trade_id: daily["main"].append(dict(daily["main"][0], through_trade=10)),
    lambda daily, trade_id: daily.update(peak_results=[]),
], ids=["timing", "win", "tier", "unknown-trade", "sensitivity-range", "sensitivity-type", "through-trade",
        "reviews-exceed-results", "results-not-a-mapping"])
def test_the_loader_refuses_a_corrupt_peak_study_and_accepts_an_intact_one(tmp_path, corrupt):
    import json

    ledger = _peak_ledger(tmp_path)
    _graded_batch(ledger, "WWWll")
    assert EquityPerformanceStore(ledger.path, "account").peak_sensitivity("main") == 1
    data = json.loads(ledger.path.read_text(encoding="utf-8"))
    daily = data["daily_reviews"]
    corrupt(daily, next(iter(daily["peak_results"])))
    ledger.path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(RuntimeError, match="unreadable"):
        EquityPerformanceStore(ledger.path, "account")


@pytest.mark.parametrize("old_epoch", ["regular-close-v2", "regular-trailing-v1", "regular-band-trailing-v2"])
def test_pre_band_ledger_preserves_reserve_but_resets_selection_and_win_reviews(tmp_path, old_epoch):
    from god_help_tradebot.config import STRATEGY_EPOCH

    ledger = _peak_ledger(tmp_path)
    # The deployed v2 ledger has none of the peak-study keys.
    ledger.data["daily_reviews"] = {"strategy": old_epoch, "started_at": _open().isoformat(),
                                    "trade_offset": 0, "carried_trade_ids": []}
    ledger.ensure_top_movers(_open())
    placement = {"status": "graded", "best_rank": 3, "best_list": "DAY_1", "on_list": True, "top3": True}
    for number, profit in enumerate((5, 5, -5, 5, -5), 1):
        ledger.record_top_mover(_close(ledger, number, profit), placement, _now())
    ledger.data["profit_reserve_usd"] = "12.50"
    old_reviews = list(ledger.data["reviews"])
    assert old_reviews and (ledger.data["adaptive"] or ledger.data["loss_adaptive"])
    assert ledger.data["top_movers"]["list"][0]["wins"] == 5
    ledger.save()

    ledger = EquityPerformanceStore(ledger.path, "account")  # the v2 shape still loads under the v3 validator
    movers = ledger.data["top_movers"]
    ledger.start_daily_reviews(_now() + timedelta(days=1))
    daily = ledger.data["daily_reviews"]
    assert daily["strategy"] == STRATEGY_EPOCH and daily["trade_offset"] == 5
    assert daily["main"] == [] and daily["fallback"] == [] and daily["peak_results"] == {}
    assert ledger.data["top_movers"] is None
    assert ledger.data["profit_reserve_usd"] == "12.50"
    assert ledger.data["reviews"] == [] and ledger.data["adaptive"] == {} and ledger.data["loss_adaptive"] == {}
    archive = ledger.data["review_archives"][-1]
    assert archive["reviews"] == old_reviews and archive["top_movers_retained"] is False and archive["top_movers"] == movers
    assert archive["daily_reviews"]["strategy"] == old_epoch
    archived = len(ledger.data["review_archives"])
    ledger.start_daily_reviews(_now() + timedelta(days=2))  # the same epoch again changes nothing
    assert len(ledger.data["review_archives"]) == archived
    reloaded = EquityPerformanceStore(ledger.path, "account")
    assert reloaded.data["daily_reviews"]["strategy"] == STRATEGY_EPOCH
    assert reloaded.ensure_top_movers(_now())["list"] == [] and reloaded.data["profit_reserve_usd"] == "12.50"
    assert reloaded.peak_sensitivity("main") == 0 and reloaded.peak_sensitivity("fallback") == 0


# --- Live minute bars for the peak detector ----------------------------------------------------------------------

def _minute_broker(payload=None, *, status=200, error=None):
    calls = []

    def bars(*args, **kwargs):
        calls.append((args, kwargs))
        if error is not None:
            raise error
        return SimpleNamespace(status_code=status, json=lambda: payload)

    broker = SimpleNamespace(session=SimpleNamespace(data_client=SimpleNamespace(
        market_data=SimpleNamespace(get_batch_history_bar=bars))))
    return broker, calls


def _minute_row(stamp, close="10.00", *, high=None, low=None, open_=None, volume=1000):
    value = float(close)
    return dict(time=stamp.isoformat(), open=open_ if open_ is not None else value,
                high=high if high is not None else round(value + 0.05, 4), low=low if low is not None else round(value - 0.05, 4),
                close=value if close != "nan" else close, volume=volume)


def test_recent_minute_bars_return_only_completed_valid_minutes_oldest_first():
    from god_help_tradebot.orderflow import RECENT_BAR_COUNT, recent_minute_bars
    from god_help_tradebot.peak import PeakBar

    day = datetime(2026, 11, 24, tzinfo=EASTERN)
    now = day.replace(hour=10, minute=0, second=30)

    def at(hour, minute):
        return day.replace(hour=hour, minute=minute)

    duplicate = _minute_row(at(9, 31), "10.20")
    rows = [
        _minute_row(at(10, 0), "11.00"),  # still forming: never reaches the detector
        _minute_row(at(9, 59), "10.50"),
        _minute_row(at(3, 59), "9.00"),  # before the 04:00 period start
        _minute_row(at(4, 0), "9.80"),  # pre-market warm-up is kept
        _minute_row(at(9, 31), "10.10"), duplicate,  # one bar survives per minute
        _minute_row(at(9, 32), "10.30", volume=0),  # no trades
        _minute_row(at(9, 33), "10.30", high=10.20),  # close above the high
        _minute_row(at(9, 34), "nan"),
        _minute_row(at(9, 35), "-1", high=1, low=-2),
        _minute_row(at(9, 36), "10.30", low=10.40),  # low above the high-low envelope of open/close
        _minute_row(at(9, 37), "10.40"),
    ]
    broker, calls = _minute_broker({"result": [{"symbol": "test", "result": rows}]})
    bars = recent_minute_bars(broker, "TEST", now)
    assert [bar.minute for bar in bars] == [int(at(*hm).timestamp() // 60) for hm in ((4, 0), (9, 31), (9, 37), (9, 59))]
    assert bars[1].close in (10.1, 10.2) and bars[1].volume == 1000
    assert bars[0] == PeakBar(bars[0].minute, 9.8, 9.85, 9.75, 9.8, 1000)
    assert all(isinstance(bar, PeakBar) for bar in bars)
    args, kwargs = calls[0]
    assert args[0] == ["TEST"] and args[2] == "M1" and len(calls) == 1
    assert (kwargs["count"], kwargs["trading_sessions"], kwargs["real_time_required"]) == (RECENT_BAR_COUNT, ["PRE", "RTH"], True)
    assert kwargs["end_time"] == int(now.replace(second=0).timestamp() * 1000) - 1


def _one_minute_payload(**extra):
    row = _minute_row(datetime(2026, 11, 24, 9, 59, tzinfo=EASTERN))
    return {**extra, "result": [{"symbol": "TEST", "result": [row]}]}


@pytest.mark.parametrize("kwargs, expected", [
    (dict(payload=_one_minute_payload(), status=500), None),
    (dict(payload=_one_minute_payload(partial=True)), None),
    (dict(payload=_one_minute_payload(complete=False)), None),
    (dict(payload={"result": [{"symbol": "OTHER", "result": [_minute_row(datetime(2026, 11, 24, 9, 59, tzinfo=EASTERN))]}]}), None),
    (dict(payload=None, error=ValueError("boom")), None),
    (dict(payload=None), []),
], ids=["http-error", "partial", "incomplete", "wrong-symbol", "client-error", "empty-payload"])
def test_recent_minute_bars_refuse_to_guess_from_an_unusable_response(kwargs, expected):
    from god_help_tradebot.orderflow import recent_minute_bars

    broker, _ = _minute_broker(**kwargs)
    assert recent_minute_bars(broker, "TEST", datetime(2026, 11, 24, 10, 0, 30, tzinfo=EASTERN)) == expected
    healthy, _ = _minute_broker(_one_minute_payload())
    assert len(recent_minute_bars(healthy, "TEST", datetime(2026, 11, 24, 10, 0, 30, tzinfo=EASTERN))) == 1


def test_recent_minute_bars_skip_closed_days_and_surface_rate_limits():
    from god_help_tradebot.orderflow import recent_minute_bars

    broker, calls = _minute_broker({"result": []})
    assert recent_minute_bars(broker, "TEST", datetime(2026, 11, 28, 10, 0, tzinfo=EASTERN)) is None  # a Saturday
    assert not calls
    limited, _ = _minute_broker(status=429)
    with pytest.raises(RuntimeError, match="429"):
        recent_minute_bars(limited, "TEST", datetime(2026, 11, 24, 10, 0, tzinfo=EASTERN))
    failing, _ = _minute_broker(error=RuntimeError("HTTP Status: 429; too many requests"))
    with pytest.raises(RuntimeError, match="429"):
        recent_minute_bars(failing, "TEST", datetime(2026, 11, 24, 10, 0, tzinfo=EASTERN))


# --- Live peak exit: the monitor reads price, volume, order book and news together and exits with a LIMIT ---------

PEAK_POLL_AT = datetime(2026, 11, 24, 10, 30, 30, tzinfo=EASTERN)


class _NewsStub:
    def __init__(self, result=None, error=None):
        self.result, self.error, self.calls = result, error, []

    def signal(self, symbol, direction, *, sector=None):
        self.calls.append((symbol, direction, sector))
        if self.error is not None:
            raise self.error
        return self.result


class _PeakRun:
    """A native position polled every five seconds from 10:30:30 ET against a synthetic one-minute-bar feed.

    The scenario's last bar is the minute before the first poll and its entry bar is the minute after the entry
    fill. Like the real feed, it only returns bars that had completed before the poll.
    """

    def __init__(self, tmp_path, build, *, side=OrderSide.BUY, fallback=False, news=None, ask_size=400):
        scenario = build() if side is OrderSide.BUY else [mirror(bar) for bar in build()]
        first = int(PEAK_POLL_AT.timestamp() // 60) - len(scenario)
        self.bars = [replace(bar, minute=first + offset) for offset, bar in enumerate(scenario)]
        entry_at = datetime.fromtimestamp((self.bars[ENTRY_INDEX].minute - 1) * 60 + 5, EASTERN)
        self.broker, self.store, self.loop = _native_position(tmp_path, side, now=entry_at, fallback=fallback)
        self.loop.peak_news = news
        self.broker.recent_minute_bars = self.feed
        self.feed_calls, self.ask_size, self.summary = [], ask_size, None
        self.clock = PEAK_POLL_AT - timedelta(seconds=5)

    def feed(self, symbol, at):
        self.feed_calls.append(at)
        return [bar for bar in self.bars if bar.minute < int(at.timestamp() // 60)]

    def poll(self, price=None, *, seconds=5):
        self.clock += timedelta(seconds=seconds)
        self.broker.now = self.clock
        value = Decimal(str(round(self.bars[-1].close if price is None else price, 2)))
        self.broker.process_quote(Quote("TEST", value, value + Decimal("0.01"), value, Decimal("100"),
                                        Decimal(self.ask_size), asof=self.clock))
        self.summary = self.loop.run_once(self.summary) if self.summary is not None else self.loop.run_once()
        return self.summary

    @property
    def tracker(self):
        return self.loop._peak_trackers.get("TEST")

    def events(self, kind):
        return [event for event in self.summary.events if event.kind == kind]

    def resting(self):
        return [order for order in self.broker.orders.values()
                if order.order_type is OrderType.LIMIT and order.status is OrderStatus.OPEN]


class _LimitRejector:
    """Rejects every LIMIT order with a definite HTTP 417 while `active`; stops and everything else go through."""

    def __init__(self, broker):
        self.active, self.limits, self._submit = True, [], broker.submit_order
        broker.submit_order = self

    def __call__(self, symbol, side, quantity, order_type, **kwargs):
        if order_type is OrderType.LIMIT:
            self.limits.append(kwargs["limit_price"])
            if self.active:
                raise RuntimeError("HTTP Status: 417, Code: OPENAPI_SIM_REJECTION, Message: price band")
        return self._submit(symbol, side, quantity, order_type, **kwargs)

@pytest.mark.parametrize("side, limit", [(OrderSide.BUY, "10.54"), (OrderSide.SHORT, "9.46")], ids=["long", "short"])
def test_a_confirmed_peak_exits_with_a_limit_order_priced_through_the_touch(tmp_path, side, limit):
    run = _PeakRun(tmp_path, lambda: rollover(fading_top(), count=1), side=side)
    run.poll()
    stop, = run.loop._protection_orders("TEST")
    assert run.tracker.consecutive == 1 and not run.summary.exits  # one reading is a warning, not an exit
    run.poll()
    exit_order, = run.summary.exits
    assert exit_order.side is (OrderSide.SELL if side is OrderSide.BUY else OrderSide.BUY) and exit_order.quantity == 10
    assert (exit_order.order_type, exit_order.trading_session) == (OrderType.LIMIT, "CORE")
    assert exit_order.limit_price == Decimal(limit)  # 1% through the bid (sell) or the ask (cover)
    assert stop.status is OrderStatus.CANCELED and run.loop.exit_plans["TEST"].liquidation_requested
    trigger, = run.events("exit_triggered")
    assert trigger.detail.startswith("peak_exit_order: score=")
    active = run.store.data["active"]["TEST"]
    assert active["exit_trigger"] == "peak_exit_order" and active["exit_detail"] == trigger.detail.split(": ", 1)[1][:600]
    assert "rules=peak-families-v2" in trigger.detail
    run.poll()  # the marketable limit fills against the book
    closed, = run.store.data["trades"]
    assert closed["exit_trigger"] == "peak_exit_order" and closed["exit_detail"].startswith("score=")
    assert not run.store.data["active"] and run.tracker is None
    assert [e.detail.endswith("[win]") for e in run.events("exit_filled")] == [True]
    assert not run.events("error")


@pytest.mark.parametrize("side", [OrderSide.BUY, OrderSide.SHORT], ids=["long", "short"])
@pytest.mark.parametrize("build, fading", [(momentum, False), (fading_top, True)], ids=["healthy-momentum", "fading-volume"])
def test_the_monitor_holds_a_healthy_run_and_only_warns_when_volume_fades(tmp_path, side, build, fading):
    run = _PeakRun(tmp_path, build, side=side)
    for _ in range(6):
        run.poll()
    assert not run.summary.exits and not run.events("exit_triggered") and not run.events("error")
    assert run.tracker.consecutive == 0
    watch, = run.events("peak_watch")  # logged at most once a minute per symbol
    assert ("volume fading at the highs" in watch.detail) is fading
    assert len(run.loop._protection_orders("TEST")) == 1  # the broker-held stop never moved


def test_the_order_book_completes_a_near_miss_and_a_balanced_book_does_not(tmp_path):
    def near_miss():
        return rollover(fading_top(), count=2)

    (tmp_path / "balanced").mkdir()
    balanced = _PeakRun(tmp_path / "balanced", near_miss, ask_size=100)
    balanced.loop.config = balanced.loop._base_config = replace(balanced.loop.config, peak_exit_score=65)
    for _ in range(8):
        balanced.poll()
    assert not balanced.summary.exits and balanced.tracker.consecutive == 0
    (tmp_path / "heavy").mkdir()
    heavy = _PeakRun(tmp_path / "heavy", near_miss, ask_size=400)
    heavy.loop.config = heavy.loop._base_config = replace(heavy.loop.config, peak_exit_score=65)
    for _ in range(3):
        heavy.poll()
    assert not heavy.summary.exits  # the book needs three samples before it votes
    heavy.poll()
    trigger, = heavy.events("exit_triggered")
    assert "offers outweigh bids" in trigger.detail and heavy.summary.exits[0].order_type is OrderType.LIMIT


@pytest.mark.parametrize("side, direction", [(OrderSide.BUY, "long"), (OrderSide.SHORT, "short")], ids=["long", "short"])
def test_adverse_news_completes_a_near_miss_but_never_starts_an_exit(tmp_path, side, direction):
    adverse = NewsSignal(pressure=1.0, freshness=1.0, reasons=("dilution headline",))
    service = _NewsStub(adverse)
    (tmp_path / "near").mkdir()
    near = _PeakRun(tmp_path / "near", lambda: rollover(fading_top(), count=2), side=side, ask_size=100, news=service)
    near.poll()
    assert not near.summary.exits  # one confirmation is not enough
    near.poll()
    trigger, = near.events("exit_triggered")
    assert "news: dilution headline" in trigger.detail and "news=+12.0" in trigger.detail
    assert {call[:2] for call in service.calls} == {("TEST", direction)}
    (tmp_path / "healthy").mkdir()
    healthy = _PeakRun(tmp_path / "healthy", momentum, side=side, news=_NewsStub(adverse))
    for _ in range(8):
        healthy.poll()
    assert not healthy.summary.exits and healthy.tracker.consecutive == 0  # news alone cannot start an exit


@pytest.mark.parametrize("service", [None, _NewsStub(error=RuntimeError("feed down")), _NewsStub("not a signal")],
                         ids=["no-service", "raising-service", "malformed-signal"])
def test_peak_news_is_neutral_when_the_service_is_missing_failing_or_malformed(tmp_path, service):
    broker, store, loop = _native_position(tmp_path)
    loop.peak_news = service
    assert loop._peak_news_signal("TEST", "long") == NewsSignal()


def test_peak_news_passes_the_services_signal_through(tmp_path):
    broker, store, loop = _native_position(tmp_path)
    signal = NewsSignal(pressure=0.5, freshness=0.8, reasons=("hawkish Fed",))
    loop.peak_news = service = _NewsStub(signal)
    assert loop._peak_news_signal("TEST", "short") is signal and service.calls == [("TEST", "short", None)]


def test_a_missing_minute_feed_means_no_peak_call_and_never_a_skipped_exit(tmp_path):
    run = _PeakRun(tmp_path, lambda: rollover(fading_top(), count=1))
    run.broker.recent_minute_bars = lambda symbol, at: []
    for _ in range(6):
        run.poll()
    watch, = run.events("peak_watch")
    assert " bars=0 " in watch.detail and not run.summary.exits and not run.events("error")
    assert run.tracker.consecutive == 0 and len(run.loop._protection_orders("TEST")) == 1
    run.broker.now = run.broker.now.replace(hour=15, minute=59, second=10)
    run.clock = run.broker.now - timedelta(seconds=5)
    run.poll(price=run.bars[-1].close)
    assert run.events("eod_flatten")  # the closing-minute exit is still there as the backstop


def test_a_failing_or_rate_limited_feed_is_retried_once_a_minute_without_an_error_event(tmp_path):
    run = _PeakRun(tmp_path, lambda: fading_top())
    calls = []

    def limited(symbol, at):
        calls.append(at)
        raise RuntimeError("HTTP Status: 429; too many requests")

    run.broker.recent_minute_bars = limited
    for _ in range(6):  # thirty seconds
        run.poll()
    assert len(calls) == 1 and not run.events("error") and not run.summary.exits
    run.poll(seconds=40)  # the minute of backoff is over
    assert len(calls) == 2 and not run.events("error")


def test_peak_bars_are_cached_for_twenty_seconds_and_a_failed_refresh_reuses_the_last_good_bars(tmp_path):
    run = _PeakRun(tmp_path, lambda: fading_top())
    for _ in range(5):  # polls at +0, +5, +10, +15 and +20 seconds
        run.poll()
    assert len(run.feed_calls) == 2
    good = run.loop._peak_bars["TEST"][1]
    assert len(good) == len(run.bars)
    attempts = []

    def failing(symbol, at):
        attempts.append(at)
        raise RuntimeError("timeout")

    run.broker.recent_minute_bars = failing
    run.poll(seconds=20)
    run.poll()
    assert len(attempts) == 1  # one failed refresh, then the minute of backoff
    assert run.loop._peak_bars["TEST"][1] is good and run.tracker.reading is not None
    assert not run.events("error")


# --- A rejected exit never leaves the position bare, and a refused price is retried --------------------------------

@pytest.mark.parametrize("side, limit", [(OrderSide.BUY, 10.54), (OrderSide.SHORT, 9.46)], ids=["long", "short"])
def test_a_rejected_peak_exit_restores_the_broker_stop_and_is_retried_after_the_cool_down(tmp_path, side, limit):
    run = _PeakRun(tmp_path, lambda: rollover(fading_top(), count=1), side=side)
    rejector = _LimitRejector(run.broker)
    run.poll()
    first, = run.loop._protection_orders("TEST")
    run.poll()  # the peak is confirmed; the stop is cancelled for the exit and the broker refuses the limit
    blocked, = run.events("exit_blocked")
    assert first.status is OrderStatus.CANCELED and rejector.limits == [limit] and not run.summary.exits
    assert "rejected flatten" in blocked.detail and blocked.detail.endswith("will retry in 120s")
    assert run.loop._exit_blocked == {"TEST": "CORE"} and not run.loop._protection_orders("TEST")
    run.poll()  # the next cycle puts the broker-held stop back
    restored, = run.loop._protection_orders("TEST")
    assert restored is not first and (restored.order_type, restored.stop_price) == (OrderType.STOP, first.stop_price)
    run.poll(seconds=60)  # still cooling down: no second attempt, and the stop keeps guarding
    assert rejector.limits == [limit] and restored.status is OrderStatus.OPEN
    rejector.active = False
    run.poll(seconds=60)  # 125 s after the rejection the exit is retried
    retried, = run.summary.exits
    assert rejector.limits == [limit, limit] and (retried.order_type, retried.limit_price) == (OrderType.LIMIT, Decimal(str(limit)))
    assert restored.status is OrderStatus.CANCELED and "TEST" not in run.loop._exit_blocked
    assert not run.loop._protection_orders("TEST") and "TEST" in run.loop._pending_exits
    run.poll()
    closed, = run.store.data["trades"]
    assert closed["exit_trigger"] == "peak_exit_order" and not run.store.data["active"]
    assert not run.events("error")


def test_a_rejected_reprice_restores_the_stop_and_the_closing_exit_is_not_held_hostage(tmp_path):
    run = _PeakRun(tmp_path, lambda: rollover(fading_top(), count=1))
    run.poll()
    run.poll()
    working, = run.resting()
    rejector = _LimitRejector(run.broker)
    run.poll(10.30)
    run.poll(10.30)  # unfilled for two polls: the watchdog cancels it and the re-priced limit is refused
    blocked, = run.events("exit_chase_blocked")
    assert working.status is OrderStatus.CANCELED and rejector.limits == [10.09] and not run.resting()
    assert blocked.detail.endswith("will retry in 120s") and "TEST" not in run.loop._pending_exits
    run.poll(10.30)
    stop, = run.loop._protection_orders("TEST")
    assert stop.order_type is OrderType.STOP and stop.stop_price == Decimal("9.00")
    rejector.active = False
    run.clock = run.clock.replace(hour=15, minute=59, second=10)  # the closing minute, long after the cool-down
    run.poll(10.00, seconds=0)
    closing, = run.resting()
    assert closing.limit_price == Decimal("9.80") and stop.status is OrderStatus.CANCELED  # forced: 2% through the bid
    assert not run.events("error")


class _BookLoss:
    """Makes the live order-book quote unavailable on demand, like a stale, crossed or rate-limited depth request."""

    def __init__(self, broker):
        self.lost, self._quote = False, broker.get_latest_quote
        broker.get_latest_quote = self

    def __call__(self, symbol):
        return None if self.lost else self._quote(symbol)


@pytest.mark.parametrize("side, limit", [(OrderSide.BUY, "10.54"), (OrderSide.SHORT, "9.46")], ids=["long", "short"])
def test_losing_the_book_after_the_stop_is_cancelled_still_sends_the_exit_at_the_earlier_price(tmp_path, side, limit):
    run = _PeakRun(tmp_path, lambda: rollover(fading_top(), count=1), side=side)
    book = _BookLoss(run.broker)
    cancel = run.broker.cancel_order

    def cancel_then_lose_the_book(order_id):
        order = cancel(order_id)
        book.lost = True  # the quote read that follows the stop's cancellation comes back empty
        return order

    run.broker.cancel_order = cancel_then_lose_the_book
    run.poll()
    first, = run.loop._protection_orders("TEST")
    run.poll()  # the peak is confirmed
    exit_order, = run.summary.exits
    assert first.status is OrderStatus.CANCELED
    assert (exit_order.order_type, exit_order.limit_price) == (OrderType.LIMIT, Decimal(limit))
    reused, = run.events("exit_quote_reused")
    assert limit in reused.detail and not run.events("exit_quote_wait") and not run.events("error")
    book.lost = False
    run.poll()
    closed, = run.store.data["trades"]
    assert closed["exit_trigger"] == "peak_exit_order" and not run.store.data["active"]


def test_a_chase_keeps_the_working_exit_until_a_replacement_can_be_priced(tmp_path):
    run = _PeakRun(tmp_path, lambda: rollover(fading_top(), count=1))
    book = _BookLoss(run.broker)
    run.poll()
    run.poll()
    working, = run.resting()
    run.poll(10.30)
    book.lost = True
    run.poll(10.30)  # unfilled for two polls, but there is no price to replace it with
    wait, = run.events("exit_quote_wait")
    assert working.status is OrderStatus.OPEN and run.resting() == [working] and not run.events("error")
    book.lost = False
    run.poll(10.30)
    replaced, = run.resting()
    assert working.status is OrderStatus.CANCELED and replaced.limit_price == Decimal("10.09")


def test_a_rejected_reprice_after_a_partial_fill_restores_the_stop_on_the_remaining_shares(tmp_path):
    run = _PeakRun(tmp_path, lambda: rollover(fading_top(), count=1))
    run.poll()
    run.poll()
    working, = run.resting()
    run.broker.positions["TEST"] = Position(7, Decimal("10"))  # three shares fill before the market runs away
    working.filled_quantity, working.fill_price = 3, Decimal("10.45")
    rejector = _LimitRejector(run.broker)
    run.poll(10.30)
    run.poll(10.30)  # the watchdog cancels the rest and the re-priced limit is refused
    blocked, = run.events("exit_chase_blocked")
    assert run.store.data["active"]["TEST"]["exit_quantity"] == 3 and blocked.detail.endswith("will retry in 120s")
    run.poll(10.30)
    stop, = run.loop._protection_orders("TEST")
    assert (stop.order_type, stop.quantity, stop.stop_price) == (OrderType.STOP, 7, Decimal("9.00"))
    rejector.active = False
    run.poll(10.30, seconds=125)  # the cool-down is over: the remainder is sold and the stop steps aside
    retried = run.summary.exits[-1]
    assert (retried.order_type, retried.quantity) == (OrderType.LIMIT, 7) and stop.status is OrderStatus.CANCELED
    assert not run.events("error")


@pytest.mark.parametrize("side, first, path", [
    (OrderSide.BUY, "10.54", [(10.30, "10.09"), (9.80, "9.40"), (9.00, "8.28"), (8.00, "7.36")]),
    (OrderSide.SHORT, "9.46", [(9.60, "9.81"), (10.00, "10.42"), (10.60, "11.46"), (11.60, "12.54")]),
], ids=["long", "short"])
def test_an_unfilled_peak_exit_is_repriced_through_a_widening_collar_until_it_fills(tmp_path, side, first, path):
    run = _PeakRun(tmp_path, lambda: rollover(fading_top(), count=1), side=side)
    run.poll()
    run.poll()
    order, = run.resting()
    assert order.limit_price == Decimal(first)
    for price, limit in path:
        run.poll(price)  # the market runs away from the resting limit
        assert run.resting() == [order]  # one poll of patience
        run.poll(price)
        replaced, = run.resting()
        assert order.status is OrderStatus.CANCELED and replaced is not order
        assert replaced.limit_price == Decimal(limit)
        order = replaced
    assert [e.detail.rsplit("(", 1)[1] for e in run.events("exit_chase")] == [f"attempt {n})" for n in range(1, 5)]
    run.poll(path[-1][0])  # the limit sits through the touch, so it fills at the touch
    assert not run.resting() and not run.store.data["active"]
    fill, = run.events("exit_filled")
    assert fill.detail.endswith("[loss]") and not run.events("error")


# --- Exit pricing and the forced-exit rule --------------------------------------------------------------------------

@pytest.mark.parametrize("forced, side, expected", [
    (False, OrderSide.SELL, ["9.90", "9.80", "9.60", "9.20"]),
    (False, OrderSide.BUY, ["10.10", "10.20", "10.40", "10.80"]),
    (True, OrderSide.SELL, ["9.80", "9.60", "9.20", "9.20"]),
    (True, OrderSide.BUY, ["10.20", "10.40", "10.80", "10.80"]),
], ids=["sell", "cover", "forced-sell", "forced-cover"])
def test_exit_limits_sit_through_the_touch_and_widen_per_attempt_up_to_the_cap(tmp_path, forced, side, expected):
    _, _, loop = _native_position(tmp_path)  # the market is 10.00 on both sides
    terms = [loop._exit_terms("TEST", side, "CORE", forced=forced, attempt=attempt) for attempt in range(4)]
    assert terms == [(OrderType.LIMIT, float(price)) for price in expected]


def test_an_exit_is_never_priced_without_a_current_quote_or_a_tradable_session(tmp_path):
    from god_help_tradebot.monitor import _ExitPricingUnavailable

    broker, _, loop = _native_position(tmp_path)
    with pytest.raises(ValueError, match="no supported outside-hours session") as closed:
        loop._exit_terms("TEST", OrderSide.SELL, "CLOSED")
    assert not isinstance(closed.value, _ExitPricingUnavailable)
    broker.get_latest_quote = lambda symbol: Quote("OTHER", Decimal("10"), Decimal("10"), Decimal("10"))
    with pytest.raises(_ExitPricingUnavailable, match="current quote"):
        loop._exit_terms("TEST", OrderSide.SELL, "CORE")
    broker.get_latest_quote = lambda symbol: Quote("TEST", Decimal("0"), Decimal("0"), Decimal("0"))
    with pytest.raises(_ExitPricingUnavailable, match="positive bid/ask or last"):
        loop._exit_terms("TEST", OrderSide.BUY, "CORE")
    del broker.get_latest_quote  # back to the replay broker's own quote book
    assert loop._exit_terms("TEST", OrderSide.SELL, "CORE") == (OrderType.LIMIT, 9.9)
    broker.now += timedelta(seconds=31)  # the replay broker treats a quote older than 30 seconds as missing
    with pytest.raises(_ExitPricingUnavailable, match="current quote"):
        loop._exit_terms("TEST", OrderSide.SELL, "CORE")


def test_the_forced_collar_covers_stops_failed_protection_the_closing_minute_and_overdue_positions(tmp_path):
    broker, _, loop = _native_position(tmp_path)
    loop.run_once()
    plan = loop.exit_plans["TEST"]
    triggers = {"stop_loss_order": True, "protection_failure_exit": True, "broker_stop_exit": True,
                "peak_exit_order": False, None: False}
    for trigger, forced in triggers.items():
        assert loop._exit_is_forced("TEST", replace(plan, exit_trigger=trigger)) is forced, trigger
    assert loop._exit_is_forced("TEST", None) is False
    loop.exit_plans["TEST"] = replace(plan, opened_day="2026-11-23")  # carried over from an earlier day
    assert loop._exit_is_forced("TEST", plan) is True
    loop.exit_plans["TEST"] = plan
    broker.now = broker.now.replace(hour=15, minute=58, second=59)
    assert loop._exit_is_forced("TEST", plan) is False
    broker.now = broker.now.replace(hour=15, minute=59, second=0)  # the closing minute forces every exit
    assert loop._exit_is_forced("TEST", replace(plan, exit_trigger="peak_exit_order")) is True


def test_every_poll_runs_the_peak_review_in_peak_mode(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(MonitorLoop, "_review_peaks", lambda self, summary: seen.append(summary))
    _, _, loop = _native_position(tmp_path)
    summary = loop.run_once()
    assert len(seen) == 1 and seen[0] is summary


# --- The after-close peak review: each trade is graded against the one-minute bars that followed its entry ---------

def _extremes_payload(high=105.0, low=99.0):
    rows = [
        _minute_row(EXTREME_AT.replace(hour=9, minute=30), "100.00"),  # covers every entry minute
        _minute_row(EXTREME_AT, "104.00", high=high, low=103.5),
        _minute_row(EXTREME_AT.replace(hour=11, minute=0), "100.50", high=101.0, low=low),
    ]
    return {"result": [{"symbol": "TEST", "result": rows}]}


def _review_loop(tmp_path, payload=None, *, status=200, error=None, now=AFTER_CLOSE):
    from god_help_tradebot.broker import WebullSandboxBroker
    from peak_scenarios import legacy_peak_config as regular_session_strategy

    feed, calls = _minute_broker(payload, status=status, error=error)
    adapter = WebullSandboxBroker.__new__(WebullSandboxBroker)
    adapter._orders, adapter._next_order_id, adapter.session = {}, 1, feed.session
    ledger = _peak_ledger(tmp_path)
    loop = MonitorLoop(adapter, regular_session_strategy(BotConfig()), now_provider=lambda: now,
                       performance_store=ledger, state_store=StateStore(tmp_path / "plans.json"))
    return loop, ledger, calls


def _review(loop):
    summary = LoopSummary()
    loop._review_peaks(summary)
    return summary


def test_the_after_close_review_grades_a_trade_against_the_post_entry_bars_and_logs_it(tmp_path):
    loop, ledger, calls = _review_loop(tmp_path, _extremes_payload())
    trade = _peak_trade(ledger, 1, "102.00", triggers=[("peak_exit_order", "score=70.0/62.0 breadth=4")])
    summary = _review(loop)
    assert [event.kind for event in summary.events] == ["peak_bar_extremes", "main_peak_result"]
    extremes, result = summary.events
    assert extremes.detail == ("M1 high=105.0 at 2026-11-24T10:30:00-05:00; low=99.0 at 2026-11-24T11:00:00-05:00; "
                               "trade bars, not executable quotes")
    assert result.detail == ("peak=miss; timing=early; trigger=peak_exit_order; on_time=True; distance=2.8571%; "
                             "band=1.1429%; high=105.0; low=99.0")
    stored = ledger.data["daily_reviews"]["peak_results"][trade["trade_id"]]
    assert (stored["win"], stored["timing"], stored["high"], stored["high_at"]) == (False, "early", "105.0", EXTREME_AT.isoformat())
    assert len(calls) == 1 and calls[0][1]["end_time"] == int(datetime(2026, 11, 24, 15, 59, tzinfo=EASTERN).timestamp() * 1000) - 1
    assert not _review(loop).events and len(calls) == 1  # graded once; nothing left to review


@pytest.mark.parametrize("kwargs, exit_price, detail", [
    (dict(error=ValueError("Code: bars offline, RequestID: 1")), "102.00", "post-entry M1 bars failed (bars offline); grade unchanged"),
    (dict(status=500), "102.00", "validated post-entry M1 bars unavailable; grade unchanged"),
    (dict(), "110.00", "exit fill outside the reported post-entry range; left ungraded"),
], ids=["feed-error", "http-error", "exit-outside-range"])
def test_a_review_that_cannot_validate_its_bars_leaves_the_trade_ungraded_and_waits_an_hour(tmp_path, kwargs, exit_price, detail):
    loop, ledger, calls = _review_loop(tmp_path, _extremes_payload(), **kwargs)
    trade = _peak_trade(ledger, 1, exit_price)
    wait, = _review(loop).events
    assert (wait.kind, wait.symbol, wait.detail) == ("peak_review_wait", "TEST", detail)
    assert trade["trade_id"] not in ledger.data["daily_reviews"]["peak_results"] and len(calls) == 1
    assert not _review(loop).events and len(calls) == 1  # one try per hour
    loop._peak_review_at -= PEAK_REVIEW_RETRY_SECONDS + 1
    assert [event.kind for event in _review(loop).events] == ["peak_review_wait"] and len(calls) == 2


@pytest.mark.parametrize("kwargs", [dict(error=RuntimeError("HTTP Status: 429; too many requests")), dict(status=429)],
                         ids=["raised", "status"])
def test_a_rate_limited_review_is_raised_so_the_global_backoff_can_slow_every_request(tmp_path, kwargs):
    loop, ledger, _ = _review_loop(tmp_path, _extremes_payload(), **kwargs)
    _peak_trade(ledger, 1, "102.00")
    with pytest.raises(RuntimeError, match="429"):
        _review(loop)


def test_a_trade_still_open_at_the_close_is_a_recorded_miss_and_later_gets_its_extremes_attached(tmp_path):
    loop, ledger, calls = _review_loop(tmp_path, _extremes_payload())
    entry = PaperOrder(2, "TEST", OrderSide.BUY, 1, OrderType.MARKET, status=OrderStatus.FILLED, fill_price=Decimal("100"))
    ledger.track_order(entry, "ENTRY")
    ledger.record_fill(entry, "ENTRY", _open())
    summary = _review(loop)
    assert [event.kind for event in summary.events] == ["peak_window_missed", "main_peak_result", "peak_bar_extremes"]
    assert summary.events[1].detail == "peak=miss; on_time=False; unclosed_at_close; realized P&L unchanged"
    result, = ledger.data["daily_reviews"]["peak_results"].values()
    assert (result["win"], result["reason"], result["high"], result["high_at"]) == (False, "unclosed_at_close", "105.0", EXTREME_AT.isoformat())
    loop._peak_review_at = None
    assert not _review(loop).events and len(calls) == 1  # the miss is final; only the bars were missing


def test_a_trade_that_closed_on_a_later_day_is_a_recorded_miss_and_the_review_still_completes(tmp_path):
    loop, ledger, calls = _review_loop(tmp_path, _extremes_payload())
    trade = _peak_trade(ledger, 1, "105.00", exit_at=_open() + timedelta(days=1))  # e.g. a stop filled while the bot was down
    summary = _review(loop)  # no distance or band exists for a trade that was never exited inside its own session
    assert [event.kind for event in summary.events] == ["peak_bar_extremes", "main_peak_result"]
    assert summary.events[1].detail == ("peak=miss; timing=unknown; trigger=unknown; on_time=False; "
                                        "closed_on_a_later_day; high=105.0; low=99.0")
    stored = ledger.data["daily_reviews"]["peak_results"][trade["trade_id"]]
    assert (stored["win"], stored["reason"], stored["high"]) == (False, "closed_on_a_later_day", "105.0")
    assert not _review(loop).events and len(calls) == 1


def test_five_missed_peaks_move_the_exit_sensitivity_persistently_and_each_miss_is_investigated(tmp_path):
    loop, ledger, calls = _review_loop(tmp_path, _extremes_payload())
    for number in range(1, 6):
        _peak_trade(ledger, number, "102.00")
    first = _review(loop)  # at most four trades per pass keep the request rate low
    assert len(calls) == 4 and not [e for e in first.events if "review" in e.kind and e.kind != "peak_review_wait"]
    loop._peak_review_at = None
    second = _review(loop)
    assert len(calls) == 5
    review, = [event for event in second.events if event.kind == "main_peak_review"]
    assert review.detail == ("0/5 peak hits; target=4/5; detector_triggers=0; hits_on_detector_trigger=0; "
                             "early=5; late=0; sensitivity +0 -> -2 (later exits, persistent)")
    investigations = [event.detail for event in second.events if event.kind == "main_peak_investigation"]
    assert investigations == ["long: exited 2.86% from the high (band 1.14%); the price kept running after the exit; "
                              "trigger=unknown"] * 5
    assert ledger.peak_sensitivity("main") == -2


def test_four_peaks_of_five_keep_the_sensitivity_and_log_no_investigation(tmp_path):
    loop, ledger, calls = _review_loop(tmp_path, _extremes_payload())
    for number, price in enumerate(["105.00"] * 4 + ["102.00"], 1):
        trade = _peak_trade(ledger, number, price)
        trade["exit_trigger"] = "peak_exit_order" if number in (2, 5) else "closing_minute_exit"
    events = [*_review(loop).events]
    loop._peak_review_at = None
    events += _review(loop).events
    review, = [event for event in events if event.kind == "main_peak_review"]
    assert review.detail == ("4/5 peak hits; target=4/5; detector_triggers=2; hits_on_detector_trigger=1; "
                             "early=1; late=0; sensitivity unchanged at +0")
    assert not [event for event in events if event.kind.endswith("investigation")] and ledger.peak_sensitivity("main") == 0


def test_trades_the_review_could_not_reach_are_rotated_in_so_a_failing_head_cannot_starve_the_rest(tmp_path):
    loop, ledger, calls = _review_loop(tmp_path, _extremes_payload())
    trades = [_peak_trade(ledger, number, "102.00") for number in range(1, 6)]
    market = loop.broker.session.data_client.market_data
    healthy = market.get_batch_history_bar
    # Pass 1 fails on the four trades it reaches; pass 2 succeeds on its first trade only; pass 3 succeeds throughout.
    outcomes = iter([False] * 4 + [True] + [False] * 3 + [True] * 8)

    def flaky(*args, **kwargs):
        if next(outcomes):
            return healthy(*args, **kwargs)
        return SimpleNamespace(status_code=500, json=lambda: None)

    market.get_batch_history_bar = flaky
    graded = ledger.data["daily_reviews"]["peak_results"]
    assert [event.kind for event in _review(loop).events] == ["peak_review_wait"] * 4 and not graded
    loop._peak_review_at = None
    second = _review(loop)  # starts with the fifth trade, which the first pass never reached
    assert set(graded) == {trades[4]["trade_id"]}
    assert [event.kind for event in second.events] == ["peak_bar_extremes", "main_peak_result"] + ["peak_review_wait"] * 3
    loop._peak_review_at = None
    third = _review(loop)  # and the third continues with the fourth, where the second pass stopped
    assert set(graded) == {trade["trade_id"] for trade in trades}
    assert len([event for event in third.events if event.kind == "main_peak_review"]) == 1
