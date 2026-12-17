"""Delayed, read-only Alpaca SIP tick tapes for the isolated research process.

The single-stock v2 quotes and trades endpoints both paginate. Commit each
validated page together with its successor token. A tape is available only after
both token chains end. Exhausting pagination does not establish execution,
continuous coverage, borrow, or when a historical correction was first known.
"""
from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from heapq import merge
from http.client import HTTPException, HTTPSConnection
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import time
from typing import Iterator
from urllib.parse import urlencode
import zlib

from .schedule import TradingSession, get_trading_session

_PATH = "alpaca-v1.sqlite3"
_LIMIT = 10_000
_MAX_PAGE = 4 * 1024**2
_MAX_PAGES = 512  # per stream and ticker-day
_MAX_FILE = 768 * 1024**2
_RESERVE = 2 * 1024**3
_STEP = .5  # at most 120 requests/minute across successive collector calls
_KINDS = ("trades", "quotes")
_NS = 1_000_000_000
_TIMESTAMP = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:[0-5]\d)")


def available() -> bool:
    return all(os.environ.get(k, "").strip() for k in ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY"))


def _session(day: date, symbol: str) -> TradingSession:
    if type(day) is not date or not isinstance(symbol, str) or not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,19}", symbol):
        raise ValueError("invalid tick tape identity")
    session = get_trading_session(day)
    if session is None:
        raise ValueError("no regular session")
    return session


def _key(session: TradingSession, symbol: str) -> str:
    # A calendar correction must invalidate a prior tape for different hours.
    return f"{symbol}|{session.market_open.isoformat()}|{session.market_close.isoformat()}"


def _database(root: Path, *, write: bool = False) -> sqlite3.Connection:
    path = root / _PATH
    if root.is_symlink() or path.is_symlink():
        raise ValueError("unsafe tick archive")
    if write:
        root.mkdir(parents=True, exist_ok=True)
    mode = "rwc" if write else "ro"
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode, uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA trusted_schema=OFF")
    if write:
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        db.execute(f"PRAGMA max_page_count={_MAX_FILE // page_size}")
        db.execute("""CREATE TABLE IF NOT EXISTS pages (
            tape TEXT, kind TEXT, seq INTEGER, source TEXT, token TEXT, tail INTEGER,
            seen INTEGER, usable INTEGER, digest TEXT, body BLOB,
            PRIMARY KEY(tape,kind,seq), UNIQUE(tape,kind,token))""")
        db.execute("CREATE TABLE IF NOT EXISTS retry (id INTEGER PRIMARY KEY, until REAL)")
    return db


def _pages(db, tape, kind):
    return list(db.execute("""SELECT seq, source, token, tail, seen, usable, digest FROM pages
                              WHERE tape=? AND kind=? ORDER BY seq""", (tape, kind)))


def _inventory(db, tape):
    report = {"status": "missing", "promotion_eligible": False, "pages": 0}
    pending = []
    sources = set()
    digest = sha256(f"alpaca-v1|{tape}".encode())
    for kind in _KINDS:
        pages = _pages(db, tape, kind)
        if any(r["seq"] != i or (r["token"] is None and i < len(pages)-1) for i, r in enumerate(pages)):
            raise ValueError("broken tick page chain")
        sources.update(r["source"] for r in pages)
        for row in pages:
            digest.update(f"|{kind}|{row['seq']}|{row['source']}|{row['digest']}".encode())
        report["pages"] += len(pages)
        report[kind] = sum(r["usable"] for r in pages)
        report[kind + "_raw"] = sum(r["seen"] for r in pages)
        if not pages or pages[-1]["token"] is not None:
            pending.append((len(pages), kind))
    if len(sources) > 1:
        raise ValueError("mixed tick sources")
    report["source"] = next(iter(sources), None)
    if not pending:
        report["status"] = "complete" if all(report[k] for k in _KINDS) else "empty"
        if report["status"] == "complete":
            report["digest"] = digest.hexdigest()
    elif report["pages"]:
        report["status"] = "partial"
    return report, min(pending)[1] if pending else None


def inventory(root: Path, day: date, symbol: str) -> dict:
    try:
        tape = _key(_session(day, symbol), symbol)
        if not (root / _PATH).is_file():
            return {"status": "missing", "promotion_eligible": False}
        with closing(_database(root)) as db:
            return _inventory(db, tape)[0]
    except (sqlite3.Error, OSError, ValueError):
        return {"status": "invalid", "promotion_eligible": False}


def complete(root: Path, day: date, symbol: str) -> bool:
    return inventory(root, day, symbol)["status"] == "complete"


def _request(session, symbol, kind, token):
    # No redirect handling, trading client, configurable host or credential in the URL.
    params = dict(start=session.market_open.isoformat(),
                  end=(session.market_close - timedelta(seconds=1)).astimezone(timezone.utc)
                  .strftime("%Y-%m-%dT%H:%M:%S.999999999Z"),
                  limit=_LIMIT, sort="asc", feed="sip", asof="-", currency="USD")
    if token:
        params["page_token"] = token
    with closing(HTTPSConnection("data.alpaca.markets", timeout=6)) as conn:
        conn.request("GET", f"/v2/stocks/{symbol}/{kind}?" + urlencode(params), headers={
            "APCA-API-KEY-ID": os.environ["APCA_API_KEY_ID"],
            "APCA-API-SECRET-KEY": os.environ["APCA_API_SECRET_KEY"],
        })
        response = conn.getresponse()
        if response.status != 200:
            return response.status, b""
        return 200, response.read(_MAX_PAGE + 1)


def _ns(stamp: str) -> int:
    match = _TIMESTAMP.fullmatch(stamp)
    if not match or stamp.endswith("-00:00"):
        raise ValueError("expected aware tick timestamp")
    seconds, fraction, offset = match.groups()
    whole = datetime.fromisoformat(seconds + offset.replace("Z", "+00:00"))
    return int(whole.timestamp()) * _NS + int((fraction or "").ljust(9, "0"))


def _row(r, kind, symbol, scale):
    if (not isinstance(r, dict) or r.get("S", symbol) != symbol or r.get("symbol", symbol) != symbol
            or r.get("feed", "sip") != "sip" or r.get("currency", "USD") != "USD"
            or r.get("z") not in ("A", "B", "C") or r.get("T", kind[0]) != kind[0]
            or r.get("synthetic", False) is not False or r.get("inferred", False) is not False):
        raise ValueError("foreign tick")
    ns = _ns(r["t"])
    flags = r["c"]
    if not isinstance(flags, list) or any(type(c) is not str or len(c) != 1 for c in flags):
        raise ValueError("invalid tick conditions")
    quote = kind == "quotes"
    prices = [r["bp"], r["ap"]] if quote else [r["p"]]
    sizes = [r["bs"], r["as"]] if quote else [r["s"]]
    if (not all(type(p) in (int, float) and math.isfinite(p) and p >= 0 for p in prices)
            or not all(type(n) is int and 0 <= n < 2**63 for n in sizes)):
        raise ValueError("invalid price or size")
    # Keep source conditions in the page. Only ordinary two-sided books and
    # sale-eligible prices can drive a hypothetical touch or fill.
    if quote:
        usable = all(prices + sizes) and prices[0] <= prices[1] and set(flags) <= {"R", " "}
        sizes = [n * scale for n in sizes]
    else:
        usable = all(prices + sizes) and set(flags) <= {"@", " ", "F", "O", "5", "6", "X"}
    return [ns, r["t"], flags, usable, *prices, *sizes]


def _digest(tape, kind, seq, body):
    return sha256(f"{tape}|{kind}|{seq}|".encode() + body).hexdigest()


def _append(db, session, symbol, kind, raw, source):
    tape = _key(session, symbol)
    prior = _pages(db, tape, kind)
    if (len(raw) > _MAX_PAGE or len(prior) >= _MAX_PAGES or prior and prior[-1]["token"] is None):
        raise ValueError("invalid page boundary")
    page = json.loads(raw)
    expected = prior[-1]["token"] if prior else None
    if (not isinstance(page, dict) or page["symbol"] != symbol or page.get("currency", "USD") != "USD"
            or page.get("synthetic", False) is not False or page.get("inferred", False) is not False
            or page.get("feed", "sip") != "sip" or page.get("page_token", expected) != expected
            or not isinstance(page[kind], list) or len(page[kind]) > _LIMIT):
        raise ValueError("incorrect tick page")
    token = page["next_page_token"]
    if token is not None and (not isinstance(token, str) or not 0 < len(token) <= 2048
                              or not page[kind] or any(p["token"] == token for p in prior)):
        raise ValueError("invalid pagination")
    minimum = prior[-1]["tail"] if prior else int(session.market_open.timestamp()) * _NS
    cutoff = int(session.market_close.timestamp()) * _NS
    # CTA/UTP changed the units of displayed sizes on 2025-11-03.
    scale = 100 if session.session_date < date(2025, 11, 3) else 1
    rows = []
    for item in page[kind]:
        row = _row(item, kind, symbol, scale)
        if not minimum <= row[0] < cutoff:
            raise ValueError("nonchronological or out of session tick")
        minimum = row[0]
        rows.append(row)
    data = json.dumps(rows, separators=(",", ":"), allow_nan=False).encode()
    if len(data) > _MAX_PAGE:
        raise ValueError("oversized ticks")
    body = zlib.compress(data, 2)
    db.execute("INSERT INTO pages VALUES (?,?,?,?,?,?,?,?,?,?)",
               (tape, kind, len(prior), source, token, minimum, len(rows), sum(r[3] for r in rows),
                _digest(tape, kind, len(prior), body), body))


def _status(status, requests=0, prior=None):
    return {**(prior or {}), "status": status, "requests": requests, "promotion_eligible": False}


def _ready(session):
    return datetime.now(timezone.utc) >= session.market_close + timedelta(minutes=20)


def collect(root: Path, day: date, symbol: str, *, max_requests: int = 5) -> dict:
    """Make a bounded number of delayed SIP GETs. Resume only a matching API download."""
    count = 0
    try:
        if type(max_requests) is not int or not 1 <= max_requests <= 100:
            raise ValueError("invalid request budget")
        session = _session(day, symbol)
        tape = _key(session, symbol)
        if not _ready(session):
            return _status("not_ready")
        if not available():
            prior = inventory(root, day, symbol)
            if prior["status"] in ("complete", "empty", "invalid"):
                return {**prior, "requests": 0}
            return _status("missing_credentials", prior=prior)
        with closing(_database(root, write=True)) as db:
            while True:
                report, kind = _inventory(db, tape)
                if not kind or count == max_requests:
                    return {**report, "requests": count}
                if report["source"] not in (None, "alpaca_sip"):
                    return _status("invalid", count, report)
                pages = _pages(db, tape, kind)
                if (len(pages) >= _MAX_PAGES or shutil.disk_usage(root).free < _RESERVE
                        or (root / _PATH).stat().st_size + _MAX_PAGE > _MAX_FILE):
                    return _status("storage_blocked", count, report)
                # Reserve the slot before calling the network. Do not hold a
                # database transaction while waiting for the provider.
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    delay = db.execute("SELECT COALESCE(MAX(until),0) FROM retry").fetchone()[0] - time.time()
                    if delay > _STEP:
                        return _status("rate_limited", count, report)
                    if delay > 0:
                        time.sleep(delay)
                    db.execute("REPLACE INTO retry VALUES(1,?)", (time.time() + _STEP,))
                count += 1
                try:
                    code, raw = _request(session, symbol, kind, pages[-1]["token"] if pages else None)
                except (HTTPException, OSError):
                    return _status("retry", count, report)
                if code == 429:
                    with db:
                        db.execute("REPLACE INTO retry VALUES(1,?)", (time.time() + 60,))
                    return _status("rate_limited", count, report)
                if code != 200:
                    status = "permission_blocked" if code in (401, 403) else "retry" if code >= 500 else "invalid"
                    return _status(status, count, report)
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    if _pages(db, tape, kind) != pages:
                        return _status("retry", count)
                    _append(db, session, symbol, kind, raw, "alpaca_sip")
    except (sqlite3.Error, OSError):
        return _status("storage_blocked", count)
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return _status("invalid", count)


def import_files(root: Path, day: date, symbol: str, quotes: Path, trades: Path) -> dict:
    """Import a complete pair of single-symbol Alpaca response JSONL files atomically.

    Include each response page, in order, with its next_page_token. Externally
    supplied data remains explicitly unverified and cannot replace another tape.
    """
    try:
        session = _session(day, symbol)
        if not _ready(session):
            return _status("not_ready")
        tape = _key(session, symbol)
        with closing(_database(root, write=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if _inventory(db, tape)[0]["pages"]:
                return _status("exists")
            for kind, path in (("quotes", quotes), ("trades", trades)):
                if path.is_symlink() or not path.is_file():
                    raise ValueError("invalid tick input")
                with path.open("rb") as handle:
                    while raw := handle.readline(_MAX_PAGE + 1):
                        if shutil.disk_usage(root).free < _RESERVE:
                            raise OSError("disk reserve")
                        _append(db, session, symbol, kind, raw, "alpaca_file_unverified")
            report, pending = _inventory(db, tape)
            if pending:
                raise ValueError("unfinished imported tape")
            return {**report, "requests": 0}
    except (sqlite3.Error, OSError):
        return _status("storage_blocked")
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return _status("invalid")


def _stream(db, tape, kind, symbol):
    for page in db.execute("SELECT body, source FROM pages WHERE tape=? AND kind=? ORDER BY seq", (tape, kind)):
        decoder = zlib.decompressobj()
        raw = decoder.decompress(page["body"], _MAX_PAGE + 1)
        if not decoder.eof or decoder.unused_data or len(raw) > _MAX_PAGE:
            raise ValueError("invalid tick page")
        for ns, stamp, flags, usable, *values in json.loads(raw):
            if usable:
                names = ("price", "volume") if kind == "trades" else ("bid", "ask", "bid_volume", "ask_volume")
                yield {"time": stamp, "timestamp_ns": ns, "symbol": symbol, "type": kind[:-1],
                       "conditions": flags, "source": page["source"], **dict(zip(names, values))}


def events(root: Path, day: date, symbol: str) -> Iterator[dict]:
    """Merge pages in original nanosecond order. A trade wins equal-time ties."""
    if not complete(root, day, symbol):
        return
    tape = _key(_session(day, symbol), symbol)
    with closing(_database(root)) as db:
        # Check all compressed pages before the caller sees even the opening book.
        for r in db.execute("SELECT kind, seq, digest, body FROM pages WHERE tape=?", (tape,)):
            if r["digest"] != _digest(tape, r["kind"], r["seq"], r["body"]):
                raise ValueError("tick page checksum mismatch")
        streams = (_stream(db, tape, kind, symbol) for kind in _KINDS)
        yield from merge(*streams, key=lambda r: r["timestamp_ns"])
