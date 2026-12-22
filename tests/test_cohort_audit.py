"""Synthetic archive repairs and causal, population-separated historical checks."""
from datetime import datetime, timedelta

import pytest

from god_help_tradebot import adaptive_history, cohort_audit, main_research, opening_archive
from god_help_tradebot.history_partitions import database, save_page
from god_help_tradebot.research import read_json, write_json
from test_adaptive_history import scan
from test_main_research import BELL, CONFIG, stock
from test_opening_archive import DAY, PRE, snap


def frame(name="MOVER", side="long", opening=None):
    price = 15 if side == "long" else 6
    labels = tuple(opening_archive.Label(v, "complete_window", BELL.isoformat()) for v in ("target", "stop"))
    return opening_archive.Frame(
        DAY, -5, name, price, (price/10-1)*100, 900000, 100000, 9 if side == "long" else 5.9,
        15.5 if side == "long" else 11.1, 27, None, None, None, 3, (None, None), labels, opening, 10)


@pytest.mark.parametrize("side,profile", [("long", "momentum"), ("short", "loser")])
def test_continuation_is_prebell_and_conflicts_cannot_supply_an_open(side, profile):
    def freeze(evidence, opening=None):
        rows, _ = opening_archive._fixed(DAY, [frame(side=side, opening=opening)], CONFIG, [],
                                        observations=evidence)
        return rows[0]

    observations = {}
    for stamp in (PRE+timedelta(microseconds=1), BELL, BELL+timedelta(seconds=1)):
        opening_archive._remember_open(observations, snap("MOVER", open_price=10), stamp, BELL)
    miss = freeze(observations)
    assert miss["cohort"] == "range_only" and miss["exclusion"] == "missing_continuation_open"
    proxy = freeze(observations, 10.)
    assert proxy["profile"] == profile and proxy["open_source"] == "04:00_m5_proxy"
    assert proxy["quality"]["remaining"] == proxy["signals"]["remaining"]
    assert proxy["quality"]["flow"] == "unknown"
    opening_archive._remember_open(observations, snap("MOVER", open_price=10.), PRE, BELL)
    actual = freeze(observations, 12.)
    assert actual["profile"] == profile and actual["side"] == side
    assert actual["open_source"] == "observed_open" and actual["open_asof"] == PRE.isoformat()
    opening_archive._remember_open(observations, snap("MOVER", open_price=11.), PRE, BELL)
    conflict = freeze(observations, 10.)
    assert conflict["open_source"] == "conflicting_open" and conflict["cohort"] == "range_only"


def _fixture(root, *, first_seen="2026-12-01"):
    stock(root, missing=True)
    write_json(root/"backfill-roster.json", [dict(symbol="TEST", first_seen=first_seen)])
    path = root/"bars"/"TEST-M5"/"m5.json"
    page = read_json(path)
    clock = PRE-timedelta(minutes=5)
    bar = next(b for b in page["bars"] if b["time"] == clock.isoformat())
    return path, page, [int(clock.timestamp()), *(bar[k] for k in ("open", "high", "low", "close", "volume"))]


def _repair(root, row, provider):
    with database(root, write=True, create=True) as db, db:
        save_page(db, "TEST", DAY, [row], provider, BELL+timedelta(hours=10))


def _read(root):
    report = main_research.build(root)
    assert report["status"] == report["opening_archive"]["status"] == "measured"
    return ([r for r in report["_adaptive_scans"] if r["tier"] == "main"],
            report["opening_archive"]["qualification_audit"])


def test_identical_recovery_keeps_a_winner_and_conflicting_data_explains_its_loss(tmp_path):
    _, _, bar = _fixture(tmp_path)
    original, first = _read(tmp_path)
    assert original[0]["population"] == "range_only" and original[0]["outcome"] == "target"
    assert first["recovery"]["change_fraction"] is None
    _repair(tmp_path, bar, "agreeing")
    merged, second = _read(tmp_path)
    assert merged == [dict(original[0], bar_source="merged_partition")]
    assert second["recovery"]["union"] == 1 and second["recovery"]["change_fraction"] == 0
    assert second["attrition"]["merged_partition/long/target"]["excluded_fraction"] == 1
    assert second["attrition"]["merged_partition/short/stop"]["excluded_fraction"] == 1
    assert second["revisions"]["change_fraction"] is None
    _repair(tmp_path, [*bar[:-1], bar[-1]+1], "conflicting")
    dropped, third = _read(tmp_path)
    assert not dropped
    for compare in (third["recovery"], third["revisions"]):
        assert compare["lost/range_only/long/target"] == 1
        assert compare["reason/conflicting_bars"] == 1 and compare["change_fraction"] == 1
    assert _read(tmp_path) == (dropped, third)
    journal = tmp_path/"opening-archive"/"revisions"/DAY
    assert len(list(journal.glob("*.json"))) == 2
    assert read_json(journal/"00000001.json")["content"]["states"]["TEST"]["long"] == "target"


@pytest.mark.parametrize("first_seen,accepted", [("2026-12-01", True), (DAY, False)])
def test_recovered_candle_without_any_legacy_frame_keeps_original_dated_membership(tmp_path, first_seen, accepted):
    path, page, bar = _fixture(tmp_path, first_seen=first_seen)
    remove = {BELL+timedelta(minutes=m) for m in (-20, -10, -5)}
    page["bars"] = [b for b in page["bars"] if datetime.fromisoformat(b["time"]) not in remove]
    write_json(path, page)
    assert not _read(tmp_path)[0]
    _repair(tmp_path, bar, "recovered")
    rows, audit = _read(tmp_path)
    assert bool(rows) is accepted
    if accepted:
        assert rows[0]["population"] == "range_only"
        assert audit["recovery"]["gained/range_only/long/target"] == 1


@pytest.mark.parametrize("side", ["long", "short"])
def test_range_examples_never_change_profile_rank_or_fit_weight(tmp_path, side):
    gap = scan("main", side, -5, symbol="GAP", score=999999, population="range_only", strategy="range")
    profile = scan("main", side, -5, symbol="A", score=.4, outcome="stop", population="profile")
    fallback = scan("fallback", side, 15, symbol="B", score=.1, outcome="target", population="profile")
    rosters = adaptive_history.Rosters()
    rosters.add([gap, profile, fallback])
    now = BELL+timedelta(hours=10)

    def replay(rows):
        return adaptive_history.replay(tmp_path, None, now, study=dict(
            _adaptive_scans=rows, status="measured", promotion_eligible=False))
    report = replay(rosters.records(all_names=True))
    assert {r["symbol"] for r in report["rows"]} == {"A", "B"}
    assert all(r["rank"] == 1 and not r["promotion_eligible"] for r in report["rows"])
    assert report["rows"] == replay([profile, fallback])["rows"]
    populations = report["population_training"]["groups"]
    assert populations["main/range_only/"+side]["original/target"] == 1
    assert populations["main/profile/"+side]["original/stop"] == 1
    assert populations["fallback/profile/"+side]["measured_names"] == 1
    assert replay([profile, dict(gap, symbol="A")])["status"] == "invalid"
    assert replay([dict(gap, population="profile")])["status"] == "invalid"


@pytest.mark.parametrize("tier", ["main", "fallback"])
@pytest.mark.parametrize("side", ["long", "short"])
def test_distance_calibration_uses_prior_dates_only_and_never_replaces_censored_leader(tier, side):
    minute = -5 if tier == "main" else 15
    groups = {}
    for i in range(11):
        day = (BELL.date()-timedelta(days=10-i)).isoformat()
        key = day, tier, side, minute, "profile"
        groups[key] = [
            scan(tier, side, minute, symbol="A", score=.51, rank=1, outcome="target",
                 quality=dict(status="pass", multiplier=.9, remaining_pct=0, target_pct=30)),
            scan(tier, side, minute, symbol="B", score=.50, rank=2, outcome="stop",
                 quality=dict(status="pass", multiplier=1., remaining_pct=31, target_pct=30))]

    def run():
        return cohort_audit.benchmark(groups)["groups"][tier+"/profile/"+side]
    result = run()
    assert result["changed_leader"] == 11 and result["paired_adjusted_targets"] == 0
    room = result["remaining_distance"]["exhausted"]
    assert room["scored_dates"] == 1 and room["brier"] == pytest.approx(1/144)
    assert room["baseline_brier"] == .25
    groups[key][0]["outcome"] = "unmeasured"
    censored = run()
    assert censored["changed_leader"] == 11 and censored["paired"] == 10
    assert censored["remaining_distance"]["exhausted"]["brier"] is None
    groups[key][0]["outcome"] = "stop"
    assert run()["remaining_distance"]["exhausted"]["brier"] == pytest.approx(121/144)


def test_revisions_keep_directions_and_labels_separate_and_reject_damaged_receipts(tmp_path):
    rows, _ = opening_archive._fixed(DAY, [frame(opening=10)], CONFIG, [])
    item = dict(rows=rows, missing={})
    assert not cohort_audit.journal(tmp_path, DAY, item)
    rows[0].update(profile="fade", side="short")
    revision = cohort_audit.journal(tmp_path, DAY, item)
    assert revision["lost/eligible/long/target"] == revision["gained/eligible/short/stop"] == 1
    assert "label_revised" not in revision
    assert cohort_audit.journal(tmp_path, DAY, item) == revision
    target = tmp_path/"revisions"/DAY/"00000002.json"
    raw = read_json(target)
    raw["content"]["states"]["MOVER"]["long"] = "stop"
    write_json(target, raw)
    with pytest.raises(ValueError, match="checksum"):
        cohort_audit.journal(tmp_path, DAY, item)


def test_negative_score_penalty_never_boosts_weak_fallback_and_missing_leader_stays_missing():
    first = scan("fallback", "long", 15, score=-.5, quality=dict(multiplier=.9), outcome="unmeasured")
    second = scan("fallback", "long", 15, score=-.51, symbol="B", rank=2)
    groups = {(DAY, "fallback", "long", 15, "profile"): [first, second]}
    stats = cohort_audit.benchmark(groups)["groups"]["fallback/profile/long"]
    assert stats["original/unmeasured"] == stats["changed_leader"] == stats["adjusted/target"] == 1
    assert stats.get("paired", 0) == 0


def test_fully_deferred_profile_preserves_original_denominator():
    row = scan("main", "short", -5, quality=dict(status="defer", multiplier=.9, defer=True))
    groups = {(DAY, "main", "short", -5, "profile"): [row]}
    stats = cohort_audit.benchmark(groups)["groups"]["main/profile/short"]
    assert stats["deferred_roster"] == stats["original/target"] == stats["defer/target"] == 1
    assert stats.get("paired", 0) == 0


def test_identical_profile_repair_preserves_first_availability_but_a_revised_label_does_not(tmp_path):
    original = BELL+timedelta(hours=10)
    later = original+timedelta(days=2)

    def project(now, source, label):
        row = scan("main", "long", -5, bar_source=source, outcome=label, population="profile")
        result = adaptive_history.replay(tmp_path, None, now, study=dict(
            status="measured", promotion_eligible=False, _adaptive_scans=[row]))
        return result["rows"][0]["available_day"]

    assert project(original, "legacy", "target") == DAY
    assert project(later, "merged_partition", "target") == DAY
    assert project(later, "merged_partition", "stop") == later.date().isoformat()


def test_only_used_symbol_changes_invalidate_repair_checkpoints(tmp_path):
    path = tmp_path/"day.json"
    opening_archive._save(path, "rule", dict(dependencies={"USED": None}), {"USED": "v1"})
    assert opening_archive._cached(path, "rule", {"USED": "v1", "UNRELATED": "v2"})
    assert opening_archive._cached(path, "rule", {"USED": "v2"}) is None
    assert opening_archive._cached(path, "rule", {}) is None
