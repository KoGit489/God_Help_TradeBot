"""Deterministic symbol sampling for retrospective Webull history requests.

Membership is conditional on a prior scan or a published mover board. Never
use this queue to reconstruct an investable universe or to select replay orders.
"""

from collections import deque
from datetime import date, datetime
from hashlib import sha256
import json
import math
from pathlib import Path
from typing import Any, Iterator

from .config import BAND_MAX_PRICE, BAND_MIN_PRICE
from .orderflow import market_time
from .topmovers import LIST_TYPES, start_price

MAX_RECORD_BYTES = 4 * 1024 * 1024


def _records(path: Path) -> Iterator[dict]:
    """Stream just discovery polls. Drain an oversized line without decoding its fragments."""
    with path.open("rb") as handle:
        while line := handle.readline(MAX_RECORD_BYTES + 1):
            if len(line) > MAX_RECORD_BYTES:
                while line and not line.endswith(b"\n"):
                    line = handle.readline(MAX_RECORD_BYTES)
                continue
            if b'"snapshots"' not in line or b'"change_percent"' not in line:
                continue
            try:
                poll = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(poll, dict) and isinstance(poll.get("snapshots"), list):
                yield poll


def _observations(data: Path) -> Iterator[tuple[datetime, str, str | None, list]]:
    for path in sorted(data.glob("*.jsonl")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            day = date.fromisoformat(path.stem)
            for poll in _records(path):
                stamp = market_time(poll.get("time"))
                if stamp is not None and stamp.date() == day:
                    yield stamp, "scan", None, poll["snapshots"]
        except (OSError, ValueError):
            continue
    for path in sorted((data / "top_movers").glob("*.json")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            day = date.fromisoformat(path.stem)
            if path.stat().st_size > MAX_RECORD_BYTES:
                continue
            board = json.loads(path.read_bytes())
        except (OSError, ValueError, RecursionError):
            continue
        if (not isinstance(board, dict) or board.get("day") != day.isoformat()
                or not isinstance(board.get("lists"), dict)):
            continue
        # Friday's board may have been captured over the weekend.
        stamp = market_time(board.get("captured_at"))
        if stamp is None or stamp.date() < day:
            continue
        for name, side in (("gainers", "long"), ("losers", "short")):
            for period in LIST_TYPES:
                rows = board["lists"].get(f"{name}:{period}")
                if isinstance(rows, list):
                    yield stamp, "top_movers", side, rows


def _number(raw: Any) -> float | None:
    if isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (ValueError, TypeError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def build_roster(data: Path, *, limit: int = 600) -> list[dict]:
    """Alternate first-observed directions and rotate dates within each side.

    Use the recorded scan price and the same start-price band used to grade
    mover boards. A later appearance in a different direction cannot relabel a
    name. Work is linear in recorded rows plus sorting distinct eligible names.
    """
    from .webull_history import normalize_symbol

    if limit <= 0:
        return []
    first: dict[str, tuple[datetime, str, str]] = {}
    for stamp, source, board_side, rows in _observations(Path(data)):
        for row in rows:
            if not isinstance(row, dict):
                continue
            symbol = normalize_symbol(row.get("symbol"))
            if not symbol or not symbol[0].isalpha() or not symbol[-1].isalnum():
                continue
            if symbol in first and first[symbol][0] <= stamp:
                continue
            change = _number(row.get("change_ratio" if board_side else "change_percent"))
            if not change:
                continue
            side = "long" if change > 0 else "short"
            if board_side and side != board_side:
                continue
            price = start_price(row) if board_side else _number(row.get("price"))
            if price is None or not BAND_MIN_PRICE <= price <= BAND_MAX_PRICE:
                continue
            first[symbol] = stamp, source, side

    # Simultaneous observations use a stable permutation independent of board
    # rank, recorded row order, size of the move, price path and eventual P&L.
    groups: dict[str, dict[date, deque[str]]] = {"long": {}, "short": {}}
    for symbol in sorted(first, key=lambda s: (first[s][0], sha256(s.encode()).digest())):
        stamp, _, side = first[symbol]
        groups[side].setdefault(stamp.date(), deque()).append(symbol)
    queues = [deque(by_day.values()) for by_day in groups.values()]
    roster = []
    while any(queues) and len(roster) < limit:
        for queue in queues:
            if not queue or len(roster) >= limit:
                continue
            bucket = queue.popleft()
            symbol = bucket.popleft()
            stamp, source, side = first[symbol]
            roster.append(dict(symbol=symbol, side=side, source=source, first_seen=stamp.date().isoformat()))
            if bucket:
                queue.append(bucket)
    return roster
