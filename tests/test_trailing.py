from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from god_help_tradebot.config import BotConfig, regular_session_strategy
from god_help_tradebot.monitor import LoopSummary, MonitorLoop
from god_help_tradebot.paper import OrderSide, OrderStatus, OrderType, PaperBroker, Quote
from god_help_tradebot.schedule import EASTERN
from god_help_tradebot.state import EquityPerformanceStore, StateStore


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
    expected = Decimal("95.47" if short else "104.48")
    assert loop.exit_plans["TEST"].trailing_active
    assert initial.stop_price == expected
    assert initial.status is OrderStatus.OPEN
    assert len(loop._protection_orders("TEST")) == 1
    assert initial.time_in_force == "GTC"
    assert ledger.data["active"]["TEST"]["trailing"]["stop"] == str(expected)
    assert any(event.kind == "trailing_stop_confirmed" for event in summary.events)
    assert not any("peak" in event.kind for event in summary.events)


@pytest.mark.parametrize("short", [False, True])
def test_trail_ratchets_then_stops_at_market_not_at_target_or_close(tmp_path, short):
    loop, broker, ledger, now, quote = held(tmp_path, short=short)
    now[0] = now[0].replace(hour=10, minute=0)
    broker.process_quote(quote(100))
    loop.run_once()
    stop = loop._protection_orders("TEST")[0]
    now[0] += timedelta(seconds=5)
    broker.process_quote(quote(90 if short else 110))
    loop.run_once()
    tight = stop.stop_price
    now[0] = now[0].replace(hour=15, minute=59)
    broker.process_quote(quote(90.1 if short else 109.9))
    summary = loop.run_once()
    assert not summary.exits and not loop.exit_plans["TEST"].liquidation_requested
    assert stop.stop_price == tight
    now[0] += timedelta(seconds=5)
    broker.process_quote(quote(91 if short else 109))
    loop.run_once()
    assert broker.get_position("TEST").quantity == 0
    assert ledger.data["trades"][0]["exit_average_price"] == ("91" if short else "109")
    assert stop.order_type is OrderType.STOP and stop.stop_triggered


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
    assert stop.stop_price == Decimal("108.54" if short else "91.54")
    now[0] += timedelta(seconds=5)
    broker.process_quote(quote(109.9 if short else 90.1))
    loop.run_once()
    assert stop.stop_price == Decimal("108.54" if short else "91.54")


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
    for age in (31, -1):
        broker.last_quotes["TEST"] = quote(110, age=age)
        summary = loop.run_once()
        assert not loop.exit_plans["TEST"].trailing_active
        assert not any(event.kind == "error" for event in summary.events)
    broker.last_quotes["TEST"] = quote(105)
    loop.run_once()
    assert loop.exit_plans["TEST"].stop_price == Decimal("104.48")


def test_restart_and_next_day_preserve_trail_and_do_not_force_liquidation(tmp_path):
    loop, broker, ledger, now, quote = held(tmp_path)
    now[0] = now[0].replace(hour=10, minute=0)
    broker.process_quote(quote(110))
    loop.run_once()
    broker.restore_tracked_order = lambda client_id, record: next(
        order for order in broker.orders.values() if order.client_order_id == client_id)
    restored = MonitorLoop(broker, loop.config, performance_store=EquityPerformanceStore(ledger.path, "test-account"),
                           state_store=loop.state_store, now_provider=lambda: now[0])
    now[0] += timedelta(days=1)
    now[0] = now[0].replace(hour=9, minute=30)
    broker.last_quotes["TEST"] = quote(109.8)
    summary = restored.run_once()
    assert not summary.exits
    assert restored.exit_plans["TEST"].stop_price == Decimal("109.45")
    assert restored.exit_plans["TEST"].trailing_extreme == Decimal("110")
    assert not restored.exit_plans["TEST"].liquidation_requested
    broker.process_quote(quote(108))
    restored.run_once()
    assert not restored.performance_store.data["active"]


def test_late_entry_arms_immediately_and_additional_fill_does_not_reset_trail(tmp_path):
    loop, broker, ledger, now, quote = held(tmp_path, moment=datetime(2026, 12, 10, 11, tzinfo=EASTERN))
    assert loop.exit_plans["TEST"].stop_price == Decimal("99.50")
    order = broker.submit_order("TEST", OrderSide.BUY, 1, OrderType.MARKET)
    ledger.track_order(order, "ENTRY")
    loop._entry_order_ids.add(order.order_id)
    now[0] += timedelta(seconds=5)
    broker.process_quote(quote(99.8))
    loop.run_once()
    assert loop.exit_plans["TEST"].stop_price == Decimal("99.50")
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
    assert calls == [(stop.order_id, Decimal("109.45"))] * 2
    assert len(loop._protection_orders("TEST")) == 1 and stop.stop_price == Decimal("109.45")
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
    broker.process_quote(quote(109))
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


def recorded_trail(directory, day, *, carry=False):
    """Use the production serializer for entry reports and a dense, dated held-price path."""
    from types import SimpleNamespace
    import recorded_days as rd
    from god_help_tradebot.recorder import SessionRecorder
    from god_help_tradebot.screen import MarketSnapshot

    recorder = SessionRecorder(directory)
    for step in rd.raw_day_lines(day, path=(), closing=(("09:30:05", 10),)):
        when = datetime.fromisoformat(step["time"])
        for symbol, directions in step.get("confirmations", {}).items():
            for direction, report in directions.items():
                recorder.record_confirmation(when, symbol, direction, SimpleNamespace(**report))
        quotes = [Quote(row["symbol"], *[Decimal(str(row[key])) for key in ("bid", "ask", "last", "bid_volume", "ask_volume")],
                        asof=datetime.fromisoformat(row["asof"]) if row["asof"] else None)
                  for row in step.get("quotes", [])]
        recorder.record_step(when, [MarketSnapshot(**row) for row in step.get("snapshots", [])], quotes)
    when = rd.at(day, "09:30:10")
    end = rd.at(day, "16:00:00" if carry else "10:00:00")
    while when < end:
        price = Decimal("11" if when.hour >= 10 else "10")
        recorder.record_step(when, [], [Quote("TEST", price, price, price, Decimal("100000"), Decimal("100000"), asof=when)])
        when += timedelta(seconds=30)
    if not carry:
        for clock, price in (("10:00:00", "11"), ("10:00:05", "12"), ("10:00:10", "11.9"), ("10:00:15", "11.9")):
            when, value = rd.at(day, clock), Decimal(price)
            recorder.record_step(when, [], [Quote("TEST", value, value, value, Decimal("100000"), Decimal("100000"), asof=when)])


def test_real_recording_replays_market_trail_and_lab_stresses_without_peak_data(tmp_path):
    import json
    from datetime import date
    from god_help_tradebot.research import ResearchPipeline, STRESS_SCENARIOS, read_json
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
    assert result["exit_metric"] == "completed_observed_exit" and result["flat_days"] == [day.isoformat()]
    assert result["by_day"][day.isoformat()]["trades"] == 1
    assert result["entry_limits"]["main"]["fully_filled"] >= 1
    assert "peak_inputs" not in (data / f"{day.isoformat()}.jsonl").read_text()
    report = run_strategy_lab(root, config, data_dir=data, now=datetime(2026, 12, 10, 8, tzinfo=EASTERN))
    assert report["status"] == "measured" and len(report["stress"]) == len(STRESS_SCENARIOS)
    assert report["published"] == {} and read_json(root / "lab-findings.json")["parameters"] == {}
    assert report["work"] == {"replays": 1 + len(STRESS_SCENARIOS), "cache_hits": 0, "skipped": 0}
    again = run_strategy_lab(root, config, data_dir=data, now=datetime(2026, 12, 10, 9, tzinfo=EASTERN))
    assert again["work"] == {"replays": 0, "cache_hits": 1 + len(STRESS_SCENARIOS), "skipped": 0}
    assert json.loads((root / "strategy-lab.json").read_text())["rules"] == "ten-am-gtc-stop-market-v1"


def test_continuous_replay_carries_gtc_stop_and_never_fabricates_terminal_exit(tmp_path):
    from datetime import date
    from god_help_tradebot.research import ResearchPipeline, acceptable
    from god_help_tradebot.recorder import SessionRecorder

    first, second = date(2026, 12, 9), date(2026, 12, 10)
    data = tmp_path / "data"
    recorded_trail(data, first, carry=True)
    recorder = SessionRecorder(data)
    for second_offset in (0, 5):
        when = datetime(2026, 12, 10, 9, 30, second_offset, tzinfo=EASTERN)
        recorder.record_step(when, [], [Quote("TEST", *[Decimal("10.5")] * 3, Decimal("100000"), Decimal("100000"), asof=when)])
    pipeline = ResearchPipeline(tmp_path / "research", data)
    pipeline.store.refresh(date(2026, 12, 11))
    config = regular_session_strategy(BotConfig())
    partial = pipeline.replay_window([first.isoformat()], config)
    assert partial["trades"] == 0 and partial["open_exposure"] and partial["truncated_trailing_replay"]
    assert not acceptable(partial, partial, 0, improvement=False)
    together = pipeline.replay_window([first.isoformat(), second.isoformat()], config)
    assert together["trades"] == 1 and not together["open_exposure"] and not together["trailing_quote_gaps"]
    assert together["by_day"][first.isoformat()]["trades"] == 0
    assert together["by_day"][second.isoformat()]["trades"] == 1
    assert together["flat_days"] == [second.isoformat()]
    assert pipeline.replay_window([second.isoformat()], config)["trades"] == 0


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
    from god_help_tradebot.research import compatible_parameters, execution_grid, BOUNDS
    config = regular_session_strategy(BotConfig())
    assert execution_grid(config) == (("exit_chase_polls", (1, 2, 4)),)
    parameters = {key: getattr(config, key) for key in BOUNDS}
    assert compatible_parameters(config, {**parameters, "exit_chase_polls": 4})
    assert not compatible_parameters(config, {**parameters, "entry_chase_polls": 1})
    assert not compatible_parameters(config, {**parameters, "max_limit_slippage_percent": 0.1})
