"""No future path can alter the identity, rank or forecast of a historical nominee."""
from collections import Counter
from datetime import date, timedelta
import json

import pytest

from god_help_tradebot import main_diagnostics, main_research
from god_help_tradebot.main_features import alternate_setups, context, movement_potential
from god_help_tradebot.opening_comparison import MODELS, compare
from god_help_tradebot.research import write_json
from test_main_research import BELL, CONFIG, stock


def observed(i, symbol, potential=.4, strength=.5, side="long", outcome="neither", **changes):
    row = main_research.Observation(
        (date(2025, 1, 1) + timedelta(days=i)).isoformat(), symbol, True, None, 0, 300000,
        None, "quiet", "neither" if side == "short" else outcome, "neither" if side == "long" else outcome,
        side if outcome == "target" else "none",
        (("prepop" if side == "long" else "predrop", strength),), potential, "recent")
    return row._replace(**changes)


def test_motion_score_references_and_missing_evidence():
    values = dict(premarket_volume=500000, premarket_range=30, prior_session_range=30,
                  range_15m=.1, volume_lift_15m=1)
    assert movement_potential(values, CONFIG) == (.5, "recent")
    without_history = dict(values)
    del without_history["prior_session_range"]
    assert movement_potential(without_history, CONFIG) == (.5, "recent")
    for name in ("volume_lift_15m", "premarket_range", "range_15m", "prior_session_range"):
        stronger = {**values, name: values[name] * 2}
        assert .5 < movement_potential(stronger, CONFIG)[0] < 1
    values.update(matched_interval_volume_ratio=.5)
    assert movement_potential(values, CONFIG)[0] < .5
    values.update(same_time_volume_ratio=1)
    assert movement_potential(values, CONFIG) == (.5, "full")
    del values["range_15m"]
    assert movement_potential(values, CONFIG) == (None, "missing_recent_range")


@pytest.mark.parametrize("side,sign", [("long", 1), ("short", -1)])
def test_sparse_branch_requires_current_evidence_even_with_missing_history(side, sign):
    v = dict(premarket_volume=500000, return_15m=.02*sign, signed_volume_15m=.4*sign,
             vs_vwap_15m=.01*sign, volume_lift_15m=2)
    assert [r.model for r in alternate_setups(v, CONFIG)] == ["sparse_" + side]
    for key in v:
        assert not alternate_setups({**v, key: 0}, CONFIG)
    assert not alternate_setups({**v, "gap": 1, "prior_session_range": 30}, CONFIG)


def test_independent_short_exhaustion_and_sustained_break_need_ordered_bars():
    ref = (10, 11, 9, 10, 200)
    data = {BELL.timestamp() - i*300: ref for i in range(1, 7)}
    values = dict(premarket_volume=500000, gap=12, money_flow_15m=-.1, vs_vwap_15m=-.01)
    def names():
        return [r.model for r in alternate_setups({**values, **context(data, BELL)}, CONFIG)]
    data[BELL.timestamp()-300] = (10, 12, 9, 9.5, 100)
    assert names() == ["short_exhaustion"]
    values.pop("gap")
    assert not names()
    data[BELL.timestamp()-300] = (9, 9, 7, 8, 500)
    assert not names()  # first close below support alone is insufficient
    data[BELL.timestamp()-600] = (9, 9, 8, 8.5, 500)
    assert names() == ["short_support_break"]
    data.pop(BELL.timestamp()-900)
    assert not names()


def test_joint_ranking_deduplicates_names_preserves_unknowns_and_keeps_baseline():
    history = [observed(i, "A") for i in range(20)]
    picks = [
        observed(20, "A", .82, .6, outcome="target", alternatives=(("sparse_long", .8),)),
        observed(20, "B", .9, .45, side="short", outcome="unmeasured", move=None),
        observed(20, "C", .7, 1., side="short", outcome="ambiguous_stop"),
        observed(20, "D", .55, .7, outcome="target"),
        observed(20, "E", .5, .8, setups=(), outcome="target"),
        observed(20, "F", 1., 1., after_sighting=False, outcome="target"),
    ]
    result = compare(history + picks + picks[::-1])
    assert result["promotion_eligible"] is False
    assert result["out_of_sample_sessions"] == 1 and set(result["out_of_sample"]) == set(MODELS)
    records = [r for r in result["forward_rows"] if r["day"] == picks[0].day]
    assert [r["symbol"] for r in records if r["model"] == "competition"] == ["C", "D", "A"]
    joint = [r for r in records if r["model"] == "expanded"]
    assert [(r["symbol"], r["rank"]) for r in joint] == [("B", 1), ("A", 2), ("C", 3)]
    assert joint[-1]["outcome"] == "stop" and joint[-1]["ambiguous_stop"]
    metrics = result["out_of_sample"]["expanded"]
    assert metrics["joint"]["ranks"]["1"]["target_rate"] is None
    assert metrics["joint"]["complete_triples"] == 0 and metrics["joint"]["top_three_rate"] is None
    assert metrics["long"]["ranks"]["1"]["targets"] == 1
    assert metrics["short"]["ranks"]["1"]["unmeasured"] == 1
    reasons = result["expanded_target_attribution"]["long"]
    assert reasons["targets"] == 3 and reasons["rank_2"] == reasons["below_top_three"] == reasons["no_setup"] == 1
    complete = compare(history + [r._replace(short="stop") if r.symbol == "B" else r for r in picks])
    triples = complete["out_of_sample"]["expanded"]["joint"]
    assert triples["top_three_rate"] == 1 and triples["rank_one_hits_on_triples"] == 0
    with pytest.raises(ValueError):
        compare([picks[0], picks[0]._replace(potential=1)])


def test_forecast_has_equal_date_weight_and_never_fits_within_or_after_evaluation_block():
    history = [observed(i, f"S{i % 5}", outcome="target" if i % 2 else "stop") for i in range(20)]
    history.extend(observed(1, f"CORRELATED{n}", outcome="target") for n in range(100))
    test = [observed(i, "HELLO", outcome="target") for i in range(20, 31)]
    result = compare(history + test)
    forecasts = result["movement"]["periods"]
    assert forecasts[0]["bands"]["below_reference"]["probability"] == .5
    assert forecasts[1]["bands"]["below_reference"]["probability"] == pytest.approx(21/32)
    new = compare(history + [r._replace(move="none", long="stop") for r in test])
    assert new["movement"]["periods"][0] == forecasts[0]
    assert new["movement"]["periods"][1] != forecasts[1]
    assert compare(history + test[:1])["forward_rows"] == [
        r for r in result["forward_rows"] if r["day"] <= test[0].day]
    changed = compare([r._replace(symbol="SINGLE") for r in history[:20]] + test)
    assert not changed["movement"]["bands"]["below_reference"]["scored_sessions"]
    scarce = compare(history + [test[0]._replace(potential=.9)])
    assert scarce["movement"]["bands"]["at_or_above_reference"]["withheld_sessions"] == 1


def test_same_bar_time_order_unknown_in_miss_grading():
    stats = Counter()
    main_diagnostics.observe(stats, "short", "ambiguous_stop", 0, "prior_range", {}, True)
    result = main_diagnostics.summarize(stats)["known"]["short"]
    assert result["same_bar_ambiguous"]["count"] == 1
    assert result["stopped_before_target"]["count"] == 0


def test_comparison_resumes_from_summary_without_using_future_prices(tmp_path):
    stock(tmp_path)
    write_json(tmp_path / "backfill-roster.json", [{"symbol": "TEST", "first_seen": "2026-12-03"}])
    original = main_research.build(tmp_path)["opening_comparison"]
    assert original["forward_rows"]
    assert main_research.build(tmp_path)["opening_comparison"] == original
    path = tmp_path / "bars" / "TEST-M5" / "m5.json"
    raw = json.loads(path.read_text())
    for bar in raw["bars"]:
        if bar["time"] == (BELL - timedelta(minutes=5)).isoformat():
            bar.update(low=1, open=1, high=500, close=500, volume=10000000)
    write_json(path, raw)
    assert main_research.build(tmp_path)["opening_comparison"] == original
    stock(tmp_path, missing=True)
    changed = main_research.build(tmp_path)["opening_comparison"]
    assert all(r["outcome"] == "unmeasured" for r in changed["forward_rows"])
    assert changed["forward_rows"] == [{**r, "outcome": "unmeasured"} for r in original["forward_rows"]]
