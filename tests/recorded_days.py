"""Synthetic recorder files for the recorded-tier tests, shaped like what SessionRecorder really writes.

One live entry attempt is three lines (candidate snapshots with a placeholder quote, the confirmation reports, the
chosen symbol's executable quote); every hold poll afterwards is a quote-only line.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

from god_help_tradebot.schedule import EASTERN, get_trading_session

CHAINS = ("09:00:00", "09:29:55", "09:30:00")
PATH = (10, 10, 13, 12.9, 12.8, 12.7, 12.6, 12.6)


def at(day: date, clock: str) -> datetime:
    hour, minute, second = (int(part) for part in clock.split(":"))
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=EASTERN)


def trading_days(count: int, before: date = date(2026, 12, 4)) -> list[date]:
    """The `count` trading days before `before`, oldest first."""
    found: list[date] = []
    cursor = before
    while len(found) < count:
        cursor -= timedelta(days=1)
        if get_trading_session(cursor) is not None:
            found.append(cursor)
    return found[::-1]


def quote_row(symbol: str, price: float, when: datetime | None, spread: float = 0.0, size: int = 100_000) -> dict:
    return {"symbol": symbol, "bid": round(price - spread / 2, 4), "ask": round(price + spread / 2, 4), "last": price,
            "bid_volume": str(size), "ask_volume": str(size), "asof": when.isoformat() if when else None,
            "reference_price_basis": "observed_trade"}


def snapshot_row(symbol: str, price: float, volume: int, day: date | None = None) -> dict:
    """A scan row; with `day`, it also carries same-day reach evidence that clears the main tier's +30% gate."""
    row = {"symbol": symbol, "price": price, "change_percent": 3.0, "volume": volume, "average_volume": 100_000,
           "bid": price, "ask": price, "day_low": price - 1, "day_high": price + 1}
    if day is not None:
        row.update(reach_fields(day))
    return row


def reach_fields(day: date, prior: float = 30.0, premarket: float = 40.0) -> dict:
    from god_help_tradebot.selection_signals import REACH_RULES
    return {"prior_session_range": prior, "premarket_range": premarket,
            "reach_asof": at(day, "09:00:00").isoformat(), "reach_rules": REACH_RULES}


def raw_day_lines(day: date, *, symbol: str = "TEST", price: float = 10.0, path: tuple = PATH, close: float = 12.6,
                  spread: float = 0.0, size: int = 100_000, chains: tuple = CHAINS,
                  closing: tuple | None = None, reach: bool = True) -> list[dict]:
    """One recorded session: pre-open scans arm the pick, the open places the entry, then hold polls to the close.

    `closing` is a sequence of (clock, price) quotes after the hold polls (default: two quotes at `close`).
    `reach=False` records scans from before reach evidence existed (compaction backfills them from the bar archive).
    """
    lines: list[dict] = []
    volume = 300_000
    for clock in chains:
        when = at(day, clock)
        lines.append({"time": when.isoformat(), "snapshots": [snapshot_row(symbol, price, volume, day if reach else None)],
                      "quotes": [quote_row(symbol, price, None, spread, size)]})
        report = {"score": 0.9, "passed": True, "signals_present": 3, "asof": (when + timedelta(seconds=1)).isoformat()}
        lines.append({"time": (when + timedelta(seconds=1)).isoformat(),
                      "confirmations": {symbol: {"bullish": report, "bearish": report}}})
        executable = when + timedelta(seconds=2)
        lines.append({"time": executable.isoformat(), "snapshots": [],
                      "quotes": [quote_row(symbol, price, executable, spread, size)]})
        volume += 10_000
    poll = at(day, "09:30:10")
    for held in path:
        lines.append({"time": poll.isoformat(), "snapshots": [], "quotes": [quote_row(symbol, held, poll, spread, size)]})
        poll += timedelta(seconds=5)
    for clock, held in closing or (("15:59:00", close), ("15:59:10", close)):
        when = at(day, clock)
        lines.append({"time": when.isoformat(), "snapshots": [],
                      "quotes": [quote_row(symbol, held, when, spread, size)]})
    return lines


def write_lines(directory: Path, day: date, lines: list[dict]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{day.isoformat()}.jsonl"
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    return path


def write_day(directory: Path, day: date, **options) -> Path:
    return write_lines(directory, day, raw_day_lines(day, **options))


def after(day: date, hour: int = 10) -> datetime:
    """A moment on the next calendar day, so every file up to `day` is a completed recorded day."""
    following = day + timedelta(days=1)
    return datetime(following.year, following.month, following.day, hour, tzinfo=EASTERN)
