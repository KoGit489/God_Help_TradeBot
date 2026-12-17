"""One recent Webull trade-print page per symbol and Eastern session.

The endpoint has no historical cursor or unique trade IDs. Keep a single
snapshot rather than concatenating overlapping responses. Identical trades
within a page, including simultaneous prints, retain their multiplicity.
These prices cannot establish a book, fill, borrow or promotion.
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
import gzip
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
from tempfile import NamedTemporaryFile
from typing import Callable
import zlib

from .broker import US_STOCK_CATEGORY, is_rate_limit_error
from .schedule import EASTERN, OPENING_WINDOW, get_trading_session

LIMIT = 1000
MAX_BYTES = 256 * 1024**2
MIN_FREE = 2 * 1024**3
MAX_PAGE = 256 * 1024
SOURCE = {"source": "Webull OpenAPI", "endpoint": "get_tick", "category": US_STOCK_CATEGORY,
          "trading_session": "RTH", "requested": LIMIT, "version": 1, "promotion_eligible": False}
FIELDS = ("time", "price", "volume", "side", "trading_session")


def _json(value) -> bytes:
    return json.dumps(value, separators=(",", ":"), allow_nan=False).encode()


def _page(data: dict, symbol: str, now: datetime) -> tuple[dict, list]:
    if not isinstance(data, dict) or data.get("symbol") != symbol:
        raise ValueError("unexpected tick symbol")
    rows = data["result"]
    if not isinstance(rows, list) or len(rows) > LIMIT:
        raise ValueError("invalid tick page")
    if not rows:
        return {}, []
    instrument = data["instrument_id"]
    if not re.fullmatch(r"[A-Za-z0-9.-]{1,40}", str(instrument)) or type(instrument) not in (str, int):
        raise ValueError("invalid instrument")
    sessions = {}
    prints = []
    for row in rows:
        if (not isinstance(row, dict) or row.get("symbol", symbol) != symbol
                or row.get("instrument_id", instrument) != instrument):
            raise ValueError("mixed tick identity")
        if row.get("trading_session") != "RTH":
            continue
        if (not re.fullmatch(r"[0-9]{13}", str(row["time"]))
                or not re.fullmatch(r"[0-9]{1,14}(?:\.[0-9]{1,12})?", str(row["price"]))
                or not re.fullmatch(r"[0-9]{1,18}", str(row["volume"]))
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,12}", row["side"])
                or Decimal(str(row["price"])) <= 0 or int(row["volume"]) <= 0):
            raise ValueError("invalid trade print")
        stamp = datetime.fromtimestamp(int(row["time"]) / 1000, EASTERN)
        if stamp.date() not in sessions:
            sessions[stamp.date()] = get_trading_session(stamp.date())
        session = sessions[stamp.date()]
        if session and session.market_open <= stamp < session.market_close and stamp <= now:
            prints.append((stamp, {k: row[k] for k in FIELDS}))
    if not prints:
        raise ValueError("no regular-session prints")
    # Attribute a stale or thin tape to its actual day, never to the retrieval date.
    newest = max(t for t, _ in prints)
    session = sessions[newest.date()]
    selected = [(t, r) for t, r in prints if t.date() == newest.date()]
    oldest = min(t for t, _ in selected)
    return {
        **SOURCE, "symbol": symbol, "instrument_id": instrument, "asof_day": newest.date().isoformat(),
        "retrieved_at": now.isoformat(), "oldest": oldest.isoformat(), "newest": newest.isoformat(),
        "age_seconds": round(now.timestamp() - newest.timestamp(), 3),
        "span_seconds": (newest - oldest).total_seconds(), "received": len(rows), "prints": len(selected),
        "excluded": len(rows) - len(selected), "observed_minutes": len({(t.hour, t.minute) for t, _ in selected}),
        "opening_prints": sum(t < session.market_open + OPENING_WINDOW for t, _ in selected),
        "closing_prints": sum(t >= session.exit_time for t, _ in selected),
    }, [row for _, row in selected]


def _pages(directory: Path):
    for day in directory.glob("????-??-??"):
        if day.is_dir() and not day.is_symlink():
            yield from day.glob("*-RTH.json.gz")


def _read(path: Path) -> dict:
    if path.is_symlink() or path.stat().st_size > MAX_PAGE:
        raise ValueError("unsafe tick page")
    with gzip.open(path, "rb") as handle:
        raw = handle.read(MAX_PAGE + 1)
    if len(raw) > MAX_PAGE:
        raise ValueError("oversized tick page")
    page = json.loads(raw)
    meta, rows = page["metadata"], page["prints"]
    if (not isinstance(meta, dict) or any(meta.get(key) != value for key, value in SOURCE.items())
            or meta["asof_day"] != path.parent.name or path.name != f'{meta["symbol"]}-RTH.json.gz'
            or not isinstance(rows, list) or not 0 < len(rows) == meta["prints"] <= LIMIT
            or sha256(_json(rows)).hexdigest() != meta["sha256"]):
        raise ValueError("inconsistent tick archive")
    return meta


def collect(root: Path, symbol: str, get_tick: Callable, now: datetime) -> dict:
    """The caller controls scheduling and request spacing. Never log SDK errors or raw headers."""
    if not isinstance(symbol, str) or not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,19}", symbol) or now.utcoffset() is None:
        raise ValueError("invalid tick request")
    directory = root / "recent-ticks"
    result = {**SOURCE, "symbol": symbol, "prints": 0, "added_prints": 0}
    if root.is_symlink() or directory.is_symlink():
        return {**result, "status": "storage_blocked"}
    directory.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(directory).free < MIN_FREE + MAX_PAGE:
        return {**result, "status": "storage_blocked"}
    try:
        response = get_tick(symbol, US_STOCK_CATEGORY, count=str(LIMIT), trading_sessions=["RTH"])
    except Exception as error:
        status = str(getattr(error, "http_status", getattr(error, "status_code", "")))
        if is_rate_limit_error(error):
            status = "429"
        elif status == "200":
            status = "unavailable"
    else:
        status = str(getattr(response, "status_code", 200))
    if status != "200":
        reason = {"429": "rate_limited", "401": "permission_blocked", "403": "permission_blocked"}
        return {**result, "status": reason.get(status, "unavailable")}
    try:
        data = response if isinstance(response, dict) else response.json()
        meta, rows = _page(data, symbol, now.astimezone(EASTERN))
        if not rows:
            return {**result, "status": "empty"}
        meta["sha256"] = sha256(_json(rows)).hexdigest()
        path = directory / meta["asof_day"] / f"{symbol}-RTH.json.gz"
        if path.parent.is_symlink() or path.is_symlink():
            return {**result, "status": "storage_blocked"}
        previous = _read(path) if path.exists() else {}
        if previous:
            if previous["instrument_id"] != meta["instrument_id"]:
                return {**result, "status": "invalid"}
            if previous["sha256"] == meta["sha256"] or previous["newest"] > meta["newest"]:
                return {**previous, "status": "unchanged", "added_prints": 0}
        body = _json({"metadata": meta, "prints": rows})
        compressed = gzip.compress(body, compresslevel=2, mtime=0)
        used = sum(p.stat().st_size for p in _pages(directory) if p != path and not p.is_symlink())
        if len(body) > MAX_PAGE or used + len(compressed) > MAX_BYTES:
            return {**result, "status": "storage_blocked"}
        path.parent.mkdir(exist_ok=True)
        handle = NamedTemporaryFile(dir=path.parent, delete=False)
        temp = Path(handle.name)
        try:
            with handle:
                handle.write(compressed)
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
        return {**meta, "status": "recorded", "added_prints": max(0, len(rows) - previous.get("prints", 0))}
    except (KeyError, ValueError, TypeError, AttributeError, OSError, EOFError, zlib.error):
        return {**result, "status": "invalid"}


def summary(root: Path) -> dict:
    """Count retained symbol-day snapshots once. An observed span says nothing about gaps."""
    directory = root / "recent-ticks"
    totals = {**SOURCE, "pages": 0, "invalid_pages": 0, "prints": 0, "opening_prints": 0, "closing_prints": 0}
    if root.is_symlink() or directory.is_symlink():
        return {**totals, "status": "invalid"}
    symbols, days = set(), set()
    for path in _pages(directory):
        try:
            meta = _read(path)
            for key in ("prints", "opening_prints", "closing_prints"):
                totals[key] += meta[key]
            totals["pages"] += 1
            symbols.add(meta["symbol"])
            days.add(meta["asof_day"])
            totals["oldest"] = min(totals.get("oldest", meta["oldest"]), meta["oldest"])
            totals["newest"] = max(totals.get("newest", meta["newest"]), meta["newest"])
        except (KeyError, ValueError, TypeError, OSError, EOFError, zlib.error):
            totals["invalid_pages"] += 1
    status = "incomplete" if totals["invalid_pages"] else "recorded" if symbols else "empty"
    return {**totals, "status": status, "symbols": len(symbols), "days": len(days)}
