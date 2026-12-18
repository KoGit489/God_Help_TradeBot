from datetime import date, datetime, timedelta

import pytest

from god_help_tradebot import main_research as study
from god_help_tradebot.config import BotConfig, regular_session_strategy
from god_help_tradebot.main_features import FIELDS, SPECIALISTS, detect, features
from god_help_tradebot.research import write_json
from god_help_tradebot.schedule import EASTERN


BELL = datetime(2026, 12, 4, 9, 30, tzinfo=EASTERN)
CONFIG = regular_session_strategy(BotConfig())


def prints(sign=1, count=66, bell=BELL):
    rows = {}
    for i in range(count):
        p = 10 + sign * .01 * i
        rows[(bell - timedelta(minutes=(count-i)*5)).timestamp()] = (
            p, p+.03+(i%4)*.01, p-.03, p+.01*sign, 3_000+i*20,
        )
    return rows


def test_full_causal_library_and_missing_windows_not_interpolated():
    rows = prints()
    def measure():
        return features(rows, BELL, 10, 25, [1_000, 1_400, 1_600], .01)
    observed = measure()
    assert len(FIELDS) == len(set(FIELDS)) == 88 and set(observed) == set(FIELDS)
    assert observed["signed_volume_15m"] == 1
    assert observed["relative_strength"] == pytest.approx(.056)
    assert observed["same_time_volume_ratio"] == pytest.approx(observed["premarket_volume"] * 3/4000)
    rows[BELL.timestamp()] = (10, 100, .001, 90, 999_999_999)
    assert measure() == observed
    rows.pop(BELL.timestamp() - 6*300)
    partial = measure()
    assert "return_15m" in partial and "return_30m" not in partial
    assert "relative_strength" not in partial and "same_time_volume_ratio" not in partial
    rows[BELL.timestamp() - 300] = (10, 10, 10, 10, 0)
    assert not measure()


@pytest.mark.parametrize("side", ("long", "short"))
@pytest.mark.parametrize("kind,gap,position", [(0, 1, .30), (1, 12, .9), (2, -15, .75)])
def test_independent_specialists_require_matching_activity(side, kind, gap, position):
    sign = 1 if side == "long" else -1
    values = features(prints(sign), BELL, 10, 1, [], None)
    values.update(gap=gap * sign, premarket_location=position if sign > 0 else 1 - position)
    candidate = detect(values, side, CONFIG)
    assert candidate.model == SPECIALISTS[side][kind] and 0 < candidate.score <= 1
    assert detect(values, "short" if side == "long" else "long", CONFIG) is None
    assert detect({**values, "premarket_volume": 100}, side, CONFIG) is None
    assert detect({**values, "signed_volume_15m": -sign}, side, CONFIG) is None


def test_walk_forward_freezes_forecasts_and_ignores_unseen_holdout_paths():
    base = date(2025, 1, 1)
    rows = [study.Observation((base + timedelta(days=i)).isoformat(), f"S{i%10}", i >= 50,
                              "prepop", .8, 120_000, "long", "quiet", "target" if i < 80 else "stop", "stop")
            for i in range(100)]
    # This weaker name consistently wins in outcomes. It cannot replace a missing path.
    rows.extend(row._replace(symbol="EASY", long="target", score=.4, volume=10_000) for row in rows[:])
    rows[90] = rows[90]._replace(long="unmeasured")
    report = study._study(rows)["long"]["combined"]
    holdout = report["folds"][-1]
    assert holdout["period"] == "holdout" and holdout["training_days"] == 80
    assert holdout["predicted_rate"] == pytest.approx(81/82)
    assert holdout["evaluation"]["complete"] == 19 and holdout["evaluation"]["targets"] == 0
    assert holdout["paired_range"]["complete"] == 19
    assert report["calibration"]["predictions"] == 79
    assert report["out_of_sample_after_sighting"]["complete"] == 49
    changed = study._study([r._replace(long="target") for r in rows])["long"]["combined"]
    assert changed["folds"][-1]["predicted_rate"] == holdout["predicted_rate"]
    # Repeated picks of just one ticker cannot qualify as a diverse calibration sample.
    single = study._study([r._replace(symbol="SAME") for r in rows[:100]])["long"]["combined"]
    assert single["calibration"]["predictions"] == 0 and single["calibration"]["brier"] is None


def stock(root, *, missing=False):
    bars = []
    def add(stamp, row):
        bars.append(dict(time=stamp.isoformat(), open=row[0], high=row[1], low=row[2], close=row[3], volume=row[4]))
    for day in (1, 2, 3):
        for n in range(78):
            add(BELL.replace(day=day) + timedelta(minutes=5*n), (10, 11.5, 8.5, 10, 2_000))
    pre = prints()
    first = min(pre)
    pre[first] = (10, 10, 6, 10, 5_000)
    for stamp, row in pre.items():
        add(datetime.fromtimestamp(stamp, EASTERN), row)
    for n in range(78):
        if n == 51 and missing:
            continue
        add(BELL + timedelta(minutes=5*n), (10, 13.2, 9.1, 10, 1000) if n == 0 else (10, 11, 9.1, 10, 1000))
    write_json(root / "bars" / "TEST-M5" / "m5.json",
               dict(source="Webull OpenAPI", symbol="TEST", timespan="M5", adjustment="unadjusted", bars=bars))


def test_stable_archive_only_miss_attribution_and_both_directions(tmp_path):
    stock(tmp_path)
    partial = study.build(tmp_path, seconds=0)
    assert partial["status"] == "processing" and "sides" not in partial
    report = study.build(tmp_path)
    assert report["status"] == "measured" and report["promotion_eligible"] is False
    assert report["target_attribution"]["long/passed_range_and_direction"] == 1
    assert report["availability"]["relative_strength"] == 0
    assert report["availability"]["prior_session_range"] == 1
    assert report["sides"]["long"]["range"]["all_days"]["targets"] == 1
    assert report["sides"]["long"]["up_continuation"]["all_days"]["targets"] == 1
    assert report["sides"]["long"]["combined_with_range"]["all_days"]["targets"] == 1
    assert report["sides"]["short"]["combined"]["all_days"]["selected"] == 0
    assert study.build(tmp_path)["recomputed"] == 0
    stock(tmp_path, missing=True)
    updated = study.build(tmp_path)
    assert updated["recomputed"] == 1
    assert updated["sides"]["long"]["range"]["all_days"]["unmeasured"] == 1
    write_json(tmp_path / "backfill.json", dict(status="collecting"))
    assert study.build(tmp_path)["reason"] == "collecting"
    write_json(tmp_path / "backfill.json", dict(status="finished", pages=5, bytes=100))
    assert study.build(tmp_path)["reason"] == "inconsistent_archive"
    (tmp_path / "backfill.json").write_text("invalid", encoding="utf-8")
    invalid = study.build(tmp_path)
    assert invalid["status"] == "invalid_archive" and "sides" not in invalid
