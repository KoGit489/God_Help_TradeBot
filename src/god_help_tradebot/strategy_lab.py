"""Strategy lab: the regular-session strategy replayed on years of stored history, every day.

The research worker runs this on every launch, market open or closed. It reads the bar archive the
history collector keeps under `research/webull/bars` (about five years of daily bars and up to 180 days
of intraday bars) and does four things:

* replays the live main screens (momentum, pre-pop, fade, loser) and the loose weakest-read fallback on
  every stored trading day, so the log shows what the strategy would really have done;
* simulates the signal-driven peak exit on five-minute bars for a grid of reversal sizes and grades each
  exit with the very rule the live peak logger uses (`state.peak_allowed_percent`);
* repeats the peak study separately on actual regular-session M1 bars, when available, as an advisory
  precision check (never another vote for publication);
* publishes ONE tuned parameter, `peak_reversal_percent`, to `lab-findings.json` - only after the
  candidate beat the current value on both halves of the data and then survived a rotating stress
  scenario on separate days (wider slippage, refused borrows, late entries, bootstrap resamples, the most
  recent regime, exits that fill at the bar's worst price).

Entry-side results are advisory: they are written to the report and the log but never applied.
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
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Iterable, NamedTuple

from .config import LAB_BOUNDS, STRATEGY_EPOCH, BotConfig, regular_session_strategy
from .monitor import FALLBACK_MIN_VOLUME
from .orderflow import market_time
from .research import LAB_FINDINGS_VERSION, read_json, write_json
from .schedule import EASTERN, get_trading_session
from .screen import (
    MarketSnapshot,
    RankedCandidate,
    explosive_score,
    screen_candidates,
    screen_fade_candidates,
    screen_loser_candidates,
    screen_prepop_candidates,
)
from .state import peak_allowed_percent
from .webull_history import MAX_M1_KEYS, M1_BUDGET, normalize_symbol

LAB_VERSION = 2
STARTING_CASH = 100_000.0
REPORT_FILE = "strategy-lab.json"
FINDINGS_FILE = "lab-findings.json"
STATE_FILE = "strategy-lab-state.json"
ERROR_FILE = "strategy-lab-error.json"
LOG_FILE = "strategy_lab.log"

PEAK_BOUNDS = LAB_BOUNDS["peak_reversal_percent"]
GRID = (0.4, 0.5, 0.6, 0.75, 0.9, 1.0, 1.25, 1.5, 1.75, 2.0, 2.5)

# Daily replay: the 09:25 read is proxied by the open against the prior close.
MIN_PRIOR_ROWS = 11  # prior close, then ten earlier sessions for the average volume
MAX_GAP_DAYS = 5
MIN_DAY_SYMBOLS = 10
MAX_ROWS_PER_SYMBOL = 4095  # row indexes share a 12-bit code with the symbol index
RECENT_DAILY_DAYS = 252

# Five-minute peak study.
M5_WINDOW_DAYS = 180
RANKED_PER_DAY = 25
SAMPLES_PER_DAY = 10
COVERAGE = 0.90
OPEN_MINUTE = 570
MIN_TRADE_BARS = 6
M1_STUDY_SECONDS = 90.0  # within, not in addition to, the worker deadline

# Publication gates.
TRAIN_SHARE = 0.70
MIN_TRAIN = 200
MIN_VALID = 80
MIN_DAYS = 40
EDGE_PP = 2.0
RETURN_SLACK_PP = 0.10
STRESS_SLACK_PP = 1.0
BOOTSTRAP_ROUNDS = 200
BOOTSTRAP_PASS = 0.70
PASSES_REQUIRED = 3  # the baseline gates plus two distinct stress scenarios
PASS_TTL_DAYS = 14
COOLDOWN_DAYS = 7
HISTORY_LIMIT = 60
BUDGET_SECONDS = 600.0
MIN_RERUN = timedelta(hours=6)  # the collector adds pages every minute; re-running more often only repeats the same answer

LIMITS = (
    "Signals are rebuilt from bars only (no historical news, analytics, order book or quotes); the 09:25 read is proxied by the open against the prior close.",
    "Daily prices are forward-adjusted, so historical affordability is approximate; symbols were collected because they recently moved, which favors survivors and past winners.",
    "Five-minute history reaches back about 180 days, so peak tuning uses only those days and the most explosive collected movers.",
    "The separate one-minute precision study uses observed, unadjusted Webull regular-session bars only. Missing minutes are not filled, OHLC cannot resolve intra-minute price order or executable fills, and M1 cannot publish or add votes to M5.",
    "The live bot confirms a peak over several 5-second samples; the replay exits the moment a level trades, so real exits lag it.",
    "The fallback replay enters at the open on daily bars; the live fallback waits about an hour.",
    "The bar archive is a backfill that is never refreshed: a symbol's newest bar is the day the collector first saw it, so the latest market days (and, over months, the 180-day five-minute window) age until new symbols are collected.",
    "Affordability uses simulated, unleveraged cash, not the live account: daily replays compound whole-share P&L (assuming full allocation including limit tails); each independent five-minute sample starts with the initial cash. Historical margin, fees and partial fills are not modeled here.",
)


@dataclass(frozen=True)
class Scenario:
    name: str
    note: str
    slippage: float = 0.10  # percent per side
    borrow_denied: float = 0.0  # share of short entries the borrow desk refuses
    entry_delay_bars: int = 0  # five-minute bars skipped before entering
    entry_drift: float = 0.0  # daily replay: share of the open-to-extreme move already gone at entry
    gap_through: bool = False  # peak exits fill at the bar's worst price (bounded by the broker stop)
    bootstrap: bool = False
    recent_only: bool = False


SCENARIOS = (
    Scenario("baseline", "0.10% slippage per side"),
    Scenario("wide_slippage", "0.35% slippage per side", slippage=0.35),
    Scenario("borrow_denied", "30% of shorts refused by the borrow desk", borrow_denied=0.30),
    Scenario("late_entry", "entry 3 five-minute bars late; 25% of the open-to-extreme move already gone on daily bars",
             entry_delay_bars=3, entry_drift=0.25),
    Scenario("bootstrap", "200 resamples of the days with replacement", bootstrap=True),
    Scenario("recent_regime", "only the most recent 40% of days", recent_only=True),
    Scenario("gap_through", "peak exits fill at the worst price of the bar", gap_through=True),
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
    number = float(value)
    return number if math.isfinite(number) else None


def _page_rows(path: Path) -> list[dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    symbol, _, span = path.parent.name.rpartition("-")
    if (not isinstance(payload, dict) or payload.get("symbol", symbol) != symbol or payload.get("timespan", span) != span):
        return []
    rows = payload.get("bars")
    return [row for row in rows if isinstance(row, dict) and row.get("symbol", symbol) == symbol
            and row.get("timespan", span) == span] if isinstance(rows, list) else []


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
            for row in _page_rows(path):
                ordinal = _ordinal(str(row.get("time", ""))[:10])
                values = _ohlcv(row)
                if ordinal is None or values is None:
                    store.bad_rows += 1
                elif ordinal <= last_ordinal:
                    rows[ordinal] = values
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
        for path in sorted(directory.glob("*/*.json")):
            try:
                digest.update(f"{path.parent.name}/{path.name}:{path.stat().st_size};".encode())
            except OSError:
                continue
    return digest.hexdigest()[:16]


# --- Daily replay: the real screens on the 09:25 proxy ---------------------------------------------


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
    """What the bot would have seen at 09:25: the open against yesterday's close and volume."""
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
        if snapshot.change_percent == 0 or not config.accepts_price(snapshot.price) or snapshot.volume < FALLBACK_MIN_VOLUME:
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
                    *, starting_cash: float = STARTING_CASH) -> list[DayPicks]:
    days: list[DayPicks] = []
    for count, ordinal in enumerate(sorted(store.by_day)):
        if budget is not None and count % 50 == 0:
            budget.check()
        snapshots, sessions = day_snapshots(store, ordinal)
        if len(snapshots) < MIN_DAY_SYMBOLS:
            continue

        def pick(symbol: str, long: bool, profile: str, score: float) -> Pick:
            return Pick(symbol, long, profile, score, *sessions[symbol])

        main = tuple(pick(item.snapshot.symbol, profile in ("momentum", "prepop"), profile, item.score)
                     for item, profile in rank_main(snapshots, config))
        fallback = tuple(pick(snapshot.symbol, long, "fallback", score)
                         for score, snapshot, long in rank_fallback(snapshots, config))
        explosive = rank_explosive(snapshots, config, starting_cash) if ordinal >= first_m5_ordinal else ()
        days.append(DayPicks(ordinal, len(snapshots), main, fallback, explosive))
    return days


def _daily_entry(pick: Pick, scenario: Scenario) -> float:
    base = pick.day_open
    if scenario.entry_drift:
        base = (base + scenario.entry_drift * max(pick.day_high - base, 0.0) if pick.long
                else base - scenario.entry_drift * max(base - pick.day_low, 0.0))
    slip = scenario.slippage / 100
    return base * (1 + slip) if pick.long else base * (1 - slip)


def daily_trade(ordinal: int, pick: Pick, scenario: Scenario, stop_fraction: float | None) -> Trade:
    """Entry at the open, then the broker stop (if any, assumed hit whenever the day's range touched it) or the close."""
    slip = scenario.slippage / 100
    entry = _daily_entry(pick, scenario)
    exit_price, kind = pick.day_close, "close"
    if stop_fraction is not None:
        stop = entry * (1 - stop_fraction) if pick.long else entry * (1 + stop_fraction)
        if (pick.day_low <= stop) if pick.long else (pick.day_high >= stop):
            exit_price, kind = stop, "stop"

    def result(price: float) -> float:
        return ((price * (1 - slip) / entry - 1) if pick.long else (1 - price * (1 + slip) / entry)) * 100

    best = pick.day_high if pick.long else pick.day_low
    return Trade(ordinal, pick.symbol, pick.long, pick.profile, result(exit_price), kind, result(best))


def _first_allowed(picks: tuple[Pick, ...], ordinal: int, scenario: Scenario,
                   buying_power: float = STARTING_CASH) -> Pick | None:
    for pick in picks:
        if (0 < max(pick.day_open, _daily_entry(pick, scenario)) <= buying_power
                and (pick.long or not borrow_denied(pick.symbol, ordinal, scenario.borrow_denied))):
            return pick
    return None


def _cash_after_trade(cash: float, pick: Pick, trade: Trade, scenario: Scenario) -> float:
    entry = _daily_entry(pick, scenario)
    quantity = int(Decimal(str(cash)) / Decimal(str(max(pick.day_open, entry))))
    return round(cash + quantity * entry * trade.ret / 100, 2)


def replay_trades(days: list[DayPicks], scenario: Scenario, config: BotConfig,
                  *, starting_cash: float = STARTING_CASH) -> dict[str, list[Trade]]:
    """Main = best roster pick with the 10% stop; fallback = weakest read, no stop, only when main found nothing."""
    if not math.isfinite(starting_cash) or starting_cash <= 0:
        raise ValueError("strategy lab starting cash must be finite and positive")
    if scenario.recent_only:
        days = days[-RECENT_DAILY_DAYS:]
    main: list[Trade] = []
    needed: list[Trade] = []
    every: list[Trade] = []
    cash = fallback_cash = starting_cash
    for day in days:
        chosen = _first_allowed(day.main, day.ordinal, scenario, cash)
        if chosen is not None:
            trade = daily_trade(day.ordinal, chosen, scenario, config.stop_pct)
            main.append(trade)
            cash = _cash_after_trade(cash, chosen, trade, scenario)
        else:
            backup = _first_allowed(day.fallback, day.ordinal, scenario, cash)
            if backup is not None:
                trade = daily_trade(day.ordinal, backup, scenario, None)
                needed.append(trade)
                cash = _cash_after_trade(cash, backup, trade, scenario)
        backup = _first_allowed(day.fallback, day.ordinal, scenario, fallback_cash)
        if backup is not None:
            trade = daily_trade(day.ordinal, backup, scenario, None)
            every.append(trade)
            fallback_cash = _cash_after_trade(fallback_cash, backup, trade, scenario)
    return {"main": main, "fallback_needed": needed, "fallback_all": every}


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
        rates = sorted(100 * sum(1 for trade in rng.choices(trades, k=len(trades)) if trade.ret > 0) / len(trades)
                       for _ in range(BOOTSTRAP_ROUNDS))
        summary["win_rate_5_50_95"] = [round(_quantile(rates, q), 1) for q in (0.05, 0.5, 0.95)]
    return summary


def _quantile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))]


# --- Five-minute peak study ------------------------------------------------------------------------


class M5Day(NamedTuple):
    ordinal: int
    symbol: str
    long: bool
    bars: list[tuple[float, float, float, float]]  # (open, high, low, close), regular session only


class M1Day(NamedTuple):
    ordinal: int
    symbol: str
    long: bool
    bars: list[tuple[float, float, float, float]]
    minutes: list[int]
    flatten_open: float  # observed open of the closing minute, not its eventual high/low/close


class Outcome(NamedTuple):
    hit: bool
    ret: float
    triggered: bool


@dataclass
class Tape:
    """Outcomes of every candidate reversal on the same samples, aligned by sample index."""

    days: list[int]
    symbols: list[str]
    table: dict[float, list[Outcome]]


def simulate_exit(bars: list[tuple[float, float, float, float]], long: bool, reversal: float, *, stop_fraction: float,
                  slippage: float, gap_through: bool = False, flatten_open: float | None = None) -> tuple[float, float, str]:
    """Replay one main trade over (open, high, low, close) bars; returns (entry, exit, kind).

    The trade enters at the first bar's open. A peak exit fires the moment price gives back `reversal`
    percent from the best price since entry; the level is taken from the PREVIOUS best, so a same-bar
    spike never hides a drop, and a bar that makes a new extreme and closes `reversal` percent off it
    also fires. The broker stop sits `stop_fraction` from entry. With `gap_through` an exit lands at the
    worst price of the bar (never beyond the stop) to model a lagging exit. Anything still open at the
    end leaves at the last close, which is the closing-minute flatten and never counts as a peak.
    """
    slip = slippage / 100
    ratio = reversal / 100
    first = bars[0][0]
    entry = first * (1 + slip) if long else first * (1 - slip)
    stop = entry * (1 - stop_fraction) if long else entry * (1 + stop_fraction)
    best = entry
    for bar_open, bar_high, bar_low, bar_close in bars:
        if long:
            level = max(best * (1 - ratio), stop)
            if bar_low <= level:
                fill = min(bar_open, level)
                if gap_through and bar_open > stop:
                    fill = min(fill, max(bar_low, stop))
                return entry, fill * (1 - slip), "stop" if level == stop else "peak"
            best = max(best, bar_high)
            level = max(best * (1 - ratio), stop)
            if bar_close <= level:
                fill = min(level, max(bar_low, stop)) if gap_through else level
                return entry, fill * (1 - slip), "peak"
        else:
            level = min(best * (1 + ratio), stop)
            if bar_high >= level:
                fill = max(bar_open, level)
                if gap_through and bar_open < stop:
                    fill = max(fill, min(bar_high, stop))
                return entry, fill * (1 + slip), "stop" if level == stop else "peak"
            best = min(best, bar_low)
            level = min(best * (1 + ratio), stop)
            if bar_close >= level:
                fill = max(level, min(bar_high, stop)) if gap_through else level
                return entry, fill * (1 + slip), "peak"
    last = bars[-1][3] if flatten_open is None else flatten_open
    return entry, last * (1 - slip) if long else last * (1 + slip), "close"


def simulate_samples(samples: Iterable[M5Day | M1Day], values: Iterable[float], scenario: Scenario, config: BotConfig,
                     *, starting_cash: float = STARTING_CASH) -> Tape:
    tape = Tape([], [], {value: [] for value in values})
    for sample in samples:
        if not sample.long and borrow_denied(sample.symbol, sample.ordinal, scenario.borrow_denied):
            continue
        delay = scenario.entry_delay_bars
        if isinstance(sample, M1Day):
            entry_minute = OPEN_MINUTE + delay * 5
            if entry_minute not in sample.minutes:
                continue
            delay = sample.minutes.index(entry_minute)
        bars = sample.bars[delay:]
        if len(bars) < MIN_TRADE_BARS * (5 if isinstance(sample, M1Day) else 1):
            continue
        if bars[0][0] * (1 + scenario.slippage / 100 if sample.long else 1) > starting_cash:
            continue
        high = max(bar[1] for bar in bars)
        low = min(bar[2] for bar in bars)
        extreme = high if sample.long else low
        allowed = float(peak_allowed_percent(Decimal(str(extreme)), Decimal(str(high)), Decimal(str(low)),
                                             config.peak_review_tolerance_percent, config.peak_review_range_fraction))
        tape.days.append(sample.ordinal)
        tape.symbols.append(sample.symbol)
        for value, outcomes in tape.table.items():
            entry, exit_price, kind = simulate_exit(bars, sample.long, value, stop_fraction=config.stop_pct,
                                                    slippage=scenario.slippage, gap_through=scenario.gap_through,
                                                    flatten_open=sample.flatten_open if isinstance(sample, M1Day) else None)
            ret = ((exit_price / entry - 1) if sample.long else (1 - exit_price / entry)) * 100
            # Slippage can carry a fill just past the traded range; grade the price the tape actually printed.
            distance = abs(min(max(exit_price, low), high) - extreme) / extreme * 100
            outcomes.append(Outcome(kind != "close" and distance <= allowed, ret, kind != "close"))
    return tape


def _split(days: list[int]) -> tuple[list[int], list[int]]:
    """Chronological split by day: the first 70% of days train, the rest validate."""
    unique = sorted(set(days))
    if len(unique) < 2:
        return list(range(len(days))), []
    last_train = unique[max(1, int(len(unique) * TRAIN_SHARE)) - 1]
    return ([index for index, day in enumerate(days) if day <= last_train],
            [index for index, day in enumerate(days) if day > last_train])


def _rates(outcomes: list[Outcome], indices: list[int]) -> dict[str, float]:
    if not indices:
        return {"n": 0, "hit": 0.0, "ret": 0.0, "trigger": 0.0}
    chosen = [outcomes[index] for index in indices]
    return {"n": len(chosen), "hit": round(100 * sum(item.hit for item in chosen) / len(chosen), 2),
            "ret": round(statistics.fmean(item.ret for item in chosen), 3),
            "trigger": round(100 * sum(item.triggered for item in chosen) / len(chosen), 1)}


def tune(tape: Tape, current: float) -> dict[str, Any]:
    """Pick the reversal with the best training hit rate, then require it to beat `current` on both halves."""
    train, valid = _split(tape.days)
    days = len(set(tape.days))
    rows = {value: {"train": _rates(outcomes, train), "valid": _rates(outcomes, valid)} for value, outcomes in tape.table.items()}
    result: dict[str, Any] = {"rows": rows, "samples": len(tape.days), "days": days, "train": len(train), "valid": len(valid),
                              "best": None, "candidate": False, "status": "ok", "reason": ""}
    if len(train) < MIN_TRAIN or len(valid) < MIN_VALID or days < MIN_DAYS:
        result["status"] = "insufficient_data"
        result["reason"] = (f"{len(train)}/{MIN_TRAIN} training samples, {len(valid)}/{MIN_VALID} validation samples, "
                            f"{days}/{MIN_DAYS} days")
        return result
    top = max(item["train"]["hit"] for item in rows.values())
    contenders = [value for value, item in rows.items() if item["train"]["hit"] >= top - 0.5]
    best = max(contenders, key=lambda value: (rows[value]["train"]["ret"], -abs(value - current)))
    result["best"] = best
    if best == current:
        result["reason"] = "the current value already leads on the training half"
        return result
    gain_train = rows[best]["train"]["hit"] - rows[current]["train"]["hit"]
    gain_valid = rows[best]["valid"]["hit"] - rows[current]["valid"]["hit"]
    return_gap = rows[best]["valid"]["ret"] - rows[current]["valid"]["ret"]
    result.update(gain_train=round(gain_train, 2), gain_valid=round(gain_valid, 2), return_gap=round(return_gap, 3))
    if gain_train < EDGE_PP or gain_valid < EDGE_PP:
        result["reason"] = (f"{best:.2f}% beats {current:.2f}% by {gain_train:+.1f}pp training / {gain_valid:+.1f}pp validation; "
                            f"{EDGE_PP:.0f}pp is required on both")
    elif return_gap < -RETURN_SLACK_PP:
        result["reason"] = f"{best:.2f}% hits more peaks but its validation return is {return_gap:+.2f}pp worse"
    else:
        result["candidate"] = True
        result["reason"] = f"{best:.2f}% beats {current:.2f}% by {gain_train:+.1f}pp training / {gain_valid:+.1f}pp validation"
    return result


def stress_check(scenario: Scenario, base: Tape, stressed: Tape | None, current: float, best: float, seed: int) -> dict[str, Any]:
    """Does the candidate still hold up under the day's stress? Hit rates are compared on validation days."""
    if scenario.bootstrap:
        by_day: dict[int, list[int]] = {}
        for index, day in enumerate(base.days):
            by_day.setdefault(day, []).append(index)
        keys = sorted(by_day)
        gain = {day: sum(base.table[best][i].hit for i in by_day[day]) - sum(base.table[current][i].hit for i in by_day[day])
                for day in keys}
        rng = random.Random(seed)
        diffs = []
        for _ in range(BOOTSTRAP_ROUNDS):
            drawn = [keys[rng.randrange(len(keys))] for _ in keys]
            diffs.append(100.0 * sum(gain[day] for day in drawn) / sum(len(by_day[day]) for day in drawn))
        better = sum(1 for diff in diffs if diff > 0) / len(diffs)
        return {"passed": better >= BOOTSTRAP_PASS, "better_share": round(better, 3),
                "gain_pp_5_50_95": [round(_quantile(diffs, q), 2) for q in (0.05, 0.5, 0.95)]}
    tape = base if stressed is None else stressed
    if scenario.recent_only:
        keys = sorted(set(tape.days))
        cutoff = keys[int(len(keys) * 0.6)]
        indices = [index for index, day in enumerate(tape.days) if day >= cutoff]
    else:
        indices = _split(tape.days)[1]
    cur = _rates(tape.table[current], indices)
    cand = _rates(tape.table[best], indices)
    return {"passed": cand["n"] > 0 and cand["hit"] >= cur["hit"] - STRESS_SLACK_PP,
            "current_hit": cur["hit"], "candidate_hit": cand["hit"], "samples": cand["n"]}


def _pack_day(rows: dict[int, tuple[float, float, float, float, float]]) -> array:
    packed = array("d")
    for minute in sorted(rows):
        packed.extend((float(minute), *rows[minute]))
    return packed


def load_m5_days(folder: Path, wanted: set[int], oldest_ms: int) -> dict[int, array]:
    """Regular-hours-ish five-minute rows (raw stamps 09:25-16:05) for the wanted days, as stride-6 arrays."""
    rows: dict[int, dict[int, tuple[float, float, float, float, float]]] = {}
    for path in sorted(folder.glob("*.json")):
        try:
            if int(path.stem) < oldest_ms:
                continue
        except ValueError:
            continue
        for row in _page_rows(path):
            stamp = row.get("time")
            if not isinstance(stamp, str) or len(stamp) < 16 or stamp[10] != "T":
                continue
            ordinal = _ordinal(stamp[:10])
            if ordinal not in wanted:
                continue
            try:
                minute = int(stamp[11:13]) * 60 + int(stamp[14:16])
            except ValueError:
                continue
            values = _ohlcv(row)
            if values is not None and 565 <= minute <= 965:
                rows.setdefault(ordinal, {})[minute] = values  # type: ignore[index]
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
    """Regular-session bars of one day, or None when the open bar is missing or fewer than 90% of bars exist."""
    bars = []
    first = None
    for index in range(0, len(packed), 6):
        minute = int(packed[index]) - shift
        if OPEN_MINUTE <= minute < close_minute:
            if first is None:
                first = minute
            bars.append((packed[index + 1], packed[index + 2], packed[index + 3], packed[index + 4]))
    if first != OPEN_MINUTE or len(bars) < COVERAGE * ((close_minute - OPEN_MINUTE) // 5):
        return None
    return bars


def collect_m5_samples(bars_dir: Path, days: list[DayPicks], first_ordinal: int, budget: Budget | None = None,
                       *, starting_cash: float = STARTING_CASH) -> dict[str, Any]:
    """Per M5-window day, up to SAMPLES_PER_DAY of the ranked explosive movers with full regular-session coverage."""
    archives = {folder.name[:-3] for folder in bars_dir.glob("*-M5") if folder.is_dir()} if bars_dir.is_dir() else set()
    wanted: dict[str, dict[int, bool]] = {}
    for day in days:
        for symbol, long in day.explosive:
            if symbol in archives:
                wanted.setdefault(symbol, {})[day.ordinal] = long
    oldest_ms = int(datetime.combine(date.fromordinal(first_ordinal), datetime.min.time(), EASTERN).timestamp() * 1000)
    raw: dict[tuple[int, str], array] = {}
    for symbol in sorted(wanted):
        if budget is not None:
            budget.check()
        for ordinal, packed in load_m5_days(bars_dir / f"{symbol}-M5", set(wanted[symbol]), oldest_ms).items():
            raw[(ordinal, symbol)] = packed
    closes: dict[int, int | None] = {}

    def close_of(ordinal: int) -> int | None:
        if ordinal not in closes:
            closes[ordinal] = _close_minute(ordinal)
        return closes[ordinal]

    start_votes = end_votes = 0
    for (ordinal, _), packed in raw.items():
        close_minute = close_of(ordinal)
        if close_minute is not None:
            start, end = edge_votes(packed, close_minute)
            start_votes += start
            end_votes += end
    convention, shift = stamp_convention(start_votes, end_votes)
    info: dict[str, Any] = {"symbols": len(wanted), "candidate_days": sum(len(item) for item in wanted.values()),
                            "stamp_convention": convention, "stamp_votes": {"start": start_votes, "end": end_votes},
                            "archives": len(archives)}
    samples: list[M5Day] = []
    if convention != "unclear":
        for day in days:
            close_minute = close_of(day.ordinal)
            if close_minute is None:
                continue
            taken = 0
            for symbol, long in day.explosive:
                packed = raw.get((day.ordinal, symbol))
                bars = None if packed is None else regular_bars(packed, shift, close_minute)
                if bars is not None and bars[0][0] <= starting_cash:
                    samples.append(M5Day(day.ordinal, symbol, long, bars))
                    taken += 1
                    if taken >= SAMPLES_PER_DAY:
                        break
    info["samples"] = len(samples)
    info["days"] = len({sample.ordinal for sample in samples})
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
                       scenario: Scenario, current: float, budget: Budget, starting_cash: float, seed: int) -> dict[str, Any]:
    """Independent M1 tape; overlapping M1/M5 symbol-days are never pooled or sent to advance()."""
    folders = sorted(folder for folder in bars_dir.glob("*-M1") if folder.is_dir())
    info: dict[str, Any] = {"archives": len(folders), "timespan": "M1", "source": "Webull OpenAPI RTH",
                            "bytes_read": 0, "rejected_pages": 0, "conflicting_days": 0, "unresolved_edges": 0,
                            "thin_days": 0, "stamp_days": {"start": 0, "end": 0}, "ranked_sessions": 0,
                            "usable_before_cash_and_sample_cap": 0}
    result: dict[str, Any] = {"advisory_only": True, "promotion_eligible": False, "coverage": info,
                              "entry_proxy": "regular-session opening bar",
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

    recent: list[dict[str, Any]] = []

    def samples(*, record: bool = False) -> Iterable[M1Day]:
        # Keep the archive columnar. Only the symbol-day currently being simulated needs boxed OHLC.
        for day in days:
            taken = 0
            for symbol, long in day.explosive:
                rows = packed.get((day.ordinal, symbol))
                if rows is None:
                    continue
                budget.check()
                if rows[1] > starting_cash:
                    continue
                bars = [(rows[i + 1], rows[i + 2], rows[i + 3], rows[i + 4]) for i in range(0, len(rows) - 6, 6)]
                minutes = [int(x) for x in rows[:-6:6]]
                if record and rows[1] * (1 + SCENARIOS[0].slippage / 100 if long else 1) <= starting_cash:
                    extreme = (max if long else min)(range(len(bars)), key=lambda i: bars[i][1 if long else 2])
                    hh, mm = divmod(minutes[extreme], 60)
                    recent.append({"date": date.fromordinal(day.ordinal).isoformat(), "symbol": symbol,
                                   "extreme": "high" if long else "low", "observed_price": bars[extreme][1 if long else 2],
                                   "first_extreme_bar_start_et": f"{hh:02}:{mm:02}"})
                    del recent[:-5]
                yield M1Day(day.ordinal, symbol, long, bars, minutes, rows[-5])
                taken += 1
                if taken >= SAMPLES_PER_DAY:
                    break

    values = sorted(set(GRID) | {current})
    try:
        base = simulate_samples(samples(record=True), values, SCENARIOS[0], config, starting_cash=starting_cash)
        budget.check()
        tuning = tune(base, current)
        result.update(current=current, samples=tuning["samples"], days=tuning["days"], train=tuning["train"],
                      valid=tuning["valid"], status=tuning["status"], reason=tuning["reason"], best=tuning["best"],
                      table={f"{value:.4g}": row for value, row in tuning["rows"].items()}, recent_pre_flatten_extrema=recent)
        if tuning["candidate"] and scenario.name != "baseline":
            stressed = None if scenario.bootstrap or scenario.recent_only else simulate_samples(
                samples(), (current, tuning["best"]), scenario, config, starting_cash=starting_cash)
            result["stress"] = {"scenario": scenario.name, **stress_check(scenario, base, stressed, current, tuning["best"], seed)}
        budget.check()
    except LabBudgetExceeded:
        return {"advisory_only": True, "promotion_eligible": False, "coverage": info, "status": "time_budget_exceeded"}
    return result


# --- Promotion state ---------------------------------------------------------------------------------


def _fresh_state() -> dict[str, Any]:
    return {"version": 1, "lab_version": LAB_VERSION, "strategy_epoch": STRATEGY_EPOCH, "candidates": {},
            "cooldowns": {}, "published": None, "history": [], "last_run": None}


def valid_peak_value(value: Any) -> bool:
    return (not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)
            and PEAK_BOUNDS[0] <= value <= PEAK_BOUNDS[1])


def _load_state(root: Path) -> dict[str, Any]:
    try:
        state = read_json(root / STATE_FILE)
    except (OSError, ValueError):
        return _fresh_state()
    if (not isinstance(state, dict) or state.get("version") != 1 or state.get("lab_version") != LAB_VERSION
            or state.get("strategy_epoch") != STRATEGY_EPOCH or not isinstance(state.get("candidates"), dict)
            or not isinstance(state.get("cooldowns"), dict) or not isinstance(state.get("history"), list)):
        return _fresh_state()
    published = state.get("published")
    if published is not None and not (isinstance(published, dict) and valid_peak_value(published.get("peak_reversal_percent"))):
        state["published"] = None
    return state


def advance(state: dict[str, Any], today: date, scenario: Scenario, current: float, tuning: dict[str, Any],
            stress: dict[str, Any] | None) -> dict[str, Any]:
    """One day's promotion step. A candidate is published after the baseline gates AND two other scenarios passed."""
    cutoff = (today - timedelta(days=PASS_TTL_DAYS)).isoformat()
    for key, candidate in list(state["candidates"].items()):
        candidate["passed"] = {name: day for name, day in candidate["passed"].items() if day >= cutoff}
        if not candidate["passed"]:
            del state["candidates"][key]
    state["cooldowns"] = {key: until for key, until in state["cooldowns"].items() if until > today.isoformat()}
    if tuning["status"] != "ok":
        return {"action": "waiting", "note": tuning["reason"]}
    best = tuning["best"]
    if not tuning["candidate"]:
        return {"action": "kept", "note": tuning["reason"]}
    key = f"{best:.4f}"
    published = state["published"]
    if key in state["cooldowns"]:
        return {"action": "cooling_down", "note": f"{best:.2f}% failed a stress scenario and is on hold until {state['cooldowns'][key]}"}
    if published is not None and abs(published["peak_reversal_percent"] - best) < 1e-9:
        return {"action": "already_published", "note": f"{best:.2f}% is already published; the bot applies it when flat"}
    candidate = state["candidates"].setdefault(key, {"passed": {}, "first_seen": today.isoformat()})
    candidate["passed"]["baseline"] = today.isoformat()
    if scenario.name != "baseline":
        if stress is not None and stress["passed"]:
            candidate["passed"][scenario.name] = today.isoformat()
        else:
            del state["candidates"][key]
            state["cooldowns"][key] = (today + timedelta(days=COOLDOWN_DAYS)).isoformat()
            return {"action": "rejected", "note": f"{best:.2f}% failed the {scenario.name} scenario; on hold for {COOLDOWN_DAYS} days"}
    if len(candidate["passed"]) >= PASSES_REQUIRED:
        state["published"] = {
            "peak_reversal_percent": best, "at": today.isoformat(), "scenarios": sorted(candidate["passed"]),
            "evidence": {"samples": tuning["samples"], "days": tuning["days"],
                         "train_hit_rate": tuning["rows"][best]["train"]["hit"], "valid_hit_rate": tuning["rows"][best]["valid"]["hit"],
                         "previous_value": current, "previous_valid_hit_rate": tuning["rows"][current]["valid"]["hit"]},
        }
        del state["candidates"][key]
        return {"action": "published", "note": f"{best:.2f}% passed {', '.join(sorted(state['published']['scenarios']))}"}
    return {"action": "candidate",
            "note": f"{best:.2f}% passed {', '.join(sorted(candidate['passed']))} ({len(candidate['passed'])}/{PASSES_REQUIRED} scenarios)"}


def findings_payload(state: dict[str, Any], moment: datetime, fingerprint: str) -> dict[str, Any]:
    """What the bot reads: the one published parameter (if any) and a one-line summary of the latest decision."""
    published = state.get("published")
    latest = state["history"][-1] if state["history"] else None
    return {
        "version": LAB_FINDINGS_VERSION, "lab_version": LAB_VERSION, "strategy_epoch": STRATEGY_EPOCH,
        "generated_at": moment.date().isoformat(), "checked_at": moment.isoformat(), "fingerprint": fingerprint,
        "summary": (f"{latest['day']} {latest['scenario']}: peak_reversal_percent {latest['action']} - {latest['note']}"
                    if latest else "no strategy lab decision yet"),
        "parameters": {"peak_reversal_percent": published["peak_reversal_percent"]} if published else {},
        "evidence": published["evidence"] if published else {},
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


def _recent_picks(days: list[DayPicks], replay: dict[str, list[Trade]], count: int = 5) -> list[str]:
    lines: list[str] = []
    traded = {trade.ordinal: (tier, trade) for tier, key in (("main", "main"), ("fallback", "fallback_needed"))
              for trade in replay[key]}
    for day in days[-count:]:
        if day.ordinal not in traded:
            lines.append(f"{date.fromordinal(day.ordinal)} no pick")
            continue
        tier, trade = traded[day.ordinal]
        lines.append(f"{date.fromordinal(day.ordinal)} {tier} {trade.symbol} {'long' if trade.long else 'short'} {trade.profile} "
                     f"{_pct(trade.ret)} ({trade.kind})")
    return lines


def _write_outputs(root: Path, state: dict[str, Any], report: dict[str, Any], moment: datetime, fingerprint: str) -> None:
    state["last_run"] = {"key": report["run_key"], "at": moment.isoformat()}
    write_json(root / STATE_FILE, state)
    write_json(root / FINDINGS_FILE, findings_payload(state, moment, fingerprint))
    write_json(root / REPORT_FILE, report)
    (root / ERROR_FILE).unlink(missing_ok=True)


def run_strategy_lab(root: str | Path, config: BotConfig, *, now: datetime | None = None, log_dir: str | Path | None = None,
                     budget_seconds: float = BUDGET_SECONDS, starting_cash: float = STARTING_CASH) -> dict[str, Any]:
    """Run one lab pass: replay, tune, stress, publish. Never raises on thin data; returns the report."""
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
    fingerprint = data_fingerprint(bars_dir)
    config_hash = hashlib.sha256(json.dumps(asdict(config), sort_keys=True).encode()).hexdigest()
    run_key = hashlib.sha256(
        f"{LAB_VERSION}|m1-advisory-v1|{STRATEGY_EPOCH}|{config_hash}|{scenario.name}|{today}|{starting_cash}".encode()
    ).hexdigest()[:16]
    position = SCENARIOS.index(scenario) + 1
    try:
        previous = read_json(root / REPORT_FILE)
    except (OSError, ValueError):
        previous = None
    if isinstance(previous, dict) and previous.get("run_key") == run_key:
        try:
            age = moment - datetime.fromisoformat(str(previous.get("generated_at")))
        except ValueError:
            age = None
        same_data = previous.get("fingerprint") == fingerprint and previous.get("status") in ("ok", "waiting_for_data")
        if age is not None and age >= timedelta(0) and (same_data or age < MIN_RERUN):
            reason = (f"no new data since {previous.get('generated_at')}" if same_data else
                      f"the data changed but the last run was only {int(age.total_seconds() // 60)} minutes ago "
                      f"(runs are at least {int(MIN_RERUN.total_seconds() // 3600)} hours apart)")
            log("lab_start", f"day={today} scenario={scenario.name}: {reason}; nothing to redo")
            return previous
    log("lab_start", f"day={today} scenario={scenario.name} ({position}/{len(SCENARIOS)}: {scenario.note}) "
                     f"epoch={STRATEGY_EPOCH} lab=v{LAB_VERSION} data={fingerprint}")
    log("lab_affordability", f"no fixed price band; simulated starting cash=${starting_cash:,.2f}; "
                            "main/fallback skip unaffordable picks and compound whole-share P&L; "
                            "fallback-only replay has a separate balance; m5 samples each use the starting cash")
    current = round(config.peak_reversal_percent, 4)
    report: dict[str, Any] = {
        "version": 1, "lab_version": LAB_VERSION, "strategy_epoch": STRATEGY_EPOCH, "generated_at": moment.isoformat(),
        "day": today.isoformat(), "run_key": run_key, "fingerprint": fingerprint, "status": "ok",
        "scenario": {**asdict(scenario), "index": position, "of": len(SCENARIOS)},
        "current_peak_reversal_percent": current, "limits": list(LIMITS),
        "starting_cash": starting_cash,
    }
    try:
        store = load_daily(bars_dir, today.toordinal() - 1, budget)
        first_m5 = today.toordinal() - M5_WINDOW_DAYS
        days = build_day_picks(store, config, first_m5, budget, starting_cash=starting_cash)
        span = store.span()
        report["data"] = {"daily": {
            "symbols": len(store.bars), "rows": store.rows, "bad_rows": store.bad_rows, "replayed_days": len(days),
            "first": span[0].isoformat() if span else None, "last": span[1].isoformat() if span else None}}
        log("lab_data", f"daily: {len(store.bars)} symbols, {store.rows:,} bars, "
                        f"{span[0] if span else 'n/a'}..{span[1] if span else 'n/a'}; {len(days):,} trading days have >= {MIN_DAY_SYMBOLS} "
                        f"symbols to rank; {store.bad_rows} malformed rows skipped")
        if not days:
            report["status"] = "waiting_for_data"
            note = f"needs {MIN_DAY_SYMBOLS}+ symbols with {MIN_PRIOR_ROWS + 1}+ daily bars each; the history collector is still filling the archive"
            log("lab_decision", f"waiting for data: {note}")
            history = {"action": "waiting", "note": note}
        else:
            history = _evaluate(report, days, bars_dir, config, scenario, state, today, current, first_m5, log, budget,
                                starting_cash)
            m1_budget = Budget(min(M1_STUDY_SECONDS, budget.deadline - time.monotonic()))
            m1 = m1_precision_study(bars_dir, days, first_m5, config, scenario, current, m1_budget, starting_cash,
                                    today.toordinal())
            report["m1_precision"] = m1
            log("lab_m1", f"advisory only; {m1['status']}, {m1.get('samples', 0)} observed M1 samples over "
                          f"{m1.get('days', 0)} days; no M5 substitution or promotion votes; "
                          f"coverage={json.dumps(m1['coverage'])}")
            if m1.get("samples"):
                row = m1["table"][f"{current:.4g}"]
                log("lab_m1", f"current {current:.2f}% reversal: training {row['train']['hit']}% hits over {m1['train']}, "
                              f"validation {row['valid']['hit']}% over {m1['valid']}; {m1['reason']}")
        state["history"] = (state["history"] + [{"day": today.isoformat(), "scenario": scenario.name, **history}])[-HISTORY_LIMIT:]
    except LabBudgetExceeded:
        report["status"] = "time_budget_exceeded"
        log("lab_decision", "time budget exhausted; nothing was published this run", level=logging.WARNING)
    report["published"] = state["published"]
    log("lab_limits", " | ".join(LIMITS))
    _write_outputs(root, state, report, moment, fingerprint)
    return report


def _evaluate(report: dict[str, Any], days: list[DayPicks], bars_dir: Path, config: BotConfig, scenario: Scenario,
              state: dict[str, Any], today: date, current: float, first_m5: int, log: LabLog, budget: Budget,
              starting_cash: float) -> dict[str, Any]:
    seed = today.toordinal()
    baseline = SCENARIOS[0]
    replays = {baseline.name: replay_trades(days, baseline, config, starting_cash=starting_cash)}
    if scenario is not baseline:
        replays[scenario.name] = replay_trades(days, scenario, config, starting_cash=starting_cash)
    report["main"], report["fallback"] = {}, {}
    for name, replay in replays.items():
        main = summarize(replay["main"], bootstrap_seed=seed if scenario.bootstrap and name == scenario.name else None)
        needed = summarize(replay["fallback_needed"])
        every = summarize(replay["fallback_all"], bootstrap_seed=seed if scenario.bootstrap and name == scenario.name else None)
        report["main"][name], report["fallback"][name] = main, {"needed_days": needed, "all_days": every}
        _log_replay(log, "lab_main", f"{name} replay of the main screens (10% stop, held to the close; daily proxy)", main)
        _log_replay(log, "lab_fallback", f"{name} replay of the fallback on days main found nothing (weakest read, inverse, no stop)", needed)
        _log_replay(log, "lab_fallback", f"{name} replay of the fallback on every day", every)
    log("lab_recent", "last replayed days: " + "; ".join(_recent_picks(days, replays[baseline.name])))
    budget.check()

    collected = collect_m5_samples(bars_dir, days, first_m5, budget, starting_cash=starting_cash)
    info = collected["info"]
    report["data"]["m5"] = info
    log("lab_data", f"m5: {info['archives']} archives, {info['symbols']} symbols ranked in the 180-day window, {info['samples']} samples over "
                    f"{info['days']} days with full regular-session coverage; stamp convention {info['stamp_convention']} "
                    f"(votes start/end {info['stamp_votes']['start']}/{info['stamp_votes']['end']})")
    if info["stamp_convention"] == "end":
        log("lab_data", "five-minute bars look END-stamped (the open bar is quieter than the next one); every stamp was "
                        "moved 5 minutes earlier so the 09:30 bar is the open", level=logging.WARNING)
    if info["stamp_convention"] == "unclear":
        note = "five-minute stamps could not be told apart (bar start vs end); peak tuning skipped"
        report["peak"] = {"status": "stamp_convention_unclear"}
        log("lab_decision", note, level=logging.WARNING)
        return {"action": "waiting", "note": note}
    values = sorted(set(GRID) | {current})
    base = simulate_samples(collected["samples"], values, baseline, config, starting_cash=starting_cash)
    tuning = tune(base, current)
    report["peak"] = {"current": current, "samples": tuning["samples"], "days": tuning["days"], "status": tuning["status"],
                      "table": {f"{value:.4g}": row for value, row in tuning["rows"].items()}, "reason": tuning["reason"]}
    if tuning["samples"]:
        row = tuning["rows"][current]
        log("lab_peak", f"m5 peak study: {tuning['samples']} samples over {tuning['days']} days (training {tuning['train']}, validation {tuning['valid']}); "
                        f"current {current:.2f}% hits {row['train']['hit']}% training / {row['valid']['hit']}% validation, "
                        f"returns {_pct(row['train']['ret'])} / {_pct(row['valid']['ret'])}")
        log("lab_peak_table", " | ".join(f"{value:.2f}%: {item['train']['hit']}/{item['valid']['hit']}%"
                                          for value, item in sorted(tuning["rows"].items())) + " (training/validation hit rate)")
    stress = None
    if tuning["candidate"] and scenario is not baseline:
        stressed = None if scenario.bootstrap or scenario.recent_only else simulate_samples(
            collected["samples"], (current, tuning["best"]), scenario, config, starting_cash=starting_cash)
        stress = stress_check(scenario, base, stressed, current, tuning["best"], seed)
        report["peak"]["stress"] = {"scenario": scenario.name, **stress}
        log("lab_stress", f"{scenario.name}: candidate {tuning['best']:.2f}% vs current {current:.2f}%: "
                          f"{'PASS' if stress['passed'] else 'FAIL'} {json.dumps({k: v for k, v in stress.items() if k != 'passed'})}")
    decision = advance(state, today, scenario, current, tuning, stress)
    report["peak"]["decision"] = decision
    log("lab_decision", f"peak_reversal_percent {decision['action']}: {decision['note']} (published: "
                        f"{state['published']['peak_reversal_percent'] if state['published'] else 'none; the configured value stays'})")
    return decision
