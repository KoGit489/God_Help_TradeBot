"""Off-host recovery copies. Export a narrow data allowlist, never credentials or executable code.

The receiver verifies an isolated restoration before publishing any receipt. It never
restores into a trading directory or uses a backup to authorize a broker operation.
"""
from datetime import datetime, timezone, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from zipfile import ZipFile, ZIP_DEFLATED
from zoneinfo import ZoneInfo

CORE = ("equity_performance.json", "bot_state.json", "equity_performance.orders.log",
        "exchange_calendar.json", "study_state.json", "research/state.json", "research/policy.json",
        "research/active-baseline.json", "research/promotion.json", "research/rollback.json",
        "maintenance/state.json", "maintenance/maintenance_lab/state.json")
TREES = ("research/continuity", "research/shadow", "research/rankings", "research/fits",
         "research/adaptive", "research/adaptive-history", "research/ranking-trials")
LIMIT = 256 * 1024**2


def allowed(name):
    return name in CORE or (any(name.startswith(t+"/") for t in TREES)
                            and re.fullmatch(r"(?:[a-zA-Z0-9_-]+/)+[a-zA-Z0-9_-]+\.json", name))


def inspect_ledger(data):
    ledger = json.loads(data)
    if (not isinstance(ledger.get("trades"), list) or not isinstance(ledger.get("fills"), dict)
            or ledger.get("active") != {} or ledger.get("orders") != {}
            or any(ledger.get(k) for k in ("paused", "allocation", "submission_uncertain"))):
        raise ValueError("Backup deferred pending a reconciled account")
    seen = set()
    for row in ledger["trades"]:
        if (row["trade_id"] in seen or row["entry_quantity"] <= 0
                or row["entry_quantity"] != row["exit_quantity"]):
            raise ValueError("Incomplete or duplicate closed trade")
        seen.add(row["trade_id"])
    return len(seen)


def export(root, output):
    paths = [root/name for name in CORE]
    for folder in TREES:
        paths.extend(sorted((root/folder).rglob("*.json")))
    start = (root/CORE[0]).read_bytes()
    manifest = dict(trades=inspect_ledger(start), files={})
    total = 0
    with ZipFile(output, "w", ZIP_DEFLATED, compresslevel=3) as archive:
        for path in paths:
            name = path.relative_to(root).as_posix()
            if not path.is_file() or not allowed(name):
                continue
            if path.is_symlink() or path.resolve() != root.resolve()/name:
                raise ValueError("Unexpected link")
            total += path.stat().st_size
            if total > LIMIT:
                raise ValueError("Recovery snapshot exceeds limit")
            raw = path.read_bytes()
            if name.endswith(".json"):
                json.loads(raw)
            manifest["files"][name] = hashlib.sha256(raw).hexdigest()
            archive.writestr(name, raw)
        if (root/CORE[0]).read_bytes() != start or manifest["files"][CORE[0]] != hashlib.sha256(start).hexdigest():
            raise ValueError("Ledger changed")
        archive.writestr("manifest.json", json.dumps(manifest))


def restore_test(source):
    with ZipFile(source) as archive, tempfile.TemporaryDirectory() as tmp:
        if sum(item.file_size for item in archive.infolist()) > LIMIT+2**20:
            raise ValueError("Untrusted size")
        manifest = json.loads(archive.read("manifest.json"))
        names = archive.namelist()
        if (len(names) != len(set(n.lower() for n in names)) or len(names) > 10000
                or set(names) != set(manifest["files"]) | {"manifest.json"}):
            raise ValueError("Inconsistent manifest")
        for name, fingerprint in manifest["files"].items():
            if not allowed(name) or any(p.upper().split(".")[0] in {"CON","AUX","NUL","PRN"}
                                        or re.fullmatch(r"(?:COM|LPT)[0-9]", p.upper().split(".")[0])
                                        for p in name.split("/")):
                raise ValueError("Invalid recovery path")
            path = Path(tmp)/name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(archive.read(name))
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != fingerprint:
                raise ValueError("Restore hash mismatch")
            if name.endswith(".json"):
                json.loads(raw)
        trades = inspect_ledger((Path(tmp)/CORE[0]).read_bytes())
        if trades != manifest["trades"]:
            raise ValueError("Restore trade count mismatch")
        return dict(closed_trades=trades, files=len(names)-1)


def pull(host, folder, now):
    if not re.fullmatch("[a-zA-Z0-9_][a-zA-Z0-9_.-]*@[a-zA-Z0-9.-]+",host):
        raise ValueError("Invalid destination")
    if folder.is_symlink():
        raise ValueError("Unexpected recovery directory")
    folder.mkdir(exist_ok=True,mode=0o700,parents=True)
    if shutil.disk_usage(folder).free < 4*LIMIT:
        raise ValueError("Insufficient recovery space")
    receipt = folder/"verified.json"
    stamp = now.astimezone(ZoneInfo("America/New_York"))
    if 7 <= stamp.hour < 18:
        return
    day = stamp.date() - timedelta(days=int(stamp.hour < 7))
    path = folder/(str(day)+".zip")
    if path.exists():
        result = restore_test(path)
        # Restore the original completion time even after an interrupted receipt.
        prior = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
        with tempfile.TemporaryDirectory(dir=folder) as directory:
            record = Path(directory)/"verified.json"
            record.write_text(json.dumps(dict(result, verified=prior.isoformat(), snapshot=path.name)))
            record.replace(receipt)
        return
    command = ["ssh","-a","-x","-T","-o","BatchMode=yes","-o","StrictHostKeyChecking=yes",
               "-o","ClearAllForwardings=yes","-o","IdentitiesOnly=yes","-o","ConnectTimeout=12",
               "-i",str(Path.home()/".ssh"/"id_ed25519"),host,
               "cd /root/God_Help_TradeBot && nice -n 15 .venv/bin/python -IB scripts/paper-backup.py --export"]
    with tempfile.TemporaryDirectory(dir=folder) as directory:
        tmp = Path(directory)/"pending.zip"
        with tmp.open("wb") as out:
            subprocess.run(command, stdout=out, stdin=subprocess.DEVNULL, timeout=180, check=True,
                           creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        result = restore_test(tmp)
        tmp.replace(path)
        record = Path(directory)/"verified.json"
        record.write_text(json.dumps(dict(result, verified=now.isoformat(), snapshot=path.name)))
        record.replace(receipt)
        print("Independent restoration verified", result)


if __name__ == "__main__":
    if sys.argv[1] == "--export":
        export(Path.cwd(), sys.stdout.buffer)
    else:
        pull(sys.argv[1], Path(__file__).resolve().parent/"recovery", datetime.now(timezone.utc))
