"""Prospective fallback comparisons stay isolated from paper orders and review evidence."""
from decimal import Decimal
import json

import pytest
import recorded_days as rd
from test_fallback_study import DAY, CLOSE, START, SESSION, at, frame, leader

from god_help_tradebot import fallback_study as study
from god_help_tradebot.fallback import FallbackPick
from god_help_tradebot.paper import Quote
from god_help_tradebot.screen import MarketSnapshot
from god_help_tradebot.shadow_capture import CaptureDay


def pick(name="ABC", side="long", rank=1, joint=1, **fields):
    evidence = dict(side_rank=rank, joint_rank=joint, active=True, target_score=.7, close_score=.6)
    return dict(leader(name, side, score=1-rank/10), evidence=evidence, signal_volume=1_000_000, **fields)


def run(folder, tape, campaigns=None):
    path = rd.write_lines(folder / "data" / "fallback", DAY, tape)
    original = path.read_bytes()
    result = study.build(folder / "root", folder / "data", CLOSE, campaigns=campaigns)
    assert original == path.read_bytes()
    assert result["status"] == "audited" and result["promotion_eligible"] is False
    assert not (folder / "root" / "promotion.json").exists()
    return result


@pytest.mark.parametrize("side,before,after", [("long", 10.35, 9.7), ("short", 9.65, 10.3)])
def test_original_three_and_four_percent_arms_share_a_signal_but_not_a_following_exit(
        tmp_path, side, before, after):
    known = dict(ABC=dict(asof=START.isoformat(), shortable=True, source="known_locate"))
    result = run(tmp_path, [frame(0, [pick(side=side)], [("ABC", 10)], borrow=known),
                            frame(5, books=[("ABC", before)]), frame(10, books=[("ABC", after)])])
    ranks = result["competition"]["models"]["competition_" + side]
    assert ranks["ranks"]["1"]["one_share"]["realized_targets"] == 0
    assert ranks["legacy_3pct"]["current_stops_after_alternative_target"] == 1
    assert ranks["legacy_3pct"]["paired_sessions"] == ranks["legacy_3pct"]["budget_pairs"] == 1
    assert ranks["legacy_3pct"]["mean_current_minus_alternative_net_pct"] < -5
    assert ranks["legacy_3pct"]["mean_current_minus_alternative_budget_pct"] < 0
    assert result["strategies"]["reversal"]["legacy_bracket"][side]["exits"] == {"target": 1}
    assert result["strategies"]["reversal"]["bracket"][side]["exits"] == {"stop": 1}
    assert all(r["outcome"] == "stop" and not r["positive_close"] for r in result["forward_rows"])


def test_top_three_freezes_distinct_alternatives_without_adding_strategy_days(tmp_path):
    picks = [pick("SECOND", rank=2, joint=2), pick("FIRST"), pick("THIRD", rank=3, joint=3)]
    when = at(1)
    campaign = dict(symbol="SECOND", side="long", tier="fallback", opened_at=when.isoformat(),
                    trigger="broker_stop_exit")
    result = run(tmp_path, [frame(0, picks, [(p["symbol"], 10) for p in picks]),
                            frame(1, [pick("LATER")], [("LATER", 10)]),
                            frame(3, books=[("FIRST", 9.7), ("SECOND", 10.5), ("THIRD", 9.7), ("LATER", 11)])],
                 {str(DAY): campaign})
    report = result["competition"]["models"]["competition"]
    assert report["complete_triples"] == report["missed_lower_rank_targets"] == 1
    assert report["target_attribution"] == {"paper_stop": 1}
    assert report["leader_hits_on_triples"] == 0
    assert [r["symbol"] for r in result["forward_rows"] if r["model"] == "competition"] == [
        "FIRST", "SECOND", "THIRD"]
    assert result["strategies"]["reversal"]["bracket"]["long"]["candidates"] == 1
    assert result["strategies"]["reversal"]["bracket"]["long"]["covered_sessions"] == 1
    assert not result["post_entry_strategies"]


def test_each_delay_uses_a_new_book_after_entry_and_rechecks_borrow(tmp_path):
    borrow = dict(ABC=dict(asof=START.isoformat(), shortable=True, source="known_locate"))
    denial = dict(ABC=dict(asof=at(10).isoformat(), shortable=False, source="known_locate"))
    tape = [frame(0, [pick(side="short")], borrow=borrow),
            frame(2, books=[("ABC", 10)]), frame(6, books=[("ABC", 9.5)]),
            frame(7, quotes=[rd.quote_row("ABC", 8, at(6))]),
            frame(8, books=[("ABC", 10)]), frame(10, borrow=denial),
            frame(12, books=[("ABC", 10.5)]), frame(17, books=[("ABC", 10)]),
            frame(32, books=[("ABC", 10)]), frame(33, books=[("ABC", 9.5)])]
    result = run(tmp_path, tape)
    delays = result["competition"]["models"]["competition"]["fixed_delays"]
    assert delays["5"]["paired_sessions"] == 1
    assert delays["5"]["current_targets"] == 1 and delays["5"]["alternative_targets"] == 0
    assert delays["5"]["mean_current_minus_alternative_net_pct"] > 8
    assert delays["15"]["attempts"] == delays["30"]["attempts"] == 1
    assert not delays["15"]["paired_sessions"] and not delays["30"]["paired_sessions"]


def test_count_net_closes_when_early_market_closes_before_1600(tmp_path):
    offset = int((SESSION.exit_time - START).total_seconds())
    rows = [frame(offset-20, [pick()], [("ABC", 10)], post_entry=True),
            frame(offset, books=[("ABC", 10.28)])]
    result = run(tmp_path, rows)
    assert not result["strategies"] and all(r["post_entry"] for r in result["forward_rows"])
    assert result["competition"]["models"]["competition"]["ranks"]["1"]["selected"] == 0
    leader = result["post_entry_competition"]["models"]["competition"]["ranks"]["1"]
    for key in ("one_share", "budget"):
        assert leader[key]["realized_targets"] == 0
        assert leader[key]["positive_close_rate"] == 1
        assert .60 < leader[key]["net_target_fraction"] < .70
    result = run(tmp_path, [rows[0], frame(offset, books=[("ABC", 10.01)])])
    assert not result["forward_rows"][0]["positive_close"]


def test_broken_anchor_or_gap_cannot_crown_the_next_name(tmp_path):
    roster = [pick(anchor=10.1), pick("NEXT", rank=2, joint=2), pick("GAP", rank=3, joint=3)]
    result = run(tmp_path, [frame(0, roster, [(p["symbol"], 10) for p in roster]),
                            frame(5, books=[("NEXT", 11), ("ABC", 10.2)]),
                            frame(40, books=[("GAP", 11), ("ABC", 11)])])
    group = result["competition"]["models"]["competition"]
    assert group["ranks"]["1"]["coverage"] == {"anchor_lost": 1}
    assert group["ranks"]["2"]["one_share"]["realized_targets"] == 1
    assert group["ranks"]["3"]["coverage"] == {"recorder_gap": 1}
    assert not group["complete_triples"] and not group["legacy_3pct"]["paired_sessions"]
    assert result["forward_rows"][0]["outcome"] == "unmeasured"


def test_catalysts_and_float_use_prior_known_evidence_and_do_not_change_replay(tmp_path):
    tape = [frame(0, [pick()], [("ABC", 10)]), frame(1, books=[("ABC", 11)])]
    initial = run(tmp_path, tape)
    evidence = dict(symbol="ABC", source="issuer", asof=at(-120).isoformat(),
                    available_at=at(-60).isoformat(), received_at=at(-5).isoformat(),
                    float_shares=2_000_000, shares_short=500_000)
    future = dict(evidence, received_at=at(1).isoformat(), float_shares=5_000_000)
    rd.write_lines(tmp_path / "data" / "fundamentals", DAY, [evidence, future])
    def tags(t, category):
        info = dict(symbol="ABC", category=category, source="alphavantage", event_id="a"*24,
                    asof=at(t-1).isoformat(), available_at=at(t).isoformat())
        record = dict(asof=at(t).isoformat(), news_article_count=1, news_score=.8, catalysts=[info])
        return dict(time=at(t).isoformat(), confirmations=dict(ABC=dict(bullish=record)))
    primary = [tags(-3, "earnings_beat"), tags(1, "earnings_miss"),
               dict(time=at(2).isoformat(), decision_trace=dict(tier="fallback", version=1,
                    contenders=[dict(symbol="ABC", side="long", status="book_rejected")]))]
    rd.write_lines(tmp_path / "data", DAY, primary)
    updated = study.build(tmp_path / "root", tmp_path / "data", CLOSE)
    assert initial["forward_rows"] == updated["forward_rows"]
    comparison = updated["competition"]["models"]["competition"]
    assert comparison["median_float_turnover"] == .5 and comparison["target_attribution"] == {"book_rejected": 1}
    assert set(comparison["specialists"]) == {"float_observed", "active_history", "high_short_interest",
                                               "catalyst_aligned", "news_aligned"}


def test_recovery_restores_first_ranks_and_price_anchors_only_once(tmp_path):
    data = tmp_path / "data"
    day = CaptureDay(data, SESSION)
    leaders = []
    for i in (1, 2, 3):
        s = MarketSnapshot(**rd.snapshot_row("ABC" + str(i), 10, 500_000))
        leaders.append(FallbackPick(s, "long", "reversal", 1-i/10, dict(previous=9.8, joint_rank=i, side_rank=i)))
    day.fallback(START, START, leaders)
    restarted = CaptureDay(data, SESSION)
    assert set(restarted.fallback_watched) == {"ABC1", "ABC2", "ABC3"}
    restarted.fallback(at(1), at(1), leaders)
    for t, value in [(2, 10), (3, 11)]:
        px = Decimal(value)
        restarted.books(at(t), [Quote(p.symbol, px, px, px, Decimal(20), Decimal(30), asof=at(t))
                                for p in leaders], {})
    rows = [json.loads(s) for s in day.fallback_path.read_bytes().splitlines()]
    assert len(rows) == 3 and all(p["anchor"] == 9.8 for p in rows[0]["picks"])
    report = study.build(tmp_path / "root", data, CLOSE)
    assert report["competition"]["models"]["competition"]["complete_triples"] == 1
    assert len(report["forward_rows"]) == 6


def test_cached_path_changes_are_recomputed_and_overflow_remains_unmeasured(tmp_path):
    result = run(tmp_path, [frame(0, [pick(watched=False)], [("ABC", 10)]), frame(5, books=[("ABC", 12)])])
    assert result["forward_rows"][0]["outcome"] == "unmeasured"
    assert result["strategies"]["reversal"]["bracket"]["long"]["covered_paths"] == 0
    root, data = tmp_path / "root", tmp_path / "data"
    path = root / "shadow" / "fallback" / f"{DAY}.json"
    value = json.loads(path.read_bytes())
    value["rows"][0]["exit"] = "target"
    path.write_text(json.dumps(value))
    assert study.build(root, data, CLOSE, seconds=0)["status"] == "processing"
    assert study.build(root, data, CLOSE) == result
    assert "exit" not in json.loads(path.read_bytes())["rows"][0]
