"""Off-host observer. Pull a minimal health summary using the existing pinned SSH host."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys

REMOTE = """cd /root/God_Help_TradeBot && .venv/bin/python -IB - <<'PY'
from pathlib import Path
import json, subprocess
from datetime import datetime, timezone
def read(name):
    path = Path("maintenance") / name
    if path.is_file() and path.stat().st_size < 2**21:
        return json.loads(path.read_text())
    return {}
doc, pulse = read("status.json"), read("pulse.json")
weekly = read("weekly.json")
print(json.dumps(dict(issued=datetime.now(timezone.utc).isoformat(), at=doc.get("at"),
   status=doc.get("status"), active=subprocess.run(["systemctl", "is-active", "--quiet", "tradebot"]).returncode==0,
   observer=subprocess.run(["systemctl", "is-active", "--quiet", "tradebot-observer@tick.timer"]).returncode==0,
   poll=pulse.get("at"), backoff=pulse.get("backoff"), release=doc.get("release"),
   head=subprocess.check_output(["git","rev-parse","HEAD"],text=True).strip(),
   alerts=doc.get("alerts"), incidents=weekly.get("incidents",{}),
   tested=weekly.get("checker_results",{}).get("tested"), verified=weekly.get("verified_recoveries"))))
PY"""


def classify(raw, now):
    def fresh(stamp, limit):
        try:
            return -30 <= (now - datetime.fromisoformat(stamp)).total_seconds() <= limit
        except (TypeError, ValueError, OverflowError):
            return False
    if not isinstance(raw,dict) or not fresh(raw.get("issued"),120):
        return ["connection_unverified"]
    faults = []
    if raw.get("active") is not True or not fresh(raw.get("poll"), 420 if raw.get("backoff") is True else 210):
        faults.append("trading_loop_unavailable")
    if raw.get("observer") is not True or not fresh(raw.get("at"),300):
        faults.append("supervisor_unavailable")
    if (not isinstance(raw.get("release"),str) or not re.fullmatch("[a-f0-9]{40}",raw["release"])
            or raw.get("release") != raw.get("head")):
        faults.append("release_mismatch")
    if raw.get("status") not in ("warning","healthy","critical") or not isinstance(raw.get("alerts"),list):
        faults.append("unverified_status")
    else:
        codes = [c for c in raw["alerts"] if isinstance(c,str) and re.fullmatch("[a-z0-9_]{1,64}",c)]
        if len(codes)!=len(raw["alerts"]) or (not codes and raw["status"]!="healthy"):
            faults.append("unverified_status")
        faults.extend(codes[:40])
    return sorted(set(faults))


def probe(host):
    if not re.fullmatch("[a-zA-Z0-9_.-]+@[a-zA-Z0-9.-]+",host) or host.startswith("-"):
        raise ValueError("invalid SSH destination")
    command=["ssh","-a","-x","-T","-o","BatchMode=yes","-o","StrictHostKeyChecking=yes",
             "-o","ClearAllForwardings=yes","-o","IdentitiesOnly=yes","-o","ConnectTimeout=12",
             "-i",str(Path.home()/".ssh"/"id_ed25519"),host,REMOTE]
    try:
        child=subprocess.run(command,timeout=30,capture_output=True,stdin=subprocess.DEVNULL,check=True,
                             creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        payload=json.loads(child.stdout)
        return payload if isinstance(payload,dict) else {}
    except (OSError,ValueError,subprocess.SubprocessError):
        return {}


def process(directory, payload, now):
    directory.mkdir(exist_ok=True,parents=True)
    state=directory/"health.json"
    try:
        old=json.loads(state.read_text())
        if not isinstance(old,dict):
            old={}
    except (OSError, ValueError):
        old={}
    faults=classify(payload,now)
    # Each ongoing fault keeps its own notification clock even as others clear.
    before=old.get("counts", {})
    counts={}
    for code in faults:
        count=before.get(code) if isinstance(before,dict) else None
        counts[code]=count+1 if type(count) is int and count>0 else 1
    notices=[k for k,n in counts.items() if n in (2,12) or n>12 and n%144==0 or
             n==1 and k in {"protection_urgent","account_uncertain","trading_loop_unavailable",
                              "reconciliation_required","ledger_missing","loop_frozen","bot_stale"}]
    alert=bool(notices)
    row=dict(at=now.isoformat(),alerts=faults,counts=counts,count=max(counts.values(),default=0),
             notices=notices,notified=alert)
    if not faults or "connection_unverified" not in faults:
        for key in ("tested","verified"):
            if type(payload.get(key)) is int:
                row[key]=payload[key]
        history=payload.get("incidents")
        if isinstance(history,dict):
            row["incidents"]={k:v for k,v in history.items() if re.fullmatch("[a-z0-9_]{1,64}",k) and type(v) is int}
        if "release_mismatch" not in faults:
            row["release"]=payload["release"]
    tmp=state.with_suffix(".tmp")
    tmp.write_text(json.dumps(row))
    tmp.replace(state)
    if faults!=old.get("alerts") or alert:
        with (directory/"alerts.jsonl").open("a",encoding="utf8") as out:
            out.write(json.dumps(row)+"\n")
    return row


def main():
    folder=Path(__file__).resolve().parent
    now=datetime.now(timezone.utc)
    payload=probe(sys.argv[1])
    if (folder/"paper-backup.py").is_file() and isinstance(payload.get("alerts"),list):
        try:
            check=json.loads((folder/"recovery"/"verified.json").read_text())
            elapsed=(now-datetime.fromisoformat(check["verified"])).total_seconds()
            if not -30<=elapsed<=48*3600:
                raise ValueError
        except (OSError,TypeError,ValueError,KeyError):
            payload["alerts"].append("offsite_copy_due")
    row=process(folder,payload,now)
    if row["notified"] and os.name=="nt":
        import ctypes
        ctypes.windll.user32.MessageBoxTimeoutW(None, "Please check the paper bot.\n"+", ".join(row["notices"][:5]),
                                               "God Help TradeBot", 0x30,0,30000)
    elif row["notified"]:
        print("Paper bot alert", ", ".join(row["notices"]), file=sys.stderr)
    return 1 if row["alerts"] else 0


if __name__=="__main__":
    raise SystemExit(main())
