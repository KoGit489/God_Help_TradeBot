"""Point-in-time discovery index and bounded historical repairs, separate from the locked study.

Only missing inputs select jobs. Failures stay visible. Fetches are Webull paper
history reads in spare overnight slots, never a source of promotion evidence.
"""
from __future__ import annotations

from collections import Counter, defaultdict, deque
from datetime import date, datetime, timedelta
from hashlib import sha256
import gzip
import json
from pathlib import Path
from time import monotonic

from .backtest import _snapshot_from
from .broker import US_STOCK_CATEGORY, is_rate_limit_error
from .config import BAND_MIN_PRICE, BAND_MAX_PRICE, BotConfig, regular_session_strategy
from .history_backfill import BATCH, PAGE, MAX_BYTES, MAX_NAMES, _encode, _invalid_symbols, off_hours, windows
from .history_partitions import (Archive, NAME, SOURCE, backup, database, days, import_provider, listed,
                                 pack, save_page, sightings, stamp, symbols, ticker, unpack, verify)
from .history_roster import MAX_RECORD_BYTES, _number, _records
from .orderflow import market_time
from .schedule import EASTERN, get_trading_session, replay_calendar
from .screen import REACH_MIN_PREMARKET_RANGE, rank_opening_profiles
from .selection_signals import INTERVAL, LOOKBACK, reach_cutoff, _unusable
from .topmovers import LIST_TYPES, start_price
from .webull_history import normalize_symbol

RULES = "historical-repair-v1"
HORIZON = 3 * 366
FOLLOW_UP = 180
MAX_PENDING = 6000


def scans(webull, day, *, offset=0):
    with database(webull) as db:
        if db is None:
            return
        row = db.execute("SELECT * FROM current_inputs WHERE source='scan' AND day=?", (str(day),)).fetchone()
        if row is None:
            return
        data = unpack(row)
        if not isinstance(data, dict):
            parts = [(offset, data)]
        else:
            def chunks():
                start = 0
                for seq, checksum in enumerate(data["chunks"]):
                    chunk = db.execute("SELECT * FROM chunks WHERE day=? AND version=? AND seq=?",
                                       (str(day), row["version"], seq)).fetchone()
                    if chunk is None or checksum != chunk["checksum"] or start != chunk["offset"]:
                        raise ValueError("incomplete scan partition")
                    if start + chunk["n"] > offset:
                        polls = unpack(chunk)
                        if chunk["n"] != len(polls):
                            raise ValueError("invalid scan count")
                        yield max(0, offset - start), polls
                    start += chunk["n"]
                if start != row["observed"]:
                    raise ValueError("incomplete scan day")
            parts = chunks()
        for skip, polls in parts:
            for poll in polls[skip:]:
                when = datetime.fromisoformat(poll["time"])
                yield when, [_snapshot_from(item, when=when) for item in poll["snapshots"]]


def _current(item, when):
    if not isinstance(item, dict) or _unusable(item, True) or item.get("stale"):
        return False
    for key in ("timestamp", "available_at", "asof", "source_time", "received_at"):
        if key in item:
            stamp = market_time(item[key])
            if stamp is None or not timedelta(0) <= when-stamp <= timedelta(seconds=12):
                return False
    return True


def _observe(rows, seen, when, board=None):
    for item in rows:
        if not isinstance(item, dict) or _unusable(item, False) or not board and not _current(item, when):
            continue
        symbol = normalize_symbol(item.get("symbol"))
        if not ticker(symbol) or symbol in seen and seen[symbol][1] <= when.isoformat():
            continue
        change = _number(item.get("change_ratio" if board else "change_percent"))
        if not change or (board and (change > 0) != (board == "long")):
            continue
        price = start_price(item) if board else _number(item.get("price"))
        if price is not None and BAND_MIN_PRICE <= price <= BAND_MAX_PRICE:
            seen[symbol] = ("long" if change > 0 else "short", when.isoformat())


def _board(path, day, now):
    if path.stat().st_size > MAX_RECORD_BYTES:
        raise ValueError("oversized board")
    raw = json.loads(path.read_bytes())
    when = market_time(raw.get("captured_at"))
    if raw.get("day") != day or not when or when > now or when.date().isoformat() < day:
        raise ValueError("inconsistent mover timestamp")
    seen = {}
    for name, side in (("gainers", "long"), ("losers", "short")):
        for period in LIST_TYPES:
            rows = raw["lists"].get(f"{name}:{period}")
            if isinstance(rows, list):
                _observe(rows, seen, when, side)
    return seen, [], {}


def _snapshot(item, when):
    if (not _current(item, when) or not ticker(item.get("symbol"))
            or any(_number(item.get(key)) is None for key in
                   ("price", "volume", "average_volume", "change_percent", "bid", "ask", "day_low", "day_high"))):
        return None
    try:
        snap = _snapshot_from(item, when=when)
        if snap.price > 0 and snap.volume >= 0 and snap.average_volume >= 0:
            return snap
    except (ValueError, KeyError, TypeError, OverflowError):
        pass
    return None


def _quality(archive, symbol, session):
    times, values = archive._load(symbol)
    opened = session.market_open.timestamp()
    close = session.market_close.timestamp()
    def interval(start, end):
        present = sum(start <= t < end and values[i*5+4] > 0 for i, t in enumerate(times))
        if not present:
            return "missing"
        return "complete" if present == (end-start) / INTERVAL.total_seconds() else "sparse"
    return interval(opened, close) + "/" + interval(session.market_open.replace(hour=4, minute=0).timestamp(), opened)


def _scan(path, session, archive, check, db, version):
    """Only publish a day after every observed poll has been processed. Resume interrupted days by poll."""
    saved = db.execute("SELECT * FROM progress WHERE day=? AND version=?", (path.stem, version)).fetchone()
    progress = unpack(saved) if saved else dict(seen={}, chunks=[], observed=0, done=0, probes=[])
    seen, polls, reach, paths = progress["seen"], [], {}, {}
    probes = {(s, d): vals for s, d, *vals in progress["probes"]}
    cfg = regular_session_strategy(BotConfig())

    def save():
        with db:
            if polls:
                chunk = pack(polls)
                db.execute("INSERT OR REPLACE INTO chunks VALUES(?,?,?,?,?,?,?)",
                           (path.stem, version, len(progress["chunks"]), progress["observed"], len(polls), *chunk))
                progress["chunks"].append(chunk[0])
                progress["observed"] += len(polls)
                polls.clear()
            progress["probes"] = [[*key, *vals] for key, vals in probes.items()]
            db.execute("INSERT OR REPLACE INTO progress VALUES(?,?,?,?)", (path.stem, version, *pack(progress)))

    def remaining():
        for n, poll in enumerate(_records(path)):
            if n >= progress["done"]:
                yield poll
                progress["done"] = n+1
                if len(polls) >= 4:
                    save()

    def budget():
        try:
            check()
        except TimeoutError:
            save()
            raise

    archive.check = budget
    for poll in remaining():
        budget()
        when = market_time(poll.get("time"))
        if not when or when.date() != session.market_open.date() or not _current(poll, when):
            continue
        _observe(poll["snapshots"], seen, when)
        if when.hour != 9 or when.minute >= 33:
            continue
        pairs = [(item, snap) for item in poll["snapshots"] if (snap := _snapshot(item, when))]
        if not pairs:
            continue
        for entry in rank_opening_profiles([snap for _, snap in pairs], cfg, require_reach=False):
            snap = entry.candidate.snapshot
            symbol = snap.symbol
            side = "short" if entry.profile in ("loser", "fade") else "long"
            if symbol not in paths:
                paths[symbol] = _quality(archive, symbol, session)
            key = symbol, side
            prior, pre = snap.prior_session_range, snap.premarket_range
            observed = prior is not None and pre is not None
            if not observed:
                point = symbol, reach_cutoff(when)
                if point not in reach:
                    reach[point] = archive.reach(*point)
                prior = reach[point]["prior_session_range"]
                pre = reach[point]["premarket_range"]
            if prior is not None and pre is not None:
                level = 2 if paths[symbol] != "complete/complete" else 3
                evidence = "recorded" if observed else "archived"
            else:
                level = 0 if max(pre or 0, snap.premarket_range or 0) >= REACH_MIN_PREMARKET_RANGE else 1
                evidence = "missing_both" if pre is prior is None else "missing_prior" if prior is None else "missing_pre"
            # A later resolved observation removes the pair from the unknowns.
            old = probes.get(key)
            if old is None or level >= 2 or level == 0 and old[1] == 1:
                probes[key] = (evidence, level, paths[symbol])
        polls.append(dict(time=when.isoformat(), snapshots=[item for item, _ in pairs]))
    save()
    return seen, dict(chunks=progress["chunks"], observed=progress["observed"]), probes


def _jobs(db, names, periods, priority, origin):
    db.executemany("""INSERT INTO jobs(symbol,lo,hi,priority,origin) VALUES(?,?,?,?,?)
        ON CONFLICT(symbol,lo,hi) DO UPDATE SET priority=excluded.priority,origin=excluded.origin
        WHERE jobs.priority>excluded.priority AND jobs.state='pending'""",
        ((s, lo, hi, priority, origin) for lo, hi in periods for s in names))


def _version(path):
    stat = path.stat()
    return f"{stat.st_size}:{stat.st_mtime_ns}"


def _index(webull, db, data, now, check, report):
    previous = {(r[0], r[1]): r[2] for r in db.execute("SELECT source,day,version FROM current_inputs")}
    for source, folder, suffix in (("scan", data, "jsonl"), ("top_movers", data / "top_movers", "json")):
        for path in sorted(folder.glob(f"????-??-??.{suffix}"), reverse=True):
            check()
            if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
                continue
            day = path.stem
            try:
                session = get_trading_session(date.fromisoformat(day))
                if (not session or session.market_close + timedelta(minutes=30) > now
                        or (now.date() - session.market_open.date()).days > HORIZON):
                    continue
                version = _version(path)
                if previous.get((source, day)) == version:
                    continue
                if source == "scan":
                    seen, polls, probes = _scan(path, session, Archive(webull, day, check), check, db, version)
                else:
                    seen, polls, probes = _board(path, day, now)
                if version != _version(path):
                    continue
                sealed = pack(polls if source == "scan" else seen)
                with db:
                    row = db.execute("""INSERT INTO inputs(source,day,version,retrieved,observed,checksum,body)
                         VALUES(?,?,?,?,?,?,?)""", (source, day, version, now.isoformat(),
                                                   polls["observed"] if source == "scan" else 0, *sealed))
                    if source == "scan":
                        db.execute("DELETE FROM progress WHERE day=?", (day,))
                    db.executemany("INSERT INTO seen VALUES(?,?,?,?)",
                                   ((row.lastrowid, s, *item) for s, item in seen.items()))
                    db.executemany("INSERT INTO probes VALUES(?,?,?,?,?,?)",
                                   ((row.lastrowid, *key, *item) for key, item in probes.items()))
                    if probes:
                        periods = windows(session.market_close + timedelta(minutes=30), LOOKBACK.days+1)
                        for (symbol, _), (_, level, _) in probes.items():
                            if level < 3:
                                _jobs(db, [symbol], periods if level < 2 else periods[:1], level, "scan")
                report["indexed"] += 1
            except TimeoutError:
                raise
            except (ValueError, TypeError, KeyError, OSError, RecursionError, AttributeError, OverflowError):
                report["invalid"] += 1


def _freeze(webull, db, now):
    """Enroll new names first, never substitute a survivor for a missing or delisted name."""
    previous = list(db.execute("SELECT * FROM cohorts ORDER BY day DESC"))
    if previous and (now.date() - date.fromisoformat(previous[0]["day"])).days < 7:
        return
    exclude = set()
    frozen = webull / "backfill-roster.json"
    if frozen.exists() and not frozen.is_symlink() and frozen.stat().st_size <= MAX_RECORD_BYTES:
        exclude.update(r["symbol"] for r in json.loads(frozen.read_bytes()))
    for row in previous:
        exclude.update(item["symbol"] for item in unpack(row)["members"])
    first = {}
    for row in db.execute("""SELECT symbol,at,side,source FROM seen JOIN current_inputs ON id=input
        ORDER BY at,source,symbol"""):
        if row["symbol"] not in exclude:
            first.setdefault(row["symbol"], dict(row))
    if not first:
        return
    groups = [deque(), deque()]
    for symbol in sorted(first, key=lambda s: sha256(s.encode()).digest()):
        groups[int(first[symbol]["side"] == "short")].append(first[symbol])
    members = []
    while any(groups) and len(members) < MAX_NAMES:
        for group in groups:
            if group and len(members) < MAX_NAMES:
                members.append(group.popleft())
    day = now.date().isoformat()
    data = dict(frozen=now.isoformat(), members=members, promotion_eligible=False, rules=RULES)
    with db:
        db.execute("INSERT INTO cohorts(day,checksum,body,through) VALUES(?,?,?,?)", (day, *pack(data), day))


def _advance(db, now, check):
    """Rotate cohorts within the Webull M5 horizon. Multi-year extensions come from dated local files."""
    pending = db.execute("SELECT count(*) FROM jobs WHERE state='pending'").fetchone()[0]
    for row in db.execute("SELECT * FROM cohorts ORDER BY cursor,day").fetchall():
        check()
        if pending >= MAX_PENDING:
            return
        cohort = unpack(row)
        frozen = datetime.fromisoformat(cohort["frozen"])
        if frozen > now:
            raise ValueError("invalid cohort timestamp")
        names = [r["symbol"] for r in cohort["members"]]
        if not 1 <= len(names) <= MAX_NAMES or len(set(names)) != len(names) or not all(map(ticker, names)):
            raise ValueError("invalid cohort membership")
        through, dates = date.fromisoformat(row["through"]), []
        while through < min(frozen.date()+timedelta(days=FOLLOW_UP), now.date()) and len(dates) < 5:
            through += timedelta(days=1)
            session = get_trading_session(through)
            if session and session.market_close + timedelta(minutes=30) > now:
                through -= timedelta(days=1)
                break
            if session:
                dates.append(session)
        if len(dates) == 5 or dates and through >= frozen.date() + timedelta(days=FOLLOW_UP):
            interval = (int(dates[0].market_open.replace(hour=4, minute=0).timestamp()),
                        int(dates[-1].market_close.timestamp()))
            with db:
                _jobs(db, names, [interval], 3, "follow_up")
                db.execute("UPDATE cohorts SET through=? WHERE day=?", (through.isoformat(), row["day"]))
            pending += len(names)
        periods = windows(frozen, 180)
        cursor = row["cursor"]
        if cursor < len(periods) and pending < MAX_PENDING:
            with db:
                _jobs(db, names, [periods[cursor]], 4, "retrospective")
                db.execute("UPDATE cohorts SET cursor=cursor+1 WHERE day=?", (row["day"],))
            pending += len(names)


def _summary(db):
    rows = list(db.execute("""SELECT p.* FROM probes p JOIN current_inputs ON id=input"""))
    counts = dict(db.execute("SELECT state,count(*) FROM jobs GROUP BY state"))
    gate = db.execute("SELECT status FROM gate WHERE id=1").fetchone()
    return dict(
        priority_pairs=dict(Counter(r["side"] for r in rows if r["priority"] == 0)),
        unknown_pairs=sum(r["priority"] < 2 for r in rows), candidate_pairs=len(rows),
        initial_evidence=dict(Counter(r["evidence"] for r in rows)),
        initial_intraday=dict(Counter(r["path"].split("/")[0] for r in rows)),
        initial_premarket=dict(Counter(r["path"].split("/")[-1] for r in rows)),
        priority_work=dict(db.execute("SELECT state,count(*) FROM jobs WHERE priority=0 GROUP BY state")),
        dates=db.execute("SELECT count(*) FROM current_inputs WHERE source='scan' AND observed>0").fetchone()[0],
        tickers=db.execute("SELECT count(DISTINCT symbol) FROM seen JOIN current_inputs ON id=input").fetchone()[0],
        cohorts=db.execute("SELECT count(*) FROM cohorts").fetchone()[0], jobs=counts,
        sources=dict(db.execute("SELECT source,count(*) FROM pages GROUP BY source")),
        listings=db.execute("SELECT count(*) FROM facts WHERE kind='listing'").fetchone()[0],
        bars=db.execute("SELECT coalesce(sum(n),0) FROM pages").fetchone()[0],
        bytes=db.execute("PRAGMA page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0],
        max_bytes=MAX_BYTES,
        collection=gate[0] if gate else "idle")


@replay_calendar()
def refresh(webull: Path, data: Path, now: datetime, *, deadline: float):
    report = dict(status="indexed", rules=RULES, promotion_eligible=False, indexed=0, invalid=0)
    if now.tzinfo is None:
        raise ValueError("aware time required")
    now = now.astimezone(EASTERN)
    if not off_hours(now):
        return {**report, "status": "deferred_for_trading"}
    if monotonic() >= deadline:
        return {**report, "status": "partial"}

    def check():
        if monotonic() >= deadline:
            raise TimeoutError()

    with database(webull, write=True, create=True) as db:
        try:
            _index(webull, db, data, now, check, report)
            check()
            _freeze(webull, db, now)
            _advance(db, now, check)
        except TimeoutError:
            report["status"] = "partial"
        report.update(_summary(db))
    return report


def _gate(db, status, until):
    db.execute("INSERT OR REPLACE INTO gate VALUES(1,?,?)", (until, status))


def _finish(db, job, state, *, solo=False):
    db.execute("""UPDATE jobs SET state=?,tries=tries+1,solo=? WHERE symbol=? AND lo=? AND hi=?""",
               (state, int(solo), job["symbol"], job["lo"], job["hi"]))


def _error(db, jobs, error):
    code = str(getattr(error, "http_status", getattr(error, "status_code", "")))
    message = str(error).upper()
    if code in ("401", "403") or any(f"HTTP STATUS: {c}" in message for c in (401, 403)):
        return "permission_blocked"
    if is_rate_limit_error(error):
        return "rate_limited"
    invalid = _invalid_symbols(error, [job["symbol"] for job in jobs])
    for job in jobs:
        if invalid:
            if job["symbol"] in invalid:
                db.execute("UPDATE jobs SET state='invalid_symbol' WHERE symbol=? AND state='pending'", (job["symbol"],))
        elif code == "417" or "HTTP STATUS: 417" in message:
            _finish(db, job, "pending" if len(jobs) > 1 else "provider_rejection", solo=True)
        else:
            _finish(db, job, "pending" if job["tries"] < 2 else "retry_exhausted", solo=job["solo"])
    return "retry"


def _record(db, now, jobs, payload):
    groups = payload.get("result") if isinstance(payload, dict) else payload
    names = {j["symbol"] for j in jobs}
    if (isinstance(payload, dict) and _unusable(payload, False) or not isinstance(groups, list)
            or any(not isinstance(g, dict) or g.get("symbol") not in names for g in groups)
            or len({g["symbol"] for g in groups}) != len(groups)):
        raise ValueError("ambiguous history response")
    data = {g["symbol"]: g for g in groups}
    for job in jobs:
        symbol = job["symbol"]
        if symbol not in data:
            _finish(db, job, "missing_series")
            continue
        try:
            raw, count = _encode(data[symbol], symbol, job["lo"], job["hi"], now)
            if not count:
                _finish(db, job, "empty")
                continue
            days_by_date = defaultdict(list)
            for bar in json.loads(gzip.decompress(raw))["ohlcv"]:
                when = datetime.fromtimestamp(bar[0], EASTERN)
                session = get_trading_session(when.date())
                if session and when < session.market_close:
                    days_by_date[when.date().isoformat()].append(bar)
            for day, bars in days_by_date.items():
                save_page(db, symbol, day, bars, SOURCE, now)
            _finish(db, job, "recorded" if days_by_date else "empty")
        except (KeyError, ValueError, TypeError, OverflowError):
            _finish(db, job, "invalid_series")
    return "collected"


@replay_calendar()
def tick(webull, now, get_bars):
    """Reserve one slot before I/O. Avoid holding SQLite locks through network waits."""
    if not (webull / NAME).is_file() or (webull / "backfill.pause").exists() or not off_hours(now):
        return None
    if (webull / NAME).stat().st_size + 4*1024**2 > MAX_BYTES:
        return None
    for path in (webull / "backfill.json", webull / "tracking" / "backfill.json"):
        if path.exists():
            if path.is_symlink() or path.stat().st_size > MAX_RECORD_BYTES:
                return None
            state = json.loads(path.read_bytes())
            if state.get("status") not in ("finished", "finished_with_gaps") or state.get("jobs"):
                return None
    with database(webull, write=True) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            gate = db.execute("SELECT * FROM gate WHERE id=1").fetchone()
            if gate and (gate["status"] == "permission_blocked" or gate["until"] > now.timestamp()):
                return None
            db.execute("UPDATE jobs SET state='outside_provider_horizon' WHERE state='pending' AND hi<?",
                       (now.timestamp()-180*86400,))
            first = db.execute("""SELECT * FROM jobs WHERE state='pending'
                ORDER BY priority,hi,lo LIMIT 1""").fetchone()
            if not first:
                return None
            # Keep the last quarter of the bounded archive for scan repairs and
            # newly recorded sessions when the broader rolling study fills up.
            if first["priority"] > 2 and (webull / NAME).stat().st_size > MAX_BYTES * 3 // 4:
                _gate(db, "reserved_for_scans", now.timestamp()+60)
                return None
            lo, hi = first["lo"], first["hi"]
            if not 0 < lo < hi <= now.timestamp() or hi-lo > 21*86400:
                raise ValueError("invalid repair interval")
            jobs = [first] if first["solo"] else list(db.execute("""SELECT * FROM jobs
                WHERE state='pending' AND priority=? AND hi=? AND lo=? AND solo=0 LIMIT ?""",
                (first["priority"], hi, lo, BATCH)))
            names = [j["symbol"] for j in jobs]
            if not names or not all(map(ticker, names)):
                raise ValueError("invalid repair tickers")
            _gate(db, "requested", now.timestamp()+60)
        try:
            response = get_bars(names, US_STOCK_CATEGORY, "M5", count=PAGE, real_time_required=False,
                                trading_sessions=["PRE", "RTH"], end_time=hi*1000)
            if int(response.status_code) != 200:
                raise RuntimeError(f"HTTP Status: {int(response.status_code)}")
            payload = response.json()
            with db:
                status = _record(db, now, jobs, payload)
                _gate(db, status, now.timestamp()+60)
        except Exception as error:
            with db:
                status = _error(db, jobs, error)
                _gate(db, status, now.timestamp()+300)
        return dict(source="history_recovery", status=status, origin=first["origin"],
                    names=len(names), promotion_eligible=False)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Verify, back up or import explicitly authorized local history")
    parser.add_argument("--root", type=Path, default=Path("research/webull"))
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--verify", action="store_true")
    action.add_argument("--backup", type=Path)
    action.add_argument("--provider", type=Path)
    parser.add_argument("--sha256")
    args = parser.parse_args()
    if args.provider:
        if not args.sha256:
            parser.error("provider imports require --sha256")
        result = import_provider(args.root, args.provider, now=datetime.now(EASTERN), checksum=args.sha256)
    elif args.backup:
        result = backup(args.root, args.backup)
    else:
        result = verify(args.root / NAME)
    print(json.dumps(result))
