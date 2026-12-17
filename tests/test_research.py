import copy
import json
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
import recorded_days as rd

from god_help_tradebot import BotConfig
from god_help_tradebot.config import STRATEGY_EPOCH
from peak_scenarios import legacy_peak_config as regular_session_strategy
from god_help_tradebot.backtest import ExecutionStress, ResearchBroker, run_research_backtest as _run_research_backtest
from god_help_tradebot.paper import OrderSide, OrderType, Quote, OrderStatus
from god_help_tradebot.schedule import EASTERN
from god_help_tradebot.research import BOUNDS, POLICY, EXECUTION_RULES, LAB_FINDINGS_VERSION, STRESS_SCENARIOS, ResearchPipeline, ExecutionController, acceptable, fixed_fingerprint, valid_promotion, write_json, read_json
from god_help_tradebot.research import RECORDED_GATES, RECORDED_MINIMUMS
from god_help_tradebot import MonitorLoop, PaperBroker
from god_help_tradebot.monitor import LoopSummary
from god_help_tradebot.state import EquityPerformanceStore


def run_research_backtest(timeline, config, *args, **kwargs):
    return _run_research_backtest(timeline, regular_session_strategy(config), *args, **kwargs)


def timestamp_fixture(steps):
    for step in steps:
        for q in step.get("quotes", []):
            q["asof"] = step["time"]
        for reports in step.get("confirmations", {}).values():
            for side, report in list(reports.items()):
                reports[side] = {**report, "asof": step["time"]}
    return steps


def book(broker, price="10", bid_size="100", ask_size="100", symbol="TEST"):
    return Quote(symbol, *(Decimal(price) for _ in range(3)), Decimal(bid_size), Decimal(ask_size), asof=broker.now)


def sample_day():
    """Tuesday 2026-11-24: 09:00 scan, 09:30 open entry, spike, pullback, closing minute."""
    day = datetime(2026, 11, 24, tzinfo=EASTERN)
    snapshot = dict(symbol="TEST", price=10, change_percent=3, volume=300000, average_volume=100000,
                    bid=10, ask=10, day_low=9, day_high=11)
    report = dict(score=0.9, passed=True, signals_present=3)
    opening = day.replace(hour=9, minute=30)
    times = [day.replace(hour=9), day.replace(hour=9, second=5), day.replace(hour=9, minute=29, second=55)]
    times += [opening + timedelta(seconds=index * 5) for index in range(10)]
    steps = []
    for index, (when, price) in enumerate(zip(times, (10, 10, 10, 10, 10, 10, 13, 12.9, 12.8, 12.7, 12.6, 12.6, 12.6))):
        steps.append(dict(time=when.isoformat(), snapshots=[snapshot] if index < 4 else [],
                          quotes=[dict(symbol="TEST", bid=price, ask=price, last=price, bid_volume=100000, ask_volume=100000)],
                          confirmations={"TEST": {"bullish": report, "bearish": report}}))
    for second in (0, 10):
        steps.append(dict(time=day.replace(hour=15, minute=59, second=second).isoformat(), snapshots=[],
                          quotes=[dict(symbol="TEST", bid=12.6, ask=12.6, last=12.6, bid_volume=100000, ask_volume=100000)]))
    return timestamp_fixture(steps)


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
    # The pre-open scan arms the pick; reversals are ignored and the timed exit fills in the closing minute.
    assert result["trade_keys"] == ["TEST:long:2026-11-24T09:30:00-05:00"]
    assert (result["on_time_exit_rate"], result["missed_exit_windows"]) == (1.0, 0)
    trade, = read_json(tmp_path / "isolated" / "execution.json")["trades"]
    assert trade["last_exit_fill_at"] == "2026-11-24T15:59:10-05:00"


def test_recorded_replay_supplies_the_real_peak_inputs_and_missing_inputs_veto_promotion(tmp_path, monkeypatch):
    from god_help_tradebot.peak import PeakTracker
    from god_help_tradebot.peakstudies import PREVIOUS_RULES, STUDY_RULES
    from god_help_tradebot.backtest import run_backtest

    steps = sample_day()
    for step in steps:
        when = datetime.fromisoformat(step["time"])
        minute = int(when.timestamp() // 60)
        step["peak_inputs"] = {"TEST": {
            "rules": STUDY_RULES, "asof": when.timestamp(),
            "bars": [[minute - i, 10, 10.01, 9.99, 10, 2000] for i in range(30, 0, -1)],
            "context": {"trade_tape": {"asof": when.timestamp(), "values": [0.2]}},
            "news": {"direction": "long", "pressure": 0.3, "freshness": 0.7},
        }}
    calls = []
    update = PeakTracker.update
    def capture(self, **kwargs):
        calls.append(kwargs)
        return update(self, **kwargs)
    monkeypatch.setattr(PeakTracker, "update", capture)
    config = regular_session_strategy(BotConfig())
    result = run_research_backtest(steps, config, tmp_path / "complete", starting_cash=1000, recorded=True)
    assert calls and all(row["bars"][-1].volume == 2000 for row in calls)
    assert all(row["context"]["trade_tape"]["values"] == [0.2] and row["news"].pressure == 0.3 for row in calls)
    assert result["peak_input_gaps"] == 0 and result["truncated_peak_replay"] == 0
    calls.clear()
    assert run_backtest(steps, config, starting_cash=1000).total_trades >= 1
    assert calls and all(row["context"]["trade_tape"]["values"] == [0.2] for row in calls)
    old = run_research_backtest(sample_day(), config, tmp_path / "missing", starting_cash=1000, recorded=True)
    assert old["peak_input_gaps"] > 0
    assert not acceptable(old, {**old, "net_pnl": old["net_pnl"] + 100}, 1)
    cut = run_research_backtest(steps[:-2], config, tmp_path / "truncated", starting_cash=1000, recorded=True)
    assert cut["truncated_peak_replay"] == 1
    assert not acceptable(cut, {**cut, "net_pnl": cut["net_pnl"] + 100}, 1)
    for step in steps:
        step["peak_inputs"]["TEST"]["rules"] = PREVIOUS_RULES
    diagnostic = run_research_backtest(steps, config, tmp_path / "previous", starting_cash=1000, recorded=True)
    assert diagnostic["trades"] >= 1 and diagnostic["peak_input_gaps"] > 0


@pytest.mark.parametrize("veto", [None, "peak_input_gaps", "truncated_peak_replay", "fewer_fills", "stress"])
def test_peak_forward_confirmation_requires_untouched_days_and_robust_replays(tmp_path, monkeypatch, veto):
    from types import SimpleNamespace
    from god_help_tradebot import recorded_research, research

    dates = rd.trading_days(22)
    since = dates[0].isoformat()
    config = regular_session_strategy(BotConfig())
    rows = [{"day": day.isoformat(), "peak_steps": 10, "peak_source_polls": {"trade_tape": 6},
             "eligible": True, "fingerprint": day.isoformat()}
            for day in dates]
    calls = []
    class Pipeline:
        def __init__(self, *args):
            self.store = SimpleNamespace(today=None, days=lambda: rows)
        def replay_day(self, day, settings, stress, baseline):
            assert day > since
            calls.append((day, settings.peak_exit_score, stress))
            candidate = settings.peak_exit_score == 56
            total = 1 if not (candidate and veto == "fewer_fills") else 0
            profit = 12 if candidate else 10
            if stress is not None and candidate and veto == "stress":
                profit = 5
            return {"net_pnl": profit, "trades": total, "traded_notional": 100,
                    "win_rate": 1, "on_time_exit_rate": 1, "drawdown": 0, "loss_severity": 0,
                    **({veto: 1} if veto in ("peak_input_gaps", "truncated_peak_replay") else {})}
    monkeypatch.setattr(research, "ResearchPipeline", Pipeline)
    proposal = {"id": "score=56,run=3", "since": since, "peak_exit_score": 56, "peak_min_run_percent": 3}
    result = recorded_research.confirm_peak_forward(tmp_path / "research", config, proposal,
                                                    rd.after(dates[-1]), float("inf"))
    assert result["status"] == ("passed" if veto is None else "rejected")
    assert result["observed_source_polls"] == {"trade_tape": 120} and result["recorded_peak_steps"] == 200
    assert len(result["days"]) == 20 and dates[-1].isoformat() not in result["days"]
    rows[1]["fingerprint"] = "rewritten"
    assert recorded_research.confirm_peak_forward(tmp_path / "research", config, proposal,
                                                  rd.after(dates[-1]), float("inf"))["status"] == "rejected"
    rows[:] = rows[:10]
    calls.clear()
    assert recorded_research.confirm_peak_forward(tmp_path / "research", config, proposal,
                                                  rd.after(dates[-1]), float("inf"))["status"] == "rejected"
    proposal.pop("forward_days")
    proposal.pop("forward_fingerprints")
    assert recorded_research.confirm_peak_forward(tmp_path / "research", config, proposal,
                                                  rd.after(dates[-1]), float("inf"))["status"] == "waiting"
    assert not calls


@pytest.mark.parametrize("fallback", [False, True])
def test_execution_replay_uses_recorded_selection_signals_for_both_tiers(tmp_path, fallback):
    from god_help_tradebot.selection_signals import SELECTION_RULES

    steps = sample_day()
    for step in steps:
        when = datetime.fromisoformat(step["time"])
        if fallback and when.hour < 15:
            step["borrow"] = {s: {"source": "fixture", "asof": when.isoformat(), "shortable": True}
                              for s in ("TEST", "BETTER")}
        if step["snapshots"]:
            stronger = {**step["snapshots"][0], "symbol": "BETTER", "same_time_relative_volume": 2.0,
                        "market_relative_strength": 2.0, "selection_history_days": 3,
                        "selection_rules": SELECTION_RULES,
                        "selection_asof": when.replace(minute=when.minute // 5 * 5, second=0).isoformat()}
            step["snapshots"].append(stronger)
        step["quotes"].append({**step["quotes"][0], "symbol": "BETTER"})
        if "confirmations" in step:
            step["confirmations"]["BETTER"] = step["confirmations"]["TEST"]
            if fallback:
                for reports in step["confirmations"].values():
                    for report in reports.values():
                        report.update(score=0.1, passed=False, asof=when.isoformat())
    result = run_research_backtest(steps, regular_session_strategy(BotConfig()), tmp_path / "new-signals", starting_cash=1000)
    expected = ("TEST:short" if fallback else "BETTER:long") + ":2026-11-24T09:30:00-05:00"
    assert result["trade_keys"] == [expected]
    assert result["errors"] == 0 and not result["open_exposure"]


def test_missing_historical_signals_are_not_invented(tmp_path):
    timeline = sample_day()
    for step in timeline:
        step.pop("confirmations", None)
    result = run_research_backtest(timeline, BotConfig(daily_peak_mode=True, allow_fallback=True), tmp_path / "isolated")
    assert result["trades"] == 0
    assert result["missing_signals"] > 0


def test_current_replay_ranks_continuing_gainers_within_band_and_buying_power(tmp_path):
    from god_help_tradebot.config import regular_session_strategy as current_strategy

    stale = replace(current_strategy(BotConfig()), min_symbol_price=.01, max_symbol_price=1000,
                    account_price_priority=True, max_spread_percent=1)
    steps = sample_day()
    stocks = [("PENNY", .5, 65, 20), ("ABOVE", 45, 70, 20), ("LARGE", 17, 65, 20),
              ("RUN", 3, 45, 12), ("WEAK", 3, 3, 3), ("BADBOOK", 2, 70, 20)]
    for step in steps:
        rows, quotes, reports = [], [], {}
        for symbol, price, change, rvol in stocks:
            if step.get("snapshots"):
                rows.append(dict(symbol=symbol, price=price, change_percent=change, volume=100000 * rvol,
                                 average_volume=100000, bid=price, ask=price, day_low=price * .8, day_high=price,
                                 open_price=price * .82, previous_close=price / (1 + change / 100),
                                 **rd.reach_fields(date(2026, 11, 24))))
            spread = 1.2 if symbol == "BADBOOK" else .04  # bid below $1 remains ineligible
            quotes.append({**step["quotes"][0], "symbol": symbol, "bid": price * (1 - spread / 2),
                           "ask": price * (1 + spread / 2), "last": price})
            if step.get("confirmations"):
                reports[symbol] = step["confirmations"]["TEST"]
        step.update(snapshots=rows, quotes=quotes, confirmations=reports)
    for cash, pick in ((4.5, "RUN"), (100, "LARGE")):
        result = _run_research_backtest(steps, stale, tmp_path / pick, starting_cash=cash, recorded=True)
        assert result["trade_keys"] == [f"{pick}:long:2026-11-24T09:30:00-05:00"]
        assert result["entry_limits"]["fallback"]["submitted"] == 0


def test_replay_does_not_consume_future_rank_inputs_or_reuse_yesterdays_confirmation(tmp_path):
    from god_help_tradebot.config import regular_session_strategy as current_strategy
    from god_help_tradebot.selection_signals import SELECTION_RULES

    stale = sample_day()
    stale[0]["snapshots"][0].update(rd.reach_fields(date(2026, 11, 24)))  # one row object shared by every scan
    for step in stale:
        for report in step.get("confirmations", {}).get("TEST", {}).values():
            report["asof"] = "2026-11-23T12:00:00-05:00"
    config = current_strategy(BotConfig())
    old = _run_research_backtest(stale, config, tmp_path / "old", recorded=True)
    assert old["trades"] == 0 and old["missing_signals"] > 0
    assert not acceptable(old, old, 0)
    stale[0]["snapshots"][0].update(market_relative_strength=10, selection_rules=SELECTION_RULES,
                                    selection_asof="2026-11-24T14:00:00-05:00")
    with pytest.raises(ValueError, match="completed decision window"):
        _run_research_backtest(stale, config, tmp_path / "future", recorded=True)


def test_unobserved_book_for_stronger_read_is_not_clean_selection_evidence(tmp_path):
    from god_help_tradebot.config import regular_session_strategy as current_strategy

    day = DAYS[0]
    lines = rd.raw_day_lines(day)
    for line in lines:
        if line.get("snapshots"):
            candidate = {**line["snapshots"][0], "symbol": "LEADER", "volume": 2_000_000,
                         "open_price": 8, "day_high": 10, "change_percent": 45}
            line["snapshots"].append(candidate)
    pipeline = ResearchPipeline(tmp_path / "research", tmp_path / "data")
    rd.write_lines(tmp_path / "data", day, lines)
    pipeline.store.refresh(rd.after(day).date())
    result = pipeline.replay_window([day.isoformat()], current_strategy(BotConfig()))
    assert result["entry_quote_gaps"] > 0
    assert not acceptable(result, {**result, "net_pnl": result["net_pnl"] + 10}, 0)


def test_only_band_books_count_for_current_research_readiness_and_depth_is_never_fabricated(tmp_path):
    from god_help_tradebot.config import regular_session_strategy as current_strategy
    from god_help_tradebot.research import audit_dataset

    config = current_strategy(BotConfig())
    day = DAYS[0]
    data = tmp_path / "data"
    rd.write_day(data, day, price=20, spread=0.1)  # ask is outside, even though last is inside
    pipeline = ResearchPipeline(tmp_path / "research", data)
    pipeline.initialize(replace(config, account_price_priority=True, min_symbol_price=.01, max_symbol_price=999,
                                max_spread_percent=1))
    result = pipeline.run(rd.after(day))
    assert result["recorded"]["eligible_days"] == 0
    assert read_json(pipeline.root / "baseline.json") == asdict(config)
    step = sample_day()[3]
    step["quotes"][0].update(bid=9.7, ask=10.3, last=10)
    step["snapshots"][0].update(price=10, bid=9.7, ask=10.3)
    bundle = tmp_path / "history"
    write_json(bundle / "day.json", [step])
    write_json(bundle / "manifest.json", {"files": ["day.json"]})
    audit, timeline = audit_dataset(bundle, datetime.fromisoformat(step["time"]), config)
    assert (audit["trading_days"], audit["executable_quotes"]) == (1, 1)  # valid >5% books now count
    assert timeline[0]["quotes"] == step["quotes"]  # still usable for managing an existing position
    for depth in (None, 0):
        step["quotes"][0].update(bid_volume=depth, ask_volume=depth)
        write_json(bundle / "day.json", [step])
        audit, _ = audit_dataset(bundle, datetime.fromisoformat(step["time"]), config)
        assert (audit["trading_days"], audit["executable_quotes"]) == (0, 0)


@pytest.mark.parametrize("fallback", [False, True])
def test_opening_limit_does_not_fill_on_next_book_outside_its_price(tmp_path, fallback):
    steps = fallback_day(10)[:4] if fallback else sample_day()[:5]
    steps[-1]["quotes"][0].update(bid=12, ask=12, last=12)
    result = run_research_backtest(steps, BotConfig(), tmp_path, starting_cash=1000)
    assert result["errors"] == result["fill_events"] == 0
    order, = read_json(tmp_path / "execution.json")["orders"].values()
    assert order["order_type"] == "LIMIT" and Decimal(order["limit_price"]) == Decimal("10.05")
    assert order.get("fallback", False) is fallback


def test_confirmed_bearish_main_short_requires_borrow_and_is_closed_by_the_broker_stop(tmp_path):
    from god_help_tradebot.research import read_json

    steps = sample_day()[:11]
    for index, step in enumerate(steps):
        price = 10 if index < 6 else 11.1  # a squeeze through the 10% buy-stop (11.00) after the fill
        step["quotes"][0].update(bid=price, ask=price, last=price)
        step["snapshots"] = [{**step["snapshots"][0], "change_percent": -5, "volume": 500_000,
                              "day_low": 10}] if index < 4 else []
        step["borrow"] = {"TEST": {"source": "fixture", "asof": step["time"], "shortable": True}}
    stress = ExecutionStress(slippage_bps=0, fee_per_share=0)
    held = run_research_backtest(steps, BotConfig(), tmp_path / "short", stress, starting_cash=1000)
    trade, = read_json(tmp_path / "short" / "execution.json")["trades"]
    assert (trade["direction"], trade["entry_quantity"], trade["exit_quantity"], trade.get("fallback", False),
            trade["strategy"]) == ("short", 100, 100, False, STRATEGY_EPOCH)
    assert trade["exit_average_price"] == "11.100" and trade["outcome"] == "loss"
    assert -111 < held["net_pnl"] < -100  # about 10%: the stop, not a discretionary exit
    for step in steps:
        step.pop("borrow")
        step["shortable"] = {"TEST": True}  # a naked legacy flag cannot authorize a short
    unborrowable = run_research_backtest(steps, BotConfig(), tmp_path / "no-borrow", stress)
    assert not unborrowable["fill_events"]


def test_research_requires_strict_chronology(tmp_path):
    with pytest.raises(ValueError, match="chronological"):
        run_research_backtest(list(reversed(sample_day())), BotConfig(), tmp_path / "isolated")


def test_research_partial_fills_respect_depth_and_limit():
    broker = ResearchBroker(1000, ExecutionStress(partial_fraction=0.5, slippage_bps=0))
    broker.now = datetime(2026, 11, 24, 11, tzinfo=EASTERN)
    order = broker.submit_order("TEST", OrderSide.BUY, 10, OrderType.LIMIT, limit_price=10)
    broker.process_quote(book(broker, ask_size="3"))
    assert order.filled_quantity == 3
    assert order.status is OrderStatus.OPEN
    broker.now += timedelta(seconds=1)
    broker.process_quote(book(broker, price="11"))
    assert order.filled_quantity == 3


def test_stressed_thin_books_reduce_fills_only_while_entries_are_open():
    broker = ResearchBroker(1000, STRESS_SCENARIOS[-1])
    broker.now = datetime(2026, 11, 24, 9, 29, tzinfo=EASTERN)
    early = broker.submit_order("TEST", OrderSide.BUY, 20, OrderType.LIMIT, limit_price=10.1, trading_session="ALL")
    broker.process_quote(book(broker))
    assert early.filled_quantity == 20  # before the open the thin-book stress does not apply
    broker.now = datetime(2026, 11, 24, 10, tzinfo=EASTERN)
    order = broker.submit_order("TEST", OrderSide.BUY, 20, OrderType.LIMIT, limit_price=10.1, trading_session="CORE")
    broker.process_quote(book(broker))
    assert order.filled_quantity == 5
    broker.now = datetime(2026, 11, 24, 15, 59, tzinfo=EASTERN)  # the closing-minute exit ends the entry window
    broker.process_quote(book(broker))
    assert order.status is OrderStatus.CANCELED and order.filled_quantity == 5
    sell = broker.submit_order("TEST", OrderSide.SELL, 5, OrderType.LIMIT, limit_price=9.9, trading_session="CORE")
    broker.now += timedelta(seconds=1)
    broker.process_quote(book(broker))
    assert sell.filled_quantity == 5


def test_day_order_cannot_fill_on_next_eastern_trading_date():
    broker = ResearchBroker(1000, ExecutionStress(slippage_bps=0))
    broker.now = datetime(2026, 11, 24, 19, 58, tzinfo=EASTERN)
    order = broker.submit_order("TEST", OrderSide.BUY, 10, OrderType.LIMIT, limit_price=10, trading_session="ALL")
    quote = book(broker, ask_size="3")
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
    broker.process_quote(book(broker))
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
    quote = book(broker, symbol="OVN")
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
    return timestamp_fixture(steps)


@pytest.mark.parametrize("hour", (3, 8, 9, 16, 21))
def test_research_never_enters_outside_the_order_window_even_on_an_eligible_book(tmp_path, hour):
    config = BotConfig(daily_peak_mode=True, full_account_allocation=True, highest_score_priority=True,
                       allow_fallback=True, allow_shorts=True)
    steps = night_timeline()[:15]
    for step in steps:
        step["time"] = datetime.fromisoformat(step["time"]).replace(hour=hour).isoformat()
    timestamp_fixture(steps)
    result = run_research_backtest(steps, config, tmp_path / "isolated", starting_cash=1000)
    assert (result["trades"], result["fill_events"], result["errors"], result["open_exposure"]) == (0, 0, 0, False)


@pytest.mark.parametrize("hour", (10, 15))
def test_research_does_trade_the_same_book_while_the_order_window_is_open(tmp_path, hour):
    config = BotConfig(daily_peak_mode=True, full_account_allocation=True, highest_score_priority=True,
                       allow_fallback=True, allow_shorts=True)
    steps = night_timeline()[:15]
    for step in steps:
        step["time"] = datetime.fromisoformat(step["time"]).replace(hour=hour).isoformat()
    timestamp_fixture(steps)
    result = run_research_backtest(steps, config, tmp_path / "isolated", starting_cash=1000)
    assert result["fill_events"] > 0 and result["open_exposure"] and result["errors"] == 0


def test_replay_does_not_invent_a_liquidation_after_the_last_observed_quote(tmp_path):
    steps = sample_day()
    for step in steps:
        for quote in step["quotes"]:
            quote.update(bid=10, ask=10, last=10)  # a flat tape: no peak and no stop
    config = BotConfig(allow_fallback=False)
    held = run_research_backtest(steps[:-1], config, tmp_path / "held", starting_cash=1000)
    # the closing-minute flatten is submitted at 15:59:00, but no later quote exists to fill it
    assert held["trades"] == 0 and held["open_exposure"] and held["fill_events"] > 0
    assert held["missed_exit_windows"] == 0 and held["on_time_exit_rate"] == 0  # the bell has not occurred yet
    closed = run_research_backtest(steps, config, tmp_path / "closed", starting_cash=1000)
    assert closed["trades"] == 1 and not closed["open_exposure"]
    assert closed["missed_exit_windows"] == 0 and closed["on_time_exit_rate"] == 1
    through_bell = steps[:-1] + [dict(time="2026-11-24T16:00:00-05:00", quotes=[], snapshots=[])]
    missed = run_research_backtest(through_bell, config, tmp_path / "missed", starting_cash=1000)
    assert missed["missed_exit_windows"] == 1 and missed["open_exposure"]


def test_replay_split_adjusts_a_held_unprotected_position(tmp_path):
    steps = sample_day()
    for step in steps[5:]:
        step["halted"] = ["TEST"]  # after the stop is rejected, the protective exit cannot fill before it expires
    steps.append(dict(time="2026-11-25T09:31:00-05:00", snapshots=[], halted=["TEST"],
                      quotes=[dict(symbol="TEST", bid=12, ask=12, last=12, bid_volume=100000, ask_volume=100000)],
                      corporate_actions=[dict(symbol="TEST", type="split", ratio="2")]))
    stress = ExecutionStress(slippage_bps=0, fee_per_share=0, reject_stops=True)
    result = run_research_backtest(timestamp_fixture(steps), BotConfig(allow_fallback=False), tmp_path / "split",
                                   stress, starting_cash=1000)
    assert result["open_exposure"] and result["errors"] == 0
    assert read_json(tmp_path / "split" / "execution.json")["active"]["TEST"]["entry_quantity"] == 198


def test_replay_cancels_a_resting_entry_at_the_closing_minute_instead_of_filling_it_late():
    broker = ResearchBroker(1000, ExecutionStress(slippage_bps=0, fee_per_share=0))
    broker.now = datetime(2026, 11, 24, 15, 58, 55, tzinfo=EASTERN)
    entry = broker.submit_order("TEST", OrderSide.BUY, 10, OrderType.LIMIT, limit_price=10, trading_session="CORE")
    broker.now = broker.now.replace(minute=59, second=0)
    broker.process_quote(book(broker))
    assert entry.status is OrderStatus.CANCELED and not broker.positions.get("TEST")


def fallback_day(collapse_price):
    """A weak bearish read that main rejects (failed confirmation), then a price collapse after the fallback entry."""
    day = datetime(2026, 11, 24, tzinfo=EASTERN)
    snapshot = dict(symbol="TEST", price=10, change_percent=-0.5, volume=300000, average_volume=100000,
                    bid=10, ask=10, day_low=9.9, day_high=10.1)
    failing = dict(score=0.1, passed=False, signals_present=0)
    plan = [(9, 25, 0, 10), (9, 25, 5, 10), (9, 30, 0, 10), (9, 30, 5, 10), (10, 0, 0, 10),
            (10, 30, 0, 10), (10, 30, 5, 10), (10, 30, 10, 10), (10, 30, 15, 10),
            (11, 0, 0, collapse_price), (11, 0, 5, collapse_price),
            (15, 59, 0, collapse_price), (15, 59, 10, collapse_price)]
    steps = []
    for hour, minute, second, price in plan:
        steps.append(dict(time=day.replace(hour=hour, minute=minute, second=second).isoformat(),
                          snapshots=[snapshot] if (hour, minute) < (11, 0) else [],
                          quotes=[dict(symbol="TEST", bid=price, ask=price, last=price, bid_volume=100000, ask_volume=100000)],
                          confirmations={"TEST": {"bullish": failing, "bearish": failing}}))
    return timestamp_fixture(steps)


@pytest.mark.parametrize("price, exit_time, loss", [(5, "11:00:00", .5), (9, "11:00:00", .1), (9.5, "15:59:10", .05)])
def test_fallback_replay_has_a_broker_stop_and_otherwise_exits_in_closing_minute(tmp_path, price, exit_time, loss):
    from god_help_tradebot.research import read_json

    stress = ExecutionStress(slippage_bps=0, fee_per_share=0)
    result = run_research_backtest(fallback_day(price), BotConfig(), tmp_path / "fallback", stress, starting_cash=1000)
    trade, = read_json(tmp_path / "fallback" / "execution.json")["trades"]
    assert (trade["direction"], trade["fallback"], trade["strategy"]) == ("long", True, STRATEGY_EPOCH)  # a weak bearish read is bought
    assert result["trade_keys"] == ["TEST:long:2026-11-24T09:30:00-05:00"]
    assert result["loss_severity"] == pytest.approx(loss)  # a gap through the stop can lose more than 10%
    assert trade["last_exit_fill_at"] == f"2026-11-24T{exit_time}-05:00"
    assert (result["missed_exit_windows"], result["on_time_exit_rate"]) == (0, 1.0)
    assert result["errors"] == 0 and not result["open_exposure"]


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


@pytest.mark.parametrize("stamp,counted", [
    ("2026-11-24T14:29:59+00:00", 0),  # 09:29:59 ET: the scan is armed, but no order may be placed yet
    ("2026-11-24T14:30:00+00:00", 1),  # exactly the 09:30 open
    ("2026-11-24T20:58:59+00:00", 1),  # 15:58:59 ET: still inside the order window
    ("2026-11-24T20:59:00+00:00", 0),  # 15:59:00 ET: the closing-minute exit has begun
])
def test_only_observations_inside_the_order_window_count_toward_historical_entry_coverage(tmp_path, stamp, counted):
    from god_help_tradebot.research import audit_dataset

    step = sample_day()[0]
    step["time"] = stamp
    step["quotes"][0]["asof"] = stamp
    step["borrow"] = {"TEST": {"asof": stamp, "source": "fixture", "shortable": True}}
    for report in step["confirmations"]["TEST"].values():
        report.update(asof=step["time"], orderflow_score=.8)
    write_json(tmp_path / "day.json", [step])
    write_json(tmp_path / "manifest.json", {"files": ["day.json"]})
    audit, timeline = audit_dataset(tmp_path, datetime.fromisoformat(step["time"]), regular_session_strategy(BotConfig()))
    assert audit["trading_days"] == audit["executable_quotes"] == counted
    assert audit["signal_observations"]["orderflow"] == 2 * counted  # one report per direction
    assert ("point-in-time borrow availability unavailable" in audit["reasons"]) is not bool(counted)
    assert timeline[0]["quotes"] == step["quotes"]  # still usable for managing positions opened earlier


def metrics(profit=100, trades=100):
    return dict(trades=trades, net_pnl=profit, drawdown=0.05, closed_drawdown=0.05, loss_severity=0.01,
                win_rate=.8, on_time_exit_rate=1.0,
                open_exposure=False, errors=0, trade_keys=[str(index) for index in range(trades)])


@pytest.mark.parametrize("regression", [{"win_rate": .6}, {"on_time_exit_rate": .9}, {"on_time_exit_rate": 2}])
def test_improved_profit_cannot_promote_worse_win_or_timely_exit_rates(regression):
    assert not acceptable(metrics(), {**metrics(110), **regression}, 30)


def test_improved_profit_cannot_promote_a_setting_that_fills_fewer_trades():
    assert acceptable(metrics(trades=100), metrics(110, trades=100), 30)
    assert acceptable(metrics(trades=100), metrics(110, trades=101), 30)
    assert not acceptable(metrics(trades=100), metrics(110, trades=99), 30)
    assert not acceptable(metrics(trades=100), metrics(110, trades=99), 30, improvement=False)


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
    broker.process_quote(book(broker))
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
            "evidence": {"audit": {"ready": True, "trading_days": 1200, "fingerprint": fingerprint,
                                   "selection_signal_observations": {"same_time_relative_volume": 100, "market_relative_strength": 100}},
                         "walk_forward": [pair] * 3, "holdout": pair,
                         "stress": [{**pair, "scenario": asdict(stress)} for stress in STRESS_SCENARIOS],
                         "shadow": {**pair, "paired_trades": 100}}}


def test_promotion_requires_evidence_and_exact_approved_bounds():
    promotion = artifact(BotConfig())
    assert valid_promotion(promotion)
    promotion["parameters"]["entry_chase_polls"] = 5
    assert not valid_promotion(promotion)


def test_promotion_cannot_reuse_audit_without_new_selection_evidence():
    promotion = artifact(BotConfig())
    promotion["evidence"]["audit"].pop("selection_signal_observations")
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
    monkeypatch.setattr(research, "audit_dataset", lambda *args, **kwargs: ({"ready": False}, []))
    state = pipeline.run()
    assert state["status"] == "blocked_data"
    assert "candidate" not in state
    assert state["experiments"] == ["old-dataset"]
    assert state["prior_holdout_end"] == "2026-11-27"
    assert research.read_json(pipeline.root / "reports" / "old-previous-rules.json") == old


def test_controller_promotes_only_when_flat_and_rolls_back_persistently(tmp_path):
    from god_help_tradebot.paper import Position

    config = regular_session_strategy(BotConfig())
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
    broker.positions["OTHER"] = Position(1, Decimal("10"))
    controller.tick(loop, summary)
    assert ledger.data["execution_refinements"]["active"] is not None
    broker.positions.clear()
    controller.tick(loop, summary)
    assert loop.config.entry_chase_polls == 2
    assert ledger.data["execution_refinements"]["active"] is None
    assert promotion["version"] in ledger.data["execution_refinements"]["rejected"]
    assert (root / "rollback.json").is_file()
    controller.tick(loop, summary)
    assert loop.config.entry_chase_polls == 2


def test_idle_execution_research_needs_no_remote_position_lookup(tmp_path, monkeypatch):
    loop, ledger = lab_loop(tmp_path)
    controller = ExecutionController(tmp_path / "research")
    monkeypatch.setattr(loop.broker, "get_positions", lambda: pytest.fail("no actionable change"))
    controller.tick(loop, LoopSummary())  # no promotion
    ledger.data["execution_refinements"]["active"] = {"through_trade": 0}
    controller.tick(loop, LoopSummary())  # no rollback sample


def lab_loop(tmp_path, config=None):
    ledger = EquityPerformanceStore(tmp_path / "account.json", "account")
    return MonitorLoop(PaperBroker(1000), config or regular_session_strategy(BotConfig()), performance_store=ledger), ledger


def publish_lab_findings(root, value=1.75, checked_at="2026-11-24T22:00:00+00:00", **overrides):
    findings = dict(version=LAB_FINDINGS_VERSION, strategy_epoch=STRATEGY_EPOCH, checked_at=checked_at,
                    parameters={"peak_reversal_percent": value}, summary="strategy lab ran",
                    evidence=dict(previous_valid_hit_rate=60.0, valid_hit_rate=70.0, samples=300, days=120))
    findings.update(overrides)
    write_json(root / "lab-findings.json", findings)


@pytest.mark.parametrize("findings, expected", [
    (dict(parameters={"peak_reversal_percent": 1.25}), None),
    (dict(parameters={"peak_reversal_percent": 1}), None),
    (dict(parameters={}), {}),
    (dict(version=1, parameters={}), None),
    (dict(strategy_epoch="premarket-v1"), None),
    (dict(parameters={"peak_reversal_percent": 0.39}), None),
    (dict(parameters={"peak_reversal_percent": 2.51}), None),
    (dict(parameters={"peak_reversal_percent": float("nan")}), None),
    (dict(parameters={"peak_reversal_percent": True}), None),
    (dict(parameters={"peak_reversal_percent": "1.25"}), None),
    (dict(parameters={"peak_reversal_percent": 1.25, "stop_pct": 0.5}), None),
    (dict(parameters=[1.25]), None),
])
def test_lab_parameters_accept_only_a_current_well_formed_in_bounds_file(findings, expected):
    from god_help_tradebot.research import lab_parameters

    document = dict(version=LAB_FINDINGS_VERSION, strategy_epoch=STRATEGY_EPOCH, parameters={"peak_reversal_percent": 1.25})
    document.update(findings)
    assert lab_parameters(document) == expected
    assert lab_parameters(None) is None and lab_parameters([]) is None


@pytest.fixture
def monotonic_clock(monkeypatch):
    import time

    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    return now


def test_advisory_lab_findings_are_reported_once_without_changing_strategy(tmp_path, monotonic_clock):
    loop, ledger = lab_loop(tmp_path)
    root = tmp_path / "research"
    publish_lab_findings(root, parameters={})
    controller = ExecutionController(root)
    summary = LoopSummary()
    assert loop.config.peak_reversal_percent == 1.0
    ledger.data["active"]["TEST"] = {}  # a trade is open
    controller.sync_lab_findings(loop, summary)
    assert loop.config.peak_reversal_percent == loop._base_config.peak_reversal_percent == 1.0
    assert [event.kind for event in summary.events] == ["strategy_lab_report"]
    monotonic_clock[0] += 599
    ledger.data["active"].clear()
    controller.sync_lab_findings(loop, summary)  # throttled: the file is read at most every 10 minutes
    assert loop.config.peak_reversal_percent == 1.0 and len(summary.events) == 1
    monotonic_clock[0] += 2
    controller.sync_lab_findings(loop, summary)
    assert loop.config.peak_reversal_percent == loop._base_config.peak_reversal_percent == 1.0
    assert [event.kind for event in summary.events] == ["strategy_lab_report"]
    monotonic_clock[0] += 601
    publish_lab_findings(root, checked_at="2026-11-25T22:00:00+00:00", parameters={})
    controller.sync_lab_findings(loop, summary)
    assert [event.kind for event in summary.events] == ["strategy_lab_report", "strategy_lab_report"]
    monotonic_clock[0] += 601
    controller.sync_lab_findings(loop, summary)  # the same run is never reported twice
    assert len(summary.events) == 2


@pytest.mark.parametrize("findings", [
    dict(strategy_epoch="premarket-v1"),
    dict(parameters={"peak_reversal_percent": 9.0}),
    dict(parameters={"peak_reversal_percent": 1.5, "stop_pct": 0.5}),
    dict(version=1, parameters={}),
])
def test_stale_or_out_of_bounds_lab_findings_change_nothing(tmp_path, findings):
    loop, _ = lab_loop(tmp_path)
    publish_lab_findings(tmp_path / "research", 1.5, **findings)
    summary = LoopSummary()
    ExecutionController(tmp_path / "research").sync_lab_findings(loop, summary, force=True)
    assert loop.config.peak_reversal_percent == loop._base_config.peak_reversal_percent == 1.0
    assert summary.events == []


def test_lab_findings_are_ignored_outside_the_daily_strategy_and_without_a_ledger(tmp_path):
    legacy, _ = lab_loop(tmp_path, BotConfig())
    publish_lab_findings(tmp_path / "research")
    controller = ExecutionController(tmp_path / "research")
    summary = LoopSummary()
    controller.sync_lab_findings(legacy, summary, force=True)
    assert legacy.config.peak_reversal_percent == 1.0 and summary.events == []
    ledgerless = MonitorLoop(PaperBroker(1000), BotConfig())
    controller.sync_lab_findings(ledgerless, summary, force=True)
    assert ledgerless.config.peak_reversal_percent == 1.0 and summary.events == []


def test_restore_rejects_peak_findings_and_reports_an_unreadable_file(tmp_path, caplog):
    loop, ledger = lab_loop(tmp_path)
    root = tmp_path / "research"
    publish_lab_findings(root, 2.25)
    ledger.data["active"]["TEST"] = {}  # the restart config starts from the default, so the lab value must return at once
    ExecutionController(root).restore(loop)
    assert loop._base_config.peak_reversal_percent == loop.config.peak_reversal_percent == 1.0
    (root / "lab-findings.json").write_text("{not json", encoding="utf-8")
    ExecutionController(root).restore(loop)  # advisory file: an unreadable one keeps the last value
    assert loop.config.peak_reversal_percent == 1.0
    assert "[strategy_lab_unavailable]" in caplog.text


def test_audit_blocks_missing_history_and_never_calls_evaluator(tmp_path):
    pipeline = ResearchPipeline(tmp_path / "research", tmp_path / "data", evaluator=lambda *args, **options: pytest.fail("must not replay missing data"))
    pipeline.initialize(BotConfig())
    (pipeline.root / "history").mkdir()  # an operator-supplied bundle that is not ready
    result = pipeline.run()
    assert result["status"] == "blocked_data"
    assert result["tier"] == "recorded" and result["history_bundle"]["status"] == "not_ready"
    assert "five-year trading-day coverage unavailable" in result["audit"]["reasons"]
    assert result["audit"]["feature_export"] == {"status": "deferred_no_timeline"}
    assert result["work"]["replays"] == 0
    assert not (pipeline.root / "promotion.json").exists()


def test_without_a_history_bundle_the_recorded_tier_says_what_is_missing(tmp_path):
    pipeline = ResearchPipeline(tmp_path / "research", tmp_path / "data", evaluator=lambda *args, **options: pytest.fail("must not replay missing data"))
    pipeline.initialize(BotConfig())
    result = pipeline.run()
    assert (result["status"], result["tier"]) == ("blocked_data", "recorded")
    assert result["history_bundle"] == {"status": "not_supplied"} and "audit" not in result
    assert "0 of 10 regular-session days" in result["reason"] and "10 more trading days" in result["reason"]
    assert result["recorded"]["completed_days"] == 0 and result["recorded"]["directions"] == "long_and_short_with_observed_borrow"
    assert result["recorded"]["required_eligible_days"] == 10
    assert result["progress"]["missing"] == 10 and result["work"]["replays"] == 0
    assert read_json(pipeline.root / "report.json") == result


def test_feature_work_tracks_real_replay_window_source_content_and_products(tmp_path):
    import os

    pipeline = ResearchPipeline(tmp_path / "research", tmp_path / "data")
    pipeline.initialize(BotConfig())
    root = pipeline.root
    (root / "history").mkdir()
    now = datetime(2026, 11, 24, 10, tzinfo=EASTERN)
    archive = root / "webull"
    page = archive / "bars" / "TEST-M5" / "1000.json"
    bars = [bar_row(now - timedelta(minutes=5)), bar_row(now)]
    write_json(page, {"adjustment": "unadjusted", "bars": bars})
    assert pipeline.run(now)["audit"]["feature_export"]["status"] == "deferred_no_timeline"
    assert not (archive / "reconstructed-features.jsonl").exists()
    tape = root / "history" / "tape.json"
    write_json(tape, [{"time": now.isoformat()}])
    write_json(tape.parent / "manifest.json", {"files": [tape.name]})
    def work(when):
        return pipeline.run(when)["audit"]["feature_export"]
    later = now + timedelta(minutes=5)
    assert work(now) == {"status": "rebuilt", "rows": 1}
    assert work(later) == {"status": "unchanged_for_timeline", "rows": 1}
    write_json(tape, [{"time": later.isoformat()}])  # previously incomplete bar now matters
    assert work(later) == {"status": "rebuilt", "rows": 2}
    analysts = archive / "inputs" / "archive" / "analysts" / "TEST.json"
    write_json(analysts, {"records": [{"buy": 1, "available_at": now.isoformat(), "source": "fixture"}]})
    assert work(later)["status"] == "rebuilt"
    stamp = analysts.stat()
    analysts.write_bytes(analysts.read_bytes().replace(b'"buy": 1', b'"buy": 2'))
    os.utime(analysts, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert work(later)["status"] == "rebuilt"
    (archive / "reconstructed-features.jsonl").write_text("truncated")
    assert work(later) == {"status": "rebuilt", "rows": 2}
    page.write_text("{broken")
    broken = pipeline.run(later)  # a damaged optional bundle is reported, and the recorded tier carries on
    assert (broken["tier"], broken["history_bundle"]["status"]) == ("recorded", "error")
    assert broken["history_bundle"]["error"].endswith("Error") and "audit" not in broken


def test_unsupported_grid_reuses_only_error_free_results_on_same_data_and_config(tmp_path, monkeypatch):
    import god_help_tradebot.research as research

    now = datetime(2026, 11, 24, 10, tzinfo=EASTERN)
    steps = [{"time": (now - timedelta(days=i)).isoformat(), "snapshots": [{"symbol": "TEST"}]}
             for i in reversed(range(45))]
    audit = dict(ready=True, fingerprint="original", dataset_id="test", last_day=str(now.date()))
    monkeypatch.setattr(research, "audit_dataset", lambda *args, **kwargs: (audit, steps))
    errors = 0
    def evaluate(timeline, config, directory, stress):
        error = errors == 2 or (errors == 1 and config.max_limit_slippage_percent == 0.1)
        return {**metrics(), "errors": int(error)}
    pipeline = ResearchPipeline(tmp_path / "research", tmp_path / "data", evaluator=evaluate)
    pipeline.initialize(regular_session_strategy(BotConfig()))
    (pipeline.root / "history").mkdir()
    result = pipeline.run(now)
    assert result["status"] == "no_supported_refinement" and result["work"]["replays"] > 1
    assert result["training_search"]["tested"] > 0 and not result["training_search"]["improved_net_pnl"]
    assert pipeline.run(now)["work"] == {"checked_at": now.isoformat(), "replays": 0, "reuse": "unchanged_training_no_match"}
    baseline = read_json(pipeline.root / "baseline.json")
    write_json(pipeline.root / "baseline.json", {**baseline, "entry_chase_polls": 1})
    assert pipeline.run(now)["work"]["replays"] > 1
    audit["fingerprint"] = "corrected"
    errors = 1
    for _ in range(2):
        result = pipeline.run(now)
        assert result["work"]["replays"] > 1 and result["training_search"]["with_replay_errors"] > 0
    errors = 2
    for _ in range(2):
        result = pipeline.run(now)
        assert result["work"]["replays"] == 2  # full benchmark and training baseline; no pointless grid
        assert result["training_search"]["tested"] == 0 and result["training_search"]["baseline_blockers"] == ["errors"]
    assert not (pipeline.root / "promotion.json").exists()


def test_sequential_pipeline_reaches_shadow_only_after_all_historical_gates(tmp_path, monkeypatch):
    import god_help_tradebot.research as research

    now = datetime(2026, 11, 24, 10, tzinfo=EASTERN)
    start = now - timedelta(days=1900)
    steps = [dict(time=(start + timedelta(days=index)).isoformat(), snapshots=[{"symbol": "TEST"}]) for index in range(1900)]
    audit = dict(ready=True, fingerprint="dataset", dataset_id="generation-1", trading_days=1200,
                 last_day="2026-11-23")
    monkeypatch.setattr(research, "audit_dataset", lambda *args, **kwargs: (audit, steps))
    calls = []
    def evaluate(timeline, config, directory, stress):
        calls.append((config.entry_chase_polls, len(timeline), stress))
        return metrics(110 if config.entry_chase_polls == 1 else 100, trades=1 if len(timeline) == 1 else 100)
    pipeline = ResearchPipeline(tmp_path / "research", tmp_path / "data", evaluator=evaluate)
    pipeline.initialize(regular_session_strategy(BotConfig()))
    (pipeline.root / "history").mkdir()
    result = pipeline.run(now)
    assert result["status"] == "awaiting_forward_shadow" and result["tier"] == "history"
    assert len(result["walk_forward"]) == 3
    assert len(result["stress"]) == len(STRESS_SCENARIOS)
    assert any(row["scenario"]["share_limit"] == 4999 for row in result["stress"])
    assert result["stress"][-1]["scenario"]["entry_spread_multiplier"] == 3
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
    later = now + timedelta(minutes=1)
    tape = pipeline.live_data / "today.jsonl"
    write_json(tape, {"time": later.isoformat(), "halted": ["AAA"]})
    result = pipeline.run(later)
    assert result["work"]["replays"] == 2
    assert result["shadow"]["reason"] == "insufficient paired post-selection trades"
    reused = pipeline.run(later)
    assert reused["work"]["replays"] == 0 and reused["work"]["reuse"] == "unchanged_forward_shadow"
    write_json(tape, {"time": later.isoformat(), "halted": ["BBB"]})  # same size, corrected observation
    assert pipeline.run(later)["work"]["replays"] == 2
    write_json(tape, [{"time": later.isoformat()}, {"time": (later + timedelta(seconds=1)).isoformat()}])
    with pytest.raises(ValueError, match="future"):
        pipeline.run(later)
    promoted = pipeline.run(later + timedelta(seconds=1))
    assert promoted["work"]["replays"] == 2 and promoted["status"] == "promoted"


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


@pytest.mark.parametrize("configured", [True, False])
def test_worker_points_the_research_process_at_the_shared_log_directory(tmp_path, monkeypatch, configured):
    import subprocess
    from god_help_tradebot.research import ResearchWorker

    calls = []
    class Process:
        pid = 123
        def poll(self):
            return 0
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: calls.append(args[0]) or Process())
    logs = tmp_path / "logs"
    root = tmp_path / "research"
    ResearchWorker(root, tmp_path / "data", **({"log_dir": logs} if configured else {})).tick(BotConfig())
    command = calls[0]
    assert command[command.index("--log-dir") + 1] == str(logs if configured else root)  # the root is the default home


@pytest.mark.parametrize("configured", [True, False])
def test_main_survives_a_strategy_lab_failure_and_still_runs_the_execution_research(tmp_path, monkeypatch, capsys, configured):
    import os
    import sys
    from pathlib import Path

    import god_help_tradebot.research as research
    import god_help_tradebot.strategy_lab as lab
    import god_help_tradebot.topmovers as topmovers

    seen = {}
    def broken_lab(root_argument, config, **options):
        seen.update(root=Path(root_argument), log_dir=Path(options["log_dir"]))
        raise RuntimeError("lab exploded")
    monkeypatch.setattr(lab, "run_strategy_lab", broken_lab)
    monkeypatch.setattr(topmovers, "run_top_mover_study", lambda *args, **options: {"version": 0})
    if os.name == "posix":  # keep this process's own priority and address-space limit untouched
        import resource
        monkeypatch.setattr(resource, "setrlimit", lambda *args: None)
        monkeypatch.setattr(os, "nice", lambda increment: 0)
    root = tmp_path / "research"
    logs = tmp_path / "logs"
    arguments = ["research", "--root", str(root), "--data", str(tmp_path / "data"), "--worker-summary"]
    monkeypatch.setattr(sys, "argv", arguments + (["--log-dir", str(logs)] if configured else []))
    research.main()
    assert research.read_json(root / "strategy-lab-error.json") == {"error": "RuntimeError", "detail": "lab exploded"}
    assert not (root / "top-mover-study-error.json").exists()
    assert seen == {"root": root.resolve(), "log_dir": logs if configured else root.resolve()}
    output = capsys.readouterr().out
    assert '[execution_research]' in output and '"status": "blocked_data"' in output
    assert '"companion_errors": {"strategy_lab": "RuntimeError"}' in output


def bar_row(when, **overrides):
    row = dict(time=when.isoformat(), open="1", high="2", low="0.5", close="1", volume="100")
    row.update(overrides)
    return row


def history_page(rows, status=200):
    from types import SimpleNamespace
    return SimpleNamespace(status_code=status, json=lambda: {"result": [{"symbol": "TEST", "result": rows}]})


def historical_response(times, status=200):
    return history_page([bar_row(when) for when in times], status)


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
    assert calls[1]["end_time"] == int((now - timedelta(days=1)).timestamp() * 1000)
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


@pytest.mark.parametrize("raw, expected", [("aapl", "AAPL"), (" brk.b ", "BRK.B"), ("BAD$", None), ("", None),
                                           ("X" * 21, None), (None, None), (7, None)])
def test_only_plain_us_tickers_are_collected(raw, expected):
    from god_help_tradebot.webull_history import normalize_symbol

    assert normalize_symbol(raw) == expected


def test_seeding_is_strict_for_explicit_input_but_skips_odd_tickers_on_the_live_path(tmp_path):
    from god_help_tradebot.webull_history import WebullHistoryCollector
    from god_help_tradebot.research import read_json

    now = datetime(2026, 11, 25, 12, tzinfo=EASTERN)
    collector = WebullHistoryCollector(tmp_path, lambda *args, **kwargs: pytest.fail("seeding makes no request"))
    with pytest.raises(ValueError, match="invalid historical research symbol"):
        collector.seed(["GOOD", "BAD$"], now)
    assert collector.seed(["GOOD", "BAD$", "ok"], now, strict=False) == 1
    assert sorted(read_json(collector.state_path)["symbols"]) == ["GOOD-M5", "OK-M5"]


def test_daily_history_is_collected_before_the_five_minute_backfill(tmp_path):
    from god_help_tradebot.webull_history import WebullHistoryCollector

    now = datetime(2026, 11, 25, 12, tzinfo=EASTERN)
    requested = []
    served = {}
    def get_bars(symbols, category, timespan, **kwargs):
        key = (symbols[0], timespan)
        requested.append(key)
        served[key] = served.get(key, 0) + 1
        return historical_response([now - timedelta(days=1)] if served[key] == 1 else [])
    minute = WebullHistoryCollector(tmp_path, get_bars)
    daily = WebullHistoryCollector(tmp_path, get_bars, timespan="D")
    minute.seed(["AAA", "BBB"], now)
    daily.seed(["AAA", "BBB"], now)
    for index in range(5):
        minute.tick(now + timedelta(minutes=2 * index))
    assert [timespan for _, timespan in requested] == ["D", "D", "D", "D", "M5"]
    assert {symbol for symbol, timespan in requested if timespan == "D"} == {"AAA", "BBB"}


def test_a_symbol_that_keeps_failing_is_parked_for_a_day_then_retried(tmp_path):
    from god_help_tradebot.webull_history import MAX_RETRIES, WebullHistoryCollector
    from god_help_tradebot.research import read_json

    start = datetime(2026, 11, 25, 12, tzinfo=EASTERN)
    attempts = []
    def get_bars(*args, **kwargs):
        attempts.append(1)
        raise RuntimeError("unparseable response")
    collector = WebullHistoryCollector(tmp_path, get_bars, timespan="D")
    collector.seed(["BAD"], start)
    statuses = [collector.tick(start + timedelta(minutes=6 * index))["status"] for index in range(MAX_RETRIES)]
    assert statuses == ["retry"] * (MAX_RETRIES - 1) + ["retry_exhausted"]
    parked_at = start + timedelta(minutes=6 * (MAX_RETRIES - 1))
    assert collector.tick(parked_at + timedelta(hours=23))["status"] == "idle"
    assert len(attempts) == MAX_RETRIES  # parked: no more requests
    assert collector.tick(parked_at + timedelta(hours=24, minutes=1))["status"] == "retry"  # reopened for another try
    assert len(attempts) == MAX_RETRIES + 1
    assert read_json(collector.state_path)["symbols"]["BAD-D"]["failures"] == 1


def test_retry_blocked_reopens_a_parked_symbol_immediately(tmp_path):
    from god_help_tradebot.webull_history import MAX_RETRIES, WebullHistoryCollector

    start = datetime(2026, 11, 25, 12, tzinfo=EASTERN)
    def get_bars(*args, **kwargs):
        raise RuntimeError("unparseable response")
    collector = WebullHistoryCollector(tmp_path, get_bars, timespan="D")
    collector.seed(["BAD"], start)
    for index in range(MAX_RETRIES):
        collector.tick(start + timedelta(minutes=6 * index))
    later = start + timedelta(minutes=6 * MAX_RETRIES)
    assert collector.tick(later)["status"] == "idle"
    collector.retry_blocked()
    assert collector.tick(later)["status"] == "retry"


def test_only_consecutive_failures_park_a_symbol(tmp_path):
    from god_help_tradebot.webull_history import WebullHistoryCollector
    from god_help_tradebot.research import read_json

    start = datetime(2026, 11, 25, 12, tzinfo=EASTERN)
    outcomes = iter([None, None, "page", None, None, None])
    def get_bars(*args, **kwargs):
        if next(outcomes) is None:
            raise RuntimeError("unparseable response")
        return historical_response([start - timedelta(days=1)])
    collector = WebullHistoryCollector(tmp_path, get_bars, timespan="D")
    collector.seed(["TEST"], start)
    statuses = [collector.tick(start + timedelta(minutes=6 * index))["status"] for index in range(6)]
    assert statuses == ["retry", "retry", "collecting", "retry", "retry", "retry"]  # one success restarts the count
    assert read_json(collector.state_path)["symbols"]["TEST-D"]["failures"] == 3


def test_a_malformed_bar_is_skipped_not_repaired_and_does_not_reject_the_page(tmp_path):
    from god_help_tradebot.webull_history import WebullHistoryCollector
    from god_help_tradebot.research import read_json

    now = datetime(2026, 11, 25, 12, tzinfo=EASTERN)
    good = now - timedelta(days=2)
    rows = [bar_row(good), bar_row(now - timedelta(days=1), high="0.4"), bar_row(now - timedelta(days=3), close="-1"),
            bar_row(now - timedelta(days=4), open="0")]
    collector = WebullHistoryCollector(tmp_path, lambda *args, **kwargs: history_page(rows), timespan="D")
    collector.seed(["TEST"], now)
    result = collector.tick(now)
    assert (result["status"], result["bars"]) == ("collecting", 1)
    assert read_json(collector.state_path)["symbols"]["TEST-D"]["skipped_bars"] == 3
    page, = (tmp_path / "bars" / "TEST-D").glob("*.json")
    assert [bar["time"] for bar in read_json(page)["bars"]] == [good.isoformat()]
    assert len(page.read_text(encoding="utf-8").strip().splitlines()) == 1  # pages are stored compactly


def test_research_symbols_follow_the_bots_likely_picks_then_its_recent_trades():
    from types import SimpleNamespace
    from god_help_tradebot.screen import MarketSnapshot
    from god_help_tradebot.webull_history import WebullHistoryResearch

    def snapshot(symbol, change, volume, price=10.0):
        return MarketSnapshot(symbol, price, change, volume, 200_000, price - 0.01, price + 0.01, price * 0.9, price)
    cache = [snapshot("MILD", 4, 400_000), snapshot("BAD$", 40, 6_000_000), snapshot("HOT", 25, 3_000_000),
             snapshot("THIN", 30, 50_000), snapshot("FREE", 30, 3_000_000, price=0)]
    store = SimpleNamespace(data={"trades": [{"symbol": "old"}, {"symbol": "HOT"}]})
    loop = SimpleNamespace(config=BotConfig(), _discovery_cache=cache, performance_store=store)
    # most explosive first; an odd ticker, a thin one and a priceless one never reach a collector; no duplicates
    assert WebullHistoryResearch.research_symbols(loop) == ["HOT", "MILD", "OLD"]


def test_history_research_tick_never_fails_on_an_odd_discovered_symbol(tmp_path):
    from types import SimpleNamespace
    from god_help_tradebot.screen import MarketSnapshot
    from god_help_tradebot.webull_history import WebullHistoryResearch

    now = datetime(2026, 11, 25, 12, tzinfo=EASTERN)
    cache = [MarketSnapshot(symbol, 10.0, 25, 3_000_000, 200_000, 9.99, 10.01, 9.0, 10.0) for symbol in ("BAD$", "GOOD")]
    loop = SimpleNamespace(exit_plans={}, _pending_limit={}, _pending_exits={}, _rate_limit_backoff_active=False,
                           _consecutive_errors=0, performance_store=None, _now=lambda: now, config=BotConfig(),
                           _discovery_cache=cache)
    requested = []
    history = WebullHistoryResearch(tmp_path, lambda symbols, *args, **kwargs: requested.append(symbols) or historical_response([]))
    assert history.tick(loop)["status"] == "exhausted"  # an empty daily page, not the ValueError the odd ticker used to cause
    assert requested == [["GOOD"]]


def test_forward_m5_after_close_retains_roster_across_restart_without_using_legacy_space(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from god_help_tradebot.config import regular_session_strategy
    from god_help_tradebot.screen import MarketSnapshot
    from god_help_tradebot import webull_history as wh
    from god_help_tradebot.research import read_json
    from god_help_tradebot.selection_signals import SelectionArchive

    now = datetime(2026, 11, 27, 9, 24, tzinfo=EASTERN)  # short session
    row = MarketSnapshot("TEST", 10, -7, 800000, 100000, 10, 10, 10, 11)
    loop = SimpleNamespace(exit_plans={}, _pending_limit={}, _pending_exits={}, _rate_limit_backoff_active=False,
                           _consecutive_errors=0, performance_store=None, _now=lambda: now,
                           config=regular_session_strategy(BotConfig()),
                           _discovery_window=(now.date(), "PRE"), _discovery_cache=[row])
    calls = []
    def fetch(symbols, category, span, **kwargs):
        calls.append((symbols, span, kwargs))
        return historical_response([now.replace(hour=12, minute=55), now.replace(hour=13, minute=0)])
    monkeypatch.setattr(wh, "MAX_COLLECTION_KEYS", 0)
    wh.WebullHistoryResearch(tmp_path, fetch).tick(loop)
    assert not calls and read_json(tmp_path / "forward.json")["shortlist"] == ["TEST"]
    loop._discovery_window, loop._discovery_cache = None, []
    history = wh.WebullHistoryResearch(tmp_path, fetch)
    now = now.replace(hour=13, minute=19)
    history.tick(loop)
    assert not calls
    now += timedelta(minutes=2)
    assert history.tick(loop)["status"] == "recorded"
    assert calls[0][:2] == (["TEST"], "M5")
    assert calls[0][2]["real_time_required"] is False
    assert calls[0][2]["end_time"] == int(now.replace(hour=13, minute=0).timestamp() * 1000)
    assert calls[0][2]["trading_sessions"] == ["PRE", "RTH"]
    times, _ = SelectionArchive(tmp_path / "bars", supplemental=tmp_path / "forward-bars")._load("TEST")
    assert list(times) == [now.replace(hour=12, minute=55).timestamp()]
    assert not list((tmp_path / "bars").glob("*/*.json"))
    now += timedelta(minutes=5)
    history.tick(loop)
    assert len(calls) == 1
    history._forward_space(now + timedelta(days=46))
    assert not list((tmp_path / "forward-bars").glob("*/*.json"))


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
                                        "bid_volume": 100, "ask_volume": 200}], now, source="fixture")
    archive.ingest("TEST", "borrow", [{"available_at": now.isoformat(), "shortable": True, "overnight_trading_supported": True}], now, source="fixture")
    archive.ingest("ODD", "borrow", [{"available_at": now.isoformat(), "shortable": False, "overnight_trading_supported": "yes"}], now, source="fixture")
    before = {"time": (now - timedelta(seconds=1)).isoformat(), "snapshots": [{"symbol": "TEST"}]}
    after = {"time": now.isoformat(), "snapshots": [{"symbol": "TEST"}, {"symbol": "ODD"}]}
    archive.overlay_steps([before, after], tmp_path / "missing-features.jsonl")
    assert not before.get("quotes") and not before.get("overnight")
    assert after["quotes"][0]["bid"] == 10
    assert after["borrow"]["TEST"] == {"asof": now.isoformat(), "source": "fixture", "shortable": True}
    assert after["borrow"]["ODD"]["shortable"] is False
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


def test_m1_collector_persists_only_observed_regular_session_data_and_resumes(tmp_path):
    from god_help_tradebot.webull_history import WebullHistoryCollector
    from god_help_tradebot.research import read_json

    now = datetime(2026, 12, 3, 12, tzinfo=EASTERN)
    when = now - timedelta(days=1)
    missing = bar_row(when - timedelta(minutes=1))
    del missing["volume"]
    calls = []
    def get_bars(symbols, category, span, **kwargs):
        calls.append((symbols, span, kwargs))
        return history_page([bar_row(when), missing] if len(calls) == 1 else [])
    collector = WebullHistoryCollector(tmp_path, get_bars, timespan="M1")
    collector.seed(["TEST"], now)
    assert collector.tick(now)["bars"] == 1
    paths = list((tmp_path / "bars" / "TEST-M1").glob("*.json"))
    page = read_json(paths[0])
    assert (page["source"], page["timespan"], page["adjustment"], page["trading_sessions"]) == (
        "Webull OpenAPI", "M1", "unadjusted", ["RTH"])
    assert [(r["time"], r["timespan"]) for r in page["bars"]] == [(when.isoformat(), "M1")]
    assert calls[0][:2] == (["TEST"], "M1")
    assert calls[0][2]["trading_sessions"] == ["RTH"] and calls[0][2]["real_time_required"] is False
    assert calls[0][2]["count"] == 1200
    restored = WebullHistoryCollector(tmp_path, get_bars, timespan="M1")
    assert restored.tick(now + timedelta(minutes=1))["status"] == "exhausted"
    assert calls[1][2]["end_time"] == int(when.timestamp() * 1000) - 1


@pytest.mark.parametrize("bad", ["other_symbol", "other_span", "partial", "conflict"])
def test_m1_collector_does_not_relabel_conflicting_or_incomplete_provider_bars(tmp_path, bad):
    from types import SimpleNamespace
    from god_help_tradebot.webull_history import WebullHistoryCollector
    from god_help_tradebot.research import read_json

    now = datetime(2026, 12, 3, 12, tzinfo=EASTERN)
    row = bar_row(now - timedelta(days=1))
    series = {"symbol": "WRONG" if bad == "other_symbol" else "TEST", "timespan": "M5" if bad == "other_span" else "M1",
              "result": [row, {**row, "close": 2}] if bad == "conflict" else [row]}
    response = SimpleNamespace(status_code=200, json=lambda: {"partial": bad == "partial", "result": [series]})
    collector = WebullHistoryCollector(tmp_path, lambda *a, **kw: response, timespan="M1")
    collector.seed(["TEST"], now)
    cursor = read_json(collector.state_path)["symbols"]["TEST-M1"]["end_time"]
    assert collector.tick(now)["status"] == "retry"
    assert read_json(collector.state_path)["symbols"]["TEST-M1"]["end_time"] == cursor
    assert not (tmp_path / "bars").exists()


def test_m1_scheduler_makes_progress_without_taking_daily_and_m5_slots(tmp_path):
    from god_help_tradebot.webull_history import WebullHistoryCollector

    now = datetime(2026, 12, 3, 12, tzinfo=EASTERN)
    spans = []
    def get_bars(symbols, category, span, **kw):
        spans.append(span)
        when = now - timedelta(days=1, minutes=spans.count(span))
        return history_page([bar_row(when)])
    for span in ("M5", "D", "M1"):
        collector = WebullHistoryCollector(tmp_path, get_bars, timespan=span)
        collector.seed(["TEST"], now)
    for index in range(12):
        collector.tick(now + timedelta(minutes=index))
    assert spans == ["D", "D", "D", "M5", "M5", "M1"] * 2


def test_m1_has_a_bounded_share_of_keys_and_disk_without_discarding_existing_bars(tmp_path, monkeypatch):
    from god_help_tradebot import webull_history as history
    from god_help_tradebot.research import read_json

    monkeypatch.setattr(history, "MAX_COLLECTION_KEYS", 4)
    monkeypatch.setattr(history, "MAX_M1_KEYS", 1)
    monkeypatch.setattr(history, "M1_BUDGET", 100)
    now = datetime(2026, 12, 3, 12, tzinfo=EASTERN)
    get = lambda *a, **kw: history_page([bar_row(now - timedelta(days=1))])
    daily = history.WebullHistoryCollector(tmp_path, get, timespan="D")
    m1 = history.WebullHistoryCollector(tmp_path, get, timespan="M1")
    daily.seed(["TEST", "A", "B", "C"], now)
    m1.seed(["TEST", "A"], now)
    keys = read_json(m1.state_path)["symbols"]
    assert set(keys) == {"TEST-D", "A-D", "B-D", "TEST-M1"}
    assert m1.tick(now, only_keys={"TEST-M1"})["status"] == "storage_budget_reached"
    assert not (tmp_path / "bars" / "TEST-M1").exists()
    assert daily.tick(now + timedelta(minutes=1), only_keys={"TEST-D"})["bars"] == 1

    # A saturated pre-upgrade queue can reuse a terminal, *empty* key but never lose data/cursors.
    state = read_json(m1.state_path)
    old = state["symbols"]
    old["C-D"] = {**old.pop("TEST-M1"), "symbol": "C", "timespan": "D", "status": "exhausted", "pages": 1, "bars": 10}
    write_json(m1.state_path, state)
    m1.seed(["TEST"], now)
    assert read_json(m1.state_path)["m1_admission"] == "key_limit_no_safe_empty_slot"
    old["B-D"]["status"] = "exhausted"
    write_json(m1.state_path, state)
    m1.seed(["TEST"], now)
    saved = read_json(m1.state_path)["symbols"]
    assert set(saved) == {"TEST-D", "A-D", "C-D", "TEST-M1"}
    assert saved["TEST-D"] == old["TEST-D"] and saved["C-D"] == old["C-D"]


def test_m1_research_bootstraps_off_hours_from_comparable_daily_history(tmp_path):
    from types import SimpleNamespace
    from god_help_tradebot.webull_history import WebullHistoryCollector, WebullHistoryResearch
    from god_help_tradebot.research import read_json

    now = datetime(2026, 12, 5, 12, tzinfo=EASTERN)
    latest = now - timedelta(days=5)
    get = lambda *a, **kw: historical_response([latest])
    daily = WebullHistoryCollector(tmp_path, get, timespan="D")
    daily.seed(["TEST"], now)
    daily.tick(now)
    history = WebullHistoryResearch(tmp_path, lambda *a, **kw: pytest.fail("shared backoff applies to M1 too"))
    loop = SimpleNamespace(exit_plans={}, _pending_limit={}, _pending_exits={}, _rate_limit_backoff_active=False,
                           _consecutive_errors=0, performance_store=None, _now=lambda: now, config=BotConfig(),
                           _discovery_cache=[])
    assert history.tick(loop)["status"] == "cooldown"
    item = read_json(daily.state_path)["symbols"]["TEST-M1"]
    assert item["end_time"] == int(latest.replace(hour=0).timestamp() * 1000 + 24 * 3600 * 1000 - 1)
    assert item["start_time"] == int((now.astimezone(timezone.utc) - timedelta(days=180)).timestamp() * 1000)


# ---------------------------------------------------------------------------------------------------------------
# Recorded tier: the bot's own recorder files are the dataset (scripted replays; the real replay has its own tests)
# ---------------------------------------------------------------------------------------------------------------

WINDOW_TRADES = RECORDED_MINIMUMS["training"] + 3 * RECORDED_MINIMUMS["validation"] + RECORDED_MINIMUMS["holdout"]


def day_result(trades, per_trade, **overrides):
    """One scripted day's replay result: the numbers are the test's, the shape is the real replay's."""
    result = dict(
        trades=trades, net_pnl=trades * per_trade, gross_pnl=trades * per_trade, fees=0.0, drawdown=0.01,
        closed_drawdown=0.01, loss_severity=0.005, win_rate=1.0, wins=trades, on_time_exit_rate=1.0,
        exit_attempts=trades, on_time_exits=trades, open_exposure=False, errors=0, missing_signals=0,
        trade_keys=[f"TEST:long:{index}" for index in range(trades)], trade_returns=[per_trade / 100_000] * trades,
        traded_notional=100_000.0 * trades, order_attempts=6, max_entry_waits=2, max_exit_waits=1,
        entry_limits={}, fill_events=2 * trades)
    result.update(overrides)
    return result


def candidate_edge(effect):
    """Only the candidate under test (entry_chase_polls == 1) differs from the baseline: by effect(day, stress) a trade."""
    return lambda day, config, stress: effect(day, stress) if config.entry_chase_polls == 1 else 0.0


class ScriptedReplay:
    """Stands in for the real replay of one recorded day: `edge(day, config, stress)` is extra dollars per trade."""

    def __init__(self, edge=None, trades=3, on_call=None, fills=None):
        self.edge = edge or candidate_edge(lambda day, stress: 100.0)
        self.trades = trades
        self.on_call = on_call
        self.fills = fills
        self.calls = []

    def __call__(self, steps, config, directory, stress, **options):
        assert options == {"recorded": True}
        rows = list(steps)
        day = rows[0]["time"][:10]
        self.calls.append((day, config.entry_chase_polls, stress))
        if self.on_call:
            self.on_call()
        return day_result(self.fills(day, config, stress) if self.fills else self.trades, 100.0 + self.edge(day, config, stress))


def record_days(directory, days):
    for day in days:
        if not (directory / f"{day.isoformat()}.jsonl").exists():
            rd.write_day(directory, day)


def hourly_run(tmp_path, replay, days, *, now=None, **options):
    """What each hourly worker process does: a fresh pipeline over the days recorded so far."""
    data = tmp_path / "data"
    record_days(data, days)
    pipeline = ResearchPipeline(tmp_path / "research", data, replay, **options)
    pipeline.initialize(regular_session_strategy(BotConfig()))  # the live bot's configuration, as research main() builds it
    return pipeline.run(now or rd.after(days[-1]))


def test_recorded_tier_waits_for_enough_eligible_days_and_says_how_many_more(tmp_path):
    days = rd.trading_days(9)
    replay = ScriptedReplay()
    result = hourly_run(tmp_path, replay, days)
    assert (result["status"], result["tier"]) == ("blocked_data", "recorded")
    assert "9 of 10 regular-session days" in result["reason"] and "about 1 more trading day" in result["reason"]
    recorded = result["recorded"]
    assert (recorded["source"], recorded["coverage_mode"], recorded["directions"]) == ("bot-recorder", "recorded", "long_only")
    assert "shorts cannot be validated" in recorded["directions_note"]
    assert (recorded["completed_days"], recorded["eligible_days"], recorded["required_eligible_days"]) == (9, 9, 10)
    assert result["progress"]["stage"] == "collecting_days" and result["progress"]["missing"] == 1
    assert replay.calls == [] and result["work"]["replays"] == 0
    assert not (tmp_path / "research" / "promotion.json").exists()
    assert read_json(tmp_path / "research" / "report.json") == result


def test_todays_partial_recorder_file_is_not_a_completed_day(tmp_path):
    days = rd.trading_days(10)
    replay = ScriptedReplay()
    during = hourly_run(tmp_path, replay, days, now=rd.at(days[-1], "11:00:00"))
    assert during["status"] == "blocked_data" and during["recorded"]["partial_days"] == 1
    assert during["recorded"]["completed_days"] == during["recorded"]["eligible_days"] == 9
    assert "9 of 10 regular-session days" in during["reason"] and replay.calls == []
    done = hourly_run(tmp_path, replay, days)
    assert done["recorded"]["eligible_days"] == 10 and done["recorded"]["partial_days"] == 0
    assert done["status"] == "blocked_trades" and len(replay.calls) == 10


def test_too_few_baseline_trades_stop_the_experiment_before_any_candidate_is_replayed(tmp_path):
    days = rd.trading_days(10)
    replay = ScriptedReplay()
    result = hourly_run(tmp_path, replay, days)
    assert result["status"] == "blocked_trades"
    assert f"a window needs {WINDOW_TRADES} baseline trades" in result["reason"]
    assert "30 found on 10 verified days" in result["reason"] and "more trading days" in result["reason"]
    assert (result["progress"]["stage"], result["progress"]["have"], result["progress"]["required"]) == ("baseline_trades", 30, WINDOW_TRADES)
    assert result["recorded"]["verified_days"] == 10 and result["recorded"]["baseline_trades"] == 30
    assert {entry_polls for _, entry_polls, _ in replay.calls} == {BotConfig().entry_chase_polls}  # baseline only
    assert "candidate" not in result and not (tmp_path / "research" / "promotion.json").exists()


def test_unchanged_recorded_days_are_never_replayed_twice(tmp_path):
    days = rd.trading_days(12)
    replay = ScriptedReplay()
    first = hourly_run(tmp_path, replay, days)
    assert first["status"] == "blocked_trades" and first["work"]["replays"] == 12 and first["work"]["cache_hits"] == 0
    second = hourly_run(tmp_path, replay, days)
    assert second["status"] == "blocked_trades" and len(replay.calls) == 12
    assert second["work"]["replays"] == 0 and second["work"]["cache_hits"] == 12
    assert second["work"]["reuse"] == "cached_replays"
    rd.write_day(tmp_path / "data", days[3], price=10.5)  # a corrected file is a different day: only it is replayed again
    third = hourly_run(tmp_path, replay, days)
    assert third["work"]["replays"] == 1 and third["work"]["cache_hits"] == 11 and len(replay.calls) == 13


def test_a_spent_run_budget_stops_replays_and_later_runs_resume_from_the_cache(tmp_path):
    days = rd.trading_days(12)
    ticks = [0.0]
    def spend():
        ticks[0] += 10.0
    replay = ScriptedReplay(on_call=spend)
    results = [hourly_run(tmp_path, replay, days, clock=lambda: ticks[0], budget_seconds=25) for _ in range(4)]
    assert [result["status"] for result in results] == ["blocked_replay_budget"] * 3 + ["blocked_trades"]
    assert "run budget" in results[0]["reason"] and results[0]["progress"]["next"] == "continues on the next hourly run"
    assert [result["work"]["replays"] for result in results] == [3, 3, 3, 3]  # a replay never starts past the deadline
    assert [result["work"]["cache_hits"] for result in results] == [0, 3, 6, 9]
    assert len(replay.calls) == 12  # each recorded day was replayed exactly once across all four runs


DAYS = rd.trading_days(30)
INDEX = {day.isoformat(): position for position, day in enumerate(DAYS)}
LIVE_KNOBS = {key: getattr(BotConfig(), key) for key in BOUNDS}


def iso(days):
    return [day.isoformat() for day in days]


def test_a_candidate_passing_every_gate_is_promoted_only_after_the_forward_shadow(tmp_path):
    replay = ScriptedReplay()
    selected = hourly_run(tmp_path, replay, DAYS[:22])
    assert (selected["status"], selected["tier"]) == ("awaiting_forward_shadow", "recorded")
    assert selected["candidate"]["parameters"] == {**LIVE_KNOBS, "entry_chase_polls": 1}
    window = selected["window"]
    assert window["training_days"] == iso(DAYS[:7])
    assert window["fold_days"] == [iso(DAYS[7:11]), iso(DAYS[11:15]), iso(DAYS[15:19])]
    assert window["holdout_days"] == iso(DAYS[19:22])
    assert (window["first_day"], window["last_day"]) == (DAYS[0].isoformat(), DAYS[21].isoformat())
    assert window["dataset_id"] == f"recorded-{window['fingerprint'][:16]}" and window["prior_holdout_end"] is None
    assert len(selected["walk_forward"]) == 3 and len(selected["stress"]) == len(STRESS_SCENARIOS)
    assert selected["shadow"]["paired_trades"] == 0 and "0 of 8 paired trades" in selected["reason"]
    assert (selected["progress"]["stage"], selected["progress"]["required"]) == ("forward_shadow", 8)
    assert not (tmp_path / "research" / "promotion.json").exists()
    assert selected["tested_through"] == DAYS[21].isoformat()  # the holdout is burned from selection on

    waiting = hourly_run(tmp_path, replay, DAYS[:24])  # two shadow days: 6 paired trades are not enough
    assert waiting["status"] == "awaiting_forward_shadow" and "6 of 8 paired trades" in waiting["reason"]
    assert waiting["shadow"]["days"] == iso(DAYS[22:24]) and waiting["work"]["replays"] == 4
    assert not (tmp_path / "research" / "promotion.json").exists()

    promoted = hourly_run(tmp_path, replay, DAYS[:25])
    assert promoted["status"] == "promoted" and promoted["window"] == window
    assert (promoted["work"]["replays"], promoted["work"]["cache_hits"]) == (2, 4)  # only the newest day is new
    promotion = read_json(tmp_path / "research" / "promotion.json")
    assert valid_promotion(promotion) and promotion["tier"] == "recorded"
    assert promotion["parameters"] == {**LIVE_KNOBS, "entry_chase_polls": 1} and promotion["previous"] == LIVE_KNOBS
    assert promotion["rollback_trades"] == RECORDED_MINIMUMS["shadow"] and promotion["policy"] == POLICY
    evidence = promotion["evidence"]
    assert (evidence["audit"]["source"], evidence["audit"]["coverage_mode"]) == ("bot-recorder", "recorded")
    assert evidence["audit"]["day_hashes"] == window["days"] and evidence["audit"]["directions"] == "long_only"
    assert evidence["shadow"]["days"] == iso(DAYS[22:25]) and evidence["shadow"]["paired_trades"] == 9
    assert len(evidence["walk_forward"]) == 3 and len(evidence["stress"]) == len(STRESS_SCENARIOS)
    assert evidence["significance"]["passed"] and evidence["significance"]["effect_bps"] >= RECORDED_GATES["min_effect_bps"]
    assert "password" not in json.dumps(promotion).lower() and "account" not in json.dumps(promotion).lower()


def test_new_days_extend_the_forward_shadow_without_touching_the_frozen_window(tmp_path):
    replay = ScriptedReplay()
    first = hourly_run(tmp_path, replay, DAYS[:22])
    window, version = first["window"], first["candidate"]["version"]
    second = hourly_run(tmp_path, replay, DAYS[:23])
    assert second["status"] == "awaiting_forward_shadow"  # not blocked_dataset_changed
    assert (second["window"]["fingerprint"], second["candidate"]["version"]) == (window["fingerprint"], version)
    assert second["shadow"]["days"] == [DAYS[22].isoformat()] and second["shadow"]["paired_trades"] == 3
    assert second["work"]["replays"] == 2 and second["work"]["cache_hits"] == 0  # baseline and candidate of the new day only
    assert second["tested_through"] == DAYS[21].isoformat() and second["experiments"] == [window["dataset_id"]]
    third = hourly_run(tmp_path, replay, DAYS[:23])  # nothing new: nothing replayed
    assert third["status"] == "awaiting_forward_shadow" and third["work"]["replays"] == 0
    assert third["shadow"]["paired_trades"] == 3


def test_a_frozen_day_that_changes_discards_the_experiment_and_its_holdout_stays_burned(tmp_path):
    replay = ScriptedReplay()
    first = hourly_run(tmp_path, replay, DAYS[:22])
    version = first["candidate"]["version"]
    rd.write_day(tmp_path / "data", DAYS[20], price=11.0)  # a frozen holdout day is rewritten
    changed = hourly_run(tmp_path, replay, DAYS[:22])
    assert changed["status"] == "blocked_dataset_changed" and DAYS[20].isoformat() in changed["reason"]
    assert "candidate" not in changed and changed["prior_holdout_end"] == DAYS[21].isoformat()
    assert (tmp_path / "research" / "reports" / f"{version}-dataset-changed.json").is_file()
    waiting = hourly_run(tmp_path, replay, DAYS[:22])
    assert waiting["status"] == "blocked_new_holdout" and "0 of 8 baseline trades" in waiting["reason"]
    assert waiting["progress"]["stage"] == "new_holdout" and waiting["work"]["replays"] == 0
    fresh = hourly_run(tmp_path, replay, DAYS[:25])
    assert fresh["status"] == "awaiting_forward_shadow"  # a new experiment, validated on days the old one never saw
    assert fresh["window"]["holdout_days"] == iso(DAYS[22:25])
    assert all(day > fresh["window"]["prior_holdout_end"] for day in fresh["window"]["holdout_days"])
    assert fresh["window"]["fingerprint"] != first["window"]["fingerprint"]
    assert fresh["experiments"] == [first["window"]["dataset_id"], fresh["window"]["dataset_id"]]


def test_a_rejected_experiments_holdout_days_are_never_the_next_holdout(tmp_path):
    def effect(day, stress):
        return -1100.0 if stress is not None and STRESS_SCENARIOS.index(stress) == 2 else 100.0
    replay = ScriptedReplay(candidate_edge(effect))
    first = hourly_run(tmp_path, replay, DAYS[:22])
    assert first["status"] == "rejected_stress"
    calls = len(replay.calls)
    waiting = hourly_run(tmp_path, replay, DAYS[:22])  # no day after the burned holdout: nothing to validate on
    assert waiting["status"] == "blocked_new_holdout" and len(replay.calls) == calls
    assert waiting["prior_holdout_end"] == DAYS[21].isoformat()
    later = hourly_run(tmp_path, replay, DAYS[:25])
    assert later["status"] == "rejected_stress"
    burned = set(first["window"]["holdout_days"])
    assert burned.isdisjoint(later["window"]["holdout_days"]) and later["window"]["holdout_days"] == iso(DAYS[22:25])
    archived = read_json(tmp_path / "research" / "reports" / f"{first['candidate']['version']}.json")
    assert archived["window"]["holdout_days"] == first["window"]["holdout_days"]
    assert later["experiments"] == [first["window"]["dataset_id"], later["window"]["dataset_id"]]


BOOTSTRAP_NOISE = {7: 800, 8: 14, 9: 14, 10: -400, 11: 800, 12: 14, 13: 14, 14: -400, 15: 800, 16: 14, 17: 14, 18: -400,
                   19: 800, 20: 14, 21: -400}  # every fold and the holdout gain, driven by one lucky day in each


@pytest.mark.parametrize("name, effect, status, fragment", [
    ("fold", lambda day, stress: -1100.0 if INDEX[day] == 12 else 100.0, "rejected_validation", "walk-forward fold 2 of 3 failed"),
    ("holdout", lambda day, stress: -1100.0 if INDEX[day] == 20 else 100.0, "rejected_holdout", "holdout failed"),
    ("effect", lambda day, stress: 1.0, "rejected_significance", "effect 0.1 bps (needs 5)"),
    ("bootstrap", lambda day, stress: BOOTSTRAP_NOISE.get(INDEX[day], 100.0), "rejected_significance", "bootstrap lower bound"),
    ("stress", lambda day, stress: -1100.0 if stress is not None and STRESS_SCENARIOS.index(stress) == 2 else 100.0,
     "rejected_stress", "stress scenario 3"),
])
def test_every_gate_alone_prevents_a_promotion(tmp_path, name, effect, status, fragment):
    replay = ScriptedReplay(candidate_edge(effect))
    result = hourly_run(tmp_path, replay, DAYS[:22])
    assert result["status"] == status and fragment in result["reason"], result["reason"]
    assert not (tmp_path / "research" / "promotion.json").exists()
    assert result["candidate"]["parameters"]["entry_chase_polls"] == 1  # it was selected and then stopped by this gate
    assert result["tested_through"] == DAYS[21].isoformat()
    reached = {"fold": (2, False, 0), "holdout": (3, True, 0), "effect": (3, True, 0), "bootstrap": (3, True, 0),
               "stress": (3, True, 3)}[name]  # (walk-forward folds run, holdout run, stress scenarios run)
    assert (len(result["walk_forward"]), "holdout" in result, len(result.get("stress", []))) == reached
    if name == "bootstrap":  # only the bootstrap bound fails: the effect size and the day counts alone would pass
        evidence = result["significance"]
        assert evidence["effect_bps"] >= evidence["required_effect_bps"] and evidence["improved_days"] > evidence["worsened_days"]
        assert evidence["bootstrap"]["lower"] <= 0 < evidence["bootstrap"]["mean"]
    if name == "effect":
        assert result["significance"]["bootstrap"]["lower"] > 0  # consistent but too small to matter


def test_a_failing_forward_shadow_rejects_the_candidate(tmp_path):
    replay = ScriptedReplay(candidate_edge(lambda day, stress: -1100.0 if INDEX[day] > 21 else 100.0))
    assert hourly_run(tmp_path, replay, DAYS[:22])["status"] == "awaiting_forward_shadow"
    result = hourly_run(tmp_path, replay, DAYS[:25])
    assert result["status"] == "rejected_shadow" and "forward shadow failed" in result["reason"]
    assert result["shadow"]["paired_trades"] == 9 and not (tmp_path / "research" / "promotion.json").exists()


def test_backfilling_sessions_before_candidate_freeze_does_not_count_as_forward_shadow(tmp_path):
    replay = ScriptedReplay()
    now = rd.at(DAYS[24], "14:00:00")
    selected = hourly_run(tmp_path, replay, DAYS[:22], now=now)
    assert selected["status"] == "awaiting_forward_shadow"
    backfilled = hourly_run(tmp_path, replay, DAYS[:25])
    assert backfilled["shadow"]["days"] == []
    assert not (tmp_path / "research" / "promotion.json").exists()


def test_a_recent_execution_change_delays_a_promotion_until_the_minimum_interval(tmp_path):
    replay = ScriptedReplay()
    assert hourly_run(tmp_path, replay, DAYS[:22])["status"] == "awaiting_forward_shadow"
    write_json(tmp_path / "research" / "rollback.json", {"version": "older-change", "at": rd.at(DAYS[21], "12:00:00").isoformat()})
    waiting = hourly_run(tmp_path, replay, DAYS[:25])
    assert waiting["status"] == "blocked_interval" and "3 of 5 recorded days" in waiting["reason"]
    assert waiting["stage"] == "awaiting_forward_shadow" and waiting["last_change_day"] == DAYS[21].isoformat()
    assert (waiting["progress"]["stage"], waiting["progress"]["missing"]) == ("interval", 2)
    assert not (tmp_path / "research" / "promotion.json").exists()
    ready = hourly_run(tmp_path, replay, DAYS[:27])
    assert ready["status"] == "promoted"
    promotion = read_json(tmp_path / "research" / "promotion.json")
    assert promotion["evidence"]["interval"] == {"days_since_last_change": 5, "required": 5} and valid_promotion(promotion)


def test_a_setting_that_fills_fewer_trades_than_the_baseline_is_never_selected(tmp_path):
    # entry_chase_polls == 1 earns twice as much per trade but misses one entry on the first day: fills outrank profit
    replay = ScriptedReplay(fills=lambda day, config, stress: 2 if config.entry_chase_polls == 1 and INDEX[day] == 0 else 3)
    result = hourly_run(tmp_path, replay, DAYS[:22])
    assert result["status"] == "no_supported_refinement" and "candidate" not in result
    assert result["training_search"]["improved_net_pnl"] == 1 and result["training_search"]["with_minimum_trades"] > 0
    assert not (tmp_path / "research" / "promotion.json").exists()


def test_without_a_better_setting_nothing_changes_and_unchanged_data_is_not_searched_again(tmp_path):
    replay = ScriptedReplay(edge=lambda day, config, stress: 0.0)
    first = hourly_run(tmp_path, replay, DAYS[:22])
    assert first["status"] == "no_supported_refinement" and "candidate" not in first
    assert first["training_search"]["tested"] > 0 and first["training_search"]["improved_net_pnl"] == 0
    assert "none beat the baseline" in first["reason"] and not (tmp_path / "research" / "promotion.json").exists()
    calls = len(replay.calls)
    again = hourly_run(tmp_path, replay, DAYS[:22])
    assert again["status"] == "no_supported_refinement" and len(replay.calls) == calls
    assert again["work"]["replays"] == 0 and again["work"]["reuse"] == "unchanged_training_no_match"
    assert "5 more verified days" in again["reason"]
    later = hourly_run(tmp_path, replay, DAYS[:27])  # five more verified days: worth searching again
    assert later["status"] == "no_supported_refinement" and later["work"]["replays"] > 0 and len(replay.calls) > calls


@pytest.fixture(scope="module")
def recorded_promotion(tmp_path_factory):
    """A real recorded-tier promotion: selected over 22 scripted days, then confirmed by the next three."""
    base = tmp_path_factory.mktemp("recorded-promotion")
    replay = ScriptedReplay()
    assert hourly_run(base, replay, DAYS[:22])["status"] == "awaiting_forward_shadow"
    assert hourly_run(base, replay, DAYS[:25])["status"] == "promoted"
    return read_json(base / "research" / "promotion.json")


def _no_effect(promotion):
    for part in (*promotion["evidence"]["walk_forward"], promotion["evidence"]["holdout"]):
        part["candidate"]["by_day"] = copy.deepcopy(part["baseline"]["by_day"])


TAMPERS = {
    "version": lambda p: p.update(version="0" * 16),
    "out_of_bounds": lambda p: p["parameters"].update(entry_chase_polls=5),
    "fractional_poll_count": lambda p: p["parameters"].update(entry_chase_polls=1.5),
    "nothing_changes": lambda p: p.update(parameters=dict(p["previous"])),
    "missing_fold": lambda p: p["evidence"]["walk_forward"].pop(),
    "repeated_fold": lambda p: p["evidence"]["walk_forward"].__setitem__(1, p["evidence"]["walk_forward"][0]),
    "failed_fold": lambda p: p["evidence"]["walk_forward"][1]["candidate"].update(net_pnl=0.0),
    "failed_holdout": lambda p: p["evidence"]["holdout"]["candidate"].update(net_pnl=-1.0),
    "fewer_fills_on_the_holdout": lambda p: p["evidence"]["holdout"]["candidate"].update(
        trades=p["evidence"]["holdout"]["baseline"]["trades"] - 1),
    "no_effect_size": _no_effect,
    "missing_stress": lambda p: p["evidence"]["stress"].pop(),
    "other_stress_scenario": lambda p: p["evidence"]["stress"][0]["scenario"].update(slippage_bps=0),
    "policy_version": lambda p: p["policy"].update(version=POLICY["version"] + 1),
    "policy_minimum": lambda p: p["policy"]["recorded"]["minimum_trades"].update(holdout=1),
    "forged_day_hash": lambda p: p["evidence"]["audit"]["day_hashes"].update({DAYS[0].isoformat(): "forged"}),
    "shadow_inside_window": lambda p: p["evidence"]["shadow"]["days"].__setitem__(0, p["evidence"]["audit"]["last_day"]),
    "shadow_before_selection": lambda p: p.update(selected_at=p["promoted_at"]),
    "inflated_pairs": lambda p: p["evidence"]["shadow"].update(paired_trades=p["evidence"]["shadow"]["paired_trades"] + 1),
    "losing_shadow": lambda p: p["evidence"]["shadow"]["candidate"].update(net_pnl=-1.0),
    "history_tier": lambda p: p.update(tier="history"),
    "foreign_source": lambda p: p["evidence"]["audit"].update(source="vendor"),
    "relabelled_as_history": lambda p: p["evidence"]["audit"].update(tier="history", coverage_mode="five_year", source="vendor"),
    "rollback_window": lambda p: p.update(rollback_trades=30),
    "rollback_drawdown": lambda p: p.update(rollback_drawdown=0.5),
    "interval_policy": lambda p: p["evidence"]["interval"].update(required=1),
    "recent_change": lambda p: p["evidence"]["interval"].update(days_since_last_change=2),
}


def test_a_pipeline_written_recorded_promotion_is_valid(recorded_promotion):
    assert valid_promotion(recorded_promotion)
    assert valid_promotion(json.loads(json.dumps(recorded_promotion)))


@pytest.mark.parametrize("name", sorted(TAMPERS))
def test_a_tampered_recorded_promotion_is_rejected(recorded_promotion, name):
    promotion = copy.deepcopy(recorded_promotion)
    TAMPERS[name](promotion)
    assert promotion != recorded_promotion
    assert not valid_promotion(promotion)


def recorded_controller(tmp_path, promotion):
    config = regular_session_strategy(BotConfig())
    ledger = EquityPerformanceStore(tmp_path / "account.json", "account")
    broker = PaperBroker(1000)
    loop = MonitorLoop(broker, config, performance_store=ledger)
    root = tmp_path / "research"
    write_json(root / "policy.json", POLICY)
    write_json(root / "promotion.json", promotion)
    return loop, ledger, broker, ExecutionController(root), root


def live_trades(count, pnl):
    return [dict(realized_pnl_usd=str(pnl), entry_quantity=1, exit_quantity=1, entry_notional="100") for _ in range(count)]


def test_the_controller_applies_a_recorded_promotion_only_while_flat_and_starts_probation(tmp_path, recorded_promotion):
    from god_help_tradebot.paper import Position

    loop, ledger, broker, controller, root = recorded_controller(tmp_path, recorded_promotion)
    broker.positions["OTHER"] = Position(1, Decimal("10"))
    controller.tick(loop, LoopSummary())
    assert ledger.data["execution_refinements"]["active"] is None and loop.config.entry_chase_polls == 2
    broker.positions.clear()
    summary = LoopSummary()
    controller.tick(loop, summary)
    active = ledger.data["execution_refinements"]["active"]
    assert loop.config.entry_chase_polls == 1 and loop.config.exit_chase_polls == LIVE_KNOBS["exit_chase_polls"]
    assert active["version"] == recorded_promotion["version"] and active["probation"] is True
    assert active["rollback_trades"] == RECORDED_MINIMUMS["shadow"] and active["previous"] == LIVE_KNOBS
    assert active["baseline_drawdown"] == recorded_promotion["rollback_drawdown"]
    assert any(event.kind == "research_promotion" for event in summary.events)


def test_the_controller_skips_a_recorded_promotion_judged_against_other_settings(tmp_path, recorded_promotion):
    loop, ledger, _, controller, _ = recorded_controller(tmp_path, recorded_promotion)
    loop._base_config = replace(loop._base_config, exit_chase_polls=3)  # the live settings moved since the experiment
    loop.config = ledger.effective_config(loop._base_config)
    controller.tick(loop, LoopSummary())
    assert ledger.data["execution_refinements"]["active"] is None
    assert (loop.config.entry_chase_polls, loop.config.exit_chase_polls) == (2, 3)


@pytest.mark.parametrize("trades, outcome", [
    (live_trades(7, -1), "probation"),
    (live_trades(8, 5), "confirmed"),
    (live_trades(8, -1), "rolled_back"),
    (live_trades(3, -3) + live_trades(1, 30) + live_trades(4, 0), "rolled_back"),  # net positive, drawdown beyond the baseline's
], ids=["too-few-trades", "good", "losing", "drawdown"])
def test_a_recorded_promotion_is_confirmed_or_rolled_back_after_its_first_live_trades(tmp_path, recorded_promotion, trades, outcome):
    loop, ledger, _, controller, root = recorded_controller(tmp_path, recorded_promotion)
    controller.tick(loop, LoopSummary())
    assert loop.config.entry_chase_polls == 1
    ledger.data["trades"] = trades
    controller.tick(loop, LoopSummary())
    refinements = ledger.data["execution_refinements"]
    if outcome == "rolled_back":
        assert loop.config.entry_chase_polls == 2 and refinements["active"] is None
        assert recorded_promotion["version"] in refinements["rejected"]
        assert read_json(root / "rollback.json")["version"] == recorded_promotion["version"]
        controller.tick(loop, LoopSummary())  # the same promotion is never applied again
        assert loop.config.entry_chase_polls == 2
    else:
        assert loop.config.entry_chase_polls == 1 and not (root / "rollback.json").exists()
        assert bool(refinements["active"].get("confirmed")) is (outcome == "confirmed")


def promoted_in(tmp_path):
    """Hourly runs as on the VPS: the experiment is frozen over 22 days and promoted once three more have been shadowed."""
    replay = ScriptedReplay()
    assert hourly_run(tmp_path, replay, DAYS[:22])["status"] == "awaiting_forward_shadow"
    promoted = hourly_run(tmp_path, replay, DAYS[:25])
    assert promoted["status"] == "promoted"
    return replay, promoted


def live_settings(tmp_path, **knobs):
    """The settings the bot reports running: ResearchWorker.tick rewrites active-baseline.json from the live config."""
    write_json(tmp_path / "research" / "active-baseline.json", asdict(replace(regular_session_strategy(BotConfig()), **knobs)))


def test_a_promotion_the_bot_rolled_back_is_reported_and_no_new_change_follows_immediately(tmp_path):
    replay, promoted = promoted_in(tmp_path)
    version = promoted["candidate"]["version"]
    now = rd.after(DAYS[24], 12)
    write_json(tmp_path / "research" / "rollback.json", {"action": "rollback", "version": version, "at": now.isoformat()})
    rolled = hourly_run(tmp_path, replay, DAYS[:25], now=now)
    assert rolled["status"] == "rolled_back" and rolled["rollback"]["version"] == version
    assert "rolled the promotion back" in rolled["reason"]
    waiting = hourly_run(tmp_path, replay, DAYS[:25], now=now)
    assert waiting["status"] == "blocked_interval" and waiting["last_change_day"] == now.date().isoformat()
    assert "0 of 5 recorded days" in waiting["reason"] and waiting["work"]["replays"] == 0
    later = hourly_run(tmp_path, replay, DAYS[:30])  # five completed days after the rollback: a new experiment may start
    assert later["status"] == "awaiting_forward_shadow" and later["candidate"]["version"] != version
    assert later["window"]["holdout_days"] == iso(DAYS[27:30]) and later["prior_holdout_end"] == DAYS[21].isoformat()


def test_a_promotion_the_bot_applied_starts_the_interval_clock_and_the_next_experiment_judges_the_live_settings(tmp_path):
    replay, promoted = promoted_in(tmp_path)
    live_settings(tmp_path, entry_chase_polls=1)
    now = rd.after(DAYS[24], 12)
    applied = hourly_run(tmp_path, replay, DAYS[:25], now=now)
    assert applied["status"] == "blocked_interval" and applied["stage"] == "promoted"
    assert applied["applied_at"] == now.isoformat() and applied["last_change_day"] == now.date().isoformat()
    assert (tmp_path / "research" / "promotion.json").is_file()
    later = hourly_run(tmp_path, replay, DAYS[:30])  # nothing beats the new baseline, which already has the candidate's setting
    assert later["status"] == "no_supported_refinement"
    assert read_json(tmp_path / "research" / "baseline.json")["entry_chase_polls"] == 1
    assert later["training_search"]["tested"] > 0 and later["training_search"]["improved_net_pnl"] == 0


def test_a_promotion_the_bot_never_applies_is_kept_for_a_while_and_then_withdrawn(tmp_path):
    replay, promoted = promoted_in(tmp_path)
    version = promoted["candidate"]["version"]
    root = tmp_path / "research"
    pending = hourly_run(tmp_path, replay, DAYS[:25])
    assert pending["status"] == "blocked_promotion_pending" and "waiting for the bot to apply it" in pending["reason"]
    assert (root / "promotion.json").is_file() and not (root / "reports" / f"{version}-unapplied-promotion.json").exists()
    later = hourly_run(tmp_path, replay, DAYS[:30])
    assert not (root / "promotion.json").exists()
    assert read_json(root / "reports" / f"{version}-unapplied-promotion.json")["version"] == version
    assert later["candidate"]["version"] != version  # the research went on with a new experiment


def test_a_live_setting_change_during_the_experiment_cancels_it_and_the_next_one_starts_from_the_live_settings(tmp_path):
    replay = ScriptedReplay()
    first = hourly_run(tmp_path, replay, DAYS[:22])
    live_settings(tmp_path, exit_chase_polls=3)  # the operator changed a setting while the forward shadow was running
    cancelled = hourly_run(tmp_path, replay, DAYS[:25])
    assert cancelled["status"] == "blocked_baseline_changed" and not (tmp_path / "research" / "promotion.json").exists()
    assert (tmp_path / "research" / "reports" / f"{first['candidate']['version']}-baseline-changed.json").is_file()
    assert cancelled["prior_holdout_end"] == DAYS[21].isoformat() and "candidate" not in cancelled
    fresh = hourly_run(tmp_path, replay, DAYS[:25])
    assert fresh["status"] == "awaiting_forward_shadow"
    assert fresh["candidate"]["parameters"] == {**LIVE_KNOBS, "exit_chase_polls": 3, "entry_chase_polls": 1}
    assert fresh["window"]["holdout_days"] == iso(DAYS[22:25])


OLD_POLICY = {"version": 1, "approved": True, "bounds": {key: list(value) for key, value in BOUNDS.items()},
              "minimum_trades": {"training": 100, "validation": 50, "holdout": 30, "shadow": 30},
              "requires_positive_net_pnl": True, "no_worse_drawdown": True, "execution_only": True, "requires_flat_promotion": True}


def old_installation(root, **state):
    """The research directory of a VPS that ran the old pipeline: policy v1 and runs that ended blocked_data."""
    config = regular_session_strategy(BotConfig())
    old = {"version": 1, "experiments": [], "execution_rules": "regular-peak-v3-limit-exits-multi-signal-peak-v13",
           "fixed_fingerprint": "old-fingerprint", "status": "blocked_data",
           "audit": {"ready": False, "reasons": ["five-year trading-day coverage unavailable"],
                     "feature_export": {"status": "deferred_no_timeline"}},
           "work": {"checked_at": "2026-12-01T00:00:00+00:00", "replays": 0, "reuse": None}, **state}
    write_json(root / "policy.json", OLD_POLICY)
    write_json(root / "baseline.json", {**asdict(config), "retired_setting": 3})  # a key this version no longer has
    write_json(root / "active-baseline.json", asdict(config))
    write_json(root / "state.json", old)
    write_json(root / "report.json", old)
    write_json(root / "error.json", {"status": "error", "checked_at": "2026-12-01T00:00:00+00:00", "error": "MemoryError",
                                     "detail": "", "companion_errors": {}})
    return old


def test_an_installation_from_the_old_rules_is_upgraded_instead_of_blocked_forever(tmp_path):
    root = tmp_path / "research"
    old = old_installation(root)
    stale = {"version": "approved-under-v1", "policy": OLD_POLICY, "parameters": {"entry_chase_polls": 1}}
    write_json(root / "promotion.json", stale)
    pipeline = ResearchPipeline(root, tmp_path / "data", evaluator=lambda *args, **options: pytest.fail("no recorded days: nothing to replay"))
    pipeline.initialize(regular_session_strategy(BotConfig()))
    assert read_json(root / "policy.json") == POLICY and read_json(root / "reports" / "policy-v1.json") == OLD_POLICY
    assert not (root / "promotion.json").exists()  # a promotion approved under the old gates can no longer be applied
    assert read_json(root / "reports" / "promotion-approved-under-v1-old-policy.json") == stale
    result = pipeline.run(rd.after(DAYS[0]))
    assert (result["status"], result["tier"]) == ("blocked_data", "recorded") and "0 of 10 regular-session days" in result["reason"]
    assert result["execution_rules"] == EXECUTION_RULES and "audit" not in result and result["work"]["replays"] == 0
    assert read_json(root / "reports" / "unselected-previous-rules.json") == old
    assert not (root / "error.json").exists()  # the old crash report no longer describes the pipeline
    assert read_json(root / "report.json") == result


def test_an_old_installation_goes_on_to_a_real_experiment_and_keeps_its_burned_holdout(tmp_path):
    root = tmp_path / "research"
    old_installation(root, candidate={"version": "old-candidate"}, stage="rejected_holdout", tested_through="2026-11-27",
                     experiments=["old-dataset"])
    replay = ScriptedReplay()
    result = hourly_run(tmp_path, replay, DAYS[:30])
    assert result["status"] == "awaiting_forward_shadow" and result["tier"] == "recorded"
    assert result["prior_holdout_end"] == "2026-11-27" and result["window"]["prior_holdout_end"] == "2026-11-27"
    assert all(day > "2026-11-27" for day in result["window"]["holdout_days"])
    assert result["experiments"] == ["old-dataset", result["window"]["dataset_id"]]
    assert read_json(root / "policy.json") == POLICY and not (root / "error.json").exists()
    assert read_json(root / "reports" / "old-candidate-previous-rules.json")["candidate"] == {"version": "old-candidate"}


def write_policy(root, policy):
    root.mkdir(parents=True, exist_ok=True)
    if isinstance(policy, str):
        (root / "policy.json").write_text(policy, encoding="utf-8")
    else:
        write_json(root / "policy.json", policy)


@pytest.mark.parametrize("policy", [
    {**POLICY, "approved": False},
    {**POLICY, "recorded": {**POLICY["recorded"], "minimum_trades": {**RECORDED_MINIMUMS, "holdout": 1}}},
    {**POLICY, "version": POLICY["version"] + 1},
    "{not json",
], ids=["not-approved", "edited-gate", "newer-version", "unreadable"])
def test_a_policy_this_pipeline_did_not_write_is_reported_and_never_overwritten(tmp_path, policy):
    root = tmp_path / "research"
    write_policy(root, policy)
    before = (root / "policy.json").read_bytes()
    pipeline = ResearchPipeline(root, tmp_path / "data")
    pipeline.initialize(regular_session_strategy(BotConfig()))
    result = pipeline.run(rd.after(DAYS[0]))
    assert result["status"] == "blocked_policy" and "do not match" in result["reason"]
    assert (root / "policy.json").read_bytes() == before and not (root / "reports").exists()


def test_a_stale_error_file_is_removed_by_the_next_successful_run_but_not_while_another_worker_runs(tmp_path, monkeypatch):
    root = tmp_path / "research"
    pipeline = ResearchPipeline(root, tmp_path / "data")
    pipeline.initialize(regular_session_strategy(BotConfig()))
    write_json(root / "error.json", {"status": "error", "error": "MemoryError", "detail": ""})
    lock = root / ".worker-lock"
    lock.write_text("1")
    assert pipeline.run(rd.after(DAYS[0])) == {"status": "worker_already_running"}
    assert (root / "error.json").is_file() and lock.is_file()  # the other process still owns the directory

    lock.unlink()
    monkeypatch.setattr(pipeline, "_run", lambda now: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        pipeline.run(rd.after(DAYS[0]))
    assert (root / "error.json").is_file() and not lock.exists()  # a crash keeps the report and always releases the lock

    monkeypatch.undo()
    assert pipeline.run(rd.after(DAYS[0]))["status"] == "blocked_data"
    assert not (root / "error.json").exists() and not lock.exists()


def invoke_main(monkeypatch, capsys, root, data):
    """Run research.main() as the hourly worker does, with the two companion studies stubbed out."""
    import os
    import sys

    import god_help_tradebot.research as research
    import god_help_tradebot.strategy_lab as lab
    import god_help_tradebot.topmovers as topmovers

    monkeypatch.setattr(lab, "run_strategy_lab", lambda *args, **options: None)
    monkeypatch.setattr(topmovers, "run_top_mover_study", lambda *args, **options: {"version": 0, "fingerprint": "study"})
    if os.name == "posix":
        import resource
        monkeypatch.setattr(resource, "setrlimit", lambda *args: None)
        monkeypatch.setattr(os, "nice", lambda increment: 0)
    monkeypatch.setattr(sys, "argv", ["research", "--root", str(root), "--data", str(data), "--worker-summary"])
    research.main()
    output = capsys.readouterr().out
    lines = [line for line in output.splitlines() if line.startswith("[execution_research]")]
    assert len(lines) == 1
    return json.loads(lines[0].split(" ", 1)[1]), output


def test_the_worker_summary_says_where_the_recorded_research_stands_and_reuses_its_cache(tmp_path, monkeypatch, capsys):
    for name in ("WEBULL_API_SECRET", "WEBULL_API_KEY", "WEBULL_ACCOUNT_ID", "ALPHAVANTAGE_API_KEY"):
        monkeypatch.setenv(name, "must-not-appear")
    root, data = tmp_path / "research", tmp_path / "data"
    days = rd.trading_days(12, before=datetime.now(EASTERN).date())  # completed days whatever today's date is
    for day in days:
        lines = rd.raw_day_lines(day)
        for previous, line in zip(lines, lines[1:]):
            if "confirmations" in previous:
                line["selection_checks"] = {"TEST": "up"}
        rd.write_lines(data, day, lines)
    summary, output = invoke_main(monkeypatch, capsys, root, data)  # the real replay, as on the VPS
    assert summary["status"] == "blocked_price_path" and summary["tier"] == "recorded"
    recorded = summary["recorded"]
    assert (recorded["completed_days"], recorded["eligible_days"], recorded["required_eligible_days"]) == (12, 12, 10)
    assert recorded["directions"] == "long_and_short_with_observed_borrow" and summary["history_bundle"] == {"status": "not_supplied"}
    assert "exit_quote_gaps" in recorded["unverifiable_window"]
    assert "continuous baseline cannot validate" in summary["reason"]
    assert summary["work"]["replays"] == 1 and summary["work"]["cache_hits"] == 0 and summary["work"]["reuse"] is None
    assert summary["trading_days"] == 12 and summary["companion_errors"] == {}
    again, _ = invoke_main(monkeypatch, capsys, root, data)  # the next hourly run over unchanged days replays nothing
    assert again["status"] == "blocked_price_path" and again["work"]["replays"] == 0
    assert again["work"]["cache_hits"] == 1 and again["work"]["reuse"] == "cached_replays"
    assert again["recorded"]["baseline_trades"] == recorded["baseline_trades"]
    saved = "".join(path.read_text(encoding="utf-8", errors="replace") for path in root.rglob("*.json"))
    assert "must-not-appear" not in saved + output  # no credential or account id reaches the report or the log


def test_main_records_a_crash_and_the_next_successful_run_clears_it(tmp_path, monkeypatch, capsys):
    import god_help_tradebot.research as research

    root, data = tmp_path / "research", tmp_path / "data"
    run = research.ResearchPipeline.run

    def crash(self, now=None):
        raise RuntimeError("boom")

    monkeypatch.setattr(research.ResearchPipeline, "run", crash)
    with pytest.raises(RuntimeError):
        invoke_main(monkeypatch, capsys, root, data)
    assert read_json(root / "error.json")["error"] == "RuntimeError"
    assert capsys.readouterr().out.startswith('[execution_research] {"status": "error"')
    monkeypatch.setattr(research.ResearchPipeline, "run", run)
    summary, _ = invoke_main(monkeypatch, capsys, root, data)
    assert summary["status"] == "blocked_data" and not (root / "error.json").exists()
