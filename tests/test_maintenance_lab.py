"""The self-checker must catch real regressions without touching paper state."""
from datetime import datetime, timedelta, timezone
import json

import pytest

from god_help_tradebot import maintenance_lab as lab
from god_help_tradebot import maintenance_sim as sim
from god_help_tradebot import supervisor
from god_help_tradebot.schedule import EASTERN

NOW = datetime(2026, 12, 18, 18, 15, tzinfo=EASTERN)
DAY = timedelta(days=1)


def event(day, code="research_failed", outcome="recovered", **extra):
    return dict(at=(NOW + DAY * day).isoformat(), code=code, outcome=outcome,
                action=lab.TEMPLATES.get(code), verified=outcome == "recovered", id=f"{day+10000:032x}", **extra)


def activate(root, code="research_failed"):
    days = [event(d, code) for d in range(-2, 3)]
    report = lab.run(root, NOW, days, apply=True)
    assert not report["rules"]
    assert report["changes"] == [dict(code=code, change="shadow")]
    later = lab.run(root, NOW + 2*DAY, days, apply=True)
    assert later["changes"] == [dict(code=code, change="activate")]
    return later


@pytest.mark.parametrize("case", sim.RECIPES)
def test_probe_families_exercise_both_sides_and_tiers(case):
    for seed in range(16):
        assert sim.passes(case, seed)


def test_real_weekend_bank_and_standalone_dry_run_never_write(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    report = lab.run(tmp_path, NOW + DAY, [])
    assert report["status"] == "passed" and not report["issues"]
    assert report["metrics"]["tested"] == 512 * len(sim.RECIPES)
    assert report["metrics"]["failed"] == 0
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("code", lab.TEMPLATES)
def test_apply_distinct_days_then_immediate_persistent_rollback(tmp_path, code):
    report = activate(tmp_path, code)
    action = lab.TEMPLATES[code]
    assert report["rules"] == {code: action}
    assert lab.active_rules(tmp_path, NOW + 2*DAY) == {code: action}
    assert lab.active_rules(tmp_path, NOW + 5*DAY) == {}
    assert lab.active_rules(tmp_path, NOW) == {}
    assert not lab.record_outcome(tmp_path, event(3, code, "requested"))
    assert not lab.record_outcome(tmp_path, event(-1, code, "persistent"))
    when = event(3, code, "persistent")
    assert lab.record_outcome(tmp_path, when)
    assert not lab.record_outcome(tmp_path, when)
    assert not lab.active_rules(tmp_path, NOW + 3*DAY)
    records = [when] + [event(i, code) for i in range(-2, 4)]
    # Neither old successes nor the failure day's recovery can reactivate it.
    result = lab.run(tmp_path, NOW + 4*DAY, records, apply=True)
    assert not result["proposals"] and not result["rules"]
    assert len(list((tmp_path/"maintenance_lab"/"history").glob("*.json"))) == 4


def test_no_false_training_evidence_no_duplicate_dates_and_no_lookahead(tmp_path):
    sample = event(-1)
    incidents = [
        *([sample] * 200), dict(sample, at=datetime.fromisoformat(sample["at"]).astimezone(timezone.utc).isoformat()),
        event(0), event(1), event(2), event(-70), event(-3, outcome="detected"), event(-4, outcome="requested"),
        dict(event(-5), action=None), dict(event(-6), action="retry_shadow"), dict(event(-7), action="order"),
        dict(sample, at="invalid"), dict(sample, at="2026-12-11T14:00:00"), None,
        {}, dict(sample, code=["unhashable"]), dict(sample, code="unknown"),
    ]
    result = lab.run(tmp_path, NOW, incidents, apply=True)
    assert result["status"] == "passed" and not result["proposals"]
    # Even 20 days of past evidence cannot spend the two future days.
    incidents.extend(event(d) for d in range(-20, 1))
    trial = lab.run(tmp_path, NOW, incidents, apply=True)
    assert trial["proposals"]["research_failed"]["forward"] == []
    assert not lab.run(tmp_path, NOW, incidents, apply=True)["rules"]
    after_one = lab.run(tmp_path, NOW + DAY, incidents, apply=True)
    assert not after_one["rules"]
    assert after_one["proposals"]["research_failed"]["forward"] == ["2026-12-19"]
    assert lab.run(tmp_path, NOW + 2*DAY, incidents, apply=True)["rules"]


def test_rule_retires_after_sustained_inactivity(tmp_path):
    activate(tmp_path)
    report = lab.run(tmp_path, NOW + 33*DAY, [], apply=True)
    assert report["changes"] == [{"code": "research_failed", "change": "expired"}]
    assert not lab.active_rules(tmp_path, NOW + 33*DAY)


@pytest.mark.parametrize("month,day", [(3, 6), (10, 30)])
def test_expiry_uses_elapsed_time_across_daylight_saving_changes(tmp_path, month, day):
    change = datetime(2026, month, day, 18, 15, tzinfo=EASTERN)
    evidence = [dict(event(i), at=(change+i*DAY).isoformat()) for i in range(-4, 1)]
    lab.run(tmp_path, change-2*DAY, evidence, apply=True)
    trial = lab.run(tmp_path, change, evidence, apply=True)
    assert trial["status"] == "passed" and trial["rules"]
    assert lab.active_rules(tmp_path, change.astimezone(timezone.utc)+2*DAY)
    assert not lab.active_rules(tmp_path, change.astimezone(timezone.utc)+2*DAY+timedelta(seconds=1))


@pytest.mark.parametrize("seconds,should_block", [(59, False), (60, True), (299, True), (300, False)])
def test_shadow_rejects_unnecessary_earlier_retry(tmp_path, seconds, should_block):
    rows = [event(i) for i in range(-3, 3)]
    lab.run(tmp_path, NOW, rows, apply=True)
    rows += [dict(event(1, outcome="detected"), action=None),
             dict(event(1), at=(NOW+DAY+timedelta(seconds=seconds)).isoformat(), action=None)]
    report = lab.run(tmp_path, NOW + 2*DAY, rows, apply=True)
    assert bool(report["rules"]) != should_block
    if should_block:
        assert report["changes"] == [{"code": "research_failed", "change": "rollback"}]


def test_during_probation_failure_consumes_prior_windows(tmp_path):
    before = [event(i) for i in range(-4, 0)]
    lab.run(tmp_path, NOW, before, apply=True)
    after = before + [event(1, outcome="persistent"), event(2), event(3)]
    result = lab.run(tmp_path, NOW + 3*DAY, after[::-1], apply=True)
    assert result["changes"] == [{"code": "research_failed", "change": "rollback"}]
    assert not result["proposals"]


def test_mutated_checker_disables_hints_and_preserves_reproducer(tmp_path, monkeypatch):
    activate(tmp_path)
    original = supervisor.pulse_issues

    def blind(pulse, now):
        return [i for i in original(pulse, now) if i["code"] != "bot_stale"]

    monkeypatch.setattr(supervisor, "pulse_issues", blind)
    failed = lab.run(tmp_path, NOW + 3*DAY, [], apply=True)
    assert failed["issues"][0]["severity"] == "critical"
    assert set(failed["metrics"]["failures"]) == {"bot_stale", "future_pulse"}
    assert failed["metrics"]["missed_faults"] == 2*lab.DAILY_PER_CASE
    assert failed["metrics"]["generated_cases"] == 2*lab.MAX_SAVED_PER_CASE
    assert not lab.active_rules(tmp_path, NOW + 3*DAY)
    seed = failed["metrics"]["examples"]["bot_stale"]
    passed = sim.passes
    monkeypatch.setattr(supervisor, "pulse_issues", original)
    # A defect seen only for an old seed must still be detected on a new day.
    monkeypatch.setattr(sim, "passes", lambda case, n: False if n == seed else passed(case, n))
    replay = lab.run(tmp_path, NOW + 4*DAY, [], apply=True)
    assert replay["metrics"]["failures"] == {"bot_stale": 1}
    assert replay["metrics"]["missed_faults"] == 0
    monkeypatch.setattr(sim, "passes", passed)
    fixed = lab.run(tmp_path, NOW + 5*DAY, [], apply=True)
    assert fixed["status"] == "passed" and not fixed["rules"]
    assert fixed["metrics"]["regression_probes"] == 2*lab.MAX_SAVED_PER_CASE


def test_detector_always_alarm_fails_clean_controls_and_failure_throws(tmp_path, monkeypatch):
    original = sim.passes

    def faulty(case, seed):
        if case == "valid_protection":
            return False
        if case == "over_cover":
            raise RuntimeError("sensitive account")
        return original(case, seed)

    monkeypatch.setattr(sim, "passes", faulty)
    failed = lab.run(tmp_path, NOW, [], apply=True)
    assert failed["status"] == "failed"
    assert failed["metrics"]["missed_faults"] == lab.DAILY_PER_CASE
    assert failed["metrics"]["failed_controls"] == lab.DAILY_PER_CASE
    assert "sensitive account" not in json.dumps(failed)


def test_diagnostic_case_is_synthetic_redacted_and_bounded(tmp_path):
    events = [event(-i, "stop_coverage", "detected", detail="never persist me") for i in range(18)]
    report = lab.run(tmp_path, NOW, events, apply=True)
    assert report["metrics"]["saved_cases"] == lab.MAX_SAVED_PER_CASE
    assert report["metrics"]["regression_probes"] == lab.MAX_SAVED_PER_CASE
    for file in tmp_path.rglob("*.json"):
        assert "never persist me" not in file.read_text()
    assert not report["rules"]


def test_template_mismatch_stops_automation(tmp_path, monkeypatch):
    activate(tmp_path)
    monkeypatch.setattr(supervisor, "ACTION", dict(supervisor.ACTION, lab_stale="submit"))
    failed = lab.run(tmp_path, NOW + 3*DAY, [], apply=True)
    assert failed["status"] == "failed" and failed["issues"]
    assert not lab.active_rules(tmp_path, NOW + 3*DAY)


@pytest.mark.parametrize("damage", ["mismatch", "early", "invalid", "replay", "unknown", "action", "deleted"])
def test_damaged_control_files_never_grant_authority(tmp_path, damage):
    activate(tmp_path)
    file = tmp_path/"maintenance_lab"/"state.json"
    payload = json.loads(file.read_text())
    state = payload["state"]
    candidate = state["programs"]["research_failed"]
    if damage == "invalid":
        file.write_text("{")
    elif damage == "deleted":
        file.unlink()
    else:
        if damage == "action":
            candidate["action"] = "submit"
        if damage == "early":
            candidate["forward"][0] = candidate["training"][-1]
        if damage == "replay":
            candidate["forward"][1] = candidate["forward"][0]
        if damage == "unknown":
            state["regressions"] = [["submit", 12]]
        payload["digest"] = "invalid" if damage == "mismatch" else lab._digest(state)
        file.write_text(json.dumps(payload))
    assert lab.active_rules(tmp_path, NOW + 3*DAY) == {}
    failed = lab.run(tmp_path, NOW + 3*DAY, [], apply=True)
    assert not failed["applied"] and failed["status"] == "failed"
    assert failed["issues"][0]["code"] == "maintenance_state"


def test_bad_clock_and_io_errors_fail_closed(tmp_path, monkeypatch):
    with pytest.raises(ValueError):
        lab.run(tmp_path, NOW.replace(tzinfo=None), [])
    assert not lab.active_rules(tmp_path, NOW.replace(tzinfo=None))
    lab.run(tmp_path, NOW, [], apply=True)
    assert lab.run(tmp_path, NOW - DAY, [], apply=True)["status"] == "failed"
    before = (tmp_path/"maintenance_lab"/"state.json").read_bytes()

    def unavailable(*a, **kw):
        raise OSError("bad disk")

    monkeypatch.setattr(lab, "_atomic", unavailable)
    assert lab.run(tmp_path, NOW + DAY, [], apply=True)["status"] == "failed"
    assert (tmp_path/"maintenance_lab"/"state.json").read_bytes() == before


def test_real_supervisor_honors_calibrated_hint_and_reverts_after_persistent_failure(tmp_path):
    from types import SimpleNamespace
    from god_help_tradebot.paper_health import apply_request

    now = NOW + 2*DAY
    code = "research_failed"
    state = dict(open={code: (now-timedelta(seconds=61)).isoformat()})
    supervisor.repair(tmp_path, now, {code}, state, {}, {})
    assert not (tmp_path/"request.json").exists()
    activate(tmp_path)
    supervisor.repair(tmp_path, now, {code}, state, {}, {"active": {"TEST": {}}})
    assert not (tmp_path/"request.json").exists()
    supervisor.repair(tmp_path, now, {code}, state, {}, {})
    request = json.loads((tmp_path/"request.json").read_text())
    timer = SimpleNamespace(process=None, next_launch=100)
    assert apply_request(request, now, timer, None) and timer.next_launch == 0
    supervisor.repair(tmp_path, now+timedelta(minutes=16), {code}, state, {"accepted": request["at"]}, {})
    assert not lab.active_rules(tmp_path, now+timedelta(minutes=16))
    events = supervisor.history(tmp_path, now+timedelta(minutes=16))
    assert [r["outcome"] for r in events] == ["requested", "persistent", "rule_reverted"]
    assert not state["pending"] and state["requests"] == 1
