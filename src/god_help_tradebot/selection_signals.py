"""Causal, optional ranking inputs shared by discovery and historical research."""

from __future__ import annotations

import gzip
import json
import logging
from array import array
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from dataclasses import replace
from datetime import datetime, timedelta
from math import isfinite
from pathlib import Path
from statistics import median
from typing import Any, Callable, TypeGuard, TypedDict, cast

from .broker import US_STOCK_CATEGORY, is_rate_limit_error
from .config import BotConfig
from .orderflow import market_time
from .patterns import Bar, bars_from_response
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
BENCHMARKS = ("SPY", "QQQ")
LOG = logging.getLogger("god_help_tradebot")


class SignalValues(TypedDict):
    same_time_relative_volume: float | None
    market_relative_strength: float | None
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
    def matches(row: dict[str, Any]) -> bool:
        return (str(row.get("symbol", symbol)).upper() == symbol
                and str(row.get("timespan", "M5")).upper() == "M5"
                and not row.get("partial") and row.get("complete") is not False)

    if _object(payload):
        if not matches(payload):
            raise ValueError("incomplete or mismatched M5 response")
        payload = payload.get("result", payload.get("data"))
    if not _series(payload) or len(payload) > 1:
        raise ValueError("invalid M5 series")
    if not payload:
        return []
    group = payload[0]
    rows = group.get("result", group.get("data"))
    if (not matches(group) or not _series(rows) or len(rows) > 1200
            or any(not matches(row) for row in rows)):
        raise ValueError("incomplete or mismatched M5 series")
    # The generic parser substitutes zero for missing values. Never count these
    # as observed volume, or a boolean as a price, in either live or archived data.
    valid = []
    for row in rows:
        try:
            if all(not isinstance(row[k], bool) and isfinite(float(row[k]))
                   for k in ("open", "high", "low", "close", "volume")):
                valid.append(row)
        except (KeyError, ValueError, TypeError, OverflowError):
            continue
    if rows and not valid:
        raise ValueError("no usable M5 prices or volumes")
    return bars_from_response([{"result": valid}])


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
    # No-trade placeholders are not prints, even if their prices differ.
    rows = {stamp: bar for stamp, bar in _rows(bars, end).items() if bar.volume > 0}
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


class LiveSelectionSignals:
    """Bounded read-only collection: shared benchmarks and three rotating symbols per scan."""

    def __init__(self) -> None:
        self.cache: OrderedDict[str, tuple[datetime, list[Bar]]] = OrderedDict()
        self.reach: dict[str, ReachValues] = {}
        self.reach_day: Any = None
        self.offset = 0

    def enrich(self, broker: Any, snapshots: list[MarketSnapshot], when: datetime,
               config: BotConfig | None = None) -> list[MarketSnapshot]:
        bounds = window(when)
        if bounds is None or not snapshots:
            return snapshots
        cutoff = bounds[1]
        if self.reach_day != cutoff.date():
            self.reach, self.reach_day = {}, cutoff.date()
        ordered = sorted(snapshots, key=lambda s: (max(explosive_score(s), explosive_score(s, "short")), s.symbol))
        # Cover both the strongest main reads and weakest fallback reads before
        # moving inward, rather than favoring alphabetically early tickers.
        priority: list[str] = []
        for index in range((len(ordered) + 1) // 2):
            priority.extend((ordered[-1 - index].symbol, ordered[index].symbol))
        symbols = list(dict.fromkeys(priority))
        offset = self.offset % len(symbols)
        preferred = symbols[:2]
        if config is not None and config.timed_trailing_mode:
            longs, shorts, weak = history_priorities(snapshots, config)
            # A cached leader should not cost its entire side the next scan.
            # Refresh the strongest profiles first at each new cutoff. Then
            # measure unseen names so coverage grows beyond repeated leaders.
            preferred = []
            for cohort in (longs, shorts, weak):
                due = [s for s in cohort if s not in self.cache or self.cache[s][0] != cutoff]
                if due:
                    preferred.append(next((s for s in due if s not in self.reach), due[0])
                                     if due[0] != cohort[0] else due[0])
            preferred.extend(s for s in longs + shorts if s not in self.reach)
            preferred.extend(longs + shorts + weak)
        else:
            preferred.extend(s.symbol for s in reversed(ordered) if s.symbol not in self.reach)
        selected: list[str] = []
        for symbol in dict.fromkeys(preferred + symbols[offset:] + symbols[:offset]):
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
                # This real-time request can include the bar starting at end_time.
                # Historical requests use a different boundary. _rows also filters locally.
                response = broker.session.data_client.market_data.get_batch_history_bar(
                    [symbol], "US_ETF" if symbol in BENCHMARKS else US_STOCK_CATEGORY, "M5",
                    count=1200, real_time_required=True,
                    trading_sessions=["PRE", "RTH"], end_time=int(cutoff.timestamp() * 1000) - 1,
                )
                if response.status_code != 200:
                    raise RuntimeError(f"HTTP Status: {response.status_code}")
                self.cache[symbol] = (cutoff, m5_bars(response.json(), symbol))
                if symbol not in BENCHMARKS:
                    found = reach(self.cache[symbol][1], when)
                    if found["reach_rules"] is not None:
                        self.reach[symbol] = found
            except Exception as error:
                if is_rate_limit_error(error):
                    raise
                LOG.warning("[selection_signal_wait] %s %s; no new signal evidence", symbol, type(error).__name__)
        while len(self.cache) > 402:
            self.cache.popitem(last=False)
        while len(self.reach) > 400:
            self.reach.pop(next(iter(self.reach)))
        benchmarks = {s: self.cache[s][1] for s in BENCHMARKS if s in self.cache and self.cache[s][0] == cutoff}
        result: list[MarketSnapshot] = []
        for snapshot in snapshots:
            cached = self.cache.get(snapshot.symbol)
            bars = cached[1] if cached is not None and cached[0] == cutoff else []
            result.append(replace(snapshot, **calculate(bars, benchmarks, when),
                                  **self.reach.get(snapshot.symbol, NO_REACH)))
        LOG.info("[selection_signals] rules=%s candidates=%s matched_volume=%s market_strength=%s; missing inputs leave ranking unchanged",
                 SELECTION_RULES, len(result), sum(s.same_time_relative_volume is not None for s in result),
                 sum(s.market_relative_strength is not None for s in result))
        LOG.info("[reach_evidence] rules=%s candidates=%s measured=%s ready=%s",
                 REACH_RULES, len(result), sum(s.reach_rules is not None for s in result),
                 sum(reach_ready(s) for s in result))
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
                    if (page.get("version") != 1 or page.get("source") != "Webull OpenAPI"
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
                if (page.get("source") != "Webull OpenAPI" or page.get("adjustment") != "unadjusted"
                        or page.get("symbol", symbol) != symbol or page.get("timespan", "M5") != "M5"):
                    continue
                for row in page.get("bars", []):
                    stamp = market_time(row.get("time"))
                    if (stamp is not None and row.get("symbol", symbol) == symbol
                            and row.get("timespan", "M5") == "M5"):
                        instant = stamp.timestamp()
                        record = tuple(float(row[n]) for n in ("open", "high", "low", "close", "volume"))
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
