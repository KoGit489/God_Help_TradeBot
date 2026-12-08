from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from god_help_tradebot.schedule import EASTERN, equity_order_session
from god_help_tradebot import BotConfig, MonitorLoop, PaperBroker, Quote
from god_help_tradebot.monitor import ExitPlan, LoopSummary
from god_help_tradebot.paper import OrderSide, OrderType, OrderStatus, PaperOrder, Position
from god_help_tradebot.state import EquityPerformanceStore, StateStore
from god_help_tradebot.orderflow import orderflow_score, full_day_extremes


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
    assert not any("peak" in event.kind for event in summary.events)
    now[0] = now[0].replace(hour=15, minute=58, second=59)
    loop.run_once(summary)
    assert not summary.exits
    now[0] += timedelta(seconds=1)
    loop.run_once(summary)
    assert len(summary.exits) == 1
    assert summary.exits[0].side is (OrderSide.BUY if short else OrderSide.SELL)
    assert summary.exits[0].order_type is OrderType.MARKET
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
        OrderSide.BUY if short else OrderSide.SELL, OrderType.MARKET, OrderStatus.OPEN, "CORE")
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


def _close(ledger, number, profit, *, fallback=False, now=None, exit_at=None, short=False):
    now = now or _open()
    exit_at = exit_at or now
    entry = PaperOrder(number * 2, "TEST", OrderSide.SHORT if short else OrderSide.BUY, 1, OrderType.MARKET,
                       status=OrderStatus.FILLED, fill_price=Decimal("100"))
    ledger.track_order(entry, "ENTRY", fallback=fallback)
    ledger.record_fill(entry, "ENTRY", now)
    exit_order = PaperOrder(number * 2 + 1, "TEST", OrderSide.BUY if short else OrderSide.SELL, 1, OrderType.MARKET,
                            status=OrderStatus.FILLED, fill_price=Decimal(100 - profit if short else 100 + profit))
    ledger.record_fill(exit_order, "EXIT", exit_at)
    return ledger.finalize({}, exit_at, BotConfig(daily_peak_mode=True), 0.5)[0][0]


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


def test_close_epoch_preserves_only_verified_hiho_in_new_batches_without_rewriting_history(tmp_path):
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
    assert ledger.review_trades() == [hiho]
    assert ledger.top_mover_trades() == [hiho] and not ledger.top_mover_pending()
    assert not ledger.data["reviews"] and not ledger.data["loss_adaptive"]
    assert "peak_results" not in ledger.data["daily_reviews"]
    assert ledger.data["review_archives"][-1]["daily_reviews"]["peak_results"][hiho["trade_id"]]["win"] is False
    archived = len(ledger.data["review_archives"])
    for number in range(3, 7):
        trade = _close(ledger, number, 1)
        ledger.record_top_mover(trade, dict(placement, best_rank=1, top3=True), _now())
    restored = EquityPerformanceStore(ledger.path, "account")
    restored.start_daily_reviews(_now() + timedelta(days=2))
    assert len(restored.data["review_archives"]) == archived
    assert restored.data["trades"][:2] == prior
    assert restored.data["reviews"][0]["wins"] == 5
    assert restored.data["reviews"][0]["cumulative_pnl_usd"] == "14.00"
    assert restored.data["top_movers"]["list"][0]["wins"] == 5
    assert restored.data["top_movers"]["top3"][0]["wins"] == 4
    assert restored.data["top_movers"]["results"][hiho["trade_id"]]["best_rank"] == 22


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
    assert "peak_results" not in daily and not daily["carried_trade_ids"]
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
    assert config.paradox_fallback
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
    assert (exit_order.side, exit_order.order_type, exit_order.trading_session) == (OrderSide.BUY, OrderType.MARKET, "CORE")


@pytest.mark.parametrize("clock, session, order_type", [
    ("2026-11-30T09:45", "CORE", OrderType.MARKET),
    ("2026-11-30T05:00", "ALL", OrderType.LIMIT),
])
def test_position_carried_from_an_earlier_day_is_flattened_at_the_first_tradable_minute(tmp_path, clock, session, order_type):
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
    assert (exit_order.side, exit_order.order_type, exit_order.trading_session) == (OrderSide.SELL, order_type, session)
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
    assert streams["peak"].getvalue() == ""
    assert not streams["top_mover"].getvalue() and not streams["top3"].getvalue()


@pytest.mark.parametrize("fallback", [False, True])
def test_one_trade_per_market_day_still_reviews_close_and_survives_restart(tmp_path, fallback):
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    ledger.data["active"]["DONE"] = {
        "trade_id": "t1", "symbol": "DONE", "direction": "long", "opened_at": _open().isoformat(),
        "entry_quantity": 10, "entry_notional": "100", "exit_quantity": 10, "exit_notional": "90",
        "daily_peak": True, "fallback": fallback,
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
    assert summary.exits[-1].limit_price == Decimal("78.60")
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
    assert (exit_order.side, exit_order.order_type, exit_order.trading_session) == (OrderSide.SELL, OrderType.MARKET, "CORE")
    kinds = [event.kind for event in summary.events]
    assert kinds.count("eod_flatten") == 1 and "peak_exit_order" not in kinds and "error" not in kinds
    now[0] = cutoff + timedelta(hours=4)
    loop.run_once(summary)
    # The unfilled closing exit is chased with a marketable limit instead of being abandoned.
    assert [(order.order_type, order.trading_session) for order in summary.exits] == [
        (OrderType.MARKET, "CORE"), (OrderType.LIMIT, "ALL")]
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
    from god_help_tradebot.config import regular_session_strategy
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
        exit_side, held, OrderType.MARKET, "CORE")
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
    assert (exit_order.quantity, exit_order.order_type, exit_order.trading_session) == (199999, OrderType.MARKET, "CORE")
    assert exit_order.side is (OrderSide.SELL if side is OrderSide.BUY else OrderSide.BUY)
    assert not loop._protection_orders(row[0])  # the stop is cancelled before the exit so it cannot double-sell
    restored = EquityPerformanceStore(loop.performance_store.path, "account")
    assert restored.data["allocation"] is None
    assert restored.data["active"][row[0]]["entry_quantity"] == first.quantity


def _native_position(tmp_path, side=OrderSide.BUY, quantity=10, now=None, fallback=False):
    from god_help_tradebot.backtest import ExecutionStress, ResearchBroker
    from god_help_tradebot.config import regular_session_strategy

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
    loop.run_once(summary)
    assert stop.status is OrderStatus.CANCELED
    exit_order, = summary.exits
    assert exit_order.side is stop_side and exit_order.quantity == 10
    assert (exit_order.order_type, exit_order.trading_session) == (OrderType.MARKET, "CORE")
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
    broker.process_quote(Quote("TEST", Decimal("10"), Decimal("10"), Decimal("10")))

    def raced_cancel(order_id):
        broker._apply_fill(stop, Decimal("8"))
        stop.filled_quantity = 10
        return stop

    monkeypatch.setattr(broker, "cancel_order", raced_cancel)
    loop._request_signal_exit("TEST", broker.positions["TEST"], loop.exit_plans["TEST"], "peak_exit", "reversal", summary)
    assert not summary.exits and broker.positions["TEST"].quantity == 0
    loop.run_once(summary)
    assert not summary.exits and store.data["trades"][0]["exit_quantity"] == 10


@pytest.mark.parametrize("limit_only", [False, True], ids=["market", "limit-only"])
@pytest.mark.parametrize("side, moved_price, expected_limit", [
    (OrderSide.BUY, "8", Decimal("7.96")),
    (OrderSide.SHORT, "12", Decimal("12.06")),
])
def test_native_stop_cancellation_refreshes_emergency_exit_price(tmp_path, monkeypatch, side, moved_price,
                                                                 expected_limit, limit_only):
    broker, store, loop = _native_position(tmp_path, side)
    if limit_only:  # the broker refused MARKET orders for this symbol today
        loop._limit_only.add(("TEST", "CORE", broker.now.date()))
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
    if limit_only:
        assert exit_order.order_type is OrderType.LIMIT and exit_order.limit_price == expected_limit
    else:
        assert exit_order.order_type is OrderType.MARKET and exit_order.limit_price is None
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
    from god_help_tradebot.config import regular_session_strategy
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


def test_closing_exit_without_quote_does_not_create_a_peak_grade(tmp_path):
    broker, store, loop = _native_position(tmp_path)
    loop.run_once()
    broker.now = broker.now.replace(hour=15, minute=59)
    broker.last_quotes.clear()
    summary = loop.run_once()
    loop.run_once(summary)
    assert "peak_results" not in EquityPerformanceStore(store.path, "account").data["daily_reviews"]
    assert not any("peak" in e.kind for e in summary.events)
    flatten, = summary.exits
    assert (flatten.side, flatten.order_type, flatten.trading_session) == (OrderSide.SELL, OrderType.MARKET, "CORE")
    assert [e.kind for e in summary.events].count("eod_flatten") == 1
    assert not store.data["trades"]  # nothing is booked until the exit actually fills


@pytest.mark.parametrize("confirmed_at", ["15:59:05", "15:59:40"])
@pytest.mark.parametrize("fallback", [False, True])
def test_close_exit_reconciles_ongoing_cancel_in_core_without_duplicate_sell(tmp_path, confirmed_at, fallback):
    from god_help_tradebot.broker import WebullSandboxBroker
    from god_help_tradebot.config import regular_session_strategy

    start = datetime(2026, 12, 4, 15, 59, tzinfo=EASTERN)
    paper, store, initial = _native_position(tmp_path, now=start - timedelta(minutes=1), fallback=fallback)
    initial.run_once()
    stop, = initial._protection_orders()
    paper.now = start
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
        if paper.now < confirmed:
            loop._maybe_flatten(paper.positions, summary)
            assert not summary.exits
        elif not summary.exits:
            paper.positions["TEST"].quantity = 7
            loop.run_once(summary)  # sync sees the three-share stop fill; only seven remain
    exit_order, = summary.exits
    assert (exit_order.side, exit_order.quantity, exit_order.trading_session) == (OrderSide.SELL, 7, "CORE")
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