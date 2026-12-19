from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from god_help_tradebot.config import BotConfig, regular_session_strategy
from god_help_tradebot.logger_evidence import fallback_outcomes, main_outcomes
from god_help_tradebot.screen import MarketSnapshot, rank_opening_profiles
from god_help_tradebot.target_objective import holds_up, objectives, training_key
from god_help_tradebot.recorded_research import fallback_evidence
from god_help_tradebot.shadow_replay import metrics
from test_joint_research import metric
from test_parallel_sim import BELL, CLOSE


@pytest.mark.parametrize("short", [True, False])
def test_main_room_and_cost_are_causal_soft_ranks(short):
    config = regular_session_strategy(BotConfig())
    a = MarketSnapshot("A", 10, -12 if short else 12, 800000, 100000, 9.99, 10.01,
                       9.95 if short else 9, 11 if short else 10.05,
                       open_price=10.5 if short else 9.5, previous_close=10, prior_session_range=25,
                       premarket_range=30)
    room = replace(a, symbol="B", prior_session_range=42, premarket_range=65)
    costly = replace(room, symbol="C", bid=7, ask=13)
    candidates = [costly, a, room]
    for profile in range(3):
        cfg = replace(config, selection_profile=profile)
        first = rank_opening_profiles(candidates, cfg)
        assert [p.candidate.snapshot.symbol for p in first] == ["B", "A", "C"]
        assert first == rank_opening_profiles(candidates[::-1], cfg)
        assert not rank_opening_profiles([replace(room, prior_session_range=None)], cfg)


def row(main=True, profit=2, *, short=False, trigger="closing_minute", seconds=30):
    trade = dict(fallback=not main, direction="short" if short else "long", entry_notional="100",
                 exit_notional=str(100-profit if short else 100+profit), realized_pnl_usd=str(profit),
                 entry_quantity=10, exit_quantity=10, exit_trigger=trigger, opened_at=BELL.isoformat(),
                 last_exit_fill_at=(CLOSE-timedelta(seconds=seconds)).isoformat())
    return dict(main=main, **(main_outcomes if main else fallback_outcomes)(trade, Decimal("0.005")))


@pytest.mark.parametrize("main,target", [(True, 30), (False, 4)])
@pytest.mark.parametrize("short", [False, True])
def test_only_true_profitable_closing_fills_get_secondary_credit(main, target, short):
    tier = "main" if main else "fallback"
    group = [row(main, target, short=short, trigger="take_profit_order"), row(main, 2, short=short),
             row(main, 2, trigger="broker_stop_exit"), row(main, 2, seconds=0),
             row(main, 2, seconds=61), row(main, .05)]
    result = objectives(group)[tier]
    assert result["trades"] == 6 and result["realized_targets"] == 1
    assert result["positive_close_rate"] == .2
    assert result["net_target_fraction"] == pytest.approx(1.9 / target / 5)
    assert result["mean_net_positive_close_pct"] == pytest.approx(1.9)
    assert holds_up(result, objectives([group[0], row(main, 1, trigger="broker_stop_exit")])[tier])
    assert not holds_up(result, objectives([group[0]] + [row(main, 1)] + group[2:])[tier])


def test_priority_prefers_realized_targets_then_consistent_net_closing_retention():
    def key(*rows, pnl=1):
        return training_key(dict(net_pnl=pnl, logger_evidence={"rows": rows}))
    main, fallback = row(True, 30), row(False, 4)
    assert key(main, fallback) > key(main, row(False, 3.99), pnl=1000)
    assert key(main, row(False, 3)) > key(main, row(False, 2), pnl=1000)
    assert key(main, row(False, 1)) > key(main, row(False, 3, trigger="broker_stop_exit"))
    assert key(main, fallback) > key(row(True, 29), fallback, pnl=1000)
    assert objectives([])["fallback"]["realized_target_rate"] is None


def test_winning_fallback_cannot_hide_a_total_loss_of_one_sides_targets():
    days = [f"{i:03}" for i in range(50)]
    parts = [dict(baseline=metric(days[i:i+10], 1, include_fallback=True),
                  candidate=metric(days[i:i+10], 2, include_fallback=True)) for i in range(0, 50, 10)]
    assert fallback_evidence(parts)["passed"]
    for part in parts:
        pick = part["candidate"]["logger_evidence"]["rows"][9]
        pick.update(row(False, 3), target=False)
    report = fallback_evidence(parts)
    assert report["candidate"]["rate"] == 1 and report["sufficient"]
    assert not report["passed"] and report["side_checks"]["short"] == "failed"


def test_shadow_stops_and_gap_outcomes_never_count_as_positive_closing_misses():
    base = dict(time=BELL.isoformat(), side="long", status="closed", entry="10", target="13",
                path_gap=False, exit="closing_minute", net_per_share=2, borrow="not_required")
    result = metrics([base, dict(base, exit="stop"), dict(base, path_gap=True), dict(base, exit="target")])
    r = result["long"]["closing_outcomes"]
    assert r["missed_targets"] == 2 and r["positive_closes"] == 1
    assert r["net_target_fraction"] == pytest.approx(1/3)
