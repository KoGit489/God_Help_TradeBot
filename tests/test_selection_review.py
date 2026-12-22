"""Opening decision -> mandatory fallback, audit, and replay boundary regressions."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json

import pytest

from god_help_tradebot import candidate_quality, selection_review
from god_help_tradebot.monitor import LoopSummary
from god_help_tradebot.recorded_history import STRATEGY_EPOCH, compact_day, read_compact, replay_days
from god_help_tradebot.screen import ProfiledCandidate, RankedCandidate
from god_help_tradebot.selection_signals import REACH_RULES
from test_fallback import at, snap
from test_ranking_runtime import fallbacks, monitor
from test_session_integration import book, simulation


def extended():
    # Recorded opening scan, renamed. No outcome, fill or future high is supplied.
    return snap(2.06, 0, "EXT", change_percent=87.2727, volume=15989787, average_volume=3167451,
                bid=2.06, ask=2.07, day_low=.99, day_high=2.06, open_price=1.12, previous_close=1.1,
                prior_session_range=30.8333333333, premarket_range=105.60747,
                reach_asof=at(-5).isoformat(), reach_rules=REACH_RULES)


def test_lone_extended_main_rescans_then_hands_off_to_full_daily_fallback(tmp_path):
    loop, broker, ledger, state = simulation(tmp_path)
    s = extended()
    assert [(p.profile, p.candidate.snapshot.symbol) for p in loop._ranked_profiles([s])] == [("momentum", "EXT")]
    for stamp in (at(0) - timedelta(seconds=14), at(0), at(1)):
        state.update(time=stamp, rows=[s])
        broker.process_quote(book(stamp, s.price, s.symbol))
        result = loop.run_once()
        assert not result.entries and not loop._opening_pick
        assert any(e.kind == "quality_deferred" for e in result.events)
    assert not loop._main_review and not loop._entry_blocked
    report = loop.quality_review()
    assert report["tiers"]["main"]["singletons"] == report["tiers"]["main"]["all_deferred"] == 3
    assert report["latest_deferred"]["long"]["remaining_pct"] == 0
    assert report["latest_deferred"]["long"]["used_pct"] == pytest.approx(100 * 1.07 / 2.06)
    for minute in (14, 89, 90):
        state.update(time=at(minute), rows=[snap(10, minute, volume=800)])
        broker.process_quote(book(at(minute)))
        result = loop.run_once()
        if minute < 90:
            assert not result.entries
    entry, = result.entries
    assert entry.symbol == "ABC" and entry.quantity == 980
    assert Decimal(ledger.data["allocation"]["budget"]) == 10000
    assert ledger.data["orders"][ledger.key(entry)]["fallback"]
    assert loop._entry_signals["quality"]["target_pct"] == 4
    assert loop._entry_signals["quality"]["stop_pct"] == 2
    path, = (tmp_path / "data").glob("*.jsonl")
    raw = [json.loads(line) for line in path.read_text().splitlines()]
    traces = [r["decision_trace"] for r in raw if r.get("decision_trace", {}).get("quality")]
    assert traces[0]["quality"]["sample"][0]["band"] == "deferred"
    assert traces[-1]["entry_signals"]["quality"] == loop._entry_signals["quality"]
    meta = compact_day(path, at(0).date(), tmp_path)
    assert meta["quality_rules"] == candidate_quality.RULES
    assert any(step.get("decision_trace", {}).get("quality") for step in
               read_compact(tmp_path/meta["compact"]))


def test_main_incumbent_uses_target_room_without_overriding_priorities(tmp_path, monkeypatch):
    loop = monitor(tmp_path, "main", 0)
    roster = []
    for symbol, score, low in (("AA", .91, 6.9), ("BB", .90, 9.9)):
        s = snap(10, 0, symbol, open_price=9, change_percent=10, previous_close=9,
                 prior_session_range=40, premarket_range=60, day_low=low,
                 reach_asof=at(-5).isoformat(), reach_rules=REACH_RULES)
        roster.append(ProfiledCandidate(RankedCandidate(s, score), "momentum"))
    monkeypatch.setattr(loop, "_ranked_profiles", lambda _: roster)
    scans = [p.candidate.snapshot for p in roster]
    pick, fallback = loop._select_candidate(scans, LoopSummary())
    assert not fallback and pick.candidate.snapshot.symbol == "BB"
    assert loop.quality_review()["tiers"]["main"]["reranked"] == 1
    assert loop._entry_signals["quality"]["target_pct"] == 30
    assert loop._entry_signals["quality"]["stop_pct"] == 10
    loop._confirmed_last_poll = {("AA", "bullish")}
    assert loop._select_candidate(scans, LoopSummary())[0].candidate.snapshot.symbol == "AA"
    loop._confirmed_last_poll.clear()
    monkeypatch.setattr(loop, "_apply_mover_levels", lambda items: sorted(items, key=lambda p:p.candidate.snapshot.symbol))
    assert loop._select_candidate(scans, LoopSummary())[0].candidate.snapshot.symbol == "AA"


@pytest.mark.parametrize("side", ["long", "short"])
def test_fallback_uses_quality_after_books_and_keeps_participation_last(tmp_path, monkeypatch, side):
    loop = monitor(tmp_path, "fallback", 0)
    a, _, b = fallbacks(side)
    monkeypatch.setattr(type(a), "execution_score", lambda p, *args, **kwargs: .91 if p is a else .90)
    chosen, fallback = loop._select_session_fallback([a, b], LoopSummary())
    assert fallback and chosen.candidate.snapshot.symbol == b.symbol
    assert loop.quality_review()["tiers"]["fallback"]["reranked"] == 1
    reserve = replace(b, strategy="participation")
    assert loop._select_session_fallback([a, reserve], LoopSummary())[0].candidate.snapshot.symbol == a.symbol
    assert loop._select_session_fallback([a], LoopSummary())[0].candidate.snapshot.symbol == a.symbol
    assert selection_review.adjusted(-.91, loop._entry_signals["quality"]) < -.91


def test_room_changes_shortlist_before_spending_the_three_fresh_book_checks(tmp_path, monkeypatch):
    loop = monitor(tmp_path, "fallback", 0)
    weak, _, strong = fallbacks("long")
    picks = [replace(weak, snapshot=replace(weak.snapshot, symbol=s), score=.91) for s in ("AA", "BB", "DD")]
    picks.append(replace(strong, score=.9))
    seen = []
    def check(p, *args, **kwargs):
        seen.append(p.symbol)
        return p.score
    monkeypatch.setattr(type(weak), "execution_score", check)
    assert loop._select_session_fallback(picks, LoopSummary())[0].candidate.snapshot.symbol == strong.symbol
    assert seen == ["CC", "AA", "BB"] and picks[0].symbol == "AA"


def test_review_keeps_missing_and_both_success_and_failure_inside_each_band():
    assessment = candidate_quality.main(extended(), "long", at(0))
    buckets = {}
    for outcome, net in [("target", .31), ("stop", -.1), ("neither", 0), ("unmeasured", None)]:
        selection_review.audit_outcome(buckets, dict(side="long", assessment=assessment),
                                       dict(outcome=outcome, net_return=net))
    report = selection_review.combine([dict(coverage=dict(quality_outcomes=buckets))])
    row = report["by_side"]["long"]["deferred"]
    assert row["positive"] == row["negative"] == row["flat"] == row["unmeasured"] == 1
    assert row["measured"] == 3 and row["nominated"] == 4 and not report["promotion_eligible"]


def test_one_predeclared_policy_boundary_all_later_gaps_retained():
    days = [dict(day=f"2026-01-{i:02d}", seeded_start=i != 7, seed_epoch=STRATEGY_EPOCH,
                 quality_rules=candidate_quality.RULES if i in (6, 8) else None) for i in (5, 6, 7, 8)]
    assert replay_days(days) == days[1:]
    assert replay_days(days, days[1]["day"]) == days[2:]
    assert replay_days(days[:1]) == days[:1]
