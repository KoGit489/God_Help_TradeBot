"""Recovery must be attributable, durable and independently verifiable."""
from datetime import datetime, timedelta
import os
import subprocess
from types import SimpleNamespace as NS

import pytest

from god_help_tradebot import maintenance_lab as lab, maintenance_tracking as tracking
from god_help_tradebot import repair_evidence as proof, supervisor as sup
from god_help_tradebot.maintenance_io import maybe, save
from god_help_tradebot.paper_health import PaperPulse, pending_request
from god_help_tradebot.research import ResearchWorker
from god_help_tradebot.schedule import EASTERN
from god_help_tradebot.shadow_worker import ShadowWorker
from test_supervisor import CFG, REV, NOW, pulse, setup

MIN = timedelta(minutes=1)
KEY = "f" * 32


def request(base):
    root, checks = setup(base)
    path = base / "research/report.json"
    original = maybe(path)
    path.unlink()
    for i in range(6):
        when = NOW + i * MIN
        save(root / "pulse.json", pulse(when))
        sup.tick(base, when, checks, REV)
    return root, checks, original, maybe(root / "request.json")


@pytest.mark.parametrize("fault", ["changed", "lost_ack", "fresh_timestamp_only", "wrong_instance",
                                   "exit_error", "died_after_launch", "stale_report", "critical"])
def test_nothing_short_of_verified_recovery_counts(tmp_path, fault):
    root, checks, original, req = request(tmp_path)
    initial = req["incident"]
    for i in (6, 7, 8, 22):
        when = NOW + i * MIN
        frame = pulse(when)
        if fault != "lost_ack":
            frame.update(accepted=req["at"])
        if fault == "wrong_instance":
            frame["instance"] = KEY
        if i == 6:
            original["status"] = "failed" if fault == "changed" else "blocked_data"
            if fault != "stale_report":
                original["work"]["checked_at"] = when.isoformat()
            save(tmp_path / "research/report.json", original)
            if fault == "critical":
                frame["contract"] = ["daily_attempt"]
        if fault in ("exit_error", "fresh_timestamp_only"):
            frame["worker"] = dict(id=req["id"], accepted=req["at"], pid=37, exit=int(fault == "exit_error"))
        save(root / "pulse.json", frame)
        sup.tick(tmp_path, when, checks, REV)
    log = sup.history(root, when)
    assert not any(event.get("verified") for event in log)
    assert not maybe(root / "state.json")["pending"]
    if fault == "changed":
        assert all(r["incident"] == initial for r in log)
        assert any(r["outcome"] == "changed" for r in log)
        assert not any(r["outcome"] == "recovered" for r in log)


@pytest.mark.parametrize("damage", ["none", "wrong_release", "previous_process", "untracked", "critical",
                                    "expired", "already_cleared", "falsified", "cancelled"])
def test_reserved_request_is_one_shot_and_process_bound(tmp_path, damage):
    root, _, _, req = request(tmp_path)
    status = maybe(root / "status.json")
    now = NOW + 6 * MIN
    if damage == "wrong_release":
        status.update(release="b" * 38)
    if damage == "previous_process":
        status.update(instance=KEY)
    if damage == "untracked":
        save(root / "state.json", {})
    if damage == "critical":
        status.update(critical=["bot_stale"])
    if damage == "expired":
        now += 3 * MIN
    if damage == "already_cleared":
        status.update(alerts=[])
    if damage == "falsified":
        save(root / "request.json", dict(req, action="retry_shadow"))
    if damage == "cancelled":
        save(root / "state.json", dict(maybe(root / "state.json"), pending={}))
    allowed = pending_request(root, status, req["instance"], REV, now)
    assert bool(allowed) == (damage == "none")
    if allowed:
        writer = PaperPulse(root)
        worker = NS(process=None, next_launch=45)
        try:
            writer.request = allowed
            assert writer._advance(now, 20, worker, None)
            assert worker.next_launch == 0
            assert not writer._advance(now, 21, worker, None)
            worker.process = NS(pid=23, returncode=None)
            writer._track_worker()
            assert "exit" not in writer.receipt
            worker.process.returncode = 0
            worker.process = None
            writer._track_worker()
            assert writer.receipt["pid"] == 23 and writer.receipt["exit"] == 0
        finally:
            writer.close()


@pytest.mark.parametrize("mode", ["hourly", "shadow"])
@pytest.mark.parametrize("ahead", [False, True])
def test_only_a_distinct_early_launch_receives_the_ticket(tmp_path, monkeypatch, mode, ahead):
    imports = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: imports.append(kw["env"]) or NS(pid=123))
    monkeypatch.setenv("TRADEBOT_REPAIR_ID", "untrusted")
    monkeypatch.setenv("WEBULL_API_SECRET", "never")
    r = tmp_path / "research"
    data = tmp_path / "data"
    if mode == "hourly":
        worker = ResearchWorker(r, data)
        arg = CFG
    else:
        worker = ShadowWorker(r, data)
        arg = NOW.replace(day=21, hour=11)
        tape = data / "shadow" / f"{arg.date()}.jsonl"
        tape.parent.mkdir(parents=True)
        tape.touch()
    worker._maintenance_ticket = (KEY, float("inf") if ahead else 0)
    worker.tick(arg)
    assert len(imports) == 1
    assert "WEBULL_API_SECRET" not in imports[0]
    assert imports[0].get(proof.TOKEN) == (KEY if ahead else None)
    assert proof.worker_environment(worker, 0) == {}


@pytest.mark.parametrize("mode", ["retry_shadow", "retry_research"])
def test_real_receipt_attests_completion_and_requires_sustained_health(tmp_path, monkeypatch, mode):
    monkeypatch.setenv(proof.TOKEN, KEY)
    root = tmp_path / "maintenance"
    start = datetime.now(EASTERN) - MIN
    stamp = (start + timedelta(seconds=30)).isoformat()
    if mode == "retry_research":
        outputs = [dict(work=dict(checked_at=stamp), status="blocked_data"),
                   dict(generated_at=stamp, status="measured"), dict(generated_at=stamp, status="audited")]
        names = ("research", "lab", "parallel")
    else:
        outputs = [dict(asof=stamp, impaired=False, promotion_eligible=False, rows=[{}])]
        names = ("live",)
    proof.worker_done(tmp_path / "research", mode, *outputs)
    now = datetime.now(EASTERN)
    prior = dict(action=mode, instance=KEY, id=KEY, at=start.isoformat(), release=REV)
    worker = dict(id=KEY, accepted=start.isoformat(), pid=os.getpid(), exit=0)
    p = dict(at=now.isoformat(), instance=KEY, release=REV, worker=worker)
    reports = {k: dict(at=stamp, status=v.get("status", "ok")) for k, v in zip(names, outputs)}
    assert proof.verdict(root, prior, p, reports, now, clear=True) is None
    assert proof.verdict(root, prior, p, reports, now + MIN, clear=True) is None
    p["at"] = (now + MIN).isoformat()
    assert proof.verdict(root, prior, p, reports, now + MIN, clear=False) is False
    assert proof.verdict(root, prior, p, reports, now + MIN, clear=True) is True
    changed = {**reports, names[0]: dict(at=stamp, status="unrelated")}
    assert proof.verdict(root, prior, p, changed, now + MIN, clear=True) is False
    for item in (dict(worker, pid=1+os.getpid()), dict(worker, exit=True), dict(worker, id="1"*32)):
        assert proof.verdict(root, prior, dict(p, worker=item), reports, now + MIN, clear=True) is False


def test_kill_between_reservation_and_delivery_cannot_extend_limit(tmp_path, monkeypatch):
    code = "research_stale"
    original = sup.save
    delivered = []

    def crash(path, doc, **kwargs):
        if path.name == "request.json":
            delivered.append(doc["id"])
            raise OSError("simulated process death")
        return original(path, doc, **kwargs)

    monkeypatch.setattr(sup, "save", crash)
    state = dict(open={code: (NOW - 6 * MIN).isoformat()})
    for i in range(3):
        now = NOW + i * 32 * MIN
        with pytest.raises(OSError):
            sup.repair(tmp_path, now, {code}, state, pulse(now), {})
        state = maybe(tmp_path / "state.json")
        assert state["requests"] == i + 1 and state["pending"][code]["id"] == delivered[-1]
        assert not (tmp_path / "request.json").exists()
        sup.repair(tmp_path, now + 20*MIN, {code}, state, pulse(now + 20*MIN), {})
        assert not state["pending"]
    sup.repair(tmp_path, NOW+100*MIN, {code}, state, pulse(NOW+100*MIN), {})
    assert len(set(delivered)) == 3


def test_unreadable_reservation_or_disappearing_state_is_critical(tmp_path):
    root, checks, _, _ = request(tmp_path)
    for corrupt in ("{}", None):
        path = root / "state.json"
        if corrupt:
            path.write_text(corrupt)
        else:
            path.unlink()
        status = sup.tick(tmp_path, NOW + 6*MIN, checks, REV)
        assert status["critical"] == ["supervisor_state"]
        assert not status["promotion_checks"]


@pytest.mark.parametrize("month,day,hours", [(3, 8, 23), (11, 1, 25)])
def test_actual_remaining_elapsed_minutes_across_dst(tmp_path, month, day, hours):
    midnight = datetime(2026, month, day, tzinfo=EASTERN)
    save(tmp_path / "state.json", dict(tracking_from=int(midnight.timestamp() // 60)))
    results = tracking.coverage(tmp_path, midnight + timedelta(days=1))
    assert results["missed"] == results["expected"] == hours * 60
    assert results["observed"] == 0


def test_completely_missing_day_and_early_close_deadlines_survive_duplicate_rechecks(tmp_path):
    start = datetime(2026, 11, 26, 20, tzinfo=EASTERN)
    state = dict(counts={})
    for healthy in (True, False, True):
        tracking.sample(state, start, healthy, not healthy)
    save(tmp_path / "state.json", state)
    save(tmp_path / "days/2026-11-26.json", state["counts"])
    result = tracking.coverage(tmp_path, datetime(2026,11,28,tzinfo=EASTERN))
    assert result["observed"] == result["critical"] == 1
    assert result["fresh"] == 0 and result["missed"] == 28*60-1
    assert result["days"][-1]["missed_deadlines"] == ["scan", "open", "exit"]


def test_rollover_release_and_frozen_loop(tmp_path):
    root, checks = setup(tmp_path)
    sup.tick(tmp_path, NOW, checks, REV)
    later = NOW + 3 * MIN
    save(root / "pulse.json", dict(pulse(later), polls=pulse(NOW)["polls"]))
    assert "loop_frozen" in sup.tick(tmp_path, later, checks, REV)["critical"]
    save(root / "pulse.json", dict(pulse(later), instance=KEY))
    assert sup.tick(tmp_path, later, checks, REV)["status"] == "healthy"
    save(root / "pulse.json", dict(pulse(later), release="wrong"))
    assert "process_identity" in sup.tick(tmp_path, later, checks, REV)["critical"]


def test_natural_recovery_comparison_excludes_duplicate_and_unverified_success():
    rows = []
    for i in range(3):
        for verified, elapsed in [(True,350+i), (False,520+i)]:
            item = dict(code="lab_stale", incident=str((i,verified)), verified=verified,
                        natural=not verified, elapsed=elapsed, outcome="recovered")
            rows.extend([item, item])
    rows.append(dict(code="lab_stale", incident="missed", verified=False, action="retry_research",
                     elapsed=900, outcome="persistent"))
    report = tracking.comparisons(rows)["lab_stale"]
    assert report["verified"] == report["unaided"] == 3
    assert report["unverified"] == 1
    assert report["descriptive_difference_seconds"] == -170


def test_legacy_successes_cannot_train_new_programs(tmp_path):
    events = [dict(code="lab_stale", outcome="recovered", action="retry_research",
                   at=(NOW - timedelta(days=d)).isoformat()) for d in range(10)]
    assert not lab.run(tmp_path, NOW, events, apply=True)["proposals"]
    repeated = [dict(item, verified=True, id=KEY) for item in events]
    assert not lab.run(tmp_path, NOW, repeated, apply=True)["proposals"]
    path = tmp_path / "maintenance_lab/state.json"
    record = maybe(path)
    record["state"].update(rules="offline-maintenance-v1", regressions=[["bot_stale", 83]],
                           programs={"lab_stale": dict(action="retry_research",
                               training=["2026-12-14", "2026-12-15", "2026-12-16"],
                               proposed="2026-12-16T21:00:00-05:00",
                               forward=["2026-12-17", "2026-12-18"], last_success="2026-12-18")})
    record["digest"] = lab._digest(record["state"])
    save(path, record)
    assert not lab.active_rules(tmp_path, NOW)
    assert lab.run(tmp_path, NOW + MIN, events, apply=True)["status"] == "passed"
    assert maybe(path)["state"]["rules"] == lab.RULES
    assert maybe(path)["state"]["regressions"] == [["bot_stale", 83]]
    assert not maybe(path)["state"]["programs"]


@pytest.mark.parametrize("requests,pending", [(0, False), (2, True), (3, False)])
def test_previous_supervisor_migrates_without_replaying_old_requests(tmp_path, requests, pending):
    root, checks = setup(tmp_path)
    code = "lab_stale"
    prior = NOW - MIN
    old = dict(day=str(NOW.date()), open={}, pending={}, requests=requests,
               counts=dict(polls_observed=10, fresh_reports=9, critical_samples=0, max_cycle_ms=12))
    if requests:
        old["last_request"] = prior.isoformat()
    if pending:
        old["open"][code] = prior.isoformat()
        old["pending"][code] = dict(at=prior.isoformat(), action="retry_research", code=code, accepted=True)
        save(root / "request.json", old["pending"][code])
    save(root / "state.json", old)
    sup.record(root, dict(code=code, action="retry_research", outcome="recovered"), prior)
    report = sup.tick(tmp_path, NOW, checks, REV)
    assert report["status"] == "healthy"
    current = maybe(root / "state.json")
    assert current["requests"] == requests and not current["pending"]
    assert current["counts"]["polls_observed"] == 11
    assert not pending_request(root, report, report["instance"], REV, NOW)
    events = sup.history(root, NOW)
    assert events[0]["at"] == prior.isoformat()
    assert not any(r.get("verified") for r in events)
    if pending:
        assert events[-1]["outcome"] == "persistent"


@pytest.mark.parametrize("fault", [dict(counts={}), dict(day="x"), dict(day="2027-01-01"), dict(requests=-1),
                                   dict(last_request="invalid"), dict(open={"x":None}), dict(pending={"x":None}),
                                   dict(progress={"polls":1}), dict(incidents={"x":{}})])
def test_damaged_budget_fails_closed_and_preserves_evidence(tmp_path, fault):
    root, checks = setup(tmp_path)
    sup.tick(tmp_path, NOW, checks, REV)
    path = root / "state.json"
    flawed = {**maybe(path), **fault}
    save(path, flawed)
    assert "supervisor_state" in sup.tick(tmp_path, NOW, checks, REV)["critical"]
    assert maybe(path) == flawed
