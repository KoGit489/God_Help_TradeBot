"""Fixed pre-open specialists, candidate discovery and delayed path labels."""
from datetime import timedelta
import json

import pytest

from god_help_tradebot import main_research, opening_comparison, opening_discovery
from god_help_tradebot.main_features import BEARISH, bearish_evidence, features, finalist_inputs
from god_help_tradebot.research import write_json
from test_main_research import BELL, CONFIG, stock
from test_opening_comparison import observed


CUTOFF = BELL - timedelta(minutes=5)
REFERENCE = (10, 11, 9, 10, 100)


def tape(tail):
    return {CUTOFF.timestamp() - (6-i)*300: row for i, row in enumerate([REFERENCE]*3 + tail)}


def test_distinct_bearish_hypotheses_require_order_and_withhold_missing_inputs():
    bars = tape([(10, 12, 9, 9.3, 120), (9.3, 11, 9, 9.5, 100), (9.5, 10, 9, 9.1, 100)])
    measured = bearish_evidence(bars, CUTOFF, 9, 0)
    assert set(measured) == set(BEARISH)
    assert {k for k, v in measured.items() if v} == set(BEARISH) - {"support_break"}
    bars[CUTOFF.timestamp()] = (1, 100, 1, 90, 1000000)
    assert bearish_evidence(bars, CUTOFF, 9, 0) == measured
    unknown = bearish_evidence(bars, CUTOFF, None, None)
    assert set(unknown) == set(BEARISH) - {"relative_weakness", "gap_exhaustion"}
    assert not bearish_evidence(bars, CUTOFF, 10, -.12)["relative_weakness"]
    bars[CUTOFF.timestamp()-300] = (9.5, 11, 8, 8.1, 100)
    assert not bearish_evidence(bars, CUTOFF, 9, 0)["support_break"]
    bars[CUTOFF.timestamp()-600] = (9.3, 11, 8, 8.5, 100)
    assert bearish_evidence(bars, CUTOFF, 9, 0)["support_break"]
    bars.pop(CUTOFF.timestamp()-1800)
    assert set(bearish_evidence(bars, CUTOFF, 9, 0)) == {
        "lower_highs", "failed_recovery", "relative_weakness", "gap_exhaustion"}
    bars.pop(CUTOFF.timestamp()-600)
    assert not bearish_evidence(bars, CUTOFF, 9, 0)


def test_last_candle_cannot_establish_both_breakout_and_failure():
    bars = tape([REFERENCE, REFERENCE, (10, 15, 9, 9, 100)])
    assert not bearish_evidence(bars, CUTOFF, 9, 0)["failed_breakout"]


def test_finalist_inputs_are_preopen_signed_bounded_and_missing_if_unobservable():
    bars = tape([(10, 11, 10, 11, 120), (11, 12, 11, 12, 200), (12, 13, 12, 13, 400)])
    def profile(history):
        values = features(bars, CUTOFF, None, history, [], None)
        return finalist_inputs(bars, CUTOFF, values, CONFIG)
    inputs = profile(30)
    assert all(0 <= x <= 1 for group in inputs.values() for x in group.values())
    assert inputs["long"]["remaining"] < inputs["short"]["remaining"] == .5
    for key in ("persistence", "safety", "retention"):
        assert inputs["long"][key] > inputs["short"][key]
    assert profile(None)["short"]["remaining"] is None
    bars[BELL.timestamp()] = (10, 100, 1, 90, 1000000)
    assert profile(30) == inputs
    bars.pop(CUTOFF.timestamp()-300)
    assert not profile(30)


def test_discovery_counts_distinct_names_and_separates_recall_from_complete_slates():
    rows = [observed(20, f"T{i}", potential=1-i/25,
                     outcome="target" if i in (2, 4, 9, 19, 21) else "neither") for i in range(1, 22)]
    day = rows[0].day
    rows += [observed(20, "NOSETUP", setups=(), outcome="target"),
             observed(20, "UNSEEN", potential=1., after_sighting=False, outcome="target")]
    early = [(day, "long", "missing_0920"), (day, "long", "preopen_out_of_band"),
             (day, "long", "future_sighting"), ("2024-01-01", "long", "unknown_sighting")]
    report, finalists = opening_discovery.compare(rows + rows[::-1], early, minimum=0)
    assert report["prior_sighting_targets"] == {"long": 8, "short": 0, "joint": 8}
    assert report["joint_attribution"]["expanded"]["long"]["no_setup"] == 1
    assert report["excluded_outside_evaluation_dates"]["long"] == {"unknown_sighting": 1}
    assert report["observed_universe"]["joint"]["symbol_days"] == 22
    assert report["observed_universe"]["joint"]["targets"] == 6
    assert [f["symbol"] for f in finalists if f["group"] == "joint"] == ["T1", "T2", "T3"]
    coverage = report["coverage"]["expanded"]
    for width, count in zip(("1", "3", "5", "10", "20", "all"), range(6)):
        detail = coverage["joint"][width]
        assert detail["targets"] == count and detail["target_recall"] == count/8
        assert detail["hit_rate"] == (1 if count else 0)
        assert coverage["long"][width] == detail
        assert coverage["short"][width]["no_selection"] == 1 and coverage["short"][width]["hit_rate"] is None
    rows[0] = rows[0]._replace(long="unmeasured")
    changed, kept = opening_discovery.compare(rows, early, minimum=0)
    universe = changed["observed_universe"]["joint"]
    assert universe["measured"] == 21 and universe["unmeasured"] == 1
    assert universe["days_with_observed_target"] == 1 and universe["complete_days"] == 0
    assert [r["symbol"] for r in kept] == [r["symbol"] for r in finalists]
    triple = changed["coverage"]["expanded"]["joint"]["3"]
    assert triple["hit_rate"] is None and triple["incomplete_paths"] == 1
    assert triple["unmeasured"] == 1 and triple["target_recall"] == 1/8


def test_independent_shorts_cannot_displace_locked_picks_or_stack_votes():
    history = [observed(i, "HISTORY", side="short") for i in range(20)]
    rows = history + [observed(20, "LONG", .7, outcome="target"),
                      observed(20, "SHORT", .6, side="short", last_mark=.04),
                      observed(20, "NEW", .8, side="short", setups=(), outcome="ambiguous_stop")]
    revised = rows[:-1] + [rows[-1]._replace(bearish=dict(lower_highs=True, vwap_rejection=True),
                                          short_strength=.4)]
    assert opening_comparison.compare(rows) == opening_comparison.compare(revised)
    report, all_slates = opening_discovery.compare(revised, [])
    slates = [r for r in all_slates if r["day"] == rows[-1].day]
    assert [(r["symbol"], r["rank"]) for r in slates if r["group"] == "bearish"] == [("NEW", 1), ("SHORT", 2)]
    assert [r["symbol"] for r in slates if r["group"] == "joint"] == ["LONG", "SHORT"]
    assert next(r["net_return"] for r in slates if r["group"] == "short") == -.04
    assert next(r["outcome"] for r in slates if r["group"] == "bearish") == "stop"
    audit = report["bearish_specialists"]
    assert audit["lower_highs"]["rank_one"]["ambiguous_stops"] == 1
    assert audit["vwap_rejection"]["additional_to_expanded"] == 1
    assert audit["relative_weakness"]["unavailable"] == 3
    assert report["coverage"]["wider_bearish"]["short"]["3"]["insufficient_width"] == 1
    assert report["coverage"]["wider_bearish"]["joint"]["1"]["stops"] == 1
    assert not report["promotion_eligible"]


def test_all_observed_includes_missing_paths_and_before_filter_no_selections():
    rows = [observed(0, "NAME", setups=(), outcome="unmeasured"),
            observed(1, "NAME", setups=(), outcome="target", short="target"),
            observed(1, "NEW", setups=(), outcome="target", after_sighting=False)]
    report, finalists = opening_discovery.compare(rows, [], minimum=0)
    universe = report["observed_universe"]["joint"]
    assert universe["symbol_days"] == 2 and universe["symbols"] == 1
    assert universe["unresolved_days"] == 1 and universe["complete_days"] == 1
    assert universe["targets"] == 1 and universe["complete_day_hit_rate"] == 1
    assert report["coverage"]["expanded"]["joint"]["all"]["no_selection"] == 2
    assert not finalists


def test_main_cache_keeps_current_day_labels_out_of_finalist_inputs(tmp_path):
    stock(tmp_path)
    write_json(tmp_path / "backfill-roster.json", [{"symbol": "TEST", "first_seen": "2026-12-03"}])
    original = main_research.build(tmp_path)
    finalists = original["main_finalists"]
    assert finalists and all(row["time"] == CUTOFF.isoformat() for row in finalists)
    assert all(row["net_return"] is None and row["gave_back"] is None for row in finalists)
    assert main_research.build(tmp_path)["main_finalists"] == finalists
    path = tmp_path / "bars" / "TEST-M5" / "m5.json"
    raw = json.loads(path.read_text())
    for bar in raw["bars"]:
        if bar["time"] == BELL.isoformat():
            bar.update(high=11)
        if bar["time"] == BELL.replace(hour=15, minute=50).isoformat():
            bar.update(close=10.5)
        if bar["time"] == BELL.replace(hour=15, minute=55).isoformat():
            bar.update(high=60, close=60)
    write_json(path, raw)
    changed = main_research.build(tmp_path)
    assert changed["main_finalists"] == [
        {**r, "outcome": "neither", "net_return": pytest.approx(.05 if r["side"] == "long" else -.05)}
        for r in finalists]
    stock(tmp_path, missing=True)
    assert main_research.build(tmp_path)["main_finalists"] == [
        {**r, "outcome": "unmeasured", "net_return": None} for r in finalists]
