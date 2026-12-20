from datetime import datetime, timedelta, timezone
from pathlib import Path
import runpy
from types import SimpleNamespace

import pytest

watch = runpy.run_path(str(Path(__file__).resolve().parents[1]/"scripts/watch-paper.py"))
now = datetime(2026, 12, 20, tzinfo=timezone.utc)
valid = dict(active=True, observer=True, issued=now.isoformat(), at=now.isoformat(), poll=now.isoformat(),
             release="c"*40, head="c"*40, status="healthy", alerts=[])


@pytest.mark.parametrize("fault,code", [({}, None), ({"active":False}, "trading_loop_unavailable"),
    ({"issued":None},"connection_unverified"), ({"at":None},"supervisor_unavailable"),
    ({"poll":(now - timedelta(seconds=220)).isoformat()},"trading_loop_unavailable"),
    ({"head":"x"*40},"release_mismatch"), ({"observer":False},"supervisor_unavailable"),
    ({"alerts":["secret detail!"]},"unverified_status")])
def test_external_probe_independent_failures(fault, code):
    result=watch["classify"](dict(valid,**fault),now)
    assert result==([code] if code else [])


def test_external_outage_cooldown_and_private_errors(tmp_path):
    process=watch["process"]
    for n in range(3):
        result=process(tmp_path,dict(error="private"),now+timedelta(minutes=n))
        assert result["notified"]==(n==1)
    assert not process(tmp_path,valid,now)["alerts"]
    assert "private" not in (tmp_path/"alerts.jsonl").read_text()
    assert process(tmp_path,{},now)["count"]==1


def test_ssh_offline_uses_no_fallback_or_untrusted_input(monkeypatch):
    seen=[]
    def offline(cmd,**options):
        seen.append(cmd)
        raise OSError
    monkeypatch.setattr(watch["subprocess"],"run",offline)
    with pytest.raises(ValueError):
        watch["probe"]("-o ProxyCommand=test")
    assert watch["probe"]("test@example.invalid")=={}
    assert len(seen)==1 and "StrictHostKeyChecking=yes" in seen[0]
