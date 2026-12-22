"""Recovery, release isolation, outage notification and catch-up drills use temporary data only."""
from datetime import datetime, date, timedelta
from pathlib import Path
import json
import runpy
from zipfile import ZipFile

import pytest

from god_help_tradebot import release_health
from god_help_tradebot.maintenance_io import save
from god_help_tradebot.schedule import EASTERN, get_trading_session

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
backup = runpy.run_path(str(SCRIPTS/"paper-backup.py"))
catch = runpy.run_path(str(SCRIPTS/"catch-up.py"))
watch = runpy.run_path(str(SCRIPTS/"watch-paper.py"))
REV = "1"*40


def test_restoration_verifies_state_offline_and_excludes_private_and_unrelated_data(tmp_path):
    base = tmp_path/"primary"
    ledger = dict(fills={}, active={}, orders={},
                  trades=[dict(entry_quantity=2,exit_quantity=2,trade_id="one")])
    save(base/"equity_performance.json",ledger)
    save(base/"research"/"continuity"/"plan.json",dict(test=1))
    (base/".env").write_text("do not export")
    (base/"bot.log").write_text("unrelated")
    path = tmp_path/"test.zip"
    backup["export"](base,path)
    assert backup["restore_test"](path) == dict(files=2,closed_trades=1)
    with ZipFile(path) as z:
        assert ".env" not in z.namelist() and "bot.log" not in z.namelist()
        assert "research/continuity/plan.json" in z.namelist()


def test_preserve_learning_and_ranking_receipts(tmp_path):
    save(tmp_path/"equity_performance.json", dict(fills={}, active={}, orders={}, trades=[]))
    for folder in ("adaptive","adaptive-history","fits","ranking-trials"):
        save(tmp_path/"research"/folder/"123"/"001.json", {"approved": False})
    save(tmp_path/"research"/"other"/"config.json", {})
    path = tmp_path/"test.zip"
    backup["export"](tmp_path, path)
    assert backup["restore_test"](path) == dict(files=5,closed_trades=0)
    with ZipFile(path) as archive:
        assert "research/other/config.json" not in archive.namelist()
        assert "research/ranking-trials/123/001.json" in archive.namelist()


@pytest.mark.parametrize("flag", ["active","orders","paused","allocation","submission_uncertain"])
def test_no_consistent_backup_claim_for_unreconciled_ledger(tmp_path,flag):
    data = dict(active={},orders={},trades=[],fills={})
    data[flag] = {"unknown":1}
    save(tmp_path/"equity_performance.json",data)
    with pytest.raises(ValueError):
        backup["export"](tmp_path,tmp_path/"test.zip")


@pytest.mark.parametrize("name", ["../bad.json","a:/file.json","research/continuity/../bad.json",
                                   "research/continuity/CON.json","equity_performance.json"])
def test_restore_rejects_path_escape_or_wrong_checksum(tmp_path,name):
    path = tmp_path/"test.zip"
    with ZipFile(path,"w") as z:
        z.writestr(name,"{}")
        z.writestr("manifest.json",json.dumps(dict(files={name:"wrong"})))
    with pytest.raises(ValueError):
        backup["restore_test"](path)


@pytest.mark.parametrize("hour,minute,allowed", [(7,0,["full","nightly"]), (8,22,[]), (8,24,["preopen"]),
    (8,30,[]),(9,32,[]),(15,58,[]),(16,15,[]),(17,5,["full","nightly"]),(18,50,["full","nightly"])])
def test_catchup_never_runs_heavy_work_through_trading(hour,minute,allowed):
    now=datetime(2026,12,18,hour,minute,tzinfo=EASTERN)
    assert catch["due"](now,{},REV,get_trading_session(now.date())) == allowed


def test_inspection_failure_stays_visible_and_revision_is_checked():
    now=datetime(2026,12,19,19,tzinfo=EASTERN)
    records = {k:dict(at=now.isoformat(), passed=False, release=REV) for k in ("full","nightly")}
    assert catch["due"](now,records,REV,None) == []
    assert catch["due"](now,records,"2"*40,None) == ["full","nightly"]


def test_changing_companion_fault_never_suppresses_persistent_incident(tmp_path):
    now=datetime(2026,12,19,19,tzinfo=EASTERN)
    base=dict(issued=now.isoformat(),at=now.isoformat(),poll=now.isoformat(),active=True,
              observer=True,release=REV,head=REV,status="warning")
    a=watch["process"](tmp_path,dict(base,alerts=["lab_stale","a"]),now)
    b=watch["process"](tmp_path,dict(base,alerts=["lab_stale","b"]),now)
    assert not a["notified"] and b["notices"]==["lab_stale"]
    urgent=watch["process"](tmp_path,dict(base,alerts=["reconciliation_required"]),now)
    assert urgent["notified"]


def test_resource_trend_requires_distinct_dates_and_resists_one_spike():
    start=date(2026,1,1)
    rows={str(start+timedelta(days=i)):dict(free=0,free_mib=7000-200*i) for i in range(10)}
    limits = {"free_mib":4096}
    rows[str(start+timedelta(days=4))]["free_mib"]=22222
    estimate=release_health.forecast(rows,limits)["free_mib"]
    assert estimate["daily_change"]==-200 and estimate["days_to_threshold"]==5.5
    assert release_health.forecast({str(start):rows[str(start)]},limits)["free_mib"]["daily_change"] is None


def test_integrity_checks_every_case_and_script_not_just_test_count(tmp_path,monkeypatch):
    (tmp_path/"pyproject.toml").touch()
    script = tmp_path/"scripts"/"check.py"
    script.parent.mkdir()
    script.write_text("pass")
    record=dict(environment={"build":"known"},release=REV,inputs=release_health.inputs(tmp_path),
                count=3000,mode="full",passed=True,cases="verified")
    store=tmp_path/REV
    save(store/"baseline-full.json",record)
    monkeypatch.setattr(release_health,"runtime",lambda:{"build":"known"})
    assert release_health.verified(record,store,tmp_path)
    for change in (dict(cases="different"),dict(count=2999),dict(environment={}),dict(release="x")):
        assert not release_health.verified(dict(record,**change),store,tmp_path)
    script.write_text("changed")
    assert not release_health.verified(record,store,tmp_path)
