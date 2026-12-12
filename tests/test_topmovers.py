"""Top Gainer / Top Loser add-on: archive, grading, persistent levels, research study, and inputs."""

import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from email.utils import format_datetime
from types import SimpleNamespace

import pytest

import god_help_tradebot.topmovers as topmovers
from god_help_tradebot import BotConfig, MonitorLoop
from god_help_tradebot.autoscreen import DESCENDING, discover_market_snapshots
from god_help_tradebot.broker import WebullSandboxBroker
from god_help_tradebot.config import STRATEGY_EPOCH, regular_session_strategy
from god_help_tradebot.monitor import LoopSummary
from god_help_tradebot.paper import OrderSide, OrderStatus, OrderType, PaperOrder
from god_help_tradebot.patterns import Bar, head_shoulders_score, inverse_head_shoulders_score
from god_help_tradebot.research import ExecutionController
from god_help_tradebot.schedule import EASTERN
from god_help_tradebot.screen import ProfiledCandidate
from god_help_tradebot.state import EquityPerformanceStore
from god_help_tradebot.topmovers import (
    MoverListArchive, apply_mover_levels, applicable_lists, capturable_day, capture_closed, capture_window,
    fetch_mover_lists, grade_trade, next_trading_day, run_top_mover_study,
)

MONDAY = date(2026, 11, 30)


def _at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=EASTERN)


def _trade(symbol="AAA", direction="long", opened=(10, 0), closed=(10, 30), day=MONDAY):
    return {"trade_id": symbol, "symbol": symbol, "direction": direction,
            "opened_at": _at(day, *opened).isoformat(), "closed_at": _at(day, *closed).isoformat()}


def _row(symbol, change, when="2026-11-30T19:59:00-05:00"):
    return {"symbol": symbol, "change_ratio": change, "price": 5.0, "last_trade_time": when}


def _close(ledger, number, symbol, now, *, fallback=False, opened=None, price="5", exit_price="6"):
    entry = PaperOrder(number * 2, symbol, OrderSide.BUY, 1, OrderType.MARKET,
                       status=OrderStatus.FILLED, fill_price=Decimal(price))
    ledger.track_order(entry, "ENTRY", fallback=fallback)
    ledger.record_fill(entry, "ENTRY", opened or now)
    exit_order = PaperOrder(number * 2 + 1, symbol, OrderSide.SELL, 1, OrderType.MARKET,
                            status=OrderStatus.FILLED, fill_price=Decimal(exit_price))
    ledger.record_fill(exit_order, "EXIT", now)
    return ledger.finalize({}, now, BotConfig(daily_peak_mode=True), 0.5)[0][0]


def _webull(screener) -> WebullSandboxBroker:
    broker = WebullSandboxBroker.__new__(WebullSandboxBroker)
    broker.session = SimpleNamespace(data_client=SimpleNamespace(screener=screener))
    return broker


class _Response:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


class _ListScreener:
    """Gainers/losers lists keyed by (side, rank_type); `status` forces an HTTP failure."""

    def __init__(self, lists, status=200):
        self.lists = lists
        self.status = status
        self.calls = []

    def list_gainers_losers(self, rank_type, category, sort_by, direction=None):
        side = "gainers" if direction == DESCENDING else "losers"
        self.calls.append(f"{side}:{rank_type}")
        return _Response({"data": self.lists.get(f"{side}:{rank_type}", [])}, self.status)

    def list_most_active(self, category, rank_type=None, sort_by=None, direction=None):
        return _Response({"data": []})


# --- Grading and the capture window ---------------------------------------------


def test_trades_are_graded_on_their_direction_list_across_the_sessions_they_held():
    lists = {
        "gainers:DAY_1": [_row("XXX", 0.9), _row("AAA", 0.4), _row("STALE", -0.01)],
        "gainers:PRE_MARKET": [_row("AAA", 0.2)] + [_row(f"P{i}", 0.1) for i in range(5)],
        "gainers:AFTER_MARKET": [_row(f"A{i}", 0.1) for i in range(6)] + [_row("LATE", 0.05)],
        "losers:DAY_1": [_row("L1", -0.5), _row("L2", -0.4), _row("L3", -0.3), _row("BBB", -0.2)],
    }
    premarket = _trade(opened=(8, 0), closed=(10, 30))
    assert applicable_lists(premarket) == ("DAY_1", "PRE_MARKET")
    assert grade_trade(premarket, lists) | {"lists": None} == {
        "status": "graded", "side": "gainers", "lists": None, "best_rank": 1, "best_list": "PRE_MARKET",
        "on_list": True, "top3": True, "rank_rules": topmovers.MOVER_RANK_RULES, "entered_in_band": False,
        "leaders": [{"rank": 1, "symbol": "XXX", "change_percent": 90.0, "start_price": 2.63, "price": 5.0},
                    {"rank": 2, "symbol": "AAA", "change_percent": 40.0, "start_price": 3.57, "price": 5.0}]}  # the wrong-way STALE row is excluded
    assert applicable_lists(_trade(opened=(10, 0), closed=(11, 0))) == ("DAY_1",)
    late = _trade("LATE", opened=(15, 30), closed=(19, 0))
    assert applicable_lists(late) == ("DAY_1", "AFTER_MARKET")
    assert (grade_trade(late, lists)["best_rank"], grade_trade(late, lists)["top3"]) == (7, False)
    short = grade_trade(_trade("BBB", "short"), lists)
    assert (short["side"], short["best_rank"], short["on_list"], short["top3"]) == ("losers", 4, True, False)
    assert grade_trade(_trade("STALE"), lists)["on_list"] is False  # listed against its direction


def test_premarket_pick_keeps_its_opening_board_rank_even_if_its_exit_is_late():
    day = date(2026, 11, 27)  # 13:00 close
    trade = {**_trade(opened=(4, 0), closed=(12, 58), day=day), "strategy": "premarket-v1"}
    lists = {"gainers:PRE_MARKET": [_row("AAA", 0.5)], "gainers:DAY_1": [_row("OTHER", 0.7)]}
    for closed in (_at(day, 12, 58), _at(day, 12, 59), _at(MONDAY, 9), _at(MONDAY, 17)):
        trade["closed_at"] = closed.isoformat()
        grade = topmovers.grade_trade(trade, lists)
        assert topmovers.trade_day(trade) == day
        assert tuple(grade["lists"]) == ("DAY_1", "PRE_MARKET")
        assert (grade["on_list"], grade["top3"], grade["best_rank"], grade["best_list"]) == (True, True, 1, "PRE_MARKET")
    trade.pop("strategy")
    assert topmovers.trade_day(trade) == MONDAY
    assert applicable_lists(trade) == ("DAY_1", "PRE_MARKET", "AFTER_MARKET")


def test_capture_window_spans_the_overnight_gap_weekends_and_early_closes():
    assert capturable_day(_at(MONDAY, 20, 4)) is None
    assert capturable_day(_at(MONDAY, 20, 5)) == MONDAY
    assert capturable_day(_at(MONDAY + timedelta(days=1), 3, 54)) == MONDAY
    assert capturable_day(_at(MONDAY + timedelta(days=1), 3, 55)) is None
    assert capturable_day(_at(date(2026, 12, 6), 12)) == date(2026, 12, 4)
    assert capture_window(date(2026, 11, 27))[0] == _at(date(2026, 11, 27), 17, 5)
    assert next_trading_day(date(2026, 12, 4)) == date(2026, 12, 7)
    assert not capture_closed(MONDAY, _at(MONDAY + timedelta(days=1), 3, 54))
    assert capture_closed(MONDAY, _at(MONDAY + timedelta(days=1), 3, 55))


def test_archive_captures_validated_final_lists_once(tmp_path):
    archive = MoverListArchive(tmp_path / "top_movers")
    good = {"gainers:DAY_1": [_row("AAA", 0.5)], "losers:DAY_1": [_row("ZZZ", -0.5)]}
    calls = []

    def fetch(broker):
        calls.append(broker)
        return good

    assert archive.capture(None, _at(MONDAY, 19, 0), fetch) is None and not calls
    stale = {key: [_row(row["symbol"], row["change_ratio"], "2026-11-27T16:59:00-05:00") for row in rows]
             for key, rows in good.items()}
    with pytest.raises(ValueError, match="2026-11-27 standings"):
        archive.capture(None, _at(MONDAY, 20, 30), lambda broker: stale)
    with pytest.raises(ValueError, match="empty"):
        archive.capture(None, _at(MONDAY, 20, 30), lambda broker: {"gainers:DAY_1": [], "losers:DAY_1": []})
    assert not archive.path(MONDAY).exists()
    assert archive.capture(None, _at(MONDAY, 20, 30), fetch) == MONDAY
    assert archive.load(MONDAY) == good
    assert archive.capture(None, _at(MONDAY, 21, 0), fetch) is None and len(calls) == 1
    archive.path(MONDAY).write_text(json.dumps({"day": "2026-12-01", "lists": good}), encoding="utf-8")
    assert archive.load(MONDAY) is None


def test_fetch_mover_lists_never_returns_a_partial_capture():
    lists = {"gainers:DAY_1": [_row("AAA", 0.5)], "losers:DAY_1": [_row("ZZZ", -0.5)]}
    fetched = fetch_mover_lists(_webull(_ListScreener(lists)))
    assert set(fetched) == {f"{side}:{name}" for side in ("gainers", "losers")
                            for name in ("DAY_1", "PRE_MARKET", "AFTER_MARKET")}
    assert fetched["gainers:DAY_1"] == [_row("AAA", 0.5) | {"price": 5.0}]
    with pytest.raises(ValueError, match="HTTP 500"):
        fetch_mover_lists(_webull(_ListScreener(lists, status=500)))
    with pytest.raises(RuntimeError, match="429"):
        fetch_mover_lists(_webull(_ListScreener(lists, status=429)))


def _moved(symbol, start, change, when="2026-11-30T19:59:00-05:00"):
    """A board row whose listed move started at `start`: board price = start * (1 + change)."""
    return {"symbol": symbol, "change_ratio": change, "price": round(start * (1 + change), 4), "last_trade_time": when}


@pytest.mark.parametrize("side, direction, sign", [("gainers", "long", 1), ("losers", "short", -1)])
def test_rows_are_ranked_by_where_their_move_started_before_top_three_and_leader_selection(side, direction, sign):
    rows = [_moved(symbol, start, (0.9 - i / 10) * sign) for i, (symbol, start) in enumerate(
        [("PENNY", 0.99), ("ABOVE", 20.01), ("LOW", 1), ("HIGH", 20), ("THIRD", 10), ("FOURTH", 11)])]
    lists = {f"{side}:DAY_1": rows}
    trade = _trade("THIRD", direction)
    result = grade_trade(trade, lists)
    assert (result["best_rank"], result["top3"]) == (3, True)
    assert [(row["symbol"], row["start_price"]) for row in result["leaders"]] == [
        ("LOW", 1.0), ("HIGH", 20.0), ("THIRD", 10.0), ("FOURTH", 11.0)]
    # A live rank is the place a candidate would be graded at if the bot entered it in the band now.
    assert topmovers.live_ranks(lists)[side] == {"PENNY": 1, "ABOVE": 1, "LOW": 1, "HIGH": 2, "THIRD": 3, "FOURTH": 4}
    # The bot entered ABOVE in the band, so it counts wherever its listed move started or finished.
    entered = grade_trade({**trade, "symbol": "ABOVE", "entry_average_price": "19.50"}, lists)
    assert (entered["best_rank"], entered["top3"], entered["entered_in_band"]) == (1, True, True)
    assert [row["symbol"] for row in entered["leaders"]][:2] == ["ABOVE", "LOW"]
    assert topmovers.placement_text(entered).endswith("; started $20.01, board $%.2f; entered at $1-$20"
                                                      % rows[1]["price"])
    # Entered above $20 and started above $20: not a $1-$20 mover.
    outside = grade_trade({**trade, "symbol": "ABOVE", "entry_average_price": "20.02"}, lists)
    assert not outside["on_list"] and outside["lists"]["DAY_1"]["start_price"] == 20.01
    assert topmovers.placement_text(outside) == "not listed"


def test_a_pick_locked_in_at_19_that_runs_to_38_is_a_hit_on_both_mover_loggers():
    board = [{"symbol": "GAPPER", "change_ratio": 2.0, "price": 66},     # started at $22: not a $1-$20 mover
             {"symbol": "RUNNER", "change_ratio": 1.0, "price": 38},     # started at $19
             {"symbol": "CROSSED", "change_ratio": 0.6, "price": 24},    # started at $15
             {"symbol": "PENNY", "change_ratio": 0.5, "price": 1.5},     # started at $1.00
             {"symbol": "SUB", "change_ratio": 0.25, "price": 1.2},      # started at $0.96
             {"symbol": "MID", "change_ratio": 0.2, "price": 6}]         # started at $5
    lists = {"gainers:DAY_1": board}
    result = grade_trade({**_trade("RUNNER"), "strategy": STRATEGY_EPOCH, "entry_average_price": "19.00"}, lists)
    assert (result["on_list"], result["top3"], result["best_rank"]) == (True, True, 1)
    assert result["lists"]["DAY_1"] == {"rank": 1, "change_percent": 100.0, "board_price": 38.0, "start_price": 19.0}
    assert topmovers.placement_text(result) == "#1 on DAY_1; started $19.00, board $38.00"
    assert [(row["symbol"], row["start_price"], row["price"]) for row in result["leaders"]] == [
        ("RUNNER", 19.0, 38.0), ("CROSSED", 15.0, 24.0), ("PENNY", 1.0, 1.5), ("MID", 5.0, 6.0)]
    assert grade_trade(_trade("CROSSED"), lists)["best_rank"] == 2
    assert grade_trade(_trade("GAPPER"), lists)["on_list"] is False
    assert topmovers.live_ranks(lists)["gainers"] == {"GAPPER": 1, "RUNNER": 1, "CROSSED": 2, "PENNY": 3, "SUB": 4, "MID": 4}


def test_a_short_entered_at_19_that_falls_below_5_is_a_hit_and_entries_outside_the_band_are_not():
    board = [{"symbol": "CRASH", "change_ratio": -0.8, "price": 5},      # started at $25
             {"symbol": "FADER", "change_ratio": -0.75, "price": 4.75},  # started at $19
             {"symbol": "DIP", "change_ratio": -0.5, "price": 0.6},      # started at $1.20, finished below $1
             {"symbol": "SLIDE", "change_ratio": -0.1, "price": 9}]      # started at $10
    lists = {"losers:DAY_1": board}
    fader = grade_trade({**_trade("FADER", "short"), "strategy": STRATEGY_EPOCH}, lists)
    assert (fader["side"], fader["best_rank"], fader["top3"], fader["entered_in_band"]) == ("losers", 1, True, True)
    assert [row["symbol"] for row in fader["leaders"]] == ["FADER", "DIP", "SLIDE"]
    assert grade_trade(_trade("SLIDE", "short"), lists)["best_rank"] == 3
    # The installed strategy enters only on an in-band bid, ask and last, so its pick counts after a $25 start.
    assert grade_trade({**_trade("CRASH", "short"), "strategy": STRATEGY_EPOCH}, lists)["best_rank"] == 1
    # Any other trade is judged by its actual average entry.
    assert grade_trade({**_trade("CRASH", "short"), "entry_average_price": "25"}, lists)["on_list"] is False
    filled = {**_trade("CRASH", "short"), "entry_notional": "1500", "entry_quantity": 100}
    assert (topmovers.entered_in_band(filled), grade_trade(filled, lists)["best_rank"]) == (True, 1)
    for bad in ({"entry_notional": "1500", "entry_quantity": 0}, {"entry_average_price": "NaN"}, {}):
        assert topmovers.entered_in_band({**_trade("CRASH", "short"), **bad}) is False


def test_missing_board_price_is_unknown_not_a_miss_or_promoted_rank(tmp_path):
    archive = MoverListArchive(tmp_path)
    priced = {"gainers:DAY_1": [_row("FIRST", 0.9), _row("AAA", 0.2)], "losers:DAY_1": [_row("ZZZ", -0.5)]}
    for bad in (None, 0, "NaN", "inf", "unknown"):
        partial = {**priced, "gainers:DAY_1": [_row("FIRST", 0.9) | {"price": bad}, _row("AAA", 0.2)]}
        assert grade_trade(_trade(), partial)["status"] == "unavailable"
        assert not topmovers.live_ranks(partial)["gainers"]
        with pytest.raises(ValueError, match="unrankable"):
            archive.capture(None, _at(MONDAY, 21), lambda _: partial)
    with pytest.raises(ValueError, match="unrankable"):
        archive.save(MONDAY, partial, _at(MONDAY, 21))
    archive.path(MONDAY).write_text(json.dumps({"day": MONDAY.isoformat(), "lists": partial}), encoding="utf-8")
    assert archive.load(MONDAY) is None
    assert archive.capture(None, _at(MONDAY, 21), lambda _: priced) == MONDAY
    assert archive.load(MONDAY) == priced


# --- Persistent review levels ---------------------------------------------------------


def _result(on_list, top3, rank=None):
    return {"status": "graded", "on_list": on_list, "top3": top3, "best_rank": rank,
            "rank_rules": topmovers.MOVER_RANK_RULES}


def test_win_batches_include_slipped_fills_in_both_tiers_but_not_legacy_positions(tmp_path):
    now = _at(MONDAY, 10)
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    ledger.start_daily_reviews(now)
    legacy = _close(ledger, 1, "LEGACY", now)
    legacy["strategy"] = "regular-trailing-v1"  # historical position flattened after the epoch boundary
    _close(ledger, 2, "OUT", now, price="20.01", exit_price="19")
    _close(ledger, 3, "PENNY", now, price=".99", exit_price=".50", fallback=True)
    assert [trade["symbol"] for trade in ledger.review_trades()] == ["OUT", "PENNY"]
    _close(ledger, 4, "LOW", now, price="1", exit_price=".99", fallback=True)
    _close(ledger, 5, "HIGH", now, price="20", exit_price="21")
    _close(ledger, 6, "OK", now)
    review, = ledger.data["reviews"]
    assert (review["main_wins"], review["fallback_trades"], review["wins"], review["cumulative_pnl_usd"]) == (2, 2, 2, "0.49")
    assert len(ledger.data["trades"]) == 6 and ledger.data["reviewed_count"] == 6
    ledger.ensure_top_movers(now)
    assert [trade["symbol"] for trade in ledger.top_mover_pending()] == ["OUT", "HIGH", "OK"]


def test_missed_reviews_raise_persistent_levels_that_passing_reviews_never_lower(tmp_path):
    now = _at(MONDAY, 10, 30)
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    ledger.start_daily_reviews(now)
    trades = [_close(ledger, number, f"S{number}", now) for number in range(1, 12)]
    fallback = _close(ledger, 20, "FB", now, fallback=True)
    ledger.ensure_top_movers(now)
    assert [trade["symbol"] for trade in ledger.top_mover_pending()] == [f"S{n}" for n in range(1, 12)]
    assert ledger.record_top_mover(fallback, _result(True, True, 1), now) == []

    first = [_result(True, True, 1), _result(True, True, 2), _result(True, False, 9),
             _result(False, False), _result(False, False)]
    reviews = []
    for trade, result in zip(trades[:5], first):
        reviews += ledger.record_top_mover(trade, result, now)
    assert [(review["kind"], review["wins"], review["level"]) for review in reviews] == [("list", 3, 1), ("top3", 2, 1)]
    assert reviews[0]["ranks"] == [1, 2, 9, None, None]

    ledger.record_top_mover(trades[5], {"status": "unavailable", "best_rank": None}, now)
    assert ledger.raise_top_mover_floor("list", 3, now, "in-sample companion") is False
    reviews = []
    for trade in trades[6:11]:
        reviews += ledger.record_top_mover(trade, _result(True, True, 1), now)
    assert [(review["kind"], review["wins"], review["through_trade"]) for review in reviews] == [("list", 5, 10), ("top3", 5, 10)]

    reloaded = EquityPerformanceStore(ledger.path, "account")
    assert (reloaded.top_mover_level("list"), reloaded.top_mover_level("top3")) == (1, 1)
    assert reloaded.top_mover_pending() == []
    reloaded.data["top_movers"]["results"]["unknown-trade"] = _result(True, True, 1)
    reloaded.save()
    with pytest.raises(RuntimeError, match="reconcile"):
        EquityPerformanceStore(ledger.path, "account")


def test_grading_starts_with_the_newest_gradable_day(tmp_path):
    friday, monday = _at(date(2026, 11, 27), 10), _at(MONDAY, 10)
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    ledger.start_daily_reviews(friday)
    _close(ledger, 1, "OLD", friday)
    _close(ledger, 2, "NEW", monday)
    section = ledger.ensure_top_movers(_at(MONDAY, 21))
    assert section["trade_offset"] == 1
    assert [trade["symbol"] for trade in ledger.top_mover_pending()] == ["NEW"]
    assert ledger.ensure_top_movers(_at(MONDAY, 22)) is section


def test_levels_leave_the_roster_untouched_at_zero_and_tighten_by_live_rank(tmp_path):
    ranks = [None, 120, 5, 60, 2]
    assert apply_mover_levels(ranks, lambda rank: rank, 0, 0) is ranks
    assert apply_mover_levels(ranks, lambda rank: rank, 1, 0) == [120, 5, 60, 2, None]
    assert apply_mover_levels(ranks, lambda rank: rank, 0, 1) == [2, 5, 60, 120, None]
    assert apply_mover_levels(ranks, lambda rank: rank, 2, 0) == [120, 5, 60, 2]
    assert apply_mover_levels(ranks, lambda rank: rank, 3, 2) == [2, 5]
    assert apply_mover_levels(ranks, lambda rank: rank, 0, 4) == [2, 5]

    def item(profile, gainer=None, loser=None):
        snapshot = SimpleNamespace(gainer_rank=gainer, loser_rank=loser)
        return ProfiledCandidate(SimpleNamespace(snapshot=snapshot, score=1.0), profile)

    roster = [item("momentum"), item("fade", gainer=1), item("loser", loser=3), item("prepop", gainer=40)]
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    loop = MonitorLoop(SimpleNamespace(), BotConfig(daily_peak_mode=True), performance_store=ledger)
    assert loop._apply_mover_levels(roster) is roster
    now = _at(MONDAY, 10)
    ledger.ensure_top_movers(now)
    for i in range(10):  # two actual batches missed top 3; both passed list placement
        ledger.record_top_mover(_close(ledger, i, f"S{i}", now), _result(True, False, 7), now)
    assert [entry.profile for entry in loop._apply_mover_levels(roster)] == ["loser", "prepop"]
    loop.config = BotConfig(daily_peak_mode=False)
    assert loop._apply_mover_levels(roster) is roster


# --- Live ranks on discovered candidates ----------------------------------------------


def test_discovery_attaches_the_live_session_ranks():
    lists = {
        "gainers:DAY_1": [_row("AAA", 0.3), _row("BBB", 0.2)],
        "gainers:MIN_5": [_row("BBB", 0.05)],
        "gainers:PRE_MARKET": [_row("DDD", 0.4), _row("AAA", 0.1)],
        "losers:DAY_1": [_row("CCC", -0.2)],
        "losers:PRE_MARKET": [_row("EEE", -0.3), _row("CCC", -0.1)],
    }
    broker = _webull(_ListScreener(lists))
    config = BotConfig()

    def ranks(now, shorts=True):
        result = discover_market_snapshots(broker, config, allow_shorts=shorts, allow_price_fallback=True, now=now)
        return {snapshot.symbol: (snapshot.gainer_rank, snapshot.loser_rank) for snapshot in result.snapshots}

    # The PRE_MARKET lists are scanned only before the open (the 09:25 pre-open scan), so DDD and EEE are not
    # discovered during the core session.
    assert ranks(_at(MONDAY, 11)) == {"AAA": (1, None), "BBB": (1, None), "CCC": (None, 1)}
    # The pre-open scan ranks candidates on today's PRE_MARKET lists, and Top Losers feed the short candidates.
    assert ranks(_at(MONDAY, 9, 25)) == {"AAA": (2, None), "BBB": (None, None), "CCC": (None, 2), "DDD": (1, None),
                                         "EEE": (None, 1)}
    assert "EEE" not in ranks(_at(MONDAY, 9, 25), shorts=False)
    assert set(ranks(None).values()) == {(None, None)}


def test_limited_discovery_ranks_full_priced_board_before_budget_and_scan_width():
    rows = [_row("TOO_HIGH", 0.8) | {"price": 40}, _row("ABOVE_BUDGET", 0.5) | {"price": 20}, _row("AAA", 0.2)]
    config = regular_session_strategy(BotConfig(screener_list_limit=1))
    broker = _webull(_ListScreener({"gainers:DAY_1": rows}))
    pick, = discover_market_snapshots(broker, config, allow_shorts=False, now=_at(MONDAY, 10),
                                      allow_price_fallback=True, buying_power=8).snapshots
    assert (pick.symbol, pick.gainer_rank, pick.mover_rank_rules) == ("AAA", 2, topmovers.MOVER_RANK_RULES)


# --- Monitor review loop ----------------------------------------------------------------


def _review_loop(tmp_path, screener, clock):
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    loop = MonitorLoop(_webull(screener), BotConfig(daily_peak_mode=True), performance_store=ledger,
                       mover_archive=MoverListArchive(tmp_path / "top_movers"), now_provider=lambda: clock[0])
    return ledger, loop


def _review(loop):
    summary = LoopSummary()
    loop._mover_review_at = None
    loop._review_top_movers(summary)
    return summary.events


def test_monitor_archives_final_lists_then_grades_main_trades(tmp_path):
    clock = [_at(MONDAY, 19)]
    screener = _ListScreener({"gainers:DAY_1": [_row("XXX", 0.9), _row("YYY", 0.8), _row("AAA", 0.4)],
                              "losers:DAY_1": [_row("ZZZ", -0.5)]})
    ledger, loop = _review_loop(tmp_path, screener, clock)
    ledger.start_daily_reviews(_at(MONDAY, 10))
    trade = _close(ledger, 1, "AAA", _at(MONDAY, 10, 30))
    _close(ledger, 2, "FB", _at(MONDAY, 11), fallback=True)

    assert _review(loop) == [] and screener.calls == []
    clock[0] = _at(MONDAY, 20, 30)
    events = _review(loop)
    assert [(event.kind, event.symbol) for event in events] == [
        ("top_mover_capture", "market"), ("top_mover_result", "AAA"), ("top3_mover_result", "AAA")]
    assert events[1].detail == "long 2026-11-30: $1-$20-start Top Gainer list hit (#3 on DAY_1; started $3.57, board $5.00)"
    assert events[2].detail == "long 2026-11-30: $1-$20-start Top Gainer top 3 hit (#3 on DAY_1; started $3.57, board $5.00)"
    assert len(screener.calls) == 6
    result = ledger.data["top_movers"]["results"][trade["trade_id"]]
    assert (result["status"], result["best_rank"], result["top3"]) == ("graded", 3, True)
    summary = LoopSummary()
    loop._review_top_movers(summary)  # throttled to one pass per five minutes
    assert summary.events == [] and len(screener.calls) == 6


def test_a_trade_carried_past_the_close_is_graded_on_the_lists_of_the_day_it_opened(tmp_path):
    tuesday = MONDAY + timedelta(days=1)
    clock = [_at(MONDAY, 20, 30)]
    screener = _ListScreener({"gainers:DAY_1": [_row("HELD", 0.9)], "losers:DAY_1": [_row("ZZZ", -0.5)]})
    ledger, loop = _review_loop(tmp_path, screener, clock)
    ledger.start_daily_reviews(_at(MONDAY, 10))
    assert [(event.kind, event.symbol) for event in _review(loop)] == [("top_mover_capture", "market")]
    clock[0] = _at(tuesday, 9, 40)  # the carried position is only flattened at the next open
    held = _close(ledger, 1, "HELD", _at(tuesday, 9, 31), opened=_at(MONDAY, 10))
    assert (held["strategy"], topmovers.trade_day(held), applicable_lists(held)) == (STRATEGY_EPOCH, MONDAY, ("DAY_1",))
    events = _review(loop)
    assert [(event.kind, event.symbol) for event in events] == [("top_mover_result", "HELD"), ("top3_mover_result", "HELD")]
    assert events[0].detail == "long 2026-11-30: $1-$20-start Top Gainer list hit (#1 on DAY_1; started $2.63, board $5.00)"
    result = ledger.data["top_movers"]["results"][held["trade_id"]]
    assert (result["status"], result["best_rank"], result["day"]) == ("graded", 1, MONDAY.isoformat())
    assert ledger.top_mover_pending() == []


def test_monitor_excludes_a_day_whose_lists_were_never_archived(tmp_path):
    clock = [_at(MONDAY, 19)]
    screener = _ListScreener({}, status=500)
    ledger, loop = _review_loop(tmp_path, screener, clock)
    ledger.start_daily_reviews(_at(MONDAY, 10))
    trade = _close(ledger, 1, "AAA", _at(MONDAY, 10, 30))
    _review(loop)
    clock[0] = _at(MONDAY, 20, 30)
    assert [event.kind for event in _review(loop)] == ["top_mover_capture_wait"]
    screener.status = 429
    with pytest.raises(RuntimeError, match="429"):
        _review(loop)
    clock[0] = _at(MONDAY + timedelta(days=1), 4, 30)
    assert [event.kind for event in _review(loop)] == ["top_mover_unavailable"]
    assert ledger.data["top_movers"]["results"][trade["trade_id"]]["status"] == "unavailable"
    assert ledger.top_mover_pending() == []


def test_monitor_logs_unavailable_grade_when_board_price_is_missing(tmp_path, monkeypatch):
    ledger, loop = _review_loop(tmp_path, _ListScreener({}), [_at(MONDAY, 21)])
    ledger.start_daily_reviews(_at(MONDAY, 10))
    trade = _close(ledger, 1, "AAA", _at(MONDAY, 10, 30))
    # Exercise the grader's unavailable result, not the separate missing-archive path.
    monkeypatch.setattr(loop.mover_archive, "load", lambda day: {
        "gainers:DAY_1": [{"symbol": "UNKNOWN", "change_ratio": 0.9}, _row("AAA", 0.5)],
    })
    event, = _review(loop)
    assert (event.kind, event.symbol) == ("top_mover_unavailable", "AAA")
    assert "unrankable $1-$20 start board" in event.detail and "excluded from the 4/5 reviews" in event.detail
    result = ledger.data["top_movers"]["results"][trade["trade_id"]]
    assert result["status"] == "unavailable" and "on_list" not in result
    assert not ledger.top_mover_pending()


def test_investigation_text_names_the_real_leaders_and_the_adjustment_in_force():
    leaders = [{"rank": 1, "symbol": "XXX", "change_percent": 90.0, "relative_volume": 6.2},
               {"rank": 2, "symbol": "YYY", "change_percent": 12.5},
               {"rank": 3, "symbol": "ZZZ", "change_percent": 8.0, "relative_volume": 1.1},
               {"rank": 4, "symbol": "WWW", "change_percent": 7.0}]
    line = {"symbol": "AAA", "direction": "long", "day": "2026-11-30", "rank": 40, "leaders": leaders}
    assert topmovers.investigation_text(line, {"kind": "list", "level": 2}) == (
        "long 2026-11-30: finished #40; the list was actually led by #1 XXX +90.0% on 6.2x relative volume; "
        "#2 YYY +12.5%; #3 ZZZ +8.0% on 1.1x relative volume; #4 WWW +7.0% (XXX: volume surge + outsized move). "
        "Adjustment now in force (level 2/4, persistent): main candidates must hold a live rank within the top 200.")
    assert topmovers.investigation_text({**line, "rank": None, "direction": "short"}, {"kind": "top3", "level": 3}) == (
        "short 2026-11-30: was not on the list; the list was actually led by #1 XXX +90.0% on 6.2x relative volume; "
        "#2 YYY +12.5%; #3 ZZZ +8.0% on 1.1x relative volume (XXX: volume surge + outsized move). "
        "Adjustment now in force (level 3/4, persistent): main candidates are ordered by their live board rank "
        "and must hold a live rank within the top 25.")
    bare = {"symbol": "AAA", "direction": "long", "day": "2026-11-30", "rank": None}
    assert topmovers.investigation_text(bare, {"kind": "list", "level": 1}) == (
        "long 2026-11-30: was not on the list; the list's leaders were not recorded. Adjustment now in force "
        "(level 1/4, persistent): main candidates already on a live board now rank ahead of unlisted ones.")
    for level in (2, 3, 4):  # the wording can never drift from the cutoffs apply_mover_levels really enforces
        assert f"top {topmovers.rank_cutoff(level, 0)}" in topmovers.adjustment_text("list", level)
        assert f"top {topmovers.rank_cutoff(0, level)}" in topmovers.adjustment_text("top3", level)


def test_a_missed_review_investigates_the_real_leaders_and_the_adjustment_persists(tmp_path):
    clock = [_at(MONDAY, 20, 30)]
    board = [_row("RANK1", 0.40) | {"relative_volume_10d": 6.0}, _row("L2", 0.12), _row("L3", 0.10),
             _row("L4", 0.09), _row("MID1", 0.08), _row("MID2", 0.07)]
    screener = _ListScreener({"gainers:DAY_1": board, "losers:DAY_1": [_row("ZZZ", -0.5)]})
    ledger, loop = _review_loop(tmp_path, screener, clock)
    ledger.start_daily_reviews(_at(MONDAY, 10))
    for number, symbol in enumerate(("RANK1", "MID1", "MID2", "OUT1", "OUT2"), start=1):
        _close(ledger, number, symbol, _at(MONDAY, 10, number))
    events = _review(loop)
    assert [(event.kind, event.symbol) for event in events[-8:]] == [
        ("top_mover_review", "account"),
        ("top_mover_investigation", "OUT1"), ("top_mover_investigation", "OUT2"),
        ("top3_mover_review", "account"),
        ("top3_mover_investigation", "MID1"), ("top3_mover_investigation", "MID2"),
        ("top3_mover_investigation", "OUT1"), ("top3_mover_investigation", "OUT2")]
    detail = {(event.kind, event.symbol): event.detail for event in events}
    assert detail[("top_mover_review", "account")] == (
        "3/5 main trades finished on their Top Gainer/Loser list; target 4/5; level 1/4 (persistent); "
        "symbols=RANK1,MID1,MID2,OUT1,OUT2 ranks=[1, 5, 6, None, None]")
    assert detail[("top3_mover_review", "account")].startswith("1/5 main trades finished top 3 on their list; target 4/5;")
    assert detail[("top_mover_investigation", "OUT1")] == (
        "long 2026-11-30: was not on the list; the list was actually led by #1 RANK1 +40.0% from $3.57 to $5 on 6.0x relative volume; "
        "#2 L2 +12.0% from $4.46 to $5; #3 L3 +10.0% from $4.55 to $5; #4 L4 +9.0% from $4.59 to $5; "
        "#5 MID1 +8.0% from $4.63 to $5 (RANK1: volume surge + outsized move). "
        "Adjustment now in force (level 1/4, persistent): main candidates already on a live board now rank ahead of unlisted ones.")
    assert detail[("top3_mover_investigation", "MID1")] == (
        "long 2026-11-30: finished #5; the list was actually led by #1 RANK1 +40.0% from $3.57 to $5 on 6.0x relative volume; "
        "#2 L2 +12.0% from $4.46 to $5; #3 L3 +10.0% from $4.55 to $5 (RANK1: volume surge + outsized move). Adjustment now in force "
        "(level 1/4, persistent): main candidates are ordered by their live board rank.")
    reloaded = EquityPerformanceStore(ledger.path, "account")
    assert (reloaded.top_mover_level("list"), reloaded.top_mover_level("top3")) == (1, 1)


def test_review_events_reach_their_own_log_files():
    from god_help_tradebot.monitor import LoopEvent
    from god_help_tradebot.runner import _log_events

    written = {channel: [] for channel in ("win", "peak", "top_mover", "top3")}
    loggers = {channel: SimpleNamespace(info=lambda *args, channel=channel: written[channel].append(args[1]))
               for channel in written}
    summary = LoopSummary()
    for kind in ("top_mover_capture", "top_mover_result", "top_mover_investigation", "top3_mover_result", "top3_mover_review",
                 "top_mover_study_advisory", "top3_mover_study_advisory", "main_peak_result", "trade_completed"):
        summary.events.append(LoopEvent(kind, "AAA", "detail"))
    _log_events(SimpleNamespace(info=lambda *args: None, warning=lambda *args: None), summary, 0, loggers)
    assert written["top_mover"] == ["top_mover_capture", "top_mover_result", "top_mover_investigation", "top_mover_study_advisory"]
    assert written["top3"] == ["top3_mover_result", "top3_mover_review", "top3_mover_study_advisory"]
    assert written["peak"] == ["main_peak_result"]  # the peak study owns its own grades
    assert written["win"] == ["trade_completed"]


# --- Research backtest ------------------------------------------------------------------


def _snapshot(symbol, change, gainer_rank=None):
    return {"symbol": symbol, "price": 5.0, "change_percent": change, "volume": 1_000_000, "average_volume": 100_000,
            "bid": 4.99, "ask": 5.01, "day_low": 4.0, "day_high": 5.2, "gainer_rank": gainer_rank, "loser_rank": None,
            "mover_rank_rules": topmovers.MOVER_RANK_RULES}


def _record_day(data_dir, day):
    archive = MoverListArchive(data_dir / "top_movers")
    archive.save(day, {"gainers:DAY_1": [_row("AAA", 0.5), _row("CCC", 0.4)], "losers:DAY_1": [_row("ZZZ", -0.3)],
                       "gainers:PRE_MARKET": [], "losers:PRE_MARKET": []},
                 _at(day, 20, 30))
    steps = [{"time": _at(day, hour, minute).isoformat(), "quotes": [],
              "snapshots": [_snapshot("BBB", 40.0), _snapshot("AAA", 30.0, gainer_rank=4)]}
             # Only 09:00, 09:06 and 15:58 count: 08:59 precedes the pre-open scan, 09:02 is inside the 5-minute
             # sampling gap, and 15:59 (the closing-minute exit) and 21:00 are outside the scan window
             for hour, minute in ((8, 59), (9, 0), (9, 2), (9, 6), (15, 58), (15, 59), (21, 0))]
    (data_dir / f"{day.isoformat()}.jsonl").write_text("".join(json.dumps(step) + "\n" for step in steps), encoding="utf-8")


def test_research_study_recommends_levels_only_with_enough_better_days(tmp_path, monkeypatch):
    def roster(snapshots, config, shorts):
        ordered = sorted(snapshots, key=lambda snapshot: -snapshot.change_percent)
        return [ProfiledCandidate(SimpleNamespace(snapshot=snapshot, score=snapshot.change_percent), "momentum")
                for snapshot in ordered]

    monkeypatch.setattr(topmovers, "_study_roster", roster)
    days = [MONDAY]
    while len(days) < 10:
        days.append(next_trading_day(days[-1]))
    for day in days[:9]:
        _record_day(tmp_path, day)
    now = _at(days[-1], 21)
    cache = tmp_path / "research" / "cache.json"

    study = run_top_mover_study(tmp_path, BotConfig(), now=now, cache_path=cache)
    baseline = study["baseline"]
    assert (baseline["days_with_picks"], baseline["steps"], baseline["picks"], baseline["top3_rate"]) == (9, 27, 27, 0.0)
    best = next(item for item in study["combos"] if (item["list_level"], item["top3_level"]) == (0, 1))
    assert (best["top3_rate"], best["list_rate"], best["coverage"]) == (1.0, 1.0, 1.0)
    assert (study["recommended"], study["reason"]) == (None, "insufficient_data")
    assert study["final_top3_rate_by_live_rank"]["gainers"]["4-10"] == {"observations": 27, "finished_top3": 27, "rate": 1.0}
    assert study["final_top3_rate_by_live_rank"]["gainers"]["unranked"]["finished_top3"] == 0

    scanned = []
    real_study_day = topmovers._study_day
    monkeypatch.setattr(topmovers, "_study_day", lambda path, *args: scanned.append(path.stem) or real_study_day(path, *args))
    _record_day(tmp_path, days[-1])
    study = run_top_mover_study(tmp_path, BotConfig(), now=now, cache_path=cache)
    assert scanned == [days[-1].isoformat()]  # finished days come from the cache
    assert (study["recommended"], study["reason"]) == ({"list": 0, "top3": 1}, "improves_top3_capture")
    assert study["advisory_only"] and study["validation"] == "in_sample_no_holdout"
    json.dumps(study, allow_nan=False)


def test_study_does_not_convert_legacy_global_ranks_into_band_evidence(tmp_path):
    _record_day(tmp_path, MONDAY)
    path = tmp_path / f"{MONDAY.isoformat()}.jsonl"
    steps = [json.loads(line) for line in path.read_text().splitlines()]
    for step in steps:
        for row in step["snapshots"]:
            del row["mover_rank_rules"]
    path.write_text("".join(json.dumps(step) + "\n" for step in steps))
    report = run_top_mover_study(tmp_path, BotConfig(), now=_at(MONDAY, 21))
    assert (report["ranked_steps"], report["recommended"], report["baseline"]["picks"]) == (0, None, 0)


def test_current_in_sample_recommendations_are_reported_but_cannot_raise_live_levels(tmp_path):
    root = tmp_path / "research"
    root.mkdir()
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "account")
    ledger.start_daily_reviews(_at(MONDAY, 10))
    ledger.ensure_top_movers(_at(MONDAY, 10))["research_floor"]["list"] = 3  # never live authority, even after restart
    ledger.save()
    loop = SimpleNamespace(performance_store=ledger, config=regular_session_strategy(BotConfig()))
    study = {"version": 2, "fingerprint": topmovers.study_fingerprint(loop.config),
             "generated_at": "2026-11-30T21:00:00-05:00", "recommended": {"list": 2, "top3": 1},
             "baseline": {"top3_rate": 0.1}, "combos": [{"list_level": 2, "top3_level": 1, "top3_rate": 0.4, "days_with_picks": 12}]}
    (root / "top-mover-study.json").write_text(json.dumps(study), encoding="utf-8")
    controller = ExecutionController(root)
    summary = LoopSummary()
    controller.sync_top_mover_floor(loop, summary)
    assert not summary.events  # an older study version cannot steer the current picks
    study["version"] = topmovers.STUDY_VERSION
    (root / "top-mover-study.json").write_text(json.dumps(study), encoding="utf-8")
    controller._mover_sync_at = None
    controller.sync_top_mover_floor(loop, summary)
    assert [event.kind for event in summary.events] == ["top_mover_study_advisory", "top3_mover_study_advisory"]
    assert all("no holdout or live level change" in event.detail for event in summary.events)
    controller._mover_sync_at = None
    controller.sync_top_mover_floor(loop, summary)
    assert len(summary.events) == 2
    reloaded = EquityPerformanceStore(ledger.path, "account")
    assert (reloaded.top_mover_level("list"), reloaded.top_mover_level("top3")) == (0, 0)


# --- Inputs: patterns, news, market tape ------------------------------------------------------


def _bars(closes):
    return [Bar(str(index), close, close + 0.2, close - 0.2, close, 1000) for index, close in enumerate(closes)]


def test_head_and_shoulders_need_a_completed_neckline_break():
    top = [100, 101, 102, 103, 102, 101, 100, 102, 104, 106, 104, 102, 100, 101, 102, 103, 102, 100, 98, 97]
    assert head_shoulders_score(_bars(top)) > 0
    assert inverse_head_shoulders_score(_bars([200 - close for close in top])) > 0
    assert head_shoulders_score(_bars(top[:-3] + [101, 101, 101])) == 0  # neckline still holding
    assert head_shoulders_score(_bars(list(range(100, 120)))) == 0
    assert inverse_head_shoulders_score(_bars(list(range(100, 120)))) == 0


def test_news_and_market_backdrop_fall_back_to_rss_when_alpha_vantage_refuses(monkeypatch):
    import god_help_tradebot.news as news
    from god_help_tradebot.worldnews import fetch_market_news

    published = format_datetime(datetime.now(timezone.utc) - timedelta(hours=1))
    feed = ("<rss><channel>"
            f"<item><title>Shares surge after FDA approval</title><pubDate>{published}</pubDate></item>"
            f"<item><title>Analysts upgrade stock on record profit</title><pubDate>{published}</pubDate></item>"
            "</channel></rss>").encode()
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        if url == news.RSS_ENDPOINT:
            return SimpleNamespace(content=feed, raise_for_status=lambda: None)
        return SimpleNamespace(json=lambda: {"Information": "premium endpoint"}, raise_for_status=lambda: None)

    monkeypatch.setattr(news, "_NEWS_CACHE", {})
    monkeypatch.setattr("god_help_tradebot.news.requests.get", get)
    report = news.fetch_news_sentiment("AAA", api_key="k")
    assert (report.source, report.article_count, report.bullish) == ("yahoo_rss", 2, 2)
    assert report.score > 0.5
    assert news._SOURCE_STATE["av_blocked_until"] > datetime.now().timestamp()
    market = fetch_market_news(api_key="k", use_cache=False)
    assert (market.source, market.article_count) == ("yahoo_rss", 2) and market.score > 0.5
    assert calls == [news.NEWS_ENDPOINT, news.RSS_ENDPOINT, news.RSS_ENDPOINT]


def test_hostile_broad_tape_raises_the_entry_bar_only_against_the_trade(monkeypatch):
    import god_help_tradebot.confirm as confirm

    monkeypatch.setattr(confirm, "capital_flow_score", lambda *args: (0.6, None, 0))
    monkeypatch.setattr(confirm, "analyst_rating_score", lambda *args: (0.6, None))
    monkeypatch.setattr(confirm, "_bear_flow_score", lambda *args: (0.6, None, 0))
    monkeypatch.setattr(confirm, "_bear_rating_score", lambda *args: (0.6, None))
    kwargs = dict(include_news=False, include_patterns=False)
    score = confirm.confirm_candidate(None, "TEST", **kwargs).score
    for check, hostile, friendly in ((confirm.confirm_candidate, "down", "up"),
                                     (confirm.confirm_candidate_bearish, "up", "down")):
        assert check(None, "TEST", min_score=score - 0.01, **kwargs).passed
        assert check(None, "TEST", min_score=score - 0.01, market_tape=friendly, **kwargs).passed
        report = check(None, "TEST", min_score=score - 0.01, market_tape=hostile, **kwargs)
        assert (report.passed, report.market_tape) == (False, hostile)


def test_monitor_tape_needs_spy_and_qqq_to_agree_and_only_main_entries_use_it(monkeypatch):
    import god_help_tradebot.patterns as patterns

    trends = {"SPY": "up", "QQQ": "up"}
    monkeypatch.setattr(patterns, "trend_direction", lambda broker, symbol: trends[symbol])
    loop = MonitorLoop(SimpleNamespace(), BotConfig())
    assert loop._market_tape() == "up"
    trends["QQQ"] = "down"
    assert loop._market_tape() == "up"  # cached for five minutes
    loop._market_tape_at = None
    assert loop._market_tape() is None

    seen = []
    loop.confirmation = lambda symbol: None
    loop._confirm = lambda symbol, direction="bullish": seen.append(loop._tape_check) or SimpleNamespace(score=0.9, passed=True)
    loop.config = BotConfig(require_double_confirmation=False)
    assert loop._passes_confirmation("AAA", LoopSummary(), tape=True)
    assert loop._passes_confirmation("AAA", LoopSummary())
    assert seen == [True, False] and loop._tape_check is False
