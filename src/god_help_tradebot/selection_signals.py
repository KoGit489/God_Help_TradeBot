"""Causal, optional ranking inputs shared by discovery and historical research."""

from __future__ import annotations

import gzip
import json
import logging
from array import array
from bisect import bisect_left, bisect_right
from collections import OrderedDict, deque
from dataclasses import replace
from datetime import datetime, timedelta
from itertools import zip_longest
from math import isfinite
from pathlib import Path
from statistics import median
from time import monotonic
from typing import Any, Callable, TypeGuard, TypedDict, cast

from .broker import US_STOCK_CATEGORY, is_rate_limit_error, webull_error_code
from .config import BotConfig
from .orderflow import market_time
from .patterns import Bar
from .schedule import EASTERN, get_trading_session
from .screen import MarketSnapshot, explosive_score, fallback_read_score, rank_opening_profiles, reach_ready

SELECTION_RULES = "matched-m5-volume-market-strength-v1"
REACH_RULES = "prior-rth-median-range-premarket-range-v1"
# A prior regular session counts toward the reach evidence only when at least 60 of its 77 completed
# M5 bars (09:30-15:55) were printed, starting with the 09:30 bar, as in the study that set the gate.
REACH_MIN_SESSION_FRACTION = 60 / 77
INTERVAL = timedelta(minutes=5)
LOOKBACK = timedelta(days=21)
MIN_HISTORY = 3
MAX_HISTORY = 5
MIN_LEVEL_BARS = 3
BENCHMARKS = ("SPY", "QQQ")
LOG = logging.getLogger("god_help_tradebot")


class SignalValues(TypedDict):
    same_time_relative_volume: float | None
    market_relative_strength: float | None
    benchmark_return_pct: float | None
    premarket_high_rejected: bool | None
    premarket_low_rejected: bool | None
    selection_history_days: int
    selection_asof: str | None
    selection_rules: str


class ReachValues(TypedDict):
    prior_session_range: float | None
    premarket_range: float | None
    reach_asof: str | None
    reach_rules: str | None


NO_REACH: ReachValues = {"prior_session_range": None, "premarket_range": None, "reach_asof": None, "reach_rules": None}


def _object(value: Any) -> TypeGuard[dict[str, Any]]:
    return isinstance(value, dict)


def _series(value: Any) -> TypeGuard[list[dict[str, Any]]]:
    return isinstance(value, list) and all(map(_object, cast(list[object], value)))


def m5_bars(payload: Any, symbol: str) -> list[Bar]:
    """Validate one requested M5 series before assigning its evidence to a ticker."""
    return history_bars(payload, symbol, "M5")


def _unusable(row: dict[str, Any], live: bool) -> bool:
    return bool(row.get("partial") or row.get("complete") is False or row.get("inferred")
                or row.get("synthetic") or (live and row.get("delayed")))


def _observed_values(row: dict[str, Any]) -> tuple[float, ...] | None:
    """Never substitute zero for missing volume or convert booleans to prices."""
    try:
        raw = (row["open"], row["high"], row["low"], row["close"], row["volume"])
        if any(isinstance(v, bool) for v in raw):
            return None
        values = tuple(map(float, raw))
    except (KeyError, ValueError, TypeError, OverflowError):
        return None
    return values if all(map(isfinite, values)) else None


def history_bars(payload: Any, symbol: str, timespan: str, *, live: bool = False) -> list[Bar]:
    """Check provider metadata at every level, including single-symbol pattern requests."""
    def matches(row: dict[str, Any]) -> bool:
        return (str(row.get("symbol", symbol)).upper() == symbol
                and str(row.get("timespan", timespan)).upper() == timespan
                and not _unusable(row, live))

    if _object(payload):
        if not matches(payload):
            raise ValueError(f"incomplete or mismatched {timespan} response")
        payload = payload.get("result", payload.get("data"))
    if not _series(payload) or len(payload) > 1:
        raise ValueError(f"invalid {timespan} series")
    if not payload:
        return []
    group = payload[0]
    rows = group.get("result", group.get("data"))
    if (not matches(group) or not _series(rows) or len(rows) > 1200
            or any(not matches(row) for row in rows)):
        raise ValueError(f"incomplete or mismatched {timespan} series")
    valid = []
    for row in reversed(rows):
        if (values := _observed_values(row)) is not None:
            valid.append(Bar(str(row.get("time", "")), *values))
    if rows and not valid:
        raise ValueError(f"no usable {timespan} prices or volumes")
    return valid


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
    return _calculate(_rows(bars, when), {s: _rows(b, when) for s, b in benchmarks.items()}, when)


def premarket_rejections(bars: list[tuple[float, float, float, float, float]]) -> tuple[bool | None, bool | None]:
    """Final candle crossing and closing back through earlier extremes.

    Pass a complete, validated, chronological premarket OHLCV window. Ignore
    no-trade placeholders. A close beyond a tested level is a held break.
    The order of a candle's high and low is never needed.
    """
    if len(bars) <= MIN_LEVEL_BARS or bars[-1][4] <= 0:
        return None, None
    prior = [bar for bar in bars[:-1] if bar[4] > 0]
    if len(prior) < MIN_LEVEL_BARS:
        return None, None
    ceiling = max(bar[1] for bar in prior)
    floor = min(bar[2] for bar in prior)
    _, high, low, close, _ = bars[-1]
    return close <= ceiling if high > ceiling else None, close >= floor if low < floor else None


def _calculate(rows: dict[datetime, Bar], benchmarks: dict[str, dict[datetime, Bar]], when: datetime) -> SignalValues:
    result: SignalValues = {
        "same_time_relative_volume": None, "market_relative_strength": None, "benchmark_return_pct": None,
        "premarket_high_rejected": None, "premarket_low_rejected": None,
        "selection_history_days": 0, "selection_asof": None, "selection_rules": SELECTION_RULES,
    }
    bounds = window(when)
    if bounds is None:
        return result
    start, end = bounds
    current = _complete(rows, start, end)
    if not current:
        return result
    result["selection_asof"] = end.isoformat()
    if start.hour == 4:
        result["premarket_high_rejected"], result["premarket_low_rejected"] = premarket_rejections(
            [(b.open, b.high, b.low, b.close, b.volume) for b in current])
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
        matched = _complete(benchmarks.get(symbol, {}), start, end)
        if not matched:
            break
        returns.append((matched[-1].close / matched[0].open - 1) * 100)
    if len(returns) == len(BENCHMARKS):
        benchmark = sum(returns) / len(returns)
        result["benchmark_return_pct"] = benchmark
        result["market_relative_strength"] = (current[-1].close / current[0].open - 1) * 100 - benchmark
    return result


def validate(snapshot: MarketSnapshot, when: datetime | None = None) -> MarketSnapshot:
    """Reject malformed/future/stale optional evidence rather than inventing a score."""
    volume, strength = snapshot.same_time_relative_volume, snapshot.market_relative_strength
    benchmark = snapshot.benchmark_return_pct
    tested = (snapshot.premarket_high_rejected, snapshot.premarket_low_rejected)
    if volume is None and strength is None and benchmark is None and tested == (None, None):
        return snapshot
    stamp = market_time(snapshot.selection_asof)
    if (snapshot.selection_rules != SELECTION_RULES or stamp is None
            or (volume is not None and (type(volume) not in (int, float) or not isfinite(volume) or volume < 0
                                       or type(snapshot.selection_history_days) is not int
                                       or not MIN_HISTORY <= snapshot.selection_history_days <= MAX_HISTORY))
            or (strength is not None and (type(strength) not in (int, float) or not isfinite(strength)))
            or (benchmark is not None and (strength is None or type(benchmark) not in (int, float)
                                           or not isfinite(benchmark) or benchmark <= -100))):
        raise ValueError("invalid selection-signal evidence")
    if tested != (None, None):
        session = get_trading_session(stamp.date())
        earliest = stamp.replace(hour=4, minute=0, second=0, microsecond=0) + (MIN_LEVEL_BARS + 1) * INTERVAL
        if (any(v is not None and type(v) is not bool for v in tested) or not session
                or not earliest <= stamp <= session.market_open or stamp.minute % 5 or stamp.second or stamp.microsecond):
            raise ValueError("invalid premarket level test")
    if when is not None:
        bounds = window(when)
        if bounds is None or stamp != bounds[1]:
            raise ValueError("selection signals do not match the completed decision window")
    return snapshot


def without_signals(snapshot: MarketSnapshot) -> MarketSnapshot:
    return replace(snapshot, same_time_relative_volume=None, market_relative_strength=None, benchmark_return_pct=None,
                   premarket_high_rejected=None, premarket_low_rejected=None,
                   selection_history_days=0, selection_asof=None, selection_rules=None)


def reach_cutoff(when: datetime) -> datetime | None:
    """Reach evidence uses completed M5 bars through the open at the latest: the premarket is over by then."""
    if when.tzinfo is None:
        raise ValueError("reach evidence requires an aware decision time")
    when = when.astimezone(EASTERN)
    session = get_trading_session(when.date())
    if session is None or when >= session.market_close:
        return None
    end = min(when.replace(minute=when.minute // 5 * 5, second=0, microsecond=0), session.market_open)
    return end if end > end.replace(hour=4, minute=0) else None


def reach(bars: list[Bar], when: datetime) -> ReachValues:
    """How far the stock has been moving: can it plausibly travel +30% today?

    `prior_session_range` is the median, over the up-to-five most recent earlier days with bars (at least three
    complete regular sessions), of (session high - session low) / 09:30 open, in percent. `premarket_range` is
    today's 04:00-09:30 high / low - 1, in percent. Bars after the cutoff never contribute.
    """
    end = reach_cutoff(when)
    if end is None:
        return dict(NO_REACH)  # type: ignore[return-value]
    return _reach(_rows(bars, end), end)


def _reach(valid: dict[datetime, Bar], end: datetime) -> ReachValues:
    # No-trade placeholders are not prints, even if their prices differ.
    rows = {stamp: bar for stamp, bar in valid.items() if bar.volume > 0 and stamp + INTERVAL <= end}
    if not rows:
        return dict(NO_REACH)  # type: ignore[return-value]
    today = end.date()
    premarket = [bar for stamp, bar in rows.items() if stamp.date() == today and stamp >= end.replace(hour=4, minute=0)]
    ranges: list[float] = []
    for day in sorted({stamp.date() for stamp in rows if stamp.date() < today}, reverse=True)[:MAX_HISTORY]:
        session = get_trading_session(day)
        if session is None:
            continue
        last = session.market_close - INTERVAL
        regular = sorted((stamp, bar) for stamp, bar in rows.items() if session.market_open <= stamp < last)
        expected = (last - session.market_open) / INTERVAL
        if not regular or regular[0][0] != session.market_open or len(regular) < expected * REACH_MIN_SESSION_FRACTION:
            continue
        ranges.append((max(bar.high for _, bar in regular) - min(bar.low for _, bar in regular))
                      / regular[0][1].open * 100)
    return {
        "prior_session_range": median(ranges) if len(ranges) >= MIN_HISTORY else None,
        "premarket_range": (max(bar.high for bar in premarket) / min(bar.low for bar in premarket) - 1) * 100
        if premarket else None,
        "reach_asof": end.isoformat(), "reach_rules": REACH_RULES,
    }


def validate_reach(snapshot: MarketSnapshot, when: datetime | None = None) -> MarketSnapshot:
    """Reach evidence must come from this trading day's completed bars, never after the decision."""
    values = (snapshot.prior_session_range, snapshot.premarket_range)
    if snapshot.reach_rules is None and snapshot.reach_asof is None and values == (None, None):
        return snapshot
    stamp = market_time(snapshot.reach_asof)
    if (snapshot.reach_rules != REACH_RULES or stamp is None or stamp.minute % 5 or stamp.second or stamp.microsecond
            or any(value is not None and (type(value) not in (int, float) or not isfinite(value) or value < 0)
                   for value in values)):
        raise ValueError("invalid reach evidence")
    if when is not None:
        cutoff = reach_cutoff(when)
        if cutoff is None or stamp.date() != cutoff.date() or stamp > cutoff or stamp <= cutoff.replace(hour=4, minute=0):
            raise ValueError("reach evidence does not belong to this decision")
    return snapshot


def without_reach(snapshot: MarketSnapshot) -> MarketSnapshot:
    return replace(snapshot, **NO_REACH)


def history_priorities(snapshots: list[MarketSnapshot], config: BotConfig) -> tuple[list[str], list[str], list[str]]:
    """Prioritize qualified longs and shorts, then unmeasured profiles and the weakest read."""
    profiles = rank_opening_profiles(snapshots, config, require_reach=False)
    profiles.sort(key=lambda item: not reach_ready(item.candidate.snapshot))
    longs, shorts = {}, {}
    for item in profiles:
        side = shorts if item.profile in ("fade", "loser") else longs
        side.setdefault(item.candidate.snapshot.symbol, None)
    weak = sorted((score, s.symbol) for s in snapshots
                  if (score := fallback_read_score(s, config)) is not None)
    return list(longs), list(shorts), list(dict.fromkeys(symbol for _, symbol in weak))


def _batch_series(payload: Any, names: list[str]) -> dict[str, list[Bar]]:
    """Never infer ticker identity from position, nor merge duplicate or partial series."""
    if _object(payload):
        if (_unusable(payload, live=True)
                or str(payload.get("timespan", "M5")).upper() != "M5"
                or ("symbol" in payload and names != [str(payload["symbol"]).upper()])):
            raise ValueError("incomplete batch")
        payload = payload.get("result", payload.get("data"))
    if not isinstance(payload, list) or len(payload) > 20:
        raise ValueError("invalid batch")
    groups: dict[str, list[dict[str, Any]]] = {}
    for group in payload:
        if not _object(group):
            continue
        symbol = str(group.get("symbol", "")).upper()
        if symbol in names:
            groups.setdefault(symbol, []).append(group)
    result: dict[str, list[Bar]] = {}
    for symbol, series in groups.items():
        try:
            result[symbol] = history_bars(series, symbol, "M5", live=True)
        except (ValueError, TypeError, OverflowError):
            LOG.warning("[selection_signal_wait] %s invalid or duplicate M5 series", symbol)
    return result


class LiveSelectionSignals:
    """Bound history costs independently of the size of the opening roster.

    A normal pre-open scan is once per minute. Fetch two stock pages and allow one
    extra request to isolate rejected names. At the bell prioritize the entry loop
    over additional history. Retain compact movement summaries across M5 windows
    on this trading day only. Matched-volume and relative-strength expire each M5.
    """

    REQUESTS_PER_MINUTE = 10

    def __init__(self) -> None:
        self.cutoff: datetime | None = None
        self.signals: dict[str, SignalValues] = {}
        self.benchmarks: dict[str, dict[datetime, Bar]] = {}
        self.reach: OrderedDict[str, ReachValues] = OrderedDict()
        self.attempted: dict[str, datetime] = {}
        self.invalid: set[str] = set()
        self.retry: deque[list[str]] = deque()
        self.requests: deque[float] = deque()
        self.offset = 0

    def _allow_request(self) -> bool:
        now = monotonic()
        while self.requests and now - self.requests[0] >= 60:
            self.requests.popleft()
        if len(self.requests) >= self.REQUESTS_PER_MINUTE:
            return False
        self.requests.append(now)
        return True

    def _order(self, snapshots: list[MarketSnapshot], config: BotConfig | None) -> list[str]:
        from .historical_inputs import valid_symbol
        ordered = sorted(snapshots, key=lambda s: (max(explosive_score(s), explosive_score(s, "short")), s.symbol))
        names = [s.symbol for pair in zip(reversed(ordered), ordered) for s in pair]
        names = list(dict.fromkeys(names))
        if config is not None and config.timed_trailing_mode:
            longs, shorts, weak = history_priorities(snapshots, config)
            mains = [s for pair in zip_longest(longs, shorts) for s in pair if s]
            # Refresh each leader once per cutoff. First try every name, even
            # when most earlier series were empty. Then refresh stale cutoffs
            # with main candidates ahead of the rest at equal age.
            priority = longs[:1] + shorts[:1] + weak[:1]
            pool = list(dict.fromkeys(mains + weak + names))
            priority.extend(s for s in mains + names if s not in self.attempted)
            priority.extend(sorted((s for s in pool if s in self.attempted), key=self.attempted.__getitem__))
        else:
            offset = self.offset % len(names)
            priority = names[:2] + [s.symbol for s in reversed(ordered) if s.symbol not in self.reach]
            priority.extend(names[offset:] + names[:offset])
            self.offset = (offset + 3) % len(names)
        return [s for s in dict.fromkeys(priority)
                if s not in self.signals and s not in self.invalid and s not in BENCHMARKS
                and valid_symbol(s) and len(s) <= 20]

    def _fetch(self, broker: Any, names: list[str], cutoff: datetime, *, etf: bool = False) -> dict[str, list[Bar]]:
        from .history_backfill import _invalid_symbols
        try:
            response = broker.session.data_client.market_data.get_batch_history_bar(
                names, "US_ETF" if etf else US_STOCK_CATEGORY, "M5", count=1200, real_time_required=True,
                trading_sessions=["PRE", "RTH"], end_time=int(cutoff.timestamp() * 1000) - 1,
            )
            if response.status_code != 200:
                raise RuntimeError(f"HTTP Status: {response.status_code}")
            return _batch_series(response.json(), names)
        except Exception as error:
            if is_rate_limit_error(error):
                raise
            LOG.warning("[selection_signal_wait] batch=%s %s; no new signal evidence", len(names), type(error).__name__)
            if not etf:
                invalid = _invalid_symbols(error, names)
                if invalid:
                    self.invalid.update(invalid)
                    if keep := [s for s in names if s not in invalid]:
                        self.retry.appendleft(keep)
                elif (webull_error_code(error) == "INVALID_SYMBOL" or "HTTP STATUS: 417" in str(error).upper()
                      or str(getattr(error, "http_status", getattr(error, "status_code", ""))) == "417"):
                    if len(names) == 1:
                        self.invalid.update(names)
                    else:
                        middle = len(names) // 2
                        self.retry.extend((names[:middle], names[middle:]))
            return {}

    def enrich(self, broker: Any, snapshots: list[MarketSnapshot], when: datetime,
               config: BotConfig | None = None) -> list[MarketSnapshot]:
        bounds = window(when)
        if bounds is None or not snapshots:
            return snapshots
        cutoff = bounds[1]
        if self.cutoff is None or self.cutoff.date() != cutoff.date() or cutoff < self.cutoff:
            self.reach.clear()
            self.attempted.clear()
            self.invalid.clear()
            self.retry.clear()
        if cutoff != self.cutoff:
            self.signals.clear()
            self.benchmarks.clear()
            self.cutoff = cutoff
        timed = config is not None and config.timed_trailing_mode
        session = get_trading_session(cutoff.date())
        assert session is not None
        early = when.astimezone(EASTERN) < session.market_open
        for group in ([list(BENCHMARKS)] if timed else [[s] for s in BENCHMARKS]):
            if any(s not in self.benchmarks for s in group) and self._allow_request():
                found = self._fetch(broker, group, cutoff, etf=True)
                self.benchmarks.update({s: _rows(found.get(s, []), when) for s in group})
        empty = _calculate({}, {}, when)
        order = self._order(snapshots, config)
        active = {s.symbol for s in snapshots}
        stocks = 0
        for _ in range(3 if early or not timed else 1):
            names: list[str] = []
            while self.retry and not names:
                names = [s for s in self.retry.popleft() if s in active and s not in self.invalid]
            if names:
                if not self._allow_request():
                    self.retry.appendleft(names)
                    break
            else:
                if not order or (timed and stocks >= 2) or not self._allow_request():
                    break
                count = 20 if timed else 1
                names, order = order[:count], order[count:]
                stocks += 1
            series = self._fetch(broker, names, cutoff)
            for symbol in names:
                self.attempted[symbol] = cutoff
                if symbol in self.invalid:
                    self.reach.pop(symbol, None)
                rows = _rows(series.get(symbol, []), when)
                self.signals[symbol] = _calculate(rows, self.benchmarks, when)
                found_reach = _reach(rows, min(cutoff, session.market_open))
                if found_reach["reach_rules"] is not None:
                    self.reach[symbol] = found_reach
                    self.reach.move_to_end(symbol)
            if self.retry:
                waiting = {s for batch in self.retry for s in batch}
                order = [s for s in order if s not in waiting]
            order = [s for s in order if s not in names and s not in self.invalid]
        while len(self.reach) > 1000:
            self.reach.popitem(last=False)
        result = [replace(s, **self.signals.get(s.symbol, empty), **self.reach.get(s.symbol, NO_REACH))
                  for s in snapshots]
        LOG.info("[selection_signals] rules=%s candidates=%s matched_volume=%s market_strength=%s; missing inputs leave ranking unchanged",
                 SELECTION_RULES, len(result), sum(s.same_time_relative_volume is not None for s in result),
                 sum(s.market_relative_strength is not None for s in result))
        LOG.info("[reach_evidence] rules=%s candidates=%s measured=%s prior=%s premarket=%s ready=%s invalid=%s",
                 REACH_RULES, len(result), sum(s.reach_rules is not None for s in result),
                 sum(s.prior_session_range is not None for s in result), sum(s.premarket_range is not None for s in result),
                 sum(reach_ready(s) for s in result), len(self.invalid))
        return result


def completed_backfill(webull: Path) -> Path | None:
    """Do not change past replay inputs as each day of a rolling download arrives."""
    path = webull / "backfill.json"
    try:
        state = json.loads(path.read_bytes())
        if (state.get("version") == 1 and state.get("status") in ("finished", "finished_with_gaps")
                and state.get("jobs") == [] and state.get("promotion_eligible") is False):
            return webull / "backfill-bars"
    except (OSError, ValueError, AttributeError):
        pass
    return None


class SelectionArchive:
    """Small LRU over unadjusted M5 archives, never substituting daily/M1 bars."""

    def __init__(self, root: Path, check: Callable[[], None] | None = None, *, supplemental: Path | None = None,
                 backfill: Path | None = None, tracking: Path | None = None) -> None:
        self.root = root
        self.supplemental = supplemental
        self.backfill = backfill
        self.tracking = tracking
        self.check = check
        self.cache: OrderedDict[str, tuple[array[float], array[float]]] = OrderedDict()
        self.cache_bytes = 0
        self.coverage = {"snapshots": 0, "matched_volume": 0, "market_strength": 0}

    def _load(self, symbol: str) -> tuple[array[float], array[float]]:
        from .historical_inputs import valid_symbol
        if not valid_symbol(symbol):
            raise ValueError("invalid selection archive symbol")
        if self.check is not None:
            self.check()
        if symbol not in self.cache:
            unique: dict[float, tuple[float, ...]] = {}
            conflicts: set[float] = set()
            paths = [path for base in (self.root, self.supplemental) if base is not None
                     for path in (base / f"{symbol}-M5").glob("*.json")]
            for compressed in (self.backfill, self.tracking):
                if compressed is None:
                    continue
                for path in sorted((compressed / f"{symbol}-M5").glob("*.json.gz")):
                    if self.check is not None:
                        self.check()
                    if path.is_symlink() or path.parent.is_symlink() or path.stat().st_size > 102400:
                        raise ValueError("invalid compressed page")
                    with gzip.open(path, "rb") as stream:
                        raw = stream.read(256 * 1024 + 1)
                    if len(raw) > 256 * 1024:
                        raise ValueError("inflated page exceeds limit")
                    page = json.loads(raw)
                    rows = page.get("ohlcv")
                    if (_unusable(page, live=False) or page.get("version") != 1 or page.get("source") != "Webull OpenAPI"
                            or page.get("adjustment") != "unadjusted" or page.get("symbol") != symbol
                            or page.get("timespan") != "M5" or page.get("sessions") != ["PRE", "RTH"]
                            or not isinstance(rows, list) or len(rows) > 1200):
                        raise ValueError("incompatible compressed page")
                    for row in rows:
                        if (not isinstance(row, list) or len(row) != 6 or type(row[0]) is not int
                                or not page["start"] <= row[0] < page["end"] or row[0] % 300
                                or not all(type(v) in (float, int) and isfinite(v) for v in row[1:])
                                or not 0 < row[3] <= row[1] <= row[2] or not row[3] <= row[4] <= row[2] or row[5] < 0):
                            raise ValueError("invalid compressed M5 print")
                        instant, record = row[0], tuple(row[1:])
                        if unique.setdefault(instant, record) != record:
                            conflicts.add(instant)
                    if len(unique) > 100_000:
                        raise ValueError("selection archive exceeds 100000 rows per symbol")
            for path in sorted(paths):
                if self.check is not None:
                    self.check()
                if path.stat().st_size > 2 * 1024 * 1024:
                    raise ValueError("selection archive page exceeds 2 MB")
                page = json.loads(path.read_text(encoding="utf-8"))
                if (not _object(page) or _unusable(page, live=False)
                        or page.get("source") != "Webull OpenAPI" or page.get("adjustment") != "unadjusted"
                        or page.get("symbol", symbol) != symbol or page.get("timespan", "M5") != "M5"):
                    continue
                for row in page.get("bars", []):
                    if not _object(row) or _unusable(row, live=False):
                        continue
                    stamp = market_time(row.get("time"))
                    if (stamp is not None and row.get("symbol", symbol) == symbol
                            and row.get("timespan", "M5") == "M5" and (record := _observed_values(row)) is not None):
                        instant = stamp.timestamp()
                        if unique.setdefault(instant, record) != record:
                            conflicts.add(instant)
                if len(unique) > 100_000:
                    raise ValueError("selection archive exceeds 100000 rows per symbol")
            times = array("d", sorted(unique.keys() - conflicts))
            values = array("d", (v for t in times for v in unique[t]))
            self.cache[symbol] = (times, values)
            self.cache_bytes += (len(times) + len(values)) * 8
            while self.cache_bytes > 32 * 1024 * 1024 or len(self.cache) > 400:
                _, (old_times, old_values) = self.cache.popitem(last=False)
                self.cache_bytes -= (len(old_times) + len(old_values)) * 8
        self.cache.move_to_end(symbol)
        return self.cache[symbol]

    @staticmethod
    def _between(times: array[float], values: array[float], start: datetime, last: datetime) -> list[Bar]:
        left = bisect_left(times, start.timestamp())
        right = bisect_right(times, last.timestamp())
        return [Bar(datetime.fromtimestamp(times[i], EASTERN).isoformat(), *values[i * 5:i * 5 + 5])
                for i in range(left, right)]

    def bars(self, symbol: str, when: datetime) -> list[Bar]:
        times, values = self._load(symbol)
        bounds = window(when)
        if bounds is None:
            return []
        # Most daily-only/regular-only archives lack the premarket window. Do not
        # materialize weeks of bars when even the first required bar is absent.
        first = bisect_left(times, bounds[0].timestamp())
        if first == len(times) or times[first] != bounds[0].timestamp():
            return []
        return self._between(times, values, when - LOOKBACK, when - INTERVAL)

    def reach(self, symbol: str, when: datetime) -> ReachValues:
        """The live reach evidence recomputed from archived bars that had completed by `when`."""
        cutoff = reach_cutoff(when)
        if cutoff is None:
            return dict(NO_REACH)  # type: ignore[return-value]
        times, values = self._load(symbol)
        found = reach(self._between(times, values, cutoff - LOOKBACK, cutoff - INTERVAL), cutoff)
        if found["prior_session_range"] is None and found["premarket_range"] is None:
            return dict(NO_REACH)  # type: ignore[return-value]
        return found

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
                if "reach_rules" not in row:
                    row.update(self.reach(row["symbol"], when))
                if row.get("selection_rules") is not None:
                    continue
                features = self.features(row["symbol"], when)
                row.update(features)
                count += int(features["same_time_relative_volume"] is not None or features["market_relative_strength"] is not None)
        return count
