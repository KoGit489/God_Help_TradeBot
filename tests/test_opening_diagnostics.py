"""Opening labels, discovery order and independent evidence cannot affect prior decisions."""

from collections import Counter
from datetime import date, datetime, timedelta
import json

import pytest

from god_help_tradebot import main_diagnostics as diagnostics
from god_help_tradebot import main_research as study
from god_help_tradebot.config import BotConfig, regular_session_strategy
from god_help_tradebot.main_features import context, interval_volumes, matched_volume, nominees
from god_help_tradebot.observed_specialists import observed_specialists
from god_help_tradebot.research import write_json
from god_help_tradebot.schedule import EASTERN
from test_main_research import stock


BELL = datetime(2026, 12, 4, 9, 30, tzinfo=EASTERN)
CONFIG = regular_session_strategy(BotConfig())


def test_exclude_last_premarket_candle_and_same_day_membership_before_ranking(tmp_path):
    stock(tmp_path)
    roster = [{"symbol": "TEST", "first_seen": "2026-12-04"}]
    write_json(tmp_path / "backfill-roster.json", roster)
    audit = study.build(tmp_path)
    assert audit["point_in_time"]["days"] == 0
    assert audit["sides"]["long"]["range"]["all_days"]["targets"] == 1
    path = tmp_path / "bars" / "TEST-M5" / "m5.json"
    raw = json.loads(path.read_text())
    for bar in raw["bars"]:
        if bar["time"] == (BELL - timedelta(minutes=5)).isoformat():
            bar.update(open=500, low=500, close=500, high=500, volume=10000000)
    write_json(path, raw)
    assert study.build(tmp_path)["sides"] == audit["sides"]
    roster[0]["first_seen"] = "2026-12-03"
    write_json(tmp_path / "backfill-roster.json", roster)
    current = study.build(tmp_path)
    assert current["point_in_time"]["days"] == 1
    assert current["point_in_time"]["sides"]["long"]["range"]["all_days"]["targets"] == 1


def test_undiscovered_higher_score_cannot_suppress_a_known_nominee():
    rows = [study.Observation("2026-01-01", "A", True, "prepop", .5, 100000, "long", "quiet",
                              "target", "stop", "long", (("prepop", .5), ("breakout", .7)))]
    rows.append(rows[0]._replace(symbol="FUTURE", after_sighting=False, score=1., long="stop",
                                 setups=(("prepop", 1.),)))
    assert study._study(rows)["long"]["combined"]["all_days"]["targets"] == 0
    primary = study._study(rows, known_only=True)["long"]
    for model in ("combined", "competition", "prepop", "breakout"):
        assert primary[model]["all_days"]["targets"] == primary[model]["all_days"]["selected"] == 1


def test_matched_volume_uses_same_complete_intervals_and_never_fills_holes():
    data = {(BELL - timedelta(minutes=5*i)).timestamp(): (1, 2, 1, 2, 200) for i in range(1, 7)}
    batch = interval_volumes(data, BELL)
    assert batch == {15: 600, 30: 1200}
    assert not matched_volume(batch, [{15: 20}] * 2)
    assert matched_volume(batch, [{15: 300, 30: 400}] * 2 + [{15: 1000}]) == (15, 3, 2)
    assert matched_volume(batch, [{15: 300, 30: 400}] * 3) == (30, 3, 3)
    assert context(data, BELL)["break"] == 0
    del data[BELL.timestamp() - 900]
    assert not interval_volumes(data, BELL) and not context(data, BELL)


@pytest.mark.parametrize("side,sign", [("long", 1), ("short", -1)])
def test_breaks_and_turnover_require_observed_activity(side, sign):
    values = dict(return_15m=.03 * sign, signed_volume_15m=.5 * sign, premarket_volume=500_000,
                  volume_share=.7, turnover_share=.5 + .1*sign, **{"break": sign})
    ids = [r.model for r in nominees(values, side, CONFIG)]
    assert ids == (["breakout", "turnover_expansion"] if sign == 1 else ["breakdown", "turnover_contraction"])
    assert not nominees({**values, "signed_volume_15m": 0}, side, CONFIG)
    assert not nominees({**values, "volume_share": .5, "turnover_share": .5}, side, CONFIG)


def test_forecasts_are_conditional_frozen_and_count_only_distinct_sessions():
    rows = [study.Observation((date(2025, 1, 1) + timedelta(days=i)).isoformat(), f"T{i%7}", True,
                              "prepop", .8, 100000, "long", "quiet", "target" if i < 70 else "stop", "stop",
                              "long" if i < 75 else "short" if i < 78 else "none")
            for i in range(100)]
    models = study._study(rows, known_only=True)["long"]
    held = models["combined"]["folds"][-1]["stages"]
    assert held["movement"]["predicted_rate"] == pytest.approx(79/82)
    assert held["direction"]["predicted_rate"] == pytest.approx(76/80)
    assert held["survival"]["predicted_rate"] == pytest.approx(71/77)
    assert held["direction"]["measured"] == 0 and held["direction"]["brier"] is None
    rows[-1] = rows[-1]._replace(move="long", long="target")
    new = study._study(rows*2, known_only=True)["long"]["combined"]["folds"][-1]["stages"]
    assert new["survival"]["predicted_rate"] == held["survival"]["predicted_rate"]
    assert new["survival"]["measured"] == 1
    unknown = diagnostics.forecasts(rows[:10]*5, rows[-1:], "long", 20, 5)
    assert unknown["movement"]["predicted_rate"] is None


def test_missed_targets_nonrunners_and_stopped_rallies_remain_distinct():
    assert diagnostics.first_move({0: (10, 13, 7, 10, 100)}, 10, CONFIG) == ("ambiguous", 0, 0)
    stats = Counter()
    diagnostics.observe(stats, "long", "target", 10, "prior_range", {"range_share": .2}, True)
    diagnostics.observe(stats, "long", "stop", 90, "prior_range", {}, True)
    diagnostics.observe(stats, "long", "neither", None, "prior_range", {}, False)
    result = diagnostics.summarize(stats)
    known = result["known"]["long"]
    assert known["stopped_before_target"]["count"] == known["missed"]["count"] == 1
    assert known["missed"]["features"]["compressed_range"]["hits"] == 1
    assert known["missed"]["features"]["accelerating_volume"]["measured"] == 0
    assert known["nonrunner"]["count"] == 0 and result["archive"]["long"]["nonrunner"]["count"] == 1


def quote(second, price=10, size=100):
    now = (BELL + timedelta(seconds=second)).isoformat()
    return dict(time=now, quotes=[dict(symbol="ABC", asof=now, bid=price, ask=price, last=price,
                                       bid_volume=size, ask_volume=size)])


def observed(tmp_path, lines):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    (data / "2026-12-04.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines))
    candidates = [dict(time=BELL.isoformat(), symbol="ABC", side=side, promotion_eligible=False,
                       cohort="forward", entry=10, exit="target", status="closed") for side in ("long", "short")]
    return observed_specialists(tmp_path, 1, candidates, data)


def test_book_shadow_needs_a_later_execution_book_and_price_alone_is_never_a_squeeze(tmp_path):
    data = [quote(0), quote(3, 10.1, 200)]
    report = observed(tmp_path, data)
    assert report["status"] == "audited" and not report["promotion_eligible"]
    assert report["setups"]["liquidity_expansion"]["missing_books"] == 1
    assert report["setups"]["squeeze_setup"]["candidates"] == 0
    data.extend([quote(4), quote(6, 13.5)])
    result = observed(tmp_path, data)["setups"]
    assert result["liquidity_expansion"]["equal_day_target_rate"] == 1
    assert result["liquidity_withdrawal"]["unverified_borrow"] == 1


def test_independent_timestamped_interest_required_and_unavailable_news_rejected(tmp_path):
    t = BELL.isoformat()
    raw = dict(symbol="ABC", asof=t, available_at=t, source="fixture", shares_short=300, float_shares=1000)
    news = dict(asof=t, news_score=.8, news_article_count=4)
    data = [dict(time=t, short_interest={"ABC":raw}, confirmations={"ABC":{"bullish":news}}),
            quote(0), quote(2, 10.5, 200), quote(3, 9.8), quote(4)]
    result = observed(tmp_path, data)["setups"]
    for name in ("positive_news", "squeeze_setup", "failed_squeeze"):
        assert result[name]["candidates"] == 1
    future = (BELL + timedelta(seconds=12)).isoformat()
    news.update(available_at=future)
    raw.update(available_at=future)
    result = observed(tmp_path, data)["setups"]
    for name in ("positive_news", "squeeze_setup", "failed_squeeze"):
        assert result[name]["candidates"] == 0
