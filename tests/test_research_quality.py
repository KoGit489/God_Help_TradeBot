"""Cross-cutting tests with synthetic journals only. No Webull credentials or sockets."""
from collections import Counter
import json
import runpy
from pathlib import Path

import pytest

from god_help_tradebot import (adaptive_fit as fits, adaptive_history, adaptive_model as model,
    adaptive_coverage, learning_audit as audit, research_quality as quality, validation_health,
    ranking_evidence, supervisor)
from god_help_tradebot.locked_validation import _seal, digest
from test_adaptive_history import scan
from test_adaptive_learning import _study, FIRST, SECOND, THIRD, at
from test_adaptive_model import samples


def test_first_three_not_the_whole_universe(tmp_path):
    rosters = adaptive_history.Rosters()
    for day in FIRST+SECOND+THIRD:
        rosters.add([scan("main","short",-5, day=day, symbol="S"+str(i), score=i,
                          time=(at(day).replace(hour=9, minute=25, second=0)).isoformat(),
                          outcome="unmeasured" if i == 4 else "target") for i in range(5)])
    assert len(rosters.records()) == 180
    result = adaptive_history.replay(tmp_path, None, at(THIRD[-1]), study=dict(
        status="measured", promotion_eligible=False, _adaptive_scans=rosters.records(all_names=True)))
    assert result["samples"] == 240
    assert result["coverage"]["additional_measured"] == 120
    assert all(not r["promotion_eligible"] for r in result["rows"])


def test_only_reachable_fixed_profile_joins_priors_and_near_misses_stay_separate():
    from collections import defaultdict
    from god_help_tradebot import opening_archive
    controls = defaultdict(lambda: defaultdict(list))
    base = dict(source="09:25", side="short", symbol="AAA", delayed=False, cohort="eligible",
                labels={"short":dict(result="target",evidence="prefix_before_gap")}, bar_source="merged_partition",
                average_volume=234000, time="09:25", profile="fade", score=.5, signals={})
    additions = []
    for d in FIRST:
        item = dict(rows=[base, dict(base,cohort="prior_control"),dict(base,source="09:30"),
                          dict(base,average_volume=0), dict(base,source="recorded")])
        opening_archive._training(d,item,additions,controls)
    assert len(additions) == len(FIRST) and additions[0]["strategy"] == "fade"
    control = opening_archive._controls(controls)["prior_control/short"]
    assert control["dates"] == 20 and control["scored_dates"] == 10
    assert control["promotion_eligible"] is False


@pytest.mark.parametrize("tier", model.TARGET)
def test_delayed_new_names_reweight_one_date_and_never_rewrite(tier):
    rows = samples(25, tier)
    groups = model._groups(rows, tier)
    original = [dict(r, source="book", tier=tier, promotion_eligible=False) for r in rows[:6:3]]
    updated = [*original, dict(original[0], symbol="LATE", available_day=rows[-7]["day"]),
               dict(original[0], available_day=rows[-7]["day"], outcome="target")]
    prior = model._auxiliary(updated, tier)
    assert [len(g) for value in prior.values() for g in value] == [2,1]
    assert model._series(groups,tier,"long",prior)[-1] == 1
    compare = quality.ablation(rows, updated, tier, "")
    assert compare["long"]["pooled"]["rows"] == 3
    assert compare["long"]["other"]["rows"] == 0
    future = [dict(r, available_day="2099-01-01") for r in original]
    assert quality.ablation(rows, future,tier,"")["short"]["pooled"]["rows"] == 0
    combined = model._History()
    combined.update([original[0],dict(original[0],tier="fallback"),original[1]],tier)
    assert combined.columns["remaining"].mass == pytest.approx(1.)
    assert combined.columns["remaining"].largest == pytest.approx(.5)


def test_late_manifests_drain_after_seal_and_future_is_skipped(tmp_path, monkeypatch):
    data = tmp_path / "supplemental"
    data.mkdir()
    for d in FIRST:
        (data/(d+".json")).write_text(json.dumps(dict(available_day=d)))
    calls = []
    def recover(data, day, tier, deadline):
        calls.append(day)
        return dict(status="audited", rows=[dict(day=day)])
    monkeypatch.setattr(adaptive_coverage, "recover", recover)
    def poll():
        c = Counter()
        values = list(fits._late(tmp_path, SECOND[0], "main", tmp_path/"locks", float("inf"), set(FIRST), c))
        return len(values), c
    assert poll()[0] == 10
    assert poll()[0] == 20
    assert poll()[1]["checked"] == 0
    assert calls == FIRST
    path = data / (FIRST[0]+".json")
    path.write_text(json.dumps(dict(available_day="2099-01-01", new=True)))
    assert poll()[1]["future"] == 1 and calls == FIRST


@pytest.mark.parametrize("key", ["issuer_id","event_id"])
def test_correlated_issuer_or_shared_catalyst_cannot_carry_a_fit(key):
    rows = samples(40)
    assert model.fit(rows, "main")
    for row in rows:
        if row["outcome"] == "target":
            row[key] = "shared"
    assert not model.fit(rows, "main")
    assert "cluster_concentration" in model.diagnostics(rows, "main")["sides"]["short"]["reasons"]


def test_multiple_protocols_spend_and_do_not_retest_held_days(tmp_path):
    a = quality.version(tmp_path, "main", "a","x", publish=True)
    assert a == quality.version(tmp_path, "main", "a","x")
    assert a["attempt"] == 1
    day = samples(35)[-1]["day"]
    _seal(tmp_path/"adaptive"/a["key"]/(day+".json"), dict(tier="main",day=day))
    b = quality.version(tmp_path, "main", "a","y", publish=True)
    assert b["after"] == day and b["threshold"] == 1600
    assert quality.version(tmp_path, "fallback", "a", "x", publish=True)["attempt"] == 1
    report = model.diagnostics(samples(40), "main", after=day, threshold=b["threshold"])
    assert report["sides"]["long"]["held_days"] == 5
    assert report["sides"]["short"]["excluded_old_tests"] == 25
    assert not model.fit(samples(40), "main", after=day, threshold=b["threshold"])
    with pytest.raises(ValueError):
        quality.version(tmp_path, "main", "a","x", publish=True)
    (tmp_path/"adaptive"/"versions"/"main"/"0000001.json").unlink()
    with pytest.raises(ValueError):
        quality.version(tmp_path, "main", "a","y")


def test_joint_must_match_real_order_time_side_and_outcome(tmp_path):
    tier = "main"
    trained = model.fit(samples(20),tier)
    plan = audit._plan(tmp_path,tier, at(FIRST[-1]), trained, None, samples(20)[-1]["day"])
    rows = [dict(r, time=at(plan["day"]).isoformat(), day=plan["day"]) for r in samples(1)]
    slate = [dict(rows[i], group="joint", rank=n) for n,i in enumerate([0,5,1],1)]
    joint = quality.joint(dict(rows=slate),rows)
    assert [r["symbol"] for r in joint] == [r["symbol"] for r in slate]
    d = dict(day=plan["day"], rows=rows, joint=joint, comparison=digest(plan))
    scores = audit._compare(tmp_path,tier,[d])["joint"]
    assert scores["challenger"]["configured_target_delta"] == 1
    assert scores["calibration"]["sides"]["short"]["names"] == 1
    assert scores["challenger"]["short"] == 1
    assert not quality.joint(dict(rows=slate), rows[:3])
    assert not quality.joint(dict(rows=[dict(r, time="another") for r in slate]), rows)
    assert not quality.joint(dict(rows=[dict(r, outcome="stop") for r in slate]), rows)
    with pytest.raises(ValueError):
        audit._compare(tmp_path,tier,[dict(d,comparison="unbound")])


@pytest.mark.parametrize("tier",model.TARGET)
@pytest.mark.parametrize("arm",range(1,7))
def test_incumbent_features_do_not_include_duplicate_ids_or_labels(tier,arm):
    from test_ranking_runtime import config
    from test_finalists import slate
    plan = dict(challenger=None, frozen=None, ranking=arm, text=getattr(config(tier,arm),tier+"_rank_model"))
    rows = slate(FIRST[0])
    before = audit._choices(rows, plan, tier)
    assert before["configured"] == 1
    assert audit._choices([dict(r,outcome="stop",net_return=-.9) for r in rows], plan,tier) == before


def test_guard_uses_nonoverlapping_recovery_and_prefix(tmp_path):
    losses = [(d,-1,-.12) for d in FIRST[:10]]
    wins = [(d,1,.12) for d in FIRST[10:]]
    assert audit._recovery(losses+wins[:-1])["hold"]
    assert not audit._recovery(losses+wins)["hold"]
    assert audit._recovery(losses+wins)["recovered"] == FIRST[-1]
    payload, report = _study(tmp_path, "main", FIRST+SECOND)
    key = THIRD[0]
    expected = fits.freeze(tmp_path, "main", key)
    assert expected
    report["watchdog"]["decision"] = "hold"
    (tmp_path/"shadow"/"summary.json").write_text(json.dumps(payload))
    assert fits.freeze(tmp_path, "main", key) == expected
    assert not fits.bound(tmp_path,expected,"main",key,8)


def test_power_and_contrast_math_uses_attempt_receipts(tmp_path):
    result = validation_health.detection(tmp_path, {})
    assert result["minimum_unopposed_gains"] == 10
    assert ranking_evidence.reserve(tmp_path,"first") == 1
    assert validation_health.detection(tmp_path, {})["minimum_unopposed_gains"] == 15
    current = validation_health.detection(tmp_path, dict(ranking_attempt=1, candidate=dict(version="first")))
    assert current["reserved"] and current["attempt"] == 1
    assert validation_health.detection(tmp_path, dict(ranking_attempt=2))["status"] == "unverified_trials"
    for n in range(14):
        held = [dict(x=1., tested=True, contrast=True)]*n
        check = quality.difficulty(held, model.THRESHOLD, 10+n)
        k = check["ideal_additional_contrasts"]
        assert model._test([1.]*(k+n))["passed"]
        assert not k or not model._test([1.]*(k+n-1))["passed"]


def test_readiness_is_not_entry_quote_count():
    days = [dict(day=d, fingerprint=d, band_entry_steps=1, seeded_start=True, band_decisions=1) for d in FIRST[:2]]
    assert validation_health.readiness(days)["status"] == "not_replayed"
    report = validation_health.readiness(days, dict(replay_checks={FIRST[0]:dict(
        matched=0,checked=1,entries=1,review_seed_gaps=1)}), blockers=["review_seed_gaps"])
    assert report["status"] == "blocked" and report["entry_quote_days"] == 2 and report["checked_days"] == 1
    assert "decision_reproduction" in report["days"][FIRST[0]]["issues"]
    assert report["days"][FIRST[1]]["checks"] is None


def test_supervisor_checks_coverage_lag_and_held_status(tmp_path):
    now = at(FIRST[-1])
    common = dict(status="collecting", promotion_eligible=False, watchdog=dict(decision="hold"))
    doc = dict(status="measured",generated_at=now.isoformat(),
               signal_learning={t:dict(coverage=dict(sealed_sessions=1)) for t in model.TARGET},
               adaptive_learning=dict(status="collecting", promotion_eligible=False,
                   tiers=dict(main=dict(common,manifest=[]),fallback=dict(common,manifest=["one"]))))
    path = tmp_path/"research"/"shadow"/"summary.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(doc))
    findings, _ = supervisor.reports(tmp_path, now)
    assert {"learning_unverified","learning_guard"} <= {f["code"] for f in findings}


def test_off_host_restore_independent_from_ledger_and_rejects_changed_partitions(tmp_path):
    from test_history_recovery import seed
    from god_help_tradebot.history_partitions import database
    backup = runpy.run_path(str(Path(__file__).resolve().parents[1]/"scripts"/"paper-backup.py"))
    webull = tmp_path/"research"/"webull"
    webull.mkdir(parents=True)
    seed(webull)
    name = tmp_path/"data"/"learning"/"health"/"2026-12-02.jsonl"
    name.parent.mkdir(parents=True)
    name.write_text("{}\n")
    (name.parent/"other.jsonl").write_text("unrelated")
    target = tmp_path/"test.zip"
    backup["export_observations"](tmp_path, target)
    assert backup["restore_observations"](target) == 2
    with database(webull,write=True) as db, db:
        db.execute("UPDATE inputs SET checksum='bad'")
    backup["export_observations"](tmp_path,target)
    with pytest.raises(ValueError):
        backup["restore_observations"](target)
