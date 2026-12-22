"""Each closed observation updates diagnostics without adding a single-trade control."""
import json
from copy import deepcopy
from datetime import date
from decimal import Decimal

import pytest
import recorded_days as rd
from test_fallback_logger import settle
from test_joint_research import board, complete_recording

from god_help_tradebot.backtest import ExecutionStress, run_backtest, run_research_backtest
from god_help_tradebot.config import BotConfig, regular_session_strategy
from god_help_tradebot.execution_lab import run_execution_lab
from god_help_tradebot.paper import OrderSide, OrderStatus, OrderType, PaperOrder
from god_help_tradebot.research import ResearchPipeline
from god_help_tradebot.rolling_reviews import WINDOW, compact, summarize_rows
from god_help_tradebot.state import EquityPerformanceStore


def ledger(tmp_path, day):
    store = EquityPerformanceStore(tmp_path / "ledger.json", "private-account")
    store.start_daily_reviews(rd.at(day, "09:00:00"))
    store.ensure_top_movers(rd.at(day, "09:00:00"))
    return store


def snapshot(store):
    saved = json.loads(store.path.read_text())["rolling_reviews"]
    assert store.rolling_reviews() == store.data["rolling_reviews"] == saved
    assert saved["promotion_eligible"] is False
    serialized = json.dumps(saved, allow_nan=False)
    assert not any(key in serialized for key in ("private-account", "TEST", "notional", "budget", "trade_id"))
    return saved


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("short", [False, True])
def test_loss_fees_target_flat_update_immediately_but_controls_wait(tmp_path, fallback, short):
    days = rd.trading_days(5)
    store = ledger(tmp_path, days[0])
    tier, side = "fallback" if fallback else "main", "short" if short else "long"
    pnl_at_target = 4 if fallback else 30
    for i, pnl in enumerate((-2, .05, pnl_at_target, 0)):
        trade, reviews = settle(store, days[i], pnl, fallback=fallback, short=short)
        assert not reviews and not store.data["adaptive"] and not store.data["loss_adaptive"]
        assert not store.data["fallback_reviews"] and not store.data["daily_reviews"]["main_entry_reviews"]
        report = snapshot(store)
        assert report["metrics"]["win_rate"]["samples"] == i + 1
        assert report["metrics"]["win_rate"]["hits"] == min(2, i)
        assert report["metrics"]["fallback"]["hits"] == int(fallback and i >= 2)
        record = report["tiers"][tier]["by_direction"][side]
        assert record["samples"] == i + 1 and record["status"] == "insufficient"
        assert record["hits"] == record["net_wins"] == int(i >= 2)
        assert trade["diagnostic"]["realized_target"] is (i == 2)
        assert not store.data["paused"]
    fifth, _ = settle(store, days[4], pnl_at_target, fallback=fallback, short=short)
    assert len(store.data["reviews"]) == 1
    if fallback:
        assert store.fallback_tightening_level == 1 and not store.data["fallback_reviews"][0]["passed"]
    else:
        assert fifth["loss_refinement"]["wins"] == 2 and store.data["adaptive"]
    current = snapshot(store)
    assert current["metrics"]["win_rate"]["samples"] == 5
    assert store.rolling_reviews(start=4)["tiers"][tier]["hits"] == 1
    assert store.rolling_reviews(start=5)["metrics"]["win_rate"]["rate"] is None
    assert store.rolling_reviews(fee_per_share=Decimal(0))["tiers"][tier]["net_wins"] == 3
    assert current["through_session"] == str(days[4]) and current["modeled_fee_per_share"] == "0.005"
    assert snapshot(EquityPerformanceStore(store.path, "private-account")) == current


def test_delayed_out_of_order_missing_and_duplicate_boards(tmp_path):
    days = rd.trading_days(4)
    store = ledger(tmp_path, days[0])
    a, _ = settle(store, days[0], 30, fallback=False)
    b, _ = settle(store, days[1], -10, fallback=False, short=True)
    c, _ = settle(store, days[2], 30, fallback=False)
    fb, _ = settle(store, days[3], -2)
    before = snapshot(store)
    assert before["pending_boards"] == 3 and before["metrics"]["top3"]["samples"] == 0
    now = rd.at(days[-1], "21:00:00")
    hit = dict(status="graded", on_list=True, top3=True, best_rank=1)
    assert store.record_top_mover(b, hit, now) == []
    current = snapshot(store)
    assert current["pending_boards"] == 2 and current["metrics"]["top3"]["hits"] == 1
    assert current["metrics"]["list"]["by_direction"]["short"]["rate"] == 1
    assert current["metrics"]["list"]["by_direction"]["long"]["rate"] is None
    store.record_top_mover(c, {"status": "unavailable"}, now)
    store.record_top_mover(a, dict(hit, top3=False, best_rank=4), now)
    store.record_top_mover(a, hit, now)
    store.record_top_mover(fb, hit, now)
    current = snapshot(store)
    assert current["pending_boards"] == 0 and current["unavailable_boards"] == 1
    assert current["metrics"]["list"]["hits"] == 2
    assert current["metrics"]["top3"]["rate"] == .5
    assert current["metrics"]["top3"]["status"] == "incomplete"
    assert current["metrics"]["win_rate"] == before["metrics"]["win_rate"]
    assert current["tiers"] == before["tiers"]
    assert not store.data["top_movers"]["list"] and not store.data["top_movers"]["top3"]
    assert snapshot(EquityPerformanceStore(store.path, "private-account")) == current


def test_optional_diagnostic_failure_cannot_veto_settlement_or_reuse_a_stale_snapshot(tmp_path, monkeypatch, caplog):
    day = rd.trading_days(1)[0]
    store = ledger(tmp_path, day)
    assert "rolling_reviews" in store.data

    def broken_report(*args):
        raise RuntimeError("sensitive detail")

    with monkeypatch.context() as patch:
        patch.setattr("god_help_tradebot.state.summarize_trades", broken_report)
        trade, _ = settle(store, day, -2)
        raw = json.loads(store.path.read_text())
        assert raw["trades"] == [trade] and "rolling_reviews" not in raw
        assert "[rolling_reviews_gap]" in caplog.text and "sensitive detail" not in caplog.text
    restored = EquityPerformanceStore(store.path, "private-account")
    assert restored.data["rolling_reviews"]["metrics"]["fallback"]["samples"] == 1
    assert not restored.data["paused"]


def test_legacy_and_edited_caches_rebuild_without_rewriting_logs_or_replaying_votes(tmp_path):
    days = rd.trading_days(3)
    store = ledger(tmp_path, days[0])
    settle(store, days[0], -2)
    settle(store, days[0], 4)
    old, _ = settle(store, days[1], 30, fallback=False)
    old["strategy"] = "old-strategy"
    ignored, _ = settle(store, days[2], 30, fallback=False)
    ignored["promotion_eligible"] = False
    store.data["rolling_reviews"] = {"promotion_eligible": True, "metrics": {"fallback": {"hits": 999}}}
    store.save()
    for old_format in (False, True):
        if old_format:
            store.data.pop("rolling_reviews")
            store.save()
        before = store.path.read_bytes()
        restored = EquityPerformanceStore(store.path, "private-account")
        assert store.path.read_bytes() == before
        report = restored.rolling_reviews()
        assert report == restored.data["rolling_reviews"]
        assert report["duplicate_sessions"] == 1 and report["excluded"] == 1
        assert report["metrics"]["fallback"]["samples"] == 1 and report["metrics"]["fallback"]["hits"] == 0
        assert not report["promotion_eligible"] and not report["metrics"]["list"]["samples"]
        report["metrics"]["fallback"]["hits"] = 99
        assert restored.rolling_reviews()["metrics"]["fallback"]["hits"] == 0
        assert restored.data["trades"] == store.data["trades"]
        with pytest.raises(ValueError):
            restored.rolling_reviews(start=-1)


def row(day, win):
    return dict(day=day.isoformat(), direction="long", main=True, win=win, realized_target=win,
                net_pnl=10 if win else -1, on_list=win, top3=win)


@pytest.mark.parametrize("latest,trend", [(False, "declining"), (True, "improving")])
def test_disjoint_change_monitor_cannot_reuse_one_window_or_ignore_missing_labels(latest, trend):
    rows = [row(day, latest if i >= WINDOW else not latest)
            for i, day in enumerate(rd.trading_days(WINDOW*2))]
    for n in (1, WINDOW-1, WINDOW, 2*WINDOW-1):
        report = summarize_rows(rows[:n]*2)
        assert report["metrics"]["top3"]["trend"] == "insufficient"
        assert report["metrics"]["top3"]["samples"] == n
        assert report["duplicate_sessions"] == n
    full = summarize_rows(reversed(rows))
    assert full == summarize_rows(rows)
    for name in ("win_rate", "list", "top3"):
        metric = full["metrics"][name]
        assert metric["status"] == ("on_target" if latest else "below_target")
        assert metric["trend"] == trend and metric["by_direction"]["long"]["trend"] == trend
        assert metric["recent"]["samples"] == metric["prior"]["samples"] == WINDOW
        assert metric["by_direction"]["short"]["rate"] is None
        assert 0 <= metric["lower95"] < .5 < metric["upper95"] <= 1
    assert full["tiers"]["main"]["trend"] == trend
    assert compact(full)["metrics"]["top3"]["trend"] == trend
    rows[0].update(on_list=None, top3=None)
    partial = summarize_rows(rows)
    assert partial["metrics"]["list"]["trend"] == "insufficient"
    assert partial["metrics"]["win_rate"]["trend"] == trend
    assert partial["metrics"]["list"]["prior"]["samples"] == WINDOW-1
    assert partial["unavailable_boards"] == 1


def test_invalid_evidence_does_not_become_a_win_or_an_invented_failure():
    days = rd.trading_days(4)
    valid = row(days[0], True)
    inputs = [dict(valid, **change) for change in (
        {"day": "undated"}, {"strategy": "legacy"}, {"direction": "?"}, {"realized_target": 1},
        {"promotion_eligible": False}, {"net_pnl": float("nan")}, {"net_pnl": float("inf")},
        {"net_pnl": "1e9999999"}, {"win": False})]
    valid.update(on_list=False, top3=True)
    inputs += [valid, dict(row(days[1], True), main=False, realized_target=False,
                          closing_minute_fill=True, entry_dollars=100),
               dict(row(days[2], True), main=False, realized_target=False,
                    closing_minute_fill=True, entry_dollars=100, net_pnl=-1)]
    raw = deepcopy(inputs)
    report = summarize_rows(inputs)
    assert inputs == raw and report["excluded"] == 9
    assert report["metrics"]["win_rate"]["samples"] == 3
    assert report["metrics"]["fallback"]["hits"] == 1
    assert report["tiers"]["fallback"]["positive_closes"] == 1
    assert report["unavailable_boards"] == 1 and not report["metrics"]["list"]["samples"]
    json.dumps(report, allow_nan=False)
    with pytest.raises(ValueError):
        summarize_rows([], fee_per_share=Decimal(-1))


@pytest.mark.parametrize("journal", [False, True])
def test_first_fill_freezes_entry_features_even_if_allocation_was_canceled(tmp_path, journal):
    day = rd.trading_days(1)[0]
    store = ledger(tmp_path, day)
    now = rd.at(day, "10:00:00")
    signals = {"regime": "up", "persistence": .65}
    intent = PaperOrder(1, "TEST", OrderSide.BUY, 10, OrderType.MARKET, client_order_id="entry")
    campaign = dict(symbol="TEST", side="BUY", budget="100", quantity=10, key="entry",
                    entry_signals=deepcopy(signals))
    if journal:
        store.begin_submission([intent], "ENTRY", now, campaign=campaign)
        store.submission_result("accepted", now)
        store.data["allocation"] = None
        store.save()
        store = EquityPerformanceStore(store.path, "private-account")
    else:
        store.data["allocation"] = campaign
        store.track_order(intent, "ENTRY")
    intent.status, intent.fill_price = OrderStatus.FILLED, Decimal(10)
    store.record_fill(intent, "ENTRY", now)
    assert snapshot(store)["metrics"]["win_rate"]["samples"] == 0
    campaign["entry_signals"]["persistence"] = 1.
    store.record_fill(PaperOrder(2, "TEST", OrderSide.SELL, 10, OrderType.MARKET,
                                 status=OrderStatus.FILLED, fill_price=Decimal(9)), "EXIT", now)
    (trade,), _ = store.finalize({}, now, regular_session_strategy(BotConfig()), .5)
    assert trade["entry_signals"] == signals and snapshot(store)["metrics"]["win_rate"]["samples"] == 1


def test_both_backtesters_use_completed_window_grades_without_promotion_or_seed_votes(tmp_path):
    day = date(2026, 12, 9)
    earlier = rd.trading_days(10, before=day)
    seed = EquityPerformanceStore(tmp_path / "seed.json", "test-only")
    seed.start_daily_reviews(rd.at(earlier[0], "09:00:00"))
    settle(seed, earlier[0], -2)
    data = complete_recording(tmp_path, day)
    for old in earlier:
        rd.write_day(data, old)
    root = tmp_path / "research"
    strategy = regular_session_strategy(BotConfig())
    pipeline = ResearchPipeline(root, data)
    pipeline.initialize(strategy)
    now = rd.at(date(2026, 12, 10), "12:00:00")
    baseline = pipeline.run(now=now)["recorded"]["baseline_rolling_reviews"]
    assert baseline["metrics"]["fallback"]["samples"] == 0
    assert baseline["metrics"]["win_rate"]["samples"] == baseline["metrics"]["top3"]["hits"] == 1
    logs = []
    lab = run_execution_lab(root, data, strategy, now, lambda kind, text: logs.append(text),
                            budget_seconds=60, starting_cash=100000)
    assert lab["baseline"]["rolling_reviews"] == baseline
    assert all("rolling_reviews" in scenario["result"] for scenario in lab["stress"])
    stressed = pipeline.replay_window([str(day)], strategy, ExecutionStress(fee_per_share=.015))
    assert stressed["rolling_reviews"]["modeled_fee_per_share"] == "0.015"
    assert any("rolling reviews=" in log for log in logs)
    board(data, day, "OTHER")
    refreshed = pipeline.replay_window([str(day)], strategy)["rolling_reviews"]
    assert refreshed["metrics"]["top3"]["hits"] == 0
    assert refreshed["tiers"] == baseline["tiers"] and not (root / "promotion.json").exists()
    empty = run_research_backtest([], strategy, tmp_path / "empty")
    assert empty["rolling_reviews"] == summarize_rows([])
    assert run_backtest([], strategy).rolling_reviews == summarize_rows([], fee_per_share=Decimal(0))
