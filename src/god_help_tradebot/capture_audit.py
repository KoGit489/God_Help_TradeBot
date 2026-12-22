"""Paper observer diagnostics. Never create an order or authorize a promotion."""
from __future__ import annotations

from base64 import b64decode, b64encode
from collections import Counter, defaultdict
from datetime import date, timedelta
from hashlib import sha256
import gzip
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile
from time import monotonic
from zlib import error as CompressionError

from .alternative_capture import RULES as GAP_RULES, SOURCES, _append
from .borrow_evidence import availability
from .capture_health import gap_path
from .execution_evidence import fresh, observed_borrow, source_time
from .historical_inputs import valid_symbol
from .locked_validation import _load, _seal
from .schedule import EASTERN, get_trading_session
from .shadow_capture import FREE_FLOOR

LIMIT = 4 * 1024**2
ROOT_LIMIT = 512 * 1024**2
ERRORS = (ValueError, KeyError, AttributeError, TypeError, OSError, ArithmeticError, RecursionError,
          EOFError, CompressionError)


def _safe(data, *parts):
    path = Path(data)
    for part in ("", *parts):
        path /= part
        if path.is_symlink():
            raise ValueError("unsafe observation path")
    return path


def heartbeat(data, now, status, **metrics):
    """Replace only a small, disposable status file. Never truncate an observation."""
    path = _safe(data, "learning", "writer.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf8") as out:
        tmp = Path(out.name)
        try:
            json.dump(dict(time=now.isoformat(), status=status, promotion_eligible=False, **metrics),
                      out, allow_nan=False)
            out.close()
            os.replace(tmp, path)
        finally:
            out.close()
            tmp.unlink(missing_ok=True)


def writer_boundary(data, when, event, symbols=()):
    """Separate quota and file from the potentially full observation journal."""
    path = _safe(data, "learning", "health", f"{when.astimezone(EASTERN).date()}.jsonl")
    _append(path, dict(time=when.isoformat(), event=event, cause="auxiliary_writer",
                       symbols=sorted(set(symbols)), count=1))


def _writer_gaps(data, session):
    path = _safe(data, "learning", "health", f"{session.session_date}.jsonl")
    if not path.exists():
        return []
    if not 0 < path.stat().st_size <= 1024**2:
        raise ValueError("invalid writer marker size")
    gaps = []
    start = symbols = None
    with path.open("rb") as handle:
        for line in handle:
            if not line.endswith(b"\n"):
                raise ValueError("truncated writer gap")
            row = json.loads(line)
            when = source_time(row.get("time"))
            names = row.get("symbols")
            if (not when or when.astimezone(EASTERN).date() != session.session_date
                    or row.get("rules") != GAP_RULES or row.get("promotion_eligible") is not False
                    or row.get("cause") != "auxiliary_writer" or row.get("event") not in ("gap", "resumed")
                    or not isinstance(names, list) or len(names) > 64
                    or any(not valid_symbol(s) or len(s) > 20 for s in names)):
                raise ValueError("invalid writer gap")
            if row["event"] == "gap":
                if start is not None:
                    # More than one failed attempt. A missing scope means all names.
                    start = min(start, when)
                    symbols = symbols.union(names) if symbols and names else set()
                else:
                    start, symbols = when, set(names)
            elif start:
                if when < start:
                    raise ValueError("invalid writer clock")
                gaps.append((start, when, symbols))
                start = symbols = None
    if start:
        gaps.append((start, session.market_close, symbols))
    return gaps


def health(data, now):
    """Independent reader. A fresh heartbeat alone does not prove a journal is growing."""
    local = now.astimezone(EASTERN)
    session = get_trading_session(local.date())
    active = bool(session and session.market_open + timedelta(minutes=4) <= local < session.market_close)
    issues = []
    report = dict(status="ok" if active else "idle", issues=issues, promotion_eligible=False)
    try:
        path = _safe(data, "learning", "writer.json")
        journal = _safe(data, "learning", f"{local.date()}.jsonl")
        if path.exists():
            if path.stat().st_size > 16384:
                raise ValueError("oversize heartbeat")
            row = json.loads(path.read_bytes())
            stamp = source_time(row["time"])
            if not stamp or row["promotion_eligible"] is not False:
                raise ValueError("bad heartbeat")
            if stamp.astimezone(EASTERN).date() == local.date():
                report["writer"] = row["status"]
                report["last_beat"] = stamp.isoformat()
                if row["status"] != "ok":
                    issues.append("writer_" + row["status"])
                if row.get("dropped", 0):
                    issues.append("stream_overflow")
                if active and not fresh(stamp, local, 75):
                    issues.append("writer_stalled")
        if active:
            if "last_beat" not in report:
                issues.append("writer_missing")
            if not journal.is_file() or not journal.stat().st_size:
                issues.append("journal_missing")
            else:
                age = local.timestamp() - journal.stat().st_mtime
                if not -5 <= age <= 75:
                    issues.append("journal_stalled")
            if gap_path(data, local.date()).exists():
                issues.append("shadow_gap")
        if path.parent.exists():
            total = sum(p.stat().st_size for p in path.parent.glob("*.jsonl") if not p.is_symlink())
            report["journal_bytes"] = total
            if total >= ROOT_LIMIT * .9:
                issues.append("journal_capacity")
            if shutil.disk_usage(path.parent).free < FREE_FLOOR:
                issues.append("low_space")
    except ERRORS:
        issues.append("unreadable_capture")
    if issues:
        report["status"] = "degraded"
    return report


def archive(data, now, *, deadline=float("inf")):
    """Seal up to three closed journals per pass, and rotate checks of older copies.

    Monthly partitions are independent of the mutable writer. Original files
    remain in place for existing readers and their historical fingerprints.
    """
    local = now.astimezone(EASTERN)
    report = dict(status="ok", verified=0, created=0, promotion_eligible=False)
    try:
        folder = _safe(data, "learning")
        available = []
        for p in sorted(folder.glob("????-??-??.jsonl")):
            if monotonic() >= deadline:
                return dict(report, status="processing")
            day = date.fromisoformat(p.stem)
            if day >= local.date() or day.isoformat() != p.stem:
                continue
            src = _safe(folder, p.name)
            dest = _safe(folder, "archive", p.stem[:7], p.stem + ".json")
            available.append((src, dest))
        if not available:
            return report
        pending = [(s, d) for s, d in available if not d.exists()]
        # Vary the check even if the scheduler runs at exactly the same minute every day.
        check = available[(local.date().toordinal() + local.hour) % len(available)]
        for src, dest in dict.fromkeys([*pending[:3], check]):
            if monotonic() >= deadline:
                return dict(report, status="processing")
            if not 0 < src.stat().st_size <= LIMIT:
                raise ValueError("invalid journal size")
            raw = src.read_bytes()
            if not raw.endswith(b"\n"):
                raise ValueError("truncated journal")
            if not dest.exists():
                if shutil.disk_usage(folder).free < FREE_FLOOR + 2 * LIMIT:
                    return dict(report, status="low_space")
                body = b64encode(gzip.compress(raw, compresslevel=3, mtime=0)).decode("ascii")
                _seal(dest, dict(day=src.stem, sha256=sha256(raw).hexdigest(), gzip_base64=body,
                                 promotion_eligible=False))
                report["created"] += 1
            if dest.stat().st_size > LIMIT * 2:
                raise ValueError("oversize archive")
            entry = _load(dest)
            with gzip.GzipFile(fileobj=BytesIO(b64decode(entry["gzip_base64"], validate=True))) as stream:
                if (entry["promotion_eligible"] is not False or entry["day"] != src.stem
                        or entry["sha256"] != sha256(raw).hexdigest() or stream.read(LIMIT + 1) != raw
                        or src.read_bytes() != raw):
                    raise ValueError("archive changed")
            report["verified"] += 1
        report["pending"] = len(pending) - report["created"]
    except ERRORS as error:
        report.update(status="invalid", error=type(error).__name__)
    return report


def scoped_gaps(data, session):
    """Only explicitly independent comparison failures can be ignored.

    Unscoped, malformed and truncated markers always veto auxiliary recovery.
    A known fallback cut-off can only affect paths still open then.
    """
    cutoffs = _writer_gaps(data, session)
    path = _safe(data, "shadow", "health", f"{session.session_date}.jsonl")
    if not path.exists():
        return cutoffs
    if not 0 < path.stat().st_size <= 1024**2:
        return None
    with path.open("rb") as handle:
        for line in handle:
            if not line.endswith(b"\n"):
                return None
            event = json.loads(line)
            stamp = source_time(event.get("time"))
            if (event.get("rules") != GAP_RULES or event.get("promotion_eligible") is not False
                    or type(event.get("count")) is not int or event["count"] < 1
                    or not stamp or stamp.astimezone(EASTERN).date() != session.session_date):
                return None
            pair = event.get("event"), event.get("cause")
            if pair == ("gap", "comparison"):
                continue
            if pair == ("stopped", "fallback_day_limit"):
                cutoffs.append((stamp, session.market_close, set()))
            else:
                return None
    return cutoffs


class Delivery:
    """Read-only receipts. Missing messages never imply an exchange halt or a locate."""
    def __init__(self, roster, session, cutoffs):
        self.session = session
        self.names = {symbol for _, symbol in roster}
        self.shorts = {symbol for side, symbol in roster if side == "short"}
        self.due = {key: source_time(row["time"]) for key, row in roster.items()}
        self.first = {}
        self.stream = {}
        self.events = defaultdict(list)
        self.borrow = defaultdict(list)
        self.overflow = set()
        self.requests = {}
        self.cutoffs = list(cutoffs)
        self.gaps = defaultdict(list)
        self.watched = set()
        self.ack = set()
        self.barriers = Counter()
        self.details = []
        self.sources = defaultdict(Counter)

    def book(self, quote, when, source):
        for side in ("long", "short"):
            key = side, quote.symbol
            if key in self.due and self.due[key] <= quote.asof:
                self.first[key] = min(self.first.get(key, when), when)
                if source == SOURCES[0]:
                    self.stream[key] = min(self.stream.get(key, when), when)

    def _borrow(self, symbol, when, evidence):
        if symbol not in self.shorts:
            return
        observation = dict(time=when.isoformat(), **evidence)
        rows = self.borrow[symbol]
        if rows and observation == rows[-1]:
            return
        if len(rows) >= 64:
            self.overflow.add(symbol)
            # Never let routine profile refreshes hide a later broker denial,
            # submitted quantity or priced fill. Complete history stays on disk.
            for i, r in enumerate(rows):
                if r.get("profile") is True:
                    rows.pop(i)
                    break
            else:
                if evidence.get("profile"):
                    return
                rows.pop(0)
        rows.append(observation)

    def _short_facts(self, row, when, stream):
        for symbol, item in (row.get("borrow") or {}).items():
            if symbol not in self.shorts or not isinstance(item, dict):
                continue
            decision = observed_borrow(item, when)
            if decision is None or item.get("delayed", False) is not False:
                continue
            qty = item.get("permitted_quantity", item.get("quantity"))
            status = "allowed" if decision else "denied"
            if decision and qty is not None and (type(qty) is not int or qty <= 0):
                status = "unusable_quantity"
            self._borrow(symbol, when, dict(status=status,
                         permitted_quantity=qty if type(qty) is int and qty >= 0 else None,
                         asof=source_time(item["asof"]).isoformat(), expires_at=item.get("expires_at")))
        if stream != "primary":
            return
        for key in ("short_request", "short_fill"):
            item = row.get(key)
            if not isinstance(item, dict) or item.get("symbol") not in self.shorts:
                continue
            symbol, qty, token = item["symbol"], item.get("quantity"), item.get("token")
            if (not isinstance(token, str) or not 1 <= len(token) <= 64
                    or type(qty) is not int or qty <= 0):
                continue
            if key == "short_request" and len(self.requests) < 4096 and token not in self.requests:
                self.requests[token] = symbol, qty, when, 0
                self._borrow(symbol, when, dict(status="requested", requested_quantity=qty))
            elif key == "short_fill" and token in self.requests:
                name, limit, prior, confirmed = self.requests[token]
                if symbol == name and prior <= when and confirmed < qty <= limit:
                    self.requests[token] = name, limit, when, qty
                    self._borrow(symbol, when, dict(status="filled", filled_quantity=qty))

    def observe(self, stream, row, when):
        if stream in ("primary", "fallback"):
            self._short_facts(row, when, stream)
        if stream == "primary":
            for key in ("halted", "volatility_pauses", "provider_gaps"):
                names = row.get(key, [])
                if isinstance(names, list):
                    for name in self.names.intersection(names):
                        self.events[name].append((when, key))
        profiles = row.get("short_evidence")
        if stream == "main" and row.get("snapshot"):
            profiles = {row.get("symbol"): profiles}
        elif stream == "fallback" and row.get("picks"):
            profiles = {p.get("symbol"): p.get("short_evidence") for p in row["picks"]}
        if profiles and isinstance(profiles, dict) and stream != "supplemental":
            for symbol in self.shorts.intersection(profiles):
                fact = profiles[symbol]
                status = availability(fact, symbol, when)
                if status != "unknown":
                    self._borrow(symbol, when, dict(status=status, profile=True, asof=fact["asof"],
                                                     expires_at=fact["expires_at"]))
        if stream != "learning":
            return
        event = row.get("event")
        if event == "subscription":
            self.watched.update(self.names.intersection(row["watched"]))
            self.ack.update(self.names.intersection(row["acknowledged"]))
        if event == "barrier":
            for name in self.names.intersection(row["symbols"]):
                for crossing in row.get("crossings", ()):
                    self.barriers[name, crossing["tier"], crossing["side"]] += 1
        if event == "gap":
            for name in self.names.intersection(row["symbols"]):
                self.gaps[name].append(when)
        if event == "interruption" and row.get("symbol") in self.names:
            if row.get("kind") in ("halted", "volatility_pauses", "provider_gaps"):
                self.events[row["symbol"]].append((when, row["kind"]))

    def reason(self, candidate, result):
        start, symbol = source_time(candidate["time"]), candidate["symbol"]
        end = source_time(result.get("exit_time")) or self.session.market_close
        if any(start <= t <= end for t in self.gaps[symbol]) or any(
                lo <= end and start <= hi and (not names or symbol in names) for lo, hi, names in self.cutoffs):
            return "recorder_gap"
        for stamp, kind in self.events[symbol]:
            if start <= stamp <= end:
                return kind
        return None

    def finish(self, candidate, result, label):
        side, symbol = candidate["side"], candidate["symbol"]
        key = side, symbol
        def wait(stamps):
            return (stamps[key] - self.due[key]).total_seconds() if key in stamps else None
        streams = candidate.get("discovery_sources") or ["unattributed"]
        for source in streams:
            self.sources[source].update(offered=1, measured=int(label["outcome"] != "unmeasured"),
                                        stream_received=int(key in self.stream), targets=int(label["outcome"] == "target"))
        delivery = ("delivered" if key in self.stream else "ack_only" if symbol in self.ack
                    else "unconfirmed" if symbol in self.watched or candidate.get("watched") else "unknown")
        interrupted = dict(Counter(kind for _, kind in self.events[symbol]))
        if not interrupted and result["max_book_gap_seconds"] > 30:
            interrupted["missing_books_unknown_cause"] = 1
        self.details.append(dict(side=side, symbol=symbol, subscription=delivery,
                                 first_book_seconds=wait(self.first), first_stream_seconds=wait(self.stream),
                                 barrier_events=self.barriers[symbol, candidate["tier"], side], outcome=label["outcome"],
                                 missing_reason=label["attrition"], max_gap_seconds=result["max_book_gap_seconds"],
                                 interruptions=interrupted))

    def report(self):
        return dict(candidates=self.details, by_source=dict(self.sources),
                    borrow={s: sorted(rows, key=lambda r: r["time"]) for s, rows in self.borrow.items()},
                    borrow_truncated=sorted(self.overflow), promotion_eligible=False)
