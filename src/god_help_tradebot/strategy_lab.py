"""Strategy lab: the regular-session strategy replayed on years of stored history, every day.

The research worker runs this on every launch, market open or closed. It reads the bar archive the
history collector keeps under `research/webull/bars` (about five years of daily bars and up to 180 days
of intraday bars):

* ranks the main screens and weakest-read fallback on each stored day's opening proxy;
* studies CORE limit entries, the fixed 10% stop and timed exit on M5 and separately on observed M1 bars;
* grades a bounded suite of stresses on the same evidence, then rotates the displayed scenario
  without rereading unchanged bars or publishing strategy parameters.

All bar results are advisory: they are written to the report and log but never applied.
`strategy_lab.log` records every step in plain words so the lab's real work can be read at any time.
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
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from itertools import islice
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Iterable, NamedTuple

from .config import LEGACY_PEAK_PARAMETERS, STRATEGY_EPOCH, BotConfig, regular_session_strategy
from .monitor import FALLBACK_MIN_VOLUME
from .orderflow import market_time
from .research import LAB_FINDINGS_VERSION, read_json, write_json
from .risk import affordable_buy_limit, buffered_limit_price
from .schedule import EASTERN, _load_override_calendar, get_trading_session
from .screen import (
    MarketSnapshot,
    RankedCandidate,
    explosive_score,
    screen_candidates,
    screen_fade_candidates,
    screen_loser_candidates,
    screen_prepop_candidates,
)
from .webull_history import MAX_M1_KEYS, M1_BUDGET, normalize_symbol
from .selection_signals import SELECTION_RULES, SelectionArchive

LAB_VERSION = 7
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
BUDGET_SECONDS = 600.0
MIN_RERUN = timedelta(hours=6)  # the collector adds pages every minute; re-running more often only repeats the same answer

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
    "The separate one-minute study uses observed, unadjusted Webull regular-session bars only. Missing minutes are not filled, OHLC cannot resolve intra-minute execution or guarantee fills, and no bar study can publish live parameters.",
    "The 180-calendar-day intraday study window ends at the newest eligible daily archive date, not the worker's wall clock. Backfills may be stale; unchanged evidence is reused, not a new observation.",
    "Affordability uses fixed simulated cash, not the live account. The model cannot verify spreads, quote-based order prices, earlier fills, queue position, depth, chases or partial fills; an eligible print is not an execution confirmation.",
    "Holding paths with missing intervals are unresolved. The perfect-peak ceiling uses hindsight, including after a stop; it is not an attainable return or a selection input.",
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


def load_daily(directory: Path, last_ordinal: int, budget: Budget | None = None) -> DailyStore:
    """Read every `<SYMBOL>-D` archive; rows after `last_ordinal` (an unfinished day) are ignored."""
    store = DailyStore()
    if not directory.is_dir():
        return store
    for folder in sorted(directory.glob("*-D")):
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
    return store


def data_fingerprint(directory: Path) -> str:
    digest = hashlib.sha256()
    if directory.is_dir():
        for folder in sorted(directory.iterdir()):
            if folder.name.rpartition("-")[2] not in {"D", "M1", "M5"} or not folder.is_dir():
                continue
            for path in sorted(folder.glob("*.json")):
                try:
                    stat = path.stat()
                except OSError:
                    continue
                digest.update(f"{folder.name}/{path.name}:{stat.st_size}:{stat.st_mtime_ns};".encode())
    return digest.hexdigest()[:16]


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
    combined: list[tuple[RankedCandidate, str]] = [(item, "momentum") for item in screen_candidates(snapshots, config)]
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
        if (not snapshot.symbol.strip() or snapshot.change_percent == 0 or not config.accepts_price(snapshot.price)
                or snapshot.volume < FALLBACK_MIN_VOLUME or not 0 < snapshot.bid <= snapshot.ask
                or snapshot.live_quote_available and snapshot.spread_percent > config.fallback_max_spread_percent):
            continue
        bullish = snapshot.change_percent > 0
        score = explosive_score(snapshot, "long" if bullish else "short")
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
        long_score = explosive_score(snapshot, "long")
        short_score = explosive_score(snapshot, "short")
        ranked.append((-max(long_score, short_score), snapshot.symbol, long_score >= short_score))
    ranked.sort()
    return tuple((symbol, long) for _, symbol, long in ranked[:RANKED_PER_DAY])


def build_day_picks(store: DailyStore, config: BotConfig, first_m5_ordinal: int, budget: Budget | None = None,
                    *, starting_cash: float = STARTING_CASH, signals: SelectionArchive | None = None) -> list[DayPicks]:
    days: list[DayPicks] = []
    for count, ordinal in enumerate(sorted(store.by_day)):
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


class M1Day(NamedTuple):
    ordinal: int
    symbol: str
    long: bool
    bars: list[tuple[float, float, float, float]]
    minutes: list[int]
    flatten_open: float  # observed open of the closing minute, not its eventual high/low/close
    profile: str = "main"
    flatten_minute: int | None = None


def simulate_exit(bars: list[tuple[float, float, float, float]], long: bool, *, entry: float, stop_fraction: float,
                  slippage: float, gap_through: bool = False, flatten_open: float) -> tuple[float, str]:
    """Stop from the modeled fill; bars begin at its observed print and exclude the exit proxy bar."""
    slip = slippage / 100
    stop = entry * (1 - stop_fraction if long else 1 + stop_fraction)
    for bar_open, bar_high, bar_low, _ in bars:
        if long and bar_low <= stop:
            fill = bar_low if gap_through else min(bar_open, stop)
            return fill * (1 - slip), "stop"
        if not long and bar_high >= stop:
            fill = bar_high if gap_through else max(bar_open, stop)
            return fill * (1 + slip), "stop"
    return flatten_open * (1 - slip if long else 1 + slip), "close"


def simulate_samples(samples: Iterable[M5Day | M1Day], scenario: Scenario, config: BotConfig,
                     *, starting_cash: float = STARTING_CASH) -> list[Trade]:
    trades = []
    for sample in samples:
        if not sample.long and borrow_denied(sample.symbol, sample.ordinal, scenario.borrow_denied):
            continue
        start = OPEN_MINUTE + scenario.entry_delay_bars * 5
        if sample.profile == "fallback":
            start += config.fallback_after_minutes
        step = 1 if isinstance(sample, M1Day) else 5
        minutes = sample.minutes
        if len(minutes) != len(sample.bars) or start not in minutes:
            continue
        offset = minutes.index(start)
        if offset + 1 >= len(minutes) or minutes[offset + 1] != start + step:
            continue
        limit = _bar_limit(sample.bars[offset][0], sample.long, config, starting_cash)
        bars = sample.bars[offset + 1:] if isinstance(sample, M1Day) else sample.bars[offset + 1:-1]
        if not bars or limit is None:
            continue
        # An unseen interval between the modeled fill and flatten could hide a stop.
        if (minutes[-1] - minutes[offset] != step * (len(minutes) - offset - 1)
                or isinstance(sample, M1Day) and sample.flatten_minute is not None
                and minutes[-1] + 1 != sample.flatten_minute):
            continue
        observed = bars[0][0]
        stress = Decimal(str(scenario.slippage)) / 100
        modeled = Decimal(str(observed)) * (1 + stress if sample.long else 1 - stress)
        if sample.long and (observed >= limit or modeled > Decimal(str(limit))):
            continue
        if not sample.long and (observed <= limit or modeled < Decimal(str(limit))):
            continue
        entry_cost = float(modeled)
        if max(observed, entry_cost) > starting_cash:
            continue
        flatten = sample.flatten_open if isinstance(sample, M1Day) else sample.bars[-1][0]
        exit_price, kind = simulate_exit(bars, sample.long, entry=entry_cost, stop_fraction=config.stop_pct,
                                         slippage=scenario.slippage, gap_through=scenario.gap_through, flatten_open=flatten)
        ret = (exit_price / entry_cost - 1 if sample.long else 1 - exit_price / entry_cost) * 100
        best = max(bar[1] for bar in bars) if sample.long else min(bar[2] for bar in bars)
        ceiling = (best / entry_cost - 1 if sample.long else 1 - best / entry_cost) * 100
        trades.append(Trade(sample.ordinal, sample.symbol, sample.long, sample.profile, ret, kind, ceiling))
    return trades


def _study(samples: Iterable[M5Day | M1Day], scenario: Scenario, config: BotConfig, starting_cash: float,
           seed: int, budget: Budget) -> dict[str, Any]:
    """Grade each tape once per distinct price/stop model; derive cohort stresses from those outcomes."""
    scenarios = {s.name: s for s in (*SCENARIOS, scenario)}
    models = {(s.slippage, s.entry_delay_bars, s.gap_through):
              Scenario("price_path", "", s.slippage, entry_delay_bars=s.entry_delay_bars, gap_through=s.gap_through)
              for s in scenarios.values()}
    outcomes: dict[tuple[float, int, bool], list[Trade]] = {key: [] for key in models}
    candidate_days: set[int] = set()
    candidates = 0
    for sample in samples:
        budget.check()
        candidates += 1
        candidate_days.add(sample.ordinal)
        for key, model in models.items():
            outcomes[key].extend(simulate_samples((sample,), model, config, starting_cash=starting_cash))
    ordered = sorted(candidate_days)
    recent = ordered[int(len(ordered) * .6)] if ordered else 0
    summaries = {}
    for name, stress in scenarios.items():
        budget.check()
        trades = outcomes[(stress.slippage, stress.entry_delay_bars, stress.gap_through)]
        if stress.recent_only:
            trades = [t for t in trades if t.ordinal >= recent]
        if stress.borrow_denied:
            trades = [t for t in trades if t.long or not borrow_denied(t.symbol, t.ordinal, stress.borrow_denied)]
        summaries[name] = summarize(trades, bootstrap_seed=seed if stress.bootstrap else None)
    base = outcomes[(SCENARIOS[0].slippage, 0, False)]
    result: dict[str, Any] = {
        "status": "ok" if base else "no_modeled_entries" if candidates else "insufficient_data",
        "candidate_samples": candidates, "unresolved_baseline_samples": candidates - len(base),
        "samples": len(base), "days": len({t.ordinal for t in base}),
        "baseline": summaries.pop("baseline"), "scenarios": summaries,
    }
    if scenario.name != "baseline":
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
    """Regular-hours-ish five-minute rows (raw stamps 09:25-16:05) for the wanted days, as stride-6 arrays."""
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
            stamp = market_time(row.get("time"))
            if stamp is None or stamp.second or stamp.microsecond or stamp.minute % 5:
                continue
            ordinal = stamp.toordinal()
            minute = stamp.hour * 60 + stamp.minute
            edge = calibration is not None and earliest <= ordinal <= latest and minute in (570, 575, 955, 960)
            if not edge and (ordinal not in wanted or not 565 <= minute <= 965):
                continue
            values = _ohlcv(row)
            if values is None:
                continue
            collection = (rows if ordinal in wanted else edges).setdefault(ordinal, {})
            if minute in collection and collection[minute] != values:
                conflicts.add(ordinal)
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


def regular_bars(packed: array, shift: int, close_minute: int) -> list[tuple[float, float, float, float]] | None:
    """Positive-volume regular bars; both edges and 90% coverage are required."""
    bars = []
    first = None
    last = None
    for index in range(0, len(packed), 6):
        minute = int(packed[index]) - shift
        if OPEN_MINUTE <= minute < close_minute and packed[index + 5] > 0:
            if first is None:
                first = minute
            last = minute
            bars.append((packed[index + 1], packed[index + 2], packed[index + 3], packed[index + 4]))
    if (first != OPEN_MINUTE or last != close_minute - 5
            or len(bars) < COVERAGE * ((close_minute - OPEN_MINUTE) // 5)):
        return None
    return bars


def collect_m5_samples(bars_dir: Path, days: list[DayPicks], first_ordinal: int, budget: Budget | None = None,
                       *, starting_cash: float = STARTING_CASH, config: BotConfig | None = None) -> dict[str, Any]:
    """Study the opening cohort, up to SAMPLES_PER_DAY covered symbol-days; do not discover later candidates."""
    archives = {folder.name[:-3] for folder in bars_dir.glob("*-M5") if folder.is_dir()} if bars_dir.is_dir() else set()
    wanted: dict[str, dict[int, bool]] = {}
    for day in days:
        for symbol, long in day.explosive:
            if symbol in archives:
                wanted.setdefault(symbol, {})[day.ordinal] = long
    oldest_ms = int(datetime.combine(date.fromordinal(first_ordinal - STAMP_LOOKBACK_DAYS),
                                     datetime.min.time(), EASTERN).timestamp() * 1000)
    raw: dict[tuple[int, str], array] = {}
    shifts: dict[tuple[int, str], int] = {}
    decisions = {"start": 0, "end": 0, "unclear": 0, "insufficient_prior": 0}
    start_votes = end_votes = 0
    closes: dict[int, int | None] = {}
    for symbol in sorted(wanted):
        if budget is not None:
            budget.check()
        calibration: dict[int, tuple[int, int]] = {}
        loaded = load_m5_days(bars_dir / f"{symbol}-M5", set(wanted[symbol]), oldest_ms, calibration, closes, budget)
        for a, b in calibration.values():
            start_votes += a
            end_votes += b
        for ordinal, packed in loaded.items():
            prior = [votes for d, votes in calibration.items() if 0 < ordinal - d <= STAMP_LOOKBACK_DAYS]
            stamp, shift = stamp_convention(sum(a for a, _ in prior), sum(b for _, b in prior))
            decisions[stamp if stamp != "assumed_start" else "insufficient_prior"] += 1
            if stamp not in ("start", "end"):
                continue
            raw[(ordinal, symbol)] = packed
            shifts[(ordinal, symbol)] = shift
    def close_of(ordinal: int) -> int | None:
        if ordinal not in closes:
            closes[ordinal] = _close_minute(ordinal)
        return closes[ordinal]

    convention = ("mixed" if decisions["start"] and decisions["end"] else "end" if decisions["end"] else "start"
                  if decisions["start"] else "unclear" if decisions["unclear"] else "insufficient_prior")
    info: dict[str, Any] = {"symbols": len(wanted), "candidate_days": sum(len(item) for item in wanted.values()),
                            "stamp_convention": convention, "stamp_votes": {"start": start_votes, "end": end_votes},
                            "archives": len(archives), "stamp_decisions": decisions}
    samples: list[M5Day] = []
    signals = SelectionArchive(bars_dir, budget.check if budget is not None else None)
    if convention != "unclear":
        for day in days:
            close_minute = close_of(day.ordinal)
            if close_minute is None:
                continue
            taken = 0
            for symbol, long in (day.explosive if not day.selection_snapshots else
                                 _intraday_order(day, signals, config or regular_session_strategy(BotConfig()))):
                packed = raw.get((day.ordinal, symbol))
                if packed is None:
                    continue
                shift = shifts[(day.ordinal, symbol)]
                bars = regular_bars(packed, shift, close_minute)
                if bars is not None and bars[0][0] <= starting_cash:
                    minutes = tuple(int(packed[i]) - shift for i in range(0, len(packed), 6)
                                    if OPEN_MINUTE <= int(packed[i]) - shift < close_minute and packed[i + 5] > 0)
                    samples.append(M5Day(day.ordinal, symbol, long, bars, _sample_profile(day, symbol, long), minutes))
                    taken += 1
                    if taken >= SAMPLES_PER_DAY:
                        break
    info["samples"] = len(samples)
    info["days"] = len({sample.ordinal for sample in samples})
    info["selection_signals"] = signals.coverage
    return {"samples": samples, "info": info}


def _m1_days(folder: Path, symbol: str, wanted: dict[int, int], info: dict[str, Any], budget: Budget) -> dict[int, array]:
    """Read one symbol at a time. RTH-only provenance makes both session edges useful stamp evidence."""
    raw: dict[int, dict[int, tuple[float, float, float, float, float]]] = {}
    conflicts: set[int] = set()
    for path in folder.glob("*.json"):
        budget.check()
        try:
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
        if (not isinstance(page, dict) or page.get("source") != "Webull OpenAPI"
                or page.get("adjustment") != "unadjusted" or page.get("trading_sessions") != ["RTH"]
                or page.get("timespan") != "M1" or page.get("symbol") != symbol
                or not isinstance(page.get("bars"), list) or len(page["bars"]) > 1200
                or any(not isinstance(r, dict) or r.get("symbol") != symbol or r.get("timespan") != "M1"
                       for r in page["bars"])):
            info["rejected_pages"] += 1
            continue
        for row in page["bars"]:
            stamp = market_time(row.get("time"))
            if stamp is None or stamp.second or stamp.microsecond or stamp.toordinal() not in wanted:
                continue
            try:
                values = _ohlcv(row)
            except OverflowError:
                continue
            if values is None:
                continue
            ordinal = stamp.toordinal()
            minute = stamp.hour * 60 + stamp.minute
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


def m1_precision_study(bars_dir: Path, days: list[DayPicks], first_ordinal: int, config: BotConfig,
                       scenario: Scenario, budget: Budget, starting_cash: float) -> dict[str, Any]:
    """Independent M1 stop/close study; M1/M5 symbol-days are never pooled."""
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
    signals = SelectionArchive(bars_dir, budget.check)
    info["selection_signals"] = signals.coverage

    def samples() -> Iterable[M1Day]:
        # Keep the archive columnar. Only the symbol-day currently being simulated needs boxed OHLC.
        for day in days:
            taken = 0
            for symbol, long in (day.explosive if not day.selection_snapshots else _intraday_order(day, signals, config)):
                rows = packed.get((day.ordinal, symbol))
                if rows is None:
                    continue
                budget.check()
                if rows[1] > starting_cash:
                    continue
                bars = [(rows[i + 1], rows[i + 2], rows[i + 3], rows[i + 4]) for i in range(0, len(rows) - 6, 6)]
                minutes = [int(x) for x in rows[:-6:6]]
                yield M1Day(day.ordinal, symbol, long, bars, minutes, rows[-5], _sample_profile(day, symbol, long),
                            int(rows[-6]))
                taken += 1
                if taken >= SAMPLES_PER_DAY:
                    break

    try:
        result.update(_study(samples(), scenario, config, starting_cash, first_ordinal, budget))
        budget.check()
    except LabBudgetExceeded:
        return {"advisory_only": True, "promotion_eligible": False, "coverage": info, "status": "time_budget_exceeded"}
    return result


# --- Advisory run state ------------------------------------------------------------------------------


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


def findings_payload(state: dict[str, Any], moment: datetime, fingerprint: str) -> dict[str, Any]:
    """Report progress to the bot without any strategy tuning capability."""
    latest = state["history"][-1] if state["history"] else None
    return {
        "version": LAB_FINDINGS_VERSION, "lab_version": LAB_VERSION, "strategy_epoch": STRATEGY_EPOCH,
        "generated_at": moment.date().isoformat(), "checked_at": moment.isoformat(), "fingerprint": fingerprint,
        "summary": (f"{latest['day']} {latest['scenario']}: {latest['action']} - {latest['note']}"
                    if latest else "no strategy lab decision yet"),
        "parameters": {}, "advisory_only": True,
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


def _write_outputs(root: Path, state: dict[str, Any], report: dict[str, Any], moment: datetime, fingerprint: str) -> None:
    state["last_run"] = {"key": report["run_key"], "at": moment.isoformat()}
    write_json(root / STATE_FILE, state)
    write_json(root / FINDINGS_FILE, {**findings_payload(state, moment, fingerprint),
               **{key: report[key] for key in ("entry_rules", "evidence_key", "evidence_at", "evidence_reused")}})
    write_json(root / REPORT_FILE, report)
    (root / ERROR_FILE).unlink(missing_ok=True)


def _evidence_summary(report: dict[str, Any]) -> str:
    parts = []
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
                     budget_seconds: float = BUDGET_SECONDS, starting_cash: float = STARTING_CASH) -> dict[str, Any]:
    """Run an advisory fixed-strategy replay and stress pass; thin data produces a waiting report."""
    root = Path(root)
    config = regular_session_strategy(config)
    moment = (now or datetime.now(timezone.utc)).astimezone(EASTERN)
    log = LabLog(Path(log_dir) if log_dir is not None else root)
    try:
        if not math.isfinite(starting_cash) or starting_cash <= 0:
            raise ValueError("strategy lab starting cash must be finite and positive")
        return _run(root, config, moment, log, Budget(budget_seconds), starting_cash)
    finally:
        log.close()


def _run(root: Path, config: BotConfig, moment: datetime, log: LabLog, budget: Budget, starting_cash: float) -> dict[str, Any]:
    today = moment.date()
    scenario = scenario_for(today)
    state = _load_state(root)
    if state.get("starting_cash") != starting_cash:
        state = _fresh_state()
        state["starting_cash"] = starting_cash
    bars_dir = root / "webull" / "bars"
    calendar = _load_override_calendar()
    config_hash = hashlib.sha256(json.dumps({
        "config": {key: value for key, value in asdict(config).items() if key not in LEGACY_PEAK_PARAMETERS},
        "closed": sorted(d.isoformat() for d in calendar["closed_dates"]), "early": calendar["early_close_dates"],
        "scenarios": [asdict(s) for s in SCENARIOS],
    }, sort_keys=True).encode()).hexdigest()
    rules_key = hashlib.sha256(
        f"{LAB_VERSION}|{ENTRY_RULES}|{SELECTION_RULES}|{STRATEGY_EPOCH}|{config_hash}|{starting_cash}".encode()
    ).hexdigest()[:16]
    position = SCENARIOS.index(scenario) + 1
    display = {**asdict(scenario), "index": position, "of": len(SCENARIOS)}
    try:
        previous = read_json(root / REPORT_FILE)
    except (OSError, ValueError):
        previous = None
    if not isinstance(previous, dict) or previous.get("rules_key") != rules_key:
        previous = {}
    try:
        age = moment - datetime.fromisoformat(previous["inventory_at"])
    except (KeyError, TypeError, ValueError):
        age = None
    due = previous.get("next_eligible_day")
    eligible = isinstance(due, str) and today.isoformat() >= due
    if (age is not None and timedelta(0) <= age < MIN_RERUN and not eligible
            and previous.get("day") == today.isoformat()):
        log("lab_start", "within six-hour inventory interval; no archive walk or replay; returning prior evidence")
        return previous
    fingerprint = data_fingerprint(bars_dir)
    if age is not None and age >= timedelta(0) and not eligible:
        if (previous.get("status") in ("ok", "waiting_for_data", "partial_m1_budget")
                and previous.get("fingerprint") == fingerprint):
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
            _write_outputs(root, state, previous, moment, fingerprint)
            return previous
        # A partial run has no complete evidence to rotate. Avoid repeatedly starting it
        # across midnight or immediately replaying a changing collector.
        try:
            evidence_age = moment - datetime.fromisoformat(previous["evidence_at"])
        except (KeyError, TypeError, ValueError):
            evidence_age = MIN_RERUN
        if timedelta(0) <= evidence_age < MIN_RERUN:
            log("lab_start", "within six-hour replay interval; returning prior evidence")
            return previous
    attempt_key = f"{rules_key}:{fingerprint}:{today}"
    log("lab_start", f"day={today} scenario={scenario.name} ({position}/{len(SCENARIOS)}: {scenario.note}) "
                     f"epoch={STRATEGY_EPOCH} lab=v{LAB_VERSION} data={fingerprint}")
    log("lab_affordability", f"no fixed price band; simulated starting cash=${starting_cash:,.2f}; "
                            "daily selections and independent M1/M5 samples each use the starting cash")
    report: dict[str, Any] = {
        "version": 1, "lab_version": LAB_VERSION, "strategy_epoch": STRATEGY_EPOCH, "generated_at": moment.isoformat(),
        "day": today.isoformat(), "run_key": attempt_key, "fingerprint": fingerprint, "status": "ok",
        "fingerprint_method": "D/M5/M1 page paths, byte sizes and modification times (not a content hash)",
        "rules_key": rules_key, "evidence_key": None, "evidence_at": moment.isoformat(),
        "inventory_at": moment.isoformat(), "evidence_reused": False, "scenario": display,
        "exit_policy": "both tiers: 10% stop or close-minus-one-minute", "advisory_only": True, "limits": list(LIMITS),
        "entry_rules": ENTRY_RULES, "entry_policy": "One modeled CORE LIMIT on the opening cohort: main first, "
            "otherwise inverse fallback. Later live fresh scans and cancel/replaces are not reconstructed.",
        "scan_lead_minutes": config.scan_lead_minutes, "fallback_after_minutes": config.fallback_after_minutes,
        "selection_rules": SELECTION_RULES,
        "starting_cash": starting_cash,
    }
    try:
        store = load_daily(bars_dir, today.toordinal() - 1, budget)
        span = store.span()
        report["next_eligible_day"] = (date.fromordinal(store.next_ordinal + 1).isoformat()
                                       if store.next_ordinal is not None else None)
        evidence_key = hashlib.sha256(f"{rules_key}|{fingerprint}|{store.next_ordinal}".encode()).hexdigest()[:16]
        report.update(evidence_key=evidence_key, run_key=f"{evidence_key}:{today}")
        first_m5 = (span[1].toordinal() + 1 if span else today.toordinal()) - M5_WINDOW_DAYS
        report["intraday_window_start"] = date.fromordinal(first_m5).isoformat() if span else None
        signals = SelectionArchive(bars_dir, budget.check)
        days = build_day_picks(store, config, first_m5, budget, starting_cash=starting_cash, signals=signals)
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
            history = _evaluate(report, days, bars_dir, config, scenario, first_m5, log, budget,
                                starting_cash)
            m1_budget = Budget(min(M1_STUDY_SECONDS, budget.deadline - time.monotonic()))
            m1 = m1_precision_study(bars_dir, days, first_m5, config, scenario, m1_budget, starting_cash)
            report["m1_precision"] = m1
            log("lab_m1", f"advisory only; {m1['status']}, {m1.get('samples', 0)} observed M1 samples over "
                          f"{m1.get('days', 0)} days; fixed stop/close policy; no M5 substitution or publication; "
                          f"coverage={json.dumps(m1['coverage'])}")
            if m1.get("samples"):
                _log_replay(log, "lab_m1", "observed M1 stop/closing-minute baseline", m1["baseline"])
            if m1["status"] == "time_budget_exceeded":
                report["status"] = "partial_m1_budget"  # retain completed evidence; do not loop on a capped M1 pass
            history["note"] += f"; {_evidence_summary(report)}"
        state["history"] = (state["history"] + [{"day": today.isoformat(), "scenario": scenario.name, **history}])[-HISTORY_LIMIT:]
    except LabBudgetExceeded:
        report["status"] = "time_budget_exceeded"
        log("lab_decision", "time budget exhausted; nothing was published this run", level=logging.WARNING)
    report["published"] = None
    log("lab_limits", " | ".join(LIMITS))
    _write_outputs(root, state, report, moment, fingerprint)
    return report


def _evaluate(report: dict[str, Any], days: list[DayPicks], bars_dir: Path, config: BotConfig, scenario: Scenario,
              first_m5: int, log: LabLog, budget: Budget,
              starting_cash: float) -> dict[str, Any]:
    baseline = SCENARIOS[0]
    report["main"], report["fallback"], report["coverage"] = {}, {}, {}
    by_selection: dict[tuple[float, bool], dict[str, dict[str, Any]]] = {}
    for stress in SCENARIOS:
        key = stress.borrow_denied, stress.recent_only
        if key not in by_selection:
            budget.check()
            selected = daily_selections(days, stress, config, starting_cash=starting_cash)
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
        if stress in (baseline, scenario):
            log("lab_main", f"{stress.name}: {counts['main']['selected_days']} main opening selections; daily limit fills unknown")
            log("lab_fallback", f"{stress.name}: {counts['fallback_needed']['selected_days']} fallback opening selections when "
                                f"needed, {counts['fallback_all']['selected_days']} independently; daily limit fills unknown")
            log("lab_coverage", f"{stress.name}: main or fallback opening pick on {covered}/{evaluated} market days"
                                + (f" ({report['coverage'][stress.name]['percent']}%)" if evaluated else "")
                                + "; days without a pick are days the bot would stand down")
    budget.check()

    collected = collect_m5_samples(bars_dir, days, first_m5, budget, starting_cash=starting_cash, config=config)
    info = collected["info"]
    report["data"]["m5"] = info
    log("lab_data", f"m5: {info['archives']} archives, {info['symbols']} symbols ranked in the 180-day window, {info['samples']} samples over "
                    f"{info['days']} days meeting regular-session coverage; stamp convention {info['stamp_convention']} "
                    f"(votes start/end {info['stamp_votes']['start']}/{info['stamp_votes']['end']})")
    if info["stamp_convention"] == "end":
        log("lab_data", "five-minute bars look END-stamped (the open bar is quieter than the next one); every stamp was "
                        "moved 5 minutes earlier so the 09:30 bar is the open", level=logging.WARNING)
    if info["stamp_convention"] == "unclear":
        note = "five-minute stamps could not be told apart (bar start vs end); M5 study skipped"
        report["m5"] = {"status": "stamp_convention_unclear", "samples": 0}
        log("lab_decision", note, level=logging.WARNING)
        return {"action": "waiting", "note": note}
    report["m5"] = {**_study(collected["samples"], scenario, config, starting_cash, first_m5, budget),
                    "advisory_only": True, "entry_proxy": ENTRY_PROXY,
                    "flatten_proxy": "final M5 bar open, four minutes before the true exit"}
    _log_replay(log, "lab_m5", "fixed 10% stop / close proxy", report["m5"]["baseline"])
    if scenario is not baseline:
        _log_replay(log, "lab_stress", scenario.name, report["m5"]["stress"])
    decision = {"action": "advisory", "note": "fixed stop/closing-minute strategy; no live parameters published"}
    log("lab_decision", decision["note"])
    return decision
