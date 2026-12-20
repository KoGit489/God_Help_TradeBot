"""Production-path regression checks for ranking evidence, handoff and recovery."""
from dataclasses import asdict, replace
from datetime import timedelta
from threading import Event
from types import SimpleNamespace

import pytest
import recorded_days as rd

from god_help_tradebot import patterns, shadow_capture
from god_help_tradebot.backtest import _RecordedMonitor, _MissingEntryReport, ExecutionStress, run_research_backtest
from god_help_tradebot.decision_trace import DecisionTrace, reliable
from god_help_tradebot.execution_lab import run_execution_lab
from god_help_tradebot.ranking_books import capture
from god_help_tradebot.ranking_trends import TrendObserver, replay_checks, SOURCE
from god_help_tradebot.research import ResearchPipeline, write_json, research_parameters, read_json
from test_ranking_allocation import recording
from test_ranking_books import fixture
from test_ranking_promotion import BASE
from test_ranking_runtime import config


@pytest.mark.parametrize("prepared", [False, True])
@pytest.mark.parametrize("error", ["late", "early", "bad_symbol", "wrong_source", "missing", None])
def test_main_alternative_trend_is_independent_and_single_use(prepared, error):
    when, raw, tape = fixture(prepared=prepared)
    raw["ranking_books"] = capture(raw, when, tape)
    trace = DecisionTrace(raw, when)
    assert trace.alternate_symbols == {"UP"}
    checks = {} if prepared else {"UP": "up"}
    obs = dict(source=SOURCE, symbol="UP", trend="down", start=(when-timedelta(seconds=1.8)).isoformat(),
               end=(when-timedelta(seconds=1.2)).isoformat())
    if error == "late":
        obs["end"] = when.isoformat()
    elif error == "early":
        obs["start"] = (tape.session.market_open - timedelta(seconds=1)).isoformat()
    elif error == "bad_symbol":
        obs["symbol"] = "OTHER"
    elif error == "wrong_source":
        obs["source"] = "unknown"
    if error != "missing":
        raw["ranking_trends"] = {"UP": obs}
    replay_checks(checks, raw, trace, when, False)
    monitor = SimpleNamespace(selection_checks=checks, trace=trace, trend_gaps=0)
    if not prepared:
        assert _RecordedMonitor._symbol_trend(monitor, "UP") == "up"
    if error is None:
        assert _RecordedMonitor._symbol_trend(monitor, "UP") == "down"
    with pytest.raises(_MissingEntryReport):
        _RecordedMonitor._symbol_trend(monitor, "UP")
    assert monitor.trend_gaps == 1


def test_alternate_observation_is_bounded_market_data_only_and_never_waits(monkeypatch):
    ready, release = Event(), Event()
    def trend(feed, symbol):
        assert feed.daily_peak_mode
        ready.set()
        assert release.wait(timeout=5)
        return "up"
    monkeypatch.setattr(shadow_capture, "_market_only", lambda _: SimpleNamespace())
    monkeypatch.setattr(patterns, "trend_direction", trend)
    with pytest.raises(ValueError):
        TrendObserver(SimpleNamespace(sandbox_mode=False, live_mode=True))
    observer = TrendObserver(SimpleNamespace(sandbox_mode=True, live_mode=False))
    values = observer.observe(["AA", "BB", "CC"])
    assert ready.wait(timeout=2) and not values
    assert observer.observe(["DD"]) == {}
    release.set()
    for job in observer.workers:
        job.join(timeout=2)
    assert set(values) == {"AA", "BB"}
    assert all(row["trend"] == "up" for row in values.values())


@pytest.mark.parametrize("missing", ["all", "last"])
def test_switched_partial_allocation_without_last_checkpoint_cannot_promote(tmp_path, missing):
    steps = recording(tmp_path / "data")
    steps = [row for row in steps if not row.get("allocation_check") or (
        missing == "last" and row["decision_trace"]["entry"])]
    result = run_research_backtest(steps, config("fallback", 4), tmp_path / "out",
                                   ExecutionStress(slippage_bps=0, fee_per_share=0),
                                   starting_cash=10_180, recorded=True)
    assert result["decision_audit"]["gaps"] and not reliable(result)


def test_applied_rank_and_rollback_change_both_replay_inventories_during_cooldown(tmp_path):
    root, data = tmp_path / "research", tmp_path / "data"
    days = rd.trading_days(8)
    for day in days[:3]:
        rd.write_day(data, day)
    pipeline = ResearchPipeline(root, data)
    pipeline.initialize(BASE)
    state = pipeline.run(rd.after(days[2]))
    live = replace(BASE, fallback_ranking=4)
    state.update(stage="promoted", ranking_tier="fallback",
                 candidate={"version":"trial", "parameters":research_parameters(live)})
    write_json(root / "state.json", state)
    write_json(root / "active-baseline.json", asdict(live))
    applied = pipeline.run(rd.after(days[2]))
    assert applied["recorded"]["current_rankings"] == {"main":"A", "fallback":"E"}
    assert applied["recorded"]["completed_days"] == 0
    assert applied["recorded"]["archive_coverage"]["completed_days"] == 3
    assert read_json(root/"baseline.json")["fallback_ranking"] == 0
    rd.write_day(data, days[5])
    now = rd.after(days[5])
    report = pipeline.run(now)
    lab = run_execution_lab(root, data, live, now, lambda *args: None, budget_seconds=30, starting_cash=100000)
    assert lab["current_rankings"] == report["recorded"]["current_rankings"]
    assert lab["days"] == [days[5].isoformat()]
    assert lab["inventory"]["eligible_days"] == report["recorded"]["eligible_days"] == 1
    write_json(root / "active-baseline.json", asdict(BASE))
    write_json(root / "rollback.json", {"at":now.isoformat(), "version":"trial", "ranking_tier":"fallback"})
    rolled = pipeline.run(now)
    assert rolled["status"] == "rolled_back"
    assert rolled["recorded"]["current_rankings"]["fallback"] == "A"
    assert rolled["recorded"]["completed_days"] == 0
    assert rolled["recorded"]["archive_coverage"]["completed_days"] == 4


def test_allocation_recheck_cannot_be_carried_over_from_entry():
    when, raw, tape = fixture()
    raw["ranking_books"] = capture(raw, when, tape)
    trace = DecisionTrace(raw, when)
    initial = when
    when += timedelta(seconds=3)
    first, last = when - timedelta(seconds=1), when
    from test_ranking_books import book, STREAM
    for at in (first, last):
        tape.add(book("UP", at), at, STREAM)
    raw["tier"] = "allocation"
    raw["stages"] = [dict(stage=stage, symbol="LEAD", time=at.isoformat(), book=book("LEAD", at))
                     for stage, at in [("allocation", first), ("submit", last)]]
    raw["ranking_books"] = capture(raw, when, tape, allocation_context=trace.allocation_context)
    chunk = DecisionTrace(raw, when, allocation=True, allocation_context=trace.allocation_context)
    assert "UP" in chunk.alternate_symbols
    checks = {}
    obs = dict(source=SOURCE, symbol="UP", trend="down", start=initial.isoformat(), end=first.isoformat())
    raw["ranking_trends"] = {"UP": obs}
    replay_checks(checks, raw, chunk, when, True)
    assert not checks
    obs.update(start=first.isoformat(), end=last.isoformat())
    replay_checks(checks, raw, chunk, when, True)
    assert checks == {"UP": "down"}


def test_shadow_cache_survives_interleaved_strategy_lab_runs(tmp_path):
    pipeline = ResearchPipeline(tmp_path/"research", tmp_path/"data")
    for i in range(60):
        for side in ("base", "candidate"):
            key = side + str(i)
            pipeline.cache.put(key, "window:shadow:" + key, {"trades":i})
        for j in range(10):
            key = f"lab-{i}-{j}"
            pipeline.cache.put(key, "window:" + key, {"trades":i})
        pipeline.prune_cache()
    cached = ResearchPipeline(pipeline.root, pipeline.live_data).cache
    assert len(cached.items) <= 250
    for i in range(60):
        for side in ("base", "candidate"):
            assert cached.get(side+str(i)) == {"trades":i}
    assert cached.get("lab-0-1") is None


def test_opening_switch_rechecks_all_chunks_and_requires_a_distinct_trend(tmp_path):
    # Reuse the observed two-chunk structure at the opening clock, with
    # main nominations and fresh trend evidence at each real checkpoint.
    import json
    from test_fallback import DAY
    steps = recording(tmp_path/"data")[2:]
    steps = json.loads(json.dumps(steps).replace("T09:45:", "T09:30:"))
    for step in steps:
        if "decision_trace" not in step:
            for book in step["quotes"]:
                if float(book["last"]) > 10.5:
                    book.update(bid=13.50, ask=13.50, last=13.50)
            continue
        raw = step["decision_trace"]
        if raw["entry"]:
            raw["entry"]["fallback"] = False
        if not step.get("allocation_check"):
            raw["tier"] = raw["ranking_books"]["tier"] = "main"
            names = [("AA", 5000000, 3.5), ("BB", 3000000, 3), ("CC", 300000, 4)]
            step["snapshots"] = [dict(rd.snapshot_row(sym, 10.18, volume, DAY), change_percent=change)
                                 for sym, volume, change in names]
            step["confirmations"] = {sym: {"bullish": dict(score=.91, passed=True, signals_present=4,
                asof=step["time"], threshold=.5, base_threshold=.5, signal_profile=0)} for sym, _, _ in names}
            step["selection_checks"] = {"AA": "up", "AA:recheck": "up", "BB": "up", "CC": "up"}
            start, end = raw["stages"][2]["time"], raw["stages"][3]["time"]
        else:
            step["selection_checks"] = {"AA": "up"}
            start, end = raw["stages"][0]["time"], step["time"]
        raw["ranking_trends"] = {"CC": dict(source=SOURCE, symbol="CC", start=start, end=end, trend="up")}

    def replay(arm, directory):
        return run_research_backtest(steps, config("main", arm), tmp_path/directory,
                                     ExecutionStress(slippage_bps=0, fee_per_share=0),
                                     starting_cash=10_180, recorded=True)

    for arm, symbol in [(0, "AA"), (4, "CC")]:
        result = replay(arm, symbol)
        assert result["trades"] == 1 and result["trade_keys"][0].startswith(symbol + ":long:")
        assert result["entry_limits"]["main"]["fully_filled"] == 2
        assert result["traded_notional"] == pytest.approx(999 * 10.18)
        assert not result["trend_gaps"] and not result["open_exposure"]
        assert reliable(result, baseline=not arm)
    del steps[0]["decision_trace"]["ranking_trends"]
    failed = replay(4, "unobserved")
    assert failed["missing_signals"] and failed["trend_gaps"] and not failed["trades"]
