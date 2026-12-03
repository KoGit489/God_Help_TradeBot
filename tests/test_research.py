from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from god_help_tradebot import BotConfig
from god_help_tradebot.config import premarket_strategy
from god_help_tradebot.backtest import ExecutionStress, ResearchBroker, run_research_backtest
from god_help_tradebot.paper import OrderSide, OrderType, Quote, OrderStatus
from god_help_tradebot.schedule import EASTERN
from god_help_tradebot.research import BOUNDS, POLICY, EXECUTION_RULES, STRESS_SCENARIOS, ResearchPipeline, ExecutionController, acceptable, fixed_fingerprint, valid_promotion, write_json
from god_help_tradebot import MonitorLoop, PaperBroker
from god_help_tradebot.monitor import LoopSummary
from god_help_tradebot.state import EquityPerformanceStore


def sample_day():
    now = datetime(2026, 11, 24, 4, tzinfo=EASTERN)
    snapshot = dict(symbol="TEST", price=10, change_percent=3, volume=300000, average_volume=100000,
                    bid=10, ask=10, day_low=9, day_high=11)
    report = dict(score=0.9, passed=True, signals_present=3)
    steps = []
    for index, price in enumerate((10, 10, 10, 13, 12.9, 12.8, 12.7, 12.6, 12.6, 12.6)):
        steps.append(dict(time=(now + timedelta(seconds=index * 5)).isoformat(), snapshots=[snapshot] if index < 3 else [],
                          quotes=[dict(symbol="TEST", bid=price, ask=price, last=price, bid_volume=100000, ask_volume=100000)],
                          confirmations={"TEST": {"bullish": report, "bearish": report}}))
    steps.append(dict(time=now.replace(hour=19, minute=59).isoformat(), snapshots=[],
                      quotes=[dict(symbol="TEST", bid=12.6, ask=12.6, last=12.6, bid_volume=100000, ask_volume=100000)]))
    steps.append(dict(time=now.replace(hour=19, minute=59, second=10).isoformat(), snapshots=[],
                      quotes=[dict(symbol="TEST", bid=12.6, ask=12.6, last=12.6, bid_volume=100000, ask_volume=100000)]))
    return steps


def test_research_replays_real_monitor_without_account_calls(tmp_path):
    config = BotConfig(daily_peak_mode=True, full_account_allocation=True, highest_score_priority=True,
                       allow_fallback=False)
    result = run_research_backtest(sample_day(), config, tmp_path / "isolated", starting_cash=1000)
    assert result["trades"] >= 1
    assert result["fees"] > 0
    assert result["net_pnl"] < result["gross_pnl"]
    assert result["errors"] == 0
    assert result["win_rate"] == 1 and result["loss_severity"] == 0
    assert result["profit_reserve"] == 0
    assert not result["open_exposure"]
    assert not (tmp_path / "equity_performance.json").exists()


def test_missing_historical_signals_are_not_invented(tmp_path):
    timeline = sample_day()
    for step in timeline:
        step.pop("confirmations", None)
    result = run_research_backtest(timeline, BotConfig(daily_peak_mode=True, allow_fallback=True), tmp_path / "isolated")
    assert result["trades"] == 0
    assert result["missing_signals"] > 0


def test_premarket_confirmed_short_requires_borrow_and_emergency_stop(tmp_path):
    from god_help_tradebot.research import read_json

    steps = sample_day()[:8]
    for index, step in enumerate(steps):
        price = 10 if index < 4 else 11.1
        step["quotes"][0].update(bid=price, ask=price, last=price)
        step["snapshots"] = [{**step["snapshots"][0], "change_percent": -5, "volume": 500_000,
                              "day_low": 10}] if index < 3 else []
        step["shortable"] = {"TEST": True}
    stress = ExecutionStress(slippage_bps=0, fee_per_share=0)
    held = run_research_backtest(steps, BotConfig(), tmp_path / "short", stress, starting_cash=1000)
    trade, = read_json(tmp_path / "short" / "execution.json")["trades"]
    assert (trade["direction"], trade["entry_quantity"], trade.get("fallback", False), held["net_pnl"]) == ("short", 100, False, -110)
    for step in steps:
        step.pop("shortable")
    unborrowable = run_research_backtest(steps, BotConfig(), tmp_path / "no-borrow", stress)
    assert not unborrowable["fill_events"]


def test_research_requires_strict_chronology(tmp_path):
    with pytest.raises(ValueError, match="chronological"):
        run_research_backtest(list(reversed(sample_day())), BotConfig(), tmp_path / "isolated")


def test_research_partial_fills_respect_depth_and_limit():
    broker = ResearchBroker(1000, ExecutionStress(partial_fraction=0.5, slippage_bps=0))
    broker.now = datetime(2026, 11, 24, 11, tzinfo=EASTERN)
    order = broker.submit_order("TEST", OrderSide.BUY, 10, OrderType.LIMIT, limit_price=10)
    broker.process_quote(Quote("TEST", Decimal("10"), Decimal("10"), Decimal("10"), ask_volume=Decimal("3")))
    assert order.filled_quantity == 3
    assert order.status is OrderStatus.OPEN
    broker.process_quote(Quote("TEST", Decimal("11"), Decimal("11"), Decimal("11"), ask_volume=Decimal("100")))
    assert order.filled_quantity == 3


def test_stressed_premarket_books_reduce_fills_only_in_the_entry_window():
    broker = ResearchBroker(1000, STRESS_SCENARIOS[-1])
    broker.now = datetime(2026, 11, 24, 9, 29, tzinfo=EASTERN)
    order = broker.submit_order("TEST", OrderSide.BUY, 20, OrderType.LIMIT, limit_price=10.1, trading_session="ALL")
    quote = Quote("TEST", Decimal("10"), Decimal("10"), Decimal("10"), bid_volume=Decimal("100"), ask_volume=Decimal("100"))
    broker.process_quote(quote)
    assert order.filled_quantity == 5
    broker.now += timedelta(minutes=1)
    broker.process_quote(quote)
    assert order.status is OrderStatus.CANCELED and order.filled_quantity == 5
    sell = broker.submit_order("TEST", OrderSide.SELL, 5, OrderType.LIMIT, limit_price=9.9, trading_session="ALL")
    broker.process_quote(quote)
    assert sell.filled_quantity == 5


def test_day_order_cannot_fill_on_next_eastern_trading_date():
    broker = ResearchBroker(1000, ExecutionStress(slippage_bps=0))
    broker.now = datetime(2026, 11, 24, 19, 58, tzinfo=EASTERN)
    order = broker.submit_order("TEST", OrderSide.BUY, 10, OrderType.LIMIT, limit_price=10, trading_session="ALL")
    quote = Quote("TEST", Decimal("10"), Decimal("10"), Decimal("10"), ask_volume=Decimal("3"))
    broker.process_quote(quote)
    broker.now += timedelta(days=1)
    broker.process_quote(quote)
    assert order.status is OrderStatus.CANCELED
    assert order.filled_quantity == broker.positions["TEST"].quantity == 3


def test_research_broker_models_extended_hours_shorts_as_limit_only():
    broker = ResearchBroker(1000, ExecutionStress(slippage_bps=0))
    broker.now = datetime(2026, 11, 24, 5, tzinfo=EASTERN)
    broker.shortable = {"TEST"}
    with pytest.raises(RuntimeError, match="outside-hours market order"):
        broker.submit_order("TEST", OrderSide.SHORT, 10, OrderType.MARKET, trading_session="ALL")
    order = broker.submit_order("TEST", OrderSide.SHORT, 10, OrderType.LIMIT, limit_price=10, trading_session="ALL")
    broker.process_quote(Quote("TEST", Decimal("10"), Decimal("10"), Decimal("10"), bid_volume=Decimal("100")))
    assert order.status is OrderStatus.FILLED and broker.positions["TEST"].quantity == -10
    broker.shortable = set()
    with pytest.raises(RuntimeError, match="borrow unavailable"):
        broker.submit_order("TEST", OrderSide.SHORT, 10, OrderType.LIMIT, limit_price=10, trading_session="ALL")


def test_research_broker_overnight_is_buy_only_eligible_and_expires_at_0400():
    broker = ResearchBroker(1000, ExecutionStress(slippage_bps=0, night_partial_fraction=0.5))
    broker.now = datetime(2026, 11, 30, 21, tzinfo=EASTERN)
    broker.shortable = {"OVN", "PLAIN"}
    broker.overnight_symbols = {"OVN"}
    with pytest.raises(RuntimeError, match="invalid support_trading_session, value: NIGHT"):
        broker.submit_order("OVN", OrderSide.SHORT, 10, OrderType.LIMIT, limit_price=10, trading_session="NIGHT")
    with pytest.raises(RuntimeError, match="not eligible for overnight"):
        broker.submit_order("PLAIN", OrderSide.BUY, 10, OrderType.LIMIT, limit_price=10, trading_session="NIGHT")
    with pytest.raises(RuntimeError, match="unsupported execution session"):
        broker.submit_order("OVN", OrderSide.BUY, 10, OrderType.LIMIT, limit_price=10, trading_session="ALL")
    order = broker.submit_order("OVN", OrderSide.BUY, 10, OrderType.LIMIT, limit_price=10, trading_session="NIGHT")
    quote = Quote("OVN", Decimal("10"), Decimal("10"), Decimal("10"), ask_volume=Decimal("100"))
    broker.process_quote(quote)
    assert order.filled_quantity == 5  # thinner overnight book: night partial fraction applies
    broker.now = datetime(2026, 12, 1, 3, 59, tzinfo=EASTERN)
    assert order.status is OrderStatus.OPEN
    broker.now = datetime(2026, 12, 1, 4, tzinfo=EASTERN)
    broker.process_quote(quote)
    assert order.status is OrderStatus.CANCELED and broker.positions["OVN"].quantity == 5


def night_timeline(eligible=True):
    now = datetime(2026, 11, 30, 21, tzinfo=EASTERN)
    snapshot = dict(symbol="TEST", price=10, change_percent=3, volume=300000, average_volume=100000,
                    bid=10, ask=10, day_low=9, day_high=11)
    report = dict(score=0.9, passed=True, signals_present=3)
    steps = [dict(time=(now + timedelta(seconds=index * 5)).isoformat(), snapshots=[snapshot],
                  quotes=[dict(symbol="TEST", bid=price, ask=price, last=price, bid_volume=100000, ask_volume=100000)],
                  confirmations={"TEST": {"bullish": report, "bearish": report}}, overnight={"TEST": eligible},
                  shortable={"TEST": True})
             for index, price in enumerate((10,) * 12 + (10.4,) * 3)]
    start = datetime(2026, 12, 1, 3, 59, tzinfo=EASTERN)
    # Held-position steps carry quotes only; eligibility is remembered from earlier steps.
    steps += [dict(time=(start + timedelta(seconds=index * 5)).isoformat(), snapshots=[],
                   quotes=[dict(symbol="TEST", bid=10.5, ask=10.5, last=10.5, bid_volume=100000, ask_volume=100000)])
              for index in range(24)]
    return steps


@pytest.mark.parametrize("hour", (3, 10, 11, 21))
def test_research_never_enters_outside_premarket_even_on_an_eligible_book(tmp_path, hour):
    config = BotConfig(daily_peak_mode=True, full_account_allocation=True, highest_score_priority=True,
                       allow_fallback=True, allow_shorts=True)
    steps = night_timeline()[:15]
    for step in steps:
        step["time"] = datetime.fromisoformat(step["time"]).replace(hour=hour).isoformat()
    result = run_research_backtest(steps, config, tmp_path / "isolated", starting_cash=1000)
    assert (result["trades"], result["fill_events"], result["errors"], result["open_exposure"]) == (0, 0, 0, False)


def test_replay_does_not_invent_liquidation_or_fill_an_expired_entry(tmp_path):
    steps = sample_day()
    for step in steps:
        for quote in step["quotes"]:
            quote.update(bid=10, ask=10, last=10)
    config = BotConfig(allow_fallback=False)
    result = run_research_backtest(steps, config, tmp_path / "held", starting_cash=1000)
    assert result["trades"] == 0 and result["open_exposure"] and result["fill_events"] > 0
    assert result["missed_exit_windows"] == 1 and result["on_time_exit_rate"] == 0
    steps = steps[:2]
    steps[0]["time"] = "2026-11-24T09:29:55-05:00"
    steps[1]["time"] = "2026-11-24T09:30:00-05:00"
    expired = run_research_backtest(steps, config, tmp_path / "expired", starting_cash=1000)
    assert not expired["open_exposure"] and expired["fill_events"] == 0


def test_recorded_overnight_eligibility_survives_merge_for_replay(tmp_path):
    from god_help_tradebot.recorder import SessionRecorder
    from god_help_tradebot.research import merge_steps

    now = datetime(2026, 11, 30, 21, tzinfo=EASTERN)
    SessionRecorder(tmp_path).record_step(now, [], [Quote("TEST", Decimal("10"), Decimal("10"), Decimal("10"))],
                                          {"TEST": True, "PLAIN": False})
    write_json(tmp_path / "late.json", [{"time": now.isoformat(), "overnight": {"LATE": True}}])
    merged, = merge_steps([next(tmp_path.glob("*.jsonl")), tmp_path / "late.json"], now=now)
    assert merged["overnight"] == {"TEST": True, "PLAIN": False, "LATE": True}


@pytest.mark.parametrize("depth", [0, -1, "0.5", "NaN", "Infinity"])
def test_unexecutable_depth_does_not_count_as_research_evidence(tmp_path, depth):
    from god_help_tradebot.research import audit_dataset

    step = sample_day()[0]
    step["quotes"][0]["ask_volume"] = depth
    write_json(tmp_path / "day.json", [step])
    write_json(tmp_path / "manifest.json", {"files": ["day.json"]})
    audit, _ = audit_dataset(tmp_path, datetime.fromisoformat(step["time"]), BotConfig())
    assert audit["executable_quotes"] == 0
    assert "executable quote-depth data unavailable" in audit["reasons"]


def test_recorded_screener_estimate_is_not_an_executable_quote(tmp_path):
    from god_help_tradebot.backtest import _snapshot_from, load_timeline
    from god_help_tradebot.recorder import SessionRecorder

    now = datetime(2026, 11, 24, 11, tzinfo=EASTERN)
    loop = MonitorLoop(PaperBroker(1000), now_provider=lambda: now, recorder=SessionRecorder(tmp_path))
    estimate = replace(_snapshot_from(sample_day()[0]["snapshots"][0]), live_quote_available=False)
    loop._record([estimate])
    step, = load_timeline(next(tmp_path.glob("*.jsonl")))
    assert _snapshot_from(step["snapshots"][0]).live_quote_available is False
    assert step["quotes"] == []


def test_only_premarket_observations_count_toward_historical_entry_coverage(tmp_path):
    from god_help_tradebot.research import audit_dataset

    step = sample_day()[0]
    step["time"] = "2026-11-24T14:30:00+00:00"  # exactly 09:30 ET
    step["shortable"] = {"TEST": True}
    for report in step["confirmations"]["TEST"].values():
        report.update(asof=step["time"], orderflow_score=.8)
    write_json(tmp_path / "day.json", [step])
    write_json(tmp_path / "manifest.json", {"files": ["day.json"]})
    audit, timeline = audit_dataset(tmp_path, datetime.fromisoformat(step["time"]), premarket_strategy(BotConfig()))
    assert audit["trading_days"] == audit["executable_quotes"] == audit["signal_observations"]["orderflow"] == 0
    assert "point-in-time borrow availability unavailable" in audit["reasons"]
    assert timeline[0]["quotes"] == step["quotes"]  # still usable for managing positions opened earlier


def metrics(profit=100, trades=100):
    return dict(trades=trades, net_pnl=profit, drawdown=0.05, closed_drawdown=0.05, loss_severity=0.01,
                win_rate=.8, on_time_exit_rate=1.0,
                open_exposure=False, errors=0, trade_keys=[str(index) for index in range(trades)])


@pytest.mark.parametrize("regression", [{"win_rate": .6}, {"on_time_exit_rate": .9}, {"on_time_exit_rate": 2}])
def test_improved_profit_cannot_promote_worse_win_or_timely_exit_rates(regression):
    assert not acceptable(metrics(), {**metrics(110), **regression}, 30)


def test_all_stress_scenarios_use_the_native_stop_strategy_without_errors(tmp_path):
    results = [run_research_backtest(sample_day(), BotConfig(), tmp_path / str(index), stress, starting_cash=1000)
               for index, stress in enumerate(STRESS_SCENARIOS)]
    assert all(result["errors"] == 0 for result in results)
    assert any(result["trades"] for result in results)


def test_client_outage_cannot_guarantee_entry_cancellation_at_open():
    broker = ResearchBroker(1000, ExecutionStress(slippage_bps=0, fee_per_share=0))
    broker.now = datetime(2026, 11, 24, 9, 29, tzinfo=EASTERN)
    order = broker.submit_order("TEST", OrderSide.BUY, 10, OrderType.LIMIT, limit_price=10, trading_session="ALL")
    broker.outage = True
    broker.now = broker.now.replace(minute=30)
    broker.process_quote(Quote("TEST", Decimal("10"), Decimal("10"), Decimal("10"), ask_volume=Decimal("100")))
    assert order.status is OrderStatus.FILLED and broker.positions["TEST"].quantity == 10


def artifact(config):
    from god_help_tradebot.research import _candidate_version

    parameters = {key: getattr(config, key) for key in BOUNDS}
    parameters["entry_chase_polls"] = 1
    fingerprint = "verified-dataset"
    version = _candidate_version(parameters, fingerprint, fixed_fingerprint(config))
    pair = {"baseline": metrics(100), "candidate": metrics(110)}
    return {"version": version, "parameters": parameters, "previous": {key: getattr(config, key) for key in BOUNDS},
            "policy": POLICY, "fixed_fingerprint": fixed_fingerprint(config), "training": pair,
            "evidence": {"audit": {"ready": True, "trading_days": 1200, "fingerprint": fingerprint},
                         "walk_forward": [pair] * 3, "holdout": pair,
                         "stress": [{**pair, "scenario": asdict(stress)} for stress in STRESS_SCENARIOS],
                         "shadow": {**pair, "paired_trades": 100}}}


def test_promotion_requires_evidence_and_exact_approved_bounds():
    promotion = artifact(BotConfig())
    assert valid_promotion(promotion)
    promotion["parameters"]["entry_chase_polls"] = 5
    assert not valid_promotion(promotion)
    assert not acceptable(metrics(), metrics(110, trades=4), 30)
    assert not acceptable(metrics(), {**metrics(110), "open_exposure": True}, 30)
    assert not acceptable(metrics(), {**metrics(110), "drawdown": 0.06}, 30)
    assert not acceptable(metrics(), {**metrics(110), "missing_signals": 1}, 30)
    promotion = artifact(BotConfig())
    promotion["fixed_fingerprint"] = "different-config"
    assert not valid_promotion(promotion)


def test_previous_trading_rules_cannot_authorize_new_promotion():
    import hashlib
    import json

    promotion = artifact(BotConfig())
    promotion["version"] = hashlib.sha256(
        json.dumps(promotion["parameters"], sort_keys=True).encode()
        + promotion["evidence"]["audit"]["fingerprint"].encode()
        + b"eastern-0400-0400-overnight-buy-only-half-profit-reserve-v3"
    ).hexdigest()[:16]
    assert not valid_promotion(promotion)


def test_rule_change_archives_candidate_without_reusing_old_holdout(tmp_path, monkeypatch):
    import god_help_tradebot.research as research

    pipeline = ResearchPipeline(tmp_path / "research", tmp_path / "data")
    pipeline.initialize(BotConfig())
    old = {"version": 1, "experiments": ["old-dataset"], "candidate": {"version": "old"},
           "tested_through": "2026-11-27"}
    write_json(pipeline.root / "state.json", old)
    monkeypatch.setattr(research, "audit_dataset", lambda *args: ({"ready": False}, []))
    state = pipeline.run()
    assert state["status"] == "blocked_data"
    assert "candidate" not in state
    assert state["experiments"] == ["old-dataset"]
    assert state["prior_holdout_end"] == "2026-11-27"
    assert research.read_json(pipeline.root / "reports" / "old-previous-rules.json") == old


def test_controller_promotes_only_when_flat_and_rolls_back_persistently(tmp_path):
    from god_help_tradebot.paper import Position

    config = premarket_strategy(BotConfig())
    ledger = EquityPerformanceStore(tmp_path / "account.json", "account")
    broker = PaperBroker(1000)
    loop = MonitorLoop(broker, config, performance_store=ledger)
    root = tmp_path / "research"
    write_json(root / "policy.json", POLICY)
    promotion = artifact(config)
    write_json(root / "promotion.json", promotion)
    controller = ExecutionController(root)
    summary = LoopSummary()
    broker.positions["OTHER"] = Position(1, Decimal("10"))
    controller.tick(loop, summary)
    assert ledger.data["execution_refinements"]["active"] is None
    broker.positions.clear()
    controller.tick(loop, summary)
    assert loop.config.entry_chase_polls == 1
    assert loop.config.stop_pct == config.stop_pct
    assert loop.config.full_account_allocation == config.full_account_allocation
    restored = EquityPerformanceStore(ledger.path, "account")
    assert restored.data["execution_refinements"]["active"]["version"] == promotion["version"]
    ledger.data["trades"] = [dict(realized_pnl_usd="-1", entry_quantity=1, exit_quantity=1, entry_notional="100") for _ in range(30)]
    controller.tick(loop, summary)
    assert loop.config.entry_chase_polls == 2
    assert ledger.data["execution_refinements"]["active"] is None
    assert promotion["version"] in ledger.data["execution_refinements"]["rejected"]
    assert (root / "rollback.json").is_file()
    controller.tick(loop, summary)
    assert loop.config.entry_chase_polls == 2


def test_audit_blocks_missing_history_and_never_calls_evaluator(tmp_path):
    pipeline = ResearchPipeline(tmp_path / "research", tmp_path / "data", evaluator=lambda *args: pytest.fail("must not replay missing data"))
    pipeline.initialize(BotConfig())
    result = pipeline.run()
    assert result["status"] == "blocked_data"
    assert "five-year trading-day coverage unavailable" in result["audit"]["reasons"]
    assert not (pipeline.root / "promotion.json").exists()


def test_sequential_pipeline_reaches_shadow_only_after_all_historical_gates(tmp_path, monkeypatch):
    import god_help_tradebot.research as research

    now = datetime(2026, 11, 24, 5, tzinfo=EASTERN)
    start = now - timedelta(days=1900)
    steps = [dict(time=(start + timedelta(days=index)).isoformat(), snapshots=[{"symbol": "TEST"}]) for index in range(1900)]
    audit = dict(ready=True, fingerprint="dataset", dataset_id="generation-1", trading_days=1200,
                 last_day="2026-11-23")
    monkeypatch.setattr(research, "audit_dataset", lambda *args: (audit, steps))
    calls = []
    def evaluate(timeline, config, directory, stress):
        calls.append((config.entry_chase_polls, len(timeline), stress))
        return metrics(110 if config.entry_chase_polls == 1 else 100)
    pipeline = ResearchPipeline(tmp_path / "research", tmp_path / "data", evaluator=evaluate)
    pipeline.initialize(BotConfig())
    result = pipeline.run(now)
    assert result["status"] == "awaiting_forward_shadow"
    assert len(result["walk_forward"]) == 3
    assert len(result["stress"]) == len(STRESS_SCENARIOS) == 5
    assert result["stress"][-1]["scenario"]["premarket_spread_multiplier"] == 3
    assert not (pipeline.root / "promotion.json").exists()
    first_calls = len(calls)
    pipeline.run(now)
    assert len(calls) == first_calls
    audit["ready"] = False
    audit["reasons"] = ["temporary missing file"]
    assert pipeline.run(now)["status"] == "blocked_data"
    audit["ready"] = True
    assert pipeline.run(now)["status"] == "awaiting_forward_shadow"
    assert len(calls) == first_calls


def test_confirmation_recording_preserves_only_observed_fields(tmp_path):
    from types import SimpleNamespace
    from god_help_tradebot.recorder import SessionRecorder
    from god_help_tradebot.research import merge_steps

    when = datetime(2026, 11, 24, 11, tzinfo=EASTERN)
    recorder = SessionRecorder(tmp_path)
    recorder.record_confirmation(when, "TEST", "bullish", SimpleNamespace(score=0.8, passed=True, signals_present=2, api_secret="not-recorded"))
    merged = merge_steps(list(tmp_path.glob("*.jsonl")), now=when)
    report = merged[0]["confirmations"]["TEST"]["bullish"]
    assert report["asof"] == when.isoformat()
    assert "orderflow_score" not in report
    assert "api_secret" not in report


def test_worker_filters_credentials_and_keeps_process_isolated(tmp_path, monkeypatch):
    import subprocess
    from god_help_tradebot.research import ResearchWorker

    calls = []
    class Process:
        pid = 123
        def poll(self):
            return 0
    monkeypatch.setenv("WEBULL_API_SECRET", "must-not-inherit")
    monkeypatch.setenv("ALPHAVANTAGE_API_KEY", "must-not-inherit")
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: calls.append((args, kwargs)) or Process())
    worker = ResearchWorker(tmp_path / "research", tmp_path / "data")
    worker.tick(BotConfig())
    command, options = calls[0]
    assert "god_help_tradebot.research" in command[0]
    assert "WEBULL_API_SECRET" not in options["env"]
    assert "ALPHAVANTAGE_API_KEY" not in options["env"]
    worker.tick(BotConfig())
    assert len(calls) == 1
    worker.close()


def historical_response(times, status=200):
    from types import SimpleNamespace
    bars = [dict(time=when.isoformat(), open="1", high="2", low="0.5", close="1", volume="100") for when in times]
    return SimpleNamespace(status_code=status, json=lambda: {"result": [{"symbol": "TEST", "result": bars}]})


def test_webull_history_pages_backward_resumes_and_stops_at_empty_page(tmp_path):
    from god_help_tradebot.webull_history import WebullHistoryCollector
    from god_help_tradebot.research import read_json

    now = datetime(2026, 11, 25, 12, tzinfo=EASTERN)
    calls = []
    responses = iter([historical_response([now - timedelta(days=1), now - timedelta(days=1)]),
                      historical_response([now - timedelta(days=2)]), historical_response([])])
    def get_bars(*args, **kwargs):
        calls.append(kwargs)
        return next(responses)
    collector = WebullHistoryCollector(tmp_path, get_bars)
    collector.seed(["TEST"], now)
    assert collector.tick(now)["bars"] == 1
    assert collector.tick(now)["status"] == "cooldown"
    restored = WebullHistoryCollector(tmp_path, get_bars)
    assert restored.tick(now + timedelta(minutes=2))["bars"] == 2
    assert calls[1]["end_time"] < calls[0]["end_time"]
    assert calls[0]["trading_sessions"] == ["PRE", "RTH", "ATH", "OVN"]
    assert calls[0]["count"] == 1200
    assert "start_time" not in calls[0]
    assert restored.tick(now + timedelta(minutes=4))["status"] == "exhausted"
    assert read_json(tmp_path / "coverage.json")["promotion_eligible"] is False


def test_webull_history_does_not_loop_when_api_ignores_older_cursor(tmp_path):
    from god_help_tradebot.webull_history import WebullHistoryCollector

    now = datetime(2026, 11, 25, tzinfo=EASTERN)
    response = historical_response([now - timedelta(days=1)])
    collector = WebullHistoryCollector(tmp_path, lambda *args, **kwargs: response)
    collector.seed(["TEST"], now)
    assert collector.tick(now)["status"] == "collecting"
    assert collector.tick(now + timedelta(minutes=2))["status"] == "no_progress"
    assert collector.tick(now + timedelta(minutes=4))["status"] == "idle"


@pytest.mark.parametrize("status, expected", [(403, "permission_blocked"), (429, "rate_limited")])
def test_webull_history_handles_permissions_and_backoff_without_advancing_cursor(tmp_path, status, expected):
    from god_help_tradebot.webull_history import WebullHistoryCollector
    from god_help_tradebot.research import read_json

    now = datetime(2026, 11, 25, tzinfo=EASTERN)
    collector = WebullHistoryCollector(tmp_path, lambda *args, **kwargs: historical_response([], status))
    collector.seed(["TEST"], now)
    initial = read_json(tmp_path / "collection.json")["symbols"]["TEST-M5"]["end_time"]
    assert collector.tick(now)["status"] == expected
    assert read_json(tmp_path / "collection.json")["symbols"]["TEST-M5"]["end_time"] == initial
    assert collector.tick(now + timedelta(seconds=30))["status"] == "cooldown"


def test_webull_history_respects_minute_retention_and_daily_five_year_bounds(tmp_path):
    from god_help_tradebot.webull_history import WebullHistoryCollector
    from god_help_tradebot.research import read_json

    now = datetime(2028, 2, 29, tzinfo=EASTERN)
    minute = WebullHistoryCollector(tmp_path, lambda *args, **kwargs: historical_response([]))
    daily = WebullHistoryCollector(tmp_path, lambda *args, **kwargs: historical_response([]), timespan="D")
    minute.seed(["TEST"], now)
    daily.seed(["TEST"], now)
    records = read_json(tmp_path / "collection.json")["symbols"]
    assert records["TEST-M5"]["start_time"] == int((now.astimezone(timezone.utc) - timedelta(days=180)).timestamp() * 1000)
    assert records["TEST-D"]["start_time"] == int(datetime(2023, 2, 28, tzinfo=EASTERN).timestamp() * 1000)


def test_old_minute_cursor_stops_without_another_rejected_api_request(tmp_path):
    from god_help_tradebot.webull_history import WebullHistoryCollector
    from god_help_tradebot.research import read_json

    now = datetime(2026, 11, 29, 12, tzinfo=EASTERN)
    collector = WebullHistoryCollector(tmp_path, lambda *args, **kwargs: pytest.fail("expired cursor must not reach Webull"))
    collector.seed(["TEST"], now)
    state = read_json(collector.state_path)
    item = state["symbols"]["TEST-M5"]
    item.update(status="retry", start_time=int((now - timedelta(days=1900)).timestamp() * 1000),
                end_time=int((now - timedelta(days=181)).timestamp() * 1000), bars=1200)
    write_json(collector.state_path, state)
    result = collector.tick(now)
    assert result["status"] == "retention_limit_reached"
    assert result["bars"] == 1200
    saved = read_json(collector.state_path)["symbols"]["TEST-M5"]
    assert saved["start_time"] == int((now.astimezone(timezone.utc) - timedelta(days=180)).timestamp() * 1000)
    assert saved["end_time"] == item["end_time"]
    assert collector.tick(now + timedelta(minutes=6))["status"] == "idle"
    assert read_json(tmp_path / "coverage.json")["promotion_eligible"] is False


def test_explicit_provider_retention_error_is_terminal_not_a_retry_loop(tmp_path):
    from god_help_tradebot.webull_history import WebullHistoryCollector

    now = datetime(2026, 11, 29, 12, tzinfo=EASTERN)
    def get_bars(*args, **kwargs):
        raise RuntimeError("end_time cannot be earlier than 180 days ago for minute-level timespan")
    collector = WebullHistoryCollector(tmp_path, get_bars)
    collector.seed(["TEST"], now)
    assert collector.tick(now)["status"] == "retention_limit_reached"
    assert collector.tick(now + timedelta(minutes=6))["status"] == "idle"


@pytest.mark.parametrize("timespan, expected_status, expected_bars", [
    ("M5", "retention_limit_reached", 1),
    ("D", "collecting", 2),
])
def test_minute_boundary_finishes_collection_without_limiting_daily_history(tmp_path, timespan, expected_status, expected_bars):
    from god_help_tradebot.webull_history import WebullHistoryCollector

    now = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)
    floor = now - timedelta(days=180)
    collector = WebullHistoryCollector(tmp_path, lambda *args, **kwargs:
                                      historical_response([floor, floor - timedelta(days=1)]), timespan=timespan)
    collector.seed(["TEST"], now)
    result = collector.tick(now)
    assert result["status"] == expected_status
    assert result["bars"] == expected_bars


def test_webull_history_defers_api_calls_while_managing_position(tmp_path):
    from types import SimpleNamespace
    from god_help_tradebot.webull_history import WebullHistoryResearch

    history = WebullHistoryResearch(tmp_path, lambda *args, **kwargs: pytest.fail("must defer history for positions"))
    loop = SimpleNamespace(exit_plans={"TEST": object()})
    assert history.tick(loop)["status"] == "deferred_for_trading"


def test_daily_history_uses_verified_end_only_paging(tmp_path):
    from god_help_tradebot.webull_history import WebullHistoryCollector

    now = datetime(2026, 11, 25, tzinfo=EASTERN)
    calls = []
    def get_bars(*args, **kwargs):
        calls.append(kwargs)
        return historical_response([now - timedelta(days=1)])
    collector = WebullHistoryCollector(tmp_path, get_bars, timespan="D")
    collector.seed(["TEST"], now)
    collector.tick(now)
    assert "end_time" in calls[0]
    assert "start_time" not in calls[0]
    assert "trading_sessions" not in calls[0]


def test_historical_inputs_never_backdate_current_ratings_or_sentiment(tmp_path):
    from god_help_tradebot.historical_inputs import HistoricalInputArchive

    now = datetime(2026, 11, 25, 12, tzinfo=EASTERN)
    archive = HistoricalInputArchive(tmp_path)
    archive.ingest("TEST", "analysts", [{"buy": 10, "sell": 1}], now)
    archive.ingest("TEST", "news", [{"news_id": "1", "publish_time": (now - timedelta(days=1)).isoformat(),
                                      "sentiment": "POSITIVE"}], now)
    before = archive.features("TEST", [], now - timedelta(hours=1))
    assert "analyst_buy_ratio" not in before
    assert "news_score" not in before
    assert before["news_article_count"] == 1
    after = archive.features("TEST", [], now)
    assert after["analyst_buy_ratio"] == pytest.approx(10 / 11)
    assert after["news_score"] == 1


def test_historical_reconstruction_ignores_future_bars_and_preserves_observed_report(tmp_path):
    from god_help_tradebot.historical_inputs import HistoricalInputArchive
    from god_help_tradebot.patterns import Bar

    now = datetime(2026, 11, 25, 12, tzinfo=EASTERN)
    archive = HistoricalInputArchive(tmp_path / "archive")
    future = Bar((now + timedelta(hours=1)).isoformat(), 1, 100, 1, 100, 1000)
    assert "pattern_score" not in archive.features("TEST", [future], now)
    features = {"asof": now.isoformat(), "symbol": "TEST", "sources": {}, "missing": [], "pattern_score": 0.9,
                "bear_pattern_score": 0.2, "large_flow_ratio": 0.7}
    path = tmp_path / "features.jsonl"
    path.write_text(__import__("json").dumps({"time": now.isoformat(), "historical_features": {"TEST": features}}) + "\n")
    observed = {"score": 0.6, "passed": True, "signals_present": 2, "asof": now.isoformat()}
    step = {"time": now.isoformat(), "confirmations": {"TEST": {"bullish": dict(observed), "bearish": dict(observed)}}}
    archive.overlay_steps([step], path)
    assert step["confirmations"]["TEST"]["bullish"]["score"] == 0.6
    assert step["confirmations"]["TEST"]["bearish"]["pattern_score"] == 0.2
    assert "orderflow_score" not in step["confirmations"]["TEST"]["bullish"]


def test_historical_verified_quotes_and_borrow_overlay_without_invention(tmp_path):
    from god_help_tradebot.historical_inputs import HistoricalInputArchive

    now = datetime(2026, 11, 25, 12, tzinfo=EASTERN)
    archive = HistoricalInputArchive(tmp_path)
    archive.ingest("TEST", "quotes", [{"available_at": now.isoformat(), "bid": 10, "ask": 10.1, "last": 10,
                                        "bid_volume": 100, "ask_volume": 200}], now)
    archive.ingest("TEST", "borrow", [{"available_at": now.isoformat(), "shortable": True, "overnight_trading_supported": True}], now)
    archive.ingest("ODD", "borrow", [{"available_at": now.isoformat(), "shortable": False, "overnight_trading_supported": "yes"}], now)
    before = {"time": (now - timedelta(seconds=1)).isoformat(), "snapshots": [{"symbol": "TEST"}]}
    after = {"time": now.isoformat(), "snapshots": [{"symbol": "TEST"}, {"symbol": "ODD"}]}
    archive.overlay_steps([before, after], tmp_path / "missing-features.jsonl")
    assert not before.get("quotes") and not before.get("overnight")
    assert after["quotes"][0]["bid"] == 10
    assert after["shortable"] == {"TEST": True, "ODD": False}
    assert after["overnight"] == {"TEST": True}  # a non-boolean eligibility flag is never invented into True/False


def test_input_collector_permission_failure_is_not_an_empty_historical_signal(tmp_path):
    from god_help_tradebot.historical_inputs import WebullInputCollector
    from god_help_tradebot.research import read_json
    from types import SimpleNamespace

    collector = WebullInputCollector(tmp_path, None)
    collector.seed(["TEST"])
    collector.request = lambda item: SimpleNamespace(status_code=403)
    result = collector.tick(datetime(2026, 11, 25, 12, tzinfo=EASTERN))
    assert result["status"] == "permission_blocked"
    assert result["records"] == 0
    assert read_json(tmp_path / "coverage.json")["no_subscriptions_purchased"]


def test_collected_bar_features_export_only_completed_unadjusted_bars(tmp_path):
    import json
    from god_help_tradebot.historical_inputs import HistoricalInputArchive

    now = datetime(2026, 11, 25, 12, tzinfo=EASTERN)
    rows = []
    for index in range(31):
        stamp = now - timedelta(minutes=5 * (31 - index))
        price = 100 + index / 10
        rows.append(dict(time=stamp.isoformat(), open=price, high=price + 1, low=price - 1, close=price, volume=100))
    rows.append(dict(time=(now + timedelta(hours=1)).isoformat(), open=1, high=1000, low=1, close=1000, volume=100000))
    root = tmp_path / "bars" / "TEST-M5"
    write_json(root / "1000.json", {"adjustment": "unadjusted", "bars": rows})
    archive = HistoricalInputArchive(tmp_path / "archive")
    output = tmp_path / "features.jsonl"
    assert archive.export_bar_features(tmp_path / "bars", output, now=now) == 31
    features = [json.loads(line) for line in output.read_text().splitlines()]
    assert all(datetime.fromisoformat(row["time"]) <= now for row in features)
    assert "orderflow_score" not in features[-1]["historical_features"]["TEST"]


def test_feature_overlay_retains_only_rows_needed_by_replay(tmp_path):
    import json
    import tracemalloc
    from god_help_tradebot.historical_inputs import HistoricalInputArchive

    now = datetime(2026, 11, 25, 12, tzinfo=EASTERN)
    path = tmp_path / "features.jsonl"
    with path.open("w", encoding="utf-8") as handle:
        for index in range(12000):
            stamp = now - timedelta(minutes=index)
            feature = {"sources": {"patterns": "x" * 512}, "missing": [], "pattern_score": 0.9}
            handle.write(json.dumps({"time": stamp.isoformat(), "historical_features": {"TEST": feature}}) + "\n")
    archive = HistoricalInputArchive(tmp_path / "archive")
    step = {"time": now.isoformat(), "snapshots": [{"symbol": "TEST"}]}
    tracemalloc.start()
    try:
        archive.overlay_steps([step], path)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert step["historical_features"]["TEST"]["pattern_score"] == 0.9
    assert peak < 4 * 1024 * 1024, f"overlay retained {peak} bytes for one replay observation"


def test_feature_overlay_selects_latest_nonfuture_row_and_rejects_stale_rows(tmp_path):
    import json
    from god_help_tradebot.historical_inputs import HistoricalInputArchive

    now = datetime(2026, 11, 25, 12, tzinfo=EASTERN)
    rows = []
    for minutes, score in ((-1, 0.8), (1, 1.0), (-2, 0.6)):
        rows.append({"time": (now + timedelta(minutes=minutes)).isoformat(),
                     "historical_features": {"TEST": {"sources": {}, "missing": [], "pattern_score": score}}})
    path = tmp_path / "features.jsonl"
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    steps = [{"time": when.isoformat(), "snapshots": [{"symbol": "TEST"}]} for when in
             (now - timedelta(minutes=3), now, now + timedelta(minutes=7))]
    archive = HistoricalInputArchive(tmp_path / "archive")
    archive.overlay_steps(steps, path)
    assert "historical_features" not in steps[0]
    assert steps[1]["historical_features"]["TEST"]["pattern_score"] == 0.8
    assert "historical_features" not in steps[2]


def test_empty_replay_does_not_read_feature_archive(tmp_path):
    from god_help_tradebot.historical_inputs import HistoricalInputArchive

    path = tmp_path / "features.jsonl"
    path.write_text("not a replay feature\n")
    assert HistoricalInputArchive(tmp_path / "archive").overlay_steps([], path) == 0


def test_feature_export_releases_input_cache_between_symbols(tmp_path):
    from god_help_tradebot.historical_inputs import HistoricalInputArchive

    now = datetime(2026, 11, 25, 12, tzinfo=EASTERN)
    row = dict(time=(now - timedelta(minutes=5)).isoformat(), open=100, high=101, low=99, close=100, volume=100)
    archive = HistoricalInputArchive(tmp_path / "archive")
    for symbol in ("AAA", "BBB", "CCC"):
        archive.ingest(symbol, "analysts", [{"buy": 10, "sell": 1}], now - timedelta(days=1))
        write_json(tmp_path / "bars" / f"{symbol}-M5" / "1000.json", {"adjustment": "unadjusted", "bars": [row]})
    features = archive.features
    def checked_features(symbol, bars, when):
        result = features(symbol, bars, when)
        assert {key[0] for key in archive._loaded} <= {symbol}
        return result
    archive.features = checked_features
    assert archive.export_bar_features(tmp_path / "bars", tmp_path / "features.jsonl", now=now) == 3
    assert not archive._loaded