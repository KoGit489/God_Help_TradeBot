"""Only start allowlisted inspections missed on this host. Never control the trader."""
from datetime import datetime, time, timedelta
from pathlib import Path
import json
import re
import subprocess
import sys
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
TIMES = {"preopen": time(8,20), "full": time(17,15), "nightly": time(18,15)}


def due(now, records, revision, session):
    local = now.astimezone(ET)
    if session and session.market_open - timedelta(hours=1) <= local <= session.market_close + timedelta(minutes=30):
        return []
    jobs = []
    for mode, clock in TIMES.items():
        schedule = datetime.combine(local.date(), clock, tzinfo=ET)
        if mode == "preopen":
            if not session or local >= session.market_open - timedelta(hours=1):
                continue
        elif local < schedule:
            schedule = datetime.combine(local.date()-timedelta(days=1), clock, tzinfo=ET)
        margin = timedelta(minutes=3 if mode == "preopen" else 30)
        if local < schedule + margin:
            continue
        # Keep heavy scheduled work clear of premarket, including a restart near 08:20.
        if mode != "preopen" and session and time(7, 30) <= local.time() < time(16, 30):
            continue
        try:
            stamp = datetime.fromisoformat(records[mode]["at"])
            if records[mode]["release"] == revision and schedule <= stamp <= local:
                continue  # A completed failure remains visible, never retry until success.
        except (KeyError, TypeError, ValueError):
            pass
        jobs.append(mode)
    return jobs


def main(revision):
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("invalid commit")
    from god_help_tradebot.schedule import get_trading_session
    from god_help_tradebot.maintenance_io import maybe, save
    now = datetime.now(ET)
    root = Path("maintenance")
    checks = Path("/var/lib/tradebot-checks") / revision
    records = {m: maybe((root if m == "nightly" else checks)/(m+".json"), 8*1024**2) for m in TIMES}
    for mode in due(now, records, revision, get_trading_session(now.date())):
        path = root / ("catchup-" + mode + ".json")
        prior = maybe(path)
        if prior.get("release") == revision and prior.get("day") == str(now.date()):
            continue
        unit = ("tradebot-observer@" if mode == "nightly" else "tradebot-tests@") + mode + ".service"
        save(path, dict(day=str(now.date()), release=revision, at=now.isoformat(), job=mode), durable=True)
        subprocess.run(["systemctl", "start", "--no-block", unit], check=True)
        print("Requested missed inspection", mode)
        return


if __name__ == "__main__":
    main(sys.argv[1])
