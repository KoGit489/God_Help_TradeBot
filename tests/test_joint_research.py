import copy
import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
import recorded_days as rd
from test_exits import recorded_hold

from god_help_tradebot.config import BotConfig, STRATEGY_EPOCH, regular_session_strategy
from god_help_tradebot.logger_evidence import LOGGER_RULES, logger_targets, main_by_side, summarize
from god_help_tradebot.paper import Quote
from god_help_tradebot.recorder import SessionRecorder
from god_help_tradebot.research import ResearchPipeline, acceptable, read_json, valid_promotion
from god_help_tradebot.schedule import EASTERN
from god_help_tradebot.screen import MarketSnapshot, explosive_score
from god_help_tradebot.selection_policy import replay_confirmation
from god_help_tradebot.state import EquityPerformanceStore
from god_help_tradebot.topmovers import MoverListArchive


def board(data, day, symbol="TEST", price=12, change=0.2):
    archive = MoverListArchive(data / "top_movers")
    lists = {"gainers:DAY_1": [{"symbol": symbol, "price": price, "change_ratio": change}],
             "losers:DAY_1": [{"symbol": "DOWN", "price": 5, "change_ratio": -0.2}]}
    archive.save(day, lists, rd.at(day, "21:00:00"))
    return archive


def complete_recording(tmp_path, day):
    data = tmp_path / "data"
    ledger = EquityPerformanceStore(tmp_path / "seed.json", "test-only")
    ledger.start_daily_reviews(rd.at(day, "09:00:00"))
    ledger.ensure_top_movers(rd.at(day, "09:00:00"))
    recorder = SessionRecorder(data)
    recorder.record_review_seed(rd.at(day, "09:00:00"), ledger, 0.5)
    recorded_hold(data, day)
    path = data / f"{day}.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    for row in rows:
        if "selection_checks" in row:
            at_open = row["time"] == rd.at(day, "09:30:02").isoformat()
            phases = (("allocation", "submit") if row.get("allocation_check")
                      else ("validate", "submit") if at_open else ("rank",))
            row["decision_trace"] = dict(version=1, stages=[
                dict(stage=phase, symbol="TEST", book=row["quotes"][0], time=row["time"]) for phase in phases],
                entry=dict(symbol="TEST", side="BUY", fallback=False, quantity=9800) if at_open else None)
        for directions in row.get("confirmations", {}).values():
            for report in directions.values():
                report.update(threshold=0.5, base_threshold=0.5)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    board(data, day)
    return data


def test_signal_interplay_changes_order_and_confirmation_without_inventing_inputs():
    base = dict(symbol="VOL", price=10, change_percent=15, volume=1500000, average_volume=100000,
                bid=10, ask=10, day_low=9, day_high=11)
    volume = MarketSnapshot(**base)
    momentum = MarketSnapshot(**{**base, "symbol": "MOVE", "volume": 900000, "change_percent": 30})
    assert explosive_score(volume, profile=1) > explosive_score(momentum, profile=1)
    assert explosive_score(volume, profile=2) < explosive_score(momentum, profile=2)
    report = dict(score=0.5, passed=True, large_flow_ratio=0.9, analyst_buy_ratio=0.5,
                  news_score=0.1, pattern_score=0.1, orderflow_score=0.9, threshold=0.5, signal_profile=0)
    assert replay_confirmation(report, "bullish", 1)["passed"]
    assert not replay_confirmation(report, "bullish", 2)["passed"]
    with pytest.raises(ValueError, match="components"):
        replay_confirmation({"score": 0.5, "passed": True}, "bullish", 1)
    with pytest.raises(ValueError, match="component"):
        replay_confirmation({**report, "large_flow_ratio": "unknown"}, "bullish", 1)
    for key in ("selection_profile", "confirmation_profile"):
        with pytest.raises(ValueError):
            BotConfig(**{key: True})


def test_joint_replay_uses_real_logger_grading_seed_and_board_cache_invalidation(tmp_path):
    day = date(2026, 12, 9)
    data = complete_recording(tmp_path, day)
    pipeline = ResearchPipeline(tmp_path / "research", data)
    pipeline.store.refresh(date(2026, 12, 10))
    config = regular_session_strategy(BotConfig())
    result = pipeline.replay_window([day.isoformat()], config)
    assert result["trades"] == 1 and not result["review_seed_gaps"]
    evidence = result["logger_evidence"]
    assert evidence["rows"] == [dict(day=day.isoformat(), symbol="TEST", direction="long", main=True,
                                     win=True, on_list=True, top3=True, target=True, realized_target=True,
                                     stopped=False, net_pnl=result["net_pnl"])]
    assert result["main_by_side"]["long"]["realized_target_rate"] == 1
    assert result["main_by_side"]["short"]["realized_target_rate"] is None
    assert not logger_targets(evidence)  # one good trade is not a 4/5 review
    assert pipeline.replay_window([day.isoformat()], config) == result
    fingerprint = pipeline.store.days()[0]["fingerprint"]
    board(data, day, "OTHER")
    revised = pipeline.replay_window([day.isoformat()], config)
    assert pipeline.store.days()[0]["fingerprint"] != fingerprint
    assert revised["logger_evidence"]["rows"][0]["top3"] is False
    assert pipeline.work["replays"] == 2
    # The replayed pick was entered in the band, so finishing at $38 (from a $19 start) is still a hit on both.
    board(data, day, "TEST", price=38, change=1.0)
    runner = pipeline.replay_window([day.isoformat()], config)
    assert {key: runner["logger_evidence"]["rows"][0][key] for key in ("on_list", "top3")} == {"on_list": True, "top3": True}
    assert pipeline.work["replays"] == 3
    reweighted = pipeline.replay_window([day.isoformat()], replace(config, confirmation_profile=1))
    assert reweighted["missing_signals"] > 0  # old fixture has no component/threshold observations


def test_recorded_depth_replays_at_the_touch_and_late_signals_do_not_qualify(tmp_path):
    from god_help_tradebot.paper import WEBULL_DEPTH_BASIS
    from god_help_tradebot.execution_evidence import observed_quote

    day = date(2026, 12, 9)
    data = complete_recording(tmp_path, day)
    rows = [json.loads(line) for line in (data / f"{day}.jsonl").read_text().splitlines()]
    for row in rows:
        stages = row.get("decision_trace", {}).get("stages", [])
        for q in [*row.get("quotes", []), *(stage["book"] for stage in stages)]:
            if q["asof"]:
                q.update(reference_price_basis=WEBULL_DEPTH_BASIS, bid=round(q["last"] - .01, 2),
                         ask=round(q["last"] + .01, 2))
    rd.write_lines(data, day, rows)
    late = date(2026, 12, 10)
    rd.write_day(data, late, chains=("09:40:00",), path=())
    pipeline = ResearchPipeline(tmp_path / "research", data)
    inventory = pipeline.store.refresh(date(2026, 12, 11))
    assert inventory["band_eligible_days"] == 1
    config = regular_session_strategy(BotConfig())
    q = next(pipeline.store.steps(day.isoformat()))["quotes"][0]
    assert q["reference_price_basis"] == WEBULL_DEPTH_BASIS
    when = datetime.fromisoformat(q["asof"])
    assert observed_quote({**q, "last": 2}, when) is None
    assert observed_quote({**q, "ask_volume": None}, when) is None
    result = pipeline.replay_window([day.isoformat()], config)
    assert result["trades"] == 1 and not result["exit_quote_gaps"] and not result["errors"]
    assert result["logger_evidence"]["rows"][0]["top3"]
    assert pipeline.replay_window([late.isoformat()], config)["order_attempts"] == 0


def test_recorded_late_open_and_rejection_only_extension_use_different_deadlines(tmp_path):
    from god_help_tradebot.backtest import ExecutionStress
    from god_help_tradebot.research import STRESS_SCENARIOS

    day, late = date(2026, 12, 9), date(2026, 12, 10)
    data = tmp_path / "data"
    for current, clock in ((day, "09:32:56"), (late, "09:32:58")):
        rows = rd.raw_day_lines(current, price=2, size=500000, path=(), chains=(clock,),
                                closing=(("09:34:05", 2), ("09:34:10", 2), ("09:34:59", 2), ("09:35:00", 2)))
        for report in rows[1]["confirmations"]["TEST"].values():
            report.update(threshold=.5, base_threshold=.5)
        rows[2]["selection_checks"] = {"TEST": "up"}
        if current == late:
            # Only the final retry book was recorded, exactly at the normal cutoff.
            rows[2]["rejected_sizes"] = {"TEST:BUY": 199999}
        # The intervening watcher quotes can fill but never authorize another chunk.
        for row in (rows[3], rows[5]):
            row.update(selection_checks={"TEST": "up"}, allocation_check=True)
        rd.write_lines(data, current, rows)
    pipeline = ResearchPipeline(tmp_path / "research", data)
    inventory = pipeline.store.refresh(rd.after(late).date())
    assert inventory["band_eligible_days"] == 1
    assert inventory["entry_evidence"]["extended_allocation_checks"] == 4
    assert not inventory["entry_evidence"]["seeded_decision_days"]
    config = regular_session_strategy(BotConfig())
    normal = pipeline.replay_window([day.isoformat()], config)
    assert normal["entry_limits"]["main"] == {"submitted": 1, "any_fill": 0, "fully_filled": 0}
    large = next(stress for stress in STRESS_SCENARIOS if stress.capital_multiplier > 1)
    reduced = pipeline.replay_window([day.isoformat()], config, large)
    assert reduced["max_entry_request"] == 199999 and reduced["share_limit_retries"] == 1
    assert reduced["entry_limits"]["main"] == {"submitted": 3, "any_fill": 2, "fully_filled": 2}
    assert reduced["extended_entries"] == 2 and not reduced["errors"] and not reduced["missing_signals"]
    unsupported = pipeline.replay_window([late.isoformat()], config, ExecutionStress(share_limit=1))
    assert not unsupported["order_attempts"] and unsupported["entry_quote_gaps"] == 1


def test_replay_uses_its_own_adaptive_threshold_with_the_observed_market_adjustment():
    report = dict(score=0.75, passed=False, signal_profile=0, threshold=0.85, base_threshold=0.8)
    softer = replay_confirmation(report, "bullish", 0, min_score=0.6)
    assert softer["threshold"] == 0.65 and softer["passed"]
    stricter = replay_confirmation(report, "bullish", 0, min_score=0.9)
    assert stricter["threshold"] == 0.95 and not stricter["passed"]
    report.pop("base_threshold")
    with pytest.raises(ValueError, match="threshold"):
        replay_confirmation(report, "bullish", 0, min_score=0.6)


def test_final_boards_change_reviews_only_after_they_were_available(tmp_path):
    from god_help_tradebot.logger_evidence import available_board
    day = date(2026, 12, 9)
    archive = board(tmp_path, day)
    assert available_board(archive, day, rd.at(day, "09:30:00")) is None
    assert available_board(archive, day, rd.at(day, "21:00:00")) is not None


def test_upgrade_starts_at_restorable_history_but_does_not_skip_later_data_gaps(tmp_path):
    from god_help_tradebot.execution_lab import run_execution_lab

    day = date(2026, 12, 9)
    data = complete_recording(tmp_path, day)
    for older in rd.trading_days(10, before=day):
        rd.write_day(data, older)
    root = tmp_path / "research"
    config = regular_session_strategy(BotConfig())
    pipeline = ResearchPipeline(root, data)
    pipeline.initialize(config)
    now = rd.at(date(2026, 12, 10), "12:00:00")
    report = pipeline.run(now=now)
    assert report["status"] == "blocked_trades"
    assert report["recorded"]["baseline_trades"] == 1
    assert report["recorded"]["baseline_fallback"]["samples"] == 0
    lab = run_execution_lab(root, data, config, now, lambda *args: None,
                           budget_seconds=60, starting_cash=10000)
    assert lab["days"] == [day.isoformat()] and lab["status"] == "measured"
    assert lab["fallback_logger"]["status"] == "pending" and lab["fallback_logger"]["expectancy"] is None
    assert lab["joint_research"]["status"] == "blocked_trades"
    rd.write_day(data, date(2026, 12, 10))
    report = pipeline.run(now=rd.at(date(2026, 12, 11), "12:00:00"))
    assert report["status"] == "blocked_price_path"
    assert "missing_signals" in report["recorded"]["unverifiable_window"]
    assert not (root / "promotion.json").exists()


def test_counterfactual_cohort_records_components_and_reuses_reports_for_live_selection(tmp_path):
    from god_help_tradebot import MonitorLoop, PaperBroker
    from god_help_tradebot.recorded_history import RecordedStore

    day = date(2026, 12, 9)
    when = rd.at(day, "09:30:00")
    recorder = SessionRecorder(tmp_path / "data")
    broker = PaperBroker(1000)
    broker.get_execution_quote = lambda symbol: Quote(
        symbol, *(Decimal("10"),) * 3, Decimal("1000"), Decimal("1000"), asof=when)
    calls = []
    def confirm(symbol):
        calls.append(symbol)
        return SimpleNamespace(score=0.9, passed=True, signals_present=3, large_flow_ratio=0.9,
                               analyst_buy_ratio=0.9, news_score=0.9, pattern_score=None, orderflow_score=None,
                               threshold=0.5, base_threshold=0.5, signal_profile=0)
    loop = MonitorLoop(broker, regular_session_strategy(BotConfig()), recorder=recorder,
                       confirmation=confirm, now_provider=lambda: when,
                       performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "test-only"))
    snapshots = [MarketSnapshot(**rd.snapshot_row(symbol, 10, 300000)) for symbol in ("AAA", "BBB", "CCC")]
    loop._record(snapshots)
    loop._research_confirmations = {}
    loop._prime_research_confirmations([(snapshot.symbol, "prepop") for snapshot in snapshots])
    loop._tape_check = True
    assert loop._confirm("BBB").score == .9 and calls == ["AAA", "BBB", "CCC"]
    store = RecordedStore(tmp_path / "research", tmp_path / "data")
    store.refresh(date(2026, 12, 10))
    step = next(store.steps(day.isoformat()))
    assert len(step["quotes"]) == 3
    assert all(step["confirmations"][symbol]["bullish"]["threshold"] == .5 for symbol in calls)
    assert all(step["confirmations"][symbol]["bullish"]["base_threshold"] == .5 for symbol in calls)


def test_fourth_comparison_stays_with_its_scan_and_replay_requires_the_observed_trend(tmp_path, monkeypatch):
    from god_help_tradebot import MonitorLoop, patterns
    from god_help_tradebot.backtest import run_research_backtest
    from god_help_tradebot.broker import WebullSandboxBroker
    from god_help_tradebot.monitor import LoopSummary

    day = date(2026, 12, 15)
    when = rd.at(day, "09:30:05")
    data = tmp_path / "data"
    broker = WebullSandboxBroker.__new__(WebullSandboxBroker)
    broker.session = SimpleNamespace()
    broker.get_buying_power = lambda: Decimal(100000)
    broker.get_execution_quote = lambda symbol: Quote(
        symbol, *(Decimal("10"),) * 3, Decimal("10000"), Decimal("10000"), asof=when)
    snapshots = [MarketSnapshot(**rd.snapshot_row(symbol, 10, 300000 - 10000 * i, day))
                 for i, symbol in enumerate(("AAA", "BBB", "CCC", "DDD"))]
    monkeypatch.setattr(patterns, "trend_direction", lambda _, symbol: None if symbol == "DDD" else "down")
    config = regular_session_strategy(BotConfig())
    loop = MonitorLoop(broker, config, recorder=SessionRecorder(data), snapshot_provider=lambda: snapshots,
                       confirmation=lambda _: SimpleNamespace(score=.9, passed=True, signals_present=3,
                                                              threshold=.5, base_threshold=.5),
                       now_provider=lambda: when, allow_entries=True,
                       performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "test-only"))
    picks = []
    monkeypatch.setattr(loop, "_enter", lambda chosen, summary: picks.append((chosen[0].candidate.snapshot.symbol, chosen[1])))
    loop._maybe_enter(LoopSummary())
    assert picks == [("DDD", False)]  # a main pick: the first three reach candidates run against the long tier
    pipeline = ResearchPipeline(tmp_path / "research", data)
    pipeline.store.refresh(rd.after(day).date())
    step, = list(pipeline.store.steps(day.isoformat()))
    assert step["selection_checks"] == {"AAA": "down", "BBB": "down", "CCC": "down", "DDD": "unknown"}
    assert len(step["quotes"]) == len(step["confirmations"]) == 4
    fill = when + timedelta(seconds=2)
    later = {"time": fill.isoformat(), "quotes": [rd.quote_row("DDD", 10, fill)]}
    # The mocked _enter above intentionally stopped before validation. No later fill
    # may be inferred until both the validation and the two submission books exist.
    step["selection_checks"]["DDD:recheck"] = "unknown"  # separately observed submission trend
    incomplete = run_research_backtest([step, later], config, tmp_path / "incomplete", recorded=True, logger_data=data)
    assert incomplete["decision_audit"]["gaps"] and not incomplete["order_attempts"]
    stages = step["decision_trace"]["stages"]
    assert [q["symbol"] for q in stages] == ["AAA", "BBB", "CCC", "DDD"]
    stages.extend([{**stages[-1], "stage": stage} for stage in ("validate", "submit", "submit")])
    step["decision_trace"]["entry"] = dict(symbol="DDD", side="BUY", fallback=False, quantity=4900)
    step["rejected_sizes"] = {"DDD:BUY": 9800}
    result = run_research_backtest([step, later], config, tmp_path / "observed", recorded=True, logger_data=data)
    assert not result["errors"] and not result["missing_signals"] and not result["entry_quote_gaps"]
    assert result["share_limit_retries"] == 1 and result["fill_events"] == 1
    assert result["decision_audit"]["matched"] == 1 and not result["decision_audit"]["gaps"]
    del step["selection_checks"]["AAA"]
    missing = run_research_backtest([step, later], config, tmp_path / "missing", recorded=True, logger_data=data)
    assert missing["trend_gaps"] == missing["missing_signals"] == 1
    assert missing["order_attempts"] == 0


def test_collector_retains_alternative_paths_after_entry_and_rejects_undated_books(tmp_path):
    day = date(2026, 12, 9)
    when = rd.at(day, "09:30:00")
    recorder = SessionRecorder(tmp_path)
    snapshots = [MarketSnapshot(**rd.snapshot_row(symbol, 10, 300000)) for symbol in ("AAA", "BBB", "CCC", "DDD")]
    recorder.record_step(when, snapshots, [])
    quotes = {symbol: Quote(symbol, *(Decimal("10"),) * 3, Decimal("100"), Decimal("100"), asof=when)
              for symbol in ("AAA", "BBB", "CCC")}
    quotes["BBB"] = replace(quotes["BBB"], asof=None)
    broker = SimpleNamespace(get_execution_quote=quotes.get)
    recorder.follow_candidates(broker, when)
    lines = [json.loads(line) for line in (tmp_path / f"{day}.jsonl").read_text().splitlines()]
    assert [item["symbol"] for item in lines[-1]["quotes"]] == ["AAA", "CCC"]
    assert not lines[-1]["snapshots"] and len(recorder.watched) == 3
    recorder.follow_candidates(broker, when + timedelta(seconds=5))
    assert len((tmp_path / f"{day}.jsonl").read_text().splitlines()) == 2
    from god_help_tradebot.runner import _poll_interval
    loop = SimpleNamespace(exit_plans={}, _pending_limit={}, _pending_exits={},
                           recorder=recorder, _now=lambda: rd.at(day, "11:00:00"))
    assert _poll_interval(loop, regular_session_strategy(BotConfig()), 30) == 10


def test_candidate_watch_is_not_consumed_by_the_premarket_cohort(tmp_path):
    day = date(2026, 12, 9)
    recorder = SessionRecorder(tmp_path)
    early = [MarketSnapshot(**rd.snapshot_row(symbol, 10, 300000)) for symbol in ("OLD1", "OLD2", "OLD3")]
    opening = [MarketSnapshot(**rd.snapshot_row(symbol, 10, 300000)) for symbol in ("NEW1", "NEW2", "NEW3")]
    recorder.record_step(rd.at(day, "09:00:00"), early, [])
    recorder.record_step(rd.at(day, "09:30:00"), opening, [])
    assert list(recorder.watched) == ["NEW1", "NEW2", "NEW3"]


def test_joint_short_replay_needs_observed_borrow_and_compactor_keeps_it(tmp_path):
    """The participation tier shorts a bearish read at 11 ET."""
    from god_help_tradebot.backtest import run_research_backtest
    from god_help_tradebot.recorded_history import RecordedStore

    day = date(2026, 12, 9)
    stamp = rd.at(day, "11:00:00")
    snapshot = {**rd.snapshot_row("HOT", 10, 300000), "change_percent": -5, "day_low": 9, "day_high": 12}
    lines = []
    for i in range(9):
        when = (stamp if i < 6 else rd.at(day, "15:58:30")) + timedelta(seconds=5 * i)
        price = 10 if i < 6 else 9
        lines.append({"time": when.isoformat(), "snapshots": [snapshot] if i < 4 else [],
                      "quotes": [rd.quote_row("HOT", price, when)],
                      "borrow": {"HOT": {"shortable": True, "source": "test-only", "asof": when.isoformat()}}})
    data = tmp_path / "data"
    rd.write_lines(data, day, lines)
    store = RecordedStore(tmp_path / "research", data)
    store.refresh(date(2026, 12, 10))
    steps = list(store.steps(day.isoformat()))
    assert steps[0]["borrow"]["HOT"]["shortable"]
    for step in steps:
        if step["snapshots"]:
            step["selection_checks"] = {"HOT": "down"}
    config = regular_session_strategy(BotConfig())
    result = run_research_backtest(steps, config, tmp_path / "known", recorded=True, logger_data=data)
    assert result["trades"] == result["fallback_trades"] == 1 and not result["main_trades"]
    row, = result["logger_evidence"]["rows"]
    assert (row["direction"], row["main"]) == ("short", False)
    assert row["profile"].startswith("fallback_") and row["profile"].endswith("_short")
    assert row["net_pnl"] == result["by_day"][day.isoformat()]["net_pnl"]
    fallback = result["logger_evidence"]["metrics"]["fallback"]
    assert fallback["by_direction"]["short"]["hits"] == 1
    assert fallback["by_profile"][row["profile"]]["expectancy"] == row["net_pnl"]
    assert result["net_pnl"] > 0 and not result["borrow_gaps"] and not result["open_exposure"]
    for step in steps:
        step.pop("borrow")
    missing = run_research_backtest(steps, config, tmp_path / "unknown", recorded=True, logger_data=data)
    assert missing["borrow_gaps"] > 0


@pytest.mark.parametrize("end_price,targets,stops", [(6.9, 1, 0), (11.2, 0, 1)])
def test_main_short_replay_uses_buy_to_cover_and_separate_return_metrics(tmp_path, end_price, targets, stops):
    from god_help_tradebot.backtest import run_research_backtest
    day = date(2026, 12, 9)
    snapshot = {**rd.snapshot_row("DROP", 10, 900000, day), "change_percent": -8, "day_low": 10, "day_high": 11}
    steps = []
    for i in range(10):
        when = rd.at(day, "09:30:00") + timedelta(seconds=5 * i)
        price = 10 if i < 6 else end_price
        report = dict(score=.91, passed=True, signals_present=3, asof=when.isoformat(),
                      analyst_sell_ratio=.9, threshold=.5, base_threshold=.5, signal_profile=0)
        steps.append({"time": when.isoformat(), "snapshots": [snapshot] if i < 4 else [],
                      "quotes": [rd.quote_row("DROP", price, when)],
                      "selection_checks": {"DROP": "down"}, "confirmations": {"DROP": {"bearish": report}},
                      "borrow": {"DROP": {"shortable": True, "source": "test-only", "asof": when.isoformat()}}})
    result = run_research_backtest(steps, regular_session_strategy(BotConfig()), tmp_path / "known",
                                   recorded=True, logger_data=tmp_path / "data")
    assert result["main_trades"] == result["trades"] == 1
    assert not result["borrow_gaps"] and not result["missing_signals"] and not result["open_exposure"]
    short = result["main_by_side"]["short"]
    assert short["target_exits"] == short["realized_targets"] == result["realized_targets"] == targets
    assert short["stop_exits"] == stops and (short["net_pnl"] > 0) == bool(targets)
    assert result["main_by_side"]["long"]["target_rate"] is None


def test_replay_cannot_use_future_or_larger_short_fill_to_borrow_earlier():
    from god_help_tradebot.backtest import ResearchBroker, ExecutionStress
    from god_help_tradebot.paper import OrderSide, OrderType
    now = rd.at(date(2026, 12, 9), "09:30:00")
    broker = ResearchBroker(1000, ExecutionStress())
    broker.now = now
    broker.short_outcomes = {"DROP": [(now + timedelta(seconds=5), 3), (now + timedelta(seconds=10), 7)]}
    order = broker.submit_order("DROP", OrderSide.SHORT, 12, OrderType.MARKET)
    for seconds, allowed in [(3, 0), (5, 3), (8, 3), (10, 7), (15, 7)]:
        broker.now = now + timedelta(seconds=seconds)
        broker.process_quote(Quote("DROP", *[Decimal(10)] * 3, Decimal(100), Decimal(100), asof=broker.now))
        assert order.filled_quantity == allowed


def metric(days, profit=1.0, symbol="BASE", *, include_fallback=False):
    rows = [dict(day=day, symbol=symbol, direction="short" if index % 2 else "long", main=True, win=True,
                 on_list=True, top3=True, target=True, realized_target=True, stopped=False, net_pnl=profit)
            for index, day in enumerate(days)]
    if include_fallback:
        for row in rows[4::5]:
            row.update(main=False, on_list=None, top3=None, profile="fallback_reversal", exit_trigger="take_profit_order")
    main = sum(row["main"] for row in rows)
    return dict(decision_audit=dict(checked=len(days), matched=len(days), entries=len(days),
                                    quantity_differences=0, missing=0, gaps=0),
                trades=len(days), net_pnl=profit * len(days), drawdown=0.0, loss_severity=0.0,
                main_trades=main, fallback_trades=len(days) - main, target_rate=1.0, target_exits=main, stop_exits=0,
                main_by_side=main_by_side(rows), realized_targets=main, realized_target_rate=1.0,
                on_time_exit_rate=1.0, win_rate=1.0, errors=0, missing_signals=0, open_exposure=False,
                closed_drawdown=0.0, traded_notional=1000 * len(days), review_seed_gaps=0, borrow_gaps=0,
                by_day={day: {"trades": 1, "net_pnl": profit} for day in days}, flat_days=list(days),
                trade_keys=[f"{symbol}:{row['direction']}:{row['day']}T09:30:00-05:00" for row in rows],
                logger_evidence={"rules": LOGGER_RULES, "rows": rows, **summarize(rows)})


def test_single_direction_or_single_period_cannot_authorize_promotion():
    from god_help_tradebot.recorded_research import directional_evidence
    def period(start):
        days = [str(index) for index in range(start, start + 10)]
        return {"baseline": metric(days), "candidate": metric(days, 2)}
    parts = [period(0), period(10)]
    assert not directional_evidence(parts[:1])["sufficient"]
    assert directional_evidence(parts)["passed"]
    for part in parts:
        for row in part["candidate"]["logger_evidence"]["rows"]:
            if row["direction"] == "short":
                row["net_pnl"] = -1
    result = directional_evidence(parts)
    assert result["sufficient"] and not result["passed"]
    for row in parts[0]["candidate"]["logger_evidence"]["rows"]:
        row["direction"] = "long"
    assert not directional_evidence(parts)["sufficient"]


def test_joint_gates_cannot_hide_bad_batches_missing_boards_or_fallback_only_coverage():
    days = [str(index) for index in range(20)]
    base, candidate = metric(days), metric(days, 2)
    assert acceptable(base, candidate, 20, logger_targets=True)
    for problem in ("batch", "boards", "fallback", "seed", "borrow", "target", "realized", "late", "forged"):
        trial = copy.deepcopy(candidate)
        rows = trial["logger_evidence"]["rows"]
        if problem == "batch":
            for row in rows[:2]:
                row["top3"] = False  # 90% aggregate hides a failed 3/5 batch
        elif problem == "boards":
            rows[0]["top3"] = rows[0]["on_list"] = None
        elif problem == "fallback":
            for row in rows:
                row["main"] = False
        elif problem == "seed":
            trial["review_seed_gaps"] = 1
        elif problem == "target":
            trial.update(target_exits=19, target_rate=.95)
        elif problem == "realized":
            trial.update(realized_targets=19, realized_target_rate=.95)
        elif problem == "late":
            trial["missed_exit_windows"] = 1
        elif problem == "forged":
            trial["realized_targets"] = 21
        else:
            trial["borrow_gaps"] = 1
        trial["logger_evidence"].update(summarize(rows))
        assert not acceptable(base, trial, 20, logger_targets=True), problem


def test_rare_main_selection_keeps_contiguous_windows_until_logger_batch_complete():
    from god_help_tradebot.recorded_history import plan_window
    from god_help_tradebot.research import RECORDED_MINIMUMS
    days = [(str(index).zfill(3), 1) for index in range(100)]
    mains = {day for day, _ in days[::4]}
    plan = plan_window(days, RECORDED_MINIMUMS, main_days=mains, min_main=5)
    assert plan["ok"]
    groups = [plan["training"], *plan["folds"], plan["holdout"]]
    assert all(len(set(group) & mains) == 5 for group in groups)
    assert sum(groups, []) == [day for day, _ in days]
    assert not plan_window(days, RECORDED_MINIMUMS, main_days=mains, min_main=5, after="080")["ok"]


@pytest.mark.parametrize("closing_symbol", ["OTHER", "TEST"])
def test_no_stale_or_unlimited_closing_fill_for_fallback(tmp_path, closing_symbol):
    from god_help_tradebot.backtest import run_research_backtest

    day = date(2026, 12, 9)
    stamp = rd.at(day, "11:00:05")
    snapshot = {**rd.snapshot_row("TEST", 10, 300000), "change_percent": 3}
    timeline = [{"time": stamp.isoformat(), "snapshots": [snapshot], "selection_checks": {"TEST": "up"},
                 "quotes": [rd.quote_row("TEST", 10, stamp)]}]
    for symbol, clock, size in (("TEST", "11:00:15", 100000), (closing_symbol, "15:59:05", 1)):
        when = rd.at(day, clock)
        timeline.append({"time": when.isoformat(), "quotes": [rd.quote_row(symbol, 10, when, size=size)]})
    result = run_research_backtest(timeline, regular_session_strategy(BotConfig()), tmp_path, recorded=True)
    assert result["open_exposure"] and result["truncated_exit_replay"] and not result["trades"]
    trade = read_json(tmp_path / "execution.json")["active"]["TEST"]
    assert trade["fallback"] and trade["exit_quantity"] == int(closing_symbol == "TEST")


def test_short_execution_label_is_order_specific_and_only_after_priced_fill(tmp_path):
    from god_help_tradebot.backtest import run_research_backtest
    from god_help_tradebot.paper import OrderSide, OrderType, OrderStatus, PaperOrder
    from god_help_tradebot.recorded_history import RecordedStore, decision_timeline
    day = date(2026, 12, 9)
    now = rd.at(day, "11:00:05")
    recorder = SessionRecorder(tmp_path / "data")
    snapshots = [MarketSnapshot(**{**rd.snapshot_row(s, 10, 300000), "change_percent": 0})
                 for s in ("AAA", "BBB", "CCC")]
    snapshots.append(MarketSnapshot(**{**rd.snapshot_row("HOT", 10, 300000), "change_percent": -3}))
    recorder.record_step(now, snapshots, [])
    entry = PaperOrder(1, "HOT", OrderSide.SHORT, 9800, OrderType.MARKET)
    def quote(when, price):
        return Quote("HOT", *([Decimal(price)] * 3), Decimal(100000), Decimal(100000), asof=when)
    recorder.record_selection(now, [quote(now, 10)], {"HOT": "down"}, {}, submitted=entry, borrow_denied={"OTHER"})
    assert list(recorder.watched) == ["HOT", "AAA", "BBB"]
    recorder.record_short_fill(now, entry)
    path = recorder.data_dir / f"{day}.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    step, = decision_timeline(rows)
    assert "short_outcome" not in step and step["borrow"]["OTHER"]["shortable"] is False
    later = now + timedelta(seconds=5)
    entry.status, entry.filled_quantity, entry.fill_price = OrderStatus.FILLED, 9800, Decimal(10)
    recorder.record_short_fill(later, entry)
    recorder.record_step(later, [], [quote(later, 10)])
    for clock in ("15:59:05", "15:59:15"):
        t = rd.at(day, clock)
        recorder.record_step(t, [], [quote(t, 9)])
    store = RecordedStore(tmp_path / "research", recorder.data_dir)
    inventory = store.refresh(date(2026, 12, 10))
    assert inventory["entry_evidence"]["confirmed_short_orders"] == 1
    steps = list(store.steps(day.isoformat()))
    assert steps == list(decision_timeline([json.loads(line) for line in path.read_text().splitlines()]))
    assert steps[0]["short_outcome"] == {"symbol": "HOT", "quantity": 9800, "confirmed_at": later.isoformat()}
    assert all("short_outcome" not in step for step in steps[1:])
    config = regular_session_strategy(BotConfig())
    result = run_research_backtest(steps, config, tmp_path / "known", recorded=True, logger_data=recorder.data_dir)
    assert result["trades"] == result["fallback_trades"] == 1 and not result["borrow_gaps"]
    limited = copy.deepcopy(steps)
    limited[0]["short_outcome"]["quantity"] = 12
    for step in limited:
        step["borrow"] = {"HOT": dict(shortable=True, source="test-only", asof=step["time"])}
    run_research_backtest(limited, config, tmp_path / "capped", recorded=True, logger_data=recorder.data_dir)
    capped = read_json(tmp_path / "capped" / "execution.json")
    assert (capped["trades"] or [capped["active"]["HOT"]])[0]["entry_quantity"] == 12
    steps[0]["short_outcome"]["symbol"] = "NOTHOT"
    missing = run_research_backtest(steps, config, tmp_path / "unknown", recorded=True, logger_data=recorder.data_dir)
    assert missing["borrow_gaps"] and not missing["trades"]


def test_joint_pipeline_selects_interaction_then_requires_new_day_paired_shadow(tmp_path):
    days = rd.trading_days(89)
    data, root = tmp_path / "data", tmp_path / "research"
    for day in days[:68]:
        rd.write_day(data, day)

    def evaluator(timeline, config, directory, stress, **kwargs):
        observed = sorted({step["time"][:10] for step in timeline})
        improved = (config.selection_profile, config.confirmation_profile, config.exit_chase_polls) == (2, 1, 4)
        return metric(observed, 2 if improved else 1, "DIFFERENT" if improved else "BASE", include_fallback=True)

    pipeline = ResearchPipeline(root, data, evaluator=evaluator)
    pipeline.initialize(regular_session_strategy(BotConfig()))
    selected = pipeline.run(rd.after(days[67]))
    assert selected["status"] == "awaiting_forward_shadow"
    assert selected["training_search"]["tested"] == 26
    assert selected["candidate"]["parameters"]["selection_profile"] == 2
    assert not (root / "promotion.json").exists()
    for day in days[68:]:
        rd.write_day(data, day)
    done = pipeline.run(rd.after(days[-1]))
    assert done["status"] == "promoted"
    promotion = read_json(root / "promotion.json")
    assert promotion["evidence"]["shadow"]["paired_trades"] == 20
    assert promotion["evidence"]["directional_evidence"]["passed"]
    assert promotion["evidence"]["fallback_evidence"]["passed"]
    assert promotion["evidence"]["fallback_evidence"]["candidate"]["samples"] == 11
    assert promotion["evidence"]["directional_evidence"]["candidate"]["short"]["periods"] == 5
    assert valid_promotion(promotion)
    corrupted = copy.deepcopy(promotion)
    corrupted["evidence"]["holdout"]["baseline"]["decision_audit"]["matched"] -= 1
    assert not valid_promotion(corrupted)
    corrupted = copy.deepcopy(promotion)
    corrupted["evidence"]["fallback_evidence"]["candidate"]["expectancy"] += 1
    assert not valid_promotion(corrupted)
    corrupted = copy.deepcopy(promotion)
    corrupted["evidence"]["directional_evidence"]["candidate"]["short"]["realized_targets"] += 1
    assert not valid_promotion(corrupted)
    corrupted = copy.deepcopy(promotion)
    corrupted["evidence"]["holdout"]["candidate"]["logger_evidence"]["rows"][0]["direction"] = "short"
    assert not valid_promotion(corrupted)
    # Different tickers on paired market days are intentional in selection research.
    shadow = promotion["evidence"]["shadow"]
    assert not set(shadow["baseline"]["trade_keys"]) & set(shadow["candidate"]["trade_keys"])
    corrupted = copy.deepcopy(promotion)
    evidence = corrupted["evidence"]["holdout"]["candidate"]["logger_evidence"]
    evidence["rows"][0]["top3"] = evidence["rows"][1]["top3"] = False
    evidence.update(summarize(evidence["rows"]))
    assert not valid_promotion(corrupted)
    from god_help_tradebot import MonitorLoop, PaperBroker
    from god_help_tradebot.monitor import LoopSummary
    from god_help_tradebot.research import ExecutionController

    config = regular_session_strategy(BotConfig())
    ledger = EquityPerformanceStore(tmp_path / "live.json", "test-only")
    loop = MonitorLoop(PaperBroker(1000), config, performance_store=ledger, now_provider=lambda: rd.after(days[-1]))
    controller = ExecutionController(root)
    controller.tick(loop, LoopSummary())
    assert loop._base_config.selection_profile == 2 and loop._base_config.confirmation_profile == 1
    restarted = MonitorLoop(PaperBroker(1000), config,
                            performance_store=EquityPerformanceStore(tmp_path / "live.json", "test-only"),
                            now_provider=lambda: rd.after(days[-1]))
    controller.restore(restarted)
    assert restarted._base_config.selection_profile == 2
    ledger.ensure_top_movers(rd.after(days[-1]))
    ledger.data["trades"] = [
        dict(trade_id=str(i), symbol="TEST", direction="long", strategy=STRATEGY_EPOCH, daily_peak=True,
             opened_at=rd.at(days[-1], "09:30:00").isoformat(),
             entry_quantity=10, exit_quantity=10, entry_notional="100", realized_pnl_usd="1", outcome="win")
        for i in range(8)]
    ledger.data["top_movers"]["results"] = {str(i): {"on_list": True, "top3": False} for i in range(8)}
    controller.tick(loop, LoopSummary())
    assert loop._base_config.selection_profile == 0
    assert ledger.data["execution_refinements"]["history"][-1]["logger_failure"]


def test_recorded_selection_keeps_discovery_spreads_separate_from_execution(tmp_path):
    from god_help_tradebot.backtest import run_research_backtest
    day = date(2026, 12, 9)
    stamp = rd.at(day, "11:00:05")
    # Ranking sees a bullish read with a wide discovery spread. The later
    # tight execution book must not move it behind the unquoted alternative.
    chosen = {**rd.snapshot_row("WEAK", 10, 300000), "change_percent": 3, "bid": 9.6, "ask": 10.4}
    other = {**rd.snapshot_row("OTHER", 10, 300000), "change_percent": 3, "bid": 9.9, "ask": 10.1}
    timeline = [{"time": stamp.isoformat(), "snapshots": [other, chosen], "selection_checks": {"WEAK": "up", "OTHER": "no_book"},
                 "quotes": [rd.quote_row("WEAK", 10, stamp)]}]
    for clock in ("11:00:15", "15:59:05", "15:59:15"):
        when = rd.at(day, clock)
        timeline.append({"time": when.isoformat(), "quotes": [rd.quote_row("WEAK", 10, when)]})
    result = run_research_backtest(timeline, regular_session_strategy(BotConfig()), tmp_path, recorded=True)
    assert result["entry_quote_gaps"] == 0
    assert result["fallback_trades"] == 1
    assert read_json(tmp_path / "execution.json")["trades"][0]["symbol"] == "WEAK"
