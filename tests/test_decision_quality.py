"""Decision-time execution and independent latency comparisons."""
from datetime import date, timedelta
from decimal import Decimal

import pytest
import recorded_days as rd
from test_exits import assert_bracketed
from test_joint_research import metric

from god_help_tradebot.backtest import run_research_backtest
from god_help_tradebot.config import BotConfig, regular_session_strategy
from god_help_tradebot.decision_trace import DecisionTrace
from god_help_tradebot.fallback import FallbackPick
from god_help_tradebot.monitor import LoopSummary, MonitorLoop
from god_help_tradebot.paper import OrderSide, PaperBroker, Quote
from god_help_tradebot.recorded_history import RecordedStore
from god_help_tradebot.recorder import SessionRecorder
from god_help_tradebot.research import acceptable
from god_help_tradebot.screen import MarketSnapshot
from god_help_tradebot.shadow_replay import delay_study, simulate_delays
from god_help_tradebot.state import EquityPerformanceStore

DAY = date(2026, 12, 15)
NOW = rd.at(DAY, "11:00:00")
CFG = regular_session_strategy(BotConfig())


def quote(bid, ask, now=NOW, bid_size=31, ask_size=23):
    return Quote("AAA", Decimal(str(bid)), Decimal(str(ask)), Decimal(str(bid)),
                 Decimal(bid_size), Decimal(ask_size), asof=now)


@pytest.mark.parametrize("short", [True, False])
def test_depth_does_not_cap_initial_or_followup_request(tmp_path, short):
    clock = [NOW]
    broker = PaperBroker(10000)
    broker.get_buying_power = lambda: broker.cash
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "paper")
    recorder = SessionRecorder(tmp_path / "data")
    snap = MarketSnapshot(**{**rd.snapshot_row("AAA", 10, 300000), "change_percent": -5 if short else 5})
    loop = MonitorLoop(broker, CFG, recorder=recorder, snapshot_provider=lambda: [snap],
                       performance_store=ledger, allow_entries=True, allow_shorts=True, now_provider=lambda: clock[0])
    first = quote(10, 10)
    broker.process_quote(first)
    poll = loop.run_once()
    entry, = poll.entries
    assert entry.side is (OrderSide.SHORT if short else OrderSide.BUY)
    assert entry.quantity == 980
    assert Decimal(ledger.data["allocation"]["budget"]) == 10000
    assert any(e.kind == "entry_order_accepted" for e in poll.events)
    clock[0] += timedelta(seconds=2)
    broker.process_quote(first)
    assert not loop.run_once().entries
    assert_bracketed(loop, broker, "AAA")
    clock[0] += timedelta(seconds=3)
    broker.process_quote(quote(10, 10, clock[0], 8, 7))
    later, = loop.run_once().entries
    assert later.quantity == (20 if short else 19)
    store = RecordedStore(tmp_path / "research", recorder.data_dir)
    store.refresh(rd.after(DAY).date())
    step = next(s for s in store.steps(DAY.isoformat()) if s.get("snapshots"))
    trace = step["decision_trace"]
    assert [x["stage"] for x in trace["stages"]] == ["rank", "validate", "submit"]
    assert trace["entry"]["quantity"] == entry.quantity
    assert trace["sizing"]["depth_capped"] is False
    assert trace["sizing"]["displayed"] == (31 if short else 23)
    if short:
        step["borrow"] = {"AAA": {"source": "test-only", "asof": NOW.isoformat(), "shortable": True}}
    result = run_research_backtest([step], CFG, tmp_path / "replay", starting_cash=10_000, recorded=True)
    assert result["decision_audit"]["matched"] == 1 and not result["decision_audit"]["gaps"]
    assert result["entry_requests_above_displayed"] == 1 and not result["fill_events"]
    assert result["first_entries"][DAY.isoformat()]["quantity"] == 980
    assert result["allocation_by_day"][DAY.isoformat()]["recorded_submissions"] == {"uncapped": 1}


@pytest.mark.parametrize("side", ["long", "short"])
def test_breakout_guard_survives_restart_without_requiring_tight_spreads(tmp_path, side):
    broker = PaperBroker(1000)
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "paper")
    pick = FallbackPick(MarketSnapshot(**rd.snapshot_row("AAA", 10, 300000)), side, "breakout", .9,
                        dict(previous=10, interval_vwap_proxy=10, opening_low=9.9, opening_high=10.1))
    assert pick.still_valid(quote(9.5, 10.5))
    broken = quote(9.95, 10) if side == "long" else quote(10, 10.05)
    assert not pick.still_valid(broken)
    assert pick.execution_score(quote(10, 10, bid_size=5000, ask_size=5000), budget=Decimal(10000)) > (
        pick.execution_score(quote(10, 10), budget=Decimal(10000)))
    ledger.data["allocation"] = dict(symbol="AAA", key="chunk", quantity=1, budget="1000", fallback=True,
                                     side="SHORT" if side == "short" else "BUY", fallback_anchor=str(pick.price_anchor()))
    ledger.save()
    loop = MonitorLoop(broker, CFG, performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "paper"),
                       now_provider=lambda: NOW)
    assert not loop._fallback_direction_valid("AAA", broken, LoopSummary())


def test_trace_never_backfills_from_submit_or_accepts_later_data():
    def stage(name, price, at):
        return dict(stage=name, symbol="AAA", time=at.isoformat(), book=rd.quote_row("AAA", price, at))
    checks = [stage("rank", 10, NOW - timedelta(seconds=5)), stage("validate", 9, NOW), stage("submit", 8, NOW)]
    raw = dict(version=1, stages=checks, entry=dict(symbol="AAA", side="BUY", fallback=False, quantity=50))
    trace = DecisionTrace(raw, NOW)
    assert [trace.take(key, "AAA", NOW)[0].ask for key in ("rank", "validate", "submit")] == [10, 9, 8]
    assert trace.take("rank", "AAA", NOW)[0] is None and trace.gaps == 1
    assert DecisionTrace(raw, NOW - timedelta(seconds=1)).gaps
    assert DecisionTrace(raw, NOW, final_books=[checks[0]["book"]]).gaps
    assert not DecisionTrace(raw, NOW, final_books=[checks[-1]["book"]]).gaps
    assert DecisionTrace({**raw, "stages": checks[::-1]}, NOW).gaps
    checks[0]["book"]["inferred"] = True
    assert DecisionTrace(raw, NOW).gaps


def test_baseline_must_reproduce_decisions_candidates_may_differ_but_cannot_invent_inputs():
    days = [day.isoformat() for day in rd.trading_days(10)]
    left, right = metric(days), metric(days, 2)
    right["decision_audit"]["matched"] = 0
    assert acceptable(left, right, 10, logger_targets=True)
    left["decision_audit"]["matched"] = 9
    assert not acceptable(left, right, 10, logger_targets=True)
    assert acceptable(left, right, 10, logger_targets=True, stressed=True)
    right["decision_audit"]["gaps"] = 1
    assert not acceptable(left, right, 10, logger_targets=True, stressed=True)


def test_delays_need_new_books_and_only_pair_completely_observed_paths():
    start = rd.at(DAY, "09:30:00")
    def event(sec, price, age=0):
        now = start + timedelta(seconds=sec)
        return dict(rd.quote_row("AAA", price, now-timedelta(seconds=age)), time=now, type="quote")
    candidates = [dict(symbol="AAA", side="long", time=start.isoformat())]
    rows = simulate_delays(candidates, [event(0,10), event(5,10,1), event(6,11), event(15,12),
                                        event(30,12), event(35,16)], rd.at(DAY, "16:00:00"))
    trials = rows[0]["entry_delays"]
    assert trials["5"]["entry_time"] == (start + timedelta(seconds=6)).isoformat()
    assert Decimal(trials["15"]["entry"]) > Decimal(trials["5"]["entry"])
    study = delay_study(rows)
    assert study["5"]["long"]["paired_paths"] == 1 and not study["promotion_eligible"]
    assert study["5"]["short"]["net_change_per_share"] is None
    trials["5"]["path_gap"] = True
    assert not delay_study(rows)["5"]["long"]["paired_paths"]
    rows = simulate_delays([{**candidates[0], "time": (start + timedelta(seconds=179)).isoformat()}],
                           [event(179, 10), event(185, 12)], rd.at(DAY, "16:00:00"))
    assert rows[0]["entry_delays"]["5"]["status"] == "outside_window"
