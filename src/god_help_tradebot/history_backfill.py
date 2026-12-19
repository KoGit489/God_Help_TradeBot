"""Resumable, off-hours Webull research. Only historical stock bar reads are issued.

Freeze the roster before pulling any outcomes. Walk backwards in eight-session
blocks, alternating sides within a batch and covering the full roster before
moving to older dates. The resulting prices do not constitute executable trades.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import date, datetime, timedelta, time
import gzip
from hashlib import sha256
import json
import logging
from pathlib import Path
import re
import shutil
from time import sleep
from typing import Callable

from .broker import US_STOCK_CATEGORY, WebullSandboxBroker, is_rate_limit_error, webull_error_code
from .historical_inputs import valid_symbol
from .history_roster import build_roster
from .orderflow import market_time
from .research import read_json, write_json
from .schedule import EASTERN, get_trading_session
from .selection_signals import INTERVAL, m5_bars

MAX_NAMES = 600
BATCH = 20
PAGE = 1200
SPACING = 3  # <=20 requests/minute, leaving room for other sandbox data requests
MAX_BYTES = 768 * 1024**2
MIN_FREE = 2 * 1024**3
VERSION = 1


def roster_hash(roster: list[dict]) -> str:
    return sha256(json.dumps(roster, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def tracked_through(state: dict) -> str | None:
    """A drained tracking window, including any named gaps. A requested end alone is insufficient."""
    if state.get("status") not in ("finished", "finished_with_gaps") or state.get("jobs") != []:
        return None
    # Before the separate completion cursor was added, finished manifests had only through.
    completed = state.get("completed_through", state.get("through"))
    if not completed or completed != state.get("through"):
        return None
    return date.fromisoformat(completed).isoformat()


def off_hours(now: datetime) -> bool:
    local = now.astimezone(EASTERN)
    session = get_trading_session(local.date())
    return (session is None or local < session.market_open - timedelta(hours=1)
            or local >= session.market_close + timedelta(minutes=30))


def windows(now: datetime, days: int) -> list[tuple[int, int]]:
    """At most 8 * (66 PRE + 78 RTH) = 1152 bars. Omit partial sessions."""
    local = now.astimezone(EASTERN)
    sessions = []
    for offset in range(days):
        day = local.date() - timedelta(days=offset)
        session = get_trading_session(day)
        if session and session.market_close + timedelta(minutes=20) <= local:
            sessions.append(session)
    return [(int(chunk[-1].market_open.replace(hour=4, minute=0).timestamp()),
             int(chunk[0].market_close.timestamp()))
            for i in range(0, len(sessions), 8) if (chunk := sessions[i:i+8])]


def _invalid_symbols(error: Exception, symbols: list[str]) -> set[str]:
    if webull_error_code(error) != "INVALID_SYMBOL":
        return set()
    # Only names explicitly identified in a bracketed list in this response.
    fields = re.findall(r"\[([^\]]+)\]", str(getattr(error, "error_msg", "")))
    return {s.strip() for field in fields for s in field.split(",")} & set(symbols)


def _encode(group: dict, symbol: str, start: int, end: int, now: datetime) -> tuple[bytes, int]:
    if group.get("symbol") != symbol:
        raise ValueError("wrong ticker")
    bars = m5_bars([group], symbol)
    rows = {}
    for bar in bars:
        stamp = market_time(bar.time)
        if stamp is None or stamp.second or stamp.microsecond or stamp.minute % 5:
            continue
        instant = int(stamp.timestamp())
        if not start <= instant < end or stamp + INTERVAL > now:
            continue
        if (not 0 < bar.low <= bar.open <= bar.high or not bar.low <= bar.close <= bar.high
                or bar.volume < 0 or stamp.time() < time(4) or stamp.time() >= time(16)):
            continue
        row = (instant, bar.open, bar.high, bar.low, bar.close, bar.volume)
        if rows.setdefault(instant, row) != row:
            raise ValueError("conflicting prints")
    if not rows:
        return b"", 0
    payload = {"source": "Webull OpenAPI", "version": VERSION, "adjustment": "unadjusted",
               "symbol": symbol, "timespan": "M5", "sessions": ["PRE", "RTH"],
               "retrieved_at": now.isoformat(), "start": start, "end": end,
               "ohlcv": [rows[t] for t in sorted(rows)]}
    return gzip.compress(json.dumps(payload, separators=(",", ":"), allow_nan=False).encode(),
                         compresslevel=2, mtime=0), len(rows)


class HistoricalBatch:
    """One writer per archive. A failed or interrupted request never advances its time window."""

    def __init__(self, root: Path, get_bars: Callable):
        self.root = root
        self.pages = root / "backfill-bars"
        self.path = root / "backfill.json"
        self.get_bars = get_bars

    def prepare(self, roster: list[dict], now: datetime, days: int = 180) -> dict:
        if self.path.exists():
            return read_json(self.path)
        if not 1 <= len(roster) <= MAX_NAMES or not 1 <= days <= 180:
            raise ValueError("invalid backfill size")
        symbols = [r["symbol"] for r in roster]
        if (len(set(symbols)) != len(symbols) or any(not valid_symbol(s) or len(s) > 20 for s in symbols)
                or any(r["side"] not in ("long", "short") for r in roster)):
            raise ValueError("invalid historical roster")
        periods = windows(now, days)
        if not periods:
            raise ValueError("no completed sessions")
        jobs = [[start, end, symbols[i:i+BATCH]] for start, end in periods for i in range(0, len(symbols), BATCH)]
        state = {"version": VERSION, "status": "pending", "started": now.isoformat(), "promotion_eligible": False,
                 "windows": len(periods), "days": days, "symbols": len(roster), "jobs": jobs, "attempts": 0,
                 "roster_hash": roster_hash(roster),
                 "sides": dict(Counter(r["side"] for r in roster)), "bytes": 0, "bars": 0, "pages": 0,
                 "counts": {}, "failures": {}, "empty": 0, "retries": 0}
        write_json(self.root / "backfill-roster.json", roster)
        write_json(self.path, state, compact=True)
        return state

    def tick(self, now: datetime) -> str:
        state = read_json(self.path)
        if state["version"] != VERSION:
            raise ValueError("unknown historical queue")
        if not state["jobs"] or state["status"] in ("permission_blocked", "storage_blocked", "retry_exhausted"):
            return state["status"]
        if not off_hours(now):
            return "trading_hours"
        if now.timestamp() < state.get("next_request", 0):
            return "cooldown"
        if self.pages.is_symlink() or self.root.is_symlink():
            raise ValueError("unsafe historical archive path")
        if (state["bytes"] + 2 * 1024**2 > MAX_BYTES or shutil.disk_usage(self.root).free < MIN_FREE):
            state["status"] = "storage_blocked"
            write_json(self.path, state, compact=True)
            return state["status"]
        start, end, symbols = state["jobs"][0]
        if (not 1 <= len(symbols) <= BATCH or any(not valid_symbol(s) for s in symbols)
                or not 0 < start < end <= now.timestamp()):
            raise ValueError("invalid backfill job")
        state["next_request"] = now.timestamp() + SPACING
        state["attempts"] += 1
        state["status"] = "collecting"
        write_json(self.path, state, compact=True)
        try:
            response = self.get_bars(symbols, US_STOCK_CATEGORY, "M5", count=PAGE, real_time_required=False,
                                     trading_sessions=["PRE", "RTH"], end_time=end*1000)
            status = int(response.status_code)
            if status != 200:
                raise RuntimeError(f"HTTP Status: {status}")
            payload = response.json()
            groups = payload.get("result") if isinstance(payload, dict) else payload
            if (not isinstance(groups, list) or any(not isinstance(g, dict) or g.get("symbol") not in symbols
                                                   for g in groups)):
                raise ValueError("invalid batch identity")
            by_name = {g["symbol"]: g for g in groups}
            if len(by_name) != len(groups):
                raise ValueError("ambiguous batch identity")
        except Exception as error:
            detail = str(error).upper()
            code = str(getattr(error, "http_status", getattr(error, "status_code", "")))
            if code in ("401", "403") or any(f"HTTP STATUS: {c}" in detail for c in (401, 403)):
                state["status"] = "permission_blocked"
            elif is_rate_limit_error(error):
                state["status"] = "rate_limited"
                state["next_request"] = now.timestamp() + 300
            elif invalid := _invalid_symbols(error, symbols):
                # Only the provider's explicit identifiers, never all members of the failed batch.
                for name in invalid:
                    self._failure(state, name, "invalid_symbol")
                state["jobs"] = [[lo, hi, remaining] for lo, hi, names in state["jobs"]
                                 if (remaining := [s for s in names if s not in invalid])]
                state["retries"] = 0
            elif code == "417" or "HTTP STATUS: 417" in detail:
                # A single ticker may be unavailable. Isolate it without discarding its peers.
                state["jobs"].pop(0)
                if len(symbols) > 1:
                    middle = len(symbols)//2
                    state["jobs"][:0] = [[start, end, symbols[:middle]], [start, end, symbols[middle:]]]
                else:
                    self._failure(state, symbols[0], "provider_rejection")
                state["retries"] = 0
            else:
                state["retries"] += 1
                state["status"] = "retry" if state["retries"] < 3 else "retry_exhausted"
                state["next_request"] = now.timestamp() + 30
                state["error_type"] = type(error).__name__
        else:
            for symbol in symbols:
                if symbol not in by_name:
                    self._failure(state, symbol, "missing_series")
                    continue
                try:
                    raw, count = _encode(by_name[symbol], symbol, start, end, now)
                except (KeyError, TypeError, ValueError, OverflowError):
                    self._failure(state, symbol, "invalid_series")
                    continue
                if not count:
                    state["empty"] += 1
                    continue
                folder = self.pages / f"{symbol}-M5"
                if folder.is_symlink() or len(raw) > 100 * 1024:
                    raise ValueError("invalid compressed archive page")
                folder.mkdir(parents=True, exist_ok=True)
                path = folder / f"{end}.json.gz"
                temp = path.with_suffix(".tmp")
                if temp.is_symlink() or path.is_symlink():
                    raise ValueError("invalid archive destination")
                temp.write_bytes(raw)
                temp.replace(path)
                state["bars"] += count
                state["pages"] += 1
                state["bytes"] += len(raw)
                state["counts"][symbol] = state["counts"].get(symbol, 0) + count
            state["jobs"].pop(0)
            state["retries"] = 0
        if not state["jobs"]:
            state["status"] = "finished_with_gaps" if state["failures"] else "finished"
            if "through" in state:
                state["completed_through"] = state["through"]
        state["updated"] = now.isoformat()
        write_json(self.path, state, compact=True)
        return state["status"]

    @staticmethod
    def _failure(state: dict, symbol: str, kind: str) -> None:
        counts = state["failures"].setdefault(symbol, {})
        counts[kind] = counts.get(kind, 0) + 1


def track_roster(root: Path, now: datetime, get_bars: Callable) -> dict | None:
    """Collect the next five completed sessions for the original names, one batch per spare slot.

    Keep these later observations separate from the frozen retrospective pages.
    A missing or delisted ticker remains in the denominator and is never replaced.
    """
    if not off_hours(now) or (root / "backfill.pause").exists():
        return None
    original = read_json(root / "backfill.json", {})
    if original.get("status") not in ("finished", "finished_with_gaps") or original.get("jobs"):
        return None
    job = HistoricalBatch(root / "tracking", get_bars)
    state = read_json(job.path, {})
    if state.get("status") in ("permission_blocked", "storage_blocked", "retry_exhausted"):
        return None
    if not state.get("jobs"):
        frozen = datetime.fromisoformat(original["started"]).astimezone(EASTERN).date()
        previous = frozen
        if state:
            completed = tracked_through(state)
            if completed is None:
                raise ValueError("inconsistent follow-up queue")
            # Preserve the last completed cutoff while a new window is in flight, including on retry.
            state["completed_through"] = completed
            previous = date.fromisoformat(completed)
        sessions = []
        cursor = previous
        # A bounded six-month follow-up, without erasing old observations.
        while cursor < frozen + timedelta(days=180) and len(sessions) < 5:
            cursor += timedelta(days=1)
            if cursor > now.astimezone(EASTERN).date():
                return None
            session = get_trading_session(cursor)
            if session is not None:
                if session.market_close + timedelta(minutes=30) > now:
                    return None
                sessions.append(session)
        if not sessions:
            return None
        roster = read_json(root / "backfill-roster.json")
        symbols = [r["symbol"] for r in roster]
        if ((original.get("roster_hash") and original["roster_hash"] != roster_hash(roster))
                or not set(original["counts"]).union(original["failures"]).issubset(symbols)):
            raise ValueError("follow-up roster changed")
        if (len(symbols) != original["symbols"] or not 1 <= len(symbols) <= MAX_NAMES
                or len(set(symbols)) != len(symbols) or not all(valid_symbol(s) for s in symbols)):
            raise ValueError("inconsistent follow-up roster")
        lo = int(sessions[0].market_open.replace(hour=4, minute=0).timestamp())
        hi = int(sessions[-1].market_close.timestamp())
        if not state:
            state = {"version": VERSION, "started": original["started"], "promotion_eligible": False,
                     "windows": 0, "days": 0, "symbols": len(symbols), "sides": original["sides"], "attempts": 0,
                     "bytes": 0, "bars": 0, "pages": 0, "counts": {}, "failures": {}, "empty": 0, "retries": 0}
            write_json(job.root / "backfill-roster.json", roster)
        elif read_json(job.root / "backfill-roster.json") != roster:
            raise ValueError("follow-up roster changed")
        state.update(status="pending", through=cursor.isoformat(), windows=state["windows"] + 1,
                     days=state["days"] + len(sessions),
                     jobs=[[lo, hi, symbols[i:i+BATCH]] for i in range(0, len(symbols), BATCH)])
        write_json(job.path, state, compact=True)
    if now.timestamp() < state.get("next_request", 0):
        return None
    status = job.tick(now)
    return {"source": "fixed_roster", "status": status, "through": state["through"],
            "promotion_eligible": False}


def run(root: Path, data: Path, *, names: int = MAX_NAMES, requests: int = 600) -> None:
    """Explicit bulk job. The scheduled bot continues to use its own forward collection."""
    from contextlib import ExitStack
    import os
    root.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        lock = stack.enter_context((root / "backfill.lock").open("a+b"))
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        broker = WebullSandboxBroker.from_env().connect()
        if not broker.sandbox_mode or broker.live_mode:
            raise RuntimeError("sandbox required")
        job = HistoricalBatch(root, broker.session.data_client.market_data.get_batch_history_bar)
        if not job.path.exists():
            job.prepare(build_roster(data, limit=names), datetime.now(EASTERN))
        for _ in range(requests):
            if (root / "backfill.pause").exists():
                break
            now = datetime.now(EASTERN)
            status = job.tick(now)
            state = read_json(job.path)
            if state["attempts"] % 10 == 1 or status != "collecting":
                print(status, state["attempts"], "requests,", len(state["jobs"]), "left,", state["bars"],
                      "bars,", len(state["counts"]), "symbols", flush=True)
            if status not in ("collecting", "cooldown", "retry"):
                break
            sleep(max(0, state["next_request"] - datetime.now(EASTERN).timestamp()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("research/webull"))
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--names", type=int, default=MAX_NAMES)
    parser.add_argument("--requests", type=int, default=600)
    args = parser.parse_args()
    if not 1 <= args.names <= MAX_NAMES or not 1 <= args.requests <= 1000:
        parser.error("names must be 1..600 and requests 1..1000")
    logging.disable(logging.CRITICAL)
    run(args.root, args.data, names=args.names, requests=args.requests)
