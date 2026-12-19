"""The fourth logger counts settled fallback trades after fees, independently of the main tier."""

from decimal import Decimal

import pytest
import recorded_days as rd
from test_joint_research import metric

from god_help_tradebot import MonitorLoop, PaperBroker
from god_help_tradebot.config import BotConfig, STRATEGY_EPOCH, regular_session_strategy
from god_help_tradebot.logger_evidence import fallback_passed, logger_targets, summarize
from god_help_tradebot.monitor import LoopSummary
from god_help_tradebot.paper import OrderSide, OrderStatus, OrderType, PaperOrder
from god_help_tradebot.recorded_research import fallback_evidence
from god_help_tradebot.research import ExecutionController, acceptable
from god_help_tradebot.state import EquityPerformanceStore


def settle(store, day, pnl, *, fallback=True, short=False, trigger="take_profit_order"):
    now = rd.at(day, "10:00:00")
    number = 2 * len(store.data["trades"]) + 1
    entry = PaperOrder(number, "TEST", OrderSide.SHORT if short else OrderSide.BUY, 10,
                       OrderType.MARKET, status=OrderStatus.FILLED, fill_price=Decimal(10))
    store.track_order(entry, "ENTRY", fallback=fallback,
                      entry_profile="fallback_reversal" if fallback else "main")
    store.record_fill(entry, "ENTRY", now)
    store.note_exit_trigger("TEST", trigger)
    price = Decimal(10) + Decimal(str(pnl)) / (-10 if short else 10)
    exit_order = PaperOrder(number + 1, "TEST", OrderSide.BUY if short else OrderSide.SELL, 10,
                            OrderType.MARKET, status=OrderStatus.FILLED, fill_price=price)
    store.record_fill(exit_order, "EXIT", now)
    trades, reviews = store.finalize({}, now, regular_session_strategy(BotConfig()), 0.5)
    return trades[0], reviews


def test_fourth_review_survives_restart_ignores_old_epoch_and_is_independent_of_mixed_batches(tmp_path):
    days = rd.trading_days(15)
    store = EquityPerformanceStore(tmp_path / "ledger.json", "paper")
    store.start_daily_reviews(rd.after(days[0]))
    store.data["daily_reviews"]["strategy"] = "bracket-directional-v2"
    prior, _ = settle(store, days[0], -2)
    store.start_daily_reviews(rd.after(days[0]))
    for index, day in enumerate(days[1:9]):
        settle(store, day, 4 if index % 2 else 30, fallback=bool(index % 2), short=index % 4 == 3)
    assert not store.data["fallback_reviews"]
    store = EquityPerformanceStore(store.path, "paper")
    last, (review,) = settle(store, days[9], -16, short=True, trigger="broker_stop_exit")
    assert review["kind"] == "fallback" and review["through_trade"] == 5
    assert review["wins"] == 4 and not review["passed"]
    assert Decimal(review["net_pnl_usd"]) == Decimal("-0.50")
    assert Decimal(review["net_expectancy_usd"]) == Decimal("-0.10")
    assert review["by_direction"]["short"]["samples"] == 3
    assert review["by_profile"]["fallback_reversal"]["realized_targets"] == 4
    assert last["diagnostic"]["loss_beyond_stop"] and not last["diagnostic"]["net_win"]
    assert last["diagnostic"]["profile"] == "fallback_reversal"
    assert store.data["fallback_reviews"] == [review] and not store.data["paused"]
    assert store.data["trades"][0] == prior and "diagnostic" not in prior
    assert not store.data["loss_adaptive"] and not store.data["adaptive"]
    store = EquityPerformanceStore(store.path, "paper")
    assert store.fallback_tightening_level == 1
    for day in days[10:]:
        trade, _ = settle(store, day, 4)
        assert trade["diagnostic"]["net_win"] and trade["diagnostic"]["realized_target"]
    assert len(store.data["reviews"]) == 2
    assert [r["passed"] for r in store.data["fallback_reviews"]] == [False, True]
    assert store.fallback_tightening_level == 1
    store.data["fallback_reviews"][0]["passed"] = True
    store.save()
    with pytest.raises(RuntimeError, match="ledger unreadable"):
        EquityPerformanceStore(store.path, "paper")


@pytest.mark.parametrize("fallback", [False, True])
def test_unfilled_entry_crossing_release_cannot_vote_in_new_epoch(tmp_path, fallback):
    now = rd.at(rd.trading_days(1)[0], "09:31:00")
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "paper")
    ledger.start_daily_reviews(now)
    ledger.data["daily_reviews"]["strategy"] = "bracket-directional-v2"
    entry = PaperOrder(1, "TEST", OrderSide.BUY, 10, OrderType.MARKET)
    ledger.track_order(entry, "ENTRY", fallback=fallback)
    ledger.start_daily_reviews(now)
    ledger = EquityPerformanceStore(ledger.path, "paper")
    entry.status, entry.fill_price = OrderStatus.FILLED, Decimal(10)
    ledger.record_fill(entry, "ENTRY", now)
    ledger.record_fill(PaperOrder(2, "TEST", OrderSide.SELL, 10, OrderType.MARKET,
                                  status=OrderStatus.FILLED, fill_price=Decimal(9)), "EXIT", now)
    (trade,), reviews = ledger.finalize({}, now, regular_session_strategy(BotConfig()), 0.5)
    ledger.ensure_top_movers(now)
    assert trade["strategy"] == "bracket-directional-v2"
    assert not reviews and not ledger.review_trades() and not ledger.top_mover_pending()
    assert not ledger.data["daily_reviews"]["main_entry_reviews"] and not ledger.data["fallback_reviews"]
    assert not ledger.data["adaptive"] and not ledger.data["loss_adaptive"]


def test_gross_winners_erased_by_fees_count_only_in_original_win_logger(tmp_path):
    days = rd.trading_days(5)
    store = EquityPerformanceStore(tmp_path / "ledger.json", "paper")
    store.start_daily_reviews(rd.after(days[0]))
    for day, pnl in zip(days, (3, 3, 3, 0.1, 0.05)):
        trade, _ = settle(store, day, pnl)
    assert trade["diagnostic"]["fees_erased_win"] and trade["diagnostic"]["target_fill_shortfall"]
    assert trade["outcome"] == "win" and store.data["reviews"][0]["wins"] == 5
    fallback, = store.data["fallback_reviews"]
    assert fallback["wins"] == 3 and not fallback["passed"] and store.fallback_tightening_level == 1
    assert "loss_refinement" not in trade and not store.data["paused"]


def test_main_only_tightens_after_five_distinct_main_sessions_with_two_misses(tmp_path):
    days = rd.trading_days(15)
    store = EquityPerformanceStore(tmp_path / "ledger.json", "paper")
    store.start_daily_reviews(rd.at(days[0], "09:30:00"))
    loss, _ = settle(store, days[0], -10, fallback=False, trigger="broker_stop_exit")
    assert loss["diagnostic"]["exit_trigger"] == "broker_stop_exit" and "loss_refinement" not in loss
    for _ in range(4):
        settle(store, days[0], -10, fallback=False, trigger="broker_stop_exit")
    for day in days[1:6]:
        settle(store, day, -2, trigger="broker_stop_exit")
    assert store.fallback_tightening_level == 1
    for day in days[6:9]:
        settle(store, day, 30, fallback=False)
    assert not store.data["adaptive"] and not store.data["loss_adaptive"]
    assert not store.data["daily_reviews"]["main_entry_reviews"]
    store = EquityPerformanceStore(store.path, "paper")
    trade, _ = settle(store, days[9], -5, fallback=False, trigger="eod_flatten")
    review = trade["loss_refinement"]
    assert review["wins"] == review["realized_targets"] == 3
    assert review["through_main_trade"] == 5
    assert review["changes"] == {"min_relative_volume": 2.25, "min_signals_present": 3,
                                  "min_confirmation_score": 0.53}
    for day in days[10:]:
        settle(store, day, 30, fallback=False)
    store = EquityPerformanceStore(store.path, "paper")
    assert store.data["adaptive"] == review["changes"]
    assert len(store.data["loss_refinement_history"]) == 1
    assert store.data["daily_reviews"]["main_entry_reviews"][-1]["wins"] == 5
    assert store.fallback_tightening_level == 1 and not store.data["paused"]


def test_full_fallback_gate_checks_every_batch_and_reconciles_days():
    days = [d.isoformat() for d in rd.trading_days(50)]
    base = metric(days, 1, include_fallback=True)
    candidate = metric(days, 2, include_fallback=True)
    evidence = candidate["logger_evidence"]
    assert logger_targets(evidence) and acceptable(base, candidate, 20, logger_targets=True)
    rows = [row for row in evidence["rows"] if not row["main"]]
    rows[0]["net_pnl"] = 3
    evidence.update(summarize(evidence["rows"]))
    assert not acceptable(base, candidate, 20, logger_targets=True)
    rows[0]["net_pnl"] = rows[1]["net_pnl"] = -0.05
    evidence.update(summarize(evidence["rows"]))
    fallback = evidence["metrics"]["fallback"]
    assert fallback["rate"] == 0.8 and fallback["expectancy"] > 0
    assert fallback["batch_hits"] == [3, 5] and not fallback_passed(fallback)
    assert not logger_targets(evidence)
    rows[0]["net_pnl"], rows[1]["net_pnl"] = -8, 2
    evidence.update(summarize(evidence["rows"]))
    fallback = evidence["metrics"]["fallback"]
    assert fallback["batch_hits"] == [4, 5] and fallback["batch_net"] == [0, 10]
    assert not logger_targets(evidence)


def test_pooled_fallback_counts_only_distinct_days_and_rejects_regression():
    days = [d.isoformat() for d in rd.trading_days(50)]
    parts = [dict(baseline=metric(days[i:i+10], 1, include_fallback=True),
                  candidate=metric(days[i:i+10], 2, include_fallback=True)) for i in range(0, 50, 10)]
    assert not fallback_evidence(parts[:4])["sufficient"]
    assert not fallback_evidence([parts[0]] * 3)["sufficient"]
    assert fallback_evidence(parts)["passed"]
    parts[0]["candidate"]["logger_evidence"]["rows"][4]["net_pnl"] = -12
    report = fallback_evidence(parts)
    assert report["sufficient"] and not report["passed"]
    assert report["candidate"]["batch_hits"] == [4, 5] and report["candidate"]["batch_net"] == [-4, 10]


def test_pooled_fallback_cannot_hide_deterioration_in_one_direction():
    days = [d.isoformat() for d in rd.trading_days(50)]
    parts = [dict(baseline=metric(days[i:i+10], 1, include_fallback=True),
                  candidate=metric(days[i:i+10], 2, include_fallback=True)) for i in range(0, 50, 10)]
    assert fallback_evidence(parts)["passed"]
    for part in parts:
        part["candidate"]["logger_evidence"]["rows"][9]["net_pnl"] = 0.1
    evidence = fallback_evidence(parts)
    assert evidence["candidate"]["expectancy"] > evidence["baseline"]["expectancy"]
    assert evidence["side_checks"] == {"long": "passed", "short": "failed"}
    assert not evidence["passed"]


@pytest.mark.parametrize("last,expected", [(3, "confirmed"), (-16, "rolled_back")])
def test_live_probation_waits_for_fourth_logger_and_rolls_back_on_nonpositive_fallback_net(tmp_path, last, expected):
    days = rd.trading_days(10)
    ledger = EquityPerformanceStore(tmp_path / "account.json", "paper")
    config = regular_session_strategy(BotConfig())
    loop = MonitorLoop(PaperBroker(1000), config, performance_store=ledger, now_provider=lambda: rd.after(days[-1]))
    controller = ExecutionController(tmp_path / "research")
    refinements = ledger.data["execution_refinements"]
    refinements["active"] = {"version": "trial", "probation": True, "parameters": {"selection_profile": 2},
                             "previous": {"selection_profile": 0}, "through_trade": 0,
                             "rollback_trades": 8, "baseline_drawdown": 1.0}
    ledger.ensure_top_movers(rd.after(days[0]))
    for index, day in enumerate(days):
        fallback = index >= 5
        trade, _ = settle(ledger, day, last if index == 9 else 4 if fallback else 30, fallback=fallback)
        assert trade["strategy"] == STRATEGY_EPOCH
        if not fallback:
            ledger.data["top_movers"]["results"][trade["trade_id"]] = dict(on_list=True, top3=True)
        controller.tick(loop, LoopSummary())
        if index < 9:
            assert refinements["active"] and not refinements["active"].get("confirmed")
    if expected == "confirmed":
        assert refinements["active"]["confirmed"]
    else:
        assert refinements["active"] is None and refinements["history"][-1]["logger_failure"]
        assert refinements["history"][-1]["net_pnl_after_modeled_fees"] > 0


@pytest.mark.parametrize("short", [False, True])
def test_three_percent_is_a_net_win_but_no_longer_a_realized_fallback_target(tmp_path, short):
    days = rd.trading_days(5)
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "paper")
    ledger.start_daily_reviews(rd.after(days[0]))
    for i, pnl in enumerate((3, 3.99, 4, 4.01, 4)):
        trade, _ = settle(ledger, days[i], pnl, short=short)
        assert trade["diagnostic"]["net_win"]
        assert trade["diagnostic"]["realized_target"] == (pnl >= 4)
    review, = ledger.data["fallback_reviews"]
    assert review["by_profile"]["fallback_reversal"]["realized_targets"] == 3
    assert review["wins"] == 5 and review["passed"]


def test_v3_reviews_are_preserved_but_cannot_tighten_v4(tmp_path):
    days = rd.trading_days(5)
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "paper")
    ledger.start_daily_reviews(rd.after(days[0]))
    for day in days:
        settle(ledger, day, -2, trigger="broker_stop_exit")
    assert ledger.fallback_tightening_level == 1
    legacy = ledger.data["daily_reviews"]
    legacy.update(strategy="dual-session-v3", fallback_logger="four-loggers-net-fallback-v4")
    for trade in ledger.data["trades"]:
        trade.update(strategy=legacy["strategy"])
    ledger.save()
    reviews = ledger.data["fallback_reviews"]
    for _ in range(2):
        ledger = EquityPerformanceStore(ledger.path, "paper")
        ledger.start_daily_reviews(rd.after(days[-1]))
        assert len(ledger.data["trades"]) == 5 and not ledger.review_trades()
        assert not ledger.data["fallback_reviews"] and ledger.fallback_tightening_level == 0
        old = ledger.data["review_archives"][-1]
        assert old["daily_reviews"] == legacy and old["fallback_reviews"] == reviews
