"""End-to-end immutable journals and data integrity for the daily ranking challenger."""
from dataclasses import replace
from datetime import datetime, timedelta
import json

import pytest
from test_signal_fit import _data, _publish, FIRST, SECOND, THIRD, at
from test_ranking_runtime import config, opening, fallbacks
from test_fallback import at as clock
from test_adaptive_model import samples
from god_help_tradebot import (adaptive_fit as fit, adaptive_model as model, adaptive_runtime as runtime,
                               learning_audit as audit, ranking_evidence as evidence, ranking_policy)


def _study(root, tier, dates):
    roster = _data(root, tier, dates)
    _publish(root, tier, roster, dates[-1])
    path = root / "shadow" / "summary.json"
    s = json.loads(path.read_text())
    s["main_research"] = {}
    for _ in range(5):
        results = s["adaptive_learning"] = audit.refresh(root, root/"data", s, at(dates[-1]), {}, float("inf"))
        result = results["tiers"][tier]
        if result["status"] != "processing":
            break
    if result["status"] == "invalid":
        audit._study(root, root/"data", s, tier, at(dates[-1]), [], float("inf"), None)
    assert result["status"] == "collecting"
    assert result["watchdog"]["decision"] == "clear"
    path.write_text(json.dumps(s))
    return s, result


@pytest.mark.parametrize("tier", model.TARGET)
def test_prior_frozen_fit_and_unique_receipts(tmp_path, tier):
    s, study = _study(tmp_path, tier, FIRST + SECOND)
    assert study["first_possible_cutoff"] == FIRST[-1]
    assert study["complete_rows"] == 240
    assert study["candidate_for_replay"], study["diagnostics"]["sides"]["long"]["reasons"]
    report = audit.summary(s, {"eligible_days": 3})
    assert report["execution_days"] == 3 and not report["promotion_eligible"]
    assert report["tiers"][tier]["sides"]["short"]["days"] == 40
    assert not fit.freeze(tmp_path, tier, SECOND[-1])
    before = THIRD[0]
    text = fit.freeze(tmp_path, tier, before)
    assert fit.valid_model(text, tier)
    assert fit.bound(tmp_path, text, tier, before, 8)
    assert not fit.bound(tmp_path, text, tier, SECOND[-1], 8)
    assert not fit.valid_model(text, tier, 7)
    baseline = {k: getattr(config(tier, 0), k) for k in ranking_policy.KEYS}
    candidate = next(p for t, a, p in ranking_policy.variants(tmp_path, baseline, before)
                     if t == tier and a == "I")
    assert ranking_policy.valid(candidate)
    assert ranking_policy.bound(tmp_path, baseline, candidate, before, offline=True)
    again = audit.refresh(tmp_path, tmp_path/"data", s, at(SECOND[-1]), {}, float("inf"))
    assert study["manifest"] == again["tiers"][tier]["manifest"]
    folder = fit._folder(tmp_path, study["plan"], study["methods"], tier)
    path = folder / (FIRST[1]+".json")
    raw = json.loads(path.read_text())
    raw["content"]["rows"][0]["outcome"] = "forged"
    path.write_text(json.dumps(raw))
    assert not fit.freeze(tmp_path, tier, before)
    after = audit.refresh(tmp_path, tmp_path/"data", s, at(SECOND[-1]), {}, float("inf"))
    assert after["tiers"][tier]["status"] == "invalid"


@pytest.mark.parametrize("tier", model.TARGET)
def test_incomplete_calendar_and_revised_nomination(tmp_path, tier):
    s, study = _study(tmp_path, tier, FIRST[:1])
    assert len(study["manifest"]) == 1 and not study["candidate_for_replay"]
    assert study["diagnostics"]["sides"]["long"]["days"] == 1
    assert not fit.freeze(tmp_path, tier, FIRST[1])
    s["signal_learning"][tier]["status"] = "source_changed"
    after = audit.refresh(tmp_path, tmp_path/"data", s, at(FIRST[0]), {}, float("inf"))
    assert after["tiers"][tier]["status"] == "invalid"


@pytest.mark.parametrize("tier", model.TARGET)
@pytest.mark.parametrize("side", model.SIDES)
def test_only_previously_approved_paper_ranking_can_prefer_finalist(tier, side):
    rows = samples(20, tier)
    journal = [(day, "d"*64) for day in sorted({r["day"] for r in rows})]
    text = fit._encode(tier, model.fit(rows, tier), "a"*64, "b"*64, journal)
    active = replace(config(tier, 0), **{tier+"_ranking": 8, tier+"_rank_model": text})
    when = clock(-3 if tier == "main" else 40)
    assert runtime._ready(active, tier, when)
    assert not runtime._ready(active, tier, datetime.fromisoformat(journal[-1][0]).replace(tzinfo=when.tzinfo))
    if tier == "main":
        ranked = opening(side)
        work = list(ranked)
        winner = runtime.main_choice(work, ranked, lambda _: 0, active, when)
        assert winner == work[2]
        assert not runtime.main_choice(work, ranked, lambda k: k[0], active, when)
        pick = ranked[winner]
    else:
        viable = [(3-i, p) for i, p in enumerate(fallbacks(side))]
        assert runtime.fallback_choice(viable, active, when) == viable[2]
        assert not runtime.fallback_choice(viable[:2], active, when)
        pick = viable[2][1]
    row = runtime.describe(active, tier, pick, side, when, preferred=True)
    assert row["ranking"] == "I" and row["explanation"] and row["symbol"] == "CC"
    report = audit.execution_review([dict(row, realized_target=True, net_positive=True)])
    assert report["tiers"][tier][side]["targets"] == 1 and not report["promotion_eligible"]


def test_budget_is_sealed_once_per_experiment(tmp_path):
    assert evidence.reserve(tmp_path, "one") == evidence.reserve(tmp_path, "one") == 1
    assert evidence.reserve(tmp_path, "two") == 2
    assert evidence.reserve(tmp_path, "one") == 1
    assert sum(evidence.threshold(i) for i in range(1,1000)) < .05
    receipt = dict(attempt=2, threshold=evidence.threshold(2))
    approval = dict(version="two", evidence=dict(ranking_evidence=receipt))
    assert evidence.authorized(tmp_path, approval)
    receipt["threshold"] = evidence.threshold(1)
    assert not evidence.authorized(tmp_path, approval)
    (tmp_path / "ranking-trials" / "0000001.json").unlink()
    with pytest.raises(ValueError):
        evidence.reserve(tmp_path, "three")


def test_auxiliary_receipts_remain_training_only():
    row = dict(samples(1)[0], source="learning", promotion_eligible=False, tier="main")
    tomorrow = (datetime.fromisoformat(row["day"])+timedelta(days=1)).date().isoformat()
    extra = list(fit._aux([row, row], set(), row["day"], tomorrow))
    assert len(extra) == 1 and extra[0]["auxiliary"]
    day = dict(day=row["day"], auxiliary=extra, rows=[])
    assert fit.sample([day]) == ([], [])
    assert fit.sample([day, dict(day=tomorrow, rows=[], auxiliary=[])]) == ([], extra)
    assert fit.sample([day, dict(day=tomorrow, rows=[row], auxiliary=[])]) == ([row], [])


def test_common_training_suffix_can_only_move_once_based_on_coverage():
    dates = FIRST+SECOND
    plan = dict(ok=True, training=dates, folds=[THIRD[:5]], holdout=THIRD[5:],
                trades={"training":40}, required={"training":20})
    learning = dict(tiers=dict(main=dict(first_possible_cutoff=FIRST[-1]),
                               fallback=dict(first_possible_cutoff=SECOND[1])))
    counts = [(day, 1) for day in dates]
    result = audit.training_window(plan, counts, set(dates), 5, learning)
    assert result["training"] == SECOND and result["trades"]["training"] == 20
    assert result["folds"] == plan["folds"] and result["holdout"] == plan["holdout"]
    assert audit.training_window(plan, counts, set(FIRST), 5, learning) == plan
    assert audit.training_window(plan, counts[:-1]+[(dates[-1],0)], set(dates), 5, learning) == plan


def test_forecast_is_sealed_before_session_and_degradation_blocks_candidate(tmp_path):
    tier = "main"
    rows = samples(20)
    table = model.fit(rows, tier)
    now = at(FIRST[-1])
    plan = audit._plan(tmp_path, tier, now, table, None, rows[-1]["day"])
    assert audit._plan(tmp_path, tier, now, None, None, None) == plan
    comparison = audit._compare(tmp_path, tier, [dict(day=plan["day"], rows=rows[:6])])
    assert comparison["long"]["challenger"]["targets"] == 1
    dates = [dict(day=r["day"],rows=[r]) for r in rows]
    diag = model.diagnostics(rows, tier)
    assert audit._watch(dates, diag, comparison, table)["decision"] == "clear"
    comparison["short"]["challenger"].update(changed=10,paired_net_delta=-2, paired_target_delta=-2)
    assert "short_paired_regression" in audit._watch(dates, diag, comparison, table)["problems"]


def test_prior_only_opportunity_and_bottleneck_forecasts():
    rows = samples(12)
    days = [dict(day=d, rows=[dict(r, opportunity=.7) for r in rows if r["day"] == d])
            for d in sorted({r["day"] for r in rows})]
    result = audit._runner_forecast(days)
    assert result["long"]["scored"] == 2
    for r in days[-1]["rows"]:
        r["outcome"] = "stop"
    changed = audit._runner_forecast(days)
    assert changed["long"]["latest"]["estimate"] == result["long"]["latest"]["estimate"]
    assert not changed["short"]["latest"]["any_target"]
    coverage = dict(sealed_sessions=12, long=dict(measured=6), short=dict(measured=0,incomplete=5))
    plan = audit._schedule(dict(signal_learning=dict(main=dict(coverage=coverage))))
    assert plan[0]["next_task"] == "recover_missing" and plan[0]["at_current_pace_sessions"] is None
    assert plan[-1]["at_current_pace_sessions"] == 28
