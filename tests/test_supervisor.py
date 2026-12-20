"""The maintenance layer can delay optional jobs but has no execution authority."""
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS
import json
import time

import pytest

from god_help_tradebot import maintenance_lab, supervisor as sup
from god_help_tradebot.config import BotConfig, STRATEGY_EPOCH, regular_session_strategy
from god_help_tradebot.maintenance_io import age, fresh, maybe, save
from god_help_tradebot.paper_health import PaperPulse, apply_request, capture_account, contract_violations, snapshot
from god_help_tradebot.research import POLICY, EXECUTION_RULES, fixed_fingerprint
from god_help_tradebot.schedule import EASTERN
from god_help_tradebot.state import EquityPerformanceStore

NOW = datetime(2026, 12, 19, 21, tzinfo=EASTERN)
REV = "b"*40
CFG = regular_session_strategy(BotConfig())


def pulse(now):
    return dict(at=now.isoformat(), polls=int(now.timestamp()), instance="a"*32, release=REV,
                errors=0, backoff=False, protection_urgent=False,
                account_recovery=False, contract=[], elapsed_ms=60,
                broker=dict(positions={}, asof=now.isoformat(), orders={}, transition=False))


def setup(base, now=NOW):
    root = base / "maintenance"
    checks = base / "checks"
    paper = EquityPerformanceStore(base / "equity_performance.json", "private-test")
    paper.start_daily_reviews(now)
    paper.ensure_top_movers(now)
    paper.save()
    for f in sup.LOGS:
        (base / f).parent.mkdir(exist_ok=True)
        (base / f).touch()
    save(root/"pulse.json", pulse(now))
    save(root/"nightly.json", dict(at=now.isoformat(), release=REV, status="passed", issues=[]))
    for mode in ("preopen", "full"):
        save(checks/f"{mode}.json", dict(mode=mode, at=now.isoformat(), count=2300, modules=sup.module_checksums(), passed=True, release=REV))
    r = base / "research"
    save(r/"active-baseline.json", asdict(CFG))
    save(r/"policy.json", POLICY)
    save(r/"report.json", dict(work=dict(checked_at=now.isoformat()), status="blocked_data",
                               fixed_fingerprint=fixed_fingerprint(CFG), execution_rules=EXECUTION_RULES,
                               recorded=dict(eligible_days=3, required_eligible_days=10)))
    save(r/"shadow/summary.json", dict(generated_at=now.isoformat(), status="audited"))
    save(r/"strategy-lab.json", dict(generated_at=now.isoformat(), status="incomplete_evidence",
                                     fixed_fingerprint=fixed_fingerprint(CFG), strategy_epoch=STRATEGY_EPOCH,
                                     blockers=["review_seed_gaps"]))
    return root, checks


def test_waiting_for_data_is_distinct_from_failure(tmp_path):
    root, checks = setup(tmp_path)
    result = sup.tick(tmp_path, NOW, checks, REV)
    assert result["status"] == "healthy", result["issues"]
    assert result["promotion_checks"]
    assert result["metrics"]["reports"]["research"]["eligible"] == 3
    assert "private-test" not in json.dumps(result)
    assert not (root/"request.json").exists()


@pytest.mark.parametrize("path,code", [
    ("research/report.json","research_stale"), ("research/strategy-lab.json","lab_stale"),
    ("research/shadow/summary.json","research_stale"), ("research/active-baseline.json","baseline_invalid"),
    ("research/policy.json","policy_drift"), ("maintenance/pulse.json","bot_stale"),
    ("checks/full.json","full_test_gap"), ("equity_performance.json","ledger_missing"),
    ("maintenance/nightly.json","nightly_gap"), ("fallback.log","logs_missing"),
])
def test_missing_or_corrupt_input_is_detected_without_writing_bot_files(tmp_path, path, code):
    root, checks = setup(tmp_path)
    (tmp_path/path).unlink()
    result = sup.tick(tmp_path, NOW, checks, REV)
    assert code in result["alerts"]
    assert result["promotion_checks"] is False
    assert not (tmp_path/path).exists()
    assert not (root/"request.json").exists()


@pytest.mark.parametrize("lag,backoff,stale", [(150,False,False), (151,False,True),
                                               (360,True,False), (361,True,True), (-1,True,True)])
def test_distinguish_waiting_from_hung(lag, backoff, stale):
    p = dict(pulse(NOW - timedelta(seconds=lag)), backoff=backoff)
    assert bool(sup.pulse_issues(p, NOW)) is stale


def test_retry_only_while_flat_then_require_verified_restoration(tmp_path):
    root, checks = setup(tmp_path)
    path = tmp_path / "research/report.json"
    original = maybe(path)
    path.unlink()
    sup.tick(tmp_path, NOW, checks, REV)
    later = NOW + timedelta(seconds=305)
    save(root/"pulse.json", pulse(later))
    sup.tick(tmp_path, later, checks, REV)
    req = maybe(root/"request.json")
    assert req["action"] == "retry_research"
    future = later + timedelta(minutes=2)
    save(root/"pulse.json", dict(pulse(future), accepted=req["at"]))
    sup.tick(tmp_path, future, checks, REV)
    assert not [i for i in sup.history(root,future) if i.get("outcome")=="recovered"]
    restored = future.isoformat()
    original["work"]["checked_at"] = restored
    save(path, original)
    for name in ("strategy-lab", "shadow/summary"):
        file = tmp_path / "research" / (name + ".json")
        save(file, dict(maybe(file), generated_at=restored))
    receipt = dict(id=req["id"], pid=37, completed=restored,
                   statuses=dict(research="blocked_data", lab="incomplete_evidence", parallel="audited"),
                   stamps=dict(research=restored, lab=restored, parallel=restored))
    save(tmp_path / "research/retry_research.receipt.json", receipt)
    worker = dict(id=req["id"], accepted=req["at"], pid=37, exit=0)
    future += timedelta(minutes=1)
    save(root/"pulse.json", dict(pulse(future), worker=worker))
    sup.tick(tmp_path, future, checks, REV)
    assert not [i for i in sup.history(root,future) if i.get("outcome")=="recovered"]
    future += timedelta(minutes=1)
    save(root/"pulse.json", dict(pulse(future), worker=worker))
    sup.tick(tmp_path, future, checks, REV)
    match = [i for i in sup.history(root,future) if i.get("outcome")=="recovered"]
    assert len(match)==1 and match[0]["action"]=="retry_research" and match[0]["verified"]
    assert not maybe(root/"state.json")["pending"]


def test_unverified_recovery_cannot_train_a_hint(tmp_path):
    root, checks = setup(tmp_path)
    path = tmp_path/"research/error.json"
    path.touch()
    sup.tick(tmp_path,NOW,checks,REV)
    for i in (6, 10):
        when = NOW + timedelta(minutes=i)
        save(root/"pulse.json", pulse(when))
        if i==10:
            path.unlink()
        sup.tick(tmp_path,when,checks,REV)
    last = sup.history(root,when)[-1]
    assert last["outcome"]=="recovered" and last["action"] is None


@pytest.mark.parametrize("flag", ["paused","submission_uncertain","active","orders","allocation"])
def test_cannot_arm_background_repair_with_account_risk(tmp_path,flag):
    state = dict(open={"research_failed":(NOW - timedelta(hours=1)).isoformat()})
    sup.repair(tmp_path,NOW,{"research_failed"},state,pulse(NOW),{flag:True})
    assert not (tmp_path/"request.json").exists()


@pytest.mark.parametrize("key", ["target_pct","stop_pct","position_pct_of_account","full_account_allocation",
                                  "paper_mode","allow_fallback","max_trades_per_day","native_stop_orders"])
def test_protected_contract_detects_runtime_drift(key):
    broker = NS(live_mode=False,sandbox_mode=True)
    assert not contract_violations(CFG,broker)
    values=asdict(CFG)
    values[key]=False if values[key] else True
    assert key in contract_violations(NS(**values),broker)
    assert "paper_endpoint" in contract_violations(CFG,NS(sandbox_mode=True,live_mode=True))


def test_frozen_nightly_without_regression_pass_and_private_ledger_unchanged(tmp_path,monkeypatch):
    root, checks = setup(tmp_path)
    calls = []
    def bank(*args,apply):
        calls.append(apply)
        return dict(status="passed", metrics={}, issues=[])
    monkeypatch.setattr(maintenance_lab,"run",bank)
    ledger = tmp_path/"equity_performance.json"
    before = ledger.read_bytes()
    journal=root/"journal"/"2026-12-19.jsonl"
    journal.parent.mkdir()
    journal.write_text('{"truncated"\n'+json.dumps({"at": NOW.isoformat()})+"\n")
    sup.nightly(tmp_path,NOW,REV,checks)
    (checks/"full.json").unlink()
    sup.nightly(tmp_path,NOW + timedelta(seconds=1),REV,checks)
    assert calls==[True,False]
    assert ledger.read_bytes()==before
    assert len(list((root/"archive").glob("*")))==2
    with pytest.raises(RuntimeError):
        sup.nightly(tmp_path,NOW.replace(day=21,hour=10),REV,checks)


def test_worker_observation_in_thread_without_broker_call(tmp_path, monkeypatch):
    root,_ = setup(tmp_path)
    broker=NS(live_mode=False,sandbox_mode=True,_orders={})
    now=datetime.now(EASTERN)
    loop=NS(_now=lambda:now, config=CFG,broker=broker,performance_store=NS(data={"active":{},"orders":{}}),
            protection_urgent=False,_pending_exits={},_consecutive_errors=0,_account_recovery_required=False,
            _rate_limit_backoff_active=False,_service_unavailable_backoff_active=False)
    capture_account(loop,{"TEST":NS(quantity=-4)})
    assert snapshot(loop,now,1,True)["broker"]["positions"]=={"TEST":-4}
    monkeypatch.setenv("TRADEBOT_RELEASE", REV)
    writer=PaperPulse(root)
    try:
        save(root/"status.json",dict(at=now.isoformat(),promotion_checks=True,release=REV,instance=writer.instance))
        writer.observe(loop,NS(polls=12,events=[]),0,True,None,None,False,.10)
        for _ in range(200):
            if writer.ready(now):
                break
            time.sleep(.01)
        assert writer.ready(now)
        assert maybe(root/"pulse.json")["polls"]==12
        assert not writer.ready(now+timedelta(minutes=10))
    finally:
        writer.close()


def test_artifact_age_and_repair_guards(tmp_path):
    for raw in (None, {}, "broken", NOW.replace(tzinfo=None).isoformat()):
        assert not fresh(raw,NOW,360)
    assert age(NOW.isoformat(),NOW)==0
    w = NS(next_launch=55, process=None)
    for action in ("shell", "place_order", "change_config"):
        assert not apply_request(dict(action=action,at=NOW.isoformat()),NOW,w,None)
    assert w.next_launch==55
    p=tmp_path/"corrupt"
    p.write_bytes(b"z"*100)
    assert not maybe(p,1)


def test_module_changes_and_skipped_release_cannot_open_gate(tmp_path):
    root, checks = setup(tmp_path)
    result = maybe(checks/"full.json")
    result["modules"]["monitor.py"] = "changed"
    save(checks/"full.json", result)
    doc = sup.tick(tmp_path,NOW,checks,REV)
    assert "release_drift" in doc["critical"]
    assert not doc["promotion_checks"]
    result["passed"] = False
    save(checks/"full.json", result)
    assert "full_test_gap" in sup.tick(tmp_path,NOW,checks,REV)["critical"]
