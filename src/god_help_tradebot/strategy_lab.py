"""Strategy Lab dispatches the installed bracket strategy to execution_lab on recorded decisions.

The following bar-based studies apply only to the historical peak strategy.

The research worker runs this on every launch, market open or closed. It reads the bar archive the
history collector keeps under `research/webull/bars` (about five years of daily bars and up to 180 days
of intraday bars):

* ranks the main screens and weakest-read fallback on each stored day's opening proxy;
* replays CORE limit entries, the fixed 10% stop and the closing-minute exit on M5 and separately on observed
  M1 bars;
* replays the multi-signal peak exit (`peak.py`) once per sample and judges it under a bounded grid of
  `peak_exit_score` x `peak_min_run_percent` around the configured values, grading every exit with the live
  peak logger's rule (`state.peak_allowed_percent`);
* grades a bounded suite of stresses on the same evidence, then rotates the displayed scenario.

A candidate is published through `lab-findings.json` only when out-of-sample, repeated, stress-tested evidence
says it beats the configured baseline (see `PEAK GATES`); otherwise the findings publish `{}` and the bot keeps
its configured settings. The work is resumable: per-symbol results live in `lab-cache/`, so every run advances
within its budget and unchanged inputs are reused in milliseconds. `strategy_lab.log` records every step in
plain words so the lab's real work can be read at any time.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import random
import statistics
import time
from array import array
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from itertools import islice
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable, Iterable, NamedTuple

from . import peak
from . import state as bot_state
from .backtest import research_strategy
from .config import LAB_BOUNDS, LAB_PARAMETERS, STRATEGY_EPOCH, BotConfig, regular_session_strategy
from .monitor import FALLBACK_MIN_VOLUME
from .orderflow import market_time
from .research import LAB_FINDINGS_VERSION, read_json, write_json
from .risk import affordable_buy_limit, buffered_limit_price
from .schedule import EASTERN, _load_override_calendar, get_trading_session
from .screen import (
    MarketSnapshot,
    RankedCandidate,
    explosive_score,
    fallback_read_score,
    rank_opening_profiles,
    screen_candidates,
    screen_fade_candidates,
    screen_loser_candidates,
    screen_prepop_candidates,
)
from .webull_history import MAX_M1_KEYS, M1_BUDGET, normalize_symbol
from .selection_signals import (BENCHMARKS, MAX_HISTORY, MIN_HISTORY, SELECTION_RULES, SelectionArchive,
                                _unusable, premarket_rejections)

LAB_VERSION = 10
ENTRY_RULES = "opening-cohort-single-buffered-limit-next-open-v2"
STARTING_CASH = 100_000.0
REPORT_FILE = "strategy-lab.json"
FINDINGS_FILE = "lab-findings.json"
STATE_FILE = "strategy-lab-state.json"
ERROR_FILE = "strategy-lab-error.json"
LOG_FILE = "strategy_lab.log"

# Daily selection uses the opening print; daily bars cannot reconstruct the premarket scan.
MIN_PRIOR_ROWS = 11  # prior close, then ten earlier sessions for the average volume
MAX_GAP_DAYS = 5
MIN_DAY_SYMBOLS = 10
MAX_ROWS_PER_SYMBOL = 4095  # row indexes share a 12-bit code with the symbol index

# Intraday stop/close studies.
M5_WINDOW_DAYS = 180
STAMP_LOOKBACK_DAYS = 21
RANKED_PER_DAY = 25
SAMPLES_PER_DAY = 10
COVERAGE = 0.90
OPEN_MINUTE = 570
M1_STUDY_SECONDS = 90.0  # within, not in addition to, the worker deadline

BOOTSTRAP_ROUNDS = 200
HISTORY_LIMIT = 60
BUDGET_SECONDS = 300.0  # each run advances the cached work; a complete evaluation takes a bounded number of runs
RESUME_GAP = timedelta(minutes=5)  # an unfinished run resumes at the next worker launch, but never loops within one
MIN_RERUN = timedelta(hours=6)  # the collector adds pages every minute; re-running more often only repeats the same answer
PROGRESS_SECONDS = 15.0
FLUSH_SECONDS = 30.0
CACHE_DIR = "lab-cache"
FEATURES_FILE, M5_FILE, M1_FILE = "features.json", "m5.json", "m1.json"
CACHE_MAX_BYTES = 16 * 1024 * 1024  # a decoded JSON cache is several times its size in memory (RLIMIT_AS 384 MB)
PARTIAL_STATUSES = ("time_budget_exceeded", "partial_m1_budget")

# Peak-exit study: the grid is always relative to the configured baseline and clamped to the lab's bounds.
SCORE_STEPS = (-6.0, -4.0, -2.0, 0.0, 2.0, 4.0, 6.0)
RUN_STEPS = (-1.0, -0.5, 0.0, 0.5, 1.0)
WARMUP_BARS = 30  # stored pre-open M5 bars that warm the detector's indicators (M1 archives are regular hours only)

# PEAK GATES: a candidate is published only if every one holds (see `analyze_peak` / `advance_peak_state`).
SELECTION_SHARE = 0.60  # earliest share of the days only picks the winner; the rest confirms it
CONFIRM_BLOCKS = 4  # confirmation days: three walk-forward folds plus a final untouched holdout
MIN_CONFIRM_SAMPLES = 150
MIN_CONFIRM_DAYS = 30
M1_MIN_SAMPLES = 40  # an M1 tape this thin cannot veto; promotion then rests on M5 alone, and says so
MIN_HIT_GAIN = 1.5  # peak hit rate points
MIN_RETURN_GAIN = 0.15  # mean net return, percent
NONINFERIOR_HIT = 0.5
NONINFERIOR_RETURN = 0.05
NOISE_HIT = 2.0  # per fold, per stress and on M1 a candidate may trail the baseline by no more than this
NOISE_RETURN = 0.25
MIN_STRESS_SAMPLES = 30  # a stress or tape thinner than this cannot certify a candidate
PROMOTION_BOOTSTRAP_ROUNDS = 400
CONFIRM_RUNS = 2  # consecutive runs on genuinely new data in which the same candidate qualified
MIN_CHANGE_DAYS = 3
WITHDRAW_RUNS = 2

ENTRY_PROXY = ("Model ONE marketable limit using a regular-session opening print as a proxy for the missing touch, "
               "with the configured per-book buffer, tick and one-share affordability. No cancel/replace is modeled. "
               "Only the immediately following observed bar open strictly inside the limit qualifies; "
               "the slippage-adjusted modeled fill must also respect the limit. Stops and returns use that modeled fill. "
               "A wick, missing bar or exit bar cannot establish entry; skipped samples are unresolved, not proven unfilled.")
LIMITS = (
    "Selection uses matched-time M5 volume and SPY/QQQ-relative returns only where completed unadjusted M5 archives support them. Daily-only history cannot supply either; missing coverage is reported, not fabricated.",
    "Signals are rebuilt from bars only (no historical news, analytics, order book or quotes); the opening print against the prior close is an opening-time selection proxy, not a reconstruction of the 09:00 premarket scan.",
    "Daily prices are forward-adjusted, so historical affordability is approximate; symbols were collected because they recently moved, which favors survivors and past winners.",
    "Daily OHLC cannot establish a subsequent eligible entry print before the deadline. Daily results count selections only: no inferred fills, returns, stops or compounded buying power.",
    "M5 stamps are inferred per symbol from prior sessions' edge volumes, never from that day's or later volumes; inconclusive cases are excluded. M5 cannot resolve 15:59: it exits at the final five-minute bar OPEN (normally 15:55), excluding that bar's future range. Only M1 uses the observed closing-minute open.",
    "Live fallback begins on a fresh regular-session scan after main is exhausted from 09:30 onward, stays eligible for later fresh scans, and trades the weakest eligible read inversely. No observations do not establish main exhaustion. Bars grade an opening cohort only: no intraday rescans, confirmations, tape, learned quality levels or quote/borrow checks are reconstructed. Delayed entry stresses the same selection, not a new candidate.",
    "Intraday studies evaluate independent ranked samples, not historical orders or a daily portfolio. Coverage and both session edges are required ex post; missing archives can bias the sample. Both tiers use a 10% stop.",
    ENTRY_PROXY,
    "The separate one-minute study uses observed, unadjusted Webull regular-session bars only. Missing minutes are not filled, OHLC cannot resolve intra-minute execution or guarantee fills, and it is a confirmation tape: it can veto a candidate the five-minute tape favors, never promote one alone.",
    "The 180-calendar-day intraday study window ends at the newest eligible daily archive date, not the worker's wall clock. Backfills may be stale; unchanged evidence is reused, not a new observation.",
    "Affordability uses fixed simulated cash, not the live account. The model cannot verify spreads, quote-based order prices, earlier fills, queue position, depth, chases or partial fills; an eligible print is not an execution confirmation.",
    "Holding paths with missing intervals are unresolved. The perfect-peak ceiling uses hindsight, including after a stop; it is not an attainable return or a selection input.",
    "The peak-exit replay has no historical news or order book, so the detector's flow and news signals are absent, `confirm_polls` is fixed at 1 and the logger's adaptive sensitivity at 0. The detector is designed for one-minute bars: the 180-day archive is five-minute, so its results only approximate the live thresholds. Five-minute replays warm the indicators with up to 30 stored pre-open bars; the regular-hours-only one-minute archive has none.",
    "Peak hits are graded on modeled fills with the live logger's rule (`state.peak_allowed_percent`) against the post-entry extreme; a hit rate is not an attainable return. The slippage and gap-through stresses re-price the baseline signal path and only late entry re-reads the series. A published value is a bounded neighbour of the configured one; the selection/confirmation split moves as days arrive, so persistence over runs with new data, not any single split, guards a promotion.",
)


@dataclass(frozen=True)
class Scenario:
    name: str
    note: str
    slippage: float = 0.10  # percent per side
    borrow_denied: float = 0.0  # share of short entries the borrow desk refuses
    entry_delay_bars: int = 0  # five-minute intervals skipped before pricing the order
    gap_through: bool = False  # stress stop execution at the touched bar's worst price
    bootstrap: bool = False
    recent_only: bool = False


SCENARIOS = (
    Scenario("baseline", "0.10% slippage per side"),
    Scenario("wide_slippage", "0.35% slippage per side", slippage=0.35),
    Scenario("borrow_denied", "30% of shorts refused by the borrow desk", borrow_denied=0.30),
    Scenario("late_entry", "intraday limit priced 15 elapsed minutes late", entry_delay_bars=3),
    Scenario("bootstrap", "200 resamples of the days with replacement", bootstrap=True),
    Scenario("recent_regime", "only the most recent 40% of candidate days within each study", recent_only=True),
    Scenario("gap_through", "stop exits fill at the worst price of the bar; losses can exceed 10%", gap_through=True),
)


# The distinct price/stop models behind the scenarios (slippage %, delay bars, gap-through); each sample is replayed once per model.
MODELS = tuple(dict.fromkeys((s.slippage, s.entry_delay_bars, s.gap_through) for s in SCENARIOS))
MODEL_OF = {s.name: MODELS.index((s.slippage, s.entry_delay_bars, s.gap_through)) for s in SCENARIOS}
MODEL_SCENARIOS = tuple(Scenario("price_path", "", slippage, entry_delay_bars=delay, gap_through=gap)
                        for slippage, delay, gap in MODELS)
# Models that share an entry delay share one detector pass (the first listed model leads and prices the entry).
DELAY_GROUPS = tuple(tuple(index for index, model in enumerate(MODELS) if model[1] == delay)
                     for delay in dict.fromkeys(model[1] for model in MODELS))


def scenario_for(day: date) -> Scenario:
    """One stress scenario per Eastern calendar day, market open or not, so every kind gets its turn."""
    return SCENARIOS[day.toordinal() % len(SCENARIOS)]


def borrow_denied(symbol: str, ordinal: int, share: float) -> bool:
    if share <= 0:
        return False
    return hashlib.sha256(f"{symbol}:{ordinal}".encode()).digest()[0] / 256 < share


class LabBudgetExceeded(Exception):
    pass


class M1ArchiveBudgetExceeded(Exception):
    pass


class Budget:
    def __init__(self, seconds: float) -> None:
        self.deadline = time.monotonic() + seconds
        self.stage = "start"  # what the run was doing, for the log if the deadline arrives

    def check(self) -> None:
        if time.monotonic() > self.deadline:
            raise LabBudgetExceeded("strategy lab time budget exhausted")


class LabLog:
    """The dedicated rotating `strategy_lab.log` (1 MB x 3), kept in `lines` as well."""

    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self.lines: list[str] = []
        self.logger = logging.getLogger("god_help_tradebot.strategy_lab")
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False
        for handler in list(self.logger.handlers):
            handler.close()
            self.logger.removeHandler(handler)
        self.handler = RotatingFileHandler(directory / LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        self.handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        self.logger.addHandler(self.handler)

    def __call__(self, tag: str, message: str, *, level: int = logging.INFO) -> None:
        line = f"[{tag}] {message}"
        self.lines.append(line)
        self.logger.log(level, line)

    def close(self) -> None:
        self.logger.removeHandler(self.handler)
        self.handler.close()


# --- Loading -------------------------------------------------------------------------------------


@lru_cache(maxsize=4096)
def _ordinal(day_text: str) -> int | None:
    try:
        return date.fromisoformat(day_text).toordinal()
    except ValueError:
        return None


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _page_rows(path: Path) -> list[dict[str, Any]]:
    try:
        if path.stat().st_size > 2 * 1024 * 1024:
            return []
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    symbol, _, span = path.parent.name.rpartition("-")
    if (not isinstance(payload, dict) or payload.get("symbol", symbol) != symbol or payload.get("timespan", span) != span
            or span == "M5" and (payload.get("source") != "Webull OpenAPI" or payload.get("adjustment") != "unadjusted")):
        return []
    rows = payload.get("bars")
    return [row for row in rows if isinstance(row, dict) and row.get("symbol", symbol) == symbol
            and row.get("timespan", span) == span] if isinstance(rows, list) and len(rows) <= 1200 else []


def _ohlcv(row: dict[str, Any]) -> tuple[float, float, float, float, float] | None:
    values = [_finite(row.get(key)) for key in ("open", "high", "low", "close", "volume")]
    if any(value is None for value in values):
        return None
    open_, high, low, close, volume = values  # type: ignore[misc]
    if min(open_, high, low, close) <= 0 or volume < 0 or not low <= min(open_, close) <= max(open_, close) <= high:
        return None
    return open_, high, low, close, volume


_TWO = {f"{number:02d}": number for number in range(100)}


@lru_cache(maxsize=2048)
def _eastern_offset(ordinal: int) -> str:
    """The Eastern UTC offset text (for example `-05:00`) at noon of that date."""
    return datetime.fromordinal(ordinal).replace(hour=12, tzinfo=EASTERN).isoformat()[-6:]


def five_minute_stamp(value: Any, step: int = 5) -> tuple[int, int] | None:
    """(date ordinal, minute of day) of a bar stamped on a whole `step` minute, as `market_time` would read it.

    The archive's own `YYYY-MM-DDTHH:MM:00-05:00` text is decoded directly; any other form (epochs, `Z`, other
    offsets, fractions, odd hours around a clock change) takes the general path, so the answer is the same.
    """
    if type(value) is str and len(value) == 25 and value[10] == "T" and value[13] == ":" and value[16:19] == ":00":
        hour, minute, ordinal = _TWO.get(value[11:13]), _TWO.get(value[14:16]), _ordinal(value[:10])
        if (hour is not None and minute is not None and 4 <= hour <= 20 and minute < 60 and ordinal is not None
                and value[19:] == _eastern_offset(ordinal)):
            return (ordinal, hour * 60 + minute) if minute % step == 0 else None
    stamp = market_time(value)
    if stamp is None or stamp.second or stamp.microsecond or stamp.minute % step:
        return None
    return stamp.toordinal(), stamp.hour * 60 + stamp.minute


@dataclass
class SymbolBars:
    symbol: str
    day: array
    open: array
    high: array
    low: array
    close: array
    volume: array


class DailyStore:
    """Columnar daily bars; `by_day` maps a date ordinal to packed (symbol << 12 | row) codes."""

    def __init__(self) -> None:
        self.bars: list[SymbolBars] = []
        self.by_day: dict[int, list[int]] = {}
        self.rows = 0
        self.bad_rows = 0
        self.next_ordinal: int | None = None

    def span(self) -> tuple[date, date] | None:
        if not self.by_day:
            return None
        return date.fromordinal(min(self.by_day)), date.fromordinal(max(self.by_day))


def load_daily(directory: Path, last_ordinal: int, budget: Budget | None = None,
               log: Callable[..., None] | None = None) -> DailyStore:
    """Read every `<SYMBOL>-D` archive; rows after `last_ordinal` (an unfinished day) are ignored."""
    store = DailyStore()
    if not directory.is_dir():
        return store
    folders = sorted(directory.glob("*-D"))
    progress = Progress(log, "daily archives", len(folders))
    for folder in folders:
        progress.step()
        if budget is not None:
            budget.check()
        symbol = normalize_symbol(folder.name[:-2])
        if symbol is None or not folder.is_dir():
            continue
        rows: dict[int, tuple[float, float, float, float, float]] = {}
        for path in sorted(folder.glob("*.json")):
            if budget is not None:
                budget.check()
            for row in _page_rows(path):
                ordinal = _ordinal(str(row.get("time", ""))[:10])
                values = _ohlcv(row)
                if ordinal is None or values is None:
                    store.bad_rows += 1
                elif ordinal <= last_ordinal:
                    rows[ordinal] = values
                elif store.next_ordinal is None or ordinal < store.next_ordinal:
                    store.next_ordinal = ordinal
        if len(rows) <= MIN_PRIOR_ROWS:
            continue
        ordered = sorted(rows)[-MAX_ROWS_PER_SYMBOL:]
        index = len(store.bars)
        store.bars.append(SymbolBars(
            symbol, array("i", ordered), *(array("d", (rows[day][column] for day in ordered)) for column in range(5)),
        ))
        for position, ordinal in enumerate(ordered):
            store.by_day.setdefault(ordinal, []).append((index << 12) | position)
        store.rows += len(ordered)
    progress.finish(f"{len(store.bars)} symbols, {store.rows:,} bars")
    return store


def folder_signatures(directory: Path) -> dict[str, str]:
    """A short digest of every archive folder's page names, sizes and mtimes: unchanged pages are never re-read."""
    signatures: dict[str, str] = {}
    if not directory.is_dir():
        return signatures
    for folder in sorted(directory.iterdir()):
        if folder.name.rpartition("-")[2] not in {"D", "M1", "M5"} or not folder.is_dir():
            continue
        digest = hashlib.sha256()
        for path in sorted(folder.glob("*.json")):
            try:
                stat = path.stat()
            except OSError:
                continue
            digest.update(f"{path.name}:{stat.st_size}:{stat.st_mtime_ns};".encode())
        signatures[folder.name] = digest.hexdigest()[:16]
    return signatures


def data_fingerprint(directory: Path, signatures: dict[str, str] | None = None) -> str:
    signatures = folder_signatures(directory) if signatures is None else signatures
    digest = hashlib.sha256()
    for name in sorted(signatures):
        digest.update(f"{name}:{signatures[name]};".encode())
    return digest.hexdigest()[:16]


class LabCache:
    """JSON files under `<research root>/lab-cache`, each tagged with the study key; stale or unreadable means empty."""

    def __init__(self, directory: Path | None, key: str) -> None:
        self.directory = directory
        self.key = key
        self.saved_at = time.monotonic()

    def load(self, name: str) -> dict[str, Any]:
        if self.directory is None:
            return {}
        path = self.directory / name
        try:
            if path.stat().st_size > CACHE_MAX_BYTES:
                return {}
            payload = read_json(path)
        except (OSError, ValueError):
            return {}
        symbols = payload.get("symbols") if isinstance(payload, dict) and payload.get("key") == self.key else None
        return symbols if isinstance(symbols, dict) else {}

    def save(self, name: str, symbols: dict[str, Any]) -> None:
        self.saved_at = time.monotonic()
        if self.directory is None:
            return
        path = self.directory / name
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            write_json(path, {"key": self.key, "symbols": symbols}, compact=True)
            if path.stat().st_size > CACHE_MAX_BYTES:
                # load() refuses a file this big, which would redo everything every run: keep the symbols that fit.
                sizes = {symbol: len(json.dumps(entry, separators=(",", ":"))) for symbol, entry in symbols.items()}
                kept, total = dict(symbols), sum(sizes.values()) + 8 * len(sizes)
                for symbol in sorted(sizes, key=sizes.__getitem__, reverse=True):
                    if total <= CACHE_MAX_BYTES * 9 // 10:
                        break
                    total -= sizes[symbol] + 8
                    del kept[symbol]
                write_json(path, {"key": self.key, "symbols": kept}, compact=True)
        except (OSError, ValueError, TypeError):
            pass  # a cache that cannot be written only costs the next run its time

    def due(self) -> bool:
        return time.monotonic() - self.saved_at >= FLUSH_SECONDS


class Progress:
    """`[lab_progress]` lines at most every PROGRESS_SECONDS, so a stage that stalls is visible in the log."""

    def __init__(self, log: Callable[..., None] | None, stage: str, total: int) -> None:
        self.log = log
        self.stage = stage
        self.total = total
        self.done = 0
        self.started = self.logged = time.monotonic()

    def step(self, count: int = 1, detail: str = "") -> None:
        self.done += count
        if self.log is not None and time.monotonic() - self.logged >= PROGRESS_SECONDS:
            self._line(detail)

    def finish(self, detail: str = "") -> None:
        if self.log is not None:
            self._line(detail or "done")

    def _line(self, detail: str) -> None:
        self.logged = time.monotonic()
        self.log("lab_progress", f"{self.stage} {self.done}/{self.total} after {self.logged - self.started:.0f}s"  # type: ignore[misc]
                 + (f"; {detail}" if detail else ""))


# --- Daily selection: the real screens on the opening proxy -----------------------------------------


class Pick(NamedTuple):
    symbol: str
    long: bool
    profile: str
    score: float
    day_open: float
    day_high: float
    day_low: float
    day_close: float


class DayPicks(NamedTuple):
    ordinal: int
    symbols: int
    main: tuple[Pick, ...]
    fallback: tuple[Pick, ...]
    explosive: tuple[tuple[str, bool], ...]
    selection_snapshots: tuple[MarketSnapshot, ...] = ()


class Trade(NamedTuple):
    ordinal: int
    symbol: str
    long: bool
    profile: str
    ret: float
    kind: str
    ceiling: float


PROFILE_PRIORITY = {"prepop": 0, "momentum": 1, "fade": 2, "loser": 3}


def day_snapshots(store: DailyStore, ordinal: int) -> tuple[list[MarketSnapshot], dict[str, tuple[float, float, float, float]]]:
    """Approximate opening-time selection using the open against yesterday's close and volume."""
    snapshots: list[MarketSnapshot] = []
    sessions: dict[str, tuple[float, float, float, float]] = {}
    for code in store.by_day.get(ordinal, ()):
        bars = store.bars[code >> 12]
        row = code & 0xFFF
        if row < MIN_PRIOR_ROWS or ordinal - bars.day[row - 1] > MAX_GAP_DAYS:
            continue
        window = bars.volume[row - MIN_PRIOR_ROWS:row - 1]
        average = sum(window) / len(window)
        previous_close = bars.close[row - 1]
        price = bars.open[row]
        if average <= 0:
            continue
        snapshots.append(MarketSnapshot(
            symbol=bars.symbol, price=price, change_percent=(price / previous_close - 1) * 100,
            volume=int(bars.volume[row - 1]), average_volume=int(average), bid=price, ask=price,
            day_low=min(previous_close, price), day_high=max(previous_close, price),
            previous_close=previous_close, live_quote_available=False,
        ))
        sessions[bars.symbol] = (price, bars.high[row], bars.low[row], bars.close[row])
    return snapshots, sessions


def rank_main(snapshots: list[MarketSnapshot], config: BotConfig) -> list[tuple[RankedCandidate, str]]:
    """The live roster order: highest score first, pre-pop > momentum > fade > loser on ties."""
    if config.timed_trailing_mode:
        combined = [(p.candidate, p.profile) for p in rank_opening_profiles(snapshots, config)]
    else:
        combined = [(item, "momentum") for item in screen_candidates(snapshots, config)]
        combined += [(item, "prepop") for item in screen_prepop_candidates(snapshots, config)]
        combined += [(item, "fade") for item in screen_fade_candidates(snapshots, config)]
        combined += [(item, "loser") for item in screen_loser_candidates(snapshots, config)]
        combined.sort(key=lambda pair: (-pair[0].score, PROFILE_PRIORITY[pair[1]], pair[0].snapshot.symbol))
    seen: set[str] = set()
    ranked = []
    for item, profile in combined:
        if item.snapshot.symbol not in seen:
            seen.add(item.snapshot.symbol)
            ranked.append((item, profile))
    return ranked


def rank_fallback(snapshots: list[MarketSnapshot], config: BotConfig) -> list[tuple[float, MarketSnapshot, bool]]:
    """The weakest read first, as (score, snapshot, trade_long): a bullish read is shorted, a bearish one bought."""
    pool = []
    for snapshot in snapshots:
        score = fallback_read_score(snapshot, config)
        if score is None:
            continue
        bullish = snapshot.change_percent > 0
        pool.append((score, snapshot.symbol, snapshot, bullish != config.paradox_fallback))
    pool.sort(key=lambda item: (item[0], item[1]))
    return [(score, snapshot, long) for score, _, snapshot, long in pool]


def rank_explosive(snapshots: list[MarketSnapshot], config: BotConfig, buying_power: float = STARTING_CASH) -> tuple[tuple[str, bool], ...]:
    """The day's most explosive movers and the side of their stronger read (the five-minute study's universe)."""
    ranked = []
    for snapshot in snapshots:
        if (snapshot.change_percent == 0 or not config.accepts_price(snapshot.price)
                or snapshot.price > buying_power or snapshot.volume < FALLBACK_MIN_VOLUME):
            continue
        long_score = explosive_score(snapshot, "long", config.selection_profile)
        short_score = explosive_score(snapshot, "short", config.selection_profile)
        ranked.append((-max(long_score, short_score), snapshot.symbol, long_score >= short_score))
    ranked.sort()
    return tuple((symbol, long) for _, symbol, long in ranked[:RANKED_PER_DAY])


PRE_START = 240  # 04:00 ET, the first stamp of the completed premarket window at the open
PRE_BARS = (OPEN_MINUTE - PRE_START) // 5
HISTORY_LOOKBACK = 20  # calendar days before the decision day: `selection_signals.LOOKBACK` is 21 days from 09:30


class _PremarketDay(NamedTuple):
    volume: float
    opening: float
    close: float
    high_rejected: bool | None
    low_rejected: bool | None


def premarket_features(folder: Path, budget: Budget | None = None) -> dict[int, _PremarketDay]:
    """One compact record per day with all 66 premarket M5 bars validated."""
    days: dict[int, dict[int, tuple[float, float, float, float, float]]] = {}
    conflicts: set[tuple[int, int]] = set()
    for path in sorted(folder.glob("*.json")):
        if budget is not None:
            budget.check()
        for row in _page_rows(path):
            stamp = five_minute_stamp(row.get("time"))
            if stamp is None or not PRE_START <= stamp[1] < OPEN_MINUTE:
                continue
            values = _ohlcv(row)
            if values is None:
                continue
            day = days.setdefault(stamp[0], {})
            if stamp[1] in day and day[stamp[1]] != values:
                conflicts.add(stamp)
            day[stamp[1]] = values
    result: dict[int, _PremarketDay] = {}
    for ordinal, day in days.items():
        if len(day) != PRE_BARS or any((ordinal, minute) in conflicts for minute in day):
            continue
        ordered = [day[minute] for minute in range(PRE_START, OPEN_MINUTE, 5)]
        result[ordinal] = _PremarketDay(sum(bar[4] for bar in ordered), ordered[0][0], ordered[-1][3],
                                        *premarket_rejections(ordered))
    return result


def _feature_days(entry: Any) -> dict[int, _PremarketDay] | None:
    try:
        days = {int(key): value for key, value in entry["days"].items()}
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    for value in days.values():
        if not (isinstance(value, list) and len(value) == 5
                and all(_finite(item) is not None for item in value[:3])
                and value[0] >= 0 and min(value[1:3]) > 0
                and all(v is None or type(v) is bool for v in value[3:])):
            return None
    return {day: _PremarketDay(*value) for day, value in days.items()}


class PremarketSignals:
    """`SelectionArchive`'s opening-time signals, with each symbol's archive read once.

    `SelectionArchive` re-parses a symbol's whole archive for every (day, symbol) its small cache cannot hold,
    which is what used to exhaust the lab's budget. This keeps one compact record per complete premarket window,
    caches them by the archive folder's signature, and derives the same values. Only the opening decision
    (the complete 04:00-09:30 window) is supported, which is the only time the lab ranks at.
    """

    def __init__(self, bars_dir: Path, signatures: dict[str, str], cache: LabCache, budget: Budget | None = None) -> None:
        self.bars_dir = bars_dir
        self.signatures = signatures
        self.cache = cache
        self.budget = budget
        self.coverage = {"snapshots": 0, "matched_volume": 0, "market_strength": 0}
        self.dirty = False
        self.table: dict[str, dict[str, Any]] = {}
        for symbol, entry in cache.load(FEATURES_FILE).items():
            days = _feature_days(entry)
            if days is not None and entry.get("sig") == signatures.get(f"{symbol}-M5"):
                self.table[symbol] = {"sig": entry["sig"], "days": days}
        self._history: dict[tuple[str, int], tuple[float, ...]] = {}
        self._sessions: dict[int, bool] = {}

    def days(self, symbol: str) -> dict[int, _PremarketDay]:
        signature = self.signatures.get(f"{symbol}-M5")
        if signature is None:
            return {}
        entry = self.table.get(symbol)
        if entry is None or entry["sig"] != signature:
            entry = self.table[symbol] = {
                "sig": signature, "days": premarket_features(self.bars_dir / f"{symbol}-M5", self.budget)}
            self.dirty = True
            if self.cache.due():
                self.flush()
        return entry["days"]

    def prepare(self, symbols: Iterable[str], log: Callable[..., None] | None = None) -> None:
        names = [name for name in sorted({*symbols, *BENCHMARKS}) if f"{name}-M5" in self.signatures]
        progress = Progress(log, "premarket features", len(names))
        try:
            for name in names:
                self.days(name)
                progress.step()
        finally:
            self.flush()
        progress.finish()

    def flush(self) -> None:
        if self.dirty:
            self.cache.save(FEATURES_FILE, {symbol: entry for symbol, entry in self.table.items()
                                            if f"{symbol}-M5" in self.signatures})
            self.dirty = False

    def _trading_day(self, ordinal: int) -> bool:
        if ordinal not in self._sessions:
            try:
                self._sessions[ordinal] = get_trading_session(date.fromordinal(ordinal)) is not None
            except RuntimeError:
                self._sessions[ordinal] = False
        return self._sessions[ordinal]

    def _prior_volumes(self, symbol: str, ordinal: int) -> tuple[float, ...]:
        key = (symbol, ordinal)
        found = self._history.get(key)
        if found is None:
            days = self.days(symbol)
            volumes: list[float] = []
            for back in range(1, HISTORY_LOOKBACK + 1):
                row = days.get(ordinal - back)
                if row is not None and row.volume > 0 and self._trading_day(ordinal - back):
                    volumes.append(row.volume)
                    if len(volumes) == MAX_HISTORY:
                        break
            found = self._history[key] = tuple(volumes)
        return found

    def features(self, symbol: str, when: datetime) -> dict[str, Any]:
        result: dict[str, Any] = {"same_time_relative_volume": None, "market_relative_strength": None,
                                  "benchmark_return_pct": None,
                                  "premarket_high_rejected": None, "premarket_low_rejected": None,
                                  "selection_history_days": 0, "selection_asof": None, "selection_rules": SELECTION_RULES}
        when = when.astimezone(EASTERN)
        session = get_trading_session(when.date())
        end = when.replace(minute=when.minute // 5 * 5, second=0, microsecond=0)
        if session is None or end != session.market_open:
            return result
        ordinal = when.toordinal()
        current = self.days(symbol).get(ordinal)
        if current is None:
            return result
        result["selection_asof"] = end.isoformat()
        result["premarket_high_rejected"] = current.high_rejected
        result["premarket_low_rejected"] = current.low_rejected
        history = self._prior_volumes(symbol, ordinal)
        result["selection_history_days"] = len(history)
        if len(history) >= MIN_HISTORY:
            result["same_time_relative_volume"] = current.volume / (sum(history) / len(history))
        returns: list[float] = []
        for benchmark in BENCHMARKS:
            window = self.days(benchmark).get(ordinal)
            if window is None:
                break
            returns.append((window.close / window.opening - 1) * 100)
        if len(returns) == len(BENCHMARKS):
            average = sum(returns) / len(returns)
            result["benchmark_return_pct"] = average
            result["market_relative_strength"] = (current.close / current.opening - 1) * 100 - average
        return result

    def enrich(self, snapshot: MarketSnapshot, when: datetime) -> MarketSnapshot:
        values = self.features(snapshot.symbol, when)
        self.coverage["snapshots"] += 1
        self.coverage["matched_volume"] += int(values["same_time_relative_volume"] is not None)
        self.coverage["market_strength"] += int(values["market_relative_strength"] is not None)
        return replace(snapshot, **values)


def build_day_picks(store: DailyStore, config: BotConfig, first_m5_ordinal: int, budget: Budget | None = None,
                    *, starting_cash: float = STARTING_CASH,
                    signals: SelectionArchive | PremarketSignals | None = None,
                    log: Callable[..., None] | None = None) -> list[DayPicks]:
    days: list[DayPicks] = []
    progress = Progress(log, "daily selections", len(store.by_day))
    for ordinal in sorted(store.by_day):
        progress.step()
        if budget is not None:
            budget.check()
        snapshots, sessions = day_snapshots(store, ordinal)
        if len(snapshots) < MIN_DAY_SYMBOLS:
            continue
        session = get_trading_session(date.fromordinal(ordinal))
        if session is None:
            continue
        if signals is not None and ordinal >= first_m5_ordinal:
            snapshots = [signals.enrich(s, session.market_open) for s in snapshots]

        def pick(symbol: str, long: bool, profile: str, score: float) -> Pick:
            return Pick(symbol, long, profile, score, *sessions[symbol])

        main = tuple(pick(item.snapshot.symbol, profile in ("momentum", "prepop"), profile, item.score)
                     for item, profile in rank_main(snapshots, config))
        fallback = tuple(pick(snapshot.symbol, long, "fallback", score)
                         for score, snapshot, long in rank_fallback(snapshots, config))
        explosive = ()
        if ordinal >= first_m5_ordinal:
            for roster in (main, fallback):
                affordable = ((item.symbol, item.long) for item in roster
                              if _bar_limit(item.day_open, item.long, config, starting_cash) is not None)
                explosive = tuple(islice(affordable, RANKED_PER_DAY))
                if explosive:
                    break
        # Both installed tiers are eligible at the open. This order already includes the
        # completed opening-time signals; re-enriching it for each tape/stress adds no read.
        days.append(DayPicks(ordinal, len(snapshots), main, fallback, explosive))
    progress.finish(f"{len(days)} rankable days")
    return days


def _bar_limit(anchor: float, long: bool, config: BotConfig, cash: float) -> float | None:
    """Proxy the live buffered limit and one-share affordability, without inventing bid/ask."""
    if not 0 < anchor <= cash:
        return None
    touch = Decimal(str(anchor))
    if long:
        price = affordable_buy_limit(touch, buffer_percent=config.max_limit_slippage_percent, buying_power=Decimal(str(cash)))
        return float(price) if price is not None else None
    price = buffered_limit_price(touch, buy=False, buffer_percent=config.max_limit_slippage_percent)
    return float(price) if 0 < price <= cash else None


def daily_selections(days: list[DayPicks], scenario: Scenario, config: BotConfig,
                     *, starting_cash: float = STARTING_CASH) -> dict[str, dict[int, Pick]]:
    """Count eligible opening reads, not fills. An unresolved main order does not release the fallback."""
    if not math.isfinite(starting_cash) or starting_cash <= 0:
        raise ValueError("strategy lab starting cash must be finite and positive")
    if scenario.recent_only:
        days = days[int(len(days) * .6):]
    selected: dict[str, dict[int, Pick]] = {"main": {}, "fallback_needed": {}, "fallback_all": {}}
    for day in days:
        def first(roster: tuple[Pick, ...]) -> Pick | None:
            return next((pick for pick in roster if _bar_limit(pick.day_open, pick.long, config, starting_cash) is not None
                         and (pick.long or not borrow_denied(pick.symbol, day.ordinal, scenario.borrow_denied))), None)

        chosen = first(day.main)
        backup = first(day.fallback)
        if chosen is not None:
            selected["main"][day.ordinal] = chosen
        elif backup is not None:
            selected["fallback_needed"][day.ordinal] = backup
        if backup is not None:
            selected["fallback_all"][day.ordinal] = backup
    return selected


def _block(items: list[Trade]) -> dict[str, Any]:
    wins = sum(1 for trade in items if trade.ret > 0)
    return {"trades": len(items), "win_rate": round(100 * wins / len(items), 1),
            "mean_return": round(statistics.fmean(trade.ret for trade in items), 3)}


def summarize(trades: list[Trade], *, bootstrap_seed: int | None = None) -> dict[str, Any]:
    if not trades:
        return {"trades": 0}
    summary = _block(trades)
    summary["median_return"] = round(statistics.median(trade.ret for trade in trades), 3)
    summary["stop_rate"] = round(100 * sum(1 for trade in trades if trade.kind == "stop") / len(trades), 1)
    summary["ceiling_mean"] = round(statistics.fmean(trade.ceiling for trade in trades), 3)
    for name, flag in (("long", True), ("short", False)):
        side = [trade for trade in trades if trade.long == flag]
        if side:
            summary[name] = _block(side)
    summary["profiles"] = {profile: _block([trade for trade in trades if trade.profile == profile])
                           for profile in sorted({trade.profile for trade in trades})}
    summary["years"] = {str(year): _block([trade for trade in trades if date.fromordinal(trade.ordinal).year == year])
                        for year in sorted({date.fromordinal(trade.ordinal).year for trade in trades})}
    if bootstrap_seed is not None and len(trades) >= 20:
        rng = random.Random(bootstrap_seed)
        groups: dict[int, list[int]] = {}
        for trade in trades:
            stats = groups.setdefault(trade.ordinal, [0, 0])
            stats[0] += trade.ret > 0
            stats[1] += 1
        days = list(groups.values())
        rates = []
        for _ in range(BOOTSTRAP_ROUNDS):
            resampled = rng.choices(days, k=len(days))
            rates.append(100 * sum(item[0] for item in resampled) / sum(item[1] for item in resampled))
        summary["win_rate_5_50_95"] = [round(_quantile(rates, q), 1) for q in (0.05, 0.5, 0.95)]
    return summary


def _quantile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))]


# --- Intraday fixed-stop / closing-minute studies --------------------------------------------------


class M5Day(NamedTuple):
    ordinal: int
    symbol: str
    long: bool
    bars: list[tuple[float, float, float, float]]  # (open, high, low, close), regular session only
    profile: str = "main"
    minutes: tuple[int, ...] = ()
    volumes: tuple[float, ...] = ()  # one per regular bar; the detector's volume signals need them
    warm: tuple[tuple[float, ...], ...] = ()  # up to WARMUP_BARS stored pre-open (minute, o, h, l, c, v) rows


class M1Day(NamedTuple):
    ordinal: int
    symbol: str
    long: bool
    bars: list[tuple[float, float, float, float]]
    minutes: list[int]
    flatten_open: float  # observed open of the closing minute, not its eventual high/low/close
    profile: str = "main"
    flatten_minute: int | None = None
    volumes: tuple[float, ...] = ()
    final: tuple[float, float, float, float] | None = None  # the closing minute's bar: graded as part of the day's range only


def _first_stop(bars: list[tuple[float, float, float, float]], long: bool, *, entry: float, stop_fraction: float,
                gap_through: bool) -> tuple[int, float] | None:
    """(index, raw fill) of the first bar that touches the stop; a gap fills at the bar's open unless stressed."""
    stop = entry * (1 - stop_fraction if long else 1 + stop_fraction)
    for index, (bar_open, bar_high, bar_low, _) in enumerate(bars):
        if long and bar_low <= stop:
            return index, bar_low if gap_through else min(bar_open, stop)
        if not long and bar_high >= stop:
            return index, bar_high if gap_through else max(bar_open, stop)
    return None


def simulate_exit(bars: list[tuple[float, float, float, float]], long: bool, *, entry: float, stop_fraction: float,
                  slippage: float, gap_through: bool = False, flatten_open: float) -> tuple[float, str]:
    """Stop from the modeled fill; bars begin at its observed print and exclude the exit proxy bar."""
    slip = slippage / 100
    hit = _first_stop(bars, long, entry=entry, stop_fraction=stop_fraction, gap_through=gap_through)
    if hit is not None:
        return hit[1] * (1 - slip if long else 1 + slip), "stop"
    return flatten_open * (1 - slip if long else 1 + slip), "close"


class Entry(NamedTuple):
    first: int  # index of the bar whose observed open is the modeled fill
    end: int  # one past the last bar the fixed stop can trigger on
    cost: float  # the slippage-adjusted modeled fill
    flatten: float  # the closing-exit proxy price


def _entry(sample: M5Day | M1Day, scenario: Scenario, config: BotConfig, cash: float) -> Entry | None:
    """The modeled limit entry of one sample under a scenario, or None when it cannot establish one."""
    if not sample.long and borrow_denied(sample.symbol, sample.ordinal, scenario.borrow_denied):
        return None
    start = OPEN_MINUTE + scenario.entry_delay_bars * 5
    if sample.profile == "fallback":
        start += config.fallback_after_minutes
    one_minute = isinstance(sample, M1Day)
    step = 1 if one_minute else 5
    minutes = sample.minutes
    if len(minutes) != len(sample.bars) or start not in minutes:
        return None
    offset = minutes.index(start)
    if offset + 1 >= len(minutes) or minutes[offset + 1] != start + step:
        return None
    limit = _bar_limit(sample.bars[offset][0], sample.long, config, cash)
    first, end = offset + 1, len(minutes) - (0 if one_minute else 1)
    if first >= end or limit is None:
        return None
    # An unseen interval between the modeled fill and flatten could hide a stop.
    if (minutes[-1] - minutes[offset] != step * (len(minutes) - offset - 1)
            or one_minute and sample.flatten_minute is not None and minutes[-1] + 1 != sample.flatten_minute):
        return None
    observed = sample.bars[first][0]
    stress = Decimal(str(scenario.slippage)) / 100
    modeled = Decimal(str(observed)) * (1 + stress if sample.long else 1 - stress)
    if sample.long and (observed >= limit or modeled > Decimal(str(limit))):
        return None
    if not sample.long and (observed <= limit or modeled < Decimal(str(limit))):
        return None
    cost = float(modeled)
    if max(observed, cost) > cash:
        return None
    return Entry(first, end, cost, sample.flatten_open if one_minute else sample.bars[-1][0])


def _ceiling(bars: list[tuple[float, float, float, float]], long: bool, cost: float) -> float:
    best = max(bar[1] for bar in bars) if long else min(bar[2] for bar in bars)
    return (best / cost - 1 if long else 1 - best / cost) * 100


def simulate_samples(samples: Iterable[M5Day | M1Day], scenario: Scenario, config: BotConfig,
                     *, starting_cash: float = STARTING_CASH) -> list[Trade]:
    trades = []
    for sample in samples:
        entry = _entry(sample, scenario, config, starting_cash)
        if entry is None:
            continue
        bars = sample.bars[entry.first:entry.end]
        exit_price, kind = simulate_exit(bars, sample.long, entry=entry.cost, stop_fraction=config.stop_pct,
                                         slippage=scenario.slippage, gap_through=scenario.gap_through,
                                         flatten_open=entry.flatten)
        ret = (exit_price / entry.cost - 1 if sample.long else 1 - exit_price / entry.cost) * 100
        trades.append(Trade(sample.ordinal, sample.symbol, sample.long, sample.profile, ret, kind,
                            _ceiling(bars, sample.long, entry.cost)))
    return trades


class Row(NamedTuple):
    """One replayed sample: the pick, and `PeakStudy.record`'s result for it."""
    ordinal: int
    symbol: str
    long: bool
    profile: str
    record: list[Any]


def _hold_report(rows: Iterable[Row], scenario: Scenario, seed: int, budget: Budget) -> dict[str, Any]:
    """The fixed-stop hold tape's summaries: every scenario derived from the per-price-model hold results."""
    outcomes: dict[tuple[float, int, bool], list[Trade]] = {model: [] for model in MODELS}
    days: set[int] = set()
    candidates = 0
    for row in rows:
        candidates += 1
        days.add(row.ordinal)
        for model, item in zip(MODELS, row.record):
            if item is not None:
                outcomes[model].append(Trade(row.ordinal, row.symbol, row.long, row.profile, item[0], item[1], item[2]))
    ordered = sorted(days)
    recent = ordered[int(len(ordered) * .6)] if ordered else 0
    summaries = {}
    for stress in (*SCENARIOS, scenario):
        budget.check()
        trades = outcomes.get((stress.slippage, stress.entry_delay_bars, stress.gap_through))
        if trades is None or stress.name in summaries:
            continue
        if stress.recent_only:
            trades = [t for t in trades if t.ordinal >= recent]
        if stress.borrow_denied:
            trades = [t for t in trades if t.long or not borrow_denied(t.symbol, t.ordinal, stress.borrow_denied)]
        summaries[stress.name] = summarize(trades, bootstrap_seed=seed if stress.bootstrap else None)
    base = outcomes[MODELS[0]]
    result: dict[str, Any] = {
        "status": "ok" if base else "no_modeled_entries" if candidates else "insufficient_data",
        "candidate_samples": candidates, "unresolved_baseline_samples": candidates - len(base),
        "samples": len(base), "days": len({t.ordinal for t in base}),
        "baseline": summaries.pop("baseline"), "scenarios": summaries,
    }
    if scenario.name != "baseline" and scenario.name in summaries:
        result["stress"] = {"scenario": scenario.name, **summaries[scenario.name]}
    return result


def _sample_profile(day: DayPicks, symbol: str, long: bool) -> str:
    return next((pick.profile for pick in (*day.main, *day.fallback)
                 if pick.symbol == symbol and pick.long == long), "main")


def _intraday_order(day: DayPicks, signals: SelectionArchive, config: BotConfig) -> tuple[tuple[str, bool], ...]:
    """Order a fixed cohort with optional entry-time signals, not a rescan of the intraday universe."""
    session = get_trading_session(date.fromordinal(day.ordinal))
    if not day.selection_snapshots or session is None:
        return day.explosive
    snapshots = {s.symbol: s for s in day.selection_snapshots}
    ranked = []
    for symbol, long in day.explosive:
        snapshot = snapshots.get(symbol)
        if snapshot is None:
            continue
        fallback = _sample_profile(day, symbol, long) == "fallback"
        when = session.market_open + timedelta(minutes=config.fallback_after_minutes if fallback else 0)
        snapshot = signals.enrich(snapshot, when)
        if fallback:
            pool = rank_fallback([snapshot], config)
            if not pool:
                continue
            score = pool[0][0]
            key = score if config.paradox_fallback else -score
        else:
            pool = rank_main([snapshot], config)
            if not pool:
                continue
            key = -pool[0][0].score
        ranked.append((key, symbol, long))
    return tuple((symbol, long) for _, symbol, long in sorted(ranked))


def _pack_day(rows: dict[int, tuple[float, float, float, float, float]]) -> array:
    packed = array("d")
    for minute in sorted(rows):
        packed.extend((float(minute), *rows[minute]))
    return packed


def load_m5_days(folder: Path, wanted: set[int], oldest_ms: int,
                 calibration: dict[int, tuple[int, int]] | None = None,
                 closes: dict[int, int | None] | None = None, budget: Budget | None = None) -> dict[int, array]:
    """Five-minute rows (raw stamps 03:55-16:05, so a shifted pre-open still warms the detector) for the wanted days,
    as stride-6 arrays; with `calibration`, also each earlier day's session-edge stamp votes."""
    rows: dict[int, dict[int, tuple[float, float, float, float, float]]] = {}
    edges: dict[int, dict[int, tuple[float, float, float, float, float]]] = {}
    conflicts: set[int] = set()
    if not wanted:
        return {}
    earliest, latest = min(wanted) - STAMP_LOOKBACK_DAYS, max(wanted)
    for path in sorted(folder.glob("*.json")):
        if budget is not None:
            budget.check()
        try:
            if int(path.stem) < oldest_ms:
                continue
        except ValueError:
            continue
        for row in _page_rows(path):
            stamp = five_minute_stamp(row.get("time"))
            if stamp is None:
                continue
            ordinal, minute = stamp
            edge = calibration is not None and earliest <= ordinal <= latest and minute in (570, 575, 955, 960)
            if not edge and (ordinal not in wanted or not PRE_START - 5 <= minute <= 965):
                continue
            values = _ohlcv(row)
            if values is None:
                continue
            collection = (rows if ordinal in wanted else edges).setdefault(ordinal, {})
            if minute in collection and collection[minute] != values and minute >= 565:
                conflicts.add(ordinal)  # a revised pre-open bar only warms indicators; it cannot void the day
            collection[minute] = values
            if edge and ordinal in wanted:
                edges.setdefault(ordinal, {})[minute] = values
    for ordinal in conflicts:
        rows.pop(ordinal, None)
        edges.pop(ordinal, None)
    if calibration is not None:
        closes = {} if closes is None else closes
        for ordinal, observed in edges.items():
            if ordinal not in closes:
                closes[ordinal] = _close_minute(ordinal)
            close = closes[ordinal]
            if close is not None:
                calibration[ordinal] = edge_votes(_pack_day(observed), close)
    return {ordinal: _pack_day(day) for ordinal, day in rows.items()}


def _volume_at(packed: array, raw_minute: int) -> float | None:
    for index in range(0, len(packed), 6):
        if int(packed[index]) == raw_minute:
            return packed[index + 5]
    return None


def edge_votes(packed: array, close_minute: int) -> tuple[int, int]:
    """Votes for bar-start (open bar busier than the one before it) versus bar-end stamps."""
    start = end = 0
    pairs = [(OPEN_MINUTE, OPEN_MINUTE + 5)]
    if close_minute == 960:
        pairs.append((955, 960))
    for first, second in pairs:
        a, b = _volume_at(packed, first), _volume_at(packed, second)
        if a and b and a != b:
            start += a > b
            end += a < b
    return start, end


def stamp_convention(start: int, end: int) -> tuple[str, int]:
    """('start' | 'end' | 'unclear' | 'assumed_start', shift in minutes to put every stamp on the bar start)."""
    total = start + end
    if total < 10:
        return "assumed_start", 0
    if start >= 0.6 * total:
        return "start", 0
    if end >= 0.6 * total:
        return "end", 5
    return "unclear", 0


def _close_minute(ordinal: int) -> int | None:
    try:
        session = get_trading_session(date.fromordinal(ordinal))
    except RuntimeError:
        return None
    return None if session is None else session.market_close.hour * 60 + session.market_close.minute


def regular_rows(packed: array, shift: int, close_minute: int) -> tuple[list[tuple[float, float, float, float]], tuple[int, ...],
                                                                       tuple[float, ...], tuple[tuple[float, ...], ...]] | None:
    """(bars, minutes, volumes, warm-up rows) of the positive-volume regular bars; both edges and 90% coverage are
    required. The warm-up is the last WARMUP_BARS traded pre-open bars, as (minute, o, h, l, c, v)."""
    bars: list[tuple[float, float, float, float]] = []
    minutes: list[int] = []
    volumes: list[float] = []
    warm: list[tuple[float, ...]] = []
    for index in range(0, len(packed), 6):
        minute = int(packed[index]) - shift
        volume = packed[index + 5]
        if volume <= 0:
            continue
        if OPEN_MINUTE <= minute < close_minute:
            bars.append((packed[index + 1], packed[index + 2], packed[index + 3], packed[index + 4]))
            minutes.append(minute)
            volumes.append(volume)
        elif PRE_START <= minute < OPEN_MINUTE:
            warm.append((float(minute), *packed[index + 1:index + 6]))
    if (not minutes or minutes[0] != OPEN_MINUTE or minutes[-1] != close_minute - 5
            or len(bars) < COVERAGE * ((close_minute - OPEN_MINUTE) // 5)):
        return None
    return bars, tuple(minutes), tuple(volumes), tuple(warm[-WARMUP_BARS:])


def regular_bars(packed: array, shift: int, close_minute: int) -> list[tuple[float, float, float, float]] | None:
    """Positive-volume regular bars; both edges and 90% coverage are required."""
    rows = regular_rows(packed, shift, close_minute)
    return None if rows is None else rows[0]


# --- Peak-exit replay ----------------------------------------------------------------------------------


class Candidate(NamedTuple):
    score: float  # peak_exit_score
    run: float  # peak_min_run_percent

    @property
    def id(self) -> str:
        return f"score={self.score:g},run={self.run:g}"


def candidate_grid(config: BotConfig) -> list[Candidate]:
    """The configured settings first, then the bounded neighbours, nearest first.

    Each neighbour is clamped to the lab's bounds (and the detector's), so a published value can never sit more
    than 6 score points or 1.0 of min-run from the configured one.
    """
    low = max(LAB_BOUNDS["peak_exit_score"][0], peak.THRESHOLD_BOUNDS[0])
    high = min(LAB_BOUNDS["peak_exit_score"][1], peak.THRESHOLD_BOUNDS[1])
    run_low, run_high = LAB_BOUNDS["peak_min_run_percent"]
    base = Candidate(config.peak_exit_score, config.peak_min_run_percent)
    distance: dict[Candidate, float] = {}
    for score_step in SCORE_STEPS:
        for run_step in RUN_STEPS:
            item = Candidate(round(min(max(base.score + score_step, low), high), 4),
                             round(min(max(base.run + run_step, run_low), run_high), 4))
            if item != base:
                distance[item] = abs(item.score - base.score) / 6 + abs(item.run - base.run)
    return [base, *sorted(distance, key=lambda item: (distance[item], item.score, item.run))]


@lru_cache(maxsize=1)
def detector_stamp() -> str:
    """A digest of the detector's tunables and source: a detector change must invalidate cached evidence."""
    digest = hashlib.sha256(json.dumps([peak.WEIGHTS, peak.THRESHOLD_BOUNDS, peak.MIN_AVAILABLE_WEIGHT,
                                        peak.BREADTH_STRENGTH, peak.MIN_BREADTH, peak.DECISIVE_MARGIN,
                                        peak.LOOKBACK_BARS], sort_keys=True).encode())
    from . import peakbars, peakcontext, peakstudies
    for module in (peak, peakstudies, peakbars, peakcontext):
        digest.update(Path(module.__file__).read_bytes())
    return digest.hexdigest()[:16]


def _peak_series(sample: M5Day | M1Day) -> tuple[list[peak.PeakBar], int, int]:
    """(detector bars, count of warm-up bars before the open, the minute the closing exit is measured against).

    A bar is stamped with its last minute, so `minutes_to_close` at a bar's close matches the live monitor's
    distance to the 15:59 exit. The closing bar is the flatten proxy: its open is the exit price, and it is never
    analysed (no decision can use it) though its range belongs to the day's extreme.
    """
    volumes = sample.volumes or (0.0,) * len(sample.bars)
    if isinstance(sample, M1Day):
        series = [peak.PeakBar(minute, *bar, volume) for minute, bar, volume in zip(sample.minutes, sample.bars, volumes)]
        last = sample.flatten_minute if sample.flatten_minute is not None else sample.minutes[-1] + 1
        _, high, low, close = sample.final or (sample.flatten_open,) * 4
        series.append(peak.PeakBar(last, sample.flatten_open, max(high, sample.flatten_open),
                                   min(low, sample.flatten_open), close, 0.0))
        return series, 0, last - 1
    warm = [peak.PeakBar(int(row[0]) + 4, *row[1:5], row[5]) for row in sample.warm]
    series = warm + [peak.PeakBar(minute + 4, *bar, volume) for minute, bar, volume in zip(sample.minutes, sample.bars, volumes)]
    return series, len(warm), sample.minutes[-1] + 5 - 2


def valid_record(record: Any, width: int) -> bool:
    """Whether a cached replay record has exactly the shape `PeakStudy.record` writes for `width` candidates."""
    if not (isinstance(record, list) and len(record) == len(MODELS)):
        return False
    for item in record:
        if item is None:
            continue
        if not (isinstance(item, list) and len(item) == 7 and isinstance(item[4], list) and len(item[4]) == width
                and isinstance(item[5], str) and len(item[5]) == width and isinstance(item[6], str)
                and len(item[6]) in (0, 2 * width) and item[1] in ("stop", "close")
                and all(_finite(value) is not None for value in (item[0], item[2], *item[4]))):
            return False
    return True


class PeakStudy:
    """Replays the peak detector over one sample under every candidate and every price model.

    The detector's evidence is computed once per entry delay (`analyze_series`) and judged under each candidate
    (`first_peak_exit`); the other price models re-price the same signal path. Each exit is graded with the live
    peak logger's rule against the day's post-entry extreme. Costs are the lab's: the modeled limit fill, slippage
    per side and the 10% stop, which precedes any exit the detector would call afterwards.
    """

    def __init__(self, config: BotConfig, candidates: list[Candidate], starting_cash: float) -> None:
        self.config = config
        self.cash = starting_cash
        self.width = len(candidates)
        self.params = [peak.PeakParams(exit_score=item.score, confirm_polls=1, min_run_percent=item.run,
                                       reversal_percent=config.peak_reversal_percent, sensitivity=0, news_weight=0.0)
                       for item in candidates]
        self.floor = min((params.arming_percent() for params in self.params), default=0.0)

    def record(self, sample: M5Day | M1Day) -> list[Any]:
        """Per price model: None when it cannot enter, else
        [hold return, hold kind, ceiling, hold hit, per-candidate returns, per-candidate hits ('0'/'1'),
        per-candidate exit kind + timing (price model 0 only; p/s/c then -/e/l)]."""
        entries = [_entry(sample, scenario, self.config, self.cash) for scenario in MODEL_SCENARIOS]
        record: list[Any] = [None] * len(MODELS)
        if all(entry is None for entry in entries):
            return record
        series, warm, close_minute = _peak_series(sample)
        flatten = len(series) - 1
        direction = peak.LONG if sample.long else peak.SHORT
        for members in DELAY_GROUPS:
            lead = entries[members[0]]
            if lead is None:
                continue
            start = warm + lead.first
            signals: list[int | None] = []
            if self.params:
                analyses = peak.analyze_series(
                    direction, series, start, lead.cost, deadline_index=flatten, session_start_minute=OPEN_MINUTE,
                    reversal_percent=self.config.peak_reversal_percent, arm_floor_percent=self.floor)
                for params in self.params:
                    call = peak.first_peak_exit(direction, series, start, lead.cost, params, deadline_index=flatten,
                                                session_start_minute=OPEN_MINUTE, close_minute=close_minute,
                                                analyses=analyses)
                    signals.append(None if call is None else call.index)
            window = series[start:]
            high, low = max(bar.high for bar in window), min(bar.low for bar in window)
            extreme = high if sample.long else low
            allowed = float(bot_state.peak_allowed_percent(
                Decimal(str(extreme)), Decimal(str(high)), Decimal(str(low)),
                self.config.peak_review_tolerance_percent, self.config.peak_review_range_fraction))
            passed = start + next(offset for offset, bar in enumerate(window) if (bar.high if sample.long else bar.low) == extreme)
            for model in members:
                entry = entries[model]
                if entry is not None:
                    record[model] = self._outcome(sample, MODELS[model], entry, series, warm, signals,
                                                  (high, low, allowed, passed), flags=model == 0)
        return record

    def _outcome(self, sample: M5Day | M1Day, model: tuple[float, int, bool], entry: Entry, series: list[peak.PeakBar],
                 warm: int, signals: list[int | None], grade: tuple[float, float, float, int], *, flags: bool) -> list[Any]:
        slippage, _, gap_through = model
        long = sample.long
        side = 1 - slippage / 100 if long else 1 + slippage / 100
        high, low, allowed, passed = grade
        flatten = len(series) - 1
        scan = sample.bars[entry.first:entry.end]
        stop = _first_stop(scan, long, entry=entry.cost, stop_fraction=self.config.stop_pct, gap_through=gap_through)
        stopped_at = None if stop is None else warm + entry.first + stop[0]

        def hit(price: float) -> bool:
            miss = (price - low) / low if not long else (high - price) / high
            return max(0.0, miss * 100) <= allowed

        def result(price: float) -> float:
            return (price / entry.cost - 1 if long else 1 - price / entry.cost) * 100

        hold = (stop[1] if stop is not None else entry.flatten) * side
        rets, hits, marks = [], [], []
        for signal in signals:
            if stop is not None and (signal is None or stopped_at <= signal):
                raw, kind, filled = stop[1], "s", stopped_at
            elif signal is not None:
                raw, kind, filled = series[signal + 1].open, "p", signal + 1
            else:
                raw, kind, filled = entry.flatten, "c", flatten
            price = raw * side
            rets.append(round(result(price), 4))
            hits.append("1" if hit(price) else "0")
            marks.append(kind + ("-" if hits[-1] == "1" else "e" if filled <= passed else "l"))
        return [round(result(hold), 5), "stop" if stop is not None else "close", round(_ceiling(scan, long, entry.cost), 5),
                int(hit(hold)), rets, "".join(hits), "".join(marks) if flags else ""]


CODES = {"s": "start", "e": "end", "u": "unclear", "i": "insufficient_prior"}


class M5Tape:
    """The opening cohort's five-minute symbol-days: decoded once per archive signature, replayed once per sample.

    Everything persisted is per symbol and tagged with that archive folder's signature, so a symbol whose pages did
    not change is never decoded or replayed again, and a run that stops on its budget resumes where it left off.
    The table per symbol is `{"sig", "cal", "pairs", "records"}`:
      cal      {date ordinal: [start votes, end votes]}  session-edge volume evidence for the stamp convention
      pairs    {date ordinal: [code, usable]}            code s/e/u/i = start, end, unclear, insufficient; - = no rows
      records  {date ordinal: [pick key, record]}        `PeakStudy.record` of the planned samples
    """

    def __init__(self, bars_dir: Path, signatures: dict[str, str], days: list[DayPicks], first_ordinal: int,
                 config: BotConfig, starting_cash: float, *, width: int = 0, cache: LabCache | None = None,
                 budget: Budget | None = None, log: Callable[..., None] | None = None) -> None:
        self.bars_dir = bars_dir
        self.signatures = signatures
        self.days = days
        self.config = config
        self.cash = starting_cash
        self.width = width
        self.cache = cache
        self.budget = budget
        self.log = log
        self.archives = {name[:-3] for name in signatures if name.endswith("-M5")}
        self.wanted: dict[str, set[int]] = {}
        for day in days:
            for symbol, _ in day.explosive:
                if symbol in self.archives:
                    self.wanted.setdefault(symbol, set()).add(day.ordinal)
        self.oldest_ms = int(datetime.combine(date.fromordinal(first_ordinal - STAMP_LOOKBACK_DAYS),
                                              datetime.min.time(), EASTERN).timestamp() * 1000)
        self.closes: dict[int, int | None] = {}
        self.arrays: dict[tuple[int, str], tuple[array, int]] = {}
        self.signals: SelectionArchive | None = None
        self.dirty = False
        self.table: dict[str, dict[str, Any]] = {}
        if cache is not None:
            for symbol, entry in cache.load(M5_FILE).items():
                loaded = self._restore(entry, signatures.get(f"{symbol}-M5"))
                if loaded is not None:
                    self.table[symbol] = loaded

    def _restore(self, entry: Any, signature: str | None) -> dict[str, Any] | None:
        """A cached symbol with its keys back to integers, or None if stale or malformed."""
        try:
            if signature is None or entry["sig"] != signature:
                return None
            cal = {int(key): [int(a), int(b)] for key, (a, b) in entry["cal"].items()}
            pairs = {int(key): [code, int(usable)] for key, (code, usable) in entry["pairs"].items()}
            records = {int(key): [str(item[0]), item[1]] for key, item in entry["records"].items()}
        except (KeyError, TypeError, ValueError, AttributeError):
            return None
        if any(code not in CODES and code != "-" for code, _ in pairs.values()):
            return None
        return {"sig": signature, "cal": cal, "pairs": pairs,
                "records": {key: item for key, item in records.items() if valid_record(item[1], self.width)}}

    def _check(self) -> None:
        if self.budget is not None:
            self.budget.check()

    def _close(self, ordinal: int) -> int | None:
        if ordinal not in self.closes:
            self.closes[ordinal] = _close_minute(ordinal)
        return self.closes[ordinal]

    def sync(self) -> None:
        """Decode every wanted symbol-day the table has not yet decided, one symbol at a time."""
        pending = [symbol for symbol in sorted(self.wanted)
                   if self.wanted[symbol].difference(self.table.get(symbol, {"pairs": {}})["pairs"])]
        progress = Progress(self.log, "m5 archives", len(pending))
        try:
            for symbol in pending:
                self._check()
                self._decode(symbol)
                progress.step()
                self._flush_if_due()
        finally:
            self.flush()
        progress.finish()

    def _decode(self, symbol: str) -> None:
        entry = self.table.setdefault(symbol, {"sig": self.signatures[f"{symbol}-M5"], "cal": {}, "pairs": {}, "records": {}})
        undecided = self.wanted[symbol] - entry["pairs"].keys()
        calibration: dict[int, tuple[int, int]] = {}
        loaded = load_m5_days(self.bars_dir / f"{symbol}-M5", undecided, self.oldest_ms, calibration, self.closes, self.budget)
        entry["cal"].update({ordinal: [a, b] for ordinal, (a, b) in calibration.items()})
        for ordinal in sorted(undecided):
            packed = loaded.get(ordinal)
            if packed is None:
                entry["pairs"][ordinal] = ["-", 0]
                continue
            prior = [votes for day, votes in entry["cal"].items() if 0 < ordinal - day <= STAMP_LOOKBACK_DAYS]
            stamp, shift = stamp_convention(sum(a for a, _ in prior), sum(b for _, b in prior))
            code = {"start": "s", "end": "e", "unclear": "u", "assumed_start": "i"}[stamp]
            usable = 0
            close = self._close(ordinal)
            rows = regular_rows(packed, shift, close) if code in "se" and close is not None else None
            if rows is not None and rows[0][0][0] <= self.cash:
                usable = 1
                self.arrays[(ordinal, symbol)] = (packed, shift)
            entry["pairs"][ordinal] = [code, usable]
        self.dirty = True

    def _signals(self) -> SelectionArchive:
        if self.signals is None:
            self.signals = SelectionArchive(self.bars_dir, self.budget.check if self.budget is not None else None)
        return self.signals

    def plan(self) -> list[tuple[int, str, bool, str]]:
        """(ordinal, symbol, long, profile) of the studied samples: each day's first SAMPLES_PER_DAY usable picks."""
        planned = []
        for day in self.days:
            if self._close(day.ordinal) is None:
                continue
            order = day.explosive if not day.selection_snapshots else _intraday_order(day, self._signals(), self.config)
            taken = 0
            for symbol, long in order:
                pair = self.table.get(symbol, {"pairs": {}})["pairs"].get(day.ordinal)
                if pair is None or not pair[1]:
                    continue
                planned.append((day.ordinal, symbol, long, _sample_profile(day, symbol, long)))
                taken += 1
                if taken >= SAMPLES_PER_DAY:
                    break
        keep = {(ordinal, symbol) for ordinal, symbol, _, _ in planned}
        for key in [key for key in self.arrays if key not in keep]:
            del self.arrays[key]
        return planned

    def _reload(self, symbol: str, ordinals: set[int]) -> None:
        loaded = load_m5_days(self.bars_dir / f"{symbol}-M5", ordinals, self.oldest_ms, None, None, self.budget)
        entry = self.table[symbol]
        for ordinal, packed in loaded.items():
            self.arrays[(ordinal, symbol)] = (packed, 5 if entry["pairs"][ordinal][0] == "e" else 0)

    def _sample(self, ordinal: int, symbol: str, long: bool, profile: str) -> M5Day | None:
        found = self.arrays.pop((ordinal, symbol), None)
        close = self._close(ordinal)
        rows = None if found is None or close is None else regular_rows(found[0], found[1], close)
        return None if rows is None else M5Day(ordinal, symbol, long, rows[0], profile, rows[1], rows[2], rows[3])

    def samples(self, planned: list[tuple[int, str, bool, str]]) -> list[M5Day]:
        """The planned samples, decoded in this run (the cache keeps no bars)."""
        found = (self._sample(*item) for item in planned)
        return [sample for sample in found if sample is not None]

    def replay(self, planned: list[tuple[int, str, bool, str]], study: PeakStudy) -> list[Row]:
        """Replay each planned sample that has no cached record, symbol by symbol, and return every row."""
        todo: dict[str, list[tuple[int, bool, str]]] = {}
        for ordinal, symbol, long, profile in planned:
            record = self.table[symbol]["records"].get(ordinal)
            if record is None or record[0] != f"{int(long)}{profile}":
                todo.setdefault(symbol, []).append((ordinal, long, profile))
        progress = Progress(self.log, "m5 replay", sum(len(items) for items in todo.values()))
        try:
            for symbol in sorted(todo):
                missing = {ordinal for ordinal, _, _ in todo[symbol] if (ordinal, symbol) not in self.arrays}
                if missing:
                    self._reload(symbol, missing)
                for ordinal, long, profile in todo[symbol]:
                    self._check()
                    sample = self._sample(ordinal, symbol, long, profile)
                    if sample is not None:
                        self.table[symbol]["records"][ordinal] = [f"{int(long)}{profile}", study.record(sample)]
                        self.dirty = True
                    progress.step()
                self._flush_if_due()
        finally:
            self.flush()
        progress.finish()
        rows = []
        for ordinal, symbol, long, profile in planned:
            record = self.table[symbol]["records"].get(ordinal)
            if record is not None and record[0] == f"{int(long)}{profile}":
                rows.append(Row(ordinal, symbol, long, profile, record[1]))
        return rows

    def _flush_if_due(self) -> None:
        if self.cache is not None and self.cache.due():
            self.flush()

    def flush(self) -> None:
        if not self.dirty or self.cache is None:
            return
        payload = {}
        for symbol, entry in self.table.items():
            wanted = self.wanted.get(symbol)
            if wanted is None or entry["sig"] != self.signatures.get(f"{symbol}-M5"):
                continue
            payload[symbol] = {"sig": entry["sig"], "cal": entry["cal"],
                               "pairs": {ordinal: pair for ordinal, pair in entry["pairs"].items() if ordinal in wanted},
                               "records": {ordinal: item for ordinal, item in entry["records"].items() if ordinal in wanted}}
        self.cache.save(M5_FILE, payload)
        self.dirty = False

    def info(self) -> dict[str, Any]:
        decisions = {"start": 0, "end": 0, "unclear": 0, "insufficient_prior": 0}
        votes = [0, 0]
        for symbol, wanted in self.wanted.items():
            entry = self.table.get(symbol)
            if entry is None:
                continue
            for a, b in entry["cal"].values():
                votes[0] += a
                votes[1] += b
            for ordinal in wanted:
                pair = entry["pairs"].get(ordinal)
                if pair is not None and pair[0] != "-":
                    decisions[CODES[pair[0]]] += 1
        convention = ("mixed" if decisions["start"] and decisions["end"] else "end" if decisions["end"] else "start"
                      if decisions["start"] else "unclear" if decisions["unclear"] else "insufficient_prior")
        return {"symbols": len(self.wanted), "candidate_days": sum(len(item) for item in self.wanted.values()),
                "stamp_convention": convention, "stamp_votes": {"start": votes[0], "end": votes[1]},
                "archives": len(self.archives), "stamp_decisions": decisions,
                "selection_signals": self.signals.coverage if self.signals is not None
                else {"snapshots": 0, "matched_volume": 0, "market_strength": 0}}


def collect_m5_samples(bars_dir: Path, days: list[DayPicks], first_ordinal: int, budget: Budget | None = None,
                       *, starting_cash: float = STARTING_CASH, config: BotConfig | None = None) -> dict[str, Any]:
    """Study the opening cohort, up to SAMPLES_PER_DAY covered symbol-days; do not discover later candidates."""
    tape = M5Tape(bars_dir, folder_signatures(bars_dir), days, first_ordinal, config or regular_session_strategy(BotConfig()),
                  starting_cash, budget=budget)
    tape.sync()
    samples = tape.samples(tape.plan())
    return {"samples": samples, "info": {**tape.info(), "samples": len(samples),
                                         "days": len({sample.ordinal for sample in samples})}}


def _m1_days(folder: Path, symbol: str, wanted: dict[int, int], info: dict[str, Any], budget: Budget) -> dict[int, array]:
    """Read one symbol at a time. RTH-only provenance makes both session edges useful stamp evidence."""
    raw: dict[int, dict[int, tuple[float, float, float, float, float]]] = {}
    conflicts: set[int] = set()
    for path in folder.glob("*.json"):
        budget.check()
        try:
            if folder.is_symlink() or path.is_symlink():
                info["rejected_pages"] += 1
                continue
            size = path.stat().st_size
            info["bytes_read"] += size
            if info["bytes_read"] > M1_BUDGET:
                raise M1ArchiveBudgetExceeded
            if size > 2 * 1024 * 1024:
                info["rejected_pages"] += 1
                continue
            page = read_json(path)
        except (OSError, ValueError):
            info["rejected_pages"] += 1
            continue
        if (not isinstance(page, dict) or _unusable(page, live=False) or page.get("source") != "Webull OpenAPI"
                or page.get("adjustment") != "unadjusted" or page.get("trading_sessions") != ["RTH"]
                or page.get("timespan") != "M1" or page.get("symbol") != symbol
                or not isinstance(page.get("bars"), list) or len(page["bars"]) > 1200
                or any(not isinstance(r, dict) or _unusable(r, live=False)
                       or r.get("symbol") != symbol or r.get("timespan") != "M1"
                       for r in page["bars"])):
            info["rejected_pages"] += 1
            continue
        for row in page["bars"]:
            stamp = five_minute_stamp(row.get("time"), 1)
            if stamp is None or stamp[0] not in wanted:
                continue
            try:
                values = _ohlcv(row)
            except OverflowError:
                continue
            if values is None:
                continue
            ordinal, minute = stamp
            rows = raw.setdefault(ordinal, {})
            if minute in rows and rows[minute] != values:
                conflicts.add(ordinal)
            rows[minute] = values
    sessions = {}
    for ordinal, rows in raw.items():
        budget.check()
        close = wanted[ordinal]
        if ordinal in conflicts:
            info["conflicting_days"] += 1
            continue
        if min(rows) == OPEN_MINUTE and max(rows) == close - 1:
            shift = 0
        elif min(rows) == OPEN_MINUTE + 1 and max(rows) == close:
            shift = 1
        else:
            info["unresolved_edges"] += 1
            continue
        info["stamp_days"]["end" if shift else "start"] += 1
        traded = {minute - shift: values for minute, values in rows.items() if values[4] > 0}
        if OPEN_MINUTE not in traded or close - 1 not in traded or len(traded) < COVERAGE * (close - OPEN_MINUTE):
            info["thin_days"] += 1
            continue
        sessions[ordinal] = _pack_day(traded)
    return sessions


def _m1_sample(rows: array, ordinal: int, symbol: str, long: bool, profile: str) -> M1Day:
    """One M1 symbol-day from its stride-6 rows; the last row (the closing minute) is the exit proxy, not a bar."""
    body = range(0, len(rows) - 6, 6)
    return M1Day(ordinal, symbol, long, [(rows[i + 1], rows[i + 2], rows[i + 3], rows[i + 4]) for i in body],
                 [int(rows[i]) for i in body], rows[-5], profile, int(rows[-6]), tuple(rows[i + 5] for i in body),
                 (rows[-5], rows[-4], rows[-3], rows[-2]))


def _stored_records(entry: Any, signature: str | None, width: int) -> dict[int, list[Any]]:
    """A cached symbol's replay records, or none if its archive changed or the cache is malformed."""
    try:
        if signature is None or entry["sig"] != signature:
            return {}
        records = {int(key): [str(item[0]), item[1]] for key, item in entry["records"].items()}
    except (KeyError, TypeError, ValueError, AttributeError):
        return {}
    return {key: item for key, item in records.items() if valid_record(item[1], width)}


def m1_precision_study(bars_dir: Path, days: list[DayPicks], first_ordinal: int, config: BotConfig,
                       scenario: Scenario, budget: Budget, starting_cash: float, *, study: PeakStudy | None = None,
                       cache: LabCache | None = None, signatures: dict[str, str] | None = None,
                       log: Callable[..., None] | None = None, rows_out: list[Row] | None = None) -> dict[str, Any]:
    """Independent M1 study: the fixed stop/close hold, and with a `study` the peak replay; M1/M5 symbol-days are never pooled.

    Replay records are cached per symbol (tagged with the M1 folder's signature), so an interrupted study resumes.
    """
    folders = sorted(folder for folder in bars_dir.glob("*-M1") if folder.is_dir())
    info: dict[str, Any] = {"archives": len(folders), "timespan": "M1", "source": "Webull OpenAPI RTH",
                            "bytes_read": 0, "rejected_pages": 0, "conflicting_days": 0, "unresolved_edges": 0,
                            "thin_days": 0, "stamp_days": {"start": 0, "end": 0}, "ranked_sessions": 0,
                            "usable_before_cash_and_sample_cap": 0}
    result: dict[str, Any] = {"advisory_only": True, "promotion_eligible": False, "coverage": info,
                              "entry_proxy": ENTRY_PROXY,
                              "flatten_proxy": "open of exchange closing minute, not an executable quote"}
    if not folders:
        return {**result, "status": "no_m1_archive", "samples": 0, "days": 0}
    if len(folders) > MAX_M1_KEYS:
        return {**result, "status": "m1_archive_key_budget_exceeded"}
    wanted: dict[str, dict[int, int]] = {}
    for day in days:
        if day.ordinal < first_ordinal or not day.explosive:
            continue
        close = _close_minute(day.ordinal)
        if close is not None:
            for symbol, _ in day.explosive:
                wanted.setdefault(symbol, {})[day.ordinal] = close
    packed: dict[tuple[int, str], array] = {}
    try:
        for folder in folders:
            symbol = folder.name[:-3]
            if symbol in wanted:
                info["ranked_sessions"] += len(wanted[symbol])
                usable = _m1_days(folder, symbol, wanted[symbol], info, budget)
                packed.update(((ordinal, symbol), value) for ordinal, value in usable.items())
    except LabBudgetExceeded:
        return {**result, "status": "time_budget_exceeded"}
    except M1ArchiveBudgetExceeded:
        return {**result, "status": "m1_archive_byte_budget_exceeded"}
    info["usable_before_cash_and_sample_cap"] = len(packed)
    signals: SelectionArchive | None = None
    planned = []
    for day in days:
        order = day.explosive
        if day.selection_snapshots:
            signals = signals or SelectionArchive(bars_dir, budget.check)
            order = _intraday_order(day, signals, config)
        taken = 0
        for symbol, long in order:
            rows = packed.get((day.ordinal, symbol))
            if rows is None:
                continue
            budget.check()
            if rows[1] > starting_cash:
                continue
            planned.append((day.ordinal, symbol, long, _sample_profile(day, symbol, long)))
            taken += 1
            if taken >= SAMPLES_PER_DAY:
                break
    info["selection_signals"] = signals.coverage if signals is not None else {"snapshots": 0, "matched_volume": 0,
                                                                              "market_strength": 0}
    keep = {(ordinal, symbol) for ordinal, symbol, _, _ in planned}
    packed = {key: value for key, value in packed.items() if key in keep}
    study = study or PeakStudy(config, [], starting_cash)
    signatures = signatures if signatures is not None else folder_signatures(bars_dir) if cache is not None else {}
    stored: dict[str, dict[int, list[Any]]] = {}
    if cache is not None:
        stored = {symbol: _stored_records(entry, signatures.get(f"{symbol}-M1"), study.width)
                  for symbol, entry in cache.load(M1_FILE).items()}
    todo: dict[str, list[tuple[int, bool, str]]] = {}
    for ordinal, symbol, long, profile in planned:
        record = stored.get(symbol, {}).get(ordinal)
        if record is None or record[0] != f"{int(long)}{profile}":
            todo.setdefault(symbol, []).append((ordinal, long, profile))
    saved = True  # nothing new to write until a record is computed

    def flush() -> None:
        nonlocal saved
        if cache is not None and not saved:
            cache.save(M1_FILE, {symbol: {"sig": signatures[f"{symbol}-M1"],
                                          "records": {ordinal: item for ordinal, item in items.items()
                                                      if ordinal in wanted.get(symbol, ())}}
                                 for symbol, items in stored.items() if f"{symbol}-M1" in signatures and items})
            saved = True

    progress = Progress(log, "m1 replay", sum(len(items) for items in todo.values()))
    try:
        for symbol in sorted(todo):
            for ordinal, long, profile in todo[symbol]:
                budget.check()
                sample = _m1_sample(packed[(ordinal, symbol)], ordinal, symbol, long, profile)
                stored.setdefault(symbol, {})[ordinal] = [f"{int(long)}{profile}", study.record(sample)]
                saved = False
                progress.step()
            if cache is not None and cache.due():
                flush()
    except LabBudgetExceeded:
        return {"advisory_only": True, "promotion_eligible": False, "coverage": info, "status": "time_budget_exceeded"}
    finally:
        flush()
    progress.finish()
    rows = [Row(ordinal, symbol, long, profile, stored[symbol][ordinal][1]) for ordinal, symbol, long, profile in planned
            if stored.get(symbol, {}).get(ordinal, [None])[0] == f"{int(long)}{profile}"]
    if rows_out is not None:
        rows_out.extend(rows)
    try:
        result.update(_hold_report(rows, scenario, first_ordinal, budget))
    except LabBudgetExceeded:
        return {"advisory_only": True, "promotion_eligible": False, "coverage": info, "status": "time_budget_exceeded"}
    return result


# --- Peak promotion ------------------------------------------------------------------------------------

EPS = 1e-9
NO_WINNER = "no candidate beats the baseline on the selection days"


class Gain(NamedTuple):
    """A candidate against the baseline on the same samples: pooled peak hit rate and mean net return, in percent."""
    samples: int
    days: int
    hit_rate: float
    baseline_hit_rate: float
    mean_return: float
    baseline_mean_return: float
    hit_gain: float  # percentage points
    return_gain: float  # percent

    def report(self) -> dict[str, Any]:
        return {"samples": self.samples, "days": self.days, "hit_rate": round(self.hit_rate, 1),
                "baseline_hit_rate": round(self.baseline_hit_rate, 1), "mean_return": round(self.mean_return, 3),
                "baseline_mean_return": round(self.baseline_mean_return, 3),
                "hit_gain": round(self.hit_gain, 2), "return_gain": round(self.return_gain, 3)}


def _gain(rows: Iterable[Row], model: int, index: int) -> Gain | None:
    """Candidate `index` against the baseline (candidate 0) over the rows that can enter under price model `model`."""
    count = hits = base_hits = 0
    total = base_total = 0.0
    days: set[int] = set()
    for row in rows:
        item = row.record[model]
        if item is None:
            continue
        count += 1
        days.add(row.ordinal)
        hits += item[5][index] == "1"
        base_hits += item[5][0] == "1"
        total += item[4][index]
        base_total += item[4][0]
    if not count:
        return None
    return Gain(count, len(days), 100 * hits / count, 100 * base_hits / count, total / count, base_total / count,
                100 * (hits - base_hits) / count, (total - base_total) / count)


def _no_worse(gain: Gain | None, hit: float, ret: float) -> bool:
    """Not behind the baseline by more than `hit` points of peak hit rate or `ret` percent of mean return."""
    return gain is not None and gain.hit_gain >= -hit - EPS and gain.return_gain >= -ret - EPS


def _improves(gain: Gain | None) -> bool:
    return gain is not None and (gain.hit_gain >= MIN_HIT_GAIN - EPS or gain.return_gain >= MIN_RETURN_GAIN - EPS)


def _enough(gain: Gain | None) -> bool:
    return gain is not None and gain.samples >= MIN_CONFIRM_SAMPLES and gain.days >= MIN_CONFIRM_DAYS


def _bootstrap(rows: list[Row], index: int, seed: str) -> tuple[float, float]:
    """5th percentile of (hit-rate gain, mean-return gain) of a candidate over the baseline, resampling whole days.

    Samples within a day share the market, so days are the resampling unit; the seed makes the answer repeatable.
    """
    per_day: dict[int, list[float]] = {}
    for row in rows:
        item = row.record[0]
        if item is not None:
            total = per_day.setdefault(row.ordinal, [0.0, 0.0, 0.0])
            total[0] += 1
            total[1] += (item[5][index] == "1") - (item[5][0] == "1")
            total[2] += item[4][index] - item[4][0]
    days = [per_day[key] for key in sorted(per_day)]
    rng = random.Random(seed)
    hits, returns = [], []
    for _ in range(PROMOTION_BOOTSTRAP_ROUNDS):
        draw = rng.choices(days, k=len(days))
        count = sum(item[0] for item in draw)
        hits.append(100 * sum(item[1] for item in draw) / count)
        returns.append(sum(item[2] for item in draw) / count)
    return _quantile(hits, .05), _quantile(returns, .05)


def _evidence(gain: Gain | None, candidate: str | None, tapes: list[str], hold: float | None) -> dict[str, Any]:
    if gain is None:
        return {"samples": 0, "days": 0, "hit_rate": None, "baseline_hit_rate": None, "mean_return": None,
                "baseline_mean_return": None, "hold_hit_rate": None, "candidate": candidate, "tapes": tapes}
    shown = gain.report()
    return {**{key: shown[key] for key in ("samples", "days", "hit_rate", "baseline_hit_rate", "mean_return",
                                           "baseline_mean_return")},
            "hold_hit_rate": hold, "candidate": candidate, "tapes": tapes}


def analyze_peak(rows: list[Row], m1_rows: list[Row], grid: list[Candidate], config: BotConfig, study_key: str,
                 published: str | None) -> dict[str, Any]:
    """Pick the grid's best candidate on the early days, then try to disprove it on the later, disjoint days.

    The first SELECTION_SHARE of the M5 days only chooses the candidate (the best composite gain over the
    baseline among those no worse than it). The remaining days are untouched by that choice: split into three
    walk-forward folds and a final holdout block, they must show, for that one candidate: Pareto dominance over
    the baseline on {peak hit rate, mean net return} (pooled, and within noise in every block), enough evidence,
    a day-clustered bootstrap whose 5th percentile of the paired gain is positive on one metric and not
    materially negative on the other, and no worse than the baseline under every stress. The one-minute tape can
    only veto. Passing here is one run's vote; `advance_peak_state` decides what is published.
    """
    base = [row for row in rows if row.record[0] is not None]
    ordinals = sorted({row.ordinal for row in base})
    selection_days = set(ordinals[:int(len(ordinals) * SELECTION_SHARE)])
    confirm_days = [ordinal for ordinal in ordinals if ordinal not in selection_days]
    selection = [row for row in base if row.ordinal in selection_days]
    confirm = [row for row in base if row.ordinal not in selection_days]
    blocks = [set(confirm_days[index * len(confirm_days) // CONFIRM_BLOCKS:(index + 1) * len(confirm_days) // CONFIRM_BLOCKS])
              for index in range(CONFIRM_BLOCKS)]
    parts = [[row for row in confirm if row.ordinal in block] for block in blocks]
    digest = hashlib.sha256(json.dumps([sorted((row.ordinal, row.symbol) for row in base),
                                        sorted((row.ordinal, row.symbol) for row in m1_rows)]).encode()).hexdigest()[:16]
    grader = {"rule": "state.peak_allowed_percent", "tolerance_percent": config.peak_review_tolerance_percent,
              "range_fraction": config.peak_review_range_fraction,
              "hit": "exit within max(tolerance, range_fraction x post-entry range) of the post-entry extreme, one-sided"}
    status = ("no_samples" if not base else "evaluated"
              if len(confirm) >= MIN_CONFIRM_SAMPLES and len(confirm_days) >= MIN_CONFIRM_DAYS else "insufficient_evidence")
    block: dict[str, Any] = {
        "status": status,
        "baseline": {"peak_exit_score": grid[0].score, "peak_min_run_percent": grid[0].run},
        "candidates": len(grid), "grader": grader, "samples": len(base), "days": len(ordinals),
        "split": {"selection_days": len(selection_days), "confirmation_days": len(confirm_days),
                  "confirmation_samples": len(confirm), "folds": [len(item) for item in blocks[:-1]],
                  "holdout_days": len(blocks[-1]),
                  "confirmation_starts": date.fromordinal(confirm_days[0]).isoformat() if confirm_days else None},
        "minimums": {"confirmation_samples": MIN_CONFIRM_SAMPLES, "confirmation_days": MIN_CONFIRM_DAYS},
        "digest": digest, "winner": None, "qualified": None, "failed": [], "gates": {}, "published_ok": None,
        "table": [],
    }
    winner, best = None, 0.0
    for index in range(1, len(grid)):
        chosen, later = _gain(selection, 0, index), _gain(confirm, 0, index)
        block["table"].append({"candidate": grid[index].id,
                               "selection_hit_gain": None if chosen is None else round(chosen.hit_gain, 2),
                               "selection_return_gain": None if chosen is None else round(chosen.return_gain, 3),
                               "confirmation_hit_gain": None if later is None else round(later.hit_gain, 2),
                               "confirmation_return_gain": None if later is None else round(later.return_gain, 3)})
        if _no_worse(chosen, NONINFERIOR_HIT, NONINFERIOR_RETURN):
            value = chosen.hit_gain / MIN_HIT_GAIN + chosen.return_gain / MIN_RETURN_GAIN
            if value > best + EPS:
                winner, best = index, value
    held = next((index for index, item in enumerate(grid) if index and item.id == published), None)
    held_gain = _gain(confirm, 0, held) if held is not None else None
    if published is not None:
        block["published_ok"] = _enough(held_gain) and _no_worse(held_gain, NONINFERIOR_HIT, NONINFERIOR_RETURN)
    hold_rate = (round(100 * sum(1 for row in confirm if row.record[0][3]) / len(confirm), 1) if confirm else None)

    def tapes_for(index: int | None) -> tuple[list[str], str, Gain | None]:
        gain = _gain(m1_rows, 0, index) if index is not None and m1_rows else None
        if gain is None or gain.samples < M1_MIN_SAMPLES:
            return ["M5"], "too_thin", gain
        return (["M5", "M1"], "non_inferior", gain) if _no_worse(gain, NOISE_HIT, NOISE_RETURN) else (["M5"], "vetoed", gain)

    evidences: dict[str, dict[str, Any]] = {}
    for index in sorted(item for item in (held, winner) if item is not None):
        evidences[grid[index].id] = _evidence(_gain(confirm, 0, index), grid[index].id, tapes_for(index)[0], hold_rate)
    block["evidences"] = evidences
    block["baseline_evidence"] = _evidence(_gain(confirm, 0, 0), None, ["M5"], hold_rate)
    if winner is None:
        block["failed"] = [NO_WINNER]
        return block
    candidate = grid[winner]
    block["winner"] = candidate.id
    pooled = _gain(confirm, 0, winner)
    folds = [_gain(part, 0, winner) for part in parts]
    p5_hit, p5_return = _bootstrap(confirm, winner, f"{study_key}|{candidate.id}") if pooled is not None else (0.0, 0.0)
    recent = confirm_days[int(len(confirm_days) * .6)] if confirm_days else 0
    share = next(item.borrow_denied for item in SCENARIOS if item.name == "borrow_denied")
    stress: dict[str, tuple[Gain | None, tuple[float, float]]] = {
        "wide_slippage": (_gain(confirm, MODEL_OF["wide_slippage"], winner), (NONINFERIOR_HIT, NONINFERIOR_RETURN)),
        "late_entry": (_gain(confirm, MODEL_OF["late_entry"], winner), (NONINFERIOR_HIT, NONINFERIOR_RETURN)),
        "gap_through": (_gain(confirm, MODEL_OF["gap_through"], winner), (NONINFERIOR_HIT, NONINFERIOR_RETURN)),
        "borrow_denied": (_gain([row for row in confirm if row.long or not borrow_denied(row.symbol, row.ordinal, share)],
                                0, winner), (NONINFERIOR_HIT, NONINFERIOR_RETURN)),
        "recent_regime": (_gain([row for row in confirm if row.ordinal >= recent], 0, winner), (NOISE_HIT, NOISE_RETURN)),
    }
    tapes, m1_status, m1_gain = tapes_for(winner)
    chosen = _gain(selection, 0, winner)
    gates = {
        "pareto": (_no_worse(pooled, NONINFERIOR_HIT, NONINFERIOR_RETURN) and _improves(pooled)
                   and all(_no_worse(fold, NOISE_HIT, NOISE_RETURN) for fold in folds)),
        "evidence": _enough(pooled),
        "bootstrap": ((p5_return > EPS and p5_hit >= -NOISE_HIT) or (p5_hit > EPS and p5_return >= -NOISE_RETURN))
        and pooled is not None,
        "stress": all(gain is not None and gain.samples >= MIN_STRESS_SAMPLES and _no_worse(gain, *margins)
                      for gain, margins in stress.values()),
        "m1": m1_status != "vetoed",
    }
    block.update({
        "gates": gates, "failed": [name for name, passed in gates.items() if not passed],
        "qualified": candidate.id if all(gates.values()) else None,
        "confirmation": None if pooled is None else pooled.report(),
        "folds": [None if fold is None else fold.report() for fold in folds[:-1]],
        "holdout": None if folds[-1] is None else folds[-1].report(),
        "selection": None if chosen is None else chosen.report(),
        "bootstrap": {"rounds": PROMOTION_BOOTSTRAP_ROUNDS, "unit": "day", "p5_hit_gain": round(p5_hit, 2),
                      "p5_return_gain": round(p5_return, 3),
                      "rule": "5th percentile of the paired gain positive on hit rate or on mean return, "
                              f"and not below -{NOISE_HIT:g} points / -{NOISE_RETURN:g}% on the other"},
        "scenarios": {name: None if gain is None else gain.report() for name, (gain, _) in stress.items()},
        "m1": {"status": m1_status, **({} if m1_gain is None else m1_gain.report())},
        "tapes": tapes if all(gates.values()) else ["M5"],
    })
    return block


# --- Run state -----------------------------------------------------------------------------------------


def _fresh_state() -> dict[str, Any]:
    return {"version": 1, "lab_version": LAB_VERSION, "strategy_epoch": STRATEGY_EPOCH,
            "history": [], "last_run": None}


def _load_state(root: Path) -> dict[str, Any]:
    try:
        state = read_json(root / STATE_FILE)
    except (OSError, ValueError) as error:
        raise ValueError("Cannot read strategy lab state; preserve and reconcile it before retrying") from error
    if (not isinstance(state, dict) or state.get("version") != 1 or state.get("lab_version") != LAB_VERSION
            or state.get("strategy_epoch") != STRATEGY_EPOCH or not isinstance(state.get("history"), list)):
        if state is not None:
            digest = hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()[:16]
            write_json(root / "reports" / f"strategy-lab-{digest}-previous-rules.json", {
                "state": state, "report": read_json(root / REPORT_FILE), "findings": read_json(root / FINDINGS_FILE),
            })
        return _fresh_state()
    return state


def _fresh_peak(study_key: str) -> dict[str, Any]:
    return {"study_key": study_key, "published": None, "streak": {"candidate": None, "runs": 0}, "weak_fails": 0,
            "last_change": None, "last_counted": {"fingerprint": None, "digest": None}}


def _peak_state(state: dict[str, Any], study_key: str) -> dict[str, Any]:
    """The promotion state of this study; another configured baseline, grid or detector starts over and withdraws."""
    found = state.get("peak")
    if not (isinstance(found, dict) and found.get("study_key") == study_key and isinstance(found.get("streak"), dict)
            and isinstance(found.get("last_counted"), dict) and isinstance(found.get("weak_fails"), int)):
        found = state["peak"] = _fresh_peak(study_key)
    return found


def _settled(last_change: Any, today: date) -> bool:
    try:
        return last_change is None or (today - date.fromisoformat(last_change)).days >= MIN_CHANGE_DAYS
    except (TypeError, ValueError):
        return True


GATE_WORDS = {"pareto": "it is not ahead of the baseline in every confirmation block",
              "evidence": "the confirmation evidence is too thin", "bootstrap": "its bootstrap bound is not positive",
              "stress": "a stress scenario makes it worse than the baseline", "m1": "the one-minute tape disagrees"}


def _why(analysis: dict[str, Any]) -> str:
    """Why no candidate qualified on this run, in words."""
    split = analysis["split"]
    if analysis["status"] == "no_samples":
        return "no replayed peak samples yet"
    if analysis["status"] == "insufficient_evidence":
        return (f"{split['confirmation_samples']} confirmation samples on {split['confirmation_days']} days; "
                f"promotion needs {MIN_CONFIRM_SAMPLES} on {MIN_CONFIRM_DAYS}")
    if analysis["winner"] is None:
        return NO_WINNER
    return f"{analysis['winner']}: " + "; ".join(GATE_WORDS[name] for name in analysis["failed"])


def advance_peak_state(peak_state: dict[str, Any], analysis: dict[str, Any], grid: list[Candidate],
                       fingerprint: str, today: date) -> tuple[str, str]:
    """Apply one COMPLETE run to the promotion state; returns (action, note).

    A run counts only if its data are new: a different archive fingerprint and a different set of samples, so
    reusing evidence (or re-reading unchanged pages) is never a second confirmation. A candidate is published
    after CONFIRM_RUNS counted runs in which the same candidate passed every gate, at most once per
    MIN_CHANGE_DAYS. A published candidate stays while it remains non-inferior and is withdrawn after
    WITHDRAW_RUNS counted runs in which it is not.
    """
    counted = peak_state["last_counted"]
    published = peak_state["published"]
    if fingerprint == counted.get("fingerprint") or analysis["digest"] == counted.get("digest"):
        return "not_counted", "the samples are unchanged since the last counted run, so nothing advances"
    peak_state["last_counted"] = {"fingerprint": fingerprint, "digest": analysis["digest"]}
    candidate = analysis["qualified"]
    streak = peak_state["streak"]
    runs = (streak.get("runs", 0) + 1 if streak.get("candidate") == candidate else 1) if candidate else 0
    peak_state["streak"] = {"candidate": candidate, "runs": runs}
    action, note = "configured", "no candidate beats the configured settings: " + _why(analysis)
    if published is not None:
        shown = analysis["evidences"].get(published["id"])
        if shown is not None and shown["samples"]:
            published["evidence"] = shown
        if analysis["published_ok"]:
            peak_state["weak_fails"] = 0
            action, note = "held", f"{published['id']} stays published: still no worse than the configured settings"
        else:
            peak_state["weak_fails"] += 1
            action, note = "held", (f"{published['id']} is no longer non-inferior ({peak_state['weak_fails']}/"
                                    f"{WITHDRAW_RUNS} new-data runs before it is withdrawn)")
            if peak_state["weak_fails"] >= WITHDRAW_RUNS:
                peak_state.update(published=None, weak_fails=0, last_change=today.isoformat())
                action, note = "withdrawn", (f"withdrew {published['id']}: not non-inferior on {WITHDRAW_RUNS} "
                                             "consecutive new-data runs; the configured settings are back")
                published = None
    if candidate and action != "withdrawn" and (published is None or published["id"] != candidate):
        if runs < CONFIRM_RUNS:
            action, note = "pending", (f"{candidate} passed every gate on new data ({runs}/{CONFIRM_RUNS}); "
                                       "it must pass again on later new data before it is published")
        elif not _settled(peak_state["last_change"], today):
            action, note = "pending", (f"{candidate} is confirmed, but the published set last changed on "
                                       f"{peak_state['last_change']} and changes are {MIN_CHANGE_DAYS} days apart")
        else:
            item = next(item for item in grid if item.id == candidate)
            replaced = published["id"] if published is not None else None
            evidence = analysis["evidences"][candidate]
            peak_state.update(published={"id": candidate, "peak_exit_score": item.score,
                                         "peak_min_run_percent": item.run, "since": today.isoformat(),
                                         "evidence": evidence},
                              weak_fails=0, last_change=today.isoformat())
            action, note = "promoted", (f"published {candidate}" + (f" in place of {replaced}" if replaced else "")
                                        + f" after {runs} consecutive new-data runs; tapes {'+'.join(evidence['tapes'])}")
    return action, note


def published_parameters(published: Any) -> dict[str, float]:
    """The published pair, only if both values are finite and inside the lab's bounds; otherwise nothing."""
    if not isinstance(published, dict):
        return {}
    values: dict[str, float] = {}
    for key in LAB_PARAMETERS:
        value = published.get(key)
        low, high = LAB_BOUNDS[key]
        if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
            return {}
        values[key] = float(value)
    return values


def findings_payload(state: dict[str, Any], moment: datetime, fingerprint: str, report: dict[str, Any]) -> dict[str, Any]:
    """What the bot reads: the published exit settings (`{}` when none), the evidence behind them, a one-line summary."""
    latest = state["history"][-1] if state["history"] else None
    published = (state.get("peak") or {}).get("published")
    parameters = published_parameters(published)
    forward = published.get("forward", {}) if isinstance(published, dict) else {}
    if forward.get("status") != "passed":
        parameters = {}
    evidence = published.get("evidence") if parameters else (report.get("peak") or {}).get("evidence")
    return {
        "version": LAB_FINDINGS_VERSION, "lab_version": LAB_VERSION, "strategy_epoch": STRATEGY_EPOCH,
        "generated_at": moment.date().isoformat(), "checked_at": moment.isoformat(), "fingerprint": fingerprint,
        "summary": (f"{latest['day']} {latest['scenario']}: {latest['action']} - {latest['note']}"
                    if latest else "no strategy lab decision yet") +
                   (f"; recorded forward={forward.get('status', 'waiting')}; live parameters withheld"
                    if published and not parameters else ""),
        "parameters": parameters, "promoted": bool(parameters), "candidate": published["id"] if parameters else None,
        "evidence": evidence if isinstance(evidence, dict) else {},
        "recorded_forward": forward,
    }


# --- Orchestration -------------------------------------------------------------------------------------


def _pct(value: float) -> str:
    return f"{value:+.2f}%"


def _describe(block: dict[str, Any]) -> str:
    return f"{block['trades']:,} trades, win {block['win_rate']}%, mean {_pct(block['mean_return'])}"


def _log_replay(log: LabLog, tag: str, label: str, summary: dict[str, Any]) -> None:
    if not summary.get("trades"):
        log(tag, f"{label}: no trades yet")
        return
    log(tag, f"{label}: {_describe(summary)}, median {_pct(summary['median_return'])}, stopped {summary['stop_rate']}%, "
             f"perfect-peak ceiling {_pct(summary['ceiling_mean'])}")
    sides = " | ".join(f"{side} {_describe(summary[side])}" for side in ("long", "short") if side in summary)
    if sides:
        log(tag, f"{label} by side: {sides}")
    profiles = " | ".join(f"{name} {item['trades']} win {item['win_rate']}%" for name, item in summary["profiles"].items())
    years = " | ".join(f"{year} {item['win_rate']}% of {item['trades']}" for year, item in summary["years"].items())
    log(tag, f"{label} by profile: {profiles}")
    log(tag, f"{label} by year: {years}")
    if "win_rate_5_50_95" in summary:
        log(tag, f"{label} win rate across bootstrap resamples (5th/50th/95th): {summary['win_rate_5_50_95']}")


def _recent_picks(days: list[DayPicks], selections: dict[str, dict[int, Pick]], count: int = 5) -> list[str]:
    lines: list[str] = []
    for day in days[-count:]:
        main = selections["main"].get(day.ordinal)
        pick = main or selections["fallback_needed"].get(day.ordinal)
        if pick is None:
            lines.append(f"{date.fromordinal(day.ordinal)} no pick")
        else:
            lines.append(f"{date.fromordinal(day.ordinal)} {'main' if main else 'fallback'} {pick.symbol} "
                         f"{'long' if pick.long else 'short'} {pick.profile} (fill unknown)")
    return lines


def _write_outputs(root: Path, state: dict[str, Any], report: dict[str, Any], moment: datetime, fingerprint: str,
                   config: BotConfig, budget: Budget) -> None:
    from .recorded_research import confirm_peak_forward
    from .peakstudies import FAMILIES, STUDY_RULES

    published = (state.get("peak") or {}).get("published")
    if published_parameters(published):
        published["forward"] = confirm_peak_forward(root, config, published, moment, budget.deadline)
        report["recorded_forward"] = published["forward"]
        logging.getLogger("god_help_tradebot.strategy_lab").info(
            "[lab_forward] candidate=%s status=%s days=%d/20; %s", published["id"],
            published["forward"]["status"], len(published["forward"].get("days", [])),
            published["forward"].get("note", "recorded confirmation"))
    report["peak_input_contract"] = {
        "rules": STUDY_RULES, "ema_periods": [9, 21], "families": FAMILIES,
        "historical": "bar-derived studies only; absent context never reconstructed from future observations",
        "promotion": "requires subsequent recorded confirmation with live inputs, costs, stress and no fill regression",
    }
    state["last_run"] = {"key": report["run_key"], "at": moment.isoformat()}
    write_json(root / STATE_FILE, state)
    write_json(root / FINDINGS_FILE, {**findings_payload(state, moment, fingerprint, report),
               **{key: report[key] for key in ("entry_rules", "evidence_key", "evidence_at", "evidence_reused")}})
    write_json(root / REPORT_FILE, report)
    (root / ERROR_FILE).unlink(missing_ok=True)


def _published_block(state: dict[str, Any]) -> dict[str, Any] | None:
    published = (state.get("peak") or {}).get("published")
    parameters = published_parameters(published)
    if not parameters:
        return None
    return {"candidate": published["id"], "parameters": parameters, "since": published.get("since"),
            "evidence": published.get("evidence")}


def _evidence_summary(report: dict[str, Any]) -> str:
    parts = []
    shown = (report.get("peak") or {}).get("evidence")
    if shown and shown.get("samples"):
        label = shown["candidate"] or "the configured settings"
        parts.append(f"peak exit, {shown['samples']} confirmation samples over {shown['days']} days: {label} hit "
                     f"{shown['hit_rate']}% (configured {shown['baseline_hit_rate']}%), mean {_pct(shown['mean_return'])} "
                     f"(configured {_pct(shown['baseline_mean_return'])})")
    for label, key in (("M5", "m5"), ("M1", "m1_precision")):
        tape = report.get(key)
        if not tape:
            continue
        if "baseline" not in tape:
            parts.append(f"{label}: {tape['status']}")
            continue
        block = tape.get("stress", tape["baseline"])
        outcome = (f", conditional mean {_pct(block['mean_return'])}" if block["trades"] else "")
        parts.append(f"{label}: {tape['samples']}/{tape['candidate_samples']} baseline samples modeled; "
                     f"{report['scenario']['name']} {block['trades']} modeled{outcome}")
    return "; ".join(parts) or "no eligible bar evidence"


def run_strategy_lab(root: str | Path, config: BotConfig, *, now: datetime | None = None, log_dir: str | Path | None = None,
                     budget_seconds: float = BUDGET_SECONDS, starting_cash: float = STARTING_CASH,
                     data_dir: Path | None = None) -> dict[str, Any]:
    """Replay the fixed strategy and its peak exit on the archive, stress it, and publish only well-evidenced settings.

    `config` must be the configured baseline, not the settings the lab itself published. Work is resumable: a run
    that hits its budget keeps its progress in `lab-cache/`; thin data produces a waiting report."""
    root = Path(root)
    config = research_strategy(config)
    moment = (now or datetime.now(timezone.utc)).astimezone(EASTERN)
    log = LabLog(Path(log_dir) if log_dir is not None else root)
    try:
        if not math.isfinite(starting_cash) or starting_cash <= 0:
            raise ValueError("strategy lab starting cash must be finite and positive")
        if config.timed_trailing_mode:
            from .execution_lab import run_execution_lab
            return run_execution_lab(root, data_dir or root.parent / "data", config, moment, log,
                                     budget_seconds=budget_seconds, starting_cash=starting_cash)
        return _run(root, config, moment, log, Budget(budget_seconds), starting_cash)
    finally:
        log.close()


@dataclass(frozen=True)
class Run:
    """What the stages of one lab run share."""
    bars_dir: Path
    config: BotConfig
    scenario: Scenario
    first_m5: int
    log: LabLog
    budget: Budget
    starting_cash: float
    signatures: dict[str, str]
    grid: list[Candidate]
    study_key: str
    cache: LabCache  # per-symbol replay results, valid for this study only
    fingerprint: str
    today: date


def _run(root: Path, config: BotConfig, moment: datetime, log: LabLog, budget: Budget, starting_cash: float) -> dict[str, Any]:
    today = moment.date()
    scenario = scenario_for(today)
    state = _load_state(root)
    if state.get("starting_cash") != starting_cash:
        state = _fresh_state()
        state["starting_cash"] = starting_cash
    bars_dir = root / "webull" / "bars"
    calendar = _load_override_calendar()
    grid = candidate_grid(config)
    # The lab's own tunables are what it varies (the grid carries the configured values), and the replay fixes the
    # live-only confirmation and news settings: none of these may be part of the evidence key.
    fixed = {key: value for key, value in asdict(config).items()
             if key not in (*LAB_PARAMETERS, "peak_confirm_polls", "peak_news_weight")}
    config_hash = hashlib.sha256(json.dumps({
        "config": fixed,
        "closed": sorted(d.isoformat() for d in calendar["closed_dates"]), "early": calendar["early_close_dates"],
        "scenarios": [asdict(s) for s in SCENARIOS],
    }, sort_keys=True).encode()).hexdigest()
    rules_key = hashlib.sha256(
        f"{LAB_VERSION}|{ENTRY_RULES}|{SELECTION_RULES}|{STRATEGY_EPOCH}|{config_hash}|{starting_cash}|{detector_stamp()}".encode()
    ).hexdigest()[:16]
    study_key = hashlib.sha256(f"{rules_key}|{[item.id for item in grid]}".encode()).hexdigest()[:16]
    _peak_state(state, study_key)  # a different baseline, grid or detector withdraws what was published
    position = SCENARIOS.index(scenario) + 1
    display = {**asdict(scenario), "index": position, "of": len(SCENARIOS)}
    try:
        previous = read_json(root / REPORT_FILE)
    except (OSError, ValueError):
        previous = None
    if not isinstance(previous, dict) or previous.get("rules_key") != rules_key or previous.get("study_key") != study_key:
        previous = {}
    try:
        age = moment - datetime.fromisoformat(previous["inventory_at"])
    except (KeyError, TypeError, ValueError):
        age = None
    unfinished = previous.get("status") in PARTIAL_STATUSES
    due = previous.get("next_eligible_day")
    eligible = isinstance(due, str) and today.isoformat() >= due
    if unfinished:
        if age is not None and timedelta(0) <= age < RESUME_GAP:
            log("lab_start", "an unfinished run started minutes ago; returning it, the next launch resumes it")
            return previous
    elif (age is not None and timedelta(0) <= age < MIN_RERUN and not eligible
          and previous.get("day") == today.isoformat()):
        log("lab_start", "within six-hour inventory interval; no archive walk or replay; returning prior evidence")
        return previous
    signatures = folder_signatures(bars_dir)
    fingerprint = data_fingerprint(bars_dir, signatures)
    if not unfinished and age is not None and age >= timedelta(0) and not eligible:
        if previous.get("status") in ("ok", "waiting_for_data") and previous.get("fingerprint") == fingerprint:
            previous["inventory_at"] = moment.isoformat()
            if previous.get("day") == today.isoformat():
                write_json(root / REPORT_FILE, previous)
                log("lab_start", f"no new data since {previous['evidence_at']}; nothing to redo")
                return previous
            for block in (previous.get("m5", {}), previous.get("m1_precision", {})):
                block.pop("stress", None)
                if scenario.name in block.get("scenarios", {}):
                    block["stress"] = {"scenario": scenario.name, **block["scenarios"][scenario.name]}
            previous.update(day=today.isoformat(), scenario=display, generated_at=moment.isoformat(),
                            run_key=f"{previous['evidence_key']}:{today}", evidence_reused=True)
            note = f"no new data; reused evidence from {previous['evidence_at']} (no page reads); {_evidence_summary(previous)}"
            state["history"] = (state["history"] + [
                {"day": today.isoformat(), "scenario": scenario.name, "action": "reused", "note": note}
            ])[-HISTORY_LIMIT:]
            log("lab_reuse", f"{scenario.name}: {note}")
            _write_outputs(root, state, previous, moment, fingerprint, config, budget)
            return previous
        # Changing data (the collector adds pages every minute) is not replayed more than once per interval.
        try:
            evidence_age = moment - datetime.fromisoformat(previous["evidence_at"])
        except (KeyError, TypeError, ValueError):
            evidence_age = MIN_RERUN
        if timedelta(0) <= evidence_age < MIN_RERUN:
            log("lab_start", "within six-hour replay interval; returning prior evidence")
            return previous
    attempt_key = f"{rules_key}:{fingerprint}:{today}"
    log("lab_start", f"day={today} scenario={scenario.name} ({position}/{len(SCENARIOS)}: {scenario.note}) "
                     f"epoch={STRATEGY_EPOCH} lab=v{LAB_VERSION} data={fingerprint}"
                     + ("; resuming an unfinished run from lab-cache" if unfinished else ""))
    log("lab_affordability", f"no fixed price band; simulated starting cash=${starting_cash:,.2f}; "
                            "daily selections and independent M1/M5 samples each use the starting cash")
    report: dict[str, Any] = {
        "version": 1, "lab_version": LAB_VERSION, "strategy_epoch": STRATEGY_EPOCH, "generated_at": moment.isoformat(),
        "day": today.isoformat(), "run_key": attempt_key, "fingerprint": fingerprint, "status": "ok",
        "fingerprint_method": "D/M5/M1 page paths, byte sizes and modification times (not a content hash)",
        "rules_key": rules_key, "study_key": study_key, "evidence_key": None, "evidence_at": moment.isoformat(),
        "inventory_at": moment.isoformat(), "evidence_reused": False, "scenario": display,
        "exit_policy": "both tiers: 10% stop; the hold tape exits at close-minus-one-minute, the peak study at the "
                       "detector's call (same closing exit if it never calls)",
        "limits": list(LIMITS),
        "entry_rules": ENTRY_RULES, "entry_policy": "One modeled CORE LIMIT on the opening cohort: main first, "
            "otherwise inverse fallback. Later live fresh scans and cancel/replaces are not reconstructed.",
        "scan_lead_minutes": config.scan_lead_minutes, "fallback_after_minutes": config.fallback_after_minutes,
        "selection_rules": SELECTION_RULES,
        "starting_cash": starting_cash,
    }
    try:
        budget.stage = "daily archives"
        store = load_daily(bars_dir, today.toordinal() - 1, budget, log)
        span = store.span()
        report["next_eligible_day"] = (date.fromordinal(store.next_ordinal + 1).isoformat()
                                       if store.next_ordinal is not None else None)
        evidence_key = hashlib.sha256(f"{study_key}|{fingerprint}|{store.next_ordinal}".encode()).hexdigest()[:16]
        report.update(evidence_key=evidence_key, run_key=f"{evidence_key}:{today}")
        first_m5 = (span[1].toordinal() + 1 if span else today.toordinal()) - M5_WINDOW_DAYS
        report["intraday_window_start"] = date.fromordinal(first_m5).isoformat() if span else None
        run = Run(bars_dir, config, scenario, first_m5, log, budget, starting_cash, signatures, grid, study_key,
                  LabCache(root / CACHE_DIR, study_key), fingerprint, today)
        budget.stage = "premarket features"
        signals = PremarketSignals(bars_dir, signatures, LabCache(root / CACHE_DIR, f"features-v{LAB_VERSION}"), budget)
        signals.prepare([bars.symbol for bars in store.bars], log)
        budget.stage = "daily selections"
        days = build_day_picks(store, config, first_m5, budget, starting_cash=starting_cash, signals=signals, log=log)
        signals.flush()
        report["selection_signals"] = signals.coverage
        log("lab_selection_signals", f"rules={SELECTION_RULES} coverage={json.dumps(signals.coverage)}; "
                                    "daily-only history keeps missing inputs absent; both tapes reuse the opening cohort")
        del signals
        report["data"] = {"daily": {
            "symbols": len(store.bars), "rows": store.rows, "bad_rows": store.bad_rows, "replayed_days": len(days),
            "first": span[0].isoformat() if span else None, "last": span[1].isoformat() if span else None}}
        log("lab_data", f"daily: {len(store.bars)} symbols, {store.rows:,} bars, "
                        f"{span[0] if span else 'n/a'}..{span[1] if span else 'n/a'}; {len(days):,} trading days have >= {MIN_DAY_SYMBOLS} "
                        f"symbols to rank; {store.bad_rows} malformed rows skipped")
        del store
        if not days:
            report["status"] = "waiting_for_data"
            note = f"needs {MIN_DAY_SYMBOLS}+ symbols with {MIN_PRIOR_ROWS + 1}+ daily bars each; the history collector is still filling the archive"
            log("lab_decision", f"waiting for data: {note}")
            history = {"action": "waiting", "note": note}
        else:
            history = _evaluate(report, state, days, run)
        state["history"] = (state["history"] + [{"day": today.isoformat(), "scenario": scenario.name, **history}])[-HISTORY_LIMIT:]
    except LabBudgetExceeded:
        report["status"] = "time_budget_exceeded"
        _interrupted(report, state, today, scenario, log, f"time budget exhausted during {budget.stage}")
    report["published"] = _published_block(state)
    log("lab_limits", " | ".join(LIMITS))
    _write_outputs(root, state, report, moment, fingerprint, config, budget)
    return report


def _interrupted(report: dict[str, Any], state: dict[str, Any], today: date, scenario: Scenario, log: LabLog,
                 reason: str) -> None:
    """A run stopped by its budget: its progress is saved, the next launch resumes it, and nothing changes."""
    note = f"{reason}; progress is saved and the next run resumes; nothing new was published"
    log("lab_decision", note, level=logging.WARNING)
    state["history"] = (state["history"] + [
        {"day": today.isoformat(), "scenario": scenario.name, "action": "resuming", "note": note}])[-HISTORY_LIMIT:]


def _selection_stage(report: dict[str, Any], days: list[DayPicks], run: Run) -> None:
    """Count the opening selections under every scenario; daily bars give selections, never fills."""
    log, baseline = run.log, SCENARIOS[0]
    run.budget.stage = "scenario selections"
    report["main"], report["fallback"], report["coverage"] = {}, {}, {}
    by_selection: dict[tuple[float, bool], dict[str, dict[str, Any]]] = {}
    for stress in SCENARIOS:
        key = stress.borrow_denied, stress.recent_only
        if key not in by_selection:
            run.budget.check()
            selected = daily_selections(days, stress, run.config, starting_cash=run.starting_cash)
            by_selection[key] = {tier: {"status": "selection_only", "selected_days": len(picks), "trades": 0}
                                 for tier, picks in selected.items()}
            if stress is baseline:
                log("lab_recent", "last opening selections: " + "; ".join(_recent_picks(days, selected)))
        counts = by_selection[key]
        report["main"][stress.name] = counts["main"]
        report["fallback"][stress.name] = {"needed_days": counts["fallback_needed"], "all_days": counts["fallback_all"]}
        # The fallback exists so a trade happens every market day: count the days either tier had a pick.
        evaluated = len(days) - int(len(days) * .6) if stress.recent_only else len(days)
        covered = counts["main"]["selected_days"] + counts["fallback_needed"]["selected_days"]
        report["coverage"][stress.name] = {"days": evaluated, "selected_days": covered,
                                           "percent": round(100 * covered / evaluated, 1) if evaluated else None}
        if stress in (baseline, run.scenario):
            log("lab_main", f"{stress.name}: {counts['main']['selected_days']} main opening selections; daily limit fills unknown")
            log("lab_fallback", f"{stress.name}: {counts['fallback_needed']['selected_days']} fallback opening selections when "
                                f"needed, {counts['fallback_all']['selected_days']} independently; daily limit fills unknown")
            log("lab_coverage", f"{stress.name}: main or fallback opening pick on {covered}/{evaluated} market days"
                                + (f" ({report['coverage'][stress.name]['percent']}%)" if evaluated else "")
                                + "; days without a pick are days the bot would stand down")
    run.budget.check()


def _m5_stage(report: dict[str, Any], days: list[DayPicks], run: Run, study: PeakStudy) -> list[Row] | None:
    """The five-minute tape: hold summaries for every stress plus the peak replay; None when its stamps are unclear."""
    log, budget = run.log, run.budget
    budget.stage = "m5 archives"
    tape = M5Tape(run.bars_dir, run.signatures, days, run.first_m5, run.config, run.starting_cash, width=study.width,
                  cache=run.cache, budget=budget, log=log)
    tape.sync()
    planned = tape.plan()
    info = {**tape.info(), "samples": len(planned), "days": len({item[0] for item in planned})}
    report["data"]["m5"] = info
    log("lab_data", f"m5: {info['archives']} archives, {info['symbols']} symbols ranked in the 180-day window, {info['samples']} samples over "
                    f"{info['days']} days meeting regular-session coverage; stamp convention {info['stamp_convention']} "
                    f"(votes start/end {info['stamp_votes']['start']}/{info['stamp_votes']['end']})")
    if info["stamp_convention"] == "end":
        log("lab_data", "five-minute bars look END-stamped (the open bar is quieter than the next one); every stamp was "
                        "moved 5 minutes earlier so the 09:30 bar is the open", level=logging.WARNING)
    if info["stamp_convention"] == "unclear":
        report["m5"] = {"status": "stamp_convention_unclear", "samples": 0}
        return None
    budget.stage = "m5 replay"
    rows = tape.replay(planned, study)
    info.update(samples=len(rows), days=len({row.ordinal for row in rows}))
    budget.stage = "m5 summary"
    report["m5"] = {**_hold_report(rows, run.scenario, run.first_m5, budget), "advisory_only": True,
                    "entry_proxy": ENTRY_PROXY, "flatten_proxy": "final M5 bar open, four minutes before the true exit"}
    _log_replay(log, "lab_m5", "fixed 10% stop / close proxy", report["m5"]["baseline"])
    if run.scenario is not SCENARIOS[0]:
        _log_replay(log, "lab_stress", run.scenario.name, report["m5"]["stress"])
    return rows


def _m1_stage(report: dict[str, Any], days: list[DayPicks], run: Run, study: PeakStudy) -> list[Row]:
    """The observed one-minute tape, within its own slice of the budget; it can only veto a candidate."""
    log, budget = run.log, run.budget
    budget.stage = "m1 study"
    rows: list[Row] = []
    m1 = m1_precision_study(run.bars_dir, days, run.first_m5, run.config, run.scenario,
                            Budget(min(M1_STUDY_SECONDS, budget.deadline - time.monotonic())), run.starting_cash,
                            study=study, cache=run.cache, signatures=run.signatures, log=log, rows_out=rows)
    report["m1_precision"] = m1
    log("lab_m1", f"advisory only; {m1['status']}, {m1.get('samples', 0)} observed M1 samples over "
                  f"{m1.get('days', 0)} days; fixed stop/close policy and peak replay; it can veto a promotion, "
                  f"never make one; coverage={json.dumps(m1['coverage'])}")
    if m1.get("samples"):
        _log_replay(log, "lab_m1", "observed M1 stop/closing-minute baseline", m1["baseline"])
    return rows


def _log_peak(log: LabLog, analysis: dict[str, Any], grid: list[Candidate]) -> None:
    split, grader = analysis["split"], analysis["grader"]
    log("lab_peak", f"peak study {analysis['status']}: {analysis['samples']} replayed samples over {analysis['days']} days; "
                    f"{analysis['candidates']} candidates around score {grid[0].score:g} / min run {grid[0].run:g}%; "
                    f"{split['selection_days']} selection days, {split['confirmation_days']} confirmation days "
                    f"({split['confirmation_samples']} samples; promotion needs {MIN_CONFIRM_SAMPLES} over {MIN_CONFIRM_DAYS}); "
                    f"graded with {grader['rule']} (tolerance {grader['tolerance_percent']:g}%, "
                    f"range fraction {grader['range_fraction']:g})")
    shown = analysis.get("confirmation")
    if analysis["winner"] is None or shown is None:
        return
    log("lab_peak", f"best on the selection days: {analysis['winner']}; on the confirmation days its peak hit rate is "
                    f"{shown['hit_rate']}% against {shown['baseline_hit_rate']}% configured and its mean return "
                    f"{_pct(shown['mean_return'])} against {_pct(shown['baseline_mean_return'])}; gates "
                    + ", ".join(f"{name} {'pass' if ok else 'FAIL'}" for name, ok in analysis["gates"].items()))


def _decide(report: dict[str, Any], state: dict[str, Any], rows: list[Row] | None, m1_rows: list[Row],
            run: Run) -> dict[str, str]:
    """Grade the peak grid on the replayed samples and advance (or leave alone) the promotion state."""
    run.budget.stage = "peak decision"
    peak_state = state["peak"]
    held = peak_state["published"]
    analysis = analyze_peak(rows or [], m1_rows, run.grid, run.config, run.study_key, held["id"] if held else None)
    if rows:
        action, note = advance_peak_state(peak_state, analysis, run.grid, run.fingerprint, run.today)
    elif rows is None:
        action, note = "waiting", "five-minute stamps could not be told apart (bar start vs end); M5 study skipped"
    else:
        action, note = "waiting", "no replayed five-minute samples yet; the history collector is still filling the archive"
    published, qualified = peak_state["published"], analysis["qualified"]
    evidence = (published["evidence"] if published is not None else analysis["evidences"][qualified] if qualified
                else analysis["baseline_evidence"])
    report["peak"] = {**analysis, "action": action, "note": note, "evidence": evidence}
    _log_peak(run.log, analysis, run.grid)
    run.log("lab_decision", f"{action}: {note}", level=logging.WARNING if rows is None else logging.INFO)
    return {"action": action, "note": f"{note}; {_evidence_summary(report)}"}


def _evaluate(report: dict[str, Any], state: dict[str, Any], days: list[DayPicks], run: Run) -> dict[str, str]:
    """Every tape on the opening cohort, then the decision; returns this run's history entry."""
    _selection_stage(report, days, run)
    study = PeakStudy(run.config, run.grid, run.starting_cash)
    rows = _m5_stage(report, days, run, study)
    m1_rows = _m1_stage(report, days, run, study)
    if report["m1_precision"]["status"] == "time_budget_exceeded":
        report["status"] = "partial_m1_budget"
        note = ("time budget exhausted during the one-minute study; progress is saved and the next run resumes it "
                "before deciding; nothing new was published")
        run.log("lab_decision", note, level=logging.WARNING)
        return {"action": "resuming", "note": f"{note}; {_evidence_summary(report)}"}
    return _decide(report, state, rows, m1_rows, run)
