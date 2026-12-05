"""Causal, optional ranking inputs shared by discovery and historical research."""

from __future__ import annotations

import json
import logging
from array import array
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from dataclasses import replace
from datetime import datetime, timedelta
from math import isfinite
from pathlib import Path
from typing import Any, Callable, TypeGuard, TypedDict, cast

from .broker import US_STOCK_CATEGORY, is_rate_limit_error
from .orderflow import market_time
from .patterns import Bar, bars_from_response
from .schedule import EASTERN, get_trading_session
from .screen import MarketSnapshot, explosive_score

SELECTION_RULES = "matched-m5-volume-market-strength-v1"
INTERVAL = timedelta(minutes=5)
LOOKBACK = timedelta(days=21)
MIN_HISTORY = 3
MAX_HISTORY = 5
BENCHMARKS = ("SPY", "QQQ")
LOG = logging.getLogger("god_help_tradebot")


class SignalValues(TypedDict):
    same_time_relative_volume: float | None
    market_relative_strength: float | None
    selection_history_days: int
    selection_asof: str | None
    selection_rules: str


def _object(value: Any) -> TypeGuard[dict[str, Any]]:
    return isinstance(value, dict)


def _series(value: Any) -> TypeGuard[list[dict[str, Any]]]:
    return isinstance(value, list) and all(map(_object, cast(list[object], value)))


def window(when: datetime) -> tuple[datetime, datetime] | None:
    """Completed M5 window; the opening decision can still use completed premarket bars."""
    if when.tzinfo is None:
        raise ValueError("selection signals require an aware decision time")
    when = when.astimezone(EASTERN)
    session = get_trading_session(when.date())
    if session is None or when >= session.market_close:
        return None
    end = when.replace(minute=when.minute // 5 * 5, second=0, microsecond=0)
    start = session.market_open
    if end <= start:
        start = when.replace(hour=4, minute=0, second=0, microsecond=0)
    return (start, end) if start < end else None


def _rows(bars: list[Bar], when: datetime) -> dict[datetime, Bar]:
    rows: dict[datetime, Bar] = {}
    conflicts: set[datetime] = set()
    for bar in bars:
        stamp = market_time(bar.time)
        if stamp is None or stamp.second or stamp.microsecond or stamp.minute % 5:
            continue
        if not when - LOOKBACK <= stamp or stamp + INTERVAL > when:
            continue
        values = (bar.open, bar.high, bar.low, bar.close, bar.volume)
        if (not all(isfinite(v) for v in values) or min(values[:4]) <= 0 or bar.volume < 0
                or bar.low > min(bar.open, bar.close) or bar.high < max(bar.open, bar.close)):
            continue
        if stamp in rows and rows[stamp] != bar:
            conflicts.add(stamp)
        rows[stamp] = bar
    return {stamp: bar for stamp, bar in rows.items() if stamp not in conflicts}


def _complete(rows: dict[datetime, Bar], start: datetime, end: datetime) -> list[Bar]:
    result: list[Bar] = []
    stamp = start
    while stamp < end:
        bar = rows.get(stamp)
        if bar is None:
            return []
        result.append(bar)
        stamp += INTERVAL
    return result


def calculate(bars: list[Bar], benchmarks: dict[str, list[Bar]], when: datetime) -> SignalValues:
    """Same-window cumulative volume and stock return minus mean SPY/QQQ return, in percentage points."""
    result: SignalValues = {
        "same_time_relative_volume": None, "market_relative_strength": None,
        "selection_history_days": 0, "selection_asof": None, "selection_rules": SELECTION_RULES,
    }
    bounds = window(when)
    if bounds is None:
        return result
    start, end = bounds
    rows = _rows(bars, when)
    current = _complete(rows, start, end)
    if not current:
        return result
    result["selection_asof"] = end.isoformat()
    history: list[float] = []
    for day in sorted({stamp.date() for stamp in rows if stamp.date() < start.date()}, reverse=True):
        session = get_trading_session(day)
        if session is None:
            continue
        prior_start = datetime.combine(day, start.timetz())
        prior_end = datetime.combine(day, end.timetz())
        if prior_end > session.market_close:
            continue
        matched = _complete(rows, prior_start, prior_end)
        volume = sum(bar.volume for bar in matched)
        if matched and volume > 0:
            history.append(volume)
        if len(history) == MAX_HISTORY:
            break
    result["selection_history_days"] = len(history)
    if len(history) >= MIN_HISTORY:
        result["same_time_relative_volume"] = sum(bar.volume for bar in current) / (sum(history) / len(history))
    returns: list[float] = []
    for symbol in BENCHMARKS:
        matched = _complete(_rows(benchmarks.get(symbol, []), when), start, end)
        if not matched:
            break
        returns.append((matched[-1].close / matched[0].open - 1) * 100)
    if len(returns) == len(BENCHMARKS):
        result["market_relative_strength"] = (current[-1].close / current[0].open - 1) * 100 - sum(returns) / len(returns)
    return result


def validate(snapshot: MarketSnapshot, when: datetime | None = None) -> MarketSnapshot:
    """Reject malformed/future/stale optional evidence rather than inventing a score."""
    volume, strength = snapshot.same_time_relative_volume, snapshot.market_relative_strength
    if volume is None and strength is None:
        return snapshot
    stamp = market_time(snapshot.selection_asof)
    if (snapshot.selection_rules != SELECTION_RULES or stamp is None
            or (volume is not None and (not isfinite(volume) or volume < 0
                                       or not MIN_HISTORY <= snapshot.selection_history_days <= MAX_HISTORY))
            or (strength is not None and not isfinite(strength))):
        raise ValueError("invalid selection-signal evidence")
    if when is not None:
        bounds = window(when)
        if bounds is None or stamp != bounds[1]:
            raise ValueError("selection signals do not match the completed decision window")
    return snapshot


def without_signals(snapshot: MarketSnapshot) -> MarketSnapshot:
    return replace(snapshot, same_time_relative_volume=None, market_relative_strength=None,
                   selection_history_days=0, selection_asof=None, selection_rules=None)


class LiveSelectionSignals:
    """Bounded read-only collection: shared benchmarks and three rotating symbols per scan."""

    def __init__(self) -> None:
        self.cache: OrderedDict[str, tuple[datetime, list[Bar]]] = OrderedDict()
        self.offset = 0

    def enrich(self, broker: Any, snapshots: list[MarketSnapshot], when: datetime) -> list[MarketSnapshot]:
        bounds = window(when)
        if bounds is None or not snapshots:
            return snapshots
        cutoff = bounds[1]
        ordered = sorted(snapshots, key=lambda s: (max(explosive_score(s), explosive_score(s, "short")), s.symbol))
        # Cover both the strongest main reads and weakest fallback reads before
        # moving inward, rather than favoring alphabetically early tickers.
        priority: list[str] = []
        for index in range((len(ordered) + 1) // 2):
            priority.extend((ordered[-1 - index].symbol, ordered[index].symbol))
        symbols = list(dict.fromkeys(priority))
        offset = self.offset % len(symbols)
        selected: list[str] = []
        for symbol in dict.fromkeys(symbols[:2] + symbols[offset:] + symbols[:offset]):
            cached = self.cache.get(symbol)
            if cached is None or cached[0] != cutoff:
                selected.append(symbol)
            if len(selected) == 3:
                break
        self.offset = (symbols.index(selected[-1]) + 1) % len(symbols) if selected else offset
        for symbol in dict.fromkeys((*BENCHMARKS, *selected)):
            cached = self.cache.get(symbol)
            if cached is not None and cached[0] == cutoff:
                continue
            self.cache[symbol] = (cutoff, [])
            self.cache.move_to_end(symbol)
            try:
                response = broker.session.data_client.market_data.get_batch_history_bar(
                    [symbol], US_STOCK_CATEGORY, "M5", count=1200, real_time_required=True,
                    trading_sessions=["PRE", "RTH"], end_time=int(cutoff.timestamp() * 1000) - 1,
                )
                if response.status_code != 200:
                    raise RuntimeError(f"HTTP Status: {response.status_code}")
                payload = response.json()
                if not _object(payload) or payload.get("partial") or payload.get("complete") is False:
                    raise ValueError("incomplete bar response")
                series = payload.get("result", [])
                if not _series(series) or any(str(row.get("symbol", symbol)).upper() != symbol for row in series):
                    raise ValueError("mismatched bar response")
                self.cache[symbol] = (cutoff, bars_from_response(payload))
            except Exception as error:
                if is_rate_limit_error(error):
                    raise
                LOG.warning("[selection_signal_wait] %s %s; no new signal evidence", symbol, type(error).__name__)
        while len(self.cache) > 402:
            self.cache.popitem(last=False)
        benchmarks = {s: self.cache[s][1] for s in BENCHMARKS if s in self.cache and self.cache[s][0] == cutoff}
        result: list[MarketSnapshot] = []
        for snapshot in snapshots:
            cached = self.cache.get(snapshot.symbol)
            bars = cached[1] if cached is not None and cached[0] == cutoff else []
            result.append(replace(snapshot, **calculate(bars, benchmarks, when)))
        LOG.info("[selection_signals] rules=%s candidates=%s matched_volume=%s market_strength=%s; missing inputs leave ranking unchanged",
                 SELECTION_RULES, len(result), sum(s.same_time_relative_volume is not None for s in result),
                 sum(s.market_relative_strength is not None for s in result))
        return result


class SelectionArchive:
    """Small LRU over unadjusted M5 archives, never substituting daily/M1 bars."""

    def __init__(self, root: Path, check: Callable[[], None] | None = None) -> None:
        self.root = root
        self.check = check
        self.cache: OrderedDict[str, tuple[array[float], array[float]]] = OrderedDict()
        self.cache_bytes = 0
        self.coverage = {"snapshots": 0, "matched_volume": 0, "market_strength": 0}

    def bars(self, symbol: str, when: datetime) -> list[Bar]:
        from .historical_inputs import valid_symbol
        if not valid_symbol(symbol):
            raise ValueError("invalid selection archive symbol")
        if self.check is not None:
            self.check()
        if symbol not in self.cache:
            records: list[tuple[float, ...]] = []
            for path in sorted((self.root / f"{symbol}-M5").glob("*.json")):
                if self.check is not None:
                    self.check()
                if path.stat().st_size > 2 * 1024 * 1024:
                    raise ValueError("selection archive page exceeds 2 MB")
                page = json.loads(path.read_text(encoding="utf-8"))
                if (page.get("source") != "Webull OpenAPI" or page.get("adjustment") != "unadjusted"
                        or page.get("symbol", symbol) != symbol or page.get("timespan", "M5") != "M5"):
                    continue
                for row in page.get("bars", []):
                    stamp = market_time(row.get("time"))
                    if (stamp is not None and row.get("symbol", symbol) == symbol
                            and row.get("timespan", "M5") == "M5"):
                        records.append((stamp.timestamp(), *(float(row[n]) for n in ("open", "high", "low", "close", "volume"))))
                if len(records) > 100_000:
                    raise ValueError("selection archive exceeds 100000 rows per symbol")
            records.sort()
            times = array("d", (r[0] for r in records))
            values = array("d", (v for r in records for v in r[1:]))
            self.cache[symbol] = (times, values)
            self.cache_bytes += (len(times) + len(values)) * 8
            while self.cache_bytes > 32 * 1024 * 1024 or len(self.cache) > 400:
                _, (old_times, old_values) = self.cache.popitem(last=False)
                self.cache_bytes -= (len(old_times) + len(old_values)) * 8
        self.cache.move_to_end(symbol)
        times, values = self.cache[symbol]
        bounds = window(when)
        if bounds is None:
            return []
        # Most daily-only/regular-only archives lack the premarket window. Do not
        # materialize weeks of bars when even the first required bar is absent.
        first = bisect_left(times, bounds[0].timestamp())
        if first == len(times) or times[first] != bounds[0].timestamp():
            return []
        left = bisect_left(times, (when - LOOKBACK).timestamp())
        right = bisect_right(times, (when - INTERVAL).timestamp())
        return [Bar(datetime.fromtimestamp(times[i], EASTERN).isoformat(), *values[i * 5:i * 5 + 5])
                for i in range(left, right)]

    def features(self, symbol: str, when: datetime) -> SignalValues:
        bars = self.bars(symbol, when)
        features = calculate(bars, {s: self.bars(s, when) for s in BENCHMARKS} if bars else {}, when)
        self.coverage["snapshots"] += 1
        self.coverage["matched_volume"] += int(features["same_time_relative_volume"] is not None)
        self.coverage["market_strength"] += int(features["market_relative_strength"] is not None)
        return features

    def enrich(self, snapshot: MarketSnapshot, when: datetime) -> MarketSnapshot:
        return replace(snapshot, **self.features(snapshot.symbol, when))

    def overlay(self, steps: list[dict[str, Any]]) -> int:
        """Upgrade old timelines from actual archives; never overwrite recorded availability."""
        count = 0
        for step in steps:
            when = datetime.fromisoformat(step["time"])
            for row in step.get("snapshots", []):
                if row.get("selection_rules") is not None:
                    continue
                features = self.features(row["symbol"], when)
                row.update(features)
                count += int(features["same_time_relative_volume"] is not None or features["market_relative_strength"] is not None)
        return count
