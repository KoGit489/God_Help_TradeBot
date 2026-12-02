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


def test_full_allocation_spends_all_power_in_capped_chunks_and_limit_tail(tmp_path):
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
    assert len(summary.entries) == 1
    broker.process_quote(quote)
    loop.run_once(summary)
    assert [order.quantity for order in summary.entries] == [199999, 197219]
    broker.process_quote(quote)
    loop.run_once(summary)
    for _ in range(5):
        broker.process_quote(quote)
        loop.run_once(summary)
    assert [order.quantity for order in summary.entries] == [199999, 197219, 3944, 79, 1, 1]
    assert summary.entries[-1].order_type is OrderType.LIMIT
    assert broker.cash == 0
    assert ledger.data["allocation"] is None
    assert ledger.data["active"]["TEST"]["entry_quantity"] == int(target)
    assert ledger.data["trades"] == []
    assert loop._entry_fills["TEST"] == Decimal("1")
    assert loop.exit_plans["TEST"].quantity == int(target)
    loop._now = lambda: datetime(2026, 11, 24, 19, 59, tzinfo=EASTERN)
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


@pytest.mark.parametrize("short", [False, True])
def test_peak_exit_ignores_brackets_and_requires_profitable_confirmed_reversal(tmp_path, short):
    now = [_now()]
    broker = PaperBroker(1000)
    position = Position(-10 if short else 10, Decimal("100"))
    broker.positions["TEST"] = position
    plan = ExitPlan("TEST", 10, Decimal("70" if short else "130"), Decimal("110" if short else "90"),
                    "short" if short else "long", opened_day="2026-11-24")
    store = StateStore(tmp_path / "state.json")
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), exit_plans={"TEST": plan},
                       now_provider=lambda: now[0], state_store=store,
                       confirmation=lambda symbol: SimpleNamespace(passed=True, signals_present=3))
    summary = LoopSummary()
    for price in (70, 71, 72) if short else (130, 129, 128):
        quote = Quote("TEST", Decimal(price), Decimal(price), Decimal(price))
        broker.last_quotes["TEST"] = quote
        loop._maybe_exit("TEST", position, summary)
        now[0] += timedelta(seconds=5)
    assert len(summary.exits) == 1
    assert summary.exits[0].side is (OrderSide.BUY if short else OrderSide.SELL)
    assert summary.exits[0].order_type is OrderType.MARKET
    assert any(event.kind == "peak_exit_order" for event in summary.events)
    assert not any(event.kind in ("stop_loss_order", "take_profit_order") for event in summary.events)
    assert store.load()["TEST"].favorable_extreme == Decimal("70" if short else "130")


@pytest.mark.parametrize("day, deadline", [
    ("2026-11-24", "19:59"),
    ("2026-11-20", "19:59"),
    ("2026-11-27", "16:59"),
])
def test_loss_is_held_until_deadline_then_limit_exit_intent_survives_restart(tmp_path, day, deadline):
    broker = PaperBroker(1000)
    broker.positions["TEST"] = Position(10, Decimal("100"))
    quote = Quote("TEST", Decimal("80"), Decimal("80.1"), Decimal("80"))
    broker.last_quotes["TEST"] = quote
    cutoff = datetime.fromisoformat(f"{day}T{deadline}").replace(tzinfo=EASTERN)
    now = [cutoff - timedelta(minutes=1)]
    store = StateStore(tmp_path / "state.json")
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True),
                       exit_plans={"TEST": ExitPlan("TEST", 10, Decimal("130"), Decimal("90"), opened_day=day)},
                       now_provider=lambda: now[0], state_store=store,
                       confirmation=lambda symbol: SimpleNamespace(passed=True, signals_present=3))
    summary = LoopSummary()
    loop._maybe_exit("TEST", broker.positions["TEST"], summary)
    assert not summary.exits
    now[0] = cutoff
    assert not loop._regular_window_open()
    assert not loop._short_entry_open()
    assert not loop._long_entry_open("TEST")  # no overnight eligibility: the 19:59 deadline applies
    loop._maybe_flatten(broker.positions, summary)
    assert summary.exits[0].order_type is OrderType.LIMIT
    assert summary.exits[0].limit_price == Decimal("79.6")
    assert store.load()["TEST"].liquidation_requested
    now[0] += timedelta(minutes=1)
    restored = MonitorLoop(broker, BotConfig(daily_peak_mode=True), state_store=store, now_provider=lambda: now[0])
    assert restored._at_flatten_time()


@pytest.mark.parametrize("day, deadline", [
    ("2026-11-24", "19:59"),  # regular window ends; shorts and non-overnight longs are due
    ("2026-11-25", "19:59"),  # Thanksgiving eve; no overnight into the holiday
    ("2026-11-27", "16:59"),  # early close; late trading ends at 5 p.m.
    ("2026-12-24", "16:59"),  # early close before Christmas
    ("2026-11-20", "19:59"),  # Friday
])
def test_daily_peak_liquidation_deadline_follows_exchange_calendar(day, deadline):
    loop = MonitorLoop(PaperBroker(1000), BotConfig(daily_peak_mode=True), flatten_before_close=True)
    cutoff = datetime.fromisoformat(f"{day}T{deadline}").replace(tzinfo=EASTERN)
    loop._now = lambda: cutoff - timedelta(minutes=1)
    assert not loop._at_flatten_time()
    loop._now = lambda: cutoff
    assert loop._at_flatten_time()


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


@pytest.mark.parametrize("sunday, monday", [
    ("2026-11-29", "2026-11-30"),
    ("2026-03-08", "2026-03-09"),  # DST begins
    ("2026-11-01", "2026-11-02"),  # DST ends
    ("2028-07-02", "2028-07-03"),  # early close before Independence Day
])
def test_legacy_sunday_position_liquidates_at_monday_4am_after_restart(tmp_path, sunday, monday):
    broker = PaperBroker(1000)
    broker.positions["TEST"] = Position(2, Decimal("100"))
    quote = Quote("TEST", Decimal("80"), Decimal("80.1"), Decimal("80"))
    broker.last_quotes["TEST"] = quote
    store = StateStore(tmp_path / "state.json")
    store.save({"TEST": ExitPlan("TEST", 2, Decimal("130"), Decimal("90"), opened_day=sunday)})
    cutoff = datetime.fromisoformat(f"{monday}T04:00").replace(tzinfo=EASTERN)
    times = [
        datetime.fromisoformat(f"{sunday}T23:59").replace(tzinfo=EASTERN),
        datetime.fromisoformat(f"{monday}T00:00").replace(tzinfo=EASTERN),
        cutoff - timedelta(minutes=1),
    ]
    for now in times:
        loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), state_store=store,
                           now_provider=lambda: now)
        summary = loop.run_once()
        assert not summary.exits
        assert not any(event.kind == "error" for event in summary.events)

    loop._now = lambda: cutoff
    summary = loop.run_once()
    assert len(summary.exits) == 1
    assert summary.exits[0].order_type is OrderType.LIMIT
    assert summary.exits[0].side is OrderSide.SELL
    assert store.load()["TEST"].liquidation_requested
    broker.process_quote(quote)
    assert broker.positions["TEST"].quantity == 0


def test_unresolved_sunday_position_is_overdue_on_tuesday():
    loop = MonitorLoop(PaperBroker(1000), BotConfig(daily_peak_mode=True),
                       exit_plans={"TEST": ExitPlan("TEST", 2, Decimal("130"), Decimal("90"), opened_day="2026-11-29")},
                       now_provider=lambda: datetime(2026, 12, 1, 0, tzinfo=EASTERN))
    assert loop._at_flatten_time()
    assert not loop._market_open()


def test_early_close_after_hours_ends_at_5pm():
    assert equity_order_session(datetime(2026, 11, 27, 16, 59, tzinfo=EASTERN)) == "ALL"
    assert equity_order_session(datetime(2026, 11, 27, 17, 0, tzinfo=EASTERN)) == "CLOSED"


def _close(ledger, number, profit, *, fallback=False, now=None):
    now = now or _now()
    entry = PaperOrder(number * 2, "TEST", OrderSide.BUY, 1, OrderType.MARKET,
                       status=OrderStatus.FILLED, fill_price=Decimal("100"))
    ledger.track_order(entry, "ENTRY", fallback=fallback)
    ledger.record_fill(entry, "ENTRY", now)
    exit_order = PaperOrder(number * 2 + 1, "TEST", OrderSide.SELL, 1, OrderType.MARKET,
                            status=OrderStatus.FILLED, fill_price=Decimal(100 + profit))
    ledger.record_fill(exit_order, "EXIT", now)
    return ledger.finalize({}, now, BotConfig(daily_peak_mode=True), 0.5)[0][0]


def test_each_loss_tightens_and_persists_entry_gates_across_daily_reset(tmp_path):
    path = tmp_path / "ledger.json"
    ledger = EquityPerformanceStore(path, "account")
    _close(ledger, 1, -1)
    assert ledger.data["loss_adaptive"]["min_relative_volume"] == 2.25
    assert ledger.data["loss_adaptive"]["min_signals_present"] == 3
    assert ledger.data["loss_adaptive"]["max_spread_percent"] == 0.9
    assert ledger.data["loss_adaptive"]["min_confirmation_score"] == 0.53
    _close(ledger, 2, -1)
    assert ledger.data["loss_adaptive"]["min_relative_volume"] == 2.5

    ledger.start_daily_reviews(_now() + timedelta(days=1))
    restored = EquityPerformanceStore(path, "account")
    assert restored.data["loss_adaptive"]["min_relative_volume"] == 2.5
    assert restored.data["loss_adaptive"]["min_signals_present"] == 4
    assert restored.data["loss_adaptive"]["max_spread_percent"] == 0.8
    assert restored.data["loss_adaptive"]["min_confirmation_score"] == 0.56
    assert len(restored.data["loss_refinement_history"]) == 2


def test_reviews_preserve_history_and_reserve_half_of_each_profit(tmp_path):
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    old = _close(ledger, 1, 10)
    ledger.data["adaptive"] = {"min_relative_volume": 3}
    ledger.save()
    ledger.start_daily_reviews(_now())
    assert ledger.data["trades"] == [old]
    assert ledger.data["adaptive"] == {}
    assert ledger.data["review_archives"][0]["adaptive"] == {"min_relative_volume": 3}
    assert ledger.data["profit_reserve_usd"] == "0.00"  # pre-epoch profits are not retroactively reserved
    first = _close(ledger, 2, 20, fallback=True)
    assert first["daily_peak"]
    assert first["reserve_added_usd"] == "10.00"
    assert ledger.data["profit_reserve_usd"] == "10.00"
    loss = _close(ledger, 3, -5)
    assert "reserve_added_usd" not in loss
    assert ledger.data["profit_reserve_usd"] == "10.00"  # losses never spend the reserve
    odd = _close(ledger, 4, Decimal("0.03"))
    assert odd["reserve_added_usd"] == "0.01"  # rounds down; never over-spends
    ledger = EquityPerformanceStore(ledger.path, "account")
    ledger.start_daily_reviews(_now())
    assert len(ledger.data["review_archives"]) == 1
    assert ledger.data["profit_reserve_usd"] == "10.01"
    broker = PaperBroker(1000)
    broker.get_buying_power = lambda: Decimal("1000")
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), performance_store=ledger)
    assert loop._account_value() == pytest.approx(989.99)
    assert EquityPerformanceStore(ledger.path, "account").data["profit_reserve_usd"] == "10.01"  # restarts keep it
    broker.get_buying_power = lambda: Decimal("5")
    assert loop._account_value() == 0
    legacy = MonitorLoop(broker, BotConfig(), performance_store=ledger)
    assert legacy._account_value() == 5


def test_main_and_fallback_peak_batches_grade_after_day_once_and_persist(tmp_path):
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    ledger.start_daily_reviews(_now())
    next_day = _now() + timedelta(days=1)
    for number in range(1, 11):
        fallback = number > 5
        trade = _close(ledger, number, 10, fallback=fallback)
        assert ledger.grade_peak(trade, _now(), Decimal("110"), Decimal("90"), 1) == []
        high = Decimal("120" if fallback or number == 5 else "110")
        reviews = ledger.grade_peak(trade, next_day, high, Decimal("90"), 1)
        if number in (5, 10):
            assert reviews[0]["wins"] == (0 if fallback else 4)
            assert reviews[0]["strategy"] == ("fallback" if fallback else "main")
        assert ledger.grade_peak(trade, next_day, high, Decimal("90"), 1) == []
    ledger = EquityPerformanceStore(ledger.path, "account")
    assert len(ledger.data["reviews"]) == 2
    assert ledger.data["fallback_reviews"] == []
    assert ledger.peak_tightening_level("main") == 0
    assert ledger.fallback_tightening_level == 1


def test_monday_peak_grade_waits_until_its_day_has_ended(tmp_path):
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    sunday = datetime(2026, 11, 30, 11, tzinfo=EASTERN)
    ledger.start_daily_reviews(sunday)
    trade = _close(ledger, 1, 10, now=sunday)
    monday = sunday + timedelta(hours=8)
    ledger.grade_peak(trade, monday, Decimal("110"), Decimal("90"), 1)
    assert not ledger.data["daily_reviews"]["peak_results"]
    ledger.grade_peak(trade, monday + timedelta(days=1), Decimal("110"), Decimal("90"), 1)
    assert ledger.data["daily_reviews"]["peak_results"][trade["trade_id"]]["win"]


def test_review_requests_same_trading_date_after_it_ends(tmp_path, monkeypatch):
    from god_help_tradebot.broker import WebullSandboxBroker
    import god_help_tradebot.orderflow as flow

    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    sunday = datetime(2026, 11, 30, 11, tzinfo=EASTERN)
    ledger.start_daily_reviews(sunday)
    trade = _close(ledger, 1, 10, now=sunday)
    broker = WebullSandboxBroker.__new__(WebullSandboxBroker)
    broker.session = SimpleNamespace()
    requests = []
    monkeypatch.setattr(flow, "full_day_extremes",
                        lambda broker, symbol, day, overnight=False: requests.append((day, overnight))
                        or (Decimal("110"), Decimal("90")))
    for days in (0, 1):
        loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), performance_store=ledger,
                           now_provider=lambda: sunday + timedelta(days=days))
        summary = LoopSummary()
        loop._review_daily_peaks(summary)
        assert len(requests) == days
    assert requests == [(sunday.date(), False)]
    assert any(event.kind == "main_peak_result" for event in summary.events)
    assert trade["trade_id"] in ledger.data["daily_reviews"]["peak_results"]


def test_orderflow_uses_only_recent_known_side_prints_and_full_day_request():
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
    calls = []
    start = now.replace(hour=4, minute=0)
    day_bars = [{"time": (start + timedelta(minutes=5 * index)).isoformat(), "high": 120, "low": 90, "volume": 1}
                for index in range(192)]
    market = SimpleNamespace(get_tick=lambda *args, **kwargs: Response({"result": rows}),
                             get_batch_history_bar=lambda *args, **kwargs: (
                                 calls.append(kwargs) or Response({"result": [{"result": day_bars}]})))
    broker = SimpleNamespace(session=SimpleNamespace(data_client=SimpleNamespace(market_data=market)))
    assert orderflow_score(broker, "TEST", now) == 0.75
    assert full_day_extremes(broker, "TEST", now.date()) == (Decimal("120.0"), Decimal("90.0"))
    assert calls[0]["trading_sessions"] == ["PRE", "RTH", "ATH"]
    assert "start_time" not in calls[0]
    day_bars.pop()
    assert full_day_extremes(broker, "TEST", now.date()) == (Decimal("120.0"), Decimal("90.0"))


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
    broker.last_quotes["TEST"] = Quote("TEST", Decimal("99"), Decimal("100"), Decimal("100"))
    now = _now().replace(hour=5)
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), now_provider=lambda: now)
    order = broker.submit_order("TEST", OrderSide.BUY, 2, OrderType.LIMIT, limit_price=100.5)
    summary = LoopSummary()
    monkeypatch.setattr(loop, "_cancel_confirmed", lambda *args: False)
    loop._chase_limit_entry({"anchor": Decimal("100.5")}, order, summary)
    assert not summary.entries
    assert len(broker.orders) == 1


def test_limit_chase_reprices_past_original_anchor_and_only_replaces_unfilled_quantity(tmp_path):
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    broker = PaperBroker(1000)
    broker.get_buying_power = lambda: Decimal("1000")
    broker.last_quotes["TEST"] = Quote("TEST", Decimal("99"), Decimal("100"), Decimal("100"))
    now = _now().replace(hour=5)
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
def test_reserve_adjusted_cap_applies_to_fixed_dollar_sizing(short):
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


def test_cli_enables_daily_mode_for_server_but_not_replays(monkeypatch):
    import god_help_tradebot.cli as cli
    calls = []
    monkeypatch.setattr(cli, "load_bot_config", lambda *args: BotConfig())
    monkeypatch.setattr(cli, "run_bot", lambda **kwargs: calls.append(kwargs))
    assert cli.main(["--max-polls", "1"]) == 0
    assert calls[0]["config"].daily_peak_mode
    assert calls[0]["config"].highest_score_priority
    assert calls[0]["config"].full_account_allocation
    assert calls[0]["config"].research_enabled


def test_corrupt_daily_review_state_blocks_startup(tmp_path):
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    ledger.start_daily_reviews(_now())
    ledger.data["daily_reviews"]["trade_offset"] = -1
    ledger.save()
    with pytest.raises(RuntimeError, match="reconcile"):
        EquityPerformanceStore(ledger.path, "account")


def test_short_deadline_defers_to_next_supported_session_with_persisted_intent(tmp_path):
    broker = PaperBroker(1000)
    broker.positions["TEST"] = Position(-2, Decimal("100"))
    broker.last_quotes["TEST"] = Quote("TEST", Decimal("99.90"), Decimal("100"), Decimal("100"))
    now = [datetime(2026, 11, 27, 23, 59, tzinfo=EASTERN)]
    store = StateStore(tmp_path / "state.json")
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), state_store=store, now_provider=lambda: now[0],
                       exit_plans={"TEST": ExitPlan("TEST", 2, Decimal("70"), Decimal("110"), "short", opened_day="2026-11-27")})
    summary = LoopSummary()
    loop._maybe_flatten(broker.positions, summary)
    assert not summary.exits
    assert store.load()["TEST"].liquidation_requested
    now[0] = datetime(2026, 11, 30, 4, tzinfo=EASTERN)
    restored = MonitorLoop(broker, BotConfig(daily_peak_mode=True), state_store=store, now_provider=lambda: now[0])
    restored._maybe_flatten(broker.positions, summary)
    assert summary.exits[0].side is OrderSide.BUY
    assert summary.exits[0].order_type is OrderType.LIMIT


def test_missing_extended_quote_keeps_deadline_intent_without_loop_error(tmp_path):
    broker = PaperBroker(1000)
    broker.positions["TEST"] = Position(2, Decimal("100"))
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), state_store=StateStore(tmp_path / "state.json"),
                       now_provider=lambda: datetime(2026, 11, 24, 19, 59, tzinfo=EASTERN))
    summary = LoopSummary()
    loop._maybe_flatten(broker.positions, summary)
    assert not summary.exits
    assert loop.exit_plans["TEST"].liquidation_requested
    assert summary.events[0].kind == "exit_quote_wait"
    assert loop._consecutive_errors == 0


def test_review_loggers_route_only_their_own_events():
    import logging
    from io import StringIO
    from god_help_tradebot.runner import _log_events
    from god_help_tradebot.monitor import LoopEvent

    streams = {channel: StringIO() for channel in ("all", "main", "fallback")}
    loggers = {}
    for channel, stream in streams.items():
        logger = logging.Logger(channel)
        logger.addHandler(logging.StreamHandler(stream))
        loggers[channel] = logger
    summary = LoopSummary(events=[LoopEvent("trade_completed", "TEST", "profit"),
                                  LoopEvent("loss_refinement", "TEST", "tightened"),
                                  LoopEvent("main_peak_review", "account", "main"),
                                  LoopEvent("fallback_peak_result", "TEST", "fallback")])
    _log_events(logging.Logger("application"), summary, 0, loggers)
    assert "trade_completed" in streams["all"].getvalue()
    assert "loss_refinement" in streams["all"].getvalue()
    assert "main_peak_review" in streams["main"].getvalue()
    assert "fallback_peak_result" in streams["fallback"].getvalue()
    assert "fallback" not in streams["main"].getvalue()


@pytest.mark.parametrize("opened_at, blocked_times, resumes_at", [
    ("2026-11-24T04:30:00-05:00", ["2026-11-24T10:00", "2026-11-24T19:58"], "2026-11-25T04:00"),
    ("2026-11-30T01:30:00+00:00", ["2026-11-30T04:00", "2026-11-30T19:58"], "2026-12-01T04:00"),
    # A day trade also blocks the overnight half of the same 04:00-04:00 period.
    ("2026-11-24T10:00:00-05:00", ["2026-11-24T19:58", "2026-11-24T23:00", "2026-11-25T03:58"], "2026-11-25T04:00"),
    # A trade opened at 02:00 belongs to the previous day's period.
    ("2026-11-25T02:00:00-05:00", ["2026-11-25T03:00", "2026-11-25T03:58"], "2026-11-25T04:00"),
])
@pytest.mark.parametrize("fallback", [False, True])
def test_one_trade_per_period_still_reviews_close_and_survives_restart(tmp_path, opened_at, blocked_times, resumes_at, fallback):
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    ledger.data["active"]["DONE"] = {
        "trade_id": "t1", "symbol": "DONE", "direction": "long", "opened_at": opened_at,
        "entry_quantity": 10, "entry_notional": "100", "exit_quantity": 10, "exit_notional": "90",
        "daily_peak": True, "fallback": fallback,
    }
    clock = {"now": datetime.fromisoformat(blocked_times[0]).replace(tzinfo=EASTERN)}
    scans = []
    loop = MonitorLoop(PaperBroker(100000), BotConfig(daily_peak_mode=True), now_provider=lambda: clock["now"],
                       performance_store=ledger, allow_entries=True, snapshot_provider=lambda: scans.append(clock["now"]) or [])
    summary = LoopSummary()
    loop.run_once(summary)
    loop.run_once(summary)
    kinds = [event.kind for event in summary.events]
    assert kinds.count("trade_completed") == 1 and kinds.count("loss_refinement") == 1
    assert kinds.count("daily_trade_limit") == 1
    assert scans == []
    for timestamp in blocked_times[1:]:
        clock["now"] = datetime.fromisoformat(timestamp).replace(tzinfo=EASTERN)
        loop.run_once(summary)
    assert scans == []
    loop = MonitorLoop(loop.broker, BotConfig(daily_peak_mode=True), now_provider=lambda: clock["now"],
                       performance_store=EquityPerformanceStore(ledger.path, "account"), allow_entries=True,
                       snapshot_provider=lambda: scans.append(clock["now"]) or [])
    loop.run_once()
    assert scans == []
    clock["now"] = datetime.fromisoformat(resumes_at).replace(tzinfo=EASTERN)
    loop.run_once(summary)
    assert scans == [clock["now"]]


@pytest.mark.parametrize("overnight_hold, blocked", [(True, False), (False, True)])
def test_overnight_hold_exit_finishing_after_0400_leaves_the_new_period_its_trade(tmp_path, overnight_hold, blocked):
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    ledger.data["active"]["OVN"] = {
        "trade_id": "t1", "symbol": "OVN", "direction": "long", "opened_at": "2026-11-24T21:00:00-05:00",
        "entry_quantity": 10, "entry_notional": "100", "exit_quantity": 10, "exit_notional": "110",
        "daily_peak": True, "fallback": False, "overnight_hold": overnight_hold,
    }
    now = datetime(2026, 11, 25, 4, 0, 30, tzinfo=EASTERN)
    scans = []
    loop = MonitorLoop(PaperBroker(100000), BotConfig(daily_peak_mode=True), now_provider=lambda: now,
                       performance_store=ledger, allow_entries=True, snapshot_provider=lambda: scans.append(now) or [])
    summary = LoopSummary()
    loop.run_once(summary)
    loop.run_once(summary)
    kinds = [event.kind for event in summary.events]
    assert kinds.count("trade_completed") == 1
    assert ("daily_trade_limit" in kinds) is blocked
    assert bool(scans) is not blocked


def test_november_30_starts_scanning_at_4am_not_before(tmp_path):
    now = [datetime(2026, 11, 30, 3, 59, tzinfo=EASTERN)]
    scans = []
    loop = MonitorLoop(PaperBroker(1000), BotConfig(daily_peak_mode=True),
                       now_provider=lambda: now[0], allow_entries=True,
                       performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "account"),
                       snapshot_provider=lambda: scans.append(now[0]) or [])
    loop.run_once()
    assert not scans
    now[0] += timedelta(minutes=1)
    loop.run_once()
    assert scans == [datetime(2026, 11, 30, 4, tzinfo=EASTERN)]


@pytest.mark.parametrize("side", [OrderSide.BUY, OrderSide.SELL, OrderSide.SHORT])
def test_explicit_market_rejection_falls_back_to_limit_and_remembers_session(side, tmp_path):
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
                                         trading_session="CORE", entry=side is not OrderSide.SELL)
    assert attempts == [OrderType.MARKET, OrderType.LIMIT]
    assert order.order_type is OrderType.LIMIT
    if side is OrderSide.BUY:
        assert order.quantity * order.limit_price <= broker.cash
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


def test_reversal_fallback_limit_does_not_override_profitable_exit_rule():
    broker = PaperBroker(1000)
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), now_provider=_now,
                       exit_plans={"TEST": ExitPlan("TEST", 1, Decimal("130"), Decimal("90"))})
    loop._entry_fills["TEST"] = Decimal("100")
    with pytest.raises(ValueError, match="reversal limit"):
        loop._submit_execution_order("TEST", OrderSide.SELL, 1, OrderType.LIMIT,
                                     LoopSummary(), trading_session="CORE", limit_price=99.9)
    assert not broker.orders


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


def test_extended_allocation_uses_current_power_not_original_budget(tmp_path):
    from god_help_tradebot.screen import MarketSnapshot, RankedCandidate, ProfiledCandidate

    broker = PaperBroker(1000)
    broker.get_buying_power = lambda: broker.cash
    quote = Quote("TEST", Decimal("10"), Decimal("10"), Decimal("10"))
    broker.last_quotes["TEST"] = quote
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True, full_account_allocation=True),
                       performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "account"),
                       now_provider=lambda: _now().replace(hour=4), allow_entries=True,
                       snapshot_provider=lambda: [])
    summary = LoopSummary()
    snapshot = MarketSnapshot("TEST", 10, 2, 100000, 100000, 10, 10, 10, 10)
    loop._enter((ProfiledCandidate(RankedCandidate(snapshot, 0.9), "momentum"), False), summary)
    assert summary.entries[0].order_type is OrderType.LIMIT
    assert summary.entries[0].quantity == 99  # full $1,000 / buffered $10.05
    assert summary.entries[0].quantity * summary.entries[0].limit_price <= 1000
    broker.process_quote(quote)
    broker.cash += Decimal("50")  # newly available broker buying power
    for _ in range(4):
        loop.run_once(summary)
        broker.process_quote(quote)
    loop.run_once(summary)
    assert broker.cash == 0
    assert broker.positions["TEST"].quantity == 105
    assert len(loop.performance_store.data["active"]) == 1


def test_limit_cancel_partial_fill_race_only_replaces_remaining(tmp_path, monkeypatch):
    broker = PaperBroker(1000)
    broker.get_buying_power = lambda: broker.cash
    broker.last_quotes["TEST"] = Quote("TEST", Decimal("99"), Decimal("100"), Decimal("100"))
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), performance_store=ledger,
                       now_provider=lambda: _now().replace(hour=4))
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


def test_deadline_limit_exit_retries_partial_remainder_and_stops_after_close(tmp_path):
    broker = PaperBroker(1000)
    broker.positions["TEST"] = Position(10, Decimal("100"))
    broker.last_quotes["TEST"] = Quote("TEST", Decimal("80"), Decimal("80"), Decimal("80"))
    now = [datetime(2026, 11, 30, 19, 59, tzinfo=EASTERN)]
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True, exit_chase_polls=1),
                       now_provider=lambda: now[0], state_store=StateStore(tmp_path / "state.json"))
    summary = LoopSummary()
    loop._maybe_flatten(broker.positions, summary)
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


@pytest.mark.parametrize("core_exit, deadline", [
    ("2026-11-30T15:59", "2026-11-30T19:59"),
    ("2026-11-27T12:59", "2026-11-27T16:59"),  # early close: after-hours ends at 17:00
])
def test_short_is_held_past_core_close_and_covers_with_extended_limit_at_deadline(core_exit, deadline):
    now = [datetime.fromisoformat(core_exit).replace(tzinfo=EASTERN)]
    broker = PaperBroker(1000)
    broker.positions["TEST"] = Position(-2, Decimal("100"))
    broker.last_quotes["TEST"] = Quote("TEST", Decimal("99.90"), Decimal("100"), Decimal("100"))
    sessions = _record_sessions(broker)
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), now_provider=lambda: now[0],
                       exit_plans={"TEST": ExitPlan("TEST", 2, Decimal("70"), Decimal("110"), "short")})
    summary = LoopSummary()
    loop._maybe_flatten(broker.positions, summary)
    assert not loop._at_flatten_time() and not summary.exits
    now[0] = datetime.fromisoformat(deadline).replace(tzinfo=EASTERN)
    loop._maybe_flatten(broker.positions, summary)
    cover, = summary.exits
    assert (cover.side, cover.order_type, sessions) == (OrderSide.BUY, OrderType.LIMIT, ["ALL"])
    assert cover.limit_price == Decimal("100.50")


@pytest.mark.parametrize("side,clock,entries,paused", [
    (OrderSide.BUY, "04:15", False, False),
    (OrderSide.BUY, "04:15", True, True),
    (OrderSide.SHORT, "19:59", True, False),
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
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True, entry_chase_polls=1),
                       performance_store=EquityPerformanceStore(ledger.path, "account"),
                       now_provider=lambda: now, allow_entries=entries, snapshot_provider=lambda: [])
    result = loop.run_once()
    assert any(event.kind == "entry_canceled" for event in result.events)
    assert not result.entries and not any(e.kind == "error" for e in result.events)
    assert not EquityPerformanceStore(ledger.path, "account").recovery_ids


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


# --- Extended-hours shorts ---------------------------------------------------------------


def _extended_short_loop(tmp_path, now, snapshots, broker=None, *, passed=True):
    from god_help_tradebot.screen import MarketSnapshot

    broker = broker or PaperBroker(10_000)
    broker.get_buying_power = lambda: broker.cash
    for symbol, price, change, low, high in snapshots:
        broker.last_quotes[symbol] = Quote(symbol, Decimal(str(price)) - Decimal("0.01"), Decimal(str(price)), Decimal(str(price)))
    provided = [MarketSnapshot(symbol=symbol, price=price, change_percent=change, volume=500_000, average_volume=100_000,
                               bid=price - 0.01, ask=price, day_low=low, day_high=high)
                for symbol, price, change, low, high in snapshots]
    config = BotConfig(daily_peak_mode=True, full_account_allocation=True, highest_score_priority=True, allow_shorts=True)
    return broker, MonitorLoop(broker, config, now_provider=lambda: now[0], allow_entries=True,
                               performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "account"),
                               snapshot_provider=lambda: provided,
                               confirmation=lambda *args, **kwargs: SimpleNamespace(score=0.9, passed=passed, signals_present=3))


@pytest.mark.parametrize("clock", ["05:00", "18:00"])
def test_main_fade_short_enters_pre_and_after_market_as_extended_limit(tmp_path, clock):
    now = [datetime.fromisoformat(f"2026-11-30T{clock}").replace(tzinfo=EASTERN)]
    broker, loop = _extended_short_loop(tmp_path, now, [("BDAI", 2.85, 40.0, 2.80, 3.50)])
    sessions = _record_sessions(broker)
    summary = loop.run_once()
    assert not summary.entries  # main entries still need two consecutive confirmation passes
    loop.run_once(summary)
    entry, = summary.entries
    assert (entry.side, entry.order_type, sessions) == (OrderSide.SHORT, OrderType.LIMIT, ["ALL"])
    assert entry.limit_price == Decimal("2.82")  # bid 2.84 less the 0.5% buffer, floored to the tick
    assert loop.exit_plans["BDAI"].direction == "short"
    assert any(event.kind == "entry" and "[fade]" in event.detail for event in summary.events)


def test_paradox_fallback_shorts_a_bullish_read_pre_market(tmp_path):
    now = [datetime(2026, 11, 30, 6, tzinfo=EASTERN)]
    broker, loop = _extended_short_loop(tmp_path, now, [("BULL", 5.0, 10.0, 4.5, 5.1)], passed=False)
    sessions = _record_sessions(broker)
    summary = loop.run_once()
    entry, = summary.entries
    assert (entry.side, entry.order_type, sessions) == (OrderSide.SHORT, OrderType.LIMIT, ["ALL"])
    assert [event.kind for event in summary.events if event.kind in ("paradox_fallback", "fallback_entry")] == [
        "paradox_fallback", "fallback_entry"]


def test_extended_short_rejections_pause_only_that_session_and_never_jam(tmp_path):
    class NoExtendedShorts(PaperBroker):
        def submit_order(self, symbol, side, quantity, order_type, **kwargs):
            if side is OrderSide.SHORT and kwargs.get("trading_session") != "CORE":
                raise RuntimeError("HTTP Status: 417, Code: OPENAPI_SIM_REJECTION, Message: short not allowed")
            return super().submit_order(symbol, side, quantity, order_type, **kwargs)

    now = [datetime(2026, 11, 30, 5, tzinfo=EASTERN)]
    fades = [(symbol, 2.85, 40.0, 2.80, 3.50) for symbol in ("AAA", "BBB", "CCC", "DDD")]
    broker, loop = _extended_short_loop(tmp_path, now, fades, NoExtendedShorts(10_000))
    events = []
    for _ in range(12):
        events += loop.run_once().events
        now[0] += timedelta(seconds=30)
    assert sorted(event.symbol for event in events if event.kind == "entry_blocked") == ["AAA", "BBB", "CCC"]
    assert [event.kind for event in events].count("extended_short_paused") == 1
    assert not loop._short_entry_open() and not loop.performance_store.data.get("submission_uncertain")
    now[0] = datetime(2026, 11, 30, 10, tzinfo=EASTERN)
    assert loop._short_entry_open()  # regular hours are never paused
    now[0] = datetime(2026, 11, 30, 17, tzinfo=EASTERN)
    assert loop._short_entry_open()  # after-hours starts with a clean slate
    now[0] = datetime(2026, 11, 30, 19, 59, tzinfo=EASTERN)
    assert not loop._short_entry_open()  # the shared 19:59 deadline ends short entries


# --- Overnight (20:00-04:00) buy-only session --------------------------------------------


@pytest.mark.parametrize("clock, session, windows", [
    ("2026-11-30T03:59", "CLOSED", (False, False, False, False, False)),  # Sunday night: no period
    ("2026-11-30T04:00", "ALL", (True, True, True, True, True)),
    ("2026-11-30T19:58", "ALL", (True, True, True, True, True)),
    ("2026-11-30T19:59", "ALL", (True, False, False, True, False)),  # shorts and plain longs end
    ("2026-11-30T20:00", "NIGHT", (True, False, False, True, False)),
    ("2026-12-01T03:58", "NIGHT", (True, False, False, True, False)),
    ("2026-12-01T03:59", "NIGHT", (False, False, False, False, False)),  # overnight holds are due
    ("2026-12-01T04:00", "ALL", (True, True, True, True, True)),  # the next period starts at once
    ("2026-12-04T20:00", "CLOSED", (False, False, False, False, False)),  # Friday: no overnight
    ("2026-11-25T20:00", "CLOSED", (False, False, False, False, False)),  # Thanksgiving eve
])
def test_entry_windows_follow_the_0400_to_0400_period(clock, session, windows):
    broker = PaperBroker(1000)
    broker.overnight_symbols = {"OVN"}
    now = datetime.fromisoformat(clock).replace(tzinfo=EASTERN)
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), now_provider=lambda: now)
    assert equity_order_session(now) == session
    assert (loop._market_open(), loop._regular_window_open(), loop._short_entry_open(),
            loop._long_entry_open("OVN"), loop._long_entry_open("PLAIN")) == windows


def test_overnight_eligible_long_holds_to_0359_while_shorts_and_plain_longs_go_at_1959(tmp_path):
    broker = PaperBroker(1000)
    broker.overnight_symbols = {"OVN"}
    broker.positions.update(OVN=Position(10, Decimal("10")), PLAIN=Position(10, Decimal("10")),
                            SHRT=Position(-10, Decimal("10")))
    for symbol in broker.positions:
        broker.last_quotes[symbol] = Quote(symbol, Decimal("9.99"), Decimal("10"), Decimal("10"))
    sessions = _record_sessions(broker)
    now = [datetime(2026, 11, 30, 19, 58, tzinfo=EASTERN)]
    store = StateStore(tmp_path / "state.json")
    plans = {"OVN": ExitPlan("OVN", 10, Decimal("13"), Decimal("9"), opened_day="2026-11-30", overnight_hold=True),
             "PLAIN": ExitPlan("PLAIN", 10, Decimal("13"), Decimal("9"), opened_day="2026-11-30"),
             "SHRT": ExitPlan("SHRT", 10, Decimal("7"), Decimal("11"), "short", opened_day="2026-11-30")}
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), exit_plans=plans, now_provider=lambda: now[0], state_store=store)
    summary = LoopSummary()
    loop._maybe_flatten(broker.positions, summary)
    assert not summary.exits
    now[0] = datetime(2026, 11, 30, 19, 59, tzinfo=EASTERN)
    loop._maybe_flatten(broker.positions, summary)
    assert sorted((order.symbol, order.side, order.order_type) for order in summary.exits) == [
        ("PLAIN", OrderSide.SELL, OrderType.LIMIT), ("SHRT", OrderSide.BUY, OrderType.LIMIT)]
    assert sessions == ["ALL", "ALL"]
    for clock in ("2026-11-30T20:00", "2026-11-30T23:00", "2026-12-01T03:58"):
        now[0] = datetime.fromisoformat(clock).replace(tzinfo=EASTERN)
        restored = MonitorLoop(broker, BotConfig(daily_peak_mode=True), state_store=store, now_provider=lambda: now[0])
        assert restored.exit_plans["OVN"].overnight_hold and not restored._at_flatten_time("OVN")
        loop._maybe_flatten(broker.positions, summary)
        assert len(summary.exits) == 2
    now[0] = datetime(2026, 12, 1, 3, 59, tzinfo=EASTERN)
    loop._maybe_flatten(broker.positions, summary)
    sell = summary.exits[-1]
    assert (sell.symbol, sell.side, sell.order_type, sessions[-1]) == ("OVN", OrderSide.SELL, OrderType.LIMIT, "NIGHT")
    assert any(event.kind == "eod_flatten" and "session=NIGHT" in event.detail for event in summary.events)


def test_ineligible_long_left_open_after_1959_waits_for_0400_instead_of_a_night_order():
    broker = PaperBroker(1000)
    broker.positions["PLAIN"] = Position(10, Decimal("10"))
    broker.last_quotes["PLAIN"] = Quote("PLAIN", Decimal("9.99"), Decimal("10"), Decimal("10"))
    sessions = _record_sessions(broker)
    now = [datetime(2026, 11, 30, 21, tzinfo=EASTERN)]
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True), now_provider=lambda: now[0],
                       exit_plans={"PLAIN": ExitPlan("PLAIN", 10, Decimal("13"), Decimal("9"), opened_day="2026-11-30")})
    summary = LoopSummary()
    loop._maybe_flatten(broker.positions, summary)
    assert not summary.exits and loop.exit_plans["PLAIN"].liquidation_requested
    now[0] = datetime(2026, 12, 1, 4, tzinfo=EASTERN)
    loop._maybe_flatten(broker.positions, summary)
    assert [(order.side, sessions[-1]) for order in summary.exits] == [(OrderSide.SELL, "ALL")]


def test_main_long_bought_overnight_flattens_at_0359_and_reserves_half_the_profit(tmp_path):
    from god_help_tradebot.screen import MarketSnapshot, ProfiledCandidate, RankedCandidate

    now = [datetime(2026, 11, 30, 21, tzinfo=EASTERN)]
    broker = PaperBroker(10_000)
    broker.overnight_symbols = {"OVN"}
    broker.get_buying_power = lambda: broker.cash
    sessions = _record_sessions(broker)
    quote = Quote("OVN", Decimal("5"), Decimal("5"), Decimal("5"))
    broker.last_quotes["OVN"] = quote
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True, full_account_allocation=True), now_provider=lambda: now[0],
                       performance_store=ledger, allow_entries=True, snapshot_provider=lambda: [],
                       confirmation=lambda *args, **kwargs: SimpleNamespace(passed=True, signals_present=3, score=0.9))
    summary = LoopSummary()
    snapshot = MarketSnapshot("OVN", 5, 2, 100000, 100000, 5, 5, 5, 5)
    loop._enter((ProfiledCandidate(RankedCandidate(snapshot, 0.9), "momentum"), False), summary)
    for _ in range(3):
        broker.process_quote(quote)
        loop.run_once(summary)
    assert {order.order_type for order in summary.entries} == {OrderType.LIMIT} and set(sessions) == {"NIGHT"}
    assert ledger.data["active"]["OVN"]["overnight_hold"] is True and broker.cash < 5
    assert "backup deadline 2026-12-01 03:59 Eastern (overnight-eligible hold)" in summary.events[0].detail
    for clock in ("2026-11-30T23:00", "2026-12-01T03:58"):
        now[0] = datetime.fromisoformat(clock).replace(tzinfo=EASTERN)
        assert not loop.run_once().exits
    quote = Quote("OVN", Decimal("5.50"), Decimal("5.52"), Decimal("5.51"))
    broker.last_quotes["OVN"] = quote
    now[0] = datetime(2026, 12, 1, 3, 59, tzinfo=EASTERN)
    sell, = loop.run_once().exits
    assert (sell.side, sell.order_type, sell.quantity, sessions[-1]) == (OrderSide.SELL, OrderType.LIMIT, 2000, "NIGHT")
    broker.process_quote(quote)
    events = loop.run_once().events
    trade, = ledger.data["trades"]
    assert (trade["realized_pnl_usd"], trade["overnight_hold"], trade["reserve_added_usd"]) == ("1000.00", True, "500.00")
    assert any(event.kind == "profit_reserve" for event in events)
    assert loop._account_value() == float(broker.cash - Decimal("500"))  # half the profit stays untouched


@pytest.mark.parametrize("rows, passed, expected", [
    # Paradox fallback at night: a bearish read is bought (never shorted), eligible symbols only.
    ([("BEAR", 5.0, -10.0, 4.95, 5.6), ("PLAIN", 5.0, -20.0, 4.95, 6.5)], False, ("BEAR", "paradox_fallback")),
    # A bullish fallback read would be shorted, and shorts are closed overnight: stand down.
    ([("BULL", 5.0, 10.0, 4.5, 5.1)], False, None),
])
def test_night_scan_is_buy_only_on_overnight_eligible_symbols(tmp_path, rows, passed, expected):
    broker = PaperBroker(10_000)
    broker.overnight_symbols = {"BEAR", "BULL"}
    now = [datetime(2026, 11, 30, 21, tzinfo=EASTERN)]
    broker, loop = _extended_short_loop(tmp_path, now, rows, broker, passed=passed)
    sessions = _record_sessions(broker)
    summary = loop.run_once()
    loop.run_once(summary)
    scan, = [event for event in summary.events if event.kind == "overnight_scan"]
    assert f"{len(broker.overnight_symbols & {row[0] for row in rows})}/{len(rows)}" in scan.detail
    assert all(order.side is OrderSide.BUY for order in summary.entries)
    if expected is None:
        assert not summary.entries and not sessions
        return
    entry, = summary.entries
    assert (entry.symbol, entry.order_type, sessions) == (expected[0], OrderType.LIMIT, ["NIGHT"])
    assert any(event.kind == expected[1] and "buying it instead" in event.detail for event in summary.events)
    assert loop.exit_plans[expected[0]].overnight_hold


def test_overnight_peak_grade_includes_overnight_bars():
    day = datetime(2026, 11, 30, tzinfo=EASTERN)
    rows = [dict(time=day.replace(hour=23).isoformat(), high=15, low=9, volume=10),
            dict(time=day.replace(hour=11).isoformat(), high=12, low=10, volume=10),
            dict(time=day.replace(hour=3).isoformat(), high=99, low=1, volume=10)]  # before 04:00: prior period
    calls = []

    def bars(*args, **kwargs):
        calls.append(kwargs)
        visible = [row for row in rows if datetime.fromisoformat(row["time"]).timestamp() * 1000 <= kwargs["end_time"]]
        return SimpleNamespace(status_code=200, json=lambda: {"result": [{"symbol": "TEST", "result": visible}]})

    broker = SimpleNamespace(session=SimpleNamespace(data_client=SimpleNamespace(
        market_data=SimpleNamespace(get_batch_history_bar=bars))))
    assert full_day_extremes(broker, "TEST", day.date(), overnight=True) == (Decimal("15"), Decimal("9"))
    assert calls[0]["trading_sessions"] == ["PRE", "RTH", "ATH", "OVN"]
    assert calls[0]["end_time"] == int(datetime(2026, 12, 1, 4, tzinfo=EASTERN).timestamp() * 1000) - 1
    calls.clear()
    assert full_day_extremes(broker, "TEST", day.date()) == (Decimal("12"), Decimal("10"))
    assert calls[0]["trading_sessions"] == ["PRE", "RTH", "ATH"]